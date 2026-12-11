"""Read-only Fixed Income workspace; account preferences and review terms stay local."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
import hashlib
from html import escape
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

_FIXED_INCOME_CSS = """
<style>
.st-key-fixed_income_root [data-testid="stWidgetLabel"] p,
.st-key-fixed_income_root [data-testid="stCaptionContainer"] p,
.st-key-fixed_income_root [data-testid="stExpander"] summary p {color:#f5f5f5!important;-webkit-text-fill-color:#f5f5f5!important}
.st-key-fixed_income_root textarea,.st-key-fixed_income_root input {
color:#ffffff!important;-webkit-text-fill-color:#ffffff!important;caret-color:#ffffff!important}
.st-key-fixed_income_root [data-testid="stDateInput"] [data-type],
.st-key-fixed_income_root [data-testid="stDateInput"] button,
.st-key-fixed_income_root [data-testid="stNumberInput"] button {
color:#ffffff!important;-webkit-text-fill-color:#ffffff!important;caret-color:#ffffff!important}
body:has(.st-key-fixed_income_root) [data-testid="stDateInputCalendar"] button,
body:has(.st-key-fixed_income_root) [data-testid="stDateInputCalendar"] th {
color:#ffffff!important;-webkit-text-fill-color:#ffffff!important}
.st-key-fixed_income_root .fi-client-message {
box-sizing:border-box;width:100%;max-width:820px;margin:0;padding:22px 24px;
border-radius:22px 22px 5px 22px!important;background:#075adb;color:#ffffff!important;
-webkit-text-fill-color:#ffffff!important;font:650 17px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif;
white-space:pre-wrap;overflow-wrap:anywhere;user-select:text}
.st-key-fixed_income_root .fi-client-message .fi-total {font-weight:900;text-decoration:underline;text-underline-offset:3px}
.st-key-fixed_income_root .fi-client-message .fi-grand-heading {font-weight:900}
.st-key-fixed_income_root .fi-client-message .fi-grand-value {font-size:clamp(26px,5vw,34px);font-weight:900;line-height:1.25}
</style>
"""


def _message_html(text: str) -> str:
    lines = text.split("\n")
    content = []
    for index, line in enumerate(lines):
        css = ("fi-total" if line.startswith("TOTAL ") else
               "fi-grand-heading" if line == "💰 ESTIMATED PORTFOLIO" else
               "fi-grand-value" if index and lines[index - 1].startswith("AFTER ") and lines[index - 1].endswith(" MATURITY") else "")
        value = escape(line)
        content.append(f'<span class="{css}">{value}</span>' if css else value)
    return '<div class="fi-client-message" role="region" aria-label="Client message preview">' + "\n".join(content) + '</div>'


_copy_text = st.components.v2.component(
    "fixed_income_copy_text",
    html='<button type="button" class="fi-copy" aria-label="Copy Fixed Income summary">COPY CLIENT MESSAGE</button>',
    css=""".fi-copy{width:100%;height:38px;border:1px solid #ffffff;background:#075adb;color:#ffffff;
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
    history_due = force or not history or history["covered_through"] < today or time.time() - history.get("synced_at", 0) > 12 * 3600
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


def _source_export(snapshot: dict, label: str) -> str:
    """Export only this selected account's financial sources, never session state."""
    history = snapshot["history"]
    return json.dumps({
        "account": label,
        "positions": snapshot["portfolio"], "balance": snapshot["balance"],
        "transactions": history["rows"],
        "covered_from": history["covered_from"], "covered_through": history["covered_through"],
        "coverage_ranges": history.get("coverage_ranges"), "history_synced_at": history["synced_at"],
        "portfolio_loaded_at": snapshot["portfolio_at"], "balance_loaded_at": snapshot["balance_at"],
        "portfolio_stale": snapshot.get("portfolio_stale", False),
        "balance_stale": snapshot.get("balance_stale", False),
        "history_error": snapshot.get("history_error", False),
    }, indent=2, default=str)


def render_fixed_income(
    client: Any, *, vault_key: str,
    refresh_accounts: Callable[[Any], list[dict[str, Any]]] | None = None,
    touch_session: Callable[[], Any] | None = None,
) -> None:
    st.html(_FIXED_INCOME_CSS)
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
        message_area = st.container()
        if terms:
            with st.expander("REVIEW CD / BOND DETAILS", expanded=False):
                st.caption("Fill missing face principal, coupon or maturity from the CD confirmation. Optional remaining interest overrides the estimate. Changes stay in this browser session.")
                by_id = {row["id"]: row for row in defaults}
                by_term = {row["id"]: row for row in terms}
                selected_id = st.selectbox(
                    "CD / BOND TO REVIEW", list(by_term),
                    format_func=lambda value: f"{by_term[value]['issuer']} // {value}",
                    key="fixed_income_review_security_" + _scope(vault_key, chosen),
                )
                selected = by_term[selected_id]
                signature = hashlib.sha256(json.dumps(selected, sort_keys=True, default=str).encode()).hexdigest()[:12]
                input_scope = _scope(vault_key, chosen + selected_id) + signature
                with st.form("fixed_income_terms_form_" + _scope(vault_key, chosen)):
                    issuer = st.text_input("ISSUER", value=selected["issuer"], key="fi_issuer_" + input_scope)
                    fund = selected["kind"] in {"Treasury fund", "Bond fund"}
                    left, right = st.columns(2)
                    with left:
                        principal = st.number_input("FACE PRINCIPAL ($)", value=selected["principal"], min_value=0.0,
                                                    format="%.2f", disabled=fund, key="fi_principal_" + input_scope)
                        maturity = st.date_input("MATURITY", value=selected["maturity"], disabled=fund,
                                                 key="fi_maturity_" + input_scope)
                    with right:
                        coupon = st.number_input("COUPON (%)", value=selected["coupon"], min_value=0.0, max_value=100.0,
                                                 format="%.3f", disabled=fund, key="fi_coupon_" + input_scope)
                        remaining = st.number_input("REMAINING INTEREST ESTIMATE ($)", value=selected["remaining_interest"],
                                                    min_value=0.0, format="%.2f", disabled=fund,
                                                    key="fi_remaining_" + input_scope)
                    apply = st.form_submit_button("UPDATE SUMMARY")
                if apply:
                    edited = {**selected, "issuer": issuer, "principal": principal, "coupon": coupon,
                              "maturity": maturity, "remaining_interest": remaining}
                    terms = [edited if row["id"] == selected_id else row for row in terms]
                    saved = dict(st.session_state.get(terms_key, {}))
                    saved[selected_id] = {
                        "values": {name: value for name, value in edited.items()
                                   if name not in {"id", "kind"} and value != by_id[selected_id].get(name)},
                        "position": fingerprints.get(selected_id), "estimate_date": today.isoformat(),
                    }
                    st.session_state[terms_key] = saved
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
        with st.expander("EDIT / SELECT CLIENT MESSAGE", expanded=False):
            visible_text = st.text_area(
                "CLIENT SUMMARY", text, height=340,
                key="fixed_income_text_" + _scope(vault_key, chosen) + hashlib.sha256(text.encode()).hexdigest()[:12],
            )
        with message_area:
            copy_col, download_col = st.columns(2)
            with copy_col:
                _copy_text(data=visible_text, key="fixed_income_copy_button_" + _scope(vault_key, chosen))
            with download_col:
                st.download_button("DOWNLOAD CLIENT TEXT", visible_text, file_name="fixed-income-summary.txt", mime="text/plain",
                                   key="fixed_income_download", width="stretch")
            st.html(_message_html(visible_text))
        with st.expander("FIXED INCOME HOLDINGS + INTEREST REVIEW"):
            st.caption(provenance)
            st.caption(f"As of {today:%b %d, %Y} | History: {history['covered_from']:%b %d, %Y}–{history['covered_through']:%b %d, %Y}")
            st.caption("Maturity estimates use ACT/365 from settlement, less interest already paid. Other holdings stay at current values; no new cash flows or future fund distributions are assumed. Actual payments may differ.")
            for warning in report["warnings"]:
                st.caption(warning)
            frame = pd.DataFrame(report["instruments"])
            if not frame.empty:
                frame["status"] = frame["status"].replace({"Redeemed": "Matured"})
                frame = frame[["issuer", "kind", "status", "principal", "market_value", "paid_interest", "gain_loss"]]
            st.dataframe(frame.style.set_properties(**{"color": "#ffffff", "background-color": "#0a0a0a"}),
                         hide_index=True, width="stretch")
            st.caption(f"{len(rows):,} source transactions loaded. Stocks, equity funds and options are excluded from fixed-income results. Account deposits and cash are labeled separately.")
            st.download_button(
                "DOWNLOAD SOURCE DATA", _source_export(snapshot, account_label(by_key[chosen])),
                file_name="fixed-income-source-data.json", mime="application/json", key="fixed_income_source_download",
                help="Account-specific broker positions, balance and loaded transaction history for reconciliation.",
            )
