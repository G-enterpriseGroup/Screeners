"""Independent P.O.P Lab expiration-payoff and probability regressions."""

from datetime import date, datetime, timedelta
import math
import unittest
from typing import Sequence
from unittest.mock import patch
from zoneinfo import ZoneInfo

from src import pop_lab_math as model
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


# Frozen pre-optimization baseline: keep its redundant integrations for parity checks.
def _legacy_evaluate_payoff(
    legs: Sequence[PayoffLeg], *, entry_debit: float, spot: float,
    atm_iv: float, valuation_time: datetime, settlement_time: datetime,
    multiplier: int = 100, natural_debit: float | None = None,
    midpoint_debit: float | None = None,
    fee_dollars: float = 0.0, slippage_dollars: float = 0.0,
    risk_free_rate: float = 0.0, dividend_yield: float = 0.0,
) -> model.Analysis:
    """Value an explicitly supplied premium; useful for historical fixed cases.

    This function does not assert that the supplied net premium came from a
    current bid/ask market. Live scans must call ``analyze`` instead.
    """
    strategy = model._check_position(legs)
    for label, value in (("spot", spot), ("ATM IV", atm_iv), ("entry debit", entry_debit),
                         ("interest rate", risk_free_rate), ("dividend yield", dividend_yield)):
        model._finite(value, label)
    if spot <= 0 or atm_iv <= 0 or multiplier <= 0:
        raise ValueError("Spot, ATM IV, and multiplier must be positive")
    fee = model._finite(fee_dollars, "fees", minimum=0)
    slip = model._finite(slippage_dollars, "slippage", minimum=0)
    if valuation_time.tzinfo is None or settlement_time.tzinfo is None:
        raise ValueError("Valuation and settlement timestamps must have timezones")
    years = (settlement_time - valuation_time).total_seconds() / (365 * 86400)
    if years <= 0:
        raise ValueError("Settlement must follow valuation")
    carry = risk_free_rate - dividend_yield
    points = sorted({0.0, *(float(leg.strike) for leg in legs)})

    def payoff(price: float) -> float:
        total = -entry_debit * multiplier - fee - slip
        for leg in legs:
            intrinsic = max(price - leg.strike, 0) if leg.kind == "CALL" else max(leg.strike - price, 0)
            total += (1 if leg.action == "BUY" else -1) * leg.quantity * intrinsic * multiplier
        return total

    # The call slope beyond the last strike proves whether a finite max exists.
    tail_slope = sum((1 if leg.action == "BUY" else -1) * leg.quantity
                     for leg in legs if leg.kind == "CALL") * multiplier
    if tail_slope < 0:
        raise ValueError("Unbounded high-price loss")
    values = [payoff(point) for point in points]
    min_payoff = min(values)
    if tail_slope == 0:
        max_payoff = max(values)
    else:
        max_payoff = None
    if min_payoff >= 0:
        raise ValueError("Nonpositive maximum risk; verify the entry quote")
    breakevens: list[float] = []
    for left, right, v_left, v_right in zip(points, points[1:], values, values[1:]):
        if v_left * v_right < 0:
            breakevens.append(left + (right - left) * -v_left / (v_right - v_left))
        elif v_left == 0:
            breakevens.append(left)
        elif v_right == 0:
            breakevens.append(right)
    if tail_slope > 0:
        root = points[-1] - values[-1] / tail_slope
        if root > points[-1]:
            breakevens.append(root)
    breakevens = sorted(set(round(value, 10) for value in breakevens))

    def outcome(sigma: float, cash_adjustment: float = 0.0) -> tuple[float, float, float | None, float]:
        cdf, moment = model._distribution(spot, sigma, years, carry)
        boundaries = [*points, math.inf]
        pop = expected_value = max_profit_probability = max_loss_probability = 0.0
        for low, high in zip(boundaries, boundaries[1:]):
            left_payoff = payoff(low) + cash_adjustment
            slope = sum((1 if leg.action == "BUY" else -1) * leg.quantity
                        * (1 if leg.kind == "CALL" and low >= leg.strike else
                           -1 if leg.kind == "PUT" and low < leg.strike else 0)
                        for leg in legs) * multiplier
            mass = cdf(high) - cdf(low)
            expected_value += slope * (moment(high) - moment(low)) + (left_payoff - slope * low) * mass
            if slope == 0:
                if left_payoff > 0:
                    pop += mass
                if max_payoff is not None and math.isclose(left_payoff, max_payoff, abs_tol=1e-7):
                    max_profit_probability += mass
                if math.isclose(left_payoff, min_payoff, abs_tol=1e-7):
                    max_loss_probability += mass
            else:
                zero = low - left_payoff / slope
                if slope > 0:
                    pop += cdf(high) - cdf(max(low, min(high, zero)))
                else:
                    pop += cdf(max(low, min(high, zero))) - cdf(low)
        return (max(0.0, min(1.0, pop)), expected_value,
                None if max_payoff is None else max_profit_probability,
                max_loss_probability)

    pop, ev, p_max_profit, p_max_loss = outcome(atm_iv)
    stress = tuple((label, outcome(atm_iv * factor)[0]) for label, factor in (
        ("IV -15%", .85), ("IV +15%", 1.15), ("IV +25%", 1.25), ("IV +50%", 1.5)
    ))
    short_strikes = sorted({(leg.kind, leg.strike) for leg in legs if leg.action == "SELL"})
    touches = tuple((kind, strike, model._touch_probability(kind, strike, spot, atm_iv, years, carry))
                    for kind, strike in short_strikes)
    max_loss = -min_payoff
    ratio = None if max_payoff is None else max(0.0, max_payoff) / max_loss
    return model.Analysis(
        strategy=strategy,
        model=(f"ATM lognormal / risk-neutral; assumed annual r={risk_free_rate:.2%}, "
               f"q={dividend_yield:.2%}; no skew fit"),
        valuation_time=valuation_time, settlement_time=settlement_time,
        legs_fingerprint=tuple((leg.action, leg.kind, float(leg.strike), leg.quantity)
                               for leg in legs),
        years_to_settlement=years, spot=spot, contract_multiplier=multiplier,
        atm_iv=atm_iv,
        risk_free_rate=risk_free_rate, dividend_yield=dividend_yield,
        entry_debit=entry_debit, natural_debit=natural_debit,
        midpoint_debit=midpoint_debit,
        max_profit=max_payoff, max_loss=max_loss, breakevens=tuple(breakevens),
        pop=pop, pop_before_costs=outcome(atm_iv, fee + slip)[0],
        expected_value=ev, reward_risk=ratio,
        return_on_risk=None if max_payoff is None else max_payoff / max_loss,
        max_profit_probability=p_max_profit, max_loss_probability=p_max_loss,
        short_strike_touch=touches, expected_move=spot * atm_iv * math.sqrt(years),
        stress_pop=stress, fee_dollars=fee, slippage_dollars=slip,
        exercise_warnings=(), net_greeks=tuple((name, None) for name in
                                            ("delta", "gamma", "theta", "vega", "rho")),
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


class PopLabExactIntegrationParityTests(unittest.TestCase):
    def test_complete_analysis_matches_legacy_across_strategies_quotes_and_costs(self):
        positions = (
            (("BUY","CALL",100,5,5.2,1),("SELL","CALL",105,2,2.2,1)),
            (("SELL","CALL",100,5,5.2,1),("BUY","CALL",105,2,2.2,1)),
            (("BUY","PUT",105,5,5.2,1),("SELL","PUT",100,2,2.2,1)),
            (("SELL","PUT",105,5,5.2,1),("BUY","PUT",100,2,2.2,1)),
            (("BUY","PUT",100,2,2.2,1),("BUY","CALL",100,2,2.2,1)),
            (("BUY","PUT",95,.8,1,1),("BUY","CALL",105,.8,1,1)),
            (("BUY","CALL",90,5,5.2,1),("SELL","CALL",100,2,2.2,2),("BUY","CALL",110,.8,1,1)),
            (("BUY","PUT",90,.8,1,1),("SELL","PUT",100,2,2.2,2),("BUY","PUT",110,5,5.2,1)),
            (("BUY","PUT",90,.8,1,1),("SELL","PUT",95,2,2.2,1),
             ("SELL","CALL",105,2,2.2,1),("BUY","CALL",110,.8,1,1)),
            (("BUY","PUT",90,.8,1,1),("SELL","PUT",100,3,3.2,1),
             ("SELL","CALL",100,3,3.2,1),("BUY","CALL",110,.8,1,1)),
        )
        scenarios = (
            (80,.05,0,0,0,0,0), (100,.2,1,.65,.17,0,0),
            (120,.9,7,1.25,.5,.05,.02), (95,.3,45,0,.1,.02,.04),
            (105,1.5,365,.65,0,.04,0), (100,.1,3,2,.25,-.01,.02),
        )
        compared = 0
        for position in positions:
            for pricing in ("natural","midpoint"):
                for style, settlement in (("EUROPEAN","CASH"),("AMERICAN","PHYSICAL")):
                    for spot,iv,days,fee,slip,rate,dividend in scenarios:
                        expiry_time = VALUATION + timedelta(days=days,hours=1)
                        legs = tuple(Leg(action,kind,strike,bid,ask,expiry_time.date(),quantity=quantity,
                            exercise_style=style,settlement=settlement,quote_time=VALUATION,
                            delta=.2 if kind == "CALL" else -.2,gamma=.01,theta=-.03,vega=.1,rho=.02)
                            for action,kind,strike,bid,ask,quantity in position)
                        options = dict(spot=spot,atm_iv=iv,valuation_time=VALUATION,
                            settlement_time=expiry_time,pricing=pricing,
                            fee_dollars=sum(leg.quantity for leg in legs)*2*fee,
                            slippage_dollars=sum(leg.quantity for leg in legs)*slip,
                            risk_free_rate=rate,dividend_yield=dividend,
                            assignment_free_only=style == "EUROPEAN")
                        with self.subTest(position=position,pricing=pricing,style=style,scenario=options):
                            with patch.object(model,"evaluate_payoff",_legacy_evaluate_payoff):
                                expected = analyze(legs,**options)
                            actual = analyze(legs,**options)
                            self.assertEqual(actual,expected)
                            compared += 1
        self.assertEqual(compared,240)


class PopLabProbabilityScreenTests(unittest.TestCase):
    def test_exact_pop_screen_matches_full_analysis_all_families_and_boundaries(self):
        positions = (
            (("BUY","CALL",100,5,5.2,1),("SELL","CALL",105,2,2.2,1)),
            (("SELL","CALL",100,5,5.2,1),("BUY","CALL",105,2,2.2,1)),
            (("BUY","PUT",105,5,5.2,1),("SELL","PUT",100,2,2.2,1)),
            (("SELL","PUT",105,5,5.2,1),("BUY","PUT",100,2,2.2,1)),
            (("BUY","PUT",100,2,2.2,1),("BUY","CALL",100,2,2.2,1)),
            (("BUY","PUT",95,.8,1,1),("BUY","CALL",105,.8,1,1)),
            (("BUY","CALL",90,5,5.2,1),("SELL","CALL",100,2,2.2,2),("BUY","CALL",110,.8,1,1)),
            (("BUY","PUT",90,.8,1,1),("SELL","PUT",100,2,2.2,2),("BUY","PUT",110,5,5.2,1)),
            (("BUY","PUT",90,.8,1,1),("SELL","PUT",95,2,2.2,1),("SELL","CALL",105,2,2.2,1),("BUY","CALL",110,.8,1,1)),
            (("BUY","PUT",90,.8,1,1),("SELL","PUT",100,3,3.2,1),("SELL","CALL",100,3,3.2,1),("BUY","CALL",110,.8,1,1)),
        )
        screened = admitted = 0
        for position in positions:
            legs = tuple(Leg(action,kind,strike,bid,ask,SETTLEMENT.date(),quantity=quantity,
                             exercise_style="AMERICAN",settlement="PHYSICAL",quote_time=VALUATION)
                         for action,kind,strike,bid,ask,quantity in position)
            for pricing in ("natural","midpoint"):
                for iv,fee,rate in ((.05,0,0),(.3,2.6,.04),(1.2,7,-.01)):
                    options=dict(spot=100,atm_iv=iv,valuation_time=VALUATION,settlement_time=SETTLEMENT,
                                 pricing=pricing,fee_dollars=fee,slippage_dollars=.17,
                                 risk_free_rate=rate,dividend_yield=.02,assignment_free_only=False)
                    expected=analyze(legs,**options)
                    percent=expected.pop*100
                    for minimum in (0,80,100,max(0,percent-1e-8),min(100,percent+.5e-9),min(100,percent+2e-9),
                                    min(100,math.nextafter(percent+1e-9,-math.inf)),
                                    min(100,math.nextafter(percent+1e-9,math.inf))):
                        with self.subTest(position=position,pricing=pricing,iv=iv,minimum=minimum):
                            if percent+1e-9 < minimum:
                                with patch.object(model,"_touch_probability",wraps=model._touch_probability) as touch:
                                    with self.assertRaises(model.ProbabilityRejected) as rejection:
                                        analyze(legs,**options,minimum_pop_percent=minimum)
                                self.assertEqual(rejection.exception.pop,expected.pop)
                                touch.assert_not_called()
                                screened+=1
                            else:
                                self.assertEqual(analyze(legs,**options,minimum_pop_percent=minimum),expected)
                                admitted+=1
        self.assertGreater(screened,100)
        self.assertGreater(admitted,100)

    def test_pop_screen_keeps_invalid_quote_and_position_guards(self):
        legs=(Leg("BUY","CALL",100,2,2.1,SETTLEMENT.date()),Leg("BUY","PUT",100,2,2.1,SETTLEMENT.date()))
        options=dict(spot=100,atm_iv=.2,valuation_time=VALUATION,settlement_time=SETTLEMENT)
        for minimum in (-1,101,float("nan"),float("inf")):
            with self.subTest(minimum=minimum),self.assertRaises(ValueError):
                analyze(legs,**options,minimum_pop_percent=minimum)
        crossed=(model.replace(legs[0],bid=3),legs[1])
        with self.assertRaisesRegex(ValueError,"Crossed"):
            analyze(crossed,**options,minimum_pop_percent=100)


if __name__ == "__main__":
    unittest.main()
