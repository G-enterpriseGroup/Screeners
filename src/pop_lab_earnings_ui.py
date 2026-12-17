"""P.O.P Lab-only earnings research; observed history and explicit scenarios."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import base64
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


def iv_history_frame(events: list[dict], *, limit: int = 8) -> pd.DataFrame:
    """Summaries use available observations, never a zero for a missing value."""
    if len({(row.get("source"), row.get("definition")) for row in events}) > 1:
        raise ValueError("Select one IV provider and definition before summarizing history")
    ordered = sorted((row for row in events if row.get("status") == "OBSERVED EVENT" and any(
        isinstance(row.get(key), (int, float)) and math.isfinite(row[key]) for key in _IV_COLUMNS.values())),
                     key=lambda row: str(row.get("event_date", "")), reverse=True)
    def display_value(row, key):
        value = row.get(key)
        return -value if key == "crush_pct" and isinstance(value, (int, float)) else value
    rows = [{"Earnings": row.get("event_date"), **{label: display_value(row, key) for label, key in _IV_COLUMNS.items()}}
            for row in ordered[:limit]]
    for label, method in (("Average", statistics.mean), ("Median", statistics.median)):
        summary: dict[str, Any] = {"Earnings": label}
        for column, key in _IV_COLUMNS.items():
            values = [float(display_value(row, key)) for row in ordered if isinstance(row.get(key), (int, float))
                      and not isinstance(row[key], bool) and math.isfinite(row[key])]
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
                snapshots[symbol] = load_free_history(symbol, previous=snapshots.get(symbol))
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
                    for field in ("optionomics", "raw_sources"):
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
    if st.session_state.get("pop_earnings_definition") not in groups:
        st.session_state.pop("pop_earnings_definition", None)
    group = st.selectbox("IV SOURCE / DEFINITION", list(groups), format_func=groups.get,
                         key="pop_earnings_definition") if len(groups) > 1 else next(iter(groups), None)
    selected = [row for row in events if json.dumps([row.get("source"), row.get("definition")]) == group]
    observed = [row for row in selected if row.get("status") == "OBSERVED EVENT"]
    paired = sum(row.get("crush_pct") is not None for row in observed)
    history_view = st.radio("HISTORY VIEW", ("30-day IV windows", "Archived earnings IV pairs"), horizontal=True,
                            key="pop_earnings_history_view")
    if history_view == "30-day IV windows":
        st.caption(f"{symbol} // {groups.get(group, 'IV unavailable')} // {len(observed):,} historical events // paired IV-crush observations: {paired:,}. Negative crush values below mean IV fell.")
        frame = iv_history_frame(selected)
        if len(frame) > 2:
            st.dataframe(frame.style.format({column: "{:.2f}%" for column in _IV_COLUMNS}, na_rep="—"),
                         hide_index=True, width="stretch")
        else:
            st.info("No observed IV window is available for these earnings dates. Price event tests remain available in Coverage.")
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
    matching = [candidate for candidate in (candidates or []) if candidate.symbol == symbol]
    st.subheader("NEXT EVENT / ENTRY AND EXIT SCENARIOS")
    upcoming = (earnings_dates or {}).get(symbol)
    if upcoming:
        st.caption(f"Next provider earnings date: {upcoming}. Announcement timing/confirmation still require review.")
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
