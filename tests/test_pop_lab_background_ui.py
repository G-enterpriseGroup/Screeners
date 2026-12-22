"""Background UI restores checkpoints without owning or advancing a browser job."""

import copy
import hashlib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from src import pop_lab_background_ui as ui
from src.pop_lab_jobs import ScanJob, start_job
from tests.test_pop_lab_jobs import BatchClosingClient, NOW, SETTINGS


class FakeStore:
    def __init__(self, job, status="complete"):
        self.job = job
        self.manifest = dict(job_id="a"*32, scope="owner", generation=1, status=status,
            checkpoint="cp1" if status == "complete" else None, summary=job.summary(),
            settings=job.settings(), created_at="2026-12-16T12:00:00Z", error="", discovery=None)
        self.restores, self.latest_reads, self.resumes = 0, 0, []
        self.publish_on_poll = False
        self.history = [copy.deepcopy(self.manifest)]
        self.history_reads, self.count_reads, self.manifest_reads = [], 0, []
        self.recorded_submissions = []

    def latest(self, owner):
        self.latest_reads += 1
        return copy.deepcopy(self.manifest)

    def poll(self, manifest):
        if manifest["job_id"] != self.manifest["job_id"]:
            return copy.deepcopy(next(item for item in self.history if item["job_id"] == manifest["job_id"]))
        if self.publish_on_poll:
            self.manifest = {**self.manifest, "status":"running", "checkpoint":"cp1"}
        return copy.deepcopy(self.manifest)

    def restore_job(self, manifest):
        self.restores += 1
        return self.job

    def list_history(self, owner, limit=30, offset=0):
        self.history_reads.append((limit, offset))
        return copy.deepcopy(self.history[offset:offset+limit])

    def history_count(self, owner):
        self.count_reads += 1
        return len(self.history)

    def get_manifest(self, job_id, owner):
        self.manifest_reads.append(job_id)
        return copy.deepcopy(next(item for item in self.history if item["job_id"] == job_id))

    def cancel(self, manifest):
        self.manifest = {**self.manifest, "status":"cancelled", "cancel_requested":True}
        return copy.deepcopy(self.manifest)

    def resume(self, manifest, *, depth=None):
        self.resumes.append(depth)
        self.manifest = {**self.manifest, "status":"queued", "generation":2, "cancel_requested":False}
        return copy.deepcopy(self.manifest)

    def log_text(self, manifest):
        return "XSP // modeled 128 combinations // closing quotes NOT LIVE\n"

    def submit_recorded(self, source, symbols, settings, owner):
        self.recorded_submissions.append((copy.deepcopy(source), list(symbols), copy.deepcopy(settings), owner))
        self.manifest = {**copy.deepcopy(source), "job_id":"b"*32, "kind":"recorded_comparison",
            "recorded_source":copy.deepcopy(source), "settings":copy.deepcopy(settings),
            "status":"queued", "checkpoint":None,
            "summary":{"requested":len(symbols), "depth":settings["scan_depth"]}}
        self.history.insert(0,copy.deepcopy(self.manifest))
        return copy.deepcopy(self.manifest)


class PopBackgroundUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = {**SETTINGS,"scan_depth":"Quick"}
        cls.job = start_job(["XSP"],cls.settings)
        client = BatchClosingClient()
        for _ in range(20):
            result = cls.job.advance(client,max_reads=3,max_models=256,now=NOW)
            if result["state"].startswith("QUICK COMPLETE"):
                break
        cls.browser = start_job(["MRUT"],cls.settings)

    def setUp(self):
        globals()["_background_ui_jobs"] = (self.job,self.browser,self.settings)

    def tearDown(self):
        del globals()["_background_ui_jobs"]

    def _app(self, *, history=False):
        return AppTest.from_string("import streamlit as st\n"
            "from src.pop_lab_ui import _clean_state\n"
            "from src.pop_lab_background_ui import render_background_scan\n"
            "from tests.test_pop_lab_background_ui import _background_ui_jobs\n"
            "job,browser,settings=_background_ui_jobs\n"
            "st.session_state.setdefault('_pop_job',browser)\n"
            f"render_background_scan(None,_clean_state({{'settings':settings}}),['XSP'],vault_key='owner',history_only={history!r})\n").run(timeout=30)

    def _patches(self, store):
        return (patch.object(ui.BackgroundConfig,"from_runtime",return_value=SimpleNamespace()),
                patch.object(ui,"BackgroundStore",return_value=store),
                patch.object(ui,"_credentials",return_value=None),
                patch.object(ScanJob,"advance",side_effect=AssertionError("UI must never advance a background checkpoint")))

    def test_ranked_saved_run_labels_bounded_coverage_and_checkpoint_age(self):
        ranked=start_job(["XSP"],{**SETTINGS,"scan_depth":"Deep","search_mode":"Ranked","ranked_version":1})
        client=BatchClosingClient()
        for _ in range(20):
            summary=ranked.advance(client,max_reads=8,max_models=128,now=NOW)
            if summary["state"].startswith("COMPLETE"):
                break
        self.assertTrue(summary["state"].startswith("COMPLETE"))
        original=ranked.settings()
        for status in ("running","complete"):
            store=FakeStore(ranked,status=status)
            store.manifest["checkpoint"]="cp1"
            a,b,c,d=self._patches(store)
            with a,b,c,d:
                app=self._app()
            self.assertFalse(app.exception,[repr(item) for item in app.exception])
            self.assertTrue(any("RANKED //" in item.proto.text for item in app.get("progress")))
            captions=" ".join(item.value for item in app.caption)
            self.assertIn("RANKED COVERAGE",captions)
            self.assertIn("not an exhaustive search",captions)
            self.assertEqual("Results show the last verified checkpoint" in captions,status=="running")
            self.assertEqual(ranked.settings(),original)

    def test_new_browser_session_restores_durable_run_without_rescanning(self):
        store = FakeStore(self.job)
        a,b,c,d = self._patches(store)
        with a,b,c,d:
            first = self._app()
            self.assertFalse(first.exception,[repr(item) for item in first.exception])
            self.assertEqual(first.session_state["_pop_job"].generation,self.browser.generation)
            self.assertEqual(first.session_state["_pop_display_job"].generation,self.job.generation)
            self.assertTrue(any("SAVED CHECKPOINT" in item.value for item in first.caption))
            self.assertFalse(any(button.key == "pop_preview_order" for button in first.button))
            second = self._app()
            self.assertFalse(second.exception)
            self.assertEqual(store.latest_reads,2)
            self.assertEqual(store.restores,2)
            self.assertEqual(second.session_state["_pop_job"].generation,self.browser.generation)

    def test_current_switches_do_not_leak_into_legacy_saved_run_criteria(self):
        from dataclasses import replace
        from src.pop_lab_scan import qualification
        store=FakeStore(self.job)
        a,b,c,d=self._patches(store)
        with a,b,c,d,patch("src.pop_lab_ui._render_job_results") as render:
            app=self._app()
            self.assertFalse(app.exception,[repr(x) for x in app.exception])
        displayed=render.call_args.args[1]["settings"]
        self.assertNotIn("filter_policy_version",displayed)
        self.assertNotIn("min_volume_enabled",displayed)
        self.assertEqual(displayed,{**self.job.settings(),"scan_depth":"Quick"})
        candidate=self.job.query()[0]
        missing=replace(candidate,quotes=tuple(replace(q,volume=None) for q in candidate.quotes))
        self.assertTrue(any("volume" in reason for reason in qualification(missing,displayed)))

    def test_empty_saved_results_follow_worker_status_without_mutating_sources(self):
        stopped = {"failed", "partial", "cancelled"}
        for status in ("failed", "partial", "cancelled", "running", "paused", "complete"):
            with self.subTest(status=status):
                job = start_job([] if status == "complete" else ["XSP"],
                                {**self.settings, "scan_depth": "Deep"})
                if status == "paused":
                    job.set_paused(True)
                store = FakeStore(job, status)
                store.manifest["checkpoint"] = "cp1"
                if status in stopped:
                    store.manifest["error"] = "Worker stopped; the last verified checkpoint remains available."
                original = copy.deepcopy(store.manifest)
                before = job.summary()
                with job._connect() as connection:
                    source_before = tuple(connection.iterdump())
                a,b,c,d = self._patches(store)
                with a,b,c,d,patch("src.pop_lab_data.prepare_symbol", side_effect=AssertionError("No source reads")), \
                        patch("src.pop_lab_data.load_expiration", side_effect=AssertionError("No chain reads")):
                    app = self._app()
                self.assertFalse(app.exception, [repr(item) for item in app.exception])
                info = " ".join(item.value for item in app.info)
                captions = " ".join(item.value for item in app.caption)
                if status in stopped:
                    self.assertIn("SCAN STOPPED // No matches were saved before this run stopped.", info)
                    self.assertTrue(any(original["error"] in item.value for item in app.warning))
                elif status == "paused":
                    self.assertIn("SCAN PAUSED // Resume", info)
                    self.assertIn("Scan paused; resume to continue.", captions)
                elif status == "complete":
                    self.assertIn("NO QUALIFYING TRADES IN COMPLETED COVERAGE", info)
                else:
                    self.assertIn("SEARCH IN PROGRESS", info)
                    self.assertIn("Progress above continues independently.", captions)
                if status != "running":
                    self.assertNotIn("SEARCH IN PROGRESS", info)
                    self.assertNotIn("Progress above continues independently.", captions)
                displayed = app.session_state["_pop_result_snapshot"]["summary"]
                self.assertEqual(displayed["worker_status"], status)
                self.assertEqual(displayed["state"], "PAUSED" if status in stopped else before["state"])
                self.assertEqual(store.manifest, original)
                self.assertEqual(job.summary(), before)
                self.assertEqual(job.settings(), original["settings"])
                with job._connect() as connection:
                    self.assertEqual(tuple(connection.iterdump()), source_before)

    def test_paused_browser_results_keep_resume_message_without_worker_metadata(self):
        job = start_job(["XSP"], self.settings)
        job.set_paused(True)
        globals()["_background_ui_jobs"] = (job, self.browser, self.settings)
        with patch.object(ScanJob, "advance", side_effect=AssertionError("Paused sources must not advance")):
            app = AppTest.from_string("from src.pop_lab_ui import _clean_state, _render_job_results\n"
                "from tests.test_pop_lab_background_ui import _background_ui_jobs\n"
                "job,browser,settings=_background_ui_jobs\n"
                "_render_job_results(None,_clean_state({'settings':settings}),job,job.summary(),'owner')\n").run(timeout=30)
        self.assertFalse(app.exception, [repr(item) for item in app.exception])
        self.assertTrue(any("SCAN PAUSED // Resume" in item.value for item in app.info))
        self.assertFalse(any("SEARCH IN PROGRESS" in item.value for item in app.info))
        self.assertFalse(any("Progress above continues independently." in item.value for item in app.caption))
        self.assertTrue(any("QUICK LIMITED COVERAGE" in item.value for item in app.caption))
        self.assertEqual(job.summary()["state"], "PAUSED")

    def test_recorded_bounded_source_caption_is_visible_with_no_new_market_reads(self):
        store=FakeStore(self.job)
        base=ScanJob.summary
        def summary(job):
            result=base(job)
            if job.path==self.job.path:
                result.update(expiration_scope_limited=True,source_min_dte=1,source_max_dte=120)
            return result
        a,b,c,d=self._patches(store)
        with a,b,c,d,patch.object(ScanJob,"summary",summary):
            app=self._app()
            self.assertFalse(app.exception,[repr(x) for x in app.exception])
        captions=" ".join(item.value for item in app.caption)
        self.assertIn("original 1–120 DTE window",captions)
        self.assertIn("outside that window were not captured",captions)
        self.assertFalse(any(button.key=="pop_preview_order" for button in app.button))

    def test_first_checkpoint_rerun_converges_and_cancel_controls_change_immediately(self):
        store = FakeStore(self.job,"queued")
        store.publish_on_poll = True
        a,b,c,d = self._patches(store)
        with a,b,c,d:
            app = self._app()
            self.assertFalse(app.exception,[repr(item) for item in app.exception])
            self.assertEqual(store.restores,1)
            store.publish_on_poll = False
            app.button(key="pop_background_cancel").click().run(timeout=30)
            self.assertFalse(app.exception)
            self.assertTrue(any(button.key == "pop_background_resume" for button in app.button))
            self.assertFalse(any(button.key == "pop_background_cancel" for button in app.button))
            app.button(key="pop_background_resume").click().run(timeout=30)
            self.assertTrue(any(button.key == "pop_background_cancel" for button in app.button))

    def test_history_and_raw_txt_do_not_replace_the_browser_job(self):
        store = FakeStore(self.job)
        a,b,c,d = self._patches(store)
        with a,b,c,d:
            app = self._app(history=True)
            self.assertFalse(app.exception)
            app.button(key="pop_background_open").click().run(timeout=30)
            app.button(key="pop_background_log").click().run(timeout=30)
            self.assertFalse(app.exception)
            self.assertEqual(app.session_state["_pop_job"].generation,self.browser.generation)
            self.assertTrue(any("closing quotes NOT LIVE" in field.value for field in app.text_area))

    def test_deep_promotion_requires_the_explicit_continue_button(self):
        store = FakeStore(self.job)
        a,b,c,d = self._patches(store)
        with a,b,c,d:
            app = self._app()
            self.assertFalse(store.resumes)
            app.button(key="pop_background_deepen").click().run(timeout=30)
            self.assertEqual(store.resumes,["Deep"])
            self.assertFalse(app.exception)

    def test_recorded_comparison_uses_current_criteria_without_broker_credentials(self):
        current = {**self.settings,"scan_depth":"Deep","min_pop":80,"min_rr":2,
                   "mode":"High Probability Mode","relax_rr":True}
        globals()["_background_ui_jobs"] = (self.job,self.browser,current)
        store = FakeStore(self.job)
        original = copy.deepcopy(store.manifest)
        a,b,c,d = self._patches(store)
        with a,b,c,d:
            app = self._app()
            self.assertTrue(app.button(key="pop_run").disabled)
            self.assertFalse(store.recorded_submissions)
            app.button(key="pop_background_recorded").click().run(timeout=30)
            self.assertFalse(app.exception,[repr(item) for item in app.exception])
            self.assertEqual(len(store.recorded_submissions),1)
            source,symbols,settings,owner = store.recorded_submissions[0]
            self.assertEqual(source,original)
            self.assertEqual(symbols,["XSP"])
            self.assertEqual((settings["min_pop"],settings["mode"],settings["relax_rr"]),
                             (80,"High Probability Mode",True))
            self.assertEqual(owner,"owner")
            self.assertEqual(store.history[-1],original)
            self.assertTrue(any("RECORDED CLOSING COMPARISON // NOT LIVE" in item.value for item in app.caption))
            self.assertFalse(any(button.key == "pop_preview_order" for button in app.button))

    def test_recorded_comparison_is_not_offered_for_an_active_source(self):
        store = FakeStore(self.job,"running")
        store.manifest["checkpoint"] = "cp1"
        a,b,c,d = self._patches(store)
        with a,b,c,d:
            app = self._app()
            self.assertFalse(app.exception)
            self.assertFalse(any(button.key == "pop_background_recorded" for button in app.button))
            self.assertFalse(store.recorded_submissions)

    def test_hot_reload_replaces_legacy_store_without_losing_saved_run(self):
        store = FakeStore(self.job)
        namespace = "_pop_background_"+hashlib.sha256(b"owner").hexdigest()[:24]
        a,b,c,d = self._patches(store)
        with a,b,c,d:
            app = self._app()
            original = copy.deepcopy(app.session_state[namespace]["manifest"])
            app.session_state[namespace]["store"] = SimpleNamespace(legacy=True)
            app.run(timeout=30)
            self.assertFalse(app.exception,[repr(item) for item in app.exception])
            self.assertEqual(app.session_state[namespace]["manifest"],original)
            self.assertTrue(callable(app.session_state[namespace]["store"].submit_recorded))
            self.assertEqual(store.latest_reads,1)
            self.assertTrue(any(button.key == "pop_background_recorded" for button in app.button))

    def test_rejected_comparison_keeps_original_checkpoint_visible(self):
        store = FakeStore(self.job)
        original = copy.deepcopy(store.manifest)
        a,b,c,d = self._patches(store)
        with a,b,c,d,patch.object(store,"submit_recorded",side_effect=ui.BackgroundError("Recorded source scope differs")):
            app = self._app()
            app.button(key="pop_background_recorded").click().run(timeout=30)
            self.assertFalse(app.exception)
            self.assertTrue(any("Recorded source scope differs" in item.value for item in app.error))
            self.assertEqual(store.manifest,original)
            self.assertEqual(app.session_state["_pop_display_job"].generation,self.job.generation)

    def test_recorded_source_gaps_and_original_run_remain_accessible(self):
        store = FakeStore(self.job)
        original = copy.deepcopy(store.manifest)
        store.manifest = {**copy.deepcopy(original),"job_id":"b"*32,"kind":"recorded_comparison",
            "recorded_source":copy.deepcopy(original),"summary":{**original["summary"],
                "source_frozen":True,"recorded_coverage":{"requested_symbols":503,
                "captured_symbols":501,"captured_dates":1200,"missing_symbols":2,"missing_dates":7,"partial":True}}}
        store.history = [copy.deepcopy(store.manifest),original]
        a,b,c,d = self._patches(store)
        with a,b,c,d:
            app = self._app()
            self.assertFalse(app.exception)
            self.assertTrue(any("501/503 tickers" in item.value and "PARTIAL SOURCE COVERAGE" in item.value for item in app.caption))
            self.assertTrue(any("RECORDED //" in item.proto.text for item in app.get("progress")))
            self.assertFalse(any(button.key == "pop_preview_order" for button in app.button))
            app.button(key="pop_background_source_open").click().run(timeout=30)
            self.assertFalse(app.exception)
            self.assertEqual(store.manifest_reads[-1],original["job_id"])
            namespace = "_pop_background_"+hashlib.sha256(b"owner").hexdigest()[:24]
            self.assertEqual(app.session_state[namespace]["manifest"]["job_id"],original["job_id"])

    def test_saved_run_pages_load_only_30_and_keep_oldest_run_available(self):
        store = FakeStore(self.job)
        store.history += [{**copy.deepcopy(store.manifest), "job_id": format(n, "032x"),
                           "created_at": f"2026-12-16T00:{n-1:02d}:00Z"} for n in range(1, 61)]
        oldest = store.history[-1]["job_id"]
        namespace = "_pop_background_"+hashlib.sha256(b"owner").hexdigest()[:24]
        a,b,c,d = self._patches(store)
        with a,b,c,d:
            app = self._app(history=True)
            self.assertFalse(app.exception)
            self.assertEqual(store.history_reads, [(30, 0)])
            self.assertTrue(app.button(key="pop_background_history_newer").disabled)
            app.button(key="pop_background_history_older").click().run(timeout=30)
            self.assertFalse(app.exception)
            self.assertEqual(store.history_reads[-1], (30, 30))
            app.button(key="pop_background_history_older").click().run(timeout=30)
            self.assertFalse(app.exception)
            self.assertEqual(store.history_reads[-1], (30, 60))
            self.assertEqual(app.selectbox(key="pop_saved_run").value, oldest)
            self.assertTrue(app.button(key="pop_background_history_older").disabled)
            self.assertFalse(app.button(key="pop_background_history_newer").disabled)
            self.assertTrue(any("RUNS 61–61 OF 61" in item.value for item in app.caption))
            app.button(key="pop_background_open").click().run(timeout=30)
            self.assertEqual(store.manifest_reads[-1], oldest)
            self.assertEqual(app.session_state[namespace]["manifest"]["job_id"], oldest)
            self.assertEqual(app.session_state["_pop_job"].generation, self.browser.generation)
            reads = list(store.history_reads)
            app.run(timeout=30)
            self.assertEqual(store.history_reads, reads)
            app.button(key="pop_background_history_newer").click().run(timeout=30)
            self.assertFalse(app.exception)
            self.assertEqual(store.history_reads[-1], (30, 30))
            self.assertEqual(app.session_state[namespace]["manifest"]["job_id"], oldest)
            self.assertEqual(len(store.history), 61)


if __name__ == "__main__":
    unittest.main()
