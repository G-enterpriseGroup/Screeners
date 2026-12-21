"""P.O.P Lab-only earnings research; observed history and explicit scenarios."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import base64
import copy
import hashlib
import json
import math
import re
import statistics
from typing import Any
import zlib
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st


_IV_COLUMNS = {
    "29 days before": "iv_before_29_pct", "7 days before": "iv_before_7_pct",
    "Day before": "iv_before_1_pct", "After earnings": "iv_after_1_pct", "IV crush": "crush_pct",
}


def _history_cache(vault_key):
    if not vault_key:
        return None
    from src.pop_lab_background import BackgroundConfig, BackgroundStore
    config = BackgroundConfig.from_runtime()
    if config is None:
        return None
    key = "_pop_earnings_cache_" + hashlib.sha256(vault_key.encode()).hexdigest()[:24]
    if key not in st.session_state:
        store = BackgroundStore(config)
        st.session_state[key] = {"store": store, "prefix": "pop-lab/v1/earnings/" + store.scope_for(vault_key),
                                 "checked": set(), "status": {}}
    return st.session_state[key]


def _history_path(cache, symbol):
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", symbol) or ".." in symbol:
        raise ValueError("A valid research ticker is required")
    ticker_scope = cache["store"].scope_for("earnings-ticker:" + cache["prefix"] + ":" + symbol)
    return cache["prefix"] + "/" + ticker_scope


def _restore_cached_history(cache, symbol):
    prefix = _history_path(cache, symbol)
    index = cache["store"].load_document(prefix + "/index.enc")
    if not index or not index.get("latest"):
        return None
    path = index["latest"]
    if not re.fullmatch(re.escape(prefix) + r"/[a-f0-9]{64}\.enc", path):
        raise ValueError("Research cache identity failed validation")
    record = cache["store"].load_document(path)
    if not record or record.get("format") != "pop-earnings-history-v1":
        raise ValueError("Research cache format is unavailable")
    decoder = zlib.decompressobj()
    raw = decoder.decompress(base64.b64decode(record["compressed"]), 20_000_001)
    if not decoder.eof or decoder.unused_data or len(raw) > 20_000_000 or hashlib.sha256(raw).hexdigest() != path.rsplit("/",1)[1][:-4]:
        raise ValueError("Research cache content failed validation")
    snapshot = json.loads(raw)
    if snapshot.get("symbol") != symbol:
        raise ValueError("Research cache belongs to another ticker")
    return snapshot


def _save_cached_history(cache, symbol, snapshot):
    prefix = _history_path(cache, symbol)
    raw = json.dumps(snapshot, sort_keys=True, separators=(",",":"), default=str, allow_nan=False).encode()
    if len(raw) > 20_000_000 or snapshot.get("symbol") != symbol:
        raise ValueError("Research cache size or symbol is invalid")
    path = prefix + "/" + hashlib.sha256(raw).hexdigest() + ".enc"
    cache["store"].save_document(path, {"format":"pop-earnings-history-v1",
        "compressed":base64.b64encode(zlib.compress(raw,6)).decode()})
    for _ in range(4):
        previous, sha = cache["store"]._read(prefix + "/index.enc")
        previous = previous or {"snapshots":[],"fetched_at":""}
        newer = str(snapshot.get("fetched_at") or "") >= previous.get("fetched_at", "")
        updated = {"snapshots":list(dict.fromkeys([*previous.get("snapshots",[]),path])),
                   "latest":path if newer else previous["latest"],
                   "fetched_at":str(snapshot.get("fetched_at") or "") if newer else previous["fetched_at"]}
        if cache["store"]._write(prefix + "/index.enc", updated, sha):
            cache["status"][symbol] = "Encrypted history and original source responses saved on GitHub. Older snapshots retained."
            return
    raise ValueError("Research history changed concurrently; local observations remain available")


def _iv_history_window(now: datetime | None = None) -> tuple[date, date]:
    clock = now or datetime.now(ZoneInfo("America/New_York"))
    today = (clock.replace(tzinfo=ZoneInfo("America/New_York")) if clock.tzinfo is None
             else clock.astimezone(ZoneInfo("America/New_York"))).date()
    try:
        start = today.replace(year=today.year - 3)
    except ValueError:  # February 29 has no counterpart three years earlier.
        start = today.replace(year=today.year - 3, day=28)
    return start, today


def _iv_history_events(events: list[dict], *, now: datetime | None = None) -> list[dict]:
    """Keep every reported event in the rolling three-year window, even without IV."""
    start, end = _iv_history_window(now)
    rows = []
    for row in events:
        if row.get("status") != "OBSERVED EVENT":
            continue
        try:
            event_date = date.fromisoformat(str(row.get("event_date", "")))
        except ValueError:
            continue
        if start <= event_date <= end:
            rows.append(row)
    return sorted(rows, key=lambda row: row["event_date"], reverse=True)


def iv_history_frame(events: list[dict], *, now: datetime | None = None) -> pd.DataFrame:
    """Display and summarize the same three-year cohort; missing IV stays blank."""
    if len({(row.get("source"), row.get("definition")) for row in events}) > 1:
        raise ValueError("Select one IV provider and definition before summarizing history")
    ordered = _iv_history_events(events, now=now)
    def display_value(row, key):
        value = row.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
            return None
        return -value if key == "crush_pct" else value
    rows = [{"Earnings": row.get("event_date"), **{label: display_value(row, key) for label, key in _IV_COLUMNS.items()}}
            for row in ordered]
    for label, method in (("Average", statistics.mean), ("Median", statistics.median)):
        summary: dict[str, Any] = {"Earnings": label}
        for column, key in _IV_COLUMNS.items():
            values = [float(value) for row in ordered if (value := display_value(row, key)) is not None]
            summary[column] = method(values) if values else None
        rows.append(summary)
    return pd.DataFrame(rows, columns=("Earnings", *_IV_COLUMNS))


def event_pairs_frame(snapshot):
    """Display at most eight pairs from one definition; summarize those rows."""
    observed = sorted((row for row in snapshot.get("events", []) if row.get("status") == "OBSERVED PAIR"),
                      key=lambda row: str(row.get("reaction_date") or ""), reverse=True)
    if len({(row.get("source", snapshot.get("source")), row.get("definition", snapshot.get("definition")))
            for row in observed}) > 1:
        raise ValueError("Select one IV provider and definition before summarizing archived pairs")
    columns = {"Before IV": ("pre_iv", 100), "After IV": ("post_iv", 100), "IV change": ("relative_change_pct", 1)}
    def displayed(row, field, scale):
        value = row.get(field)
        return value * scale if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None
    rows = [{"Reaction session": row.get("reaction_date"),
             **{column: displayed(row, *fields) for column, fields in columns.items()}} for row in observed[:8]]
    values = {column: [row[column] for row in rows if row[column] is not None] for column in columns}
    for label,method in (("Average",statistics.mean),("Median",statistics.median)):
        rows.append({"Reaction session":label, **{column:method(values[column]) if values[column] else None for column in columns}})
    return pd.DataFrame(rows,columns=("Reaction session",*columns))


def _split_imported_histories(snapshot):
    """Partition normalized import rows before ticker-local storage or caching."""
    tables = ("events", "iv", "prices", "splits")
    symbols = sorted({row["symbol"] for table in tables for row in snapshot.get(table, [])})
    if not symbols:
        raise ValueError("The import contains no valid ticker observations")
    histories = {}
    for symbol in symbols:
        split = {**snapshot, "symbol": symbol,
                 **{table: [row for row in snapshot.get(table, []) if row["symbol"] == symbol] for table in tables}}
        count = sum(len(split[table]) for table in ("events", "iv", "prices"))
        split["sources"] = [{**receipt, "rows": count} if receipt.get("name") == "User import" else receipt
                            for receipt in snapshot.get("sources", [])]
        histories[symbol] = split
    return histories


_BACKTEST_SCHEMA = 1

_BACKTEST_WINDOWS = {
    "7 days before → day before": (-7, -1),
    "Day before → day after": (-1, 1),
    "29 days before → 7 days before": (-29, -7),
    "29 days before → day before": (-29, -1),
    "7 days before → day after": (-7, 1),
    "Day before → 7 days after": (-1, 7),
}


def _backtest_identity(snapshot, settings):
    payload = {field: snapshot.get(field, []) for field in ("events", "prices", "splits")}
    payload.update(chains=(snapshot.get("option_archive") or {}).get("chains", {}), settings=settings,
                   schema=_BACKTEST_SCHEMA, evaluation_at=(snapshot.get("option_archive") or {}).get("evaluation_at"),
                   corporate_actions_checked=snapshot.get("corporate_actions_checked", False))
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str, allow_nan=False).encode()).hexdigest()


def _load_archive_research(snapshot, symbol, settings, *, progress=None):
    """Bounded public reads; preserve source identities and partial coverage."""
    from src.pop_lab_earnings import merge_history_snapshots
    from src.pop_lab_earnings_archive import FreeOptionsArchiveSession
    from src.pop_lab_earnings_backtest import plan_backtest_dates, select_entry_legs

    windows = tuple(tuple(pair) for pair in settings["windows"])
    evaluation = datetime.now(ZoneInfo("UTC"))
    plan = plan_backtest_dates(snapshot, symbol, windows=windows, max_events=settings["max_events"], now=evaluation)
    iv_plan = plan_backtest_dates(snapshot, symbol, windows=((-29, -1), (-7, -1), (-1, 1)),
                                  max_events=settings["max_events"], now=evaluation)
    ready = [row for row in plan["plans"] if row["status"] == "READY"]
    iv_dates = sorted({row[field] for row in iv_plan["plans"] if row["status"] == "READY"
                       for field in ("entry_date", "exit_date") if row.get(field)})
    session = FreeOptionsArchiveSession(symbol, prices=snapshot.get("prices", []),
        splits=snapshot.get("splits", []), corporate_actions_checked=snapshot.get("corporate_actions_checked", False),
        max_bytes=12_000_000, max_dates=40)
    available = set(session.available_dates())
    previous_archive = snapshot.get("option_archive") or {}
    chains = copy.deepcopy(previous_archive.get("chains", {})) if previous_archive.get("symbol") == symbol else {}
    prior_ids = {day: {row["contract_id"] for row in payload.get("quotes", [])}
                 for day, payload in chains.items()}
    refreshed_ids = {}
    prior_dates, refreshed_dates = set(chains), set()
    receipts, gaps, failed_dates = {}, [], []
    total = max(1, len({row["entry_date"] for row in ready}) + len(ready)*len(settings["strategies"]) + len(iv_dates))
    completed = 0

    def note(message):
        nonlocal completed
        completed += 1
        if progress:
            progress(min(.95, completed/total), message)

    def capture(day, *, expiration=None, target_dte=30, after_date=None):
        if day not in available:
            gaps.append(f"{day}: outside the anonymous archive's available dates")
            return
        try:
            payload = session.chain(day, expiration=expiration, target_dte=target_dte, after_date=after_date)
            if payload.get("symbol") != symbol or payload.get("date") != day:
                raise ValueError("Archived chain identity differs from its request")
            previous = chains.get(day, {})
            rows = {row["contract_id"]: row for row in previous.get("quotes", [])}
            rows.update({row["contract_id"]: row for row in payload.get("quotes", [])})
            chains[day] = {**payload, "quotes": list(rows.values())}
            chains[day].pop("receipts", None)
            refreshed_dates.add(day)
            refreshed_ids.setdefault(day, set()).update(row["contract_id"] for row in payload.get("quotes", []))
            for receipt in payload.get("receipts", []):
                receipts[(receipt.get("url"), receipt.get("sha256"))] = receipt
            gaps.extend(map(str, payload.get("gaps", [])))
            gaps.extend(map(str, payload.get("warnings", [])))
        except (OSError, ValueError, RuntimeError) as exc:
            gaps.append(f"{day}: {exc}")
            failed_dates.append(day)

    for day, planned_exit in sorted({(row["entry_date"], row["exit_date"]) for row in ready}):
        capture(day, target_dte=settings["target_dte"], after_date=planned_exit)
        note(f"Entry quotes: {day}")
    exits = set()
    for row in ready:
        for strategy in settings["strategies"]:
            entry = select_entry_legs(chains.get(row["entry_date"], {}).get("quotes", []), symbol,
                row["entry_date"], row["exit_date"], strategy=strategy, target_dte=settings["target_dte"])
            expiration = entry.get("expiration")
            if entry.get("status") == "SELECTED" and (row["exit_date"], expiration) not in exits:
                capture(row["exit_date"], expiration=expiration)
                exits.add((row["exit_date"], expiration))
            note(f"Exact exit quotes: {row['exit_date']}")
    for day in iv_dates:
        capture(day, target_dte=30)
        note(f"Observed IV window: {day}")
    iv_history = session.historical_iv(iv_dates, target_dte=30)
    for receipt in iv_history.get("raw_sources", []):
        receipts[(receipt.get("url"), receipt.get("sha256"))] = receipt
    combined = merge_history_snapshots(snapshot, {**snapshot, "iv": iv_history.get("iv", [])})
    old_sources = {(row.get("name"), row.get("table"), row.get("url")): row
                   for row in snapshot.get("sources", [])}
    old_sources.update({(row.get("name"), row.get("table"), row.get("url")): row
                       for row in iv_history.get("sources", [])})
    combined["sources"] = list(old_sources.values())
    original = {(row.get("url"), row.get("sha256")): row for row in snapshot.get("raw_sources", [])}
    original.update(receipts)
    combined["raw_sources"] = list(original.values())
    combined["fetched_at"] = datetime.now(ZoneInfo("UTC")).isoformat()
    retained_ids = {day: sorted(ids - refreshed_ids.get(day, set()))
                    for day, ids in prior_ids.items() if ids - refreshed_ids.get(day, set())}
    combined["option_archive"] = {"symbol": symbol, "chains": chains,
        "evaluation_at": evaluation.isoformat(), "schema": _BACKTEST_SCHEMA,
        "fetched_at": combined["fetched_at"], "requested_iv_dates": iv_dates,
        "retained_dates": sorted((prior_dates - refreshed_dates) | set(retained_ids)),
        "retained_contract_ids": retained_ids, "failed_dates": sorted(set(failed_dates)),
        "stale": bool(failed_dates),
        "available_start": min(available) if available else None,
        "available_end": max(available) if available else None,
        "gaps": list(dict.fromkeys([*gaps, *map(str, iv_history.get("errors", []))]))}
    return combined


def _backtest_summary_frame(rows, *, stock=False):
    records = []
    for row in rows:
        item = {"Window": f"D{row['entry_offset']:+d} → D{row['exit_offset']:+d}",
                "Samples": row.get("n", 0), "Wins": row.get("wins", 0),
                "Win %": row.get("win_rate_pct"), "Excluded": row.get("excluded", 0)}
        if stock:
            item.update({"Mean return %": row.get("mean_return_pct"),
                         "Median return %": row.get("median_return_pct")})
        else:
            per_unit = row.get("pnl_unit_basis") == "PER UNDERLYING UNIT // DELIVERABLE UNVERIFIED"
            item = {"Strategy": row.get("strategy"), **item,
                    "P/L basis": "premium unit" if per_unit else "verified contract" if row.get("pnl_unit_basis") else "unavailable",
                    "Mean P/L $": row.get("mean_pnl"), "Median P/L $": row.get("median_pnl")}
        records.append(item)
    return pd.DataFrame(records)


def _render_backtests(snapshot, symbol, snapshots, cache):
    from src.pop_lab_earnings_backtest import STRATEGIES, backtest_earnings_quotes, plan_backtest_dates

    st.subheader("EARNINGS BACKTESTS")
    st.caption("Historical earnings tests use their own dated observations. Windows use calendar-day targets and the displayed observed sessions; they are independent of current contracts.")
    controls = st.columns((2, 2, 1), gap="small")
    strategies = controls[0].multiselect("OPTION STRATEGIES", STRATEGIES,
        default=[STRATEGIES[0]], key="pop_earnings_backtest_strategies")
    window_names = controls[1].multiselect("ENTRY / EXIT WINDOWS", list(_BACKTEST_WINDOWS),
        default=list(_BACKTEST_WINDOWS)[:2], key="pop_earnings_backtest_windows")
    count = controls[2].selectbox("LATEST REPORTS", (4, 8, 2), key="pop_earnings_backtest_count")
    costs = st.columns(3, gap="small")
    target = costs[0].selectbox("TARGET ENTRY DTE", (30, 45, 60), key="pop_earnings_backtest_dte")
    fee = costs[1].number_input("FEE / LEG / SIDE (100-UNIT EQUIVALENT $)", min_value=0., value=.65,
                               step=.05, key="pop_earnings_backtest_fee")
    slip = costs[2].number_input("SLIPPAGE / LEG / SIDE (100-UNIT EQUIVALENT $)", min_value=0., value=0.,
                                step=.05, key="pop_earnings_backtest_slippage")
    windows = tuple(_BACKTEST_WINDOWS[name] for name in window_names)
    settings = dict(strategies=list(strategies), windows=windows, max_events=count,
                    target_dte=target, fee_per_unit=fee/100, slippage_per_unit=slip/100)
    if not windows:
        st.info("Select an entry / exit window.")
        return
    stock = plan_backtest_dates(snapshot, symbol, windows=windows, max_events=count)
    if stock.get("stock_summary"):
        st.caption("OBSERVED STOCK RETURNS // Independent of IV or option-quote availability; not option-strategy profit.")
        st.dataframe(_backtest_summary_frame(stock["stock_summary"], stock=True).style.format(precision=2, na_rep="—"),
                     hide_index=True, width="stretch")
    if st.button("RUN EARNINGS BACKTESTS", key="pop_earnings_run_backtests", disabled=not strategies):
        bar = st.progress(0., text="Checking the free archive's available dates…")
        try:
            with st.spinner("Loading dated option quotes and testing exact entry / exit positions…"):
                updated = _load_archive_research(snapshot, symbol, settings,
                    progress=lambda value, message: bar.progress(value, text=message))
                archive = updated["option_archive"]
                results = [backtest_earnings_quotes(updated, symbol, archive["chains"],
                    strategy=strategy, windows=windows, max_events=count, target_dte=target,
                    fee_per_contract=fee, slippage_per_contract=slip,
                    fee_per_unit=fee/100, slippage_per_unit=slip/100,
                    now=datetime.fromisoformat(archive["evaluation_at"])) for strategy in strategies]
                archive["results"] = results
                archive["settings"] = settings
                archive["basis_hash"] = _backtest_identity(updated, settings)
                snapshots[symbol] = updated
                snapshot = updated
                st.session_state["_pop_earnings_choose_best"] = True
                if cache:
                    try:
                        _save_cached_history(cache, symbol, updated)
                    except (ValueError, RuntimeError) as exc:
                        st.caption("Backtests are available locally; GitHub history save was not confirmed: " + str(exc))
                bar.progress(1., text="Backtests complete. Missing dates/contracts remain explicitly excluded.")
                st.rerun()
        except (OSError, ValueError, RuntimeError) as exc:
            bar.empty()
            st.error("Archived option backtest could not refresh: " + str(exc))
    archive = snapshot.get("option_archive") or {}
    if archive.get("results") and archive.get("basis_hash") == _backtest_identity(snapshot, settings):
        st.caption(f"Evaluation as of {archive.get('evaluation_at') or 'unknown'}; recorded results retain that cutoff.")
        st.caption(f"RECORDED OPTION QUOTES // {archive.get('available_start') or 'Unknown'} to {archive.get('available_end') or 'Unknown'} available at the last fetch. Anonymous free coverage and strikes are limited; older reports or missing wings stay excluded.")
        if archive.get("stale") or archive.get("retained_dates"):
            st.caption("Some recorded archive dates are retained from earlier captures; refresh failures and original receipts remain in Source gaps.")
        st.caption("Natural entry/exit bid/ask simulation; fees and slippage charged on both sides. P/L is shown per premium unit. Contract deliverables are unverified; multiplying by100 is only a size assumption, not a verified contract. Historical quotes are not fills or forecasts.")
        summaries = [row for result in archive["results"] for row in result.get("summary", [])]
        if summaries:
            st.dataframe(_backtest_summary_frame(summaries).style.format(precision=4, na_rep="—"),
                         hide_index=True, width="stretch")
        with st.expander("BACKTEST TRADES / SOURCE GAPS", expanded=False):
            st.dataframe(pd.DataFrame([row for result in archive["results"] for row in result.get("rows", [])]),
                         hide_index=True, width="stretch")
            for gap in archive.get("gaps", []):
                st.caption(str(gap))
            for warning in dict.fromkeys(warning for result in archive["results"] for warning in result.get("warnings", [])):
                st.caption(str(warning))
            st.download_button("DOWNLOAD BACKTEST JSON", json.dumps(archive, indent=2, default=str),
                               file_name=f"{symbol}-earnings-backtests.json", mime="application/json")
    elif archive.get("results"):
        st.caption("Backtest settings or observations changed. Run again to compare the current selection.")


def render_earnings_research(*, candidates: list[Any] | None = None,
                             earnings_dates: dict[str, Any] | None = None, vault_key: str = "") -> None:
    from src.pop_lab_background import BackgroundError
    from src.pop_lab_earnings import earnings_study, load_free_history, merge_history_snapshots, parse_history_import, replay_candidate
    from src.pop_lab_optionomics import load_optionomics_history

    st.subheader("EARNINGS RESEARCH")
    st.caption("Observed IV history, price event windows and strategy scenarios. Free history coverage varies by source and ticker.")
    controls = st.columns((1, 1, 2), gap="small")
    symbol = controls[0].text_input("RESEARCH TICKER", value="AAPL", key="pop_earnings_ticker").strip().upper()
    fetch = controls[1].button("LOAD FREE HISTORY", key="pop_earnings_fetch", disabled=not symbol)
    snapshots = st.session_state.setdefault("_pop_earnings_history", {})
    try:
        cache = _history_cache(vault_key)
        if cache and symbol not in cache["checked"]:
            restored = _restore_cached_history(cache,symbol)
            if restored:
                snapshots[symbol] = merge_history_snapshots(restored,snapshots[symbol]) if symbol in snapshots else restored
                cache["status"][symbol] = "Restored encrypted GitHub history; original observation dates retained."
            cache["checked"].add(symbol)
    except (BackgroundError, ValueError, KeyError, zlib.error) as exc:
        cache = None
        st.caption("GitHub research cache unavailable: " + str(exc))
    if fetch:
        if cache:
            cache["status"].pop(symbol, None)
        previous_pairs = (snapshots.get(symbol) or {}).get("optionomics")
        with st.spinner("Loading public IV, earnings dates and price observations…"):
            try:
                previous_snapshot = snapshots.get(symbol) or {}
                snapshots[symbol] = load_free_history(symbol, previous=snapshots.get(symbol))
                if previous_snapshot.get("option_archive") and not snapshots[symbol].get("option_archive"):
                    snapshots[symbol]["option_archive"] = copy.deepcopy(previous_snapshot["option_archive"])
                try:
                    snapshots[symbol]["optionomics"] = load_optionomics_history(symbol)
                except (ValueError, OSError) as exc:
                    previous_pairs = previous_pairs or st.session_state.get("_pop_optionomics_history",{}).get(symbol)
                    if previous_pairs:
                        snapshots[symbol]["optionomics"] = {**previous_pairs,"stale":True,"error":str(exc)}
                    else:
                        snapshots[symbol]["optionomics"] = {"symbol":symbol,"events":[],"error":str(exc)}
                st.session_state.setdefault("_pop_optionomics_history",{})[symbol] = snapshots[symbol]["optionomics"]
                if cache:
                    try:
                        _save_cached_history(cache,symbol,snapshots[symbol])
                    except (BackgroundError, ValueError) as exc:
                        cache["status"][symbol] = "New history is available locally; its GitHub save was not confirmed."
                        st.caption("History loaded locally; GitHub save failed: " + str(exc))
            except (ValueError, RuntimeError) as exc:
                st.error(str(exc))
    with st.expander("IMPORT OBSERVED HISTORY", expanded=False):
        st.caption("Optional CSV/JSON import. Preserve the provider, IV definition, observation dates and explicit IV units.")
        imported = st.file_uploader("HISTORY FILE", type=("csv", "json"), key="pop_earnings_import")
        units = st.radio("IMPORTED IV UNITS", ("Percent", "Decimal"), horizontal=True, key="pop_earnings_units")
        if st.button("IMPORT HISTORY", key="pop_earnings_apply_import", disabled=imported is None):
            try:
                snapshot = parse_history_import(imported.getvalue().decode("utf-8-sig"),
                    format="json" if imported.name.lower().endswith(".json") else "csv",
                    iv_unit="percent" if units == "Percent" else "decimal")
                imported_histories = _split_imported_histories(snapshot)
                for imported_symbol, imported_snapshot in imported_histories.items():
                    previous = snapshots.get(imported_symbol) or {}
                    merged = merge_history_snapshots(previous, imported_snapshot)
                    for field in ("optionomics", "raw_sources", "option_archive"):
                        if not merged.get(field) and previous.get(field):
                            merged[field] = previous[field]
                    retained_sources = {(row.get("name"), row.get("table"), row.get("url")): row
                                        for row in previous.get("sources", [])}
                    retained_sources.update({(row.get("name"), row.get("table"), row.get("url")): row
                                             for row in merged.get("sources", [])})
                    merged["sources"] = list(retained_sources.values())
                    snapshots[imported_symbol] = merged
                    if cache:
                        try:
                            _save_cached_history(cache, imported_symbol, merged)
                        except (BackgroundError, ValueError):
                            cache["status"][imported_symbol] = "Imported history is available locally; its GitHub save was not confirmed."
                if len(imported_histories) > 1 or symbol not in imported_histories:
                    st.info(f"Imported {', '.join(imported_histories)}; enter a ticker above to inspect its observations.")
            except (ValueError, UnicodeError) as exc:
                st.error(str(exc))
    snapshot = snapshots.get(symbol)
    if cache and cache["status"].get(symbol):
        st.caption(cache["status"][symbol])
    if not snapshot:
        st.info("Choose a ticker and load its free history. Missing historical IV is never reconstructed from stock prices.")
        return
    try:
        study = earnings_study(snapshot, symbol)
    except ValueError as exc:
        st.error(str(exc))
        return
    events = study.get("events", [])
    groups = {json.dumps([row.get("source"), row.get("definition")]):
              f"{row.get('source') or 'Unavailable'} // {row.get('definition') or 'Unavailable'}" for row in events}
    if fetch or st.session_state.pop("_pop_earnings_choose_best", False):
        st.session_state.pop("pop_earnings_definition", None)
    if st.session_state.get("pop_earnings_definition") not in groups:
        st.session_state.pop("pop_earnings_definition", None)
        if groups:
            def coverage(key):
                rows = [row for row in events if json.dumps([row.get("source"), row.get("definition")]) == key]
                return sum(row.get(field) is not None for row in rows for field in _IV_COLUMNS.values())
            st.session_state["pop_earnings_definition"] = max(groups, key=coverage)
    group = st.selectbox("IV SOURCE / DEFINITION", list(groups), format_func=groups.get,
                         key="pop_earnings_definition") if len(groups) > 1 else next(iter(groups), None)
    selected = [row for row in events if json.dumps([row.get("source"), row.get("definition")]) == group]
    history_now = datetime.now(ZoneInfo("America/New_York"))
    start, end = _iv_history_window(history_now)
    observed = _iv_history_events(selected, now=history_now)
    paired = sum(row.get("crush_pct") is not None for row in observed)
    history_view = st.radio("HISTORY VIEW", ("30-day IV windows", "Archived earnings IV pairs"), horizontal=True,
                            key="pop_earnings_history_view")
    if history_view == "30-day IV windows":
        st.caption(f"{symbol} // {groups.get(group, 'IV unavailable')} // Past 3 years: {start.isoformat()} through {end.isoformat()} // {len(observed):,} reported earnings events // paired IV-crush observations: {paired:,}. Every reported date stays visible; missing IV is —. Average and median use only available values in this same window. Negative crush means IV fell.")
        frame = iv_history_frame(selected, now=history_now)
        if len(frame) > 2:
            st.dataframe(frame.style.format({column: "{:.2f}%" for column in _IV_COLUMNS}, na_rep="—"),
                         hide_index=True, width="stretch", height=min(650, 38 + 35 * len(frame)))
        else:
            st.info("No reported earnings date in the past three years. No observed IV window is available for these earnings dates. Price event tests remain available in Coverage.")
    else:
        pairs = snapshot.get("optionomics") or {}
        coverage = pairs.get("coverage", {})
        st.caption(f"Optionomics // {coverage.get('paired_events',0)} observed pairs / {coverage.get('reported_events',0)} reported reaction sessions. Separate fixed-strike call/put IV mean near 14 days; not the 30-day IV series.")
        if pairs.get("stale"):
            st.caption("Archived pairs retained from an earlier fetch; the latest refresh failed.")
        pair_frame = event_pairs_frame(pairs)
        if len(pair_frame) > 2:
            st.dataframe(pair_frame.style.format({column:"{:.2f}%" for column in ("Before IV","After IV","IV change")},na_rep="—"),
                         hide_index=True,width="stretch")
        else:
            st.info("Load free history to retrieve the available archived pairs for this ticker.")
        st.caption("Dates are reaction sessions. The source does not supply announcement dates, exact quote timestamps or original quote vendor. Historical, not live. IV change is the source-reported relative change; averages and medians use the displayed observed pairs. Unavailable events stay excluded.")
        with st.expander("ARCHIVED PAIR SOURCE / EXCLUSIONS",expanded=False):
            st.write(pairs.get("source_url", ""))
            if pairs.get("error"):
                st.caption(str(pairs["error"]))
            st.dataframe(pd.DataFrame(pairs.get("events",[])),hide_index=True,width="stretch")
    with st.expander("OBSERVATIONS / COVERAGE / PRICE EVENT TESTS", expanded=False):
        if study.get("iv_summary"):
            st.dataframe(pd.DataFrame(study["iv_summary"]), hide_index=True, width="stretch")
        if study.get("crush_summary"):
            st.dataframe(pd.DataFrame(study["crush_summary"]), hide_index=True, width="stretch")
        gap = study.get("gap_summary") or {}
        if gap:
            st.write(gap)
        if events:
            st.dataframe(pd.DataFrame(events), hide_index=True, width="stretch")
        st.write(study.get("coverage", {}))
        for warning in study.get("warnings", []):
            st.caption(str(warning))
        for error in snapshot.get("errors", []):
            st.caption(str(error))
        st.caption("Source observations and exact dates are retained below. Unknown announcement timing supports a labeled close-to-close event window, not an asserted overnight earnings gap.")
        st.write(snapshot.get("sources", []))
        st.download_button("DOWNLOAD OBSERVATIONS JSON", json.dumps(snapshot, indent=2, default=str),
                           file_name=f"{symbol}-earnings-observations.json", mime="application/json")
    _render_backtests(snapshot, symbol, snapshots, cache)
    matching = [candidate for candidate in (candidates or []) if candidate.symbol == symbol]
    st.subheader("NEXT EVENT / ENTRY AND EXIT SCENARIOS")
    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    public_upcoming = sorted({str(row["event_date"]) for row in snapshot.get("events", [])
        if row.get("symbol") == symbol and row.get("source") == "Yahoo public earnings calendar"
        and row.get("reported") is False and str(row.get("event_date") or "") >= today})
    upcoming = public_upcoming[0] if public_upcoming else (earnings_dates or {}).get(symbol)
    if upcoming:
        st.caption(f"Next provider expected earnings date: {upcoming}. Announcement timing/confirmation still require review.")
    else:
        st.caption("Next earnings date is unavailable in the saved scan. An entry/exit calendar cannot be assigned yet.")
    if not matching:
        st.info("Run a scan containing this ticker to compare its exact saved option strategies against the observed historical IV and price windows.")
        return
    from src.pop_lab_ui import _result_key
    choices = {_result_key(candidate): candidate for candidate in matching}
    def label(identity):
        candidate = choices[identity]
        roots = "/".join(dict.fromkeys(str(getattr(quote, "root_symbol", "")) for quote in candidate.quotes))
        return f"{roots} {candidate.strategy} / {candidate.expiry} / " + ", ".join(
            f"{leg.action[0]}{leg.kind[0]}{leg.quantity}×{leg.strike:g}" for leg in candidate.legs)
    if st.session_state.get("pop_earnings_candidate") not in choices:
        st.session_state.pop("pop_earnings_candidate", None)
    chosen = st.selectbox("SAVED STRATEGY FOR EARNINGS SCENARIOS", list(choices), format_func=label, key="pop_earnings_candidate")
    replay_key = hashlib.sha256((json.dumps(snapshot, sort_keys=True, default=str)
                                + repr(choices[chosen]) + str(group) + str(upcoming)).encode()).hexdigest()
    if st.button("COMPARE ENTRY / EXIT WINDOWS", key="pop_earnings_compare"):
        source_snapshot = {**snapshot, "iv": [row for row in snapshot.get("iv", [])
            if json.dumps([row.get("source"), row.get("definition")]) == group]}
        plans, replay_rows, warnings = [], [], []
        for entry, exit in ((-29, -7), (-29, -1), (-7, -1), (-7, 1), (-1, 1), (-1, 7)):
            replay = replay_candidate(choices[chosen], source_snapshot, entry_offset=entry, exit_offset=exit)
            values = replay.get("summary", {})
            plan = {"Entry days": entry, "Exit days": exit, "Historical scenarios": values.get("n", 0),
                    "Mean model P/L": values.get("mean_modeled_pnl"),
                    "Median model P/L": values.get("median_modeled_pnl")}
            if upcoming:
                try:
                    event = date.fromisoformat(str(upcoming))
                    entry_day, exit_day = event + timedelta(days=entry), event + timedelta(days=exit)
                    plan.update({"Entry calendar target": entry_day.isoformat(), "Exit calendar target": exit_day.isoformat(),
                                 "Next-event coverage": "Timing / trading session unverified"})
                    if exit_day >= choices[chosen].analysis.settlement_time.date():
                        plan["Next-event coverage"] = "Contract settles before the exit target"
                    elif entry_day < datetime.now(ZoneInfo("America/New_York")).date():
                        plan["Next-event coverage"] = "Entry target has passed"
                except ValueError:
                    pass
            plans.append(plan)
            replay_rows.extend({"entry_days": entry, "exit_days": exit, **row} for row in replay.get("rows", []))
            warnings.extend(replay.get("warnings", []))
        st.session_state["_pop_earnings_plans"] = (symbol, chosen, replay_key, plans, replay_rows, list(dict.fromkeys(map(str, warnings))))
    saved = st.session_state.get("_pop_earnings_plans")
    if saved and saved[:3] == (symbol, chosen, replay_key):
        st.caption("MODELED SCENARIO REPLAY // Historical IV/price changes applied to contracts as of their saved model time. These are not historical option fills or forecasts of future entry prices. Calendar targets require coverage, announcement-time and trading-session review.")
        st.dataframe(pd.DataFrame(saved[3]), hide_index=True, width="stretch")
        with st.expander("SCENARIO OBSERVATIONS / EXCLUSIONS", expanded=False):
            st.dataframe(pd.DataFrame(saved[4]), hide_index=True, width="stretch")
            for warning in saved[5]:
                st.caption(warning)
