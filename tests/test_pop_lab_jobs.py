"""Resumable Pop jobs exercise real broker normalization, models and SQLite."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from src import pop_lab_jobs
from src.pop_lab_jobs import ScanJob, job_signature, start_job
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
            if status["state"].startswith("COMPLETE"):
                return status
        self.fail(f"job failed to complete: {job.summary()}")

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


if __name__ == "__main__":
    unittest.main()
