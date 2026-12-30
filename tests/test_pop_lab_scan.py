"""Focused bounded enumeration and cached-criteria checks for P.O.P Lab."""

from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import math
import itertools
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from src import pop_lab_scan
from src.pop_lab_data import OptionQuote
from src.pop_lab_scan import _reliability, _score, qualification, rescore, scan_page, scan_symbol
from src.vertical_options import validate_vertical


ET = ZoneInfo("America/New_York")
EXPIRY = date(2026, 12, 18)
SETTLE = datetime(2026, 12, 18, 16, tzinfo=ET)
VALUATION = datetime(2026, 12, 11, 16, tzinfo=ET)


def quote(kind: str, strike: float, bid: float, ask: float, *, symbol: str = "XSP",
          root: str = "XSP", style: str = "EUROPEAN", settlement: str = "CASH",
          iv: float = .224, issues: tuple[str, ...] = ()) -> OptionQuote:
    return OptionQuote(
        symbol=symbol, root_symbol=root, kind=kind, strike=strike, expiration=EXPIRY,
        bid=bid, ask=ask, bid_size=20, ask_size=20, quote_time=VALUATION - timedelta(minutes=1),
        chain_time=VALUATION - timedelta(minutes=1), iv=iv,
        delta=.15, gamma=.02, theta=-.03, vega=.2, rho=.01,
        volume=300, open_interest=1000, multiplier=100,
        exercise_style=style, settlement=settlement, settlement_time=SETTLE,
        osi_key=f"{root}{EXPIRY:%y%m%d}{kind[0]}{strike:g}", issues=issues,
    )


BASE_SETTINGS = {
    "min_pop": 85, "min_rr": 2.0, "max_risk": 500,
    "max_contracts": 1, "min_dte": 1, "max_dte": 45,
    "min_oi": 100, "min_volume": 20, "max_spread": .25,
    "max_abs_delta": 1, "min_em_protection": 0,
    "assignment_free": True, "cash_only": True,
    "mode": "Strict Mode", "pricing": "Natural",
    "fee_per_contract": 0,
    "is_index": True,
}


class PopLabScanTests(unittest.TestCase):
    def test_cached_full_search_matches_uncached_leg_checks_and_cursor_exactly(self):
        rows, settings = self._deep_rows(7), self._deep_settings(strategy="Automatic")
        pop_lab_scan._cached_page.cache_clear()
        with patch.object(pop_lab_scan, "_deep_units", wraps=pop_lab_scan._deep_units) as prepare:
            fast = self._pages(rows, settings, quantum=7)
            self.assertEqual(prepare.call_count, 1)
        original = pop_lab_scan._deep_prefilter
        def checked(*args, **kwargs):
            return original(*args, validated_legs=False)
        with patch.object(pop_lab_scan, "_cached_page", new=pop_lab_scan._prepare_page), \
             patch.object(pop_lab_scan, "_deep_prefilter", side_effect=checked):
            baseline = self._pages(rows, settings, quantum=7)
        self.assertEqual(fast, baseline)
        # Source/settings/time changes must still invalidate a saved cursor.
        first = fast[0]
        for changed_rows, changed_settings, changed_time in (
            ([replace(rows[0], bid=rows[0].bid+.001), *rows[1:]], settings, VALUATION),
            (rows, {**settings,"min_pop":99}, VALUATION),
            (rows, settings, VALUATION+timedelta(seconds=1)),
        ):
            with self.assertRaisesRegex(ValueError,"cursor does not match"):
                scan_page("XSP",100,changed_rows,changed_time,changed_settings,
                          cursor=first.next_cursor,max_attempts=50)

    def _xsp(self):
        rows = [
            quote("PUT", 660, .08, .10), quote("PUT", 665, .35, .40),
            quote("PUT", 706, 2.4, 2.5), quote("CALL", 706, 2.4, 2.5),
            quote("CALL", 733, .45, .49), quote("CALL", 738, .17, .20),
        ]
        return scan_symbol("XSP", 706.62, rows, VALUATION, dict(BASE_SETTINGS))

    def test_fixed_condor_keeps_payoff_and_rejects_default_ratio(self):
        scan = self._xsp()
        matches = [candidate for candidate in scan.candidates
                   if candidate.strategy == "Iron condor" and
                   [leg.strike for leg in candidate.legs] == [660, 665, 733, 738]]
        self.assertEqual(len(matches), 1)
        candidate = matches[0]
        self.assertAlmostEqual(candidate.analysis.max_profit, 50)
        self.assertAlmostEqual(candidate.analysis.max_loss, 450)
        self.assertAlmostEqual(candidate.analysis.breakevens[0], 664.5)
        self.assertAlmostEqual(candidate.analysis.breakevens[-1], 733.5)
        self.assertGreaterEqual(candidate.analysis.pop, .85)
        self.assertLess(candidate.analysis.pop, .90)
        self.assertTrue(any("Reward/risk" in issue for issue in candidate.reasons))

    def test_pop_threshold_requalifies_existing_trade_without_new_scan(self):
        candidate = next(c for c in self._xsp().candidates if c.strategy == "Iron condor"
                         and [leg.strike for leg in c.legs] == [660, 665, 733, 738])
        permissive = {**BASE_SETTINGS, "min_rr": 0}
        self.assertFalse(qualification(candidate, permissive))
        self.assertTrue(any("POP" in reason for reason in
                            qualification(candidate, {**permissive, "min_pop": 90})))
        self.assertFalse(qualification(candidate, permissive))

    def test_missing_contracts_are_never_modeled(self):
        rows = [quote("PUT", 706, 2, 2.1, issues=("stale quote",)),
                quote("CALL", 706, 2, 2.1)]
        scan = scan_symbol("XSP", 706.62, rows, VALUATION, dict(BASE_SETTINGS))
        self.assertFalse(scan.candidates)
        self.assertTrue(any("skipped" in reason for reason in scan.diagnostics))

    def test_closing_snapshot_marker_and_quality_survive_scanning_and_rescore(self):
        live_rows = [quote("PUT", 706, 2.4, 2.5), quote("CALL", 706, 2.4, 2.5)]
        settings = {**BASE_SETTINGS, "min_pop": 1, "strategy": "Long straddle"}
        live = scan_symbol("XSP", 706, live_rows, VALUATION, settings).candidates[0]
        closing_rows = [replace(row, research_only=True, quote_type="CLOSING")
                        for row in live_rows]
        closing = scan_symbol("XSP", 706, closing_rows, VALUATION, settings).candidates[0]
        self.assertFalse(live.research_only)
        self.assertTrue(closing.research_only)
        self.assertEqual(closing.analysis, live.analysis)
        self.assertLess(closing.reliability_score, live.reliability_score)
        self.assertLessEqual(closing.reliability_score, 50)
        self.assertIn("closing snapshot; not live", closing.reliability_notes)
        rescored = rescore(closing, {**settings, "max_risk": 900})
        self.assertTrue(rescored.research_only)
        self.assertEqual(rescored.analysis, closing.analysis)
        self.assertEqual(rescored.reliability_notes, closing.reliability_notes)
        mixed = scan_symbol("XSP", 706, [live_rows[0], closing_rows[1]],
                            VALUATION, settings).candidates[0]
        self.assertTrue(mixed.research_only)

    def test_missing_contract_time_is_modelable_only_for_disclosed_research(self):
        rows = [replace(quote("PUT", 706, 2.4, 2.5), quote_time=None),
                replace(quote("CALL", 706, 2.4, 2.5), quote_time=None)]
        settings = {**BASE_SETTINGS, "min_pop": 1, "strategy": "Long straddle"}
        live = scan_symbol("XSP", 706, rows, VALUATION, settings)
        self.assertEqual(live.contracts_analyzed, 0)
        self.assertFalse(live.candidates)
        snapshot = scan_symbol("XSP", 706,
                               [replace(row, research_only=True) for row in rows],
                               VALUATION, settings)
        self.assertEqual(snapshot.contracts_analyzed, 2)
        self.assertEqual(len(snapshot.candidates), 1)
        candidate = snapshot.candidates[0]
        self.assertTrue(candidate.research_only)
        self.assertTrue(all(leg.quote_time is None for leg in candidate.legs))
        self.assertIn("missing quote timestamp", candidate.reliability_notes)

    def test_debit_pairs_use_vertical_options_structure_validation(self):
        rows = [quote("CALL", 95, 6.5, 6.6), quote("CALL", 100, 3.1, 3.2),
                quote("CALL", 105, 1.1, 1.2), quote("PUT", 95, 1.1, 1.2),
                quote("PUT", 100, 3.1, 3.2), quote("PUT", 105, 6.5, 6.6)]
        with patch.object(pop_lab_scan, "validate_vertical", wraps=validate_vertical) as validator:
            result = scan_symbol("XSP", 100, rows, VALUATION, dict(BASE_SETTINGS))
        debit_pairs = [candidate for candidate in result.candidates
                       if candidate.strategy in {"Bull call debit spread", "Bear put debit spread"}]
        self.assertEqual(len(debit_pairs), 6)
        self.assertTrue(any("credit spread" in candidate.strategy for candidate in result.candidates))
        self.assertEqual(validator.call_count, len(debit_pairs))
        self.assertEqual({call.kwargs["call_put"] for call in validator.call_args_list}, {"CALL", "PUT"})
        for call in validator.call_args_list:
            args = call.kwargs
            self.assertEqual(args["quantity"], 1)
            self.assertTrue(args["buy_strike"] < args["sell_strike"] if args["call_put"] == "CALL"
                            else args["buy_strike"] > args["sell_strike"])

    def test_american_short_requires_assignment_opt_out_and_remains_research(self):
        rows = [quote("CALL", 700, 7, 7.1, symbol="SPY", root="SPY",
                      style="AMERICAN", settlement="PHYSICAL"),
                quote("CALL", 710, 3, 3.1, symbol="SPY", root="SPY",
                      style="AMERICAN", settlement="PHYSICAL"),
                quote("PUT", 700, 5, 5.1, symbol="SPY", root="SPY",
                      style="AMERICAN", settlement="PHYSICAL")]
        scan = scan_symbol("SPY", 705, rows, VALUATION,
                           {**BASE_SETTINGS, "assignment_free": False, "cash_only": False})
        self.assertTrue(scan.candidates)
        shorts = [candidate for candidate in scan.candidates if any(leg.action == "SELL" for leg in candidate.legs)]
        self.assertTrue(shorts)
        self.assertTrue(all(candidate.research_only and candidate.research_reasons for candidate in shorts))
        self.assertTrue(all(any("expiration-only" in note for note in candidate.reliability_notes) for candidate in shorts))
        strict = scan_symbol("SPY", 705, rows, VALUATION,
                             {**BASE_SETTINGS, "assignment_free": True, "cash_only": False})
        self.assertFalse(any(any(leg.action == "SELL" for leg in candidate.legs)
                             for candidate in strict.candidates))

    def test_contract_ceiling_does_not_multiply_one_lot_risk(self):
        candidate = next(c for c in self._xsp().candidates if c.strategy == "Iron condor"
                         and [leg.strike for leg in c.legs] == [660, 665, 733, 738])
        self.assertEqual(qualification(candidate, {**BASE_SETTINGS, "max_contracts": 10}),
                         qualification(candidate, BASE_SETTINGS))

    def test_liquidity_delta_and_earnings_fail_explicitly(self):
        candidate = next(c for c in self._xsp().candidates if c.strategy == "Iron condor"
                         and [leg.strike for leg in c.legs] == [660, 665, 733, 738])
        delta_candidate = replace(candidate, net_greeks={**candidate.net_greeks, "delta": .25})
        failures = qualification(delta_candidate, {**BASE_SETTINGS, "min_rr": 0,
                                              "min_oi": 1500, "min_volume": 400,
                                              "max_spread": .01, "max_abs_delta": .01})
        self.assertTrue(any("Open interest" in issue for issue in failures))
        self.assertTrue(any("Option volume" in issue for issue in failures))
        self.assertTrue(any("Bid/ask spread" in issue for issue in failures))
        self.assertTrue(any("Net delta" in issue for issue in failures))
        self.assertNotIn("Earnings date unverified", qualification(candidate,
                             {**BASE_SETTINGS, "min_rr": 0, "earnings_avoid_days": 10}))

    def test_high_probability_requires_explicit_ratio_relaxation(self):
        candidate = next(c for c in self._xsp().candidates if c.strategy == "Iron condor"
                         and [leg.strike for leg in c.legs] == [660, 665, 733, 738])
        mode = {**BASE_SETTINGS, "mode": "High Probability Mode"}
        self.assertTrue(any("Reward/risk" in reason for reason in qualification(candidate, mode)))
        self.assertFalse(qualification(candidate, {**mode, "relax_rr": True}))
        self.assertTrue(any("Reward/risk" in reason for reason in
                            qualification(candidate, {**BASE_SETTINGS, "relax_rr": True})))

    def test_three_strike_butterfly_has_two_short_center_contracts(self):
        rows = [quote("PUT", 100, 2, 2.1), quote("CALL", 95, 6.5, 6.6),
                quote("CALL", 100, 3.1, 3.2), quote("CALL", 105, 1.1, 1.2)]
        result = scan_symbol("XSP", 100, rows, VALUATION, dict(BASE_SETTINGS))
        flies = [candidate for candidate in result.candidates
                 if candidate.strategy == "Defined-risk butterfly"]
        self.assertEqual(len(flies), 1)
        self.assertEqual([leg.quantity for leg in flies[0].legs], [1, 2, 1])
        self.assertAlmostEqual(flies[0].analysis.max_loss, 160)
        self.assertAlmostEqual(flies[0].analysis.max_profit, 340)

    def test_dense_front_expiration_cannot_starve_later_one(self):
        first = []
        for strike in range(92, 110):
            premium = max(.2, 5 - abs(strike - 100) * .25)
            first.extend((quote("CALL", strike, premium, premium + .05),
                          quote("PUT", strike, premium, premium + .05)))
        second_expiry = date(2026, 12, 25)
        second_settle = datetime(2026, 12, 25, 16, tzinfo=ET)
        later = [replace(quote("CALL", 100, 3, 3.1), expiration=second_expiry,
                         settlement_time=second_settle),
                 replace(quote("CALL", 105, 1, 1.1), expiration=second_expiry,
                         settlement_time=second_settle),
                 replace(quote("PUT", 100, 3, 3.1), expiration=second_expiry,
                         settlement_time=second_settle)]
        result = scan_symbol("XSP", 100, first + later, VALUATION, dict(BASE_SETTINGS))
        self.assertTrue(any(c.expiry == second_expiry for c in result.candidates))
        self.assertTrue(result.truncated)
        self.assertTrue(any("Scan incomplete" in note for note in result.diagnostics))

    def test_ranking_favors_positive_ev_over_higher_pop_negative_ev(self):
        negative = SimpleNamespace(pop=.99, expected_value=-100, max_loss=200, reward_risk=2)
        positive = SimpleNamespace(pop=.75, expected_value=80, max_loss=200, reward_risk=2)
        self.assertGreater(_score(positive, 90, 90, 90, 500),
                           _score(negative, 90, 90, 90, 500))

    def test_reliability_is_quote_quality_heuristic_and_affects_score(self):
        fresh = SimpleNamespace(quote_time=VALUATION - timedelta(minutes=1),
                                quote_type="REALTIME", iv=.224)
        delayed = SimpleNamespace(quote_time=VALUATION - timedelta(minutes=12),
                                  quote_type="DELAYED", iv=.30)
        clean_score, clean_notes = _reliability((fresh,), (.224, .224), VALUATION,
                                                 bounded=False)
        weak_score, weak_notes = _reliability((delayed,), (.20, .30), VALUATION,
                                               bounded=True)
        self.assertGreater(clean_score, weak_score)
        self.assertTrue(any("delayed" in note for note in weak_notes))
        self.assertTrue(any("ATM" in note for note in weak_notes))
        analysis = SimpleNamespace(pop=.8, expected_value=20, max_loss=200, reward_risk=2)
        self.assertGreater(_score(analysis, 80, clean_score, 80, 500),
                           _score(analysis, 80, weak_score, 80, 500))

    def test_rescore_reacts_to_capital_limit_without_market_calls(self):
        candidate = next(c for c in self._xsp().candidates if c.strategy == "Iron condor"
                         and [leg.strike for leg in c.legs] == [660, 665, 733, 738])
        loosened = rescore(candidate, {**BASE_SETTINGS, "max_risk": 900, "min_rr": 0})
        self.assertGreater(loosened.score, candidate.score)
        self.assertFalse(loosened.reasons)
        self.assertEqual(loosened.analysis, candidate.analysis)

    def test_all_buy_long_straddle_has_proven_unbounded_reward(self):
        rows = [quote("PUT", 706, 2.4, 2.5), quote("CALL", 706, 2.4, 2.5)]
        settings = {**BASE_SETTINGS, "min_pop": 1, "max_risk": 550,
                    "min_rr": 2, "max_abs_delta": 1}
        result = scan_symbol("XSP", 706, rows, VALUATION, settings)
        candidate = next(c for c in result.candidates if c.strategy == "Long straddle")
        self.assertIsNone(candidate.analysis.max_profit)
        self.assertIsNone(candidate.analysis.reward_risk)
        self.assertTrue(math.isinf(candidate.effective_reward_risk))
        self.assertFalse(qualification(candidate, settings))
        self.assertGreater(candidate.score, 0)

    def test_unknown_ratio_on_short_strategy_remains_a_failure(self):
        candidate = next(c for c in self._xsp().candidates if c.strategy == "Iron condor"
                         and [leg.strike for leg in c.legs] == [660, 665, 733, 738])
        unknown = replace(candidate, analysis=replace(candidate.analysis,
                                                       reward_risk=None, max_profit=None))
        self.assertIsNone(unknown.effective_reward_risk)
        self.assertTrue(any("Reward/risk unavailable" in reason for reason in
                            qualification(unknown, BASE_SETTINGS)))

    def test_mixed_option_roots_never_qualify_or_reach_candidate_list(self):
        rows = [quote("PUT", 706, 2.4, 2.5, root="XSP"),
                quote("CALL", 706, 2.4, 2.5, root="SPXW")]
        scanned = scan_symbol("XSP", 706, rows, VALUATION,
                              {**BASE_SETTINGS, "min_pop": 1, "max_risk": 550})
        self.assertFalse(scanned.candidates)
        self.assertTrue(any("Mixed contract roots" in note for note in scanned.diagnostics))
        single_root = scan_symbol("XSP", 706,
                                  [quote("PUT", 706, 2.4, 2.5), quote("CALL", 706, 2.4, 2.5)],
                                  VALUATION, {**BASE_SETTINGS, "min_pop": 1, "max_risk": 550})
        candidate = single_root.candidates[0]
        altered = replace(candidate, quotes=(candidate.quotes[0],
                                             replace(candidate.quotes[1], root_symbol="SPXW")))
        self.assertTrue(any("Mixed or unverified option roots" in issue for issue in
                            qualification(altered, {**BASE_SETTINGS, "min_pop": 1, "max_risk": 550})))

    def _deep_settings(self, **overrides):
        return {**BASE_SETTINGS, "min_pop": 1, "min_rr": 0, "max_risk": 100000,
                "fee_per_contract": 0, "max_spread": 1, "strategy": "Bull call debit spread", **overrides}

    def _deep_rows(self, count=41):
        strikes = sorted({*range(80, 80+count), 100})
        return [quote("CALL", strike, (200-strike)*.1, (200-strike)*.1+.01)
                for strike in strikes] + [quote("PUT", 100, 1, 1.01)]

    def _pages(self, rows, settings, *, quantum=137, spot=100):
        cursor, pages = None, []
        while True:
            page = scan_page("XSP", spot, rows, VALUATION, settings,
                             cursor=cursor, max_attempts=quantum)
            pages.append(page)
            self.assertLessEqual(page.attempted, quantum)
            self.assertLessEqual(len(page.candidates), quantum)
            self.assertEqual(page.complete, page.next_cursor is None)
            if page.complete:
                return pages
            cursor = page.next_cursor
            # The checkpoint must survive SQLite/JSON round trips.
            import json
            cursor = json.loads(json.dumps(cursor))
            self.assertLess(len(pages), 10000)

    def test_dte_uses_new_york_date_after_utc_midnight_in_both_scanners(self):
        valuation_utc = datetime(2026, 12, 16, 4, tzinfo=timezone.utc)
        valuation_et = valuation_utc.astimezone(ET)
        self.assertEqual(valuation_et.date(), date(2026, 12, 15))
        expiry = date(2026, 12, 16)
        settlement = datetime(2026, 12, 16, 16, tzinfo=ET)
        closed = datetime(2026, 12, 15, 16, tzinfo=ET)
        rows = [replace(row, expiration=expiry, settlement_time=settlement,
                        quote_time=closed, chain_time=closed,
                        research_only=True, quote_type="CLOSING") for row in (
            quote("CALL", 100, 3.1, 3.2), quote("CALL", 105, 1.1, 1.2),
            quote("PUT", 100, 3.1, 3.2))]
        settings = self._deep_settings(min_dte=1, max_dte=1)
        utc_page = scan_page("XSP", 100, rows, valuation_utc, settings, max_attempts=1)
        et_page = scan_page("XSP", 100, rows, valuation_et, settings, max_attempts=1)
        self.assertEqual(utc_page, et_page)
        self.assertTrue(utc_page.complete)
        self.assertEqual((utc_page.attempted, utc_page.evaluated), (1, 1))
        self.assertEqual(len(utc_page.candidates), 1)
        self.assertEqual(utc_page.candidates[0].expiry, expiry)
        utc_legacy = scan_symbol("XSP", 100, rows, valuation_utc, settings)
        et_legacy = scan_symbol("XSP", 100, rows, valuation_et, settings)
        self.assertEqual(utc_legacy, et_legacy)
        self.assertEqual(len(utc_legacy.candidates), 1)
        # The same contract is DTE0 after New York midnight, not UTC midnight.
        next_market_day = datetime(2026, 12, 16, 5, tzinfo=timezone.utc)
        self.assertFalse(scan_page("XSP", 100, rows, next_market_day, settings).candidates)
        for scanner in (scan_page, scan_symbol):
            with self.assertRaisesRegex(ValueError, "timezone"):
                scanner("XSP", 100, rows, valuation_utc.replace(tzinfo=None), settings)

    def test_deep_page_reaches_far_strikes_beyond_nearest_eighteen(self):
        rows, settings = self._deep_rows(), self._deep_settings()
        pages = self._pages(rows, settings)
        candidates = [candidate for page in pages for candidate in page.candidates]
        self.assertEqual(sum(page.attempted for page in pages), 41*40//2)
        self.assertEqual(sum(page.evaluated for page in pages), 41*40//2)
        self.assertEqual(pages[-1].contracts_analyzed, 42)
        self.assertTrue(any([leg.strike for leg in candidate.legs] == [80,120] for candidate in candidates))
        self.assertFalse(any("scope capped" in note for page in pages for note in page.diagnostics))
        legacy = scan_symbol("XSP", 100, rows, VALUATION, settings)
        self.assertFalse(any([leg.strike for leg in c.legs] == [80,120] for c in legacy.candidates))

    def test_deep_pages_finish_beyond_five_thousand_pairs_without_duplicates(self):
        rows, settings = self._deep_rows(110), self._deep_settings()
        pages = self._pages(rows, settings)
        candidates = [candidate for page in pages for candidate in page.candidates]
        self.assertEqual(sum(page.attempted for page in pages), 110*109//2)
        self.assertEqual(sum(page.evaluated for page in pages), 110*109//2)
        self.assertGreater(len(candidates), 5000)
        identities = [(c.expiry, c.strategy, tuple((leg.kind, leg.strike, leg.action) for leg in c.legs)) for c in candidates]
        self.assertEqual(len(identities), len(set(identities)))
        self.assertTrue(pages[-1].complete)
        self.assertIsNone(pages[-1].next_cursor)

    def test_deep_cursor_determinism_deduplication_and_quantum_independence(self):
        rows, settings = self._deep_rows(12), self._deep_settings()
        first = self._pages(rows, settings, quantum=7)
        reordered = self._pages(list(reversed(rows)) + [rows[0], rows[-1]], settings, quantum=19)
        def ordered(pages):
            return sorted((c.strategy, tuple((leg.kind, leg.strike) for leg in c.legs), c.analysis)
                          for page in pages for c in page.candidates)
        self.assertEqual(ordered(first), ordered(reordered))
        self.assertEqual(sum(p.attempted for p in first), sum(p.attempted for p in reordered))
        source = scan_page("XSP", 100, rows, VALUATION, settings, max_attempts=1)
        for changed_rows, changed_settings, changed_time in (
                (rows, {**settings, "min_rr": 1}, VALUATION),
                ([replace(rows[0], bid=rows[0].bid+.01), *rows[1:]], settings, VALUATION),
                (rows, settings, VALUATION+timedelta(seconds=1))):
            with self.assertRaisesRegex(ValueError, "cursor does not match"):
                scan_page("XSP", 100, changed_rows, changed_time, changed_settings,
                          cursor=source.next_cursor, max_attempts=1)
        with self.assertRaisesRegex(ValueError, "positive integer"):
            scan_page("XSP", 100, rows, VALUATION, settings, max_attempts=0)

    def test_deep_families_round_robin_and_iron_fly_body_need_not_equal_spot(self):
        rows = [quote("PUT", 660, .08, .10), quote("PUT", 665, .35, .40),
                quote("PUT", 706, 2.4, 2.5), quote("CALL", 706, 2.4, 2.5),
                quote("CALL", 733, .45, .49), quote("CALL", 738, .17, .20)]
        page = scan_page("XSP", 706.62, rows, VALUATION,
                         self._deep_settings(strategy="Automatic"), max_attempts=10)
        families = {candidate.strategy for candidate in page.candidates}
        self.assertIn("Iron condor", families)
        self.assertIn("Iron butterfly", families)
        fly = next(candidate for candidate in page.candidates if candidate.strategy == "Iron butterfly")
        self.assertEqual((fly.legs[1].strike, fly.legs[2].strike), (706,706))
        self.assertNotEqual(fly.legs[1].strike, fly.spot)
        self.assertTrue(page.next_cursor)

    def test_deep_put_butterfly_is_modeled_with_exact_middle_quantity(self):
        rows = [quote("PUT", 95, 1., 1.01), quote("PUT", 100, 3., 3.01),
                quote("PUT", 105, 6., 6.01), quote("CALL", 100, 3., 3.01)]
        pages = self._pages(rows, self._deep_settings(strategy="Defined-risk butterfly"))
        butterfly = next(c for p in pages for c in p.candidates)
        self.assertTrue(all(leg.kind == "PUT" for leg in butterfly.legs))
        self.assertEqual([leg.quantity for leg in butterfly.legs], [1,2,1])

    def test_deep_cheap_pruning_matches_exact_qualification_and_avoids_models(self):
        rows, settings = self._deep_rows(9), self._deep_settings()
        original = [c for p in self._pages(rows, settings) for c in p.candidates]
        for pricing in ("Natural", "Midpoint"):
            constrained = {**settings, "pricing": pricing, "max_risk": 26,
                           "min_rr": 4, "fee_per_contract": .65, "slippage_per_contract": .02}
            broad = {**constrained, "max_risk": 100000, "min_rr": 0}
            all_modeled = [c for p in self._pages(rows, broad) for c in p.candidates]
            expected = {tuple(leg.strike for leg in c.legs) for c in all_modeled if not qualification(c, constrained)}
            pages = self._pages(rows, constrained)
            actual = {tuple(leg.strike for leg in c.legs) for p in pages for c in p.candidates if not c.reasons}
            self.assertEqual(actual, expected)
            self.assertGreater(sum(p.prefiltered for p in pages), 0)
            boundary = all_modeled[0]
            equal = {**broad, "max_risk": boundary.analysis.max_loss,
                     "min_rr": boundary.analysis.reward_risk}
            equality_pages = self._pages(rows, equal)
            self.assertTrue(any(tuple(leg.strike for leg in c.legs) == tuple(leg.strike for leg in boundary.legs)
                                for p in equality_pages for c in p.candidates))
        with patch.object(pop_lab_scan, "analyze", side_effect=AssertionError("must prune first")):
            page = scan_page("XSP", 100, rows, VALUATION,
                             {**settings, "min_oi": 1000000}, max_attempts=20)
        self.assertEqual(page.prefiltered, page.attempted)
        self.assertEqual(page.evaluated, 0)
        self.assertTrue(page.contract_rejection_counts)
        self.assertTrue(original)

    def test_deep_filters_known_bad_legs_before_pair_cursor_and_keeps_atm_inventory(self):
        rows = [replace(quote("CALL", strike, (250-strike)*.02, (250-strike)*.02+.01),
                        open_interest=1000 if strike >= 179 else 0)
                for strike in range(1,201)]
        rows.append(replace(quote("PUT", 100, 1, 1.01), open_interest=0))
        settings = self._deep_settings()
        first = scan_page("XSP", 100, rows, VALUATION, settings, max_attempts=50)
        self.assertEqual(first.contracts_analyzed, 201)
        self.assertEqual(first.attempted, 50)
        self.assertEqual(first.evaluated, 50)
        self.assertTrue(first.candidates)
        self.assertTrue(all(all(leg.strike >= 179 for leg in c.legs) for c in first.candidates))
        self.assertEqual(sum(count for _, count in first.contract_rejection_counts), 179)
        self.assertTrue(any("contracts excluded before combinations" in note for note in first.diagnostics))
        second = scan_page("XSP", 100, rows, VALUATION, settings,
                           cursor=first.next_cursor, max_attempts=50)
        self.assertFalse(second.contract_rejection_counts)
        self.assertFalse(any("contracts excluded before combinations" in note for note in second.diagnostics))
        # Even an excluded quote is part of the frozen source fingerprint.
        with self.assertRaisesRegex(ValueError, "cursor does not match"):
            scan_page("XSP", 100, [replace(rows[0], bid=rows[0].bid+.001), *rows[1:]],
                      VALUATION, settings, cursor=first.next_cursor)
        small = self._deep_rows(8)
        small = [replace(q, open_interest=0) if q.kind == "CALL" and q.strike < 83 else q for q in small]
        brute = [c for p in self._pages(small, {**settings, "min_oi": 0}) for c in p.candidates]
        expected = {tuple(leg.strike for leg in c.legs) for c in brute if not qualification(c, settings)}
        filtered = [c for p in self._pages(small, settings) for c in p.candidates]
        self.assertEqual({tuple(leg.strike for leg in c.legs) for c in filtered if not c.reasons}, expected)

    def test_deep_pages_keep_expirations_roots_and_assignment_research_separate(self):
        rows = self._deep_rows(4)
        second_expiry = EXPIRY + timedelta(days=7)
        second = [replace(row, expiration=second_expiry, root_symbol="SPXW",
                          settlement_time=SETTLE+timedelta(days=7), osi_key="second-"+row.osi_key) for row in rows]
        pages = self._pages(rows+second, self._deep_settings(), quantum=2)
        self.assertEqual({c.expiry for p in pages for c in p.candidates}, {EXPIRY,second_expiry})
        self.assertTrue(all(len({q.root_symbol for q in c.quotes}) == 1 for p in pages for c in p.candidates))
        american = [replace(row, symbol="SPY", root_symbol="SPY", exercise_style="AMERICAN", settlement="PHYSICAL") for row in rows]
        allowed = self._pages(american, self._deep_settings(assignment_free=False, cash_only=False))
        self.assertTrue(all(c.research_only and c.research_reasons for p in allowed for c in p.candidates))
        self.assertTrue(any(p.candidates for p in allowed))
        blocked = self._pages(american, self._deep_settings(assignment_free=True, cash_only=False))
        self.assertFalse(any(p.candidates for p in blocked))
        self.assertTrue(any("early assignment" in reason for p in blocked for reason, _ in p.rejection_counts))
        with patch("builtins.open", side_effect=AssertionError("pure scanner did file I/O")), \
             patch("socket.create_connection", side_effect=AssertionError("pure scanner did network I/O")):
            pure = scan_page("XSP", 100, rows, VALUATION, self._deep_settings(), max_attempts=2)
        self.assertGreater(pure.evaluated, 0)

    def test_priority_prefix_is_bounded_and_permutates_every_family_slot_once(self):
        rows = [quote(kind, strike, 1 + abs(strike - 100) * .02,
                      1.05 + abs(strike - 100) * .02)
                for kind in ("PUT", "CALL") for strike in range(90, 111)]
        units, _, _, _ = pop_lab_scan._deep_units(rows, 100, VALUATION,
                                                  self._deep_settings(strategy="Automatic"))
        self.assertEqual(len(units), 10)
        for unit in units:
            with self.subTest(family=unit["family"]):
                prefix = unit["priority"]
                self.assertLessEqual(len(prefix), 96)
                self.assertEqual(len(prefix), len(set(prefix)))
                actual = [pop_lab_scan._priority_at(i, prefix, unit["priority_excluded"])
                          for i in range(unit["count"])]
                self.assertEqual(sorted(actual), list(range(unit["count"])))
                self.assertEqual(actual[:len(prefix)], list(prefix))
                self.assertTrue(all(pop_lab_scan._deep_spec(unit, i, prioritized=True) is not None
                                    for i in range(len(prefix))))
        dense = [quote(kind, strike, 2, 2.05)
                 for kind in ("PUT", "CALL") for strike in range(1, 1001)]
        large, _, _, _ = pop_lab_scan._deep_units(dense, 500, VALUATION,
                                                  self._deep_settings(strategy="Automatic"))
        self.assertGreater(max(unit["count"] for unit in large), 10_000_000_000)
        self.assertTrue(all(len(unit["priority"]) <= 96 for unit in large))

    def test_priority_pages_match_independent_all_family_payoffs_with_costs(self):
        calls = [quote("CALL", strike, bid, bid + .05)
                 for strike, bid in ((90, 11.2), (95, 7), (100, 3.7), (105, 1.7), (110, .7))]
        puts = [quote("PUT", row.strike, opposite.bid, opposite.ask)
                for row, opposite in zip(calls, reversed(calls))]
        specifications = []
        for source, names in ((calls, ("Bull call debit spread", "Bear call credit spread")),
                              (puts, ("Bull put credit spread", "Bear put debit spread"))):
            for low, high in itertools.combinations(source, 2):
                specifications.extend(((names[0], (low, high), ("BUY", "SELL"), (1, 1)),
                                       (names[1], (high, low), ("BUY", "SELL"), (1, 1))))
            for low, center, high in itertools.combinations(source, 3):
                if center.strike - low.strike == high.strike - center.strike:
                    specifications.append(("Defined-risk butterfly", (low, center, high),
                                           ("BUY", "SELL", "BUY"), (1, 2, 1)))
        for put, call in itertools.product(puts, calls):
            if put.strike <= call.strike:
                specifications.append(("Long straddle" if put.strike == call.strike else "Long strangle",
                                       (put, call), ("BUY", "BUY"), (1, 1)))
        for (low_put, short_put), (short_call, high_call) in itertools.product(
                itertools.combinations(puts, 2), itertools.combinations(calls, 2)):
            if short_put.strike == short_call.strike:
                specifications.append(("Iron butterfly", (low_put, short_put, short_call, high_call),
                                       ("BUY", "SELL", "SELL", "BUY"), (1, 1, 1, 1)))
            elif short_put.strike < short_call.strike and short_put.strike <= 100 <= short_call.strike:
                specifications.append(("Iron condor", (low_put, short_put, short_call, high_call),
                                       ("BUY", "SELL", "SELL", "BUY"), (1, 1, 1, 1)))

        def key(name, legs):
            return name, tuple((leg.kind, leg.strike, leg.action, leg.quantity) for leg in legs)

        for pricing, fee, slippage in (("Natural", 0, 0), ("Natural", .65, .17),
                                       ("Midpoint", .65, .17)):
            settings = self._deep_settings(strategy="Automatic", pricing=pricing,
                                           fee_per_contract=fee, slippage_per_contract=slippage)
            expected = {}
            for name, quotes, sides, quantities in specifications:
                legs = tuple(q.to_leg(side, quantity) for q, side, quantity in zip(quotes, sides, quantities))
                premium = sum((1 if side == "BUY" else -1) * quantity * (
                    (q.bid + q.ask) / 2 if pricing == "Midpoint" else q.ask if side == "BUY" else q.bid)
                    for q, side, quantity in zip(quotes, sides, quantities))
                if (("credit" in name.lower() or name in {"Iron condor", "Iron butterfly"}) and premium >= 0
                        or ("debit" in name.lower() or name == "Defined-risk butterfly") and premium <= 0):
                    continue
                try:
                    analysis = pop_lab_scan.analyze(legs, spot=100, atm_iv=.224,
                        valuation_time=VALUATION, settlement_time=SETTLE, pricing=pricing.lower(),
                        fee_dollars=sum(quantities) * 2 * fee, slippage_dollars=sum(quantities) * slippage)
                except ValueError:
                    continue
                expected[key(name, legs)] = analysis
            pages = self._pages(puts + calls, settings, quantum=7)
            candidates = [c for page in pages for c in page.candidates]
            actual = {key(c.strategy, c.legs): c.analysis for c in candidates}
            self.assertEqual(actual, expected)
            self.assertEqual(len(actual), len(candidates))
            self.assertEqual(len({c.strategy for c in candidates}), 9)
            self.assertTrue(any(c.strategy == "Iron butterfly" and c.legs[1].strike != 100
                                for c in candidates))
            self.assertTrue(any(c.strategy == "Defined-risk butterfly" and c.legs[0].kind == "PUT"
                                for c in candidates))
            changed_quantum = self._pages(list(reversed(puts + calls)), settings, quantum=19)
            self.assertEqual({key(c.strategy, c.legs): c.analysis for page in changed_quantum
                              for c in page.candidates}, expected)

    def test_v1_cursor_continues_original_order_without_replaying_or_skipping(self):
        rows, settings = self._deep_rows(12), self._deep_settings()
        initial = scan_page("XSP", 100, rows, VALUATION, settings, max_attempts=1)
        self.assertEqual(initial.next_cursor["version"], 2)
        cursor = {**initial.next_cursor, "version": 1, "positions": [0], "next": 0}
        all_candidates = []
        while True:
            page = scan_page("XSP", 100, rows, VALUATION, settings, cursor=cursor, max_attempts=5)
            all_candidates.extend(page.candidates)
            if page.complete:
                break
            self.assertEqual(page.next_cursor["version"], 1)
            cursor = page.next_cursor
        expected = [(left.strike, right.strike) for left, right in
                    itertools.combinations([row for row in rows if row.kind == "CALL"], 2)]
        self.assertEqual([tuple(leg.strike for leg in c.legs) for c in all_candidates], expected)

    def test_early_work_diversifies_near_spot_and_width_without_extra_models(self):
        rows = [quote("CALL", strike, (250 - strike) * .02, (250 - strike) * .02 + .01)
                for strike in range(1, 202)] + [quote("PUT", 100, 1, 1.01)]
        settings = self._deep_settings()
        with patch.object(pop_lab_scan, "analyze", wraps=pop_lab_scan.analyze) as model:
            first = scan_page("XSP", 100, rows, VALUATION, settings, max_attempts=32)
        self.assertEqual((first.attempted, first.evaluated, model.call_count), (32, 32, 32))
        self.assertEqual([leg.strike for leg in first.candidates[0].legs], [100, 101])
        near = [c for c in first.candidates if all(95 <= leg.strike <= 105 for leg in c.legs)]
        self.assertGreaterEqual(len(near), 8)
        self.assertGreaterEqual(len({c.legs[1].strike - c.legs[0].strike for c in first.candidates}), 6)
        old = {**first.next_cursor, "version": 1, "positions": [0], "next": 0}
        lexical = scan_page("XSP", 100, rows, VALUATION, settings, cursor=old, max_attempts=32)
        self.assertEqual((lexical.attempted, lexical.evaluated), (32, 32))
        self.assertFalse(any(all(95 <= leg.strike <= 105 for leg in c.legs) for c in lexical.candidates))
        self.assertFalse(first.complete)


class ModernFilterScanTests(unittest.TestCase):
    @staticmethod
    def settings(**changes):
        return {**BASE_SETTINGS, "filter_policy_version": 2,
                "min_pop_enabled": False, "min_rr_enabled": False,
                "max_risk_enabled": False, "min_volume_enabled": False,
                "earnings_avoid_days_enabled": False, "strategy_enabled": False,
                **changes}

    @staticmethod
    def candidate():
        return next(c for c in PopLabScanTests()._xsp().candidates
                    if c.strategy == "Iron condor"
                    and [leg.strike for leg in c.legs] == [660, 665, 733, 738])

    def test_independent_threshold_switches_requalify_and_rescore(self):
        candidate = self.candidate()
        for key, threshold, reason in (("min_pop", 99, "POP below"),
                ("min_rr", 2, "Reward/risk"), ("max_risk", 449, "Maximum loss"),
                ("min_volume", 301, "Option volume")):
            with self.subTest(key=key):
                on = self.settings(**{key: threshold, key + "_enabled": True})
                off = {**on, key + "_enabled": False}
                self.assertTrue(any(reason in item for item in qualification(candidate, on)))
                self.assertEqual(qualification(candidate, off), ())
                self.assertEqual(rescore(candidate, off).reasons, ())
                self.assertTrue(math.isfinite(rescore(candidate, off).score))

    def test_rr_switch_overrides_modes_but_legacy_relax_remains_unchanged(self):
        candidate = self.candidate()
        for mode in ("Strict Mode", "High Probability Mode", "Custom Mode"):
            settings = self.settings(mode=mode, relax_rr=True, min_rr_enabled=True)
            self.assertTrue(any("Reward/risk" in item for item in qualification(candidate, settings)))
            self.assertEqual(qualification(candidate, {**settings, "min_rr_enabled": False}), ())
        legacy = {**BASE_SETTINGS, "mode": "High Probability Mode", "relax_rr": True,
                  "min_pop_enabled": False, "max_risk_enabled": False, "min_rr_enabled": True}
        self.assertFalse(any("Reward/risk" in item for item in qualification(candidate, legacy)))
        legacy.update(mode="Strict Mode", min_rr_enabled=False)
        self.assertTrue(any("Reward/risk" in item for item in qualification(candidate, legacy)))

    def test_missing_volume_is_unknown_and_enabled_zero_is_a_real_threshold(self):
        candidate = self.candidate()
        missing = replace(candidate, quotes=tuple(replace(q, volume=None, open_interest=None)
                                                 for q in candidate.quotes))
        enabled = self.settings(min_volume_enabled=True, min_volume=0)
        self.assertTrue(any("Option volume" in item for item in qualification(missing, enabled)))
        self.assertEqual(qualification(missing, {**enabled, "min_volume_enabled": False}), ())
        zero = replace(missing, quotes=tuple(replace(q, volume=0) for q in missing.quotes))
        self.assertEqual(qualification(zero, enabled), ())
        self.assertTrue(all(q.volume is None for q in missing.quotes))

    def test_removed_limits_cannot_prune_models_or_reject_unknown_optional_data(self):
        rows = [replace(quote(kind, 706, 1, 3), volume=None, open_interest=None, delta=None)
                for kind in ("CALL", "PUT")]
        settings = self.settings(strategy="Long straddle", strategy_enabled=True,
            min_oi=100000, min_volume=100000, max_spread=.001, max_abs_delta=0,
            min_em_protection=500, min_dte=10000, max_dte=10000)
        for engine in (scan_symbol, scan_page):
            with self.subTest(engine=engine.__name__):
                result = engine("XSP", 706, rows, VALUATION, settings)
                self.assertEqual(result.evaluated, 1)
                self.assertEqual(len(result.candidates), 1)
                candidate = result.candidates[0]
                self.assertEqual(candidate.reasons, ())
                self.assertIsNone(candidate.net_greeks["delta"])
                self.assertTrue(all(q.open_interest is None for q in candidate.quotes))

    def test_risk_and_pop_off_do_not_accept_invalid_models_or_quotes(self):
        candidate = self.candidate()
        for risk in (None, float("inf"), float("nan"), 0, -1):
            bad = replace(candidate, analysis=replace(candidate.analysis, max_loss=risk))
            self.assertTrue(any("Maximum loss" in item for item in qualification(bad, self.settings())))
        for pop in (None, -0.1, 1.1):
            bad = replace(candidate, analysis=replace(candidate.analysis, pop=pop))
            self.assertTrue(any("POP unavailable" in item for item in qualification(bad, self.settings())))
        bad = replace(candidate, quotes=(replace(candidate.quotes[0], bid=2, ask=1), *candidate.quotes[1:]))
        self.assertTrue(any("Invalid or unverified" in item for item in qualification(bad, self.settings())))
        invalid_limit = self.settings(max_risk_enabled=True, max_risk=None)
        self.assertTrue(any("Maximum risk setting" in item for item in qualification(candidate, invalid_limit)))

    def test_earnings_off_unknown_and_on_same_day_are_distinct(self):
        candidate = replace(self.candidate(), is_index=False, earnings_date=None)
        self.assertEqual(qualification(candidate, self.settings(earnings_avoid_days=7)), ())
        enabled = self.settings(earnings_avoid_days_enabled=True, earnings_avoid_days=0)
        self.assertIn("Earnings date unverified", qualification(candidate, enabled))
        same_day = replace(candidate, earnings_date=candidate.expiry)
        self.assertTrue(any("Earnings within 0" in item for item in qualification(same_day, enabled)))
        next_day = replace(candidate, earnings_date=candidate.expiry + timedelta(days=1))
        self.assertEqual(qualification(next_day, enabled), ())

    def test_strategy_switch_controls_enumeration_and_existing_candidate_filters(self):
        candidate = self.candidate()
        on = self.settings(strategy="Long straddle", strategy_enabled=True)
        self.assertIn("Strategy outside selected scope", qualification(candidate, on))
        self.assertEqual(rescore(candidate, {**on, "strategy_enabled": False}).reasons, ())
        rows = [quote(kind, 706, 1, 1.01) for kind in ("CALL", "PUT")]
        unsupported = self.settings(strategy="Defined-risk calendar", strategy_enabled=True)
        for engine in (scan_symbol, scan_page):
            self.assertFalse(engine("XSP", 706, rows, VALUATION, unsupported).candidates)
            restored = engine("XSP", 706, rows, VALUATION, {**unsupported, "strategy_enabled": False})
            self.assertEqual({c.strategy for c in restored.candidates}, {"Long straddle"})

    def test_all_nonelapsed_dates_include_zero_dte_and_beyond_730_days(self):
        rows = []
        expected = {VALUATION.date(), VALUATION.date() + timedelta(days=731)}
        for days in (-1, 0, 731):
            expiry = VALUATION.date() + timedelta(days=days)
            settle = VALUATION + timedelta(days=days, hours=2)
            for kind in ("CALL", "PUT"):
                q = quote(kind, 706, 1, 1.01)
                rows.append(replace(q, expiration=expiry, settlement_time=settle,
                                    osi_key=f"XSP{expiry:%y%m%d}{kind[0]}00706000"))
        settings = self.settings(strategy="Long straddle", strategy_enabled=True, min_dte=1, max_dte=45)
        for engine in (scan_symbol, scan_page):
            result = engine("XSP", 706, rows, VALUATION, settings)
            self.assertEqual({c.expiry for c in result.candidates}, expected)
            self.assertTrue(all(c.analysis.max_loss > 0 for c in result.candidates))
            legacy = {k: v for k, v in settings.items() if k != "filter_policy_version"}
            self.assertFalse(engine("XSP", 706, rows, VALUATION, legacy).candidates)

    def test_same_switches_resume_exactly_and_changed_switch_fences_cursor(self):
        rows = [quote("CALL", strike, price, price + .01)
                for strike, price in ((706, 2), (707, 1.5), (708, 1))]
        rows.append(quote("PUT", 706, 1, 1.01))
        settings = self.settings(strategy="Bull call debit spread", strategy_enabled=True)
        first = scan_page("XSP", 706, rows, VALUATION, settings, max_attempts=1)
        self.assertFalse(first.complete)
        tail = scan_page("XSP", 706, rows, VALUATION, settings,
                         cursor=first.next_cursor, max_attempts=100)
        fresh = scan_page("XSP", 706, rows, VALUATION, settings, max_attempts=100)
        self.assertTrue(tail.complete)
        self.assertEqual(first.candidates + tail.candidates, fresh.candidates)
        with self.assertRaisesRegex(ValueError, "cursor does not match"):
            scan_page("XSP", 706, rows, VALUATION, {**settings, "min_pop_enabled": True},
                      cursor=first.next_cursor)

    def test_partial_modern_settings_use_new_shared_pop_and_volume_defaults(self):
        candidate = self.candidate()
        between = replace(candidate, analysis=replace(candidate.analysis, pop=.82))
        pop_settings = self.settings(min_pop_enabled=True)
        pop_settings.pop("min_pop")
        self.assertEqual(qualification(between, pop_settings), ())
        legacy = {key: value for key, value in pop_settings.items() if key != "filter_policy_version"}
        self.assertTrue(any("POP below 85" in item for item in qualification(between, legacy)))
        one = replace(candidate, quotes=tuple(replace(q, volume=1) for q in candidate.quotes))
        volume_settings = self.settings(min_volume_enabled=True)
        volume_settings.pop("min_volume")
        self.assertEqual(qualification(one, volume_settings), ())
        legacy = {key: value for key, value in volume_settings.items() if key != "filter_policy_version"}
        self.assertTrue(any("Option volume below 20" in item for item in qualification(one, legacy)))


class RankedSearchTests(unittest.TestCase):
    def settings(self, **overrides):
        return {**BASE_SETTINGS, "filter_policy_version": 2, "min_pop": 80,
                "max_risk": 800, "min_pop_enabled": True, "min_rr_enabled": False,
                "max_risk_enabled": True, "min_volume_enabled": False,
                "earnings_avoid_days_enabled": False, "strategy_enabled": True,
                "assignment_free": False, "cash_only": False, "strategy": "Automatic",
                "fee_per_contract": .65, "search_mode": "Ranked", "ranked_version": 1,
                **overrides}

    def dense_rows(self, strikes=range(60, 142, 2)):
        """Synthetic uncrossed option marks, not observed prices or fills."""
        rows = []
        years = (SETTLE - VALUATION).total_seconds() / (365 * 86400)
        scale = .224 * math.sqrt(years)
        normal = lambda value: .5 * math.erfc(-value / math.sqrt(2))
        for strike in strikes:
            d1 = (math.log(100 / strike) + .5 * .224**2 * years) / scale
            call = 100 * normal(d1) - strike * normal(d1-scale)
            for kind, value, delta in (("CALL", call, normal(d1)),
                                       ("PUT", call-100+strike, normal(d1)-1)):
                rows.append(replace(quote(kind, strike, max(.001, value-.01), max(.002, value+.01)),
                                    delta=delta))
        return rows

    @staticmethod
    def identity(candidate):
        return candidate.strategy, candidate.expiry, tuple(
            (leg.action, leg.kind, leg.strike, leg.quantity, leg.osi_key) for leg in candidate.legs)

    def test_ranked_caps_models_resumes_exactly_and_labels_limited_coverage(self):
        rows = self.dense_rows()
        settings = self.settings()
        with patch.object(pop_lab_scan, "analyze", wraps=pop_lab_scan.analyze) as model:
            whole = scan_page("XSP", 100, rows, VALUATION, settings, max_attempts=2000)
        self.assertTrue(whole.complete)
        self.assertEqual(model.call_count, 64)
        self.assertEqual(whole.evaluated, 64)
        self.assertTrue(any("RANKED LIMITED COVERAGE" in note for note in whole.diagnostics))
        self.assertTrue(any("Other combinations are not searched" in note for note in whole.diagnostics))
        self.assertFalse(any("Full-strike work complete" in note for note in whole.diagnostics))
        merged, cursor, attempts = [], None, 0
        with patch.object(pop_lab_scan, "analyze", wraps=pop_lab_scan.analyze) as model:
            for _ in range(20):
                page = scan_page("XSP", 100, rows, VALUATION, settings, cursor=cursor, max_attempts=7)
                merged.extend(page.candidates); attempts += page.attempted
                cursor = page.next_cursor
                if page.complete:
                    break
                self.assertEqual(cursor["version"], 3)
        self.assertTrue(page.complete)
        self.assertEqual(attempts, 64)
        self.assertEqual(model.call_count, 64)
        self.assertEqual(tuple(merged), whole.candidates)
        self.assertEqual(scan_page("XSP", 100, list(reversed(rows)), VALUATION,
                                   settings, max_attempts=2000).candidates, whole.candidates)

    def test_ranked_candidates_retain_exact_exhaustive_models_and_qualification(self):
        rows = self.dense_rows(range(80, 122, 5))
        settings = self.settings()
        deep = scan_page("XSP", 100, rows, VALUATION,
                         {**settings, "search_mode": "Deep"}, max_attempts=100000)
        self.assertTrue(deep.complete)
        expected = {self.identity(candidate): candidate for candidate in deep.candidates}
        ranked = scan_page("XSP", 100, rows, VALUATION, settings, max_attempts=2000)
        self.assertTrue(any(not candidate.reasons for candidate in ranked.candidates))
        for candidate in ranked.candidates:
            reference = expected[self.identity(candidate)]
            self.assertEqual(candidate.analysis, reference.analysis)
            self.assertEqual(candidate.legs, reference.legs)
            self.assertEqual(candidate.quotes, reference.quotes)
            self.assertEqual(candidate.reasons, reference.reasons)
            self.assertIn("strike/combinations scope bounded", candidate.reliability_notes)

    def test_ranked_diversity_missing_greeks_and_disabled_liquidity(self):
        rows = [replace(q, delta=None, volume=None, open_interest=None) for q in self.dense_rows()]
        page = scan_page("XSP", 100, rows, VALUATION, self.settings(), max_attempts=2000)
        self.assertEqual(page.evaluated, 64)
        self.assertEqual({candidate.strategy for candidate in page.candidates},
            {"Bear call credit spread", "Bull put credit spread", "Bull call debit spread",
             "Bear put debit spread", "Iron condor", "Iron butterfly", "Defined-risk butterfly",
             "Long straddle", "Long strangle"})
        verticals = [c for c in page.candidates if "spread" in c.strategy]
        self.assertGreater(len({abs(c.legs[0].strike-c.legs[1].strike) for c in verticals}), 2)
        self.assertTrue(any(max(leg.strike for leg in c.legs) < 100 for c in verticals))
        self.assertTrue(any(min(leg.strike for leg in c.legs) > 100 for c in verticals))
        self.assertTrue(all(candidate.net_greeks["delta"] is None for candidate in page.candidates))
        with patch.object(pop_lab_scan, "analyze", wraps=pop_lab_scan.analyze) as model:
            unavailable = scan_page("XSP", 100, rows, VALUATION,
                                    self.settings(min_volume_enabled=True, min_volume=0), max_attempts=2000)
        self.assertEqual(model.call_count, 0)
        self.assertFalse(unavailable.candidates)

    def test_ranked_single_strategy_roots_and_version_fences(self):
        rows = self.dense_rows()
        combined = [replace(q, symbol="SPX", root_symbol=root,
                    settlement_time=SETTLE if root == "SPXW" else SETTLE.replace(hour=9, minute=30),
                    osi_key=root+str(q.osi_key)) for root in ("SPX", "SPXW") for q in rows]
        settings = self.settings(strategy="Iron condor")
        with patch.object(pop_lab_scan, "analyze", wraps=pop_lab_scan.analyze) as model:
            page = scan_page("SPX", 100, combined, VALUATION, settings, max_attempts=2000)
        self.assertEqual(model.call_count, 64)
        self.assertEqual({c.strategy for c in page.candidates}, {"Iron condor"})
        self.assertEqual({c.quotes[0].root_symbol for c in page.candidates}, {"SPX", "SPXW"})
        first = scan_page("XSP", 100, rows, VALUATION, settings, max_attempts=1)
        self.assertEqual(first.next_cursor["version"], 3)
        for changed in ({**settings, "search_mode": "Deep"}, {**settings, "min_pop": 90}):
            with self.assertRaisesRegex(ValueError, "cursor does not match"):
                scan_page("XSP", 100, rows, VALUATION, changed, cursor=first.next_cursor)
        for version in (2, True):
            with self.assertRaisesRegex(ValueError, "ranked search version"):
                scan_page("XSP", 100, rows, VALUATION, {**settings, "ranked_version": version})

    def test_ranked_preserves_actual_fixed_high_pop_condor_and_research_markers(self):
        rows = [quote("PUT", 660, .08, .10), quote("PUT", 665, .35, .40),
                quote("PUT", 706, 2.4, 2.5), quote("CALL", 706, 2.4, 2.5),
                quote("CALL", 733, .45, .49), quote("CALL", 738, .17, .20)]
        rows = [replace(q, research_only=True, quote_type="CLOSING") for q in rows]
        result = scan_page("XSP", 706.62, rows, VALUATION,
                           self.settings(strategy="Iron condor", fee_per_contract=0), max_attempts=2000)
        candidate = next(c for c in result.candidates if [leg.strike for leg in c.legs] == [660, 665, 733, 738])
        self.assertEqual(candidate.reasons, ())
        self.assertGreaterEqual(candidate.analysis.pop, .85)
        self.assertLess(candidate.analysis.pop, .90)
        self.assertAlmostEqual(candidate.analysis.max_loss, 450)
        self.assertTrue(candidate.research_only)
        self.assertTrue(rescore(candidate, self.settings()).research_only)

    def test_ranked_reaches_all_503_synthetic_tickers_and_each_returned_date(self):
        dates = (EXPIRY, EXPIRY+timedelta(days=7))
        base = [quote("PUT", 660, .08, .10), quote("PUT", 665, .35, .40),
                quote("PUT", 706, 2.4, 2.5), quote("CALL", 706, 2.4, 2.5),
                quote("CALL", 733, .45, .49), quote("CALL", 738, .17, .20)]
        reached = set()
        for index in range(503):
            symbol = f"S{index:03}"
            rows = [replace(q, symbol=symbol, root_symbol=symbol, expiration=expiry,
                    settlement_time=SETTLE+timedelta(days=(expiry-EXPIRY).days),
                    osi_key=f"{symbol}{expiry:%y%m%d}{q.kind}{q.strike}") for expiry in dates for q in base]
            page = scan_page(symbol, 706.62, rows, VALUATION, self.settings(), max_attempts=2000)
            self.assertTrue(page.complete)
            self.assertEqual(page.contracts_analyzed, 12)
            self.assertEqual({c.expiry for c in page.candidates}, set(dates))
            self.assertLessEqual(page.evaluated, 128)
            self.assertTrue(all(c.symbol == symbol for c in page.candidates))
            reached.add(page.symbol)
        self.assertEqual(len(reached), 503)


class PopLabCondorBoundsTests(unittest.TestCase):
    def settings(self, **changes):
        return {"filter_policy_version": 2, "strategy": "Iron condor", "strategy_enabled": True,
                "min_pop_enabled": True, "min_pop": 1, "min_rr_enabled": True, "min_rr": 2,
                "max_risk_enabled": False, "assignment_free": False, "cash_only": False,
                "fee_per_contract": .65, "pricing": "Natural", "search_mode": "Deep", **changes}

    def rows(self, count=21, shape="curved"):
        rows = []
        for strike in range(100 - count // 2, 101 + count // 2):
            for kind in ("PUT", "CALL"):
                intrinsic = max(100 - strike if kind == "CALL" else strike - 100, 0)
                distance = abs(strike - 100)
                bid = (1. if shape == "flat" else intrinsic + 5 * math.exp(-distance / 10)
                       if shape == "curved" else max(.1, intrinsic + 5 - .1 * distance))
                rows.append(quote(kind, float(strike), float(bid), float(bid + .03)))
        return tuple(rows)

    def pages(self, rows, settings, *, enabled, version=2, quantum=97):
        from contextlib import nullcontext
        pop_lab_scan._cached_page.cache_clear()
        context = nullcontext() if enabled else patch.object(pop_lab_scan, "_CondorBounds",
            return_value=SimpleNamespace(enabled=False))
        with context:
            cursor, pages = None, []
            if version == 1:
                first = scan_page("XSP", 100., rows, VALUATION, settings, max_attempts=1)
                cursor = {**first.next_cursor, "version": 1,
                          "positions": [0] * len(first.next_cursor["positions"]), "next": 0}
            while True:
                page = scan_page("XSP", 100., rows, VALUATION, settings,
                                 cursor=cursor, max_attempts=quantum)
                pages.append(page)
                if page.complete:
                    return pages
                cursor = page.next_cursor

    def test_complete_mixed_pages_keep_candidates_bytes_reasons_and_both_cursor_orders(self):
        from src.pop_lab_jobs import _pack
        for count, shape in ((11, "curved"), (21, "linear"), (21, "flat")):
            for strategy in ("Iron condor", "Automatic"):
                for version in (1, 2):
                    with self.subTest(count=count, shape=shape, strategy=strategy, version=version):
                        rows, settings = self.rows(count, shape), self.settings(strategy=strategy)
                        expected = self.pages(rows, settings, enabled=False, version=version)
                        actual = self.pages(rows, settings, enabled=True, version=version)
                        self.assertEqual(actual, expected)
                        self.assertEqual([_pack(c) for page in actual for c in page.candidates],
                                         [_pack(c) for page in expected for c in page.candidates])
                        if shape == "curved":
                            self.assertGreater(sum(len(page.candidates) for page in actual), 0)
        # A structural assertion proves range batching executes, without a
        # timing threshold that could pass after the optimization disappears.
        for shape in ("linear", "flat"):
            pop_lab_scan._cached_page.cache_clear()
            with patch.object(pop_lab_scan, "_deep_spec", wraps=pop_lab_scan._deep_spec) as spec:
                page = scan_page("XSP", 100., self.rows(21, shape), VALUATION,
                                 self.settings(), max_attempts=10000)
            self.assertTrue(page.complete)
            self.assertLess(spec.call_count, page.attempted // 3)

    def test_proven_node_failures_match_original_prefilter_across_scales(self):
        import random
        rng = random.Random(2031)
        observed = set()
        for case in range(48):
            count, magnitude = rng.randrange(3, 7), 10 ** rng.uniform(-9, 90)
            puts, calls = [], []
            settings = self.settings(min_rr=rng.choice([.1, .5, 2., 10.]),
                                     fee_per_contract=rng.choice([0., .65, magnitude * .0001]))
            for kind, rows in (("PUT", puts), ("CALL", calls)):
                for i in range(count):
                    strike = magnitude * ((.6 + i * .3 / count) if kind == "PUT" else (1.1 + i * .3 / count))
                    bid = magnitude * rng.uniform(.00001, .02)
                    rows.append(quote(kind, float(strike), float(bid), float(bid + magnitude * .0001)))
            unit = {"otm_puts": puts, "otm_calls": calls}
            bounds = pop_lab_scan._CondorBounds(unit, settings)
            self.assertTrue(bounds.enabled)
            nodes = [(node, bounds.starts[low], bounds.starts[high])
                     for (low, high), node in bounds.group_nodes.items()]
            nodes.extend((bounds._call_range(short, low, high),
                          pop_lab_scan._pair_rank(count, short, low),
                          pop_lab_scan._pair_rank(count, short, high - 1) + 1)
                         for short in range(count - 1) for low, high in bounds.quote_nodes if low > short)
            for put_rank in range(count * (count - 1) // 2):
                i, j = pop_lab_scan._pair_at(count, put_rank)
                put = (puts[i], puts[j],
                       pop_lab_scan._condor_subtract((puts[j].strike,) * 2, (puts[i].strike,) * 2))
                for node, start, end in nodes:
                    reason = bounds._reason(put, node)
                    if reason is None:
                        continue
                    observed.add(reason)
                    for call_rank in range(start, end):
                        low, high = pop_lab_scan._pair_at(count, call_rank)
                        self.assertEqual(reason, pop_lab_scan._deep_prefilter("Iron condor",
                            (puts[i], puts[j], calls[low], calls[high]), ("BUY", "SELL", "SELL", "BUY"),
                            (1, 1, 1, 1), settings, validated_legs=True))
        self.assertEqual(observed, {"Reward/risk below selected minimum",
            "Selected premium does not match the strategy debit/credit structure"})

    def test_near_boundary_and_earlier_invalid_risk_fall_back_to_original_math(self):
        for minimum in (.001, .1, .5, 1., 2., 10., 1e8):
            for direction in (-math.inf, math.inf):
                credit = minimum / (1 + minimum)
                for _ in range(4):
                    credit = math.nextafter(credit, direction)
                    rows = (quote("PUT", 100., 0., .001),
                            quote("PUT", 101., .001 + credit / 2, .011 + credit / 2),
                            quote("CALL", 102., .001 + credit / 2, .011 + credit / 2),
                            quote("CALL", 103., 0., .001))
                    bounds = pop_lab_scan._CondorBounds({"otm_puts": rows[:2], "otm_calls": rows[2:]},
                        self.settings(min_rr=minimum, fee_per_contract=0))
                    put = (rows[0], rows[1],
                           pop_lab_scan._condor_subtract((101., 101.), (100., 100.)))
                    self.assertIsNone(bounds._reason(put, bounds.group_nodes[(0, 1)]))
        rows = (quote("PUT", 100., 0., .001), quote("PUT", 101., .7, .71),
                quote("CALL", 102., .7, .71), quote("CALL", 103., 0., .001))
        settings = self.settings(fee_per_contract=0)
        bounds = pop_lab_scan._CondorBounds({"otm_puts": rows[:2], "otm_calls": rows[2:]}, settings)
        put = (rows[0], rows[1], (1., 1.))
        self.assertIsNone(bounds._reason(put, bounds.group_nodes[(0, 1)]))
        self.assertEqual(pop_lab_scan._deep_prefilter("Iron condor", rows,
            ("BUY", "SELL", "SELL", "BUY"), (1, 1, 1, 1), settings, validated_legs=True),
            "Maximum expiration loss is invalid or unbounded")

    def test_compensated_sum_cancellation_never_proves_the_wrong_premium_sign(self):
        import sys
        # Python 3.12 sum recovers the lost -1; rounded pair reassociation
        # instead gives 0. The interval must retain both possibilities.
        terms = (1e16, -1., -1e16, 0.)
        self.assertNotEqual(math.fsum(terms), (terms[0] + terms[1]) + (terms[2] + terms[3]))
        if sys.implementation.name == "cpython" and sys.version_info >= (3, 12):
            self.assertEqual(sum(terms), -1.)
        for last_ask in (0., .0001):
            rows = (quote("PUT", 100., .0001, 1e16), quote("PUT", 101., 1., 1.01),
                    quote("CALL", 102., 1e16, 1e16), quote("CALL", 103., 0., last_ask))
            bounds = pop_lab_scan._CondorBounds({"otm_puts": rows[:2], "otm_calls": rows[2:]},
                self.settings(fee_per_contract=0))
            self.assertTrue(bounds.enabled)
            self.assertIsNone(bounds._reason((rows[0], rows[1], (1., 1.)), bounds.group_nodes[(0, 1)]))

    def test_unsupported_policy_and_assignment_inputs_retain_full_original_scan(self):
        rows = self.rows(21, "linear")
        for changed in ({"max_risk_enabled": True}, {"filter_policy_version": 1},
                        {"pricing": "Midpoint"}, {"min_rr_enabled": False}, {"min_rr": None},
                        {"fee_per_contract": -1}, {"slippage_per_contract": math.nan}):
            settings = self.settings(**changed)
            units, *_ = pop_lab_scan._deep_units(rows, 100., VALUATION, settings)
            if units:
                self.assertFalse(pop_lab_scan._CondorBounds(units[0], settings).enabled)
            if not any(isinstance(value, float) and math.isnan(value) for value in changed.values()):
                self.assertEqual(self.pages(rows, settings, enabled=True),
                                 self.pages(rows, settings, enabled=False))
        american = tuple(replace(q, exercise_style="AMERICAN") for q in rows)
        settings = self.settings(assignment_free=True)
        units, *_ = pop_lab_scan._deep_units(american, 100., VALUATION, settings)
        self.assertFalse(pop_lab_scan._CondorBounds(units[0], settings).enabled)
        self.assertEqual(self.pages(american, settings, enabled=True),
                         self.pages(american, settings, enabled=False))
        units, *_ = pop_lab_scan._deep_units(rows, 100., VALUATION, self.settings())
        mutable = {**units[0], "otm_calls": [SimpleNamespace(**vars(q)) for q in units[0]["otm_calls"]]}
        self.assertFalse(pop_lab_scan._CondorBounds(mutable, self.settings()).enabled)

    def test_metadata_is_linear_in_contracts(self):
        calls = tuple(quote("CALL", float(100 + i), 1., 1.03) for i in range(1001))
        puts = (quote("PUT", 98., 1., 1.03), quote("PUT", 99., 1., 1.03))
        bounds = pop_lab_scan._CondorBounds({"otm_puts": puts, "otm_calls": calls}, self.settings())
        self.assertTrue(bounds.enabled)
        self.assertEqual(bounds.call_count, 500500)
        self.assertEqual(len(bounds.quote_nodes) + len(bounds.group_nodes), 4 * len(calls) - 4)
        self.assertNotIn("put_cache", vars(bounds))

    def test_independent_concurrent_cursors_share_only_read_only_bounds(self):
        from concurrent.futures import ThreadPoolExecutor
        rows, settings = self.rows(61, "linear"), self.settings()
        pop_lab_scan._cached_page.cache_clear()
        first = scan_page("XSP", 100., rows, VALUATION, settings, max_attempts=100)
        cursors = [{**first.next_cursor, "positions": [position]}
                   for position in (1043, 5107)]
        with patch.object(pop_lab_scan, "_CondorBounds", return_value=SimpleNamespace(enabled=False)):
            pop_lab_scan._cached_page.cache_clear()
            expected = [scan_page("XSP", 100., rows, VALUATION, settings,
                        cursor=cursor, max_attempts=2000) for cursor in cursors]
        pop_lab_scan._cached_page.cache_clear()
        scan_page("XSP", 100., rows, VALUATION, settings, max_attempts=100)
        with ThreadPoolExecutor(max_workers=2) as executor:
            for _ in range(4):
                futures = [executor.submit(scan_page, "XSP", 100., rows, VALUATION, settings,
                           cursor=cursor, max_attempts=2000) for cursor in reversed(cursors)]
                actual = [future.result() for future in futures]
                self.assertEqual(actual, list(reversed(expected)))


if __name__ == "__main__":
    unittest.main()
