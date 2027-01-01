"""Whole-Analysis, byte-exact checks for P.O.P's bounded batch engine."""

from dataclasses import replace
from datetime import timedelta
import itertools
import json
import math
import unittest
from unittest.mock import patch

import numpy as np

from src import pop_lab_math as scalar
from src.pop_lab_batch_math import analyze_batch
from src.pop_lab_jobs import _encode
from src.pop_lab_math import Leg
from src.pop_lab_scan import _deep_spec, _deep_units
from tests import test_pop_lab_scan as scan_fixtures


SETTLE = scan_fixtures.SETTLE
VALUATION = scan_fixtures.VALUATION
quote = scan_fixtures.quote


def _json_bytes(analysis):
    return json.dumps(_encode(analysis), separators=(",", ":"), allow_nan=False).encode()


def _leg(action, kind, strike, bid, ask, quantity=1, **changes):
    return replace(quote(kind, strike, bid, ask).to_leg(action, quantity), **changes)


def _positions():
    """Quoted positions already covered by the scalar model's strategy gate."""
    return (
        (_leg("BUY", "CALL", 100, 5, 5.2), _leg("SELL", "CALL", 105, 2, 2.2)),
        (_leg("SELL", "CALL", 100, 5, 5.2), _leg("BUY", "CALL", 105, 2, 2.2)),
        (_leg("BUY", "PUT", 105, 5, 5.2), _leg("SELL", "PUT", 100, 2, 2.2)),
        (_leg("SELL", "PUT", 105, 5, 5.2), _leg("BUY", "PUT", 100, 2, 2.2)),
        (_leg("BUY", "PUT", 100, 2, 2.2), _leg("BUY", "CALL", 100, 2, 2.2)),
        (_leg("BUY", "PUT", 95, .8, 1), _leg("BUY", "CALL", 105, .8, 1)),
        (_leg("BUY", "CALL", 90, 5, 5.2), _leg("SELL", "CALL", 100, 2, 2.2, 2),
         _leg("BUY", "CALL", 110, .8, 1)),
        (_leg("BUY", "PUT", 90, .8, 1), _leg("SELL", "PUT", 100, 2, 2.2, 2),
         _leg("BUY", "PUT", 110, 5, 5.2)),
        (_leg("BUY", "PUT", 90, .8, 1), _leg("SELL", "PUT", 95, 2, 2.2),
         _leg("SELL", "CALL", 105, 2, 2.2), _leg("BUY", "CALL", 110, .8, 1)),
        (_leg("BUY", "PUT", 90, .8, 1), _leg("SELL", "PUT", 100, 3, 3.2),
         _leg("SELL", "CALL", 100, 3, 3.2), _leg("BUY", "CALL", 110, .8, 1)),
    )


BASE = dict(spot=100.0, atm_iv=.224, valuation_time=VALUATION,
            settlement_time=SETTLE, pricing="natural", fee_dollars=0.0,
            slippage_dollars=0.0, risk_free_rate=0.0, dividend_yield=0.0)


class PopLabBatchMathTests(unittest.TestCase):
    def assert_batch_parity(self, positions, **changes):
        positions = tuple(positions)
        options = {**BASE, **changes}
        expected = []
        for position in positions:
            try:
                expected.append(scalar.analyze(position, **options))
            except Exception as exc:
                expected.append(exc)
        batch = analyze_batch(positions, **options)
        self.assertEqual(len(batch.errors), len(positions))
        self.assertEqual(batch.fallback.shape, (len(positions),))
        self.assertEqual(batch.fallback.dtype, np.dtype(bool))
        for index, baseline in enumerate(expected):
            with self.subTest(index=index, options=options):
                if isinstance(baseline, Exception):
                    self.assertFalse(batch.valid[index])
                    for values in batch.columns.values():
                        if values.dtype.kind == "f":
                            self.assertTrue(np.isnan(values[index]).all())
                        else:
                            self.assertFalse(np.asarray(values[index]).any())
                    for values in batch.nullable.values():
                        self.assertFalse(np.asarray(values[index]).any())
                    self.assertIs(type(batch.errors[index]), type(baseline))
                    self.assertEqual(str(batch.errors[index]), str(baseline))
                    with self.assertRaises(type(baseline)) as caught:
                        batch.materialize(index)
                    self.assertEqual(str(caught.exception), str(baseline))
                else:
                    self.assertTrue(batch.valid[index])
                    self.assertIsNone(batch.errors[index])
                    actual = batch.materialize(index)
                    self.assertIs(type(actual), scalar.Analysis)
                    self.assertEqual(_json_bytes(actual), _json_bytes(baseline))
        return batch, expected

    def test_all_supported_families_full_fields_natural_and_midpoint(self):
        for pricing in ("natural", "midpoint"):
            for fees, slippage, rate, dividend in (
                (0.0, 0.0, 0.0, 0.0), (2.6, .17, .05, .02),
                (8.0, .25, -.01, .04),
            ):
                batch, expected = self.assert_batch_parity(
                    _positions(), pricing=pricing, fee_dollars=fees,
                    slippage_dollars=slippage, risk_free_rate=rate,
                    dividend_yield=dividend,
                )
                self.assertTrue(all(item is None for item in batch.errors))
                self.assertFalse(batch.fallback.any())
                self.assertEqual({item.strategy for item in expected}, {
                    "Bull call debit spread", "Bear call credit spread",
                    "Bear put debit spread", "Bull put credit spread",
                    "Long straddle", "Long strangle", "Defined-risk butterfly",
                    "Iron condor", "Iron butterfly",
                })

    def test_existing_scanner_fixture_all_structural_specs(self):
        fixture = scan_fixtures.PopLabScanTests()
        rows = [quote(kind, strike, (200 - strike if kind == "CALL" else strike) * .1,
                      (200 - strike if kind == "CALL" else strike) * .1 + .01)
                for kind in ("CALL", "PUT") for strike in range(80, 121, 5)]
        settings = fixture._deep_settings(strategy="Automatic")
        units, _, _, _ = _deep_units(rows, 100.0, VALUATION, settings)
        positions = []
        families = set()
        for unit in units:
            for ordinal in range(unit["count"]):
                spec = _deep_spec(unit, ordinal)
                if spec is not None:
                    quotes, sides, quantities = spec
                    positions.append(tuple(q.to_leg(side, quantity)
                                           for q, side, quantity in zip(quotes, sides, quantities)))
                    families.add(unit["family"])
        self.assertEqual(families, {"call_debit", "call_credit", "put_debit", "put_credit",
                                    "straddle", "strangle", "call_fly", "put_fly",
                                    "condor", "iron_fly"})
        self.assertGreater(len(positions), 200)
        self.assert_batch_parity(positions, fee_dollars=5.2, slippage_dollars=.11)

    def test_irregular_asymmetric_and_reordered_geometry(self):
        irregular = (
            (_leg("BUY", "PUT", 83.125, .125, .1875),
             _leg("SELL", "PUT", 94.75, 2.03125, 2.125),
             _leg("SELL", "CALL", 103.0625, 3.125, 3.1875),
             _leg("BUY", "CALL", 106.4375, .5, .5625)),
            (_leg("BUY", "CALL", 80.125, 9.5, 10),
             _leg("SELL", "CALL", 99.75, 5, 5.1, 2),
             _leg("BUY", "CALL", 109.0625, .5, .6)),
            (_leg("BUY", "PUT", 81.0625, .5, .6),
             _leg("SELL", "PUT", 100.75, 5, 5.1, 2),
             _leg("BUY", "PUT", 109.125, 9.5, 10)),
        )
        positions = []
        for position in (*_positions(), *irregular):
            positions.extend(itertools.permutations(position))
        self.assert_batch_parity(positions, spot=100.03125, atm_iv=.473,
                                 fee_dollars=.65, slippage_dollars=.19,
                                 risk_free_rate=.0375, dividend_yield=.0125)

    def test_distribution_stresses_short_expiry_and_long_expiry(self):
        for spot, iv, interval in (
            (80.0, .05, timedelta(seconds=1)),
            (100.0, .2, timedelta(hours=1)),
            (120.0, .9, timedelta(days=7)),
            (95.0, .3, timedelta(days=45)),
            (105.0, 1.5, timedelta(days=365)),
        ):
            settlement = VALUATION + interval
            positions = [tuple(replace(leg, expiration=settlement.date()) for leg in position)
                         for position in _positions()]
            self.assert_batch_parity(positions, spot=spot, atm_iv=iv,
                                     settlement_time=settlement, fee_dollars=1.3,
                                     slippage_dollars=.03125, risk_free_rate=-.01,
                                     dividend_yield=.025)

    def test_adjacent_premium_risk_and_ratio_boundaries(self):
        positions = []
        for center in (0.1, 5.1, (5.0 * 2 / 3 + .2) / 2):
            for bid in (math.nextafter(center, -math.inf), center,
                        math.nextafter(center, math.inf)):
                positions.append((_leg("BUY", "PUT", 90.0, .09, .1),
                                  _leg("SELL", "PUT", 95.0, bid, bid + .05),
                                  _leg("SELL", "CALL", 105.0, bid, bid + .05),
                                  _leg("BUY", "CALL", 110.0, .09, .1)))
                positions.append((_leg("SELL", "CALL", 100.0, bid, bid + .05),
                                  _leg("BUY", "CALL", 105.0, .09, .1)))
        for fees in (0.0, .1, math.nextafter(.1, math.inf)):
            self.assert_batch_parity(positions, fee_dollars=fees, slippage_dollars=.1)

    def test_cancellation_and_missing_greeks_use_exact_scalar_sum(self):
        positions = []
        base = _positions()[8]
        for values in ((1e16, -1.0, 1e16, 1.0),
                       (math.nextafter(1.0, math.inf), 1e-16, 1.0, -1e-16),
                       (0.0, -0.0, None, 1.0)):
            positions.append(tuple(replace(leg, delta=value, gamma=value,
                                           theta=value, vega=value, rho=value)
                                   for leg, value in zip(base, values)))
        self.assert_batch_parity(positions)

    def test_numeric_scales_and_common_scalar_types(self):
        for scale in (.01, 1.0, 1e6, 1e12):
            positions = [tuple(replace(leg, strike=leg.strike * scale,
                                       bid=leg.bid * scale, ask=leg.ask * scale)
                               for leg in position) for position in _positions()]
            self.assert_batch_parity(positions, spot=100.0 * scale,
                                     fee_dollars=.65 * scale,
                                     slippage_dollars=.17 * scale)
        self.assert_batch_parity(_positions(), spot=100, atm_iv=1,
                                 risk_free_rate=0, dividend_yield=0,
                                 fee_dollars=0, slippage_dollars=0)

    def test_mixed_errors_retain_original_type_message_and_rows(self):
        good = _positions()[0]
        positions = (
            good,
            (replace(good[0], bid=6.0), good[1]),
            (good[0], replace(good[1], bid=0.0)),
            (replace(good[0], multiplier=10), good[1]),
            (replace(good[0], expiration=good[0].expiration + timedelta(days=1)), good[1]),
            (replace(good[0], quote_time=VALUATION + timedelta(seconds=1)), good[1]),
            (replace(good[0], delta=math.inf), good[1]),
            (replace(good[0], strike=-1.0), good[1]),
            (replace(good[0], quantity=True), good[1]),
            (replace(good[0], action="HOLD"), good[1]),
            (good[0],),
            (),
            _positions()[8],
        )
        batch, expected = self.assert_batch_parity(positions)
        self.assertEqual(sum(isinstance(item, Exception) for item in expected), 11)
        self.assertIsNone(batch.errors[0])
        self.assertIsNone(batch.errors[-1])

    def test_common_invalid_arguments_are_row_errors(self):
        for changes in (
            {"pricing": "Natural"}, {"spot": 0.0}, {"atm_iv": 0.0},
            {"fee_dollars": -1.0}, {"slippage_dollars": math.nan},
            {"risk_free_rate": math.inf},
            {"valuation_time": VALUATION.replace(tzinfo=None)},
            {"settlement_time": VALUATION},
        ):
            batch, expected = self.assert_batch_parity(_positions()[:3], **changes)
            self.assertTrue(all(isinstance(item, Exception) for item in expected))
            self.assertTrue(all(item is not None for item in batch.errors))

    def test_arithmetic_failures_do_not_poison_other_rows(self):
        batch, expected = self.assert_batch_parity(_positions(), atm_iv=.0001,
                                                  risk_free_rate=.1)
        self.assertTrue(any(isinstance(item, OverflowError) for item in expected))
        self.assertTrue(any(not isinstance(item, Exception) for item in expected))
        self.assertTrue(any(item is None for item in batch.errors))

    def test_american_and_unknown_styles_retain_warnings_and_policy(self):
        positions = [tuple(replace(leg, exercise_style=style, settlement="PHYSICAL")
                           for leg in position)
                     for style in ("AMERICAN", None) for position in _positions()]
        self.assert_batch_parity(positions, assignment_free_only=False)
        self.assert_batch_parity(positions, assignment_free_only=True)

    def test_unproven_leg_subclass_uses_scalar_fallback(self):
        class CustomLeg(Leg):
            pass

        original = _positions()[0]
        position = tuple(CustomLeg(**leg.__dict__) for leg in original)
        batch, _ = self.assert_batch_parity((position, original))
        self.assertTrue(batch.fallback[0])
        self.assertFalse(batch.fallback[1])

    def test_precomputed_numeric_columns_and_no_materialization_analysis(self):
        positions = _positions()
        batch, expected = self.assert_batch_parity(positions)
        fields = ("entry_debit", "natural_debit", "midpoint_debit", "max_profit",
                  "max_loss", "pop", "pop_before_costs", "expected_value",
                  "reward_risk", "return_on_risk", "max_profit_probability",
                  "max_loss_probability", "expected_move")
        for name in fields:
            self.assertIn(name, batch.columns)
            self.assertEqual(batch.columns[name].shape, (len(positions),))
            self.assertEqual(batch.columns[name].dtype, np.dtype(np.float64))
            for index, baseline in enumerate(expected):
                if getattr(baseline, name) is not None:
                    self.assertEqual(float(batch.columns[name][index]), getattr(baseline, name))
        with patch.object(scalar, "evaluate_payoff", side_effect=AssertionError("deferred analysis")):
            for index, baseline in enumerate(expected):
                self.assertEqual(_json_bytes(batch.materialize(index)), _json_bytes(baseline))

    def test_batch_inputs_are_isolated_and_empty_batch_is_valid(self):
        positions = _positions()
        first, expected = self.assert_batch_parity(positions, atm_iv=.173)
        self.assert_batch_parity(positions, atm_iv=.631, spot=111.0, fee_dollars=2.65)
        for index, baseline in enumerate(expected):
            self.assertEqual(_json_bytes(first.materialize(index)), _json_bytes(baseline))
        empty = analyze_batch((), **BASE)
        self.assertEqual(empty.errors, ())
        self.assertEqual(empty.fallback.shape, (0,))


if __name__ == "__main__":
    unittest.main()
