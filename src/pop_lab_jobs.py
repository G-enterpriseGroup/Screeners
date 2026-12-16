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
import tempfile
import threading
import time
from typing import Any
import uuid
import zlib

from src.pop_lab_data import (ChainSnapshot, LoadedSymbol, OptionQuote, SpotQuote,
                              fetch_spot_batch, load_expiration, prepare_symbol,
                              prepared_spot_is_current)
from src.pop_lab_math import Analysis, Leg
from src.pop_lab_scan import Candidate, qualification, scan_page

_TYPES = {cls.__name__: cls for cls in
          (ChainSnapshot, LoadedSymbol, OptionQuote, SpotQuote, Analysis, Leg, Candidate)}
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_NEAR_LIMIT = 100
_QUICK_ATTEMPTS = 128
_PRESENTATION_SETTINGS = frozenset({"auto_refresh", "refresh_seconds", "credit_target",
                                    "debit_target", "max_contracts"})


def _encode(value: Any) -> Any:
    if dataclasses.is_dataclass(value):
        return {"type": type(value).__name__, "fields": {
            field.name: _encode(getattr(value, field.name)) for field in dataclasses.fields(value)}}
    if isinstance(value, datetime):
        return {"datetime": value.isoformat()}
    if isinstance(value, date):
        return {"date": value.isoformat()}
    if isinstance(value, tuple):
        return {"tuple": [_encode(item) for item in value]}
    if isinstance(value, list):
        return [_encode(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _encode(item) for key, item in value.items()}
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


def _pack(value: Any) -> bytes:
    return zlib.compress(json.dumps(_encode(value), separators=(",", ":"),
                                    allow_nan=False).encode(), level=3)


def _unpack(value: bytes) -> Any:
    return _decode(json.loads(zlib.decompress(value)))


def _key(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     default=str).encode()).hexdigest()


def _lock(path: str) -> threading.RLock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(path, threading.RLock())


def _source_scope(symbols: list[str], settings: dict[str, Any]) -> str:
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
            if result["failed"] or result["tickers_failed"]:
                finished += " WITH DATA GAPS"
            result["state"] = ("PAUSED" if result["paused"] and pending else
                               "RUNNING" if pending else
                               finished)
            counts = connection.execute("""SELECT COALESCE(SUM(qualified),0) AS qualified,
                COALESCE(SUM(qualified=0),0) AS near,MAX(pop) AS highest_pop,MAX(rr) AS best_rr,
                COALESCE(MAX(unbounded),0) AS unbounded,COALESCE(MAX(research),0) AS research FROM results""").fetchone()
            result.update(dict(counts))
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
                sql = f"""SELECT payload FROM (SELECT *,ROW_NUMBER() OVER (
                    PARTITION BY symbol,strategy,expiry ORDER BY {order}) AS position
                    FROM results WHERE {where}) WHERE position=1 ORDER BY {order} LIMIT ? OFFSET ?"""
            else:
                sql = f"SELECT payload FROM results WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?"
            rows = connection.execute(sql, (*parameters, limit, max(0, int(offset)))).fetchall()
            return [_unpack(row[0]) for row in rows]

    @staticmethod
    def _result_filter(qualified: bool, symbol: str, strategy: str):
        clauses, parameters = ["qualified=?"], [int(qualified)]
        for column, value in (("symbol", symbol), ("strategy", strategy)):
            if value:
                clauses.append(column + "=?")
                parameters.append(value)
        return " AND ".join(clauses), parameters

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

    def _store_candidates(self, connection: sqlite3.Connection, candidates, settings) -> None:
        records = []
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
                 _pack(candidate), candidate.strategy, _pack(reasons)))
        connection.execute("""DELETE FROM results WHERE id IN
            (SELECT id FROM results WHERE qualified=0 ORDER BY failure_count,score DESC,id LIMIT -1 OFFSET ?)""",
            (_NEAR_LIMIT,))

    def _quick_spot(self, connection, client, symbol, settings, now, remaining):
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
        header = prepare_symbol(client, symbol, int(settings["min_dte"]), int(settings["max_dte"]),
            now=now, force_refresh=True, allow_closing=bool(settings.get("allow_closing")),
            prepared_spot=spot, refresh_expirations=False)
        return header, reads + needed, True

    def advance(self, client: Any, *, max_reads: int = 2, max_models: int = 500,
                seconds: float = 1.5, now: datetime | None = None) -> dict[str, Any]:
        """Advance a short quantum. Repeated calls eventually cover every unit."""
        if max_reads == 1 or max_reads < 0 or max_models < 1 or seconds <= 0:
            raise ValueError("Use zero or at least two read slots and a positive calculation quantum")
        if not _lock(self.path).acquire(blocking=False):
            return self.summary()
        try:
            with self._connect() as connection:
                if (self._meta(connection, "generation") != self.generation or
                        self._meta(connection, "paused")):
                    return self.summary()
                settings = self._meta(connection, "settings")
                quick = self._meta(connection, "depth") == "Quick"
                started = time.monotonic()
                reads = models = 0
                while time.monotonic()-started < seconds:
                    # Rotate loaded expirations and newly discovered tickers. A
                    # large early chain cannot monopolize the whole universe.
                    turn = int(self._meta(connection, "turn") or 0)
                    unit = connection.execute("SELECT * FROM units WHERE status='LOADED' ORDER BY turn,symbol,expiry LIMIT 1").fetchone()
                    pending_symbol = connection.execute("SELECT * FROM symbols WHERE status='PENDING' ORDER BY rank LIMIT 1").fetchone()
                    pending_unit = connection.execute("SELECT * FROM units WHERE status='PENDING' ORDER BY turn,symbol,expiry LIMIT 1").fetchone()
                    do_read = reads < max_reads and (not unit if quick else not unit or turn % 2 == 0)
                    discover = (not pending_unit if quick else reads+2 <= max_reads and
                                (not pending_unit or turn % 4 == 0))
                    if do_read and pending_symbol and discover:
                        symbol = pending_symbol["symbol"]
                        self._set(connection, "activity", f"{symbol} // discovering dates")
                        try:
                            if quick:
                                header, used, ready = self._quick_spot(connection, client, symbol, settings,
                                                                       now, max_reads-reads)
                                reads += used
                                if not ready:
                                    connection.commit()
                                    break
                            else:
                                header = prepare_symbol(client, symbol, int(settings["min_dte"]), int(settings["max_dte"]),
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
                        if not quick:
                            reads += 2
                    elif do_read and pending_unit:
                        symbol, expiry = pending_unit["symbol"], pending_unit["expiry"]
                        header_row = connection.execute("SELECT header FROM symbols WHERE symbol=?", (symbol,)).fetchone()
                        header = _unpack(header_row[0])
                        self._set(connection, "activity", f"{symbol} // loading {expiry}")
                        try:
                            loaded = load_expiration(client, header, date.fromisoformat(expiry), now=now, force_refresh=True)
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
                    elif unit and models < max_models:
                        symbol, expiry = unit["symbol"], unit["expiry"]
                        loaded = _unpack(unit["source"])
                        symbol_settings = {**settings,
                            "earnings_date": loaded.spot_quote.earnings_date if loaded.spot_quote else None,
                            "is_index": symbol in {"XSP", "SPX", "RUT", "NDX", "XND", "MRUT"}}
                        self._set(connection, "activity", f"{symbol} // testing {expiry}")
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
            connection.execute("DELETE FROM results")
            connection.execute("DELETE FROM diagnostics")
            connection.execute("UPDATE units SET status=CASE WHEN source IS NULL THEN 'PENDING' ELSE 'LOADED' END,cursor=NULL,attempted=0,evaluated=0,prefiltered=0,turn=0")
            connection.execute("UPDATE symbols SET status=CASE WHEN status='FAILED' THEN 'FAILED' WHEN header IS NULL THEN 'PENDING' ELSE 'READY' END")
        else:
            for table in ("symbols", "units", "results", "diagnostics", "meta"):
                connection.execute(f"DELETE FROM {table}")
            connection.executemany("INSERT INTO symbols(symbol,rank,status) VALUES (?,?,'PENDING')", enumerate_symbols(symbols))
        if depth == "Quick":
            connection.execute("""UPDATE units SET status='DEFERRED' WHERE expiry !=
                (SELECT MIN(other.expiry) FROM units AS other WHERE other.symbol=units.symbol)""")
        source_research = bool(job._meta(connection, "source_research")) if reuse else False
        for key, value in {"generation": job.generation, "settings": model_settings, "depth": depth,
                           "signature": job_signature(symbols, settings), "source_scope": scope,
                           "source_research": source_research,
                           "paused": False, "turn": 0, "started": datetime.now(timezone.utc).isoformat()}.items():
            job._set(connection, key, value)
    Path(path).chmod(0o600)
    return job


def enumerate_symbols(symbols: list[str]):
    return ((symbol, index) for index, symbol in enumerate(symbols))


def job_signature(symbols: list[str], settings: dict[str, Any]) -> str:
    return _key((symbols, {**{key: value for key, value in settings.items()
                          if key not in _PRESENTATION_SETTINGS and key != "scan_depth"},
                          "scan_depth": _depth(settings)}))
