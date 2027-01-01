"""Isolated per-expiration model workers with parent-only atomic commits.

Workers receive one frozen source database, never a broker client.  Original
units remain resumable in the parent until a completed, verified child file is
merged in the parent's transaction.  Worker count bounds resources, not scope.
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime
import gc
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import uuid

from src.pop_lab_jobs import ScanJob, _ResultCodec, _NEAR_LIMIT, _ensure_result_totals, _lock


_TABLES = ("meta", "symbols", "units", "results", "diagnostics",
           "result_dictionaries", "result_record_contexts")
_FENCED_META = ("generation", "signature", "settings", "depth", "source_scope")
_COPIED_META = (*_FENCED_META, "source_research", "started", "last_data",
                "result_codec_generation", "result_codec_signature")
_UNIT_COLUMNS = ("symbol", "expiry", "status", "turn", "source", "valuation", "cursor",
                 "contracts", "attempted", "prefiltered", "evaluated", "reason")
_SOURCE_COLUMNS = ("symbol", "expiry", "source", "valuation", "contracts", "reason")
_ORIGIN = ("result_codec_generation", "result_codec_signature")


@dataclass(frozen=True)
class UnitTask:
    path: str
    generation: str
    signature: str
    symbol: str
    expiry: str
    source_hash: str
    baseline: tuple
    token: str
    stop_path: str
    scope: tuple
    origin: tuple
    model_meta: tuple


@dataclass(frozen=True)
class UnitReceipt:
    path: str
    generation: str
    signature: str
    symbol: str
    expiry: str
    token: str
    sha256: str


def _file_hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _unit_state(row):
    return tuple(hashlib.sha256(row[name]).hexdigest() if name == "source" else row[name]
                 for name in _UNIT_COLUMNS)


def _meta_rows(connection):
    return tuple((key, connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()[0])
                 for key in _FENCED_META)


def _scope(connection):
    return tuple(tuple(row) for row in connection.execute("SELECT symbol,rank FROM symbols ORDER BY rank,symbol"))


def _has_table(connection, name, schema="main"):
    return connection.execute(f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _credential_free(value):
    # Scanner settings are public model controls; refuse credential-shaped
    # additions rather than forwarding arbitrary parent configuration.
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key).lower()
            if any(word in name for word in ("token", "secret", "password", "oauth", "credential", "authorization", "client")):
                raise ValueError("Model worker settings contain a credential-shaped field")
            _credential_free(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _credential_free(item)
    elif value is not None and type(value) not in (bool, int, float, str, date, datetime):
        raise ValueError("Model worker settings contain an unsupported value")


def _make_task(job, symbol, expiry, directory=None):
    """Capture only one unit and safe model metadata under the parent lock."""
    unit_directory = Path(tempfile.mkdtemp(prefix="pop-model-unit-", dir=directory))
    unit_directory.chmod(0o700)
    path = unit_directory / "unit.sqlite"
    token = uuid.uuid4().hex
    try:
        with _lock(job.path), job._connect() as parent:
            if job._meta(parent, "generation") != job.generation:
                raise ValueError("Scan has been replaced")
            if job._meta(parent, "paused") or job._meta(parent, "depth") != "Deep":
                raise ValueError("Parallel models require an active Deep scan")
            _credential_free(job._meta(parent, "settings"))
            row = parent.execute("SELECT * FROM units WHERE symbol=? AND expiry=?", (symbol, expiry)).fetchone()
            if row is None or row["status"] != "LOADED" or not isinstance(row["source"], bytes):
                raise ValueError("Model unit is not a loaded frozen source")
            signature = job._meta(parent, "signature")
            origin = (job._meta(parent, _ORIGIN[0]) or job.generation,
                      job._meta(parent, _ORIGIN[1]) or signature)
            task = UnitTask(str(path), job.generation, signature, symbol, expiry,
                            hashlib.sha256(row["source"]).hexdigest(), _unit_state(row), token,
                            str(unit_directory / "stop"), _scope(parent), origin, _meta_rows(parent))
            child = sqlite3.connect(path)
            try:
                for table in _TABLES:
                    schema = parent.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                    if schema:
                        child.execute(schema[0])
                for key in _COPIED_META:
                    value = parent.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                    if value:
                        child.execute("INSERT INTO meta VALUES (?,?)", (key, value[0]))
                copied = ScanJob(str(path), job.generation)
                for key, value in (("paused", False), ("source_frozen", True),
                                   ("finished_at", None), ("turn", job._meta(parent, "turn") or 0),
                                   (_ORIGIN[0], origin[0]), (_ORIGIN[1], origin[1])):
                    copied._set(child, key, value)
                # Global names/ranks retain codec-origin verification, while
                # headers, pending reads and unrelated units stay out of child.
                child.executemany("INSERT INTO symbols(symbol,rank,status) VALUES (?,?,'READY')", task.scope)
                child.execute("INSERT INTO units VALUES (" + ",".join("?" for _ in _UNIT_COLUMNS) + ")",
                              tuple(row[name] for name in _UNIT_COLUMNS))
                if _has_table(parent, "result_dictionaries"):
                    dictionary = parent.execute("SELECT * FROM result_dictionaries WHERE symbol=? AND expiry=?", (symbol, expiry)).fetchone()
                    if dictionary:
                        child.execute("INSERT INTO result_dictionaries VALUES (?,?,?,?,?)", tuple(dictionary))
                _ensure_result_totals(child)
                child.commit()
            finally:
                child.close()
        path.chmod(0o600)
        return task
    except BaseException:
        shutil.rmtree(unit_directory, ignore_errors=True)
        raise


def _worker_environment():
    # Spawn has no broker object or parent database argument.  Its initializer
    # removes inherited service configuration before any model work begins.
    allowed = {key: value for key, value in os.environ.items()
               if key in {"PATH", "PYTHONPATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT"}}
    os.environ.clear()
    os.environ.update(allowed)
    os.environ.update(OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1")


def _run_unit(task):
    """Compute committed quanta and close every connection before receipt."""
    job = ScanJob(task.path, task.generation)
    while not Path(task.stop_path).exists():
        connection = job._connect()
        try:
            if job._meta(connection, "generation") != task.generation or job._meta(connection, "signature") != task.signature:
                raise ValueError("Model worker identity changed")
            before = connection.execute("SELECT * FROM units WHERE symbol=? AND expiry=?", (task.symbol, task.expiry)).fetchone()
            if before is None or before["status"] not in ("LOADED", "COMPLETE"):
                raise ValueError("Model worker source unit is missing or invalid")
            if before["status"] == "COMPLETE":
                break
            previous = _unit_state(before)
        finally:
            connection.close()
        job.advance(None, max_reads=0, max_models=2000, seconds=.5, batch_models=True)
        connection = job._connect()
        try:
            current = connection.execute("SELECT * FROM units WHERE symbol=? AND expiry=?", (task.symbol, task.expiry)).fetchone()
            if current is None or _unit_state(current) == previous:
                raise RuntimeError("Model worker did not advance its frozen unit")
        finally:
            connection.close()
    # sqlite connection context managers commit but do not close; release any
    # unreachable advance()/summary() connections before final file proof.
    gc.collect()
    connection = sqlite3.connect(task.path)
    try:
        if connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] != 0:
            raise ValueError("Model worker WAL could not be flushed")
        connection.execute("PRAGMA journal_mode=DELETE")
        if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Model worker database failed integrity validation")
    finally:
        connection.close()
    return UnitReceipt(task.path, task.generation, task.signature, task.symbol,
                       task.expiry, task.token, _file_hash(task.path))


def _readonly_uri(path):
    return Path(path).resolve().as_uri() + "?mode=ro&immutable=1"


def _validate_child(task, receipt):
    if (not isinstance(receipt, UnitReceipt) or
            (receipt.path, receipt.generation, receipt.signature, receipt.symbol, receipt.expiry, receipt.token) !=
            (task.path, task.generation, task.signature, task.symbol, task.expiry, task.token)):
        raise ValueError("Model worker receipt belongs to another task")
    if not Path(task.path).is_file() or _file_hash(task.path) != receipt.sha256:
        raise ValueError("Model worker file hash does not match receipt")
    for suffix in ("-wal", "-journal"):
        sidecar = Path(task.path + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise ValueError("Model worker has an unflushed journal")
    connection = sqlite3.connect(_readonly_uri(task.path), uri=True)
    connection.row_factory = sqlite3.Row
    try:
        if [tuple(row) for row in connection.execute("PRAGMA integrity_check")] != [("ok",)]:
            raise ValueError("Model worker database failed integrity validation")
        child = ScanJob(task.path, task.generation)
        if _meta_rows(connection) != task.model_meta or _scope(connection) != task.scope:
            raise ValueError("Model worker model metadata or symbol scope changed")
        if tuple(child._meta(connection, key) for key in _ORIGIN) != task.origin:
            raise ValueError("Model worker result origin changed")
        units = connection.execute("SELECT * FROM units").fetchall()
        if len(units) != 1:
            raise ValueError("Model worker must contain exactly one source unit")
        row = units[0]
        baseline = dict(zip(_UNIT_COLUMNS, task.baseline))
        if (tuple(row[name] for name in _SOURCE_COLUMNS if name != "source") !=
                tuple(baseline[name] for name in _SOURCE_COLUMNS if name != "source")
                or hashlib.sha256(row["source"]).hexdigest() != task.source_hash
                or row["status"] not in ("LOADED", "COMPLETE")):
            raise ValueError("Model worker frozen source changed")
        for name in ("attempted", "prefiltered", "evaluated"):
            if type(row[name]) is not int or row[name] < baseline[name]:
                raise ValueError("Model worker counters moved backwards")
        if row["prefiltered"] + row["evaluated"] > row["attempted"]:
            raise ValueError("Model worker counters are inconsistent")
        if row["status"] == "COMPLETE" and row["cursor"] is not None:
            raise ValueError("Completed model worker retained a cursor")
        for table in ("results", "diagnostics"):
            if connection.execute(f"SELECT 1 FROM {table} WHERE symbol IS NOT ? OR expiry IS NOT ? LIMIT 1",
                                  (task.symbol, task.expiry)).fetchone():
                raise ValueError("Model worker contains another unit's records")
        codec = _ResultCodec(child, connection)
        if _has_table(connection, "result_dictionaries"):
            for dictionary in connection.execute("SELECT * FROM result_dictionaries"):
                codec._load(dictionary, (task.symbol, task.expiry))
        if _has_table(connection, "result_record_contexts"):
            source_identity = codec._source((task.symbol, task.expiry))[0]
            for context in connection.execute("SELECT identity,context FROM result_record_contexts"):
                value = json.loads(context["context"])
                if (hashlib.sha256(context["context"]).hexdigest() != context["identity"]
                        or value.get("generation") != task.origin[0] or value.get("signature") != task.origin[1]
                        or (value.get("symbol"), value.get("expiry")) != (task.symbol, task.expiry)
                        or value.get("source") != source_identity):
                    raise ValueError("Model worker numeric result context changed")
        # Validate compact record hashes without constructing Candidate/JSON.
        # Legacy records retain their existing decompression/hash checks.
        from src.pop_lab_records import MAGIC
        try:
            for result in connection.execute("SELECT payload FROM results"):
                payload = result[0]
                if not isinstance(payload, bytes):
                    raise ValueError("Model worker result payload is invalid")
                if payload.startswith(MAGIC):
                    codec._record_codec((task.symbol, task.expiry))._read(payload)
                else:
                    codec.json(payload, (task.symbol, task.expiry))
        except Exception as exc:
            raise ValueError("Model worker result payload failed integrity validation") from exc
        return dict(row)
    finally:
        connection.close()


def _merge(job, task, receipt):
    """Verify one immutable child, then write only main in one transaction."""
    child_unit = _validate_child(task, receipt)
    with _lock(job.path):
        connection = sqlite3.connect(Path(job.path).resolve().as_uri() + "?mode=rw", uri=True, timeout=2)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA recursive_triggers=ON")
        try:
            connection.execute("ATTACH DATABASE ? AS model_unit", (_readonly_uri(task.path),))
            connection.execute("BEGIN IMMEDIATE")
            if (job.generation != task.generation or job._meta(connection, "generation") != task.generation
                    or job._meta(connection, "signature") != task.signature
                    or _meta_rows(connection) != task.model_meta or _scope(connection) != task.scope):
                raise ValueError("Parent scan generation, criteria or symbol scope changed")
            if _has_table(connection, "parallel_model_receipts"):
                prior = connection.execute("SELECT sha256 FROM parallel_model_receipts WHERE token=?", (task.token,)).fetchone()
                if prior is not None:
                    if prior[0] != receipt.sha256:
                        raise ValueError("Model worker receipt identity collision")
                    connection.rollback()
                    return False
            parent = connection.execute("SELECT * FROM units WHERE symbol=? AND expiry=?", (task.symbol, task.expiry)).fetchone()
            if parent is None or _unit_state(parent) != task.baseline:
                raise ValueError("Parent frozen source, valuation, cursor or counters changed")
            if connection.execute("SELECT 1 FROM units p JOIN model_unit.units c USING(symbol,expiry) WHERE p.source IS NOT c.source").fetchone():
                raise ValueError("Model worker source bytes changed")
            for key, expected in zip(_ORIGIN, task.origin):
                origin = job._meta(connection, key)
                if origin is not None and origin != expected:
                    raise ValueError("Parent result origin changed")
                if origin is None:
                    job._set(connection, key, expected)
            _ensure_result_totals(connection)
            for table in ("result_dictionaries", "result_record_contexts"):
                if not _has_table(connection, table, "model_unit"):
                    continue
                if not _has_table(connection, table):
                    schema = connection.execute("SELECT sql FROM model_unit.sqlite_master WHERE name=? AND type='table'", (table,)).fetchone()[0]
                    connection.execute(schema)
                if table == "result_dictionaries":
                    collision = connection.execute("""SELECT 1 FROM model_unit.result_dictionaries c JOIN result_dictionaries p
                        ON p.identity=c.identity OR (p.symbol=c.symbol AND p.expiry=c.expiry)
                        WHERE p.symbol IS NOT c.symbol OR p.expiry IS NOT c.expiry OR p.identity IS NOT c.identity
                            OR p.context IS NOT c.context OR p.payload IS NOT c.payload LIMIT 1""").fetchone()
                else:
                    collision = connection.execute("""SELECT 1 FROM model_unit.result_record_contexts c JOIN result_record_contexts p USING(identity)
                        WHERE p.context IS NOT c.context LIMIT 1""").fetchone()
                if collision:
                    raise ValueError("Model worker immutable result metadata collision")
                connection.execute(f"INSERT OR IGNORE INTO {table} SELECT * FROM model_unit.{table}")
            connection.execute("INSERT OR IGNORE INTO results SELECT * FROM model_unit.results")
            connection.execute("""DELETE FROM results WHERE id IN (SELECT id FROM results WHERE qualified=0
                ORDER BY failure_count,score DESC,id LIMIT -1 OFFSET ?)""", (_NEAR_LIMIT,))
            for diagnostic in connection.execute("SELECT reason,n FROM model_unit.diagnostics"):
                connection.execute("""INSERT INTO diagnostics VALUES (?,?,?,?) ON CONFLICT(symbol,expiry,reason)
                    DO UPDATE SET n=n+excluded.n""", (task.symbol, task.expiry, diagnostic[0], diagnostic[1]))
            if child_unit["status"] == "COMPLETE":
                connection.execute("DELETE FROM diagnostics WHERE symbol=? AND expiry=? AND reason=?",
                    (task.symbol, task.expiry, "COVERAGE NOTE // Full-strike work in progress; resume the returned cursor"))
            connection.execute("""UPDATE units SET status=?,turn=?,cursor=?,attempted=?,prefiltered=?,evaluated=?
                WHERE symbol=? AND expiry=?""", (child_unit["status"], child_unit["turn"], child_unit["cursor"],
                    child_unit["attempted"], child_unit["prefiltered"], child_unit["evaluated"], task.symbol, task.expiry))
            connection.execute("""UPDATE symbols SET status='COMPLETE' WHERE status='READY' AND NOT EXISTS
                (SELECT 1 FROM units WHERE units.symbol=symbols.symbol AND status IN ('PENDING','LOADED'))""")
            pending = connection.execute("SELECT 1 FROM symbols WHERE status='PENDING' UNION ALL SELECT 1 FROM units WHERE status IN ('PENDING','LOADED') LIMIT 1").fetchone()
            if pending is None and job._meta(connection, "finished_at") is None:
                job._set(connection, "finished_at", time.time())
            connection.execute("CREATE TABLE IF NOT EXISTS parallel_model_receipts(token TEXT PRIMARY KEY,sha256 TEXT NOT NULL)")
            connection.execute("INSERT INTO parallel_model_receipts VALUES (?,?)", (task.token, receipt.sha256))
            # ATTACH is read-only: no cross-database WAL commit is required.
            connection.commit()
            return True
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()


class ParallelModels:
    """Parent-thread scheduler for bounded spawned model processes."""

    def __init__(self, job, workers=2):
        if type(workers) is not int or not 1 <= workers <= 8:
            raise ValueError("Model worker count must be an integer from 1 to 8")
        if not isinstance(job, ScanJob) or not job.valid():
            raise ValueError("A current scan job is required")
        self.job, self.workers = job, workers
        self._directory = Path(tempfile.mkdtemp(prefix="raj-pop-models-"))
        self._directory.chmod(0o700)
        self._executor = ProcessPoolExecutor(max_workers=workers,
            mp_context=multiprocessing.get_context("spawn"), initializer=_worker_environment)
        self._futures = {}
        self._closed = False

    @property
    def pending(self):
        return len(self._futures)

    def submit_ready(self):
        if self._closed:
            raise RuntimeError("Parallel model scheduler is closed")
        slots = self.workers - self.pending
        if slots <= 0:
            return 0
        inflight = {(task.symbol, task.expiry) for task in self._futures.values()}
        with _lock(self.job.path), self.job._connect() as connection:
            if self.job._meta(connection, "generation") != self.job.generation:
                raise ValueError("Scan has been replaced")
            if self.job._meta(connection, "paused"):
                return 0
            ready = [tuple(row) for row in connection.execute("SELECT symbol,expiry FROM units WHERE status='LOADED' ORDER BY turn,symbol,expiry")
                     if tuple(row) not in inflight][:slots]
        submitted = 0
        for symbol, expiry in ready:
            task = _make_task(self.job, symbol, expiry, self._directory)
            try:
                future = self._executor.submit(_run_unit, task)
            except BaseException:
                shutil.rmtree(Path(task.path).parent, ignore_errors=True)
                raise
            self._futures[future] = task
            submitted += 1
        return submitted

    def collect(self):
        merged = 0
        first_error = None
        for future, task in list(self._futures.items()):
            if not future.done():
                continue
            del self._futures[future]
            try:
                if not future.cancelled():
                    merged += int(_merge(self.job, task, future.result()))
            except Exception as exc:
                if first_error is None:
                    first_error = exc
            finally:
                shutil.rmtree(Path(task.path).parent, ignore_errors=True)
        if first_error is not None:
            raise first_error
        return merged

    def close(self, cancel=False):
        if type(cancel) is not bool:
            raise ValueError("cancel must be boolean")
        if self._closed:
            return
        self._closed = True
        try:
            for future, task in self._futures.items():
                Path(task.stop_path).touch(mode=0o600)
                if cancel:
                    future.cancel()
            self._executor.shutdown(wait=True, cancel_futures=cancel)
            if not cancel:
                self.collect()
        finally:
            self._futures.clear()
            shutil.rmtree(self._directory, ignore_errors=True)
