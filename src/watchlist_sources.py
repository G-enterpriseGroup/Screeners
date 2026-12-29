"""Read-only watchlist sources shared by Strategies and P.O.P Lab."""

from __future__ import annotations

import re
from typing import Any

import streamlit as st


def gex_tickers() -> list[str]:
    """Read the canonical GEX state hydrated by the terminal's existing hook.

    Do not load a second browser component, seed defaults, or write GEX state.
    An explicitly empty GEX watchlist must remain empty.
    """
    state = st.session_state.get("_gex_state") or {}
    return clean_tickers(state.get("tickers", []))


def clean_tickers(values: Any) -> list[str]:
    result = []
    for value in values or []:
        symbol = str(value).strip().upper()
        if re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,11}", symbol) and symbol not in result:
            result.append(symbol)
    return result


def holding_tickers(positions: list[dict[str, Any]]) -> list[str]:
    from src.etrade_client import normalize_position

    symbols = []
    for raw in positions:
        row = normalize_position(raw)
        kind = row["Type"].upper()
        if kind in ("EQ", "EQUITY", "ETF", "STOCK") and row["Quantity"]:
            symbols.append(row["Symbol"])
        elif kind in ("OPTN", "OPTION") and row["Quantity"]:
            # E*TRADE Product.symbol is the option's underlying, not its OSI.
            product = raw.get("Product") or {}
            symbols.append(product.get("symbol", ""))
    return clean_tickers(symbols)
