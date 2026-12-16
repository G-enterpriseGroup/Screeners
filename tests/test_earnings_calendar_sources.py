"""Synthetic tests for full-history Sheets reads and local earnings countdowns."""

import copy
import csv
from datetime import date, datetime, timedelta, timezone
import io
import unittest

from src.earnings_calendar_sources import (
    EARNINGS_GID, EARNINGS_HEADERS, HISTORY_HEADERS, SheetDataError,
    history_for_ticker, load_sheet_snapshot, parse_date, parse_earnings_grid,
    parse_history_grid, parse_pl, refresh_broker_earnings, refresh_calendar_scans, strategy_statistics, upcoming_earnings,
)


def csv_text(rows):
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    return out.getvalue()


def history_grid():
    return [list(HISTORY_HEADERS) + [""] + list(HISTORY_HEADERS),
            ["12/01/26", "12/02/26", "1 Days", "ABC calendar (half)", "10.0%", "10,000", "",
             "12/01/25", "12/03/25", "2 Days", "ABC/XYZ strangle", "-2.5%", "9,000"],
            ["12/03/26", "12/04/26", "1 Days", "ABCD calendar", "0.0%", "10,001"]]


def earnings_grid():
    return [["STEADYOPTIONS | EARNINGS"], ["source summary"], ["universe"], ["source date caveat"],
            list(EARNINGS_HEADERS),
            ["ABC", "Synthetic Corporation", "Dec 18, 2026", "99", "DATE_AVAILABLE", "E*TRADE", "2026-12-14 ET", ""],
            ["XYZ", "Synthetic Second", "Dec 14, 2026", "99", "DATE_AVAILABLE", "E*TRADE", "2026-12-14 ET", ""],
            ["NO", "Synthetic Missing", "", "", "NO_DATE", "E*TRADE", "2026-12-14 ET", "No supplied date"],
            ["ERR", "Synthetic Error", "", "", "ERROR", "E*TRADE", "2026-12-14 ET", "Source error"],
            ["OUT", "Synthetic Later", "Dec 25, 2026", "99", "DATE_AVAILABLE", "E*TRADE", "2026-12-14 ET", ""]]


class EarningsSourcesTests(unittest.TestCase):
    NOW = datetime(2026, 12, 15, 15, tzinfo=timezone.utc)

    def snapshot(self, old=None, history=None, earnings=None, now=None):
        return load_sheet_snapshot(old, fetch=lambda url: csv_text(
            earnings_grid() if earnings is None else earnings
        ) if f"gid={EARNINGS_GID}" in url else csv_text(history_grid() if history is None else history),
            now=now or self.NOW, minimum_counts={})

    def test_full_blocks_exact_tokens_and_no_deduplication(self):
        grid = history_grid()
        grid.append(copy.deepcopy(grid[1]))
        rows = parse_history_grid(grid)
        self.assertEqual(len(rows), 5)
        self.assertEqual({row["year"] for row in rows}, {2025, 2026})
        self.assertEqual(rows[0]["exit_date"], "2026-12-04")
        self.assertEqual(len(history_for_ticker({"history": rows}, " abc ")), 4)
        self.assertEqual(len(history_for_ticker({"history": rows}, "ABCD")), 1)
        self.assertEqual(history_for_ticker({"history": rows}, "A"), [])
        self.assertEqual(history_for_ticker({"history": rows}, ""), [])

    def test_same_sheet_ranking_and_invalid_pl_retention(self):
        rows = parse_history_grid(history_grid())
        rows += [{**rows[0], "strategy": "calendar (half)", "pl": None}]
        stats = strategy_statistics(rows)
        self.assertEqual(stats[0]["strategy"], "calendar (half)")
        self.assertEqual(stats[0]["n"], 1)
        self.assertEqual(stats[0]["invalid_pl"], 1)
        self.assertEqual(stats[0]["win_rate"], 1)
        self.assertEqual(stats[0]["avg_pl"], 0.1)
        self.assertTrue(stats[0]["small_sample"])
        self.assertEqual(next(x for x in stats if x["strategy"] == "calendar")["win_rate"], 0)

    def test_ranking_ties_use_average_then_sample_size(self):
        rows = [{"strategy": "z", "pl": 0.2}, {"strategy": "a", "pl": 0.1},
                {"strategy": "b", "pl": 0.2}, {"strategy": "b", "pl": 0.2},
                {"strategy": "bad", "pl": None}]
        self.assertEqual([x["strategy"] for x in strategy_statistics(rows)], ["b", "z", "a", "bad"])

    def test_invalid_pl_stays_visible_and_does_not_become_zero(self):
        grid = history_grid()
        grid[1][4] = "N/A"
        rows = parse_history_grid(grid)
        self.assertIsNone(next(row for row in rows if row["original_trade"] == "ABC calendar (half)")["pl"])
        self.assertEqual(parse_pl("0.25"), None)
        self.assertEqual(parse_pl("-2.5%"), -0.025)
        self.assertEqual(parse_pl(0.25), 0.25)
        self.assertIsNone(parse_pl(float("nan")))
        self.assertIsNone(parse_pl(True))

    def test_partial_header_row_date_year_and_coverage_rejected(self):
        variants = []
        grid = history_grid(); grid[0][7] = "Loading..."; variants.append(grid)
        grid = history_grid(); grid[1][1] = "02/30/2026"; variants.append(grid)
        grid = history_grid(); grid[1][3] = ""; variants.append(grid)
        grid = history_grid(); grid[1][4] = "#REF!"; variants.append(grid)
        grid = history_grid(); grid[2][1] = "12/04/2025"; variants.append(grid)
        grid = history_grid(); grid[1][10] = "INVALID@ calendar"; variants.append(grid)
        grid = history_grid(); grid[1][6] = "unrelated data"; variants.append(grid)
        for grid in variants:
            with self.subTest(grid=grid), self.assertRaises(SheetDataError):
                parse_history_grid(grid)
        with self.assertRaises(SheetDataError):
            parse_history_grid(history_grid(), minimum_counts={2026: 3})

    def test_local_days_and_all_missing_error_source_rows_retained(self):
        rows = parse_earnings_grid(earnings_grid(), today=date(2026, 12, 15))
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0]["days_until"], 3)
        self.assertEqual(rows[1]["status"], "PAST_DATE")
        self.assertEqual(rows[1]["days_until"], -1)
        self.assertIsNone(rows[2]["earnings_date"])
        self.assertEqual(rows[3]["detail"], "Source error")
        self.assertFalse(rows[0]["confirmed"])
        self.assertEqual(rows[0]["timing"], "Unknown")

    def test_date_filter_boundaries_recalculate_after_midnight(self):
        snapshot = self.snapshot()
        rows = upcoming_earnings(snapshot, today=date(2026, 12, 16), end_days=2)
        self.assertEqual([r["ticker"] for r in rows], ["ABC"])
        self.assertEqual(rows[0]["days_until"], 2)
        self.assertEqual(upcoming_earnings(snapshot, today=date(2026, 12, 19), end_days=1), [])
        self.assertEqual(len(upcoming_earnings(snapshot, today=date(2026, 12, 15), end_days=30)), 2)
        self.assertEqual(len(upcoming_earnings(snapshot, today=date(2026, 12, 15), end_days=30, history_only=True)), 1)

    def test_eastern_day_controls_midnight_countdown(self):
        snapshot = self.snapshot(now=datetime(2026, 12, 16, 2, tzinfo=timezone.utc))
        self.assertEqual(snapshot["earnings"][0]["days_until"], 3)

    def test_success_coverage_and_separate_source_read_times(self):
        snapshot = self.snapshot()
        self.assertFalse(snapshot["stale"])
        self.assertEqual(snapshot["errors"], [])
        self.assertEqual(snapshot["coverage"]["trade_count"], 3)
        self.assertEqual(snapshot["coverage"]["per_year"], {2025: 1, 2026: 2})
        self.assertEqual(snapshot["tickers"], ["ABC", "ABCD", "XYZ"])
        self.assertEqual(snapshot["coverage"]["status_counts"]["NO_DATE"], 1)
        self.assertEqual(snapshot["source_reads"]["earnings"]["rows"], 5)

    def test_failed_refresh_keeps_both_sources_and_hides_internal_error(self):
        prior = self.snapshot()
        def failed(_):
            raise RuntimeError("private-secret-should-never-be-returned")
        # Snapshot retention shares one clock; separate tests exercise day rollover.
        result = load_sheet_snapshot(prior, fetch=failed, minimum_counts={}, now=self.NOW)
        self.assertTrue(result["stale"])
        self.assertEqual(result["history"], prior["history"])
        self.assertEqual(result["earnings"], prior["earnings"])
        self.assertEqual(result["source_reads"]["history"]["last_success"], prior["source_reads"]["history"]["last_success"])
        self.assertNotIn("private-secret", str(result))
        self.assertEqual(len(result["errors"]), 2)

    def test_one_failed_source_does_not_discard_other_success(self):
        prior = self.snapshot()
        grid = history_grid(); grid[1][4] = "#REF!"
        result = self.snapshot(old=prior, history=grid)
        self.assertTrue(result["source_reads"]["history"]["stale"])
        self.assertFalse(result["source_reads"]["earnings"]["stale"])
        self.assertEqual(result["history"], prior["history"])

    def test_failed_refresh_still_updates_day_counts_and_past_status_locally(self):
        prior = self.snapshot()
        def failed(_):
            raise OSError("offline")
        result = load_sheet_snapshot(prior, fetch=failed, minimum_counts={},
                                     now=datetime(2026, 12, 19, 15, tzinfo=timezone.utc))
        self.assertEqual(result["earnings"][0]["days_until"], -1)
        self.assertEqual(result["earnings"][0]["status"], "PAST_DATE")
        self.assertEqual(prior["earnings"][0]["days_until"], 3)

    def test_failed_refresh_reages_at_eastern_midnight_and_year_end_without_mutating_source(self):
        def failed(_):
            raise OSError("offline")

        cases = (
            (datetime(2026, 12, 15, 23, 59, tzinfo=timezone.utc),
             datetime(2026, 12, 16, 0, 1, tzinfo=timezone.utc), "Dec 18, 2026", 3, 3),
            (datetime(2026, 12, 16, 4, 59, tzinfo=timezone.utc),
             datetime(2026, 12, 16, 5, 0, tzinfo=timezone.utc), "Dec 18, 2026", 3, 2),
            (datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc),
             datetime(2027, 1, 1, 0, 1, tzinfo=timezone.utc), "Jan 1, 2027", 1, 1),
            (datetime(2027, 1, 1, 4, 59, tzinfo=timezone.utc),
             datetime(2027, 1, 1, 5, 0, tzinfo=timezone.utc), "Jan 1, 2027", 1, 0),
            (datetime(2027, 1, 1, 4, 59, tzinfo=timezone.utc),
             datetime(2027, 1, 2, 5, 0, tzinfo=timezone.utc), "Jan 1, 2027", 1, -1),
        )
        for before, after, event, initial_days, refreshed_days in cases:
            with self.subTest(before=before, after=after, event=event):
                grid = earnings_grid()
                grid[5][2] = event
                prior = self.snapshot(earnings=grid, now=before)
                original = copy.deepcopy(prior)
                result = load_sheet_snapshot(prior, fetch=failed, minimum_counts={}, now=after)
                self.assertTrue(result["stale"])
                self.assertEqual(prior, original)
                self.assertEqual(prior["earnings"][0]["days_until"], initial_days)
                self.assertEqual(result["earnings"][0]["days_until"], refreshed_days)
                self.assertEqual(result["earnings"][0]["status"],
                                 "PAST_DATE" if refreshed_days < 0 else "DATE_AVAILABLE")
                retained = {key: value for key, value in result["earnings"][0].items()
                            if key not in {"days_until", "status"}}
                expected = {key: value for key, value in prior["earnings"][0].items()
                            if key not in {"days_until", "status"}}
                self.assertEqual(retained, expected)
                for source in ("history", "earnings"):
                    self.assertEqual(result["source_reads"][source]["last_success"],
                                     prior["source_reads"][source]["last_success"])

    def test_shrinking_history_does_not_replace_complete_snapshot(self):
        prior = self.snapshot()
        grid = history_grid()[:2]
        result = self.snapshot(old=prior, history=grid)
        self.assertEqual(result["history"], prior["history"])
        self.assertIn("shrank", result["errors"][0])

    def test_empty_initial_snapshot_reports_unavailable(self):
        result = load_sheet_snapshot(fetch=lambda _: "", minimum_counts={}, now=self.NOW)
        self.assertTrue(result["stale"])
        self.assertEqual(result["history"], [])
        self.assertEqual(result["earnings"], [])
        self.assertEqual(result["coverage"]["trade_count"], 0)
        self.assertEqual(len(result["errors"]), 2)

    def test_duplicate_earnings_symbol_is_not_silently_deduplicated(self):
        grid = earnings_grid(); grid.append(grid[5])
        with self.assertRaises(SheetDataError):
            parse_earnings_grid(grid, today=self.NOW.date())

    def test_invalid_earnings_date_retains_row_as_error(self):
        grid = earnings_grid(); grid[5][2] = "Feb 30, 2027"
        row = parse_earnings_grid(grid, today=self.NOW.date())[0]
        self.assertEqual(row["status"], "ERROR")
        self.assertIsNone(row["earnings_date"])

    def test_date_formats_and_invalid_calendar_dates(self):
        for value in ("12/15/26", "12/15/2026", "2026-12-15", "Dec 15, 2026", 46371):
            self.assertEqual(parse_date(value), date(2026, 12, 15))
        self.assertIsNone(parse_date("02/30/26"))
        self.assertIsNone(parse_date(float("inf")))

    def test_source_date_typos_are_flagged_without_rewriting_or_losing_trades(self):
        grid = history_grid()
        grid[1][0] = "12/10/26"
        grid[1][7] = "18/12/24"
        rows = parse_history_grid(grid)
        self.assertEqual(len(rows), 3)
        reversed_date = next(row for row in rows if row["original_trade"] == "ABC calendar (half)")
        self.assertEqual(reversed_date["entry_date"], "2026-12-10")
        self.assertIn("follows", reversed_date["issues"][0])
        invalid_date = next(row for row in rows if row["original_trade"] == "ABC/XYZ strangle")
        self.assertIsNone(invalid_date["entry_date"])
        self.assertEqual(invalid_date["entry_date_raw"], "18/12/24")
        self.assertIn("invalid", invalid_date["issues"][0])


class BrokerEarningsTests(unittest.TestCase):
    NOW = datetime(2026, 12, 15, 15, tzinfo=timezone.utc)

    def setUp(self):
        self.snapshot = {"tickers": ["ABC", "XYZ", "ABCD"], "history": [], "coverage": {},
                         "earnings": parse_earnings_grid(earnings_grid(), today=self.NOW.date())}

    def client(self, response=None, *, failing=False):
        class ReadOnlyClient:
            def __init__(self):
                self.calls = []

            def _get(self, path, params):
                self.calls.append((path, params))
                if failing:
                    raise RuntimeError("internal-secret")
                symbols = path.rsplit("/", 1)[-1].split(",")
                quotes = response if response is not None else [
                    {"Product": {"symbol": ticker, "securityType": "EQ"},
                     "All": {"companyName": "Synthetic company", "nextEarningDate": "12/30/2026"}}
                    for ticker in symbols]
                return {"QuoteResponse": {"QuoteData": quotes}}

            def preview_order(self, *args):
                raise AssertionError("No previews allowed")

            def place_order(self, *args):
                raise AssertionError("No orders allowed")

        return ReadOnlyClient()

    def test_one_readonly_batch_and_upcoming_priority(self):
        client = self.client()
        result, state = refresh_broker_earnings(self.snapshot, client, now=self.NOW, batch_size=1)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0], ("/v1/market/quote/ABC", {"detailFlag": "ALL", "requireEarningsDate": "true"}))
        self.assertEqual(state["cursor"], 1)
        self.assertEqual(state["total"], 3)
        row = next(row for row in result["earnings"] if row["ticker"] == "ABC")
        self.assertEqual(row["earnings_date"], "2026-12-30")
        self.assertEqual(row["source"], "E*TRADE automatic")
        self.assertFalse(row["confirmed"])
        self.assertFalse(row["needs_review"])
        self.assertEqual(result["sheet_earnings"], self.snapshot["earnings"])
        self.assertEqual(self.snapshot["earnings"][0]["earnings_date"], "2026-12-18")

    def test_rerun_and_force_never_bypass_sixty_second_throttle(self):
        client = self.client()
        _, state = refresh_broker_earnings(self.snapshot, client, now=self.NOW, batch_size=1)
        _, state = refresh_broker_earnings(self.snapshot, client, state, now=self.NOW + timedelta(seconds=59), batch_size=1)
        self.assertEqual(len(client.calls), 1)
        _, state = refresh_broker_earnings(self.snapshot, client, state, now=self.NOW + timedelta(seconds=59), force=True, batch_size=1)
        self.assertEqual(len(client.calls), 1)
        _, state = refresh_broker_earnings(self.snapshot, client, state, now=self.NOW + timedelta(seconds=60), batch_size=1)
        self.assertEqual(len(client.calls), 2)

    def test_batch_is_capped_at_25_even_with_larger_requested_size(self):
        self.snapshot["tickers"] = [f"S{x}" for x in range(60)]
        client = self.client()
        _, state = refresh_broker_earnings(self.snapshot, client, now=self.NOW, batch_size=1000)
        self.assertEqual(state["cursor"], 25)
        self.assertEqual(len(client.calls[0][0].rsplit("/", 1)[-1].split(",")), 25)

    def test_missing_date_keeps_sheet_date_visible_for_review(self):
        client = self.client(response=[{"Product": {"symbol": "ABC", "securityType": "EQ"}, "All": {}}])
        result, state = refresh_broker_earnings(self.snapshot, client, now=self.NOW, batch_size=1)
        row = next(row for row in result["earnings"] if row["ticker"] == "ABC")
        self.assertEqual(row["earnings_date"], "2026-12-18")
        self.assertEqual(row["status"], "DATE_RETAINED_NEEDS_REVIEW")
        self.assertTrue(row["needs_review"])
        self.assertEqual(row["broker_refresh_status"], "NO_DATE")
        self.assertEqual(row["last_pulled"], "2026-12-14 ET")
        self.assertEqual(state["cursor"], 1)

    def test_duplicate_wrong_type_wrong_symbol_invalid_past_dates_rejected(self):
        correct = {"Product": {"symbol": "ABC", "securityType": "EQ"}, "All": {"nextEarningDate": "12/30/2026"}}
        variants = [[correct, correct], [{**correct, "Product": {"symbol": "ABC", "securityType": "OPTN"}}],
                    [{**correct, "Product": {"symbol": "ABCD", "securityType": "EQ"}}],
                    [{**correct, "All": {"nextEarningDate": "02/30/2027"}}],
                    [{**correct, "All": {"nextEarningDate": "2026-12-30"}}],
                    [{**correct, "All": {"nextEarningDate": "12/14/2026"}}]]
        for quotes in variants:
            with self.subTest(quotes=quotes):
                result, state = refresh_broker_earnings(self.snapshot, self.client(quotes), now=self.NOW, batch_size=1)
                row = next(row for row in result["earnings"] if row["ticker"] == "ABC")
                self.assertEqual(row["earnings_date"], "2026-12-18")
                self.assertTrue(row["needs_review"])
                self.assertIn("ABC", state["failed"])

    def test_request_error_backoff_advances_other_symbols_then_one_retry(self):
        client = self.client(failing=True)
        _, state = refresh_broker_earnings(self.snapshot, client, now=self.NOW, batch_size=1)
        self.assertEqual(state["cursor"], 1)
        _, state = refresh_broker_earnings(self.snapshot, client, state, now=self.NOW + timedelta(seconds=60), batch_size=1)
        self.assertEqual(len(client.calls), 1)
        for offset in (120, 360, 840, 1740, 2640):
            result, state = refresh_broker_earnings(self.snapshot, client, state, now=self.NOW + timedelta(seconds=offset), batch_size=1)
        self.assertEqual(len(client.calls), 6)
        self.assertEqual(state["phase"], "complete")
        self.assertEqual(state["cursor"], 3)
        self.assertEqual(state["retry_cursor"], 3)
        self.assertEqual(len(state["failed"]), 3)
        self.assertNotIn("internal-secret", str(result) + str(state))
        refresh_broker_earnings(self.snapshot, client, state, now=self.NOW + timedelta(seconds=2700))
        self.assertEqual(len(client.calls), 6)

    def test_failure_retry_can_recover_and_complete(self):
        client = self.client(response=[])
        _, state = refresh_broker_earnings(self.snapshot, client, now=self.NOW)
        self.assertEqual(state["phase"], "retry")
        recovered = self.client()
        result, state = refresh_broker_earnings(self.snapshot, recovered, state, now=self.NOW + timedelta(seconds=60))
        self.assertEqual(state["phase"], "complete")
        self.assertEqual(state["failed"], {})
        self.assertEqual(state["last_full_success"], (self.NOW + timedelta(seconds=60)).timestamp())
        self.assertEqual(len(recovered.calls), 1)

    def test_completed_scan_restarts_at_six_hours_and_overrides_survive_sheet_reads(self):
        client = self.client()
        result, state = refresh_broker_earnings(self.snapshot, client, now=self.NOW)
        self.assertEqual(state["phase"], "complete")
        result, same = refresh_broker_earnings(self.snapshot, client, state, now=self.NOW + timedelta(hours=5))
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(result["earnings"][0]["earnings_date"], "2026-12-30")
        self.assertEqual(state, same)
        _, state = refresh_broker_earnings(self.snapshot, client, state, now=self.NOW + timedelta(hours=6))
        self.assertEqual(len(client.calls), 2)

    def test_failed_new_pass_keeps_prior_success_and_original_sheet_provenance(self):
        client = self.client()
        result, state = refresh_broker_earnings(self.snapshot, client, now=self.NOW)
        result, state = refresh_broker_earnings(result, self.client(response=[]), state, now=self.NOW + timedelta(hours=6))
        row = next(row for row in result["earnings"] if row["ticker"] == "ABC")
        self.assertEqual(row["earnings_date"], "2026-12-30")
        self.assertTrue(row["needs_review"])
        self.assertEqual(result["sheet_earnings"][0]["earnings_date"], "2026-12-18")

    def test_invalid_symbols_never_sent_and_new_symbol_universe_waits_for_next_pass(self):
        self.snapshot["tickers"].extend(["BAD/ROW", "=INJECTION", "ABC"])
        client = self.client()
        _, state = refresh_broker_earnings(self.snapshot, client, now=self.NOW)
        self.assertEqual(state["total"], 3)
        self.assertEqual(len(state["invalid_symbols"]), 2)
        self.assertEqual(len(state["errors"]), 2)
        self.assertNotIn("BAD", client.calls[0][0])
        self.assertNotIn("INJECTION", client.calls[0][0])
        self.assertIsNone(state["last_full_success"])

    def test_no_client_does_not_make_an_attempt(self):
        _, state = refresh_broker_earnings(self.snapshot, None, now=self.NOW)
        self.assertIsNone(state["last_attempt"])
        self.assertEqual(state["cursor"], 0)

    def test_singleton_closing_quote_can_supply_unconfirmed_provider_date(self):
        quote = {"Product": {"symbol": "ABC", "securityType": "EQ"}, "quoteStatus": "CLOSING",
                 "All": {"nextEarningDate": "12/30/2026", "companyName": "Synthetic"}}
        result, state = refresh_broker_earnings(self.snapshot, self.client(quote), now=self.NOW, batch_size=1)
        row = next(row for row in result["earnings"] if row["ticker"] == "ABC")
        self.assertEqual(row["original_status"], "DATE_AVAILABLE")
        self.assertFalse(row["confirmed"])
        self.assertEqual(row["timing"], "Unknown")
        self.assertEqual(state["failed"], {})


class CalendarScanJobTests(unittest.TestCase):
    NOW = datetime(2026, 12, 15, 15, tzinfo=timezone.utc)
    EVENT = date(2026, 12, 22)

    def events(self, tickers=("ABC", "XYZ"), event=None):
        return [{"ticker": ticker, "earnings_date": event or self.EVENT} for ticker in tickers]

    def client(self, *, failing=False, no_expiries=False, oi=100, broker_event="12/22/2026", duplicate_quote=False):
        clock = self.NOW
        class ScanClient:
            def __init__(self):
                self.calls = []

            def quote_payload(self, symbol):
                raw = {"Product": {"symbol": symbol, "securityType": "EQ"}, "quoteStatus": "CLOSING",
                       "All": {"lastTrade": 100, "nextEarningDate": broker_event}}
                return {"QuoteResponse": {"QuoteData": [raw, raw] if duplicate_quote else [raw]}}

            def _get(self, path, params):
                self.calls.append(("quote", path, params))
                if failing:
                    raise OSError("private-transport-secret")
                return self.quote_payload(path.rsplit("/", 1)[-1])

            def get_quote(self, symbol):
                self.calls.append(("fallback_quote", symbol))
                return self.quote_payload(symbol)

            def get_option_expirations(self, symbol):
                self.calls.append(("expirations", symbol))
                values = [] if no_expiries else [date(2026, 12, 22), date(2026, 12, 24), date(2027, 1, 1), date(2027, 1, 8), date(2027, 1, 15)]
                return {"OptionExpireDateResponse": {"ExpirationDate": [{"year": d.year, "month": d.month, "day": d.day} for d in values]}}

            def get_option_chain(self, symbol, year, month, day, no_of_strikes=None, chain_type=None):
                self.calls.append(("chain", symbol, date(year, month, day), no_of_strikes, chain_type))
                expiry = date(year, month, day)
                bid, ask = (4, 4.2) if expiry == date(2026, 12, 24) else (5.2, 5.4)
                pair = {}
                for side in ("CALL", "PUT"):
                    pair[side.title()] = dict(strikePrice=100, bid=bid, ask=ask,
                        osiKey=f"{symbol}{expiry:%y%m%d}{side[0]}00100000", optionRootSymbol=symbol,
                        optionCategory="STANDARD", adjustedFlag=False, optionMultiplier=100,
                        openInterest=oi, volume=12, quoteType="DELAYED",
                        timeStamp=int(clock.timestamp() * 1000),
                        OptionGreeks=dict(iv=.4, delta=.5 if side == "CALL" else -.5,
                                          gamma=.02, theta=-.1, vega=.2, rho=.01))
                return {"OptionChainResponse": {"SelectedED": {"year": year, "month": month, "day": day},
                                                "OptionPair": [pair], "quoteType": "DELAYED"}}

            def preview_order(self, *args):
                raise AssertionError("Scanner must never preview")

            def place_order(self, *args):
                raise AssertionError("Scanner must never trade")

            def list_accounts(self, *args):
                raise AssertionError("Scanner must never read account data")

        return ScanClient()

    def test_auto_scans_one_ticker_both_types_and_actual_two_expirations(self):
        client, touches = self.client(), []
        job = refresh_calendar_scans(self.events(), client, now=self.NOW, touch_session=lambda: touches.append(1))
        self.assertEqual((job["done"], job["total"]), (1, 2))
        self.assertEqual(job["progress"]["fraction"], .5)
        self.assertEqual(set(job["records"]), {"ABC"})
        record = job["records"]["ABC"]
        self.assertEqual(record["status"], "QUALIFIED")
        self.assertEqual(record["short_expiry"], date(2026, 12, 24))
        self.assertEqual(record["long_expiry"], date(2027, 1, 8))
        self.assertEqual(job["checked_by_type"], {"CALL": 1, "PUT": 1})
        self.assertEqual({row["call_put"] for row in job["candidates"]}, {"CALL", "PUT"})
        self.assertEqual({row["symbol"] for row in job["candidates"]}, {"ABC"})
        self.assertTrue(all(row["earnings_date"] == self.EVENT for row in job["candidates"]))
        self.assertTrue(all(not row["order_eligible"] for row in job["candidates"]))
        self.assertEqual([c[4] for c in client.calls if c[0] == "chain"], ["CALLPUT", "CALLPUT"])
        self.assertEqual(len(touches), 4)

    def test_clock_throttle_and_manual_force_step(self):
        client = self.client()
        job = refresh_calendar_scans(self.events(), client, now=self.NOW)
        original = copy.deepcopy(job)
        again = refresh_calendar_scans(self.events(), client, job, now=self.NOW + timedelta(seconds=59))
        self.assertEqual(len(client.calls), 4)
        self.assertEqual(again["records"], original["records"])
        job = refresh_calendar_scans(self.events(), client, job, now=self.NOW + timedelta(seconds=59), force=True)
        self.assertEqual(len(client.calls), 8)
        self.assertEqual(job["phase"], "COMPLETE")
        self.assertEqual(job["checked_by_type"], {"CALL": 2, "PUT": 2})
        self.assertEqual(original["done"], 1)

    def test_normal_next_tick_advances_one_and_six_hour_recheck_marks_old_results_stale(self):
        client = self.client()
        job = refresh_calendar_scans(self.events(), client, now=self.NOW)
        job = refresh_calendar_scans(self.events(), client, job, now=self.NOW + timedelta(seconds=60))
        complete_at = self.NOW + timedelta(seconds=60)
        job = refresh_calendar_scans(self.events(), client, job, now=complete_at + timedelta(hours=5))
        self.assertEqual(len(client.calls), 8)
        job = refresh_calendar_scans(self.events(), client, job, now=complete_at + timedelta(hours=6))
        self.assertEqual(len(client.calls), 12)
        self.assertEqual(job["done"], 1)
        self.assertTrue(job["records"]["XYZ"]["stale"])
        self.assertEqual({row["symbol"] for row in job["candidates"]}, {"ABC"})

    def test_added_event_preserves_completed_records_removed_event_drops_results(self):
        client = self.client()
        job = refresh_calendar_scans(self.events(("ABC",)), client, now=self.NOW)
        original = copy.deepcopy(job["records"]["ABC"])
        added = refresh_calendar_scans(self.events(), client, job, now=self.NOW + timedelta(seconds=20), advance=False)
        self.assertEqual(added["records"]["ABC"], original)
        self.assertEqual(added["queue"], ["XYZ"])
        self.assertEqual((added["done"], added["total"]), (1, 2))
        removed = refresh_calendar_scans(self.events(("XYZ",)), client, added, now=self.NOW + timedelta(seconds=30), advance=False)
        self.assertEqual(removed["records"], {})
        self.assertEqual(removed["candidates"], [])
        self.assertEqual(len(client.calls), 4)

    def test_changed_date_and_paused_scope_changes_drop_old_results_without_reads(self):
        client = self.client()
        job = refresh_calendar_scans(self.events(("ABC",)), client, now=self.NOW, session_key="one")
        changed = refresh_calendar_scans(self.events(("ABC",), date(2026, 12, 23)), client, job,
                                          now=self.NOW, session_key="one", advance=False)
        self.assertEqual(changed["candidates"], [])
        self.assertEqual(changed["records"], {})
        filters = refresh_calendar_scans(self.events(("ABC",)), client, job, now=self.NOW,
                                          session_key="one", max_distance_pct=5, advance=False)
        self.assertEqual(filters["records"], {})
        session = refresh_calendar_scans(self.events(("ABC",)), client, job, now=self.NOW,
                                          session_key="two", advance=False)
        self.assertEqual(session["records"], {})
        self.assertEqual(len(client.calls), 4)

    def test_failures_and_no_expirations_are_completed_review_records_not_empty_success(self):
        for client, status in ((self.client(failing=True), "DATA_ERROR"),
                               (self.client(no_expiries=True), "NO_EXPIRATIONS"),
                               (self.client(duplicate_quote=True), "DATA_ERROR")):
            with self.subTest(status=status):
                job = refresh_calendar_scans(self.events(("ABC",)), client, now=self.NOW)
                self.assertEqual(job["records"]["ABC"]["status"], status)
                self.assertEqual(job["phase"], "COMPLETE")
                self.assertIn("ABC", job["errors"])
                self.assertNotIn("private-transport-secret", str(job))
                count = len(client.calls)
                job = refresh_calendar_scans(self.events(("ABC",)), client, job, now=self.NOW + timedelta(minutes=5))
                self.assertEqual(len(client.calls), count)

    def test_zero_qualifying_preserves_checked_put_call_counts_and_rejections(self):
        job = refresh_calendar_scans(self.events(("ABC",)), self.client(oi=1), now=self.NOW)
        record = job["records"]["ABC"]
        self.assertEqual(record["status"], "NO_QUALIFYING")
        self.assertEqual(record["checked_by_type"], {"CALL": 1, "PUT": 1})
        self.assertEqual({row["type"] for row in record["rejected"]}, {"CALL", "PUT"})
        self.assertIn("filters", record["error"])

    def test_empty_missing_and_null_chain_data_are_explicitly_unavailable(self):
        for payload in ({}, {"OptionChainResponse": {}}, {"OptionChainResponse": {"OptionPair": []}}, None):
            with self.subTest(payload=payload):
                client = self.client()
                client.get_option_chain = lambda *args, **kwargs: copy.deepcopy(payload)
                job = refresh_calendar_scans(self.events(("ABC",)), client, now=self.NOW)
                record = job["records"]["ABC"]
                self.assertEqual(record["status"], "NO_CHAIN_DATA")
                self.assertEqual(record["checked_by_type"], {"CALL": 0, "PUT": 0})
                self.assertEqual({row["type"] for row in record["rejected"]}, {"CALL", "PUT"})
                self.assertIn("unavailable", record["error"])
                self.assertIn("ABC", job["errors"])
                self.assertEqual(job["candidates"], [])

    def test_single_expiration_missing_retains_other_chain_counts_and_rejections(self):
        for missing in (date(2026, 12, 24), date(2027, 1, 8)):
            with self.subTest(missing=missing):
                client = self.client()
                original = client.get_option_chain
                def missing_chain(symbol, year, month, day, **kwargs):
                    return {} if date(year, month, day) == missing else original(symbol, year, month, day, **kwargs)
                client.get_option_chain = missing_chain
                job = refresh_calendar_scans(self.events(("ABC",)), client, now=self.NOW)
                record = job["records"]["ABC"]
                self.assertEqual(record["status"], "NO_CHAIN_DATA")
                self.assertEqual(record["checked_by_type"], {"CALL": 1, "PUT": 1})
                self.assertEqual({row["type"] for row in record["rejected"]}, {"CALL", "PUT"})
                self.assertIn(missing.isoformat(), record["error"])
                self.assertEqual(job["candidates"], [])

    def test_only_one_option_type_with_both_dates_remains_a_valid_scan(self):
        for retained in ("Call", "Put"):
            with self.subTest(retained=retained):
                client = self.client()
                original = client.get_option_chain
                def one_type_chain(*args, **kwargs):
                    payload = original(*args, **kwargs)
                    for pair in payload["OptionChainResponse"]["OptionPair"]:
                        for side in ("Call", "Put"):
                            if side != retained:
                                pair.pop(side, None)
                    return payload
                client.get_option_chain = one_type_chain
                job = refresh_calendar_scans(self.events(("ABC",)), client, now=self.NOW)
                record = job["records"]["ABC"]
                self.assertEqual(record["status"], "QUALIFIED")
                self.assertEqual({row["call_put"] for row in job["candidates"]}, {retained.upper()})
                self.assertEqual(record["checked_by_type"][retained.upper()], 1)
                self.assertEqual(record["checked_by_type"]["PUT" if retained == "Call" else "CALL"], 0)

    def test_new_broker_event_uses_effective_date_and_remains_unconfirmed(self):
        job = refresh_calendar_scans(self.events(("ABC",)), self.client(broker_event="12/23/2026"), now=self.NOW)
        record = job["records"]["ABC"]
        self.assertEqual(record["input_earnings_date"], "2026-12-22")
        self.assertEqual(record["effective_earnings_date"], "2026-12-23")
        self.assertFalse(record["confirmed"])
        self.assertTrue(any("changed" in warning for warning in record["warnings"]))
        self.assertTrue(all(candidate["earnings_date"] == date(2026, 12, 23) for candidate in job["candidates"]))

    def test_today_past_invalid_and_conflicting_events_do_not_contact_broker(self):
        client = self.client()
        events = [{"ticker": "ABC", "earnings_date": self.NOW.date()},
                  {"ticker": "XYZ", "earnings_date": "bad-date"},
                  {"ticker": "IN/VALID", "earnings_date": self.EVENT},
                  {"ticker": "CF", "earnings_date": self.EVENT},
                  {"ticker": "CF", "earnings_date": self.EVENT + timedelta(days=1)}]
        job = refresh_calendar_scans(events, client, now=self.NOW)
        self.assertEqual(client.calls, [])
        self.assertEqual(job["candidates"], [])
        self.assertEqual({record["status"] for record in job["records"].values()}, {"INVALID_EVENT"})
        corrected = refresh_calendar_scans(self.events(("CF",), self.EVENT + timedelta(days=1)), client, job,
                                            now=self.NOW + timedelta(seconds=60))
        self.assertEqual(corrected["records"]["CF"]["status"], "QUALIFIED")

    def test_new_broker_same_day_event_blocks_chains(self):
        client = self.client(broker_event="12/15/2026")
        job = refresh_calendar_scans(self.events(("ABC",)), client, now=self.NOW)
        self.assertEqual(job["records"]["ABC"]["status"], "INVALID_EVENT")
        self.assertEqual(len(client.calls), 1)
        refresh_calendar_scans(self.events(("ABC",)), client, job, now=self.NOW + timedelta(minutes=1))
        self.assertEqual(len(client.calls), 1)

    def test_get_quote_fallback_and_no_client_or_paused_no_network(self):
        client = self.client()
        client._get = None
        job = refresh_calendar_scans(self.events(("ABC",)), client, now=self.NOW)
        self.assertEqual(job["records"]["ABC"]["status"], "QUALIFIED")
        self.assertEqual(client.calls[0][0], "fallback_quote")
        paused = refresh_calendar_scans(self.events(), client, now=self.NOW, advance=False)
        self.assertEqual(paused["done"], 0)
        offline = refresh_calendar_scans(self.events(), None, now=self.NOW)
        self.assertEqual(offline["phase"], "WAITING_CONNECTION")
        self.assertEqual(offline["done"], 0)

    def test_nan_and_infinite_filter_values_are_rejected_before_reads(self):
        client = self.client()
        for values in ({"max_distance_pct": float("nan")}, {"max_width_pct": float("inf")},
                       {"min_open_interest": -1}, {"max_debit_dollars": 0}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                refresh_calendar_scans(self.events(), client, now=self.NOW, **values)
        self.assertEqual(client.calls, [])


if __name__ == "__main__":
    unittest.main()
