"""Versioned filter switches do not rewrite historical scan settings."""

import copy
import json
import unittest

from src.pop_lab_filters import (expiry_allowed, expiry_bounds, filter_enabled,
                                 is_modern, numeric_limit, score_budget, selected_strategy)


class PopLabFilterTests(unittest.TestCase):
    def test_only_explicit_integer_version_two_uses_new_policy(self):
        for version in (None, 1, 3, "2", True, 2.0):
            self.assertFalse(is_modern({"filter_policy_version": version}))
        self.assertTrue(is_modern({"filter_policy_version": 2}))

    def test_removed_limits_cannot_be_revived_by_stale_saved_values(self):
        values = {"min_dte": 12, "max_dte": 20, "min_oi": 100000,
                  "max_spread": .001, "max_abs_delta": 0,
                  "min_em_protection": 500, "credit_target": 50, "debit_target": 10}
        modern = {**values, "filter_policy_version": 2}
        for key, value in values.items():
            with self.subTest(key=key):
                self.assertFalse(filter_enabled(modern, key))
                self.assertIsNone(numeric_limit(modern, key, value))
                self.assertTrue(filter_enabled(values, key))
                self.assertEqual(numeric_limit(values, key, value), value)
        self.assertEqual(expiry_bounds(modern), (None, None))

    def test_each_numeric_switch_is_independent_and_zero_is_not_off(self):
        for key in ("min_pop", "min_rr", "max_risk", "min_volume", "earnings_avoid_days"):
            for enabled in (False, True):
                settings = {"filter_policy_version": 2, key: 0, key + "_enabled": enabled}
                with self.subTest(key=key, enabled=enabled):
                    self.assertEqual(filter_enabled(settings, key), enabled)
                    self.assertEqual(numeric_limit(settings, key, 99), 0 if enabled else None)

    def test_legacy_ignores_all_new_switches_and_retains_numeric_values(self):
        settings = {"min_pop": 95, "min_pop_enabled": False, "min_rr": 3,
                    "min_rr_enabled": False, "min_volume": 0, "min_volume_enabled": False,
                    "min_dte": 0, "max_dte": 0, "strategy": "Long straddle", "strategy_enabled": False}
        for version in (None, 1):
            values = dict(settings)
            if version is not None:
                values["filter_policy_version"] = version
            self.assertEqual(numeric_limit(values, "min_pop", 80), 95)
            self.assertEqual(numeric_limit(values, "min_rr", 2), 3)
            self.assertEqual(numeric_limit(values, "min_volume", 20), 0)
            self.assertEqual(selected_strategy(values), "Long straddle")
            self.assertEqual(expiry_bounds(values), (0, 0))

    def test_modern_defaults_do_not_add_volume_or_earnings_exclusions(self):
        settings = {"filter_policy_version": 2}
        self.assertFalse(filter_enabled(settings, "min_volume"))
        self.assertFalse(filter_enabled(settings, "earnings_avoid_days"))
        for key in ("min_pop", "min_rr", "max_risk", "strategy"):
            self.assertTrue(filter_enabled(settings, key))

    def test_all_expirations_include_zero_and_long_dated_but_never_elapsed(self):
        self.assertFalse(expiry_allowed(-1, None, None))
        for days in (0, 1, 730, 731, 5000):
            self.assertTrue(expiry_allowed(days, None, None))
        self.assertFalse(expiry_allowed(0, 1, 45))
        self.assertTrue(expiry_allowed(1, 1, 45))
        self.assertTrue(expiry_allowed(45, 1, 45))
        self.assertFalse(expiry_allowed(46, 1, 45))
        self.assertEqual(expiry_bounds({}), (1, 45))

    def test_strategy_off_chooses_automatic_without_mutating_selected_value(self):
        settings = {"filter_policy_version": 2, "strategy": "Iron condor", "strategy_enabled": False}
        self.assertEqual(selected_strategy(settings), "Automatic")
        self.assertEqual(settings["strategy"], "Iron condor")
        self.assertEqual(selected_strategy({**settings, "strategy_enabled": True}), "Iron condor")

    def test_invalid_enabled_numeric_settings_stay_distinct_from_disabled(self):
        for value in (None, "bad", float("nan"), float("inf"), True):
            settings = {"filter_policy_version": 2, "max_risk": value, "max_risk_enabled": True}
            self.assertTrue(filter_enabled(settings, "max_risk"))
            self.assertIsNone(numeric_limit(settings, "max_risk", 500))

    def test_modern_defaults_are_shared_while_legacy_keeps_each_old_default(self):
        settings = {"filter_policy_version": 2, "min_volume_enabled": True,
                    "earnings_avoid_days_enabled": True}
        for key, expected in (("min_pop", 80), ("min_rr", 2), ("max_risk", 500),
                              ("min_volume", 1), ("earnings_avoid_days", 7)):
            for caller_default in (0, 20, 85, 999):
                with self.subTest(key=key, caller_default=caller_default):
                    self.assertEqual(numeric_limit(settings, key, caller_default), expected)
                    self.assertEqual(numeric_limit({}, key, caller_default), caller_default)
            self.assertIsNone(numeric_limit({**settings, key: None}, key, expected))
        self.assertEqual(numeric_limit(settings, "other", 12), 12)
        self.assertIsNone(numeric_limit(settings, "min_oi", 100))

    def test_score_budget_is_finite_and_policy_reads_leave_settings_untouched(self):
        settings = {"filter_policy_version": 2, "max_risk": 800, "max_risk_enabled": False,
                    "min_dte": 14, "max_dte": 21, "min_volume_enabled": False}
        before = copy.deepcopy(settings)
        self.assertEqual(score_budget(settings), 0)
        self.assertEqual(json.dumps({"budget": score_budget(settings)}, allow_nan=False), '{"budget": 0.0}')
        expiry_bounds(settings)
        selected_strategy(settings)
        numeric_limit(settings, "min_volume", 20)
        self.assertEqual(settings, before)
        self.assertEqual(score_budget({**settings, "max_risk_enabled": True}), 800)


if __name__ == "__main__":
    unittest.main()
