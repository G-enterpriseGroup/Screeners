"""Resumable Pop jobs exercise real broker normalization, models and SQLite."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import math
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from src import pop_lab_jobs
from src.pop_lab_jobs import ScanJob, job_signature, replay_recorded_job, start_job
from src.pop_lab_math import analyze
from tests.test_pop_lab_data import broker_leg, chain, quote


CLOSED = datetime(2026, 12, 14, 21, tzinfo=timezone.utc)
NOW = CLOSED + timedelta(hours=4)
EXPIRIES = (date(2026, 12, 18), date(2026, 12, 25))
SETTINGS = {
    "min_pop": 1, "min_rr": 0, "max_risk": 1000, "max_contracts": 1,
    "min_dte": 1, "max_dte": 14, "min_oi": 100, "min_volume": 20,
    "max_spread": .25, "max_abs_delta": 1, "min_em_protection": 0,
    "assignment_free": True, "cash_only": False, "strategy": "Long straddle",
    "pricing": "Natural", "mode": "Strict Mode", "fee_per_contract": 0,
    "allow_closing": True,
}


def legacy_pack(value):
    """The original v2 wire encoder, independent of optimized codec helpers."""
    import dataclasses
    import zlib
    def encode(item):
        if dataclasses.is_dataclass(item):
            return {"type":type(item).__name__,"fields":{
                field.name:encode(getattr(item,field.name)) for field in dataclasses.fields(item)}}
        if isinstance(item,datetime):
            return {"datetime":item.isoformat()}
        if isinstance(item,date):
            return {"date":item.isoformat()}
        if isinstance(item,tuple):
            return {"tuple":[encode(part) for part in item]}
        if isinstance(item,list):
            return [encode(part) for part in item]
        if isinstance(item,dict):
            return {str(key):encode(part) for key,part in item.items()}
        return item
    return zlib.compress(json.dumps(encode(value),separators=(",",":"),allow_nan=False).encode(),level=3)


class RecordedClosingClient:
    """Stable historical inputs, with explicit original closing timestamps."""
    is_offline = False

    def __init__(self, *, expiries=EXPIRIES, dense_symbol=None, fail_symbols=()):
        self.calls = []
        self.expiries = expiries
        self.dense_symbol = dense_symbol
        self.fail_symbols = set(fail_symbols)

    def get_quote(self, symbol, force_refresh=False):
        self.calls.append(("quote", symbol, force_refresh))
        if symbol in self.fail_symbols:
            raise OSError("recorded underlying unavailable")
        payload = quote(status="CLOSING", timestamp=CLOSED,
                        security_type="INDX" if symbol in {"XSP", "MRUT"} else "EQ")
        payload["QuoteResponse"]["QuoteData"][0]["Product"]["symbol"] = symbol
        return payload

    def get_option_expirations(self, symbol, force_refresh=False):
        self.calls.append(("expirations", symbol, force_refresh))
        return {"OptionExpireDateResponse": {"ExpirationDate": [
            {"year": expiry.year, "month": expiry.month, "day": expiry.day}
            for expiry in reversed(self.expiries)]}}

    def get_option_chain(self, symbol, year, month, day, *, no_of_strikes,
                         chain_type, force_refresh=False):
        expiry = date(year, month, day)
        self.calls.append(("chain", symbol, expiry, no_of_strikes, chain_type, force_refresh))
        strikes = range(686, 727) if symbol == self.dense_symbol else (706,)
        pairs = []
        for strike in strikes:
            for kind in ("CALL", "PUT"):
                raw = broker_leg(kind, root=symbol, strikePrice=strike,
                                 bid=2.4, ask=2.5, timeStamp=int(CLOSED.timestamp()),
                                 volume=300, openInterest=1000,
                                 osiKey=f"{symbol}{expiry:%y%m%d}{kind[0]}{strike * 1000:08d}")
                pairs.append({kind.title(): raw})
        payload = chain(*pairs, status="CLOSING", timestamp=CLOSED)
        payload["OptionChainResponse"]["SelectedED"] = {
            "year": year, "month": month, "day": day}
        return payload


class BatchClosingClient(RecordedClosingClient):
    def __init__(self, *, batch_error=False, missing=(), dense=False, **kwargs):
        super().__init__(**kwargs)
        self.batch_error, self.missing, self.dense = batch_error, set(missing), dense

    def get_quote(self, symbol, force_refresh=False):
        if "," not in symbol:
            return super().get_quote(symbol, force_refresh)
        requested = symbol.split(",")
        self.calls.append(("batch", tuple(requested), force_refresh))
        if self.batch_error:
            raise OSError("batch endpoint unavailable")
        records = []
        for name in reversed(requested):
            if name in self.missing:
                continue
            payload = quote(status="CLOSING", timestamp=CLOSED,
                            security_type="INDX" if name in {"XSP", "MRUT"} else "EQ")
            record = payload["QuoteResponse"]["QuoteData"][0]
            record["Product"]["symbol"] = name
            records.append(record)
        return {"QuoteResponse": {"QuoteData": records}}

    def get_option_chain(self, symbol, year, month, day, *, no_of_strikes, chain_type, force_refresh=False):
        if self.dense:
            self.dense_symbol = symbol
        return super().get_option_chain(symbol, year, month, day, no_of_strikes=no_of_strikes,
                                        chain_type=chain_type, force_refresh=force_refresh)


class LiveExpiryClient(RecordedClosingClient):
    """Synthetic live source whose clock can naturally outgrow the spot TTL."""
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.clock = CLOSED - timedelta(hours=6)
        self.invalid_quote = False

    def get_quote(self, symbol, force_refresh=False):
        self.calls.append(("quote", symbol, force_refresh))
        if self.invalid_quote:
            return {}
        return quote(status="REALTIME", timestamp=self.clock, security_type="INDX")

    def get_option_chain(self, symbol, year, month, day, *, no_of_strikes,
                         chain_type, force_refresh=False):
        expiry = date(year, month, day)
        self.calls.append(("chain", symbol, expiry, no_of_strikes, chain_type, force_refresh))
        pairs = [{kind.title(): broker_leg(kind, root=symbol, strikePrice=strike,
                    bid=2.4, ask=2.5, timeStamp=int(self.clock.timestamp()),
                    volume=300, openInterest=1000,
                    osiKey=f"{symbol}{expiry:%y%m%d}{kind[0]}{strike * 1000:08d}")}
                 for strike in (706, 707, 708) for kind in ("CALL", "PUT")]
        payload = chain(*pairs, status="REALTIME", timestamp=self.clock)
        payload["OptionChainResponse"]["SelectedED"] = {"year": year, "month": month, "day": day}
        return payload


def identity(candidate):
    return (candidate.symbol, candidate.strategy, candidate.expiry,
            tuple((leg.action, leg.kind, leg.strike, leg.quantity)
                  for leg in candidate.legs))


class PopLabJobTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pop-job-test-")
        self.addCleanup(self.directory.cleanup)
        real_mkdtemp = tempfile.mkdtemp
        self.temp_patch = patch.object(pop_lab_jobs.tempfile, "mkdtemp",
                                       side_effect=lambda **kwargs: real_mkdtemp(
                                           dir=self.directory.name, **kwargs))
        self.temp_patch.start()
        self.addCleanup(self.temp_patch.stop)

    def complete(self, job, client, *, max_reads=8, max_models=50, bound=2000):
        for _ in range(bound):
            status = job.advance(client, max_reads=max_reads, max_models=max_models,
                                 seconds=2, now=NOW)
            if status["state"].startswith(("COMPLETE", "QUICK COMPLETE")):
                return status
        self.fail(f"job failed to complete: {job.summary()}")

    def stable_database_bytes(self, job):
        import gc
        # A closed WAL connection may checkpoint during later cyclic collection.
        # Flush those writes before measuring whether replay changed the source.
        gc.collect()
        connection = sqlite3.connect(job.path)
        try:
            self.assertEqual(connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)
        finally:
            connection.close()
        return Path(job.path).read_bytes()

    @staticmethod
    def logical_database(job):
        connection = sqlite3.connect(job.path)
        try:
            return tuple(connection.iterdump())
        finally:
            connection.close()

    @staticmethod
    def modern_settings(**overrides):
        return {**SETTINGS, "filter_policy_version": 2, "min_pop_enabled": False,
                "min_rr_enabled": False, "max_risk_enabled": True, "min_volume_enabled": False,
                "strategy_enabled": True, "scan_depth": "Deep", **overrides}

    def test_live_stale_header_reprepares_before_pending_dates_and_checkpoint_resume(self):
        for modern in (False, True):
            with self.subTest(modern=modern):
                settings = self.modern_settings() if modern else {**SETTINGS, "scan_depth": "Deep"}
                client = LiveExpiryClient()
                job = start_job(["XSP"], settings)
                saved_settings = job.settings()
                job.advance(client, max_reads=2, max_models=1, now=client.clock)
                self.assertEqual([call[0] for call in client.calls], ["quote", "expirations"])
                client.clock += timedelta(minutes=6)
                before = len(client.calls)
                refreshed = job.advance(client, max_reads=3, max_models=1, now=client.clock)
                self.assertEqual([call[0] for call in client.calls[before:]], ["quote", "expirations"])
                self.assertLessEqual(len(client.calls)-before, 3)
                self.assertEqual(refreshed["state"], "RUNNING")
                self.assertEqual(job.observations(["XSP"])["XSP"].spot_quote.quote_time, client.clock)
                self.assertEqual(job.settings(), saved_settings)
                with job._connect() as connection:
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM units WHERE status='PENDING'").fetchone()[0], 2)
                    path = Path(self.directory.name) / f"live-resume-{modern}.sqlite"
                    with sqlite3.connect(path) as backup:
                        connection.backup(backup)
                resumed = ScanJob(str(path), job.generation)
                for _ in range(12):
                    before = len(client.calls)
                    summary = resumed.advance(client, max_reads=3, max_models=20, now=client.clock)
                    self.assertLessEqual(len(client.calls)-before, 3)
                    if summary["state"].startswith("COMPLETE"):
                        break
                self.assertEqual(summary["state"], "COMPLETE")
                self.assertEqual(summary["failed"], 0)
                self.assertEqual(summary["done"], 2)
                self.assertEqual({call[2] for call in client.calls if call[0] == "chain"}, set(EXPIRIES))
                self.assertEqual(sum(call[0] == "quote" for call in client.calls), 2)
                self.assertEqual(job.summary()["done"], 0)
                self.assertTrue(resumed.query() or resumed.query(qualified=False))

    def test_caught_stale_repreparation_failure_retires_only_pending_dates(self):
        dates = (*EXPIRIES, date(2027, 1, 1))
        for modern in (False, True):
            with self.subTest(modern=modern):
                settings = (self.modern_settings(max_dte=30) if modern
                            else {**SETTINGS, "scan_depth": "Deep", "max_dte": 30})
                client = LiveExpiryClient(expiries=dates)
                job = start_job(["XSP"], settings)
                saved_settings = job.settings()
                job.advance(client, max_reads=2, max_models=1, now=client.clock)
                job.advance(client, max_reads=2, max_models=1, now=client.clock)
                with job._connect() as connection:
                    original = {row["expiry"]: dict(row) for row in connection.execute("SELECT * FROM units")}
                    self.assertEqual([row["status"] for row in original.values()].count("LOADED"), 2)
                calls = list(client.calls)
                client.clock += timedelta(minutes=6)
                with patch.object(pop_lab_jobs, "prepare_symbol", side_effect=RuntimeError("source preparation failed")):
                    job.advance(client, max_reads=3, max_models=1, now=client.clock)
                self.assertEqual(client.calls, calls)
                with job._connect() as connection:
                    rows = {row["expiry"]: dict(row) for row in connection.execute("SELECT * FROM units")}
                    self.assertEqual(connection.execute("SELECT status,header FROM symbols").fetchone()[0], "FAILED")
                    for expiry, previous in original.items():
                        if previous["status"] == "PENDING":
                            self.assertEqual(rows[expiry]["status"], "FAILED")
                            self.assertEqual(rows[expiry]["reason"], "source preparation failed")
                        else:
                            self.assertIn(rows[expiry]["status"], {"LOADED", "COMPLETE"})
                            self.assertEqual(rows[expiry]["source"], previous["source"])
                            self.assertEqual(rows[expiry]["valuation"], previous["valuation"])
                            if previous["cursor"] is not None:
                                self.assertEqual(rows[expiry]["cursor"], previous["cursor"])
                for _ in range(8):
                    summary = job.advance(client, max_reads=0, max_models=20, now=client.clock)
                    if summary["state"].startswith("COMPLETE"):
                        break
                self.assertEqual(summary["state"], "COMPLETE WITH DATA GAPS")
                self.assertEqual((summary["done"], summary["failed"]), (2, 1))
                self.assertEqual(client.calls, calls)
                self.assertEqual(job.settings(), saved_settings)

    def test_invalid_packed_stale_repreparation_fails_closed_without_retry_loop(self):
        for modern in (False, True):
            with self.subTest(modern=modern):
                settings = self.modern_settings() if modern else {**SETTINGS, "scan_depth": "Deep"}
                client = LiveExpiryClient()
                job = start_job(["XSP"], settings)
                job.advance(client, max_reads=2, max_models=1, now=client.clock)
                client.clock += timedelta(minutes=6)
                client.invalid_quote = True
                for _ in range(8):
                    before = len(client.calls)
                    summary = job.advance(client, max_reads=3, max_models=20, now=client.clock)
                    self.assertLessEqual(len(client.calls)-before, 3)
                    if summary["state"].startswith("COMPLETE"):
                        break
                self.assertEqual(summary["state"], "COMPLETE WITH DATA GAPS")
                self.assertEqual((summary["failed"], summary["tickers_failed"]), (2, 1))
                self.assertEqual([call[0] for call in client.calls], ["quote", "expirations", "quote"])
                self.assertFalse(job.query())
                self.assertTrue(all(row["status"] == "FAILED" for row in job.audit()))

    def test_legacy_signatures_and_scope_remain_exactly_compatible(self):
        from src.pop_lab_background import criteria_signature
        self.assertEqual(job_signature(["XSP"], SETTINGS), "2c1bd08adf238000fcab2fa33b1da336ca6dbf33a87854443356f3cbf0350c81")
        self.assertEqual(pop_lab_jobs._source_scope(["XSP"], SETTINGS), "6a02f8bf8a416e1d41d853ca58876f90a44c873eead17a049f6924308a155e3c")
        self.assertEqual(criteria_signature(["XSP"], SETTINGS), "0b25e92e814c065c39cab76bc2108077e996db4765d0bb5f5c41cfac207ad0fc")
        source = start_job(["XSP"], dict(SETTINGS))
        self.complete(source, RecordedClosingClient())
        replay = replay_recorded_job(source, ["XSP"], dict(SETTINGS))
        self.assertFalse(replay.summary()["expiration_scope_limited"])
        self.assertNotIn("expiration_scope_limited", replay.summary()["recorded_coverage"])

    def test_modern_market_job_reads_all_dates_beyond_730_and_preserves_unknown_liquidity(self):
        today = NOW.astimezone(timezone(timedelta(hours=-5))).date()
        dates = (*EXPIRIES, today+timedelta(days=731), today+timedelta(days=1095))
        class SparseClient(RecordedClosingClient):
            def get_option_chain(self, *args, **kwargs):
                payload = super().get_option_chain(*args, **kwargs)
                for pair in payload["OptionChainResponse"]["OptionPair"]:
                    for raw in pair.values():
                        raw["volume"] = None
                        raw["openInterest"] = None
                return payload
        client = SparseClient(expiries=dates)
        settings = self.modern_settings()
        job = start_job(["XSP"], settings)
        done = self.complete(job, client)
        self.assertEqual(done["state"], "COMPLETE")
        self.assertGreater(done["evaluated"], 0)
        self.assertEqual({call[2] for call in client.calls if call[0] == "chain"}, set(dates))
        self.assertEqual(len([call for call in client.calls if call[0] == "chain"]), len(dates))
        with job._connect() as connection:
            units = connection.execute("SELECT source FROM units").fetchall()
            self.assertEqual(len(units), len(dates))
            for unit in units:
                loaded = pop_lab_jobs._unpack(unit[0])
                self.assertTrue(all(not q.issues and q.volume is None and q.open_interest is None for q in loaded.quote_rows))
                self.assertTrue(all("missing liquidity data" in q.quality_notes for q in loaded.quote_rows))

    def test_modern_volume_switch_distinguishes_unknown_from_observed_zero(self):
        for volume, enabled, threshold, modeled in ((None, False, 1, True), (0, False, 1, True),
                (None, True, 0, False), (0, True, 0, True), (0, True, 1, False), (1, True, 1, True)):
            with self.subTest(volume=volume, enabled=enabled, threshold=threshold):
                class SparseClient(RecordedClosingClient):
                    def get_option_chain(self, *args, **kwargs):
                        payload = super().get_option_chain(*args, **kwargs)
                        for pair in payload["OptionChainResponse"]["OptionPair"]:
                            for raw in pair.values():
                                raw["volume"] = volume
                                raw["openInterest"] = None
                        return payload
                settings = self.modern_settings(min_volume=threshold, min_volume_enabled=enabled)
                job = start_job(["XSP"], settings)
                done = self.complete(job, SparseClient(expiries=EXPIRIES[:1]))
                self.assertEqual(done["evaluated"] > 0, modeled)
                self.assertEqual(done["qualified"] > 0, modeled)
                if not modeled:
                    self.assertTrue(any("Option volume" in key for key in done["rejections"]))

    def test_modern_recorded_broadening_is_private_and_keeps_original_window_through_nested_replay(self):
        source = start_job(["XSP"], dict(SETTINGS))
        self.complete(source, RecordedClosingClient())
        before = self.stable_database_bytes(source)
        logical = self.logical_database(source)
        class NoMarket:
            def __getattr__(self, name): raise AssertionError("Frozen comparison attempted a market read")
        replay = replay_recorded_job(source, ["XSP"], self.modern_settings())
        self.assertNotEqual(replay.path, source.path)
        done = self.complete(replay, NoMarket())
        self.assertEqual(done["state"], "COMPLETE WITH DATA GAPS")
        self.assertTrue(done["expiration_scope_limited"])
        self.assertEqual((done["source_min_dte"], done["source_max_dte"]), (1, 14))
        self.assertFalse(done["source_coverage_complete"])
        self.assertEqual(done["recorded_coverage"]["captured_dates"], 2)
        self.assertEqual(done["recorded_coverage"]["missing_dates"], 0)
        self.assertTrue(done["recorded_coverage"]["partial"])
        self.assertEqual({row["expiry"] for row in replay.audit() if row["expiry"]}, {d.isoformat() for d in EXPIRIES})
        nested = replay_recorded_job(replay, ["XSP"], self.modern_settings(max_risk_enabled=False))
        nested_done = self.complete(nested, NoMarket())
        self.assertTrue(nested_done["expiration_scope_limited"])
        self.assertEqual((nested_done["source_min_dte"], nested_done["source_max_dte"]), (1, 14))
        self.assertEqual(nested_done["recorded_coverage"], done["recorded_coverage"])
        self.assertEqual(self.logical_database(source), logical)
        self.assertEqual(Path(source.path).read_bytes(), before)

    def test_modern_recorded_pause_reopen_resume_keeps_flags_cursor_and_signature(self):
        source = start_job(["XSP"], dict(SETTINGS))
        self.complete(source, RecordedClosingClient(dense_symbol="XSP"))
        settings = self.modern_settings()
        replay = replay_recorded_job(source, ["XSP"], settings)
        class NoMarket:
            def __getattr__(self, name): raise AssertionError("Frozen comparison attempted a market read")
        replay.advance(NoMarket(), max_reads=8, max_models=1, now=NOW)
        with replay._connect() as connection:
            unit = connection.execute("SELECT * FROM units WHERE cursor IS NOT NULL LIMIT 1").fetchone()
            self.assertIsNotNone(unit)
            loaded = pop_lab_jobs._unpack(unit["source"])
            cursor = pop_lab_jobs._unpack(unit["cursor"])
            before = tuple(connection.execute("SELECT expiry,cursor FROM units ORDER BY expiry").fetchall())
        replay.set_paused(True)
        reopened = ScanJob(replay.path, replay.generation)
        self.assertTrue(reopened.valid())
        self.assertEqual(reopened.signature(), job_signature(["XSP"], settings))
        self.assertEqual(reopened.settings(), {k:v for k,v in settings.items() if k != "scan_depth"})
        self.assertEqual(reopened.advance(NoMarket(), max_reads=8, max_models=10, now=NOW)["state"], "PAUSED")
        with reopened._connect() as connection:
            self.assertEqual(tuple(connection.execute("SELECT expiry,cursor FROM units ORDER BY expiry").fetchall()), before)
        changed = {**reopened.settings(), "min_volume_enabled": True,
                   "earnings_date": loaded.spot_quote.earnings_date, "is_index": True}
        with self.assertRaisesRegex(ValueError, "cursor does not match"):
            pop_lab_jobs.scan_page("XSP", loaded.spot, loaded.quote_rows, datetime.fromisoformat(unit["valuation"]),
                                   changed, cursor=cursor, max_attempts=1)
        reopened.set_paused(False)
        done = self.complete(reopened, NoMarket())
        self.assertTrue(done["state"].startswith("COMPLETE"))
        self.assertEqual(reopened.signature(), job_signature(["XSP"], settings))

    def test_modern_replay_preserves_legacy_missing_liquidity_exclusions(self):
        class MissingCallVolume(RecordedClosingClient):
            def get_option_chain(self, *args, **kwargs):
                payload = super().get_option_chain(*args, **kwargs)
                payload["OptionChainResponse"]["OptionPair"][0]["Call"]["volume"] = None
                return payload
        source = start_job(["XSP"], dict(SETTINGS))
        self.complete(source, MissingCallVolume(expiries=EXPIRIES[:1]))
        original = self.logical_database(source)
        replay = replay_recorded_job(source, ["XSP"], self.modern_settings())
        with replay._connect() as connection:
            loaded = pop_lab_jobs._unpack(connection.execute("SELECT source FROM units LIMIT 1").fetchone()[0])
            excluded = [q for q in loaded.quote_rows if q.issues]
            self.assertEqual(len(excluded), 1)
            self.assertIn("missing liquidity data", excluded[0].issues)
            self.assertEqual(excluded[0].volume, None)
            self.assertTrue(connection.execute("SELECT 1 FROM diagnostics WHERE reason=?",
                ("RECORDED SOURCE EXCLUSION // missing liquidity data",)).fetchone())
        self.assertEqual(self.logical_database(source), original)

    def ranked_query_fixture(self):
        """Store real modeled contract variants to exercise SQL beyond one page."""
        client = RecordedClosingClient(expiries=EXPIRIES[:1])
        job = start_job(["XSP"], dict(SETTINGS))
        self.complete(job, client)
        base = job.query()[0]

        def candidate(symbol, score, put_strike, call_strike=None, expiry=EXPIRIES[0]):
            call_strike = put_strike if call_strike is None else call_strike
            quotes = tuple(replace(q, symbol=symbol, root_symbol=symbol, expiration=expiry,
                                   strike=put_strike if q.kind == "PUT" else call_strike,
                                   settlement_time=q.settlement_time.replace(year=expiry.year, month=expiry.month, day=expiry.day),
                                   exercise_style="EUROPEAN" if symbol in {"XSP", "MRUT"} else "AMERICAN",
                                   settlement="CASH" if symbol in {"XSP", "MRUT"} else "PHYSICAL",
                                   osi_key=f"{symbol}{expiry:%y%m%d}{q.kind[0]}{round((put_strike if q.kind == 'PUT' else call_strike)*1000):08d}")
                           for q in base.quotes)
            legs = tuple(q.to_leg("BUY") for q in quotes)
            analysis = analyze(legs, spot=base.spot, atm_iv=base.atm_iv, valuation_time=NOW,
                               settlement_time=quotes[0].settlement_time)
            return replace(base, symbol=symbol, strategy=analysis.strategy, expiry=expiry,
                           quotes=quotes, legs=legs, analysis=analysis, score=score,
                           is_index=symbol in {"XSP", "MRUT"})

        records = [(f"leader-{index:03}", candidate("XSP", 100. if index < 2 else 99.-index/100,
                                                    700.+index/10), True)
                   for index in range(150)]
        records.extend((
            ("other-symbol", candidate("MRUT", 10., 706.), True),
            ("other-strategy", candidate("XSP", 9., 700., 710.), True),
            ("other-date", candidate("XSP", 8., 706., expiry=EXPIRIES[1]), True),
            ("rejected-only", candidate("QQQ", 7., 706.), False),
        ))
        with sqlite3.connect(job.path) as connection:
            connection.execute("DELETE FROM results")
            for row_id, modeled, qualified in reversed(records):
                ratio = modeled.effective_reward_risk
                reasons = () if qualified else ("POP below selected minimum",)
                connection.execute("INSERT INTO results VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                    row_id, modeled.symbol, modeled.expiry.isoformat(), int(qualified), modeled.score,
                    modeled.analysis.pop*100, ratio if ratio is not None and math.isfinite(ratio) else None,
                    int(ratio is not None and math.isinf(ratio)), int(modeled.research_only), len(reasons),
                    pop_lab_jobs._pack(replace(modeled, reasons=reasons)), modeled.strategy,
                    pop_lab_jobs._pack(reasons)))
        return job, records

    def test_ranked_search_reuses_captured_sources_and_keeps_every_expiry(self):
        client=RecordedClosingClient()
        original=start_job(["XSP"],dict(SETTINGS))
        self.complete(original,client)
        before=list(client.calls)
        ranked=start_job(["XSP"],{**SETTINGS,"scan_depth":"Deep","search_mode":"Ranked","ranked_version":1},previous=original)
        summary=self.complete(ranked,client)
        self.assertEqual(client.calls,before)
        self.assertEqual((summary["requested"],summary["n"],summary["done"]),(1,len(EXPIRIES),len(EXPIRIES)))
        self.assertEqual(summary["search_mode"],"Ranked")
        self.assertEqual(summary["ranked_limit"],64)
        self.assertFalse(summary["combination_search_exhaustive"])
        self.assertLessEqual(summary["evaluated"],64*len(EXPIRIES))
        self.assertEqual((summary["pending"],summary["active"]),(0,0))
        self.assertTrue(ranked.query() or ranked.query(qualified=False))
        self.assertFalse(any("Full-strike work complete" in note["reason"] for note in summary["coverage_notes"]))

    def test_grouped_page_matches_legacy_sort_for_every_filter_and_offset(self):
        job,_=self.ranked_query_fixture()
        for qualified in (True,False):
            order="score DESC,id" if qualified else "failure_count,score DESC,id"
            for filters in ({},{"symbol":"XSP"},{"strategy":"Long straddle"},{"symbol":"MRUT","strategy":"Long straddle"}):
                for offset in (0,1,2,10):
                    where,parameters=job._result_filter(qualified,filters.get("symbol",""),filters.get("strategy",""))
                    sql=f"SELECT payload FROM (SELECT *,ROW_NUMBER() OVER (PARTITION BY symbol,strategy,expiry ORDER BY {order}) AS position FROM results WHERE {where}) WHERE position=1 ORDER BY {order} LIMIT ? OFFSET ?"
                    with job._connect() as connection:
                        expected=[pop_lab_jobs._unpack(row[0]) for row in connection.execute(sql,(*parameters,2,offset))]
                    self.assertEqual(job.query(qualified=qualified,grouped=True,limit=2,offset=offset,**filters),expected)

    def test_grouping_uses_global_ranked_groups_before_the_hundred_row_limit(self):
        job, records = self.ranked_query_fixture()
        flat = job.query()
        self.assertEqual(len(flat), 100)
        self.assertEqual({(row.symbol, row.strategy, row.expiry) for row in flat},
                         {("XSP", "Long straddle", EXPIRIES[0])})
        grouped = job.query(grouped=True)
        self.assertEqual(len(grouped), 4)
        self.assertEqual({(row.symbol, row.strategy, row.expiry) for row in grouped}, {
            ("XSP", "Long straddle", EXPIRIES[0]), ("MRUT", "Long straddle", EXPIRIES[0]),
            ("XSP", "Long strangle", EXPIRIES[0]), ("XSP", "Long straddle", EXPIRIES[1])})
        # Equal-scored leaders were inserted in reverse ID order; the stable lower ID wins.
        expected = records[0][1]
        self.assertEqual(identity(grouped[0]), identity(expected))
        self.assertEqual(grouped[0].score, 100.)
        self.assertEqual([identity(row) for row in job.query(grouped=True)],
                         [identity(row) for row in grouped])
        self.assertEqual(job.result_count(grouped=True), 4)
        self.assertEqual(len(job.query(grouped=True, limit=2, offset=2)), 2)

    def test_all_match_pagination_preserves_every_contract_variant(self):
        job, records = self.ranked_query_fixture()
        expected = {identity(row) for _, row, qualified in records if qualified}
        self.assertEqual(job.result_count(), 153)
        pages = [job.query(offset=offset) for offset in (0, 100, 200)]
        self.assertEqual([len(page) for page in pages], [100, 53, 0])
        retained = [row for page in pages for row in page]
        self.assertEqual(len(retained), 153)
        self.assertEqual({identity(row) for row in retained}, expected)
        self.assertEqual(len({identity(row) for row in retained}), 153)
        self.assertEqual(sum(row.symbol == "XSP" and row.strategy == "Long straddle"
                             and row.expiry == EXPIRIES[0] for row in retained), 150)
        self.assertEqual(len(job.query(limit=10000)), 100)

    def test_legacy_summary_index_upgrade_preserves_results_and_read_only_summary(self):
        job, _ = self.ranked_query_fixture()
        with job._connect() as connection:
            connection.execute("DROP INDEX result_summary_cover")
            connection.execute("UPDATE results SET pop=NULL,rr=NULL WHERE id='leader-000'")
            connection.execute("UPDATE results SET unbounded=1,research=1 WHERE qualified=0")
            records = [tuple(row) for row in connection.execute("SELECT * FROM results ORDER BY id")]
        queries = []
        connect = ScanJob._connect
        def traced(instance):
            connection = connect(instance)
            connection.set_trace_callback(queries.append)
            return connection
        with patch.object(ScanJob, "_connect", traced):
            before = job.summary()
        aggregate = next(sql for sql in queries if "MAX(pop)" in sql)
        with job._connect() as connection:
            self.assertFalse(connection.execute("SELECT 1 FROM sqlite_master WHERE name='result_summary_cover'").fetchone())
        # An active worker upgrades a legacy database; passive display never does.
        job.advance(object(), max_reads=0, max_models=1, now=NOW)
        self.assertEqual(job.summary(), before)
        with job._connect() as connection:
            self.assertEqual([tuple(row) for row in connection.execute("SELECT * FROM results ORDER BY id")], records)
            plan = " ".join(row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + aggregate))
            self.assertIn("COVERING INDEX result_summary_cover", plan)

    def test_streaming_export_keeps_every_qualifier_in_exact_paged_order(self):
        job, _ = self.ranked_query_fixture()
        expected = [row for offset in range(0,job.result_count(),100) for row in job.query(offset=offset)]
        with patch.object(ScanJob,"query",side_effect=AssertionError("Export must not repeatedly page with OFFSET")):
            from src.pop_lab_jobs import _encode
            self.assertEqual([json.loads(row) for row in job.iter_candidate_json()],[_encode(row) for row in expected])
        self.assertEqual(len(expected),153)
        replaced = start_job(["XSP"],SETTINGS,previous=job,refresh=True)
        self.assertFalse(job.valid())
        self.assertEqual(list(job.iter_candidate_json()),[])

    def test_global_result_filters_counts_and_options_are_sql_safe(self):
        job, _ = self.ranked_query_fixture()
        self.assertEqual(job.result_options(), {"symbols": ["MRUT", "XSP"],
                                                "strategies": ["Long straddle", "Long strangle"]})
        self.assertEqual(job.result_count(symbol="MRUT"), 1)
        self.assertEqual([row.symbol for row in job.query(symbol="MRUT")], ["MRUT"])
        self.assertEqual(job.result_count(symbol="XSP", strategy="Long straddle"), 151)
        self.assertEqual(job.result_count(grouped=True, symbol="XSP", strategy="Long straddle"), 2)
        self.assertEqual(len(job.query(grouped=True, symbol="XSP", strategy="Long straddle")), 2)
        self.assertEqual(job.result_count(strategy="Long strangle"), 1)
        self.assertEqual([row.strategy for row in job.query(strategy="Long strangle")], ["Long strangle"])
        for filters in ({"symbol": "XSP' OR 1=1 --"}, {"strategy": "Long straddle' OR 1=1 --"}):
            for grouped in (False, True):
                with self.subTest(filters=filters, grouped=grouped):
                    self.assertEqual(job.query(grouped=grouped, **filters), [])
                    self.assertEqual(job.result_count(grouped=grouped, **filters), 0)
        self.assertEqual(job.result_count(), 153)
        self.assertEqual(len(job.query(qualified=False, symbol="QQQ")), 1)

    def test_replaced_generation_exposes_no_grouped_or_filtered_results(self):
        first, _ = self.ranked_query_fixture()
        second = start_job(["XSP"], dict(SETTINGS), previous=first, refresh=True)
        self.assertFalse(first.valid())
        for grouped in (False, True):
            self.assertEqual(first.query(grouped=grouped, symbol="XSP", strategy="Long straddle"), [])
            self.assertEqual(first.result_count(grouped=grouped, symbol="XSP", strategy="Long straddle"), 0)
        self.assertEqual(first.result_options(), {"symbols": [], "strategies": []})
        self.assertEqual(second.result_count(), 0)
        self.assertEqual(second.result_options(), {"symbols": [], "strategies": []})

    def test_empty_counts_are_numeric_and_closing_sources_survive_zero_matches_and_replay(self):
        empty = start_job([], dict(SETTINGS)).summary()
        for key in ("n", "done", "failed", "pending", "active", "attempted", "evaluated",
                    "prefiltered", "contracts", "requested", "prepared", "tickers_done",
                    "tickers_failed", "qualified", "near", "unbounded"):
            self.assertEqual(empty[key], 0, key)
        self.assertFalse(empty["source_research"])
        self.assertFalse(empty["research"])
        client = RecordedClosingClient(expiries=EXPIRIES[:1])
        settings = {**SETTINGS, "max_risk": 1}
        first = start_job(["XSP"], settings)
        prepared = first.advance(client, max_reads=2, max_models=1, now=NOW)
        self.assertEqual([call[0] for call in client.calls], ["quote", "expirations"])
        self.assertTrue(prepared["source_research"])
        self.assertTrue(prepared["research"])
        self.assertEqual(prepared["qualified"], 0)
        status = self.complete(first, client)
        self.assertTrue(status["source_research"] and status["research"])
        self.assertEqual(status["qualified"] + status["near"], 0)
        replay = start_job(["XSP"], {**settings, "min_pop": 99}, previous=first)
        self.assertTrue(replay.summary()["source_research"])
        self.assertTrue(self.complete(replay, client)["research"])

    def test_presentation_controls_do_not_invalidate_search_signature_or_lose_stored_settings(self):
        presentation = {"auto_refresh": True, "refresh_seconds": 120, "credit_target": 75,
                        "debit_target": 25, "max_contracts": 10}
        signature = job_signature(["XSP"], SETTINGS)
        for key, value in presentation.items():
            with self.subTest(key=key):
                self.assertEqual(job_signature(["XSP"], {**SETTINGS, key: value}), signature)
        self.assertNotEqual(job_signature(["XSP"], {**SETTINGS, "min_pop": 2}), signature)
        self.assertNotEqual(job_signature(["XSP"], {**SETTINGS, "assignment_free": False}), signature)
        settings = {**SETTINGS, **presentation}
        job = start_job(["XSP"], settings)
        self.assertEqual(job.settings(), settings)
        self.assertEqual(job.signature(), signature)

    def test_contract_rejections_and_coverage_notes_are_persisted_once_per_expiry(self):
        class SparseContractClient(RecordedClosingClient):
            def get_option_chain(self, *args, **kwargs):
                payload = super().get_option_chain(*args, **kwargs)
                payload["OptionChainResponse"]["OptionPair"][0]["Call"]["volume"] = 0
                return payload

        client = SparseContractClient(expiries=EXPIRIES[:1], dense_symbol="XSP")
        job = start_job(["XSP"], dict(SETTINGS))
        done = self.complete(job, client, max_models=1)
        contract_counts = {key: value for key, value in done["rejections"].items()
                           if key.startswith("CONTRACT FILTER // ")}
        self.assertEqual(sum(contract_counts.values()), 1)
        notes = done["coverage_notes"]
        self.assertTrue(notes)
        self.assertEqual(len({(row["symbol"], row["expiry"], row["reason"]) for row in notes}), len(notes))
        self.assertTrue(any("Full-strike work complete" in row["reason"] for row in notes))
        self.assertFalse(any("in progress" in row["reason"] for row in notes))
        self.assertFalse(any(key.startswith("COVERAGE NOTE // ") for key in done["rejections"]))
        with sqlite3.connect(job.path) as connection:
            self.assertTrue(all(row[0] == 0 for row in connection.execute(
                "SELECT n FROM diagnostics WHERE reason LIKE 'COVERAGE NOTE // %'")))

    def test_unavailable_atm_coverage_reason_survives_with_no_candidates(self):
        class NoAtmClient(RecordedClosingClient):
            def get_option_chain(self, *args, **kwargs):
                payload = super().get_option_chain(*args, **kwargs)
                for pair in payload["OptionChainResponse"]["OptionPair"]:
                    for raw in pair.values():
                        raw["OptionGreeks"]["iv"] = 6.0
                return payload

        client = NoAtmClient(expiries=EXPIRIES[:1])
        done = self.complete(start_job(["XSP"], dict(SETTINGS)), client)
        self.assertEqual(done["qualified"] + done["near"], 0)
        self.assertTrue(any("paired ATM call/put implied volatility unavailable" in row["reason"]
                            for row in done["coverage_notes"]))

    def test_all_dates_complete_once_and_results_survive_a_new_handle(self):
        client = RecordedClosingClient()
        job = start_job(["XSP", "MRUT"], dict(SETTINGS))
        result = self.complete(job, client, max_reads=2, max_models=1)
        self.assertEqual(result["state"], "COMPLETE")
        self.assertEqual((result["requested"], result["n"], result["done"]), (2, 4, 4))
        self.assertEqual((result["attempted"], result["evaluated"], result["contracts"]), (4, 4, 8))
        self.assertEqual(result["qualified"], 4)
        call_counts = Counter((call[0], call[1]) for call in client.calls)
        for symbol in ("XSP", "MRUT"):
            self.assertEqual(call_counts[("quote", symbol)], 1)
            self.assertEqual(call_counts[("expirations", symbol)], 1)
            self.assertEqual(call_counts[("chain", symbol)], 2)
        for call in client.calls:
            self.assertTrue(call[-1])
            if call[0] == "chain":
                self.assertEqual(call[3:5], (None, "CALLPUT"))
        rows = ScanJob(job.path, job.generation).query()
        self.assertEqual(len({identity(row) for row in rows}), 4)
        self.assertEqual({row.expiry for row in rows}, set(EXPIRIES))
        self.assertTrue(all(row.research_only for row in rows))
        self.assertTrue(all(row.reliability_score <= 50 for row in rows))
        self.assertTrue(all("closing snapshot; not live" in row.reliability_notes for row in rows))
        for row in rows:
            self.assertEqual(row.analysis.valuation_time, NOW)
            self.assertTrue(all(q.research_only and q.quote_type == "CLOSING"
                                and q.quote_time == CLOSED and q.chain_time == CLOSED
                                for q in row.quotes))
            self.assertTrue(all(leg.quote_time == CLOSED for leg in row.legs))
        observations = job.observations(["XSP", "MRUT"])
        self.assertEqual(set(observations), {"XSP", "MRUT"})
        self.assertTrue(all(item.spot_quote.quote_time == CLOSED and item.research_only
                            for item in observations.values()))
        self.assertTrue(all("underlying: CLOSING underlying snapshot; not live" in row["reason"]
                            for row in job.audit()))
        before = list(client.calls)
        again = job.advance(client, now=NOW)
        self.assertEqual(again["attempted"], result["attempted"])
        self.assertEqual(len(job.query()), 4)
        self.assertEqual(client.calls, before)

    def test_pause_has_zero_market_io_and_resume_keeps_its_cursor(self):
        client = RecordedClosingClient(dense_symbol="XSP")
        job = start_job(["XSP", "MRUT"], dict(SETTINGS))
        job.advance(client, max_reads=3, max_models=1, seconds=2, now=NOW)
        job.set_paused(True)
        before = job.summary()
        calls = list(client.calls)
        rows = [identity(row) for row in job.query()]
        for _ in range(3):
            status = job.advance(client, max_reads=100, max_models=10000, now=NOW)
            self.assertEqual(status["state"], "PAUSED")
            self.assertEqual(status["attempted"], before["attempted"])
        self.assertEqual(client.calls, calls)
        self.assertEqual([identity(row) for row in job.query()], rows)
        job.set_paused(False)
        done = self.complete(job, client, max_models=7)
        self.assertEqual(done["done"], 4)
        self.assertEqual(done["attempted"], 84)
        self.assertEqual(len({identity(row) for row in job.query()}), 84)

    def test_dense_first_symbol_does_not_starve_later_symbols_or_dates(self):
        client = RecordedClosingClient(dense_symbol="XSP")
        job = start_job(["XSP", "MRUT"], dict(SETTINGS))
        fair = False
        for _ in range(40):
            job.advance(client, max_reads=2, max_models=1, seconds=2, now=NOW)
            audit = job.audit()
            if len(audit) == 4 and all(unit["attempted"] for unit in audit):
                fair = True
                first_dense = next(unit for unit in audit
                                   if unit["symbol"] == "XSP" and unit["expiry"] == EXPIRIES[0].isoformat())
                self.assertLess(first_dense["attempted"], 41)
                self.assertEqual(first_dense["status"], "LOADED")
                break
        self.assertTrue(fair, job.audit())

    def test_recorded_fork_preserves_original_database_and_fully_recalculates_exact_frozen_analysis(self):
        old_settings={**SETTINGS,"strategy":"Bull call debit spread","min_rr":1000,"min_pop":1}
        client=RecordedClosingClient(dense_symbol="XSP",expiries=EXPIRIES[:1])
        original=start_job(["XSP"],old_settings)
        self.complete(original,client,max_models=2000)
        old_results,old_signature=original.query(),original.signature()
        original_hash=hashlib.sha256(self.stable_database_bytes(original)).hexdigest()
        old_logical=self.logical_database(original)
        with original._connect() as connection:
            old_sources=[tuple(row) for row in connection.execute("SELECT symbol,expiry,source,valuation FROM units ORDER BY symbol,expiry")]
        settings={**old_settings,"mode":"High Probability Mode","relax_rr":True}
        replay=replay_recorded_job(original,["XSP"],settings)
        self.assertNotEqual(replay.path,original.path)
        self.assertNotEqual(replay.generation,original.generation)
        self.assertTrue(original.valid())
        self.assertEqual(original.signature(),old_signature)
        self.assertEqual(original.query(),old_results)
        self.assertEqual(hashlib.sha256(Path(original.path).read_bytes()).hexdigest(),original_hash)
        self.assertEqual(Path(replay.path).stat().st_mode & 0o777,0o600)
        self.assertEqual(Path(replay.path).parent.stat().st_mode & 0o777,0o700)
        with replay._connect() as connection:
            self.assertEqual(old_sources,[tuple(row) for row in connection.execute("SELECT symbol,expiry,source,valuation FROM units ORDER BY symbol,expiry")])
            self.assertTrue(all(row[0] is None and row[1]==row[2]==0 for row in connection.execute("SELECT cursor,attempted,evaluated FROM units")))
            self.assertEqual(replay._meta(connection,"source_origin_signature"),old_signature)
        self.assertEqual(replay.result_count(),0)
        class NoMarket:
            def __getattr__(self,name):
                raise AssertionError("Frozen replay accessed market client: "+name)
        summary=self.complete(replay,NoMarket(),max_models=2000)
        self.assertTrue(summary["source_frozen"])
        self.assertFalse(summary["recorded_coverage"]["partial"])
        self.assertGreater(summary["evaluated"],0)
        fresh=start_job(["XSP"],settings)
        fresh_summary=self.complete(fresh,RecordedClosingClient(dense_symbol="XSP",expiries=EXPIRIES[:1]),max_models=2000)
        self.assertEqual(summary["attempted"],fresh_summary["attempted"])
        self.assertEqual(summary["evaluated"],fresh_summary["evaluated"])
        def all_results(job):
            return [candidate for offset in range(0,job.result_count(),100) for candidate in job.query(offset=offset)]
        self.assertEqual(all_results(replay),all_results(fresh))
        self.assertEqual(replay.query(qualified=False),fresh.query(qualified=False))
        self.assertEqual(hashlib.sha256(Path(original.path).read_bytes()).hexdigest(),original_hash)
        self.assertEqual(self.logical_database(original),old_logical)

    def test_recorded_fork_freezes_pending_failed_and_missing_dates_with_explicit_coverage(self):
        client=RecordedClosingClient()
        original=start_job(["XSP","BAD","PENDING"],dict(SETTINGS))
        for _ in range(8):
            original.advance(client,max_reads=2,max_models=1,seconds=2,now=NOW)
            with original._connect() as connection:
                captured=connection.execute("SELECT COUNT(*) FROM units WHERE source IS NOT NULL").fetchone()[0]
            if captured:
                break
        with original._connect() as connection:
            good_header=pop_lab_jobs._unpack(connection.execute("SELECT header FROM symbols WHERE symbol='XSP'").fetchone()[0])
            failed_live=replace(good_header,symbol="BAD",research_only=False,spot_quote=replace(
                good_header.spot_quote,symbol="BAD",research_only=False,quote_status="REALTIME"))
            connection.execute("UPDATE symbols SET status='FAILED',reason='original discovery outage',header=? WHERE symbol='BAD'",
                               (pop_lab_jobs._pack(failed_live),))
            connection.execute("UPDATE symbols SET status='PENDING',header=NULL WHERE symbol='PENDING'")
            connection.execute("DELETE FROM units WHERE symbol IN ('BAD','PENDING')")
            # Keep one genuine date and leave the other uncaptured.
            connection.execute("UPDATE units SET source=NULL,status='PENDING',reason='original missing chain' WHERE symbol='XSP' AND expiry=?",(EXPIRIES[1].isoformat(),))
        before=hashlib.sha256(self.stable_database_bytes(original)).hexdigest()
        old_logical=self.logical_database(original)
        replay=replay_recorded_job(original,["XSP","BAD","PENDING"],{**SETTINGS,"relax_rr":True})
        class NoMarket:
            def __getattr__(self,name):raise AssertionError("market read attempted")
        done=self.complete(replay,NoMarket())
        self.assertEqual(done["state"],"COMPLETE WITH DATA GAPS")
        self.assertEqual(done["recorded_coverage"],dict(requested_symbols=3,captured_symbols=1,captured_dates=1,
            missing_symbols=2,missing_dates=1,partial=True))
        self.assertFalse(done["source_coverage_complete"])
        self.assertTrue(any("original discovery outage" in row["reason"] for row in replay.audit() if row["symbol"]=="BAD"))
        self.assertTrue(all("FROZEN SOURCE GAP" in row["reason"] for row in replay.audit() if row["status"]=="FAILED"))
        self.assertEqual(hashlib.sha256(Path(original.path).read_bytes()).hexdigest(),before)
        self.assertEqual(self.logical_database(original),old_logical)

    def test_recorded_fork_refuses_source_scope_signature_and_version_changes(self):
        source=start_job(["XSP","MRUT"],dict(SETTINGS))
        self.complete(source,RecordedClosingClient())
        for symbols,settings in ((["MRUT","XSP"],SETTINGS),(["XSP"],SETTINGS),
                (["XSP","MRUT"],{**SETTINGS,"min_dte":2}),(["XSP","MRUT"],{**SETTINGS,"max_dte":45}),
                (["XSP","MRUT"],{**SETTINGS,"allow_closing":False})):
            with self.subTest(symbols=symbols,settings=settings),self.assertRaises(ValueError):
                replay_recorded_job(source,symbols,settings)
        with source._connect() as connection:
            source._set(connection,"engine_schema",999)
        with self.assertRaisesRegex(ValueError,"version"):
            replay_recorded_job(source,["XSP","MRUT"],SETTINGS)
        stale=ScanJob(source.path,"wrong-generation")
        with self.assertRaisesRegex(ValueError,"replaced"):
            replay_recorded_job(stale,["XSP","MRUT"],SETTINGS)

    def test_recorded_fork_rejects_live_future_and_malformed_sources_without_relabeling(self):
        mutations=("live","live-contract","future-valuation","future-contract","wrong-symbol","wrong-expiry","malformed-contract","malformed")
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                source=start_job(["XSP"],dict(SETTINGS))
                self.complete(source,RecordedClosingClient(expiries=EXPIRIES[:1]))
                with source._connect() as connection:
                    record=connection.execute("SELECT * FROM units LIMIT 1").fetchone()
                    loaded=pop_lab_jobs._unpack(record["source"])
                    if mutation=="future-valuation":
                        connection.execute("UPDATE units SET valuation=?",((datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),))
                    else:
                        if mutation=="live":
                            loaded=replace(loaded,research_only=False,spot_quote=replace(loaded.spot_quote,research_only=False,quote_status="REALTIME"))
                        elif mutation=="malformed-contract":
                            loaded=replace(loaded,quote_rows=(replace(loaded.quote_rows[0],bid=None),*loaded.quote_rows[1:]))
                        elif mutation=="live-contract":
                            loaded=replace(loaded,quote_rows=(replace(loaded.quote_rows[0],research_only=False),*loaded.quote_rows[1:]))
                        elif mutation=="wrong-expiry":
                            loaded=replace(loaded,quote_rows=(replace(loaded.quote_rows[0],expiration=EXPIRIES[1]),*loaded.quote_rows[1:]))
                        elif mutation=="future-contract":
                            loaded=replace(loaded,quote_rows=(replace(loaded.quote_rows[0],quote_time=NOW+timedelta(seconds=1)),*loaded.quote_rows[1:]))
                        elif mutation=="wrong-symbol":
                            loaded=replace(loaded,symbol="MRUT")
                        else:
                            loaded={"not":"typed recorded source"}
                        connection.execute("UPDATE units SET source=?",(pop_lab_jobs._pack(loaded),))
                before=self.stable_database_bytes(source)
                old_logical=self.logical_database(source)
                with self.assertRaises(ValueError):
                    replay_recorded_job(source,["XSP"],SETTINGS)
                self.assertEqual(Path(source.path).read_bytes(),before)
                self.assertEqual(self.logical_database(source),old_logical)
                self.assertTrue(source.valid())

    def test_recorded_fork_retains_rejected_future_evidence_without_modeling_it(self):
        source=start_job(["XSP"],dict(SETTINGS))
        self.complete(source,RecordedClosingClient(expiries=EXPIRIES[:1]))
        baseline=replay_recorded_job(source,["XSP"],SETTINGS)
        self.complete(baseline,None)
        expected=baseline.query()
        with source._connect() as connection:
            record=connection.execute("SELECT * FROM units LIMIT 1").fetchone()
            loaded=pop_lab_jobs._unpack(record["source"])
            rejected=replace(loaded.quote_rows[0],strike=999,quote_time=NOW+timedelta(days=1),
                quote_type="UNKNOWN",research_only=False,issues=("quote timestamp is in the future","unverified quote status"))
            snapshot=replace(loaded.snapshots[0],rejected=(*loaded.snapshots[0].rejected,rejected))
            loaded=replace(loaded,quote_rows=(*loaded.quote_rows,rejected),snapshots=(snapshot,))
            packed=pop_lab_jobs._pack(loaded)
            connection.execute("UPDATE units SET source=?",(packed,))
        replay=replay_recorded_job(source,["XSP"],SETTINGS)
        done=self.complete(replay,None)
        self.assertEqual(replay.query(),expected)
        self.assertEqual(done["source_coverage"]["rejected_contracts"],1)
        self.assertTrue(any("quote timestamp is in the future" in reason for reason in done["rejections"]))
        with replay._connect() as connection:
            body=connection.execute("SELECT source FROM units LIMIT 1").fetchone()[0]
        self.assertEqual(body,packed)
        self.assertEqual(pop_lab_jobs._unpack(body).quote_rows[-1],rejected)

    def test_recorded_fork_keeps_missing_contract_times_unknown_and_read_guard_is_enforced(self):
        class MissingTimes(RecordedClosingClient):
            def get_option_chain(self,*args,**kwargs):
                payload=super().get_option_chain(*args,**kwargs)
                for pair in payload["OptionChainResponse"]["OptionPair"]:
                    for row in pair.values():row.pop("timeStamp",None)
                return payload
        source=start_job(["XSP"],SETTINGS)
        self.complete(source,MissingTimes(expiries=EXPIRIES[:1]))
        replay=replay_recorded_job(source,["XSP"],SETTINGS)
        with replay._connect() as connection:
            loaded=pop_lab_jobs._unpack(connection.execute("SELECT source FROM units LIMIT 1").fetchone()[0])
        self.assertTrue(all(row.quote_time is None and row.research_only for row in loaded.quote_rows))
        class NoMarket:
            def __getattr__(self,name):raise AssertionError("Frozen read path reached "+name)
        done=self.complete(replay,NoMarket(),max_reads=8)
        self.assertEqual(done["state"],"COMPLETE")
        self.assertTrue(all(row.research_only for candidate in replay.query() for row in candidate.quotes))

    def test_recorded_fork_synthetic_503_coverage_is_complete_only_for_captured_sources(self):
        """Synthetic source replication checks counters, never500real-market claims."""
        template=start_job(["XSP"],SETTINGS)
        self.complete(template,RecordedClosingClient(expiries=EXPIRIES[:1]))
        with template._connect() as connection:
            header=pop_lab_jobs._unpack(connection.execute("SELECT header FROM symbols").fetchone()[0])
            unit=connection.execute("SELECT * FROM units").fetchone()
            loaded=pop_lab_jobs._unpack(unit["source"])
            valuation=unit["valuation"]
        symbols=[f"STK{i:03d}" for i in range(503)]
        source=start_job(symbols,SETTINGS)
        with source._connect() as connection:
            for symbol in symbols:
                spot=replace(header.spot_quote,symbol=symbol,security_type="EQ")
                row_header=replace(header,symbol=symbol,spot_quote=spot)
                rows=tuple(replace(q,symbol=symbol,root_symbol=symbol,exercise_style="AMERICAN",settlement="PHYSICAL",
                                   osi_key=symbol+q.osi_key) for q in loaded.quote_rows)
                snapshots=tuple(replace(snapshot,symbol=symbol,options=rows,rejected=()) for snapshot in loaded.snapshots)
                body=replace(loaded,symbol=symbol,spot_quote=spot,quote_rows=rows,snapshots=snapshots)
                connection.execute("UPDATE symbols SET status='COMPLETE',header=? WHERE symbol=?",(pop_lab_jobs._pack(row_header),symbol))
                connection.execute("INSERT INTO units(symbol,expiry,status,source,valuation,contracts) VALUES (?,?,'COMPLETE',?,?,?)",
                    (symbol,EXPIRIES[0].isoformat(),pop_lab_jobs._pack(body),valuation,len(rows)))
            source._set(connection,"source_research",True)
            source._set(connection,"last_data",CLOSED)
        replay=replay_recorded_job(source,symbols,{**SETTINGS,"mode":"High Probability Mode","relax_rr":True})
        coverage=replay.summary()["recorded_coverage"]
        self.assertEqual(coverage,dict(requested_symbols=503,captured_symbols=503,captured_dates=503,
                                    missing_symbols=0,missing_dates=0,partial=False))
        self.assertTrue(replay.summary()["source_coverage_complete"])
        with replay._connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM units WHERE status='LOADED'").fetchone()[0],503)
        class NoMarket:
            def __getattr__(self,name):raise AssertionError("market read attempted")
        completed=self.complete(replay,NoMarket(),max_models=2000)
        self.assertEqual((completed["tickers_done"],completed["done"]),(503,503))
        self.assertFalse(completed["recorded_coverage"]["partial"])

    def test_changed_criteria_reuses_recorded_sources_without_extra_broker_reads(self):
        client = RecordedClosingClient()
        first = start_job(["XSP"], dict(SETTINGS))
        initial = self.complete(first, client)
        identities = {identity(row) for row in first.query()}
        calls = list(client.calls)
        second = start_job(["XSP"], {**SETTINGS, "min_pop": 99}, previous=first)
        self.assertEqual(first.path, second.path)
        self.assertFalse(first.valid())
        self.assertEqual(first.summary()["state"], "REPLACED")
        replaced = self.complete(second, client)
        self.assertEqual(client.calls, calls)
        self.assertEqual(replaced["attempted"], initial["attempted"])
        self.assertEqual(replaced["qualified"], 0)
        self.assertEqual({identity(row) for row in second.query(qualified=False)}, identities)
        self.assertEqual(first.query(qualified=False), [])
        self.assertEqual(first.observations(["XSP"]), {})
        self.assertEqual(first.audit(), [])
        self.assertEqual(first.signature(), "")
        with self.assertRaisesRegex(ValueError, "replaced"):
            first.settings()
        first.set_paused(True)
        self.assertFalse(second.summary()["paused"])
        self.assertEqual(first.advance(client, now=NOW)["state"], "REPLACED")
        self.assertEqual(client.calls, calls)

    def test_changed_source_scope_replaces_old_handle_without_cross_scope_reads(self):
        client = RecordedClosingClient()
        first = start_job(["XSP"], dict(SETTINGS))
        self.complete(first, client)
        second = start_job(["MRUT"], dict(SETTINGS), previous=first)
        self.assertEqual(first.path, second.path)
        self.assertEqual(len(list(Path(self.directory.name).glob("raj-pop-*"))), 1)
        self.assertFalse(second.summary()["source_research"])
        self.assertIsNone(second.summary()["last_data"])
        self.assertEqual(second.audit(), [])
        self.assertFalse(first.valid())
        before = list(client.calls)
        self.assertEqual(first.advance(client, now=NOW)["state"], "REPLACED")
        self.assertEqual(first.query(), [])
        self.assertEqual(client.calls, before)
        done = self.complete(second, client)
        self.assertEqual(done["qualified"], 2)
        self.assertEqual({row.symbol for row in second.query()}, {"MRUT"})

    def test_manual_refresh_reuses_private_database_but_reloads_all_sources(self):
        client = RecordedClosingClient()
        first = start_job(["XSP"], dict(SETTINGS))
        self.complete(first, client)
        self.assertTrue(first.summary()["source_research"])
        self.assertEqual(first.summary()["last_data"], CLOSED)
        calls = list(client.calls)
        refreshed = start_job(["XSP"], dict(SETTINGS), previous=first, refresh=True)
        self.assertEqual(refreshed.path, first.path)
        self.assertFalse(first.valid())
        self.assertEqual(first.advance(client, now=NOW)["state"], "REPLACED")
        self.assertEqual(client.calls, calls)
        initial = refreshed.summary()
        self.assertEqual((initial["prepared"], initial["n"], initial["qualified"]), (0, 0, 0))
        self.assertFalse(initial["research"])
        self.assertIsNone(initial["last_data"])
        done = self.complete(refreshed, client)
        self.assertEqual(done["qualified"], 2)
        self.assertEqual(client.calls[len(calls):], calls)
        self.assertEqual(len({identity(row) for row in refreshed.query()}), 2)
        self.assertEqual(len(list(Path(self.directory.name).glob("raj-pop-*"))), 1)

    def test_all_501_requested_symbols_run_with_no_sixty_symbol_cutoff(self):
        symbols = [f"T{index:03}" for index in range(501)]
        client = RecordedClosingClient(expiries=EXPIRIES[:1])
        job = start_job(symbols + symbols[:2], dict(SETTINGS))
        self.assertEqual(job.summary()["requested"], 501)
        done = self.complete(job, client, max_reads=60, max_models=100)
        self.assertEqual(done["state"], "COMPLETE")
        self.assertEqual((done["requested"], done["tickers_done"], done["done"]), (501, 501, 501))
        self.assertEqual((done["attempted"], done["evaluated"], done["qualified"]), (501, 501, 501))
        self.assertEqual({call[1] for call in client.calls if call[0] == "chain"}, set(symbols))
        rows = [row for offset in range(0, 501, 100) for row in job.query(offset=offset)]
        self.assertEqual(len(rows), 501)
        self.assertEqual({row.symbol for row in rows}, set(symbols))
        self.assertEqual(len({identity(row) for row in rows}), 501)
        self.assertTrue(all(row.research_only for row in rows))
        self.assertEqual(len(job.audit(limit=10000)), 500)

    def test_each_advance_respects_market_read_budget_between_discovery_and_chains(self):
        client = RecordedClosingClient(dense_symbol="XSP")
        job = start_job(["XSP", "MRUT"], dict(SETTINGS))
        for _ in range(30):
            before = len(client.calls)
            status = job.advance(client, max_reads=2, max_models=2, seconds=2, now=NOW)
            self.assertLessEqual(len(client.calls) - before, 2)
            if status["state"].startswith("COMPLETE"):
                break

    def test_failed_discovery_does_not_become_false_complete_after_cached_replay(self):
        client = RecordedClosingClient(fail_symbols={"BAD"})
        first = start_job(["XSP", "BAD"], dict(SETTINGS))
        status = self.complete(first, client)
        self.assertEqual(status["state"], "COMPLETE WITH DATA GAPS")
        self.assertEqual(status["tickers_failed"], 1)
        audit = first.audit()
        discoveries = [row for row in audit if row["stage"] == "DISCOVERY"]
        self.assertEqual(len(discoveries), 1)
        self.assertEqual((discoveries[0]["symbol"], discoveries[0]["status"]), ("BAD", "FAILED"))
        self.assertIn("recorded underlying unavailable", discoveries[0]["reason"])
        self.assertEqual(first.audit(limit=1), discoveries)
        second = start_job(["XSP", "BAD"], {**SETTINGS, "min_pop": 2}, previous=first)
        replay = self.complete(second, client)
        self.assertEqual(replay["state"], "COMPLETE WITH DATA GAPS")
        self.assertEqual(replay["tickers_failed"], 1)

    def test_sql_arguments_do_not_execute_as_queries(self):
        client = RecordedClosingClient(expiries=EXPIRIES[:1])
        symbol = "X'); DROP TABLE results; --"
        job = start_job([symbol], dict(SETTINGS))
        self.complete(job, client)
        self.assertEqual(job.observations(["' OR 1=1 --"]), {})
        with sqlite3.connect(job.path) as connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"results", "symbols", "units", "meta"}.issubset(tables))
        self.assertTrue(Path(job.path).is_file())

    def test_quick_all_550_symbols_use_one_date_and_batched_guarded_quotes(self):
        client = BatchClosingClient()
        symbols = [f"T{index:03}" for index in range(550)]
        settings = {**SETTINGS, "scan_depth": "Quick"}
        job = start_job(symbols, settings)
        ticks = 0
        while True:
            before = len(client.calls)
            done = job.advance(client, max_reads=3, max_models=256, seconds=1.2, now=NOW)
            self.assertLessEqual(len(client.calls)-before, 3)
            ticks += 1
            if done["state"] != "RUNNING":
                break
            self.assertLess(ticks, 1000)
        self.assertEqual(done["state"], "QUICK COMPLETE // LIMITED COVERAGE")
        self.assertEqual((done["depth"], done["quick_checked"], done["tickers_done"]), ("Quick", 550, 550))
        self.assertEqual((done["n"], done["done"], done["limited"], done["deferred"]), (1100, 550, 0, 550))
        self.assertEqual((done["attempted"], done["qualified"]), (550, 550))
        self.assertEqual(Counter(call[0] for call in client.calls), {"batch": 22, "expirations": 550, "chain": 550})
        self.assertLessEqual(ticks, 375)
        self.assertTrue(all(len(call[1]) == 25 for call in client.calls if call[0] == "batch"))
        self.assertTrue(all(call[-1] is False for call in client.calls if call[0] == "expirations"))
        self.assertTrue(all(call[-1] is True and call[2] == EXPIRIES[0]
                            for call in client.calls if call[0] == "chain"))
        self.assertNotIn("scan_depth", job.settings())
        self.assertEqual({row["status"] for row in job.audit(limit=500)}, {"COMPLETE", "DEFERRED"})

    def test_quick_limits_continue_to_identical_deep_analysis_without_reloading_sources(self):
        settings = {**SETTINGS, "strategy": "Bull call debit spread", "assignment_free": False,
                    "scan_depth": "Quick"}
        client = BatchClosingClient(dense=True)
        quick = start_job(["XSP", "MRUT"], settings)
        first = self.complete(quick, client, max_reads=3, max_models=13)
        self.assertEqual((first["limited"], first["deferred"], first["attempted"]), (2, 2, 256))
        self.assertEqual(first["done"], 0)
        quick_rows = {identity(c): c.analysis for c in quick.query()}
        before = list(client.calls)
        deep = start_job(["XSP", "MRUT"], {**settings, "scan_depth": "Deep"}, previous=quick)
        self.assertFalse(quick.valid())
        self.assertEqual(deep.summary()["attempted"], 256)
        self.assertEqual(deep.summary()["qualified"], first["qualified"])
        self.assertEqual(deep.summary()["limited"] + deep.summary()["deferred"], 0)
        done = self.complete(deep, client, max_reads=3, max_models=256)
        extra_calls = client.calls[len(before):]
        self.assertCountEqual([(call[0], call[1], call[2]) for call in extra_calls],
                         [("chain", "MRUT", EXPIRIES[1]), ("chain", "XSP", EXPIRIES[1])])
        fresh_client = BatchClosingClient(dense=True)
        fresh = start_job(["XSP", "MRUT"], {**settings, "scan_depth": "Deep"})
        reference = self.complete(fresh, fresh_client, max_reads=3, max_models=256)
        def all_rows(job):
            return {identity(c): c.analysis for offset in range(0, job.result_count(), 100)
                    for c in job.query(offset=offset)}
        completed_rows = all_rows(deep)
        self.assertEqual(completed_rows, all_rows(fresh))
        self.assertEqual(done["attempted"], reference["attempted"])
        self.assertTrue(all(completed_rows[key] == analysis for key, analysis in quick_rows.items()))
        self.assertTrue(all(c.research_only for c in deep.query()))

    def test_quick_batch_failure_falls_back_once_and_partial_failures_stay_local(self):
        settings = {**SETTINGS, "scan_depth": "Quick"}
        failed_client = BatchClosingClient(batch_error=True)
        failed = start_job(["XSP", "MRUT", "AAPL"], settings)
        done = self.complete(failed, failed_client, max_reads=3)
        self.assertEqual(done["quick_checked"], 3)
        self.assertEqual(sum(call[0] == "batch" for call in failed_client.calls), 1)
        self.assertEqual(sum(call[0] == "quote" for call in failed_client.calls), 3)
        self.assertTrue(any("batch unavailable" in note["reason"].lower() for note in done["coverage_notes"]))
        client = BatchClosingClient(missing={"AAPL"})
        partial = start_job(["XSP", "AAPL", "MRUT"], settings)
        gap = self.complete(partial, client, max_reads=3)
        self.assertEqual(gap["state"], "QUICK COMPLETE // LIMITED COVERAGE WITH DATA GAPS")
        self.assertEqual((gap["quick_checked"], gap["tickers_failed"]), (3, 1))
        self.assertFalse(any(call[0] == "chain" and call[1] == "AAPL" for call in client.calls))
        self.assertFalse(any(call[0] == "quote" for call in client.calls))
        self.assertTrue(any("missing from batch response" in row["reason"] for row in partial.audit()))

    def test_deep_source_batch_omission_uses_budgeted_individual_quote(self):
        settings = {**SETTINGS, "scan_depth": "Deep"}
        symbols = ["MRUT", "XSP"]
        client = BatchClosingClient(missing={"MRUT"})
        job = start_job(symbols, settings)
        first = job.advance(client, max_reads=2, max_models=0, seconds=2,
                            now=NOW, source_only=True)
        self.assertEqual(first["prepared"], 0)
        self.assertEqual([call[0] for call in client.calls], ["batch"])
        for _ in range(20):
            before = len(client.calls)
            status = job.advance(client, max_reads=3, max_models=0, seconds=2,
                                 now=NOW, source_only=True)
            self.assertLessEqual(len(client.calls)-before, 3)
            if status["prepared"] == 2 and not status["pending"]:
                break
        self.assertEqual((status["prepared"], status["tickers_failed"], status["active"]), (2, 0, 4))
        self.assertEqual([call[1] for call in client.calls if call[0] == "quote"], ["MRUT"])
        reads = list(client.calls)
        done = self.complete(job, client, max_reads=0)
        self.assertEqual(client.calls, reads)
        reference = start_job(symbols, settings)
        expected = self.complete(reference, RecordedClosingClient())
        self.assertEqual((done["state"], done["evaluated"], done["qualified"]),
                         (expected["state"], expected["evaluated"], expected["qualified"]))
        self.assertEqual(list(job.iter_candidate_json()), list(reference.iter_candidate_json()))

    def test_deep_source_individual_failure_remains_explicit_without_retries(self):
        client = BatchClosingClient(missing={"MRUT"}, fail_symbols={"MRUT"})
        job = start_job(["MRUT", "XSP"], {**SETTINGS, "scan_depth": "Deep"})
        for _ in range(20):
            status = job.advance(client, max_reads=3, max_models=0, seconds=2,
                                 now=NOW, source_only=True)
            if status["prepared"] == 2 and not status["pending"]:
                break
        self.assertEqual(status["tickers_failed"], 1)
        self.assertEqual([call[1] for call in client.calls if call[0] == "quote"], ["MRUT"])
        self.assertFalse(any(call[0] == "chain" and call[1] == "MRUT" for call in client.calls))
        self.assertTrue(any("recorded underlying unavailable" in row["reason"] for row in job.audit()))

    def test_deep_to_quick_replays_only_earliest_cached_dates_without_reads(self):
        settings = {**SETTINGS, "strategy": "Bull call debit spread", "assignment_free": False}
        client = BatchClosingClient(dense=True)
        deep = start_job(["XSP"], settings)
        self.complete(deep, client, max_reads=3, max_models=256)
        calls = list(client.calls)
        quick = start_job(["XSP"], {**settings, "scan_depth": "Quick"}, previous=deep)
        done = self.complete(quick, client, max_reads=3, max_models=256)
        self.assertEqual(client.calls, calls)
        self.assertEqual((done["quick_checked"], done["attempted"], done["limited"], done["deferred"]),
                         (1, 128, 1, 1))
        self.assertEqual({candidate.expiry for candidate in quick.query()}, {EXPIRIES[0]})
        self.assertEqual(quick.summary()["depth"], "Quick")

    def test_quick_pause_replay_refresh_and_depth_signatures_keep_policy_out_of_cursor(self):
        settings = {**SETTINGS, "scan_depth": "Quick", "strategy": "Bull call debit spread", "assignment_free": False}
        client = BatchClosingClient(dense=True)
        quick = start_job(["XSP", "MRUT"], settings)
        quick.advance(client, max_reads=3, max_models=1, now=NOW)
        quick.set_paused(True)
        calls = list(client.calls)
        before = quick.summary()
        self.assertEqual(quick.advance(client, now=NOW)["state"], "PAUSED")
        self.assertEqual(client.calls, calls)
        quick.set_paused(False)
        self.complete(quick, client, max_reads=3)
        replay = start_job(["XSP", "MRUT"], {**settings, "min_pop": 99}, previous=quick)
        calls = list(client.calls)
        self.complete(replay, client, max_reads=3)
        self.assertEqual(client.calls, calls)
        refreshed = start_job(["XSP", "MRUT"], settings, previous=replay, refresh=True)
        self.assertEqual(refreshed.summary()["quick_checked"], 0)
        self.assertEqual(refreshed.summary()["deferred"], 0)
        self.assertEqual(before["depth"], "Quick")
        self.assertNotEqual(job_signature(["XSP"], settings), job_signature(["XSP"], {**settings, "scan_depth": "Deep"}))
        self.assertEqual(job_signature(["XSP"], SETTINGS), job_signature(["XSP"], {**SETTINGS, "scan_depth": "Deep"}))

    def test_quick_expired_prefetch_is_refreshed_and_invalid_future_spot_stays_a_gap(self):
        class LiveBatch(BatchClosingClient):
            clock = NOW

            def get_quote(self, symbol, force_refresh=False):
                payload = super().get_quote(symbol, force_refresh)
                for record in payload["QuoteResponse"]["QuoteData"]:
                    record["quoteStatus"] = "REALTIME"
                    record["dateTimeUTC"] = int(self.clock.timestamp())
                return payload

            def get_option_chain(self, symbol, year, month, day, *, no_of_strikes, chain_type, force_refresh=False):
                payload = super().get_option_chain(symbol, year, month, day, no_of_strikes=no_of_strikes,
                                                   chain_type=chain_type, force_refresh=force_refresh)
                payload["OptionChainResponse"]["quoteType"] = "REALTIME"
                payload["OptionChainResponse"]["timeStamp"] = int(self.clock.timestamp())
                for pair in payload["OptionChainResponse"]["OptionPair"]:
                    for leg in pair.values():
                        leg["timeStamp"] = int(self.clock.timestamp())
                return payload

        settings = {**SETTINGS, "scan_depth": "Quick", "allow_closing": False}
        client = LiveBatch()
        job = start_job(["XSP", "MRUT"], settings)
        job.advance(client, max_reads=3, max_models=1, now=NOW)
        client.clock = NOW + timedelta(minutes=6)
        for _ in range(5):
            before = len(client.calls)
            done = job.advance(client, max_reads=3, max_models=128, now=client.clock)
            self.assertLessEqual(len(client.calls)-before, 3)
            if done["state"].startswith("QUICK COMPLETE"):
                break
        self.assertEqual(done["quick_checked"], 2)
        self.assertTrue(any(call[0] == "quote" and call[1] == "MRUT" for call in client.calls))
        self.assertFalse(any(row.research_only for row in job.query()))
        observations = job.observations(["MRUT"])
        self.assertEqual(observations["MRUT"].spot_quote.quote_time, client.clock)

        class FutureBatch(BatchClosingClient):
            def get_quote(self, symbol, force_refresh=False):
                payload = super().get_quote(symbol, force_refresh)
                for record in payload["QuoteResponse"]["QuoteData"]:
                    if record["Product"]["symbol"] == "MRUT":
                        record["dateTimeUTC"] = int((NOW + timedelta(seconds=1)).timestamp())
                return payload

        future = FutureBatch()
        rejected = start_job(["XSP", "MRUT"], {**SETTINGS, "scan_depth": "Quick"})
        gap = self.complete(rejected, future, max_reads=3)
        self.assertEqual(gap["tickers_failed"], 1)
        self.assertFalse(any(call[0] == "chain" and call[1] == "MRUT" for call in future.calls))
        self.assertTrue(any("future" in row["reason"] for row in rejected.audit()))

    def test_rejected_retention_ranks_before_packing_and_preserves_all_qualifiers(self):
        client = RecordedClosingClient(expiries=EXPIRIES[:1])
        source = start_job(["XSP"], dict(SETTINGS))
        self.complete(source, client)
        base = source.query()[0]
        candidates = []
        for index in range(210):
            quotes = tuple(replace(q, strike=q.strike + index) for q in base.quotes)
            legs = tuple(replace(leg, strike=leg.strike + index) for leg in base.legs)
            candidates.append(replace(base, quotes=quotes, legs=legs, score=float(index % 40),
                                      analysis=replace(base.analysis, pop=1.0 if index < 10 else .1)))
        settings = {**SETTINGS, "min_pop": 60}
        target = start_job([], settings)
        original_pack = pop_lab_jobs._pack
        original_result_pack = pop_lab_jobs._ResultCodec.pack
        result_candidates = []
        def observe_result_pack(codec, candidate, *, encode_memo=None):
            result_candidates.append(candidate)
            return original_result_pack(codec, candidate, encode_memo=encode_memo)
        with target._connect() as connection, patch.object(pop_lab_jobs, "_pack", wraps=original_pack) as pack, \
                patch.object(pop_lab_jobs._ResultCodec, "pack", observe_result_pack):
            target._store_candidates(connection, candidates, settings)
        packed_candidates = [call.args[0] for call in pack.call_args_list
                             if isinstance(call.args[0], pop_lab_jobs.Candidate)]
        self.assertEqual((len(result_candidates), len(packed_candidates)), (10, 100))
        self.assertEqual({identity(c) for c in result_candidates}, {identity(c) for c in candidates[:10]})
        self.assertEqual((target.result_count(), len(target.query(qualified=False))), (10, 100))
        expected_near = sorted(candidates[10:], key=lambda c: (1, -c.score,
            pop_lab_jobs._key((c.symbol, c.strategy, str(c.expiry),
                [(q.root_symbol, q.kind, q.strike, leg.action, leg.quantity)
                 for q, leg in zip(c.quotes, c.legs)]))))[:100]
        self.assertEqual([identity(c) for c in target.query(qualified=False)], [identity(c) for c in expected_near])
        self.assertEqual({identity(c) for c in target.query()}, {identity(c) for c in candidates[:10]})

    def test_quantum_encoder_retains_exact_legacy_bytes_and_scalar_semantics(self):
        from dataclasses import dataclass
        @dataclass(frozen=True)
        class IntRecord(int):
            label: str = "tagged integer"
        @dataclass(frozen=True)
        class ListRecord(list):
            label: str = "tagged list"
        source,_=self.ranked_query_fixture()
        candidate=source.query()[0]
        odd_quote=replace(candidate.quotes[0],symbol='Ω\\"\n',bid=-0.0,
                          quote_time=datetime(2026,12,1,12,tzinfo=timezone(timedelta(hours=-5))))
        odd=replace(candidate,symbol='Ω\\"\n',score=float.fromhex('0x1.fffffffffffffp+1023'),
                    quotes=(odd_quote,*candidate.quotes[1:]),net_greeks={"δ":-0.0,"unknown":None})
        payloads=(candidate,odd,{1:"integer",False:"boolean",None:"null",date(2026,12,1):"date-key",
                  "nested":(None,True,-0.0,2**100,float.fromhex('0x0.0000000000001p-1022'),
                            datetime(2026,12,1,17,tzinfo=timezone.utc),["é",{}])},
                  IntRecord(7),ListRecord("metadata"))
        memo={}
        for payload in payloads:
            self.assertEqual(pop_lab_jobs._pack(payload,encode_memo=memo),legacy_pack(payload))
            self.assertEqual(pop_lab_jobs._pack(payload),legacy_pack(payload))
        self.assertEqual(pop_lab_jobs._unpack(pop_lab_jobs._pack(odd,encode_memo=memo)),odd)
        self.assertIs(memo[id(odd_quote)][0],odd_quote)
        self.assertNotIn(id(candidate.analysis),memo)
        self.assertNotIn(id(candidate.net_greeks),memo)
        for invalid in (float('nan'),float('inf'),-float('inf')):
            for payload in ({"value":invalid},replace(candidate,score=invalid)):
                with self.assertRaises(ValueError):
                    legacy_pack(payload)
                with self.assertRaises(ValueError):
                    pop_lab_jobs._pack(payload,encode_memo=memo)

    def test_quantum_encoder_rejects_mutable_leaf_caches_and_stale_identity(self):
        from datetime import tzinfo
        class MutableZone(tzinfo):
            hours=0
            def utcoffset(self,stamp):return timedelta(hours=self.hours)
            def dst(self,stamp):return timedelta(0)
        source,_=self.ranked_query_fixture()
        candidate=source.query()[0]
        notes=["before"]
        mutable_quote=replace(candidate.quotes[0],quality_notes=notes)
        memo={}
        first=pop_lab_jobs._pack(mutable_quote,encode_memo=memo)
        self.assertNotIn(id(mutable_quote),memo)
        notes.append("after")
        self.assertEqual(pop_lab_jobs._pack(mutable_quote,encode_memo=memo),legacy_pack(mutable_quote))
        self.assertNotEqual(first,pop_lab_jobs._pack(mutable_quote,encode_memo=memo))
        zone=MutableZone()
        stamp=datetime(2026,12,1,12,tzinfo=zone)
        pop_lab_jobs._pack(stamp,encode_memo=memo)
        self.assertNotIn(id(stamp),memo)
        zone.hours=1
        self.assertEqual(pop_lab_jobs._pack(stamp,encode_memo=memo),legacy_pack(stamp))
        before=pop_lab_jobs._pack(candidate,encode_memo=memo)
        candidate.net_greeks["delta"]=.123
        self.assertEqual(pop_lab_jobs._pack(candidate,encode_memo=memo),legacy_pack(candidate))
        self.assertNotEqual(before,pop_lab_jobs._pack(candidate,encode_memo=memo))
        quote=candidate.quotes[0]
        memo[id(quote)]=(replace(quote,strike=quote.strike+1),{"stale":True})
        self.assertEqual(pop_lab_jobs._pack(quote,encode_memo=memo),legacy_pack(quote))
        self.assertIs(memo[id(quote)][0],quote)

    def test_candidate_encoding_memo_is_private_to_each_job_quantum(self):
        source,_=self.ranked_query_fixture()
        candidate=source.query()[0]
        first=start_job([],dict(SETTINGS))
        second=start_job([],dict(SETTINGS))
        pack=pop_lab_jobs._ResultCodec.pack
        memos=[]
        def observe_result_pack(codec,candidate,*,encode_memo=None):
            memos.append(encode_memo)
            return pack(codec,candidate,encode_memo=encode_memo)
        with patch.object(pop_lab_jobs._ResultCodec,"pack",observe_result_pack):
            for job in (first,second,first):
                with job._connect() as connection:
                    job._store_candidates(connection,(candidate,),SETTINGS)
        self.assertEqual(len(memos),3)
        self.assertEqual(len({id(memo) for memo in memos}),3)
        for memo in memos:
            self.assertIs(memo[id(candidate.quotes[0])][0],candidate.quotes[0])
            self.assertNotIn(id(candidate.analysis),memo)
        for job in (first,second):
            with job._connect() as connection:
                self.assertEqual(connection.execute("SELECT payload FROM results").fetchone()[0],legacy_pack(candidate))

    def test_actual_read_completion_clock_reaches_sources_and_model_valuation(self):
        class CompletingLiveClient(BatchClosingClient):
            def get_quote(self, symbol, force_refresh=False):
                payload = super().get_quote(symbol, force_refresh)
                time.sleep(.002)
                for record in payload["QuoteResponse"]["QuoteData"]:
                    record["quoteStatus"] = "REALTIME"
                    record["dateTimeUTC"] = datetime.now(timezone.utc).timestamp()
                return payload

            def get_option_chain(self, symbol, year, month, day, *, no_of_strikes, chain_type, force_refresh=False):
                payload = super().get_option_chain(symbol, year, month, day, no_of_strikes=no_of_strikes,
                                                   chain_type=chain_type, force_refresh=force_refresh)
                time.sleep(.002)
                clock = datetime.now(timezone.utc).timestamp()
                data = payload["OptionChainResponse"]
                data["quoteType"], data["timeStamp"] = "REALTIME", clock
                for pair in data["OptionPair"]:
                    for leg in pair.values():
                        leg["timeStamp"] = clock
                return payload

        expiry = datetime.now(timezone.utc).date() + timedelta(days=7)
        for depth in ("Quick", "Deep"):
            with self.subTest(depth=depth):
                client = CompletingLiveClient(expiries=(expiry,))
                settings = {**SETTINGS, "scan_depth": depth, "allow_closing": False}
                job = start_job(["XSP", "MRUT"], settings)
                with patch.object(pop_lab_jobs, "fetch_spot_batch", wraps=pop_lab_jobs.fetch_spot_batch) as batch, \
                     patch.object(pop_lab_jobs, "prepare_symbol", wraps=pop_lab_jobs.prepare_symbol) as prepare, \
                     patch.object(pop_lab_jobs, "load_expiration", wraps=pop_lab_jobs.load_expiration) as load:
                    for _ in range(8):
                        done = job.advance(client, max_reads=3, max_models=256)
                        if done["state"] not in ("RUNNING", "PAUSED"):
                            break
                self.assertEqual((done["qualified"], done["tickers_failed"], done["failed"]), (2, 0, 0))
                for method in (batch, prepare, load):
                    self.assertTrue(all(call.kwargs["now"] is None for call in method.call_args_list))
                for candidate in job.query():
                    self.assertFalse(candidate.research_only)
                    self.assertTrue(all(q.quote_time <= candidate.analysis.valuation_time for q in candidate.quotes))
                    self.assertTrue(all(q.chain_time <= candidate.analysis.valuation_time for q in candidate.quotes))


class ResultCodecTests(unittest.TestCase):
    setUp = PopLabJobTests.setUp
    complete = PopLabJobTests.complete
    logical_database = staticmethod(PopLabJobTests.logical_database)

    @staticmethod
    def result_id(candidate):
        return pop_lab_jobs._key((candidate.symbol, candidate.strategy, str(candidate.expiry),
            [(q.root_symbol, q.kind, q.strike, leg.action, leg.quantity)
             for q, leg in zip(candidate.quotes, candidate.legs)]))

    def fixture(self, settings=None):
        settings = {**SETTINGS, "scan_depth": "Deep", **(settings or {})}
        original = ScanJob._store_candidates
        expected = {}
        def observe(job, connection, candidates, criteria):
            for candidate in candidates:
                expected[self.result_id(candidate)] = candidate
            return original(job, connection, candidates, criteria)
        with patch.object(ScanJob, "_store_candidates", observe):
            job = start_job(["XSP", "MRUT"], settings)
            self.complete(job, BatchClosingClient(dense=True), max_models=64)
        return job, expected

    def legacy_reference(self, job, expected):
        number = getattr(self, "reference_number", 0); self.reference_number = number+1
        path = Path(self.directory.name)/f"legacy-reference-{number}.sqlite"
        source, target = job._connect(), sqlite3.connect(path)
        try: source.backup(target)
        finally: source.close(); target.close()
        reference = ScanJob(str(path), job.generation)
        with reference._connect() as connection:
            for row in connection.execute("SELECT id FROM results").fetchall():
                connection.execute("UPDATE results SET payload=? WHERE id=?", (legacy_pack(expected[row[0]]), row[0]))
            connection.execute("DROP TABLE IF EXISTS result_dictionaries")
            connection.execute("DELETE FROM meta WHERE key LIKE 'result_codec_%'")
        return reference

    def all_results(self, job, **kwargs):
        return [candidate for offset in range(0, job.result_count()+100, 100)
                for candidate in job.query(offset=offset, **kwargs)]

    def test_original_json_ids_columns_queries_rankings_and_exports_are_exact(self):
        import zlib
        job, expected = self.fixture()
        reference = self.legacy_reference(job, expected)
        with job._connect() as connection, reference._connect() as old:
            codec = pop_lab_jobs._ResultCodec(job, connection)
            rows = connection.execute("SELECT * FROM results ORDER BY id").fetchall()
            original = old.execute("SELECT * FROM results ORDER BY id").fetchall()
            self.assertGreater(len(rows), 100)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM result_dictionaries").fetchone()[0], 4)
            for row, legacy in zip(rows, original):
                self.assertEqual(tuple(row)[:10]+tuple(row)[11:], tuple(legacy)[:10]+tuple(legacy)[11:])
                self.assertTrue(row["payload"].startswith(pop_lab_jobs._RESULT_CODEC_MAGIC))
                raw = codec.json(row["payload"], (row["symbol"], row["expiry"]))
                self.assertEqual(raw, zlib.decompress(legacy_pack(expected[row["id"]])))
                self.assertEqual(codec.unpack(row["payload"], (row["symbol"], row["expiry"])), expected[row["id"]])
            for table, order in (("units", "symbol,expiry"), ("diagnostics", "symbol,expiry,reason"), ("symbols", "symbol")):
                self.assertEqual([tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY {order}")],
                                 [tuple(row) for row in old.execute(f"SELECT * FROM {table} ORDER BY {order}")])
        self.assertEqual(job.summary(), reference.summary())
        self.assertEqual(job.result_options(), reference.result_options())
        for grouped in (False, True):
            for filters in ({}, {"symbol": "XSP"}, {"symbol": "MRUT", "strategy": "Long straddle"}):
                self.assertEqual(job.result_count(grouped=grouped, **filters), reference.result_count(grouped=grouped, **filters))
                for offset in (0, 31, 100):
                    self.assertEqual(job.query(grouped=grouped, limit=31, offset=offset, **filters), reference.query(grouped=grouped, limit=31, offset=offset, **filters))
        self.assertEqual(list(job.iter_candidate_json()), list(reference.iter_candidate_json()))


    def test_mixed_legacy_new_rows_and_legacy_near_matches_keep_original_exports(self):
        job, expected = self.fixture()
        original_export = list(job.iter_candidate_json())
        with job._connect() as connection:
            rows = connection.execute("SELECT id FROM results ORDER BY id").fetchall()
            for row in rows[::2]:
                connection.execute("UPDATE results SET payload=? WHERE id=?", (legacy_pack(expected[row[0]]), row[0]))
            marked = sum(row[0].startswith(pop_lab_jobs._RESULT_CODEC_MAGIC) for row in connection.execute("SELECT payload FROM results"))
            self.assertGreater(marked, 0); self.assertLess(marked, len(rows))
        self.assertEqual(list(job.iter_candidate_json()), original_export)
        self.assertEqual({identity(candidate) for candidate in self.all_results(job)}, {identity(candidate) for candidate in expected.values()})
        near, _ = self.fixture({"min_pop": 99})
        with near._connect() as connection:
            rows = connection.execute("SELECT payload FROM results WHERE qualified=0").fetchall()
            self.assertTrue(rows)
            self.assertTrue(all(not row[0].startswith(pop_lab_jobs._RESULT_CODEC_MAGIC) for row in rows))
            self.assertEqual(len(near.query(qualified=False)), len(rows))

    def test_quick_to_deep_preserves_dictionary_origin_payloads_and_original_models(self):
        quick, _ = self.fixture({"scan_depth": "Quick"})
        with quick._connect() as connection:
            payloads = {row["id"]: row["payload"] for row in connection.execute("SELECT id,payload FROM results")}
            dictionaries = [tuple(row) for row in connection.execute("SELECT * FROM result_dictionaries ORDER BY symbol,expiry")]
        expected = self.all_results(quick)
        deep = start_job(["XSP", "MRUT"], {**SETTINGS, "scan_depth": "Deep"}, previous=quick)
        self.assertNotEqual(deep.generation, quick.generation)
        self.assertEqual(self.all_results(deep), expected)
        self.complete(deep, BatchClosingClient(dense=True), max_models=64)
        with deep._connect() as connection:
            current = {row["id"]: row["payload"] for row in connection.execute("SELECT id,payload FROM results")}
            for key, value in payloads.items(): self.assertEqual(current[key], value)
            stored = [tuple(row) for row in connection.execute("SELECT * FROM result_dictionaries ORDER BY symbol,expiry")]
            self.assertTrue(all(row in stored for row in dictionaries))
        self.assertTrue(set(map(identity, expected)) <= set(map(identity, self.all_results(deep))))


    def test_result_reset_and_transaction_failure_clear_only_pending_codec_state(self):
        job, _ = self.fixture()
        settings = {**SETTINGS, "scan_depth": "Deep"}
        replay = start_job(["XSP", "MRUT"], settings, previous=job)
        with replay._connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM result_dictionaries").fetchone()[0], 0)
            self.assertFalse(connection.execute("SELECT key FROM meta WHERE key LIKE 'result_codec_%'").fetchall())
            connection.execute("CREATE TRIGGER codec_abort BEFORE INSERT ON results BEGIN SELECT RAISE(ABORT,'forced codec rollback');END")
        before = self.logical_database(replay)
        class Forbidden:
            def __getattr__(self, name): raise AssertionError("Cached codec replay must not read a broker")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "forced codec rollback"):
            replay.advance(Forbidden(), max_reads=0, max_models=64, now=NOW)
        self.assertEqual(self.logical_database(replay), before)
        with replay._connect() as connection:
            connection.execute("DROP TRIGGER codec_abort")
        self.complete(replay, Forbidden(), max_reads=0, max_models=64)
        self.assertGreater(replay.result_count(), 100)
        refreshed = start_job(["XSP", "MRUT"], settings, previous=replay, refresh=True)
        with refreshed._connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM result_dictionaries").fetchone()[0], 0)
            self.assertFalse(connection.execute("SELECT key FROM meta WHERE key LIKE 'result_codec_%'").fetchall())


    def test_missing_malformed_and_changed_dictionary_metadata_fail_closed(self):
        import zlib
        cases = ("missing_table", "missing_row", "origin", "signature", "source", "valuation", "dictionary_bytes", "dictionary_truncated", "extra_context")
        for fault in cases:
            with self.subTest(fault=fault):
                job, _ = self.fixture()
                candidate = job.query()[0]; row_id = self.result_id(candidate)
                with job._connect() as connection:
                    row = connection.execute("SELECT * FROM result_dictionaries WHERE symbol=? AND expiry=?", (candidate.symbol, candidate.expiry.isoformat())).fetchone()
                    if fault == "missing_table": connection.execute("DROP TABLE result_dictionaries")
                    elif fault == "missing_row": connection.execute("DELETE FROM result_dictionaries WHERE identity=?", (row["identity"],))
                    elif fault == "origin": job._set(connection, "result_codec_generation", "f"*32)
                    elif fault == "signature": job._set(connection, "result_codec_signature", "f"*64)
                    elif fault == "source":
                        unit = candidate.symbol, candidate.expiry.isoformat()
                        original = connection.execute("SELECT source FROM units WHERE symbol=? AND expiry=?", unit).fetchone()[0]
                        connection.execute("UPDATE units SET source=? WHERE symbol=? AND expiry=?", (original+b"\0", *unit))
                    elif fault == "valuation": connection.execute("UPDATE units SET valuation=? WHERE symbol=? AND expiry=?", ((NOW+timedelta(seconds=1)).isoformat(), candidate.symbol, candidate.expiry.isoformat()))
                    elif fault == "dictionary_bytes":
                        raw = zlib.decompress(row["payload"]); raw = bytes([raw[0]^1])+raw[1:]
                        connection.execute("UPDATE result_dictionaries SET payload=? WHERE identity=?", (zlib.compress(raw,3), row["identity"]))
                    elif fault == "dictionary_truncated": connection.execute("UPDATE result_dictionaries SET payload=? WHERE identity=?", (row["payload"][:-1], row["identity"]))
                    else:
                        context = json.loads(row["context"]); context["unexpected"] = True
                        connection.execute("UPDATE result_dictionaries SET context=? WHERE identity=?", (json.dumps(context).encode(), row["identity"]))
                for operation in (lambda: job.query(), lambda: list(job.iter_candidate_json())):
                    with self.assertRaises((ValueError, zlib.error)): operation()

    def test_dictionary_from_another_job_or_unit_is_never_reused(self):
        first, _ = self.fixture(); second, _ = self.fixture()
        candidate = first.query()[0]; unit = candidate.symbol, candidate.expiry.isoformat()
        with first._connect() as connection, second._connect() as other:
            payload = connection.execute("SELECT payload FROM results WHERE id=?", (self.result_id(candidate),)).fetchone()[0]
            codec = pop_lab_jobs._ResultCodec(first, connection)
            self.assertEqual(codec.unpack(payload, unit), candidate)
            with self.assertRaises(ValueError): codec.json(payload, ("FOREIGN", unit[1]))
            foreign = other.execute("SELECT * FROM result_dictionaries WHERE symbol=? AND expiry=?", unit).fetchone()
            foreign_payload = other.execute("SELECT payload FROM results WHERE id=?", (self.result_id(candidate),)).fetchone()[0]
            connection.execute("DELETE FROM result_dictionaries WHERE symbol=? AND expiry=?", unit)
            connection.execute("INSERT INTO result_dictionaries VALUES (?,?,?,?,?)", tuple(foreign))
            with self.assertRaises(ValueError): pop_lab_jobs._ResultCodec(first, connection).json(foreign_payload, unit)


    def test_malformed_result_headers_streams_and_declared_lengths_fail_closed(self):
        import zlib
        job, _ = self.fixture(); candidate = job.query()[0]
        with job._connect() as connection:
            payload = connection.execute("SELECT payload FROM results WHERE id=?", (self.result_id(candidate),)).fetchone()[0]
            prefix = len(pop_lab_jobs._RESULT_CODEC_MAGIC)+32
            body = prefix+pop_lab_jobs._RESULT_CODEC_HEADER.size
            size, digest = pop_lab_jobs._RESULT_CODEC_HEADER.unpack_from(payload, prefix)
            variants = (payload[:body-1], payload[:8]+bytes(32)+payload[prefix:],
                payload[:prefix]+pop_lab_jobs._RESULT_CODEC_HEADER.pack(0,digest)+payload[body:],
                payload[:prefix]+pop_lab_jobs._RESULT_CODEC_HEADER.pack(2,digest)+payload[body:],
                payload[:prefix]+pop_lab_jobs._RESULT_CODEC_HEADER.pack(size,bytes(32))+payload[body:],
                payload[:-1], payload+b"trailing", payload[:-1]+bytes([payload[-1]^1]))
            codec = pop_lab_jobs._ResultCodec(job, connection)
            for malformed in variants:
                with self.assertRaises((ValueError, zlib.error)): codec.json(malformed, (candidate.symbol,candidate.expiry.isoformat()))
                self.assertEqual(codec.unpack(payload,(candidate.symbol,candidate.expiry.isoformat())), candidate)
        limits = []
        class Decoder:
            def __init__(self, decoder): self.decoder = decoder
            def copy(self): return Decoder(self.decoder.copy())
            def decompress(self, packed, maximum):
                limits.append(maximum)
                value = self.decoder.decompress(packed, maximum)
                return value
            @property
            def eof(self): return self.decoder.eof
            @property
            def unused_data(self): return self.decoder.unused_data
            @property
            def unconsumed_tail(self): return self.decoder.unconsumed_tail
        with self.assertRaises(ValueError):
            pop_lab_jobs._ResultCodec._inflate(zlib.compress(b"large expansion"*100000), 1, Decoder(zlib.decompressobj()))
        self.assertEqual(limits, [2])


if __name__ == "__main__":
    unittest.main()
