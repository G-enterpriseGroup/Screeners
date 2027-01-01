"""Queue-only regressions for completed-run delivery and guard teardown."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from streamlit.proto.ForwardMsg_pb2 import ForwardMsg
from streamlit.runtime.forward_msg_queue import ForwardMsgQueue

from src import vertical_fragment_delivery as delivery


def delta(path, fragment="", block=False):
    message = ForwardMsg()
    message.metadata.delta_path[:] = path
    message.delta.fragment_id = fragment
    if block:
        message.delta.add_block.vertical.SetInParent()
    else:
        message.delta.new_element.text.body = "value"
    return message


def finish(status=ForwardMsg.FINISHED_SUCCESSFULLY, run="full", fragments=()):
    message = ForwardMsg()
    message.script_finished = status
    message.metadata.run.script_run_id = run
    message.metadata.run.fragment_ids[:] = fragments
    return message


def new_session(run="full"):
    message = ForwardMsg()
    message.new_session.SetInParent()
    message.metadata.run.script_run_id = run
    return message


def encoded(messages):
    return [message.SerializeToString() for message in messages]


class Session:
    def __init__(self):
        self.id = "vertical-session"
        self._event_loop = asyncio.get_running_loop()
        self._browser_queue = ForwardMsgQueue()
        self._state = SimpleNamespace(name="APP_IS_RUNNING")
        self.callbacks = []

    def _call_soon_on_event_loop(self, callback):
        self.callbacks.append(callback)
        self._event_loop.call_soon_threadsafe(callback)


class FragmentDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def guard(self):
        session = Session()
        guard = delivery._QueueGuard(session)
        self.assertTrue(guard.install())
        async def restore():
            guard.restore()
        self.addAsyncCleanup(restore)
        return session, guard, session._browser_queue

    async def test_confirmed_original_bug_and_completed_full_prefix_preservation(self):
        messages = [new_session(), delta([0, 0]), delta([0, 1], "A", True),
                    delta([0, 1, 0], "A"), delta([0, 2], "B", True),
                    delta([0, 2, 0], "B"), finish()]
        original = ForwardMsgQueue()
        for message in messages:
            original.enqueue(message)
        original.clear(True, ["A", "B"])
        self.assertFalse(any(message.WhichOneof("type") == "delta" and message.delta.fragment_id
                             for message in original._queue))
        session, guard, queue = self.guard()
        for message in messages:
            queue.enqueue(message)
        expected = encoded(queue._queue)
        queue.clear(True, ["A", "B"])
        self.assertEqual(encoded(queue._queue), expected)
        self.assertEqual(queue._delta_index_map, {})
        self.assertTrue(guard.active)

    async def test_suffix_is_filtered_and_prefix_cannot_be_coalesced_with_later_delta(self):
        session, guard, queue = self.guard()
        prefix = [new_session(), delta([0, 1], "A"), finish()]
        suffix = [delta([0, 2], "A"), delta([0, 3], "B"),
                  finish(ForwardMsg.FINISHED_FRAGMENT_RUN_SUCCESSFULLY, "fragment", ("A", "B"))]
        for message in prefix + suffix:
            queue.enqueue(message)
        expected = ForwardMsgQueue()
        for message in suffix:
            copied = ForwardMsg(); copied.CopyFrom(message); expected.enqueue(copied)
        expected.clear(True, ["A"])
        queue.clear(True, ["A"])
        self.assertEqual(encoded(queue._queue), encoded(prefix) + encoded(expected._queue))
        queue.enqueue(delta([0, 1], "A"))
        self.assertEqual(len(queue._queue), len(prefix) + len(expected._queue) + 1)
        self.assertEqual(encoded(queue._queue[:len(prefix)]), encoded(prefix))

    async def test_early_flush_stays_armed_successful_flush_restores_exact_instance_shape(self):
        session, guard, queue = self.guard()
        queue.enqueue(delta([0, 0], "A"))
        self.assertEqual(len(queue.flush()), 1)
        self.assertTrue(guard.active)
        queue.enqueue(finish())
        self.assertEqual(len(queue.flush()), 1)
        self.assertFalse(guard.active)
        self.assertNotIn("clear", queue.__dict__)
        self.assertNotIn("flush", queue.__dict__)
        self.assertNotIn(delivery._MARKER, queue.__dict__)
        guard.restore()

    async def test_full_clear_and_unfinished_fragment_clear_keep_original_semantics(self):
        for fragments in (None, ["A"]):
            session, guard, queue = self.guard()
            values = [new_session(), delta([0, 0], "A"),
                      finish() if fragments is None else finish(ForwardMsg.FINISHED_EARLY_FOR_RERUN)]
            expected = ForwardMsgQueue()
            for message in values:
                queue.enqueue(message)
                copied = ForwardMsg(); copied.CopyFrom(message); expected.enqueue(copied)
            expected.clear(True, fragments)
            queue.clear(True, fragments)
            self.assertEqual(encoded(queue._queue), encoded(expected._queue))

    async def test_external_nonretaining_reset_restores_in_finally(self):
        session, guard, queue = self.guard()
        queue.enqueue(delta([0, 0]))
        queue.clear()
        self.assertFalse(guard.active)
        self.assertTrue(queue.is_empty())

    async def test_scratch_failure_does_not_mutate_live_queue_or_protobufs(self):
        session, guard, queue = self.guard()
        for message in [new_session(), delta([0, 0], "A"), finish(),
                        finish(ForwardMsg.FINISHED_FRAGMENT_RUN_SUCCESSFULLY, "fragment", ("A",))]:
            queue.enqueue(message)
        original_queue, original_index = queue._queue, queue._delta_index_map
        expected = encoded(original_queue)
        def failing(scratch, **kwargs):
            scratch._queue[-1].script_finished = ForwardMsg.FINISHED_EARLY_FOR_RERUN
            raise ValueError("suffix failure")
        guard.clear_impl = failing
        with self.assertRaisesRegex(ValueError, "suffix failure"):
            queue.clear(True, ["A"])
        self.assertIs(queue._queue, original_queue)
        self.assertIs(queue._delta_index_map, original_index)
        self.assertEqual(encoded(queue._queue), expected)
        self.assertFalse(guard.active)

    async def test_flush_failure_rolls_back_and_restores_methods(self):
        session, guard, queue = self.guard()
        queue.enqueue(delta([0, 0], "A"))
        previous, index = queue._queue, queue._delta_index_map
        def failing():
            queue.clear()
            raise ValueError("flush failure")
        guard.original_flush = failing
        with self.assertRaisesRegex(ValueError, "flush failure"):
            queue.flush()
        self.assertIs(queue._queue, previous)
        self.assertIs(queue._delta_index_map, index)
        self.assertFalse(guard.active)

    async def test_second_session_classes_and_other_instance_overrides_are_untouched(self):
        original_clear, original_flush = ForwardMsgQueue.clear, ForwardMsgQueue.flush
        session, guard, queue = self.guard()
        second = Session()
        self.assertNotIn("clear", second._browser_queue.__dict__)
        self.assertIs(ForwardMsgQueue.clear, original_clear)
        self.assertIs(ForwardMsgQueue.flush, original_flush)
        other = delivery._QueueGuard(session)
        self.assertFalse(other.install())
        self.assertIs(queue.__dict__[delivery._MARKER], guard)
        custom = lambda *args, **kwargs: None
        second._browser_queue.clear = custom
        self.assertFalse(delivery._QueueGuard(second).install())
        self.assertIs(second._browser_queue.clear, custom)

    async def test_session_release_is_scheduled_idempotent_and_reentry_can_rearm(self):
        session, resource = Session(), delivery._SessionResource()
        resource.request(session)
        self.assertNotIn("clear", session._browser_queue.__dict__)
        await asyncio.sleep(0)
        guard = resource.guard
        self.assertTrue(guard.active)
        resource.request(session)
        await asyncio.sleep(0)
        self.assertIs(resource.guard, guard)
        session._browser_queue.enqueue(finish())
        session._browser_queue.flush()
        resource.request(session)
        await asyncio.sleep(0)
        self.assertTrue(resource.guard.active)
        resource.release(); resource.release()
        await asyncio.sleep(0)
        self.assertIsNone(resource.guard)
        self.assertNotIn("clear", session._browser_queue.__dict__)

    async def test_release_before_pending_install_does_not_leave_a_guard(self):
        session, resource = Session(), delivery._SessionResource()
        resource.request(session)
        resource.release()
        await asyncio.sleep(0)
        self.assertNotIn("clear", session._browser_queue.__dict__)

    async def test_idle_error_or_interrupted_full_finish_restores_but_active_run_does_not(self):
        for status in (ForwardMsg.FINISHED_WITH_COMPILE_ERROR, ForwardMsg.FINISHED_EARLY_FOR_RERUN):
            session, guard, queue = self.guard()
            queue.enqueue(finish(status))
            queue.flush()
            self.assertTrue(guard.active)
            session._state.name = "APP_NOT_RUNNING"
            queue.flush()
            self.assertFalse(guard.active)

    async def test_installer_and_unsupported_cache_api_fail_safely(self):
        with patch.object(delivery, "_session_resource", None):
            self.assertFalse(delivery.install_vertical_fragment_delivery())
        with patch.object(delivery.st, "cache_resource", lambda func=None, show_spinner=True: func):
            self.assertIsNone(delivery._resource_cache())
        with patch.object(delivery.st, "__version__", "1.68.0"):
            self.assertFalse(delivery.install_vertical_fragment_delivery())

    async def test_installer_resolves_only_current_session_and_schedules_without_mutating_now(self):
        from streamlit import runtime
        from streamlit.runtime import scriptrunner

        session, resource = Session(), delivery._SessionResource()
        manager = SimpleNamespace(get_active_session_info=lambda identity:
                                  SimpleNamespace(session=session) if identity == session.id else None)
        with patch.object(delivery, "_session_resource", lambda: resource), \
             patch.object(runtime, "exists", return_value=True), \
             patch.object(runtime, "get_instance", return_value=SimpleNamespace(_session_mgr=manager)), \
             patch.object(scriptrunner, "get_script_run_ctx", return_value=SimpleNamespace(session_id=session.id)):
            self.assertTrue(delivery.install_vertical_fragment_delivery())
            self.assertNotIn("clear", session._browser_queue.__dict__)
        await asyncio.sleep(0)
        self.assertTrue(resource.guard.active)
        resource.release()
        await asyncio.sleep(0)

    async def test_wrong_thread_cannot_mutate_queue_and_release_runs_on_owner_loop(self):
        session, resource = Session(), delivery._SessionResource()
        resource.request(session)
        await asyncio.sleep(0)
        queue = session._browser_queue
        queue.enqueue(delta([0, 0], "A"))
        expected = encoded(queue._queue)
        with self.assertRaises(RuntimeError):
            await asyncio.to_thread(queue.clear, True, ["A"])
        self.assertEqual(encoded(queue._queue), expected)
        await asyncio.to_thread(resource.release)
        await asyncio.sleep(0)
        self.assertNotIn("clear", queue.__dict__)

    async def test_cache_registration_is_session_scoped_spinner_free_and_has_release_hook(self):
        options = {}
        def cache(func=None, *, scope=None, on_release=None, show_spinner=None):
            options.update(scope=scope, on_release=on_release, show_spinner=show_spinner)
            return lambda factory: factory
        with patch.object(delivery.st, "cache_resource", cache):
            factory = delivery._resource_cache()
        self.assertEqual(options, dict(scope="session", on_release=delivery._release, show_spinner=False))
        self.assertIsInstance(factory(), delivery._SessionResource)

    async def test_delayed_old_resource_cleanup_cannot_remove_replacement_guard(self):
        session, old, replacement = Session(), delivery._SessionResource(), delivery._SessionResource()
        old.request(session)
        await asyncio.sleep(0)
        old_guard = old.guard
        replacement._install(session)
        new_guard = replacement.guard
        self.assertFalse(old_guard.active)
        self.assertTrue(new_guard.active)
        old.release()
        await asyncio.sleep(0)
        self.assertIs(session._browser_queue.__dict__[delivery._MARKER], new_guard)
        self.assertTrue(new_guard.active)
        replacement.release()
        await asyncio.sleep(0)
