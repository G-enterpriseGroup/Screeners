"""Synthetic broker responses test P.O.P Lab's read-only quote adapter."""

from datetime import date, datetime, timezone
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.pop_lab_data import load_symbol, normalize_chain, normalize_spot, series_terms, verify_contract


NOW = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)
EXPIRY = date(2026, 12, 18)


def broker_leg(kind="Call", root="XSP", **overrides):
    result = {
        "optionRootSymbol": root, "optionType": kind.upper(), "strikePrice": 710,
        "bid": 1.0, "ask": 1.2, "bidSize": 12, "askSize": 20,
        "volume": 21, "openInterest": 125, "timeStamp": int(NOW.timestamp()),
        "optionCategory": "STANDARD", "adjustedFlag": False,
        "osiKey": "XSP---261218C00710000",
        "OptionGreeks": {"iv": 0.224, "delta": .3, "gamma": .01,
                         "theta": -.02, "vega": .1, "rho": .02, "currentValue": True},
    }
    result.update(overrides)
    return result


def chain(*contracts, status="REALTIME", timestamp=None):
    return {"OptionChainResponse": {
        "quoteType": status, "timeStamp": int((timestamp or NOW).timestamp()),
        "SelectedED": {"year": 2026, "month": 12, "day": 18},
        "OptionPair": list(contracts),
    }}


def quote(price=706.62, status="REALTIME", timestamp=None, security_type="INDX"):
    return {"QuoteResponse": {"QuoteData": [{
        "dateTimeUTC": int((timestamp or NOW).timestamp()), "quoteStatus": status,
        "Product": {"symbol": "XSP", "securityType": security_type},
        "All": {"lastTrade": price, "nextEarningDate": "12/20/2026"},
    }]}}


class POpLabDataTests(unittest.TestCase):
    def test_exact_series_terms_do_not_guess_ambiguous_indexes(self):
        self.assertEqual(series_terms("XSP", EXPIRY)[0:3], ("EUROPEAN", "CASH", 100))
        self.assertEqual(series_terms("XSP", EXPIRY)[3].isoformat(), "2026-12-18T16:00:00-05:00")
        self.assertEqual(series_terms("XND", EXPIRY)[0:3], ("EUROPEAN", "CASH", 100))
        self.assertIsNone(series_terms("XND", EXPIRY)[3])
        self.assertEqual(series_terms("XND", date(2026, 12, 17))[3].hour, 16)
        self.assertEqual(series_terms("MRUT", EXPIRY)[3].hour, 16)
        self.assertEqual(series_terms("SPX", EXPIRY)[3].hour, 9)
        self.assertEqual(series_terms("SPXW", EXPIRY)[3].hour, 16)
        self.assertEqual(series_terms("RUT", date(2026, 12, 17))[0:3], (None, None, None))
        self.assertEqual(series_terms("UNSEEN", EXPIRY)[0:3], (None, None, None))
        self.assertEqual(series_terms("AAPL", EXPIRY, "EQ")[0:3], ("AMERICAN", "PHYSICAL", 100))

    def test_ambiguous_xnd_monthly_cannot_qualify_without_series_settlement(self):
        result = normalize_chain(chain({"Call": broker_leg(root="XND")}), "XND", EXPIRY,
                                 now=NOW, security_type="INDX")
        self.assertEqual(result.options, ())
        self.assertIn("unverified settlement time", result.rejected[0].issues)

    def test_valid_broker_contracts_keep_prices_greeks_and_timestamps(self):
        result = normalize_chain(chain({"Call": broker_leg()}), "XSP", EXPIRY, now=NOW,
                                 security_type="INDX", spot_time=NOW)
        self.assertEqual(len(result.options), 1)
        row = result.options[0]
        self.assertEqual((row.bid, row.ask, row.bid_size, row.ask_size), (1., 1.2, 12, 20))
        self.assertEqual((row.iv, row.delta, row.open_interest, row.volume), (.224, .3, 125, 21))
        self.assertEqual((row.settlement, row.exercise_style, row.settlement_time.hour), ("CASH", "EUROPEAN", 16))
        self.assertEqual(row.quote_time, NOW)
        self.assertFalse(row.issues)
        self.assertEqual((row.to_leg("SELL").action, row.to_leg("SELL").multiplier), ("SELL", 100))

    def test_invalid_contracts_never_pass_incomplete_or_crossed_market(self):
        broken = (broker_leg(bid=2, ask=1), broker_leg(bid=0),
                  broker_leg(OptionGreeks={"delta": 0.3}),
                  broker_leg(optionRootSymbol="MYSTERY", bidSize=0),
                  broker_leg(adjustedFlag=True))
        result = normalize_chain(chain(*(dict(Call=item) for item in broken)), "XSP", EXPIRY,
                                 now=NOW, security_type="INDX")
        self.assertEqual(len(result.options), 0)
        self.assertIn("crossed bid/ask market", result.rejected[0].issues)
        self.assertIn("zero bid", result.rejected[1].issues)
        self.assertIn("missing Greeks", result.rejected[2].issues)
        self.assertIn("unverified contract terms", result.rejected[3].issues)
        self.assertIn("adjusted or nonstandard contract", result.rejected[4].issues)

    def test_explicit_adjustment_style_multiplier_and_settlement_conflicts_reject(self):
        cases = (
            (broker_leg(optionsAdjustedFlag=True), "adjusted or nonstandard contract"),
            (broker_leg(optionMultiplier=10), "contract multiplier conflicts with verified series"),
            (broker_leg(contractSize=10), "contract multiplier conflicts with verified series"),
            (broker_leg(optionStyle="American"), "exercise style conflicts with verified series"),
            (broker_leg(settlementType="PHYSICAL"), "settlement conflicts with verified series"),
        )
        for raw, error in cases:
            with self.subTest(error=error):
                result = normalize_chain(chain({"Call": raw}), "XSP", EXPIRY, now=NOW)
                self.assertIn(error, result.rejected[0].issues)
        missing_adjusted = broker_leg()
        del missing_adjusted["adjustedFlag"]
        result = normalize_chain(chain({"Call": missing_adjusted}), "XSP", EXPIRY, now=NOW)
        self.assertIn("adjustment status unverified", result.rejected[0].issues)

    def test_time_and_source_status_validate_delayed_and_stale(self):
        from datetime import timedelta
        delayed_time = NOW - timedelta(minutes=15)
        row = broker_leg(timeStamp=int(delayed_time.timestamp()))
        valid = normalize_chain(chain({"Call": row}, status="DELAYED", timestamp=delayed_time),
                                "XSP", EXPIRY, now=NOW, spot_time=delayed_time)
        self.assertEqual(len(valid.options), 1)
        self.assertEqual(valid.options[0].quote_type, "DELAYED")
        self.assertIn("E*TRADE delayed option quotes", valid.warnings)
        invalid = normalize_chain(chain({"Call": row}, status="DELAYED", timestamp=delayed_time),
                                  "XSP", EXPIRY, now=NOW + timedelta(minutes=30))
        self.assertTrue(any("stale" in issue for issue in invalid.rejected[0].issues))
        mismatch = normalize_chain(chain({"Call": broker_leg()}, status="REALTIME",
                                         timestamp=NOW-timedelta(minutes=11)), "XSP", EXPIRY, now=NOW)
        self.assertIn("inconsistent chain/contract timestamps", mismatch.rejected[0].issues)
        unknown = normalize_chain(chain({"Call": broker_leg()}, status="INVALID"), "XSP", EXPIRY, now=NOW)
        self.assertIn("unverified quote status", unknown.rejected[0].issues)
        self.assertEqual(unknown.rejected[0].quote_type, "INVALID")
        missing = chain({"Call": broker_leg()})
        del missing["OptionChainResponse"]["quoteType"]
        self.assertIsNone(normalize_chain(missing, "XSP", EXPIRY, now=NOW).rejected[0].quote_type)

    def test_underlying_spot_marks_stale_and_does_not_fabricate_prices(self):
        self.assertEqual(normalize_spot(quote(), "XSP", now=NOW).price, 706.62)
        empty = normalize_spot(quote(price=None, status="CLOSING"), "XSP", now=NOW)
        self.assertIsNone(empty.price)
        self.assertIn("missing underlying price", empty.issues)
        self.assertIn("unverified underlying quote status", empty.issues)

    def test_existing_broker_methods_and_all_returned_strikes_are_reused(self):
        class FakeClient:
            def __init__(self):
                self.calls = []

            def get_quote(self, symbol):
                self.calls.append(("quote", symbol))
                return quote()

            def get_option_expirations(self, symbol):
                self.calls.append(("expirations", symbol))
                return {"OptionExpireDateResponse": {"ExpirationDate": [
                    {"year": 2026, "month": 12, "day": 18},
                    {"year": 2027, "month": 1, "day": 15},
                ]}}

            def get_option_chain(self, symbol, year, month, day, *, no_of_strikes, chain_type):
                self.calls.append(("chain", symbol, year, month, day, no_of_strikes, chain_type))
                return chain({"Call": broker_leg(), "Put": broker_leg("Put")})

        fake = FakeClient()
        progress = []
        output = load_symbol(fake, "xsp", 1, 45, now=NOW,
                             progress=lambda current, total: progress.append((current, total)))
        self.assertEqual(output.spot, 706.62)
        self.assertEqual(len(output.quote_rows), 4)
        self.assertEqual(sum(not row.issues for row in output.quote_rows), 2)
        self.assertEqual(output.expiries, (EXPIRY, date(2027, 1, 15)))
        self.assertEqual(fake.calls[-1][-2:], (None, "CALLPUT"))
        self.assertEqual(progress, [(1, 2), (2, 2)])
        self.assertTrue(output.complete)
        self.assertFalse(hasattr(fake, "preview_order"))

    def test_exact_contract_requote_rejects_broker_identity_and_style_conflicts(self):
        original = normalize_chain(chain({"Call": broker_leg()}), "XSP", EXPIRY, now=NOW).options[0]

        class ExactQuoteClient:
            def __init__(self, *, osi, style, details=None, container="All", product=None):
                self.osi, self.style, self.details = osi, style, details or {}
                self.container, self.product = container, product or {}
                self.query = None

            def get_quote(self, query):
                self.query = query
                return {"QuoteResponse": {"QuoteData": [{
                    "dateTimeUTC": int(NOW.timestamp()), "quoteStatus": "REALTIME",
                    "Product": {"symbol": "XSP", "securityType": "OPTN", "callPut": "CALL",
                                "expiryYear": 2026, "expiryMonth": 12, "expiryDay": 18,
                                "strikePrice": 710, **self.product},
                    self.container: {"osiKey": self.osi, "optionStyle": self.style,
                                     "optionMultiplier": 100, "bid": 1.1, "ask": 1.3,
                                     "bidSize": 12, "askSize": 12, **self.details},
                }]}}

        good = ExactQuoteClient(osi=original.osi_key, style="European")
        refreshed = verify_contract(good, original, now=NOW)
        self.assertEqual(good.query, "XSP:2026:12:18:CALL:710")
        self.assertFalse(refreshed.issues)
        self.assertEqual((refreshed.bid, refreshed.ask), (1.1, 1.3))
        wrong = verify_contract(ExactQuoteClient(osi="WRONG", style="American"), original, now=NOW)
        self.assertIn("exact broker contract identity changed", wrong.issues)
        self.assertIn("broker exercise style conflicts with exchange series", wrong.issues)
        adjusted = verify_contract(ExactQuoteClient(osi=original.osi_key, style="European",
                                                   details={"optionsAdjustedFlag": True}), original, now=NOW)
        self.assertIn("broker reports adjusted contract", adjusted.issues)
        wrong_settlement = verify_contract(ExactQuoteClient(osi=original.osi_key, style="European",
                                                           details={"settlementType": "PHYSICAL"}), original, now=NOW)
        self.assertIn("broker settlement conflicts with exchange series", wrong_settlement.issues)
        from_option = verify_contract(ExactQuoteClient(osi=original.osi_key, style="European",
                                                       container="Option"), original, now=NOW)
        self.assertFalse(from_option.issues)
        wrong_product = verify_contract(ExactQuoteClient(osi=original.osi_key, style="European",
                                                        product={"strikePrice": 711}), original, now=NOW)
        self.assertIn("broker Product identity does not match requested contract", wrong_product.issues)
        no_style = verify_contract(ExactQuoteClient(osi=original.osi_key, style=None,
                                                   container="Option"), original, now=NOW)
        self.assertIn("broker did not confirm exercise style", no_style.issues)
        no_osi = verify_contract(ExactQuoteClient(osi=None, style="European",
                                                 container="Option"), original, now=NOW)
        self.assertIn("broker did not confirm exact OSI identity", no_osi.issues)

        class BothContainers(ExactQuoteClient):
            def get_quote(self, query):
                payload = super().get_quote(query)
                payload["QuoteResponse"]["QuoteData"][0]["Option"] = {
                    "osiKey": self.osi, "optionMultiplier": 100, "bid": 2.0,
                }
                return payload

        contradictory = verify_contract(BothContainers(osi=original.osi_key, style="European"), original, now=NOW)
        self.assertTrue(any("All/Option quote details conflict" in issue for issue in contradictory.issues))

    def test_offline_client_cannot_emit_qualifying_live_trade(self):
        class OfflineClient:
            is_offline = True

        self.assertEqual(load_symbol(OfflineClient(), "XSP", 1, 45, now=NOW).quote_rows, ())

    def test_only_explicit_429_or_503_get_bounded_retries(self):
        from src.pop_lab_data import _market_read

        attempts = []

        def transient():
            attempts.append(1)
            if len(attempts) < 3:
                raise RuntimeError("E*TRADE returned HTTP 429: slow down")
            return {"ready": True}

        with patch("src.pop_lab_data._time.sleep") as sleep:
            self.assertEqual(_market_read(transient), {"ready": True})
            self.assertEqual(sleep.call_count, 2)
        self.assertEqual(len(attempts), 3)

        attempts.clear()
        with patch("src.pop_lab_data._time.sleep") as sleep:
            def server_busy():
                attempts.append(1)
                raise RuntimeError("E*TRADE returned HTTP 503: temporarily unavailable")
            with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
                _market_read(server_busy)
            self.assertEqual(len(attempts), 3)
            self.assertEqual(sleep.call_count, 2)

        attempts.clear()
        with patch("src.pop_lab_data._time.sleep") as sleep:
            def expired():
                attempts.append(1)
                raise RuntimeError("E*TRADE returned HTTP 401: expired token")
            with self.assertRaisesRegex(RuntimeError, "HTTP 401"):
                _market_read(expired)
            self.assertEqual(len(attempts), 1)
            sleep.assert_not_called()

    def test_malformed_underlying_stops_before_expensive_chain_calls(self):
        class BadClient:
            def get_quote(self, symbol):
                return {"QuoteResponse": {"Messages": [{"description": "invalid quote"}]}}

            def get_option_expirations(self, symbol):
                raise AssertionError("A bad price must not start options-chain download")

        result = load_symbol(BadClient(), "XSP", 1, 45, now=NOW)
        self.assertFalse(result.complete)
        self.assertIn("underlying: missing underlying price", result.warnings)
        self.assertEqual(result.quote_rows, ())

    def test_cache_fallback_is_checked_after_each_read_and_never_qualifies(self):
        class CachedETradeClient:
            is_offline = False
            _namespace = "synthetic-namespace"

            def __init__(self, state, stale_at):
                self.state, self.stale_at, self.calls = state, stale_at, []

            def _cached(self):
                pass

            def _event(self, name):
                self.calls.append(name)
                self.state["_etrade_cache_last_event"] = {"stale": name == self.stale_at}
                self.state["_etrade_offline_mode"] = name == self.stale_at

            def get_quote(self, symbol, force_refresh=False):
                self._event("quote")
                return quote()

            def get_option_expirations(self, symbol, force_refresh=False):
                self._event("expirations")
                return {"OptionExpireDateResponse": {"ExpirationDate": [
                    {"year": 2026, "month": 12, "day": 18},
                    {"year": 2027, "month": 1, "day": 15},
                ]}}

            def get_option_chain(self, symbol, year, month, day, *, no_of_strikes, chain_type, force_refresh=False):
                self._event(f"chain-{month}")
                payload = chain({"Call": broker_leg()})
                payload["OptionChainResponse"]["SelectedED"]["month"] = month
                payload["OptionChainResponse"]["SelectedED"]["day"] = day
                payload["OptionChainResponse"]["SelectedED"]["year"] = year
                return payload

        state = {}
        with patch.dict(sys.modules, {"streamlit": SimpleNamespace(session_state=state)}):
            client = CachedETradeClient(state, "quote")
            self.assertFalse(load_symbol(client, "XSP", 1, 45, now=NOW).complete)
            self.assertEqual(client.calls, ["quote"])
            client = CachedETradeClient(state, "expirations")
            self.assertFalse(load_symbol(client, "XSP", 1, 45, now=NOW).complete)
            self.assertEqual(client.calls, ["quote", "expirations"])
            client = CachedETradeClient(state, "chain-12")
            first = load_symbol(client, "XSP", 1, 45, now=NOW)
            self.assertFalse(first.complete)
            self.assertEqual(client.calls, ["quote", "expirations", "chain-12"])
            self.assertTrue(all("cached/offline chain fallback" in row.issues for row in first.quote_rows))
            self.assertTrue(any("INCOMPLETE SCAN" in warning for warning in first.warnings))
            client = CachedETradeClient(state, "chain-1")
            last = load_symbol(client, "XSP", 1, 45, now=NOW)
            self.assertFalse(last.complete)
            self.assertEqual(len(last.snapshots), 2)
            self.assertTrue(any("cached/offline chain fallback" in row.issues for row in last.quote_rows))

    def test_partial_or_explicitly_capped_expirations_never_claim_full_coverage(self):
        class PartialClient:
            def get_quote(self, symbol):
                return quote()

            def get_option_expirations(self, symbol):
                return {"OptionExpireDateResponse": {"ExpirationDate": [
                    {"year": 2026, "month": 12, "day": 18},
                    {"year": 2027, "month": 1, "day": 15},
                ]}}

            def get_option_chain(self, symbol, year, month, day, *, no_of_strikes, chain_type):
                if month == 1:
                    raise RuntimeError("HTTP 400: no chain")
                return chain({"Call": broker_leg()})

        missing = load_symbol(PartialClient(), "XSP", 1, 45, now=NOW)
        self.assertFalse(missing.complete)
        self.assertTrue(any("INCOMPLETE SCAN" in warning for warning in missing.warnings))
        capped = load_symbol(PartialClient(), "XSP", 1, 45, now=NOW, max_expirations=1)
        self.assertFalse(capped.complete)
        self.assertEqual(len(capped.snapshots), 1)
        self.assertEqual(len(capped.expiries), 2)
        self.assertIn("analyzed 1 of 2", " ".join(capped.warnings))


if __name__ == "__main__":
    unittest.main()
