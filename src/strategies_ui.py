"""Strategies watchlists and daily moving-average distance dashboard."""

from __future__ import annotations

import html
import math
import re
import time
from typing import Any

import pandas as pd
import streamlit as st
import yfinance as yf

from src.watchlist_sources import gex_tickers, holding_tickers


MOVING_AVERAGES = (
    ("SMA 50", 50, "SMA", "An intermediate trend reference often watched for support, resistance and changes in momentum."),
    ("SMA 200", 200, "SMA", "A widely watched long-term trend reference. Price above or below it helps describe the prevailing trend; it does not guarantee future direction."),
    ("EMA 21", 21, "EMA", "Roughly one trading month of trend. Often watched for pullbacks within a short-term trend; recent sessions receive more weight."),
    ("EMA 9", 9, "EMA", "A fast trend and momentum gauge used to follow short swings. It responds quickly and can whipsaw in sideways markets."),
    ("SMA 20", 20, "SMA", "The average of about one trading month. Commonly used as the center of Bollinger Bands and a short-term trend reference."),
    ("SMA 100", 100, "SMA", "A medium-to-long-term trend reference that smooths more short-term noise than the 50-day average."),
)


@st.cache_data(ttl=300, show_spinner=False)
def _history(symbols: tuple[str, ...], refresh: int = 0) -> dict[str, pd.Series]:
    if not symbols:
        return {}
    yahoo = {s: "^" + s if s in ("SPX", "NDX", "RUT") else s.replace(".", "-") for s in symbols}
    raw = yf.download(list(dict.fromkeys(yahoo.values())), period="2y", interval="1d",
                      auto_adjust=True, group_by="ticker", progress=False, threads=True, timeout=20)
    result = {}
    for symbol, target in yahoo.items():
        try:
            block = raw[target] if isinstance(raw.columns, pd.MultiIndex) else raw
            close = pd.to_numeric(block["Close"], errors="coerce").dropna().sort_index()
            result[symbol] = close[close > 0]
        except (KeyError, TypeError):
            result[symbol] = pd.Series(dtype=float)
    return result


def average_values(close: pd.Series, price: float | None = None) -> dict[str, Any]:
    close = pd.to_numeric(close, errors="coerce").dropna()
    close = close[close > 0]
    latest = float(close.iloc[-1]) if len(close) else None
    price = price if price is not None and math.isfinite(price) and price > 0 else latest
    result = {"Price": price}
    for label, window, kind, _ in MOVING_AVERAGES:
        value = None
        if len(close) >= window:
            value = float(close.ewm(span=window, adjust=False, min_periods=window).mean().iloc[-1]
                          if kind == "EMA" else close.iloc[-window:].mean())
        result[label] = value
        result[label + " %"] = (price / value - 1) * 100 if price and value else None
    return result


def filter_symbols(symbols, histories, quotes, *, tickers="", average="SMA 50",
                   side="All", minimum=None, maximum=None):
    if minimum is not None and maximum is not None and minimum > maximum:
        raise ValueError("Minimum distance must be less than or equal to maximum distance.")
    wanted = {s.upper() for s in re.split(r"[,;\s]+", tickers.strip()) if s}
    constrained = side != "All" or minimum is not None or maximum is not None
    result = []
    for symbol in symbols:
        if wanted and symbol.upper() not in wanted:
            continue
        if constrained:
            distance = average_values(histories.get(symbol, pd.Series(dtype=float)), quotes.get(symbol))[average + " %"]
            if distance is None or not math.isfinite(distance):
                continue
            if side == "Above" and distance <= 0 or side == "Below" and distance >= 0:
                continue
            if minimum is not None and distance < minimum or maximum is not None and distance > maximum:
                continue
        result.append(symbol)
    return result


def _clear_filters():
    for key, value in {"strategy_filter_tickers":"", "strategy_filter_average":"SMA 50",
                       "strategy_filter_side":"All", "strategy_filter_min":None,
                       "strategy_filter_max":None}.items():
        st.session_state[key] = value


def _render_table(symbols: list[str], histories: dict[str, pd.Series], quotes: dict[str, float]) -> None:
    headers = '<th scope="col">TICKER</th><th scope="col">PRICE</th><th scope="col">DAILY DATA</th>'
    for label, _, _, explanation in MOVING_AVERAGES:
        tip = html.escape(explanation + " Distance = (price / moving average − 1) × 100. Positive is above; negative is below. These are references, not trade signals.", quote=True)
        headers += f'<th scope="col">{label} <abbr title="{tip}" tabindex="0" aria-label="{tip}">?</abbr><br>VALUE / DISTANCE</th>'
    rows = []
    for symbol in symbols:
        close = histories.get(symbol, pd.Series(dtype=float))
        values = average_values(close, quotes.get(symbol))
        price = values["Price"]
        source = "E*TRADE last" if symbol in quotes else "Daily close"
        stamp = str(close.index[-1].date()) if len(close) else "Unavailable"
        cells = f'<th scope="row">{html.escape(symbol)}</th><td>{price:,.2f}<br><small>{source}</small></td>' if price is not None else f'<th scope="row">{html.escape(symbol)}</th><td>—</td>'
        cells += f'<td>{stamp}</td>'
        for label, _, _, _ in MOVING_AVERAGES:
            value, distance = values[label], values[label + " %"]
            color = "#4af6c3" if distance is not None and distance >= 0 else "#ff433d"
            cells += (f'<td>{value:,.2f}<br><span style="color:{color}">{distance:+.2f}%</span></td>'
                      if value is not None else '<td>—<br><small>Insufficient history</small></td>')
        rows.append('<tr>' + cells + '</tr>')
    st.html('<style>.strategy-ma{overflow-x:auto}.strategy-ma table{width:100%;border-collapse:collapse;font:12px "Courier New",monospace}.strategy-ma th,.strategy-ma td{padding:7px;border:1px solid #333;text-align:right;white-space:nowrap}.strategy-ma thead th{background:#fb8b1e;color:#000}.strategy-ma tbody th{text-align:left}.strategy-ma abbr{cursor:help;text-decoration:none;border:1px solid currentColor;border-radius:50%;padding:0 4px}.strategy-ma small{font-size:10px}</style><div class="strategy-ma"><table><thead><tr>' + headers + '</tr></thead><tbody>' + ''.join(rows) + '</tbody></table></div>')


def render_strategies(client: Any, *, vault_key: str = "") -> None:
    sma_tab, = st.tabs(["SMA"])
    with sma_tab:
        _render_sma_watchlists(client, vault_key=vault_key)


def _render_sma_watchlists(client: Any, *, vault_key: str = "") -> None:
    with st.container(key="strategies"):
        source = st.radio("WATCHLIST", ("GEX", "E*TRADE holdings"), horizontal=True, key="strategy_source")
        refresh = st.button("REFRESH WATCHLIST / PRICES", key="strategy_refresh")
        if refresh:
            st.session_state["_strategy_price_revision"] = int(st.session_state.get("_strategy_price_revision", 0)) + 1
        symbols = gex_tickers()
        if source == "E*TRADE holdings":
            if client is None or getattr(client, "is_offline", False) or getattr(client, "is_public", False):
                st.info("Connect E*TRADE to load an account's holdings watchlist.")
                return
            try:
                accounts = client.list_accounts()
                accounts = [a for a in accounts if a.get("accountIdKey") and str(a.get("accountStatus", "ACTIVE")).upper() == "ACTIVE"]
                by_key = {str(a["accountIdKey"]): a for a in accounts}
                memory = "_strategy_accounts_" + vault_key
                if memory not in st.session_state:
                    st.session_state[memory] = [k for k, a in by_key.items() if str(a.get("accountId", "")).endswith("5474")][:1]
                saved = [k for k in st.session_state[memory] if k in by_key]
                def label(key):
                    a = by_key[key]
                    return f"{a.get('accountName') or a.get('accountDesc') or 'Account'} • {str(a.get('accountId', ''))[-4:]}"
                selected = st.multiselect("E*TRADE ACCOUNTS", list(by_key), default=saved, format_func=label, key="strategy_account_picker")
                st.session_state[memory] = list(selected)
                symbols = []
                cache = st.session_state.setdefault("_strategy_holdings", {})
                for account in selected:
                    cache_key = (vault_key, account)
                    stamp, positions = cache.get(cache_key, (0, []))
                    if refresh or time.time() - stamp > 60:
                        positions = client.get_portfolio(account)
                        cache[cache_key] = (time.time(), positions)
                    for symbol in holding_tickers(positions):
                        if symbol not in symbols:
                            symbols.append(symbol)
            except Exception as exc:
                st.error("Holdings watchlist unavailable: " + str(exc))
                return
        if not symbols:
            st.info("Add tickers in GEX to populate this watchlist." if source == "GEX" else "Select accounts with stock, ETF or option holdings.")
            return
        st.caption(f"{len(symbols)} tickers // daily adjusted averages // positive = above average; negative = below // hover ? for explanations")
        with st.spinner("Loading moving averages…"):
            try:
                histories = _history(tuple(symbols), int(st.session_state.get("_strategy_price_revision", 0)))
            except Exception as exc:
                st.error("Daily price history unavailable: " + str(exc))
                return
            quotes = {}
            if client is not None and not getattr(client, "is_offline", False) and not getattr(client, "is_public", False):
                from src.etrade_client import quote_summary
                for offset in range(0, len(symbols), 25):
                    try:
                        payload = client.get_quote(",".join(symbols[offset:offset + 25]))
                        records = payload.get("QuoteResponse", {}).get("QuoteData", [])
                        for record in records if isinstance(records, list) else [records]:
                            quote = quote_summary(record)
                            if quote["symbol"] in symbols and math.isfinite(quote["last"]) and quote["last"] > 0:
                                quotes[quote["symbol"]] = quote["last"]
                    except Exception:
                        pass  # Daily close is explicitly labeled for each fallback row.
        with st.expander("FILTER SMA WATCHLIST", expanded=False):
            first = st.columns((2, 1, 1), gap="small")
            tickers = first[0].text_input("TICKER FILTER", key="strategy_filter_tickers",
                help="Exact tickers separated by commas or spaces. Leave blank for all tickers.")
            average = first[1].selectbox("MOVING AVERAGE", [entry[0] for entry in MOVING_AVERAGES], key="strategy_filter_average")
            side = first[2].selectbox("PRICE VS AVERAGE", ["All", "Above", "Below"], key="strategy_filter_side")
            bounds = st.columns((1, 1, 1), gap="small", vertical_alignment="bottom")
            minimum = bounds[0].number_input("MIN DISTANCE %", value=None, step=0.5, key="strategy_filter_min",
                help="Signed percentage: negative is below the selected average. Blank means no minimum.")
            maximum = bounds[1].number_input("MAX DISTANCE %", value=None, step=0.5, key="strategy_filter_max",
                help="Blank means no maximum. Bounds apply to the selected moving average.")
            bounds[2].button("CLEAR FILTERS", on_click=_clear_filters, key="strategy_filter_clear")
        try:
            shown = filter_symbols(symbols, histories, quotes, tickers=tickers, average=average,
                                   side=side, minimum=minimum, maximum=maximum)
        except ValueError as exc:
            st.warning(str(exc))
            return
        st.caption(f"Showing {len(shown)} of {len(symbols)} tickers")
        if not shown:
            st.info("No tickers match these filters. Clear or adjust the filters to see more rows.")
        _render_table(shown, histories, quotes)
        st.caption("Daily history: Yahoo adjusted prices, cached up to 5 minutes. E*TRADE last prices may be delayed; unavailable quotes fall back to the dated daily close. Averages require their full observation window.")
