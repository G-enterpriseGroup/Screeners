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
        frame = ui.iv_history_frame(rows)
        self.assertEqual(frame["Earnings"].tolist(), ["2026-10-20", "2026-07-20", "Average", "Median"])
        self.assertEqual(frame.loc[2, "Day before"], 45.)
        self.assertEqual(frame.loc[2, "29 days before"], 20.)
        self.assertAlmostEqual(frame.loc[2, "IV crush"], -38.75)
        self.assertTrue(frame.loc[1, "29 days before"] != frame.loc[1, "29 days before"])
        with self.assertRaisesRegex(ValueError, "one IV provider"):
            ui.iv_history_frame([event("2026-10-20"), event("2026-10-20", source="other")])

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


if __name__ == "__main__":
    unittest.main()
