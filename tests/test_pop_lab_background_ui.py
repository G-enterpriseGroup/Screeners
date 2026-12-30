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
        self.resume_authorizations = []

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

    def resume(self, manifest, *, depth=None, **authorization):
        self.resumes.append(depth)
        self.resume_authorizations.append(authorization)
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
    def test_resume_clock_excludes_overnight_stop_and_old_ticker_rate(self):
        from src.pop_lab_ui import _scan_timing
        manifest = {"job_id":"a"*32,"generation":3,"status":"queued",
            "created_at":"2026-12-29T19:00:00Z","dispatched_at":"2026-12-30T05:00:00Z",
            "summary":{"started":"2026-12-29T19:00:00Z","tickers_done":1,"requested":65,
                       "paused_seconds":900,"finished_at":1}}
        now = 1798606920  # 2026-12-30 05:02 UTC
        local = {}
        queued = ui._progress_timing(manifest,local,now=now)
        self.assertEqual(queued["elapsed_seconds"],120)
        self.assertIn("estimating after first ticker",_scan_timing(queued))
        running = {**manifest,"status":"running"}
        first = ui._progress_timing(running,local,now=now+60)
        self.assertEqual(first["tickers_done"],0)
        later = {**running,"summary":{**running["summary"],"tickers_done":2}}
        measured = ui._progress_timing(later,local,now=now+120)
        self.assertEqual(measured["elapsed_seconds"],240)
        self.assertEqual(measured["active_seconds"],60)
        self.assertIn("Estimated remaining: ~1h 03m 00s",_scan_timing(measured))
        self.assertEqual(manifest["summary"]["tickers_done"],1)
        # A new generation and a lower verified restore count both restart the sample.
        new = ui._progress_timing({**later,"generation":4},local,now=now+180)
        self.assertEqual(new["tickers_done"],0)
        rollback = ui._progress_timing({**running,"generation":4},local,now=now+240)
        self.assertEqual(rollback["tickers_done"],0)

    def test_terminal_run_clock_freezes_and_accepts_legacy_completion_time(self):
        manifest = {"job_id":"a"*32,"generation":2,"status":"partial",
            "dispatched_at":"2026-12-30T05:00:00Z","updated_at":"2026-12-30T05:03:00Z",
            "summary":{"started":"2026-12-29T19:00:00Z","tickers_done":1,"requested":65}}
        first = ui._progress_timing(manifest,{},now=1798608000)
        second = ui._progress_timing(manifest,{},now=1798618000)
        self.assertEqual(first["elapsed_seconds"],180)
        self.assertEqual(first,second)
        legacy = {"status":"complete","created_at":"2026-12-30T05:00:00Z",
                  "summary":{"finished_at":1798606920}}
        self.assertEqual(ui._progress_timing(legacy,{},now=1798618000)["elapsed_seconds"],120)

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
        globals()["_background_ui_client"] = None

    def tearDown(self):
        del globals()["_background_ui_jobs"]
        del globals()["_background_ui_client"]

    def _app(self, *, history=False, load_results=True):
        app = AppTest.from_string("import streamlit as st\n"
            "from src.pop_lab_ui import _clean_state\n"
            "from src.pop_lab_background_ui import render_background_scan\n"
            "from tests.test_pop_lab_background_ui import _background_ui_jobs,_background_ui_client\n"
            "job,browser,settings=_background_ui_jobs\n"
            "st.session_state.setdefault('_pop_job',browser)\n"
            f"render_background_scan(_background_ui_client,_clean_state({{'settings':settings}}),['XSP'],vault_key='owner',history_only={history!r})\n").run(timeout=30)
        if load_results and not history and not app.exception:
            # Result assertions explicitly request the saved table; ordinary
            # scanner visits now keep checkpoint I/O out of the progress path.
            app.button(key="pop_background_update").click().run(timeout=30)
        return app

    def _patches(self, store):
        return (patch.object(ui.BackgroundConfig,"from_runtime",return_value=SimpleNamespace()),
                patch.object(ui,"BackgroundStore",return_value=store),
                patch.object(ui,"_credentials",return_value=None),
                patch.object(ScanJob,"advance",side_effect=AssertionError("UI must never advance a background checkpoint")))

    def test_saved_actions_align_in_equal_columns_with_caption_below(self):
        store = FakeStore(self.job, "partial")
        store.manifest["checkpoint"] = "cp1"
        original = copy.deepcopy(store.manifest)
        with self.job._connect() as connection:
            source_before = tuple(connection.iterdump())
        a,b,c,d = self._patches(store)
        with a,b,c,d:
            app = self._app(history=True)
        self.assertFalse(app.exception,[repr(item) for item in app.exception])
        keys = ("pop_background_open", "pop_background_resume", "pop_background_update", "pop_background_recorded")
        self.assertEqual([app.button(key=key).label for key in keys],
                         ["OPEN SAVED RUN", "RESUME SAVED JOB", "UPDATE RESULTS", "RECHECK SAVED QUOTES"])
        self.assertFalse(any(button.key == "pop_run" for button in app.button))

        def descendants(node):
            yield node
            for child in getattr(node, "children", {}).values():
                yield from descendants(child)

        blocks = list(app._tree[0].children.values())
        bars = [(index, block) for index, block in enumerate(blocks)
                if tuple(node.key for node in descendants(block) if node.type == "button") == keys]
        self.assertEqual(len(bars), 1)
        index, bar = bars[0]
        columns = [node for node in descendants(bar) if node.type == "column"]
        self.assertEqual([column.weight for column in columns], [.25] * 4)
        self.assertEqual([tuple(node.key for node in descendants(column) if node.type == "button")
                          for column in columns], [(key,) for key in keys])
        self.assertFalse(any(node.type == "caption" for node in descendants(bar)))
        self.assertEqual(blocks[index+1].type, "caption")
        self.assertIn("GitHub Actions continues", blocks[index+1].value)
        styles = "\n".join(item.value for item in app.get("html"))
        self.assertIn(".st-key-pop_background_actions", styles)
        self.assertIn("@media(max-width:600px)", styles)
        self.assertIn("grid-template-columns:repeat(2,minmax(0,1fr))", styles)
        self.assertIn("white-space:normal!important", styles)
        self.assertIn("text-overflow:clip!important", styles)
        self.assertEqual(store.manifest, original)
        with self.job._connect() as connection:
            self.assertEqual(tuple(connection.iterdump()), source_before)

    def test_activity_precedes_poll_and_follows_current_worker_status(self):
        from src import pop_lab_ui
        render_activity = pop_lab_ui._scan_activity
        expected = {"queued":"Queued", "discovering":"Preparing scan", "running":"Scanning",
                    "complete":"", "failed":"", "partial":"", "cancelled":"", "paused":""}
        for status, label in expected.items():
            with self.subTest(status=status):
                store = FakeStore(self.job, status)
                store.manifest["checkpoint"] = "cp1"
                original = copy.deepcopy(store.manifest)
                events = []
                poll = store.poll
                def observe_activity(active, text):
                    events.append(("activity", active, text))
                    render_activity(active, text)
                def observe_poll(manifest):
                    events.append(("poll",))
                    return poll(manifest)
                a,b,c,d = self._patches(store)
                with a,b,c,d,patch.object(pop_lab_ui,"_scan_activity",side_effect=observe_activity), \
                        patch.object(store,"poll",side_effect=observe_poll):
                    app = self._app()
                self.assertFalse(app.exception,[repr(item) for item in app.exception])
                active = status in {"queued", "discovering", "running"}
                self.assertEqual(events[:3], [("activity",active,"Checking status"), ("poll",),
                                              ("activity",active,label)])
                activity_html = [item.value for item in app.get("html") if "pop-scan-activity" in item.value]
                self.assertEqual(bool(activity_html), active)
                if active:
                    self.assertIn('role="status"', activity_html[0])
                    self.assertIn(f"<span>{label}</span>", activity_html[0])
                    self.assertNotIn("<span>Checking status</span>", activity_html[0])
                progress = app.get("progress")[0].proto
                self.assertIn(f"{original['summary']['tickers_done']}/{original['summary']['requested']}", progress.text)
                self.assertEqual(store.manifest, original)

    def test_saving_and_poll_failure_show_honest_activity_without_changing_counters(self):
        from src import pop_lab_ui
        render_activity = pop_lab_ui._scan_activity
        for poll_failure in (False, True):
            with self.subTest(poll_failure=poll_failure):
                store = FakeStore(self.job, "running")
                store.manifest.update(checkpoint="cp1", cancel_requested=True)
                original = copy.deepcopy(store.manifest)
                events = []
                def observe_activity(active, text):
                    events.append((active, text))
                    render_activity(active, text)
                a,b,c,d = self._patches(store)
                with a,b,c,d,patch.object(pop_lab_ui,"_scan_activity",side_effect=observe_activity), \
                        patch.object(store,"poll",side_effect=ui.BackgroundError("Status temporarily unavailable")
                                     if poll_failure else lambda _: copy.deepcopy(original)):
                    app = self._app()
                self.assertFalse(app.exception,[repr(item) for item in app.exception])
                label = "Checking status" if poll_failure else "Saving"
                self.assertEqual(events[-1], (True, label))
                activity_html = [item.value for item in app.get("html") if "pop-scan-activity" in item.value]
                self.assertEqual(len(activity_html), 1)
                self.assertIn(f"<span>{label}</span>", activity_html[0])
                progress = app.get("progress")[0].proto
                self.assertIn("CHECKING STATUS" if poll_failure else "RUNNING", progress.text)
                self.assertIn(f"{original['summary']['evaluated']:,} modeled", progress.text)
                self.assertEqual(bool(app.warning), poll_failure)
                self.assertEqual(store.manifest, original)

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

    def test_progress_does_not_download_a_checkpoint_until_update_results(self):
        store=FakeStore(self.job)
        a,b,c,d=self._patches(store)
        with a,b,c,d:
            app=self._app(load_results=False)
            for _ in range(3):
                app.run(timeout=30)
            self.assertFalse(app.exception,[repr(x) for x in app.exception])
            self.assertEqual(store.restores,0)
            self.assertTrue(any("Saved results are available" in x.value for x in app.info))
            app.button(key="pop_background_update").click().run(timeout=30)
            self.assertFalse(app.exception,[repr(x) for x in app.exception])
            self.assertEqual(store.restores,1)
            self.assertEqual(app.session_state["_pop_display_job"].generation,self.job.generation)

    def test_current_generation_working_progress_is_separate_from_verified_results(self):
        store=FakeStore(self.job,status="running")
        saved={**store.manifest["summary"],"depth":"Deep","requested":65,"prepared":64,
               "tickers_done":1,"done":27,"n":1046,"evaluated":455326,"qualified":360791}
        working={**saved,"prepared":65,"tickers_done":2,"done":39,
                 "evaluated":1000001,"qualified":789123}
        store.manifest.update(generation=3,checkpoint="cp1",summary=saved,
                              live_progress={"generation":3,"summary":working})
        a,b,c,d=self._patches(store)
        with a,b,c,d:
            app=self._app(load_results=False)
            self.assertFalse(app.exception,[repr(item) for item in app.exception])
            text=app.get("progress")[0].proto.text
            self.assertIn("2/65 tickers finished (0 failed) // 65 checked",text)
            self.assertIn("39/1,046 dates complete",text)
            self.assertIn("1,000,001 modeled // 789,123 matches (working)",text)
            captions=" ".join(item.value for item in app.caption)
            self.assertIn("Last verified checkpoint: 455,326 models / 360,791 matches",captions)
            self.assertIn("Working totals are saved at the next checkpoint",captions)
            self.assertEqual(store.restores,0)
            store.manifest["live_progress"]["summary"]={**working,"evaluated":1000002}
            app.run(timeout=30)
            self.assertFalse(app.exception,[repr(item) for item in app.exception])
            self.assertIn("1,000,002 modeled",app.get("progress")[0].proto.text)
            self.assertEqual(store.manifest["summary"],saved)
            self.assertEqual(store.restores,0)
            self.assertEqual(app.session_state["_pop_job"].generation,self.browser.generation)

    def test_stale_or_terminal_working_progress_cannot_replace_verified_totals(self):
        for status,payload in (
            ("running",{"generation":2,"summary":{"requested":65,"evaluated":999999,"qualified":888888}}),
            ("complete",{"generation":3,"summary":{"requested":65,"evaluated":999999,"qualified":888888}}),
            ("partial",{"generation":3,"summary":{"requested":65,"evaluated":999999,"qualified":888888}}),
            ("running",{"generation":3,"summary":[]}),
            ("running",["malformed"]),
        ):
            with self.subTest(status=status,payload=payload):
                store=FakeStore(self.job,status=status)
                saved={**store.manifest["summary"],"depth":"Deep","requested":65,"prepared":64,
                       "tickers_done":1,"done":27,"n":1046,"evaluated":455326,"qualified":360791}
                if status=="partial":
                    saved["tickers_failed"]=1
                store.manifest.update(generation=3,checkpoint="cp1",summary=saved,live_progress=payload)
                original=copy.deepcopy(store.manifest)
                a,b,c,d=self._patches(store)
                with a,b,c,d:
                    app=self._app(load_results=False)
                self.assertFalse(app.exception,[repr(item) for item in app.exception])
                text=app.get("progress")[0].proto.text
                self.assertIn(f"1/65 tickers finished ({saved.get('tickers_failed',0)} failed) // 64 checked",text)
                self.assertIn("27/1,046 dates complete",text)
                self.assertIn("455,326 modeled // 360,791 matches (saved)",text)
                self.assertNotIn("999,999",text)
                self.assertFalse(any("Last verified checkpoint:" in item.value for item in app.caption))
                self.assertEqual(store.restores,0)
                self.assertEqual(store.manifest,original)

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

    def test_market_resume_and_deep_continue_forward_current_authorization(self):
        credentials = {"consumer_key":"test-consumer", "consumer_secret":"test-consumer-secret",
                       "oauth_token":"test-current-token", "oauth_token_secret":"test-current-secret",
                       "issued_at":NOW.timestamp(), "environment":"live"}
        globals()["_background_ui_client"] = SimpleNamespace(base="https://api.etrade.com")
        for status, key, depth in (("partial","pop_background_resume",None),
                                   ("complete","pop_background_deepen","Deep")):
            with self.subTest(status=status):
                store = FakeStore(self.job,status)
                store.manifest["checkpoint"] = "cp1"
                a,b,c,d = self._patches(store)
                with a,b,c,d,patch.object(ui,"_credentials",return_value=credentials) as current:
                    app = self._app()
                    app.button(key=key).click().run(timeout=30)
                self.assertFalse(app.exception,[repr(item) for item in app.exception])
                self.assertEqual(store.resumes,[depth])
                self.assertEqual(store.resume_authorizations,[{"credentials":credentials,"vaultkey":"owner","environment":"live"}])
                self.assertIs(store.resume_authorizations[0]["credentials"],credentials)
                self.assertEqual(current.call_args.args[0].base,"https://api.etrade.com")

    def test_recorded_and_frozen_resume_never_forward_broker_authorization(self):
        credentials = {"oauth_token":"test-current-token", "environment":"live"}
        for marker in ({"kind":"recorded_comparison"},
                       {"summary":{**self.job.summary(),"source_frozen":True}}):
            with self.subTest(marker=marker):
                store = FakeStore(self.job,"partial")
                store.manifest.update(checkpoint="cp1",**marker)
                a,b,c,d = self._patches(store)
                with a,b,c,d,patch.object(ui,"_credentials",return_value=credentials):
                    app = self._app()
                    app.button(key="pop_background_resume").click().run(timeout=30)
                self.assertFalse(app.exception,[repr(item) for item in app.exception])
                self.assertEqual(store.resumes,[None])
                self.assertEqual(store.resume_authorizations,[{}])

    def test_resume_authorization_error_keeps_original_saved_job_and_sources(self):
        store = FakeStore(self.job,"partial")
        store.manifest["checkpoint"] = "cp1"
        credentials = {"oauth_token":"test-current-token", "environment":"live"}
        globals()["_background_ui_client"] = SimpleNamespace(base="https://apisb.etrade.com")
        original = copy.deepcopy(store.manifest)
        with self.job._connect() as connection:
            source_before = tuple(connection.iterdump())
        a,b,c,d = self._patches(store)
        with a,b,c,d,patch.object(ui,"_credentials",return_value=credentials), \
                patch.object(store,"resume",side_effect=ui.BackgroundError("Reconnect E*TRADE with a new authorization before resuming.")) as resume:
            app = self._app()
            app.button(key="pop_background_resume").click().run(timeout=30)
        self.assertFalse(app.exception,[repr(item) for item in app.exception])
        self.assertTrue(any("new authorization" in item.value for item in app.error))
        self.assertIsNone(resume.call_args.kwargs["environment"])
        self.assertIs(resume.call_args.kwargs["credentials"],credentials)
        self.assertEqual(resume.call_args.kwargs["vaultkey"],"owner")
        namespace = "_pop_background_"+hashlib.sha256(b"owner").hexdigest()[:24]
        self.assertEqual(app.session_state[namespace]["manifest"],original)
        self.assertEqual(store.manifest,original)
        self.assertEqual(app.session_state["_pop_display_job"].generation,self.job.generation)
        with self.job._connect() as connection:
            self.assertEqual(tuple(connection.iterdump()),source_before)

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

    def test_recorded_comparison_is_disabled_for_an_active_source(self):
        store = FakeStore(self.job,"running")
        store.manifest["checkpoint"] = "cp1"
        a,b,c,d = self._patches(store)
        with a,b,c,d:
            app = self._app()
            self.assertFalse(app.exception)
            self.assertTrue(app.button(key="pop_background_recorded").disabled)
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
