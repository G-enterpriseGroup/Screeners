"""Owner-controlled ChatGPT inbox inside the native Terminal Bridge."""

from __future__ import annotations

import copy
import re
import time
import uuid

import streamlit as st

from src.bridge_inbox import DEFAULT_BASE_URL, InboxError, configured_inbox, resolve_requested_account
from src.bridge_tickets import ticket_fingerprint


def prepare_bridge_deep_link() -> None:
    """Route an opaque draft reference only after the terminal access gate."""
    draft_id = str(st.query_params.get("bridge_draft", "") or "")
    if re.fullmatch(r"t8_[a-f0-9]{64}", draft_id) and st.session_state.get("bridge_deep_link_seen") != draft_id:
        st.session_state["bridge_deep_link_seen"] = draft_id
        st.session_state["bridge_inbox_requested"] = draft_id
        st.session_state["_terminal_requested_tab"] = "BRIDGE"


def account_selection_name(account: dict) -> str:
    name = str(account.get("accountDesc") or account.get("accountName") or account.get("accountType") or "E*TRADE")
    return name + " • " + str(account.get("accountId") or "")[-4:]


def apply_inbox_import(accounts: dict) -> None:
    """Apply fragment events before account/editor widgets are instantiated."""
    pending = st.session_state.pop("bridge_inbox_pending", None)
    if not pending:
        return
    try:
        draft = pending["draft"]
        account_key = resolve_requested_account(draft.get("requested_account"), list(accounts.values()))
        if not account_key:
            raise InboxError("Choose an exact available account in ChatGPT and send a new ticket.")
        st.session_state["bridge_accounts"] = [account_key]
        st.session_state["bridge_accounts_memory"] = [account_key]
        st.session_state["bridge_incoming_ticket"] = {"ticket": copy.deepcopy(draft["ticket"]), "source": "ChatGPT MCP // " + draft["id"]}
        st.session_state["bridge_inbox_context"] = {**pending, "account_key": account_key,
            "account_selection_name": account_selection_name(accounts[account_key]), "consumed": False}
    except (InboxError, KeyError, TypeError) as exc:
        st.error(str(exc))


def _client():
    try:
        return configured_inbox()
    except InboxError as exc:
        st.error(str(exc))
        return None


@st.fragment(run_every="15s")
def render_inbox(accounts: dict, live: bool, expires_at: float | None) -> None:
    """Poll only ticket metadata; neither polling nor importing calls E*TRADE."""
    st.caption("CHATGPT → E*TRADE BRIDGE MCP → TERMINAL 8")
    inbox = _client()
    if inbox is None:
        st.info("Connect the private MCP inbox once in Terminal's [bridge_inbox] settings. Your existing E*TRADE connection stays in Terminal.")
        st.link_button("SET UP CHATGPT INBOX", DEFAULT_BASE_URL + "/terminal")
        return
    session_id = st.session_state.setdefault("bridge_inbox_session", "t8_" + uuid.uuid4().hex)
    refresh = st.button("REFRESH CHATGPT INBOX", key="bridge_inbox_refresh")
    now = time.time()
    if refresh or now - st.session_state.get("bridge_inbox_polled", 0) >= 14:
        st.session_state["bridge_inbox_polled"] = now
        try:
            connected = bool(live and (expires_at is None or now < expires_at))
            summaries = [{"selection_name": account_selection_name(a),
                "account_name": str(a.get("accountDesc") or a.get("accountName") or a.get("accountType") or "E*TRADE"),
                "last4": str(a.get("accountId") or "")[-4:], "status": str(a.get("accountStatus") or "ACTIVE")}
                for a in accounts.values() if re.fullmatch(r"\d{4}", str(a.get("accountId") or "")[-4:])]
            inbox.heartbeat(connected=connected, expires_at=expires_at, accounts=summaries if connected else [], client_session_id=session_id)
            page = inbox.list_drafts()
            requested = st.session_state.get("bridge_inbox_requested")
            if requested and not any(d["id"] == requested for d in page["drafts"]):
                page["drafts"].insert(0, inbox.get_draft(requested, allow_expired=True))
            st.session_state["bridge_inbox_page"] = page
            st.session_state.pop("bridge_inbox_error", None)
        except InboxError as exc:
            st.session_state["bridge_inbox_error"] = str(exc)
    if st.session_state.get("bridge_inbox_error"):
        st.warning(st.session_state["bridge_inbox_error"])
        return
    page = st.session_state.get("bridge_inbox_page", {})
    drafts = page.get("drafts", [])
    if not drafts:
        st.caption("Inbox ready. Ask ChatGPT to send an exact ticket to Terminal 8 using ETrade Bridge.")
    for draft in drafts:
        st.caption(draft["ticket"]["symbol"] + " // " + draft["state"] + " // " + str(draft.get("requested_account") or "Default account ending 5474"))
        with st.expander("Exact ChatGPT ticket • " + draft["id"][-10:]):
            st.json(draft["ticket"])
        can_import = live and bool(accounts) and not draft.get("expired") and draft["state"] in {"QUEUED", "CLAIMED", "IMPORTED", "PREVIEWED"}
        if st.button("IMPORT INTO BRIDGE", key="bridge_inbox_import_" + draft["id"], disabled=not can_import):
            try:
                if not resolve_requested_account(draft.get("requested_account"), list(accounts.values())):
                    raise InboxError("Default account ending 5474 is unavailable; send an explicitly named account.")
                claim = inbox.claim(draft["id"], draft["revision"], session_id)
                imported = inbox.update(draft["id"], claim["draft"]["revision"], session_id, claim["lease_token"], "import") if claim["draft"]["state"] == "CLAIMED" else claim
                st.session_state["bridge_inbox_pending"] = {"draft": imported["draft"], "lease_token": claim["lease_token"], "client_session_id": session_id}
                st.session_state.pop("bridge_inbox_requested", None)
                st.session_state["bridge_inbox_polled"] = 0
                st.rerun()
            except InboxError as exc:
                st.error(str(exc))
    if page.get("next_cursor") and st.button("LOAD MORE CHATGPT TICKETS", key="bridge_inbox_more"):
        try:
            extra = inbox.list_drafts(cursor=page["next_cursor"])
            by_id = {d["id"]: d for d in drafts + extra["drafts"]}
            st.session_state["bridge_inbox_page"] = {**extra, "drafts": list(by_id.values())}
            st.rerun(scope="fragment")
        except InboxError as exc:
            st.error(str(exc))


def inbox_ticket_matches(ticket: dict | None, selected: list[str]) -> bool:
    context = st.session_state.get("bridge_inbox_context")
    if not context:
        return True
    if not ticket or selected != [context["account_key"]] or context.get("consumed"):
        return False
    return ticket_fingerprint(ticket, [], "") == ticket_fingerprint(context["draft"]["ticket"], [], "")


def acknowledge_preview(ticket: dict, selected: list[str], connection: str) -> None:
    """Publish only an exact accepted preview status, without broker secrets."""
    context = st.session_state.get("bridge_inbox_context")
    if not context or not inbox_ticket_matches(ticket, selected):
        return
    bundle = st.session_state.get("bridge_preview_bundle")
    if (not bundle or bundle.get("inbox_acknowledged")
            or bundle.get("fingerprint") != ticket_fingerprint(ticket, selected, connection)
            or not 0 <= time.time() - bundle["previewed_at"] < 120):
        return
    inbox = _client()
    if inbox is None:
        return
    try:
        result = inbox.update(context["draft"]["id"], context["draft"]["revision"], context["client_session_id"], context["lease_token"], "previewed",
                              account_selection_name=context["account_selection_name"])
        context["draft"] = result["draft"]
        bundle["inbox_acknowledged"] = True
    except InboxError as exc:
        st.error(str(exc))


def render_inbox_send(client, ticket, selected, connection, live, expires_at, touch_session) -> None:
    context = st.session_state.get("bridge_inbox_context")
    if not context:
        return
    receipt = context.get("receipt")
    if receipt:
        st.warning("BROKER RESULT // " + receipt["status"] + (" // ORDER " + str(receipt.get("order_id")) if receipt.get("order_id") else "") + ". Check pending/open orders before taking any further action.")
        return
    exact = inbox_ticket_matches(ticket, selected)
    if not exact:
        st.warning("ChatGPT ticket or account changed. Reimport the exact ticket to continue its review.")
        return
    from src.bridge_execution import BridgeExecutionError, submit_imported_draft
    bundle = st.session_state.get("bridge_preview_bundle")
    current = bool(bundle and bundle.get("inbox_acknowledged") and bundle.get("fingerprint") == ticket_fingerprint(ticket, selected, connection)
                   and 0 <= time.time() - bundle["previewed_at"] < 120 and not context.get("consumed"))
    confirmation_key = "bridge_inbox_confirm_" + str((bundle or {}).get("previewed_at", "none"))
    confirmed = st.checkbox("I reviewed this exact ticket, account, broker fees and warnings. Submit this live order once.", key=confirmation_key, disabled=not current)
    if st.button("SEND LIVE ORDER THROUGH TERMINAL", key="bridge_inbox_send", type="primary", disabled=not (live and current and confirmed)):
        inbox = _client()
        if inbox is None:
            return
        try:
            context["receipt"] = submit_imported_draft(inbox=inbox, client=client, ctx=context,
                ticket=ticket, account_key=selected[0], account_selection_name=context["account_selection_name"],
                connection_id=connection, preview_bundle=bundle,
                confirmed=confirmed, expires_at=expires_at)
            touch_session()
            st.session_state.pop("bridge_preview_bundle", None)
            st.session_state.pop("bridge_order_pages", None)
            st.rerun()
        except (InboxError, BridgeExecutionError, ValueError) as exc:
            st.error(str(exc))
