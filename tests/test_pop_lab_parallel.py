"""Exact private-worker isolation and parent-only P.O.P result merge checks."""

from concurrent.futures import Future
from dataclasses import replace
import hashlib
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from src import pop_lab_jobs as jobs
from src import pop_lab_parallel as parallel
from src.pop_lab_data import load_expiration, prepare_symbol
from tests import test_pop_lab_jobs as fixtures


class SmallClosingClient(fixtures.RecordedClosingClient):
    """Existing recorded-response fixture with bounded, two-sided strike scope."""

    def get_option_chain(self, symbol, year, month, day, **kwargs):
        response = super().get_option_chain(symbol, year, month, day, **kwargs)
        # The existing dense response is normalized by production data owners.
        pairs = response["OptionChainResponse"]["OptionPair"]
        response["OptionChainResponse"]["OptionPair"] = [
            pair for pair in pairs
            if next(iter(pair.values()))["strikePrice"] in range(698, 715, 2)]
        return response


class ImmediateExecutor:
    """Deterministic scheduler fixture; real spawn execution is checked separately."""

    instances = []

    def __init__(self, *args, **kwargs):
        self.submissions = []
        self.closed = False
        self.instances.append(self)

    def submit(self, function, *args, **kwargs):
        future = Future()
        self.submissions.append((function, args, kwargs, future))
        try:
            future.set_result(function(*args, **kwargs))
        except Exception as exc:
            future.set_exception(exc)
        return future

    def shutdown(self, wait=True, *, cancel_futures=False):
        self.closed = True


class FailedExecutor(ImmediateExecutor):
    def submit(self, function, *args, **kwargs):
        future = Future()
        self.submissions.append((function, args, kwargs, future))
        future.set_exception(RuntimeError("synthetic worker failure"))
        return future


class PopLabParallelTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pop-parallel-test-")
        self.addCleanup(self.directory.cleanup)
        self.serial_number = 0

    def frozen_fixture(self, *, symbols=("XSP", "MRUT"), min_pop=1):
        settings = fixtures.PopLabJobTests.modern_settings(
            strategy="Automatic", min_pop=min_pop, min_pop_enabled=True,
            min_rr=2.0, min_rr_enabled=True, max_risk_enabled=False,
            min_volume_enabled=False, scan_depth="Deep")
        job = jobs.start_job(list(symbols), settings)
        self.addCleanup(shutil.rmtree, str(Path(job.path).parent), True)
        client = SmallClosingClient(dense_symbol=symbols[0])
        with job._connect() as connection:
            for symbol in symbols:
                client.dense_symbol = symbol
                header = prepare_symbol(client, symbol, None, None, now=fixtures.NOW,
                                        force_refresh=True, allow_closing=True)
                self.assertIsNotNone(header.spot)
                connection.execute("UPDATE symbols SET status='READY',header=? WHERE symbol=?",
                                   (jobs._pack(header), symbol))
                for turn, expiry in enumerate(header.expiries):
                    loaded = load_expiration(client, header, expiry, now=fixtures.NOW,
                                             force_refresh=True, require_liquidity=False)
                    self.assertGreater(len(loaded.quote_rows), 0)
                    connection.execute("""INSERT INTO units(
                        symbol,expiry,status,turn,source,valuation,contracts)
                        VALUES (?,?,'LOADED',?,?,?,?)""",
                        (symbol, expiry.isoformat(), turn, jobs._pack(loaded),
                         fixtures.NOW.isoformat(), sum(not q.issues for q in loaded.quote_rows)))
            job._set(connection, "source_frozen", True)
            job._set(connection, "source_research", True)
            job._set(connection, "broker_credentials", "synthetic-private-value")
        return job

    def clone(self, job):
        self.serial_number += 1
        path = Path(self.directory.name) / f"serial-{self.serial_number}.sqlite"
        source, target = job._connect(), sqlite3.connect(path)
        try:
            source.backup(target)
        finally:
            source.close()
            target.close()
        return jobs.ScanJob(str(path), job.generation)

    def finish_serial(self, job):
        for _ in range(100):
            summary = job.advance(None, max_reads=0, max_models=2000, seconds=10,
                                  now=fixtures.NOW, batch_models=True)
            if summary["state"].startswith("COMPLETE"):
                return
        self.fail(f"Frozen serial fixture did not finish: {job.summary()}")

    @staticmethod
    def logical_state(job):
        with job._connect() as connection:
            return tuple(connection.iterdump())

    @staticmethod
    def comparable(job):
        with job._connect() as connection:
            codec = jobs._ResultCodec(job, connection)
            results = []
            for row in connection.execute("SELECT * FROM results ORDER BY id"):
                results.append((tuple(row)[:10] + tuple(row)[11:],
                                codec.json(row["payload"], (row["symbol"], row["expiry"]))))
            units = [tuple(row) for row in connection.execute("""SELECT symbol,expiry,status,
                source,valuation,cursor,contracts,attempted,prefiltered,evaluated,reason
                FROM units ORDER BY symbol,expiry""")]
            diagnostics = [tuple(row) for row in connection.execute(
                "SELECT * FROM diagnostics ORDER BY symbol,expiry,reason")]
            near = [tuple(row) for row in connection.execute("""SELECT id,failure_count,score
                FROM results WHERE qualified=0 ORDER BY failure_count,score DESC,id""")]
            symbols = [tuple(row) for row in connection.execute(
                "SELECT * FROM symbols ORDER BY rank")]
        return results, units, diagnostics, near, symbols

    def task(self, job, symbol="XSP", expiry=None):
        return parallel._make_task(job, symbol,
                                  expiry or fixtures.EXPIRIES[0].isoformat(),
                                  directory=self.directory.name)

    @staticmethod
    def rehash(receipt):
        return replace(receipt, sha256=hashlib.sha256(Path(receipt.path).read_bytes()).hexdigest())

    def test_worker_count_bounds_and_empty_pool(self):
        job = self.frozen_fixture()
        for workers in (0, -1, 9, True, 1.0, "2", None):
            with self.subTest(workers=workers), self.assertRaises(ValueError):
                parallel.ParallelModels(job, workers=workers)
        with patch.object(parallel, "ProcessPoolExecutor", ImmediateExecutor):
            for workers in (1, 8):
                pool = parallel.ParallelModels(job, workers=workers)
                try:
                    self.assertEqual(pool.pending, 0)
                    self.assertEqual(pool.collect(), 0)
                finally:
                    pool.close(cancel=True)

    def test_private_task_keeps_scope_and_excludes_unrelated_parent_metadata(self):
        job = self.frozen_fixture()
        before = self.logical_state(job)
        task = self.task(job)
        self.assertEqual(self.logical_state(job), before)
        self.assertNotEqual(task.path, job.path)
        child = jobs.ScanJob(task.path, job.generation)
        with child._connect() as connection:
            self.assertEqual([row[0] for row in connection.execute(
                "SELECT symbol FROM symbols ORDER BY rank")], ["XSP", "MRUT"])
            self.assertEqual([tuple(row) for row in connection.execute(
                "SELECT symbol,expiry FROM units")], [("XSP", fixtures.EXPIRIES[0].isoformat())])
            self.assertIsNone(child._meta(connection, "broker_credentials"))
        receipt = parallel._run_unit(task)
        self.assertEqual(self.logical_state(job), before)
        self.assertTrue(parallel._merge(job, task, receipt))

    def test_scheduler_capacity_excludes_inflight_and_never_merges_twice(self):
        job = self.frozen_fixture()
        before = self.logical_state(job)
        with patch.object(parallel, "ProcessPoolExecutor", ImmediateExecutor):
            pool = parallel.ParallelModels(job, workers=2)
            try:
                self.assertEqual(pool.submit_ready(), 2)
                self.assertEqual(pool.pending, 2)
                self.assertEqual(pool.submit_ready(), 0)
                self.assertEqual(self.logical_state(job), before)
                self.assertEqual(pool.collect(), 2)
                self.assertEqual(pool.pending, 0)
                after = self.logical_state(job)
                self.assertEqual(pool.collect(), 0)
                self.assertEqual(self.logical_state(job), after)
                self.assertEqual(pool.submit_ready(), 2)
                self.assertEqual(pool.collect(), 2)
                self.assertEqual(pool.submit_ready(), 0)
            finally:
                pool.close(cancel=True)

    def test_real_spawn_workers_match_every_serial_result_and_diagnostic(self):
        for minimum_pop in (1, 99):
            with self.subTest(minimum_pop=minimum_pop):
                job = self.frozen_fixture(min_pop=minimum_pop)
                serial = self.clone(job)
                self.finish_serial(serial)
                pool = parallel.ParallelModels(job, workers=2)
                try:
                    deadline = time.monotonic() + 45
                    while time.monotonic() < deadline:
                        pool.submit_ready()
                        pool.collect()
                        with job._connect() as connection:
                            loaded = connection.execute(
                                "SELECT COUNT(*) FROM units WHERE status='LOADED'").fetchone()[0]
                        if not loaded and not pool.pending:
                            break
                        time.sleep(.02)
                    else:
                        self.fail("Spawned frozen workers did not finish within the test deadline")
                finally:
                    pool.close(cancel=True)
                self.assertEqual(self.comparable(job), self.comparable(serial))
                if minimum_pop == 99:
                    self.assertEqual(len(self.comparable(job)[3]), 100)

    def test_duplicate_receipt_is_noop(self):
        job = self.frozen_fixture()
        task = self.task(job)
        receipt = parallel._run_unit(task)
        self.assertTrue(parallel._merge(job, task, receipt))
        before = self.logical_state(job)
        self.assertFalse(parallel._merge(job, task, receipt))
        self.assertEqual(self.logical_state(job), before)

    def test_resumed_cursor_and_existing_near_rows_match_serial_completion(self):
        job = self.frozen_fixture(min_pop=99)
        job.advance(None, max_reads=0, max_models=17, seconds=10,
                    now=fixtures.NOW, batch_models=True)
        with job._connect() as connection:
            self.assertGreater(connection.execute("SELECT COUNT(*) FROM results").fetchone()[0], 0)
            self.assertGreater(connection.execute(
                "SELECT COUNT(*) FROM units WHERE cursor IS NOT NULL").fetchone()[0], 0)
        serial = self.clone(job)
        self.finish_serial(serial)
        with job._connect() as connection:
            keys = [tuple(row) for row in connection.execute(
                "SELECT symbol,expiry FROM units WHERE status='LOADED' ORDER BY symbol,expiry")]
        for symbol, expiry in keys:
            task = self.task(job, symbol, expiry)
            self.assertTrue(parallel._merge(job, task, parallel._run_unit(task)))
        self.assertEqual(self.comparable(job), self.comparable(serial))

    def test_stale_generation_cursor_and_source_are_rejected_without_partial_writes(self):
        for fence in ("generation", "cursor", "source"):
            with self.subTest(fence=fence):
                job = self.frozen_fixture()
                task = self.task(job)
                receipt = parallel._run_unit(task)
                with job._connect() as connection:
                    if fence == "generation":
                        job._set(connection, "generation", "replacement-generation")
                    elif fence == "cursor":
                        connection.execute("UPDATE units SET cursor=? WHERE symbol=? AND expiry=?",
                                           (jobs._pack({"changed": True}), task.symbol, task.expiry))
                    else:
                        connection.execute("UPDATE units SET source=? WHERE symbol=? AND expiry=?",
                                           (jobs._pack("foreign-source"), task.symbol, task.expiry))
                before = self.logical_state(job)
                with self.assertRaises(ValueError):
                    parallel._merge(job, task, receipt)
                self.assertEqual(self.logical_state(job), before)

    def test_foreign_receipt_and_file_hash_are_rejected_without_writes(self):
        job = self.frozen_fixture()
        task = self.task(job)
        receipt = parallel._run_unit(task)
        for foreign in (replace(receipt, token="foreign-token"),
                        replace(receipt, symbol="FOREIGN"),
                        replace(receipt, sha256="0" * 64)):
            before = self.logical_state(job)
            with self.assertRaises(ValueError):
                parallel._merge(job, task, foreign)
            self.assertEqual(self.logical_state(job), before)

    def test_corrupt_worker_payload_rolls_back_results_cursor_and_dictionaries(self):
        job = self.frozen_fixture()
        task = self.task(job)
        receipt = parallel._run_unit(task)
        connection = sqlite3.connect(receipt.path)
        try:
            self.assertGreater(connection.execute("SELECT COUNT(*) FROM results").fetchone()[0], 0)
            connection.execute("UPDATE results SET payload=? WHERE id=(SELECT MIN(id) FROM results)",
                               (b"corrupt-worker-payload",))
            connection.commit()
        finally:
            connection.close()
        before = self.logical_state(job)
        with self.assertRaises(ValueError):
            parallel._merge(job, task, self.rehash(receipt))
        self.assertEqual(self.logical_state(job), before)

    def test_cancel_discards_unmerged_worker_results_and_preserves_parent(self):
        job = self.frozen_fixture()
        before = self.logical_state(job)
        with patch.object(parallel, "ProcessPoolExecutor", ImmediateExecutor):
            pool = parallel.ParallelModels(job, workers=2)
            self.assertEqual(pool.submit_ready(), 2)
            pool.close(cancel=True)
            self.assertEqual(pool.pending, 0)
        self.assertEqual(self.logical_state(job), before)

    def test_worker_failure_leaves_parent_cursor_and_results_untouched(self):
        job = self.frozen_fixture()
        before = self.logical_state(job)
        with patch.object(parallel, "ProcessPoolExecutor", FailedExecutor):
            pool = parallel.ParallelModels(job, workers=1)
            try:
                self.assertEqual(pool.submit_ready(), 1)
                with self.assertRaisesRegex(RuntimeError, "synthetic worker failure"):
                    pool.collect()
                self.assertEqual(pool.pending, 0)
                self.assertEqual(self.logical_state(job), before)
            finally:
                pool.close(cancel=True)

    def test_default_close_joins_and_merges_completed_work(self):
        job = self.frozen_fixture()
        with patch.object(parallel, "ProcessPoolExecutor", ImmediateExecutor):
            pool = parallel.ParallelModels(job, workers=2)
            self.assertEqual(pool.submit_ready(), 2)
            pool.close()
            self.assertEqual(pool.pending, 0)
        with job._connect() as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM units WHERE status='COMPLETE'").fetchone()[0], 2)
            self.assertGreater(connection.execute("SELECT COUNT(*) FROM results").fetchone()[0], 0)

    def test_worker_observes_stop_marker_before_modeling(self):
        job = self.frozen_fixture()
        task = self.task(job)
        Path(task.stop_path).touch()
        receipt = parallel._run_unit(task)
        child = jobs.ScanJob(receipt.path, job.generation)
        with child._connect() as connection:
            unit = connection.execute("SELECT status,attempted FROM units").fetchone()
            self.assertEqual(tuple(unit), ("LOADED", 0))
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM results").fetchone()[0], 0)
        self.assertTrue(parallel._merge(job, task, receipt))
        with job._connect() as connection:
            unit = connection.execute("SELECT status,attempted FROM units WHERE symbol=? AND expiry=?",
                                      (task.symbol, task.expiry)).fetchone()
            self.assertEqual(tuple(unit), ("LOADED", 0))

    def test_source_only_batches_quotes_and_loads_every_date_without_models(self):
        class CachedDatesClient(fixtures.BatchClosingClient):
            def get_option_expirations(self, symbol, force_refresh=False):
                payload = super().get_option_expirations(symbol, force_refresh=force_refresh)
                if not force_refresh:
                    payload["OptionExpireDateResponse"]["ExpirationDate"] = payload[
                        "OptionExpireDateResponse"]["ExpirationDate"][-1:]
                return payload

        settings = fixtures.PopLabJobTests.modern_settings(
            strategy="Automatic", max_risk_enabled=False, min_rr_enabled=True,
            min_pop=1, min_pop_enabled=True, min_volume_enabled=False)
        job = jobs.start_job(["XSP", "MRUT"], settings)
        self.addCleanup(shutil.rmtree, str(Path(job.path).parent), True)
        client = CachedDatesClient()
        with patch.object(jobs, "scan_page", side_effect=AssertionError("source-only modeled a trade")), \
             patch.object(jobs.ScanJob, "_store_candidates", side_effect=AssertionError("source-only stored a trade")):
            for _ in range(10):
                summary = job.advance(client, max_reads=3, max_models=0, seconds=3,
                                      now=fixtures.NOW, source_only=True)
                with job._connect() as connection:
                    if connection.execute("SELECT COUNT(*) FROM units WHERE status='LOADED'").fetchone()[0] == 4:
                        break
            else:
                self.fail("Source-only scheduling did not load every frozen expiration")
        self.assertEqual(summary["evaluated"], 0)
        self.assertEqual(summary["attempted"], 0)
        self.assertEqual(summary["qualified"], 0)
        self.assertEqual(summary["state"], "RUNNING")
        self.assertEqual([call[0] for call in client.calls].count("batch"), 1)
        self.assertEqual([call[0] for call in client.calls].count("quote"), 0)
        self.assertEqual([call[0] for call in client.calls].count("expirations"), 2)
        self.assertTrue(all(call[2] is True for call in client.calls if call[0] == "expirations"))
        self.assertEqual([call[0] for call in client.calls].count("chain"), 4)
        direct = fixtures.RecordedClosingClient()
        with job._connect() as connection:
            for symbol in ("XSP", "MRUT"):
                header = prepare_symbol(direct, symbol, None, None, now=fixtures.NOW,
                                        force_refresh=True, allow_closing=True)
                saved_header = connection.execute("SELECT header FROM symbols WHERE symbol=?", (symbol,)).fetchone()[0]
                self.assertEqual(saved_header, jobs._pack(header))
                for expiry in fixtures.EXPIRIES:
                    loaded = load_expiration(direct, header, expiry, now=fixtures.NOW,
                                             force_refresh=True, require_liquidity=False)
                    row = connection.execute("SELECT source,valuation,cursor,attempted,evaluated,status FROM units WHERE symbol=? AND expiry=?",
                                             (symbol, expiry.isoformat())).fetchone()
                    self.assertEqual(tuple(row), (jobs._pack(loaded), fixtures.NOW.isoformat(), None, 0, 0, "LOADED"))
        # The completed source inventory feeds the same model/merge result.
        serial = self.clone(job)
        self.finish_serial(serial)
        with patch.object(parallel, "ProcessPoolExecutor", ImmediateExecutor):
            pool = parallel.ParallelModels(job, workers=2)
            try:
                while pool.submit_ready():
                    pool.collect()
            finally:
                pool.close()
        self.assertEqual(self.comparable(job), self.comparable(serial))

    def test_source_only_zero_models_does_not_change_default_or_quick_policy(self):
        job = self.frozen_fixture()
        with self.assertRaises(ValueError):
            job.advance(None, max_reads=0, max_models=0, now=fixtures.NOW)
        before = self.comparable(job)
        summary = job.advance(None, max_reads=0, max_models=0, now=fixtures.NOW,
                              source_only=True)
        self.assertEqual(summary["evaluated"], 0)
        self.assertEqual(self.comparable(job), before)
        job.advance(None, max_reads=0, max_models=1, now=fixtures.NOW)
        self.assertGreater(job.summary()["attempted"], 0)
        quick = jobs.start_job(["XSP"], {**fixtures.SETTINGS, "scan_depth": "Quick"})
        self.addCleanup(shutil.rmtree, str(Path(quick.path).parent), True)
        client = fixtures.RecordedClosingClient()
        with self.assertRaisesRegex(ValueError, "Deep"):
            quick.advance(client, max_models=0, source_only=True, now=fixtures.NOW)
        self.assertEqual(client.calls, [])
        for invalid in (1, "true", None):
            with self.subTest(source_only=invalid), self.assertRaisesRegex(ValueError, "boolean"):
                job.advance(None, max_reads=0, max_models=1, source_only=invalid)

    def test_frozen_source_only_never_reads_market_or_models(self):
        job = self.frozen_fixture()
        before = self.logical_state(job)
        with patch.object(jobs, "prepare_symbol", side_effect=AssertionError("frozen market read")), \
             patch.object(jobs, "load_expiration", side_effect=AssertionError("frozen chain read")), \
             patch.object(jobs, "fetch_spot_batch", side_effect=AssertionError("frozen quote read")), \
             patch.object(jobs.ScanJob, "_store_candidates", side_effect=AssertionError("frozen source-only model")):
            summary = job.advance(object(), max_reads=8, max_models=0,
                                  source_only=True, now=fixtures.NOW)
        self.assertEqual(summary["attempted"], 0)
        self.assertEqual(summary["evaluated"], 0)
        self.assertEqual(self.logical_state(job), before)


if __name__ == "__main__":
    unittest.main()
