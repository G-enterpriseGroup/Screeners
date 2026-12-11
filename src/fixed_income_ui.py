"""Read-only Fixed Income workspace; account preferences and review terms stay local."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
import hashlib
import json
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from src.fixed_income import (
    account_label, build_report, default_account, format_summary, instrument_rows,
)


_ET = ZoneInfo("America/New_York")

_copy_text = st.components.v2.component(
    "fixed_income_copy_text",
    html='<button type="button" class="fi-copy" aria-label="Copy Fixed Income summary">COPY TEXT</button>',
    css=""".fi-copy{width:100%;height:38px;border:1px solid #fb8b1e;background:#fb8b1e;color:#000;
    font:900 13px/1 "Courier New",monospace;cursor:pointer}.fi-copy:focus-visible{outline:2px solid white}
    .fi-copy:disabled{opacity:.45;cursor:not-allowed}""",
    js="""export default function(component) {
        const button = component.parentElement.querySelector('.fi-copy');
        const text = String(component.data ?? '');
        button.disabled = !text;
        async function copy() {
            let copied = false;
            try { await navigator.clipboard.writeText(text); copied = true; }
            catch (_) {
                const input = document.createElement('textarea');
                input.value = text; input.readOnly = true;
                input.style.cssText = 'position:fixed;left:-99999px;top:0';
                document.body.appendChild(input); input.select();
                try { copied = document.execCommand('copy'); } catch (_) {}
                input.remove();
            }
            button.textContent = copied ? 'COPIED ✓' : 'COPY FAILED — SELECT TEXT';
        }
        button.addEventListener('click', copy);
        return () => button.removeEventListener('click', copy);
    }""",
)


def _scope(vault_key: str, account_key: str = "") -> str:
    return hashlib.sha256(f"{vault_key}:{account_key}".encode()).hexdigest()[:20]


def _remember_account(preference_key: str, widget_key: str) -> None:
    st.session_state[preference_key] = st.session_state.get(widget_key, "")


def _archived_history(vault_key: str, account_key: str) -> dict[str, Any] | None:
    # The existing background hook restores private history. Read its snapshot
    # only; this tab must not invoke Acquisition sync or its archive writers.
    from src.acquisition_ui import _history_vault

    vault = _history_vault()
    with vault["lock"]:
        return deepcopy(vault["accounts"].get((str(vault_key), str(account_key))))


def _merge_history(old: list[dict], recent: list[dict]) -> list[dict]:
    merged = {}
    for row in old + recent:
        if not isinstance(row, dict):
            continue
        identifier = row.get("transactionId")
        identity = str(identifier) if identifier not in (None, "") else hashlib.sha256(
            json.dumps(row, sort_keys=True, default=str).encode()
        ).hexdigest()
        merged[identity] = deepcopy(row)
    return list(merged.values())


def _coverage_ranges(*histories: dict) -> list[tuple[date, date]]:
    ranges = []
    for history in histories:
        if history:
            ranges.extend(history.get("coverage_ranges") or [(history["covered_from"], history["covered_through"])])
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + timedelta(days=1):
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _load_snapshot(client: Any, vault_key: str, account_key: str, *, force: bool = False,
                   today: date | None = None) -> tuple[dict[str, Any], list[str]]:
    """Reuse complete account-local snapshots; failures never advance coverage."""
    today = today or datetime.now(_ET).date()
    key = "_fixed_income_snapshot_" + _scope(vault_key, account_key)
    saved = deepcopy(st.session_state.get(key) or {})
    archive = _archived_history(vault_key, account_key)
    if archive:
        prior = saved.get("history") or {}
        archive_newer = archive.get("synced_at", 0) > prior.get("synced_at", 0)
        sources = (prior.get("rows", []), archive["rows"]) if archive_newer else (archive["rows"], prior.get("rows", []))
        saved["history"] = {
            **(archive if archive_newer or not prior else prior),
            "rows": _merge_history(*sources),
            "covered_from": min(prior.get("covered_from", archive["covered_from"]), archive["covered_from"]),
            "covered_through": max(prior.get("covered_through", archive["covered_through"]), archive["covered_through"]),
            "coverage_ranges": _coverage_ranges(prior, archive),
        }
    errors = []
    offline = client is None or bool(getattr(client, "is_offline", False))
    due = force or not saved.get("loaded_at") or time.time() - saved["loaded_at"] > 300
    if due:
        for resource, method in (("portfolio", "get_portfolio"), ("balance", "get_balance")):
            if client is None:
                errors.append(f"Reconnect E*TRADE to load {resource}.")
                continue
            try:
                loader = getattr(client, method)
                payload = loader(account_key, force_refresh=True) if hasattr(client, "cache_age") else loader(account_key)
                event = st.session_state.get("_etrade_cache_last_event") or {}
                stale = offline or bool(event.get("resource") == resource and event.get("stale")) or bool(
                    st.session_state.get("_etrade_offline_mode")
                )
                if resource == "portfolio" and not isinstance(payload, list):
                    raise ValueError("Invalid portfolio response")
                if resource == "balance" and not isinstance(payload, dict):
                    raise ValueError("Invalid balance response")
                saved[resource] = payload
                age = client.cache_age(resource, account_key) if hasattr(client, "cache_age") else 0
                saved[resource + "_at"] = time.time() - (age or 0)
                saved[resource + "_stale"] = stale
            except Exception:
                errors.append(f"{resource.title()} refresh failed; any retained values are an older snapshot.")
                saved[resource + "_stale"] = True
        saved["loaded_at"] = time.time()

    history = saved.get("history")
    history_due = force or not history or time.time() - history.get("synced_at", 0) > 12 * 3600
    if history_due and not offline:
        earliest = today - timedelta(days=729)
        start = max(earliest, history["covered_through"] - timedelta(days=7)) if history else earliest
        try:
            recent = client.get_transactions(account_key, start_date=start, end_date=today, sort_order="ASC", count=50)
            if not isinstance(recent, list):
                raise ValueError("Invalid transaction response")
            saved["history"] = {
                "rows": _merge_history(history.get("rows", []) if history else [], recent),
                "covered_from": min(start, history["covered_from"]) if history else start,
                "covered_through": today,
                "synced_at": time.time(),
                "coverage_ranges": _coverage_ranges(history, {"covered_from": start, "covered_through": today}),
            }
            saved["history_error"] = False
        except Exception:
            saved["history_error"] = True
    if saved.get("history_error"):
        errors.append("Transaction refresh failed; history coverage has not advanced. Reconnect and select REFRESH.")
    if offline:
        errors.append("E*TRADE is disconnected. Retained data is a prior snapshot; reconnect and refresh before sharing.")
    ranges = _coverage_ranges(saved.get("history"))
    for before, after in zip(ranges, ranges[1:]):
        errors.append(f"History gap: {(before[1] + timedelta(days=1)):%b %d, %Y} – {(after[0] - timedelta(days=1)):%b %d, %Y}. Loaded totals exclude this unavailable period.")
    st.session_state[key] = deepcopy(saved)
    return saved, errors


def _position_fingerprints(portfolio: list[dict]) -> dict[str, str]:
    grouped = {}
    for index, position in enumerate(portfolio):
        instruments = instrument_rows([], [position])
        if not instruments:
            continue
        identifier = instruments[0]["id"]
        if identifier.startswith("UNIDENTIFIED:"):
            identifier = "UNIDENTIFIED:" + str(index)
        fields = {key: value for key, value in position.items() if key.casefold() in {
            "product", "positionid", "quantity", "totalcost", "dateacquired", "symboldescription",
            "totalfacevalue", "principalamount", "principal", "faceamount", "parvalue", "facevalue",
        }}
        grouped.setdefault(identifier, []).append(fields)
    return {key: hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()
            for key, value in grouped.items()}


def _reviewed_terms(defaults: list[dict], saved: dict, fingerprints: dict, today: date) -> tuple[list[dict], list[str]]:
    terms, warnings = [], []
    for source in defaults:
        review = saved.get(source["id"], {})
        values = dict(review.get("values", {}))
        if review and review.get("position") != fingerprints.get(source["id"]):
            values = {}
            warnings.append("A holding changed. Recheck its previously entered principal and CD details.")
        if review.get("estimate_date") != today.isoformat():
            values.pop("remaining_interest", None)
        terms.append({**source, **values})
    return terms, list(dict.fromkeys(warnings))


def render_fixed_income(
    client: Any, *, vault_key: str,
    refresh_accounts: Callable[[Any], list[dict[str, Any]]] | None = None,
    touch_session: Callable[[], Any] | None = None,
) -> None:
    with st.container(key="fixed_income_root", gap="small"):
        accounts = [a for a in st.session_state.get("etrade_accounts", [])
                    if isinstance(a, dict) and a.get("accountIdKey")]
        if not accounts and client is not None and refresh_accounts:
            try:
                accounts = refresh_accounts(client)
            except Exception:
                st.warning("E*TRADE accounts unavailable. Reconnect to load Fixed Income.")
                return
        by_key = {str(a["accountIdKey"]): a for a in accounts if a.get("accountIdKey")}
        if not by_key:
            st.info("CONNECT E*TRADE TO LOAD FIXED INCOME.")
            return
        preference_key = "_fixed_income_account_" + _scope(vault_key)
        widget_key = "fixed_income_account_" + _scope(vault_key)
        if preference_key not in st.session_state:
            st.session_state[preference_key] = default_account(list(by_key.values()))
        chosen = st.session_state[preference_key]
        st.session_state[widget_key] = chosen if chosen in by_key else ""
        left, right = st.columns([5, 1], vertical_alignment="bottom")
        with left:
            chosen = st.selectbox(
                "E*TRADE ACCOUNT", [""] + list(by_key), key=widget_key,
                format_func=lambda value: account_label(by_key[value]) if value else "Choose an account",
                on_change=_remember_account, args=(preference_key, widget_key),
            )
        with right:
            refresh = st.button("REFRESH", key="fixed_income_refresh", width="stretch", type="primary",
                                disabled=not chosen or client is None or bool(getattr(client, "is_offline", False)))
        if not chosen:
            st.info("Choose an account. Parminder is the default when one matching account is available.")
            return
        if client is not None and touch_session:
            touch_session()
        with st.spinner("Loading fixed income and available transaction history..."):
            snapshot, errors = _load_snapshot(client, vault_key, chosen, force=refresh)
        for message in errors:
            st.warning(message)
        history = snapshot.get("history")
        if not history or "portfolio" not in snapshot or "balance" not in snapshot:
            st.info("A portfolio, balance and successful transaction-history load are required to build the client summary.")
            return
        rows, portfolio = history["rows"], snapshot["portfolio"]
        today = datetime.now(_ET).date()
        terms_key = "_fixed_income_terms_" + _scope(vault_key, chosen)
        defaults = instrument_rows(rows, portfolio)
        fingerprints = _position_fingerprints(portfolio)
        terms, review_warnings = _reviewed_terms(defaults, st.session_state.get(terms_key, {}), fingerprints, today)
        for warning in review_warnings:
            st.warning(warning)
        if terms:
            with st.expander("REVIEW CD / BOND DETAILS", expanded=False):
                st.caption("Fill missing face principal, coupon or maturity from the CD confirmation. Optional remaining interest overrides the estimate. Changes stay in this browser session.")
                frame = pd.DataFrame(terms)[["id", "issuer", "kind", "principal", "coupon", "maturity", "remaining_interest"]]
                for column in ("principal", "coupon", "remaining_interest"):
                    frame[column] = pd.to_numeric(frame[column], errors="coerce").astype(float)
                frame["maturity"] = pd.to_datetime(frame["maturity"]).dt.date
                with st.form("fixed_income_terms_form_" + _scope(vault_key, chosen)):
                    edited = st.data_editor(
                        frame, hide_index=True, width="stretch", disabled=["id", "kind"],
                        column_config={
                            "id": st.column_config.TextColumn("CUSIP / Security"),
                            "issuer": st.column_config.TextColumn("Issuer", required=True),
                            "kind": st.column_config.TextColumn("Type"),
                            "principal": st.column_config.NumberColumn("Face principal ($)", min_value=0, format="%.2f"),
                            "coupon": st.column_config.NumberColumn("Coupon (%)", min_value=0, max_value=100, format="%.3f"),
                            "maturity": st.column_config.DateColumn("Maturity", format="MM/DD/YYYY"),
                            "remaining_interest": st.column_config.NumberColumn("Remaining interest estimate ($)", min_value=0, format="%.2f"),
                        }, key="fixed_income_terms_editor_" + _scope(vault_key, chosen),
                    )
                    apply = st.form_submit_button("UPDATE SUMMARY")
                if apply:
                    terms = [{key: None if pd.isna(value) else value for key, value in row.items()}
                             for row in edited.to_dict("records")]
                    by_id = {row["id"]: row for row in defaults}
                    st.session_state[terms_key] = {
                        row["id"]: {
                            "values": {name: value for name, value in row.items()
                                       if name not in {"id", "kind"} and value != by_id[row["id"]].get(name)},
                            "position": fingerprints.get(row["id"]), "estimate_date": today.isoformat(),
                        } for row in terms
                    }
        report = build_report(rows, portfolio, snapshot["balance"], terms, as_of=today,
                              covered_from=history["covered_from"], covered_through=history["covered_through"])
        text = format_summary(report, account_label(by_key[chosen]))
        timestamps = []
        for resource in ("portfolio", "balance"):
            stamp = datetime.fromtimestamp(snapshot[resource + "_at"], _ET).strftime("%m/%d/%Y %I:%M %p ET")
            timestamps.append(f"{resource.title()} {'prior snapshot' if snapshot.get(resource + '_stale') else 'loaded'} {stamp}")
        history_stamp = datetime.fromtimestamp(history["synced_at"], _ET).strftime("%m/%d/%Y %I:%M %p ET")
        provenance = " | ".join(timestamps + ["History synced " + history_stamp])
        stale = any(snapshot.get(resource + "_stale") for resource in ("portfolio", "balance"))
        if stale or errors or snapshot.get("history_error"):
            text = "PRIOR / INCOMPLETE SNAPSHOT — review data limitations before sharing.\n" + "\n".join(errors) + "\n\n" + text
        text += "\n\nData: " + provenance
        st.caption(provenance)
        st.caption("CLIENT TEXT // Ready to copy, paste and send.")
        visible_text = st.text_area(
            "CLIENT SUMMARY", text, height=340,
            key="fixed_income_text_" + _scope(vault_key, chosen) + hashlib.sha256(text.encode()).hexdigest()[:12],
        )
        copy_col, download_col = st.columns(2)
        with copy_col:
            _copy_text(data=visible_text, key="fixed_income_copy_button_" + _scope(vault_key, chosen))
        with download_col:
            st.download_button("DOWNLOAD CLIENT TEXT", visible_text, file_name="fixed-income-summary.txt", mime="text/plain",
                               key="fixed_income_download", width="stretch")
        with st.expander("FIXED INCOME HOLDINGS + INTEREST REVIEW"):
            st.dataframe(pd.DataFrame(report["instruments"]), hide_index=True, width="stretch")
            st.caption(f"{len(rows):,} source transactions loaded. Stocks, equity funds and options are excluded from fixed-income results. Account deposits and cash are labeled separately.")
