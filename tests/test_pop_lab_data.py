"""Synthetic broker responses test P.O.P Lab's read-only quote adapter."""

from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src import pop_lab_data
from src.pop_lab_data import fetch_spot_batch, load_expiration, load_symbol, normalize_chain, normalize_spot, prepared_spot_is_current, prepare_symbol, series_terms, verify_contract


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


class ClosingQuoteClient:
    """Broker-shaped recorded-close reads; no synthetic retrieval timestamps."""
    closing_time = datetime(2026, 12, 14, 21, tzinfo=timezone.utc)
    scan_time = closing_time + timedelta(hours=4)

    def __init__(self, *, missing_metadata=False):
        self.calls = []
        self.missing_metadata = missing_metadata

    def get_quote(self, symbol, force_refresh=False):
        self.calls.append(("quote", symbol, force_refresh))
        return quote(status="CLOSING", timestamp=self.closing_time)

    def get_option_expirations(self, symbol, force_refresh=False):
        self.calls.append(("expirations", symbol, force_refresh))
        return {"OptionExpireDateResponse": {"ExpirationDate": [
            {"year": EXPIRY.year, "month": EXPIRY.month, "day": EXPIRY.day}]}}

    def get_option_chain(self, symbol, year, month, day, *, no_of_strikes, chain_type,
                         force_refresh=False):
        self.calls.append(("chain", symbol, year, month, day, no_of_strikes, chain_type, force_refresh))
        pairs = []
        for kind, strike, bid, ask in (
                ("PUT", 660, .08, .10), ("PUT", 665, .35, .40),
                ("PUT", 706, 2.4, 2.5), ("CALL", 706, 2.4, 2.5),
                ("CALL", 733, .45, .49), ("CALL", 738, .17, .20)):
            raw = broker_leg(kind, strikePrice=strike, bid=bid, ask=ask,
                             timeStamp=int(self.closing_time.timestamp()), volume=300,
                             openInterest=1000,
                             osiKey=f"XSP{EXPIRY:%y%m%d}{kind[0]}{round(strike*1000):08d}")
            if self.missing_metadata:
                for key in ("timeStamp", "bidSize", "askSize"):
                    raw.pop(key)
                for key in ("gamma", "theta", "vega", "rho"):
                    raw["OptionGreeks"].pop(key)
                raw["OptionGreeks"]["currentValue"] = False
            pairs.append({kind.title(): raw})
        return chain(*pairs, status="CLOSING", timestamp=self.closing_time)


class IncrementalClient:
    is_offline = False

    def __init__(self, *, status="REALTIME", timestamp=NOW):
        self.calls = []
        self.status, self.timestamp = status, timestamp
        self.dates = (date(2026, 12, 10), EXPIRY, date(2026, 12, 25), date(2027, 12, 18))

    def get_quote(self, symbol, force_refresh=False):
        self.calls.append(("quote", symbol, force_refresh))
        payload = quote(status=self.status, timestamp=self.timestamp)
        payload["QuoteResponse"]["QuoteData"][0]["Product"]["symbol"] = symbol
        return payload

    def get_option_expirations(self, symbol, force_refresh=False):
        self.calls.append(("expirations", symbol, force_refresh))
        return {"OptionExpireDateResponse": {"ExpirationDate": [
            {"year": expiry.year, "month": expiry.month, "day": expiry.day}
            for expiry in reversed((*self.dates, EXPIRY))]}}

    def get_option_chain(self, symbol, year, month, day, *, no_of_strikes, chain_type,
                         force_refresh=False):
        self.calls.append(("chain", symbol, date(year, month, day), no_of_strikes, chain_type, force_refresh))
        payload = chain({"Call": broker_leg(root=symbol, timeStamp=int(self.timestamp.timestamp())),
                         "Put": broker_leg("Put", root=symbol, timeStamp=int(self.timestamp.timestamp()))},
                        status=self.status, timestamp=self.timestamp)
        payload["OptionChainResponse"]["SelectedED"] = {"year": year, "month": month, "day": day}
        return payload


class BatchQuoteClient:
    is_offline = False

    def __init__(self, records):
        self.records, self.calls = records, []

    def get_quote(self, symbols, force_refresh=False):
        self.calls.append((symbols, force_refresh))
        return {"QuoteResponse": {"QuoteData": self.records}}


class SyntheticClassShareClient(IncrementalClient):
    """Dotted response fixtures, not proof of live broker alias acceptance."""
    def get_quote(self, symbol, force_refresh=False):
        payload = super().get_quote(symbol, force_refresh)
        payload["QuoteResponse"]["QuoteData"][0]["Product"]["securityType"] = "EQ"
        self.quote_payload, self.original_quote = payload, deepcopy(payload)
        return payload

    def get_option_chain(self, symbol, *args, force_refresh=False, **kwargs):
        payload = super().get_option_chain(symbol, *args, force_refresh=force_refresh, **kwargs)
        for pair in payload["OptionChainResponse"]["OptionPair"]:
            for kind, raw in pair.items():
                # Deliberately unverified roots must remain rejected.
                raw["optionRootSymbol"] = "BRKB" if symbol == "BRK.B" else "BFB"
                raw["osiKey"] = f"{raw['optionRootSymbol']}{EXPIRY:%y%m%d}{kind[0]}00710000"
        self.chain_payload, self.original_chain = payload, deepcopy(payload)
        return payload


def spot_record(symbol, *, price=100, status="REALTIME", timestamp=NOW):
    result = quote(price=price, status=status, timestamp=timestamp, security_type="EQ")
    result["QuoteResponse"]["QuoteData"][0]["Product"]["symbol"] = symbol
    return result["QuoteResponse"]["QuoteData"][0]


class POpLabDataTests(unittest.TestCase):
    def test_optional_liquidity_keeps_unknown_values_as_quality_notes_without_relaxing_prices(self):
        for volume, interest in ((None, 125), (21, None), (None, None), (0, 0)):
            with self.subTest(volume=volume, interest=interest):
                payload = chain({"Call": broker_leg(volume=volume, openInterest=interest)})
                original = deepcopy(payload)
                observed = normalize_chain(payload, "XSP", EXPIRY, now=NOW, require_liquidity=False)
                self.assertEqual(len(observed.options), 1)
                row = observed.options[0]
                self.assertEqual((row.volume, row.open_interest), (volume, interest))
                self.assertFalse(row.issues)
                self.assertEqual("missing liquidity data" in row.quality_notes, volume is None or interest is None)
                legacy = normalize_chain(payload, "XSP", EXPIRY, now=NOW)
                self.assertEqual(bool(legacy.rejected), volume is None or interest is None)
                self.assertEqual(payload, original)
        for overrides in ({"bid": 0}, {"bid": 2, "ask": 1}, {"adjustedFlag": True},
                          {"OptionGreeks": {"iv": None}}, {"timeStamp": int((NOW+timedelta(days=1)).timestamp())}):
            with self.subTest(overrides=overrides):
                snapshot = normalize_chain(chain({"Call": broker_leg(volume=None, **overrides)}),
                                           "XSP", EXPIRY, now=NOW, require_liquidity=False)
                self.assertFalse(snapshot.options)
                self.assertTrue(snapshot.rejected[0].issues)

    def test_optional_liquidity_is_forwarded_for_incremental_and_legacy_loaders(self):
        class MissingLiquidity(IncrementalClient):
            def get_option_chain(self, *args, **kwargs):
                payload = super().get_option_chain(*args, **kwargs)
                for pair in payload["OptionChainResponse"]["OptionPair"]:
                    for raw in pair.values():
                        raw["volume"] = None
                        raw["openInterest"] = None
                return payload
        client = MissingLiquidity()
        header = prepare_symbol(client, "XSP", None, None, now=NOW)
        loaded = load_expiration(client, header, EXPIRY, now=NOW, require_liquidity=False)
        self.assertTrue(loaded.complete)
        self.assertTrue(all(not row.issues and row.volume is None and row.open_interest is None for row in loaded.quote_rows))
        strict = load_expiration(client, header, EXPIRY, now=NOW)
        self.assertTrue(all("missing liquidity data" in row.issues for row in strict.quote_rows))
        legacy_loader = load_symbol(client, "XSP", None, None, now=NOW, require_liquidity=False)
        self.assertTrue(legacy_loader.complete)
        self.assertTrue(all(not row.issues and row.volume is None for row in legacy_loader.quote_rows))

    def test_unbounded_expiry_inventory_retains_zero_dte_and_dates_beyond_730(self):
        client = IncrementalClient()
        today = NOW.astimezone(pop_lab_data.ET).date()
        client.dates = tuple(today+timedelta(days=days) for days in (-1, 0, 1, 730, 731, 1095))
        expected = tuple(sorted({EXPIRY, *(day for day in client.dates if day >= today)}))
        prepared = prepare_symbol(client, "XSP", None, None, now=NOW)
        self.assertEqual(prepared.expiries, expected)
        self.assertFalse(any(call[0] == "chain" for call in client.calls))
        loaded = load_symbol(client, "XSP", None, None, now=NOW)
        self.assertEqual(loaded.expiries, expected)
        self.assertEqual({row[2] for row in client.calls if row[0] == "chain"}, set(expected))
        self.assertTrue(loaded.complete)
        bounded = prepare_symbol(client, "XSP", 1, 45, now=NOW)
        self.assertEqual(bounded.expiries, tuple(day for day in expected if 1 <= (day-today).days <= 45))

    def test_class_share_batch_canonicalizes_only_known_aliases_without_mutating_sources(self):
        records = [spot_record("BF.B", price=30), spot_record("AAPL", price=200),
                   spot_record("BRK.B", price=500)]
        original = deepcopy(records)
        client = BatchQuoteClient(records)
        result = fetch_spot_batch(client, ["brk-b", "BRK.B", "BF-B", "bf.b", "AAPL"], now=NOW)
        self.assertEqual(client.calls, [("BRK.B,BF.B,AAPL", True)])
        self.assertEqual(list(result), ["BRK-B", "BF-B", "AAPL"])
        self.assertEqual([row.symbol for row in result.values()], list(result))
        self.assertEqual([row.price for row in result.values()], [500, 30, 200])
        self.assertTrue(all(not row.issues for row in result.values()))
        self.assertEqual(records, original)
        prepared_client = SyntheticClassShareClient()
        prepared = prepare_symbol(prepared_client, "BRK-B", 1, 7, now=NOW,
                                  prepared_spot=result["BRK-B"])
        self.assertEqual(prepared.symbol, "BRK-B")
        self.assertEqual(prepared_client.calls, [("expirations", "BRK.B", False)])

    def test_class_share_batch_duplicates_and_other_classes_cannot_substitute(self):
        client = BatchQuoteClient([spot_record("BRK.B"), spot_record("BRK-B", price=999), spot_record("BF.B")])
        result = fetch_spot_batch(client, ["BRK-B", "BF-B"], now=NOW)
        self.assertIsNone(result["BRK-B"].price)
        self.assertIn("duplicate underlying symbol in batch response", result["BRK-B"].issues)
        self.assertFalse(result["BF-B"].issues)
        client = BatchQuoteClient([spot_record(symbol) for symbol in ("BRK.A", "BRKB", "BRK", "BF.A", "BFB", "AAPL")])
        result = fetch_spot_batch(client, ["BRK-B", "BF-B", "AAPL"], now=NOW)
        for symbol in ("BRK-B", "BF-B"):
            self.assertIsNone(result[symbol].price)
            self.assertIn("underlying symbol missing from batch response", result[symbol].issues)
        self.assertFalse(result["AAPL"].issues)
        untouched = BatchQuoteClient([spot_record("BRK-A"), spot_record("TEST.X")])
        fetch_spot_batch(untouched, ["BRK-A", "TEST.X"], now=NOW)
        self.assertEqual(untouched.calls, [("BRK-A,TEST.X", True)])

    def test_class_share_single_expiry_chain_and_legacy_reads_preserve_canonical_identity_and_roots(self):
        for canonical, broker, root in (("BRK-B", "BRK.B", "BRKB"), ("BF-B", "BF.B", "BFB")):
            with self.subTest(symbol=canonical):
                client = SyntheticClassShareClient()
                prepared = prepare_symbol(client, broker.lower(), 1, 7, now=NOW, force_refresh=True)
                self.assertEqual((prepared.symbol, prepared.spot_quote.symbol), (canonical, canonical))
                self.assertFalse(prepared.spot_quote.issues)
                loaded = load_expiration(client, prepared, EXPIRY, now=NOW, force_refresh=True)
                self.assertEqual(client.calls, [("quote", broker, True), ("expirations", broker, True),
                    ("chain", broker, EXPIRY, None, "CALLPUT", True)])
                self.assertEqual(loaded.symbol, canonical)
                self.assertEqual({row.symbol for row in loaded.quote_rows}, {canonical})
                self.assertEqual({row.root_symbol for row in loaded.quote_rows}, {root})
                self.assertFalse(loaded.snapshots[0].options)
                self.assertTrue(all("option root does not match requested underlying" in row.issues
                                    for row in loaded.quote_rows))
                self.assertEqual([row.osi_key for row in loaded.quote_rows], [
                    raw["osiKey"] for pair in client.original_chain["OptionChainResponse"]["OptionPair"] for raw in pair.values()])
                self.assertEqual(client.quote_payload, client.original_quote)
                self.assertEqual(client.chain_payload, client.original_chain)
                legacy = SyntheticClassShareClient()
                result = load_symbol(legacy, canonical, 1, 7, now=NOW, force_refresh=True)
                self.assertEqual(result.symbol, canonical)
                self.assertEqual(legacy.calls, client.calls)

    def test_class_share_single_quote_rejects_missing_other_class_and_duplicate_identities(self):
        for returned in ("BRK.A", "BRK-A", "BRKB", "BRK", "BF.B", None):
            with self.subTest(returned=returned):
                class WrongClass(SyntheticClassShareClient):
                    def get_quote(self, symbol, force_refresh=False):
                        payload = super().get_quote(symbol, force_refresh)
                        payload["QuoteResponse"]["QuoteData"][0]["Product"]["symbol"] = returned
                        return payload
                for loader in (prepare_symbol, load_symbol):
                    client = WrongClass()
                    result = loader(client, "BRK-B", 1, 7, now=NOW)
                    self.assertFalse(result.expiries)
                    self.assertTrue(result.spot_quote.issues)
                    self.assertEqual(client.calls, [("quote", "BRK.B", False)])
        payload = {"QuoteResponse": {"QuoteData": [spot_record("BRK.B"), spot_record("BRK-B")]}}
        result = normalize_spot(payload, "BRK-B", now=NOW)
        self.assertIn("class-share underlying identity is missing or ambiguous", result.issues)
        for security_type in (None, "OPTN", "INDX", "ETF"):
            record = spot_record("BRK.B")
            record["Product"]["securityType"] = security_type
            malformed = normalize_spot({"QuoteResponse": {"QuoteData": [record]}}, "BRK-B", now=NOW)
            self.assertIn("class-share underlying is not a verified equity", malformed.issues)
        valid = normalize_spot({"QuoteResponse": {"QuoteData": [spot_record("BRK.B")]}}, "BRK-B", now=NOW)
        self.assertFalse(prepared_spot_is_current(replace(valid, security_type="OPTN"), "BRK-B", NOW))

    def test_class_share_alias_does_not_relax_time_status_or_price_validation(self):
        for change, reason in (({"quoteStatus": "UNKNOWN"}, "unverified underlying quote status"),
                               ({"dateTimeUTC": None}, "missing quote timestamp"),
                               ({"dateTimeUTC": int((NOW+timedelta(seconds=91)).timestamp())}, "quote timestamp is in the future")):
            record = {**spot_record("BRK.B"), **change}
            result = normalize_spot({"QuoteResponse": {"QuoteData": [record]}}, "BRK-B", now=NOW)
            self.assertIn(reason, result.issues)
        record = spot_record("BF.B", status="CLOSING", timestamp=NOW-timedelta(hours=8))
        closing = normalize_spot({"QuoteResponse": {"QuoteData": [record]}}, "BF-B", now=NOW, allow_closing=True)
        self.assertFalse(closing.issues)
        self.assertTrue(closing.research_only)
        self.assertEqual(closing.quote_time, NOW-timedelta(hours=8))
        record["dateTimeUTC"] = int((NOW+timedelta(seconds=1)).timestamp())
        self.assertIn("quote timestamp is in the future", normalize_spot(
            {"QuoteResponse": {"QuoteData": [record]}}, "BF-B", now=NOW, allow_closing=True).issues)
        record["All"]["lastTrade"] = None
        self.assertIn("missing underlying price", normalize_spot(
            {"QuoteResponse": {"QuoteData": [record]}}, "BF-B", now=NOW, allow_closing=True).issues)

    def test_class_share_exact_quote_alias_preserves_unverified_root_and_exact_contract_guards(self):
        original = normalize_chain(chain({"Call": broker_leg()}), "XSP", EXPIRY, now=NOW).options[0]
        for canonical, broker, root in (("BRK-B", "BRK.B", "BRKB"), ("BF-B", "BF.B", "BFB")):
            # A synthetic, already rejected row never becomes a verified class-share series.
            row = replace(original, symbol=canonical, root_symbol=root, osi_key=f"{root}261218C00710000",
                exercise_style="AMERICAN", settlement="PHYSICAL",
                issues=("option root does not match requested underlying",))
            payload = {"QuoteResponse": {"QuoteData": [{"quoteStatus": "REALTIME", "dateTimeUTC": int(NOW.timestamp()),
                "Product": {"symbol": broker, "securityType": "OPTN", "callPut": "CALL", "strikePrice": 710,
                            "expiryYear": 2026, "expiryMonth": 12, "expiryDay": 18},
                "All": {"osiKey": row.osi_key, "optionStyle": "AMERICAN", "optionMultiplier": 100,
                        "settlementType": "PHYSICAL", "adjustedFlag": False, "bid": 1.1, "ask": 1.3,
                        "bidSize": 12, "askSize": 12}}]}}
            original_payload = deepcopy(payload)
            client = BatchQuoteClient(payload["QuoteResponse"]["QuoteData"])
            refreshed = verify_contract(client, row, now=NOW)
            self.assertEqual(client.calls, [(f"{broker}:2026:12:18:CALL:710", True)])
            self.assertEqual(refreshed.issues, row.issues)
            self.assertEqual((refreshed.symbol, refreshed.root_symbol, refreshed.osi_key), (canonical, root, row.osi_key))
            self.assertEqual(payload, original_payload)
            for product, osi, extra in (("BRK.A", row.osi_key, "broker Product identity does not match requested contract"),
                    (broker, "CHANGED", "exact broker contract identity changed")):
                changed = deepcopy(payload["QuoteResponse"]["QuoteData"])
                changed[0]["Product"]["symbol"] = product
                changed[0]["All"]["osiKey"] = osi
                rejected = verify_contract(BatchQuoteClient(changed), row, now=NOW)
                self.assertIn(extra, rejected.issues)
                self.assertIn(row.issues[0], rejected.issues)
            duplicate = verify_contract(BatchQuoteClient(payload["QuoteResponse"]["QuoteData"]*2), row, now=NOW)
            self.assertIn("class-share contract quote identity is ambiguous", duplicate.issues)

    def test_batch_quote_validation_uses_read_completion_clock_without_changing_explicit_now(self):
        original_now = pop_lab_data._now
        for status in ("REALTIME","CLOSING"):
            for offset in (1,3):
                for fixed in (False,True):
                    with self.subTest(status=status,offset=offset,fixed=fixed):
                        clock = {"now":NOW}
                        class SlowBatch(BatchQuoteClient):
                            def get_quote(self,*args,**kwargs):
                                clock["now"] += timedelta(seconds=2)
                                return super().get_quote(*args,**kwargs)
                        client = SlowBatch([spot_record("XSP",status=status,timestamp=NOW+timedelta(seconds=offset))])
                        with patch.object(pop_lab_data,"_now",side_effect=lambda value: original_now(value if value is not None else clock["now"])):
                            spot = fetch_spot_batch(client,["XSP"],now=NOW if fixed else None,allow_closing=True)["XSP"]
                        self.assertEqual(spot.quote_time,NOW+timedelta(seconds=offset))
                        self.assertEqual("quote timestamp is in the future" in spot.issues,fixed or offset>2)
                        self.assertEqual(len(client.calls),1)

    def test_single_preparation_uses_quote_read_completion_clock_and_keeps_fixed_rejection(self):
        original_now = pop_lab_data._now
        for offset in (1,3):
            for fixed in (False,True):
                with self.subTest(offset=offset,fixed=fixed):
                    clock = {"now":NOW}
                    class SlowQuote(IncrementalClient):
                        def get_quote(self,*args,**kwargs):
                            clock["now"] += timedelta(seconds=2)
                            return super().get_quote(*args,**kwargs)
                    client = SlowQuote(status="CLOSING",timestamp=NOW+timedelta(seconds=offset))
                    with patch.object(pop_lab_data,"_now",side_effect=lambda value: original_now(value if value is not None else clock["now"])):
                        prepared = prepare_symbol(client,"XSP",1,14,now=NOW if fixed else None,allow_closing=True)
                    accepted = not fixed and offset==1
                    self.assertEqual(bool(prepared.expiries),accepted)
                    self.assertEqual([call[0] for call in client.calls],["quote","expirations"] if accepted else ["quote"])
                    self.assertEqual(prepared.spot_quote.quote_time,NOW+timedelta(seconds=offset))

    def test_expiration_inventory_uses_completion_market_date_unless_clock_is_explicit(self):
        original_now = pop_lab_data._now
        before_midnight = datetime(2026,12,15,4,59,59,tzinfo=timezone.utc)
        for fixed in (False,True):
            with self.subTest(fixed=fixed):
                clock = {"now":before_midnight}
                spot = normalize_spot(quote(status="CLOSING",timestamp=before_midnight-timedelta(hours=8)),
                                      "XSP",now=before_midnight,allow_closing=True)
                class SlowExpirations(IncrementalClient):
                    def get_option_expirations(self,*args,**kwargs):
                        clock["now"] += timedelta(seconds=2)
                        return super().get_option_expirations(*args,**kwargs)
                client = SlowExpirations()
                client.dates = (date(2026,12,14),date(2026,12,15))
                with patch.object(pop_lab_data,"_now",side_effect=lambda value: original_now(value if value is not None else clock["now"])):
                    prepared = prepare_symbol(client,"XSP",0,0,now=before_midnight if fixed else None,
                                              allow_closing=True,prepared_spot=spot)
                self.assertEqual(prepared.expiries,(date(2026,12,14) if fixed else date(2026,12,15),))
                self.assertEqual([call[0] for call in client.calls],["expirations"])
                self.assertIs(prepared.spot_quote,spot)

    def test_chain_validation_uses_read_completion_clock_and_preserves_source_times(self):
        original_now = pop_lab_data._now
        header = prepare_symbol(IncrementalClient(status="CLOSING",timestamp=NOW-timedelta(hours=8)),
                                "XSP",1,14,now=NOW,allow_closing=True)
        for offset in (1,3):
            for fixed in (False,True):
                with self.subTest(offset=offset,fixed=fixed):
                    clock = {"now":NOW}
                    class SlowChain(IncrementalClient):
                        def get_option_chain(self,*args,**kwargs):
                            clock["now"] += timedelta(seconds=2)
                            return super().get_option_chain(*args,**kwargs)
                    client = SlowChain(status="CLOSING",timestamp=NOW+timedelta(seconds=offset))
                    with patch.object(pop_lab_data,"_now",side_effect=lambda value: original_now(value if value is not None else clock["now"])):
                        loaded = load_expiration(client,header,EXPIRY,now=NOW if fixed else None)
                    self.assertEqual(sum(not row.issues for row in loaded.quote_rows),2 if not fixed and offset==1 else 0)
                    self.assertTrue(all(row.quote_time==NOW+timedelta(seconds=offset) for row in loaded.quote_rows))
                    self.assertEqual(loaded.data_updated,header.spot_quote.quote_time)
                    self.assertEqual([call[0] for call in client.calls],["chain"])

    def test_quote_batch_maps_24_or_25_out_of_order_symbols_with_original_times(self):
        for count in (24, 25):
            with self.subTest(count=count):
                symbols = [f"T{index:03}" for index in range(count)]
                records = [spot_record(symbol.lower(),price=100+index,
                    timestamp=NOW-timedelta(seconds=index)) for index,symbol in enumerate(symbols)]
                client = BatchQuoteClient(list(reversed(records)))
                result = fetch_spot_batch(client,[symbol.lower() for symbol in symbols],now=NOW)
                self.assertEqual(client.calls,[(",".join(symbols),True)])
                self.assertEqual(list(result),symbols)
                for index,symbol in enumerate(symbols):
                    self.assertEqual(result[symbol].price,100+index)
                    self.assertEqual(result[symbol].quote_time,NOW-timedelta(seconds=index))
                    self.assertEqual(result[symbol].quote_status,"REALTIME")
                    self.assertFalse(result[symbol].research_only)
                    self.assertTrue(prepared_spot_is_current(result[symbol],symbol,NOW,False))

    def test_quote_batch_rejects_bad_size_or_symbol_lists_without_any_read(self):
        client = BatchQuoteClient([])
        for symbols in ([],[f"T{index:03}" for index in range(26)],"XSP",["SPY,QQQ"],[""]):
            with self.subTest(symbols=symbols), self.assertRaises(ValueError):
                fetch_spot_batch(client,symbols,now=NOW)
        self.assertEqual(client.calls,[])

    def test_quote_batch_isolates_duplicates_missing_and_unrequested_records(self):
        original = NOW-timedelta(seconds=10)
        client = BatchQuoteClient([spot_record("XSP",price=100),spot_record("XSP",price=200),
            spot_record("MRUT",price=300,timestamp=original),spot_record("IWM",price=400),
            {"All":{"lastTrade":500},"quoteStatus":"REALTIME","dateTimeUTC":int(NOW.timestamp())}])
        result = fetch_spot_batch(client,["XSP","MRUT","SPY","QQQ"],now=NOW)
        self.assertEqual(set(result),{"XSP","MRUT","SPY","QQQ"})
        self.assertIsNone(result["XSP"].price)
        self.assertIn("duplicate underlying symbol", "; ".join(result["XSP"].issues))
        self.assertEqual((result["MRUT"].price,result["MRUT"].quote_time),(300,original))
        self.assertFalse(result["MRUT"].issues)
        for symbol in ("SPY","QQQ"):
            self.assertIsNone(result[symbol].price)
            self.assertIsNone(result[symbol].quote_time)
            self.assertIn("missing from batch", "; ".join(result[symbol].issues))
        self.assertEqual(len(client.calls),1)

    def test_quote_batch_missing_one_of_25_does_not_shift_other_symbols(self):
        symbols = [f"T{index:03}" for index in range(25)]
        client = BatchQuoteClient([spot_record(symbol,price=100+index)
                                   for index,symbol in enumerate(symbols) if index != 12])
        result = fetch_spot_batch(client,symbols,now=NOW,force_refresh=False)
        self.assertEqual(len(result),25)
        self.assertEqual(sum(not spot.issues for spot in result.values()),24)
        self.assertIsNone(result[symbols[12]].price)
        self.assertEqual(result[symbols[13]].price,113)
        self.assertEqual(client.calls,[(",".join(symbols),False)])

    def test_quote_batch_failures_raise_for_single_read_fallback(self):
        for records in ([],[spot_record("WRONG")],[{"All":{"lastTrade":100}}]):
            with self.subTest(records=records):
                client = BatchQuoteClient(records)
                with self.assertRaisesRegex(ValueError,"no recognized requested symbols"):
                    fetch_spot_batch(client,["XSP","MRUT"],now=NOW)
                self.assertEqual(len(client.calls),1)
        class Unavailable(BatchQuoteClient):
            def get_quote(self,symbols,force_refresh=False):
                super().get_quote(symbols,force_refresh)
                raise OSError("recorded batch unavailable")
        client = Unavailable([])
        with self.assertRaisesRegex(OSError,"batch unavailable"):
            fetch_spot_batch(client,["XSP","MRUT"],now=NOW)
        self.assertEqual(len(client.calls),1)

    def test_quote_batch_rejects_shared_cache_fallback_receipt_immediately(self):
        state,events = {},[]
        class CachedBatch(BatchQuoteClient):
            _namespace = "synthetic"
            def _cached(self):
                pass
            def get_quote(self,symbols,force_refresh=False):
                events.append("quote")
                state["_etrade_cache_last_event"] = {"stale":True}
                return super().get_quote(symbols,force_refresh)
            def get_option_expirations(self,*args,**kwargs):
                raise AssertionError("A stale batch must stop before another read")
        client = CachedBatch([spot_record("XSP"),spot_record("MRUT")])
        with patch.dict(sys.modules,{"streamlit":SimpleNamespace(session_state=state)}):
            with self.assertRaisesRegex(ValueError,"cached/offline fallback"):
                fetch_spot_batch(client,["XSP","MRUT"],now=NOW)
        self.assertEqual(events,["quote"])
        self.assertEqual(len(client.calls),1)

    def test_prepared_spot_checks_exact_identity_live_ttl_and_future_time(self):
        for status,maximum in (("REALTIME",300),("DELAYED",1200)):
            with self.subTest(status=status):
                spot = normalize_spot(quote(status=status),"XSP",now=NOW)
                self.assertTrue(prepared_spot_is_current(spot,"xsp",NOW+timedelta(seconds=maximum)))
                self.assertFalse(prepared_spot_is_current(spot,"XSP",NOW+timedelta(seconds=maximum+1)))
                for invalid in (replace(spot,symbol="MRUT"),replace(spot,price=None),
                                replace(spot,price_basis=None),replace(spot,issues=("bad source",)),
                                replace(spot,quote_time=None),replace(spot,quote_time=NOW.replace(tzinfo=None)),
                                replace(spot,quote_time=NOW+timedelta(seconds=1)),
                                replace(spot,research_only=True)):
                    self.assertFalse(prepared_spot_is_current(invalid,"XSP",NOW,True))

    def test_quote_batch_and_prepared_spot_preserve_closing_research_guards(self):
        original = NOW-timedelta(days=3)
        for status in ("CLOSING","EH_CLOSED","EH_BEFORE_OPEN"):
            with self.subTest(status=status):
                client = BatchQuoteClient([spot_record("XSP",status=status,timestamp=original)])
                strict = fetch_spot_batch(client,["XSP"],now=NOW)["XSP"]
                self.assertTrue(strict.issues)
                self.assertFalse(strict.research_only)
                research = fetch_spot_batch(client,["XSP"],now=NOW,allow_closing=True)["XSP"]
                self.assertFalse(research.issues)
                self.assertTrue(research.research_only)
                self.assertEqual((research.quote_time,research.quote_status),(original,status))
                self.assertTrue(prepared_spot_is_current(research,"XSP",NOW,True))
                self.assertFalse(prepared_spot_is_current(research,"XSP",NOW,False))
                self.assertFalse(prepared_spot_is_current(replace(research,research_only=False),"XSP",NOW,True))
        for status in ("REALTIME","CLOSING"):
            client = BatchQuoteClient([spot_record("XSP",status=status,timestamp=NOW+timedelta(seconds=1))])
            future = fetch_spot_batch(client,["XSP"],now=NOW,allow_closing=True)["XSP"]
            self.assertIn("quote timestamp is in the future",future.issues)
            self.assertFalse(prepared_spot_is_current(future,"XSP",NOW,True))

    def test_prepared_spot_skips_only_quote_read_and_can_reuse_expiration_cache(self):
        client = IncrementalClient()
        spot = normalize_spot(quote(),"XSP",now=NOW)
        prepared = prepare_symbol(client,"XSP",1,14,now=NOW,force_refresh=True,
                                  prepared_spot=spot,refresh_expirations=False)
        self.assertIs(prepared.spot_quote,spot)
        self.assertEqual(prepared.expiries,(EXPIRY,date(2026,12,25)))
        self.assertEqual(client.calls,[("expirations","XSP",False)])
        client.calls.clear()
        prepare_symbol(client,"XSP",1,14,now=NOW,force_refresh=True)
        self.assertEqual(client.calls,[("quote","XSP",True),("expirations","XSP",True)])
        client.calls.clear()
        prepare_symbol(client,"XSP",1,14,now=NOW,prepared_spot=spot,refresh_expirations=True)
        self.assertEqual(client.calls,[("expirations","XSP",True)])

    def test_invalid_or_aged_prepared_spots_refetch_normally_without_skipping_validation(self):
        spot = normalize_spot(quote(),"XSP",now=NOW)
        closing = normalize_spot(quote(status="CLOSING",timestamp=NOW-timedelta(hours=8)),
                                 "XSP",now=NOW,allow_closing=True)
        for invalid in (replace(spot,symbol="MRUT"),replace(spot,issues=("batch duplicate",)),
                        replace(spot,quote_time=NOW-timedelta(seconds=301)),
                        replace(spot,quote_time=NOW+timedelta(seconds=1)),closing):
            with self.subTest(invalid=invalid):
                client = IncrementalClient()
                result = prepare_symbol(client,"XSP",1,14,now=NOW,prepared_spot=invalid)
                self.assertEqual([call[0] for call in client.calls],["quote","expirations"])
                self.assertFalse(result.spot_quote.issues)
                self.assertFalse(result.research_only)
        client = IncrementalClient()
        result = prepare_symbol(client,"XSP",1,14,now=NOW,prepared_spot=closing,allow_closing=True)
        self.assertEqual([call[0] for call in client.calls],["expirations"])
        self.assertIs(result.spot_quote,closing)
        self.assertTrue(result.research_only)
        self.assertEqual(result.data_updated,closing.quote_time)

    def test_incremental_reads_cover_all_prepared_expiries_once_without_cross_symbol_state(self):
        client = IncrementalClient()
        prepared = prepare_symbol(client, "xsp", 1, 14, now=NOW, force_refresh=True)
        self.assertEqual(prepared.expiries, (EXPIRY, date(2026, 12, 25)))
        self.assertFalse(prepared.complete)
        self.assertEqual(prepared.quote_rows, ())
        self.assertEqual(prepared.snapshots, ())
        self.assertEqual(client.calls, [("quote", "XSP", True), ("expirations", "XSP", True)])
        loaded = [load_expiration(client, prepared, expiry, now=NOW, force_refresh=True)
                  for expiry in prepared.expiries]
        self.assertTrue(all(result.complete for result in loaded))
        self.assertEqual([result.expiries for result in loaded], [(EXPIRY,), (date(2026, 12, 25),)])
        self.assertEqual([result.snapshots[0].expiration for result in loaded], list(prepared.expiries))
        self.assertTrue(all(len(result.snapshots) == 1 and len(result.quote_rows) == 2 for result in loaded))
        self.assertTrue(all(result.spot_quote is prepared.spot_quote and result.spot == prepared.spot for result in loaded))
        self.assertEqual(client.calls[2:], [("chain", "XSP", expiry, None, "CALLPUT", True)
                                           for expiry in prepared.expiries])
        second = prepare_symbol(client, "MRUT", 1, 14, now=NOW)
        other = load_expiration(client, second, EXPIRY, now=NOW)
        self.assertTrue(all(row.symbol == "MRUT" and row.root_symbol == "MRUT" for row in other.quote_rows))
        self.assertEqual(prepared.symbol, "XSP")
        self.assertTrue(all(row.symbol == "XSP" for result in loaded for row in result.quote_rows))
        self.assertEqual([call[0] for call in client.calls],
                         ["quote", "expirations", "chain", "chain", "quote", "expirations", "chain"])

    def test_incremental_load_refuses_unrequested_or_invalid_expiry_without_broker_calls(self):
        client = IncrementalClient()
        prepared = prepare_symbol(client, "XSP", 1, 14, now=NOW)
        before = list(client.calls)
        for expiry in (NOW, "2026-12-18", date(2026, 12, 19)):
            with self.subTest(expiry=expiry), self.assertRaisesRegex(ValueError, "prepared broker dates"):
                load_expiration(client, prepared, expiry, now=NOW)
        self.assertEqual(client.calls, before)

    def test_incremental_live_spot_must_stay_fresh_and_can_be_reprepared(self):
        for status, maximum in (("REALTIME", 300), ("DELAYED", 1200)):
            with self.subTest(status=status):
                client = IncrementalClient(status=status)
                prepared = prepare_symbol(client, "XSP", 1, 14, now=NOW)
                stale_at = NOW + timedelta(seconds=maximum + 1)
                blocked = load_expiration(client, prepared, EXPIRY, now=stale_at)
                self.assertFalse(blocked.quote_rows)
                self.assertFalse(blocked.complete)
                self.assertTrue(any("prepare the symbol again" in warning for warning in blocked.warnings))
                self.assertEqual(len(client.calls), 2)
                client.timestamp = stale_at
                fresh = prepare_symbol(client, "XSP", 1, 14, now=stale_at, force_refresh=True)
                loaded = load_expiration(client, fresh, EXPIRY, now=stale_at, force_refresh=True)
                self.assertTrue(loaded.complete)
                self.assertTrue(all(not row.issues for row in loaded.quote_rows))
                self.assertEqual(loaded.spot_quote.quote_time, stale_at)
                self.assertEqual([call[0] for call in client.calls], ["quote", "expirations", "quote", "expirations", "chain"])

    def test_incremental_closing_research_keeps_original_spot_and_contract_times(self):
        client = IncrementalClient(status="CLOSING", timestamp=NOW-timedelta(hours=8))
        strict = prepare_symbol(client, "XSP", 1, 14, now=NOW)
        self.assertFalse(strict.expiries)
        self.assertEqual(len(client.calls), 1)
        prepared = prepare_symbol(client, "XSP", 1, 14, now=NOW, allow_closing=True)
        loaded = load_expiration(client, prepared, EXPIRY, now=NOW+timedelta(hours=1))
        self.assertTrue(loaded.complete)
        self.assertTrue(loaded.research_only)
        self.assertIs(loaded.spot_quote, prepared.spot_quote)
        self.assertEqual(loaded.data_updated, client.timestamp)
        self.assertTrue(all(row.research_only and row.quote_time == client.timestamp for row in loaded.quote_rows))

    def test_incremental_preparation_rejects_bad_or_other_underlying_before_expirations(self):
        class BadQuote(IncrementalClient):
            def get_quote(self, symbol, force_refresh=False):
                payload = super().get_quote(symbol, force_refresh)
                payload["QuoteResponse"]["QuoteData"][0]["All"]["lastTrade"] = None
                return payload

        class OtherQuote(IncrementalClient):
            def get_quote(self, symbol, force_refresh=False):
                payload = super().get_quote(symbol, force_refresh)
                payload["QuoteResponse"]["QuoteData"][0]["Product"]["symbol"] = "MRUT"
                return payload

        for client, reason in ((BadQuote(), "missing underlying price"),
                               (OtherQuote(), "underlying symbol differs from request")):
            with self.subTest(reason=reason):
                result = prepare_symbol(client, "XSP", 1, 14, now=NOW)
                self.assertFalse(result.expiries)
                self.assertFalse(result.quote_rows)
                self.assertEqual([call[0] for call in client.calls], ["quote"])
                self.assertTrue(any(reason in warning for warning in result.warnings))

    def test_incremental_reads_reject_offline_and_cache_fallbacks(self):
        client = IncrementalClient()
        with patch("src.pop_lab_data._cached_source_invalid", side_effect=(False, True)):
            rejected = prepare_symbol(client, "XSP", 1, 14, now=NOW)
        self.assertFalse(rejected.expiries)
        self.assertTrue(any("cached/offline" in warning for warning in rejected.warnings))
        client.calls.clear()
        with patch("src.pop_lab_data._cached_source_invalid", return_value=True):
            rejected = prepare_symbol(client, "XSP", 1, 14, now=NOW)
        self.assertEqual([call[0] for call in client.calls], ["quote"])
        self.assertFalse(rejected.expiries)
        prepared = prepare_symbol(client, "XSP", 1, 14, now=NOW)
        with patch("src.pop_lab_data._cached_source_invalid", return_value=True):
            rejected = load_expiration(client, prepared, EXPIRY, now=NOW)
        self.assertFalse(rejected.complete)
        self.assertTrue(all(row.issues for row in rejected.quote_rows))
        self.assertFalse(rejected.snapshots[0].options)
        self.assertTrue(any("cached/offline" in warning for warning in rejected.warnings))
        client.is_offline = True
        before = list(client.calls)
        self.assertFalse(prepare_symbol(client, "XSP", 1, 14, now=NOW).expiries)
        self.assertFalse(load_expiration(client, prepared, EXPIRY, now=NOW).quote_rows)
        self.assertEqual(client.calls, before)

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

    def test_closing_spot_requires_explicit_research_and_keeps_source_time(self):
        now, closed = ClosingQuoteClient.scan_time, ClosingQuoteClient.closing_time
        for status in ("CLOSING", "EH_CLOSED", "EH_BEFORE_OPEN"):
            with self.subTest(status=status):
                source = quote(status=status, timestamp=closed)
                live = normalize_spot(source, "XSP", now=now)
                self.assertIn("stale quote", live.issues)
                self.assertIn("unverified underlying quote status", live.issues)
                self.assertFalse(live.research_only)
                research = normalize_spot(source, "XSP", now=now, allow_closing=True)
                self.assertFalse(research.issues)
                self.assertTrue(research.research_only)
                self.assertEqual(research.quote_time, closed)
                self.assertEqual(research.price, 706.62)
                self.assertTrue(any("not live" in note for note in research.quality_notes))
                self.assertIn("stale quote", research.quality_notes)
        realtime = normalize_spot(quote(), "XSP", now=NOW, allow_closing=True)
        self.assertFalse(realtime.research_only)
        self.assertFalse(realtime.quality_notes)
        unknown = normalize_spot(quote(status="UNKNOWN"), "XSP", now=NOW, allow_closing=True)
        self.assertFalse(unknown.research_only)
        self.assertIn("unverified underlying quote status", unknown.issues)

    def test_closing_spot_never_accepts_missing_price_time_or_future_time(self):
        now = ClosingQuoteClient.scan_time
        missing_time = quote(status="CLOSING")
        missing_time["QuoteResponse"]["QuoteData"][0].pop("dateTimeUTC")
        self.assertIn("missing quote timestamp", normalize_spot(
            missing_time, "XSP", now=now, allow_closing=True).issues)
        missing_price = normalize_spot(quote(price=None, status="CLOSING"), "XSP",
                                       now=now, allow_closing=True)
        self.assertIsNone(missing_price.price)
        self.assertIn("missing underlying price", missing_price.issues)
        future = normalize_spot(quote(status="CLOSING", timestamp=now + timedelta(seconds=1)),
                                "XSP", now=now, allow_closing=True)
        self.assertIn("quote timestamp is in the future", future.issues)

    def test_research_chain_preserves_absent_metadata_and_noncurrent_greeks(self):
        client = ClosingQuoteClient(missing_metadata=True)
        payload = client.get_option_chain("XSP", 2026, 12, 18, no_of_strikes=None,
                                           chain_type="CALLPUT")
        snapshot = normalize_chain(payload, "XSP", EXPIRY, now=client.scan_time,
                                   spot_time=client.closing_time, research_only=True)
        self.assertEqual(len(snapshot.options), 6)
        for row in snapshot.options:
            self.assertTrue(row.research_only)
            self.assertFalse(row.issues)
            self.assertIsNone(row.quote_time)
            self.assertIsNone(row.bid_size)
            self.assertIsNone(row.ask_size)
            self.assertEqual(row.chain_time, client.closing_time)
            self.assertEqual(row.iv, .224)
            self.assertIsNone(row.gamma)
            self.assertIsNone(row.theta)
            self.assertIsNone(row.vega)
            self.assertIsNone(row.rho)
            self.assertIn("missing quote timestamp", row.quality_notes)
            self.assertIn("missing quote sizes", row.quality_notes)
            self.assertIn("missing Greeks", row.quality_notes)
            self.assertIn("broker Greeks are not current", row.quality_notes)
            leg = row.to_leg("BUY")
            self.assertIsNone(leg.quote_time)
            self.assertIsNone(leg.gamma)
        strict = normalize_chain(payload, "XSP", EXPIRY, now=client.scan_time)
        self.assertFalse(strict.options)
        self.assertEqual(len(strict.rejected), 6)
        self.assertFalse(any(row.research_only for row in strict.rejected))
        self.assertIn("missing quote timestamp", strict.rejected[0].issues)
        self.assertIn("missing Greeks", strict.rejected[0].issues)

    def test_research_chain_exposes_missing_status_timestamp_and_time_skew(self):
        now, closed = ClosingQuoteClient.scan_time, ClosingQuoteClient.closing_time
        payload = chain({"Call": broker_leg(timeStamp=int(closed.timestamp()))},
                        status="CLOSING", timestamp=closed)
        payload["OptionChainResponse"].pop("quoteType")
        payload["OptionChainResponse"].pop("timeStamp")
        snapshot = normalize_chain(payload, "XSP", EXPIRY, now=now,
                                   spot_time=closed-timedelta(hours=1), research_only=True)
        self.assertEqual(len(snapshot.options), 1)
        row = snapshot.options[0]
        self.assertIsNone(row.quote_type)
        self.assertIsNone(row.chain_time)
        self.assertEqual(row.quote_time, closed)
        self.assertIn("unverified quote status", row.quality_notes)
        self.assertIn("option chain: missing quote timestamp", row.quality_notes)
        self.assertIn("inconsistent underlying/contract timestamps", row.quality_notes)
        payload["OptionChainResponse"]["timeStamp"] = int((closed-timedelta(hours=1)).timestamp())
        skewed = normalize_chain(payload, "XSP", EXPIRY, now=now, research_only=True)
        self.assertIn("inconsistent chain/contract timestamps", skewed.options[0].quality_notes)
        empty_sizes = normalize_chain(chain({"Call": broker_leg(bidSize=0, askSize=0)},
                                            status="CLOSING"), "XSP", EXPIRY,
                                      now=now, research_only=True)
        self.assertFalse(empty_sizes.options[0].issues)
        self.assertEqual(empty_sizes.options[0].bid_size, 0)
        self.assertEqual(empty_sizes.options[0].ask_size, 0)
        self.assertIn("zero bid/ask size", empty_sizes.options[0].quality_notes)

    def test_research_keeps_price_iv_identity_and_terms_failures_hard(self):
        now, closed = ClosingQuoteClient.scan_time, ClosingQuoteClient.closing_time
        cases = (
            (dict(bid=2, ask=1), "crossed bid/ask market"),
            (dict(bid=0), "zero bid"),
            (dict(ask=None), "missing or invalid bid/ask"),
            (dict(OptionGreeks={"delta": .2}), "missing implied volatility"),
            (dict(OptionGreeks={"iv": float("nan")}), "missing implied volatility"),
            (dict(volume=None), "missing liquidity data"),
            (dict(optionRootSymbol="SPXW"), "option root does not match requested underlying"),
            (dict(adjustedFlag=True), "adjusted or nonstandard contract"),
            (dict(adjustedFlag=None), "adjustment status unverified"),
            (dict(optionCategory="MINI"), "adjusted or nonstandard contract"),
            (dict(optionMultiplier=10), "contract multiplier conflicts with verified series"),
            (dict(optionStyle="American"), "exercise style conflicts with verified series"),
            (dict(settlementType="PHYSICAL"), "settlement conflicts with verified series"),
        )
        for overrides, reason in cases:
            with self.subTest(reason=reason):
                raw = broker_leg(timeStamp=int(closed.timestamp()), **overrides)
                result = normalize_chain(chain({"Call": raw}, status="CLOSING", timestamp=closed),
                                         "XSP", EXPIRY, now=now, research_only=True)
                self.assertFalse(result.options)
                self.assertIn(reason, result.rejected[0].issues)
        ambiguous = normalize_chain(chain({"Call": broker_leg(root="XND")}, status="CLOSING"),
                                     "XND", EXPIRY, now=now, research_only=True)
        self.assertIn("unverified settlement time", ambiguous.rejected[0].issues)
        wrong_expiry = chain({"Call": broker_leg()}, status="CLOSING", timestamp=closed)
        wrong_expiry["OptionChainResponse"]["SelectedED"]["day"] = 19
        result = normalize_chain(wrong_expiry, "XSP", EXPIRY, now=now, research_only=True)
        self.assertIn("wrong expiration returned", result.rejected[0].issues)

    def test_research_rejects_any_future_chain_contract_or_underlying_timestamp(self):
        now = ClosingQuoteClient.scan_time
        future = now + timedelta(seconds=1)
        for chain_time, contract_time, spot_time, reason in (
                (future, NOW, NOW, "option chain: quote timestamp is in the future"),
                (NOW, future, NOW, "quote timestamp is in the future"),
                (NOW, NOW, future, "underlying quote timestamp is in the future")):
            with self.subTest(reason=reason):
                payload = chain({"Call": broker_leg(timeStamp=int(contract_time.timestamp()))},
                                status="CLOSING", timestamp=chain_time)
                result = normalize_chain(payload, "XSP", EXPIRY, now=now,
                                         spot_time=spot_time, research_only=True)
                self.assertFalse(result.options)
                self.assertIn(reason, result.rejected[0].issues)

    def test_research_does_not_accept_explicit_unrecognized_chain_status(self):
        for status in ("INVALID", "UNKNOWN", "EH_OPEN"):
            with self.subTest(status=status):
                payload = chain({"Call": broker_leg()}, status=status)
                result = normalize_chain(payload, "XSP", EXPIRY, now=ClosingQuoteClient.scan_time,
                                         research_only=True)
                self.assertFalse(result.options)
                self.assertEqual(result.rejected[0].quote_type, status)
                self.assertIn("unverified quote status", result.rejected[0].issues)
        for status in ("REALTIME", "DELAYED", "CLOSING", "EH_CLOSED", "EH_BEFORE_OPEN", None):
            with self.subTest(status=status):
                payload = chain({"Call": broker_leg()}, status=status)
                result = normalize_chain(payload, "XSP", EXPIRY, now=ClosingQuoteClient.scan_time,
                                         research_only=True)
                self.assertEqual(len(result.options), 1)
                self.assertTrue(result.options[0].research_only)

    def test_closing_data_reaches_real_scanner_without_retiming_or_live_reclassification(self):
        from src.pop_lab_scan import qualification, rescore, scan_symbol

        for missing_metadata in (False, True):
            with self.subTest(missing_metadata=missing_metadata):
                client = ClosingQuoteClient(missing_metadata=missing_metadata)
                strict = load_symbol(client, "XSP", 1, 45, now=client.scan_time, force_refresh=True)
                self.assertFalse(strict.quote_rows)
                self.assertFalse(strict.research_only)
                self.assertEqual([call[0] for call in client.calls], ["quote"])
                client.calls.clear()
                closing = load_symbol(client, "XSP", 1, 45, now=client.scan_time,
                                      allow_closing=True, force_refresh=True)
                self.assertEqual([call[0] for call in client.calls], ["quote", "expirations", "chain"])
                self.assertTrue(all(call[-1] is True for call in client.calls))
                self.assertTrue(closing.complete)
                self.assertTrue(closing.research_only)
                self.assertEqual(closing.spot_quote.quote_time, client.closing_time)
                self.assertEqual(closing.data_updated, client.closing_time)
                self.assertEqual(len(closing.quote_rows), 6)
                self.assertTrue(all(row.research_only and not row.issues for row in closing.quote_rows))
                self.assertTrue(all(row.quote_time == (None if missing_metadata else client.closing_time)
                                    for row in closing.quote_rows))
                settings = {"min_pop": 60, "min_rr": 0, "max_risk": 500,
                            "min_dte": 1, "max_dte": 45, "min_oi": 100,
                            "min_volume": 20, "max_spread": .25, "max_abs_delta": .5,
                            "assignment_free": True, "cash_only": True,
                            "strategy": "Iron condor", "pricing": "Natural", "is_index": True}
                batch = scan_symbol("XSP", closing.spot, closing.quote_rows, client.scan_time, settings)
                self.assertEqual(batch.contracts_analyzed, 6)
                self.assertGreater(batch.evaluated, 0)
                self.assertTrue(batch.candidates)
                qualifying = [candidate for candidate in batch.candidates if not qualification(candidate, settings)]
                self.assertTrue(qualifying)
                self.assertTrue(all(candidate.research_only for candidate in qualifying))
                self.assertTrue(all(rescore(candidate, settings).research_only for candidate in qualifying))
                self.assertTrue(all(candidate.analysis.valuation_time == client.scan_time for candidate in qualifying))

    def test_research_failure_keeps_closing_provenance_and_does_not_use_offline_cache(self):
        class FailedExpirations(ClosingQuoteClient):
            def get_option_expirations(self, symbol, force_refresh=False):
                raise OSError("option expiration read unavailable")

        client = FailedExpirations()
        failed = load_symbol(client, "XSP", 1, 45, now=client.scan_time, allow_closing=True)
        self.assertTrue(failed.research_only)
        self.assertFalse(failed.complete)
        self.assertEqual(failed.spot_quote.quote_status, "CLOSING")
        self.assertEqual(failed.data_updated, client.closing_time)
        self.assertFalse(failed.quote_rows)
        self.assertTrue(any("option expiration read unavailable" in warning for warning in failed.warnings))
        client.is_offline = True
        offline = load_symbol(client, "XSP", 1, 45, now=client.scan_time, allow_closing=True)
        self.assertFalse(offline.quote_rows)
        self.assertIsNone(offline.spot_quote)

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
