"""P.O.P Lab's resumable, read-only broad-universe search.

Quotes and results live in a private temporary SQLite file, not browser state.
Each advance performs bounded work and checkpoints results with its cursor.
This module has no account, preview or order API.
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, timezone
import hashlib
import json
import math
from heapq import nsmallest
from pathlib import Path
import sqlite3
import struct
import shutil
import tempfile
import threading
import time
from typing import Any
import uuid
import zlib

from src.pop_lab_data import (CLOSING_STATUSES, ChainSnapshot, LoadedSymbol, OptionQuote, SpotQuote,
                              fetch_spot_batch, load_expiration, prepare_symbol,
                              prepared_spot_is_current)
from src.pop_lab_math import Analysis, Leg
from src.pop_lab_scan import Candidate, _quote_is_modelable, qualification, scan_page
from src.pop_lab_filters import expiry_bounds, is_modern

_TYPES = {cls.__name__: cls for cls in
          (ChainSnapshot, LoadedSymbol, OptionQuote, SpotQuote, Analysis, Leg, Candidate)}
_ENCODE_FIELDS = {cls: dataclasses.fields(cls) for cls in _TYPES.values()}
_ENCODE_SCALARS = (str, int, float, bool)
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_NEAR_LIMIT = 100
_QUICK_ATTEMPTS = 128
_RESULT_CODEC_MAGIC = b"POPRZD1\0"
_RESULT_CODEC_HEADER = struct.Struct(">Q32s")
_RESULT_DICTIONARY_BYTES = 32768
_PRESENTATION_SETTINGS = frozenset({"auto_refresh", "refresh_seconds", "credit_target",
                                    "debit_target", "max_contracts"})


def _immutable_encode_atom(value: Any) -> bool:
    kind = type(value)
    return (value is None or kind in _ENCODE_SCALARS or kind is date
            or kind is datetime and (value.tzinfo is None or type(value.tzinfo) is timezone))


def _encode(value: Any, memo: dict | None = None) -> Any:
    kind = type(value)
    if value is None or kind in _ENCODE_SCALARS:
        return value
    if memo is not None and kind in (OptionQuote, date, datetime):
        previous = memo.get(id(value))
        if previous is not None and previous[0] is value:
            return previous[1]
        immutable = (_immutable_encode_atom(value) if kind is not OptionQuote else
                     all(_immutable_encode_atom(part) or type(part) is tuple
                         and all(_immutable_encode_atom(item) for item in part)
                         for part in (getattr(value, field.name) for field in _ENCODE_FIELDS[OptionQuote])))
        if immutable:
            encoded = _encode(value)
            memo[id(value)] = (value, encoded)
            return encoded
    try:
        fields = _ENCODE_FIELDS.get(kind)
    except TypeError:
        fields = None
    if fields is None and dataclasses.is_dataclass(value):
        fields = dataclasses.fields(value)
    if fields is not None:
        return {"type": type(value).__name__, "fields": {
            field.name: _encode(getattr(value, field.name), memo) for field in fields}}
    if isinstance(value, datetime):
        return {"datetime": value.isoformat()}
    if isinstance(value, date):
        return {"date": value.isoformat()}
    if isinstance(value, tuple):
        return {"tuple": [_encode(item, memo) for item in value]}
    if isinstance(value, list):
        return [_encode(item, memo) for item in value]
    if isinstance(value, dict):
        return {str(key): _encode(item, memo) for key, item in value.items()}
    return value


def _decode(value: Any) -> Any:
    if isinstance(value, list):
        return [_decode(item) for item in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {"datetime"}:
        return datetime.fromisoformat(value["datetime"])
    if set(value) == {"date"}:
        return date.fromisoformat(value["date"])
    if set(value) == {"tuple"}:
        return tuple(_decode(item) for item in value["tuple"])
    if set(value) == {"type", "fields"}:
        cls = _TYPES.get(value["type"])
        if cls is None:
            raise ValueError("Unsupported scan record type")
        return cls(**{key: _decode(item) for key, item in value["fields"].items()})
    return {key: _decode(item) for key, item in value.items()}


def _pack(value: Any, *, encode_memo: dict | None = None) -> bytes:
    return zlib.compress(json.dumps(_encode(value, encode_memo), separators=(",", ":"),
                                    allow_nan=False).encode(), level=3)


def _unpack(value: bytes) -> Any:
    return _decode(json.loads(zlib.decompress(value)))


def _key(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     default=str).encode()).hexdigest()


class _ResultCodec:
    """Lossless result-only streams; dictionaries belong to this job's frozen units."""

    def __init__(self, job, connection, *, source=None, numeric=False):
        self.job, self.connection = job, connection
        self.context = None
        self.dictionaries, self.units, self.sources = {}, {}, {}
        self.table = None
        self.numeric = bool(numeric)
        self.record_source = source
        self.record_codecs = {}

    def _record_codec(self, unit, *, write=False):
        from src.pop_lab_records import RecordCodec
        if unit not in self.record_codecs:
            source_identity = self._source(unit)
            if source_identity is None:
                if write:
                    return None
                raise ValueError("Numeric result frozen source is missing")
            source = self.record_source
            if (not isinstance(source, LoadedSymbol) or source.symbol != unit[0]
                    or any(q.expiration.isoformat() != unit[1] for q in source.quote_rows)):
                row = self.connection.execute("SELECT source FROM units WHERE symbol=? AND expiry=?", unit).fetchone()
                if row is None or not isinstance(row[0], bytes):
                    raise ValueError("Numeric result frozen source is missing")
                source = _unpack(row[0])
            self.record_codecs[unit] = RecordCodec(self.connection, source=source, unit=unit,
                origin=self._context(write=write), source_identity=source_identity[0],
                encode=_encode, decode=_decode)
        return self.record_codecs[unit]

    def _table(self, write=False):
        if self.table is None:
            self.table = self.connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='result_dictionaries'").fetchone() is not None
        if not self.table and write:
            if not self.connection.in_transaction:
                self.connection.execute("BEGIN")
            self.connection.execute("""CREATE TABLE result_dictionaries(
                symbol TEXT NOT NULL,expiry TEXT NOT NULL,identity TEXT NOT NULL UNIQUE,
                context BLOB NOT NULL,payload BLOB NOT NULL,PRIMARY KEY(symbol,expiry))""")
            self.table = True
        return self.table

    def _context(self, write=False):
        if self.context is None:
            if self.job._meta(self.connection, "generation") != self.job.generation:
                raise ValueError("Scan has been replaced")
            origin = self.job._meta(self.connection, "result_codec_generation")
            if origin is None and write:
                origin = self.job.generation
                self.job._set(self.connection, "result_codec_generation", origin)
            signature = self.job._meta(self.connection, "signature")
            origin_signature = self.job._meta(self.connection, "result_codec_signature")
            if origin_signature is None and write:
                origin_signature = signature
                self.job._set(self.connection, "result_codec_signature", origin_signature)
            if (not isinstance(origin, str) or len(origin) != 32 or any(c not in "0123456789abcdef" for c in origin)
                    or not isinstance(signature, str) or len(signature) != 64 or any(c not in "0123456789abcdef" for c in signature)
                    or not isinstance(origin_signature, str) or len(origin_signature) != 64
                    or any(c not in "0123456789abcdef" for c in origin_signature)):
                raise ValueError("Result dictionary job identity is invalid")
            if origin_signature != signature:
                settings = self.job._meta(self.connection, "settings")
                symbols = [row[0] for row in self.connection.execute("SELECT symbol FROM symbols ORDER BY rank")]
                if (not isinstance(settings, dict) or self.job._meta(self.connection, "depth") != "Deep"
                        or origin_signature != job_signature(symbols, {**settings, "scan_depth": "Quick"})
                        or signature != job_signature(symbols, {**settings, "scan_depth": "Deep"})):
                    raise ValueError("Result dictionary criteria have changed")
            self.context = origin, origin_signature
        return self.context

    def _source(self, unit):
        if unit in self.sources:
            return self.sources[unit], None
        row = self.connection.execute("SELECT source,valuation FROM units WHERE symbol=? AND expiry=?", unit).fetchone()
        if row is None or not isinstance(row[0], bytes) or not isinstance(row[1], str):
            return None
        identity = _key((hashlib.sha256(row[0]).hexdigest(), row[1]))
        self.sources[unit] = identity
        return identity, row[0]

    @staticmethod
    def _inflate(payload, size, prepared=None):
        if not isinstance(payload, bytes):
            raise ValueError("Result compressed data is invalid")
        decoder = prepared.copy() if prepared is not None else zlib.decompressobj()
        raw = decoder.decompress(payload, size+1)
        if len(raw) != size or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError("Result compressed data failed integrity validation")
        return raw

    def _load(self, row, unit):
        identity = row["identity"]
        if identity not in self.dictionaries:
            encoded = row["context"]
            if not isinstance(encoded, bytes):
                raise ValueError("Result dictionary identity is invalid")
            value = json.loads(encoded)
            origin, signature = self._context()
            source = self._source(unit)
            if (not isinstance(value, dict) or set(value) != {"version", "generation", "signature", "symbol", "expiry", "source", "dictionary", "bytes"}
                    or type(value["version"]) is not int or value["version"] != 1 or value["generation"] != origin
                    or value["signature"] != signature or (value["symbol"], value["expiry"]) != unit
                    or (row["symbol"], row["expiry"]) != unit or source is None or value["source"] != source[0]
                    or type(value["bytes"]) is not int or not 0 < value["bytes"] <= _RESULT_DICTIONARY_BYTES
                    or not isinstance(value["dictionary"], str) or len(value["dictionary"]) != 64
                    or _key(value) != identity):
                raise ValueError("Result dictionary identity does not match this frozen unit")
            raw = self._inflate(row["payload"], value["bytes"])
            if hashlib.sha256(raw).hexdigest() != value["dictionary"]:
                raise ValueError("Result dictionary failed integrity validation")
            self.dictionaries[identity] = [value, raw, None, None]
        value = self.dictionaries[identity]
        if (value[0]["symbol"], value[0]["expiry"]) != unit:
            raise ValueError("Result dictionary belongs to another unit")
        self.units[unit] = identity
        return identity, value

    def pack(self, candidate, *, encode_memo=None):
        if self.numeric:
            unit = candidate.symbol, candidate.expiry.isoformat()
            codec = self._record_codec(unit, write=True)
            packed = codec.pack(candidate) if codec is not None else None
            if packed is not None:
                return packed
        raw = json.dumps(_encode(candidate, encode_memo), separators=(",", ":"), allow_nan=False).encode()
        unit = candidate.symbol, candidate.expiry.isoformat()
        identity = self.units.get(unit)
        if identity is not None:
            value = self.dictionaries[identity]
        else:
            row = (self.connection.execute("SELECT * FROM result_dictionaries WHERE symbol=? AND expiry=?", unit).fetchone()
                   if self._table() else None)
            if row is None:
                source = self._source(unit)
                if source is None:
                    return zlib.compress(raw, 3)
                self._table(write=True)
                origin, signature = self._context(write=True)
                dictionary = (zlib.decompress(source[1])+raw)[-_RESULT_DICTIONARY_BYTES:]
                context = dict(version=1, generation=origin, signature=signature, symbol=unit[0], expiry=unit[1],
                               source=source[0], dictionary=hashlib.sha256(dictionary).hexdigest(), bytes=len(dictionary))
                identity = _key(context)
                encoded = json.dumps(context, sort_keys=True, separators=(",", ":")).encode()
                self.connection.execute("INSERT INTO result_dictionaries VALUES (?,?,?,?,?)",
                                        (*unit, identity, encoded, zlib.compress(dictionary, 3)))
                self.units[unit] = identity
                value = self.dictionaries[identity] = [context, dictionary, None, None]
            else:
                identity, value = self._load(row, unit)
        if value[2] is None:
            value[2] = zlib.compressobj(level=3, zdict=value[1])
        compressor = value[2].copy()
        packed = compressor.compress(raw)+compressor.flush()
        return (_RESULT_CODEC_MAGIC+bytes.fromhex(identity)+_RESULT_CODEC_HEADER.pack(len(raw), hashlib.sha256(raw).digest())+packed)

    def json(self, payload, unit):
        from src.pop_lab_records import MAGIC
        if payload.startswith(MAGIC):
            return self._record_codec(unit).json(payload)
        if not payload.startswith(_RESULT_CODEC_MAGIC):
            return zlib.decompress(payload)
        offset = len(_RESULT_CODEC_MAGIC)
        if len(payload) <= offset+32+_RESULT_CODEC_HEADER.size or not self._table():
            raise ValueError("Result dictionary record is invalid")
        identity = payload[offset:offset+32].hex()
        if identity in self.dictionaries:
            value = self.dictionaries[identity]
            if (value[0]["symbol"], value[0]["expiry"]) != unit:
                raise ValueError("Result dictionary belongs to another unit")
        else:
            row = self.connection.execute("SELECT * FROM result_dictionaries WHERE identity=?", (identity,)).fetchone()
            if row is None:
                raise ValueError("Result dictionary is missing")
            _, value = self._load(row, unit)
        size, digest = _RESULT_CODEC_HEADER.unpack_from(payload, offset+32)
        if size == 0:
            raise ValueError("Result JSON size is invalid")
        if value[3] is None:
            value[3] = zlib.decompressobj(zdict=value[1])
        raw = self._inflate(payload[offset+32+_RESULT_CODEC_HEADER.size:], size, value[3])
        if hashlib.sha256(raw).digest() != digest:
            raise ValueError("Result JSON failed integrity validation")
        return raw

    def unpack(self, payload, unit):
        from src.pop_lab_records import MAGIC
        if payload.startswith(MAGIC):
            return self._record_codec(unit).unpack(payload)
        return _decode(json.loads(self.json(payload, unit)))


def _lock(path: str) -> threading.RLock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(path, threading.RLock())


_RESULT_AGGREGATE = """SELECT COALESCE(SUM(qualified),0) AS qualified,
    COALESCE(SUM(qualified=0),0) AS near,MAX(pop) AS highest_pop,MAX(rr) AS best_rr,
    COALESCE(MAX(unbounded),0) AS unbounded,COALESCE(MAX(research),0) AS research FROM results"""
_RESULT_PEAKS = (("pop", "highest_pop"), ("rr", "best_rr"),
                 ("unbounded", "unbounded"), ("research", "research"))
_RESULT_TRIGGERS = tuple("result_totals_"+event for event in ("insert", "delete", "update"))


def _read_result_totals(connection: sqlite3.Connection):
    """Return a structurally valid cache, without migrating passive history."""
    try:
        row = connection.execute("SELECT * FROM result_totals WHERE singleton=1").fetchone()
        if row is None or row["version"] != 1 or row["dirty"] not in (0, 1):
            return None
        if any(type(row[key]) is not int or row[key] < 0 for key in ("qualified", "near")):
            return None
        for column, name in _RESULT_PEAKS:
            count = row[column+"_n"]
            if type(count) is not int or (not row["dirty"] and count < 0):
                return None
            if row[name] is not None and type(row[name]) not in (int, float):
                return None
            if not row["dirty"] and (count == 0) != (row[name] is None):
                return None
        placeholders = ",".join("?" for _ in _RESULT_TRIGGERS)
        installed = connection.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' "
            "AND tbl_name='results' AND name IN ("+placeholders+")", _RESULT_TRIGGERS).fetchone()[0]
        return row if installed == len(_RESULT_TRIGGERS) else None
    except (sqlite3.OperationalError, IndexError, KeyError, TypeError):
        return None


def _result_counts(connection: sqlite3.Connection):
    row = _read_result_totals(connection)
    if row is None or row["dirty"]:
        return connection.execute(_RESULT_AGGREGATE).fetchone()
    return {"qualified": row["qualified"], "near": row["near"],
            "highest_pop": row["highest_pop"], "best_rr": row["best_rr"],
            "unbounded": row["unbounded"] if row["unbounded"] is not None else 0,
            "research": row["research"] if row["research"] is not None else 0}


def _repair_result_totals(connection: sqlite3.Connection) -> None:
    # Keep NULL maxima internally; the public aggregate coalesces only flags.
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
    totals = connection.execute("""SELECT COALESCE(SUM(qualified),0),
        COALESCE(SUM(qualified=0),0),MAX(pop),MAX(rr),MAX(unbounded),MAX(research)
        FROM results""").fetchone()
    counts = connection.execute("SELECT "+",".join(
        "COALESCE(SUM("+column+"=?),0)" for column, _ in _RESULT_PEAKS)+" FROM results",
        tuple(totals)[2:]).fetchone()
    connection.execute("""INSERT OR REPLACE INTO result_totals VALUES
        (1,1,?,?,?,?,?,?,?,?,?,?,0)""", (*totals, *counts))


def _drop_result_totals(connection: sqlite3.Connection) -> None:
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
    for trigger in _RESULT_TRIGGERS:
        connection.execute("DROP TRIGGER IF EXISTS "+trigger)
    connection.execute("DROP TABLE IF EXISTS result_totals")


def _ensure_result_totals(connection: sqlite3.Connection) -> None:
    """Install/repair only on active work; triggers share each result transaction."""
    existing = _read_result_totals(connection)
    if existing is not None:
        if existing["dirty"]:
            _repair_result_totals(connection)
        return
    _drop_result_totals(connection)
    connection.execute("""CREATE TABLE result_totals(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL,
        qualified INTEGER NOT NULL,near INTEGER NOT NULL,highest_pop REAL,best_rr REAL,
        unbounded INTEGER,research INTEGER,pop_n INTEGER NOT NULL,rr_n INTEGER NOT NULL,
        unbounded_n INTEGER NOT NULL,research_n INTEGER NOT NULL,dirty INTEGER NOT NULL)""")
    _repair_result_totals(connection)
    insert = ["qualified=qualified+COALESCE(NEW.qualified,0)",
              "near=near+COALESCE(NEW.qualified=0,0)"]
    delete = ["qualified=qualified-COALESCE(OLD.qualified,0)",
              "near=near-COALESCE(OLD.qualified=0,0)"]
    dirty = []
    for column, name in _RESULT_PEAKS:
        count = column+"_n"
        insert.extend((f"{count}=CASE WHEN NEW.{column} IS NULL THEN {count} "
            f"WHEN {name} IS NULL OR NEW.{column}>{name} THEN 1 "
            f"WHEN NEW.{column}={name} THEN {count}+1 ELSE {count} END",
            f"{name}=CASE WHEN NEW.{column} IS NOT NULL AND "
            f"({name} IS NULL OR NEW.{column}>{name}) THEN NEW.{column} ELSE {name} END"))
        delete.append(f"{count}={count}-CASE WHEN OLD.{column}={name} THEN 1 ELSE 0 END")
        dirty.append(f"COALESCE(OLD.{column}={name} AND {count}=1,0)")
    delete.append("dirty=dirty OR "+" OR ".join(dirty))
    for event, steps in (("insert", (insert,)), ("delete", (delete,)),
                         ("update", (delete, insert))):
        statements = ";".join("UPDATE result_totals SET "+",".join(step)+
                              " WHERE singleton=1" for step in steps)
        connection.execute("CREATE TRIGGER result_totals_"+event+" AFTER "+event.upper()+
                           " ON results BEGIN "+statements+"; END")


def _clear_results(connection: sqlite3.Connection) -> None:
    # DELETE without row triggers retains SQLite's fast whole-table reset.
    _drop_result_totals(connection)
    connection.execute("DELETE FROM results")
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='result_dictionaries'").fetchone():
        connection.execute("DELETE FROM result_dictionaries")
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='result_record_contexts'").fetchone():
        connection.execute("DELETE FROM result_record_contexts")
    connection.execute("DELETE FROM meta WHERE key IN ('result_codec_generation','result_codec_signature')")
    _ensure_result_totals(connection)


def _source_scope(symbols: list[str], settings: dict[str, Any]) -> str:
    if is_modern(settings):
        return _key((symbols, "all-nonexpired-expirations-v2", bool(settings.get("allow_closing"))))
    return _key((symbols, settings.get("min_dte"), settings.get("max_dte"),
                 bool(settings.get("allow_closing"))))


def _depth(settings: dict[str, Any]) -> str:
    return "Quick" if settings.get("scan_depth") == "Quick" else "Deep"


def _scanner_settings(settings: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in settings.items() if key != "scan_depth"}


@dataclasses.dataclass(frozen=True)
class ScanJob:
    path: str
    generation: str

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=2)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA recursive_triggers=ON")
        return connection

    def valid(self) -> bool:
        if not Path(self.path).is_file():
            return False
        with self._connect() as connection:
            row = connection.execute("SELECT value FROM meta WHERE key='generation'").fetchone()
            return bool(row and _unpack(row[0]) == self.generation)

    def _meta(self, connection: sqlite3.Connection, key: str) -> Any:
        row = connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return _unpack(row[0]) if row else None

    def _set(self, connection: sqlite3.Connection, key: str, value: Any) -> None:
        connection.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, _pack(value)))

    def settings(self) -> dict[str, Any]:
        with self._connect() as connection:
            if self._meta(connection, "generation") != self.generation:
                raise ValueError("Scan has been replaced")
            return self._meta(connection, "settings")

    def signature(self) -> str:
        with self._connect() as connection:
            if self._meta(connection, "generation") != self.generation:
                return ""
            return self._meta(connection, "signature")

    def set_paused(self, paused: bool) -> None:
        with _lock(self.path), self._connect() as connection:
            if self._meta(connection, "generation") == self.generation:
                was_paused = bool(self._meta(connection, "paused"))
                clock = time.time()
                if paused and not was_paused:
                    self._set(connection, "paused_at", clock)
                elif was_paused and not paused:
                    since = self._meta(connection, "paused_at") or clock
                    self._set(connection, "paused_seconds", float(self._meta(connection, "paused_seconds") or 0) + max(0, clock - since))
                    self._set(connection, "paused_at", None)
                self._set(connection, "paused", bool(paused))

    def summary(self) -> dict[str, Any]:
        with self._connect() as connection:
            if self._meta(connection, "generation") != self.generation:
                return {"state": "REPLACED"}
            symbols = connection.execute("SELECT status,COUNT(*) AS n FROM symbols GROUP BY status").fetchall()
            states = {row["status"]: row["n"] for row in symbols}
            units = connection.execute("""SELECT COUNT(*) AS n,
                COALESCE(SUM(status='COMPLETE'),0) AS done,COALESCE(SUM(status='FAILED'),0) AS failed,
                COALESCE(SUM(status='PENDING'),0) AS pending,COALESCE(SUM(status='LOADED'),0) AS active,
                COALESCE(SUM(status='LIMITED'),0) AS limited,COALESCE(SUM(status='DEFERRED'),0) AS deferred,
                COALESCE(SUM(attempted),0) AS attempted,COALESCE(SUM(evaluated),0) AS evaluated,
                COALESCE(SUM(prefiltered),0) AS prefiltered,COALESCE(SUM(contracts),0) AS contracts
                FROM units""").fetchone()
            result = dict(units)
            depth = self._meta(connection, "depth") or "Deep"
            ranked = (self._meta(connection, "settings") or {}).get("search_mode") == "Ranked"
            result.update(search_mode="Ranked" if ranked else "Deep",
                          combination_search_exhaustive=not ranked and depth == "Deep",
                          ranked_limit=64 if ranked else None)
            quick_checked = states.get("QUICK CHECKED", 0) + states.get("FAILED", 0)
            result.update(requested=sum(states.values()), prepared=sum(states.values())-states.get("PENDING", 0),
                          tickers_done=(quick_checked if depth == "Quick" else states.get("COMPLETE", 0)+states.get("FAILED", 0)),
                          depth=depth, quick_checked=quick_checked if depth == "Quick" else 0,
                          tickers_failed=states.get("FAILED", 0),
                          paused=bool(self._meta(connection, "paused")),
                          activity=self._meta(connection, "activity") or "Ready",
                          started=self._meta(connection, "started"),
                          last_data=self._meta(connection, "last_data"))
            pending = states.get("PENDING", 0) or result["pending"] or result["active"]
            finished = ("QUICK COMPLETE // LIMITED COVERAGE" if depth == "Quick" else "COMPLETE")
            if result["failed"] or result["tickers_failed"] or self._meta(connection, "expiration_scope_limited"):
                finished += " WITH DATA GAPS"
            result["state"] = ("PAUSED" if result["paused"] and pending else
                               "RUNNING" if pending else
                               finished)
            result.update(finished_at=self._meta(connection, "finished_at"),
                          paused_at=self._meta(connection, "paused_at"),
                          paused_seconds=float(self._meta(connection, "paused_seconds") or 0))
            counts = _result_counts(connection)
            result.update(dict(counts))
            result["source_frozen"] = bool(self._meta(connection, "source_frozen"))
            result["recorded_coverage"] = self._meta(connection, "recorded_coverage") or {}
            result["source_coverage"] = self._meta(connection, "source_coverage") or {}
            result["source_coverage_complete"] = bool(self._meta(connection, "source_coverage_complete"))
            result["expiration_scope_limited"] = bool(self._meta(connection, "expiration_scope_limited"))
            result["source_min_dte"] = self._meta(connection, "source_min_dte")
            result["source_max_dte"] = self._meta(connection, "source_max_dte")
            result["source_research"] = bool(self._meta(connection, "source_research"))
            result["research"] = bool(result["research"] or result["source_research"])
            result["rejections"] = dict(connection.execute(
                "SELECT reason,SUM(n) FROM diagnostics WHERE n>0 GROUP BY reason ORDER BY SUM(n) DESC LIMIT 8").fetchall())
            result["coverage_notes"] = [dict(row) for row in connection.execute(
                "SELECT symbol,expiry,reason FROM diagnostics WHERE n=0 ORDER BY symbol,expiry,reason LIMIT 100")]
            return result

    def query(self, *, qualified: bool = True, offset: int = 0, limit: int = 100,
              grouped: bool = False, symbol: str = "", strategy: str = "") -> list[Candidate]:
        limit = max(1, min(100, int(limit)))
        order = "score DESC,id" if qualified else "failure_count,score DESC,id"
        with self._connect() as connection:
            if self._meta(connection, "generation") != self.generation:
                return []
            where, parameters = self._result_filter(qualified, symbol, strategy)
            if grouped:
                page_order = "page.score DESC,page.id" if qualified else "page.failure_count,page.score DESC,page.id"
                sql = f"""WITH ranked AS (
                    SELECT id,symbol,strategy,expiry,score,failure_count,ROW_NUMBER() OVER (
                        PARTITION BY symbol,strategy,expiry ORDER BY {order}) AS position
                    FROM results WHERE {where}), page AS (
                    SELECT id,score,failure_count FROM ranked WHERE position=1
                    ORDER BY {order} LIMIT ? OFFSET ?)
                    SELECT results.payload,results.symbol,results.expiry FROM page JOIN results ON results.id=page.id
                    ORDER BY {page_order}"""
            else:
                sql = f"SELECT payload,symbol,expiry FROM results WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?"
            rows = connection.execute(sql, (*parameters, limit, max(0, int(offset)))).fetchall()
            codec = _ResultCodec(self, connection)
            return [codec.unpack(row[0], (row[1], row[2])) for row in rows]

    @staticmethod
    def _result_filter(qualified: bool, symbol: str, strategy: str):
        clauses, parameters = ["qualified=?"], [int(qualified)]
        for column, value in (("symbol", symbol), ("strategy", strategy)):
            if value:
                clauses.append(column + "=?")
                parameters.append(value)
        return " AND ".join(clauses), parameters

    def iter_candidate_json(self):
        """Stream stored qualifier JSON once, preserving query()'s exact order."""
        with _lock(self.path), self._connect() as connection:
            if self._meta(connection, "generation") != self.generation:
                return
            connection.execute("CREATE INDEX IF NOT EXISTS result_export_order ON results(qualified,score DESC,id)")
            cursor = connection.execute("SELECT payload,symbol,expiry FROM results WHERE qualified=1 ORDER BY score DESC,id")
            codec = _ResultCodec(self, connection)
            while rows := cursor.fetchmany(100):
                for row in rows:
                    yield codec.json(row[0], (row[1], row[2])).decode("utf-8")

    def result_count(self, *, grouped: bool = False, symbol: str = "", strategy: str = "") -> int:
        with self._connect() as connection:
            if self._meta(connection, "generation") != self.generation:
                return 0
            where, parameters = self._result_filter(True, symbol, strategy)
            sql = (f"SELECT COUNT(*) FROM (SELECT 1 FROM results WHERE {where} GROUP BY symbol,strategy,expiry)"
                   if grouped else f"SELECT COUNT(*) FROM results WHERE {where}")
            return int(connection.execute(sql, parameters).fetchone()[0])

    def result_options(self) -> dict[str, list[str]]:
        with self._connect() as connection:
            if self._meta(connection, "generation") != self.generation:
                return {"symbols": [], "strategies": []}
            return {name: [row[0] for row in connection.execute(
                f"SELECT DISTINCT {column} FROM results WHERE qualified=1 ORDER BY {column}")]
                for name, column in (("symbols", "symbol"), ("strategies", "strategy"))}

    def observations(self, symbols: list[str]) -> dict[str, LoadedSymbol]:
        if not symbols:
            return {}
        with self._connect() as connection:
            if self._meta(connection, "generation") != self.generation:
                return {}
            rows = connection.execute("SELECT symbol,header FROM symbols WHERE symbol IN ("+
                ",".join("?" for _ in symbols)+") AND header IS NOT NULL", symbols).fetchall()
            return {row["symbol"]: _unpack(row["header"]) for row in rows}

    def audit(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(500, int(limit)))
        with self._connect() as connection:
            if self._meta(connection, "generation") != self.generation:
                return []
            return [dict(row) for row in connection.execute("""SELECT * FROM (
                SELECT symbol,expiry,status,contracts,attempted,prefiltered,evaluated,reason,
                    'EXPIRATION' AS stage FROM units
                UNION ALL
                SELECT symbol,'' AS expiry,status,0 AS contracts,0 AS attempted,
                    0 AS prefiltered,0 AS evaluated,reason,'DISCOVERY' AS stage
                    FROM symbols WHERE status='FAILED')
                ORDER BY status='FAILED' DESC,symbol,expiry LIMIT ?""", (limit,))]

    def _store_candidates(self, connection: sqlite3.Connection, candidates, settings, *, source=None,
                          numeric_records=False) -> None:
        records = []
        codec = _ResultCodec(self, connection, source=source, numeric=numeric_records)
        # Share only immutable encoded leaves, and only for this work quantum.
        encode_memo = {}
        near = {row["id"]: (row["failure_count"], -row["score"], row["id"])
                for row in connection.execute("SELECT id,failure_count,score FROM results WHERE qualified=0")}
        for candidate in candidates:
            reasons = qualification(candidate, settings)
            identity = _key((candidate.symbol, candidate.strategy, str(candidate.expiry),
                [(q.root_symbol, q.kind, q.strike, leg.action, leg.quantity)
                 for q, leg in zip(candidate.quotes, candidate.legs)]))
            records.append((candidate, reasons, identity))
            if reasons:
                near.setdefault(identity, (len(reasons), -candidate.score, identity))
        retained = set(nsmallest(_NEAR_LIMIT, near, key=near.__getitem__))
        for candidate, reasons, identity in records:
            if reasons and identity not in retained:
                continue
            rr = candidate.effective_reward_risk
            connection.execute("INSERT OR IGNORE INTO results VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (identity, candidate.symbol, candidate.expiry.isoformat(), int(not reasons), candidate.score,
                 candidate.analysis.pop*100, rr if rr is not None and math.isfinite(rr) else None,
                 int(rr is not None and math.isinf(rr)), int(candidate.research_only), len(reasons),
                 codec.pack(candidate, encode_memo=encode_memo) if not reasons else _pack(candidate, encode_memo=encode_memo),
                 candidate.strategy, _pack(reasons)))
        connection.execute("""DELETE FROM results WHERE id IN
            (SELECT id FROM results WHERE qualified=0 ORDER BY failure_count,score DESC,id LIMIT -1 OFFSET ?)""",
            (_NEAR_LIMIT,))

    def _quick_spot(self, connection, client, symbol, settings, now, remaining, *, refresh_expirations=False):
        prefetched = self._meta(connection, "prefetched") or {}
        reads = 0
        if symbol not in prefetched and not self._meta(connection, "batch_disabled") and remaining:
            pending = [row[0] for row in connection.execute(
                "SELECT symbol FROM symbols WHERE status='PENDING' ORDER BY rank LIMIT 25")]
            try:
                prefetched.update(fetch_spot_batch(client, pending, now=now, force_refresh=True,
                                                   allow_closing=bool(settings.get("allow_closing"))))
            except Exception as exc:
                self._set(connection, "batch_disabled", True)
                connection.execute("INSERT OR IGNORE INTO diagnostics VALUES ('','','COVERAGE NOTE // ' || ?,0)",
                                   (f"Quote batch unavailable; using individual reads: {exc}",))
            reads += 1
        stamp = now or datetime.now(timezone.utc)
        spot = prefetched.get(symbol)
        if spot is not None and not spot.issues and not prepared_spot_is_current(
                spot, symbol, stamp, bool(settings.get("allow_closing"))):
            spot = None
        if refresh_expirations and spot is not None and spot.issues:
            # Deep coverage retries an unusable batch member through the
            # original individual quote path, under the same read quantum.
            spot = None
        needed = 1 if spot is not None else 2
        # Leave an unconsumed valid/invalid batch record for the next quantum.
        if reads + needed > remaining:
            self._set(connection, "prefetched", prefetched)
            return None, reads, False
        prefetched.pop(symbol, None)
        self._set(connection, "prefetched", prefetched)
        if spot is not None and spot.issues:
            warnings = tuple(f"underlying: {issue}" for issue in (*spot.issues, *spot.quality_notes))
            header = LoadedSymbol(symbol, spot.price, (), (), warnings, spot.quote_time, spot, (),
                                  research_only=spot.research_only)
            return header, reads, True
        header = prepare_symbol(client, symbol, *expiry_bounds(settings),
            now=now, force_refresh=True, allow_closing=bool(settings.get("allow_closing")),
            prepared_spot=spot, refresh_expirations=refresh_expirations)
        return header, reads + needed, True

    def advance(self, client: Any, *, max_reads: int = 2, max_models: int = 500,
                seconds: float = 1.5, now: datetime | None = None,
                batch_models: bool = False, source_only: bool = False) -> dict[str, Any]:
        """Advance a short quantum. Repeated calls eventually cover every unit."""
        if max_reads == 1 or max_reads < 0 or max_models < (0 if source_only else 1) or seconds <= 0:
            raise ValueError("Use zero or at least two read slots and a positive calculation quantum")
        if type(batch_models) is not bool:
            raise ValueError("batch_models must be boolean")
        if type(source_only) is not bool:
            raise ValueError("source_only must be boolean")
        if not _lock(self.path).acquire(blocking=False):
            return self.summary()
        try:
            with self._connect() as connection:
                if (self._meta(connection, "generation") != self.generation or
                        self._meta(connection, "paused")):
                    return self.summary()
                connection.execute("CREATE INDEX IF NOT EXISTS result_summary_cover ON results(qualified,pop,rr,unbounded,research)")
                _ensure_result_totals(connection)
                settings = self._meta(connection, "settings")
                if self._meta(connection, "source_frozen"):
                    max_reads = 0  # Frozen comparisons never consult a market client.
                quick = self._meta(connection, "depth") == "Quick"
                if source_only and quick:
                    raise ValueError("Source-only advancement requires a Deep scan")
                started = time.monotonic()
                reads = models = 0
                while time.monotonic()-started < seconds:
                    # Rotate loaded expirations and newly discovered tickers. A
                    # large early chain cannot monopolize the whole universe.
                    turn = int(self._meta(connection, "turn") or 0)
                    unit = connection.execute("SELECT * FROM units WHERE status='LOADED' ORDER BY turn,symbol,expiry LIMIT 1").fetchone()
                    pending_symbol = connection.execute("SELECT * FROM symbols WHERE status='PENDING' ORDER BY rank LIMIT 1").fetchone()
                    pending_unit = connection.execute("""SELECT units.* FROM units
                        JOIN symbols ON symbols.symbol=units.symbol
                        WHERE units.status='PENDING' AND symbols.header IS NOT NULL
                        ORDER BY units.turn,units.symbol,units.expiry LIMIT 1""").fetchone()
                    do_read = reads < max_reads and (source_only or (not unit if quick else not unit or turn % 2 == 0))
                    discover = (not pending_unit if quick else reads+2 <= max_reads and
                                (not pending_unit or turn % 4 == 0))
                    if do_read and pending_symbol and discover:
                        symbol = pending_symbol["symbol"]
                        self._set(connection, "activity", f"{symbol} // discovering dates")
                        try:
                            if quick or source_only:
                                header, used, ready = self._quick_spot(connection, client, symbol, settings,
                                    now, max_reads-reads, refresh_expirations=source_only)
                                reads += used
                                if not ready:
                                    connection.commit()
                                    break
                            else:
                                header = prepare_symbol(client, symbol, *expiry_bounds(settings),
                                    now=now, force_refresh=True, allow_closing=bool(settings.get("allow_closing")))
                            status = "READY" if header.spot is not None and header.expiries else "FAILED"
                            reason = "; ".join(header.warnings)
                            connection.execute("UPDATE symbols SET header=?,status=?,reason=? WHERE symbol=?",
                                               (_pack(header), status, reason, symbol))
                            if header.research_only:
                                self._set(connection, "source_research", True)
                            if quick:
                                connection.execute("UPDATE units SET status='DEFERRED' WHERE symbol=? AND status='PENDING'", (symbol,))
                            for index, expiry in enumerate(header.expiries):
                                unit_status = "DEFERRED" if quick and index else "PENDING"
                                connection.execute("INSERT OR IGNORE INTO units(symbol,expiry,status,turn) VALUES (?,?,?,?)",
                                                   (symbol, expiry.isoformat(), unit_status, turn))
                                if unit_status == "PENDING":
                                    connection.execute("UPDATE units SET status='PENDING' WHERE symbol=? AND expiry=? AND status='DEFERRED'",
                                                       (symbol, expiry.isoformat()))
                        except Exception as exc:
                            connection.execute("UPDATE symbols SET status='FAILED',reason=? WHERE symbol=?", (str(exc), symbol))
                            connection.execute("UPDATE units SET status='FAILED',reason=? WHERE symbol=? AND status='PENDING'",
                                               (str(exc), symbol))
                        if not quick and not source_only:
                            reads += 2
                    elif do_read and pending_unit:
                        symbol, expiry = pending_unit["symbol"], pending_unit["expiry"]
                        header_row = connection.execute("SELECT header FROM symbols WHERE symbol=?", (symbol,)).fetchone()
                        header = _unpack(header_row[0])
                        self._set(connection, "activity", f"{symbol} // loading {expiry}")
                        try:
                            loaded = load_expiration(client, header, date.fromisoformat(expiry), now=now, force_refresh=True,
                                                     require_liquidity=not is_modern(settings))
                            stamp = now or datetime.now(timezone.utc)
                            if loaded.data_updated:
                                prior = self._meta(connection, "last_data")
                                if prior is None or loaded.data_updated < prior:
                                    self._set(connection, "last_data", loaded.data_updated)
                            valid = sum(not q.issues for q in loaded.quote_rows)
                            status = "LOADED" if valid else "FAILED"
                            reason = "; ".join(loaded.warnings)
                            if not valid and any("prepare the symbol again" in warning for warning in loaded.warnings):
                                connection.execute("UPDATE symbols SET status='PENDING',header=NULL WHERE symbol=?", (symbol,))
                                status = "PENDING"
                            connection.execute("""UPDATE units SET source=?,valuation=?,status=?,contracts=?,reason=?,turn=?
                                WHERE symbol=? AND expiry=?""",
                                (_pack(loaded) if valid else None, stamp.isoformat(), status, valid, reason, turn, symbol, expiry))
                        except Exception as exc:
                            connection.execute("UPDATE units SET status='FAILED',reason=? WHERE symbol=? AND expiry=?", (str(exc), symbol, expiry))
                        reads += 1
                    elif unit and not source_only and models < max_models:
                        symbol, expiry = unit["symbol"], unit["expiry"]
                        loaded = _unpack(unit["source"])
                        symbol_settings = {**settings,
                            "earnings_date": loaded.spot_quote.earnings_date if loaded.spot_quote else None,
                            "is_index": symbol in {"XSP", "SPX", "RUT", "NDX", "XND", "MRUT"}}
                        self._set(connection, "activity", f"{symbol} // testing {expiry}")
                        if batch_models and not quick and symbol_settings.get("search_mode", "Deep") == "Deep":
                            from src.pop_lab_scan_batch import scan_page_batch
                            page = scan_page_batch(symbol, loaded.spot, loaded.quote_rows,
                                datetime.fromisoformat(unit["valuation"]), symbol_settings,
                                cursor=_unpack(unit["cursor"]) if unit["cursor"] else None,
                                max_attempts=(1 << 63)-1, max_evaluated=max(1, max_models-models),
                                seconds=max(.001, seconds-(time.monotonic()-started)))
                            self._store_candidates(connection, page.candidates, settings,
                                source=loaded, numeric_records=True)
                        else:
                            page = scan_page(symbol, loaded.spot, loaded.quote_rows,
                                datetime.fromisoformat(unit["valuation"]), symbol_settings,
                                cursor=_unpack(unit["cursor"]) if unit["cursor"] else None,
                                max_attempts=max(1, min(max_models-models,
                                    _QUICK_ATTEMPTS-int(unit["attempted"]) if quick else max_models-models)))
                            self._store_candidates(connection, page.candidates, settings)
                        for reason, count in page.rejection_counts:
                            connection.execute("""INSERT INTO diagnostics VALUES (?,?,?,?)
                                ON CONFLICT(symbol,expiry,reason) DO UPDATE SET n=n+excluded.n""", (symbol, expiry, reason, count))
                        for reason, count in page.contract_rejection_counts:
                            connection.execute("""INSERT INTO diagnostics VALUES (?,?,?,?)
                                ON CONFLICT(symbol,expiry,reason) DO UPDATE SET n=n+excluded.n""",
                                (symbol, expiry, "CONTRACT FILTER // " + reason, count))
                        for diagnostic in dict.fromkeys(page.diagnostics):
                            connection.execute("INSERT OR IGNORE INTO diagnostics VALUES (?,?,?,0)",
                                (symbol, expiry, "COVERAGE NOTE // " + diagnostic))
                        if page.complete:
                            connection.execute("DELETE FROM diagnostics WHERE symbol=? AND expiry=? AND reason=?",
                                (symbol, expiry, "COVERAGE NOTE // Full-strike work in progress; resume the returned cursor"))
                        connection.execute("""UPDATE units SET cursor=?,status=?,turn=?,attempted=attempted+?,
                            prefiltered=prefiltered+?,evaluated=evaluated+? WHERE symbol=? AND expiry=?""",
                            (_pack(page.next_cursor) if page.next_cursor is not None else None,
                             "COMPLETE" if page.complete else "LIMITED" if quick and
                             int(unit["attempted"])+page.attempted >= _QUICK_ATTEMPTS else "LOADED", turn, page.attempted,
                             page.prefiltered, page.evaluated, symbol, expiry))
                        # Qualifiers are all retained on disk; only the clearly
                        # labeled near-match sample has a retention bound.
                        models += page.attempted
                    else:
                        break
                    self._set(connection, "turn", turn+1)
                    connection.execute("""UPDATE symbols SET status=? WHERE status='READY' AND
                        NOT EXISTS(SELECT 1 FROM units WHERE units.symbol=symbols.symbol AND status IN ('PENDING','LOADED'))""",
                        ("QUICK CHECKED" if quick else "COMPLETE",))
                    connection.commit()
                pending = connection.execute("SELECT 1 FROM symbols WHERE status='PENDING' UNION ALL SELECT 1 FROM units WHERE status IN ('PENDING','LOADED') LIMIT 1").fetchone()
                if pending is None and self._meta(connection, "finished_at") is None:
                    self._set(connection, "finished_at", time.time())
            return self.summary()
        finally:
            _lock(self.path).release()


def start_job(symbols: list[str], settings: dict[str, Any], *, vault_key: str = "",
              previous: ScanJob | None = None, refresh: bool = False) -> ScanJob:
    """Restart in the same private database; reuse matching sources unless refreshed."""
    symbols = list(dict.fromkeys(str(s).upper().strip() for s in symbols if str(s).strip()))
    depth = _depth(settings)
    model_settings = _scanner_settings(settings)
    scope = _source_scope(symbols, settings)
    existing = bool(previous and previous.valid())
    if existing:
        path = previous.path
    else:
        owner = hashlib.sha256(str(vault_key or uuid.uuid4()).encode()).hexdigest()[:20]
        directory = Path(tempfile.mkdtemp(prefix=f"raj-pop-{owner}-"))
        directory.chmod(0o700)
        path = str(directory / "scan.sqlite")
    job = ScanJob(path, uuid.uuid4().hex)
    with _lock(path), job._connect() as connection:
        if existing and job._meta(connection, "generation") != previous.generation:
            raise ValueError("Scan has been replaced")
        reuse = existing and not refresh and job._meta(connection, "source_scope") == scope
        old_settings = job._meta(connection, "settings") if existing else None
        resume_deep = (reuse and depth == "Deep" and job._meta(connection, "depth") == "Quick"
                       and job_signature(symbols, {**old_settings, "scan_depth": "Deep"}) ==
                       job_signature(symbols, {**model_settings, "scan_depth": "Deep"}))
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS symbols(symbol TEXT PRIMARY KEY,rank INTEGER,status TEXT,header BLOB,reason TEXT);
            CREATE TABLE IF NOT EXISTS units(symbol TEXT,expiry TEXT,status TEXT,turn INTEGER,
                source BLOB,valuation TEXT,cursor BLOB,contracts INTEGER DEFAULT 0,
                attempted INTEGER DEFAULT 0,prefiltered INTEGER DEFAULT 0,evaluated INTEGER DEFAULT 0,
                reason TEXT DEFAULT '',PRIMARY KEY(symbol,expiry));
            CREATE TABLE IF NOT EXISTS results(id TEXT PRIMARY KEY,symbol TEXT,expiry TEXT,
                qualified INTEGER,score REAL,pop REAL,rr REAL,unbounded INTEGER,research INTEGER,
                failure_count INTEGER,payload BLOB,strategy TEXT,reasons BLOB);
            CREATE INDEX IF NOT EXISTS result_rank ON results(qualified,score DESC);
            CREATE INDEX IF NOT EXISTS result_summary_cover ON results(qualified,pop,rr,unbounded,research);
            CREATE INDEX IF NOT EXISTS unit_work ON units(status,turn,symbol,expiry);
            CREATE INDEX IF NOT EXISTS symbol_work ON symbols(status,rank);
            CREATE TABLE IF NOT EXISTS diagnostics(symbol TEXT,expiry TEXT,reason TEXT,n INTEGER,
                PRIMARY KEY(symbol,expiry,reason));
        """)
        if resume_deep:
            # Preserve the exact scanner settings and valuation fingerprint of
            # every saved cursor, including irrelevant presentation values.
            model_settings = old_settings
            connection.execute("UPDATE units SET status=CASE WHEN status='LIMITED' THEN 'LOADED' WHEN status='DEFERRED' THEN 'PENDING' ELSE status END")
            connection.execute("UPDATE symbols SET status='READY' WHERE status='QUICK CHECKED'")
        elif reuse:
            _clear_results(connection)
            connection.execute("DELETE FROM diagnostics")
            connection.execute("UPDATE units SET status=CASE WHEN source IS NULL THEN 'PENDING' ELSE 'LOADED' END,cursor=NULL,attempted=0,evaluated=0,prefiltered=0,turn=0")
            connection.execute("UPDATE symbols SET status=CASE WHEN status='FAILED' THEN 'FAILED' WHEN header IS NULL THEN 'PENDING' ELSE 'READY' END")
        else:
            _drop_result_totals(connection)
            for table in ("symbols", "units", "results", "diagnostics", "meta"):
                connection.execute(f"DELETE FROM {table}")
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='result_dictionaries'").fetchone():
                connection.execute("DELETE FROM result_dictionaries")
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='result_record_contexts'").fetchone():
                connection.execute("DELETE FROM result_record_contexts")
            _ensure_result_totals(connection)
            connection.executemany("INSERT INTO symbols(symbol,rank,status) VALUES (?,?,'PENDING')", enumerate_symbols(symbols))
        if depth == "Quick":
            connection.execute("""UPDATE units SET status='DEFERRED' WHERE expiry !=
                (SELECT MIN(other.expiry) FROM units AS other WHERE other.symbol=units.symbol)""")
        source_research = bool(job._meta(connection, "source_research")) if reuse else False
        for key, value in {"generation": job.generation, "settings": model_settings, "depth": depth,
                           "signature": job_signature(symbols, settings), "source_scope": scope,
                           "source_research": source_research,
                           "paused": False, "paused_at": None, "paused_seconds": 0,
                           "finished_at": None, "turn": 0, "started": datetime.now(timezone.utc).isoformat()}.items():
            job._set(connection, key, value)
    Path(path).chmod(0o600)
    return job



def replay_recorded_job(previous: ScanJob, symbols: list[str], settings: dict[str, Any]) -> ScanJob:
    """Fork verified closing inputs; fully recalculate without market reads.

    Durable callers authenticate the pinned checkpoint's owner/engine/model
    envelope before calling. Legacy SQLite files have no version fields; any
    explicitly supplied version fields must match the current durable engine.
    Missing sources are terminal gaps, never an instruction to fetch data.
    """
    if (not isinstance(previous, ScanJob) or not Path(previous.path).is_file()
            or not isinstance(symbols, (list, tuple)) or not isinstance(settings, dict)):
        raise ValueError("A valid recorded source checkpoint and exact symbols/settings are required")
    symbols = list(dict.fromkeys(str(symbol).strip().upper() for symbol in symbols))
    if not symbols or _depth(settings) != "Deep" or not settings.get("allow_closing"):
        raise ValueError("Recorded comparisons require Deep coverage and the original closing source mode")
    directory = Path(tempfile.mkdtemp(prefix="raj-pop-recorded-"))
    directory.chmod(0o700)
    path = directory / "scan.sqlite"
    path.touch(mode=0o600)
    clock = datetime.now(timezone.utc)

    def timestamp(value, cutoff, label, *, required=False):
        if value is None and not required:
            return
        if (not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None
                or value > cutoff):
            raise ValueError(f"Recorded {label} timestamp is missing, naive or future")

    def validate_loaded(loaded, symbol, cutoff, expiry=None):
        if not isinstance(loaded, LoadedSymbol) or loaded.symbol != symbol or not isinstance(loaded.spot_quote, SpotQuote):
            raise ValueError("Recorded source symbol or typed underlying is invalid")
        spot = loaded.spot_quote
        if (spot.symbol != symbol or spot.issues or loaded.research_only is not True or spot.research_only is not True
                or spot.quote_status not in CLOSING_STATUSES
                or not isinstance(spot.price, (int, float)) or isinstance(spot.price, bool)
                or not math.isfinite(spot.price) or spot.price <= 0 or spot.price != loaded.spot
                or spot.price_basis not in {"LAST", "BID/ASK MIDPOINT"}):
            raise ValueError("Recorded comparison requires valid closing research inputs; live data cannot be relabeled")
        timestamp(spot.quote_time, cutoff, "underlying", required=True)
        timestamp(loaded.data_updated, cutoff, "oldest source", required=True)
        if not isinstance(loaded.expiries, tuple) or any(not isinstance(day, date) or isinstance(day, datetime) for day in loaded.expiries):
            raise ValueError("Recorded expiration inventory is malformed")
        if expiry is None:
            return
        if loaded.complete is not True or expiry not in loaded.expiries or not isinstance(loaded.quote_rows, tuple):
            raise ValueError("Recorded chain source is incomplete or has a different expiration")
        if not isinstance(loaded.snapshots, tuple) or not loaded.snapshots:
            raise ValueError("Recorded chain provenance is missing")
        for snapshot in loaded.snapshots:
            if not isinstance(snapshot, ChainSnapshot) or snapshot.symbol != symbol or snapshot.expiration != expiry:
                raise ValueError("Recorded chain identity is malformed")
            timestamp(snapshot.chain_time, cutoff, "chain")
        for row in loaded.quote_rows:
            if (not isinstance(row, OptionQuote) or row.symbol != symbol or row.expiration != expiry
                    or not isinstance(row.issues, tuple)):
                raise ValueError("Recorded contract identity is invalid")
            if row.issues:
                continue  # Preserve rejected evidence; the scanner never models it.
            if row.research_only is not True or row.quote_type not in {None, "REALTIME", "DELAYED", *CLOSING_STATUSES}:
                raise ValueError("Recorded usable contract closing marker or status is invalid")
            if not _quote_is_modelable(row):
                raise ValueError("Recorded usable contract inputs are malformed")
            timestamp(row.quote_time, cutoff, "contract")
            timestamp(row.chain_time, cutoff, "contract chain")

    try:
        with _lock(previous.path):
            with sqlite3.connect(Path(previous.path).resolve().as_uri()+"?mode=ro", uri=True, timeout=2) as source, sqlite3.connect(path) as target:
                source.execute("BEGIN")
                if previous._meta(source, "generation") != previous.generation:
                    raise ValueError("Recorded source has been replaced")
                source.backup(target)
        copied = ScanJob(str(path), previous.generation)
        captured, known, headers = set(), set(), set()
        reasons, rejected_sources = {}, {}
        with copied._connect() as connection:
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Recorded source database failed integrity validation")
            old_settings = copied._meta(connection, "settings")
            origin_signature = copied._meta(connection, "signature")
            frozen_schema = copied._meta(connection, "source_frozen_schema")
            if frozen_schema is not None and frozen_schema != 1:
                raise ValueError("Recorded comparison source schema differs")
            ordered = [row[0] for row in connection.execute("SELECT symbol FROM symbols ORDER BY rank")]
            if (ordered != symbols or not isinstance(old_settings, dict)
                    or copied._meta(connection, "signature") != job_signature(symbols, old_settings)
                    or copied._meta(connection, "source_scope") != _source_scope(symbols, old_settings)):
                raise ValueError("Recorded symbols, DTE range or closing source scope do not match")
            same_scope = _source_scope(symbols, old_settings) == _source_scope(symbols, settings)
            if not same_scope and (not is_modern(settings)
                    or bool(old_settings.get("allow_closing")) != bool(settings.get("allow_closing"))):
                raise ValueError("Recorded symbols, DTE range or closing source scope do not match")
            inherited_scope_limit = bool(copied._meta(connection, "expiration_scope_limited"))
            if inherited_scope_limit:
                source_bounds = (copied._meta(connection, "source_min_dte"),
                                 copied._meta(connection, "source_max_dte"))
                if (not any(value is not None for value in source_bounds)
                        or any(value is not None and (type(value) is not int or value < 0) for value in source_bounds)):
                    raise ValueError("Recorded original expiration scope is malformed")
            else:
                source_bounds = expiry_bounds(old_settings)
            scope_limited = inherited_scope_limit or is_modern(settings) and source_bounds != (None, None)
            versions = {key: copied._meta(connection, key) for key in ("engine_schema", "model_version")}
            if any(value is not None for value in versions.values()):
                from src.pop_lab_background import _check_version
                _check_version(versions)
            for record in connection.execute("SELECT * FROM symbols"):
                symbol = record["symbol"]
                reasons[symbol] = str(record["reason"] or "")
                if record["header"] is None:
                    continue
                header = _unpack(record["header"])
                if not isinstance(header, LoadedSymbol) or header.symbol != symbol:
                    raise ValueError("Recorded underlying header is malformed")
                # Failed discovery records remain original evidence, not usable sources.
                if header.spot_quote is not None and (not isinstance(header.spot_quote, SpotQuote)
                        or header.spot_quote.symbol != symbol):
                    raise ValueError("Recorded underlying quote is malformed")
                if record["status"] == "FAILED":
                    continue
                if header.spot_quote is None or header.spot is None or header.spot_quote.issues:
                    raise ValueError("Recorded underlying header is invalid")
                validate_loaded(header, symbol, clock)
                headers.add(symbol)
                known.update((symbol, day.isoformat()) for day in header.expiries)
            for record in connection.execute("SELECT * FROM units"):
                symbol, day = record["symbol"], record["expiry"]
                if symbol not in symbols:
                    raise ValueError("Recorded chain has an unexpected underlying")
                expiry = date.fromisoformat(day)
                if expiry.isoformat() != day:
                    raise ValueError("Recorded expiration date is malformed")
                known.add((symbol, day))
                if record["source"] is None:
                    continue
                valuation = datetime.fromisoformat(record["valuation"])
                timestamp(valuation, clock, "model valuation", required=True)
                loaded = _unpack(record["source"])
                validate_loaded(loaded, symbol, valuation, expiry)
                excluded = [row for row in loaded.quote_rows if row.issues]
                if excluded:
                    rejected_sources[(symbol, day)] = excluded
                if symbol in headers and any(not row.issues for row in loaded.quote_rows):
                    captured.add((symbol, day))
            if not captured:
                raise ValueError("No validated recorded closing option source is available to compare")
            if not same_scope:
                # Broaden only the private copy's requested policy. Its actual
                # captured inventory stays fixed and its original DTE window
                # remains an explicit unknown-coverage boundary.
                copied._set(connection, "source_scope", _source_scope(symbols, settings))
        job = start_job(symbols, settings, previous=copied, refresh=False)
        captured_symbols = {symbol for symbol, _ in captured}
        complete_symbols = {symbol for symbol in headers if any(key[0] == symbol for key in known)
                            and all(key in captured for key in known if key[0] == symbol)}
        missing = known-captured
        partial = len(complete_symbols) != len(symbols) or bool(missing) or scope_limited
        coverage = dict(requested_tickers=len(symbols), captured_tickers=len(headers),
            complete_tickers=len(complete_symbols), missing_tickers=len(symbols)-len(complete_symbols),
            known_dates=len(known), captured_dates=len(captured), missing_dates=len(missing), complete=not partial,
            rejected_contracts=sum(map(len,rejected_sources.values())))
        recorded = dict(requested_symbols=len(symbols), captured_symbols=len(captured_symbols),
            captured_dates=len(captured), missing_symbols=len(symbols)-len(captured_symbols),
            missing_dates=len(missing), partial=partial)
        scope_metadata = dict(expiration_scope_limited=scope_limited,
                              source_min_dte=source_bounds[0] if scope_limited else None,
                              source_max_dte=source_bounds[1] if scope_limited else None)
        if is_modern(settings) or scope_limited:
            coverage.update(scope_metadata)
            recorded.update(scope_metadata)
        with job._connect() as connection:
            _clear_results(connection)
            connection.execute("DELETE FROM diagnostics")
            for symbol, day in known:
                connection.execute("INSERT OR IGNORE INTO units(symbol,expiry,status) VALUES (?,?,'FAILED')", (symbol, day))
            for record in connection.execute("SELECT symbol,expiry,reason FROM units").fetchall():
                key = (record["symbol"], record["expiry"])
                reason = str(record["reason"] or "")
                if key not in captured:
                    reason = (reason+"; " if reason else "")+"FROZEN SOURCE GAP: this expiration was not captured; no market read will be made"
                if key in rejected_sources:
                    excluded = rejected_sources[key]
                    reason += f"; FROZEN SOURCE EXCLUSIONS: {len(excluded)} previously rejected contracts retained"
                    for issue in {issue for row in excluded for issue in row.issues}:
                        count = sum(issue in row.issues for row in excluded)
                        connection.execute("INSERT INTO diagnostics VALUES (?,?,?,?)",
                            (*key, "RECORDED SOURCE EXCLUSION // "+issue, count))
                connection.execute("UPDATE units SET status=?,cursor=NULL,attempted=0,prefiltered=0,evaluated=0,turn=0,reason=? WHERE symbol=? AND expiry=?",
                    ("LOADED" if key in captured else "FAILED", reason, *key))
            for symbol in symbols:
                reason = reasons[symbol]
                if symbol not in complete_symbols:
                    reason = (reason+"; " if reason else "")+"FROZEN SOURCE GAP: incomplete recorded ticker coverage"
                connection.execute("UPDATE symbols SET status=?,reason=? WHERE symbol=?",
                    ("READY" if symbol in captured_symbols else "FAILED", reason, symbol))
            for key, value in dict(source_frozen=True, source_frozen_schema=1, source_coverage=coverage,
                    recorded_coverage=recorded, source_coverage_complete=not partial, source_research=True,
                    settings=_scanner_settings(settings), depth="Deep", signature=job_signature(symbols, settings),
                    source_origin_signature=origin_signature,
                    source_origin_generation=previous.generation, activity="Recorded comparison // ready",
                    **scope_metadata).items():
                job._set(connection, key, value)
        return job
    except (sqlite3.Error, KeyError, TypeError, ValueError, RuntimeError, zlib.error) as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise ValueError("Recorded comparison could not validate its frozen source: "+str(exc)) from None
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def enumerate_symbols(symbols: list[str]):
    return ((symbol, index) for index, symbol in enumerate(symbols))


def job_signature(symbols: list[str], settings: dict[str, Any]) -> str:
    return _key((symbols, {**{key: value for key, value in settings.items()
                          if key not in _PRESENTATION_SETTINGS and key != "scan_depth"},
                          "scan_depth": _depth(settings)}))
