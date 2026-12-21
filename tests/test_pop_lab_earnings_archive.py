"""Free EOD scope, exact identities, per-unit prices and bounded provenance."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import unittest

from src.pop_lab_earnings_archive import ArchiveError, FreeOptionsArchiveSession, IV_DEFINITION


NOW = datetime(2026, 12, 17, 4, tzinfo=timezone.utc)
PRICES = [{"symbol": "AAPL", "date": day, "close": spot, "adjustment": "raw", "source": "Observed nominal price fixture"}
          for day, spot in (("2026-11-02", 338.32), ("2026-11-03", 330.0))]


class Response:
    def __init__(self, body, status=200):
        self.body = json.dumps(body, allow_nan=True).encode()
        self.status_code, self.closed = status, False

    def iter_content(self, chunk_size):
        for start in range(0, len(self.body), 127):
            yield self.body[start:start+127]

    def close(self):
        self.closed = True


class PublicSource:
    """Synthetic provider-shaped fixture; numeric IV/prices are not new live evidence."""
    def __init__(self):
        self.calls = []
        self.rows_hook = lambda rows: rows
        self.availability = {"AAPL": ["2026-11-02", "2026-11-03"]}
        self.status = 200

    def get(self, url, *, params, **kwargs):
        self.calls.append((url, deepcopy(params), deepcopy(kwargs)))
        if params.get("list") == "date":
            return Response(self.availability, self.status)
        if params.get("list") == "expiration":
            return Response({"call": ["2026-11-06", "2026-12-04", "2027-01-15"],
                             "put": ["2026-12-04", "2026-11-06"]})
        rows = []
        expiry = params["expiration"]
        date = params["date"]
        for kind, iv in (("call", .301006 if date.endswith("02") else .233295),
                         ("put", .296121 if date.endswith("02") else .239789)):
            rows.append({"osi-key": "AAPL--"+expiry[2:].replace("-", "")+kind[0].upper()+"00340000",
                "ticker": "AAPL", "date": date, "expiration": expiry, "type": kind, "strike": 340,
                "bid": 11.6 if date.endswith("02") else 5.85,
                "ask": 12.25 if date.endswith("02") else 6.35,
                "bid_size": 1, "ask_size": 10, "volume": 586, "open_interest": 73, "implied_volatility": iv})
        return Response([{"warning": "Only sixteen near-money strikes are returned."}, *self.rows_hook(rows)])


class ArchiveTests(unittest.TestCase):
    def client(self, source=None, **kwargs):
        return FreeOptionsArchiveSession("AAPL", session=source or PublicSource(), now=NOW, prices=PRICES, **kwargs)

    def test_exact_entry_exit_contracts_use_provider_identity_and_per_unit_prices(self):
        source = PublicSource(); client = self.client(source)
        entry = client.chain("2026-11-02")
        exit = client.chain("2026-11-03", expiration=entry["expiration"])
        self.assertEqual(entry["expiration"], "2026-12-04")
        self.assertEqual({q["contract_id"] for q in entry["quotes"]}, {q["contract_id"] for q in exit["quotes"]})
        for quote in entry["quotes"]:
            self.assertEqual((quote["multiplier"], quote["adjustment"], quote["quote_time"]), (1, "quote_unit", None))
            self.assertIn("unverified", quote["unit_basis"])
            self.assertEqual(quote["date"], "2026-11-02")
        self.assertEqual(entry["spot"], 338.32)
        self.assertTrue(any("sixteen" in value for value in entry["warnings"]))
        self.assertEqual(len(source.calls), 5)  # One availability + two expiry/chain pairs.
        self.assertTrue(all(call[0] == "https://api.onclickmedia.com/options/" for call in source.calls))
        self.assertFalse(any("strike" in call[1] for call in source.calls))

    def test_original_response_receipts_are_hashed_and_cache_reuse_is_zero_io(self):
        source = PublicSource(); client = self.client(source)
        first = client.chain("2026-11-02")
        reads = len(source.calls)
        first["quotes"][0]["ask"] = 999
        restored = client.chain("2026-11-02")
        self.assertEqual(len(source.calls), reads)
        self.assertNotEqual(restored["quotes"][0]["ask"], 999)
        for receipt in client.receipts:
            self.assertEqual(receipt["sha256"], hashlib.sha256(receipt["content"].encode()).hexdigest())
            self.assertEqual(receipt["read_completed_at"], NOW.isoformat())
            self.assertNotIn("key=", receipt["url"])
            self.assertNotIn("cookie", json.dumps(receipt).lower())
        self.assertTrue(all(c[2]["timeout"] == (5, 12) and c[2]["allow_redirects"] is False for c in source.calls))

    def test_paired_iv_preserves_definition_decimal_units_and_missing_sessions(self):
        source = PublicSource(); client = self.client(source)
        history = client.historical_iv(["2026-11-02", "2026-11-03", "2026-01-01"])
        self.assertEqual(len(history["iv"]), 2)
        self.assertAlmostEqual(history["iv"][0]["iv"], (.301006+.296121)/2)
        self.assertTrue(all(row["definition"] == IV_DEFINITION for row in history["iv"]))
        self.assertTrue(any("2026-01-01" in error for error in history["errors"]))
        self.assertEqual(len(source.calls), 5)
        reads = len(source.calls)
        self.assertEqual(client.historical_iv(["2026-11-02"])["iv"], history["iv"][:1])
        self.assertEqual(reads, len(source.calls))

    def test_wrong_symbol_date_osi_crossed_nonfinite_and_conflicting_rows_are_excluded(self):
        source = PublicSource()
        def rows_hook(rows):
            good = rows[0]
            return [*rows, {**good, "ticker": "MSFT"}, {**good, "date": "2026-11-03"},
                {**good, "osi-key": "AAPL--261204P00340000"}, {**good, "bid": 99},
                {**good, "ask": float("inf")}, {**good, "ask": 12.24}]
        source.rows_hook = rows_hook
        chain = self.client(source).chain("2026-11-02")
        self.assertEqual([q["kind"] for q in chain["quotes"]], ["PUT"])
        self.assertTrue(chain["gaps"])

    def test_missing_provider_osi_is_a_labelled_request_tuple_not_a_fabricated_osi(self):
        source = PublicSource()
        def strip(rows):
            for row in rows:
                row.pop("osi-key")
            return rows
        source.rows_hook = strip
        quote = self.client(source).chain("2026-11-02")["quotes"][0]
        self.assertIn("not an OSI", quote["contract_id_basis"])
        self.assertTrue(quote["contract_id"].startswith("OnclickMedia:AAPL:"))

    def test_different_identifiers_for_same_contract_terms_are_ambiguous(self):
        source = PublicSource()
        def duplicate(rows):
            variant = {**rows[0], "bid": 11.7}
            variant.pop("osi-key")
            return [*rows, variant]
        source.rows_hook = duplicate
        chain = self.client(source).chain("2026-11-02")
        self.assertEqual([row["kind"] for row in chain["quotes"]], ["PUT"])
        self.assertTrue(any("conflicting" in gap for gap in chain["gaps"]))

    def test_underlying_date_adjustment_and_moneyness_cannot_be_inferred(self):
        for replacement in ({"date": "2026-11-03", "close": 338, "adjustment": "raw", "source": "Observed"}, 338):
            with self.assertRaises(ArchiveError):
                self.client().chain("2026-11-02", underlying_price=replacement)
        client = FreeOptionsArchiveSession("AAPL", session=PublicSource(), now=NOW,
            prices=[{**PRICES[0], "adjustment": "split_adjusted"}])
        self.assertFalse(client.historical_iv(["2026-11-02"])["iv"])
        client = FreeOptionsArchiveSession("AAPL", session=PublicSource(), now=NOW,
            prices=[{**PRICES[0], "close": 33.8}])
        history = client.historical_iv(["2026-11-02"])
        self.assertFalse(history["iv"])
        self.assertTrue(any("adjustment/ATM" in error for error in history["errors"]))
        client = FreeOptionsArchiveSession("AAPL", session=PublicSource(), now=NOW,
            prices=[PRICES[0], {**PRICES[0], "close": 330, "source": "Conflicting provider"}])
        self.assertFalse(client.historical_iv(["2026-11-02"])["iv"])

    def test_explicit_exit_expiry_never_rolls_and_date_budget_is_finite(self):
        source = PublicSource(); client = self.client(source, max_dates=1)
        with self.assertRaises(ArchiveError):
            client.chain("2026-11-02", expiration="2026-12-11")
        self.assertFalse(any(call[1].get("output") for call in source.calls))
        with self.assertRaises(ArchiveError):
            client.chain("2026-11-03")
        with self.assertRaises(ArchiveError):
            self.client().historical_iv(["2026-01-"+str(n).zfill(2) for n in range(1, 32)]+
                                        ["2026-02-"+str(n).zfill(2) for n in range(1, 12)])

    def test_entry_expiration_is_chosen_after_planned_exit_using_entry_inventory_only(self):
        source = PublicSource(); client = self.client(source)
        short = client.chain("2026-11-02", target_dte=1)
        held = client.chain("2026-11-02", target_dte=1, after_date="2026-11-20")
        self.assertEqual(short["expiration"], "2026-11-06")
        self.assertEqual(held["expiration"], "2026-12-04")
        self.assertTrue(all(call[1].get("date", "2026-11-02") == "2026-11-02" for call in source.calls))
        self.assertEqual(len(source.calls), 4)  # Same entry inventory reused; one different expiry chain.

    def test_yahoo_adjusted_spot_requires_checked_history_without_later_splits(self):
        prices = [{**row, "source": "Yahoo public daily chart", "adjustment": "split_adjusted"} for row in PRICES]
        unchecked = FreeOptionsArchiveSession("AAPL", session=PublicSource(), now=NOW, prices=prices)
        self.assertIsNone(unchecked.chain("2026-11-02")["spot"])
        checked = FreeOptionsArchiveSession("AAPL", session=PublicSource(), now=NOW, prices=prices,
                                          corporate_actions_checked=True, splits=[])
        self.assertEqual(checked.chain("2026-11-02")["spot"], 338.32)
        self.assertIn("no later split", checked.chain("2026-11-02")["underlying_price_basis"])
        later = FreeOptionsArchiveSession("AAPL", session=PublicSource(), now=NOW, prices=prices,
            corporate_actions_checked=True, splits=[{"symbol": "AAPL", "date": "2026-11-03", "ratio": 2}])
        self.assertIsNone(later.chain("2026-11-02")["spot"])
        self.assertEqual(later.chain("2026-11-03")["spot"], 330)
        legacy = [{**row, "source": "Yahoo public daily chart", "adjustment": "raw"} for row in PRICES]
        self.assertIsNone(FreeOptionsArchiveSession("AAPL", session=PublicSource(), now=NOW, prices=legacy).chain("2026-11-02")["spot"])

    def test_aggregate_storage_failure_retains_old_receipts_and_stops_new_reads(self):
        source = PublicSource(); client = self.client(source, max_bytes=180)
        client.available_dates()
        history = client.historical_iv(["2026-11-02", "2026-11-03"])
        self.assertFalse(history["iv"])
        self.assertTrue(any("budget" in error for error in history["errors"]))
        reads = len(source.calls)
        client.historical_iv(["2026-11-02", "2026-11-03"])
        self.assertEqual(len(source.calls), reads)
        self.assertEqual(len(client.receipts), 2)  # Verified availability and expiry inventory remain.
        self.assertLessEqual(client.cache_bytes, 180)

    def test_open_catalog_sessions_do_not_discard_completed_history_or_raw_receipts(self):
        source = PublicSource()
        source.availability = {"AAPL": ["2026-11-03", "2026-12-21", "2026-11-02", "2027-01-04", "2026-11-02"]}
        client = FreeOptionsArchiveSession("AAPL", session=source,
            now=datetime(2026, 12, 21, 6, tzinfo=timezone.utc), prices=PRICES)
        self.assertEqual(client.available_dates(), ("2026-11-02", "2026-11-03"))
        metadata = client.availability_metadata()
        self.assertEqual((metadata["first"], metadata["last"], metadata["sessions"]),
                         ("2026-11-02", "2026-11-03", 2))
        self.assertEqual(metadata["excluded_unclosed_sessions"], ["2026-12-21", "2027-01-04"])
        self.assertEqual(len(metadata["warnings"]), 1)
        history = client.historical_iv(["2026-11-02", "2026-11-03"])
        self.assertEqual(len(history["iv"]), 2)
        self.assertEqual(history["errors"], metadata["warnings"])
        self.assertTrue(history["stale"])
        self.assertEqual(history["availability"], metadata)
        self.assertEqual(len(source.calls), 5)
        receipt = history["raw_sources"][0]
        self.assertEqual(json.loads(receipt["content"]), source.availability)
        self.assertEqual(receipt["sha256"], hashlib.sha256(receipt["content"].encode()).hexdigest())
        reads = len(source.calls)
        self.assertEqual(client.historical_iv(["2026-11-02"])["errors"], metadata["warnings"])
        self.assertEqual(len(source.calls), reads)

    def test_catalog_completion_cutoff_is_exact_new_york_close_in_winter_and_summer(self):
        for month, day, close_hour in ((12, 21, 21), (7, 7, 20)):
            session_day = f"2026-{month:02d}-{day:02d}"
            for second, accepted in ((-1, False), (0, True)):
                with self.subTest(month=month, second=second):
                    source = PublicSource()
                    source.availability = {"AAPL": ["2026-01-02", session_day]}
                    cutoff = datetime(2026, month, day, close_hour, tzinfo=timezone.utc)
                    clock = datetime.fromtimestamp(cutoff.timestamp()+second, timezone.utc)
                    client = FreeOptionsArchiveSession("AAPL", session=source, now=clock)
                    self.assertEqual(session_day in client.available_dates(), accepted)
                    metadata = client.availability_metadata()
                    self.assertEqual(metadata["excluded_unclosed_sessions"], [] if accepted else [session_day])
                    self.assertEqual(bool(metadata["warnings"]), not accepted)
                    self.assertEqual(len(source.calls), 1)

    def test_future_or_open_chain_request_makes_no_read_even_when_catalog_lists_it(self):
        for requested in ("2026-12-21", "2027-01-04"):
            source = PublicSource()
            source.availability = {"AAPL": ["2026-11-02", requested]}
            client = FreeOptionsArchiveSession("AAPL", session=source,
                now=datetime(2026, 12, 21, 6, tzinfo=timezone.utc))
            with self.assertRaisesRegex(ArchiveError, "future or unclosed"):
                client.chain(requested)
            self.assertEqual(source.calls, [])
            self.assertEqual(client.receipts, [])

    def test_future_only_catalog_is_empty_and_cannot_trigger_expiry_or_option_reads(self):
        source = PublicSource()
        source.availability = {"AAPL": ["2026-12-21", "2027-01-04"]}
        client = FreeOptionsArchiveSession("AAPL", session=source,
            now=datetime(2026, 12, 21, 6, tzinfo=timezone.utc))
        history = client.historical_iv(["2026-11-02", "2026-12-21"])
        self.assertEqual(client.available_dates(), ())
        self.assertEqual(history["iv"], [])
        self.assertEqual(history["availability"]["sessions"], 0)
        self.assertEqual(history["availability"]["excluded_unclosed_sessions"], source.availability["AAPL"])
        self.assertTrue(any("Excluded 2" in error for error in history["errors"]))
        self.assertTrue(any("2026-11-02" in error for error in history["errors"]))
        self.assertTrue(any("2026-12-21" in error for error in history["errors"]))
        self.assertEqual(len(source.calls), 1)
        self.assertEqual(source.calls[0][1], {"ticker": "AAPL", "list": "date"})

    def test_malformed_mixed_catalog_still_rejects_every_session(self):
        for invalid in ("2026-11-02T00:00:00Z", "2026-02-30", None):
            with self.subTest(invalid=invalid):
                source = PublicSource()
                source.availability = {"AAPL": ["2026-11-02", invalid, "2027-01-04"]}
                history = self.client(source).historical_iv(["2026-11-02"])
                self.assertFalse(history["iv"])
                self.assertTrue(history["errors"])
                self.assertEqual(len(source.calls), 1)

    def test_wrong_availability_future_rows_and_http_failure_stay_empty(self):
        for availability in ({"MSFT": ["2026-11-02"]}, {"AAPL": ["2027-01-01"]}):
            source = PublicSource(); source.availability = availability
            history = self.client(source).historical_iv(["2026-11-02"])
            self.assertFalse(history["iv"])
            self.assertTrue(history["errors"])
            self.assertEqual(len(source.calls), 1)
        source = PublicSource(); source.status = 503
        history = self.client(source).historical_iv(["2026-11-02", "2026-11-03"])
        self.assertFalse(history["iv"])
        self.assertIn("HTTP 503", history["errors"][0])
        self.assertEqual(len(source.calls), 1)


if __name__ == "__main__":
    unittest.main()
