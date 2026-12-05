"""Offline synthetic checks against an independent scalar public-method oracle."""

import copy
import math
import time
import unittest

from src import gex_gamma_profile as model


def contract(cp, strike, oi=100, iv=0.3, dte=30, gamma=0.02, **extra):
    return {"cp": cp, "strike": strike, "oi": oi, "iv": iv,
            "dte": dte, "gamma_now": gamma, **extra}


def reference(rows, price):
    """Scalar transcription of ne/Q, independent of the numpy implementation."""
    total = 0.0
    for row in rows:
        if not row["oi"]:
            continue
        iv = row.get("profile_iv", row["iv"])
        dte = row.get("profile_dte", row["dte"])
        years = dte / 365 if dte else 1 / 262
        d1 = (math.log(price / row["strike"]) + 0.5 * iv * iv * years) / (iv * math.sqrt(years))
        gamma = math.exp(-d1 * d1 / 2) / math.sqrt(2 * math.pi) / (price * iv * math.sqrt(years))
        distance = abs(price - row["strike"]) / price
        damped = gamma * math.exp(-distance * distance * 25)
        value = damped * row["oi"] * 100 * price * price * .01
        total += value if row["cp"] == "C" else -value
    return total


class GexGammaProfileTests(unittest.TestCase):
    def test_scalar_reference_matches_every_grid_point_and_linear_crossing(self):
        rows = [contract("P", 90, oi=200), contract("C", 110, oi=300),
                contract("C", 100, oi=0)]
        result = model.build_profile(rows, spot=100)
        self.assertEqual(result["status"], "AVAILABLE")
        for price, net in result["profile"]:
            self.assertAlmostEqual(net, reference(rows, price), delta=max(1e-9, abs(net) * 1e-12))
        roots = []
        for (left, before), (right, after) in zip(result["profile"], result["profile"][1:]):
            if before * after < 0:
                roots.append(left - before * (right - left) / (after - before))
        self.assertEqual(len(roots), len(result["roots"]))
        for actual, expected in zip(result["roots"], roots):
            self.assertAlmostEqual(actual, expected, places=12)
        self.assertAlmostEqual(result["modeledNetAtSpot"], reference(rows, 100), places=8)

    def test_zero_dte_uses_observed_vendor_constant_without_half_day_floor(self):
        row = contract("C", 100, dte=0)
        result = model.build_profile([row], spot=100)
        self.assertEqual(result["status"], "NO_SIGN_CHANGE")
        self.assertAlmostEqual(result["modeledNetAtSpot"], reference([row], 100), places=8)
        self.assertEqual(result["constants"]["zeroDteYearFraction"], 1 / 262)
        self.assertEqual(result["constants"]["riskFreeRate"], 0)
        self.assertEqual(result["constants"]["dividendYield"], 0)

    def test_returned_zero_oi_strikes_are_preserved_in_grid(self):
        positive = [contract("P", 90), contract("C", 110)]
        rows = positive + [contract("C", 97, oi=0, iv=None), contract("P", 105, oi=0, iv=None)]
        explicit = model.build_profile(positive, spot=100, strike_grid=[110, 105, 97, 90, 97])
        implicit = model.build_profile(rows, spot=100)
        self.assertEqual(explicit["grid"], [90, 97, 105, 110])
        self.assertEqual(explicit["profile"], implicit["profile"])
        self.assertEqual(explicit["roots"], implicit["roots"])
        self.assertEqual(implicit["inputCounts"]["zeroOpenInterest"], 2)
        self.assertNotEqual(explicit["roots"], model.build_profile(positive, spot=100)["roots"])

    def test_multiple_crossings_and_nearest_root(self):
        rows = [contract(cp, strike, iv=.09, dte=7) for cp, strike in
                (("P", 80), ("C", 95), ("P", 110), ("C", 125))]
        result = model.build_profile(rows, spot=107, strike_grid=list(range(75, 131)))
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertEqual(len(result["roots"]), 3)
        self.assertEqual(result["gammaFlip"], min(result["roots"], key=lambda root: abs(root - 107)))
        self.assertEqual(len(result["roots"]), len(result["brackets"]))
        for root, bracket in zip(result["roots"], result["brackets"]):
            self.assertLess(bracket["lower"], root)
            self.assertLess(root, bracket["upper"])
            self.assertLess(bracket["gexLower"] * bracket["gexUpper"], 0)

    def test_one_sided_and_identically_balanced_books_do_not_invent_flips(self):
        for rows in ([contract("C", 100)],
                     [contract("C", 100), contract("P", 100)]):
            with self.subTest(rows=rows):
                result = model.build_profile(rows, spot=100, strike_grid=[90, 100, 110])
                self.assertEqual(result["status"], "NO_SIGN_CHANGE")
                self.assertIsNone(result["gammaFlip"])
                self.assertEqual(result["roots"], [])

    def test_underflow_zero_grid_values_are_not_false_crossings(self):
        rows = [contract("C", 1, iv=.00001, dte=1), contract("P", 1000, iv=.00001, dte=1)]
        result = model.build_profile(rows, spot=100, strike_grid=[1, 100, 1000])
        self.assertEqual(result["status"], "NO_SIGN_CHANGE")
        self.assertIsNone(result["gammaFlip"])

    def test_reported_zero_gamma_is_still_modeled_from_valid_iv(self):
        result = model.build_profile([contract("C", 100, gamma=0)], spot=100)
        self.assertEqual(result["status"], "NO_SIGN_CHANGE")
        self.assertGreater(result["modeledNetAtSpot"], 0)
        self.assertEqual(result["reportedNetAtSpot"], 0)
        self.assertEqual(result["inputCounts"]["zeroReportedGamma"], 1)

    def test_reported_gamma_does_not_replace_scenario_gamma(self):
        first = model.build_profile([contract("C", 100, gamma=.02)], spot=100)
        second = model.build_profile([contract("C", 100, gamma=.07)], spot=100)
        self.assertEqual(first["profile"], second["profile"])
        self.assertEqual(first["modeledNetAtSpot"], second["modeledNetAtSpot"])
        self.assertAlmostEqual(second["reportedNetAtSpot"] / first["reportedNetAtSpot"], 3.5)

    def test_explicit_profile_conventions_are_used_without_implicit_adjustment(self):
        row = contract("C", 100, iv=.8, dte=14, profile_iv=.28, profile_dte=13)
        result = model.build_profile([row], spot=100)
        expected = model.build_profile([contract("C", 100, iv=.28, dte=13)], spot=100)
        self.assertEqual(result["profile"], expected["profile"])
        self.assertEqual(result["inputCounts"]["explicitProfileIv"], 1)
        self.assertEqual(result["inputCounts"]["explicitProfileDte"], 1)

    def test_missing_or_invalid_required_inputs_only_fail_the_profile(self):
        for name, values in {"iv": [None, 0, -1, float("nan"), True],
                             "gamma_now": [None, -1, float("inf"), False],
                             "dte": [None, -1, .5], "oi": [None, -1, .5],
                             "strike": [None, 0, float("inf")], "cp": ["X", None]}.items():
            for value in values:
                with self.subTest(field=name, value=value):
                    row = contract("C", 100)
                    row[name] = value
                    result = model.build_profile([row], spot=100)
                    self.assertEqual(result["status"], "INPUTS_MISSING")
                    self.assertIsNone(result["gammaFlip"])
                    self.assertTrue(result["reason"])
        rows = [contract("C", 100, iv=None)]
        original = copy.deepcopy(rows)
        model.build_profile(rows, spot=100)
        self.assertEqual(rows, original)

    def test_grid_requires_every_provided_strike_and_positive_finite_values(self):
        for grid in ([], [100], [0, 100, 110], [100, 110, float("nan")]):
            result = model.build_profile([contract("C", 100), contract("P", 110)], spot=105, strike_grid=grid)
            self.assertEqual(result["status"], "INPUTS_MISSING")
        for spot in (0, -1, float("inf"), True, None):
            self.assertEqual(model.build_profile([contract("C", 100)], spot=spot)["status"], "INPUTS_MISSING")

    def test_model_source_constants_and_copies_are_explicit(self):
        result = model.build_profile([contract("C", 100)], spot=100)
        self.assertEqual(result["model"], "BARCHART_PUBLIC_CLIENT_PROFILE_V1")
        self.assertEqual(result["sourceAssetSha256"], "dce20c89da31c689a374df28f5f87db3335622cb53807dff2b8e0062497a3acb")
        self.assertEqual(result["constants"]["damping"], 25)
        self.assertIn("assets.barchart.com", result["sourceUrl"])
        result["constants"]["damping"] = 99
        self.assertEqual(model.CONSTANTS["damping"], 25)

    def test_ten_thousand_contracts_use_bounded_per_price_vectors(self):
        rows = [contract("C" if i % 2 else "P", 75 + i % 101,
                         oi=1 + i % 17, iv=.2 + (i % 4) / 10, dte=1 + i % 90)
                for i in range(10000)]
        start = time.perf_counter()
        result = model.build_profile(rows, spot=100)
        elapsed = time.perf_counter() - start
        self.assertNotEqual(result["status"], "INPUTS_MISSING", result["reason"])
        self.assertEqual(result["inputCounts"]["modeled"], 10000)
        self.assertEqual(len(result["profile"]), 101)
        self.assertLess(elapsed, 8, "10k-contract scalar-price numpy profile exceeded its regression budget")


if __name__ == "__main__":
    unittest.main()
