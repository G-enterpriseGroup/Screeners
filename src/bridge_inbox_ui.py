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
        st.session_state.pop("bridge_preview_bundle", None)
        st.session_state["bridge_manual_tools_open"] = False
        st.session_state["bridge_inbox_context"] = {**pending, "account_key": account_key,
            "account_selection_name": account_selection_name(accounts[account_key]), "consumed": False}
        if pending.get("preview_requested"):
            st.session_state["bridge_inbox_preview_request"] = (draft["id"], draft["revision"])
    except (InboxError, KeyError, TypeError) as exc:
        st.error(str(exc))


def close_inbox_review() -> None:
    for key in ("bridge_inbox_context", "bridge_preview_bundle", "bridge_inbox_preview_request"):
        st.session_state.pop(key, None)
    memory = st.session_state.get("bridge_manual_ticket_memory")
    if memory:
        st.session_state["bridge_manual_restore"] = copy.deepcopy(memory)


def _price(value) -> str:
    return "$" + f"{float(value):,.4f}".rstrip("0").rstrip(".")


def _trade_terms(ticket: dict) -> str:
    kind = {"LIMIT": "Limit", "NET_DEBIT": "Net debit", "NET_CREDIT": "Net credit", "NET_EVEN": "Net even"}[ticket["price_type"]]
    return kind + " " + _price(ticket["limit_price"]) + " · " + ("GTC 60" if ticket["order_term"] == "GOOD_UNTIL_CANCEL" else "Day")


def render_trade_details(ticket: dict, account: str, *, compact: bool = False) -> None:
    """Show the immutable incoming order, without exposing editing controls."""
    st.markdown("**" + ticket["symbol"] + "**")
    st.caption(account)
    actions = {"BUY": "Buy", "SELL": "Sell", "SELL_SHORT": "Sell short", "BUY_TO_COVER": "Buy to cover",
               "BUY_OPEN": "Buy to open", "SELL_OPEN": "Sell to open", "BUY_CLOSE": "Buy to close", "SELL_CLOSE": "Sell to close"}
    if ticket["legs"][0]["security_type"] == "EQ":
        leg = ticket["legs"][0]
        st.write(f'{actions[leg["action"]]} {leg["quantity"]:,} shares · {_trade_terms(ticket)}')
    elif compact:
        st.write(f'{len(ticket["legs"])} option legs · {_trade_terms(ticket)}')
    else:
        st.table([{"Action": actions[leg["action"]], "Contracts": leg["quantity"],
                   "Expiration": leg["expiration"], "Type": leg["option_type"], "Strike": _price(leg["strike"])}
                  for leg in ticket["legs"]])
        st.write(_trade_terms(ticket))


def _client():
    try:
        return configured_inbox()
    except InboxError as exc:
        st.error(str(exc))
        return None


@st.fragment(run_every="15s")
def render_inbox(accounts: dict, live: bool, expires_at: float | None) -> None:
    """Poll only ticket metadata; neither polling nor importing calls E*TRADE."""
    heading, refresh_column = st.columns([4, 1])
    heading.caption("TRADES FROM CHATGPT")
    inbox = _client()
    if inbox is None:
        st.info("Connect the ChatGPT inbox to receive trades here.")
        st.link_button("SET UP CHATGPT INBOX", DEFAULT_BASE_URL + "/terminal")
        return
    session_id = st.session_state.setdefault("bridge_inbox_session", "t8_" + uuid.uuid4().hex)
    refresh = refresh_column.button("REFRESH", key="bridge_inbox_refresh", width="stretch")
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
    context = st.session_state.get("bridge_inbox_context")
    if not drafts and not context:
        st.info("Send a trade in ChatGPT using ETrade Bridge. It will appear here automatically for your review.")
    for draft in drafts:
        if context and draft["id"] == context["draft"]["id"]:
            continue
        can_import = live and bool(accounts) and not draft.get("expired") and draft["state"] in {"QUEUED", "CLAIMED", "IMPORTED", "PREVIEWED"}
        with st.container(border=True):
            details, action = st.columns([4, 1])
            with details:
                render_trade_details(draft["ticket"], str(draft.get("requested_account") or "Default account ending 5474"), compact=True)
                if draft["ticket"].get("research_only"):
                    st.caption("Research/test ticket · submission disabled")
                if draft.get("expired"):
                    st.warning("This ticket expired. Send a fresh ticket from ChatGPT.")
                elif draft["state"] in {"UNKNOWN", "SUBMITTING"}:
                    st.warning("Submission outcome needs checking in E*TRADE orders. Do not resubmit this ticket.")
            review = action.button("REVIEW TRADE", key="bridge_inbox_import_" + draft["id"], disabled=not can_import, width="stretch")
        if review:
            try:
                if not resolve_requested_account(draft.get("requested_account"), list(accounts.values())):
                    raise InboxError("Default account ending 5474 is unavailable; send an explicitly named account.")
                claim = inbox.claim(draft["id"], draft["revision"], session_id)
                imported = inbox.update(draft["id"], claim["draft"]["revision"], session_id, claim["lease_token"], "import") if claim["draft"]["state"] == "CLAIMED" else claim
                st.session_state["bridge_inbox_pending"] = {"draft": imported["draft"], "lease_token": claim["lease_token"], "client_session_id": session_id,
                    "preview_requested": not imported["draft"]["ticket"].get("research_only")}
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
    receipt = context.get("receipt") or context.get("submission_receipt")
    if receipt:
        message = receipt["status"] + (" · Order " + str(receipt.get("order_id")) if receipt.get("order_id") else "")
        if receipt["status"] == "SUBMITTED":
            st.success("Submitted to E*TRADE · " + message + ". Execution is not confirmed.")
        else:
            st.warning(message + ". Check E*TRADE orders before taking further action.")
        if receipt.get("report_error"):
            st.warning(receipt["report_error"])
        return
    exact = inbox_ticket_matches(ticket, selected)
    if not exact:
        st.warning("ChatGPT ticket or account changed. Reimport the exact ticket to continue its review.")
        return
    from src.bridge_execution import BridgeExecutionError, submit_imported_draft
    bundle = st.session_state.get("bridge_preview_bundle")
    current = bool(bundle and bundle.get("inbox_acknowledged") and bundle.get("fingerprint") == ticket_fingerprint(ticket, selected, connection)
                   and 0 <= time.time() - bundle["previewed_at"] < 120 and not context.get("consumed"))
    if not current or ticket.get("research_only"):
        return
    confirmation_key = "bridge_inbox_confirm_" + str((bundle or {}).get("previewed_at", "none"))
    confirmed = st.checkbox("I reviewed this trade, account, fees and warnings.", key=confirmation_key, disabled=not live)
    if st.button("APPROVE & SUBMIT TRADE", key="bridge_inbox_send", type="primary", width="stretch", disabled=not (live and current and confirmed)):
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
