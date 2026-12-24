"""P.O.P Lab UI safety and persistence checks; synthetic data, no broker orders."""

from __future__ import annotations

import copy
import hashlib
import math
import tempfile
import threading
import unittest
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from streamlit.testing.v1 import AppTest

from src import pop_lab_ui as ui
from src import pop_lab_jobs
from src.pop_lab_data import LoadedSymbol, SpotQuote
from src.pop_lab_math import Leg, PayoffLeg, analyze, evaluate_payoff
from src.pop_lab_scan import Candidate, ScanResult


class ClosingResearchClient:
    """Actual-shaped closing payload through the real loader and scanner."""
    is_offline = False

    def __init__(self):
        self.now = datetime.now(ZoneInfo("America/New_York"))
        self.asof = self.now - timedelta(hours=8)
        self.expiry = (self.now + timedelta(days=7)).date()
        self.calls = []

    def get_quote(self, symbol, force_refresh=False):
        self.calls.append(("quote", symbol))
        return {"QuoteResponse": {"QuoteData": [{
            "dateTimeUTC": int(self.asof.timestamp()), "quoteStatus": "CLOSING",
            "Product": {"symbol": name, "securityType": "INDX"},
            "All": {"lastTrade": 100.0},
        } for name in reversed(symbol.split(","))]}}

    def get_option_expirations(self, symbol, force_refresh=False):
        self.calls.append(("expirations", symbol))
        return {"OptionExpireDateResponse": {"ExpirationDate": [{
            "year": self.expiry.year, "month": self.expiry.month, "day": self.expiry.day,
        }]}}

    def get_option_chain(self, symbol, year, month, day, *, no_of_strikes, chain_type, force_refresh=False):
        self.calls.append(("chain", symbol))
        pairs = []
        for kind, strike, bid, ask in (("PUT", 85, .15, .20), ("PUT", 90, .45, .50),
                                        ("PUT", 100, 5., 5.05), ("CALL", 100, 5., 5.05),
                                        ("CALL", 110, .45, .50), ("CALL", 115, .15, .20)):
            pairs.append({kind.title(): {
                "optionRootSymbol": symbol, "optionType": kind, "strikePrice": strike,
                "bid": bid, "ask": ask, "volume": 100, "openInterest": 500,
                "optionCategory": "STANDARD", "adjustedFlag": False,
                "osiKey": f"{symbol:<6}{self.expiry:%y%m%d}{kind[0]}{strike*1000:08d}",
                "OptionGreeks": {"iv": .30, "delta": 0., "gamma": 0., "theta": 0.,
                                 "vega": 0., "rho": 0., "currentValue": False},
            }})
        return {"OptionChainResponse": {"quoteType": "CLOSING", "timeStamp": int(self.asof.timestamp()),
                "SelectedED": {"year": year, "month": month, "day": day}, "OptionPair": pairs}}

    def list_accounts(self, **kwargs):
        raise AssertionError("Closing research must never read accounts")

    def preview_order(self, *args, **kwargs):
        raise AssertionError("Closing research must never preview orders")


class MultiCombinationClosingClient(ClosingResearchClient):
    """Several qualifying wing choices per ticker and strategy, using real scan math."""

    def get_option_chain(self, symbol, year, month, day, **kwargs):
        payload = super().get_option_chain(symbol, year, month, day, **kwargs)
        pairs = payload["OptionChainResponse"]["OptionPair"]
        for kind, strike in (("PUT", 87.5), ("CALL", 112.5)):
            row = copy.deepcopy(next(pair[kind.title()] for pair in pairs if kind.title() in pair))
            row.update(strikePrice=strike, bid=.25, ask=.30,
                       osiKey=f"{symbol:<6}{self.expiry:%y%m%d}{kind[0]}{round(strike*1000):08d}")
            pairs.append({kind.title(): row})
        return payload


class QuickDepthClosingClient(ClosingResearchClient):
    """Two listed dates and enough actual-shaped contracts to leave saved work."""

    def get_option_expirations(self, symbol, force_refresh=False):
        payload = super().get_option_expirations(symbol, force_refresh)
        dates = (self.expiry + timedelta(days=7), self.expiry)
        payload["OptionExpireDateResponse"]["ExpirationDate"] = [
            {"year": expiry.year, "month": expiry.month, "day": expiry.day} for expiry in dates]
        return payload

    def get_option_chain(self, symbol, year, month, day, **kwargs):
        payload = super().get_option_chain(symbol, year, month, day, **kwargs)
        expiry = date(year, month, day)
        self.calls[-1] = ("chain", symbol, expiry)
        templates = {kind: next(pair[kind.title()] for pair in payload["OptionChainResponse"]["OptionPair"]
                               if kind.title() in pair) for kind in ("PUT", "CALL")}
        pairs = []
        for kind in ("PUT", "CALL"):
            for strike in range(80, 121, 5):
                bid = max(100 - strike if kind == "CALL" else strike - 100, 0) + 2
                row = copy.deepcopy(templates[kind])
                row.update(strikePrice=strike, bid=bid, ask=bid + .05,
                           osiKey=f"{symbol:<6}{expiry:%y%m%d}{kind[0]}{strike*1000:08d}")
                pairs.append({kind.title(): row})
        payload["OptionChainResponse"]["OptionPair"] = pairs
        return payload


def _render_fixture():
    """Consistent live-time synthetic condor with POP between 85 and 90%."""
    eastern = ZoneInfo("America/New_York")
    now = datetime.now(eastern)
    days_to_expiry = (4 - now.weekday()) % 7
    if days_to_expiry < 3:
        days_to_expiry += 7
    expiry = now.date() + timedelta(days=days_to_expiry)
    settlement = datetime(expiry.year, expiry.month, expiry.day, 16, tzinfo=eastern)
    # Preserve the same four-day total volatility without a calendar expiry.
    reference = settlement - timedelta(days=4)
    remaining = max((settlement - now).total_seconds(), 1)
    atm_iv = .30 * math.sqrt((settlement - reference).total_seconds() / remaining)
    payoffs = (PayoffLeg("BUY", "PUT", 660), PayoffLeg("SELL", "PUT", 665),
               PayoffLeg("SELL", "CALL", 733), PayoffLeg("BUY", "CALL", 738))
    analysis = evaluate_payoff(payoffs, entry_debit=-.5, spot=706.62, atm_iv=atm_iv,
                               valuation_time=now, settlement_time=settlement)
    legs = tuple(Leg(leg.action, leg.kind, leg.strike, .20 if leg.action == "BUY" else .45,
                     .20 if leg.action == "BUY" else .45, expiry,
                     exercise_style="EUROPEAN", settlement="CASH",
                     quote_time=now, volume=50, open_interest=500,
                     delta=0, gamma=0, theta=0, vega=0, rho=0)
                 for leg in payoffs)
    quotes = tuple(SimpleNamespace(symbol="XSP", strike=leg.strike, kind=leg.kind,
                                   expiration=expiry, bid=leg.bid, ask=leg.ask, issues=(),
                                   root_symbol="XSP", osi_key=f"XSP{expiry:%y%m%d}P00660000",
                                   open_interest=500, volume=50, multiplier=100,
                                   quote_time=now, quote_type="REALTIME") for leg in legs)
    candidate = Candidate("XSP", 706.62, "Iron condor", expiry, legs, analysis, 30.0, (),
                          atm_iv, analysis.expected_move, 95.0, quotes,
                          {k: 0.0 for k in ("delta", "gamma", "theta", "vega", "rho")},
                          is_index=True, reliability_score=50.0, execution_score=90.0)
    batch = ScanResult((candidate,), 1, 4, (), symbol="XSP")
    return candidate, batch


class PopLabUiTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="pop-ui-jobs-")
        self.addCleanup(directory.cleanup)
        original = tempfile.mkdtemp
        def job_directory(*args, **kwargs):
            if str(kwargs.get("prefix", "")).startswith("raj-pop-"):
                kwargs["dir"] = directory.name
            return original(*args, **kwargs)
        temporary_jobs = patch.object(pop_lab_jobs.tempfile, "mkdtemp", side_effect=job_directory)
        temporary_jobs.start()
        self.addCleanup(temporary_jobs.stop)

    def _complete_job(self, app, *, limit=40):
        for _ in range(limit):
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
            job = app.session_state["_pop_job"]
            summary = job.summary()
            if summary["state"].startswith(("COMPLETE", "QUICK COMPLETE")):
                self.assertEqual(summary["pending"] + summary["active"], 0)
                self.assertEqual(summary["tickers_done"], summary["requested"])
                return job
            app.run(timeout=30)
        self.fail(f"UI job did not complete: {job.summary()}")

    def test_scan_progress_is_emitted_before_job_start_and_blocked_work(self) -> None:
        initial = ui._clean_state({"watchlists": {"Cash-Settled Indexes": ["XSP"]}, "selected": ["XSP"]})
        def restored(vault):
            return ui._clean_state(ui.st.session_state.get("_pop_state_"+ui._memory_key(vault), initial)), True
        entered, release = threading.Event(), threading.Event()
        events, errors = [], []
        original_progress, original_start, original_activity = ui.st.progress, ui.start_job, ui._scan_activity
        def progress(*args, **kwargs):
            events.append(("progress", kwargs.get("text", "")))
            return original_progress(*args, **kwargs)
        def activity(active, label):
            if active:
                events.append(("activity", label))
            return original_activity(active, label)
        def start(*args, **kwargs):
            events.append(("start", ""))
            return original_start(*args, **kwargs)
        def blocked(job, client, **kwargs):
            events.append(("advance", ""))
            entered.set()
            if not release.wait(8):
                raise AssertionError("test did not release blocked scan work")
            return job.summary()
        with patch.object(ui, "_load", side_effect=restored), patch.object(ui, "_MEMORY", return_value=None), \
             patch.object(ui.st, "progress", side_effect=progress), patch.object(ui, "start_job", side_effect=start), \
             patch.object(ui, "_scan_activity", side_effect=activity), patch.object(ui.ScanJob, "advance", new=blocked):
            app = AppTest.from_string("from src.pop_lab_ui import render_pop_lab\n"
                                      "render_pop_lab(None,vault_key='progress-order')\n").run(timeout=20)
            def click():
                try:
                    app.button(key="pop_run").click().run(timeout=20)
                except BaseException as exc:
                    errors.append(exc)
            worker = threading.Thread(target=click)
            worker.start()
            try:
                self.assertTrue(entered.wait(6), events)
                order = [event for event, _ in events]
                self.assertLess(order.index("activity"), order.index("progress"))
                self.assertLess(order.index("progress"), order.index("start"))
                self.assertLess(order.index("start"), order.index("advance"))
                self.assertIn("STARTING SCAN", next(text for event, text in events if event == "progress"))
                self.assertTrue(worker.is_alive())
            finally:
                release.set()
                worker.join(timeout=20)
            self.assertFalse(worker.is_alive())
            self.assertFalse(errors, errors)
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
            self.assertEqual(app.button(key="pop_pause").label, "PAUSE")
            self.assertEqual(app.button(key="pop_update_results").label, "UPDATE RESULTS")
            self.assertTrue(app.get("progress"))

    def test_worker_ticks_do_not_replace_snapshot_or_query_and_render_results(self) -> None:
        initial = ui._clean_state({"watchlists": {"Cash-Settled Indexes": ["XSP"]}, "selected": ["XSP"],
                                  "settings":{"scan_depth":"Quick"}})
        def restored(vault):
            return ui._clean_state(ui.st.session_state.get("_pop_state_"+ui._memory_key(vault), initial)), True
        fixture = {"ticks":0, "budgets":[]}
        def fragment(*, run_every=None):
            fixture["interval"] = run_every
            def capture(function):
                fixture["worker"] = function
                return function
            return capture
        def advance(job, client, **kwargs):
            fixture["ticks"] += 1
            fixture["budgets"].append(kwargs)
            summary = job.summary()
            return {**summary, "activity":f"Checking page {fixture['ticks']}"}
        globals()["_progress_worker_fixture"] = fixture
        try:
            with patch.object(ui, "_load", side_effect=restored), patch.object(ui, "_MEMORY", return_value=None), \
                 patch.object(ui.st, "fragment", side_effect=fragment), patch.object(ui.ScanJob, "advance", new=advance), \
                 patch.object(ui, "_capture_results", wraps=ui._capture_results) as capture, \
                 patch.object(ui, "_show_results", wraps=ui._show_results) as show:
                app = AppTest.from_string("import streamlit as st\n"
                                          "from src.pop_lab_ui import render_pop_lab\n"
                                          "from tests.test_pop_lab_ui import _progress_worker_fixture\n"
                                          "if st.session_state.get('_test_worker_only'):\n"
                                          "    _progress_worker_fixture['worker']()\n"
                                          "else:\n"
                                          "    render_pop_lab(None,vault_key='stable-table')\n").run(timeout=20)
                app.button(key="pop_run").click().run(timeout=20)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                self.assertEqual(fixture["interval"], timedelta(seconds=1))
                self.assertTrue(fixture["budgets"])
                self.assertTrue(all(budget == {"max_reads":3,"max_models":256,"seconds":1.2}
                                    for budget in fixture["budgets"]))
                snapshot = app.session_state["_pop_result_snapshot"]
                saved = copy.deepcopy(snapshot)
                captures, renders, ticks = capture.call_count, show.call_count, fixture["ticks"]
                self.assertGreater(captures, 0)
                app.session_state["_test_worker_only"] = True
                for _ in range(3):
                    app.run(timeout=20)
                    self.assertFalse(app.exception, [repr(x) for x in app.exception])
                    self.assertIs(app.session_state["_pop_result_snapshot"], snapshot)
                    self.assertEqual(app.session_state["_pop_result_snapshot"], saved)
                self.assertEqual(fixture["ticks"], ticks+3)
                self.assertEqual(capture.call_count, captures)
                self.assertEqual(show.call_count, renders)
                self.assertFalse(app.dataframe)
                self.assertTrue(app.get("progress"))
                app.session_state["_test_worker_only"] = False
                app.run(timeout=20)
                self.assertEqual(capture.call_count, captures+1)
                self.assertEqual(show.call_count, renders+1)
                self.assertIsNot(app.session_state["_pop_result_snapshot"], snapshot)
        finally:
            del globals()["_progress_worker_fixture"]

    def test_deep_scan_retains_three_second_timer_and_full_work_quantum(self) -> None:
        initial = ui._clean_state({"watchlists":{"Cash-Settled Indexes":["XSP"]},
                                  "selected":["XSP"], "settings":{"scan_depth":"Deep"}})
        def restored(vault):
            return ui._clean_state(ui.st.session_state.get("_pop_state_"+ui._memory_key(vault), initial)), True
        intervals, budgets = [], []
        def fragment(*, run_every=None):
            intervals.append(run_every)
            return lambda function: function
        def advance(job, client, **kwargs):
            budgets.append(kwargs)
            return job.summary()
        with patch.object(ui,"_load",side_effect=restored), patch.object(ui,"_MEMORY",return_value=None), \
             patch.object(ui.st,"fragment",side_effect=fragment), patch.object(ui.ScanJob,"advance",new=advance):
            app = AppTest.from_string("from src.pop_lab_ui import render_pop_lab\n"
                                      "render_pop_lab(None,vault_key='deep-worker-policy')\n").run(timeout=20)
            app.button(key="pop_run").click().run(timeout=20)
            self.assertFalse(app.exception,[repr(x) for x in app.exception])
            self.assertEqual(intervals[-1],timedelta(seconds=3))
            self.assertTrue(budgets)
            self.assertTrue(all(budget == {"max_reads":2,"max_models":2000,"seconds":1.2}
                                for budget in budgets))

    def test_search_depth_starts_and_resets_deep_but_keeps_manual_ranked_choice(self) -> None:
        def restored(vault):
            return ui._clean_state(ui.st.session_state.get("_pop_state_"+ui._memory_key(vault))), True
        with patch.object(ui,"_load",side_effect=restored), patch.object(ui,"_MEMORY",return_value=None):
            app = AppTest.from_string("from src.pop_lab_ui import render_pop_lab\n"
                                      "render_pop_lab(None,vault_key='depth-choice')\n").run(timeout=20)
            self.assertFalse(app.exception,[repr(x) for x in app.exception])
            self.assertEqual(app.radio(key="pop_scan_depth_0").value,"Deep")
            settings = next(box for box in app.expander if box.label == "SCANNER SETTINGS")
            self.assertFalse(settings.proto.expanded)
            self.assertFalse(any(radio.key == "pop_scan_depth_0" for radio in settings.get("radio")))
            app.radio(key="pop_scan_depth_0").set_value("Ranked").run(timeout=20)
            app.run(timeout=20)
            state_key = "_pop_state_" + ui._memory_key("depth-choice")
            self.assertEqual(app.session_state[state_key]["settings"]["scan_depth"],"Deep")
            self.assertEqual(app.radio(key="pop_scan_depth_0").value,"Ranked")
            self.assertEqual(app.session_state[state_key]["settings"]["search_mode"],"Ranked")
            self.assertNotIn("_pop_job",app.session_state)
            app.button(key="pop_reset").click().run(timeout=20)
            self.assertFalse(app.exception,[repr(x) for x in app.exception])
            self.assertEqual(app.radio(key="pop_scan_depth_1").value,"Deep")
            self.assertEqual(app.session_state[state_key]["settings"]["scan_depth"],"Deep")
            self.assertEqual(app.session_state[state_key]["settings"]["search_mode"],"Deep")

    def test_quick_then_deep_resumes_saved_models_and_reads_only_deferred_chains(self) -> None:
        initial = ui._clean_state({"watchlists":{"Cash-Settled Indexes":["XSP","MRUT"]},
            "selected":["XSP","MRUT"], "settings":{"min_pop":1,"min_rr":0,"max_risk":1000,"scan_depth":"Quick"}})
        def restored(vault):
            return ui._clean_state(ui.st.session_state.get("_pop_state_"+ui._memory_key(vault), initial)), True
        client = QuickDepthClosingClient()
        globals()["_quick_depth_client"] = client
        try:
            with patch.object(ui,"_load",side_effect=restored), patch.object(ui,"_MEMORY",return_value=None):
                app = AppTest.from_string("from src.pop_lab_ui import render_pop_lab\n"
                    "from tests.test_pop_lab_ui import _quick_depth_client\n"
                    "render_pop_lab(_quick_depth_client,vault_key='quick-deep-resume')\n").run(timeout=30)
                app.button(key="pop_run").click().run(timeout=30)
                quick = self._complete_job(app)
                summary = quick.summary()
                self.assertEqual(summary["state"],"QUICK COMPLETE // LIMITED COVERAGE")
                self.assertEqual((summary["tickers_done"],summary["limited"],summary["deferred"],summary["attempted"]),
                                 (2,2,2,256))
                self.assertEqual(summary["done"],0)
                self.assertEqual(sum(call[0] == "quote" for call in client.calls),1)
                self.assertEqual(next(call[1] for call in client.calls if call[0] == "quote"),"XSP,MRUT")
                self.assertEqual([call[2] for call in client.calls if call[0] == "chain"],[client.expiry]*2)
                self.assertTrue(any("QUICK //" in item.value and "Limited coverage" in item.value for item in app.caption))
                details = next(box for box in app.expander if box.label == "DATA DETAILS / SCAN COVERAGE")
                audit_text = " ".join(item.value for item in details.get("caption"))
                self.assertIn("2 date cursors have remaining combinations; 2 dates deferred to Deep",audit_text)
                self.assertIn("not an exhaustive search",audit_text)
                saved = {ui._result_key(candidate):candidate.analysis
                         for offset in range(0,quick.result_count(),100) for candidate in quick.query(offset=offset)}
                self.assertTrue(saved)
                before = list(client.calls)
                app.radio(key="pop_scan_depth_0").set_value("Deep").run(timeout=30)
                deep = self._complete_job(app)
                self.assertFalse(quick.valid())
                self.assertEqual(deep.summary()["depth"],"Deep")
                self.assertEqual((deep.summary()["done"],deep.summary()["limited"],deep.summary()["deferred"]),(4,0,0))
                self.assertGreater(deep.summary()["attempted"],summary["attempted"])
                additional = client.calls[len(before):]
                self.assertEqual({call[0] for call in additional},{"chain"})
                self.assertEqual({(call[1],call[2]) for call in additional},
                    {(symbol,client.expiry+timedelta(days=7)) for symbol in ("XSP","MRUT")})
                self.assertEqual(len(additional),2)
                completed = {ui._result_key(candidate):candidate.analysis
                    for offset in range(0,deep.result_count(),100) for candidate in deep.query(offset=offset)}
                self.assertTrue(all(completed[key] == analysis for key,analysis in saved.items()))
                self.assertFalse(any(button.key == "pop_preview_order" for button in app.button))
        finally:
            del globals()["_quick_depth_client"]

    def test_selected_exact_legs_survive_new_ranked_match_and_falling_off_page(self) -> None:
        base, _ = _render_fixture()
        def candidate(shift, quality):
            legs = tuple(replace(leg, strike=leg.strike+shift) for leg in base.legs)
            quotes = tuple(SimpleNamespace(**{**vars(q), "strike":leg.strike, "research_only":True,
                                               "quote_type":"CLOSING"}) for q, leg in zip(base.quotes, legs))
            analysis = analyze(legs,spot=base.spot,atm_iv=base.atm_iv,
                               valuation_time=base.analysis.valuation_time,settlement_time=base.analysis.settlement_time)
            return replace(base, legs=legs, quotes=quotes, analysis=analysis, research_only=True,
                           reliability_score=quality)
        first, selected, newer = candidate(0,20), candidate(1,10), candidate(2,100)
        fixture = {"candidates":[first,selected]}
        globals()["_ranked_matches_fixture"] = fixture
        script = ("from src.pop_lab_ui import _show_results,_clean_state\n"
                  "from src.pop_lab_scan import ScanResult\n"
                  "from tests.test_pop_lab_ui import _ranked_matches_fixture\n"
                  "rows=_ranked_matches_fixture['candidates']\n"
                  "coverage=dict(state='RUNNING',requested=1,tickers_done=0,prepared=1,done=0,n=1,contracts=4,evaluated=len(rows),qualified=len(rows),attempted=len(rows),prefiltered=0,failed=0,tickers_failed=0)\n"
                  "_show_results(None,_clean_state({'settings':{'min_pop':60,'min_rr':0}}),[ScanResult(tuple(rows),len(rows),4,(),symbol='XSP')],None,coverage=coverage)\n")
        try:
            app = AppTest.from_string(script).run(timeout=20)
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
            self.assertFalse(any(x.key == "pop_selected_result" for x in app.selectbox))
            next(x for x in app.get("toggle") if x.key == "pop_show_analysis").set_value(True).run(timeout=20)
            identity = ui._result_key(selected)
            app.selectbox(key="pop_selected_result").select(identity).run(timeout=20)
            self.assertEqual(app.selectbox(key="pop_selected_result").value, identity)
            fixture["candidates"] = [newer,first,selected]
            app.run(timeout=20)
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
            self.assertEqual(app.selectbox(key="pop_selected_result").value, identity)
            self.assertEqual(ui._result_key(app.session_state["_pop_selected_candidate"]), identity)
            fixture["candidates"] = [newer,first]
            app.run(timeout=20)
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
            self.assertEqual(app.selectbox(key="pop_selected_result").value, identity)
            self.assertEqual([leg.strike for leg in app.session_state["_pop_selected_candidate"].legs],
                             [leg.strike for leg in selected.legs])
            details = next(x for x in app.expander if x.label == "DATA DETAILS / SCAN COVERAGE")
            quote_table = next(x.value for x in details.get("dataframe") if "Contract timestamp" in x.value.columns)
            self.assertEqual(quote_table["Strike"].tolist(), [leg.strike for leg in selected.legs])
            same_contract = replace(selected, score=999, analysis=replace(selected.analysis, expected_value=1000))
            self.assertEqual(ui._result_key(same_contract), identity)
            different_root = replace(selected, quotes=tuple(SimpleNamespace(**{**vars(q), "root_symbol":"SPXW"}) for q in selected.quotes))
            self.assertNotEqual(ui._result_key(different_root), identity)
            different_quantity = replace(selected, legs=(replace(selected.legs[0], quantity=2), *selected.legs[1:]))
            self.assertNotEqual(ui._result_key(different_quantity), identity)
        finally:
            del globals()["_ranked_matches_fixture"]

    def test_progress_status_reports_actual_discovery_models_and_data_gaps(self) -> None:
        summary = dict(state="RUNNING",requested=550,tickers_done=0,prepared=23,done=91,n=100,
                       evaluated=12345,qualified=16,activity="Loading SPY 2027-01-15")
        fraction, text = ui._progress_status(summary)
        self.assertEqual(fraction, 0)
        for actual in ("0/550 tickers complete", "23 checked", "91/100 dates complete", "12,345 modeled", "16 matches", summary["activity"]):
            self.assertIn(actual, text)
        self.assertNotIn("100%", text)
        paused = {**summary,"state":"PAUSED","tickers_done":4}
        self.assertEqual(ui._progress_status(paused)[0], 4/550)
        self.assertIn("PAUSED",ui._progress_status(paused)[1])
        done = {**summary,"state":"COMPLETE WITH DATA GAPS","tickers_done":550,"prepared":550}
        self.assertEqual(ui._progress_status(done)[0], 1)
        self.assertIn("COMPLETE WITH DATA GAPS",ui._progress_status(done)[1])

    def test_quick_completion_progress_and_no_matches_disclose_limited_coverage(self) -> None:
        summary = dict(state="QUICK COMPLETE // LIMITED COVERAGE",depth="Quick",requested=550,
            tickers_done=550,prepared=550,done=0,n=1100,limited=550,deferred=550,
            evaluated=12000,qualified=0,activity="Quick check finished")
        fraction,text = ui._progress_status(summary)
        self.assertEqual(fraction,1)
        self.assertIn("QUICK COMPLETE // LIMITED COVERAGE",text)
        self.assertIn("550/550 tickers checked",text)
        self.assertNotIn("dates complete",text)
        app = AppTest.from_string("from src.pop_lab_ui import _show_results,_clean_state\n"
            "from src.pop_lab_scan import ScanResult\n"
            "coverage=dict(state='QUICK COMPLETE // LIMITED COVERAGE',depth='Quick',requested=2,tickers_done=2,prepared=2,qualified=0,evaluated=128,contracts=18,limited=2,deferred=3)\n"
            "_show_results(None,_clean_state(None),[ScanResult((),128,18,(),symbol='UNIVERSE')],None,coverage=coverage)\n").run(timeout=20)
        self.assertFalse(app.exception,[repr(x) for x in app.exception])
        self.assertTrue(any("NO MATCHES IN QUICK COVERAGE" in item.value and "Deep" in item.value for item in app.info))
        details = next(box for box in app.expander if box.label == "DATA DETAILS / SCAN COVERAGE")
        self.assertFalse(details.proto.expanded)
        audit = " ".join(item.value for item in details.get("caption"))
        self.assertIn("128 prioritized combinations per ticker",audit)
        self.assertIn("2 date cursors have remaining combinations; 3 dates deferred to Deep",audit)
        self.assertIn("not an exhaustive search",audit)

    def test_compact_results_keep_numeric_precision_exact_legs_and_source_modes(self) -> None:
        base, _ = _render_fixture()
        closing = replace(base, research_only=True, quotes=tuple(SimpleNamespace(**{
            **vars(q), "research_only": True, "quote_type": "CLOSING"}) for q in base.quotes))
        american = replace(base, research_only=True,
                           research_reasons=("American short assignment risk",))
        ratio = replace(base, legs=(replace(base.legs[0], quantity=2), *base.legs[1:]))
        long_legs = (replace(base.legs[0], strike=base.spot),
                     replace(base.legs[-1], action="BUY", strike=base.spot))
        analysis = analyze(long_legs, spot=base.spot, atm_iv=base.atm_iv,
                           valuation_time=base.analysis.valuation_time,
                           settlement_time=base.analysis.settlement_time)
        unbounded = replace(base, strategy="Long straddle", legs=long_legs, analysis=analysis)
        frame = ui._compact_rows([base, closing, american, ratio, unbounded])
        self.assertEqual(list(frame.columns), ["Ticker", "POP", "Exp. Risk $", "OptionStrat", "TradingView",
                                               "Strategy", "Expiration", "Strikes", "Reward/Risk", "Data"])
        self.assertEqual(frame["Data"].tolist(), ["LIVE/DELAYED", "NOT LIVE", "RESEARCH",
                                                 "LIVE/DELAYED", "LIVE/DELAYED"])
        self.assertEqual(frame.loc[0, "Strikes"], "P:B660/S665 · C:S733/B738")
        self.assertIn("B2×660", frame.loc[3, "Strikes"])
        self.assertEqual(frame.loc[0, "POP"], round(base.analysis.pop * 100, 2))
        self.assertEqual(frame.loc[0, "Exp. Risk $"], round(base.analysis.max_loss, 2))
        self.assertTrue(math.isinf(frame.loc[4, "Reward/Risk"]))
        self.assertEqual(frame["POP"].dtype.kind, "f")
        self.assertEqual(frame["Reward/Risk"].dtype.kind, "f")
        detail_frame = ui._rows([base, unbounded])
        self.assertEqual(detail_frame["Reward/Risk"].dtype.kind, "f")
        self.assertTrue(math.isinf(detail_frame.loc[1, "Reward/Risk"]))
        columns = ui._compact_columns()
        self.assertEqual(columns["POP"]["type_config"]["format"], "%.2f%%")
        self.assertEqual(columns["Exp. Risk $"]["type_config"]["format"], "$%.2f")
        self.assertIn("interim exposure is not capped", columns["Exp. Risk $"]["help"])
        self.assertIn("preview disabled", columns["Data"]["help"])

    def test_qualified_rows_have_requested_lime_black_style_and_actual_earnings_labels(self) -> None:
        candidate, _ = _render_fixture()
        frame = ui._compact_rows([candidate], earnings={candidate.symbol: date(2027, 1, 20)})
        self.assertEqual(frame.loc[0, "Earnings"], "2027-01-20")
        self.assertEqual(ui._compact_rows([candidate], earnings={}).loc[0, "Earnings"], "Unknown")
        styled = ui._qualified_table(frame)
        self.assertIs(styled.data, frame)
        styles = styled._compute().ctx
        self.assertTrue(styles)
        self.assertTrue(all(("background-color", "#a3ff12") in props and
                            ("color", "#000000") in props for props in styles.values()))

    def test_table_links_follow_each_visible_candidate_and_keep_chart_identity(self) -> None:
        first, _ = _render_fixture()
        first = replace(first, quotes=tuple(SimpleNamespace(**{
            **vars(q), "osi_key": f"XSP{q.expiration:%y%m%d}{q.kind[0]}{round(q.strike*1000):08d}"})
            for q in first.quotes))
        second = replace(first, symbol="TLT", quotes=tuple(SimpleNamespace(**{
            **vars(q), "symbol": "TLT", "root_symbol": "TLT",
            "osi_key": q.osi_key.replace("XSP", "TLT", 1)}) for q in first.quotes))
        frame = ui._compact_rows([first, second], earnings={})
        self.assertEqual(frame["TradingView"].tolist(), [
            "https://www.tradingview.com/chart/?symbol=CBOE%3AXSP",
            "https://www.tradingview.com/chart/?symbol=TLT"])
        for index, candidate in enumerate((first, second)):
            self.assertEqual(frame.loc[index, "OptionStrat"], ui._optionstrat_url(candidate))
            self.assertTrue(frame.loc[index, "OptionStrat"])
            self.assertEqual(ui._rows([candidate]).loc[0, "TradingView"], frame.loc[index, "TradingView"])
        self.assertEqual(frame.columns[-2:].tolist(), ["Earnings", "Data"])
        self.assertEqual(ui._tradingview_url(replace(first, symbol="BRK-B")),
                         "https://www.tradingview.com/chart/?symbol=BRK.B")
        for symbol in (None, "", "XND", "MRUT", "CVX&symbol=MSFT", "https://example.com", "NASDAQ:CVX"):
            self.assertEqual(ui._tradingview_url(replace(first, symbol=symbol)), "")
        for symbol, ticker in (("SPX", "SP%3ASPX"), ("NDX", "NASDAQ%3ANDX"), ("RUT", "CBOEFTSE%3ARUT")):
            self.assertEqual(ui._tradingview_url(replace(first, symbol=symbol)),
                             "https://www.tradingview.com/chart/?symbol=" + ticker)
        columns = ui._compact_columns()
        self.assertEqual(columns["OptionStrat"]["type_config"]["display_text"], "BUILD ↗")
        self.assertEqual(columns["TradingView"]["type_config"]["display_text"], "CHART ↗")
        self.assertIn("underlying ticker", columns["TradingView"]["help"])

    def test_shortlist_all_matches_and_global_view_filters_preserve_scan_and_reads(self) -> None:
        initial = ui._clean_state({"watchlists": {"Cash-Settled Indexes": ["XSP", "MRUT"]},
                                  "selected": ["XSP", "MRUT"], "settings": {"min_pop": 60, "min_rr": 0}})
        def restored(vault):
            return ui._clean_state(ui.st.session_state.get("_pop_state_" + ui._memory_key(vault), initial)), True
        client = MultiCombinationClosingClient()
        globals()["_multi_match_client"] = client
        try:
            with patch.object(ui, "_load", side_effect=restored), patch.object(ui, "_MEMORY", return_value=None):
                app = AppTest.from_string("from src.pop_lab_ui import render_pop_lab\n"
                                          "from tests.test_pop_lab_ui import _multi_match_client\n"
                                          "render_pop_lab(_multi_match_client, vault_key='view-filters')\n").run(timeout=30)
                app.button(key="pop_run").click().run(timeout=30)
                job = self._complete_job(app)
                summary, settings, calls, generation = job.summary(), job.settings(), list(client.calls), job.generation
                all_matches, shortlist = job.query(limit=1000), job.query(grouped=True, limit=1000)
                self.assertGreater(len(all_matches), len(shortlist))
                self.assertLess(len(all_matches), 100)
                self.assertEqual(app.radio(key="pop_result_view").value, "Shortlist")
                compact = next(frame.value for frame in app.dataframe if "Strikes" in frame.value.columns)
                self.assertEqual(len(compact), len(shortlist))
                self.assertEqual(len(compact.drop_duplicates(["Ticker", "Strategy", "Expiration"])), len(compact))
                self.assertEqual(app.session_state["_pop_result_snapshot"]["summary"]["view_count"], len(shortlist))
                self.assertFalse(any(box.key == "pop_selected_result" for box in app.selectbox))
                self.assertFalse(app.get("plotly_chart"))
                app.radio(key="pop_result_view").set_value("All matches").run(timeout=30)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                compact = next(frame.value for frame in app.dataframe if "Strikes" in frame.value.columns)
                self.assertEqual(len(compact), len(all_matches))
                self.assertGreater(len(compact), len(compact.drop_duplicates(["Ticker", "Strategy", "Expiration"])))
                app.session_state["pop_result_page"] = 5
                app.selectbox(key="pop_result_symbol").select("MRUT").run(timeout=30)
                self.assertEqual(app.session_state["pop_result_page"], 1)
                compact = next(frame.value for frame in app.dataframe if "Strikes" in frame.value.columns)
                self.assertEqual(set(compact["Ticker"]), {"MRUT"})
                selected_strategy = compact["Strategy"].iloc[0]
                app.selectbox(key="pop_result_strategy").select(selected_strategy).run(timeout=30)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                compact = next(frame.value for frame in app.dataframe if "Strikes" in frame.value.columns)
                expected = job.query(symbol="MRUT", strategy=selected_strategy, limit=1000)
                self.assertEqual(len(compact), len(expected))
                self.assertEqual(set(compact["Ticker"]), {"MRUT"})
                self.assertEqual(set(compact["Strategy"]), {selected_strategy})
                self.assertEqual(app.session_state["_pop_result_snapshot"]["summary"]["view_count"], len(expected))
                self.assertTrue((compact["Data"] == "NOT LIVE").all())
                self.assertEqual(app.session_state["_pop_job"].generation, generation)
                self.assertEqual(job.settings(), settings)
                self.assertEqual((job.summary()["attempted"], job.summary()["evaluated"], job.summary()["qualified"]),
                                 (summary["attempted"], summary["evaluated"], summary["qualified"]))
                self.assertEqual(client.calls, calls)
        finally:
            del globals()["_multi_match_client"]

    def test_near_matches_stay_collapsed_with_no_qualifying_results(self) -> None:
        candidate, batch = _render_fixture()
        globals()["_rejected_compact_batch"] = batch
        try:
            app = AppTest.from_string("from src.pop_lab_ui import _show_results,_clean_state\n"
                                      "from tests.test_pop_lab_ui import _rejected_compact_batch\n"
                                      "coverage=dict(state='COMPLETE',requested=1,prepared=1,qualified=0,evaluated=1,contracts=4)\n"
                                      "_show_results(None,_clean_state({'settings':{'min_pop':99,'min_rr':0}}),[_rejected_compact_batch],None,coverage=coverage)\n").run(timeout=20)
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
            near = next(box for box in app.expander if box.label.startswith("NEAR MATCHES / REJECTED"))
            self.assertFalse(near.proto.expanded)
            table = next(frame.value for frame in near.get("dataframe"))
            self.assertEqual(len(table), 1)
            self.assertIn("POP", table.loc[0, "Failed requirements"])
            audit = next(box for box in app.expander if box.label == "DATA DETAILS / SCAN COVERAGE")
            self.assertFalse(audit.proto.expanded)
            self.assertFalse(app.get("plotly_chart"))
        finally:
            del globals()["_rejected_compact_batch"]

    def test_exact_pop_rejected_sampling_is_disclosed_inside_collapsed_table(self) -> None:
        _, batch = _render_fixture()
        globals()["_pop_fast_reject_fixture"] = batch
        try:
            for sampled in (False, True):
                with self.subTest(sampled=sampled):
                    app = AppTest.from_string(
                        "from src.pop_lab_ui import _show_results,_clean_state\n"
                        "from tests.test_pop_lab_ui import _pop_fast_reject_fixture\n"
                        f"coverage=dict(state='COMPLETE',requested=1,prepared=1,qualified=0,evaluated=2501,contracts=4,rejected_sampled={sampled!r},probability_only=2500)\n"
                        "_show_results(None,_clean_state({'settings':{'min_pop':99,'min_rr':0}}),[_pop_fast_reject_fixture],None,coverage=coverage)\n"
                    ).run(timeout=20)
                    self.assertFalse(app.exception, [repr(x) for x in app.exception])
                    near = next(box for box in app.expander if box.label.startswith("NEAR MATCHES / REJECTED"))
                    self.assertFalse(near.proto.expanded)
                    captions = [item.value for item in near.get("caption")]
                    self.assertEqual(bool(captions), sampled)
                    if sampled:
                        self.assertIn("2,500 additional combinations", captions[0])
                        self.assertIn("qualifying results receive full analysis", captions[0])
                    table = next(frame.value for frame in near.get("dataframe"))
                    self.assertEqual(len(table), 1)
                    self.assertIn("POP", table.loc[0, "Failed requirements"])
        finally:
            del globals()["_pop_fast_reject_fixture"]

    def test_clicking_compact_row_opens_exact_candidate_and_does_not_override_later_selection(self) -> None:
        base, _ = _render_fixture()
        closing = replace(base, research_only=True, quotes=tuple(SimpleNamespace(**{
            **vars(q), "research_only": True, "quote_type": "CLOSING"}) for q in base.quotes))
        second_legs = tuple(replace(leg, strike=leg.strike+1) for leg in closing.legs)
        second_analysis = analyze(second_legs, spot=base.spot, atm_iv=base.atm_iv,
                                  valuation_time=base.analysis.valuation_time,
                                  settlement_time=base.analysis.settlement_time)
        second = replace(closing, legs=second_legs, analysis=second_analysis,
                         quotes=tuple(SimpleNamespace(**{**vars(q), "strike":q.strike+1}) for q in closing.quotes),
                         score=closing.score-1)
        globals()["_row_choice_fixture"] = ScanResult((closing,second),2,8,(),symbol="XSP")
        original = ui.st.dataframe
        def dataframe(data, *args, **kwargs):
            result = original(data, *args, **kwargs)
            return {"selection":{"rows":[1]}} if "Strikes" in data.columns else result
        numerical = SimpleNamespace(pop=.86,pop_disagreement_pp=0.,samples=100,consistent_at_99_percent=True)
        try:
            with patch.object(ui.st,"dataframe",side_effect=dataframe), patch.object(ui,"_show_chart"), \
                 patch.object(ui,"_selected_checks",return_value=numerical):
                app = AppTest.from_string("from src.pop_lab_ui import _show_results,_clean_state\n"
                                          "from tests.test_pop_lab_ui import _row_choice_fixture\n"
                                          "coverage=dict(state='COMPLETE',requested=1,prepared=1,qualified=2,evaluated=2,contracts=8,source_research=True)\n"
                                          "_show_results(None,_clean_state({'settings':{'min_pop':60,'min_rr':0}}),[_row_choice_fixture],None,coverage=coverage)\n").run(timeout=20)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                # The visible table determines the exact row chosen, independently of ranking.
                table = next(frame.value for frame in app.dataframe if "Strikes" in frame.value.columns)
                selected = app.session_state["_pop_selected_candidate"]
                self.assertEqual(ui._compact_rows([selected]).iloc[0]["Strikes"], table.iloc[1]["Strikes"])
                self.assertTrue(next(toggle for toggle in app.get("toggle") if toggle.key == "pop_show_analysis").value)
                audit = next(frame.value for frame in app.dataframe if "Contract timestamp" in frame.value.columns)
                self.assertEqual(audit["Strike"].tolist(), [leg.strike for leg in selected.legs])
                other = next(candidate for candidate in (closing,second) if ui._result_key(candidate) != ui._result_key(selected))
                app.selectbox(key="pop_selected_result").select(ui._result_key(other)).run(timeout=20)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                self.assertEqual(ui._result_key(app.session_state["_pop_selected_candidate"]), ui._result_key(other))
                self.assertFalse(any(button.key == "pop_preview_order" for button in app.button))
        finally:
            del globals()["_row_choice_fixture"]

    def test_visible_row_callback_pins_exact_contracts_before_new_rankings_are_queried(self) -> None:
        base, _ = _render_fixture()
        def shifted(shift):
            legs = tuple(replace(leg, strike=leg.strike+shift) for leg in base.legs)
            analysis = analyze(legs, spot=base.spot, atm_iv=base.atm_iv,
                               valuation_time=base.analysis.valuation_time,
                               settlement_time=base.analysis.settlement_time)
            quotes = tuple(SimpleNamespace(**{**vars(q), "strike":leg.strike,
                "research_only":True,"quote_type":"CLOSING"}) for q,leg in zip(base.quotes,legs))
            return replace(base,legs=legs,analysis=analysis,quotes=quotes,research_only=True)
        first, second, newer = shifted(0), shifted(1), shifted(2)
        fixture = {"candidates":[first,second], "click":False}
        globals()["_visible_row_callback_fixture"] = fixture
        original = ui.st.dataframe
        def dataframe(data,*args,**kwargs):
            result = original(data,*args,**kwargs)
            if "Strikes" in data.columns:
                fixture["key"], fixture["callback"] = kwargs["key"], kwargs["on_select"]
                return {"selection":{"rows":[]}}
            return result
        numerical = SimpleNamespace(pop=.86,pop_disagreement_pp=0.,samples=100,consistent_at_99_percent=True)
        try:
            with patch.object(ui.st,"dataframe",side_effect=dataframe), patch.object(ui,"_show_chart"), \
                 patch.object(ui,"_selected_checks",return_value=numerical):
                app = AppTest.from_string("import streamlit as st\n"
                                          "from src.pop_lab_ui import _show_results,_clean_state\n"
                                          "from src.pop_lab_scan import ScanResult\n"
                                          "from tests.test_pop_lab_ui import _visible_row_callback_fixture as fixture\n"
                                          "if fixture['click']:\n"
                                          "    st.session_state[fixture['key']]={'selection':{'rows':[1]}}\n"
                                          "    fixture['callback']()\n"
                                          "    fixture['click']=False\n"
                                          "rows=fixture['candidates']\n"
                                          "coverage=dict(state='RUNNING',requested=1,prepared=1,qualified=2,evaluated=2,contracts=8,source_research=True,view_count=len(rows))\n"
                                          "_show_results(None,_clean_state({'settings':{'min_pop':60,'min_rr':0}}),[ScanResult(tuple(rows),2,8,(),symbol='XSP')],None,coverage=coverage)\n").run(timeout=20)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                visible = next(frame.value for frame in app.dataframe if "Strikes" in frame.value.columns)
                chosen = next(candidate for candidate in (first,second)
                              if ui._compact_rows([candidate]).loc[0,"Strikes"] == visible.iloc[1]["Strikes"])
                other = first if chosen is second else second
                old_key = fixture["key"]
                fixture.update(candidates=[newer,other], click=True)
                app.run(timeout=20)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                self.assertNotEqual(fixture["key"], old_key)
                self.assertEqual(app.selectbox(key="pop_selected_result").value, ui._result_key(chosen))
                self.assertEqual(ui._result_key(app.session_state["_pop_selected_candidate"]), ui._result_key(chosen))
                audit = next(frame.value for frame in app.dataframe if "Contract timestamp" in frame.value.columns)
                self.assertEqual(audit["Strike"].tolist(), [leg.strike for leg in chosen.legs])
                app.selectbox(key="pop_selected_result").select(ui._result_key(other)).run(timeout=20)
                self.assertEqual(ui._result_key(app.session_state["_pop_selected_candidate"]), ui._result_key(other))
                self.assertFalse(any(button.key == "pop_preview_order" for button in app.button))
                app.session_state["_pop_selected_candidate"] = replace(other,
                    research_reasons=("American shorts: interim assignment exposure is not bounded",))
                fixture["candidates"] = []
                app.run(timeout=20)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                self.assertTrue(any("No matches for these view filters" in item.value for item in app.info))
                self.assertEqual(app.selectbox(key="pop_selected_result").value, ui._result_key(other))
                self.assertTrue(any("AMERICAN SHORTS" in item.value and "not capped" in item.value for item in app.caption))
                self.assertTrue(any("CLOSING SNAPSHOT // NOT LIVE" in item.value for item in app.caption))
                audit = next(frame.value for frame in app.dataframe if "Contract timestamp" in frame.value.columns)
                self.assertEqual(audit["Strike"].tolist(), [leg.strike for leg in other.legs])
                self.assertFalse(any(button.key == "pop_preview_order" for button in app.button))
        finally:
            del globals()["_visible_row_callback_fixture"]

    def test_deselecting_then_reselecting_same_row_is_a_new_exact_selection(self) -> None:
        first, _ = _render_fixture()
        second = replace(first, legs=(replace(first.legs[0], strike=first.legs[0].strike+1), *first.legs[1:]))
        session = {}
        with patch.object(ui, "st", SimpleNamespace(session_state=session)):
            ui._select_compact_row("grid", [first,second], {"selection":{"rows":[1]}})
            self.assertEqual(session["pop_selected_result"], ui._result_key(second))
            session["pop_selected_result"] = ui._result_key(first)
            session["_pop_selected_candidate"] = first
            ui._select_compact_row("grid", [first,second], {"selection":{"rows":[]}})
            self.assertEqual(session["pop_selected_result"], ui._result_key(first))
            ui._select_compact_row("grid", [first,second], {"selection":{"rows":[1]}})
            self.assertEqual(session["pop_selected_result"], ui._result_key(second))

    def test_hidden_trade_details_restore_the_exact_nondefault_selection(self) -> None:
        base, _ = _render_fixture()
        def shifted(shift, reliability=50):
            legs = tuple(replace(leg,strike=leg.strike+shift) for leg in base.legs)
            analysis = analyze(legs,spot=base.spot,atm_iv=base.atm_iv,
                               valuation_time=base.analysis.valuation_time,
                               settlement_time=base.analysis.settlement_time)
            quotes = tuple(SimpleNamespace(**{**vars(q),"strike":leg.strike,
                "research_only":True,"quote_type":"CLOSING"}) for q,leg in zip(base.quotes,legs))
            return replace(base,legs=legs,analysis=analysis,quotes=quotes,research_only=True,
                           reliability_score=reliability)
        rows = (shifted(0,20), shifted(1,10))
        fixture = {"rows":rows}
        globals()["_hidden_selection_fixture"] = fixture
        numerical = SimpleNamespace(pop=.86,pop_disagreement_pp=0.,samples=100,consistent_at_99_percent=True)
        try:
            with patch.object(ui,"_show_chart"), patch.object(ui,"_selected_checks",return_value=numerical):
                app = AppTest.from_string("from src.pop_lab_ui import _show_results,_clean_state\n"
                                          "from src.pop_lab_scan import ScanResult\n"
                                          "from tests.test_pop_lab_ui import _hidden_selection_fixture\n"
                                          "rows=_hidden_selection_fixture['rows']\n"
                                          "coverage=dict(state='COMPLETE',requested=1,prepared=1,qualified=len(rows),evaluated=len(rows),contracts=8,source_research=True,view_count=len(rows))\n"
                                          "_show_results(None,_clean_state({'settings':{'min_pop':60,'min_rr':0}}),[ScanResult(tuple(rows),len(rows),8,(),symbol='XSP')],None,coverage=coverage)\n").run(timeout=20)
                def toggle(value):
                    next(t for t in app.get("toggle") if t.key == "pop_show_analysis").set_value(value).run(timeout=20)
                    self.assertFalse(app.exception,[repr(x) for x in app.exception])
                toggle(True)
                default = app.selectbox(key="pop_selected_result").value
                chosen = next(candidate for candidate in rows if ui._result_key(candidate) != default)
                identity = ui._result_key(chosen)
                app.selectbox(key="pop_selected_result").select(identity).run(timeout=20)
                self.assertFalse(app.exception,[repr(x) for x in app.exception])
                self.assertEqual(app.selectbox(key="pop_selected_result").value,identity)
                toggle(False)
                self.assertFalse(any(box.key == "pop_selected_result" for box in app.selectbox))
                fixture["rows"] = (shifted(2,100), *rows)
                app.run(timeout=20)
                self.assertFalse(app.exception,[repr(x) for x in app.exception])
                self.assertEqual(ui._result_key(app.session_state["_pop_selected_candidate"]),identity)
                toggle(True)
                picker = app.selectbox(key="pop_selected_result")
                self.assertEqual(picker.value,identity)
                expected_label = (chosen.symbol + " / " + chosen.strategy + " / " + chosen.expiry.isoformat() +
                                  " / " + ", ".join(f"{leg.action[0]}{leg.kind[0]}{leg.strike:g}" for leg in chosen.legs))
                self.assertNotEqual(picker.proto.options[0], expected_label)
                self.assertTrue(picker.proto.set_value)
                self.assertEqual(picker.proto.raw_value, expected_label)
                self.assertEqual(ui._result_key(app.session_state["_pop_selected_candidate"]),identity)
                audit = next(frame.value for frame in app.dataframe if "Contract timestamp" in frame.value.columns)
                self.assertEqual(audit["Strike"].tolist(),[leg.strike for leg in chosen.legs])
                self.assertTrue(audit["Source"].str.contains("NOT LIVE").all())
                self.assertFalse(any(button.key == "pop_preview_order" for button in app.button))
        finally:
            del globals()["_hidden_selection_fixture"]

    def test_deep_defaults_preserve_optional_ranked_and_disclose_its_scope(self) -> None:
        fresh = ui._clean_state(None)["settings"]
        self.assertEqual((fresh["search_mode"],fresh["ranked_version"],fresh["scan_depth"]),("Deep",1,"Deep"))
        self.assertIs(type(fresh["ranked_version"]),int)
        for depth in ("Quick","Deep"):
            old=ui._clean_state({"settings":{"scan_depth":depth}})["settings"]
            self.assertEqual((old["search_mode"],old["scan_depth"]),("Deep",depth))
        chosen=ui._clean_state({"settings":{"scan_depth":"Quick","search_mode":"Ranked"}})["settings"]
        self.assertEqual(chosen["scan_depth"],"Deep")
        self.assertIn("64 model candidates/date",ui._criteria_caption(chosen))
        self.assertIn("not exhaustive",ui._criteria_caption(chosen))
        fraction,text=ui._progress_status({"search_mode":"Ranked","state":"COMPLETE",
            "tickers_done":503,"requested":503,"evaluated":1000,"qualified":20,"activity":"Saved"})
        self.assertEqual(fraction,1)
        self.assertIn("RANKED // COMPLETE",text)
        self.assertIn("bounded combinations; not exhaustive",text)

    def test_watchlist_text_and_defaults(self) -> None:
        state = ui._clean_state(None)
        self.assertEqual(state["settings"]["min_pop"], 80)
        self.assertEqual(state["settings"]["min_rr"], 2.0)
        self.assertEqual(state["settings"]["max_risk"], 500.0)
        self.assertEqual(state["selected_list"], "Cash-Settled Indexes")
        self.assertEqual(state["watchlists"]["Cash-Settled Indexes"][0], "XSP")
        self.assertTrue(state["settings"]["allow_closing"])
        self.assertEqual(state["settings"]["scan_depth"], "Deep")
        self.assertEqual(state["settings"]["search_mode"], "Deep")
        self.assertEqual(ui._tickers("xsp,spy\nQQQ\nXSP; BAD!, RUT"), ["XSP", "SPY", "QQQ", "RUT"])

    def test_legacy_preferences_drop_removed_filters_and_keep_current_pop_and_risk(self) -> None:
        old = {"min_pop":80, "max_risk":800, "mode":"High Probability Mode", "relax_rr":True,
               "min_rr":2, "min_dte":90, "max_dte":91, "min_oi":99999, "min_volume":99999,
               "max_spread":.01, "max_abs_delta":0, "min_em_protection":500,
               "credit_target":99, "debit_target":999, "earnings_avoid_days":0}
        settings = ui._clean_state({"settings":old})["settings"]
        self.assertEqual((settings["min_pop"], settings["max_risk"], settings["min_rr"]), (80,800,2))
        self.assertEqual(settings["filter_policy_version"],2)
        self.assertTrue(settings["min_pop_enabled"] and settings["max_risk_enabled"])
        self.assertFalse(settings["min_rr_enabled"])
        self.assertEqual((settings["min_volume_enabled"],settings["min_volume"]),(False,1))
        self.assertEqual((settings["earnings_avoid_days_enabled"],settings["earnings_avoid_days"]),(False,7))
        for key in ("min_dte","max_dte","min_oi","max_spread","max_abs_delta","min_em_protection","credit_target","debit_target"):
            self.assertIsNone(settings[key],key)
        self.assertIn("All available unexpired expirations",ui._criteria_caption(settings))
        self.assertNotIn("90–91",ui._criteria_caption(settings))
        positive=ui._clean_state({"settings":{**old,"earnings_avoid_days":9}})["settings"]
        self.assertTrue(positive["earnings_avoid_days_enabled"])
        self.assertEqual(positive["earnings_avoid_days"],9)

    def test_optional_filters_retain_values_across_off_on_and_render_no_removed_controls(self) -> None:
        initial=ui._clean_state({"execution":"Browser session","settings":{
            **ui.DEFAULT_SETTINGS,"max_risk":800,"min_volume":37,"min_volume_enabled":True,
            "earnings_avoid_days":9,"earnings_avoid_days_enabled":True,"strategy":"Long straddle"}})
        def restored(vault):
            return ui._clean_state(ui.st.session_state.get("_pop_state_"+ui._memory_key(vault),initial)),True
        with patch.object(ui,"_load",side_effect=restored),patch.object(ui,"_MEMORY",return_value=None), \
             patch.object(ui,"load_symbol",side_effect=AssertionError("Filter edit read market data")):
            app=AppTest.from_string("from src.pop_lab_ui import render_pop_lab\nrender_pop_lab(None,vault_key='toggle-values')").run(timeout=30)
            self.assertFalse(app.exception,[repr(x) for x in app.exception])
            retired={"MIN DTE","MAX DTE","MIN OPEN INTEREST","MAX SPREAD $","MAX |NET DELTA|",
                     "MIN MOVE PROTECTION %","CREDIT PROFIT TARGET %","DEBIT PROFIT TARGET %"}
            self.assertFalse(retired & {item.label for item in app.number_input})
            self.assertFalse(any(item.label=="TRADING MODE" for item in app.selectbox))
            values={"min_pop":80,"min_rr":2.0,"max_risk":800.,"min_volume":37,"earnings_avoid_days":9,"strategy":"Long straddle"}
            for enabled in (False,True):
                for key,value in values.items():
                    next(t for t in app.get("toggle") if t.key==f"pop_control_{key}_enabled_0").set_value(enabled).run(timeout=30)
                    self.assertFalse(app.exception,[repr(x) for x in app.exception])
                app.run(timeout=30)
                state=app.session_state["_pop_state_"+ui._memory_key("toggle-values")]["settings"]
                for key,value in values.items():
                    self.assertEqual(state[key],value,key)
                    control=(app.selectbox(key="pop_control_strategy_0") if key=="strategy" else
                             app.number_input(key="pop_lab_threshold" if key=="min_pop" else f"pop_control_{key}_0"))
                    self.assertEqual(control.disabled,not enabled,key)
                self.assertEqual(app.button(key="pop_preset_80").disabled,not enabled)
                self.assertNotIn("_pop_job",app.session_state)

    def test_legacy_unsupported_switches_cannot_silently_disable_migrated_filters(self) -> None:
        old={"min_pop":80,"max_risk":800,"strategy":"Long strangle","assignment_free":False,"cash_only":True,
             "min_pop_enabled":False,"max_risk_enabled":False,"strategy_enabled":False,"min_rr_enabled":False}
        for version in (None,1,2.0,"2",True):
            with self.subTest(version=version):
                settings=ui._clean_state({"settings":{**old,"filter_policy_version":version}})["settings"]
                self.assertTrue(all(settings[key] for key in ("min_pop_enabled","max_risk_enabled","strategy_enabled","min_rr_enabled")))
                self.assertEqual((settings["min_pop"],settings["max_risk"],settings["strategy"]),(80,800,"Long strangle"))
                self.assertFalse(settings["assignment_free"])
                self.assertTrue(settings["cash_only"])
        modern=ui._clean_state({"settings":{**old,"filter_policy_version":2}})["settings"]
        self.assertFalse(any(modern[key] for key in ("min_pop_enabled","max_risk_enabled","strategy_enabled","min_rr_enabled")))

    def test_disabled_filters_change_real_qualification_without_erasing_their_values(self) -> None:
        candidate,_=_render_fixture()
        settings=ui._clean_state({"settings":{**ui.DEFAULT_SETTINGS,"min_rr_enabled":False,"max_risk":800}})["settings"]
        self.assertFalse(ui.qualification(candidate,settings))
        high={**settings,"min_pop":99}
        self.assertTrue(any("POP below" in reason for reason in ui.qualification(candidate,high)))
        self.assertFalse(ui.qualification(candidate,{**high,"min_pop_enabled":False}))
        low={**settings,"max_risk":1}
        self.assertTrue(any("Maximum loss" in reason for reason in ui.qualification(candidate,low)))
        self.assertFalse(ui.qualification(candidate,{**low,"max_risk_enabled":False}))
        missing=replace(candidate,quotes=tuple(SimpleNamespace(**{**vars(q),"volume":None}) for q in candidate.quotes))
        volume={**settings,"min_volume":1,"min_volume_enabled":True}
        self.assertTrue(any("volume" in reason for reason in ui.qualification(missing,volume)))
        self.assertFalse(ui.qualification(missing,{**volume,"min_volume_enabled":False}))

    def test_saved_source_window_note_never_claims_unrecorded_expirations(self) -> None:
        self.assertEqual(ui._source_window_note({"expiration_scope_limited":False}),"")
        note=ui._source_window_note({"expiration_scope_limited":True,"source_min_dte":1,"source_max_dte":120})
        self.assertIn("original 1–120 DTE window",note)
        self.assertIn("outside that window were not captured",note)
        self.assertNotIn("None",ui._source_window_note({"expiration_scope_limited":True}))

    def test_strategy_toggle_reenumerates_legacy_in_memory_sources_without_market_reads(self) -> None:
        candidate,batch=_render_fixture()
        initial=ui._clean_state({"execution":"Browser session","selected":["XSP"],
            "watchlists":{"Cash-Settled Indexes":["XSP"]},"settings":{
                **ui.DEFAULT_SETTINGS,"strategy":"Iron condor","min_rr_enabled":False}})
        stamp=candidate.analysis.valuation_time
        loaded=LoadedSymbol("XSP",candidate.spot,candidate.quotes,(candidate.expiry,),(),stamp,
            SpotQuote("XSP",candidate.spot,"LAST",stamp,"REALTIME","INDEX",None),(),True)
        globals()["_strategy_toggle_sources"]=(initial,batch,loaded)
        def restored(vault):
            return ui._clean_state(ui.st.session_state.get("_pop_state_"+ui._memory_key(vault),initial)),True
        script=("import streamlit as st\nfrom src import pop_lab_ui as ui\n"
                "from tests.test_pop_lab_ui import _strategy_toggle_sources\n"
                "state,batch,loaded=_strategy_toggle_sources\n"
                "st.session_state.setdefault('_pop_scope',ui._scope_key(['XSP'],state['settings']))\n"
                "st.session_state.setdefault('_pop_math_signature',('Natural','Iron condor',.65,0.,True))\n"
                "st.session_state.setdefault('_pop_batches',[batch])\n"
                "st.session_state.setdefault('_pop_loaded',{'XSP':loaded})\n"
                "ui.render_pop_lab(None,vault_key='strategy-toggle')\n")
        try:
            with patch.object(ui,"_load",side_effect=restored),patch.object(ui,"_MEMORY",return_value=None), \
                 patch.object(ui,"scan_symbol",return_value=batch) as scan,patch.object(ui,"_preview"), \
                 patch.object(ui,"_show_chart"),patch.object(ui,"_selected_checks",return_value=SimpleNamespace(
                     pop=.86,pop_disagreement_pp=0,samples=100,consistent_at_99_percent=True)), \
                 patch.object(ui,"load_symbol",side_effect=AssertionError("Strategy edit downloaded quotes")):
                app=AppTest.from_string(script).run(timeout=30)
                self.assertFalse(app.exception,[repr(x) for x in app.exception]);scan.assert_not_called()
                for enabled,count,effective in ((False,1,"Automatic"),(True,2,"Iron condor")):
                    next(t for t in app.get("toggle") if t.key=="pop_control_strategy_enabled_0").set_value(enabled).run(timeout=30)
                    self.assertFalse(app.exception,[repr(x) for x in app.exception])
                    self.assertEqual(scan.call_count,count)
                    self.assertEqual(ui.selected_strategy(scan.call_args.args[4]),effective)
                    self.assertEqual(app.selectbox(key="pop_control_strategy_0").value,"Iron condor")
        finally:
            del globals()["_strategy_toggle_sources"]

    def test_clean_state_clamps_inputs_and_keeps_custom_watchlists(self) -> None:
        restored = ui._clean_state({
            "settings": {"min_pop": 105, "min_rr": float("nan"), "max_dte": -2,
                         "max_contracts": 200, "mode": "unknown", "auto_refresh": True, "scan_depth":"invalid"},
            "watchlists": {"My symbols": ["aapl", "msft", "aapl", "bad!", "XSP"]},
            "selected_list": "My symbols", "selected": ["msft", "aapl"],
            "revision": 7,
        })
        self.assertEqual(restored["settings"]["min_pop"], 99)
        self.assertEqual(restored["settings"]["max_contracts"], 100)
        self.assertEqual(restored["settings"]["min_rr"], 2.0)
        self.assertEqual(restored["settings"]["mode"], "Strict Mode")
        self.assertEqual(restored["settings"]["scan_depth"], "Deep")
        self.assertEqual(restored["settings"]["search_mode"], "Deep")
        self.assertEqual(restored["watchlists"]["My symbols"], ["AAPL", "MSFT", "XSP"])
        self.assertEqual(restored["selected"], ["MSFT", "AAPL"])

    def test_new_ui_session_starts_deep_without_changing_saved_job_settings(self) -> None:
        for saved_depth in ("Ranked", "Quick"):
            with self.subTest(saved_depth=saved_depth):
                browser = {"settings": {**ui.DEFAULT_SETTINGS, "search_mode": "Ranked" if saved_depth == "Ranked" else "Deep",
                                         "scan_depth": "Quick" if saved_depth == "Quick" else "Deep", "max_risk": 800},
                           "selected": ["XSP"], "revision": 4}
                original = copy.deepcopy(browser)
                session = {}
                def memory(**kwargs):
                    return {"source": "browser", "state": browser}
                fake_st = SimpleNamespace(session_state=session, container=lambda **_: nullcontext(), rerun=Mock())
                with patch.object(ui, "st", fake_st), patch.object(ui, "_MEMORY", side_effect=memory):
                    state, ready = ui._load("deep-session")
                    self.assertFalse(ready)
                    self.assertEqual((state["settings"]["search_mode"], state["settings"]["scan_depth"]), ("Deep", "Deep"))
                    self.assertEqual(state["settings"]["max_risk"], 800)
                    self.assertEqual(browser, original)
                    ui._save("deep-session", state, {**state, "settings": {**state["settings"], "search_mode": "Ranked"}})
                    chosen, ready = ui._load("deep-session")
                    self.assertTrue(ready)
                    self.assertEqual(chosen["settings"]["search_mode"], "Ranked")
                    self.assertEqual(browser, original)
                with patch.object(ui, "st", SimpleNamespace(session_state={}, container=lambda **_: nullcontext(), rerun=Mock())), \
                     patch.object(ui, "_MEMORY", side_effect=memory):
                    restarted, _ = ui._load("deep-session")
                    self.assertEqual((restarted["settings"]["search_mode"], restarted["settings"]["scan_depth"]), ("Deep", "Deep"))

    def test_scan_activity_is_private_accessible_escaped_and_inactive_is_empty(self) -> None:
        with patch.object(ui.st, "html") as render:
            ui._scan_activity(False, "Complete")
            render.assert_not_called()
            ui._scan_activity(True, '<script>alert("x")</script> & scan')
            markup = render.call_args.args[0]
        self.assertIn('class="pop-scan-activity" role="status" aria-live="polite"', markup)
        self.assertIn('aria-hidden="true"', markup)
        self.assertIn('&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; scan', markup)
        self.assertNotIn('<script>', markup)
        self.assertIn('.pop-scan-activity .pop-scan-ring', markup)
        self.assertIn('currentColor', markup)
        self.assertIn('border-radius:50%!important', markup)
        self.assertIn('prefers-reduced-motion:reduce', markup)
        self.assertIn('animation:none', markup)

    def test_browser_memory_uses_independent_namespace_and_revision(self) -> None:
        session = {}
        writes = []

        def memory(**kwargs):
            writes.append(copy.deepcopy(kwargs))
            return {"source": "browser", "state": {"settings": {"min_pop": 90},
                                                    "watchlists": {"Cash-Settled Indexes": ["XSP"]},
                                                    "selected": ["XSP"], "revision": 4}}

        fake_st = SimpleNamespace(session_state=session, container=lambda **_: nullcontext(), rerun=Mock())
        with patch.object(ui, "st", fake_st), patch.object(ui, "_MEMORY", side_effect=memory):
            state, ready = ui._load("one-vault")
            self.assertFalse(ready)
            self.assertEqual(state["settings"]["min_pop"], 90)
            state, ready = ui._load("one-vault")
            self.assertTrue(ready)
            saved = ui._save("one-vault", state,
                             {**state, "settings": {**state["settings"], "min_pop": 75}})
            self.assertEqual(saved["revision"], 5)
            self.assertEqual(saved["settings"]["min_pop"], 75)
            self.assertEqual(writes[-1]["server_state"], saved)
            self.assertTrue(writes[-1]["storage_key"].startswith("raj-terminal-pop-lab-v1:"))
            self.assertNotEqual(ui._memory_key("one-vault"), ui._memory_key("other-vault"))

    def test_mobile_card_rules_are_scoped_to_pop_lab(self) -> None:
        captured = []
        with patch.object(ui.st, "markdown", side_effect=lambda markup, **kwargs: captured.append(markup)):
            ui._style()
        self.assertIn("@media(max-width:600px)", captured[0])
        self.assertIn("grid-template-columns:repeat(2,minmax(0,1fr))", captured[0])
        self.assertIn(".st-key-pop_lab .pl-card", captured[0])
        self.assertIn("-webkit-text-fill-color:#f7f7f7!important", captured[0])
        self.assertIn(".st-key-pop_lab_criteria", captured[0])
        self.assertNotIn("st.button =", captured[0])

    def test_actual_streamlit_controls_change_pop_without_chain_download(self) -> None:
        def browser_loaded(vault: str):
            key = "_pop_state_" + ui._memory_key(vault)
            return ui._clean_state(ui.st.session_state.get(key)), True

        with patch.object(ui, "_load", side_effect=browser_loaded), \
             patch.object(ui, "_MEMORY", return_value={"source": "empty"}), \
             patch.object(ui, "load_symbol", side_effect=AssertionError("POP edit downloaded chain")):
            app = AppTest.from_string("from src.pop_lab_ui import render_pop_lab\n"
                                      "render_pop_lab(None, vault_key='synthetic')").run(timeout=20)
            self.assertFalse(app.exception)
            self.assertEqual(app.number_input(key="pop_lab_threshold").value, 80)
            app.button(key="pop_preset_90").click().run(timeout=20)
            self.assertFalse(app.exception)
            self.assertEqual(app.number_input(key="pop_lab_threshold").value, 90)
            key = "_pop_state_" + ui._memory_key("synthetic")
            self.assertEqual(app.session_state[key]["settings"]["min_pop"], 90)
            app.button(key="pop_reset").click().run(timeout=20)
            self.assertFalse(app.exception)
            self.assertEqual(app.number_input(key="pop_lab_threshold").value, 80)
            self.assertEqual(app.session_state[key]["settings"]["min_pop"], 80)

    def test_scan_distinguishes_no_scan_from_rejected_closing_quotes(self) -> None:
        def browser_loaded(vault: str):
            key = "_pop_state_" + ui._memory_key(vault)
            return ui._clean_state(ui.st.session_state.get(key, {"settings": {"allow_closing": False,"scan_depth":"Deep"}})), True

        client = ClosingResearchClient()
        globals()["_closing_client"] = client
        with patch.object(ui, "_load", side_effect=browser_loaded), \
             patch.object(ui, "_MEMORY", return_value={"source": "empty"}):
            app = AppTest.from_string("from src.pop_lab_ui import render_pop_lab\n"
                                      "from tests.test_pop_lab_ui import _closing_client\n"
                                      "render_pop_lab(_closing_client, vault_key='closing-fixture')").run(timeout=20)
            self.assertFalse(app.exception)
            self.assertTrue(any("Select a watchlist and press SCAN NOW" in item.value for item in app.info))
            self.assertNotIn("_pop_job", app.session_state)
            self.assertFalse(app.dataframe)
            self.assertFalse(app.error)
            try:
                app.button(key="pop_run").click().run(timeout=30)
                job = self._complete_job(app)
                summary = job.summary()
                self.assertEqual(summary["state"], "COMPLETE WITH DATA GAPS")
                self.assertEqual((summary["requested"], summary["tickers_failed"], summary["contracts"]), (6,6,0))
                self.assertEqual(client.calls, [("quote", symbol) for symbol in ui.DEFAULT_WATCHLISTS["Cash-Settled Indexes"]])
                self.assertFalse(job.query())
                self.assertTrue(any("NO QUALIFYING TRADES IN COMPLETED COVERAGE" in item.value for item in app.info))
                source_details = " ".join([item.value for item in app.caption] +
                                          [frame.value.to_string() for frame in app.dataframe])
                self.assertIn("unverified underlying quote status", source_details)
                self.assertFalse(any("incomplete E*TRADE expiration coverage" in item.value
                                     for item in app.caption))
                self.assertEqual(len([x for x in app.expander if x.label == "DATA DETAILS / SCAN COVERAGE"]), 1)
            finally:
                del globals()["_closing_client"]

    def test_reset_restores_non_pop_number_and_toggle_with_new_widget_generation(self) -> None:
        def browser_loaded(vault: str):
            key = "_pop_state_" + ui._memory_key(vault)
            return ui._clean_state(ui.st.session_state.get(key)), True

        with patch.object(ui, "_load", side_effect=browser_loaded), \
             patch.object(ui, "_MEMORY", return_value={"source": "empty"}), \
             patch.object(ui, "load_symbol", side_effect=AssertionError("Controls called market data")):
            app = AppTest.from_string("from src.pop_lab_ui import render_pop_lab\n"
                                      "render_pop_lab(None, vault_key='reset-fixture')").run(timeout=20)
            self.assertFalse(app.exception)
            app.number_input(key="pop_control_max_risk_0").set_value(1200.0).run(timeout=20)
            self.assertFalse(app.exception)
            next(x for x in app.get("toggle") if x.key == "pop_control_cash_only_0").set_value(True).run(timeout=20)
            self.assertFalse(app.exception)
            key = "_pop_state_" + ui._memory_key("reset-fixture")
            self.assertEqual(app.session_state[key]["settings"]["max_risk"], 1200.0)
            self.assertTrue(app.session_state[key]["settings"]["cash_only"])
            app.button(key="pop_reset").click().run(timeout=20)
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
            self.assertEqual(app.number_input(key="pop_control_max_risk_1").value, 500.0)
            self.assertFalse(next(x for x in app.get("toggle") if x.key == "pop_control_cash_only_1").value)
            self.assertEqual(app.session_state[key]["settings"]["max_risk"], 500.0)
            self.assertFalse(app.session_state[key]["settings"]["cash_only"])

    def test_closing_payload_scans_real_candidates_and_renders_nonlive_results(self) -> None:
        initial = ui._clean_state({"watchlists": {"Cash-Settled Indexes": ["XSP"]},
                                  "selected": ["XSP"],
                                  "settings": {"min_pop": 60, "min_rr": 0}})
        def restored(vault):
            return ui._clean_state(ui.st.session_state.get("_pop_state_" + ui._memory_key(vault), initial)), True

        global _research_client
        _research_client = ClosingResearchClient()
        script = ("from src.pop_lab_ui import render_pop_lab\n"
                  "from tests.test_pop_lab_ui import _research_client\n"
                  "render_pop_lab(_research_client, vault_key='closing-research')\n")
        try:
            with patch.object(ui, "_load", side_effect=restored), \
                 patch.object(ui, "_MEMORY", return_value=None), \
                 patch.object(ui, "_verified_gex", return_value="UNVERIFIED"):
                app = AppTest.from_string(script).run(timeout=30)
                app.button(key="pop_run").click().run(timeout=30)
                job = self._complete_job(app)
                self.assertEqual(_research_client.calls, [("quote", "XSP"), ("expirations", "XSP"), ("chain", "XSP")])
                self.assertEqual(job.summary()["contracts"], 6)
                self.assertGreater(job.summary()["evaluated"], 0)
                self.assertGreater(job.summary()["qualified"], 0)
                self.assertTrue(job.query())
                self.assertTrue(all(c.research_only for c in job.query()))
                self.assertTrue(any("CLOSING SNAPSHOT // NOT LIVE" in x.value and "preview disabled" in x.value for x in app.caption))
                self.assertFalse(app.get("plotly_chart"))
                compact = [d.value for d in app.dataframe if "Strikes" in d.value.columns]
                self.assertEqual(len(compact), 1)
                self.assertGreater(len(compact[0]), 0)
                self.assertFalse(any(x.key == "pop_preview_order" for x in app.button))
                sources = [d.value for d in app.dataframe if "Contract timestamp" in d.value.columns]
                self.assertFalse(sources)
                self.assertTrue((compact[0]["Data"] == "NOT LIVE").all())
                calls = list(_research_client.calls)
                next(x for x in app.get("toggle") if x.key == "pop_show_analysis").set_value(True).run(timeout=30)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                self.assertTrue(app.get("plotly_chart"))
                self.assertTrue(any(_research_client.asof.strftime("%Y-%m-%d") in x.value for x in app.caption))
                sources = [d.value for d in app.dataframe if "Contract timestamp" in d.value.columns]
                self.assertEqual(len(sources), 1)
                self.assertTrue((sources[0]["Contract timestamp"] == "NOT PROVIDED").all())
                self.assertFalse(any(x.key == "pop_preview_order" for x in app.button))
                self.assertEqual(_research_client.calls, calls)
                next(x for x in app.get("toggle") if x.key == "pop_show_analysis").set_value(False).run(timeout=30)
                generation = job.generation
                app.button(key="pop_preset_95").click().run(timeout=30)
                job = self._complete_job(app)
                self.assertNotEqual(job.generation, generation)
                self.assertEqual(job.settings()["min_pop"], 95)
                self.assertEqual(_research_client.calls, calls)
                # A pricing edit recomputes from the same research inputs, never retimes them as live.
                app.selectbox(key="pop_control_pricing_0").select("Midpoint").run(timeout=30)
                job = self._complete_job(app)
                self.assertEqual(job.settings()["pricing"], "Midpoint")
                self.assertTrue(all(c.research_only for c in job.query()+job.query(qualified=False)))
                self.assertEqual(_research_client.calls, calls)
                generation = job.generation
                next(x for x in app.get("toggle") if x.key == "pop_control_assignment_free_0").set_value(False).run(timeout=30)
                job = self._complete_job(app)
                self.assertNotEqual(job.generation, generation)
                self.assertFalse(job.settings()["assignment_free"])
                self.assertEqual(_research_client.calls, calls)
                generation = job.generation
                next(x for x in app.get("toggle") if x.key == "pop_control_allow_closing_0").set_value(False).run(timeout=30)
                job = self._complete_job(app)
                self.assertNotEqual(job.generation, generation)
                self.assertFalse(job.settings()["allow_closing"])
                self.assertEqual(_research_client.calls[len(calls):], [("quote", "XSP")])
                self.assertFalse(job.query()+job.query(qualified=False))
                self.assertNotIn("_pop_selected_candidate", app.session_state)
                self.assertFalse(any("QUALIFYING MATCHES" in item.value for item in app.subheader))
        finally:
            del globals()["_research_client"]

    def test_old_default_etf_list_expands_without_overwriting_explicit_selections(self) -> None:
        old = ["SPY", "QQQ", "IWM", "DIA", "GLD", "TLT", "XLF"]
        full = ui.DEFAULT_WATCHLISTS["Liquid ETFs"]
        self.assertGreater(len(full), len(old))
        restored = ui._clean_state({"watchlists": {"Liquid ETFs": old},
                                    "selected_list": "Liquid ETFs", "selected": old})
        self.assertEqual(restored["watchlists"]["Liquid ETFs"], full)
        self.assertEqual(restored["selected"], full)
        for selected in ([], ["SPY"], ["TLT", "GLD"]):
            preserved = ui._clean_state({"watchlists": {"Liquid ETFs": old},
                                         "selected_list": "Liquid ETFs", "selected": selected})
            self.assertEqual(preserved["selected"], selected)
        customized = ui._clean_state({"watchlists": {"Liquid ETFs": ["SPY", "QQQ"]},
                                      "selected_list": "Liquid ETFs", "selected": ["SPY"]})
        self.assertEqual(customized["watchlists"]["Liquid ETFs"], ["SPY", "QQQ"])
        self.assertEqual(customized["selected"], ["SPY"])

    def test_broad_five_hundred_fifty_symbol_selection_and_exclusions_are_retained(self) -> None:
        symbols = [f"T{i:04d}" for i in range(550)]
        self.assertEqual(ui._tickers(",".join(symbols+symbols)), symbols)
        initial = ui._clean_state({"watchlists": {"Broad UI": symbols},
                                  "selected_list": "Broad UI", "selected": symbols})
        def restored(vault):
            return ui._clean_state(ui.st.session_state.get("_pop_state_" + ui._memory_key(vault), initial)), True
        with patch.object(ui, "_load", side_effect=restored), patch.object(ui, "_MEMORY", return_value=None):
            app = AppTest.from_string("from src.pop_lab_ui import render_pop_lab\n"
                                      "render_pop_lab(None, vault_key='broad-ui')\n").run(timeout=30)
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
            key = "_pop_state_" + ui._memory_key("broad-ui")
            self.assertEqual(app.session_state[key]["selected"], symbols)
            self.assertTrue(any("550 tickers selected" in x.value for x in app.caption))
            editor = next(x for x in app.expander if x.label == "EDIT SCAN TICKERS")
            self.assertFalse(editor.proto.expanded)
            app.multiselect(key="pop_exclude_Broad UI").set_value([symbols[0], symbols[-1]]).run(timeout=30)
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
            self.assertEqual(app.session_state[key]["selected"], symbols[1:-1])
            self.assertEqual(len(app.session_state[key]["watchlists"]["Broad UI"]), 550)
            app.run(timeout=30)
            self.assertEqual(app.session_state[key]["selected"], symbols[1:-1])
            self.assertNotIn("_pop_job", app.session_state)

    def test_pause_button_stops_all_reads_and_resume_keeps_the_same_job(self) -> None:
        initial = ui._clean_state({"watchlists": {"Cash-Settled Indexes": ["XSP", "MRUT"]},
                                  "selected": ["XSP", "MRUT"], "settings": {"min_pop":60, "min_rr":0,"scan_depth":"Deep"}})
        def restored(vault):
            return ui._clean_state(ui.st.session_state.get("_pop_state_" + ui._memory_key(vault), initial)), True
        globals()["_paused_research_client"] = ClosingResearchClient()
        client = globals()["_paused_research_client"]
        try:
            with patch.object(ui, "_load", side_effect=restored), patch.object(ui, "_MEMORY", return_value=None):
                app = AppTest.from_string("from src.pop_lab_ui import render_pop_lab\n"
                                          "from tests.test_pop_lab_ui import _paused_research_client\n"
                                          "render_pop_lab(_paused_research_client, vault_key='paused-ui')\n").run(timeout=30)
                app.button(key="pop_run").click().run(timeout=30)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                job = app.session_state["_pop_job"]
                self.assertEqual(job.summary()["state"], "RUNNING")
                before = list(client.calls)
                attempted = job.summary()["attempted"]
                app.button(key="pop_pause").click().run(timeout=30)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                self.assertEqual(job.summary()["state"], "PAUSED")
                for _ in range(3):
                    app.run(timeout=30)
                self.assertEqual(client.calls, before)
                self.assertEqual(job.summary()["attempted"], attempted)
                self.assertEqual(app.button(key="pop_pause").label, "RESUME")
                generation = job.generation
                app.button(key="pop_preset_70").click().run(timeout=30)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                job = app.session_state["_pop_job"]
                self.assertNotEqual(job.generation, generation)
                self.assertEqual(job.summary()["state"], "PAUSED")
                self.assertEqual(job.settings()["min_pop"], 70)
                self.assertEqual(client.calls, before)
                next(t for t in app.get("toggle") if t.key=="pop_control_min_volume_enabled_0").set_value(True).run(timeout=30)
                self.assertFalse(app.exception,[repr(x) for x in app.exception])
                job=app.session_state["_pop_job"]
                self.assertEqual(job.summary()["state"],"PAUSED")
                self.assertTrue(job.settings()["min_volume_enabled"])
                self.assertEqual(job.settings()["min_volume"],1)
                self.assertEqual(client.calls,before)
                app.run(timeout=30)
                self.assertEqual(client.calls, before)
                app.button(key="pop_pause").click().run(timeout=30)
                resumed = self._complete_job(app)
                self.assertEqual(resumed.generation, job.generation)
                self.assertEqual(resumed.summary()["requested"], 2)
                self.assertEqual(resumed.summary()["done"], 2)
                self.assertEqual(len(client.calls), 6)
        finally:
            del globals()["_paused_research_client"]

    def test_american_research_labels_do_not_claim_closing_quote_provenance(self) -> None:
        candidate, batch = _render_fixture()
        american = replace(candidate, research_only=True,
                           research_reasons=("American short options: expiration-only payoff; interim assignment loss is not bounded",),
                           legs=tuple(replace(leg, exercise_style="AMERICAN", settlement="PHYSICAL") for leg in candidate.legs))
        closing = replace(candidate, research_only=True, quotes=tuple(SimpleNamespace(**{
            **vars(q), "research_only":True, "quote_type":"CLOSING"}) for q in candidate.quotes))
        self.assertIn("AMERICAN ASSIGNMENT RISK", ui._rows([american]).loc[0,"Data"])
        self.assertNotIn("CLOSING", ui._rows([american]).loc[0,"Data"])
        self.assertIn("CLOSING SNAPSHOT // NOT LIVE", ui._rows([closing]).loc[0,"Data"])
        settings = {**ui.DEFAULT_SETTINGS, "min_pop":60, "min_rr":0, "assignment_free":False, "cash_only":False,
                    "allow_closing":False}
        with patch.object(ui.st, "session_state", {}):
            self.assertFalse(ui._reasons(american, settings))
        globals()["_american_ui_fixture"] = (american, replace(batch, candidates=(american,)))
        numerical = SimpleNamespace(pop=.86, pop_disagreement_pp=0., samples=100,
                                    consistent_at_99_percent=True)
        try:
            with patch.object(ui, "_verified_gex", return_value="UNVERIFIED"), \
                 patch.object(ui, "_show_chart"), patch.object(ui, "_selected_checks", return_value=numerical):
                app = AppTest.from_string("from src.pop_lab_ui import _show_results, _clean_state\n"
                                          "from tests.test_pop_lab_ui import _american_ui_fixture\n"
                                          "candidate,batch=_american_ui_fixture\n"
                                          "_show_results(None,_clean_state({'settings':{'min_pop':60,'min_rr':0,'assignment_free':False,'cash_only':False,'allow_closing':False}}),[batch],None)\n").run(timeout=30)
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
            self.assertTrue(any("EXPIRATION-ONLY RESEARCH" in x.value for x in app.warning))
            self.assertFalse(any("AFTER-HOURS" in x.value for x in app.warning))
            self.assertFalse(any(x.key == "pop_preview_order" for x in app.button))
        finally:
            del globals()["_american_ui_fixture"]

    def test_research_preview_entry_points_never_call_the_broker(self) -> None:
        candidate, _ = _render_fixture()
        research = replace(candidate, research_only=True)
        client = Mock()
        messages = []
        with patch.object(ui, "st", SimpleNamespace(warning=messages.append)):
            ui._preview(client, research, 1, 1)
            ui._preview_selected(client, research, 1, {"accountIdKey": "synthetic"}, "test")
        self.assertEqual(client.mock_calls, [])
        self.assertEqual(len(messages), 2)
        self.assertTrue(all("NOT LIVE" in m for m in messages))

    def test_rejected_research_chains_do_not_blame_the_accepted_closing_spot(self) -> None:
        asof = datetime.now(ZoneInfo("America/New_York")) - timedelta(hours=8)
        spot = SpotQuote("XSP", 100., "LAST", asof, "CLOSING", "INDX", None,
                         research_only=True, quality_notes=("stale quote",))
        loaded = LoadedSymbol("XSP", 100., (), (), (), asof, spot, (), research_only=True)
        messages = []
        fake = SimpleNamespace(session_state={"_pop_last_run": 1, "_pop_loaded": {"XSP": loaded},
                                              "_pop_load_warnings": ["XSP // underlying: stale quote"]},
                               warning=messages.append, caption=Mock(), error=Mock(), info=Mock(),
                               write=Mock(), expander=lambda *_, **__: nullcontext())
        with patch.object(ui, "st", fake), patch.object(ui, "_metric_cards"):
            ui._show_results(None, ui._clean_state(None), [ScanResult((), 0, 0, (), symbol="XSP")], asof)
        self.assertTrue(any("NO VALIDATED CONTRACTS" in m for m in messages))
        self.assertFalse(any("LIVE DATA UNAVAILABLE" in m for m in messages))

    def test_results_precede_one_collapsed_source_and_coverage_audit(self) -> None:
        candidate, batch = _render_fixture()
        candidate = replace(candidate, research_only=True)
        diagnostic = "2026-12-18: strike scope capped at 18 nearest per type"
        batch = replace(batch, candidates=(candidate,), diagnostics=(diagnostic,))
        asof = candidate.analysis.valuation_time - timedelta(hours=8)
        spot = SpotQuote("XSP", candidate.spot, "LAST", asof, "CLOSING", "INDX", None,
                         research_only=True)
        loaded = LoadedSymbol("XSP", candidate.spot, candidate.quotes, (), (), asof,
                              spot, (), research_only=True)
        warning = "XSP // 2026-12-18: option chain: stale quote"
        global _details_fixture
        _details_fixture = (batch, loaded, (warning, warning))
        script = ("import streamlit as st\n"
                  "from src.pop_lab_ui import _show_results, _clean_state\n"
                  "from tests.test_pop_lab_ui import _details_fixture\n"
                  "batch, loaded, warnings = _details_fixture\n"
                  "st.session_state['_pop_loaded'] = {'XSP': loaded}\n"
                  "st.session_state['_pop_load_warnings'] = warnings\n"
                  "_show_results(None, _clean_state({'settings': {'min_pop':60, 'min_rr':0}}), [batch], loaded.data_updated)\n")
        numerical = SimpleNamespace(pop=.86, pop_disagreement_pp=0., samples=100,
                                    consistent_at_99_percent=True)
        try:
            with patch.object(ui, "_verified_gex", return_value="UNVERIFIED"), \
                 patch.object(ui, "_show_chart"), \
                 patch.object(ui, "_selected_checks", return_value=numerical):
                app = AppTest.from_string(script).run(timeout=20)
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
            details = [block for block in app.expander if block.label == "DATA DETAILS / SCAN COVERAGE"]
            self.assertEqual(len(details), 1)
            details = details[0]
            self.assertFalse(details.proto.expanded)
            self.assertEqual([item.type for item in details if item.type == "expander"], ["expander"])
            audit_captions = [item.value for item in details.get("caption")]
            for source_line in (warning, "XSP // " + diagnostic):
                self.assertEqual(audit_captions.count(source_line), 1)
                self.assertEqual([item.value for item in app.caption].count(source_line), 1)
            timestamps = [text for text in audit_captions if "oldest recorded input:" in text]
            self.assertEqual(len(timestamps), 1)
            self.assertIn(ui._source_time(asof), timestamps[0])
            self.assertEqual(sum("oldest recorded input:" in item.value for item in app.caption), 1)
            self.assertTrue(any("Contract timestamp" in frame.value.columns for frame in details.get("dataframe")))
            elements = list(app.main)
            metrics_index = next(i for i, item in enumerate(elements)
                                 if item.type == "markdown" and "Tickers scanned" in item.value)
            table_index = next(i for i, item in enumerate(elements)
                               if item.type == "dataframe" and "Data" in item.value.columns)
            selected_index = next(i for i, item in enumerate(elements)
                                  if item.type == "selectbox" and item.key == "pop_selected_result")
            details_index = next(i for i, item in enumerate(elements) if item is details)
            self.assertLess(metrics_index, table_index)
            self.assertTrue(all(item.type in {"subheader", "dataframe"}
                                for item in elements[metrics_index + 1:table_index + 1]))
            self.assertLess(table_index, selected_index)
            self.assertLess(selected_index, details_index)
            self.assertEqual(len(app.warning), 1)
            self.assertIn("NOT LIVE", app.warning[0].value)
        finally:
            del globals()["_details_fixture"]

    def test_empty_scan_keeps_diagnostics_once_in_collapsed_details(self) -> None:
        diagnostic = "No modeled same-expiration candidates from the verified chain"
        warning = "XSP // 2026-12-18: option chain: stale quote"
        global _empty_details_fixture
        _empty_details_fixture = (ScanResult((), 0, 0, (diagnostic,), symbol="XSP"), warning)
        script = ("import streamlit as st\n"
                  "from src.pop_lab_ui import _show_results, _clean_state\n"
                  "from tests.test_pop_lab_ui import _empty_details_fixture\n"
                  "batch, warning = _empty_details_fixture\n"
                  "st.session_state['_pop_last_run'] = 1\n"
                  "st.session_state['_pop_load_warnings'] = (warning, warning)\n"
                  "_show_results(None, _clean_state(None), [batch], None)\n")
        try:
            app = AppTest.from_string(script).run(timeout=20)
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
            self.assertEqual(len(app.expander), 1)
            details = app.expander[0]
            self.assertEqual(details.label, "DATA DETAILS / SCAN COVERAGE")
            self.assertFalse(details.proto.expanded)
            expected = (warning, "XSP // " + diagnostic)
            self.assertEqual([item.value for item in app.caption], list(expected))
            self.assertEqual([item.value for item in details.get("caption")], list(expected))
            self.assertTrue(any("No complete strategy" in item.value for item in details.get("markdown")))
            elements = list(app.main)
            metrics_index = next(i for i, item in enumerate(elements)
                                 if item.type == "markdown" and "Tickers scanned" in item.value)
            self.assertLess(metrics_index, next(i for i, item in enumerate(elements) if item is details))
        finally:
            del globals()["_empty_details_fixture"]

    def test_research_cached_age_is_separate_from_filter_and_expiry_failure(self) -> None:
        candidate, _ = _render_fixture()
        old = replace(candidate.analysis, valuation_time=candidate.analysis.valuation_time - timedelta(hours=8))
        closing_quotes = tuple(SimpleNamespace(**{**vars(q), "research_only": True, "quote_type": "CLOSING"}) for q in candidate.quotes)
        research = replace(candidate, research_only=True, analysis=old, quotes=closing_quotes)
        settings = {**ui.DEFAULT_SETTINGS, "min_pop": 60, "min_rr": 0}
        with patch.object(ui.st, "session_state", {}):
            self.assertFalse(ui._reasons(research, settings))
            self.assertIn("Closing-quote research is disabled; run a live scan",
                          ui._reasons(research, {**settings, "allow_closing": False}))
            live = replace(research, research_only=False, quotes=candidate.quotes)
            self.assertIn("Modeled result is stale; rescan for current quotes", ui._reasons(live, settings))
            settled = replace(research, analysis=replace(old, settlement_time=old.valuation_time))
            self.assertIn("Contract has settled or expired", ui._reasons(settled, settings))

    def test_cached_winner_chart_monte_carlo_and_pop_reclassification(self) -> None:
        candidate, batch = _render_fixture()
        self.assertGreater(candidate.analysis.pop, .85)
        self.assertLess(candidate.analysis.pop, .90)
        initial = ui._clean_state({"watchlists": {"Cash-Settled Indexes": ["XSP"]},
                                   "selected": ["XSP"],
                                   "settings": {"mode": "High Probability Mode", "relax_rr": True}})
        scope = ui._scope_key(["XSP"], initial["settings"])
        mock_client = SimpleNamespace(is_offline=False, list_accounts=Mock(return_value=[]),
                                      get_quote=Mock(), get_option_chain=Mock(),
                                      get_option_expirations=Mock())
        def browser_loaded(vault: str):
            key = "_pop_state_" + ui._memory_key(vault)
            return ui._clean_state(ui.st.session_state.get(key, initial)), True

        script = ("import streamlit as st\n"
                  "from src.pop_lab_ui import render_pop_lab\n"
                  "from tests.test_pop_lab_ui import _render_fixture\n"
                  "from tests.test_pop_lab_ui import _test_client\n"
                  "if '_pop_batches' not in st.session_state:\n"
                  "    candidate,batch = _render_fixture()\n"
                  "    st.session_state['_pop_batches'] = [batch]\n"
                  "    st.session_state['_pop_loaded'] = {'XSP': type('Loaded', (), {'quote_rows': candidate.quotes, 'spot_quote': type('Spot', (), {'quote_time': candidate.analysis.valuation_time, 'quote_status': 'REALTIME', 'earnings_date': None})(), 'spot': candidate.spot, 'snapshots': (), 'data_updated': candidate.analysis.valuation_time, 'complete': True})()}\n"
                  "    st.session_state['_pop_scope'] = '" + scope + "'\n"
                  "    st.session_state['_pop_math_signature'] = ('Natural', 'Automatic', 0.65, 0.0, True)\n"
                  "render_pop_lab(_test_client, vault_key='synthetic-fixture')\n")
        global _test_client
        _test_client = mock_client
        try:
            with patch.object(ui, "_load", side_effect=browser_loaded), \
                 patch.object(ui, "_MEMORY", return_value={"source": "empty"}), \
                 patch.object(ui, "_verified_gex", return_value="UNVERIFIED"), \
                 patch.object(ui, "load_symbol", side_effect=AssertionError("POP edit downloaded option chain")):
                app = AppTest.from_string(script).run(timeout=30)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                self.assertIn("WINNER", " ".join(m.value for m in app.markdown))
                self.assertIn("Annualized IV", " ".join(m.value for m in app.markdown))
                self.assertTrue(app.get("plotly_chart"))
                self.assertGreaterEqual(len(app.dataframe), 3)  # qualification, stress, touches, shocks
                app.button(key="pop_preset_90").click().run(timeout=30)
                self.assertFalse(app.exception, [repr(x) for x in app.exception])
                self.assertEqual(app.number_input(key="pop_lab_threshold").value, 90)
                self.assertTrue(any("NO QUALIFYING TRADES" in x.value for x in app.error))
                mock_client.get_quote.assert_not_called()
                mock_client.get_option_chain.assert_not_called()
                mock_client.get_option_expirations.assert_not_called()
        finally:
            del globals()["_test_client"]

    def test_chart_profit_regions_condor_and_straddle(self) -> None:
        condor, _ = _render_fixture()
        captured = []
        with patch.object(ui.st, "plotly_chart", side_effect=lambda fig, **_: captured.append(fig)), \
             patch.object(ui, "_metric_cards"):
            ui._show_chart(condor)
        fig = captured[-1]
        def region_color(price):
            rects = [shape for shape in fig.layout.shapes
                     if shape.type == "rect" and shape.y0 == 0 and shape.y1 == .055]
            return next(shape.fillcolor for shape in rects if shape.x0 <= price <= shape.x1)
        self.assertEqual(region_color(706.62), "#165f34")
        self.assertEqual(region_color(650), "#a53434")
        self.assertTrue(any(shape.type == "rect" and shape.fillcolor == "#8ee1a7"
                            for shape in fig.layout.shapes))

        expiry = date(2026, 12, 18)
        buy_put = Leg("BUY", "PUT", 706, 15, 15, expiry)
        buy_call = Leg("BUY", "CALL", 706, 15, 15, expiry)
        analysis = evaluate_payoff((PayoffLeg("BUY", "PUT", 706), PayoffLeg("BUY", "CALL", 706)),
                                   entry_debit=30, spot=706, atm_iv=.26,
                                   valuation_time=datetime(2026, 12, 14, 16, tzinfo=ZoneInfo("America/New_York")),
                                   settlement_time=datetime(2026, 12, 18, 16, tzinfo=ZoneInfo("America/New_York")))
        straddle = SimpleNamespace(legs=(buy_put, buy_call), analysis=analysis,
                                   expected_move=analysis.expected_move, spot=706, atm_iv=.26)
        with patch.object(ui.st, "plotly_chart", side_effect=lambda new_fig, **_: captured.append(new_fig)), \
             patch.object(ui, "_metric_cards"):
            ui._show_chart(straddle)
        fig = captured[-1]
        self.assertEqual(region_color(706), "#a53434")
        self.assertEqual(region_color(650), "#165f34")

    def test_unbounded_long_straddle_does_not_crash_results_table(self) -> None:
        expiry = date(2026, 12, 18)
        candidate = SimpleNamespace(
            symbol="XSP", strategy="Long straddle", spot=706.62, expiry=expiry,
            expected_move=22, atm_iv=.224, liquidity_score=85, score=42,
            analysis=SimpleNamespace(pop=.3, stress_pop=(("IV +15%", .4),),
                                     entry_debit=20, max_profit=None, max_loss=2000,
                                     reward_risk=None, expected_value=-25, breakevens=(680, 740)))
        result = ui._rows([candidate]).iloc[0]
        self.assertTrue(result["Max Profit"] is None or str(result["Max Profit"]) == "nan")
        self.assertTrue(result["Reward/Risk"] is None or str(result["Reward/Risk"]) == "nan")

    def test_optionstrat_prefills_verified_multi_leg_strategy_and_exact_root(self) -> None:
        expiry = date(2026, 12, 18)
        base, _ = _render_fixture()

        def candidate(strategy, positions, *, symbol="XSP", root="XSP"):
            legs = tuple(Leg(action, kind, strike, .25, .30, expiry, quantity=quantity)
                         for action, kind, strike, quantity in positions)
            quotes = tuple(SimpleNamespace(
                strike=leg.strike, kind=leg.kind, expiration=leg.expiration,
                root_symbol=root, issues=(),
                osi_key=f"{root:<6}{expiry:%y%m%d}{leg.kind[0]}{round(leg.strike*1000):08d}",
            ) for leg in legs)
            return replace(base, strategy=strategy, symbol=symbol, expiry=expiry, legs=legs, quotes=quotes)

        condor = candidate("Iron condor", (("BUY", "PUT", 660, 1), ("SELL", "PUT", 665, 1),
                                            ("SELL", "CALL", 733, 1), ("BUY", "CALL", 738, 1)))
        iron_fly = candidate("Iron butterfly", (("BUY", "PUT", 690, 1), ("SELL", "PUT", 700, 1),
                                                ("SELL", "CALL", 700, 1), ("BUY", "CALL", 710, 1)))
        straddle = candidate("Long straddle", (("BUY", "PUT", 700, 1), ("BUY", "CALL", 700, 1)))
        strangle = candidate("Long strangle", (("BUY", "PUT", 690, 1), ("BUY", "CALL", 720, 1)))
        butterfly = candidate("Defined-risk butterfly", (("BUY", "CALL", 690, 1),
                                                          ("SELL", "CALL", 700, 2),
                                                          ("BUY", "CALL", 710, 1)))
        weekly = candidate("Bull call debit spread", (("BUY", "CALL", 7500, 1),
                                                       ("SELL", "CALL", 7525, 1)), symbol="SPX", root="SPXW")
        bear_put = candidate("Bear put debit spread", (("BUY", "PUT", 710, 1),
                                                       ("SELL", "PUT", 700, 1)))
        bull_put = candidate("Bull put credit spread", (("BUY", "PUT", 690, 1),
                                                        ("SELL", "PUT", 700, 1)))
        bear_call = candidate("Bear call credit spread", (("BUY", "CALL", 710, 1),
                                                          ("SELL", "CALL", 700, 1)))
        expected = (
            (condor, "iron-condor/XSP/.XSP261218P660,-.XSP261218P665,-.XSP261218C733,.XSP261218C738"),
            (iron_fly, "iron-butterfly/XSP/.XSP261218P690,-.XSP261218P700,-.XSP261218C700,.XSP261218C710"),
            (straddle, "straddle/XSP/.XSP261218P700,.XSP261218C700"),
            (strangle, "strangle/XSP/.XSP261218P690,.XSP261218C720"),
            (butterfly, "custom/XSP/.XSP261218C690,-.XSP261218C700,-.XSP261218C700,.XSP261218C710"),
            (weekly, "bull-call-spread/SPX/.SPXW261218C7500,-.SPXW261218C7525"),
            (bear_put, "bear-put-spread/XSP/.XSP261218P710,-.XSP261218P700"),
            (bull_put, "bull-put-spread/XSP/.XSP261218P690,-.XSP261218P700"),
            (bear_call, "bear-call-spread/XSP/.XSP261218C710,-.XSP261218C700"),
        )
        for item, suffix in expected:
            with self.subTest(strategy=item.strategy):
                self.assertEqual(ui._optionstrat_url(item), "https://optionstrat.com/build/" + suffix)
                self.assertEqual(ui._rows([item]).loc[0, "OptionStrat"], ui._optionstrat_url(item))

        unsupported = replace(condor, strategy="Defined-risk calendar")
        self.assertEqual(ui._optionstrat_url(unsupported), "")
        self.assertEqual(ui._rows([unsupported]).loc[0, "OptionStrat"], "")
        bad_identity = replace(condor, quotes=tuple(SimpleNamespace(**vars(q)) for q in condor.quotes))
        bad_identity.quotes[1].osi_key = "XSP261218P00670000"
        self.assertEqual(ui._optionstrat_url(bad_identity), "")
        mixed_roots = replace(condor, quotes=tuple(SimpleNamespace(**vars(q)) for q in condor.quotes))
        mixed_roots.quotes[1].root_symbol = "SPXW"
        self.assertEqual(ui._optionstrat_url(mixed_roots), "")

    def _butterfly(self, *, root: str = "XSP", underlying: str = "XSP"):
        expiry = date(2026, 12, 18)
        now = datetime.now(ZoneInfo("America/New_York"))
        legs = (
            Leg("BUY", "CALL", 690, 5, 5.05, expiry),
            Leg("SELL", "CALL", 700, 3, 3.05, expiry, quantity=2),
            Leg("BUY", "CALL", 710, 1, 1.05, expiry),
        )
        quotes = tuple(SimpleNamespace(bid=leg.bid, ask=leg.ask, issues=(), root_symbol=root) for leg in legs)
        candidate = SimpleNamespace(
            symbol=underlying, expiry=expiry, spot=706.62, legs=legs, quotes=quotes,
            analysis=SimpleNamespace(valuation_time=now, entry_debit=1.10, max_loss=110),
        )
        return candidate

    def test_preview_risk_cap_off_still_rejects_invalid_loss_before_all_broker_reads(self) -> None:
        candidate,_=_render_fixture()
        client=SimpleNamespace(is_offline=False,list_accounts=Mock(return_value=[]),get_quote=Mock(),
            get_option_chain=Mock(),get_option_expirations=Mock(),preview_order=Mock(),place_order=Mock())
        with patch.object(ui.st,"session_state",{"_pop_current_max_risk":None}), \
             patch.object(ui.st,"error"),patch.object(ui.st,"warning"):
            for loss in (None,float("inf"),float("-inf"),float("nan"),0,-1,True,"unverified"):
                with self.subTest(loss=loss):
                    invalid=replace(candidate,analysis=SimpleNamespace(max_loss=loss))
                    ui._preview(client,invalid,1,1)
            ui._preview(client,candidate,2,1)
            for name in ("list_accounts","get_quote","get_option_chain","get_option_expirations","preview_order","place_order"):
                getattr(client,name).assert_not_called()
            ui._preview(client,candidate,1,1)
            client.list_accounts.assert_called_once_with(force_refresh=True)
            client.get_quote.assert_not_called()
            client.preview_order.assert_not_called()
            client.place_order.assert_not_called()

    def test_preview_preserves_butterfly_center_ratio_and_never_places(self) -> None:
        candidate = self._butterfly()
        client = SimpleNamespace(get_quote=Mock(return_value={}), preview_order=Mock(return_value={
            "PreviewOrderResponse": {"PreviewIds": [{"previewId": 12}], "estimatedCommission": 2.60}}),
                                 place_order=Mock(side_effect=AssertionError("must not place")))
        messages = []
        fake_st = SimpleNamespace(button=lambda *_, **__: True,
                                  caption=lambda *args, **__: None,
                                  error=lambda *args, **__: messages.append(args),
                                  warning=lambda *args, **__: None,
                                  success=lambda *args, **__: None,
                                  session_state={})
        spot = SimpleNamespace(issues=(), price=candidate.spot)
        with patch.object(ui, "st", fake_st), patch.object(ui, "normalize_spot", return_value=spot), \
             patch.object(ui, "verify_contract", side_effect=lambda _client, q, **_: q), \
             patch.object(ui, "_metric_cards"):
            ui._preview_selected(client, candidate, 2, {"accountIdKey": "synthetic-key"}, "test account")
        self.assertEqual(messages, [])
        payload = client.preview_order.call_args.args[1]
        instruments = payload["PreviewOrderRequest"]["Order"][0]["Instrument"]
        self.assertEqual([item["orderedQuantity"] for item in instruments], [2, 4, 2])
        self.assertEqual([item["orderAction"] for item in instruments], ["BUY_OPEN", "SELL_OPEN", "BUY_OPEN"])
        self.assertEqual([item["Product"]["symbol"] for item in instruments], ["XSP"] * 3)
        self.assertEqual(payload["PreviewOrderRequest"]["Order"][0]["priceType"], "NET_DEBIT")
        client.place_order.assert_not_called()

    def test_weekly_spxw_preview_preserves_exact_broker_root(self) -> None:
        candidate = self._butterfly(root="SPXW", underlying="SPX")
        client = SimpleNamespace(get_quote=Mock(return_value={}), preview_order=Mock(return_value={}),
                                 place_order=Mock(side_effect=AssertionError("must not place")))
        errors = []
        fake_st = SimpleNamespace(button=lambda *_, **__: True,
                                  caption=lambda *args, **__: None,
                                  error=lambda value: errors.append(value),
                                  warning=lambda *args, **__: None,
                                  success=lambda *args, **__: None,
                                  session_state={})
        spot = SimpleNamespace(issues=(), price=candidate.spot)
        with patch.object(ui, "st", fake_st), patch.object(ui, "normalize_spot", return_value=spot), \
             patch.object(ui, "verify_contract", side_effect=lambda _client, q, **_: q), \
             patch.object(ui, "_metric_cards"):
            ui._preview_selected(client, candidate, 1, {"accountIdKey": "synthetic-key"}, "test account")
        self.assertEqual(errors, [])
        payload = client.preview_order.call_args.args[1]
        instruments = payload["PreviewOrderRequest"]["Order"][0]["Instrument"]
        self.assertEqual([item["Product"]["symbol"] for item in instruments], ["SPXW"] * 3)
        client.place_order.assert_not_called()

    def test_mixed_series_roots_are_rejected_before_broker_preview(self) -> None:
        candidate = self._butterfly(root="SPXW", underlying="SPX")
        candidate.quotes[1].root_symbol = "SPX"
        client = SimpleNamespace(get_quote=Mock(return_value={}), preview_order=Mock(), place_order=Mock())
        errors = []
        fake_st = SimpleNamespace(button=lambda *_, **__: True,
                                  caption=lambda *args, **__: None,
                                  error=lambda value: errors.append(value),
                                  warning=lambda *args, **__: None,
                                  success=lambda *args, **__: None,
                                  session_state={})
        spot = SimpleNamespace(issues=(), price=candidate.spot)
        with patch.object(ui, "st", fake_st), patch.object(ui, "normalize_spot", return_value=spot), \
             patch.object(ui, "verify_contract", side_effect=lambda _client, q, **_: q):
            ui._preview_selected(client, candidate, 1, {"accountIdKey": "synthetic-key"}, "test account")
        self.assertTrue(any("roots differ" in reason for reason in errors))
        client.preview_order.assert_not_called()
        client.place_order.assert_not_called()

    def test_changed_leg_quote_blocks_preview_without_any_order(self) -> None:
        candidate = self._butterfly()
        client = SimpleNamespace(get_quote=Mock(return_value={}), preview_order=Mock(), place_order=Mock())
        errors = []
        fake_st = SimpleNamespace(button=lambda *_, **__: True,
                                  caption=lambda *args, **__: None,
                                  error=lambda value: errors.append(value),
                                  warning=lambda *args, **__: None,
                                  success=lambda *args, **__: None,
                                  session_state={})
        spot = SimpleNamespace(issues=(), price=candidate.spot)
        with patch.object(ui, "st", fake_st), patch.object(ui, "normalize_spot", return_value=spot), \
             patch.object(ui, "verify_contract", side_effect=lambda _client, q, **_: SimpleNamespace(bid=q.bid, ask=q.ask + .10, issues=())):
            ui._preview_selected(client, candidate, 1, {"accountIdKey": "synthetic-key"}, "test account")
        self.assertIn("changed", errors[0])
        client.preview_order.assert_not_called()
        client.place_order.assert_not_called()


if __name__ == "__main__":
    unittest.main()
