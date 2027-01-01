"""Temporary, session-local delivery guard for Streamlit issue 18180.

P.O.P Lab and Vertical Options owners request installation. Queue methods and state
are changed on that session's event loop, never on Streamlit classes or st.*.
"""

from __future__ import annotations

import asyncio
import inspect
import weakref

import streamlit as st


_MARKER = "_vertical_completed_run_delivery"
_MISSING = object()


def _finished(message, status):
    return message.WhichOneof("type") == "script_finished" and message.script_finished == status


class _QueueGuard:
    def __init__(self, session):
        from streamlit.proto.ForwardMsg_pb2 import ForwardMsg

        self.session = weakref.ref(session)
        self.loop, self.queue = session._event_loop, session._browser_queue
        self.success = ForwardMsg.FINISHED_SUCCESSFULLY
        self.other_terminal = {ForwardMsg.FINISHED_WITH_COMPILE_ERROR,
                               ForwardMsg.FINISHED_EARLY_FOR_RERUN}
        self.original_clear, self.original_flush = self.queue.clear, self.queue.flush
        self.clear_impl = type(self.queue).clear
        self.original_attributes = {name: self.queue.__dict__.get(name, _MISSING)
                                    for name in ("clear", "flush", _MARKER)}
        self.clear_wrapper, self.flush_wrapper = self.clear, self.flush
        self.active, self.in_flush, self.terminal_seen = False, 0, False

    def _check_loop(self):
        if asyncio.get_running_loop() is not self.loop:
            raise RuntimeError("Vertical delivery guard requires its session event loop")

    def install(self):
        self._check_loop()
        if self.queue.__dict__.get(_MARKER) is not None:
            return False
        # Do not replace another owner's instance overrides.
        if any(self.original_attributes[name] is not _MISSING for name in ("clear", "flush")):
            return False
        failed = True
        try:
            self.queue.clear = self.clear_wrapper
            self.queue.flush = self.flush_wrapper
            setattr(self.queue, _MARKER, self)
            self.active = True
            failed = False
            return True
        finally:
            if failed:
                self.restore()

    def restore(self):
        self._check_loop()
        for name, replacement in (("clear", self.clear_wrapper), ("flush", self.flush_wrapper), (_MARKER, self)):
            if self.queue.__dict__.get(name) is not replacement:
                continue
            previous = self.original_attributes[name]
            if previous is _MISSING:
                self.queue.__dict__.pop(name, None)
            else:
                self.queue.__dict__[name] = previous
        self.active = False

    def clear(self, retain_lifecycle_msgs=False, fragment_ids_this_run=None):
        self._check_loop()
        failed = True
        try:
            if retain_lifecycle_msgs and fragment_ids_this_run is not None:
                boundary = next((index for index in range(len(self.queue._queue)-1, -1, -1)
                                 if _finished(self.queue._queue[index], self.success)), None)
                if boundary is not None:
                    # The original clear mutates retained finish protos. Work
                    # on copied suffix messages so an exception leaves the
                    # live queue, prefix and delta index exactly untouched.
                    scratch = type(self.queue)()
                    for message in self.queue._queue[boundary+1:]:
                        copied = type(message)()
                        copied.CopyFrom(message)
                        scratch._queue.append(copied)
                    self.clear_impl(scratch, retain_lifecycle_msgs=True,
                                    fragment_ids_this_run=fragment_ids_this_run)
                    retained = self.queue._queue[:boundary+1] + scratch._queue
                    self.queue._queue = retained
                    self.queue._delta_index_map = {}
                    failed = False
                    return
            self.original_clear(retain_lifecycle_msgs=retain_lifecycle_msgs,
                                fragment_ids_this_run=fragment_ids_this_run)
            failed = False
        finally:
            if failed or not retain_lifecycle_msgs and not self.in_flush:
                self.restore()

    def flush(self):
        self._check_loop()
        previous_queue, previous_index = self.queue._queue, self.queue._delta_index_map
        self.in_flush += 1
        failed, completed = True, False
        try:
            messages = self.original_flush()
            completed = any(_finished(message, self.success) for message in messages)
            self.terminal_seen = self.terminal_seen or any(
                message.WhichOneof("type") == "script_finished"
                and message.script_finished in self.other_terminal
                and message.metadata.HasField("run") and not message.metadata.run.fragment_ids
                for message in messages)
            failed = False
            return messages
        finally:
            self.in_flush -= 1
            if failed:
                self.queue._queue, self.queue._delta_index_map = previous_queue, previous_index
            session = self.session()
            idle_terminal = self.terminal_seen and session is not None and getattr(
                getattr(session, "_state", None), "name", None) == "APP_NOT_RUNNING"
            if failed or completed or idle_terminal:
                self.restore()


class _SessionResource:
    def __init__(self):
        self.session, self.guard, self.released = None, None, False

    def request(self, session):
        session._call_soon_on_event_loop(lambda: self._install(session))

    def _install(self, session):
        if self.released:
            return
        from streamlit.runtime.forward_msg_queue import ForwardMsgQueue

        if type(session._browser_queue) is not ForwardMsgQueue:
            return
        if self.guard is not None and self.guard.active:
            return
        previous = session._browser_queue.__dict__.get(_MARKER)
        if type(previous) is _QueueGuard and previous.active:
            # A cache release and replacement may arrive from different
            # threads. Hand over atomically; the old cleanup cannot remove
            # this installation because restoration checks wrapper identity.
            previous.restore()
        self.session = weakref.ref(session)
        self.guard = _QueueGuard(session)
        try:
            self.guard.install()
        finally:
            # on_release may race this event-loop callback from another thread.
            if self.released:
                self.guard.restore()

    def _restore(self):
        try:
            if self.guard is not None:
                self.guard.restore()
        finally:
            self.guard = None

    def release(self):
        self.released = True
        session = self.session() if self.session is not None else None
        if session is not None:
            session._call_soon_on_event_loop(self._restore)


def _release(resource):
    resource.release()


def _new_resource():
    return _SessionResource()


def _resource_cache():
    try:
        if not {"scope", "on_release"}.issubset(inspect.signature(st.cache_resource).parameters):
            return None
        return st.cache_resource(scope="session", on_release=_release, show_spinner=False)(_new_resource)
    except (AttributeError, TypeError, ValueError):
        return None


_session_resource = _resource_cache()


def install_vertical_fragment_delivery():
    """Schedule this session's temporary guard; False means unsupported/inactive.

    Called at the start of the owning full render. No waiting, browser event,
    session-state write, or authentication operation occurs here.
    """
    if st.__version__ != "1.69.0" or _session_resource is None:
        return False
    try:
        from streamlit import runtime
        from streamlit.runtime.scriptrunner import get_script_run_ctx

        context = get_script_run_ctx(suppress_warning=True)
        if context is None or not runtime.exists():
            return False
        information = runtime.get_instance()._session_mgr.get_active_session_info(context.session_id)
        if information is None or information.session.id != context.session_id:
            return False
        _session_resource().request(information.session)
        return True
    except (AttributeError, RuntimeError, TypeError):
        return False
