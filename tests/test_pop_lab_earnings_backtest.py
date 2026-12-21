"""Historical quote arithmetic, entry-only selection and honest coverage."""

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import math
import unittest

from src.pop_lab_earnings_backtest import (STRATEGIES, WINDOWS, backtest_earnings_quotes,
                                         plan_backtest_dates, select_entry_legs)


NOW = datetime(2026, 12, 17, 15, tzinfo=timezone.utc)
ENTRY, EXIT, EXPIRY = "2026-10-30", "2026-11-03", "2026-11-27"


def history(timing="AMC"):
    prices = []
    day = date(2026, 7, 1)
    while day <= date(2026, 12, 16):
        if day.weekday() < 5 and day != date(2026, 11, 26):
            prices.append(dict(symbol="AAPL", date=day.isoformat(), open=100.,
                               close=102. if day.isoformat() == EXIT else 100.,
                               adjustment="raw", source="Observed daily prices"))
        day += timedelta(days=1)
    return dict(symbol="AAPL", events=[dict(symbol="AAPL", event_date="2026-11-02",
                timing=timing, reported=True, source="Observed earnings calendar")],
                prices=prices, splits=[], corporate_actions_checked=True, iv=[])


def quote(day, kind, strike, bid, ask, *, expiry=EXPIRY, per_unit=False):
    return dict(symbol="AAPL", date=day, expiration=expiry, kind=kind, strike=strike, bid=bid, ask=ask,
                iv=None, contract_id=f"AAPL:{expiry}:{kind}:{strike:g}", multiplier=1 if per_unit else 100,
                adjustment="quote_unit" if per_unit else "standard", underlying_price=100., source="Observed EOD chain",
                unit_basis="premium per underlying unit; standard deliverable unverified" if per_unit else "standard 100-share contract")


def chain(day, *, expiry=EXPIRY, per_unit=False, closing=False):
    rows = [quote(day, kind, strike, bid, ask, expiry=expiry, per_unit=per_unit)
            for kind, strike, bid, ask in (("PUT", 90, .1, .2), ("PUT", 92.5, .2, .3),
                ("PUT", 95, .9, 1.), ("PUT", 97.5, 1.5, 1.6), ("PUT", 100, 2., 2.1),
                ("CALL", 100, 2., 2.1), ("CALL", 102.5, 1.5, 1.6), ("CALL", 105, .9, 1.),
                ("CALL", 107.5, .2, .3), ("CALL", 110, .1, .2))]
    if closing:
        for row in rows:
            if row["strike"] == 100:
                row.update(bid=5. if row["kind"] == "CALL" else 2., ask=5.1 if row["kind"] == "CALL" else 2.1)
            elif row["strike"] in (95, 105):
                row.update(bid=.1, ask=.15)
            elif row["strike"] in (92.5, 107.5):
                row.update(bid=.05, ask=.1)
    return rows


class HistoricalEarningsBacktestTests(unittest.TestCase):
    def simulate(self, *, strategy="Long straddle", snapshot=None, entries=None, exits=None, **kwargs):
        return backtest_earnings_quotes(snapshot or history(), "AAPL",
            {ENTRY: chain(ENTRY) if entries is None else entries, EXIT: chain(EXIT, closing=True) if exits is None else exits},
            strategy=strategy, windows=((-1, 1),), now=NOW, **kwargs)

    def test_dates_are_observed_sessions_and_stock_windows_need_no_iv(self):
        result = plan_backtest_dates(history(), "aapl", windows=WINDOWS, now=NOW)
        self.assertEqual(len(result["plans"]), 6)
        cross = next(row for row in result["plans"] if (row["entry_offset"], row["exit_offset"]) == (-1, 1))
        self.assertEqual((cross["entry_target"], cross["exit_target"]), ("2026-11-01", "2026-11-03"))
        self.assertEqual((cross["entry_date"], cross["exit_date"]), (ENTRY, EXIT))
        self.assertTrue(cross["session_shifted"])
        self.assertAlmostEqual(cross["stock_return_pct"], 2.)
        result = backtest_earnings_quotes(history(), "AAPL", {}, now=NOW)
        self.assertEqual([row["n"] for row in result["stock_summary"]], [1, 1])
        self.assertEqual([row["n"] for row in result["summary"]], [0, 0])
        self.assertEqual([row["excluded"] for row in result["summary"]], [1, 1])

    def test_stock_returns_do_not_cross_unverified_raw_basis_or_splits(self):
        snapshot = history()
        snapshot["corporate_actions_checked"] = False
        result = plan_backtest_dates(snapshot, "AAPL", now=NOW)
        self.assertTrue(all(row["stock_return_pct"] is None for row in result["stock_rows"]))
        snapshot["corporate_actions_checked"] = True
        snapshot["splits"] = [dict(symbol="AAPL", date="2026-11-02", ratio=2)]
        result = self.simulate(snapshot=snapshot)
        self.assertEqual(result["rows"][0]["status"], "CORPORATE ACTION IN WINDOW")
        self.assertIsNone(result["stock_rows"][0]["stock_return_pct"])
        for row in snapshot["prices"]:
            row["adjustment"] = "split_adjusted"
        self.assertIsNotNone(plan_backtest_dates(snapshot, "AAPL", now=NOW)["stock_rows"][1]["stock_return_pct"])
        self.assertEqual(self.simulate(snapshot=snapshot)["summary"][0]["n"], 0)

    def test_future_today_unreported_events_and_incomplete_sessions_are_not_backtested(self):
        snapshot = history()
        snapshot["events"] += [dict(symbol="AAPL", event_date=day, timing="AMC", reported=reported)
                               for day, reported in (("2026-12-17", True), ("2027-01-20", True), ("2026-12-01", False))]
        result = plan_backtest_dates(snapshot, "AAPL", now=NOW)
        self.assertEqual({row["event_date"] for row in result["plans"]}, {"2026-11-02"})
        snapshot["events"] = [dict(symbol="AAPL", event_date="2026-12-16", timing="AMC", reported=True)]
        snapshot["prices"].append(dict(symbol="AAPL", date="2026-12-17", close=100., source="Observed", adjustment="raw"))
        result = plan_backtest_dates(snapshot, "AAPL", windows=((-1, 1),), now=NOW)
        self.assertEqual(result["plans"][0]["status"], "MISSING WINDOW SESSIONS")

    def test_latest_eight_are_requested_without_replacing_missing_events(self):
        snapshot = history()
        snapshot["events"] = [dict(symbol="AAPL", event_date=f"2026-10-{day:02d}", timing="BMO", reported=True)
                              for day in range(5, 16)]
        result = plan_backtest_dates(snapshot, "AAPL", max_events=8, now=NOW)
        self.assertEqual(len(result["plans"]), 16)
        self.assertEqual(min(row["event_date"] for row in result["plans"]), "2026-10-08")
        self.assertEqual(len(plan_backtest_dates(snapshot, "AAPL", max_events=4, now=NOW)["plans"]), 8)
        snapshot["events"].append({**snapshot["events"][-1], "timing": "AMC"})
        result = plan_backtest_dates(snapshot, "AAPL", now=NOW)
        self.assertEqual(result["plans"][0]["status"], "CONFLICTING EARNINGS TIMING")

    def test_entry_rules_are_atm_or_fixed_otm_and_wings_with_deterministic_ties(self):
        expected = {"Long straddle": [("BUY", "PUT", 100.), ("BUY", "CALL", 100.)],
                    "Bull put credit spread": [("BUY", "PUT", 92.5), ("SELL", "PUT", 95.)],
                    "Bear call credit spread": [("SELL", "CALL", 105.), ("BUY", "CALL", 107.5)],
                    "Iron condor": [("BUY", "PUT", 92.5), ("SELL", "PUT", 95.),
                                    ("SELL", "CALL", 105.), ("BUY", "CALL", 107.5)]}
        for strategy in STRATEGIES:
            result = select_entry_legs(list(reversed(chain(ENTRY))), "AAPL", ENTRY, EXIT, strategy)
            self.assertEqual(result["status"], "SELECTED")
            self.assertEqual([(row["action"], row["kind"], row["strike"]) for row in result["legs"]], expected[strategy])
        rows = [quote(ENTRY, kind, strike, 1., 1.1) for kind in ("PUT", "CALL") for strike in (97.5, 102.5)]
        result = select_entry_legs(rows, "AAPL", ENTRY, EXIT)
        self.assertEqual({row["strike"] for row in result["legs"]}, {97.5})

    def test_nearest_expiry_uses_entry_inventory_and_requires_exit_before_expiry(self):
        rows = chain(ENTRY, expiry="2026-11-02") + chain(ENTRY, expiry="2026-12-01") + chain(ENTRY)
        selected = select_entry_legs(rows, "AAPL", ENTRY, EXIT, target_dte=30)
        self.assertEqual(selected["expiration"], EXPIRY)  # 28 versus 32 days: stable earlier tie.
        selected = select_entry_legs(rows, "AAPL", ENTRY, EXPIRY, target_dte=30)
        self.assertEqual(selected["expiration"], "2026-12-01")

    def test_natural_marks_and_both_sides_costs_match_hand_calculated_strategies(self):
        for strategy, expected in zip(STRATEGIES, (277., 47., 47., 94.)):
            with self.subTest(strategy=strategy):
                result = self.simulate(strategy=strategy, slippage_per_contract=.1)
                row = result["rows"][0]
                self.assertEqual(row["status"], "HISTORICAL QUOTE SIMULATION")
                self.assertAlmostEqual(row["pnl_dollars"], expected)
                self.assertAlmostEqual(row["pnl_value"], expected)
                self.assertIsNone(row["pnl_per_unit"])
                self.assertEqual(row["fees_dollars"], .65 * len(row["legs"]) * 2)
                self.assertEqual(result["summary"][0]["n"], 1)
                self.assertEqual(result["summary"][0]["wins"], 1)
                self.assertTrue(result["not_actual_fills"])

    def test_quote_unit_values_never_become_actual_contract_dollars(self):
        for strategy, expected in zip(STRATEGIES, (2.77, .47, .47, .94)):
            with self.subTest(strategy=strategy):
                result = self.simulate(strategy=strategy, entries=chain(ENTRY, per_unit=True),
                    exits=chain(EXIT, per_unit=True, closing=True), fee_per_unit=.0065, slippage_per_unit=.001)
                row = result["rows"][0]
                self.assertAlmostEqual(row["pnl_per_unit"], expected)
                self.assertIsNone(row["pnl_dollars"])
                self.assertIsNone(row["entry_debit_dollars"])
                self.assertIsNone(row["contract_count"])
                self.assertIn("DELIVERABLE UNVERIFIED", row["pnl_unit_basis"])
                self.assertTrue(all(leg["multiplier"] == 1 for leg in row["legs"]))
                summary = result["summary"][0]
                self.assertAlmostEqual(summary["mean_pnl_per_unit"], expected)
                self.assertIsNone(summary["mean_pnl_dollars"])
        result = self.simulate(entries=chain(ENTRY, per_unit=True), exits=chain(EXIT, per_unit=True, closing=True))
        self.assertEqual(result["rows"][0]["status"], "MISSING QUOTE-UNIT COST BASIS")
        self.assertTrue(result["rows"][0]["legs"])

    def test_exit_failure_retains_entry_selection_and_never_chooses_an_available_alternative(self):
        entries = chain(ENTRY) + chain(ENTRY, expiry="2026-12-04")
        exits = chain(EXIT, closing=True) + chain(EXIT, expiry="2026-12-04", closing=True)
        held = select_entry_legs(entries, "AAPL", ENTRY, EXIT)["legs"]
        exits = [row for row in exits if row["contract_id"] != held[0]["contract_id"]]
        result = self.simulate(entries=entries, exits=exits)
        row = result["rows"][0]
        self.assertEqual(row["status"], "MISSING EXACT EXIT CONTRACT")
        self.assertEqual(row["expiration"], EXPIRY)
        self.assertEqual([leg["contract_id"] for leg in row["legs"]], [leg["contract_id"] for leg in held])
        self.assertEqual(result["summary"][0]["excluded"], 1)

    def test_exit_identity_terms_cannot_change_even_when_contract_id_is_reused(self):
        for field, value in (("strike", 101.), ("kind", "PUT"), ("expiration", "2026-12-04"),
                             ("source", "Different provider")):
            exits = chain(EXIT, closing=True)
            chosen = next(row for row in exits if row["kind"] == "CALL" and row["strike"] == 100)
            if field == "source":
                for row in exits:
                    row["source"] = value
            else:
                chosen[field] = value
            with self.subTest(field=field):
                self.assertEqual(self.simulate(exits=exits)["rows"][0]["status"], "EXIT CONTRACT TERMS MISMATCH")

    def test_zero_crossed_conflicting_and_wrong_date_exit_rows_fail_closed(self):
        for mode in ("zero", "crossed", "duplicate", "date", "symbol"):
            exits = chain(EXIT, closing=True)
            row = next(row for row in exits if row["kind"] == "CALL" and row["strike"] == 100)
            if mode == "zero": row["bid"] = 0
            if mode == "crossed": row["bid"] = row["ask"] + 1
            if mode == "duplicate": exits.append({**row, "ask": row["ask"] + 1})
            if mode == "date": row["date"] = ENTRY
            if mode == "symbol": row["symbol"] = "MSFT"
            with self.subTest(mode=mode):
                result = self.simulate(exits=exits)
                self.assertEqual(result["summary"][0]["n"], 0)
                self.assertIsNone(result["rows"][0]["pnl_value"])

    def test_unverified_units_and_mixed_entry_sources_or_spots_are_not_traded(self):
        for change in ({"multiplier": None}, {"adjustment": "unknown"}, {"multiplier": 10}):
            entries = [{**row, **change} for row in chain(ENTRY)]
            self.assertEqual(self.simulate(entries=entries)["summary"][0]["n"], 0)
        for field, value in (("underlying_price", 101.), ("source", "another provider")):
            entries = chain(ENTRY)
            entries[0][field] = value
            self.assertEqual(self.simulate(entries=entries)["rows"][0]["status"], "INCONSISTENT HISTORICAL SNAPSHOT")

    def test_transport_wrapper_is_supported_and_inputs_are_not_mutated(self):
        snapshot = history()
        chains = {ENTRY: dict(symbol="AAPL", date=ENTRY, quotes=chain(ENTRY)),
                  EXIT: dict(symbol="AAPL", date=EXIT, quotes=chain(EXIT, closing=True))}
        saved = deepcopy((snapshot, chains))
        result = backtest_earnings_quotes(snapshot, "AAPL", chains, windows=((-1, 1),), now=NOW)
        self.assertEqual(result["summary"][0]["n"], 1)
        self.assertEqual((snapshot, chains), saved)

    def test_different_pnl_unit_bases_are_not_averaged_and_unknown_failures_remain_counted(self):
        snapshot = history()
        snapshot["events"] += [dict(symbol="AAPL", event_date=day, timing="AMC", reported=True)
                               for day in ("2026-07-30", "2026-08-27")]
        chains = {ENTRY: chain(ENTRY), EXIT: chain(EXIT, closing=True),
                  "2026-07-29": chain("2026-07-29", expiry="2026-08-28", per_unit=True),
                  "2026-07-31": chain("2026-07-31", expiry="2026-08-28", per_unit=True, closing=True)}
        result = backtest_earnings_quotes(snapshot, "AAPL", chains, windows=((-1, 1),),
            fee_per_unit=.0065, slippage_per_unit=0, now=NOW)
        summaries = result["summary"]
        self.assertEqual(len(summaries), 3)
        self.assertEqual(sorted(row["n"] for row in summaries), [0, 1, 1])
        self.assertEqual(sum(row["excluded"] for row in summaries), 1)
        dollars = next(row for row in summaries if row["mean_pnl_dollars"] is not None)
        units = next(row for row in summaries if row["mean_pnl_per_unit"] is not None)
        self.assertAlmostEqual(dollars["mean_pnl_dollars"], 277.4)
        self.assertAlmostEqual(units["mean_pnl_per_unit"], 2.774)

    def test_nonfinite_combination_arithmetic_and_impossible_credit_are_not_winners(self):
        entries = chain(ENTRY)
        for row in entries:
            row.update(bid=1e307, ask=1e308)
        self.assertEqual(self.simulate(entries=entries)["summary"][0]["n"], 0)
        entries = chain(ENTRY)
        for row in entries:
            if row["kind"] == "PUT" and row["strike"] == 95:
                row.update(bid=10., ask=11.)
        self.assertNotEqual(select_entry_legs(entries, "AAPL", ENTRY, EXIT,
            "Bull put credit spread")["status"], "SELECTED")

    def test_invalid_parameters_reject_without_reading_sources(self):
        for windows in (((0, 1),), ((-7, -1), (-7, -1)), (([-7], -1),)):
            with self.assertRaises(ValueError):
                plan_backtest_dates(history(), "AAPL", windows=windows, now=NOW)
        for max_events in (0, 9, True):
            with self.assertRaises(ValueError):
                plan_backtest_dates(history(), "AAPL", max_events=max_events, now=NOW)
        for costs in (dict(fee_per_contract=math.nan), dict(slippage_per_contract=-1), dict(fee_per_unit=math.inf)):
            with self.assertRaises(ValueError): self.simulate(**costs)
        with self.assertRaises(ValueError): self.simulate(strategy="current winning trade")
        with self.assertRaises(ValueError): self.simulate(target_dte=0)
        with self.assertRaises(ValueError): plan_backtest_dates(history(), "MSFT", now=NOW)
        with self.assertRaises(ValueError): plan_backtest_dates(history(), "AAPL", now=NOW.replace(tzinfo=None))


if __name__ == "__main__":
    unittest.main()
