"""Bounded, ordered immutable checkpoint prefetch and exact restore regressions."""
from contextlib import contextmanager
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.pop_lab_background import BackgroundConfig, BackgroundError, BackgroundStore
from tests import test_pop_lab_background as fixtures


class BulkPipelineTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pop-bulk-pipeline-test-")
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)/"restore.sqlite"
        self.store = BackgroundStore(BackgroundConfig("synthetic-token", fixtures.Fernet.generate_key().decode()),
                                     fixtures.MemoryGitHub(), bulk_checkpoint_reads=True)
        self.names = [f"object-{index}" for index in range(12)]
        self.plan = {"paths": self.names, "batches": [[name] for name in self.names], "bytes": 1000,
                     "objects": {name: ("a"*40, 100) for name in self.names}}
        self.free = SimpleNamespace(free=10**12)

    @contextmanager
    def source(self, batch):
        with patch.object(self.store, "_checkpoint_git", return_value="/synthetic/git"), \
             patch.object(self.store, "_checkpoint_bulk_plan", return_value=self.plan), \
             patch.object(self.store, "_checkpoint_bulk_batch", side_effect=batch), \
             patch("src.pop_lab_background.shutil.disk_usage", return_value=self.free):
            with self.store._checkpoint_bulk_source({"bytes": 1000}, self.path):
                yield self.store._checkpoint_bulk_read[1]

    def test_four_network_enters_overlap_but_reads_stay_ordered_and_parent_only(self):
        lock = threading.Lock()
        barrier = threading.Barrier(4)
        active, peak, entered, closed, reads = set(), [0], [], [], []
        parent = threading.get_ident()
        @contextmanager
        def batch(plan, names, path):
            with lock:
                active.add(names[0]); entered.append(names[0]); peak[0] = max(peak[0], len(active))
            try:
                barrier.wait(timeout=5)
                def read(name):
                    self.assertEqual(threading.get_ident(), parent)
                    reads.append(name)
                    return name.encode(), "a"*40
                yield read
            finally:
                with lock:
                    active.remove(names[0]); closed.append(names[0])
        with self.source(batch) as read:
            for name in self.names:
                self.assertEqual(read(name), (name.encode(), "a"*40))
        self.assertEqual(reads, self.names)
        self.assertEqual(set(entered), set(self.names))
        self.assertEqual(set(closed), set(self.names))
        self.assertEqual(peak[0], 4)
        self.assertFalse(active)
        self.assertNotIn("_checkpoint_bulk_read", self.store.__dict__)

    def test_wrong_order_and_consumer_corruption_close_every_started_batch(self):
        for error in ("order", "corruption"):
            entered, closed = [], []
            previous = ({"previous"}, object())
            self.store._checkpoint_bulk_read = previous
            @contextmanager
            def batch(plan, names, path):
                entered.append(names[0])
                try:
                    yield lambda name: (name.encode(), "a"*40)
                finally:
                    closed.append(names[0])
            with self.subTest(error=error), self.assertRaises(BackgroundError):
                with self.source(batch) as read:
                    if error == "order":
                        read(self.names[1])
                    else:
                        read(self.names[0])
                        raise BackgroundError("Authenticated block corruption")
            self.assertCountEqual(closed, entered)
            self.assertIs(self.store._checkpoint_bulk_read, previous)

    def test_transfer_failure_waits_for_started_workers_without_serial_fallback(self):
        started, closed = [], []
        barrier = threading.Barrier(4)
        lock = threading.Lock()
        @contextmanager
        def batch(plan, names, path):
            with lock: started.append(names[0])
            try:
                barrier.wait(timeout=5)
                if names[0] == self.names[2]:
                    raise BackgroundError("Denied immutable transfer")
                yield lambda name: (name.encode(), "a"*40)
            finally:
                with lock: closed.append(names[0])
        with self.assertRaisesRegex(BackgroundError, "Denied"):
            with self.source(batch) as read:
                for name in self.names: read(name)
        self.assertCountEqual(closed, started)
        self.assertLessEqual(len(started), 4)
        self.assertNotIn("_checkpoint_bulk_read", self.store.__dict__)

    def test_insufficient_window_space_selects_serial_before_any_transfer(self):
        from src.pop_lab_background import _CHECKPOINT_READ_RESERVE
        self.free.free = 1000+3*100+_CHECKPOINT_READ_RESERVE
        entered, closed, owner = [], [], threading.get_ident()
        @contextmanager
        def batch(plan, names, path):
            self.assertEqual(threading.get_ident(), owner)
            entered.append(names[0])
            try: yield lambda name: (name.encode(), "a"*40)
            finally: closed.append(names[0])
        with self.source(batch) as read:
            self.assertEqual(entered, [])
            for name in self.names: read(name)
        self.assertEqual(entered, self.names)
        self.assertEqual(closed, self.names)

    def test_space_loss_before_next_launch_stops_and_cleans_active_batches(self):
        from src.pop_lab_background import _CHECKPOINT_READ_RESERVE
        entered, closed = [], []
        @contextmanager
        def batch(plan, names, path):
            entered.append(names[0])
            try: yield lambda name: (name.encode(), "a"*40)
            finally: closed.append(names[0])
        with self.assertRaisesRegex(BackgroundError, "disk space"):
            with self.source(batch) as read:
                read(self.names[0])
                self.free.free = 1000+3*400+_CHECKPOINT_READ_RESERVE-1
                read(self.names[1])
        self.assertCountEqual(closed, entered)
        self.assertTrue(set(entered).issubset(set(self.names[:4])))


class BulkPipelineExactRestoreTests(unittest.TestCase):
    GitHub = fixtures.CheckpointStorageTests.GitHub
    setUp = fixtures.CheckpointStorageTests.setUp
    track = fixtures.CheckpointStorageTests.track
    job = fixtures.CheckpointStorageTests.job
    saved = fixtures.CheckpointStorageTests.saved
    digest = staticmethod(fixtures.CheckpointStorageTests.digest)
    bulk_fixture = fixtures.BulkCheckpointReadTests.bulk_fixture
    transport = fixtures.BulkCheckpointReadTests.transport

    def test_real_encrypted_chunk_and_bundle_pipeline_preserves_full_sqlite_and_summary(self):
        for bundles in (False, True):
            with self.subTest(bundles=bundles), patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES", 4096):
                saved, job, descriptor, metadata = self.bulk_fixture(bundles)
                reader = BackgroundStore(self.store.config, self.http, bulk_checkpoint_reads=True)
                with patch("src.pop_lab_background._CHECKPOINT_READ_BATCH_OBJECTS", 3), self.transport(reader, metadata) as state:
                    restored = self.track(reader.restore_job(saved))
                self.assertEqual(self.digest(restored.path), descriptor["sha256"])
                self.assertEqual(restored.summary(), job.summary())
                self.assertGreater(len(state["fetches"]), 1)
                self.assertTrue(all(process.closed for process in state["processes"]))
                self.assertTrue(all(not path.exists() for path in state["folders"]))

    def test_real_cipher_corruption_and_denial_preserve_cache_and_clean_all_processes(self):
        with patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES", 4096):
            saved, _, _, metadata = self.bulk_fixture()
            for error in ("hash", "size", "truncated", "denied"):
                reader = BackgroundStore(self.store.config, self.http, bulk_checkpoint_reads=True)
                previous = reader._verified_checkpoint_chunks = {"previous-verified"}
                before = len(self.http.calls)
                with self.subTest(error=error), patch("src.pop_lab_background._CHECKPOINT_READ_BATCH_OBJECTS", 3), \
                     self.transport(reader, metadata, object_error=error, git_denial=error == "denied") as state:
                    with self.assertRaises(BackgroundError): reader.restore_job(saved)
                self.assertIs(reader._verified_checkpoint_chunks, previous)
                self.assertTrue(all(process.closed for process in state["processes"]))
                self.assertTrue(all(not path.exists() for path in state["folders"]))
                self.assertFalse(any("/contents/pop-lab/v1/checkpoints/" in suffix or suffix.startswith("/git/blobs/")
                                     for _, suffix, _ in self.http.calls[before:]))


if __name__ == "__main__":
    unittest.main()
