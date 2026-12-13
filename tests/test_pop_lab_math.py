"""Independent P.O.P Lab expiration-payoff and probability regressions."""

from datetime import date, datetime
import math
import unittest
from zoneinfo import ZoneInfo

from src.pop_lab_math import (
    Leg, PayoffLeg, analyze, evaluate_payoff, failed_requirements,
    mark_shock_scenario, payoff_at, profit_target_touch,
    terminal_shock_scenarios, validate_candidate,
)


EASTERN = ZoneInfo("America/New_York")
VALUATION = datetime(2026, 12, 11, 16, 0, tzinfo=EASTERN)
SETTLEMENT = datetime(2026, 12, 18, 16, 0, tzinfo=EASTERN)


def xsp_position():
    """User-supplied historical legs and net premium; no invented leg markets."""
    return (
        PayoffLeg("BUY", "PUT", 660),
        PayoffLeg("SELL", "PUT", 665),
        PayoffLeg("SELL", "CALL", 733),
        PayoffLeg("BUY", "CALL", 738),
    )


class PopLabXspRegression(unittest.TestCase):
    def setUp(self):
        self.result = evaluate_payoff(
            xsp_position(), entry_debit=-0.50, spot=706.62, atm_iv=.224,
            valuation_time=VALUATION, settlement_time=SETTLEMENT,
        )

    def test_user_supplied_xsp_payoff_before_fees(self):
        result = self.result
        self.assertEqual(result.strategy, "Iron condor")
        self.assertEqual(result.max_profit, 50)
        self.assertEqual(result.max_loss, 450)
        self.assertEqual(result.breakevens, (664.5, 733.5))
        self.assertAlmostEqual(result.reward_risk, 1 / 9)
        self.assertEqual(payoff_at(xsp_position(), 706.62, -.5), 50)
        self.assertEqual(payoff_at(xsp_position(), 660, -.5), -450)
        self.assertEqual(payoff_at(xsp_position(), 738, -.5), -450)
        self.assertEqual(payoff_at(xsp_position(), 664.5, -.5), 0)
        self.assertEqual(payoff_at(xsp_position(), 733.5, -.5), 0)
        self.assertAlmostEqual(result.expected_move, 706.62 * .224 * math.sqrt(7 / 365))
        self.assertLess(706.62 - result.expected_move, 706.62)
        self.assertGreater(706.62 + result.expected_move, 706.62)

    def test_historical_timestamp_explains_model_difference(self):
        # Historical input lacks an original snapshot timestamp. Explicitly
        # document this representative Friday-close assumption, instead of
        # hardcoding the earlier ~87.6% estimate or using today's date.
        self.assertGreater(self.result.pop, .85)
        self.assertLess(self.result.pop, .90)
        self.assertAlmostEqual(self.result.pop, .8639203, places=5)
        self.assertGreater(self.result.max_profit_probability, 0)
        self.assertGreater(self.result.max_loss_probability, 0)
        for kind, short, touched in self.result.short_strike_touch:
            self.assertIn(kind, ("CALL", "PUT"))
            self.assertIn(short, (665, 733))
            self.assertGreaterEqual(touched, 0)
            self.assertLessEqual(touched, 1)

    def test_pop_threshold_rechecks_cached_math_without_new_chain(self):
        result = self.result
        self.assertEqual(failed_requirements(result, min_pop=85, min_reward_risk=0.1), ())
        self.assertTrue(any("Reward/risk" in reason for reason in failed_requirements(result)))
        self.assertTrue(any("POP" in reason for reason in failed_requirements(
            result, min_pop=90, min_reward_risk=.1
        )))
        self.assertTrue(any("Max loss" in reason for reason in failed_requirements(
            result, min_pop=85, min_reward_risk=.1, max_capital_at_risk=400
        )))

    def test_integrated_payoff_ev_and_iv_stresses(self):
        # The plateau earns $50, but every partial payoff and both loss
        # regions must enter EV; POP >85% does not imply positive EV.
        self.assertLess(self.result.expected_value, 50 * self.result.pop)
        stress = dict(self.result.stress_pop)
        self.assertGreater(stress["IV -15%"], self.result.pop)
        self.assertLess(stress["IV +50%"], self.result.pop)

    def test_optional_monte_carlo_is_deterministic_numerical_check(self):
        first = validate_candidate(self.result, xsp_position(), n_samples=16384, seed=67)
        second = validate_candidate(self.result, xsp_position(), n_samples=16384, seed=67)
        self.assertEqual(first, second)
        self.assertTrue(first.consistent_at_99_percent)
        self.assertLess(abs(first.pop_disagreement_pp), 1)
        self.assertLess(abs(first.ev_disagreement_dollars), 5)
        self.assertIn("not historical", first.label)
        with self.assertRaisesRegex(ValueError, "differ"):
            validate_candidate(self.result, tuple(reversed(xsp_position())))

    def test_gap_and_market_shocks_are_labeled_model_scenarios(self):
        scenarios = terminal_shock_scenarios(self.result, xsp_position())
        self.assertEqual(len(scenarios), 6)
        self.assertEqual(scenarios[0].model_pnl_dollars, -450)
        self.assertIn("AT expiration", scenarios[0].label)
        mark = mark_shock_scenario(
            self.result, xsp_position(), mark_time=datetime(2026, 12, 14, 9, 30, tzinfo=EASTERN),
            gap_pct=-.05, iv_factor=1.25,
        )
        self.assertAlmostEqual(mark.underlying, 706.62 * .95)
        self.assertTrue(math.isfinite(mark.model_pnl_dollars))
        self.assertIn("no exit quote", mark.label)
        with self.assertRaises(ValueError):
            mark_shock_scenario(self.result, xsp_position(), mark_time=SETTLEMENT, gap_pct=-.05)

    def test_path_profit_target_is_repeatable_and_explicitly_approximate(self):
        first = profit_target_touch(self.result, xsp_position(), n_samples=8192, steps=32, seed=9)
        second = profit_target_touch(self.result, xsp_position(), n_samples=8192, steps=32, seed=9)
        self.assertEqual(first, second)
        self.assertEqual(first.target_dollars, 25)
        self.assertGreaterEqual(first.probability, 0)
        self.assertLessEqual(first.probability, 1)
        self.assertIn("no exit bid/ask", first.label)
        self.assertIn("not historical", first.label)
        with self.assertRaisesRegex(ValueError, "steps"):
            profit_target_touch(self.result, xsp_position(), steps=1)


class PopLabQuoteAndPayoffTests(unittest.TestCase):
    def test_all_four_vertical_payoff_sides_and_breakevens(self):
        cases = (
            ((PayoffLeg("BUY", "CALL", 100), PayoffLeg("SELL", "CALL", 105)),
             2, "Bull call debit spread", 102, 300, 200),
            ((PayoffLeg("SELL", "CALL", 100), PayoffLeg("BUY", "CALL", 105)),
             -1, "Bear call credit spread", 101, 100, 400),
            ((PayoffLeg("BUY", "PUT", 105), PayoffLeg("SELL", "PUT", 100)),
             2, "Bear put debit spread", 103, 300, 200),
            ((PayoffLeg("SELL", "PUT", 105), PayoffLeg("BUY", "PUT", 100)),
             -1, "Bull put credit spread", 104, 100, 400),
        )
        for legs, debit, label, be, profit, risk in cases:
            with self.subTest(strategy=label):
                result = evaluate_payoff(legs, entry_debit=debit, spot=102, atm_iv=.2,
                                         valuation_time=VALUATION, settlement_time=SETTLEMENT)
                self.assertEqual(result.strategy, label)
                self.assertEqual(result.breakevens, (be,))
                self.assertEqual((result.max_profit, result.max_loss), (profit, risk))
                self.assertEqual(payoff_at(legs, be, debit), 0)

    def test_natural_uses_leg_ask_for_buy_and_bid_for_sell(self):
        legs = (
            Leg("BUY", "PUT", 95, 1.00, 1.10, date(2026, 12, 18),
                exercise_style="EUROPEAN", settlement="CASH", delta=-.25),
            Leg("SELL", "PUT", 100, 2.00, 2.20, date(2026, 12, 18),
                exercise_style="EUROPEAN", settlement="CASH", delta=-.4),
        )
        result = analyze(legs, spot=102, atm_iv=.2,
                         valuation_time=VALUATION, settlement_time=SETTLEMENT)
        self.assertEqual(result.strategy, "Bull put credit spread")
        self.assertAlmostEqual(result.entry_debit, -.9)
        self.assertAlmostEqual(result.natural_debit, -.9)
        self.assertAlmostEqual(result.midpoint_debit, -1.05)
        self.assertAlmostEqual(result.max_profit, 90)
        self.assertAlmostEqual(result.max_loss, 410)
        self.assertEqual(result.breakevens, (99.1,))
        self.assertAlmostEqual(dict(result.net_greeks)["delta"], .15)
        self.assertIsNone(dict(result.net_greeks)["gamma"])
        midpoint = analyze(legs, spot=102, atm_iv=.2, pricing="midpoint",
                           valuation_time=VALUATION, settlement_time=SETTLEMENT)
        self.assertAlmostEqual(midpoint.natural_debit, -.9)
        self.assertAlmostEqual(midpoint.entry_debit, -1.05)
        self.assertAlmostEqual(midpoint.max_profit, 105)

    def test_american_or_unknown_short_cannot_claim_assignment_free(self):
        for style, settlement in (("AMERICAN", "PHYSICAL"), (None, None)):
            with self.subTest(style=style):
                legs = (
                    Leg("BUY", "CALL", 100, 1, 1.2, date(2026, 12, 18)),
                    Leg("SELL", "CALL", 105, .4, .6, date(2026, 12, 18),
                        exercise_style=style, settlement=settlement),
                )
                with self.assertRaisesRegex(ValueError, "not verified"):
                    analyze(legs, spot=100, atm_iv=.2,
                            valuation_time=VALUATION, settlement_time=SETTLEMENT)

    def test_crossed_missing_and_zero_bid_quotes_rejected(self):
        for bid, ask in ((2, 1), (0, 0), (0, 1), (float("nan"), 1)):
            with self.subTest(bid=bid, ask=ask):
                legs = (
                    Leg("BUY", "CALL", 100, 3, 3.1, date(2026, 12, 18)),
                    Leg("SELL", "CALL", 105, bid, ask, date(2026, 12, 18),
                        exercise_style="EUROPEAN", settlement="CASH"),
                )
                with self.assertRaises(ValueError):
                    analyze(legs, spot=100, atm_iv=.2,
                            valuation_time=VALUATION, settlement_time=SETTLEMENT)

    def test_multi_expiration_is_rejected_even_if_each_leg_is_quoted(self):
        legs = (
            Leg("BUY", "CALL", 100, 3, 3.2, date(2027, 1, 15)),
            Leg("SELL", "CALL", 100, 1, 1.1, date(2026, 12, 18),
                exercise_style="EUROPEAN", settlement="CASH"),
        )
        with self.assertRaises(ValueError):
            analyze(legs, spot=100, atm_iv=.2,
                    valuation_time=VALUATION, settlement_time=SETTLEMENT)

    def test_short_strike_already_exceeded_counts_as_touched(self):
        call = evaluate_payoff((PayoffLeg("SELL", "CALL", 100),
                                PayoffLeg("BUY", "CALL", 105)), entry_debit=-1,
                               spot=102, atm_iv=.2, valuation_time=VALUATION,
                               settlement_time=SETTLEMENT)
        self.assertEqual(call.short_strike_touch, (("CALL", 100, 1.0),))

    def test_long_straddle_profit_regions_are_both_outside_breakevens(self):
        result = evaluate_payoff(
            (PayoffLeg("BUY", "PUT", 100), PayoffLeg("BUY", "CALL", 100)),
            entry_debit=10, spot=100, atm_iv=.2,
            valuation_time=VALUATION, settlement_time=SETTLEMENT,
        )
        self.assertEqual(result.strategy, "Long straddle")
        self.assertEqual(result.max_loss, 1000)
        self.assertIsNone(result.max_profit)
        self.assertEqual(result.breakevens, (90.0, 110.0))
        self.assertGreater(result.pop, 0)
        self.assertLess(result.pop, 1)
        self.assertIsNone(result.max_profit_probability)
        # Independent Black-Scholes ATM straddle expectation under zero carry.
        v = .2 * math.sqrt(7 / 365)
        normal = lambda z: .5 * math.erfc(-z / math.sqrt(2))
        expected_terminal_payout = 20000 * (2 * normal(v / 2) - 1)
        self.assertAlmostEqual(result.expected_value, expected_terminal_payout - 1000, places=7)

    def test_iron_butterfly_and_defined_risk_butterfly(self):
        for legs, premium, name in (
            ((PayoffLeg("BUY", "PUT", 90), PayoffLeg("SELL", "PUT", 100),
              PayoffLeg("SELL", "CALL", 100), PayoffLeg("BUY", "CALL", 110)),
             -5, "Iron butterfly"),
            ((PayoffLeg("BUY", "CALL", 90), PayoffLeg("SELL", "CALL", 100, 2),
              PayoffLeg("BUY", "CALL", 110)), 2, "Defined-risk butterfly"),
        ):
            with self.subTest(strategy=name):
                result = evaluate_payoff(legs, entry_debit=premium, spot=100, atm_iv=.2,
                                         valuation_time=VALUATION, settlement_time=SETTLEMENT)
                self.assertEqual(result.strategy, name)
                self.assertGreater(result.max_loss, 0)
                self.assertIsNotNone(result.max_profit)

    def test_fee_reduces_profit_and_shifts_credit_spread_breakeven(self):
        legs = (PayoffLeg("BUY", "PUT", 95), PayoffLeg("SELL", "PUT", 100))
        base = evaluate_payoff(legs, entry_debit=-1, spot=100, atm_iv=.2,
                               valuation_time=VALUATION, settlement_time=SETTLEMENT)
        fee = evaluate_payoff(legs, entry_debit=-1, spot=100, atm_iv=.2,
                              valuation_time=VALUATION, settlement_time=SETTLEMENT,
                              fee_dollars=5, slippage_dollars=2)
        self.assertAlmostEqual(base.max_profit - fee.max_profit, 7)
        self.assertAlmostEqual(fee.max_loss - base.max_loss, 7)
        self.assertAlmostEqual(base.expected_value - fee.expected_value, 7)
        self.assertAlmostEqual(fee.breakevens[0] - base.breakevens[0], .07)


if __name__ == "__main__":
    unittest.main()
