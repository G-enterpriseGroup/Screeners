"""Actual spawned-model integration through durable worker checkpoints/export."""

import gzip
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from scripts.run_pop_lab_scan import run_job
from src.pop_lab_parallel import ParallelModels
from tests import test_pop_lab_background as background
from tests import test_pop_lab_jobs as jobs
from tests import test_pop_lab_parallel as parallel_fixtures


class ParallelWorkerTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict("os.environ", {
            "GITHUB_RUN_ID": "local-parallel-worker-test",
            "POP_LAB_MIN_REQUEST_INTERVAL_SECONDS": "0",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.fixtures = parallel_fixtures.PopLabParallelTests()
        self.fixtures.setUp()
        self.addCleanup(self.fixtures.doCleanups)

    def submitted_seed(self, seed):
        store, _ = background.fixture()
        settings = {**seed.settings(), "scan_depth": "Deep"}
        manifest = store.submit(["XSP", "MRUT"], settings, background.credentials(), "owner")
        manifest = store.checkpoint(manifest, seed, "", status="queued")
        return store, manifest

    def keep_restored(self, job):
        self.addCleanup(shutil.rmtree, str(Path(job.path).parent), True)
        return job

    def test_real_spawn_worker_restore_and_full_export_match_serial(self):
        seed = self.fixtures.frozen_fixture()
        outcomes = []
        for workers in (0, 2):
            with self.subTest(model_workers=workers):
                store, manifest = self.submitted_seed(seed)
                raw = jobs.BatchClosingClient()
                with tempfile.TemporaryDirectory(prefix="pop-parallel-worker-output-") as directory:
                    done = run_job(store, manifest["job_id"], output_dir=directory,
                                   client_factory=lambda *args: raw, model_workers=workers)
                    self.assertEqual(done["status"], "complete", done.get("error"))
                    self.assertEqual(raw.calls, [])
                    restored = self.keep_restored(store.restore_job(done))
                    self.assertEqual(restored.summary()["done"], 4)
                    self.assertGreater(restored.result_count(), 100)
                    with gzip.open(Path(directory) / "results.jsonl.gz", "rt") as stream:
                        exported = stream.read().splitlines()
                    self.assertEqual(exported, list(restored.iter_candidate_json()))
                    self.assertEqual(len(exported), done["summary"]["qualified"])
                    stages = [json.loads(line)["stage"] for line in
                              (Path(directory) / "scan.log.txt").read_text().splitlines()]
                    self.assertEqual("MODEL WORKERS" in stages, bool(workers))
                    outcomes.append((self.fixtures.comparable(restored), exported))
        self.assertEqual(outcomes[1], outcomes[0])

    def test_cancel_running_spawn_workers_checkpoints_resumable_exact_work(self):
        seed = self.fixtures.frozen_fixture()
        expected = self.fixtures.clone(seed)
        self.fixtures.finish_serial(expected)
        store, manifest = self.submitted_seed(seed)
        raw = jobs.BatchClosingClient()
        submitted = ParallelModels.submit_ready
        cancelled = []

        def submit_and_cancel(pool):
            count = submitted(pool)
            if count and not cancelled:
                self.assertGreater(pool.pending, 0)
                store.cancel(store.get_manifest(manifest["job_id"]))
                cancelled.append(True)
            return count

        ticks = [0.0]

        def clock():
            ticks[0] += 10
            return ticks[0]

        with tempfile.TemporaryDirectory(prefix="pop-parallel-worker-cancel-") as directory, \
             patch.object(ParallelModels, "submit_ready", submit_and_cancel):
            done = run_job(store, manifest["job_id"], output_dir=directory,
                           client_factory=lambda *args: raw, model_workers=2,
                           checkpoint_seconds=3600, clock=clock)
            self.assertTrue(cancelled)
            self.assertEqual(done["status"], "cancelled", done.get("error"))
            self.assertTrue(done["cancel_requested"])
            self.assertTrue(done["checkpoint"])
            self.assertEqual(raw.calls, [])
            restored = self.keep_restored(store.restore_job(done))
            with restored._connect() as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM units").fetchone()[0], 4)
                self.assertGreaterEqual(connection.execute(
                    "SELECT COUNT(*) FROM units WHERE status='LOADED'").fetchone()[0], 2)
            with gzip.open(Path(directory) / "results.jsonl.gz", "rt") as stream:
                self.assertEqual(stream.read().splitlines(), list(restored.iter_candidate_json()))
            self.fixtures.finish_serial(restored)
            self.assertEqual(self.fixtures.comparable(restored), self.fixtures.comparable(expected))


if __name__ == "__main__":
    unittest.main()
