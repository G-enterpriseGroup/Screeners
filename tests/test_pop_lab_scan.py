"""Focused bounded enumeration and cached-criteria checks for P.O.P Lab."""

from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
import math
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from src import pop_lab_scan
from src.pop_lab_data import OptionQuote
from src.pop_lab_scan import _reliability, _score, qualification, rescore, scan_symbol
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

    def test_american_short_is_excluded_even_if_user_relaxes_assignment_filter(self):
        rows = [quote("CALL", 700, 7, 7.1, symbol="SPY", root="SPY",
                      style="AMERICAN", settlement="PHYSICAL"),
                quote("CALL", 710, 3, 3.1, symbol="SPY", root="SPY",
                      style="AMERICAN", settlement="PHYSICAL"),
                quote("PUT", 700, 5, 5.1, symbol="SPY", root="SPY",
                      style="AMERICAN", settlement="PHYSICAL")]
        scan = scan_symbol("SPY", 705, rows, VALUATION,
                           {**BASE_SETTINGS, "assignment_free": False, "cash_only": False})
        self.assertTrue(scan.candidates)
        self.assertFalse(any(any(leg.action == "SELL" for leg in candidate.legs)
                             for candidate in scan.candidates))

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


if __name__ == "__main__":
    unittest.main()
