"""GitHub-hosted, read-only P.O.P worker; never imports terminal UI or orders."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import sys
import threading
import time
from urllib.parse import quote, unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.etrade_client import ETradeClient, ETradeError
from src.pop_lab_background import (BackgroundConfig, BackgroundError, BackgroundStore,
                                    RawMarketRecorder, _check_version, _now, criteria_signature, comparison_signature)
from src.pop_lab_jobs import start_job
from src.pop_lab_universe import resolve_scan_universe


class MarketOnlyClient:
    """Only market reads are exposed, paced sequentially without browser ticks."""
    is_offline = False

    def __init__(self, raw, *, interval=.4, clock=time.monotonic, sleep=time.sleep,
                 guard=lambda: None, source_sink=lambda *a, **k: None, prepaced=False):
        self.raw, self.interval, self.clock, self.sleep = raw, 0 if prepaced else max(.35, float(interval)), clock, sleep
        self.previous = None
        self.guard = guard
        self.source_sink = source_sink

    def _call(self, method, *args, record_operation=None, record_arguments=None, **kwargs):
        self.guard()
        now = self.clock()
        if self.previous is not None:
            self.sleep(max(0, self.interval-(now-self.previous)))
        self.previous = self.clock()
        try:
            response = method(*args, **kwargs)
        except Exception as exc:
            self.source_sink(record_operation, record_arguments, None, _now().isoformat(), error_type=type(exc).__name__)
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            message = str(exc) if isinstance(exc, ETradeError) else ""
            if status in {401, 403} or message.startswith(("E*TRADE rejected the token.", "E*TRADE returned HTTP 401:", "E*TRADE returned HTTP 403:")):
                raise WorkerStop("partial", "E*TRADE authorization rejected; reconnect and submit a new scan. Saved coverage is retained.") from None
            if status == 429 or message.startswith("E*TRADE returned HTTP 429:"):
                raise WorkerStop("partial", "Broker rate limit reached; resume the saved checkpoint later.") from None
            raise
        self.source_sink(record_operation, record_arguments, response, _now().isoformat())
        return response

    def get_quote(self, symbol, force_refresh=False):
        symbols = str(symbol).strip().upper().split(",")
        if not 1 <= len(symbols) <= 25 or any(not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,11}", name) for name in symbols):
            raise BackgroundError("Market quote requires 1 to 25 valid symbols.")
        if callable(getattr(self.raw, "_get", None)):
            return self._get("/v1/market/quote/" + quote(",".join(symbols), safe=","),
                             {"detailFlag": "ALL", "requireEarningsDate": "true"})
        return self._call(self.raw.get_quote, symbol, record_operation="quote",
                          record_arguments={"args": [symbol], "kwargs": {}})

    def get_option_expirations(self, symbol, force_refresh=False):
        return self._call(self.raw.get_option_expirations, symbol, record_operation="expirations",
                          record_arguments={"args": [symbol], "kwargs": {}})

    def get_option_chain(self, symbol, year, month, day, *, no_of_strikes=None, chain_type="CALLPUT", force_refresh=False):
        return self._call(self.raw.get_option_chain, symbol, year, month, day,
                          no_of_strikes=no_of_strikes, chain_type=chain_type, record_operation="chain",
                          record_arguments={"args": [symbol, year, month, day],
                              "kwargs": {"no_of_strikes": no_of_strikes, "chain_type": chain_type}})

    def _get(self, path, params=None):
        if not path.startswith("/v1/market/quote/"):
            raise BackgroundError("Background worker permits quote discovery only.")
        symbols = unquote(path[len("/v1/market/quote/"):]).split(",")
        if not 1 <= len(symbols) <= 25 or any(not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,11}", symbol) for symbol in symbols):
            raise BackgroundError("Invalid market-only discovery path.")
        return self._call(self.raw._get, path, params, record_operation="quote",
                          record_arguments={"args": [path, params], "kwargs": {}})


class FrozenMarketClient:
    """A recorded comparison cannot fall through to any remote operation."""
    is_offline = True

    def __getattr__(self, name):
        raise BackgroundError("Recorded comparison forbids market, account, preview and order requests.")


class MarketReadPipeline:
    """Overlap bounded market reads under one aggregate request pace.

    Each network thread owns its broker session. Only the parent consumes
    responses, publishes receipts, checks ownership and updates scan state.
    """

    class Proxy:
        def __init__(self, owner, raw_quotes):
            self.owner, self.raw_quotes = owner, raw_quotes

        def __getattr__(self, name):
            if name == "_get" and self.raw_quotes:
                return lambda *a, **k: self.owner.call(name, *a, **k)
            raise AttributeError(name)

        def get_quote(self, *args, **kwargs):
            return self.owner.call("get_quote", *args, **kwargs)

        def get_option_expirations(self, *args, **kwargs):
            return self.owner.call("get_option_expirations", *args, **kwargs)

        def get_option_chain(self, *args, **kwargs):
            return self.owner.call("get_option_chain", *args, **kwargs)

    def __init__(self, factory, *, raw_quotes, guard, source_sink, expires_at,
                 interval=.25, workers=3, previous=None):
        if type(workers) is not int or not 1 <= workers <= 4:
            raise ValueError("Market worker count must be from one to four")
        self.factory, self.guard, self.source_sink = factory, guard, source_sink
        self.expires_at, self.interval = expires_at, max(.25, float(interval))
        self.workers, self.previous = workers, previous
        self.stopped, self.pace = threading.Event(), threading.Lock()
        self.local, self.records = threading.local(), SimpleQueue()
        self.executor, self.futures = ThreadPoolExecutor(max_workers=workers), {}
        self.client = MarketOnlyClient(self.Proxy(self, raw_quotes), guard=guard, prepaced=True)

    def _network_guard(self):
        with self.pace:
            if self.stopped.is_set():
                raise WorkerStop("partial", "Market pipeline stopped; saved coverage is retained.")
            if datetime.fromisoformat(self.expires_at) <= _now():
                raise WorkerStop("partial", "E*TRADE authorization expired; saved coverage is retained.")
            if self.previous is not None:
                if self.stopped.wait(max(0, self.interval-(time.monotonic()-self.previous))):
                    raise WorkerStop("partial", "Market pipeline stopped; saved coverage is retained.")
            if self.stopped.is_set() or datetime.fromisoformat(self.expires_at) <= _now():
                raise WorkerStop("partial", "E*TRADE authorization expired or stopped; saved coverage is retained.")
            self.previous = time.monotonic()

    def _invoke(self, method, args, kwargs):
        if not hasattr(self.local, "client"):
            self.local.client = MarketOnlyClient(self.factory(), guard=self._network_guard,
                source_sink=lambda *a, **k: self.records.put((a, k)), prepaced=True)
        try:
            return getattr(self.local.client, method)(*args, **kwargs)
        except WorkerStop:
            self.stopped.set()
            raise

    @staticmethod
    def _key(method, args, kwargs):
        return method, json.dumps([args, kwargs], sort_keys=True, separators=(",", ":"), allow_nan=False)

    def _submit(self, method, args, kwargs):
        key = self._key(method, args, kwargs)
        if key not in self.futures:
            self.futures[key] = self.executor.submit(self._invoke, method, args, kwargs)
        return key, self.futures[key]

    def drain(self):
        failure = None
        while True:
            try:
                args, kwargs = self.records.get_nowait()
            except Empty:
                break
            try:
                self.source_sink(*args, **kwargs)
            except (Exception, WorkerStop) as exc:
                failure = failure or exc
        if failure is not None:
            raise failure

    def call(self, method, *args, **kwargs):
        self.guard()
        key, future = self._submit(method, args, kwargs)
        try:
            while not future.done():
                self.stopped.wait(.05) if not self.stopped.is_set() else time.sleep(.05)
                self.guard()
                self.drain()
            return future.result()
        finally:
            self.futures.pop(key, None)
            self.drain()

    def prefetch(self, job):
        self.guard()
        with job._connect() as connection:
            if job._meta(connection, "source_frozen"):
                return
            units = connection.execute("""SELECT units.symbol,units.expiry FROM units
                JOIN symbols ON symbols.symbol=units.symbol
                WHERE units.status='PENDING' AND symbols.header IS NOT NULL
                ORDER BY units.turn,units.symbol,units.expiry LIMIT ?""", (self.workers*2,)).fetchall()
        for symbol, expiry in units:
            if len(self.futures) >= self.workers*2:
                break
            day = datetime.fromisoformat(expiry)
            self._submit("get_option_chain", (symbol, day.year, day.month, day.day),
                         {"no_of_strikes": None, "chain_type": "CALLPUT"})
        self.drain()

    def close(self):
        self.stopped.set()
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.futures.clear()
        self.drain()


class ScanLog:
    def __init__(self, path, secrets):
        self.path, self.secrets = Path(path), tuple(str(s) for s in secrets if s)

    def event(self, stage, **values):
        text = json.dumps({"time": _now().isoformat(), "stage": stage, **values}, default=str)
        text = self.clean(text)
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(text + "\n")

    def clean(self, text):
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
        return text

    def text(self):
        return self.path.read_text(encoding="utf-8") if self.path.exists() else ""


class WorkerStop(BaseException):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def _failure_frames(traceback):
    """Keep code locations only; never serialize source, locals or error text."""
    root = Path(__file__).resolve().parents[1]
    frames = []
    while traceback is not None:
        code = traceback.tb_frame.f_code
        try:
            relative = Path(code.co_filename).resolve().relative_to(root)
        except (ValueError, OSError):
            pass
        else:
            frames.append({"file": relative.as_posix(), "line": traceback.tb_lineno,
                           "function": code.co_name[:100]})
        traceback = traceback.tb_next
    return frames[-12:]


class CheckpointPipeline:
    """Upload one immutable snapshot while the scanner advances its live database."""

    def __init__(self, store):
        self.store = store
        self.publisher = store.fork_for_checkpoint()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pop-checkpoint")
        self.future = None

    def start(self, manifest, job, log_text, **updates):
        if self.future is not None:
            raise BackgroundError("A verified checkpoint publication is already pending.")
        capture_started = time.monotonic()
        capture = self.store.capture_checkpoint(manifest, job)
        print(f"P.O.P checkpoint: capture verified // {time.monotonic()-capture_started:.2f}s", flush=True)
        def publish():
            publication_started = time.monotonic()
            outcome = "failed"
            try:
                with capture:
                    result = self.publisher.publish_checkpoint(manifest, capture, log_text, **updates)
                    outcome = "verified"
                    return result
            except BackgroundError:
                raise
            except Exception as exc:
                raise BackgroundError("Checkpoint publisher failed ("+type(exc).__name__+"); the last verified checkpoint remains saved.") from None
            finally:
                print(f"P.O.P checkpoint: publication {outcome} // {time.monotonic()-publication_started:.2f}s", flush=True)
        try:
            self.future = self.executor.submit(publish)
        except BaseException:
            capture.close()
            raise

    def collect(self, *, wait=False):
        if self.future is None or not wait and not self.future.done():
            return None
        future, self.future = self.future, None
        result = future.result()
        if hasattr(self.store, "_adopt_page_checkpoint_state"):
            try:
                self.store._adopt_page_checkpoint_state(self.publisher)
            except Exception:
                pass  # Optional local cache reuse cannot undo a verified publication.
        return result

    def close(self):
        try:
            return self.collect(wait=True)
        finally:
            self.executor.shutdown(wait=True)


def run_job(store, job_id, *, output_dir="pop-output", budget_seconds=None,
            client_factory=ETradeClient, clock=time.monotonic, checkpoint_seconds=None,
            handoff_seconds=None, overlap_checkpoints=False, model_workers=0):
    """Save default progress after 5–15 active minutes, adapting to upload cost.

    The possible crash-replay window also includes an in-flight publication.
    Explicit numeric checkpoint intervals retain the fixed-cadence behavior.
    """
    if type(model_workers) is not int or not 0 <= model_workers <= 8:
        raise ValueError("Model worker count must be an integer from zero to eight")
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    manifest = store.get_manifest(job_id)
    request = store.load_document(store._job_path(job_id, (manifest or {}).get("request", "request")))
    recorded = isinstance(request, dict) and request.get("kind") == "recorded_comparison"
    expected_signature = (comparison_signature(request.get("recorded_source", {}), request["symbols"], request["settings"])
                          if recorded else criteria_signature(request["symbols"], request["settings"]) if request else None)
    if (not request or not manifest or request.get("kind") not in {None, "recorded_comparison"} or request.get("schema") != 1 or request.get("job_id") != job_id
            or request.get("scope") != manifest.get("scope")
            or expected_signature != request.get("signature")
            or recorded and (manifest.get("kind") != "recorded_comparison" or manifest.get("recorded_source") != request.get("recorded_source"))
            or request.get("signature") != manifest.get("signature")):
        raise BackgroundError("Background request failed signature validation.")
    _check_version(request)
    _check_version(manifest)
    recorded_fields = {"schema", "kind", "job_id", "scope", "symbols", "settings", "recorded_source", "engine_schema", "model_version", "signature"}
    if recorded and set(request) != recorded_fields:
        raise BackgroundError("Recorded comparison requests must not contain broker authorization.")
    secrets = [*(request.get("credentials", {}) if not recorded else {}).values(), store.config.github_token, store.config.runner_key]
    log = ScanLog(directory / "scan.log.txt", secrets)
    previous_log = store.log_text(manifest)
    if previous_log:
        log.path.write_text(log.clean(previous_log), encoding="utf-8")
    if manifest.get("status") != "queued" or manifest.get("cancel_requested"):
        log.event("SKIPPED", reason="Job is not queued")
        return manifest
    owner = os.environ.get("GITHUB_RUN_ID") or "local-" + str(os.getpid())
    if owner.isdigit():
        # An older queued workflow receives the same opaque job ID. It must
        # never claim a later resumed generation while waiting in the queue.
        for _ in range(20):
            if not manifest.get("dispatch_pending"):
                break
            time.sleep(.25)
            manifest = store.get_manifest(job_id)
        expected_run = re.search(r"/actions/runs/(\d+)$", manifest.get("run_url", ""))
        if (manifest.get("dispatch_pending") or owner in manifest.get("previous_run_ids", [])
                or expected_run and expected_run[1] != owner):
            log.event("SKIPPED", reason="Actions run does not own this dispatch generation")
            return manifest
        if not expected_run and manifest["generation"] > 1:
            response = store._api("GET", "/actions/runs/" + owner)
            run = store._json(response) if response.status_code == 200 else {}
            created = datetime.fromisoformat(str(run.get("created_at", "1970-01-01T00:00:00Z")).replace("Z", "+00:00"))
            dispatched = datetime.fromisoformat(manifest["dispatched_at"])
            if created <= dispatched:
                log.event("SKIPPED", reason="Legacy dispatch receipt is ambiguous for this generation")
                return manifest
    def claim(current):
        store._same_job(current, manifest)
        if current["status"] != "queued" or current.get("cancel_requested"):
            raise BackgroundError("Background job was already claimed or cancelled.")
        return {**current, "status": "discovering", "lease": owner,
                "run_url": ("https://github.com/" + store.config.repository + "/actions/runs/" + owner)
                            if owner.isdigit() else ""}
    manifest = store._mutate_manifest(job_id, claim)
    recorder = None if recorded else RawMarketRecorder(store, manifest, secrets)
    job = None
    started = saved = clock()
    adaptive_checkpoints = checkpoint_seconds is None
    checkpoint_interval = 300 if adaptive_checkpoints else checkpoint_seconds
    pipeline = None
    models = None
    market = None
    publication_started = None
    live_saved = started-30
    control_checked = started-10
    def owned(current, **updates):
        store._same_job(current, manifest)
        if current.get("lease") != owner:
            raise BackgroundError("Background worker lease was replaced.")
        return {**current, **updates}
    def guard():
        nonlocal control_checked
        if budget_seconds is not None and clock()-started >= budget_seconds:
            raise WorkerStop("partial", "Worker time budget reached; resume the verified checkpoint to continue.")
        if handoff_seconds is not None and clock()-started >= handoff_seconds:
            raise WorkerStop("partial", "Runner handoff; continuing the saved scan in a fresh worker.")
        if not recorded and datetime.fromisoformat(request["expires_at"]) <= _now():
            raise WorkerStop("partial", "E*TRADE authorization expired; saved coverage is retained.")
        if clock()-control_checked >= 5:
            current = store.get_manifest(job_id, revalidate=True)
            owned(current)
            control_checked = clock()
            if current.get("cancel_requested"):
                raise WorkerStop("cancelled", "Cancellation requested; saved coverage is retained.")
    final_status, error, phase = "failed", "", "source restore"
    def flush_sources():
        nonlocal manifest, phase
        # Reserve half the spool for the next bounded response, independently
        # of the larger SQLite checkpoint cadence.
        if recorder.spool_size >= recorder.spool_limit//2 or recorder.pending_count >= 5000:
            previous_phase, phase = phase, "raw source publication"
            try:
                manifest = recorder.flush(manifest)
            except BackgroundError as exc:
                raise WorkerStop("partial", "Raw source cache publication failed: " + str(exc)) from None
            phase = previous_phase
    def record_source(*args, **kwargs):
        recorder.record(*args, **kwargs)
        flush_sources()
    try:
        if not recorded and datetime.fromisoformat(request["expires_at"]) <= _now():
            raise BackgroundError("E*TRADE authorization expired; reconnect and submit a new scan.")
        settings = dict(request["settings"])
        universe_mode = settings.pop("universe_mode", "Selected watchlist")
        log.event("START", job_id=job_id, generation=manifest["generation"], depth=settings.get("scan_depth", "Deep"),
                  requested=len(request["symbols"]), signature=request["signature"],
                  source_frozen=recorded)
        if recorded:
            from src.pop_lab_jobs import replay_recorded_job
            client = FrozenMarketClient()
            print("P.O.P worker: restoring verified recorded sources", flush=True)
            previous = store.restore_recorded_source(request["recorded_source"], manifest["scope"])
            try:
                job = store.restore_job(manifest)
                if job is None:
                    job = replay_recorded_job(previous, request["symbols"], settings)
                elif not job.summary().get("source_frozen"):
                    raise BackgroundError("Recorded comparison checkpoint lost its frozen-source marker.")
            finally:
                store._discard_recorded_copy(previous)
            job.set_paused(False)
            manifest = store._mutate_manifest(job_id, lambda m: owned(m, resolved_symbols=request["symbols"], status="running"))
        else:
            credentials = request["credentials"]
            raw = client_factory(credentials["consumer_key"], credentials["consumer_secret"],
                                 credentials["oauth_token"], credentials["oauth_token_secret"], request["environment"])
            client = MarketOnlyClient(raw, interval=float(os.environ.get("POP_LAB_MIN_REQUEST_INTERVAL_SECONDS", ".4")),
                                      guard=guard, source_sink=record_source)
            print("P.O.P worker: restoring verified checkpoint", flush=True)
            job = store.restore_job(manifest)
            if job is None:
                phase = "universe discovery"
                discovery = resolve_scan_universe(client, request["symbols"], universe_mode,
                                                  allow_closing=bool(settings.get("allow_closing", True)))
                guard()
                if not discovery["symbols"]:
                    raise BackgroundError("No verified symbols matched the requested universe; review discovery coverage.")
                manifest = store._mutate_manifest(job_id, lambda m: owned(m, discovery=discovery,
                                                    resolved_symbols=discovery["symbols"], status="running"))
                job = start_job(discovery["symbols"], settings)
            else:
                job.set_paused(False)
                if manifest.get("promotion"):
                    job = start_job(manifest.get("resolved_symbols", request["symbols"]), settings, previous=job)
        if model_workers and settings.get("scan_depth", "Deep") == "Deep":
            from src.pop_lab_parallel import ParallelModels
            models = ParallelModels(job, workers=model_workers)
            log.event("MODEL WORKERS", workers=model_workers,
                      full_coverage=settings.get("search_mode", "Deep") == "Deep")
            if not recorded:
                market = MarketReadPipeline(lambda: client_factory(credentials["consumer_key"], credentials["consumer_secret"],
                    credentials["oauth_token"], credentials["oauth_token_secret"], request["environment"]),
                    raw_quotes=callable(getattr(raw, "_get", None)), guard=guard,
                    source_sink=recorder.record, expires_at=request["expires_at"],
                    interval=float(os.environ.get("POP_LAB_MIN_REQUEST_INTERVAL_SECONDS", ".25")),
                    previous=client.previous)
                client = market.client
        while True:
            phase = "scan"
            guard()
            if pipeline is not None:
                published = pipeline.collect()
                if published is not None:
                    manifest = published
                    saved = clock()
                    if adaptive_checkpoints:
                        checkpoint_interval = max(300, min(900, 2*max(0, saved-publication_started)))
                    print("P.O.P worker: verified checkpoint published; modeling continues", flush=True)
            if models is not None:
                models.collect()
                models.submit_ready()
                if market is not None:
                    market.prefetch(job)
                summary = job.advance(client, max_reads=0 if recorded else 3,
                    max_models=0, seconds=1.2, source_only=True)
                if market is not None:
                    market.drain()
                    flush_sources()
                models.submit_ready()
                if models.pending and not summary["pending"] and summary["prepared"] == summary["requested"]:
                    time.sleep(.25)
            else:
                summary = job.advance(client, max_reads=0 if recorded else 3, max_models=256 if settings.get("scan_depth") == "Quick" else 2000, seconds=1.2)
            log.event("SCAN", **{key: summary.get(key) for key in
                      ("state", "requested", "prepared", "quick_checked", "done", "n", "limited", "deferred",
                       "attempted", "evaluated", "qualified", "failed", "tickers_failed", "activity")})
            if overlap_checkpoints and clock()-live_saved >= 30:
                manifest = store._mutate_manifest(job_id, lambda m: owned(m, status="running",
                    live_progress={"generation": manifest["generation"], "summary": summary}))
                live_saved = clock()
            if summary["state"] not in {"RUNNING", "PAUSED"}:
                final_status = "complete"
                break
            elapsed = clock()-saved
            first_progress = not manifest.get("checkpoint") and (
                summary.get("qualified", 0) > 0 or summary.get("quick_checked", 0) > 0
                or summary.get("done", 0) > 0 or summary.get("prepared", 0) > 0 and elapsed >= 10)
            first_match = summary.get("qualified", 0) > 0 and (manifest.get("summary") or {}).get("qualified") == 0
            if (pipeline is None or pipeline.future is None) and (first_progress or first_match or elapsed >= checkpoint_interval):
                publication_started = clock() if adaptive_checkpoints else None
                try:
                    phase = "raw source publication"
                    if recorder is not None:
                        manifest = recorder.flush(manifest)
                except BackgroundError as exc:
                    raise WorkerStop("partial", "Raw source cache publication failed: " + str(exc)) from None
                phase = "checkpoint publication"
                print("P.O.P worker: saving verified checkpoint", flush=True)
                if overlap_checkpoints:
                    if pipeline is None:
                        pipeline = CheckpointPipeline(store)
                    pipeline.start(dict(manifest), job, log.text(), status="running", lease=owner)
                else:
                    manifest = store.checkpoint(manifest, job, log.text(), status="running", lease=owner)
                    saved = clock()
                    if adaptive_checkpoints:
                        checkpoint_interval = max(300, min(900, 2*max(0, saved-publication_started)))
    except WorkerStop as exc:
        final_status, error = exc.status, log.clean(str(exc))
        log.event("STOP", phase=phase, reason=error)
    except BackgroundError as exc:
        error = log.clean(str(exc))
        log.event("FAILED", phase=phase, reason=error)
    except Exception as exc:
        error = "Worker failed (" + type(exc).__name__ + "); the last verified checkpoint remains available."
        log.event("FAILED", phase=phase, reason=error, frames=_failure_frames(exc.__traceback__))
    finally:
        if market is not None:
            try:
                market.close()
            except WorkerStop as exc:
                final_status = "partial" if final_status == "complete" else final_status
                error = (error+" " if error else "")+log.clean(str(exc))
            except BackgroundError as exc:
                final_status = "partial" if final_status == "complete" else final_status
                error = (error+" " if error else "")+"Market receipt publication failed: "+log.clean(str(exc))
        if models is not None:
            try:
                models.close()
            except Exception as exc:
                final_status = "partial" if final_status == "complete" else final_status
                error = (error+" " if error else "")+"Model worker stopped ("+type(exc).__name__+"); committed parent coverage is retained."
                log.event("MODEL WORKER FAILED", error_type=type(exc).__name__)
        log.event("FINISH", status=final_status, error=error)
        cache_updates = {}
        if pipeline is not None:
            try:
                published = pipeline.close()
                if published is not None:
                    manifest = published
            except BackgroundError as exc:
                error = (error+" " if error else "")+"Checkpoint publication failed: "+log.clean(str(exc))
                final_status = "partial" if final_status == "complete" else final_status
                log.event("CHECKPOINT FAILED", phase="overlapped checkpoint publication", reason=str(exc))
        try:
            if recorder is not None:
                manifest = recorder.flush(manifest)
        except BackgroundError as exc:
            pending = recorder.pending_count
            final_status = "partial" if final_status == "complete" else final_status
            error = (error+" " if error else "")+"Some raw source receipts could not be cached: " + log.clean(str(exc))
            cache_updates = {"raw_cache_uncached_reads": manifest.get("raw_cache_uncached_reads", 0)+pending,
                             "raw_cache_count": manifest.get("raw_cache_count", 0)+pending,
                             "raw_cache_gaps": manifest.get("raw_cache_gaps", 0)+pending, "raw_cache_pending": 0}
            log.event("RAW CACHE GAP", phase="final raw source publication", reason=str(exc), uncached_reads=pending)
        if job is not None:
            try:
                final_store = pipeline.publisher if pipeline is not None else store
                manifest = final_store.checkpoint(manifest, job, log.text(), status=final_status, error=error,
                                                  lease="", live_progress=None, **cache_updates)
            except BackgroundError as exc:
                cause = log.clean(str(exc))
                log.event("CHECKPOINT FAILED", phase="final checkpoint publication", reason=cause)
                manifest = {**manifest, "status": "partial", "publication_failed": True,
                            "error": (error+" " if error else "") + "Final checkpoint publication failed: " + cause +
                                     " Last verified remote checkpoint preserved; inspect artifacts and resume it when available."}
                try:
                    store._mutate_manifest(job_id, lambda m: owned(m, status="partial", error=manifest["error"], lease=""))
                except BackgroundError:
                    pass
            print("P.O.P worker: streaming compressed results", flush=True)
            with gzip.open(directory / "results.jsonl.gz", "wt", encoding="utf-8", compresslevel=1) as stream:
                for candidate_json in job.iter_candidate_json():
                    stream.write(log.clean(candidate_json) + "\n")
        else:
            import uuid
            name = "log-" + uuid.uuid4().hex
            try:
                store.save_document(store._job_path(job_id, name), {"text": log.text()})
                manifest = store._mutate_manifest(job_id, lambda m: owned(m, status=final_status, error=error,
                                                        lease="", log=name, **cache_updates))
            except BackgroundError as exc:
                cause = log.clean(str(exc))
                log.event("PUBLICATION FAILED", phase="final log publication", reason=cause)
                manifest = {**manifest, "status": "partial", "publication_failed": True,
                            "error": "Final publication failed: " + cause + " Last verified remote state preserved; inspect artifacts."}
        (directory / "summary.json").write_text(log.clean(json.dumps({k: manifest.get(k) for k in
            ("job_id", "generation", "status", "signature", "summary", "discovery", "error", "raw_cache_count",
             "raw_cache_bytes", "raw_cache_gaps", "raw_cache_uncached_reads")}, default=str, indent=2)), encoding="utf-8")
        if recorder is not None:
            recorder.close()
    return manifest


def run_continuous_job(store, job_id, *, model_workers=0):
    """Continue one logical scan across hosted runner windows without a total deadline."""
    options = {"model_workers": model_workers} if model_workers else {}
    manifest = run_job(store, job_id, handoff_seconds=5.5 * 3600, overlap_checkpoints=True, **options)
    if (manifest.get("status") == "partial" and not manifest.get("publication_failed")
            and manifest.get("checkpoint") and not manifest.get("cancel_requested")
            and manifest.get("error") == "Runner handoff; continuing the saved scan in a fresh worker."):
        try:
            manifest = store.resume(manifest, automatic=True)
        except BackgroundError:
            latest = store.get_manifest(job_id)
            if not latest or not latest.get("cancel_requested"):
                raise
            manifest = latest
    return manifest


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id", required=True)
    args = parser.parse_args()
    try:
        config = BackgroundConfig.from_runtime({})
        if config is None:
            raise BackgroundError("Configure the dedicated P.O.P Actions secrets first.")
        manifest = run_continuous_job(BackgroundStore(config, rate_wait=True, bulk_checkpoint_reads=True,
            page_checkpoint_writes=True, batch_checkpoint_writes=True), args.job_id,
            model_workers=min(4, max(1, os.cpu_count() or 1)))
        print("P.O.P background scan: " + manifest["status"] + ". See sanitized scan.log.txt artifact.")
        return 1 if manifest["status"] == "failed" or manifest.get("publication_failed") else 0
    except Exception as exc:
        directory = Path("pop-output")
        directory.mkdir(parents=True, exist_ok=True)
        ScanLog(directory / "scan.log.txt", ()).event("STARTUP OR PUBLICATION FAILURE", error_type=type(exc).__name__)
        if not (directory / "summary.json").exists():
            (directory / "summary.json").write_text(json.dumps({"status": "failed", "error_type": type(exc).__name__,
                "error": "Configuration or validation failed; no credential details are logged."}), encoding="utf-8")
        print("P.O.P background worker could not start (" + type(exc).__name__ + "). Review dedicated configuration.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
