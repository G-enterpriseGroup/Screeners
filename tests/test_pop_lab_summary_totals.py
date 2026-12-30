"""Exact transactional P.O.P summaries, including legacy read-only history."""

from pathlib import Path
import random
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from src import pop_lab_jobs as jobs
from tests.test_pop_lab_jobs import NOW, SETTINGS, RecordedClosingClient


class PopLabSummaryTotalsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="pop-totals-test-")
        self.addCleanup(directory.cleanup)
        real_mkdtemp = tempfile.mkdtemp
        temp_patch = patch.object(jobs.tempfile, "mkdtemp", side_effect=lambda **kwargs:
                                  real_mkdtemp(dir=directory.name, **kwargs))
        temp_patch.start()
        self.addCleanup(temp_patch.stop)
        self.job = jobs.start_job(["XSP"], {**SETTINGS, "scan_depth": "Deep"})
        self.connection = self.job._connect()
        self.addCleanup(self.connection.close)

    @staticmethod
    def insert(connection, identity, qualified=1, pop=50., rr=2., unbounded=0,
               research=0, *, replace=False):
        connection.execute("INSERT OR "+("REPLACE" if replace else "IGNORE")+
            " INTO results VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(identity), "XSP", "2026-12-18", qualified, 1., pop, rr, unbounded,
             research, 0, b"thin payload", "Long straddle", b"reasons"))

    def exact(self, connection=None):
        connection = connection or self.connection
        expected = dict(connection.execute(jobs._RESULT_AGGREGATE).fetchone())
        self.assertEqual(dict(jobs._result_counts(connection)), expected)
        return expected

    def test_nulls_tied_peaks_duplicate_ignore_and_replacement(self):
        connection = self.connection
        self.insert(connection, "unknown", None, None, None, None, None)
        self.assertEqual(self.exact(), {"qualified": 0, "near": 0,
            "highest_pop": None, "best_rr": None, "unbounded": 0, "research": 0})
        for identity in ("first", "second"):
            self.insert(connection, identity, 1, 90., 8., 1, 1)
        self.insert(connection, "first", 0, 99., 100., 0, 0)
        self.assertEqual(self.exact()["qualified"], 2)
        connection.execute("DELETE FROM results WHERE id='first'")
        self.assertEqual(jobs._read_result_totals(connection)["dirty"], 0)
        self.exact()
        self.assertEqual(connection.execute("PRAGMA recursive_triggers").fetchone()[0], 1)
        self.insert(connection, "second", 0, 20., None, 0, 0, replace=True)
        self.assertEqual(jobs._read_result_totals(connection)["dirty"], 1)
        self.assertEqual(self.exact()["highest_pop"], 20.)
        jobs._ensure_result_totals(connection)
        self.assertEqual(jobs._read_result_totals(connection)["dirty"], 0)
        self.exact()
        connection.execute("UPDATE results SET pop=80,rr=7,qualified=1 WHERE id='second'")
        self.exact()
        jobs._ensure_result_totals(connection)
        connection.execute("DELETE FROM results")
        self.exact()
        jobs._ensure_result_totals(connection)
        self.assertEqual(jobs._read_result_totals(connection)["dirty"], 0)
        self.assertIsNone(self.exact()["highest_pop"])

    def test_randomized_mutations_and_rollbacks_match_original_aggregate(self):
        connection = self.connection
        randomizer = random.Random(27013)
        for step in range(900):
            identity = str(randomizer.randrange(90))
            values = (randomizer.choice((None, 0, 1)),
                      randomizer.choice((None, 0., -0., 20., 50., 99.)),
                      randomizer.choice((None, 0., -0., 1., 2., 8.)),
                      randomizer.choice((None, 0, 1)),
                      randomizer.choice((None, 0, 1)))
            operation = randomizer.randrange(5)
            if operation < 2:
                self.insert(connection, identity, *values, replace=operation == 1)
            elif operation == 2:
                connection.execute("DELETE FROM results WHERE id=?", (identity,))
            elif operation == 3:
                connection.execute("UPDATE results SET qualified=?,pop=?,rr=?,unbounded=?,research=? "
                                   "WHERE id=?", (*values, identity))
            elif step % 29 == 0:
                jobs._clear_results(connection)
            with self.subTest(step=step):
                self.exact()
                if step % 7 == 0:
                    jobs._ensure_result_totals(connection)
                    self.assertEqual(jobs._read_result_totals(connection)["dirty"], 0)
                    self.exact()
                if step % 97 == 0:
                    connection.commit()
                    before = self.exact()
                    connection.execute("BEGIN")
                    connection.execute("DELETE FROM results")
                    self.exact()
                    connection.rollback()
                    self.assertEqual(self.exact(), before)

    def test_passive_legacy_dirty_malformed_and_missing_trigger_never_write(self):
        connection = self.connection
        for shape in ("legacy", "dirty", "bad_values", "bad_schema", "missing_trigger"):
            with self.subTest(shape=shape):
                jobs._clear_results(connection)
                self.insert(connection, "low", pop=20.)
                self.insert(connection, "high", pop=90.)
                if shape == "legacy":
                    jobs._drop_result_totals(connection)
                elif shape == "dirty":
                    connection.execute("DELETE FROM results WHERE id='high'")
                elif shape == "bad_values":
                    connection.execute("UPDATE result_totals SET qualified='invalid'")
                elif shape == "bad_schema":
                    jobs._drop_result_totals(connection)
                    connection.execute("CREATE TABLE result_totals(singleton INTEGER)")
                    connection.execute("INSERT INTO result_totals VALUES (1)")
                else:
                    connection.execute("DROP TRIGGER result_totals_insert")
                    self.insert(connection, "new", pop=99.)
                connection.commit()
                before = tuple(connection.iterdump())
                expected = self.exact()
                opened = []
                def readonly_connect(instance):
                    reader = sqlite3.connect(instance.path)
                    reader.row_factory = sqlite3.Row
                    reader.execute("PRAGMA query_only=ON")
                    opened.append(reader)
                    return reader
                try:
                    with patch.object(jobs.ScanJob, "_connect", new=readonly_connect):
                        summary = self.job.summary()
                    self.assertEqual({key: summary[key] for key in expected}, expected)
                finally:
                    for reader in opened:
                        reader.close()
                self.assertEqual(tuple(connection.iterdump()), before)

    def test_active_advance_installs_legacy_and_repairs_deleted_peaks(self):
        connection = self.connection
        self.insert(connection, "low", pop=20.)
        jobs._drop_result_totals(connection)
        connection.commit()
        self.job.summary()
        self.assertIsNone(jobs._read_result_totals(connection))
        class Forbidden:
            def __getattr__(self, name):
                raise AssertionError("No provider read should occur")
        self.job.advance(Forbidden(), max_reads=0, max_models=1, now=NOW)
        self.assertIsNotNone(jobs._read_result_totals(connection))
        self.insert(connection, "high", pop=99.)
        connection.execute("DELETE FROM results WHERE id='high'")
        connection.commit()
        self.assertEqual(jobs._read_result_totals(connection)["dirty"], 1)
        self.job.advance(Forbidden(), max_reads=0, max_models=1, now=NOW)
        self.assertEqual(jobs._read_result_totals(connection)["dirty"], 0)
        self.exact()

    def test_whole_table_reset_avoids_row_triggers_and_rebuilds_zero_totals(self):
        connection = self.connection
        for identity in range(500):
            self.insert(connection, identity)
        connection.commit()
        statements = []
        connection.set_trace_callback(statements.append)
        jobs._clear_results(connection)
        connection.set_trace_callback(None)
        self.assertEqual(sum(sql == "DELETE FROM results" for sql in statements), 1)
        self.assertEqual(self.exact()["qualified"], 0)
        self.assertEqual(jobs._read_result_totals(connection)["dirty"], 0)
        self.insert(connection, "again")
        connection.commit()
        restarted = jobs.start_job(["XSP"], {**SETTINGS, "scan_depth": "Deep"}, previous=self.job)
        self.assertEqual(restarted.summary()["qualified"], 0)
        self.assertNotEqual(restarted.generation, self.job.generation)

    def test_totals_are_intrinsic_to_consistent_sqlite_snapshot(self):
        connection = self.connection
        self.insert(connection, "saved", pop=30.)
        connection.commit()
        frozen_path = Path(self.job.path).with_name("frozen.sqlite")
        with sqlite3.connect(frozen_path) as target:
            connection.backup(target)
        frozen = jobs.ScanJob(str(frozen_path), self.job.generation)
        before = frozen.summary()
        self.insert(connection, "working", pop=90.)
        connection.commit()
        self.assertEqual(frozen.summary(), before)
        self.assertEqual(before["qualified"], 1)
        self.assertEqual(self.job.summary()["qualified"], 2)

    def test_migration_and_whole_table_reset_are_atomic_and_rollback_together(self):
        connection = self.connection
        self.insert(connection, "original")
        jobs._drop_result_totals(connection)
        connection.commit()
        jobs._ensure_result_totals(connection)
        self.assertTrue(connection.in_transaction)
        peer = sqlite3.connect(self.job.path, timeout=0)
        try:
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                self.insert(peer, "concurrent")
        finally:
            peer.close()
        connection.rollback()
        self.assertIsNone(jobs._read_result_totals(connection))
        self.assertEqual(self.exact()["qualified"], 1)
        jobs._ensure_result_totals(connection)
        connection.commit()
        jobs._clear_results(connection)
        self.assertEqual(self.exact()["qualified"], 0)
        connection.rollback()
        self.assertEqual(self.exact()["qualified"], 1)
        self.assertEqual(jobs._read_result_totals(connection)["dirty"], 0)

    def test_recorded_replay_resets_totals_without_changing_source(self):
        client = RecordedClosingClient()
        for _ in range(20):
            if self.job.advance(client, max_reads=8, max_models=50, seconds=2,
                                now=NOW)["state"].startswith("COMPLETE"):
                break
        self.assertGreater(self.job.summary()["qualified"], 0)
        before = tuple(self.connection.iterdump())
        replay = jobs.replay_recorded_job(self.job, ["XSP"], self.job.settings())
        self.assertEqual(replay.summary()["qualified"], 0)
        with replay._connect() as connection:
            self.assertEqual(jobs._read_result_totals(connection)["dirty"], 0)
        self.assertEqual(tuple(self.connection.iterdump()), before)


if __name__ == "__main__":
    unittest.main()
