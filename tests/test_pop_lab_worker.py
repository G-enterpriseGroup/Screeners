"""Headless P.O.P worker tests with genuine broker-shaped synthetic quotes."""
from pathlib import Path
from threading import Event, Thread
import gzip
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from unittest.mock import patch

from scripts.run_pop_lab_scan import CheckpointPipeline, MarketOnlyClient, ScanLog, WorkerStop, _failure_frames, run_job, run_continuous_job
from src.etrade_client import ETradeError
from src.pop_lab_background import BackgroundError
from tests.test_pop_lab_background import Response, fixture, credentials
from tests.test_pop_lab_jobs import BatchClosingClient, SETTINGS


class WorkerTests(unittest.TestCase):
    def test_checkpoint_http_does_not_block_parent_controls_on_separate_session(self):
        from src.pop_lab_jobs import start_job
        store, http = fixture()
        settings = {**SETTINGS, "scan_depth": "Deep"}
        manifest = store.submit(["XSP"], settings, credentials(), "owner")
        job = start_job(["XSP"], settings)
        entered, release, controls_done = Event(), Event(), Event()
        failures = []

        class PublisherSession:
            def request(self, method, url, **kwargs):
                if method == "POST" and url.endswith("/graphql"):
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError("Publisher HTTP was not released")
                    return Response(200)
                return http.request(method, url, **kwargs)

        with patch("src.pop_lab_background.requests.Session", return_value=PublisherSession()):
            publisher = store.fork_for_checkpoint()
        publish = publisher.publish_checkpoint
        working = {"generation": manifest["generation"], "summary": {"evaluated": 23, "qualified": 17}}

        def blocked(*args, **kwargs):
            publisher._api("POST", "/graphql", json={})
            return publish(*args, **kwargs)

        def controls():
            try:
                self.assertEqual(store.get_manifest(manifest["job_id"], revalidate=True)["generation"], manifest["generation"])
                store._mutate_manifest(manifest["job_id"], lambda m: {**m, "raw_cache_count": 7, "live_progress": working})
                store.cancel(manifest)
            except BaseException as exc:
                failures.append(exc)
            finally:
                controls_done.set()

        with patch.object(store, "fork_for_checkpoint", return_value=publisher), \
                patch.object(publisher, "publish_checkpoint", side_effect=blocked):
            pipeline = CheckpointPipeline(store)
            parent = Thread(target=controls)
            try:
                pipeline.start(manifest, job, "safe log", status="running")
                self.assertTrue(entered.wait(3))
                parent.start()
                self.assertTrue(controls_done.wait(1), "Parent GET/heartbeat/cancel waited for publisher HTTP")
                self.assertFalse(release.is_set())
                if failures:
                    raise failures[0]
                self.assertIsNone(pipeline.collect())
                release.set()
                saved = pipeline.collect(wait=True)
                self.assertEqual(saved["raw_cache_count"], 7)
                self.assertEqual(saved["live_progress"], working)
                self.assertTrue(saved["cancel_requested"])
                self.assertEqual(saved["summary"]["evaluated"], 0)
                self.assertEqual(store.get_manifest(manifest["job_id"]), saved)
                self.assertIsNot(publisher.http, store.http)
                self.assertIsNot(publisher._http_gate, store._http_gate)
            finally:
                release.set()
                if parent.ident is not None:
                    parent.join(5)
                pipeline.close()

    def test_modeling_advances_while_immutable_checkpoint_upload_is_blocked(self):
        from src.pop_lab_background import _canonical
        from src.pop_lab_jobs import start_job
        store,http=fixture()
        settings={**SETTINGS,"scan_depth":"Deep"}
        manifest=store.submit(["XSP"],settings,credentials(),"owner")
        job=start_job(["XSP"],settings)
        raw=BatchClosingClient(expiries=self.expiries,dense=True)
        job.advance(raw,max_reads=3,max_models=20,seconds=1)
        before=job.summary()
        entered,release=Event(),Event()
        publisher=store.fork_for_checkpoint(session=http)
        publish=publisher.publish_checkpoint
        def delayed(*args,**kwargs):
            entered.set()
            if not release.wait(10):
                raise AssertionError("Upload was not released")
            return publish(*args,**kwargs)
        with patch.object(store,"fork_for_checkpoint",return_value=publisher), \
                patch.object(publisher,"publish_checkpoint",side_effect=delayed):
            pipeline=CheckpointPipeline(store)
            try:
                pipeline.start(manifest,job,"safe log",status="running")
                self.assertTrue(entered.wait(3))
                after=job.advance(raw,max_reads=3,max_models=2000,seconds=1)
                self.assertGreater(after["attempted"],before["attempted"])
                self.assertIsNone(pipeline.collect())
                release.set()
                saved=pipeline.collect(wait=True)
                restored=store.restore_job(saved)
                import json
                self.assertEqual(saved["summary"],json.loads(_canonical(before)))
                self.assertEqual(restored.summary(),before)
                self.assertEqual(job.summary(),after)
                self.assertNotEqual(saved["summary"],job.summary())
            finally:
                release.set()
                pipeline.close()

    def test_pipeline_failure_preserves_the_previous_verified_checkpoint(self):
        from src.pop_lab_jobs import start_job
        store,http=fixture()
        settings={**SETTINGS,"scan_depth":"Deep"}
        manifest=store.submit(["XSP"],settings,credentials(),"owner")
        job=start_job(["XSP"],settings)
        saved=store.checkpoint(manifest,job,"original",status="running")
        publisher=store.fork_for_checkpoint(session=http)
        with patch.object(store,"fork_for_checkpoint",return_value=publisher), \
                patch.object(publisher,"publish_checkpoint",side_effect=RuntimeError("private detail")):
            pipeline=CheckpointPipeline(store)
            try:
                pipeline.start(saved,job,"safe log",status="running")
                with self.assertRaisesRegex(BackgroundError,"publisher failed \\(RuntimeError\\)") as error:
                    pipeline.collect(wait=True)
                self.assertNotIn("private detail",str(error.exception))
                self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"],saved["checkpoint"])
            finally:
                pipeline.close()

    def test_pipeline_adopts_verified_page_state_before_final_current_save(self):
        from tests.test_pop_lab_background import PageCheckpointTests
        case = PageCheckpointTests(); case.setUp()
        self.addCleanup(case.doCleanups)
        store, saved, job, _ = case.page_source()
        case.advance_captured(job)
        first = case.oracle(job)
        publisher = store.fork_for_checkpoint(session=case.http)
        case.keep_state(publisher)
        with patch.object(store, "fork_for_checkpoint", return_value=publisher):
            pipeline = CheckpointPipeline(store)
            try:
                pipeline.start(saved, job, "immutable page capture", status="running")
                case.advance_captured(job)
                current = case.oracle(job)
                published = pipeline.collect(wait=True)
                case.keep_state(publisher); case.keep_state(store)
                self.assertEqual(published["summary"], first["summary"])
                self.assertGreater(current["summary"]["qualified"], published["summary"]["qualified"])
                self.assertEqual(store._page_checkpoint_state.checkpoint, published["checkpoint"])
                self.assertIs(store._page_checkpoint_state, publisher._page_checkpoint_state)
                self.assertEqual(store._page_checkpoint_state.hashes, publisher._page_checkpoint_state.hashes)
                first_descriptor = case.page_descriptor(store, published)
                final, final_descriptor = case.page_save(store, published, job, "final current page save")
                self.assertEqual(final_descriptor["base"], first_descriptor["base"])
                reader = case.page_store()
                case.assert_restored_exact(reader, final, current, final_descriptor)
                case.keep_state(reader)
            finally:
                pipeline.close()

    def assert_successful_publication_survives_optional_main_cache_adoption_failure(self, failure):
        import io
        from contextlib import redirect_stdout
        from tests.test_pop_lab_background import PageCheckpointTests
        case = PageCheckpointTests(); case.setUp()
        self.addCleanup(case.doCleanups)
        store, saved, job, _ = case.page_source()
        original = case.keep_state(store)
        publisher = store.fork_for_checkpoint(session=case.http)
        case.keep_state(publisher)
        output = io.StringIO()
        before = len(case.http.put_paths)
        with patch.object(store, "fork_for_checkpoint", return_value=publisher), \
             patch.object(store, "_adopt_page_checkpoint_state", side_effect=failure), \
             redirect_stdout(output):
            pipeline = CheckpointPipeline(store)
            try:
                for _ in range(2):
                    case.advance_captured(job)
                    pipeline.start(saved, job, "verified publication", status="running")
                    saved = pipeline.collect(wait=True)
                    self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])
                    self.assertEqual(publisher._page_checkpoint_state.checkpoint, saved["checkpoint"])
                    self.assertTrue(publisher._page_checkpoint_state.path.is_file())
                    self.assertIs(store._page_checkpoint_state, original)
                    self.assertIsNone(pipeline.future)
                    case.keep_state(publisher)
                case.advance_captured(job)
                expected = case.oracle(job)
                final, descriptor = case.page_save(pipeline.publisher, saved, job, "final current snapshot")
                reader = case.page_store()
                case.assert_restored_exact(reader, final, expected, descriptor)
                case.keep_state(reader)
            finally:
                pipeline.close()
        self.assertNotIn("private-cache-copy-detail", output.getvalue())
        self.assertFalse(any("/checkpoints/chunks/" in path or "/checkpoints/bundles/" in path
                             for path in case.http.put_paths[before:]))

    def test_successful_publication_survives_optional_main_cache_adoption_failure(self):
        self.assert_successful_publication_survives_optional_main_cache_adoption_failure(
            BackgroundError("private-cache-copy-detail"))

    def test_successful_publication_survives_oserror_during_optional_cache_adoption(self):
        self.assert_successful_publication_survives_optional_main_cache_adoption_failure(
            OSError("private-cache-copy-detail"))

    def test_collect_adopts_verified_immutable_state_without_copy_io(self):
        from tests.test_pop_lab_background import PageCheckpointTests
        case = PageCheckpointTests(); case.setUp()
        self.addCleanup(case.doCleanups)
        store, saved, job, _ = case.page_source()
        case.advance_captured(job)
        publisher = store.fork_for_checkpoint(session=case.http)
        case.keep_state(publisher)
        with patch.object(store, "fork_for_checkpoint", return_value=publisher):
            pipeline = CheckpointPipeline(store)
            try:
                pipeline.start(saved, job, "verified before optional adoption", status="running")
                expected = pipeline.future.result(timeout=5)
                with patch.object(store, "_copy_page_checkpoint_state", side_effect=BackgroundError("no metadata-copy space")) as copy:
                    published = pipeline.collect(wait=True)
                self.assertEqual(published, expected)
                copy.assert_not_called()
                self.assertIs(store._page_checkpoint_state, publisher._page_checkpoint_state)
                case.keep_state(store); case.keep_state(publisher)
            finally:
                pipeline.close()

    def test_real_worker_overlaps_checkpoints_and_finishes_every_qualifier(self):
        store,http=fixture()
        settings={**SETTINGS,"scan_depth":"Quick"}
        manifest=store.submit(["XSP","MRUT"],settings,credentials(),"owner")
        publisher=store.fork_for_checkpoint(session=http)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(store,"fork_for_checkpoint",return_value=publisher), \
                patch("scripts.run_pop_lab_scan.time.sleep"):
            done=run_job(store,manifest["job_id"],output_dir=directory,overlap_checkpoints=True,
                         checkpoint_seconds=0,client_factory=lambda *a:BatchClosingClient(expiries=self.expiries))
            self.assertEqual(done["status"],"complete")
            self.assertEqual(done["summary"]["quick_checked"],2)
            restored=store.restore_job(done)
            self.assertEqual(restored.result_count(),done["summary"]["qualified"])
            self.assertIsNone(done["live_progress"])
            import json
            from src.pop_lab_jobs import _encode
            with gzip.open(Path(directory)/"results.jsonl.gz","rt") as stream:
                self.assertEqual([json.loads(line) for line in stream],[_encode(row) for row in restored.query()])

    def test_cancel_during_blocked_upload_saves_all_new_work_and_joins_publisher(self):
        from src.pop_lab_jobs import ScanJob,start_job
        store,http=fixture()
        settings={**SETTINGS,"scan_depth":"Deep"}
        manifest=store.submit(["XSP"],settings,credentials(),"owner")
        raw=BatchClosingClient(expiries=self.expiries,dense=True)
        seed=start_job(["XSP"],settings)
        seed.advance(raw,max_reads=3,max_models=20,seconds=1)
        store.checkpoint(manifest,seed,"seed",status="queued")
        publisher=store.fork_for_checkpoint(session=http)
        publish=publisher.publish_checkpoint
        advance=ScanJob.advance
        entered,release=Event(),Event()
        work=[]
        def blocked(*args,**kwargs):
            entered.set()
            if not release.wait(10):
                raise AssertionError("Upload was not released after cancellation")
            return publish(*args,**kwargs)
        def step(current,client,**kwargs):
            if work:
                self.assertTrue(entered.wait(3))
            result=advance(current,client,**{**kwargs,"max_models":20})
            work.append(result)
            if len(work)==2:
                store.cancel(store.get_manifest(manifest["job_id"]))
                release.set()
            elif len(work)>2:
                raise AssertionError("Worker continued modeling after cancellation")
            return result
        instant=[0.]
        def clock():
            instant[0]+=6
            return instant[0]
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(store,"fork_for_checkpoint",return_value=publisher), \
                patch.object(publisher,"publish_checkpoint",side_effect=blocked), \
                patch.object(ScanJob,"advance",autospec=True,side_effect=step), \
                patch("scripts.run_pop_lab_scan.time.sleep"):
            try:
                done=run_job(store,manifest["job_id"],output_dir=directory,overlap_checkpoints=True,
                             checkpoint_seconds=0,clock=clock,client_factory=lambda *a:raw)
            finally:
                release.set()
        self.assertEqual(done["status"],"cancelled")
        self.assertTrue(done["cancel_requested"])
        self.assertEqual(len(work),2)
        self.assertGreater(work[1]["attempted"],work[0]["attempted"])
        restored=store.restore_job(done)
        self.assertEqual(restored.summary(),work[-1])
        self.assertEqual(restored.result_count(),done["summary"]["qualified"])
        self.assertEqual(store.get_manifest(manifest["job_id"])["status"],"cancelled")
        self.assertIsNone(done["live_progress"])

    def test_pending_checkpoint_preserves_new_source_counters_live_progress_and_cancel(self):
        from src.pop_lab_jobs import start_job
        store,http=fixture()
        settings={**SETTINGS,"scan_depth":"Deep"}
        manifest=store.submit(["XSP"],settings,credentials(),"owner")
        job=start_job(["XSP"],settings)
        publisher=store.fork_for_checkpoint(session=http)
        publish=publisher.publish_checkpoint
        entered,release=Event(),Event()
        def blocked(*args,**kwargs):
            entered.set()
            if not release.wait(10):
                raise AssertionError("Upload was not released after manifest update")
            return publish(*args,**kwargs)
        working={"generation":manifest["generation"],"summary":{"evaluated":23,"qualified":17}}
        with patch.object(store,"fork_for_checkpoint",return_value=publisher), \
                patch.object(publisher,"publish_checkpoint",side_effect=blocked):
            pipeline=CheckpointPipeline(store)
            try:
                pipeline.start(manifest,job,"safe log",status="running")
                self.assertTrue(entered.wait(3))
                store._mutate_manifest(manifest["job_id"],lambda m:{**m,"raw_cache_count":7,
                    "raw_cache_pending":3,"live_progress":working,"cancel_requested":True})
                release.set()
                saved=pipeline.collect(wait=True)
                self.assertEqual(saved["raw_cache_count"],7)
                self.assertEqual(saved["raw_cache_pending"],3)
                self.assertEqual(saved["live_progress"],working)
                self.assertTrue(saved["cancel_requested"])
                self.assertEqual(saved["summary"]["evaluated"],0)
                self.assertEqual(store.get_manifest(manifest["job_id"]),saved)
            finally:
                release.set()
                pipeline.close()

    def test_default_worker_continues_beyond_former_90_minute_stop(self):
        _, elapsed, summary = self._slow_publications(publication_seconds=0, steps=70)
        self.assertGreater(elapsed,5400)
        self.assertEqual(summary["state"],"COMPLETE")

    def test_hosted_handoff_continues_only_verified_runtime_checkpoint(self):
        from unittest.mock import Mock
        store = Mock()
        saved = {"job_id":"same-logical-scan", "status":"partial", "checkpoint":"verified",
                 "error":"Runner handoff; continuing the saved scan in a fresh worker."}
        queued = {**saved, "generation":2, "status":"queued"}
        store.resume.return_value = queued
        with patch("scripts.run_pop_lab_scan.run_job", return_value=saved) as worker:
            self.assertEqual(run_continuous_job(store, saved["job_id"]), queued)
            worker.assert_called_once_with(store, saved["job_id"], handoff_seconds=19800, overlap_checkpoints=True)
        store.resume.assert_called_once_with(saved, automatic=True)
        for update in ({"status":"complete"}, {"publication_failed":True}, {"checkpoint":None},
                       {"cancel_requested":True}, {"error":"Broker rate limit reached"},
                       {"error":"E*TRADE authorization expired"}):
            with self.subTest(update=update), patch("scripts.run_pop_lab_scan.run_job", return_value={**saved, **update}):
                store.resume.reset_mock()
                run_continuous_job(store, saved["job_id"])
                store.resume.assert_not_called()

    def setUp(self):
        # Fixtures are local workers even when the suite itself runs in CI.
        environment = patch.dict("os.environ", {"GITHUB_RUN_ID": "local-test-worker"})
        environment.start()
        self.addCleanup(environment.stop)
        today = datetime.now(timezone.utc).date()
        self.expiries = (today + timedelta(days=4), today + timedelta(days=11))

    def _checkpoint_publications(self, timeline, *, resumed=False, checkpoint_seconds=60):
        store, _ = fixture()
        manifest = store.submit(["XSP"], {**SETTINGS, "scan_depth": "Quick"}, credentials(), "owner")
        if resumed:
            manifest = store._mutate_manifest(manifest["job_id"], lambda value: {**value, "checkpoint": "existing-verified-checkpoint"})
        instant, publications = [0.], []
        class ProgressJob:
            def __init__(self): self.index = 0; self.current = {}
            def set_paused(self, value): pass
            def advance(self, client, **kwargs):
                at, fields = timeline[self.index]; self.index += 1; instant[0] = at
                self.current = {"state": "RUNNING", "requested": 1, "prepared": 0, "qualified": 0,
                                "quick_checked": 0, "done": 0, **fields}
                return self.current
            def summary(self): return self.current
            def query(self, **kwargs): return []
            iter_candidate_json = query
        job = ProgressJob()
        def checkpoint(current, supplied_job, text, **updates):
            self.assertIs(supplied_job, job)
            publications.append((instant[0], updates["status"], dict(job.current)))
            return {**current, **updates, "checkpoint": "verified-progress", "summary": dict(job.current)}
        raw = BatchClosingClient(expiries=self.expiries)
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(store, "restore_job", return_value=job if resumed else None), \
             patch.object(store, "checkpoint", side_effect=checkpoint), \
             patch("scripts.run_pop_lab_scan.resolve_scan_universe", return_value={"symbols": ["XSP"]}), \
             patch("scripts.run_pop_lab_scan.start_job", return_value=job):
            result = run_job(store, manifest["job_id"], output_dir=directory,
                             client_factory=lambda *a: raw, clock=lambda: instant[0],
                             checkpoint_seconds=checkpoint_seconds)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(raw.calls, [])
        return publications

    def test_first_match_publishes_early_then_keeps_normal_checkpoint_cadence(self):
        publications = self._checkpoint_publications([(1., {"qualified": 1}), (2., {"qualified": 1}),
            (62., {"qualified": 1}), (63., {"state": "COMPLETE", "qualified": 1})])
        self.assertEqual([(time, status) for time, status, _ in publications], [(1., "running"), (62., "running"), (63., "complete")])
        self.assertEqual(publications[0][2]["qualified"], 1)

    def test_first_checked_ticker_publishes_even_when_no_trade_qualifies(self):
        publications = self._checkpoint_publications([(2., {"quick_checked": 1}), (3., {"quick_checked": 1}),
            (4., {"state": "COMPLETE", "quick_checked": 1})])
        self.assertEqual([(time, status) for time, status, _ in publications], [(2., "running"), (4., "complete")])
        self.assertEqual(publications[0][2]["qualified"], 0)

    def test_preparation_progress_has_short_initial_wait_without_repeated_writes(self):
        publications = self._checkpoint_publications([(2., {"prepared": 1}), (10., {"prepared": 1}),
            (11., {"prepared": 1}), (12., {"state": "COMPLETE", "prepared": 1})])
        self.assertEqual([(time, status) for time, status, _ in publications], [(10., "running"), (12., "complete")])

    def test_resumed_checkpoint_uses_normal_cadence_instead_of_republishing_first_match(self):
        publications = self._checkpoint_publications([(1., {"qualified": 1}),
            (2., {"state": "COMPLETE", "qualified": 1})], resumed=True)
        self.assertEqual([(time, status) for time, status, _ in publications], [(2., "complete")])

    def _slow_publications(self, *, checkpoint_seconds=None, publication_seconds=400, steps=12):
        store, _ = fixture()
        manifest = store.submit(["XSP"], {**SETTINGS, "scan_depth": "Deep"}, credentials(), "owner")
        instant, publications = [0.], []
        class ProgressJob:
            index = 0
            def set_paused(self, value): pass
            def advance(self, client, **kwargs):
                self.index += 1
                instant[0] += 100
                return self.summary()
            def summary(self):
                return {"state": "COMPLETE" if self.index == steps else "RUNNING", "requested": 1,
                        "prepared": 1, "done": int(self.index == steps), "qualified": 1,
                        "attempted": self.index*2000, "evaluated": self.index*100}
            def query(self, **kwargs): return []
            iter_candidate_json = query
        job = ProgressJob()
        def publish(current, supplied_job, text, **updates):
            publications.append((instant[0], updates["status"], dict(job.summary())))
            instant[0] += publication_seconds
            return {**current, **updates, "checkpoint": "verified-progress", "summary": job.summary()}
        raw = BatchClosingClient(expiries=self.expiries)
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(store, "restore_job", return_value=job), \
             patch.object(store, "checkpoint", side_effect=publish):
            result = run_job(store, manifest["job_id"], output_dir=directory,
                client_factory=lambda *a: raw, clock=lambda: instant[0], checkpoint_seconds=checkpoint_seconds)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(job.index, steps)
        self.assertEqual(raw.calls, [])
        return publications, instant[0], result["summary"]

    def test_adaptive_slow_publications_reduce_blocking_io_without_losing_work(self):
        adaptive, adaptive_seconds, adaptive_summary = self._slow_publications()
        fixed, fixed_seconds, fixed_summary = self._slow_publications(checkpoint_seconds=60)
        self.assertEqual([(at, status) for at, status, _ in adaptive],
                         [(100., "running"), (1300., "running"), (2000., "complete")])
        self.assertEqual(len(fixed), 12)
        self.assertEqual(len(adaptive), 3)
        self.assertEqual(adaptive_summary, fixed_summary)
        self.assertEqual((adaptive_seconds, fixed_seconds), (2400., 6000.))
        self.assertEqual(adaptive[0][2]["qualified"], 1)

    def test_adaptive_active_interval_has_five_and_fifteen_minute_bounds(self):
        for duration, active_interval, steps in ((0, 300, 5), (200, 400, 6), (600, 900, 11)):
            with self.subTest(duration=duration):
                publications, _, _ = self._slow_publications(publication_seconds=duration, steps=steps)
                first, second = publications[:2]
                self.assertEqual(second[0]-(first[0]+duration), active_interval)
                self.assertEqual(second[1], "running")

    def test_first_match_after_preparation_checkpoint_is_immediate_with_adaptive_cadence(self):
        publications = self._checkpoint_publications([(10., {"prepared": 1}),
            (11., {"prepared": 1, "qualified": 1}), (12., {"prepared": 1, "qualified": 1}),
            (13., {"state": "COMPLETE", "prepared": 1, "qualified": 1})], checkpoint_seconds=None)
        self.assertEqual([(at, status) for at, status, _ in publications],
                         [(10., "running"), (11., "running"), (13., "complete")])

    def test_raw_spool_flushes_before_full_checkpoint_without_losing_receipts(self):
        import base64
        import random
        from scripts.run_pop_lab_scan import RawMarketRecorder
        store, _ = fixture()
        manifest = store.submit(["XSP"], {**SETTINGS, "scan_depth": "Deep"}, credentials(), "owner")
        instant, recorder_instances, publications = [0.], [], []
        class SmallRecorder(RawMarketRecorder):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs, spool_bytes=64*1024)
                self.maximum_spool = 0
                self.flush_sizes = []
                recorder_instances.append(self)
            def record(self, *args, **kwargs):
                super().record(*args, **kwargs)
                self.maximum_spool = max(self.maximum_spool, self.spool_size)
            def flush(self, current):
                if self.pending_count:
                    self.flush_sizes.append(self.pending_count)
                return super().flush(current)
        class Raw:
            calls = 0
            def get_quote(self, symbol):
                self.calls += 1
                return {"symbol": symbol, "payload": base64.b64encode(
                    random.Random(self.calls).randbytes(16*1024)).decode()}
        raw = Raw()
        class ProgressJob:
            index = 0
            def set_paused(self, value): pass
            def advance(self, client, **kwargs):
                self.index += 1
                for _ in range(3):
                    client.get_quote("XSP")
                    instant[0] += 1
                return self.summary()
            def summary(self):
                return {"state": "COMPLETE" if self.index == 2 else "RUNNING", "requested": 1,
                        "prepared": 1, "done": 0, "qualified": 0}
            def query(self, **kwargs): return []
            iter_candidate_json = query
        job = ProgressJob()
        def publish(current, supplied_job, text, **updates):
            publications.append(updates["status"])
            return {**current, **updates, "checkpoint": "verified-final", "summary": job.summary()}
        original_client = MarketOnlyClient
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(store, "restore_job", return_value=job), \
             patch.object(store, "checkpoint", side_effect=publish), \
             patch("scripts.run_pop_lab_scan.RawMarketRecorder", SmallRecorder), \
             patch("scripts.run_pop_lab_scan.MarketOnlyClient", side_effect=lambda *a, **k:
                   original_client(*a, **k, sleep=lambda _: None)):
            done = run_job(store, manifest["job_id"], output_dir=directory,
                           client_factory=lambda *a: raw, clock=lambda: instant[0])
        recorder = recorder_instances[0]
        self.assertEqual(publications, ["complete"])
        self.assertEqual((raw.calls, done["raw_cache_count"], done["raw_cache_gaps"]), (6, 6, 0))
        self.assertEqual(recorder.flush_sizes, [2, 2, 2])
        self.assertLess(recorder.maximum_spool, recorder.spool_limit)
        self.assertEqual(len(list(store.source_backlog(done))), 6)

    def test_checkpoint_publication_preserves_specific_sanitized_cause_and_stage(self):
        import json
        for periodic in (False, True):
            with self.subTest(periodic=periodic):
                store, _ = fixture()
                private = credentials()
                manifest = store.submit(["XSP"], {**SETTINGS, "scan_depth": "Quick"}, private, "owner")
                saved = "checkpoint-" + "a"*32
                manifest = store._mutate_manifest(manifest["job_id"], lambda value: {**value, "checkpoint": saved})
                class ProgressJob:
                    def set_paused(self, value): pass
                    def advance(self, client, **kwargs): return self.summary()
                    def summary(self): return {"state": "RUNNING" if periodic else "COMPLETE", "requested": 1, "done": 1}
                    def query(self, **kwargs): return []
                    iter_candidate_json = query
                cause = "GitHub background request was denied (HTTP 403; cause unknown); request_id=ABCD:1234 " + private["oauth_token"]
                with tempfile.TemporaryDirectory() as directory, \
                     patch.object(store, "restore_job", return_value=ProgressJob()), \
                     patch.object(store, "checkpoint", side_effect=BackgroundError(cause)):
                    done = run_job(store, manifest["job_id"], output_dir=directory,
                                   client_factory=lambda *a: BatchClosingClient(expiries=self.expiries), checkpoint_seconds=0)
                    text = (Path(directory)/"scan.log.txt").read_text()
                    events = [json.loads(line) for line in text.splitlines()]
                    final = next(row for row in events if row["stage"] == "CHECKPOINT FAILED")
                    self.assertEqual(final["phase"], "final checkpoint publication")
                    self.assertIn("request_id=ABCD:1234", final["reason"])
                    if periodic:
                        failed = next(row for row in events if row["stage"] == "FAILED")
                        self.assertEqual(failed["phase"], "checkpoint publication")
                        self.assertIn("cause unknown", failed["reason"])
                    self.assertTrue(done["publication_failed"])
                    self.assertEqual((done["status"], done["checkpoint"]), ("partial", saved))
                    self.assertIn("HTTP 403; cause unknown", done["error"])
                    self.assertIn("ABCD:1234", json.loads((Path(directory)/"summary.json").read_text())["error"])
                    self.assertEqual(store.get_manifest(done["job_id"])["checkpoint"], saved)
                    self.assertNotIn(private["oauth_token"], text + done["error"] + store.get_manifest(done["job_id"])["error"])

    def test_main_enables_rate_wait_only_for_the_headless_worker_store(self):
        from scripts.run_pop_lab_scan import main
        store, _ = fixture()
        with patch("scripts.run_pop_lab_scan.BackgroundConfig.from_runtime", return_value=store.config), \
             patch("scripts.run_pop_lab_scan.BackgroundStore", return_value=store) as constructor, \
             patch("scripts.run_pop_lab_scan.run_job", return_value={"status": "complete"}), \
             patch("sys.argv", ["run_pop_lab_scan.py", "--job-id", "a"*32]):
            self.assertEqual(main(), 0)
        constructor.assert_called_once_with(store.config, rate_wait=True, bulk_checkpoint_reads=True,
                                            page_checkpoint_writes=True, batch_checkpoint_writes=True)
        self.assertFalse(store.rate_wait)
        self.assertFalse(store.bulk_checkpoint_reads)
        self.assertFalse(store.page_checkpoint_writes)
        self.assertFalse(store.batch_checkpoint_writes)

    def test_market_wrapper_only_reads_and_paces_calls(self):
        class Raw:
            def get_quote(self, symbol):
                return {"symbol": symbol}
        sleeps = []
        clock = iter((0, 0, .1, .4))
        client = MarketOnlyClient(Raw(), clock=lambda: next(clock), sleep=sleeps.append, interval=.4)
        self.assertEqual(client.get_quote("XSP"), {"symbol": "XSP"})
        client.get_quote("MRUT")
        self.assertAlmostEqual(sleeps[0], .3)
        for method in ("preview_order", "place_order", "cancel_order", "list_accounts"):
            self.assertFalse(hasattr(client, method))
        with self.assertRaises(Exception):
            client._get("/v1/accounts/list")
        with self.assertRaises(Exception):
            client.get_quote("XSP/../../accounts")

    def test_worker_quote_requests_include_earnings_without_an_extra_read(self):
        class Raw:
            calls = []
            def _get(self, path, params):
                self.calls.append((path, params))
                return {"quotes": True}
        raw = Raw()
        client = MarketOnlyClient(raw)
        self.assertEqual(client.get_quote("AAPL,MSFT"), {"quotes": True})
        self.assertEqual(raw.calls, [("/v1/market/quote/AAPL,MSFT",
                                    {"detailFlag": "ALL", "requireEarningsDate": "true"})])

    def test_rejected_authorization_stops_without_false_per_symbol_failures(self):
        store, _ = fixture()
        manifest = store.submit(["XSP", "MRUT"], {**SETTINGS, "scan_depth": "Quick"}, credentials(), "owner")
        class Rejected(BatchClosingClient):
            def get_quote(self, symbol, force_refresh=False):
                self.calls.append(("rejected", symbol))
                raise ETradeError("E*TRADE rejected the token. secret body must not escape")
        raw = Rejected(expiries=self.expiries)
        with tempfile.TemporaryDirectory() as directory:
            done = run_job(store, manifest["job_id"], output_dir=directory, client_factory=lambda *a: raw)
            self.assertEqual(done["status"], "partial")
            self.assertEqual(done["summary"].get("failed", 0) + done["summary"].get("tickers_failed", 0), 0)
            self.assertEqual(len(raw.calls), 1)
            self.assertNotIn("secret body", (Path(directory)/"scan.log.txt").read_text())
            receipts = list(store.source_backlog(done))
            self.assertEqual((done["raw_cache_count"], done["raw_cache_gaps"]), (1, 1))
            self.assertEqual(receipts[0]["error_type"], "ETradeError")
            self.assertNotIn("response", receipts[0])
            with self.assertRaisesRegex(BackgroundError, "Reconnect"):
                store.resume(done)

    def test_old_queued_actions_run_cannot_claim_new_generation(self):
        store, http = fixture()
        http.dispatch_status, http.dispatch_payload = 200, {"workflow_run_id": 123}
        manifest = store.submit(["XSP"], {**SETTINGS, "scan_depth": "Quick"}, credentials(), "owner")
        stopped = store.cancel(manifest)
        http.dispatch_payload = {"workflow_run_id": 124}
        resumed = store.resume(stopped)
        raw = BatchClosingClient(expiries=self.expiries)
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"GITHUB_RUN_ID": "123"}):
            skipped = run_job(store, resumed["job_id"], output_dir=directory, client_factory=lambda *a: raw)
        self.assertEqual((skipped["generation"], skipped["status"]), (2, "queued"))
        self.assertEqual(raw.calls, [])
        self.assertEqual(store.get_manifest(resumed["job_id"])["lease"], "")

    def test_headless_completion_artifacts_source_labels_and_restore(self):
        store, http = fixture()
        secrets = credentials()
        settings = {**SETTINGS, "scan_depth": "Quick", "universe_mode": "Selected watchlist"}
        manifest = store.submit(["XSP", "MRUT"], settings, secrets, "owner")
        raw = BatchClosingClient(expiries=self.expiries)
        with tempfile.TemporaryDirectory() as directory, patch("scripts.run_pop_lab_scan.time.sleep"):
            done = run_job(store, manifest["job_id"], output_dir=directory, client_factory=lambda *a: raw)
            self.assertEqual(done["status"], "complete")
            self.assertEqual(done["summary"]["quick_checked"], 2)
            self.assertEqual(done["summary"]["deferred"], 2)
            text = "".join(gzip.open(path,"rt").read() if path.suffix == ".gz" else path.read_text() for path in Path(directory).iterdir())
            for secret in (secrets["consumer_secret"], secrets["oauth_token"], store.config.runner_key, store.config.github_token):
                self.assertNotIn(secret, text)
            self.assertIn("research_only", text)
            self.assertTrue((Path(directory)/"scan.log.txt").exists())
            restored = store.restore_job(done)
            import json
            from src.pop_lab_jobs import _encode
            with gzip.open(Path(directory)/"results.jsonl.gz","rt") as stream:
                exported = [json.loads(line) for line in stream]
            expected = [_encode(row) for offset in range(0,restored.result_count(),100) for row in restored.query(offset=offset)]
            self.assertEqual(exported,expected)
            self.assertTrue(all(c.research_only for c in restored.query()))
            self.assertEqual(restored.result_count(), done["summary"]["qualified"])
            receipts = list(store.source_backlog(done))
            self.assertEqual(done["raw_cache_count"], len(raw.calls))
            self.assertEqual(done["raw_cache_gaps"], 0)
            self.assertEqual({r["operation"] for r in receipts}, {"quote", "expirations", "chain"})

    def test_budget_and_cancellation_are_checked_before_discovery_reads(self):
        store, _ = fixture()
        manifest = store.submit(["XSP"], {**SETTINGS, "scan_depth": "Quick"}, credentials(), "owner")
        raw = BatchClosingClient(expiries=self.expiries)
        with tempfile.TemporaryDirectory() as directory:
            stopped = run_job(store, manifest["job_id"], output_dir=directory, budget_seconds=0,
                              client_factory=lambda *a: raw)
            self.assertEqual(stopped["status"], "partial")
            self.assertEqual(raw.calls, [])
            self.assertTrue((Path(directory)/"scan.log.txt").exists())
        cancelled = store.resume(stopped)
        cancelled = store.cancel(cancelled)
        with tempfile.TemporaryDirectory() as directory:
            skipped = run_job(store, cancelled["job_id"], output_dir=directory, client_factory=lambda *a: raw)
            self.assertEqual(skipped["status"], "cancelled")
            self.assertEqual(raw.calls, [])

    def test_log_redacts_known_secret_even_in_exception_text(self):
        with tempfile.TemporaryDirectory() as directory:
            log = ScanLog(Path(directory)/"scan.log.txt", ["private-oauth"])
            log.event("failure", message="broker echoed private-oauth")
            self.assertNotIn("private-oauth", log.text())
            self.assertIn("[REDACTED]", log.text())

    def test_unexpected_scan_failure_logs_locations_without_error_text_or_locals(self):
        import json
        from src.pop_lab_jobs import start_job
        store, _ = fixture()
        manifest = store.submit(["XSP"], {**SETTINGS, "scan_depth": "Quick"}, credentials(), "owner")
        job = start_job(["XSP"], {**SETTINGS, "scan_depth": "Quick"})
        def broken_advance(client, **kwargs):
            unknown_private_value = "unregistered-private-value"
            raise TypeError(unknown_private_value)
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(store, "restore_job", return_value=job), \
             patch.object(type(job), "advance", side_effect=broken_advance):
            done = run_job(store, manifest["job_id"], output_dir=directory,
                           client_factory=lambda *a: BatchClosingClient(expiries=self.expiries))
            text = (Path(directory)/"scan.log.txt").read_text()
        failure = next(json.loads(line) for line in text.splitlines()
                       if json.loads(line)["stage"] == "FAILED")
        self.assertEqual(done["status"], "failed")
        self.assertTrue(done["checkpoint"])
        self.assertEqual(failure["phase"], "scan")
        self.assertIn("TypeError", failure["reason"])
        self.assertEqual(failure["frames"][-1]["function"], "broken_advance")
        self.assertEqual(failure["frames"][-1]["file"], "tests/test_pop_lab_worker.py")
        self.assertTrue(all(set(frame) == {"file", "line", "function"}
                            and isinstance(frame["line"], int) for frame in failure["frames"]))
        self.assertNotIn("unregistered-private-value", text + done["error"])
        self.assertNotIn(str(Path.home()), text)

    def test_failure_locations_exclude_external_dynamic_frames(self):
        namespace = {}
        exec(compile("def external():\n raise TypeError('unlogged-private-value')", "/outside/private-path.py", "exec"), namespace)
        try:
            namespace["external"]()
        except TypeError as exc:
            frames = _failure_frames(exc.__traceback__)
        self.assertTrue(frames)
        self.assertTrue(all("outside" not in frame["file"] for frame in frames))
        self.assertEqual(frames[-1]["function"], "test_failure_locations_exclude_external_dynamic_frames")

    def test_cancellation_during_discovery_and_before_chain_is_not_source_failure(self):
        for during in ("discovery", "chain"):
            store, _ = fixture()
            settings = {**SETTINGS, "scan_depth": "Quick"}
            manifest = store.submit(["XSP"], settings, credentials(), "owner")
            class CancellingClient(BatchClosingClient):
                def get_option_expirations(self, symbol, force_refresh=False):
                    value = super().get_option_expirations(symbol, force_refresh)
                    if during == "chain":
                        store.cancel(store.get_manifest(manifest["job_id"]))
                    return value
            raw = CancellingClient(expiries=self.expiries)
            ticks = iter(range(0, 10000, 8))
            original = MarketOnlyClient
            def quick_client(client, **kwargs):
                return original(client, sleep=lambda _: None, **kwargs)
            def discovery(client, symbols, *args, **kwargs):
                if during == "discovery":
                    client.get_quote("XSP")
                    store.cancel(store.get_manifest(manifest["job_id"]))
                    client.get_quote("MRUT")
                return {"symbols": symbols, "rows": [], "warnings": []}
            with tempfile.TemporaryDirectory() as directory, \
                 patch("scripts.run_pop_lab_scan.MarketOnlyClient", side_effect=quick_client), \
                 patch("scripts.run_pop_lab_scan.resolve_scan_universe", side_effect=discovery):
                done = run_job(store, manifest["job_id"], output_dir=directory,
                               client_factory=lambda *a: raw, clock=lambda: next(ticks))
            self.assertEqual(done["status"], "cancelled", during)
            self.assertEqual(done["summary"].get("failed", 0), 0)
            self.assertFalse(any(call[0] == "chain" for call in raw.calls))
            self.assertEqual(done["raw_cache_count"], len(raw.calls))
            self.assertEqual(len(list(store.source_backlog(done))), len(raw.calls))

    def test_publication_failure_is_explicit_partial_and_artifacts_are_still_written(self):
        store, _ = fixture()
        manifest = store.submit(["XSP"], {**SETTINGS, "scan_depth": "Quick"}, credentials(), "owner")
        raw = BatchClosingClient(expiries=self.expiries)
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(store, "checkpoint", side_effect=BackgroundError("storage size budget")):
            done = run_job(store, manifest["job_id"], output_dir=directory, client_factory=lambda *a: raw)
            self.assertEqual(done["status"], "partial")
            self.assertTrue(done["publication_failed"])
            self.assertTrue((Path(directory)/"scan.log.txt").exists())
            self.assertTrue((Path(directory)/"summary.json").exists())
            self.assertTrue((Path(directory)/"results.jsonl.gz").exists())
            self.assertEqual(store.get_manifest(manifest["job_id"])["status"], "partial")

    def test_quick_to_deep_promotion_keeps_focused_results_and_only_loads_deferred_chain(self):
        store, _ = fixture()
        settings = {**SETTINGS, "scan_depth": "Quick", "universe_mode": "Selected watchlist"}
        manifest = store.submit(["XSP", "MRUT"], settings, credentials(), "owner")
        raw = BatchClosingClient(expiries=self.expiries)
        original = MarketOnlyClient
        with tempfile.TemporaryDirectory() as directory, patch("scripts.run_pop_lab_scan.MarketOnlyClient",
                side_effect=lambda client, **kw: original(client, sleep=lambda _: None, **kw)):
            quick = run_job(store, manifest["job_id"], output_dir=directory, client_factory=lambda *a: raw)
            rows = store.restore_job(quick).query()
            promoted = store.resume(quick, depth="Deep")
            self.assertEqual(promoted["settings"]["scan_depth"], "Deep")
            with self.assertRaisesRegex(BackgroundError, "matching scan"):
                store.submit(["XSP", "MRUT"], {**settings, "scan_depth": "Deep"}, credentials(), "owner")
            before = len(raw.calls)
            deep = run_job(store, promoted["job_id"], output_dir=directory, client_factory=lambda *a: raw)
            restored = store.restore_job(deep)
            self.assertEqual(deep["status"], "complete")
            self.assertEqual(deep["summary"]["depth"], "Deep")
            self.assertEqual([call[0] for call in raw.calls[before:]], ["chain", "chain"])
            self.assertTrue(all(row in restored.query() for row in rows))
            self.assertIsNone(deep.get("promotion"))
            self.assertEqual(deep["raw_cache_count"], quick["raw_cache_count"]+2)
            self.assertEqual({r["generation"] for r in store.source_backlog(deep)}, {1, 2})

    def test_raw_source_publication_gap_is_visible_without_changing_scan_results(self):
        store, _ = fixture()
        manifest = store.submit(["XSP"], {**SETTINGS, "scan_depth": "Quick"}, credentials(), "owner")
        raw = BatchClosingClient(expiries=self.expiries)
        with tempfile.TemporaryDirectory() as directory, patch("scripts.run_pop_lab_scan.time.sleep"), \
             patch.object(store, "ensure_document", side_effect=BackgroundError("raw storage unavailable")):
            done = run_job(store, manifest["job_id"], output_dir=directory, client_factory=lambda *a: raw)
        self.assertEqual(done["status"], "partial")
        self.assertEqual(done["summary"]["quick_checked"], 1)
        self.assertEqual(done["summary"]["failed"], 0)
        self.assertEqual((done["raw_cache_count"], done["raw_cache_gaps"], done["raw_cache_uncached_reads"]),
                         (len(raw.calls), len(raw.calls), len(raw.calls)))
        self.assertEqual(list(store.source_backlog(done)), [])

    def test_new_scan_reads_fresh_sources_instead_of_reusing_backlog(self):
        store, _ = fixture()
        settings = {**SETTINGS, "scan_depth": "Quick"}
        raw = BatchClosingClient(expiries=self.expiries)
        with tempfile.TemporaryDirectory() as directory, patch("scripts.run_pop_lab_scan.time.sleep"):
            first = store.submit(["XSP"], settings, credentials(), "owner")
            first = run_job(store, first["job_id"], output_dir=directory, client_factory=lambda *a: raw)
            reads = len(raw.calls)
            second = store.submit(["XSP"], settings, credentials(), "owner")
            second = run_job(store, second["job_id"], output_dir=directory, client_factory=lambda *a: raw)
        self.assertNotEqual(first["job_id"], second["job_id"])
        self.assertEqual(len(raw.calls), reads*2)
        self.assertEqual(first["raw_cache_count"], second["raw_cache_count"])



class RecordedWorkerTests(unittest.TestCase):
    def setUp(self):
        environment=patch.dict("os.environ",{"GITHUB_RUN_ID":"local-test-worker"})
        environment.start();self.addCleanup(environment.stop)

    def test_recorded_comparison_has_zero_market_factory_or_recorder_calls_after_oauth_expiry(self):
        from tests.test_pop_lab_background import RecordedComparisonTests
        store,http,source,old_job=RecordedComparisonTests.source(["XSP","MISS"])
        import hashlib,sqlite3
        def logical_digest():
            with sqlite3.connect(Path(old_job.path).resolve().as_uri()+"?mode=ro",uri=True) as connection:
                return hashlib.sha256("\n".join(connection.iterdump()).encode()).hexdigest()
        before=logical_digest()
        created=store.submit_recorded(source,["XSP","MISS"],{**source["settings"],"min_pop":80,"min_rr":.2},"owner")
        old_sources={path:dict(value) for path,value in http.files.items() if source["job_id"] in path}
        with tempfile.TemporaryDirectory() as directory, \
             patch("scripts.run_pop_lab_scan.RawMarketRecorder",side_effect=AssertionError("No source recorder")) as recorder, \
             patch("src.pop_lab_background._now",return_value=datetime(2099,1,1,tzinfo=timezone.utc)), \
             patch("scripts.run_pop_lab_scan._now",return_value=datetime(2099,1,1,tzinfo=timezone.utc)):
            factory=unittest.mock.Mock(side_effect=AssertionError("No broker factory"))
            result=run_job(store,created["job_id"],output_dir=directory,client_factory=factory)
            factory.assert_not_called();recorder.assert_not_called()
            self.assertEqual(result["status"],"complete")
            self.assertEqual(result["raw_cache_count"],0)
            self.assertTrue(result["summary"]["source_frozen"])
            self.assertEqual(result["summary"]["recorded_coverage"]["requested_symbols"],2)
            self.assertEqual(result["summary"]["recorded_coverage"]["missing_symbols"],1)
            self.assertTrue(result["summary"]["recorded_coverage"]["partial"])
            self.assertIn('"source_frozen": true',Path(directory,"scan.log.txt").read_text())
        self.assertEqual(logical_digest(),before)
        for path,value in old_sources.items():self.assertEqual(http.files[path],value)

    def test_recorded_budget_pause_resume_uses_same_pin_and_never_network(self):
        from tests.test_pop_lab_background import RecordedComparisonTests
        store,_,source,_=RecordedComparisonTests.source()
        created=store.submit_recorded(source,["XSP"],source["settings"],"owner")
        factory=unittest.mock.Mock(side_effect=AssertionError("No broker factory"))
        with tempfile.TemporaryDirectory() as directory,patch("scripts.run_pop_lab_scan.RawMarketRecorder",side_effect=AssertionError("No recorder")):
            partial=run_job(store,created["job_id"],output_dir=directory,client_factory=factory,budget_seconds=0)
            self.assertEqual(partial["status"],"partial")
            with patch("src.pop_lab_background._now",return_value=datetime(2099,1,1,tzinfo=timezone.utc)):
                resumed=store.resume(partial)
            self.assertEqual(resumed["recorded_source"],created["recorded_source"])
            result=run_job(store,resumed["job_id"],output_dir=directory,client_factory=factory)
        self.assertEqual(result["status"],"complete")
        self.assertTrue(result["summary"]["source_frozen"])
        factory.assert_not_called()

    def test_recorded_request_with_credential_or_unknown_kind_fails_before_factory(self):
        from tests.test_pop_lab_background import RecordedComparisonTests
        for changes in ({"credentials":{"oauth_token":"must-not-be-used"}},{"oauth_token":"must-not-be-used"},{"kind":"unexpected-kind"}):
            store,_,source,_=RecordedComparisonTests.source()
            created=store.submit_recorded(source,["XSP"],source["settings"],"owner")
            path=store._job_path(created["job_id"],"request")
            request=store.load_document(path);store.save_document(path,{**request,**changes})
            factory=unittest.mock.Mock(side_effect=AssertionError("No broker"))
            with tempfile.TemporaryDirectory() as directory,self.assertRaises(BackgroundError):
                run_job(store,created["job_id"],output_dir=directory,client_factory=factory)
            factory.assert_not_called()

if __name__ == "__main__":
    unittest.main()
