"""Terminal-native E*TRADE Bridge: shared login, drafts, previews and orders.

Importing, editing, saving, and refreshing never submit an order. An imported
ChatGPT ticket has a separate exact-preview and explicit live-send review.
"""

from __future__ import annotations

import copy
import json
import math
import time
from datetime import datetime
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import pandas as pd
import streamlit as st

from src.bridge_tickets import (
    build_bridge_preview_payload,
    normalize_ticket,
    parse_ticket,
    ticket_fingerprint,
    ticket_risk,
)
from src.etrade_client import _as_list, _find_key
from src.option_book import preview_details
from src.bridge_inbox_ui import (
    acknowledge_preview, apply_inbox_import, inbox_ticket_matches,
    close_inbox_review, render_inbox, render_inbox_send, render_trade_details,
)


PREVIEW_MAX_AGE = 120
def _money(value: Any) -> str:
    try:
        number = float(value)
        return f"${number:,.2f}" if math.isfinite(number) else "—"
    except (TypeError, ValueError):
        return "—"


def _risk_money(value: Any) -> str:
    return "Unbounded" if isinstance(value, (int, float)) and math.isinf(value) else _money(value)


def _account_label(account: dict[str, Any]) -> str:
    suffix = str(account.get("accountId") or "")[-4:]
    name = str(account.get("accountDesc") or account.get("accountName") or account.get("accountType") or "E*TRADE")
    return name + (f" • {suffix}" if suffix else "")


def _active_accounts(accounts: Any) -> list[dict[str, Any]]:
    return [item for item in (accounts or []) if isinstance(item, dict)
            and item.get("accountIdKey")
            and str(item.get("accountStatus") or "ACTIVE").upper() == "ACTIVE"]


def _stage_ticket(ticket: dict[str, Any], source: str) -> None:
    ticket = normalize_ticket(ticket)
    st.session_state["bridge_base_ticket"] = copy.deepcopy(ticket)
    st.session_state["bridge_ticket_source"] = source
    st.session_state["bridge_editor_generation"] = st.session_state.get("bridge_editor_generation", 0) + 1
    st.session_state["bridge_kind"] = "STOCK" if ticket["legs"][0]["security_type"] == "EQ" else "OPTIONS"
    st.session_state["bridge_symbol"] = ticket["symbol"]
    st.session_state["bridge_limit"] = float(ticket["limit_price"])
    st.session_state["bridge_duration"] = ticket["order_term"]
    st.session_state["bridge_price_type"] = ticket["price_type"]
    st.session_state["bridge_stock_action"] = ticket["legs"][0]["action"] if st.session_state["bridge_kind"] == "STOCK" else "BUY"
    st.session_state["bridge_stock_quantity"] = int(ticket["legs"][0]["quantity"])
    st.session_state.pop("bridge_preview_bundle", None)


def _ticket_editor() -> dict[str, Any] | None:
    def new_ticket() -> None:
        for key in ("bridge_base_ticket", "bridge_ticket_source", "bridge_preview_bundle"):
            st.session_state.pop(key, None)
        st.session_state.pop("bridge_inbox_context", None)
        st.session_state.update({
            "bridge_quick_paste": "", "bridge_symbol": "", "bridge_limit": 0.0,
            "bridge_kind": "STOCK", "bridge_stock_quantity": 1, "bridge_stock_action": "BUY",
            "bridge_duration": "GOOD_UNTIL_CANCEL", "bridge_price_type": "LIMIT",
        })
        st.session_state["bridge_editor_generation"] = st.session_state.get("bridge_editor_generation", 0) + 1

    incoming = st.session_state.pop("bridge_incoming_ticket", None)
    if isinstance(incoming, dict):
        try:
            _stage_ticket(incoming["ticket"], str(incoming.get("source") or "Scanner"))
        except (ValueError, KeyError, TypeError) as exc:
            st.error(f"Ticket import failed: {exc}")

    st.caption("QUICK PASTE // STOCK OR 1–4 OPTION LEGS")
    paste = st.text_area(
        "Paste a ticket", key="bridge_quick_paste", height=110,
        placeholder="BUY 100 AAPL @ 180\n\nOr: BUY_OPEN 1 AAPL 2027-01-15 CALL 200\nSELL_OPEN 1 AAPL 2027-01-15 CALL 210\nNET_DEBIT 3.50 GTC",
        label_visibility="collapsed",
    )
    load, clear, help_col = st.columns([1, 1, 3])
    if load.button("LOAD TICKET", key="bridge_load", width="stretch", disabled=not paste.strip()):
        try:
            _stage_ticket(parse_ticket(paste), "Quick paste")
        except (ValueError, TypeError, KeyError) as exc:
            st.error(f"Ticket import failed: {exc}")
    clear.button("NEW TICKET", key="bridge_new", width="stretch", on_click=new_ticket)
    with help_col.expander("Paste formats"):
        st.code("BUY 100 AAPL @ 180\n\nBUY_OPEN 1 AAPL 2027-01-15 CALL 200\nSELL_OPEN 1 AAPL 2027-01-15 CALL 210\nNET_DEBIT 3.50 GTC", language="text")
        st.caption("JSON tickets are accepted too. GTC is the default; add DAY for a day order. Use NEW TICKET to start a separate ticket.")

    base = st.session_state.get("bridge_base_ticket") or {}
    source = str(st.session_state.get("bridge_ticket_source") or "Manual ticket")
    st.caption("TICKET SOURCE // " + source)
    symbol_col, kind_col, duration_col = st.columns([1.2, 1, 1.2])
    symbol = symbol_col.text_input("Ticker", key="bridge_symbol").strip().upper()
    kind = kind_col.selectbox("Ticket", ["STOCK", "OPTIONS"], key="bridge_kind")
    duration = duration_col.selectbox("Duration", ["GOOD_UNTIL_CANCEL", "GOOD_FOR_DAY"],
                                      key="bridge_duration", format_func=lambda value: "GTC 60" if value == "GOOD_UNTIL_CANCEL" else "DAY")
    if kind == "STOCK":
        action_col, quantity_col, limit_col = st.columns([1, 1, 1])
        action = action_col.selectbox("Action", ["BUY", "SELL", "SELL_SHORT", "BUY_TO_COVER"], key="bridge_stock_action")
        quantity = quantity_col.number_input("Shares", min_value=1, max_value=10000, step=1, key="bridge_stock_quantity")
        limit = limit_col.number_input("Limit price", min_value=0.0, step=0.01, format="%.4f", key="bridge_limit")
        legs = [{"security_type": "EQ", "symbol": symbol, "action": action, "quantity": quantity}]
        price_type = "LIMIT"
    else:
        initial = [{"action": leg["action"], "quantity": leg["quantity"],
                    "expiration": leg.get("expiration", ""), "option_type": leg.get("option_type", "CALL"),
                    "strike": leg.get("strike", 0.0)}
                   for leg in base.get("legs", []) if leg.get("security_type") == "OPTN"]
        if not initial:
            initial = [{"action": "BUY_OPEN", "quantity": 1, "expiration": "", "option_type": "CALL", "strike": 0.0}]
        generation = str(st.session_state.get("bridge_editor_generation", 0))
        count_col, _ = st.columns([1, 4])
        count = count_col.number_input("Option legs", min_value=1, max_value=4,
                                       value=len(initial), step=1, key="bridge_leg_count_" + generation)
        legs = []
        for index in range(count):
            row = initial[index] if index < len(initial) else {
                "action": "BUY_OPEN", "quantity": 1, "expiration": "", "option_type": "CALL", "strike": 0.0,
            }
            key = f"bridge_leg_{generation}_{index}_"
            visibility = "visible" if index == 0 else "collapsed"
            action_col, quantity_col, expiry_col, type_col, strike_col = st.columns([1.3, .8, 1.5, 1, 1], gap="small")
            actions = ["BUY_OPEN", "SELL_OPEN", "BUY_CLOSE", "SELL_CLOSE"]
            action = action_col.selectbox(f"Action • leg {index + 1}", actions,
                index=actions.index(row["action"]), key=key + "action", label_visibility=visibility)
            quantity = quantity_col.number_input(f"Contracts • leg {index + 1}", min_value=1, max_value=10000,
                value=int(row["quantity"]), step=1, key=key + "quantity", label_visibility=visibility)
            expiration = expiry_col.text_input(f"Expiration • leg {index + 1}", value=row["expiration"],
                placeholder="YYYY-MM-DD", key=key + "expiration", label_visibility=visibility)
            option_type = type_col.selectbox(f"Type • leg {index + 1}", ["CALL", "PUT"],
                index=0 if row["option_type"] == "CALL" else 1, key=key + "option_type", label_visibility=visibility)
            strike = strike_col.number_input(f"Strike • leg {index + 1}", min_value=0.0,
                value=float(row["strike"]), step=0.01, format="%.4f", key=key + "strike", label_visibility=visibility)
            legs.append({"security_type": "OPTN", "symbol": symbol, "action": action, "quantity": quantity,
                         "expiration": expiration, "option_type": option_type, "strike": strike})
        side_col, limit_col = st.columns(2)
        sides = ["NET_DEBIT", "NET_CREDIT", "NET_EVEN"] if len(legs) > 1 else ["LIMIT"]
        if st.session_state.get("bridge_price_type") not in sides:
            st.session_state["bridge_price_type"] = sides[0]
        price_type = side_col.selectbox("Price type", sides, key="bridge_price_type")
        limit = limit_col.number_input("Limit per share of premium", min_value=0.0, step=0.01, format="%.4f", key="bridge_limit", disabled=price_type == "NET_EVEN")
        if price_type == "NET_EVEN":
            limit = 0.0
    raw = {"symbol": symbol, "legs": legs, "price_type": price_type, "limit_price": limit, "order_term": duration,
           "research_only": bool(base.get("research_only")), "source_status": str(base.get("source_status") or "")}
    try:
        return normalize_ticket(raw)
    except (ValueError, TypeError, KeyError) as exc:
        if symbol:
            st.info(str(exc))
        return None


def _preview_summary(response: dict[str, Any]) -> dict[str, Any]:
    details = preview_details(response)
    body = response.get("PreviewOrderResponse", response)
    body = body if isinstance(body, dict) else {}
    orders = [order for order in _as_list(body.get("Order")) if isinstance(order, dict)]

    def aggregate(*names):
        for name in names:
            if body.get(name) is not None:
                return body[name]
        values = [next((order[name] for name in names if order.get(name) is not None), None) for order in orders]
        if values and all(value is not None for value in values):
            try:
                total = sum(float(value) for value in values)
                return total if math.isfinite(total) else None
            except (TypeError, ValueError):
                pass
        return None

    # Instrument charges may be repeated or partial; only order/response totals
    # can be labeled as the broker's whole-ticket commission or fees.
    details["total_order_value"] = aggregate("totalOrderValue", "estimatedTotalAmount")
    details["estimated_commission"] = aggregate("totalCommission", "estimatedCommission")
    details["estimated_fees"] = aggregate("totalFees", "estimatedFees")
    messages = []

    def collect(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "Message":
                    messages.extend(_as_list(value))
                else:
                    collect(value)
        elif isinstance(node, list):
            for item in node:
                collect(item)

    collect(body)
    details["messages"] = list(dict.fromkeys(
        " // ".join(str(value) for value in (message.get("type"), message.get("code"), message.get("description") or message.get("message")) if value is not None and value != "")
        if isinstance(message, dict) else str(message) for message in messages
    ))
    details["has_error"] = any(isinstance(message, dict) and str(message.get("type") or "").upper() == "ERROR" for message in messages)
    return details


def _review_is_current(bundle: Any, fingerprint: str) -> bool:
    if not isinstance(bundle, dict):
        return False
    age = time.time() - float(bundle.get("previewed_at") or 0)
    return bundle.get("fingerprint") == fingerprint and 0 <= age < PREVIEW_MAX_AGE


def _render_preview(client: Any, ticket: dict[str, Any] | None, account_keys: list[str],
                    accounts: dict[str, dict[str, Any]], connection: str,
                    live: bool, touch_session: Callable[[], None], *,
                    compact: bool = False, requested: bool = False) -> None:
    fingerprint = ticket_fingerprint(ticket, account_keys, connection) if ticket else ""
    bundle = st.session_state.get("bridge_preview_bundle")
    if bundle and not _review_is_current(bundle, fingerprint):
        st.session_state.pop("bridge_preview_bundle", None)
        st.caption("Preview expired or the trade changed. Preview again before approval." if compact else
                   "PREVIEW CLEARED // Ticket, accounts or connection changed, or the two-minute review expired.")
    if ticket:
        risk = ticket_risk(ticket)
        if compact:
            st.caption(f'{risk["debit_credit"]} estimate {_money(risk.get("amount"))} · Modeled max loss {_risk_money(risk.get("max_loss"))} · Max profit {_risk_money(risk.get("max_profit"))}')
            with st.expander("Risk assumptions"):
                st.caption(str(risk.get("basis") or ""))
                for warning in risk.get("warnings") or []:
                    st.caption(str(warning))
        else:
            cash, loss, profit = st.columns(3)
            cash.metric(str(risk["debit_credit"]) + " • estimated", _money(risk.get("amount")))
            loss.metric("Max loss • modeled", _risk_money(risk.get("max_loss")))
            profit.metric("Max profit • modeled", _risk_money(risk.get("max_profit")))
            st.caption(str(risk.get("basis") or ""))
        if not compact:
            for warning in risk.get("warnings") or []:
                st.caption(str(warning))
        if ticket.get("research_only"):
            st.warning("Research/test ticket — broker preview and submission are disabled." if compact else
                       "RESEARCH TICKET // This scanner snapshot cannot be broker-previewed. Run a fresh live scan before sending a new ticket.")
    can_preview = live and bool(ticket) and bool(account_keys) and not (ticket or {}).get("research_only")
    can_preview = can_preview and inbox_ticket_matches(ticket, account_keys)
    def request_review_preview() -> None:
        context = st.session_state.get("bridge_inbox_context")
        if context and not context.get("consumed"):
            st.session_state["bridge_inbox_preview_request"] = (context["draft"]["id"], context["draft"]["revision"])

    clicked = False if compact else st.button("PREVIEW WITH E*TRADE", key="bridge_preview", type="primary", width="stretch", disabled=not can_preview)
    if (clicked or requested) and can_preview:
        st.session_state.pop("bridge_preview_bundle", None)
        previews = {}
        started_at = time.time()
        for account in account_keys:
            try:
                payload = build_bridge_preview_payload(ticket)
                response = client.preview_order(account, payload)
                touch_session()
                summary = _preview_summary(response)
                if not summary.get("preview_id") or summary["has_error"]:
                    raise ValueError("Broker rejected the preview: " + "; ".join(summary.get("messages") or ["No preview ID returned."]))
                previews[account] = {"summary": summary, "response": response, "payload": payload}
            except Exception as exc:
                st.error(_account_label(accounts[account]) + " // " + str(exc))
        if len(previews) == len(account_keys):
            st.session_state["bridge_preview_bundle"] = {"fingerprint": fingerprint, "previewed_at": started_at, "previews": previews}
            st.success("Broker preview ready for approval." if compact else "BROKER PREVIEW ACCEPTED // No order submitted.")
        elif previews:
            st.warning("Some accounts rejected this ticket. The combined review was cleared; correct the broker warning and preview again.")
    bundle = st.session_state.get("bridge_preview_bundle")
    if live and _review_is_current(bundle, fingerprint):
        for account, preview in bundle["previews"].items():
            summary = preview["summary"]
            stamp = datetime.fromtimestamp(bundle["previewed_at"]).astimezone().strftime("%H:%M:%S %Z")
            if compact:
                st.caption("Broker preview at " + stamp + " · valid for 2 minutes")
                st.write("Broker value " + _money(summary.get("total_order_value")) + " · Commission " + _money(summary.get("estimated_commission")) + " · Fees " + _money(summary.get("estimated_fees")))
            else:
                st.caption(_account_label(accounts[account]) + " // PREVIEW " + str(summary["preview_id"]) + " // " + stamp + " // REFRESH WITHIN 2 MIN")
                value, commission, fees = st.columns(3)
                value.metric("Broker order value", _money(summary.get("total_order_value")))
                commission.metric("Estimated commission", _money(summary.get("estimated_commission")))
                fees.metric("Estimated fees", _money(summary.get("estimated_fees")))
            for message in summary.get("messages") or []:
                st.warning(str(message))
            with st.expander("Broker preview details"):
                if compact:
                    st.button("REFRESH PREVIEW", key="bridge_preview", on_click=request_review_preview, disabled=not can_preview)
                st.json(preview["response"])
        if not compact:
            st.caption("Preview validates this exact ticket at the broker. It does not create an open order or confirm execution.")
    elif compact:
        st.button("PREVIEW TRADE", key="bridge_preview", on_click=request_review_preview, disabled=not can_preview, width="stretch")


def _order_page(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    response = _find_key(payload, "OrdersResponse")
    response = response if isinstance(response, dict) else payload
    orders = [item for item in _as_list(response.get("Order")) if isinstance(item, dict)]
    marker = str(response.get("marker") or "")
    if not marker and response.get("next"):
        marker = (parse_qs(urlparse(str(response["next"])).query).get("marker") or [""])[0]
    return orders, marker


def _order_rows(orders: list[dict[str, Any]], account_label: str) -> list[dict[str, Any]]:
    rows = []
    for order in orders:
        for detail in _as_list(order.get("OrderDetail") or order):
            if not isinstance(detail, dict):
                continue
            instruments = _as_list(detail.get("Instrument")) or [{}]
            for instrument in instruments:
                product = instrument.get("Product") or {}
                contract = str(product.get("symbol") or instrument.get("symbolDescription") or "—")
                if product.get("securityType") == "OPTN":
                    contract += f' {product.get("expiryYear", "")}-{str(product.get("expiryMonth", "")).zfill(2)}-{str(product.get("expiryDay", "")).zfill(2)} {product.get("callPut", "")} {product.get("strikePrice", "")}'
                rows.append({"Account": account_label, "Order ID": str(order.get("orderId") or order.get("orderNumber") or "—"),
                             "Status": str(detail.get("status") or "UNKNOWN"), "Contract": contract,
                             "Action": instrument.get("orderAction"), "Quantity": instrument.get("orderedQuantity", instrument.get("quantity")),
                             "Filled": instrument.get("filledQuantity"), "Price type": detail.get("priceType"),
                             "Limit": detail.get("limitPrice"), "Duration": detail.get("orderTerm")})
    return rows


def _render_orders(client: Any, account_keys: list[str], accounts: dict[str, dict[str, Any]],
                   connection: str, live: bool, touch_session: Callable[[], None]) -> None:
    st.caption("PENDING / OPEN ORDERS // BROKER STATUS")
    status_col, refresh_col = st.columns([2, 1])
    status = status_col.selectbox("Order filter", ["OPEN", "CANCEL_REQUESTED", "INDIVIDUAL_FILLS", "ALL"], key="bridge_order_filter")
    refresh = refresh_col.button("REFRESH ORDERS", key="bridge_orders_refresh", width="stretch", disabled=not live or not account_keys)
    if not live:
        st.info("Connect using the shared E*TRADE controls above to read current orders.")
        return
    pages = st.session_state.setdefault("bridge_order_pages", {})
    for account in account_keys:
        key = (connection, account, status)
        snapshot = pages.get(key)
        if refresh or snapshot is None:
            try:
                payload = client.list_orders(account, status=None if status == "ALL" else status, count=100)
                orders, marker = _order_page(payload)
                touch_session()
                snapshot = pages[key] = {"orders": orders, "marker": marker, "seen_markers": [], "asof": time.time()}
            except Exception as exc:
                st.error(_account_label(accounts[account]) + " // Orders refresh failed: " + str(exc))
        if not snapshot:
            continue
        st.caption(_account_label(accounts[account]) + " // LAST SUCCESSFUL READ " + datetime.fromtimestamp(snapshot["asof"]).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"))
        marker = snapshot.get("marker")
        if marker and st.button("LOAD MORE ORDERS", key="bridge_more_" + account + "_" + status):
            try:
                if marker in snapshot["seen_markers"]:
                    raise ValueError("Broker returned a repeated page marker. Refresh orders to restart.")
                payload = client.list_orders(account, status=None if status == "ALL" else status, count=100, marker=marker)
                extra, next_marker = _order_page(payload)
                touch_session()
                by_id = {str(item.get("orderId") or item.get("orderNumber")): item for item in snapshot["orders"] + extra}
                snapshot.update(orders=list(by_id.values()), marker=next_marker, asof=time.time())
                snapshot["seen_markers"].append(marker)
            except Exception as exc:
                st.error("More orders could not be loaded: " + str(exc))
        rows = _order_rows(snapshot["orders"], _account_label(accounts[account]))
        if rows:
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        else:
            st.info("No orders returned for this filter.")
        if snapshot.get("marker"):
            st.caption("Additional broker orders are available. Use LOAD MORE ORDERS to continue.")


def _request_account_refresh() -> None:
    st.session_state["bridge_account_refresh_requested"] = True


def _render_other_tools(client, accounts, connection, live, touch_session) -> None:
    """Keep manual work available without mixing it into an MCP review."""
    by_account = {str(item["accountIdKey"]): item for item in accounts}
    context = st.session_state.get("bridge_inbox_context")
    with st.expander("OTHER TOOLS", expanded=bool(st.session_state.get("bridge_manual_tools_open"))):
        st.caption("Manual tickets, account settings, open orders and session drafts")
        if context:
            selected = [context["account_key"]] if context["account_key"] in by_account else []
            st.caption("Review account: " + context["account_selection_name"])
            st.button("REFRESH ACCOUNTS", key="bridge_refresh_accounts", on_click=_request_account_refresh, disabled=not live)
        else:
            memory = st.session_state.get("bridge_accounts_memory")
            if memory is None and by_account:
                memory = [key for key, item in by_account.items() if str(item.get("accountId") or "").endswith("5474")][:1]
                st.session_state["bridge_accounts"] = list(memory)
            current = st.session_state.get("bridge_accounts", memory or [])
            st.session_state["bridge_accounts"] = [key for key in current if key in by_account]
            account_col, refresh_col = st.columns([3, 1])
            selected = account_col.multiselect("Bridge accounts", list(by_account), key="bridge_accounts", format_func=lambda key: _account_label(by_account[key]))
            refresh_col.button("REFRESH ACCOUNTS", key="bridge_refresh_accounts", on_click=_request_account_refresh, disabled=not live, width="stretch")
            if by_account or memory is not None:
                st.session_state["bridge_accounts_memory"] = list(selected)

        ticket_tab, orders_tab, drafts_tab = st.tabs(["MANUAL TICKET", "PENDING / OPEN ORDERS", "SESSION DRAFTS"])
        with ticket_tab:
            if context:
                st.info("Close the trade review above to use manual ticket controls.")
            else:
                restore = st.session_state.pop("bridge_manual_restore", None)
                if restore:
                    _stage_ticket(restore["ticket"], restore["source"])
                ticket = _ticket_editor()
                if ticket:
                    st.session_state["bridge_manual_ticket_memory"] = {"ticket": copy.deepcopy(ticket), "source": st.session_state.get("bridge_ticket_source") or "Manual ticket"}
                else:
                    st.session_state.pop("bridge_manual_ticket_memory", None)
                if st.button("SAVE SESSION DRAFT", key="bridge_save_draft", disabled=ticket is None):
                    drafts = st.session_state.setdefault("bridge_session_drafts", [])
                    drafts.append({"ticket": copy.deepcopy(ticket), "source": st.session_state.get("bridge_ticket_source") or "Manual ticket", "saved_at": time.time()})
                    st.success("Draft saved for this terminal session. No broker order created.")
                _render_preview(client, ticket, selected, by_account, connection, live, touch_session)
        with orders_tab:
            _render_orders(client, selected, by_account, connection, live, touch_session)
        with drafts_tab:
            drafts = st.session_state.get("bridge_session_drafts") or []
            st.caption("Session drafts stay in this terminal session. They are not submitted broker orders.")
            for index, draft in enumerate(drafts):
                st.caption(f'{index + 1}. {draft["ticket"]["symbol"]} // {draft["source"]} // ' + datetime.fromtimestamp(draft["saved_at"]).strftime("%Y-%m-%d %H:%M"))
                st.code(json.dumps(draft["ticket"], indent=2), language="json")
                if st.button("LOAD DRAFT", key=f"bridge_load_draft_{index}"):
                    st.session_state["bridge_incoming_ticket"] = copy.deepcopy(draft)
                    st.rerun()
            if not drafts:
                st.info("No session drafts yet.")


def render_bridge(client: Any, touch_session: Callable[[], None] = lambda: None, *,
                  refresh_accounts: Callable[[Any], Any] | None = None,
                  connection_id: str = "", expires_at: float | None = None) -> None:
    """Incoming ChatGPT trades first; one exact review and approval workspace."""
    st.html("""<style>
    .st-key-bridge_accounts [data-tag], .st-key-bridge_accounts [data-tag] *,
    .st-key-bridge_accounts [data-baseweb="select"] [data-baseweb="tag"],
    .st-key-bridge_accounts [data-baseweb="select"] [data-baseweb="tag"] * {
        color:#000 !important; -webkit-text-fill-color:#000 !important;
    }
    </style>""")
    live = client is not None and not getattr(client, "is_offline", False) and not getattr(client, "is_public", False)
    live = live and (expires_at is None or time.time() < expires_at)
    if not live:
        st.session_state.pop("bridge_preview_bundle", None)
        st.info("Connect E*TRADE above to review and submit trades. Incoming ChatGPT tickets remain available here.")
    accounts = _active_accounts(st.session_state.get("etrade_accounts"))
    inventory_key = str(connection_id)
    refresh = st.session_state.pop("bridge_account_refresh_requested", False)
    if live and (refresh or (not accounts and st.session_state.get("bridge_inventory_attempt") != inventory_key)):
        st.session_state["bridge_inventory_attempt"] = inventory_key
        try:
            found = refresh_accounts(client) if refresh_accounts else client.list_accounts()
            accounts = _active_accounts(found if found is not None else st.session_state.get("etrade_accounts"))
            st.session_state["etrade_accounts"] = accounts
            touch_session()
        except Exception as exc:
            st.error("E*TRADE account refresh failed: " + str(exc))
    by_account = {str(item["accountIdKey"]): item for item in accounts}
    if st.session_state.get("bridge_incoming_ticket"):
        for key in ("bridge_inbox_context", "bridge_preview_bundle", "bridge_inbox_preview_request", "bridge_manual_restore"):
            st.session_state.pop(key, None)
        st.session_state["bridge_manual_tools_open"] = True
    apply_inbox_import(by_account)

    render_inbox(by_account, live, expires_at)
    context = st.session_state.get("bridge_inbox_context")
    if context:
        with st.container(border=True):
            title, close = st.columns([4, 1])
            title.caption("REVIEW TRADE")
            close.button("CLOSE REVIEW", key="bridge_inbox_close_review", on_click=close_inbox_review, width="stretch")
            ticket = context["draft"]["ticket"]
            selected = [context["account_key"]] if context["account_key"] in by_account else []
            render_trade_details(ticket, context["account_selection_name"])
            request = st.session_state.pop("bridge_inbox_preview_request", None)
            requested = request == (context["draft"]["id"], context["draft"]["revision"])
            if not selected:
                st.error("This trade's account is unavailable. Refresh accounts before continuing.")
            receipt = context.get("receipt") or context.get("submission_receipt")
            if not receipt and time.time() >= context["draft"]["expires_at"]:
                st.session_state.pop("bridge_preview_bundle", None)
                st.warning("This trade expired. Send a fresh ticket from ChatGPT.")
            else:
                if not receipt:
                    _render_preview(client, ticket, selected, by_account, connection_id, live, touch_session, compact=True, requested=requested)
                    acknowledge_preview(ticket, selected, connection_id)
                render_inbox_send(client, ticket, selected, connection_id, live, expires_at, touch_session)
    _render_other_tools(client, accounts, connection_id, live, touch_session)
