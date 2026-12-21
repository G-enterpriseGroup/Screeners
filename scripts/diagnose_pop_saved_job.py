"""Read-only, broker-free replay of one authenticated saved scanner checkpoint."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import time
from unittest.mock import patch


class DiagnosticGuard(BaseException):
    """Stop prohibited I/O without being converted into a provider data gap."""


class ReadOnlyGuard:
    github_gets = 0
    denied_writes = 0

    def _api(self, method, suffix, **kwargs):
        if method != "GET":
            self.denied_writes += 1
            raise DiagnosticGuard("Remote writes are prohibited")
        if suffix.startswith("/contents/") and re.search(r"/request(?:-[a-f0-9]+)?\.enc$", suffix):
            raise DiagnosticGuard("Credential request documents are not needed")
        self.github_gets += 1
        return super()._api(method, suffix, **kwargs)

    def _deny_write(self, *args, **kwargs):
        self.denied_writes += 1
        raise DiagnosticGuard("Remote writes are prohibited")

    _write = save_document = ensure_document = _update_document = _mutate_manifest = _deny_write
    append_raw_cache = submit = submit_recorded = resume = cancel = checkpoint = _deny_write


class SourceProbeStop(BaseException):
    """Stop before the first requested market operation."""


class SourceProbeClient:
    is_offline = False

    def __init__(self):
        self.request = None

    def _stop(self, operation, args, kwargs):
        self.request = {"operation": operation, "arguments": {"args": list(args), "kwargs": kwargs}}
        raise SourceProbeStop()

    def get_quote(self, *args, **kwargs):
        return self._stop("quote", args, kwargs)

    def get_option_expirations(self, *args, **kwargs):
        return self._stop("expirations", args, kwargs)

    def get_option_chain(self, *args, **kwargs):
        return self._stop("chain", args, kwargs)

    def _get(self, *args, **kwargs):
        return self._stop("quote", args, kwargs)


class FrozenClient:
    is_offline = True

    def __getattr__(self, name):
        raise DiagnosticGuard("Broker operations are prohibited")


_SETTINGS = frozenset({"min_pop", "min_rr", "max_risk", "max_contracts", "min_dte", "max_dte",
    "min_oi", "min_volume", "max_spread", "max_abs_delta", "min_em_protection", "credit_target",
    "debit_target", "assignment_free", "cash_only", "earnings_avoid_days", "mode", "relax_rr",
    "strategy", "strategies", "pricing", "refresh_seconds", "auto_refresh", "fee_per_contract",
    "slippage_per_contract", "allow_closing", "scan_depth", "universe_mode", "require_positive_ev",
    "filter_policy_version", "min_pop_enabled", "min_rr_enabled", "max_risk_enabled", "min_volume_enabled",
    "earnings_avoid_days_enabled", "strategy_enabled", "earnings_date", "is_index"})
_ENUMS = {"mode": {"Strict Mode", "High Probability Mode", "Custom Mode"},
    "pricing": {"Natural", "Midpoint"}, "scan_depth": {"Quick", "Deep"},
    "strategy": {"Automatic", "Iron condor", "Iron butterfly", "Long straddle", "Long strangle",
        "Bull call debit spread", "Bear put debit spread", "Bull put credit spread", "Bear call credit spread",
        "Defined-risk butterfly", "Hedged straddle", "Hedged strangle", "Defined-risk calendar", "Defined-risk diagonal"},
    "universe_mode": {"Selected watchlist", "Upcoming earnings within 30 days", "Top 15 S&P 500", "Top 15 S&P 500 companies"}}
_SENSITIVE = frozenset({"credentials", "oauth_token", "oauth_token_secret", "consumer_key", "consumer_secret",
    "github_token", "runner_key", "authorization", "headers", "cookies", "password", "account", "account_id", "accountidkey"})
_SUMMARY = frozenset({"state", "depth", "requested", "prepared", "tickers_done", "tickers_failed", "n", "done",
    "failed", "pending", "active", "limited", "deferred", "attempted", "evaluated", "prefiltered", "qualified",
    "near", "unbounded", "source_frozen", "source_research", "research", "paused"})


def _valid_json(value, secrets=(), depth=0):
    if depth > 24:
        return False
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return not isinstance(value, float) or math.isfinite(value)
    if isinstance(value, str):
        return (len(value) <= 1000 and all(c.isprintable() for c in value)
                and not any(s and s in value for s in secrets)
                and not re.search(r"(?i)bearer\s+\S+|gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+", value))
    if isinstance(value, list):
        return len(value) <= 10000 and all(_valid_json(v, secrets, depth+1) for v in value)
    if isinstance(value, dict):
        return (len(value) <= 100 and all(isinstance(k, str) and k.lower() not in _SENSITIVE
                and _valid_json(k, secrets, depth+1) and _valid_json(v, secrets, depth+1) for k, v in value.items()))
    return False


def safe_settings(settings, encode, secrets=()):
    result = {}
    for key, value in settings.items():
        if key not in _SETTINGS:
            continue
        if key in _ENUMS and (not isinstance(value, str) or value not in _ENUMS[key]):
            continue
        encoded = encode(value)
        if _valid_json(encoded, secrets):
            result[key] = encoded
    return result


def failure_frames(traceback, roots):
    result = []
    while traceback is not None:
        code = traceback.tb_frame.f_code
        try:
            path = Path(code.co_filename).resolve()
            relative = next((path.relative_to(root) for root in roots if path.is_relative_to(root)), None)
        except (OSError, ValueError, RuntimeError):
            relative = None
        if relative is not None:
            result.append({"file": relative.as_posix(), "line": traceback.tb_lineno, "function": code.co_name[:100]})
        traceback = traceback.tb_next
    return result[-12:]


def _unit_identity(arguments):
    symbol = arguments.get("symbol")
    rows = arguments.get("rows")
    if not isinstance(rows, (tuple, list)):
        rows = ()
    expiries = sorted({r.expiration.isoformat() for r in rows if isinstance(getattr(r, "expiration", None), date)})
    return {"symbol": symbol if isinstance(symbol, str) and re.fullmatch(r"[A-Z][A-Z0-9.-]{0,11}", symbol) else "UNVERIFIED",
            "expirations": expiries[:20], "contracts": len(rows)}


def observed_scan_page(original, event, capture):
    """Forward the same arguments, result and exception exactly once."""
    def observed(*args, **kwargs):
        arguments = dict(zip(("symbol", "spot", "rows", "valuation_time", "settings"), args))
        arguments.update(kwargs)
        capture["last_unit"] = arguments
        try:
            identity = _unit_identity(arguments)
            event("MODEL UNIT", **identity)
        except Exception:
            identity = {}
        try:
            result = original(*args, **kwargs)
        except BaseException:
            capture["failing_unit"] = arguments
            raise
        try:
            event("MODEL RESULT", **identity, attempted=getattr(result, "attempted", None),
                  evaluated=getattr(result, "evaluated", None), complete=getattr(result, "complete", None))
        except Exception:
            pass
        return result
    return observed


@contextmanager
def no_model_network():
    import requests
    def denied(*args, **kwargs):
        raise DiagnosticGuard("Network operations are prohibited during cached modeling")
    with ExitStack() as stack:
        stack.enter_context(patch.object(requests.sessions.Session, "request", denied))
        stack.enter_context(patch.object(socket, "socket", denied))
        stack.enter_context(patch.object(socket, "create_connection", denied))
        yield


def database_snapshot(job):
    with job._connect() as connection:
        counts = dict(connection.execute("""SELECT COUNT(*) AS rows,
            COALESCE(SUM(score IS NULL),0) AS score_null,
            COALESCE(SUM(pop IS NULL),0) AS pop_null,
            COALESCE(SUM(rr IS NULL),0) AS rr_null,
            COALESCE(SUM(unbounded),0) AS unbounded,
            COALESCE(SUM(typeof(score) NOT IN ('real','integer','null')),0) AS score_nonnumeric
            FROM results""").fetchone())
        units = {str(r[0]): r[1] for r in connection.execute("SELECT status,COUNT(*) FROM units GROUP BY status")}
        symbols = {str(r[0]): r[1] for r in connection.execute("SELECT status,COUNT(*) FROM symbols GROUP BY status")}
        scheduler = {"turn": job._meta(connection, "turn"),
            "pending_null_header_count": connection.execute("""SELECT COUNT(*) FROM units u
                JOIN symbols s ON s.symbol=u.symbol WHERE u.status='PENDING' AND s.header IS NULL""").fetchone()[0],
            "pending_null_headers": [dict(row) for row in connection.execute("""SELECT u.symbol,u.expiry,
                u.turn,s.status AS symbol_status FROM units u JOIN symbols s ON s.symbol=u.symbol
                WHERE u.status='PENDING' AND s.header IS NULL ORDER BY u.turn,u.symbol,u.expiry LIMIT 20""")],
            "next_pending_unit": next((dict(row) for row in connection.execute("""SELECT u.symbol,u.expiry,
                u.turn,s.status AS symbol_status,s.header IS NULL AS header_null FROM units u
                LEFT JOIN symbols s ON s.symbol=u.symbol WHERE u.status='PENDING'
                ORDER BY u.turn,u.symbol,u.expiry LIMIT 1""")), None)}
    return {"result_storage": counts, "unit_states": units, "symbol_states": symbols, "scheduler": scheduler}


def probe_next_source(job, roots, event, *, now=None):
    """Inspect the original scheduler state in a second local-only SQLite copy."""
    from src import pop_lab_jobs as jobs
    observed = datetime.now(timezone.utc)
    probe_time = now if now is not None else observed
    if not isinstance(probe_time, datetime) or probe_time.tzinfo is None or probe_time.utcoffset() is None:
        raise ValueError("Source probe requires a timezone-aware timestamp")
    probe_time = probe_time.astimezone(timezone.utc)
    with tempfile.TemporaryDirectory(prefix="pop-diagnostic-probe-") as directory:
        path = Path(directory)/"scan.sqlite"
        with job._connect() as source, sqlite3.connect(path) as target:
            source.backup(target)
        probe = jobs.ScanJob(str(path), job.generation)
        client = SourceProbeClient()
        report = {"before": database_snapshot(probe), "broker_reads": 0,
                  "clock": {"observed_at": observed.isoformat(), "probe_time": probe_time.isoformat(),
                            "provenance": "explicit_cli_timestamp" if now is not None else "diagnostic_wall_clock"}}
        probe.set_paused(False)
        try:
            with no_model_network():
                probe.advance(client, max_reads=3, max_models=2000, seconds=1.2, now=probe_time)
            report["status"] = "quantum_complete"
        except SourceProbeStop:
            report["status"] = "stopped_before_market_request"
            report["request"] = client.request
        except (Exception, DiagnosticGuard) as exc:
            report.update(status="error", error_type=type(exc).__name__, frames=failure_frames(exc.__traceback__, roots))
        report["after"] = database_snapshot(probe)
        event("SOURCE PROBE", **report)
        return report


def export_unit(arguments, job_id, encode, secrets):
    if not arguments or not isinstance(arguments.get("settings"), dict):
        return None
    raw_settings = arguments["settings"]
    if set(safe_settings(raw_settings, encode, secrets)) != set(raw_settings):
        return None
    cursor = arguments.get("cursor")
    if cursor is not None and (not isinstance(cursor, dict) or set(cursor)-{"version", "scope", "positions", "next"}):
        return None
    values = {key: arguments.get(key) for key in ("symbol", "spot", "rows", "valuation_time", "settings", "cursor")}
    values["max_attempts"] = arguments.get("max_attempts", 500)
    encoded = encode(values)
    payload = {"format": "pop-saved-model-unit-v1", "job_id": job_id, "arguments": encoded}
    if not _valid_json(payload, secrets):
        return None
    data = json.dumps(payload, sort_keys=True, indent=2, allow_nan=False)
    return data if len(data.encode()) <= 8_000_000 else None


def diagnose(store, job_id, output_dir, *, seconds=30, clock=time.monotonic, source_root=None, source_probe_time=None):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id) or not math.isfinite(seconds) or not 20 <= seconds <= 40:
        raise ValueError("Diagnostic identity or time budget is invalid")
    from src import pop_lab_jobs as jobs
    from src.pop_lab_data import OptionQuote
    roots = tuple(dict.fromkeys((Path(source_root or Path(jobs.__file__).resolve().parents[1]).resolve(), Path(__file__).resolve().parents[1])))
    secrets = tuple(str(v) for v in (store.config.github_token, store.config.runner_key) if v)
    output = Path(output_dir)
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    log_path = output/"diagnostic.log"
    events = []
    def event(stage, **values):
        if len(events) >= 10000:
            return
        record = {"stage": stage, **values}
        if not _valid_json(record, secrets):
            record = {"stage": stage, "metadata": "withheld"}
        events.append(record)
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, allow_nan=False)+"\n")
        log_path.chmod(0o600)
    report = {"format": "pop-saved-diagnostic-v1", "job_id": job_id, "status": "starting", "broker_reads": 0, "remote_writes": 0}
    job = None
    capture = {}
    try:
        manifest = store.get_manifest(job_id)
        if (not manifest or manifest.get("job_id") != job_id
                or manifest.get("status") not in {"complete", "partial", "failed", "cancelled"}
                or not manifest.get("checkpoint")):
            raise DiagnosticGuard("A terminal verified checkpoint is required")
        pin_keys = ("job_id", "generation", "signature", "scan_signature", "checkpoint", "engine_schema", "model_version", "status")
        pin = {k: manifest.get(k) for k in pin_keys}
        if not _valid_json(pin, secrets):
            raise DiagnosticGuard("Source metadata is unsafe")
        report["source"] = pin
        manifest_settings = manifest.get("settings") or {}
        report["manifest_settings"] = safe_settings(manifest_settings, jobs._encode, secrets)
        report["manifest_settings_fields_withheld"] = len(set(manifest_settings)-set(report["manifest_settings"]))
        symbols = manifest.get("resolved_symbols", manifest.get("symbols", []))
        if (isinstance(symbols, list) and len(symbols) <= 1000
                and all(isinstance(value, str) and re.fullmatch(r"[A-Z][A-Z0-9.-]{0,11}", value) for value in symbols)):
            report["symbols"] = symbols
        job = store.restore_job(manifest)
        if job is None:
            raise DiagnosticGuard("The saved checkpoint is unavailable")
        settings = job.settings()
        report["settings"] = safe_settings(settings, jobs._encode, secrets)
        report["settings_fields_withheld"] = len(set(settings)-set(report["settings"]))
        report["before"] = database_snapshot(job)
        report["initial_summary"] = {k:v for k,v in job.summary().items() if k in _SUMMARY}
        report["snapshot_sha256"] = hashlib.sha256(Path(job.path).read_bytes()).hexdigest()
        report["source_probe"] = probe_next_source(job, roots, event, now=source_probe_time)
        job.set_paused(False)  # Only the independently restored local copy.
        original = jobs.scan_page
        started = clock()
        with no_model_network(), patch.object(jobs, "scan_page", observed_scan_page(original, event, capture)):
            while clock()-started < seconds:
                if database_snapshot(job)["unit_states"].get("LOADED", 0) == 0:
                    report["status"] = "no_cached_model_work"
                    break
                remaining = seconds-(clock()-started)
                if remaining <= 0:
                    report["status"] = "budget_complete"
                    break
                job.advance(FrozenClient(), max_reads=0, max_models=2000, seconds=min(1.2, remaining))
            else:
                report["status"] = "budget_complete"
        report["elapsed_model_seconds"] = clock()-started
    except (Exception, DiagnosticGuard) as exc:
        report["status"] = "blocked" if isinstance(exc, DiagnosticGuard) else "error"
        report["error_type"] = type(exc).__name__
        report["frames"] = failure_frames(exc.__traceback__, roots)
        event("ERROR", error_type=report["error_type"], frames=report["frames"])
        arguments = capture.get("failing_unit") or capture.get("last_unit")
        if arguments and all(isinstance(row, OptionQuote) for row in arguments.get("rows", ())):
            unit = export_unit(arguments, job_id, jobs._encode, secrets)
            if unit is not None:
                (output/"unit.json").write_text(unit, encoding="utf-8")
                (output/"unit.json").chmod(0o600)
                report["unit_export"] = "unit.json"
            else:
                report["unit_export"] = "withheld"
    finally:
        if job is not None:
            try:
                report["after"] = database_snapshot(job)
                report["final_summary"] = {k:v for k,v in job.summary().items() if k in _SUMMARY}
            except (Exception, DiagnosticGuard) as exc:
                report["final_snapshot_error_type"] = type(exc).__name__
        if "source" in report:
            try:
                current = store.get_manifest(job_id)
                report["remote_source_unchanged"] = all((current or {}).get(k) == v for k,v in report["source"].items())
            except (Exception, DiagnosticGuard) as exc:
                report["remote_check_error_type"] = type(exc).__name__
        report["github_gets"] = getattr(store, "github_gets", 0)
        report["denied_remote_writes"] = getattr(store, "denied_writes", 0)
        report["model_units_observed"] = sum(row["stage"] == "MODEL UNIT" for row in events)
        if not _valid_json(report, secrets):
            report = {"format": "pop-saved-diagnostic-v1", "job_id": job_id, "status": "unsafe_report_withheld"}
        (output/"diagnostic.json").write_text(json.dumps(report, sort_keys=True, indent=2, allow_nan=False), encoding="utf-8")
        (output/"diagnostic.json").chmod(0o600)
        if job is not None:
            directory = Path(job.path).parent
            if directory.name.startswith("pop-background-") and directory.parent.resolve() == Path(tempfile.gettempdir()).resolve():
                shutil.rmtree(directory)
    return report


def select_source_root(value=None):
    root = Path(value).resolve() if value else Path(__file__).resolve().parents[1]
    if not root.is_dir() or not all((root/"src"/name).is_file() for name in ("__init__.py", "pop_lab_jobs.py", "pop_lab_background.py")):
        raise ValueError("Source root must contain the scanner package")
    for name, module in sys.modules.items():
        if name == "src" or name.startswith("src."):
            path = getattr(module, "__file__", None)
            if path and not Path(path).resolve().is_relative_to(root):
                raise ValueError("Use a fresh process when selecting a different source root")
    sys.path.insert(0, str(root))
    return root


def parse_probe_time(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("Source probe timestamp is invalid")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Source probe timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--source-root")
    parser.add_argument("--source-probe-time")
    parser.add_argument("--output-dir", default="pop-diagnostics/diagnostic")
    parser.add_argument("--seconds", type=float, default=30)
    args = parser.parse_args(argv)
    try:
        if not re.fullmatch(r"[a-f0-9]{32}", args.job_id) or not math.isfinite(args.seconds) or not 20 <= args.seconds <= 40:
            raise ValueError("Diagnostic identity or time budget is invalid")
        probe_time = parse_probe_time(args.source_probe_time)
        root = select_source_root(args.source_root)
        output = Path(args.output_dir).resolve()
        if not output.is_relative_to((Path.cwd()/"pop-diagnostics").resolve()):
            raise ValueError("Diagnostic output must remain under pop-diagnostics")
        from src.pop_lab_background import BackgroundConfig, BackgroundStore
        class ReadOnlyStore(ReadOnlyGuard, BackgroundStore):
            pass
        config = BackgroundConfig.from_runtime({})
        if config is None:
            raise DiagnosticGuard("Dedicated diagnostic configuration is unavailable")
        report = diagnose(ReadOnlyStore(config), args.job_id, output, seconds=args.seconds, source_root=root, source_probe_time=probe_time)
        print(json.dumps({"status": report["status"], "error_type": report.get("error_type"), "model_units_observed": report.get("model_units_observed")}))
        return 0
    except (Exception, DiagnosticGuard) as exc:
        print(json.dumps({"status": "startup_failed", "error_type": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
