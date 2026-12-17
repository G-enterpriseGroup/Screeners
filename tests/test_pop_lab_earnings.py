"""Observed-data research tests; no network, brokerage, or paid data required."""

from __future__ import annotations

import copy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
import math
import unittest
from urllib.parse import parse_qs, urlparse

from src.pop_lab_earnings import (IV_DEFINITION, earnings_study, load_free_history,
                                 merge_history_snapshots, parse_history_import, replay_candidate)
from src.pop_lab_math import Leg, analyze
from src.pop_lab_scan import Candidate

NOW = datetime(2026,12,16,21,tzinfo=timezone.utc)
EVENT = date(2026,11,2)


def fixture(*, timing="UNKNOWN", symbol="AAPL"):
    prices, iv = [], []
    day = date(2026,9,1)
    while day <= date(2026,12,15):
        if day.weekday() < 5 and day != date(2026,11,26):
            value = 100 + (day-date(2026,9,1)).days*.1
            prices.append({"symbol":symbol,"date":day.isoformat(),"open":value,"close":value+.1,
                           "source":"Fixture prices","adjustment":"split_adjusted"})
            iv.append({"symbol":symbol,"date":day.isoformat(),"iv":.4 if day<EVENT else .2,
                       "definition":"Fixture 30-day IV","source":"Fixture IV"})
        day += timedelta(days=1)
    return {"symbol":symbol,"events":[{"symbol":symbol,"event_date":EVENT.isoformat(),
        "timing":timing,"reported":True,"source":"Fixture event"}],"iv":iv,"prices":prices}


def normalized(raw=None):
    return parse_history_import(json.dumps(raw or fixture()),format="json",iv_unit="decimal",now=NOW)


def free_responses():
    raw = fixture()
    html = "<h1>Apple Inc. (AAPL)</h1><table><tr><th>Announcement Date</th><th>Fiscal Quarter End</th></tr><tr><td>2026-11-02</td><td>2026-09-30</td></tr></table>"
    times = [int(datetime.combine(date.fromisoformat(r["date"]),datetime.min.time(),timezone.utc).timestamp())+15*3600
             for r in raw["prices"]]
    chart = {"chart":{"result":[{"meta":{"symbol":"AAPL"},"timestamp":times,
        "indicators":{"quote":[{"open":[r["open"] for r in raw["prices"]],
                                  "close":[r["close"] for r in raw["prices"]]}]},"events":{"splits":{}}}],"error":None}}
    return {"iv":[{"x":r["date"]+"T00:00:00Z","value":r["iv"]} for r in raw["iv"]],
            "events":html,"prices":chart}


class PopEarningsResearchTests(unittest.TestCase):
    def test_history_backlog_keeps_older_observations_and_fresh_source_corrections(self):
        old = normalized()
        new = copy.deepcopy(old)
        new["iv"] = new["iv"][-3:]
        new["iv"][-1]["iv"] = .33
        combined = merge_history_snapshots(old,new)
        self.assertEqual(len(combined["iv"]),len(old["iv"]))
        self.assertEqual(combined["iv"][-1]["iv"],.33)
        self.assertEqual(combined["retained_older_observations"]["iv"],len(old["iv"])-3)
        self.assertEqual(old["iv"][-1]["iv"],.2)
        different = {**new,"symbol":"MSFT"}
        self.assertEqual(merge_history_snapshots(old,different),different)

    def test_free_loader_uses_verified_public_endpoints_once_and_reports_real_coverage(self):
        replies, calls = free_responses(), []
        def fetch(url):
            calls.append(url)
            return replies["iv" if "option-statistic-chart" in url else "events" if "earnings-history" in url else "prices"]
        snapshot = load_free_history("aapl",now=NOW,fetch=fetch)
        self.assertEqual(len(calls),3)
        self.assertEqual(parse_qs(urlparse(calls[0]).query),{"ticker":["AAPL"],"perType":["30-Day"],"identifier":["iv-mean"]})
        self.assertEqual(len(snapshot["iv"]),64)
        self.assertEqual(len(snapshot["events"]),1)
        self.assertEqual(snapshot["events"][0]["timing"],"UNKNOWN")
        self.assertTrue(snapshot["corporate_actions_checked"])
        self.assertFalse(snapshot["stale"])
        self.assertFalse(snapshot["errors"])
        self.assertTrue(all(r["definition"]==IV_DEFINITION for r in snapshot["iv"]))
        self.assertTrue(all(r["last_success"]==NOW.isoformat() for r in snapshot["sources"]))
        self.assertEqual(snapshot["iv"][-1]["date"],"2026-12-15")
        self.assertEqual(len(snapshot["raw_sources"]),3)
        self.assertTrue(all(row.get("sha256") and row.get("content") for row in snapshot["raw_sources"]))

    def test_source_failures_keep_same_symbol_prior_observations_and_success_timestamps(self):
        replies = free_responses()
        def valid(url):
            return replies["iv" if "option-statistic-chart" in url else "events" if "earnings-history" in url else "prices"]
        previous = load_free_history("AAPL",now=NOW,fetch=valid)
        saved = copy.deepcopy(previous)
        calls = []
        def failing(url):
            calls.append(url)
            raise OSError("public source temporarily unavailable")
        retained = load_free_history("AAPL",now=NOW+timedelta(days=1),fetch=failing,previous=previous)
        self.assertEqual(previous,saved)
        self.assertTrue(retained["stale"])
        for key in ("events","iv","prices"):
            self.assertEqual(retained[key],previous[key])
        self.assertTrue(all(r["last_success"]==NOW.isoformat() and r["stale"] for r in retained["sources"]))
        self.assertEqual(len(calls),3)  # No retry loop or alternate authenticated endpoint.
        other = load_free_history("MSFT",now=NOW,fetch=failing,previous=previous)
        self.assertEqual(other["iv"],[])
        self.assertEqual(other["events"],[])

    def test_login_challenge_schema_change_and_wrong_symbol_never_become_observations(self):
        replies = free_responses()
        replies["events"] = replies["events"].replace("(AAPL)","(MSFT)")
        replies["prices"]["chart"]["result"][0]["meta"]["symbol"]="MSFT"
        replies["iv"]={"error":"Login required"}
        def fetch(url):
            return replies["iv" if "option-statistic-chart" in url else "events" if "earnings-history" in url else "prices"]
        result=load_free_history("AAPL",now=NOW,fetch=fetch)
        self.assertTrue(result["stale"])
        self.assertEqual([len(result[t]) for t in ("events","iv","prices")],[0,0,0])
        self.assertEqual(len(result["errors"]),3)

    def test_future_daily_values_and_unclosed_current_price_bar_are_not_used(self):
        replies=free_responses()
        replies["iv"]=[{"x":"2027-01-01T00:00:00Z","value":.5}]
        times=replies["prices"]["chart"]["result"][0]["timestamp"]
        times[-1]=int(datetime(2026,12,16,15,tzinfo=timezone.utc).timestamp())
        def fetch(url):
            return replies["iv" if "option-statistic-chart" in url else "events" if "earnings-history" in url else "prices"]
        result=load_free_history("AAPL",now=NOW.replace(hour=17),fetch=fetch)
        self.assertFalse(result["iv"])
        self.assertFalse(any(r["date"]=="2026-12-16" for r in result["prices"]))

    def test_import_requires_explicit_units_and_provenance_and_preserves_decimal_precision(self):
        raw=fixture()
        raw["iv"][0]["iv"]=40
        raw["iv"]=raw["iv"][:1]
        parsed=parse_history_import(json.dumps(raw),format="json",iv_unit="percent",now=NOW)
        self.assertEqual(parsed["iv"][0]["iv"],.4)
        csv="kind,symbol,date,iv,definition,source\niv,AAPL,2026-11-01,0.321234,Observed IV,Named vendor\n"
        imported=parse_history_import(csv,format="csv",iv_unit="decimal",now=NOW)
        self.assertEqual(imported["iv"][0]["iv"],.321234)
        self.assertEqual(imported["symbol"],"AAPL")
        for unit in (None,"auto","pct"):
            with self.subTest(unit=unit),self.assertRaises(ValueError):
                parse_history_import(csv,format="csv",iv_unit=unit,now=NOW)
        raw["iv"][0].pop("source")
        self.assertFalse(parse_history_import(json.dumps(raw),format="json",iv_unit="decimal",now=NOW)["iv"])

    def test_import_rejects_future_and_nonfinite_values_conflicting_units_and_duplicates(self):
        raw=fixture()
        good=copy.deepcopy(raw["iv"][0])
        raw["iv"]=[good,{**good,"iv":.99},{**good,"date":"2027-01-01"},
                   {**good,"date":"2026-10-01","iv":math.nan},
                   {**good,"date":"2026-10-02","iv_unit":"percent"}]
        result=normalized(raw)
        self.assertFalse(result["iv"])
        self.assertTrue(any("conflicting duplicate" in e for e in result["errors"]))
        self.assertTrue(any("future observation" in e for e in result["errors"]))
        self.assertTrue(any("IV units" in e for e in result["errors"]))

    def test_import_source_staleness_and_timestamp_are_preserved_not_retimed(self):
        raw=fixture()
        source_time=NOW-timedelta(days=7)
        raw.update(stale=True,fetched_at=source_time.isoformat())
        result=normalized(raw)
        self.assertTrue(result["stale"])
        self.assertEqual(result["source_fetched_at"],source_time.isoformat())
        for invalid in ((NOW+timedelta(seconds=1)).isoformat(),"2026-12-01T15:00:00"):
            raw["fetched_at"]=invalid
            with self.subTest(invalid=invalid),self.assertRaises(ValueError):
                normalized(raw)

    def test_daily_date_import_rejects_junk_and_naive_timestamps_but_accepts_aware_iso(self):
        for value in ("2026-10-30garbage","2026-10-30T12:00:00garbage","2026-10-30T12:00:00"):
            with self.subTest(value=value):
                raw=fixture()
                raw["iv"]=[{**raw["iv"][0],"date":value}]
                self.assertFalse(normalized(raw)["iv"])
        raw=fixture()
        raw["iv"]=[{**raw["iv"][0],"date":"2026-10-30T12:00:00+00:00"}]
        self.assertEqual(normalized(raw)["iv"][0]["date"],"2026-10-30")
        raw["iv"][0]["date"]="2026-10-30T12:00:00Z"
        self.assertEqual(normalized(raw)["iv"][0]["date"],"2026-10-30")

    def test_unclosed_daily_iv_and_exact_future_timestamps_are_excluded(self):
        raw=fixture()
        raw["iv"]=[{**raw["iv"][0],"date":"2026-12-16"}]
        raw["prices"]=[{**raw["prices"][0],"date":"2026-12-16"}]
        before_close=NOW-timedelta(seconds=1)
        early=parse_history_import(json.dumps(raw),format="json",iv_unit="decimal",now=before_close)
        self.assertFalse(early["iv"])
        self.assertFalse(early["prices"])
        self.assertTrue(any("session has not closed" in error for error in early["errors"]))
        after=parse_history_import(json.dumps(raw),format="json",iv_unit="decimal",now=NOW)
        self.assertEqual(len(after["iv"]),1)
        for value in ((NOW+timedelta(microseconds=1)).isoformat(),"2026-12-16T16:00:01-05:00"):
            with self.subTest(value=value):
                raw["iv"][0]["date"]=value
                future=parse_history_import(json.dumps(raw),format="json",iv_unit="decimal",now=NOW)
                self.assertFalse(future["iv"])
                self.assertTrue(any("future observation timestamp" in error for error in future["errors"]))

    def test_observed_offsets_shift_only_using_recorded_sessions_and_never_fill_missing_iv(self):
        snapshot=normalized()
        study=earnings_study(snapshot,"AAPL",now=NOW)
        row=study["events"][0]
        self.assertEqual((row["iv_before_29_date"],row["iv_before_1_date"]),("2026-10-02","2026-10-30"))
        self.assertEqual(row["iv_before_1_pct"],40)
        self.assertEqual(row["iv_after_1_pct"],20)
        snapshot["iv"]=[r for r in snapshot["iv"] if r["date"]!="2026-10-30"]
        missing=earnings_study(snapshot,"AAPL",now=NOW)["events"][0]
        self.assertIsNone(missing["iv_before_1_pct"])
        self.assertEqual(missing["iv_before_1_status"],"MISSING OBSERVED IV")
        self.assertIsNone(missing["crush_pp"])

    def test_crush_stats_use_matched_pairs_and_keep_sources_definitions_separate(self):
        raw=fixture()
        raw["iv"] += [{**r,"iv":.5 if r["date"]<EVENT.isoformat() else .6,
                       "definition":"Other IV convention","source":"Other provider"} for r in raw["iv"]]
        study=earnings_study(normalized(raw),"AAPL",now=NOW)
        summaries={r["source"]:r for r in study["crush_summary"]}
        self.assertEqual(summaries["Fixture IV"]["n"],1)
        self.assertAlmostEqual(summaries["Fixture IV"]["mean_crush_pp"],20)
        self.assertAlmostEqual(summaries["Fixture IV"]["median_crush_pct"],50)
        self.assertAlmostEqual(summaries["Other provider"]["mean_crush_pp"],-10)
        self.assertAlmostEqual(summaries["Other provider"]["median_crush_pct"],-20)
        self.assertTrue(all(r["small_sample"] for r in summaries.values()))
        self.assertEqual(study["gap_summary"]["event_window_n"],1)

    def test_missing_post_iv_does_not_pair_another_events_values_or_inflate_sample(self):
        raw=fixture()
        raw["events"].append({"symbol":"AAPL","event_date":"2026-09-03","timing":"UNKNOWN","source":"Fixture event"})
        raw["iv"]=[r for r in raw["iv"] if r["date"]>="2026-10-01"]
        summary=earnings_study(normalized(raw),"AAPL",now=NOW)["crush_summary"][0]
        self.assertEqual((summary["n"],summary["excluded"]),(1,1))
        self.assertAlmostEqual(summary["mean_crush_pp"],20)

    def test_future_event_is_expected_and_future_offsets_are_not_zero_or_predictions(self):
        raw=fixture()
        raw["events"]=[{"symbol":"AAPL","event_date":"2027-01-15","source":"Tentative calendar"}]
        result=earnings_study(normalized(raw),"AAPL",now=NOW)
        row=result["events"][0]
        self.assertEqual(row["status"],"UPCOMING / UNVERIFIED")
        self.assertIsNone(row["iv_after_1_pct"])
        self.assertEqual(row["iv_after_1_status"],"NOT YET OCCURRED")
        self.assertEqual(result["crush_summary"][0]["n"],0)
        self.assertIsNone(result["crush_summary"][0]["mean_crush_pp"])
        raw["events"][0]["reported"]=True
        self.assertFalse(normalized(raw)["events"])

    def test_unknown_and_during_announcement_timing_exclude_overnight_gap_only(self):
        for timing in ("UNKNOWN","DURING"):
            with self.subTest(timing=timing):
                result=earnings_study(normalized(fixture(timing=timing)),"AAPL",now=NOW)
                self.assertEqual(result["gap_summary"]["n"],0)
                self.assertEqual(result["gap_summary"]["event_window_n"],1)
                self.assertIsNone(result["events"][0]["overnight_gap_pct"])
                self.assertIsNotNone(result["events"][0]["event_window_return_pct"])

    def test_bmo_and_amc_gaps_use_correct_prior_close_and_reaction_open(self):
        for timing,first,last in (("BMO","2026-10-30","2026-11-02"),("AMC","2026-11-02","2026-11-03")):
            with self.subTest(timing=timing):
                snapshot=normalized(fixture(timing=timing))
                prices={r["date"]:r for r in snapshot["prices"]}
                row=earnings_study(snapshot,"AAPL",now=NOW)["events"][0]
                expected=(prices[last]["open"]/prices[first]["close"]-1)*100
                self.assertAlmostEqual(row["overnight_gap_pct"],expected)

    def test_raw_split_crossings_and_unverified_adjustments_are_excluded(self):
        snapshot=normalized(fixture(timing="AMC"))
        for row in snapshot["prices"]:row["adjustment"]="raw"
        self.assertEqual(earnings_study(snapshot,"AAPL",now=NOW)["gap_summary"]["n"],0)
        snapshot["corporate_actions_checked"]=True
        self.assertEqual(earnings_study(snapshot,"AAPL",now=NOW)["gap_summary"]["n"],1)
        snapshot["splits"]=[{"symbol":"AAPL","date":"2026-11-03","ratio":2,"source":"Fixture actions"}]
        result=earnings_study(snapshot,"AAPL",now=NOW)
        self.assertEqual((result["gap_summary"]["n"],result["gap_summary"]["event_window_n"]),(0,0))
        self.assertEqual(result["crush_summary"][0]["n"],1)

    def test_total_return_adjusted_prices_do_not_become_observed_stock_gaps(self):
        snapshot=normalized(fixture(timing="AMC"))
        for row in snapshot["prices"]:row["adjustment"]="total_return_adjusted"
        result=earnings_study(snapshot,"AAPL",now=NOW)
        self.assertEqual((result["gap_summary"]["n"],result["gap_summary"]["event_window_n"]),(0,0))
        self.assertEqual(result["crush_summary"][0]["n"],1)

    def test_symbol_isolation_and_duplicate_event_sources_cannot_double_count_results(self):
        raw=fixture()
        raw["events"] += [{**raw["events"][0],"symbol":"MSFT"},{**raw["events"][0],"source":"Conflicting event feed"}]
        snapshot=normalized(raw)
        self.assertIsNone(snapshot["symbol"])
        self.assertFalse(any(r["symbol"]=="AAPL" for r in snapshot["events"]))
        self.assertEqual(earnings_study(snapshot,"AAPL",now=NOW)["gap_summary"]["event_window_n"],0)
        self.assertTrue(any("conflicting duplicate" in e for e in snapshot["errors"]))

    def candidate(self, *, style="EUROPEAN", expiry_days=30):
        expiry=(NOW+timedelta(days=expiry_days)).date()
        settle=datetime.combine(expiry,datetime.min.time(),timezone.utc)+timedelta(hours=21)
        legs=(Leg("BUY","CALL",100,5,5.1,expiry,exercise_style=style,settlement="CASH"),
              Leg("SELL","CALL",105,3,3.1,expiry,exercise_style=style,settlement="CASH"))
        analysis=analyze(legs,spot=100,atm_iv=.3,valuation_time=NOW,settlement_time=settle,
                         fee_dollars=2.6,slippage_dollars=1,assignment_free_only=style=="EUROPEAN")
        return Candidate("AAPL",100,analysis.strategy,expiry,legs,analysis,1,(),.3,analysis.expected_move,90,(),{})

    def test_replay_is_explicitly_hypothetical_and_preserves_candidate_and_observed_inputs(self):
        candidate,snapshot=self.candidate(),normalized()
        saved=copy.deepcopy(snapshot)
        result=replay_candidate(candidate,snapshot,entry_offset=-7,exit_offset=-1,now=NOW)
        self.assertEqual(snapshot,saved)
        self.assertEqual(result["summary"]["n"],1)
        self.assertTrue(result["not_actual_options_pnl"])
        self.assertIn("Not actual options P/L",result["label"])
        self.assertIn("calibrated",result["label"])
        self.assertEqual(result["rows"][0]["horizon_days"],4)
        self.assertIsNotNone(result["rows"][0]["modeled_pnl_dollars"])
        expensive=replace(candidate,analysis=replace(candidate.analysis,fee_dollars=12.6))
        other=replay_candidate(expensive,snapshot,entry_offset=-7,exit_offset=-1,now=NOW)
        self.assertAlmostEqual(result["rows"][0]["modeled_pnl_dollars"]-other["rows"][0]["modeled_pnl_dollars"],10)

    def test_replay_american_approximation_is_labeled_and_does_not_claim_capped_interim_risk(self):
        result=replay_candidate(self.candidate(style="AMERICAN"),normalized(),now=NOW)
        self.assertEqual(result["summary"]["n"],1)
        self.assertTrue(any("American" in w and "not capped" in w for w in result["warnings"]))

    def test_replay_rejects_multiple_iv_sources_or_definitions_instead_of_pooling_events(self):
        raw=fixture()
        raw["iv"] += [{**row,"source":"Other provider"} for row in raw["iv"]]
        snapshot=normalized(raw)
        with self.assertRaisesRegex(ValueError,"one IV source and definition"):
            replay_candidate(self.candidate(),snapshot,now=NOW)
        snapshot["iv"]=[row for row in snapshot["iv"] if row["source"]=="Fixture IV"]
        self.assertEqual(replay_candidate(self.candidate(),snapshot,now=NOW)["summary"]["n"],1)
        snapshot["iv"] += [{**row,"definition":"Other IV convention"} for row in snapshot["iv"]]
        with self.assertRaisesRegex(ValueError,"one IV source and definition"):
            replay_candidate(self.candidate(),snapshot,now=NOW)

    def test_replay_excludes_missing_iv_and_horizon_beyond_current_expiration(self):
        result=replay_candidate(self.candidate(expiry_days=2),normalized(),now=NOW)
        self.assertEqual(result["summary"]["n"],0)
        self.assertIn("SETTLEMENT",result["rows"][0]["status"])
        snapshot=normalized()
        snapshot["iv"]=[r for r in snapshot["iv"] if r["date"]!="2026-10-30"]
        result=replay_candidate(self.candidate(),snapshot,now=NOW)
        self.assertEqual(result["summary"]["n"],0)
        self.assertIsNone(result["rows"][0]["modeled_pnl_dollars"])

    def test_replay_rejects_wrong_source_symbol_changed_legs_and_invalid_windows(self):
        candidate=self.candidate()
        with self.assertRaises(ValueError):replay_candidate(candidate,normalized(fixture(symbol="MSFT")),now=NOW)
        with self.assertRaises(ValueError):replay_candidate(replace(candidate,legs=(replace(candidate.legs[0],strike=99),candidate.legs[1])),normalized(),now=NOW)
        for first,last in ((-1,-7),(0,1),(1,1)):
            with self.subTest(first=first,last=last),self.assertRaises(ValueError):
                replay_candidate(candidate,normalized(),entry_offset=first,exit_offset=last,now=NOW)


if __name__ == "__main__":
    unittest.main()
