"""P.O.P Lab's complete stock/ETF universes use dated public membership data."""

from __future__ import annotations

import copy
from datetime import date, datetime
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from src import pop_lab_universe as universe


class PopLabUniverseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = Path(universe.__file__).with_name("data").joinpath("pop_lab_sp500.json").read_text()
        cls.payload = json.loads(cls.raw)

    def test_complete_constituents_and_class_shares_are_not_truncated(self):
        symbols = universe.sp500_symbols()
        self.assertEqual(len(symbols), 503)
        self.assertEqual(len(set(symbols)), len(symbols))
        self.assertEqual(set(symbols), {member["symbol"] for member in self.payload["members"]})
        self.assertTrue({"AAPL", "MSFT", "AMZN", "NVDA", "META", "TSLA", "JPM", "XOM", "UNH",
                         "GOOG", "GOOGL", "FOX", "FOXA", "NWS", "NWSA", "BRK-B", "BF-B"} <= set(symbols))
        self.assertNotIn("BRK.B", symbols)
        self.assertNotIn("-", symbols)
        self.assertNotIn("2602335D", symbols)  # Non-tradable contingent-value right in SPY holdings.

    def test_source_aliases_and_500_unique_companies_are_preserved(self):
        members = {member["symbol"]: member for member in self.payload["members"]}
        self.assertEqual(members["BRK-B"]["source_symbol"], "BRK.B")
        self.assertEqual(members["BF-B"]["source_symbol"], "BF.B")
        self.assertEqual(len({member["cik"] for member in members.values()}), 500)
        self.assertEqual(members["GOOG"]["cik"], members["GOOGL"]["cik"])
        self.assertEqual(members["FOX"]["cik"], members["FOXA"]["cik"])
        self.assertEqual(members["NWS"]["cik"], members["NWSA"]["cik"])

    def test_combined_universe_keeps_every_stock_and_major_etf(self):
        watchlists = universe.universe_watchlists()
        stocks = watchlists[universe.SP500_WATCHLIST_NAME]
        etfs = watchlists[universe.ETF_WATCHLIST_NAME]
        combined = watchlists[universe.COMBINED_WATCHLIST_NAME]
        self.assertEqual(len(etfs), 47)
        self.assertEqual(len(combined), 550)
        self.assertEqual(set(combined), set(stocks) | set(etfs))
        self.assertEqual(len(combined), len(set(combined)))
        self.assertTrue({"SPY", "QQQ", "IWM", "DIA", "SMH", "XLE", "XLF", "TLT", "HYG", "GLD"} <= set(etfs))
        self.assertTrue({"TQQQ", "SQQQ", "UPRO", "SPXU", "UVXY"}.isdisjoint(etfs))

    def test_user_edits_do_not_mutate_bundled_defaults_or_provenance(self):
        watchlists = universe.universe_watchlists()
        watchlists[universe.SP500_WATCHLIST_NAME].clear()
        watchlists[universe.COMBINED_WATCHLIST_NAME].append("FAKE")
        meta = universe.universe_metadata()
        meta["company_count"] = 1
        restored = universe.universe_watchlists()
        self.assertEqual(len(restored[universe.SP500_WATCHLIST_NAME]), 503)
        self.assertNotIn("FAKE", restored[universe.COMBINED_WATCHLIST_NAME])
        self.assertEqual(universe.universe_metadata()["company_count"], 500)

    def test_provenance_is_dated_and_does_not_claim_live_membership(self):
        meta = universe.universe_metadata()
        self.assertEqual(meta["source_as_of"], "2026-12-14")
        self.assertLessEqual(date.fromisoformat(meta["source_as_of"]),
                             datetime.fromisoformat(meta["retrieved_at"]).date())
        self.assertEqual(meta["source_url"],
                         "https://www.ssga.com/library-content/products/fund-data/etfs/us/holdings-daily-us-en-spy.xlsx")
        self.assertRegex(meta["source_sha256"], r"^[a-f0-9]{64}$")
        self.assertEqual(meta["company_count"], 500)
        self.assertEqual(meta["constituent_count"], 503)
        self.assertEqual(meta["etf_count"], 47)
        self.assertEqual(meta["combined_count"], 550)
        self.assertIn("not a live constituent feed", meta["membership_mode"])

    def test_symbol_normalization_retains_class_identity(self):
        for original, expected in ((" brk.b ", "BRK-B"), ("bf.b", "BF-B"),
                                   ("BRK-B", "BRK-B"), ("spy", "SPY"), ("GOOGL", "GOOGL")):
            self.assertEqual(universe.normalize_symbol(original), expected)
        for invalid in (None, True, 5, "", "-", "BAD!", "AA/BB", "ABC DEF"):
            self.assertEqual(universe.normalize_symbol(invalid), "")

    def test_partial_or_corrupt_source_does_not_become_a_small_valid_universe(self):
        with self.assertRaisesRegex(ValueError, "valid JSON"):
            universe.parse_sp500_snapshot("{broken")
        invalid = copy.deepcopy(self.payload)
        invalid["members"] = invalid["members"][:60]
        invalid["constituent_count"] = 60
        with self.assertRaisesRegex(ValueError, "incomplete"):
            universe.parse_sp500_snapshot(json.dumps(invalid))
        invalid = copy.deepcopy(self.payload)
        invalid["members"][-1] = invalid["members"][0]
        with self.assertRaisesRegex(ValueError, "duplicate"):
            universe.parse_sp500_snapshot(json.dumps(invalid))

    def test_bad_identity_counts_dates_and_provenance_fail_explicitly(self):
        cases = (
            ("member", "invalid member identity"), ("count", "counts disagree"),
            ("source", "provenance"), ("date", "dates are inconsistent"),
            ("timezone", "dates are inconsistent"), ("schema", "unsupported schema"),
        )
        for kind, message in cases:
            payload = copy.deepcopy(self.payload)
            if kind == "member":
                payload["members"][0]["symbol"] = "DIFFERENT"
            elif kind == "count":
                payload["company_count"] = 499
            elif kind == "source":
                payload["source_sha256"] = "not verified"
            elif kind == "date":
                payload["source_as_of"] = "2099-01-01"
            elif kind == "timezone":
                payload["retrieved_at"] = "2026-12-16T00:00:00"
            elif kind == "schema":
                payload["schema_version"] = 2
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, message):
                universe.parse_sp500_snapshot(json.dumps(payload))

    def test_missing_snapshot_is_explicit_and_never_returns_empty_stock_list(self):
        universe._bundled_snapshot.cache_clear()
        self.addCleanup(universe._bundled_snapshot.cache_clear)
        with patch.object(universe, "_SNAPSHOT_PATH") as path:
            path.read_text.side_effect = OSError("source unavailable")
            with self.assertRaisesRegex(ValueError, "could not be loaded"):
                universe.sp500_symbols()


if __name__ == "__main__":
    unittest.main()
