"""Bridge ticket parsing, preview payloads and local scanner handoff.

This module never places, changes or cancels a broker order. Ticket transfers
retain research provenance and request navigation through the terminal shell.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
from datetime import date, datetime
from functools import reduce
from typing import Any
from zoneinfo import ZoneInfo

from src.option_book import build_preview_payload


OPTION_ACTIONS = {"BUY_OPEN", "SELL_OPEN", "BUY_CLOSE", "SELL_CLOSE"}
STOCK_ACTIONS = {"BUY", "SELL", "SELL_SHORT", "BUY_TO_COVER"}
ORDER_TERMS = {"GOOD_UNTIL_CANCEL", "GOOD_FOR_DAY"}
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.\-^/]{0,14}\Z")
_ACTION_ALIASES = {"BTO": "BUY_OPEN", "STO": "SELL_OPEN", "BTC": "BUY_CLOSE", "STC": "SELL_CLOSE"}
_TERM_ALIASES = {"GTC": "GOOD_UNTIL_CANCEL", "DAY": "GOOD_FOR_DAY"}


def _number(value: Any, name: str, *, zero: bool = False) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number.")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number.") from exc
    if not math.isfinite(result) or result < 0 or (not zero and result == 0):
        raise ValueError(f"{name} must be {'nonnegative' if zero else 'positive'} and finite.")
    return result


def _quantity(value: Any) -> int:
    result = _number(value, "Quantity")
    if result != int(result) or result > 10000:
        raise ValueError("Quantity must be a whole number from 1 through 10000.")
    return int(result)


def _symbol(value: Any) -> str:
    result = str(value or "").strip().upper()
    if not _SYMBOL.fullmatch(result):
        raise ValueError("Enter an exact stock/underlying ticker.")
    return result


def normalize_ticket(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate a single stock or one-to-four-option ticket without mutating it."""
    if not isinstance(raw, dict):
        raise ValueError("A ticket must be a JSON object.")
    symbol = _symbol(raw.get("symbol") or raw.get("ticker"))
    raw_legs = raw.get("legs")
    if raw_legs is None and "action" in raw:
        raw_legs = [raw]
    if not isinstance(raw_legs, list) or not 1 <= len(raw_legs) <= 4:
        raise ValueError("Supply one stock leg or one through four option legs.")
    legs = []
    identities = set()
    for index, leg in enumerate(raw_legs, 1):
        if not isinstance(leg, dict):
            raise ValueError(f"Leg {index} must be an object.")
        leg_symbol = _symbol(leg.get("symbol") or leg.get("ticker") or symbol)
        if leg_symbol != symbol:
            raise ValueError("All legs must use the exact same underlying ticker.")
        security = str(leg.get("security_type") or ("OPTN" if any(k in leg for k in ("expiration", "expiry", "option_type", "call_put", "strike")) else "EQ")).upper()
        action = str(leg.get("action") or "").strip().upper()
        action = _ACTION_ALIASES.get(action, action)
        if security not in {"EQ", "OPTN"}:
            raise ValueError(f"Leg {index} security type must be EQ or OPTN.")
        if action not in (OPTION_ACTIONS if security == "OPTN" else STOCK_ACTIONS):
            raise ValueError(f"Leg {index} has an invalid {security} action.")
        normalized = {"security_type": security, "symbol": symbol, "action": action, "quantity": _quantity(leg.get("quantity"))}
        if security == "OPTN":
            option_type = str(leg.get("option_type") or leg.get("call_put") or "").strip().upper()
            if option_type not in {"CALL", "PUT"}:
                raise ValueError(f"Leg {index} option type must be CALL or PUT.")
            expiry = leg.get("expiration", leg.get("expiry"))
            if isinstance(expiry, datetime):
                expiry = expiry.date()
            if not isinstance(expiry, date):
                try:
                    expiry = date.fromisoformat(str(expiry))
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Leg {index} expiration must be YYYY-MM-DD.") from exc
            normalized.update(expiration=expiry.isoformat(), option_type=option_type, strike=_number(leg.get("strike"), "Strike"))
        identity = (security, normalized.get("expiration"), normalized.get("option_type"), normalized.get("strike"))
        if identity in identities:
            raise ValueError("Duplicate contract legs must be combined explicitly before preview.")
        identities.add(identity)
        legs.append(normalized)
    stock = any(leg["security_type"] == "EQ" for leg in legs)
    if stock and len(legs) != 1:
        raise ValueError("Mixed equity/option and multiple-equity tickets are not supported; keep this order intact for broker review.")
    price_type = str(raw.get("price_type") or ("LIMIT" if len(legs) == 1 else "NET_DEBIT")).upper()
    if price_type not in ({"LIMIT"} if len(legs) == 1 else {"NET_DEBIT", "NET_CREDIT", "NET_EVEN"}):
        raise ValueError("Use LIMIT for a single leg or NET_DEBIT / NET_CREDIT / NET_EVEN for multiple option legs.")
    limit = _number(raw.get("limit_price"), "Limit price", zero=price_type == "NET_EVEN")
    if not math.isclose(limit, round(limit, 4), rel_tol=0, abs_tol=1e-9):
        raise ValueError("Limit price supports at most four decimal places.")
    limit = round(limit, 4)
    if price_type == "NET_EVEN" and limit != 0:
        raise ValueError("NET_EVEN requires a zero limit price.")
    term = str(raw.get("order_term") or "GOOD_UNTIL_CANCEL").upper()
    term = _TERM_ALIASES.get(term, term)
    if term not in ORDER_TERMS:
        raise ValueError("Order duration must be GTC or DAY.")
    research_only = raw.get("research_only", False)
    if not isinstance(research_only, bool):
        raise ValueError("research_only must be true or false.")
    return {"symbol": symbol, "legs": legs, "limit_price": limit, "price_type": price_type, "order_term": term, "research_only": research_only, "source_status": str(raw.get("source_status") or "")[:300]}


def parse_ticket(text: str) -> dict[str, Any]:
    """Parse exact JSON or the documented line-based quick-paste syntax."""
    text = str(text or "").strip()
    if not text:
        raise ValueError("Paste a ticket first.")
    if len(text) > 64000:
        raise ValueError("Ticket text is too large.")
    if text.startswith("{"):
        try:
            return normalize_ticket(json.loads(text))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid ticket JSON on line {exc.lineno}.") from exc
    lines = [line.strip().upper() for line in text.splitlines() if line.strip()]
    stock = re.fullmatch(r"(BUY|SELL|SELL_SHORT|BUY_TO_COVER)\s+(\d+)\s+([A-Z][A-Z0-9.\-^/]*)\s*@\s*\$?([\d.]+)(?:\s+(GTC|DAY))?", lines[0]) if len(lines) == 1 else None
    if stock:
        action, quantity, symbol, price, term = stock.groups()
        return normalize_ticket({"symbol": symbol, "action": action, "quantity": quantity, "limit_price": price, "order_term": term or "GTC"})
    legs = []
    pricing = None
    for line in lines:
        match = re.fullmatch(r"(BUY_OPEN|SELL_OPEN|BUY_CLOSE|SELL_CLOSE|BTO|STO|BTC|STC)\s+(\d+)\s+([A-Z][A-Z0-9.\-^/]*)\s+(\d{4}-\d{2}-\d{2})\s+(CALL|PUT)\s+([\d.]+)", line)
        if match:
            action, quantity, symbol, expiry, option_type, strike = match.groups()
            legs.append({"security_type": "OPTN", "action": action, "quantity": quantity, "symbol": symbol, "expiration": expiry, "option_type": option_type, "strike": strike})
            continue
        match = re.fullmatch(r"(LIMIT|NET_DEBIT|NET_CREDIT|NET_EVEN)\s+\$?([\d.]+)(?:\s+(GTC|DAY))?", line)
        if match and pricing is None:
            pricing = match.groups()
            continue
        raise ValueError(f"Unrecognized ticket line: {line[:100]}")
    if not legs or pricing is None:
        raise ValueError("Add exact option leg lines followed by LIMIT / NET_DEBIT / NET_CREDIT and price, optionally GTC or DAY.")
    price_type, price, term = pricing
    return normalize_ticket({"symbol": legs[0]["symbol"], "legs": legs, "price_type": price_type, "limit_price": price, "order_term": term or "GTC"})


def build_bridge_preview_payload(ticket: dict[str, Any], client_order_id: str | None = None) -> dict[str, Any]:
    """Build a PREVIEW request only, retaining the exact validated contracts."""
    ticket = normalize_ticket(ticket)
    if ticket["research_only"]:
        raise ValueError("Research-only scanner tickets cannot broker-preview.")
    today = datetime.now(ZoneInfo("America/New_York")).date()
    if any(leg["security_type"] == "OPTN" and date.fromisoformat(leg["expiration"]) < today for leg in ticket["legs"]):
        raise ValueError("An option expiration has passed; a fresh contract selection is required.")
    client_id = str(client_order_id or ("BR" + secrets.token_hex(8).upper()))
    if not client_id.isalnum() or len(client_id) > 20:
        raise ValueError("Client order ID must be at most 20 alphanumeric characters.")
    if ticket["legs"][0]["security_type"] == "OPTN":
        legs = [{"action": leg["action"], "quantity": leg["quantity"], "expiry": date.fromisoformat(leg["expiration"]), "call_put": leg["option_type"], "strike": leg["strike"]} for leg in ticket["legs"]]
        # The shared helper supports debit/credit; NET_EVEN differs only in the
        # documented price type and zero limit in the same spread structure.
        payload = build_preview_payload(symbol=ticket["symbol"], legs=legs, price_type="NET_DEBIT" if ticket["price_type"] == "NET_EVEN" else ticket["price_type"], limit_price=1 if ticket["price_type"] == "NET_EVEN" else ticket["limit_price"], stop_price=None, order_term=ticket["order_term"], client_order_id=client_id)
        if ticket["price_type"] == "NET_EVEN":
            payload["PreviewOrderRequest"]["Order"][0].update(priceType="NET_EVEN", limitPrice=0.0)
        return payload
    leg = ticket["legs"][0]
    return {"PreviewOrderRequest": {"orderType": "EQ", "clientOrderId": client_id, "Order": [{"allOrNone": False, "priceType": "LIMIT", "limitPrice": ticket["limit_price"], "orderTerm": ticket["order_term"], "marketSession": "REGULAR", "Instrument": [{"Product": {"symbol": ticket["symbol"], "securityType": "EQ"}, "orderAction": leg["action"], "quantityType": "QUANTITY", "quantity": leg["quantity"]}]}]}}


def ticket_fingerprint(ticket: dict[str, Any], account: Any, connection: Any) -> str:
    """Bind a review to exact ticket, account and caller's connection identity."""
    data = {"ticket": normalize_ticket(ticket), "account": account, "connection": connection}
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def ticket_risk(ticket: dict[str, Any]) -> dict[str, Any]:
    """Return theoretical standard-contract expiration risk, excluding fees.

    Unknown position basis and different expirations deliberately have no
    maximum figures. Infinite loss/profit is represented by ``math.inf``.
    """
    ticket = normalize_ticket(ticket)
    legs = ticket["legs"]
    options = legs[0]["security_type"] == "OPTN"
    units = reduce(math.gcd, (leg["quantity"] for leg in legs)) if options else legs[0]["quantity"]
    debit = ticket["price_type"] == "NET_DEBIT" or (ticket["price_type"] == "LIMIT" and legs[0]["action"].startswith("BUY"))
    amount = ticket["limit_price"] * units * (100 if options else 1)
    cash_flow = -amount if debit else amount
    warnings = []
    result = {"debit_credit": "DEBIT" if debit else ("EVEN" if amount == 0 else "CREDIT"), "amount": round(amount, 4), "cash_flow": round(cash_flow, 4), "max_loss": None, "max_profit": None, "warnings": warnings, "basis": "Theoretical expiration payoff; standard 100-share options; excludes fees, early assignment and interim margin." if options else "Standalone new position at the limit; excludes fees and existing cost basis."}
    if ticket["research_only"]:
        warnings.append("Research-only source; broker preview is blocked.")
    if options:
        warnings.append("Standard 100-share contract assumption must be checked against the exact broker contract.")
        if any(leg["action"] == "SELL_OPEN" for leg in legs):
            warnings.append("Short options can be assigned early; expiration payoff does not cap interim margin or assignment exposure.")
        if len({leg["expiration"] for leg in legs}) > 1:
            warnings.append("Different expirations require a scenario model; maximum profit/loss is unavailable.")
            return result
        if any(leg["action"].endswith("CLOSE") for leg in legs):
            warnings.append("Closing legs require the existing position basis; maximum profit/loss is unavailable.")
            return result
        def payoff(spot: float) -> float:
            value = cash_flow
            for leg in legs:
                intrinsic = max(spot - leg["strike"], 0) if leg["option_type"] == "CALL" else max(leg["strike"] - spot, 0)
                value += intrinsic * leg["quantity"] * 100 * (1 if leg["action"] == "BUY_OPEN" else -1)
            return value
        values = [payoff(spot) for spot in {0.0, *(leg["strike"] for leg in legs)}]
        tail_slope = sum(leg["quantity"] * (1 if leg["action"] == "BUY_OPEN" else -1) for leg in legs if leg["option_type"] == "CALL")
        result["max_loss"] = math.inf if tail_slope < 0 else round(max(0, -min(values)), 4)
        result["max_profit"] = math.inf if tail_slope > 0 else round(max(0, max(values)), 4)
    elif legs[0]["action"] == "BUY":
        result.update(max_loss=round(amount, 4), max_profit=math.inf)
    elif legs[0]["action"] == "SELL_SHORT":
        result.update(max_loss=math.inf, max_profit=round(amount, 4))
        warnings.append("Short stock has unlimited upside-price loss and requires broker approval/borrow availability.")
    else:
        warnings.append("Closing stock transaction: account holdings and cost basis determine realized profit/loss.")
    return result


def queue_bridge_ticket(ticket: dict[str, Any], source: str) -> None:
    import streamlit as st

    st.session_state["bridge_incoming_ticket"] = {"ticket": normalize_ticket(ticket), "source": str(source), "id": secrets.token_hex(12)}
    st.session_state["_terminal_requested_tab"] = "BRIDGE"
    st.rerun(scope="app")


def render_send_to_bridge(ticket: dict[str, Any], source: str, key: str, label: str = "SEND TO BRIDGE", disabled: bool = False) -> None:
    import streamlit as st

    if st.button(label, key=key, disabled=disabled, width="stretch"):
        try:
            queue_bridge_ticket(ticket, source)
        except (ValueError, TypeError) as exc:
            st.error(f"Bridge ticket: {exc}")
