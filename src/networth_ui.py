"""Networth-owned Plaid linking, classifications and daily balance sheets."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import html
import json
import math
from pathlib import Path
import uuid

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from src.networth import (
    CLASSES, TIMEZONE, SCHEDULE_TIMEZONE, PlaidClient, PlaidConfig, account_rows, balance_sheet,
    sync_networth,
)
from src.networth_store import GitHubNetworthStore, NetworthError, StoreConfig
from src.networth_email import EmailConfig, parse_recipients, send_email_snapshot, normalize_email_schedule, next_email_send
from src.theme import install_native_switch_theme


_networth_buckets = components.declare_component(
    "networth_account_buckets_v1",
    path=str(Path(__file__).parent / "components" / "networth_buckets_v1"),
)
_TEMPORARY_BANK_ERRORS = ("PLAID_INSTITUTION_NOT_AVAILABLE", "PLAID_INSTITUTION_DOWN", "PLAID_INSTITUTION_NOT_RESPONDING")


def _remember_verified(cache_key, state: dict) -> None:
    if cache_key is not None:
        st.session_state.setdefault("_networth_verified_balances", {})[cache_key] = _readonly_snapshot(state)


def _bucket_revision(rows: list[dict]) -> str:
    identities = sorted((row["account_id"], row["classification"]) for row in rows)
    return hashlib.sha256(json.dumps(identities, separators=(",", ":")).encode()).hexdigest()


def _save_bucket_move(store, event: dict, *, view_id: str, revision: str, cache_key=None) -> dict:
    fields = {"action", "account_id", "target_class", "base_class", "event_id", "view_id", "revision"}
    if not isinstance(event, dict) or set(event) != fields or any(not isinstance(value, str) for value in event.values()):
        raise NetworthError("Invalid account move. Reload and try again.")
    try:
        valid_id = str(uuid.UUID(event["event_id"])) == event["event_id"]
    except (ValueError, AttributeError):
        valid_id = False
    if (not valid_id or event["action"] != "classify" or event["view_id"] != view_id
            or event["revision"] != revision or event["target_class"] not in CLASSES
            or event["base_class"] not in CLASSES):
        raise NetworthError("This account view changed. Reload and try the move again.")

    def save(latest):
        row = next((row for row in account_rows(latest) if row["account_id"] == event["account_id"]), None)
        if row is None:
            raise NetworthError("This account is no longer linked. Reload accounts and try again.")
        if row["classification"] == event["target_class"]:
            return
        if row["classification"] != event["base_class"]:
            raise NetworthError("This account was changed in another window. Reload and try again.")
        preferences = latest.setdefault("preferences", {})
        previous = preferences.get(event["account_id"], {})
        preferences[event["account_id"]] = {
            **(previous if isinstance(previous, Mapping) else {}), "classification": event["target_class"],
        }

    updated = store.update_state(save)
    _remember_verified(cache_key, updated)
    return updated


def _bucket_editor(store, state: dict, *, cache_key=None) -> None:
    rows = account_rows(state)
    if not rows:
        return
    views = st.session_state.setdefault("_networth_bucket_views", {})
    view = views.setdefault(cache_key or store.scope, {"view_id": uuid.uuid4().hex, "seen": {}, "ack": None})
    revision = _bucket_revision(rows)
    event = _networth_buckets(
        accounts=[{"account_id": row["account_id"], "label": _account_label(row, state.get("preferences", {})),
                   "balance": row.get("current"), "currency": row.get("currency"),
                   "classification": row["classification"], "stale": bool(row.get("stale"))} for row in rows],
        view_id=view["view_id"], revision=revision, ack=view["ack"], default=None,
        key="networth_account_buckets",
    )
    if not isinstance(event, dict):
        return
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or len(event_id) > 64 or event_id in view["seen"]:
        return
    try:
        _save_bucket_move(store, event, view_id=view["view_id"], revision=revision, cache_key=cache_key)
    except NetworthError as exc:
        ack = {"event_id": event_id, "ok": False, "message": str(exc)}
    except Exception:
        ack = {"event_id": event_id, "ok": False, "message": "Could not verify the save. Reload saved balances and try again."}
    else:
        ack = {"event_id": event_id, "ok": True, "message": "Saved"}
    view["ack"] = ack
    view["seen"][event_id] = True
    while len(view["seen"]) > 64:
        view["seen"].pop(next(iter(view["seen"])))
    st.rerun()


def _balance_status(accounts: list[dict], currency: str) -> dict:
    rows = [row for row in accounts if (row.get("currency") or "UNKNOWN") == currency
            and row.get("classification") != "Excluded"]
    result = {"state": "incomplete", "gap": None, "stale": any(row.get("stale") for row in rows)}
    if not rows or currency == "UNKNOWN":
        return result
    values = {kind: [] for kind in ("Asset", "Liability", "Equity")}
    for row in rows:
        value = row.get("current")
        if row.get("classification") not in values or isinstance(value, bool):
            return result
        try:
            value = float(value)
        except (TypeError, ValueError):
            return result
        if not math.isfinite(value):
            return result
        values[row["classification"]].append(value)
    if not values["Equity"]:
        return {**result, "state": "calculated"}
    gap = round(math.fsum(values["Asset"]) - math.fsum(values["Liability"]) - math.fsum(values["Equity"]), 2)
    return {**result, "state": "balanced" if gap == 0 else "unbalanced", "gap": gap}


def _balance_status_html(accounts: list[dict], currency: str) -> str:
    status = _balance_status(accounts, currency)
    labels = {"balanced": "✓ BALANCED", "calculated": "EQUITY CALCULATED", "incomplete": "CHECK INCOMPLETE"}
    if status["state"] == "unbalanced":
        label = ("UNALLOCATED EQUITY · " if status["gap"] > 0 else "EQUITY ALLOCATION GAP · ") + html.escape(currency) + f' {status["gap"]:+,.2f}'
    else:
        label = labels[status["state"]]
    note = " · saved balances" if status["stale"] else ""
    title = "Total Equity is Assets minus Liabilities, including the unallocated remainder. This check compares named Equity allocations with that total."
    return '<div class="nw-balance-check nw-check-' + status["state"] + '" role="status" title="' + title + '"><span class="nw-check-dot" aria-hidden="true"></span>' + label + ' · A = L + E' + note + '</div>'


def _timestamp(value: str | None) -> str:
    if not value:
        return "Never"
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(TIMEZONE).strftime("%b %d, %Y %I:%M %p %Z")
    except (ValueError, TypeError):
        return "Unknown"


def _readonly_snapshot(state: dict) -> dict:
    account_fields = ("account_id", "item_id", "name", "mask", "type", "subtype", "current", "currency",
                      "as_of", "balance_updated_at", "persistent_account_id")
    item_fields = ("label", "error", "last_sync", "last_attempt", "linked_at", "institution_id")
    return {
        "accounts": {key: {field: deepcopy(value[field]) for field in account_fields if field in value}
                     for key, value in state.get("accounts", {}).items()},
        "items": {key: {field: deepcopy(value[field]) for field in item_fields if field in value}
                  for key, value in state.get("items", {}).items()},
        "preferences": {key: ({field: deepcopy(value[field]) for field in ("nickname", "classification") if field in value}
                              if isinstance(value, Mapping) else {"classification": value})
                        for key, value in state.get("preferences", {}).items()
                        if isinstance(value, Mapping) or (isinstance(value, str) and value in CLASSES)},
        "last_sync": state.get("last_sync"), "last_errors": deepcopy(state.get("last_errors", {})),
        "plaid_environment": state.get("plaid_environment"),
    }


def _latest_account_update(state: dict) -> str | None:
    values = []
    for item in state.get("items", {}).values():
        value = item.get("last_sync")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                values.append((parsed, value))
        except (AttributeError, TypeError, ValueError):
            continue
    return max(values, default=(None, None))[1]


def _account_label(account: dict, preferences: dict) -> str:
    preference = preferences.get(account.get("account_id"), {})
    nickname = str(preference.get("nickname") or "").strip() if isinstance(preference, Mapping) else ""
    if nickname:
        return nickname
    return str(account.get("name") or "Account") + (" • " + str(account["mask"]) if account.get("mask") else "")


def _save_account_details(store, account_id: str, nickname: str, classification: str | None = None, *, cache_key=None) -> None:
    nickname = " ".join(str(nickname).split())
    if len(nickname) > 60 or (classification is not None and classification not in CLASSES):
        raise NetworthError("Use a nickname of 60 characters or fewer and a valid classification.")

    def save(latest):
        if account_id not in latest.get("accounts", {}):
            raise NetworthError("This account is no longer linked. Reload accounts and try again.")
        all_preferences = latest.setdefault("preferences", {})
        previous = all_preferences.get(account_id)
        preferences = dict(previous) if isinstance(previous, Mapping) else (
            {"classification": previous} if previous in CLASSES else {}
        )
        all_preferences[account_id] = preferences
        if nickname:
            preferences["nickname"] = nickname
        else:
            preferences.pop("nickname", None)
        if classification is not None:
            preferences["classification"] = classification

    updated = store.update_state(save)
    _remember_verified(cache_key, updated)


def _statement_rows(accounts: list[dict], preferences: dict, currency: str) -> list[dict]:
    normalized = []
    for row in accounts:
        if row.get("currency") != currency:
            continue
        try:
            value = float(row["current"]) if not isinstance(row.get("current"), bool) else None
        except (TypeError, ValueError, KeyError):
            value = None
        normalized.append({**row, "current": value if value is not None and math.isfinite(value) else None})
    accounts = normalized
    included = [row for row in accounts if row.get("classification") in ("Asset", "Liability", "Equity")]
    totals = next((row for row in balance_sheet(included) if row["currency"] == currency), {})
    groups = {kind: [row for row in included if row["classification"] == kind]
              for kind in ("Asset", "Liability", "Equity")}
    assets = totals.get("assets")
    liabilities = totals.get("liabilities")
    if currency == "UNKNOWN" or any(row.get("current") is None for row in groups["Asset"]):
        assets = None
    if currency == "UNKNOWN" or any(row.get("current") is None for row in groups["Liability"]):
        liabilities = None
    equity = assets - liabilities if assets is not None and liabilities is not None else None
    rows = []

    def add(label, amount=None, kind="account", **extra):
        share = amount / assets * 100 if amount is not None and assets else None
        rows.append({"label": label, "amount": amount, "share": share, "kind": kind, **extra})

    def account(row, liability=False):
        amount = row.get("current") if currency != "UNKNOWN" else None
        if liability and amount is not None:
            amount = -amount
        add(_account_label(row, preferences), amount, account_id=row["account_id"],
            classification=row["classification"], status="Stale" if row.get("stale") else "")

    add("Assets:", kind="section")
    for row in groups["Asset"]:
        account(row)
    add("Total Assets:", assets, "total")
    add("Liabilities:", kind="section")
    for row in groups["Liability"]:
        account(row, liability=True)
    add("Total Liabilities:", liabilities, "total")
    if groups["Equity"]:
        add("Equity:", kind="section")
        for row in groups["Equity"]:
            account(row)
        allocated = totals.get("equity", 0) if all(row.get("current") is not None for row in groups["Equity"]) else None
        add("Unallocated equity", equity - allocated if equity is not None and allocated is not None else None)
        add("Total Equity:", equity, "equity")
    else:
        add("Equity:", equity, "equity")
    add("Total Liabilities & Equity:", liabilities + equity if liabilities is not None and equity is not None else None,
        "grand_total")
    return rows


def _statement_html(rows: list[dict], currency: str) -> str:
    def money(value):
        if value is None:
            return "—"
        prefix = "$" if currency == "USD" else ""
        return ("-" if value < 0 else "") + prefix + f"{abs(value):,.2f}"

    body = []
    for row in rows:
        label = html.escape(str(row["label"]))
        if row.get("status"):
            label += ' <span title="Previous balance; refresh failed">*</span>'
        kind = row["kind"]
        if kind == "section":
            body.append('<tr class="nw-section"><th colspan="3">' + label + '</th></tr>')
        else:
            share = "—" if row["share"] is None else f'{row["share"]:,.2f}%'
            body.append('<tr class="nw-' + kind + '"><td>' + label + '</td><td>'
                        + money(row["amount"]) + '</td><td>' + share + '</td></tr>')
    return '''<style>
.networth-statement{width:100%;border-collapse:collapse;color:#fb8b1e;font-family:"Courier New",monospace;font-size:16px;line-height:1.25}
.networth-statement th,.networth-statement td{padding:5px 8px;text-align:left}
.networth-statement td:first-child{overflow-wrap:anywhere}
.networth-statement thead th{font-size:12px;font-weight:700;border-bottom:1px solid #b87621}
.networth-statement td:nth-child(2),.networth-statement td:nth-child(3),.networth-statement thead th:nth-child(2),.networth-statement thead th:nth-child(3){text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
.networth-statement .nw-section th{padding-top:12px;font-weight:900}
.networth-statement .nw-total td,.networth-statement .nw-equity td{border-top:1px solid #b87621;font-weight:900}
.networth-statement .nw-equity td{padding-top:9px;padding-bottom:9px}
.networth-statement .nw-grand_total td{border-top:2px solid #fb8b1e;border-bottom:2px solid #fb8b1e;font-weight:900}
@media(max-width:600px){.networth-statement{font-size:13px}.networth-statement th,.networth-statement td{padding:5px 3px}}
</style><table class="networth-statement" aria-label="Networth balance sheet"><thead><tr><th>Account</th><th>Balance (''' + html.escape(currency) + ''')</th><th>% of Assets</th></tr></thead><tbody>''' + "".join(body) + '</tbody></table>'


def _render_statement(accounts: list[dict], preferences: dict, *, key: str) -> None:
    currencies = sorted({str(row.get("currency") or "UNKNOWN") for row in accounts}) or ["USD"]
    currency = st.selectbox("Currency", currencies, key=key + "_currency") if len(currencies) > 1 else currencies[0]
    st.html(_balance_status_html(accounts, currency))
    st.html(_statement_html(_statement_rows(accounts, preferences, currency), currency))
    omitted = [row for row in accounts if row.get("classification") == "Unclassified"]
    incomplete = [row for row in accounts if row.get("classification") not in ("Excluded", "Unclassified")
                  and (row.get("current") is None or row.get("currency") == "UNKNOWN")]
    if omitted or incomplete:
        st.warning("This statement is partial. Review unclassified accounts or unavailable balances in Accounts & connections.")
    if any(row.get("stale") for row in accounts):
        st.caption("* Previous saved balance; the latest refresh failed for this institution.")
    if any(row.get("classification") == "Equity" for row in accounts):
        st.caption("Equity = Assets − Liabilities. Brokerage and stock accounts belong in Assets. Named Equity accounts allocate that equity; the remainder is shown as Unallocated equity.")


def _setup() -> None:
    st.info("Networth needs its Plaid production credentials and encrypted private storage before accounts can be linked.")
    st.caption("Streamlit: Manage app → Settings → Secrets. Add the [networth] section below and keep your existing secrets. For scheduled pulls, add matching values in GitHub → Screeners → Settings → Secrets and variables → Actions.")
    with st.expander("Networth configuration"):
        st.code('''[networth]
plaid_client_id = "YOUR_CLIENT_ID"
plaid_secret = "YOUR_PRODUCTION_SECRET"
plaid_environment = "production"
plaid_products = ["transactions"]
github_token = "PRIVATE_PORTFOLIO_CONTENTS_WRITE_TOKEN"
encryption_key = "YOUR_FERNET_KEY"
repository = "G-enterpriseGroup/Portfolio"
branch = "networth-data"
ledger_id = "raj-terminal"''', language="toml")
        st.caption("Keep keys in secret settings. Use the same encryption key and ledger in Streamlit and Actions.")
        st.caption("GitHub repository secrets: NETWORTH_PLAID_CLIENT_ID, NETWORTH_PLAID_SECRET, NETWORTH_GITHUB_TOKEN, NETWORTH_ENCRYPTION_KEY. Full instructions: src/NETWORTH_SETUP.md.")


def _start_link(store, client, item_id: str = "", products=None) -> None:
    state = store.read_state()
    if state.get("plaid_environment") and state["plaid_environment"] != client.config.environment:
        raise NetworthError("Plaid environment differs from the saved ledger. Restore the original environment or use a separate ledger_id.")
    item = state.get("items", {}).get(item_id, {})
    if item_id and not item.get("access_token"):
        raise NetworthError("This institution is no longer linked. Reload saved balances before reconnecting.")
    if item_id and any(entry.get("item_id") == item_id and
                       (entry.get("completed_at") or not _link_expired(entry))
                       for entry in state.get("pending_links", {}).values()):
        return
    link = client.create_link(store.scope, access_token=item.get("access_token") if item_id else None, products=products)
    link_id = uuid.uuid4().hex

    def save(latest):
        if latest.get("plaid_environment") and latest["plaid_environment"] != client.config.environment:
            raise NetworthError("Plaid environment differs from the saved ledger. Use a separate ledger_id.")
        if item_id and latest.get("items", {}).get(item_id, {}).get("access_token") != item["access_token"]:
            raise NetworthError("This institution changed during reconnect. Reload saved balances and retry.")
        latest["plaid_environment"] = client.config.environment
        latest.setdefault("pending_links", {})[link_id] = {
            "link_token": link["link_token"], "hosted_link_url": link["hosted_link_url"],
            "expiration": link.get("expiration"), "item_id": item_id,
        }

    store.update_state(save)


def _parsed_time(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def _sync_active(state: dict) -> bool:
    expires = _parsed_time((state.get("sync_lease") or {}).get("expires_at"))
    return bool(expires and expires > datetime.now(timezone.utc))


def _link_expired(pending: dict) -> bool:
    expiration = pending.get("expiration")
    expires = _parsed_time(expiration)
    return bool(expiration and (expires is None or expires <= datetime.now(timezone.utc)))


def _link_refreshed(state: dict, pending: dict) -> bool:
    completed = _parsed_time(pending.get("completed_at"))
    items = pending.get("refresh_item_ids", [])
    return bool(completed and items and all(
        (attempt := _parsed_time(state.get("items", {}).get(item_id, {}).get("last_attempt")))
        and attempt >= completed for item_id in items
    ))


def _complete_link(store, client, link_id: str, pending: dict) -> bool:
    result = {"completed": True} if pending.get("completed_at") else client.link_results(pending["link_token"])
    if not result.get("completed"):
        return False
    owner = st.session_state.setdefault("_networth_link_owner", uuid.uuid4().hex)
    now = datetime.now(timezone.utc)

    def claim(latest):
        entry = latest.get("pending_links", {}).get(link_id)
        if entry is None:
            return
        lease = entry.get("processing_until")
        if lease and lease > now.isoformat() and entry.get("processing_owner") != owner and not entry.get("completed_at"):
            return
        entry.update(processing_owner=owner, processing_until=(now + timedelta(minutes=5)).isoformat())

    claimed = store.update_state(claim)
    entry = claimed.get("pending_links", {}).get(link_id)
    if entry is None or entry.get("processing_owner") != owner:
        return False
    # Exchange once; retain a server-memory recovery copy until the encrypted
    # write verifies, because Plaid public tokens are single use.
    recovery = st.session_state.setdefault("_networth_link_exchange", {})
    # Update mode repairs the existing Item; its access token does not change.
    for token in (() if entry.get("item_id") else result.get("public_tokens", [])):
        if token in entry.get("processed_tokens", []):
            continue
        key = (link_id, token)
        if key not in recovery:
            recovery[key] = client.exchange(token)
        exchanged = recovery[key]
        details = next((row for row in result.get("items", []) if row.get("public_token") == token), {})
        institution = details.get("institution") or {}
        label = institution.get("name", "Linked institution") if isinstance(institution, dict) else str(institution)

        def save(latest):
            item_id = exchanged["item_id"]
            old = latest.setdefault("items", {}).get(item_id, {})
            latest["items"][item_id] = {
                **old, "item_id": item_id, "access_token": exchanged["access_token"],
                "label": label, "error": "", "linked_at": datetime.now(timezone.utc).isoformat(),
                "institution_id": institution.get("institution_id", "") if isinstance(institution, dict) else "",
            }
            current = latest.get("pending_links", {}).get(link_id)
            if current is None or current.get("processing_owner") != owner:
                raise NetworthError("Plaid connection changed during linking; reload and retry.")
            current.setdefault("processed_tokens", []).append(token)

        store.update_state(save)
        recovery.pop(key, None)
    if result.get("completed"):
        def approved(latest):
            current = latest.get("pending_links", {}).get(link_id)
            if current is None or current.get("processing_owner") != owner:
                raise NetworthError("Plaid connection changed during linking; reload and retry.")
            if not current.get("completed_at"):
                current["completed_at"] = now.isoformat()
                current["refresh_item_ids"] = [current["item_id"]] if current.get("item_id") else list(latest.get("items", {}))

        if not entry.get("completed_at"):
            claimed = store.update_state(approved)
            entry = claimed["pending_links"][link_id]
        if _sync_active(claimed):
            return False
        if not _link_refreshed(claimed, entry):
            try:
                sync_networth(store, client)
            except NetworthError as exc:
                if str(exc) == "NETWORTH_SYNC_IN_PROGRESS":
                    return False
                raise

        def finish(latest):
            current = latest.get("pending_links", {}).get(link_id)
            if current and current.get("processing_owner") == owner:
                latest["pending_links"].pop(link_id)
        store.update_state(finish)
        return True
    return False


def _pending_link_controls(store, state: dict) -> None:
    pending_links = {key: pending for key, pending in state.get("pending_links", {}).items()
                     if pending.get("completed_at") or not _link_expired(pending)}
    if pending_links:
        st.caption("Connection status updates automatically after you finish Plaid.")
    for index, (link_id, pending) in enumerate(pending_links.items(), 1):
        label = state.get("items", {}).get(pending.get("item_id"), {}).get("label") or "Connection " + str(index)
        status, open_link, dismiss_link = st.columns([6, 1, 1], gap="small", vertical_alignment="center")
        if pending.get("completed_at"):
            status.caption(label + " · Bank approved; refreshing balances…")
        else:
            status.caption(label + " · Waiting for bank approval")
            open_link.link_button("OPEN PLAID", pending["hosted_link_url"], width="stretch")
        if dismiss_link.button("DISMISS", key="networth_dismiss_" + link_id, width="stretch"):
            def dismiss(latest):
                latest.setdefault("pending_links", {}).pop(link_id, None)
            store.update_state(dismiss)
            st.rerun()


def _refresh_revision(state: dict) -> str:
    visible = _readonly_snapshot(state)
    visible["syncing"] = _sync_active(state)
    visible["pending_links"] = {key: {field: entry.get(field) for field in ("item_id", "expiration", "completed_at")}
                                for key, entry in state.get("pending_links", {}).items()}
    for field in ("last_capture_complete", "last_scheduled_at", "schedule_enabled"):
        visible[field] = state.get(field)
    return hashlib.sha256(json.dumps(visible, sort_keys=True).encode()).hexdigest()


@st.fragment(run_every="10s")
def _pending_links(store, client, revision: str, cache_key=None) -> None:
    try:
        state = store.read_state()
        retries = st.session_state.setdefault("_networth_link_retries", {})
        scope = cache_key or store.scope
        processed = False
        for link_id, pending in state.get("pending_links", {}).items():
            if pending.get("completed_at") and _sync_active(state):
                continue
            if not pending.get("completed_at") and _link_expired(pending):
                continue
            retry_key = (scope, link_id)
            retry_at = _parsed_time(retries.get(retry_key))
            if retry_at and retry_at > datetime.now(timezone.utc):
                continue
            try:
                _complete_link(store, client, link_id, pending)
            except NetworthError:
                retries[retry_key] = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
                st.caption("Connection verification is delayed. Saved balances remain visible; status will retry automatically.")
            else:
                retries.pop(retry_key, None)
            processed = True
        latest = store.read_state() if processed else state
        if _refresh_revision(latest) != revision:
            _remember_verified(cache_key, latest)
            st.rerun()
    except NetworthError:
        st.caption("Connection status is temporarily unavailable. Saved balances remain visible; retry shortly.")


def _classification_editor(store, state: dict, *, cache_key=None) -> None:
    rows = account_rows(state)
    if not rows:
        st.info("Link an institution to pull its accounts and start the balance sheet.")
        return
    display = pd.DataFrame([{
        "Account ID": row["account_id"], "Institution": row.get("item_label", ""),
        "Account": _account_label(row, state.get("preferences", {})),
        "Original account": row.get("name", "Account"),
        "Type": row.get("subtype") or row.get("type"), "Classification": row["classification"],
        "Balance": row.get("current"), "Currency": row.get("currency", "Unknown"),
        "Captured": _timestamp(row.get("as_of")),
        "Bank updated": _timestamp(row.get("balance_updated_at")) if row.get("balance_updated_at") else "Not provided",
        "Status": "Refresh failed; prior balance" if row.get("stale") else ("Balance unavailable" if row.get("current") is None else "Available"),
    } for row in rows]).set_index("Account ID")
    st.caption("Select accounts to rename or batch-classify. Excluded accounts stay linked and sync, but do not enter totals.")
    if any(row.get("possible_duplicate") for row in rows):
        st.warning("Possible duplicate accounts were linked. Review them before including them in totals; new suspected duplicates start Unclassified.")
    options = list(display.index)
    default = [row["account_id"] for row in rows if str(row.get("mask") or "").endswith("5474")] or options[:1]
    saved = [key for key in state.get("selected_accounts", default) if key in options]
    selection_key = "networth_selected_accounts"
    if selection_key not in st.session_state:
        st.session_state[selection_key] = saved
    else:
        st.session_state[selection_key] = [key for key in st.session_state[selection_key] if key in options]
    selected = st.multiselect(
        "Accounts to rename or classify", options, key=selection_key,
        format_func=lambda key: str(display.loc[key, "Institution"]) + " // " + str(display.loc[key, "Account"]),
    )
    st.html('''<style>
.st-key-networth_selected_accounts [data-tag],
.st-key-networth_selected_accounts [data-tag] [title],
.st-key-networth_selected_accounts [data-tag] button,
.st-key-networth_selected_accounts [data-tag] button svg {
    color:#000000!important;-webkit-text-fill-color:#000000!important;
}
</style>''')
    if "selected_accounts" not in state or selected != state["selected_accounts"]:
        def save_selection(latest):
            latest["selected_accounts"] = list(selected)
        _remember_verified(cache_key, store.update_state(save_selection))
    for account_id in selected:
        preference = state.get("preferences", {}).get(account_id, {})
        nickname = preference.get("nickname", "") if isinstance(preference, Mapping) else ""
        with st.form("networth_nickname_form_" + account_id, border=False):
            nickname_col, nickname_save = st.columns([2, 1], vertical_alignment="bottom")
            label = "Account nickname" if len(selected) == 1 else "Nickname · " + str(display.loc[account_id, "Account"])
            value = nickname_col.text_input(label, value=nickname, max_chars=60,
                                             key="networth_nickname_" + account_id,
                                             placeholder=str(display.loc[account_id, "Original account"]))
            if nickname_save.form_submit_button("SAVE NICKNAME", width="stretch"):
                _save_account_details(store, account_id, value, cache_key=cache_key)
                st.rerun()
    if not selected:
        st.caption("Select accounts above to edit their nicknames.")
    class_col, save_col = st.columns([2, 1], vertical_alignment="bottom")
    classification = class_col.selectbox("Classification", list(CLASSES), key="networth_apply_classification")
    if save_col.button("SAVE CLASSIFICATIONS", disabled=not selected, width="stretch"):
        def save(latest):
            for account_id in selected:
                if account_id in latest.get("accounts", {}):
                    preferences = latest.setdefault("preferences", {})
                    previous = preferences.get(account_id, {})
                    preferences[account_id] = {
                        **(previous if isinstance(previous, Mapping) else {}), "classification": classification,
                    }
        _remember_verified(cache_key, store.update_state(save))
        st.rerun()


def _daily_sheet(store, state: dict) -> None:
    today = datetime.now(TIMEZONE).date()
    date_col, capture_col, csv_col = st.columns([1, 2, 1], gap="small", vertical_alignment="bottom")
    selected = date_col.date_input("Balance sheet date", today, max_value=today, key="networth_sheet_date")
    day = store.read_day(selected.isoformat())
    captures = (day or {}).get("captures", {})
    if not captures:
        st.info("No saved balance sheet for this date. Historical balances begin with the first successful pull.")
        return
    ordered = sorted(captures, key=lambda key: captures[key].get("captured_at", ""), reverse=True)
    capture_id = capture_col.selectbox(
        "Saved capture", ordered,
        format_func=lambda key: _timestamp(captures[key].get("captured_at")) + (" • Scheduled" if captures[key].get("scheduled_slot") else " • Manual"),
        key="networth_capture_" + selected.isoformat(),
    )
    capture = captures[capture_id]
    rows = capture.get("accounts", [])
    _render_statement(rows, state.get("preferences", {}), key="networth_history")
    if not capture.get("complete"):
        st.warning("This capture is incomplete. Previous balances may be present; check account timestamps.")
    frame = pd.DataFrame([{
        "Account": _account_label(row, state.get("preferences", {})), "Last 4": row.get("mask"),
        "Classification": row.get("classification"), "Balance": row.get("current"),
        "Currency": row.get("currency"), "Captured": _timestamp(row.get("as_of")),
        "Bank updated": _timestamp(row.get("balance_updated_at")) if row.get("balance_updated_at") else "Not provided",
        "Status": "Stale" if row.get("stale") else ("Unavailable" if row.get("current") is None else "Available"),
    } for row in rows])
    csv_col.download_button("DOWNLOAD CSV", frame.to_csv(index=False).encode(),
                       file_name="networth-" + selected.isoformat() + ".csv", mime="text/csv")
    st.caption("Daily view defaults to the latest saved capture. Each snapshot keeps the classification used when it was captured; current edits apply to subsequent captures. Currencies are reported separately.")


def _refresh_errors(store, client, state: dict) -> None:
    for item_id, error in state.get("last_errors", {}).items():
        item = state.get("items", {}).get(item_id, {})
        label = str(item.get("label") or "Linked institution")
        if error in _TEMPORARY_BANK_ERRORS:
            st.warning(label + " · Bank connection temporarily unavailable. Your login is saved; showing the last saved balances. Try syncing again later.")
            continue
        if error != "PLAID_ITEM_LOGIN_REQUIRED" or not item.get("access_token"):
            st.warning("Balance refresh — " + label + ": " + str(error))
            continue
        matching = [entry for entry in state.get("pending_links", {}).values() if entry.get("item_id") == item_id]
        if any(entry.get("completed_at") for entry in matching):
            st.info(label + " · Bank approved. Updating balances automatically; no further login is needed unless the bank requests it again.")
            continue
        status, action = st.columns([6, 1], gap="small", vertical_alignment="center")
        status.warning(label + " · Bank reauthorization required. Saved accounts and balances are retained.")
        pending = None
        for entry in matching:
            if not _link_expired(entry):
                pending = entry
                break
        if pending:
            action.link_button("OPEN PLAID", pending["hosted_link_url"], width="stretch")
        elif action.button("RECONNECT", key="networth_refresh_reconnect_" + item_id, width="stretch"):
            _start_link(store, client, item_id)
            st.rerun()


def _connections(store, client, state: dict) -> None:
    if not state.get("items"):
        return
    with st.expander("Manage linked institutions"):
        for item_id, item in state["items"].items():
            st.write(item.get("label") or "Linked institution")
            updating = any(entry.get("item_id") == item_id and entry.get("completed_at")
                           for entry in state.get("pending_links", {}).values())
            if updating:
                st.caption("Bank approved · refreshing balances automatically")
            elif item.get("error"):
                st.warning("Bank connection temporarily unavailable. Your login is saved; try syncing again later."
                           if item["error"] in _TEMPORARY_BANK_ERRORS else
                           "Bank reauthorization required. Use RECONNECT to resume syncing; your accounts stay linked."
                           if item["error"] == "PLAID_ITEM_LOGIN_REQUIRED" else
                           "Connection needs attention: " + str(item["error"]))
            if st.button("RECONNECT", key="networth_reconnect_" + item_id, disabled=updating):
                _start_link(store, client, item_id)
                st.rerun()
            confirmed = st.checkbox("Disconnect this institution and stop future syncs (saved history remains)", key="networth_disconnect_confirm_" + item_id)
            if st.button("DISCONNECT", disabled=not confirmed, key="networth_disconnect_" + item_id):
                try:
                    client.remove(item["access_token"])
                except NetworthError as exc:
                    if str(exc) != "PLAID_ITEM_NOT_FOUND":
                        raise

                def remove(latest):
                    latest.get("items", {}).pop(item_id, None)
                    latest["accounts"] = {key: account for key, account in latest.get("accounts", {}).items()
                                          if account.get("item_id") != item_id}
                    latest["pending_links"] = {key: link for key, link in latest.get("pending_links", {}).items()
                                               if link.get("item_id") != item_id}
                store.update_state(remove)
                st.rerun()


def _schedule_controls(store, state: dict) -> None:
    key = "networth_auto_pull"
    install_native_switch_theme(key)
    st.session_state[key] = state.get("schedule_enabled") is not False

    def save():
        enabled = bool(st.session_state[key])
        try:
            def update(latest):
                latest["schedule_enabled"] = enabled
            store.update_state(update)
        except Exception:
            st.session_state["_networth_schedule_save_error"] = True

    off, switch, automatic = st.columns([2, 1, 3], gap="small", vertical_alignment="center")
    off.caption("OFF · Manual sync only")
    switch.toggle("Automatic balance pulls", key=key, on_change=save, label_visibility="collapsed",
                  help="On: one automatic pull daily at 12 noon Eastern. Off: use SYNC NOW. A pull already in progress may finish.")
    automatic.caption("AUTO PULL · 12 noon ET daily")
    if st.session_state.pop("_networth_schedule_save_error", False):
        st.warning("Could not save the pull schedule. The switch shows the saved setting; retry when storage recovers.")


def _pull_cost_summary(state: dict) -> str:
    count = len(state.get("items", {}))
    rate = (state.get("pricing") or {}).get("balance_request_usd")
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate) or rate < 0:
        return f"{count} Balance requests per full pull · rate not configured" + (" · auto pull off" if state.get("schedule_enabled") is False else "")
    unit = Decimal(str(rate))
    daily = f"${count * unit:,.2f}/day at 12 noon ET" if state.get("schedule_enabled") is not False else "$0.00/day automatically · auto pull off"
    return f"Estimated full pull: ${count * unit:,.4f} · {count} requests × ${unit:,.4f} · {daily}"


def _pull_cost_controls(store, state: dict) -> None:
    with st.expander("Plaid pull cost"):
        st.caption(_pull_cost_summary(state))
        st.caption("One Balance request per linked connection, including excluded accounts. Enter your actual rate from Plaid billing; use zero only if your plan is free.")
        rate = (state.get("pricing") or {}).get("balance_request_usd")
        valid = not isinstance(rate, bool) and isinstance(rate, (int, float)) and math.isfinite(rate) and rate >= 0
        with st.form("networth_pull_cost_form", border=False):
            price_col, save_col = st.columns([2, 1], vertical_alignment="bottom")
            price = price_col.number_input("Balance request rate (USD)", min_value=0.0,
                                          value=float(rate) if valid else None, step=0.01,
                                          format="%.4f", placeholder="Your Plaid price per request")
            if save_col.form_submit_button("SAVE RATE", width="stretch"):
                def save(latest):
                    latest.setdefault("pricing", {})["balance_request_usd"] = price
                store.update_state(save)
                st.rerun()
        st.caption("Estimate covers Balance calls only. Manual pulls and retries can add requests; Transactions, Investments and Liabilities subscriptions are separate. [Plaid billing](https://plaid.com/docs/account/billing/)")


def _save_email_settings(store, raw, scheduled, schedule) -> dict:
    recipients = parse_recipients(raw)
    if scheduled and not recipients:
        raise NetworthError("Add at least one recipient before enabling scheduled emails.")
    desired = normalize_email_schedule(schedule)
    desired.pop("active_from", None)
    activated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    def save(latest):
        previous = latest.get("email_settings") or {}
        try:
            old_schedule = normalize_email_schedule(previous.get("schedule"))
        except NetworthError:
            old_schedule = {}
        old_activation = old_schedule.pop("active_from", None)
        saved_schedule = dict(desired)
        if desired["mode"] != "after_pull":
            changed = desired != old_schedule or not old_activation or (scheduled and not previous.get("scheduled_enabled"))
            saved_schedule["active_from"] = activated_at if changed else old_activation
        settings = {**previous, "recipients": recipients, "scheduled_enabled": scheduled}
        if desired["mode"] != "after_pull" or "schedule" in previous:
            settings["schedule"] = saved_schedule
        latest["email_settings"] = settings

    return store.update_state(save)


def _email_controls(store, state: dict) -> None:
    with st.expander("Email balance sheet"):
        settings = state.get("email_settings") or {}
        recipients = settings.get("recipients") or []
        try:
            config = EmailConfig.from_runtime()
        except NetworthError as exc:
            config = None
            st.warning(str(exc))
        if config is None:
            st.info("Save recipients below. The sender needs to be configured before email delivery is available.")
        else:
            st.caption("Sender: " + config.from_email)
        try:
            saved_schedule = normalize_email_schedule(settings.get("schedule"))
        except NetworthError as exc:
            saved_schedule = {"mode": "after_pull"}
            st.warning(str(exc))
        modes = {"After scheduled balance pull": "after_pull", "Once": "once",
                 "Every N days": "interval", "Selected weekdays": "weekly"}
        weekdays = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
        local_now = datetime.now(SCHEDULE_TIMEZONE)
        default_start = local_now.replace(hour=12, minute=0, second=0, microsecond=0)
        if default_start <= local_now:
            default_start += timedelta(days=1)
        defaults = {
            "networth_email_recipients": "\n".join(recipients),
            "networth_email_enabled": bool(settings.get("scheduled_enabled")),
            "networth_email_mode": next(label for label, mode in modes.items() if mode == saved_schedule["mode"]),
            "networth_email_start_date": datetime.fromisoformat(saved_schedule["start_date"]).date() if saved_schedule.get("start_date") else default_start.date(),
            "networth_email_time": datetime.strptime(saved_schedule["time"], "%H:%M").time() if saved_schedule.get("time") else default_start.time().replace(tzinfo=None),
            "networth_email_interval": saved_schedule.get("interval_days", 1),
            "networth_email_weekdays": [weekdays[day] for day in saved_schedule.get("weekdays", range(7))],
        }
        revision = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
        changed = st.session_state.get("_networth_email_settings_revision") != revision
        for key, value in defaults.items():
            if changed or key not in st.session_state:
                st.session_state[key] = value
        st.session_state["_networth_email_settings_revision"] = revision
        raw = st.text_area("Recipients", key="networth_email_recipients", height=88,
                           placeholder="One email address per line; commas also work")
        enable_col, mode_col = st.columns([1, 2], vertical_alignment="bottom")
        scheduled = enable_col.checkbox("Automatic email delivery", key="networth_email_enabled")
        mode = modes[mode_col.selectbox("Email delivery", list(modes), key="networth_email_mode")]
        schedule = {"mode": mode}
        if mode != "after_pull":
            date_col, time_col = st.columns(2, vertical_alignment="bottom")
            start = date_col.date_input("Start date (ET)", key="networth_email_start_date")
            clock = time_col.time_input("Send time (ET)", key="networth_email_time", step=60)
            schedule.update(start_date=start.isoformat() if start else "", time=clock.strftime("%H:%M") if clock else "")
            if mode == "interval":
                schedule["interval_days"] = st.number_input("Days between emails", min_value=1, max_value=365,
                                                           step=1, key="networth_email_interval")
            elif mode == "weekly":
                days = st.multiselect("Days of week", weekdays, key="networth_email_weekdays")
                schedule["weekdays"] = [weekdays.index(day) for day in days]
        if st.button("SAVE EMAIL SETTINGS"):
            try:
                _save_email_settings(store, raw, scheduled, schedule)
                st.session_state["_networth_email_settings_saved"] = True
                st.rerun()
            except NetworthError as exc:
                st.warning(str(exc))
        if st.session_state.pop("_networth_email_settings_saved", False):
            st.success("Email settings saved.")
        if not settings.get("scheduled_enabled"):
            st.caption("Automatic email delivery is off.")
        elif saved_schedule["mode"] == "after_pull":
            st.caption("After-pull emails are paused while automatic balance pulls are off." if state.get("schedule_enabled") is False
                       else "Email follows a successful scheduled balance pull.")
        else:
            upcoming = next_email_send(settings)
            st.caption("Next email (ET): " + upcoming.astimezone(SCHEDULE_TIMEZONE).strftime("%b %d, %Y %I:%M %p %Z")
                       if upcoming else "No future email is scheduled for these saved settings.")
        st.caption("Custom emails use the latest saved balances without a new Plaid pull. Delivery checks run about every 10 minutes; GitHub may delay them.")
        st.caption("Sends the saved balance sheet, with currencies kept separate and stale or incomplete balances labeled. Sending does not request new Plaid balances.")
        if settings.get("scheduled_enabled") and config is None:
            st.warning("Scheduled email delivery needs sender configuration in both Streamlit and GitHub Actions.")
        if st.button("SEND SNAPSHOT", key="networth_email_send", disabled=config is None or not recipients or not state.get("accounts")):
            request_id = st.session_state.setdefault("_networth_email_send_id", uuid.uuid4().hex)
            st.session_state.pop("networth_email_new_confirm_" + request_id, None)
            try:
                with st.spinner("Sending balance sheet…"):
                    result = send_email_snapshot(store, config, manual_id=request_id,
                                                 expected_recipients=recipients)
                if result.get("status") in ("sent", "already_sent"):
                    st.session_state.pop("_networth_email_send_id", None)
                    st.session_state.pop("_networth_email_retry_review", None)
                    st.success("Email accepted for " + str(result.get("count", len(recipients))) + " recipient(s).")
                elif result.get("status") == "unconfirmed":
                    st.session_state["_networth_email_retry_review"] = True
                    st.warning("Email submission is unconfirmed. Check sent mail before trying a new send.")
                elif result.get("status") == "in_progress":
                    st.session_state.pop("_networth_email_retry_review", None)
                    st.info("Email delivery is already in progress. Retry the same delivery after it finishes.")
                else:
                    st.session_state["_networth_email_retry_review"] = True
                    st.warning("Email was not sent. Check the sender and saved recipients.")
            except NetworthError as exc:
                st.session_state["_networth_email_retry_review"] = True
                st.warning(str(exc))
        pending_id = st.session_state.get("_networth_email_send_id")
        if pending_id and st.session_state.get("_networth_email_retry_review"):
            st.caption("Retrying SEND SNAPSHOT keeps the previous delivery request. A new email may send another copy; check delivery status first.")
            checked = st.checkbox("I checked delivery status and want to start a new email",
                                  key="networth_email_new_confirm_" + pending_id)
            if st.button("START NEW EMAIL", key="networth_email_new", disabled=not checked):
                st.session_state.pop("_networth_email_send_id", None)
                st.session_state.pop("_networth_email_retry_review", None)
                st.rerun()


def _render_networth_content() -> None:
    try:
        plaid_config = PlaidConfig.from_runtime()
        store_config = StoreConfig.from_runtime()
        if plaid_config is None or store_config is None:
            _render_statement([], {}, key="networth_current")
            with st.expander("Connect Plaid"):
                _setup()
            return
        client = PlaidClient(plaid_config)
        store = GitHubNetworthStore(store_config)
        cache = st.session_state.setdefault("_networth_verified_balances", {})
        cache_key = (getattr(store_config, "repository", ""), getattr(store_config, "branch", ""),
                     store.scope, plaid_config.environment)
        readonly = False
        try:
            state = store.read_state()
        except Exception:
            if cache_key not in cache:
                raise
            state = deepcopy(cache[cache_key])
            readonly = True
        if state.get("plaid_environment") and state["plaid_environment"] != plaid_config.environment:
            raise NetworthError("Plaid environment differs from the saved ledger. Restore the original environment or use a separate ledger_id.")
        if readonly:
            st.warning("Saved storage is unavailable. Showing the last verified balances from this browser session in read-only mode; reload when storage recovers.")
            st.caption("Last saved attempt: " + _timestamp(state.get("last_sync")) + " // Most recent account balance update: " + _timestamp(_latest_account_update(state)))
            _render_statement(account_rows(state), state.get("preferences", {}), key="networth_current")
            return
        cache[cache_key] = _readonly_snapshot(state)
        syncing = _sync_active(state)
        status_col, sync_col, reload_col = st.columns([6, 1, 1], gap="small", vertical_alignment="center")
        status_col.caption("PLAID " + plaid_config.environment.upper() + " // Last attempt: " + _timestamp(state.get("last_sync")))
        with status_col:
            _schedule_controls(store, state)
        status_col.caption(_pull_cost_summary(state))
        if syncing:
            status_col.caption("Syncing balances · updates appear automatically")
        if reload_col.button("RELOAD", key="networth_reload", width="stretch", help="Reload saved settings and balances without another Plaid pull"):
            st.rerun()
        if sync_col.button("SYNCING" if syncing else "SYNC NOW", disabled=not state.get("items") or syncing, width="stretch", key="networth_sync"):
            try:
                with st.spinner("Pulling linked account balances…"):
                    updated = sync_networth(store, client)
                cache[cache_key] = _readonly_snapshot(updated)
            except NetworthError as exc:
                if str(exc) == "NETWORTH_SYNC_IN_PROGRESS":
                    st.info("A balance sync is already running. Your saved balances remain visible; reload shortly.")
                elif str(exc) in ("NETWORTH_SYNC_LEASE_EXPIRED", "NETWORTH_SYNC_LEASE_LOST"):
                    st.warning("This sync ended before it could save. Your saved balances remain visible; reload and retry shortly.")
                else:
                    st.warning("Balance sync could not finish. Showing the last saved balances. " + str(exc))
            except Exception:
                st.warning("Balance sync could not finish. Showing the last saved balances; retry shortly.")
            else:
                st.rerun()
        _refresh_errors(store, client, state)
        if state.get("last_errors") or state.get("last_capture_complete") is False:
            status_col.caption("Most recent account balance update: " + _timestamp(_latest_account_update(state)) + "; some accounts may be older.")
        _render_statement(account_rows(state), state.get("preferences", {}), key="networth_current")
        _bucket_editor(store, state, cache_key=cache_key)
        with st.expander("Account nicknames & connections"):
            st.caption("Account settings are saved automatically after verified changes. All linked accounts sync, including excluded accounts.")
            connection_types = {
                "Bank / credit accounts": ("transactions",),
                "Investment accounts": ("investments",),
                "Loans / liabilities": ("liabilities",),
                "Configured Plaid products": plaid_config.products,
            }
            type_col, link_col, reload_col = st.columns([2, 1, 1], gap="small", vertical_alignment="bottom")
            connection_type = type_col.selectbox("Connection type", list(connection_types), key="networth_connection_type",
                                           help="Choose a product enabled for your Plaid production application and supported by the institution.")
            if link_col.button("CONNECT PLAID"):
                _start_link(store, client, products=connection_types[connection_type])
                st.rerun()
            if reload_col.button("RELOAD BALANCES"):
                st.rerun()
            if state.get("pending_links"):
                _pending_link_controls(store, state)
            _classification_editor(store, state, cache_key=cache_key)
            _connections(store, client, state)
            if state.get("last_scheduled_at"):
                st.caption("Last verified scheduled capture: " + _timestamp(state["last_scheduled_at"]))
            else:
                st.info("Scheduled syncing is not yet verified. Configure matching GitHub Actions secrets and verify the first scheduled run.")
        with st.expander("Daily history & CSV"):
            _daily_sheet(store, state)
        _email_controls(store, state)
        _pull_cost_controls(store, state)
        _pending_links(store, client, _refresh_revision(state), cache_key)
    except NetworthError as exc:
        st.error(str(exc))
    except Exception:
        st.error("Networth could not load. Check the dedicated Plaid/storage configuration and retry.")


def render_networth() -> None:
    with st.container(key="networth_workspace", gap="small"):
        st.html('''<style>
.st-key-networth_workspace [data-testid="stVerticalBlock"]{gap:4px!important}
.st-key-networth_workspace [data-testid="stCaptionContainer"]{margin:0!important}
.st-key-networth_workspace [data-testid="stCaptionContainer"] p{font-size:12px!important;line-height:1.25!important;margin:0!important}
.st-key-networth_workspace [data-testid="stButton"] button,
.st-key-networth_workspace [data-testid="stFormSubmitButton"] button,
.st-key-networth_workspace [data-testid="stDownloadButton"] button,
.st-key-networth_workspace [data-testid="stLinkButton"] a{min-height:30px!important;height:30px!important;padding:0 9px!important;white-space:nowrap!important}
.st-key-networth_workspace [data-testid="stButton"] button,
.st-key-networth_workspace [data-testid="stFormSubmitButton"] button,
.st-key-networth_workspace [data-testid="stDownloadButton"] button,
.st-key-networth_workspace [data-testid="stLinkButton"] a{display:inline-flex!important;align-items:center!important;justify-content:center!important;text-align:center!important}
.st-key-networth_workspace [data-testid="stButton"] button [data-testid="stMarkdownContainer"],
.st-key-networth_workspace [data-testid="stFormSubmitButton"] button [data-testid="stMarkdownContainer"],
.st-key-networth_workspace [data-testid="stDownloadButton"] button [data-testid="stMarkdownContainer"],
.st-key-networth_workspace [data-testid="stLinkButton"] a [data-testid="stMarkdownContainer"]{display:flex!important;align-items:center!important;justify-content:center!important}
.st-key-networth_workspace [data-testid="stButton"] button p,
.st-key-networth_workspace [data-testid="stFormSubmitButton"] button p,
.st-key-networth_workspace [data-testid="stDownloadButton"] button p,
.st-key-networth_workspace [data-testid="stLinkButton"] a p{display:block!important;font-size:12px!important;line-height:1.1!important;margin:0!important;text-align:center!important;white-space:nowrap!important}
.st-key-networth_workspace [data-testid="stExpander"] summary{min-height:30px!important;padding:4px 8px!important}
.st-key-networth_workspace [data-testid="stExpander"] summary p{font-size:13px!important}
.st-key-networth_workspace .networth-statement{font-size:14px}
.st-key-networth_workspace .networth-statement th,.st-key-networth_workspace .networth-statement td{padding:3px 7px}
.st-key-networth_workspace .networth-statement .nw-section th{padding-top:7px}
.st-key-networth_workspace .networth-statement .nw-equity td{padding-top:5px;padding-bottom:5px}
.nw-balance-check{display:flex;align-items:center;gap:6px;font:11px/1.3 "Courier New",monospace;color:#b87621;padding:2px 0}
.nw-check-balanced{color:#49c587}.nw-check-unbalanced{color:#ff4848;font-weight:700}
.nw-check-dot{height:6px;width:6px;border-radius:50%;background:currentColor;flex:none}
.nw-check-unbalanced .nw-check-dot{animation:nw-check-pulse .9s ease-in-out 3}
@keyframes nw-check-pulse{50%{opacity:.25;box-shadow:0 0 5px #ff3030}}
@media(prefers-reduced-motion:reduce){.nw-check-unbalanced .nw-check-dot{animation:none}}
@media(max-width:600px){.st-key-networth_workspace .networth-statement{font-size:12px}.st-key-networth_workspace .networth-statement th,.st-key-networth_workspace .networth-statement td{padding:3px}}
</style>''')
        _render_networth_content()
