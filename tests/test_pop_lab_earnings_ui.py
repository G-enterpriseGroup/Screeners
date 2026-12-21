"""Observed-history display and exact replay cache identity regressions."""

from dataclasses import replace
from datetime import date, datetime, timezone
import copy
import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from src import pop_lab_earnings as data
from src import pop_lab_earnings_ui as ui
from src import pop_lab_optionomics as optionomics
from tests.test_pop_lab_ui import _render_fixture


def event(day, *, before=40., after=25., status="OBSERVED EVENT", source="observed"):
    return dict(event_date=day, source=source, definition="30-day IV", status=status,
                iv_before_29_pct=20., iv_before_7_pct=30., iv_before_1_pct=before,
                iv_after_1_pct=after, crush_pct=(1-after/before)*100 if before else None)


def archived_pairs():
    return dict(symbol="AAPL", source=optionomics.SOURCE, definition=optionomics.DEFINITION,
        source_url="https://www.optionomics.ai/earnings-moves/AAPL", coverage=dict(paired_events=2, reported_events=3),
        events=[dict(status="OBSERVED PAIR", event_date=None, reaction_date="2026-11-03",
                     pre_session="2026-11-02", post_session="2026-11-03", pre_iv=.4, post_iv=.25,
                     relative_change_pct=-37.5, source=optionomics.SOURCE, definition=optionomics.DEFINITION),
                dict(status="OBSERVED PAIR", event_date=None, reaction_date="2025-08-01",
                     pre_session="2025-07-31", post_session="2025-08-01", pre_iv=.5, post_iv=.3,
                     relative_change_pct=-40., source=optionomics.SOURCE, definition=optionomics.DEFINITION),
                dict(status="UNAVAILABLE", reaction_date=None, pre_iv=None, post_iv=None,
                     reason="Unclear announcement timing")])


class PopEarningsUiTests(unittest.TestCase):
    def test_archived_pairs_keep_reaction_dates_and_separate_relative_change_summary(self):
        snapshot = archived_pairs()
        frame = ui.event_pairs_frame(snapshot)
        self.assertEqual(frame["Reaction session"].tolist(), ["2026-11-03", "2025-08-01", "Average", "Median"])
        self.assertEqual(frame.loc[0, "Before IV"], 40.)
        self.assertEqual(frame.loc[2, "After IV"], 27.5)
        self.assertEqual(frame.loc[2, "IV change"], -38.75)
        self.assertEqual(frame.loc[3, "IV change"], -38.75)
        self.assertNotIn("Earnings", frame.columns)
        self.assertNotIn("29 days before", frame.columns)
        for field in ("source", "definition"):
            changed = copy.deepcopy(snapshot)
            changed["events"][1][field] = "another definition or source"
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "one IV provider"):
                ui.event_pairs_frame(changed)

    def test_archived_summaries_use_displayed_eight_and_do_not_turn_unknowns_into_zero(self):
        prototype = archived_pairs()["events"][0]
        rows = [{**prototype, "reaction_date": f"2025-{month:02d}-01", "pre_iv": month / 100,
                 "post_iv": month / 200, "relative_change_pct": -50.} for month in range(1, 10)]
        rows[-1]["relative_change_pct"] = None
        frame = ui.event_pairs_frame({"events": rows})
        self.assertEqual(len(frame), 10)
        self.assertEqual(frame.loc[0, "Reaction session"], "2025-09-01")
        self.assertAlmostEqual(frame.loc[8, "Before IV"], 5.5)
        self.assertEqual(frame.loc[8, "IV change"], -50.)
        self.assertTrue(frame.loc[0, "IV change"] != frame.loc[0, "IV change"])
        empty = ui.event_pairs_frame({"events": [archived_pairs()["events"][-1]]})
        self.assertEqual(empty["Reaction session"].tolist(), ["Average", "Median"])
        self.assertIsNone(empty.loc[0, "Before IV"])

    def test_github_history_cache_restores_exact_backlog_and_keeps_older_snapshots(self):
        class CacheStore:
            def __init__(self):
                self.documents,self.versions = {},{}
            def scope_for(self,value):
                return hashlib.sha256(value.encode()).hexdigest()
            def load_document(self,path):
                return copy.deepcopy(self.documents.get(path))
            def save_document(self,path,data):
                self.documents[path] = copy.deepcopy(data)
            def _read(self,path):
                return self.load_document(path),self.versions.get(path)
            def _write(self,path,data,sha):
                if sha != self.versions.get(path):
                    return False
                self.documents[path] = copy.deepcopy(data)
                self.versions[path] = str(int(sha or 0)+1)
                return True
        store = CacheStore()
        cache = dict(store=store,prefix="pop-lab/v1/earnings/owner",status={})
        snapshot = dict(symbol="AAPL",fetched_at="2026-12-16T12:00:00+00:00",events=[],iv=[
            dict(symbol="AAPL",date="2026-11-02",source="observed",definition="30-day IV",iv=.4)],
            raw_sources=[dict(content="original provider response",sha256="receipt",url="https://example.test")])
        ui._save_cached_history(cache,"AAPL",snapshot)
        self.assertEqual(ui._restore_cached_history(cache,"AAPL"),snapshot)
        self.assertFalse(any("AAPL" in path for path in store.documents))
        updated = {**snapshot,"fetched_at":"2026-12-17T12:00:00+00:00"}
        ui._save_cached_history(cache,"AAPL",updated)
        self.assertEqual(ui._restore_cached_history(cache,"AAPL"),updated)
        index = store.documents[ui._history_path(cache,"AAPL")+"/index.enc"]
        self.assertEqual(len(index["snapshots"]),2)
        self.assertTrue(all(path in store.documents for path in index["snapshots"]))
        wrong = {**snapshot,"symbol":"MSFT"}
        with self.assertRaisesRegex(ValueError,"symbol"):
            ui._save_cached_history(cache,"AAPL",wrong)
        store.documents[index["latest"]]["compressed"] = "tampered"
        with self.assertRaises(Exception):
            ui._restore_cached_history(cache,"AAPL")

    def test_missing_observations_are_blank_and_summaries_exclude_future_events(self):
        rows = [event("2026-10-20"), event("2026-07-20", before=50., after=30.),
                event("2027-01-20", before=90., after=80., status="UPCOMING / UNVERIFIED")]
        rows[1]["iv_before_29_pct"] = None
        frame = ui.iv_history_frame(rows, now=datetime(2026, 12, 21, 12, tzinfo=timezone.utc))
        self.assertEqual(frame["Earnings"].tolist(), ["2026-10-20", "2026-07-20", "Average", "Median"])
        self.assertEqual(frame.loc[2, "Day before"], 45.)
        self.assertEqual(frame.loc[2, "29 days before"], 20.)
        self.assertAlmostEqual(frame.loc[2, "IV crush"], -38.75)
        self.assertTrue(frame.loc[1, "29 days before"] != frame.loc[1, "29 days before"])
        with self.assertRaisesRegex(ValueError, "one IV provider"):
            ui.iv_history_frame([event("2026-10-20"), event("2026-10-20", source="other")])

    def test_three_year_history_keeps_every_report_including_all_missing_quarters(self):
        clock = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
        rows = [event(f"{year}-{month:02d}-20", before=float(year-2000))
                for year in range(2021, 2027) for month in (1, 4, 7, 10)]
        missing = next(row for row in rows if row["event_date"] == "2025-04-20")
        for key in ui._IV_COLUMNS.values():
            missing[key] = None
        rows.extend([event("2027-01-20"), event("2026-11-20", status="UPCOMING / UNVERIFIED")])
        frame = ui.iv_history_frame(rows, now=clock)
        expected = [f"{year}-{month:02d}-20" for year in (2026, 2025, 2024) for month in (10, 7, 4, 1)]
        self.assertEqual(frame["Earnings"].tolist(), expected + ["Average", "Median"])
        self.assertTrue(frame.loc[frame["Earnings"] == "2025-04-20", list(ui._IV_COLUMNS)].isna().all().all())
        self.assertAlmostEqual(frame.loc[12, "Day before"], (4*24+3*25+4*26)/11)
        self.assertEqual(frame.loc[13, "Day before"], 25.)
        self.assertEqual(frame.loc[12, "29 days before"], 20.)

    def test_three_year_bounds_use_new_york_date_and_keep_boundary_reports(self):
        # 00:30 UTC is still February 29 in New York during the leap year.
        clock = datetime(2024, 3, 1, 0, 30, tzinfo=timezone.utc)
        rows = [event(day) for day in ("2021-02-27", "2021-02-28", "2024-02-29", "2024-03-01")]
        self.assertEqual(ui._iv_history_window(clock), (date(2021, 2, 28), date(2024, 2, 29)))
        self.assertEqual(ui.iv_history_frame(rows, now=clock)["Earnings"].tolist(),
                         ["2024-02-29", "2021-02-28", "Average", "Median"])

    def test_free_history_is_loaded_only_on_click_and_actual_coverage_is_visible(self):
        snapshot = dict(symbol="AAPL", events=[], iv=[], prices=[], sources=[{"url":"https://example.test/data"}], errors=[])
        study = dict(events=[event("2026-10-20")], iv_summary=[], crush_summary=[], gap_summary={}, coverage={}, warnings=[])
        with patch.object(data, "load_free_history", return_value=snapshot) as load, \
             patch.object(optionomics, "load_optionomics_history", return_value=archived_pairs()) as load_pairs, \
             patch.object(data, "earnings_study", return_value=study):
            app = AppTest.from_string("from src.pop_lab_earnings_ui import render_earnings_research\n"
                                      "render_earnings_research()\n").run(timeout=20)
            self.assertFalse(app.exception)
            load.assert_not_called()
            load_pairs.assert_not_called()
            app.button(key="pop_earnings_fetch").click().run(timeout=20)
            self.assertFalse(app.exception, [repr(item) for item in app.exception])
            load.assert_called_once_with("AAPL", previous=None)
            load_pairs.assert_called_once_with("AAPL")
            self.assertTrue(any("paired IV-crush observations: 1" in item.value for item in app.caption))
            frame = next(item.value for item in app.dataframe if "IV crush" in item.value)
            self.assertAlmostEqual(frame.loc[0,"IV crush"], -37.5)
            app.run(timeout=20)
            self.assertEqual(load.call_count, 1)
            app.radio(key="pop_earnings_history_view").set_value("Archived earnings IV pairs").run(timeout=20)
            self.assertFalse(app.exception, [repr(item) for item in app.exception])
            pairs_frame = next(item.value for item in app.dataframe if "Reaction session" in item.value)
            self.assertEqual(pairs_frame.loc[0, "Reaction session"], "2026-11-03")
            self.assertAlmostEqual(pairs_frame.loc[2, "IV change"], -38.75)
            self.assertTrue(any("2 observed pairs / 3 reported reaction sessions" in item.value for item in app.caption))
            self.assertTrue(any("does not supply announcement dates" in item.value for item in app.caption))
            self.assertFalse(any("paired IV-crush observations:" in item.value for item in app.caption))
            self.assertEqual((load.call_count, load_pairs.call_count), (1, 1))

    def test_multi_symbol_import_partitions_and_caches_each_validated_ticker(self):
        imported = dict(iv=[dict(symbol=" aapl ", date="2025-10-31", iv=40, source="Imported", definition="custom IV"),
                            dict(symbol="msft", date="2025-10-30", iv=35, source="Imported", definition="custom IV")],
                        events=[dict(symbol="AAPL", event_date="2025-11-01", source="Imported"),
                                dict(symbol="MSFT", event_date="2025-10-31", source="Imported")])
        normalized = data.parse_history_import(json.dumps(imported), format="json", iv_unit="percent",
            now=datetime(2026, 12, 16, 15, tzinfo=timezone.utc))
        self.assertIsNone(normalized["symbol"])
        separated = ui._split_imported_histories(normalized)
        self.assertEqual(set(separated), {"AAPL", "MSFT"})
        for symbol, snapshot in separated.items():
            self.assertEqual(snapshot["symbol"], symbol)
            self.assertEqual(snapshot["sources"][0]["rows"], 2)
            self.assertTrue(all(row["symbol"] == symbol for table in ("events", "iv", "prices", "splits")
                                for row in snapshot[table]))
        with self.assertRaisesRegex(ValueError, "no valid ticker"):
            ui._split_imported_histories(dict(symbol=None, iv=[]))
        prior = dict(symbol="AAPL", events=[], prices=[], splits=[], errors=[], sources=[dict(name="AlphaQuery", table="iv")],
            iv=[dict(symbol="AAPL", date="2025-08-01", iv=.2, source="AlphaQuery", definition="30-day IV")],
            raw_sources=[dict(content="original provider response")], optionomics=archived_pairs())
        upload = SimpleNamespace(name="history.json", getvalue=lambda: json.dumps(imported).encode())
        cache = dict(checked=set(), status={})
        script = ("import streamlit as st\nfrom src.pop_lab_earnings_ui import render_earnings_research\n"
                  f"st.session_state.setdefault('_pop_earnings_history',{{'AAPL':{prior!r}}})\n"
                  "render_earnings_research(vault_key='unlocked-owner')\n")
        with patch.object(ui.st, "file_uploader", return_value=upload), \
             patch.object(ui, "_history_cache", return_value=cache), \
             patch.object(ui, "_restore_cached_history", return_value=None), \
             patch.object(ui, "_save_cached_history") as save, \
             patch.object(data, "earnings_study", return_value=dict(events=[], coverage={}, warnings=[])):
            app = AppTest.from_string(script).run(timeout=20)
            self.assertFalse(app.exception)
            app.button(key="pop_earnings_apply_import").click().run(timeout=20)
            self.assertFalse(app.exception, [repr(item) for item in app.exception])
            saved = {call.args[1]: call.args[2] for call in save.call_args_list}
            self.assertEqual(set(saved), {"AAPL", "MSFT"})
            self.assertEqual(len(saved["AAPL"]["iv"]), 2)
            self.assertEqual(saved["AAPL"]["optionomics"], prior["optionomics"])
            self.assertEqual(saved["AAPL"]["raw_sources"], prior["raw_sources"])
            self.assertEqual({row["name"] for row in saved["AAPL"]["sources"]}, {"AlphaQuery", "User import"})
            self.assertEqual(saved["MSFT"]["symbol"], "MSFT")
            self.assertEqual(len(saved["MSFT"]["iv"]), 1)
            self.assertNotIn("optionomics", saved["MSFT"])

    def test_failed_pair_refresh_retains_prior_observations_with_visible_stale_label(self):
        prior_pairs = archived_pairs()
        prior = dict(symbol="AAPL", events=[], iv=[], prices=[], sources=[], errors=[], optionomics=prior_pairs)
        fresh_daily = dict(symbol="AAPL", events=[], iv=[], prices=[], sources=[], errors=[])
        script = ("import streamlit as st\nfrom src.pop_lab_earnings_ui import render_earnings_research\n"
                  f"st.session_state.setdefault('_pop_earnings_history',{{'AAPL':{prior!r}}})\n"
                  "st.session_state.setdefault('pop_earnings_history_view','Archived earnings IV pairs')\n"
                  "render_earnings_research()\n")
        with patch.object(data, "load_free_history", return_value=fresh_daily), \
             patch.object(optionomics, "load_optionomics_history", side_effect=OSError("Public source unavailable")), \
             patch.object(data, "earnings_study", return_value=dict(events=[], coverage={}, warnings=[])):
            app = AppTest.from_string(script).run(timeout=20)
            app.button(key="pop_earnings_fetch").click().run(timeout=20)
            self.assertFalse(app.exception, [repr(item) for item in app.exception])
            pairs = app.session_state["_pop_earnings_history"]["AAPL"]["optionomics"]
            self.assertEqual(pairs["events"], prior_pairs["events"])
            self.assertTrue(pairs["stale"])
            self.assertTrue(any("retained from an earlier fetch" in item.value for item in app.caption))
            self.assertTrue(any("Historical, not live" in item.value for item in app.caption))

    def test_replay_cache_binds_source_and_exact_candidate_including_price_and_root(self):
        candidate, _ = _render_fixture()
        second = replace(candidate, quotes=tuple(SimpleNamespace(**{**vars(quote), "root_symbol":"SPXW"})
                                                  for quote in candidate.quotes))
        fixture = {"candidates":[candidate, second]}
        globals()["_earnings_choices"] = fixture
        snapshot = dict(symbol=candidate.symbol, events=[], iv=[], prices=[], sources=[], errors=[])
        study = dict(events=[event("2026-10-20")], coverage={}, warnings=[])
        replay = dict(rows=[], summary={"n":1,"mean_modeled_pnl":1.,"median_modeled_pnl":1.}, warnings=[])
        script = ("import streamlit as st\nfrom src.pop_lab_earnings_ui import render_earnings_research\n"
                  "from tests.test_pop_lab_earnings_ui import _earnings_choices\n"
                  f"st.session_state.setdefault('pop_earnings_ticker',{candidate.symbol!r})\n"
                  f"st.session_state.setdefault('_pop_earnings_history',{{{candidate.symbol!r}:{snapshot!r}}})\n"
                  "render_earnings_research(candidates=_earnings_choices['candidates'])\n")
        try:
            with patch.object(data,"earnings_study",return_value=study), patch.object(data,"replay_candidate",return_value=replay) as model:
                app = AppTest.from_string(script).run(timeout=20)
                self.assertFalse(app.exception)
                self.assertEqual(len(app.selectbox(key="pop_earnings_candidate").options),2)
                app.button(key="pop_earnings_compare").click().run(timeout=20)
                self.assertEqual(model.call_count,6)
                self.assertTrue(any("MODELED SCENARIO REPLAY" in item.value for item in app.caption))
                fixture["candidates"][0] = replace(candidate, analysis=replace(candidate.analysis, fee_dollars=10.))
                app.run(timeout=20)
                self.assertFalse(any("MODELED SCENARIO REPLAY" in item.value for item in app.caption))
                app.button(key="pop_earnings_compare").click().run(timeout=20)
                app.session_state["_pop_earnings_history"][candidate.symbol]["fetched_at"] = "changed observation set"
                app.run(timeout=20)
                self.assertFalse(any("MODELED SCENARIO REPLAY" in item.value for item in app.caption))
        finally:
            del globals()["_earnings_choices"]

    def test_archive_controls_run_without_current_candidate_and_do_not_refetch_on_rerun(self):
        from src import pop_lab_earnings_archive as archive_module
        from tests.test_pop_lab_earnings import fixture
        raw = fixture(timing="AMC")
        raw["corporate_actions_checked"] = True
        snapshot = data.parse_history_import(json.dumps(raw), format="json", iv_unit="decimal",
            now=datetime(2026, 12, 16, 22, tzinfo=timezone.utc))
        calls = []

        class Archive:
            def __init__(self, symbol, **kwargs):
                calls.append(("init", symbol, kwargs))
                self.symbol = symbol
            def available_dates(self):
                return tuple(row["date"] for row in snapshot["prices"])
            def chain(self, day, *, expiration=None, target_dte=30, after_date=None):
                calls.append(("chain", day, expiration, after_date))
                expiry = expiration or "2026-12-04"
                rows = [dict(symbol="AAPL", date=day, expiration=expiry, kind=kind, strike=100.,
                    bid=1., ask=1.1, iv=.3, multiplier=1, adjustment="quote_unit",
                    unit_basis="Fixture per-unit premiums; deliverable unverified", underlying_price=100.,
                    source="Fixture archive", contract_id=f"AAPL-{expiry}-{kind}-100") for kind in ("PUT", "CALL")]
                body = json.dumps(rows)
                return dict(symbol="AAPL", date=day, quotes=rows, warnings=[], gaps=[], receipts=[
                    dict(url="https://fixture.test/"+day+"/"+expiry, sha256=hashlib.sha256(body.encode()).hexdigest(), content=body)])
            def historical_iv(self, dates, **kwargs):
                return dict(iv=[dict(symbol="AAPL", date=day, iv=.3, source="Fixture archive IV",
                                    definition="Fixture ATM near30") for day in dates], sources=[], raw_sources=[], errors=[])

        script = ("import streamlit as st\nfrom src.pop_lab_earnings_ui import render_earnings_research\n"
                  f"st.session_state.setdefault('_pop_earnings_history',{{'AAPL':{snapshot!r}}})\n"
                  "render_earnings_research()\n")
        with patch.object(archive_module, "FreeOptionsArchiveSession", Archive):
            app = AppTest.from_string(script).run(timeout=20)
            self.assertFalse(app.exception)
            self.assertFalse(calls)
            self.assertTrue(any("OBSERVED STOCK RETURNS" in item.value for item in app.caption))
            app.button(key="pop_earnings_run_backtests").click().run(timeout=20)
            self.assertFalse(app.exception, [repr(item) for item in app.exception])
            saved = app.session_state["_pop_earnings_history"]["AAPL"]
            results = saved["option_archive"]["results"][0]
            self.assertEqual([row["n"] for row in results["summary"]], [1, 1])
            self.assertTrue(all(row["pnl_dollars"] is None for row in results["rows"]))
            self.assertTrue(any(call[0] == "chain" and call[2] == "2026-12-04" for call in calls))
            self.assertTrue(any(call[0] == "chain" and call[3] is not None for call in calls))
            frame = next(item.value for item in app.dataframe if "P/L basis" in item.value)
            self.assertEqual(set(frame["P/L basis"]), {"premium unit"})
            reads = len(calls)
            app.run(timeout=20)
            self.assertEqual(len(calls), reads)
            app.number_input(key="pop_earnings_backtest_fee").set_value(1.).run(timeout=20)
            self.assertEqual(len(calls), reads)
            self.assertTrue(any("settings or observations changed" in item.value for item in app.caption))

    def test_partial_archive_refresh_retains_earlier_quotes_and_raw_receipts(self):
        from src import pop_lab_earnings_archive as archive_module
        from tests.test_pop_lab_earnings import fixture
        raw = fixture(timing="AMC")
        raw["corporate_actions_checked"] = True
        snapshot = data.parse_history_import(json.dumps(raw), format="json", iv_unit="decimal",
            now=datetime(2026, 12, 16, 22, tzinfo=timezone.utc))
        retained = dict(symbol="AAPL", date="2026-10-26", quotes=[], source="Fixture retained")
        snapshot["option_archive"] = dict(symbol="AAPL", chains={"2026-10-26": retained})
        snapshot["raw_sources"] = [dict(url="https://fixture.test/prior", sha256="old-receipt", content="prior source")]
        before = copy.deepcopy(snapshot)

        class FailedArchive:
            def __init__(self, symbol, **kwargs):
                pass
            def available_dates(self):
                return tuple(row["date"] for row in snapshot["prices"])
            def chain(self, *args, **kwargs):
                raise OSError("temporary source outage")
            def historical_iv(self, *args, **kwargs):
                return dict(iv=[], sources=[], raw_sources=[], errors=["source outage"])

        settings = dict(strategies=["Long straddle"], windows=((-7,-1),(-1,1)), max_events=4, target_dte=30)
        with patch.object(archive_module, "FreeOptionsArchiveSession", FailedArchive):
            result = ui._load_archive_research(snapshot, "AAPL", settings)
        self.assertEqual(snapshot, before)
        self.assertEqual(result["option_archive"]["chains"]["2026-10-26"], retained)
        self.assertIn("2026-10-26", result["option_archive"]["retained_dates"])
        self.assertTrue(result["option_archive"]["stale"])
        self.assertEqual(result["raw_sources"], before["raw_sources"])
        self.assertEqual(result["iv"], before["iv"])

    def test_history_refresh_preserves_archived_backtest_but_source_corrections_invalidate_identity(self):
        from tests.test_pop_lab_earnings import fixture
        raw = fixture(timing="AMC")
        snapshot = data.parse_history_import(json.dumps(raw), format="json", iv_unit="decimal",
            now=datetime(2026, 12, 16, 22, tzinfo=timezone.utc))
        archived = dict(symbol="AAPL", chains={"2026-10-26": dict(quotes=[])}, results=[], marker="retain exact prior capture")
        prior = {**snapshot, "option_archive": archived}
        script = ("import streamlit as st\nfrom src.pop_lab_earnings_ui import render_earnings_research\n"
                  f"st.session_state.setdefault('_pop_earnings_history',{{'AAPL':{prior!r}}})\n"
                  "render_earnings_research()\n")
        with patch.object(data, "load_free_history", return_value=copy.deepcopy(snapshot)), \
             patch.object(optionomics, "load_optionomics_history", return_value=archived_pairs()):
            app = AppTest.from_string(script).run(timeout=20)
            app.button(key="pop_earnings_fetch").click().run(timeout=20)
            self.assertFalse(app.exception, [repr(item) for item in app.exception])
            self.assertEqual(app.session_state["_pop_earnings_history"]["AAPL"]["option_archive"], archived)
        settings = dict(fee_per_unit=.0065)
        original = ui._backtest_identity(prior, settings)
        correction = copy.deepcopy(prior)
        correction["prices"][0]["close"] += 1
        self.assertNotEqual(ui._backtest_identity(correction, settings), original)
        self.assertNotEqual(ui._backtest_identity(prior, dict(fee_per_unit=.01)), original)
        correction = copy.deepcopy(prior)
        correction["raw_sources"] = [dict(content="new receipt timestamp, identical observations")]
        self.assertEqual(ui._backtest_identity(correction, settings), original)


    def test_successful_empty_refresh_labels_retained_contracts_and_frozen_cutoff(self):
        from src import pop_lab_earnings_archive as archive_module
        from tests.test_pop_lab_earnings import fixture
        raw = fixture(timing="AMC")
        raw["corporate_actions_checked"] = True
        snapshot = data.parse_history_import(json.dumps(raw), format="json", iv_unit="decimal",
            now=datetime(2026, 12, 16, 22, tzinfo=timezone.utc))
        quote = dict(contract_id="recorded-contract", source="Fixture", symbol="AAPL", date="2026-10-26",
            expiration="2026-12-04", kind="CALL", strike=100., bid=1., ask=1.1,
            multiplier=1, adjustment="quote_unit", unit_basis="Fixture premium unit", underlying_price=100.)
        snapshot["option_archive"] = dict(symbol="AAPL", chains={"2026-10-26": dict(
            symbol="AAPL", date="2026-10-26", quotes=[quote])})
        saved = copy.deepcopy(snapshot)

        class EmptyArchive:
            def __init__(self, symbol, **kwargs):
                pass
            def available_dates(self):
                return tuple(row["date"] for row in snapshot["prices"])
            def chain(self, day, **kwargs):
                return dict(symbol="AAPL", date=day, quotes=[], gaps=[], warnings=[], receipts=[])
            def historical_iv(self, *args, **kwargs):
                return dict(iv=[], sources=[], raw_sources=[], errors=[])

        settings = dict(strategies=["Long straddle"], windows=((-7,-1),(-1,1)), max_events=4, target_dte=30)
        with patch.object(archive_module, "FreeOptionsArchiveSession", EmptyArchive):
            result = ui._load_archive_research(snapshot, "AAPL", settings)
        self.assertEqual(snapshot, saved)
        archive = result["option_archive"]
        self.assertEqual(archive["chains"]["2026-10-26"]["quotes"], [quote])
        self.assertEqual(archive["retained_contract_ids"], {"2026-10-26": ["recorded-contract"]})
        self.assertIn("2026-10-26", archive["retained_dates"])
        self.assertEqual(archive["failed_dates"], [])
        self.assertTrue(datetime.fromisoformat(archive["evaluation_at"]).utcoffset() is not None)
        identity = ui._backtest_identity(result, settings)
        correction = copy.deepcopy(result)
        correction["option_archive"]["evaluation_at"] = "2026-12-16T22:00:00+00:00"
        self.assertNotEqual(ui._backtest_identity(correction, settings), identity)
        with patch.object(ui, "_BACKTEST_SCHEMA", ui._BACKTEST_SCHEMA+1):
            self.assertNotEqual(ui._backtest_identity(result, settings), identity)


    def test_public_upcoming_date_does_not_depend_on_a_saved_scan(self):
        from datetime import timedelta
        upcoming = (datetime.now(timezone.utc).date()+timedelta(days=45)).isoformat()
        older_scan_date = (datetime.now(timezone.utc).date()+timedelta(days=60)).isoformat()
        snapshot = dict(symbol="AAPL", iv=[], prices=[], splits=[], sources=[], errors=[], events=[
            dict(symbol="AAPL", event_date=upcoming, reported=False, timing="UNKNOWN", source="Yahoo public earnings calendar"),
            dict(symbol="MSFT", event_date="2027-01-01", reported=False, timing="UNKNOWN", source="Yahoo public earnings calendar")])
        script = ("import streamlit as st\nfrom src.pop_lab_earnings_ui import render_earnings_research\n"
                  f"st.session_state.setdefault('_pop_earnings_history',{{'AAPL':{snapshot!r}}})\n"
                  f"render_earnings_research(earnings_dates={{'AAPL':{older_scan_date!r}}})\n")
        app = AppTest.from_string(script).run(timeout=20)
        self.assertFalse(app.exception, [repr(item) for item in app.exception])
        self.assertTrue(any(f"expected earnings date: {upcoming}" in item.value for item in app.caption))
        self.assertFalse(any("Next earnings date is unavailable" in item.value for item in app.caption))



if __name__ == "__main__":
    unittest.main()
