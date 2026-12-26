"""Earnings Calendars: visual learning, Sheets history, modeling and reviewed orders.

Owns this feature's presentation/state and discrete broker actions only. Shared
routing, theme, broker transport, authentication and other features stay unchanged.
"""
from __future__ import annotations

import calendar
import hashlib
import html
import math
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import streamlit.components.v1 as components

from src.earnings_calendar import (
    build_calendar, build_calendar_preview_payload, normalize_chain,
    review_fingerprint, scenario_curve,
)
from src.earnings_calendar_sources import (
    load_sheet_snapshot, history_for_ticker, strategy_statistics, upcoming_earnings, parse_date, refresh_broker_earnings, refresh_calendar_scans,
)
from src.etrade_client import option_expiration_dates, quote_summary
from src.option_book import preview_details
from src.ticker_autocomplete import smart_ticker_selector
from src.vertical_options import build_place_payload, extract_order_id
from src.yfinance_options import options_market_client

_ET = ZoneInfo("America/New_York")
_SHEET = "https://docs.google.com/spreadsheets/d/1t3mYI6bgWKf-Bq_JmvrxZZf_OyZAwJzviHftEVu348g/edit"
_GUIDE = "https://steadyoptions.com/forums/forum/topic/1790-trading-pre-earnings-calendars/"
_EXIT_GUIDE = "https://steadyoptions.com/articles/why-we-sell-our-calendars-before-earnings-r149/"
_MEMORY = components.declare_component(
    "raj_earnings_calendar_memory_v1",
    path=str(Path(__file__).parent / "components" / "risk_book_state_v1"),
)
_CSS = """<style>
.st-key-earnings_calendar_workspace {font-family:'Courier New',monospace;}
.st-key-earnings_calendar_workspace [data-testid='stVerticalBlock']{gap:6px!important;}
.st-key-earnings_calendar_workspace input,.st-key-earnings_calendar_workspace textarea{
 color:#f4f4f4!important;-webkit-text-fill-color:#f4f4f4!important;background:#10151d!important;caret-color:#fff!important;}
.st-key-earnings_calendar_workspace [data-baseweb='select']>div{
 background:#10151d!important;color:#f4f4f4!important;border-color:#fb8b1e!important;}
.st-key-earnings_calendar_workspace [data-baseweb='tag']{
 background:#202a38!important;color:#fff!important;}
.st-key-earnings_calendar_workspace [data-baseweb='tag'] *{color:#fff!important;-webkit-text-fill-color:#fff!important;}
.st-key-earnings_calendar_workspace input::placeholder{color:#bec7d3!important;}
.st-key-earnings_calendar_workspace [data-testid='stCaptionContainer'] p,
.st-key-earnings_calendar_workspace [data-testid='stCaptionContainer'] span{
 color:#c8d1dd!important;-webkit-text-fill-color:#c8d1dd!important;opacity:1!important;}
.st-key-earnings_calendar_workspace [data-testid='stDateInput'] [role='spinbutton']{
 color:#f4f4f4!important;-webkit-text-fill-color:#f4f4f4!important;background:#10151d!important;caret-color:#fff!important;}
.st-key-earnings_calendar_workspace [data-testid='stNumberInput'] input,
.st-key-earnings_calendar_workspace [data-testid='stTextInput'] input,
.st-key-earnings_calendar_workspace [data-testid='stSelectbox'] [data-baseweb='select']>div,
.st-key-earnings_calendar_workspace [data-testid='stMultiSelect'] [data-baseweb='select']>div{
 color:#f4f4f4!important;-webkit-text-fill-color:#f4f4f4!important;background:#10151d!important;}
.st-key-earnings_calendar_workspace [data-testid='stSelectbox'] [data-baseweb='select'] span{
 color:#f4f4f4!important;-webkit-text-fill-color:#f4f4f4!important;}
.st-key-earnings_calendar_workspace [data-testid='stMultiSelect'] [data-tag]{
 background:#202a38!important;border:1px solid #64758a!important;}
.st-key-earnings_calendar_workspace [data-testid='stMultiSelect'] [data-tag],
.st-key-earnings_calendar_workspace [data-testid='stMultiSelect'] [data-tag] *{
 color:#f4f4f4!important;-webkit-text-fill-color:#f4f4f4!important;}
.st-key-earnings_calendar_workspace [data-testid='stNumberInput'] button,
.st-key-earnings_calendar_workspace [data-testid='stNumberInput'] button svg,
.st-key-earnings_calendar_workspace [data-testid='stDateInput'] button,
.st-key-earnings_calendar_workspace [data-testid='stDateInput'] button svg{
 color:#fb8b1e!important;-webkit-text-fill-color:#fb8b1e!important;}
.st-key-earnings_calendar_workspace [data-testid='stNumberInput'] button:disabled{
 color:#a2aab6!important;opacity:.6!important;}
.st-key-earnings_calendar_workspace [data-testid='stElementContainer']:has(iframe[src*='raj_earnings_calendar_memory_v1']){
 height:0!important;min-height:0!important;max-height:0!important;margin:0!important;padding:0!important;overflow:hidden!important;}

.ec-months{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin:8px 0;}
.ec-month{min-width:0;border:1px solid #4c5665;background:#0e141d;padding:8px;}
.ec-month h4{margin:0 0 7px!important;padding:0!important;font-size:16px!important;color:#fb8b1e!important;}
.ec-month-grid{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:3px;align-items:stretch;}
.ec-month-row{display:contents;}
.ec-month-weekday{min-width:0;text-align:center;font-size:11px;font-weight:700;color:#bdc8d6;line-height:18px;}
.ec-day{min-width:0;min-height:52px;box-sizing:border-box;background:#161e2a;padding:4px;color:#edf2f7;}
.ec-day.ec-empty{background:transparent;}
.ec-day.ec-weekend{background:#111720;}
.ec-day.ec-research{box-shadow:inset 0 0 0 1px #546783;}
.ec-day.ec-today{outline:1px solid #fff;outline-offset:-1px;}
.ec-day-number{display:block;font-size:13px;font-weight:700;line-height:14px;margin-bottom:3px;}
.ec-today-label{font-size:8px;font-weight:400;color:#e5ecf4;margin-left:3px;}
.ec-month-mark{display:block;min-width:0;border-left:3px solid var(--ec-mark-color);padding-left:3px;margin:3px 0 0;font-size:10px;line-height:1.25;overflow-wrap:anywhere;color:var(--ec-mark-color);}
.ec-month-mark b{font-size:11px;display:block;color:inherit;}
.ec-month-mark span{display:none;color:#e6ecf3;font-size:10px;}
.ec-month-legend{display:flex;flex-wrap:wrap;gap:7px 12px;margin:5px 0;font-size:12px;color:#dce5ef;line-height:1.4;}
.ec-month-legend-item{border-left:3px solid var(--ec-mark-color);padding-left:5px;}
.ec-month-note{font-size:11px;color:#bdc8d6;margin:5px 0;line-height:1.4;}
@media(max-width:760px){.ec-months{grid-template-columns:1fr;}}
@media(max-width:480px){.ec-month{padding:6px;}.ec-month-grid{gap:2px;}.ec-day{padding:3px 2px;}.ec-today-label{display:block;margin-left:0;line-height:10px;}}

.st-key-earnings_calendar_workspace [data-testid='stSelectbox'] [role='combobox'],
.st-key-earnings_calendar_workspace [data-testid='stSelectbox'] [role='combobox'] *{
 color:#f4f4f4!important;-webkit-text-fill-color:#f4f4f4!important;background:#10151d!important;}
.ec-flow{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:8px;margin:6px 0;}
.ec-step,.ec-card{border:1px solid #4c5665;background:#0e141d;padding:10px;min-width:0;}
.ec-step strong{display:block;color:#fb8b1e;font-size:14px;margin-bottom:5px;}
.ec-step span{color:#e0e6ed;font-size:12px;line-height:1.4;}
.ec-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin:6px 0;}
.ec-label{font-size:11px;color:#bdc8d6;}.ec-value{font-size:21px;color:#4af6c3;font-weight:800;}
.ec-section{background:#fb8b1e;color:#000!important;padding:5px 9px;font-weight:900;font-size:13px;margin:8px 0 4px;}
.ec-timeline{display:flex;gap:4px;align-items:stretch;margin:8px 0;flex-wrap:wrap;}
.ec-time{flex:1;min-width:120px;border-top:3px solid #fb8b1e;background:#10151d;padding:8px;color:#eee;font-size:12px;}
.ec-time b{display:block;color:#fb8b1e;margin-bottom:4px;}.ec-time.ec-exit{border-color:#4af6c3;}.ec-time.ec-event{border-color:#ff615a;}
.ec-leg{background:#10151d;border-left:4px solid #fb8b1e;padding:9px;margin:4px 0;font-size:13px;color:#eee;}
.ec-leg.ec-buy{border-color:#4af6c3;}
@media(max-width:700px){.ec-flow{grid-template-columns:1fr;}.ec-grid{grid-template-columns:repeat(2,minmax(0,1fr));}}
</style>"""


def _today() -> date:
    return datetime.now(_ET).date()


def _live(client) -> bool:
    return client is not None and not bool(getattr(client, "is_offline", False))


def _require_access() -> None:
    try:
        from src.security_runtime import require_finance_access
    except ModuleNotFoundError as exc:
        if exc.name != "src.security_runtime":
            raise
        if not st.session_state.get("etrade_access_unlocked", False):
            st.stop()
    else:
        require_finance_access(touch=False)


def _money(value) -> str:
    try:
        return f"${float(value):,.2f}" if math.isfinite(float(value)) else "—"
    except (ValueError, TypeError):
        return "—"


def _cards(items) -> None:
    st.html('<div class="ec-grid">' + ''.join(
        '<div class="ec-card"><div class="ec-label">' + html.escape(str(label)) +
        '</div><div class="ec-value">' + html.escape(str(value)) + '</div></div>'
        for label, value in items) + '</div>')


def _section(label: str) -> None:
    st.html('<div class="ec-section">' + html.escape(label) + '</div>')


def _safe_number(value, *, integer=False):
    try:
        number = float(value or 0)
        return max(0, int(number) if integer else number) if math.isfinite(number) else 0
    except (ValueError, TypeError, OverflowError):
        return 0


def _scorecard(history):
    return pd.DataFrame([{
        "Strategy": row["strategy"], "Trades": row["n"],
        "Win rate": f"{row['win_rate']:.1%}" if row.get("win_rate") is not None else "—",
        "Average trade return": f"{row['avg_pl']:+.1%}" if row.get("avg_pl") is not None else "—",
        "Sample": "SMALL · fewer than 3" if row["small_sample"] else "Recorded history",
        "Invalid returns excluded": row["invalid_pl"],
    } for row in strategy_statistics(history)])


def _clean_preferences(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    return {
        "revision": _safe_number(raw.get("revision"), integer=True),
        "saved_at": _safe_number(raw.get("saved_at")),
        "accounts": [str(x) for x in raw["accounts"]] if isinstance(raw.get("accounts"), list) else None,
        "symbol": str(raw.get("symbol") or "AAPL")[:15].upper(),
    }


def _preferences(vault_key) -> tuple[dict, bool]:
    token = hashlib.sha256(str(vault_key).encode()).hexdigest()[:24]
    key = "_ec_prefs_" + token
    current = _clean_preferences(st.session_state.get(key))
    hydrated = st.session_state.get(key + "_hydrated", False)
    if not hydrated:
        browser = _MEMORY(storage_key="raj-terminal-earnings-calendars-v1:" + token,
                          server_state=current, mode="read", hydrated=False,
                          key="ec_memory_reader_" + token, default=None)
        if isinstance(browser, dict) and browser.get("source") in {"browser", "empty"}:
            current = _clean_preferences(browser.get("state"))
            st.session_state[key + "_hydrated"] = True
            st.session_state[key] = current
            hydrated = True
    st.session_state["_ec_preference_key"] = key
    return current, bool(hydrated)


def _save_preferences(vault_key, prefs, **updates) -> None:
    key = st.session_state["_ec_preference_key"]
    current = _clean_preferences(st.session_state.get(key, prefs))
    candidate = _clean_preferences(dict(current, **updates))
    if candidate != current:
        candidate.update(revision=current["revision"] + 1, saved_at=time.time())
    st.session_state[key] = candidate


def _flow() -> None:
    steps = [
        ("1 · Find earnings", "Verify the announcement date. Research entries 7–14 calendar days before it; price and history decide."),
        ("2 · Compare history", "Look up that ticker's prior strategy results. Small samples stay labeled."),
        ("3 · SELL near → BUY later", "SELL the nearer option AFTER earnings. BUY the same strike/type with a later expiration."),
        ("4 · Test the trade", "Move stock price, time and each expiration's IV. Review cost and Greeks."),
        ("5 · Review → send → exit", "Open before earnings. Exit all legs together BEFORE earnings, or earlier at your planned profit target."),
    ]
    st.html('<div class="ec-flow">' + ''.join(
        '<div class="ec-step"><strong>' + html.escape(a) + '</strong><span>' + html.escape(b) + '</span></div>'
        for a, b in steps) + '</div>')


def _learn() -> None:
    _flow()
    left, right = st.columns(2)
    with left:
        _section("WHAT YOU OWN")
        st.markdown("**Buy later / sell sooner.** One call calendar uses two calls at the same strike with different expirations. A put calendar uses two puts. A double calendar combines a put calendar and a call calendar at separate strikes.")
        st.markdown("**Why it can gain before earnings:** the value difference between the longer and shorter options widens. Time decay and changes in each expiration's volatility both matter. The stock can still move too far away.")
        st.markdown("**Relative value (RV)** = calendar debit ÷ stock price × 100. Compare the same ticker, number of calendars, expiration gap and days before earnings. A low RV alone does not establish an edge.")
    with right:
        _section("READ THE GREEKS")
        st.dataframe(pd.DataFrame([
            ("Delta", "P/L change for a small $1 stock move"),
            ("Gamma", "How delta changes as the stock moves"),
            ("Theta", "Approximate P/L from one day's passage"),
            ("Vega", "Sensitivity to a 1 percentage-point IV change"),
            ("IV", "The market's priced volatility for that option"),
        ], columns=["Measure", "Plain meaning"]), hide_index=True, width="stretch")
        st.warning("Close before earnings. Overnight gaps, changing IV, early assignment, dividends and poor fills can create large losses. The debit is the spread's option-value risk; fees and assignment/stock obligations require separate management.")
    st.caption("Start with paper trades. Historical win rates describe the recorded sample; they are not your probability of profit.")
    st.link_button("Read the SteadyOptions calendar guide", _GUIDE)
    st.link_button("Why close before earnings?", _EXIT_GUIDE)


def _sheet_data() -> dict:
    previous = st.session_state.get("_ec_sheet_snapshot")
    refresh = st.button("REFRESH SHEETS", key="ec_refresh_sheets", help="Read the existing Sheet; this does not write to Google Sheets.")
    due = not previous or time.time() - st.session_state.get("_ec_sheet_attempt", 0) >= 300
    if refresh or due:
        st.session_state["_ec_sheet_attempt"] = time.time()
        with st.spinner("Reading SteadyOptions history and earnings…"):
            try:
                previous = load_sheet_snapshot(previous=previous)
                st.session_state["_ec_sheet_snapshot"] = previous
            except Exception:
                st.warning("Sheets refresh failed. The last loaded snapshot is retained; refresh again to retry.")
                previous = dict(previous or {}, stale=True)
                st.session_state["_ec_sheet_snapshot"] = previous
    snapshot = previous or {}
    history = snapshot.get("history", [])
    earnings = snapshot.get("earnings", [])
    stamp = (snapshot.get("source_reads", {}).get("history", {}).get("last_success")
             or snapshot.get("fetched_at"))
    if isinstance(stamp, str):
        try:
            stamp = datetime.fromisoformat(stamp).astimezone(_ET).strftime("%b %d, %I:%M %p ET")
        except ValueError:
            stamp = "unavailable"
    if isinstance(stamp, (int, float)):
        stamp = datetime.fromtimestamp(stamp, _ET).strftime("%b %d, %I:%M %p ET")
    st.caption(f"GOOGLE SHEETS · DATA PRESERVE // {len(history):,} recorded trades // {len(earnings):,} earnings records // Read: {stamp or 'unavailable'} // Rechecked on visits at most every 5 minutes")
    if snapshot.get("stale") or snapshot.get("errors"):
        st.warning("SHEETS DATA NEEDS REVIEW // " + " · ".join(str(x) for x in snapshot.get("errors", []) or ["Showing the prior snapshot."]))
    st.link_button("OPEN ORIGINAL GOOGLE SHEET", _SHEET)
    return snapshot


def _radar(snapshot, client=None, touch_session=lambda: None) -> None:
    earnings = snapshot.get("earnings", [])
    if not earnings:
        st.info("No earnings snapshot loaded. Refresh Sheets to retry.")
        return
    controls = st.columns([1, 1, 2])
    periods = {"Within 7 days": (0, 7), "After 7 days · days 8–90": (8, 90),
               "Within 14 days": (0, 14), "Within 30 days": (0, 30),
               "Within 90 days": (0, 90), "Custom dates": (0, 30)}
    period = controls[0].selectbox("Date window", list(periods), index=3, key="ec_horizon")
    start_days, days = periods[period]
    if period == "Custom dates":
        custom = st.columns(2)
        first = custom[0].date_input("Start date · inclusive", value=_today(), key="ec_custom_start")
        last = custom[1].date_input("End date · inclusive", value=_today() + timedelta(days=30), key="ec_custom_end")
        if last < first or (last-first).days > 730:
            st.info("Use an end date on/after the start, with a range of at most 730 days.")
            return
        start_days, days = (first-_today()).days, (last-_today()).days
    history_only = controls[1].checkbox("Has SO history", value=True, key="ec_history_only")
    query = controls[2].text_input("Find ticker or company", key="ec_radar_search").strip().upper()
    rows = []
    known = set(snapshot.get("tickers", []))
    for row in upcoming_earnings(snapshot, today=_today(), start_days=start_days, end_days=days, history_only=history_only):
        raw_day = row.get("earnings_date")
        try:
            day = date.fromisoformat(str(raw_day)[:10]) if not isinstance(raw_day, date) else raw_day
        except (ValueError, TypeError):
            continue
        ticker = str(row.get("ticker", ""))
        distance = (day - _today()).days
        if not start_days <= distance <= days or (history_only and ticker not in known):
            continue
        if query and query not in (ticker + " " + str(row.get("company", ""))).upper():
            continue
        results = strategy_statistics(history_for_ticker(snapshot, ticker))
        best = next((r for r in results if r["n"]), None)
        best_text = (f"{best['strategy']} · {best['win_rate']:.0%} wins · {best['avg_pl']:+.1%} avg · n={best['n']}"
                     + (" · SMALL SAMPLE" if best["small_sample"] else "")) if best else "No valid return history"
        rows.append({"Ticker": ticker, "Company": row.get("company"), "Earnings": day,
                     "Days": distance, "SO trades": len(history_for_ticker(snapshot, ticker)),
                     "Most successful recorded strategy": best_text,
                     "Source status": row.get("status"), "Source": row.get("source"),
                     "Last pulled": row.get("last_pulled")})
    rows.sort(key=lambda x: (x["Earnings"], x["Ticker"]))
    _cards([("Upcoming tickers", len(rows)), ("History tickers", len(known)),
            ("Window", period), ("Trade plan", "Exit before earnings")])
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", height=360)
    if not rows:
        st.info("No matches in this window. Expand the window or turn off Has SO history.")
    else:
        selected = st.selectbox("Build a calendar for", list(dict.fromkeys(row["Ticker"] for row in rows)), key="ec_radar_ticker")
        if st.button("USE TICKER IN BUILDER", key="ec_use_radar"):
            st.session_state["_ec_pending_symbol"] = selected
            st.rerun()
    if snapshot.get("broker_earnings"):
        st.caption("E*TRADE automatically refreshes earnings for history tickers in batches while this tab is open. Other rows retain the Sheet snapshot. Source/status and pull times distinguish fresh, retained and failed dates; company report times still require verification.")
    else:
        st.caption("Connect E*TRADE for automatic earnings-date pulls. Without a live connection, Terminal reads the saved Sheet snapshot; the original Sheet connector can also refresh that source. Provider dates are not company-confirmed report times. Missing dates and failed lookups stay visible below.")
    _calendar_scanner(rows, client, touch_session, start_days=start_days, end_days=days)
    with st.expander("Source audit · all statuses"):
        st.dataframe(pd.DataFrame(earnings), hide_index=True, width="stretch")


def _scan_result_key(candidate):
    return "|".join(str(candidate[key]) for key in
                    ("symbol", "call_put", "strike", "earnings_date", "short_expiry", "long_expiry"))


def _scan_result_rows(candidates):
    def number(value):
        try:
            return f"{float(value):.2f}" if math.isfinite(float(value)) else "—"
        except (TypeError, ValueError, OverflowError):
            return "—"

    rows = []
    for candidate in candidates:
        legs = _leg_greek_rows(candidate["legs"])
        net = candidate.get("net_greeks", {})
        rows.append({"Ticker": candidate["symbol"], "Type": candidate["call_put"], "Earnings": candidate["earnings_date"].isoformat(),
                     "Strike": f"{candidate['strike']:g}", "SELL expiry": candidate["short_expiry"].isoformat(),
                     "BUY expiry": candidate["long_expiry"].isoformat(),
                     "Mid debit / spread": _money(candidate["spread_mid"] * 100),
                     "RV": f"{candidate['rv_pct']:.3f}%", "Short IV": legs[0]["IV"], "Long IV": legs[1]["IV"],
                     "Net Delta": number(net.get("delta")), "Net Theta/day": number(net.get("theta")),
                     "Net Vega/IV pt": number(net.get("vega")),
                     "Quote review": "Realtime snapshot" if candidate.get("order_eligible") else "Refresh required"})
    return rows


def _calendar_scanner(rows, client, touch_session, *, start_days=0, end_days=30):
    _section("CALL + PUT CALENDAR SCANNER · UPCOMING TICKERS")
    st.caption("Both types are scanned independently for every future earnings ticker matching the radar filters. Each ticker uses its first listed expiration after earnings and a later expiration nearest two weeks beyond it. This is a research shortlist; no trade or order is automatic.")
    if not _live(client):
        st.info("Connect E*TRADE to scan actual CALL and PUT calendar spreads across the upcoming tickers.")
        return
    with st.expander("Scanner filters · both CALL and PUT are always included"):
        controls = st.columns(4)
        distance = controls[0].number_input("Strike distance from stock · %", 0.0, 100.0, 10.0, step=1.0, key="ec_scan_distance")
        minimum_oi = controls[1].number_input("Minimum OI · each leg", 0, 10000000, 100, step=50, key="ec_scan_min_oi")
        maximum_width = controls[2].number_input("Maximum bid/ask width · % of mid", 0.0, 1000.0, 100.0, step=5.0, key="ec_scan_max_width")
        maximum_cost = controls[3].number_input("Maximum debit · $ / spread", 1.0, 1000000.0, 1000.0, step=100.0, key="ec_scan_max_cost")
    controls = st.columns([2, 1])
    automatic = controls[0].checkbox("Auto-scan CALL + PUT calendars", value=True, key="ec_scan_auto")
    advance = controls[1].button("SCAN NEXT TICKER NOW", key="ec_scan_next")
    events = [{"ticker": row["Ticker"], "earnings_date": row["Earnings"]} for row in rows if row["Earnings"] > _today()]
    session_key = hashlib.sha256(str(st.session_state.get("etrade_access_token", "")).encode()).hexdigest()
    job = refresh_calendar_scans(events, _raw(client), st.session_state.get("_ec_calendar_scan"),
                                 touch_session=touch_session, session_key=session_key,
                                 max_distance_pct=distance, min_open_interest=minimum_oi,
                                 max_width_pct=maximum_width, max_debit_dollars=maximum_cost,
                                 force=advance, advance=automatic or advance)
    st.session_state["_ec_calendar_scan"] = job
    candidates = sorted((candidate for candidate in job.get("candidates", [])
                         if start_days <= (candidate["earnings_date"] - _today()).days <= end_days),
                        key=lambda c: (c["earnings_date"], c["symbol"], c.get("distance_pct", 0), c["call_put"], c["strike"]))
    checked = job.get("checked_by_type", {})
    calls = sum(c["call_put"] == "CALL" for c in candidates)
    puts = sum(c["call_put"] == "PUT" for c in candidates)
    _cards([("CALL candidates", calls), ("PUT candidates", puts),
            ("Tickers checked", f"{job.get('done', 0)}/{job.get('total', 0)}"),
            ("Strike pairs checked · CALL / PUT", f"{checked.get('CALL', 0)} / {checked.get('PUT', 0)}")])
    st.caption(f"{'AUTOMATIC' if automatic else 'PAUSED'} · one ticker per minute while Earnings radar is open; SCAN NEXT advances one immediately. Complete passes recheck after six hours. Phase: {job.get('phase', 'waiting')}. Results use indicative snapshot prices and current filters, not historical win-rate predictions.")
    if candidates:
        st.dataframe(pd.DataFrame(_scan_result_rows(candidates)), hide_index=True, width="stretch",
                     height=min(420, 38 * (len(candidates) + 1) + 3))
        by_key = {_scan_result_key(candidate): candidate for candidate in candidates}
        if st.session_state.get("ec_scan_result") not in by_key:
            st.session_state["ec_scan_result"] = next(iter(by_key))
        selected = st.selectbox("Calendar result to inspect", list(by_key), key="ec_scan_result",
                                format_func=lambda key: f"{by_key[key]['symbol']} · {by_key[key]['call_put']} · {by_key[key]['strike']:g} · SELL {by_key[key]['short_expiry']} / BUY {by_key[key]['long_expiry']} · {_money(by_key[key]['spread_mid'] * 100)}")
        if st.button("OPEN EXACT CALENDAR & EXIT PLAN", key="ec_scan_load"):
            candidate = by_key[selected]
            st.session_state["_ec_pending_symbol"] = candidate["symbol"]
            st.session_state["_ec_pending_calendar"] = {key: candidate[key] for key in
                ("symbol", "call_put", "strike", "earnings_date", "short_expiry", "long_expiry")}
            st.session_state.pop("_ec_review", None)
            st.session_state.pop("ec_confirm_send", None)
            st.rerun()
    elif not events:
        st.info("No future earnings tickers in this radar window. Same-day events are excluded from opening a pre-earnings calendar.")
    elif not job.get("done"):
        st.info("Waiting for the next scanner read. Auto-scan checks one ticker per minute; SCAN NEXT can advance immediately.")
    elif any(record.get("status") in {"NO_CHAIN_DATA", "DATA_ERROR", "NO_EXPIRATIONS", "INVALID_EVENT"}
             for record in job.get("records", {}).values()):
        st.warning("No calendar candidates to display, and scan coverage is incomplete. Review the per-ticker date and market-data failures below.")
    else:
        st.info("No calendar candidates passed the current filters in the tickers checked so far. Review scan coverage and rejected contracts below.")
    with st.expander("CALL + PUT scan coverage · failures and rejected contracts"):
        records = list(job.get("records", {}).values())
        st.dataframe(pd.DataFrame([{key: record.get(key) for key in
            ("ticker", "status", "input_earnings_date", "effective_earnings_date", "short_expiry", "long_expiry", "quote_status", "as_of", "error", "warnings", "stale")} for record in records]), hide_index=True, width="stretch")
        rejected = [{"Ticker": record.get("ticker"), **rejection} for record in records for rejection in record.get("rejected", [])]
        if rejected:
            st.dataframe(pd.DataFrame(rejected), hide_index=True, width="stretch")


def _history(snapshot) -> None:
    tickers = snapshot.get("tickers", [])
    if not tickers:
        st.info("Refresh Sheets to load the history.")
        return
    cols = st.columns([1, 2])
    ticker = cols[0].selectbox("History ticker", tickers, key="ec_history_ticker")
    history = history_for_ticker(snapshot, ticker)
    strategies = sorted({str(row.get("strategy", "")) for row in history})
    selected = cols[1].multiselect("Strategies · empty means all", strategies, key="ec_history_strategies")
    filtered = [r for r in history if not selected or r.get("strategy") in selected]
    _section("STRATEGY SCORECARD · SAME RULES AS THE SHEET")
    st.dataframe(_scorecard(filtered), hide_index=True, width="stretch")
    st.caption("Recorded returns only. Fewer than 3 valid trades = small sample. Malformed returns are excluded from statistics but retained below. Historical rows do not contain entry spot, RV or exact expirations; no comparable-RV threshold is invented.")
    _section("EVERY MATCHING RECORDED TRADE")
    frame = pd.DataFrame(filtered)
    issues = snapshot.get("coverage", {})
    st.caption(f"Source audit · {issues.get('source_issue_rows', 0)} historical date issues · {issues.get('invalid_pl', 0)} invalid returns; original text remains in the export.")
    readable = pd.DataFrame([{
        "Entry Date": r.get("entry_date") or r.get("entry_date_raw"),
        "Exit Date": r.get("exit_date") or r.get("exit_date_raw"),
        "Held": r.get("held") or r.get("held_days"), "Strategy": r.get("strategy"),
        "P/L": f"{r['pl']:+.1%}" if r.get("pl") is not None else r.get("pl_raw", "Invalid source return"),
        "Portfolio Value": r.get("portfolio_value"), "Original Trade": r.get("original_trade"),
        "Source issue": " · ".join(r.get("issues", [])),
    } for r in filtered])
    st.dataframe(readable, hide_index=True, width="stretch", height=360)
    st.download_button("DOWNLOAD FILTERED HISTORY", frame.to_csv(index=False), f"steadyoptions_{ticker}_history.csv", "text/csv")
    st.download_button("DOWNLOAD ALL SHEET HISTORY", pd.DataFrame(snapshot.get("history", [])).to_csv(index=False), "steadyoptions_all_history.csv", "text/csv")


def _raw(client):
    return getattr(client, "_client", client)


def _chain(client, symbol, expiry, touch_session):
    payload = client.get_option_chain(symbol, expiry.year, expiry.month, expiry.day,
                                      no_of_strikes=None, chain_type="CALLPUT")
    if _live(client):
        touch_session()
    return normalize_chain(payload, expiry, symbol)


def _ticker_earnings(snapshot, symbol):
    for row in snapshot.get("earnings", []):
        if str(row.get("ticker", "")).upper() == symbol:
            try:
                raw = row.get("earnings_date")
                day = raw if isinstance(raw, date) else date.fromisoformat(str(raw)[:10])
                if day >= _today() and row.get("original_status", row.get("status")) == "DATE_AVAILABLE":
                    return day, row
            except (ValueError, TypeError):
                pass
    return None, {}


def _calendar_day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None

def _calendar_contracts(candidate, expiry, side):
    descriptions = []
    for leg in candidate.get("legs", []):
        if _calendar_day(leg.get("expiry")) != expiry:
            continue
        action = side
        kind = str(leg.get("call_put") or "option").upper()
        strike = leg.get("strike")
        try:
            strike_text = f"${float(strike):g}"
        except (TypeError, ValueError):
            strike_text = "selected strike"
        descriptions.append(f"{action} {expiry:%b %d, %Y} {strike_text} {kind}")
    return "; ".join(descriptions) or f"{side} the selected {expiry:%b %d, %Y} contracts"

def calendar_month_markup(candidate, event, today, entry_day, exit_day,
                          research_start=None, research_end=None):
    """Return compact month grids for actual trade-plan and expiration dates.

    OPEN/EXIT are planned actions, never execution receipts. Weekends remain
    visible calendar dates; this helper never moves a supplied plan date or
    treats a weekday as proof that the exchange is open. At most six months
    are shown, without allocating empty intervening months before a far LEAPS.
    All action/event/expiry months are retained; research-only months are lower
    priority. A day can display every applicable event without overwriting one.
    """
    dates = {"event": _calendar_day(event), "today": _calendar_day(today),
             "entry": _calendar_day(entry_day), "exit": _calendar_day(exit_day),
             "short": _calendar_day(candidate.get("short_expiry")),
             "long": _calendar_day(candidate.get("long_expiry")),
             "research_start": _calendar_day(research_start),
             "research_end": _calendar_day(research_end)}
    if any(dates[key] is None for key in ("event", "today", "entry", "exit", "short", "long")):
        raise ValueError("Month calendar needs valid event, today, entry, exit and expiration dates.")
    short, long = dates["short"], dates["long"]
    if short >= long:
        raise ValueError("Long expiration must follow short expiration.")
    if dates["research_start"] and dates["research_end"] and dates["research_end"] < dates["research_start"]:
        raise ValueError("Research window end must not precede its start.")

    markers = {}
    def add(day, label, detail, color, subtitle=""):
        markers.setdefault(day, []).append((label, detail, color, subtitle))

    opening = (_calendar_contracts(candidate, long, "BUY TO OPEN") + "; " +
               _calendar_contracts(candidate, short, "SELL TO OPEN"))
    closing = (_calendar_contracts(candidate, short, "BUY TO CLOSE") + "; " +
               _calendar_contracts(candidate, long, "SELL TO CLOSE"))
    add(dates["entry"], "OPEN PLAN", opening + ". One calendar spread order; the date does not prove a fill.", "#4af6c3", "BUY later · SELL near")
    add(dates["exit"], "EXIT PLAN", closing + ". Close the spread before the announcement; verify the last open market session.", "#8bc2ff", "BUY back near · SELL later")
    add(dates["event"], "EARN", "Company earnings date. Announcement time must be verified; the pre-earnings plan exits before this event.", "#ff615a", "Already out before report")
    add(short, "SHORT EXP", "Near options expire. This is not the planned exit date; the pre-earnings plan has already closed.", "#bdc8d6", "Near options expire")
    add(long, "LONG EXP", "Later options expire. This is not the planned exit date; the pre-earnings plan has already closed.", "#fb8b1e", "Later options expire")
    if dates["research_start"]:
        add(dates["research_start"], "WATCH START", "Start reviewing historical RV and current calendar quotes. This is a research window, not an automatic entry.", "#b1a8e8")
    if dates["research_end"]:
        add(dates["research_end"], "WATCH END", "End of the selected research window; an entry still needs a suitable price and an explicit reviewed order.", "#b1a8e8")

    months = []
    for key in ("entry", "exit", "event", "short", "long", "research_start", "research_end"):
        day = dates[key]
        month = (day.year, day.month) if day else None
        if month and month not in months and len(months) < 6:
            months.append(month)
    months.sort()
    all_months = {(day.year, day.month) for day in markers}
    omitted = all_months.difference(months)
    month_blocks = []
    escape = lambda value: html.escape(str(value), quote=True)
    for year, month in months:
        title = f"{calendar.month_name[month]} {year}"
        cells = ['<div class="ec-month-row" role="row">']
        for label in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"):
            cells.append(f'<div class="ec-month-weekday" role="columnheader">{label}</div>')
        cells.append('</div>')
        for week in calendar.monthcalendar(year, month):
            cells.append('<div class="ec-month-row" role="row">')
            for weekday, number in enumerate(week):
                if not number:
                    cells.append('<div class="ec-day ec-empty" aria-hidden="true"></div>')
                    continue
                day = date(year, month, number)
                events = markers.get(day, [])
                classes = ["ec-day"]
                if weekday >= 5:
                    classes.append("ec-weekend")
                is_today = day == dates["today"]
                if is_today:
                    classes.append("ec-today")
                if dates["research_start"] and dates["research_end"] and dates["research_start"] <= day <= dates["research_end"]:
                    classes.append("ec-research")
                aria = f"{day:%A, %B %d, %Y}" + ("; today" if is_today else "")
                if events:
                    aria += "; " + "; ".join(label + ": " + detail for label, detail, _, _ in events)
                badges = "".join(
                    f'<div class="ec-month-mark" style="--ec-mark-color:{color}" title="{escape(detail)}">'
                    f'<b>{escape(label)}</b>' + (f'<span>{escape(subtitle)}</span>' if subtitle else "") + '</div>'
                    for label, detail, color, subtitle in events)
                today_label = '<span class="ec-today-label">TODAY</span>' if is_today else ""
                cells.append(f'<div class="{" ".join(classes)}" role="gridcell" data-date="{day.isoformat()}" '
                             f'data-weekday="{weekday}" aria-label="{escape(aria)}">'
                             f'<span class="ec-day-number">{number}{today_label}</span>{badges}</div>')
            cells.append('</div>')
        month_blocks.append(f'<section class="ec-month" aria-label="{escape(title)}"><h4>{escape(title)}</h4>'
                            f'<div class="ec-month-grid" role="grid" aria-label="{escape(title)}">{"".join(cells)}</div></section>')

    legend_specs = [("#4af6c3", "OPEN: buy later + sell near"),
                    ("#8bc2ff", "EXIT: buy back near + sell later"),
                    ("#ff615a", "EARNINGS: plan already closed"),
                    ("#bdc8d6", "SHORT EXP: near expiry"),
                    ("#fb8b1e", "LONG EXP: later expiry"),
                    ("#b1a8e8", "WATCH: research window")]
    legend = '<div class="ec-month-legend">' + "".join(
        f'<span class="ec-month-legend-item" style="--ec-mark-color:{color}">{escape(label)}</span>'
        for color, label in legend_specs) + '</div>'
    note = "Planned dates only; no orders are created here. Hover a label for the exact buy/sell actions. Verify market holidays and announcement timing."
    if omitted:
        note += " Research-only months omitted to keep the view compact; every trade action and expiration month is shown."
    return legend + '<div class="ec-months">' + "".join(month_blocks) + '</div><div class="ec-month-note">' + escape(note) + '</div>'

def _planned_exit_day(event):
    day = event - timedelta(days=1)
    while day.weekday() > 4:
        day -= timedelta(days=1)
    return day


def _opening_allowed(event, now=None):
    now = now or datetime.now(_ET)
    if now.tzinfo is None:
        return False
    now = now.astimezone(_ET)
    deadline = datetime.combine(_planned_exit_day(event), datetime.min.time().replace(hour=16), _ET)
    return now < deadline


def _timeline(candidate, event):
    exit_day = _planned_exit_day(event)
    names = " + ".join(dict.fromkeys(f"{leg['strike']:g} {leg['call_put']}" for leg in candidate["legs"]))
    watch_start, watch_end = event - timedelta(days=14), event - timedelta(days=7)
    entry_day = max(_today(), watch_start)
    while entry_day.weekday() > 4:
        entry_day += timedelta(days=1)
    entry_day = min(entry_day, exit_day)
    _section(f"{candidate['symbol']} · {names} · TRADE CALENDAR")
    st.html(calendar_month_markup(candidate, event, _today(), entry_day, exit_day, watch_start, watch_end))
    if entry_day < _today():
        st.info("The conservative entry/exit window has passed. This calendar is a plan for review; no new entry is proposed automatically.")
    steps = [
        ("1 · OPEN before earnings", f"Research {watch_start:%b %d}–{watch_end:%b %d} · 7–14 days before. Entry depends on price/history.", ""),
        ("2 · SELL nearer", f"{names} · {candidate['short_expiry']:%b %d, %Y} expiration · AFTER earnings", ""),
        ("3 · BUY later", f"{names} · {candidate['long_expiry']:%b %d, %Y} expiration · AFTER the short expiration", ""),
        ("4 · CLOSE all legs by", f"{exit_day:%a %b %d, %Y} · BEFORE earnings, even if the profit target has not been reached", "ec-exit"),
        ("5 · Earnings · be out", f"{event:%a %b %d, %Y} · this plan does not hold through the announcement", "ec-event"),
    ]
    st.html('<div class="ec-timeline">' + ''.join(
        f'<div class="ec-time {tone}"><b>{html.escape(label)}</b>{html.escape(detail)}</div>'
        for label, detail, tone in steps) + '</div>')
    st.caption("EXIT AS ONE ORDER: BUY_CLOSE the nearer short option(s) + SELL_CLOSE the later long option(s). Both opening expirations fall after the earnings date because the announcement time is unknown.")
    st.caption("Conservative exit: prior weekday. Verify the last open exchange session and company report time; this weekday plan does not model holidays. The 7–14-day research window is the guide's usual range, not an automatic entry signal.")
    with st.expander("Plan an earlier profit exit · optional"):
        seed = (candidate["symbol"], candidate["short_expiry"], candidate["long_expiry"], candidate.get("call_strike"), candidate.get("put_strike"))
        if st.session_state.get("_ec_plan_seed") != seed:
            st.session_state["ec_plan_entry"] = max(.01, round(candidate["spread_mid"], 2))
            st.session_state["_ec_plan_seed"] = seed
        controls = st.columns(2)
        entry = controls[0].number_input("Your entry debit / share", min_value=.01, step=.01, key="ec_plan_entry")
        target = controls[1].number_input("Planned profit target · %", min_value=1.0, max_value=300.0, value=25.0, step=5.0, key="ec_profit_target")
        credit = entry * (1 + target / 100)
        st.caption(f"A {target:g}% target on the entered debit means a closing net credit of {_money(credit)} per share / {_money(credit * 100)} per spread, before fees. The debit starts at the indicative mid; enter your actual filled debit when available. This is a plan, not an active exit order. The target may not be reached; close before earnings regardless.")


def _scenario(candidate, event):
    _section("WHAT IF? · BEFORE EARNINGS")
    controls = st.columns(3)
    last = event - timedelta(days=1)
    if last < _today():
        st.info("The pre-earnings model window has ended.")
        return
    valuation = controls[0].date_input("Model date", value=last, min_value=_today(), max_value=last, key="ec_model_date")
    near = controls[1].slider("Short IV shift · percentage points", -40, 40, 0, key="ec_near_iv")
    far = controls[2].slider("Long IV shift · percentage points", -40, 40, 0, key="ec_far_iv")
    spot = float(candidate["spot"])
    prices = [spot * (0.75 + i * 0.005) for i in range(101)]
    try:
        curve = scenario_curve(candidate, prices, valuation_date=valuation, near_iv_shift=near / 100,
                               far_iv_shift=far / 100)
        frame = pd.DataFrame(curve)
        x = "spot" if "spot" in frame else "stock_price"
        y = "pnl" if "pnl" in frame else "pnl_dollars"
        fig = go.Figure(go.Scatter(x=frame[x], y=frame[y], mode="lines", fill="tozeroy",
                                   line=dict(color="#fb8b1e", width=3), name="Modeled P/L"))
        fig.add_hline(y=0, line_color="#8390a0")
        fig.add_vline(x=spot, line_dash="dot", line_color="#4af6c3")
        fig.update_layout(height=320, margin=dict(l=65, r=12, t=15, b=55),
                          paper_bgcolor="#000", plot_bgcolor="#0e141d", font_color="#ddd",
                          modebar=dict(color="#c8d1dd", activecolor="#fb8b1e", bgcolor="#10151d"),
                          xaxis_title="Stock price on model date", yaxis_title="Modeled P/L · $ / one spread")
        fig.update_xaxes(tickfont_color="#ddd", title_font_color="#ddd", automargin=True)
        fig.update_yaxes(tickfont_color="#ddd", title_font_color="#ddd", automargin=True)
        st.plotly_chart(fig, width="stretch", key="ec_model_chart", theme=None)
    except (ValueError, KeyError) as exc:
        st.info(f"Model unavailable: {exc}")
    st.caption("Black–Scholes scenario, not a forecast, backtest or probability of profit. Each expiration's IV changes independently. Uses zero rate/dividend yield; calibrates changes to the observed mid debit with values floored at zero; excludes fees, American early exercise, discrete dividends, slippage and future IV term-structure changes. Before-earnings curves can differ sharply from expiration payoff diagrams.")


def _leg_greek_rows(legs):
    def display(value, spec=".3f"):
        try:
            number = float(value)
            return format(number, spec) if math.isfinite(number) else "—"
        except (TypeError, ValueError, OverflowError):
            return "—"

    rows = []
    for leg in legs:
        greeks = (leg.get("greeks") or {}) if leg.get("greeks_current") is not False else {}
        rows.append({
            "Action": "BUY later" if leg.get("action") == "BUY_OPEN" else "SELL near",
            "Expiry": leg["expiry"].isoformat(), "Type": leg["call_put"],
            "Strike": display(leg.get("strike"), "g"), "IV": display(greeks.get("iv"), ".1%"),
            "Delta": display(greeks.get("delta")), "Gamma": display(greeks.get("gamma"), ".5f"),
            "Theta/day": display(greeks.get("theta")), "Vega/IV pt": display(greeks.get("vega")),
            "Volume": display(leg.get("volume"), ".0f"), "Open interest": display(leg.get("open_interest"), ".0f"),
        })
    return rows


def _fresh_bundle(bundle, fingerprint, now=None):
    now = time.time() if now is None else now
    try:
        age = float(now) - float(bundle.get("previewed_at", 0)) if isinstance(bundle, dict) else math.inf
    except (ValueError, TypeError, OverflowError):
        return False
    return bool(isinstance(bundle, dict) and bundle.get("fingerprint") == fingerprint
                and math.isfinite(age) and 0 <= age < 120 and not bundle.get("consumed"))


def _account_label(account):
    last = str(account.get("accountId") or account.get("accountIdKey") or "")[-4:]
    return f"{account.get('accountName') or account.get('accountDesc') or 'Account'} · {last}"


def _calendar_quote_field(value, name):
    if not isinstance(value, dict):
        return None
    matches = [item for key, item in value.items() if str(key).casefold() == name.casefold()]
    if len(matches) > 1:
        raise ValueError("Conflicting duplicate fields in exact option quote.")
    return matches[0] if matches else None


def _calendar_quote_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _calendar_quote_identity(product):
    if str(_calendar_quote_field(product, "securityType") or "").upper() != "OPTN":
        raise ValueError("Exact option quote must identify an OPTN product.")
    root = str(_calendar_quote_field(product, "symbol") or "").strip().upper()
    kind = str(_calendar_quote_field(product, "callPut") or "").upper()
    parts = [_calendar_quote_number(_calendar_quote_field(product, key))
             for key in ("expiryYear", "expiryMonth", "expiryDay")]
    strike = _calendar_quote_number(_calendar_quote_field(product, "strikePrice"))
    if (not re.fullmatch(r"[A-Z][A-Z.\-]{0,5}", root) or kind not in {"CALL", "PUT"}
            or any(value is None or not value.is_integer() for value in parts)
            or strike is None or strike <= 0):
        raise ValueError("Exact option quote has incomplete product identity.")
    try:
        expiry = date(*(int(value) for value in parts))
    except (TypeError, ValueError):
        raise ValueError("Exact option quote has an invalid expiration.") from None
    return root, expiry, kind, strike


def _calendar_quote_batch(payload, wanted, *, now=None):
    """Validate one unique QuoteData record per exact requested contract.

    An explicit false adjustedFlag is required. Fresh metadata must come from
    QuoteData itself; no fallback to request/retrieval/last-trade timestamps.
    Supplied OSI, underlier, multiplier, contract-size or after-hours metadata
    must not contradict the already verified standard chain contract.
    """
    now = time.time() if now is None else now
    response = _calendar_quote_field(payload, "QuoteResponse")
    if not isinstance(response, dict) or _calendar_quote_field(response, "Messages"):
        raise ValueError("Exact option QuoteAPI response is missing or reports a problem.")
    rows = _calendar_quote_field(response, "QuoteData")
    rows = rows if isinstance(rows, list) else [rows]
    if len(rows) != len(wanted):
        raise ValueError("Exact option quotes do not cover every selected leg uniquely.")
    found = {}
    for row in rows:
        product = _calendar_quote_field(row, "Product")
        identity = _calendar_quote_identity(product)
        if identity not in wanted or identity in found:
            raise ValueError("Exact option quote identity is unexpected or duplicated.")
        details = _calendar_quote_field(row, "All")
        if not isinstance(details, dict):
            raise ValueError("Exact option quote is missing ALL quote details.")
        adjusted = _calendar_quote_field(details, "adjustedFlag")
        if str(adjusted).strip().lower() not in {"false", "0", "no", "n"}:
            raise ValueError("Exact option quote does not prove an unadjusted contract.")
        for source in (product, details):
            for key in ("adjustedFlag", "optionsAdjustedFlag", "adjusted", "nonstandard"):
                value = _calendar_quote_field(source, key)
                if value is not None and str(value).strip().lower() not in {"false", "0", "no", "n"}:
                    raise ValueError("Exact option quote has conflicting adjustment metadata.")
            for key in ("optionMultiplier", "contractSize", "multiplier"):
                value = _calendar_quote_field(source, key)
                if value is not None and _calendar_quote_number(value) != 100:
                    raise ValueError("Exact option quote contradicts the standard 100-share contract.")
        underlier = _calendar_quote_field(details, "optionUnderlier")
        if underlier not in (None, "") and str(underlier).strip().upper() != identity[0]:
            raise ValueError("Exact option quote underlier contradicts its product.")
        osi = _calendar_quote_field(details, "osiKey")
        if osi not in (None, ""):
            match = re.fullmatch(r"([A-Z][A-Z.\-]{0,5}?)-{0,5}(\d{6})([CP])(\d{8})",
                                 str(osi).strip().upper().replace(" ", ""))
            if (not match or match[1] != identity[0] or match[2] != identity[1].strftime("%y%m%d")
                    or match[3] != identity[2][0] or int(match[4]) / 1000 != identity[3]):
                raise ValueError("Exact option quote OSI contradicts its product.")
        status = str(_calendar_quote_field(row, "quoteStatus") or "").upper()
        stamp = _calendar_quote_number(_calendar_quote_field(row, "dateTimeUTC"))
        if stamp is not None and stamp > 100000000000:
            stamp /= 1000
        if (status != "REALTIME" or stamp is None or not 946684800 <= stamp <= 4102444800
                or not 0 <= now - stamp <= 120):
            raise ValueError("Exact option quote is not verified REALTIME within 120 seconds.")
        after_hours = _calendar_quote_field(row, "ahFlag")
        if after_hours is not None and str(after_hours).strip().lower() not in {"false", "0", "no", "n"}:
            raise ValueError("Exact option quote has conflicting after-hours metadata.")
        bid = _calendar_quote_number(_calendar_quote_field(details, "bid"))
        ask = _calendar_quote_number(_calendar_quote_field(details, "ask"))
        if bid is None or ask is None or not 0 < bid <= ask:
            raise ValueError("Exact option quote needs a positive noncrossed bid and ask.")
        found[identity] = {"bid": bid, "ask": ask, "quote_type": status, "quote_timestamp": stamp}
    if set(found) != set(wanted):
        raise ValueError("Exact option QuoteAPI response is incomplete.")
    return found


def _review_quote(client, touch_session, candidate):
    """Read/refetch exact selected legs and return strictly validated quotes."""
    current = _raw(client)
    if (current is None or getattr(current, "is_offline", False)
            or getattr(current, "is_yfinance_options_fallback", False)):
        raise ValueError("Exact calendar review requires the live E*TRADE client.")
    near = _chain(current, candidate["symbol"], candidate["short_expiry"], touch_session)
    far = _chain(current, candidate["symbol"], candidate["long_expiry"], touch_session)
    quote = quote_summary(current.get_quote(candidate["symbol"]))
    touch_session()
    if str(quote.get("symbol", "")).upper() != candidate["symbol"]:
        raise ValueError("Underlying quote symbol does not match the ticket.")
    call = next((leg["strike"] for leg in candidate["legs"] if leg["call_put"] == "CALL"), None)
    put = next((leg["strike"] for leg in candidate["legs"] if leg["call_put"] == "PUT"), None)
    analysis = build_calendar(symbol=candidate["symbol"], spot=quote["last"],
                              short_expiry=candidate["short_expiry"], long_expiry=candidate["long_expiry"],
                              earnings_date=candidate["earnings_date"], near_rows=near, far_rows=far,
                              call_strike=call, put_strike=put)
    if any(leg.get("source") != "ETRADE" for leg in analysis["legs"]):
        raise ValueError("Public chain data cannot authorize calendar order review.")
    wanted = {(leg["root"], leg["expiry"], leg["call_put"], leg["strike"]) for leg in analysis["legs"]}
    symbols = ",".join(f"{root}:{expiry.year}:{expiry.month}:{expiry.day}:{kind}:{strike:g}"
                       for root, expiry, kind, strike in sorted(wanted))
    payload = current.get_quote(symbols)
    touch_session()
    exact = _calendar_quote_batch(payload, wanted, now=time.time())
    selected = []
    for leg in analysis["legs"]:
        identity = leg["root"], leg["expiry"], leg["call_put"], leg["strike"]
        selected.append(dict(leg, **exact[identity]))
    fresh = build_calendar(symbol=candidate["symbol"], spot=quote["last"],
                           short_expiry=candidate["short_expiry"], long_expiry=candidate["long_expiry"],
                           earnings_date=candidate["earnings_date"],
                           near_rows=[leg for leg in selected if leg["expiry"] == candidate["short_expiry"]],
                           far_rows=[leg for leg in selected if leg["expiry"] == candidate["long_expiry"]],
                           call_strike=call, put_strike=put)
    if not fresh.get("order_eligible"):
        raise ValueError("Exact-leg live quotes failed the calendar order checks.")
    return fresh


def _verify_closing_positions(client, touch_session, candidate, accounts, quantity):
    """Require actual signed inventory for every exact closing leg in each account."""
    for account in accounts:
        positions = _raw(client).get_portfolio(account)
        touch_session()
        inventory = {}
        for row in positions:
            product = row.get("Product") or row.get("product") or {}
            complete = row.get("Complete") or row.get("complete") or {}
            evidence = [item for item in (row, product, complete) if isinstance(item, dict)]
            multipliers = [item[k] for item in evidence for k in ("optionMultiplier", "contractSize", "multiplier") if k in item]
            adjusted = [item[k] for item in evidence for k in ("adjustedFlag", "optionsAdjustedFlag", "nonstandard") if k in item]
            try:
                expiry = date(int(product["expiryYear"]), int(product["expiryMonth"]), int(product["expiryDay"]))
                identity = (str(product.get("symbol", "")).upper(), expiry,
                            str(product.get("callPut", "")).upper(), float(product["strikePrice"]))
                amount = float(row["quantity"])
                if (str(product.get("securityType", "")).upper() != "OPTN"
                        or not math.isfinite(amount) or not amount.is_integer()
                        or not multipliers or any(float(value) != 100 for value in multipliers)
                        or any(str(value).strip().lower() not in {"false", "0", "no", "n"} for value in adjusted)):
                    continue
                osi = str(row.get("osiKey") or product.get("osiKey") or "").replace(" ", "").upper()
                if osi:
                    match = re.fullmatch(r"(.+?)(\d{6})([CP])(\d{8})", osi)
                    if (not match or match[1].rstrip("-") != identity[0]
                            or match[2] != expiry.strftime("%y%m%d") or match[3] != identity[2][:1]
                            or int(match[4]) / 1000 != identity[3]):
                        continue
                side = str(row.get("positionType") or row.get("longOrShort") or "").upper()
                if side == "SHORT":
                    amount = -abs(amount)
                elif side == "LONG":
                    if amount < 0:
                        continue
                elif amount >= 0:
                    continue  # Positive quantity without a side cannot prove long inventory.
                if not math.isfinite(amount):
                    continue
                inventory[identity] = inventory.get(identity, 0) + amount
            except (KeyError, ValueError, TypeError):
                continue
        for leg in candidate["legs"]:
            key = (candidate["symbol"], leg["expiry"], leg["call_put"], leg["strike"])
            signed = inventory.get(key, 0)
            if signed * leg["sign"] < quantity:
                raise ValueError("Matching signed option holdings do not cover every closing leg and quantity in every selected account.")


def _bridge_ticket(candidate, quantity=1, limit_price=None, *, closing=False):
    return {
        "symbol": candidate["symbol"],
        "limit_price": candidate["spread_mid"] if limit_price is None else limit_price,
        "price_type": "NET_CREDIT" if closing else "NET_DEBIT", "order_term": "GOOD_FOR_DAY",
        "research_only": bool(candidate.get("research_stale")),
        "source_status": "EARNINGS CALENDAR // VERIFY EVENT AND EXIT PLAN",
        "legs": [{"security_type": "OPTN", "symbol": leg.get("root") or candidate["symbol"],
                  "action": {"BUY_OPEN": "SELL_CLOSE", "SELL_OPEN": "BUY_CLOSE"}[leg["action"]] if closing else leg["action"],
                  "quantity": quantity, "expiration": leg["expiry"].isoformat(),
                  "option_type": leg["call_put"], "strike": leg["strike"]}
                 for leg in candidate["legs"]],
    }


def _orders(client, touch_session, candidate, prefs, hydrated, vault_key, confirmed_event):
    _section("BROKER REVIEW · ATOMIC CALENDAR LIMIT ORDER")
    from src.bridge_tickets import render_send_to_bridge
    bridge_seed = tuple((leg["osi"], leg["action"], leg["strike"], leg["expiry"]) for leg in candidate["legs"])
    same_ticket = st.session_state.get("_ec_order_seed") == bridge_seed
    render_send_to_bridge(
        _bridge_ticket(candidate, st.session_state.get("ec_quantity", 1) if same_ticket else 1,
                       st.session_state.get("ec_limit") if same_ticket else None,
                       closing=same_ticket and st.session_state.get("ec_order_action") == "Close matching calendar"),
        "EARNINGS CALENDARS", "ec_bridge",
    )
    if st.session_state.get("_ec_order_error"):
        st.error(st.session_state["_ec_order_error"])
    if not hydrated:
        st.info("Restore browser preferences before selecting trading accounts.")
        return
    if not _live(client):
        st.info("Connect E*TRADE in the Terminal to preview and send. Public data is analysis only.")
        return
    accounts = st.session_state.get("etrade_accounts") or []
    if not accounts:
        try:
            accounts = client.list_accounts()
            touch_session()
        except Exception:
            st.warning("Account inventory is unavailable. Reconnect E*TRADE to retry.")
            return
    by_key = {str(a["accountIdKey"]): a for a in accounts if isinstance(a, dict) and a.get("accountIdKey")}
    if not by_key:
        st.info("No eligible accounts loaded.")
        return
    seed = tuple((leg["osi"], leg["action"], leg["strike"], leg["expiry"]) for leg in candidate["legs"])
    if st.session_state.get("_ec_order_seed") != seed:
        st.session_state["ec_limit"] = max(.01, round(candidate["spread_mid"], 2))
        st.session_state["_ec_order_seed"] = seed
        st.session_state.pop("_ec_review", None)
        st.session_state.pop("ec_confirm_send", None)
    memory = prefs.get("accounts")
    defaults = [k for k, a in by_key.items() if str(a.get("accountId", "")).endswith("5474")]
    if "_ec_accounts_memory" not in st.session_state:
        st.session_state["_ec_accounts_memory"] = defaults if memory is None else memory
    saved = [k for k in st.session_state["_ec_accounts_memory"] if k in by_key]
    st.session_state["ec_accounts"] = [k for k in st.session_state["ec_accounts"] if k in by_key] if "ec_accounts" in st.session_state else saved
    closing = st.radio("Order action", ["Open calendar", "Close matching calendar"], horizontal=True, key="ec_order_action") == "Close matching calendar"
    cols = st.columns([2, 1, 1, 1])
    account_keys = cols[0].multiselect("Accounts", list(by_key), key="ec_accounts", format_func=lambda k: _account_label(by_key[k]))
    st.session_state["_ec_accounts_memory"] = list(account_keys)
    if hydrated:
        _save_preferences(vault_key, prefs, accounts=account_keys, symbol=candidate["symbol"])
    quantity = cols[1].number_input("Spreads per account", 1, 500, 1, key="ec_quantity")
    limit = cols[2].number_input("Net credit limit / share" if closing else "Net debit limit / share", min_value=.01, step=.01, key="ec_limit")
    budget = cols[3].number_input("Debit budget / account", 1.0, value=1000.0, step=100.0, key="ec_budget")
    direction = "credit" if closing else "debit"
    st.caption(f"{len(candidate['legs'])} legs as one DAY order · {_money(limit * 100 * quantity)} {direction} per account, before broker charges · {_money(limit * 100 * quantity * len(account_keys))} across selected accounts.")
    fingerprint = review_fingerprint(candidate, quantity=quantity, limit_price=limit, order_term="GOOD_FOR_DAY", account_keys=account_keys, closing=closing)
    broker_session = hashlib.sha256(str(st.session_state.get("etrade_access_token", "")).encode()).hexdigest()
    fingerprint = (fingerprint, confirmed_event, budget, broker_session)
    bundle = st.session_state.get("_ec_review")
    if bundle and not _fresh_bundle(bundle, fingerprint):
        st.session_state.pop("_ec_review", None)
        st.session_state.pop("ec_confirm_send", None)
        bundle = None
    window_open = closing or _opening_allowed(candidate["earnings_date"])
    if not window_open:
        st.warning("The conservative pre-earnings exit session has ended. New openings are disabled; close any matching position instead.")
    can_requote = (not candidate.get("research_stale") and all(
        leg.get("source") == "ETRADE" and leg.get("identity_valid") and leg.get("standard")
        and leg.get("multiplier") == 100 and not leg.get("adjusted") for leg in candidate["legs"]))
    blocked = not window_open or not account_keys or not confirmed_event or not can_requote or (not closing and limit * 100 * quantity > budget) or not hydrated
    if not confirmed_event:
        st.info("Verify the earnings date and exit plan above before broker review.")
    if st.button("1 · REFRESH EXACT LEGS & PREVIEW", key="ec_preview", disabled=blocked, type="primary"):
        st.session_state.pop("_ec_review", None)
        st.session_state.pop("ec_confirm_send", None)
        st.session_state.pop("_ec_order_error", None)
        try:
            fresh_candidate = _review_quote(client, touch_session, candidate)
            if not closing and not _opening_allowed(candidate["earnings_date"]):
                raise ValueError("The conservative exit cutoff passed during quote refresh; no opening preview is allowed.")
            if closing:
                _verify_closing_positions(client, touch_session, candidate, account_keys, quantity)
            previews = {}
            started = time.time()
            for account in account_keys:
                payload = build_calendar_preview_payload(fresh_candidate, quantity=quantity, limit_price=limit, order_term="GOOD_FOR_DAY", closing=closing)
                response = client.preview_order(account, payload)
                touch_session()
                details = preview_details(response)
                if details.get("preview_id") in (None, "") or any("ERROR" in str(m).upper() for m in details.get("messages", [])):
                    raise ValueError("Broker preview was rejected or returned no preview ID.")
                previews[account] = {"payload": build_place_payload(payload, details["preview_id"]), "details": details}
            st.session_state["_ec_review"] = dict(fingerprint=fingerprint, previewed_at=started, previews=previews, consumed=False)
        except Exception as exc:
            st.error(f"Preview blocked: {exc}")
    bundle = st.session_state.get("_ec_review")
    if _fresh_bundle(bundle, fingerprint):
        for account, review in bundle["previews"].items():
            details = review["details"]
            st.caption(f"{_account_label(by_key[account])} · Preview {details['preview_id']} · Broker estimated value {_money(details.get('total_order_value'))} · Commission {_money(details.get('estimated_commission'))}")
            for msg in details.get("messages", []):
                st.warning(str(msg))
        confirmed = st.checkbox(f"I confirm these legs, {direction} limit, quantity and accounts for a live order.", key="ec_confirm_send")
        if st.button("2 · SEND LIVE CALENDAR ORDER", key="ec_send", disabled=not confirmed or blocked, type="primary"):
            if not _fresh_bundle(st.session_state.get("_ec_review"), fingerprint) or not confirmed:
                return
            try:
                _require_access()
                _review_quote(client, touch_session, candidate)
                if closing:
                    _verify_closing_positions(client, touch_session, candidate, account_keys, quantity)
                if not closing and not _opening_allowed(candidate["earnings_date"]):
                    raise ValueError("The conservative pre-earnings exit cutoff has passed; opening was blocked.")
                if not _fresh_bundle(bundle, fingerprint):
                    raise ValueError("Preview expired during the quote refresh; preview again.")
                # Consume before sending: no automatic resend after timeout or partial batch.
                bundle["consumed"] = True
                results = []
                for account in account_keys:
                    if (time.time() - bundle["previewed_at"] >= 120
                            or (not closing and not _opening_allowed(candidate["earnings_date"]))):
                        results.append({"Account": _account_label(by_key[account]), "Order ID": "", "Status": "Not sent · preview or entry window expired; remaining batch stopped"})
                        break
                    try:
                        response = client.place_order(account, bundle["previews"][account]["payload"])
                        touch_session()
                        order_id = extract_order_id(response)
                        if order_id in (None, ""):
                            raise ValueError("No order ID returned; check broker orders before retrying.")
                        results.append({"Account": _account_label(by_key[account]), "Order ID": str(order_id), "Status": "Submitted · fill unconfirmed"})
                    except Exception:
                        results.append({"Account": _account_label(by_key[account]), "Order ID": "", "Status": "Uncertain / failed · check E*TRADE; batch stopped"})
                        break
                st.session_state["_ec_send_receipt"] = results
                st.session_state.pop("_ec_review", None)
                st.session_state.pop("ec_confirm_send", None)
                st.rerun()
            except Exception as exc:
                st.session_state.pop("_ec_review", None)
                st.session_state.pop("ec_confirm_send", None)
                st.session_state["_ec_order_error"] = f"Send blocked: {exc}"
                st.rerun()
    if st.session_state.get("_ec_send_receipt"):
        st.dataframe(pd.DataFrame(st.session_state["_ec_send_receipt"]), hide_index=True, width="stretch")
    st.caption("A submitted limit order can queue or fill. No automatic entries, exits or retries. Close mode verifies the matching long and short contracts in each account before preview/send. Monitor fills and close before earnings; submission is not a fill.")


def _compare_expirations(market, symbol, spot, event, short, near_rows, far_dates, selected, touch_session):
    if st.button("COMPARE NEXT FOUR LONG EXPIRATIONS", key="ec_compare_expirations"):
        rows = []
        with st.spinner("Comparing the same strikes across expiration gaps…"):
            for far in far_dates[:4]:
                try:
                    far_rows = _chain(market, symbol, far, touch_session)
                    setup = build_calendar(symbol=symbol, spot=spot, earnings_date=event,
                                           short_expiry=short, long_expiry=far,
                                           near_rows=near_rows, far_rows=far_rows,
                                           call_strike=selected.get("CALL"), put_strike=selected.get("PUT"))
                    rows.append({"Long expires": far, "Gap · days": (far-short).days,
                                 "Mid cost / spread": setup["spread_mid"] * 100,
                                 "Natural cost / spread": setup["spread_ask"] * 100,
                                 "RV · %": setup["rv_pct"],
                                 "Net theta / day": setup["net_greeks"].get("theta"),
                                 "Net vega / IV point": setup["net_greeks"].get("vega"),
                                 "Status": "Indicative quotes"})
                except Exception:
                    rows.append({"Long expires": far, "Gap · days": (far-short).days,
                                 "Status": "Unavailable · no matched, verified quotes"})
        st.session_state["_ec_comparison"] = {
            "scope": (symbol, event, short, tuple(selected.items())), "rows": rows,
            "at": time.time(),
        }
    comparison = st.session_state.get("_ec_comparison")
    if comparison and comparison["scope"] == (symbol, event, short, tuple(selected.items())):
        st.dataframe(pd.DataFrame(comparison["rows"]), hide_index=True, width="stretch")
        st.caption("Same short expiration and strikes; only the long date changes. Indicative snapshot, not a profit ranking. No history-based RV threshold is available for these exact gaps.")


def _builder(snapshot, client, touch_session, prefs, hydrated, vault_key):
    _section("PICK A TICKER · CHOOSE YOUR TWO EXPIRATIONS")
    pending = st.session_state.pop("_ec_pending_symbol", None)
    if pending:
        st.session_state.pop("ec_builder_ticker", None)
        st.session_state["_ec_symbol"] = pending
    symbol = smart_ticker_selector(st.selectbox, label="Ticker / company", current=st.session_state.get("_ec_symbol", prefs.get("symbol", "AAPL")), key="ec_builder_ticker")
    st.session_state["_ec_symbol"] = symbol
    scan_selection = st.session_state.get("_ec_pending_calendar")
    if scan_selection and scan_selection.get("symbol") != symbol:
        st.session_state.pop("_ec_pending_calendar", None)
        scan_selection = None
    if not symbol or len(symbol) > 15 or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-" for c in symbol):
        st.info("Choose a valid ticker.")
        return
    if hydrated:
        _save_preferences(vault_key, prefs, symbol=symbol)
    market = _raw(client) if _live(client) else options_market_client(client)
    source = "E*TRADE" if _live(client) else "Yahoo public / delayed"
    refresh = st.button("REFRESH TICKER NOW", key="ec_load_market", help="Selected-ticker research refreshes automatically every minute while this tab is open.")
    cache = st.session_state.get("_ec_market")
    same_scope = bool(cache and cache.get("symbol") == symbol and cache.get("source") == source)
    last_attempt = st.session_state.get("_ec_market_attempt", {})
    due = not same_scope or time.time() - cache.get("loaded_at", 0) >= 60
    retry_ready = last_attempt.get("scope") != (symbol, source) or time.time() - last_attempt.get("at", 0) >= 60
    if refresh or scan_selection or (due and retry_ready):
        st.session_state["_ec_market_attempt"] = {"scope": (symbol, source), "at": time.time()}
        try:
            with st.spinner("Automatically loading ticker, earnings and expirations…"):
                if _live(client) and callable(getattr(market, "_get", None)):
                    payload = market._get(f"/v1/market/quote/{symbol}", {"detailFlag": "ALL", "requireEarningsDate": "true"})
                else:
                    payload = market.get_quote(symbol)
                quote = quote_summary(payload)
                if str(quote.get("symbol", "")).upper() != symbol:
                    raise ValueError("Quote symbol does not match the selected ticker.")
                expiries = sorted({date(*x) for x in option_expiration_dates(market.get_option_expirations(symbol)) if date(*x) >= _today()})
                if _live(client):
                    touch_session()
                records = (payload.get("QuoteResponse") or {}).get("QuoteData") or []
                records = records if isinstance(records, list) else [records]
                matching = [r for r in records if isinstance(r, dict) and (r.get("Product") or {}).get("symbol") == symbol]
                broker_event = parse_date((matching[0].get("All") or {}).get("nextEarningDate")) if len(matching) == 1 else None
                cache = dict(symbol=symbol, quote=quote, expiries=expiries, loaded_at=time.time(), source=source,
                             broker_event=broker_event, stale=False)
                st.session_state["_ec_market"] = cache
                st.session_state.pop("_ec_chains", None)
                if refresh or not same_scope:
                    st.session_state.pop("_ec_review", None)
        except Exception as exc:
            if same_scope:
                cache = dict(cache, stale=True)
                st.session_state["_ec_market"] = cache
            else:
                cache = None
            st.error(f"Automatic market refresh unavailable: {exc}")
    elif not same_scope:
        cache = None
    event, event_row = _ticker_earnings(snapshot, symbol)
    if cache and cache.get("broker_event") and cache["broker_event"] >= _today():
        event = cache["broker_event"]
        event_row = {"source": "E*TRADE selected-ticker pull", "status": "Provider date · announcement time unknown"}
    cols = st.columns([1, 2])
    event_key = "ec_event_" + symbol
    default_key = "_ec_event_default_" + symbol
    suggested = event or _today() + timedelta(days=14)
    previous_suggestion = st.session_state.get(default_key)
    if previous_suggestion is not None and previous_suggestion != suggested:
        for previous_day in (st.session_state.get(event_key), suggested):
            previous_day = parse_date(previous_day)
            if previous_day:
                st.session_state["ec_verified_" + symbol + "_" + previous_day.isoformat()] = False
        st.session_state.pop("_ec_review", None)
        st.session_state.pop("ec_confirm_send", None)
        st.warning(f"The provider earnings date changed to {suggested:%b %d, %Y}. Verify the date and exit plan again; any manual date is retained for review.")
    if scan_selection:
        if parse_date(scan_selection.get("earnings_date")) == suggested:
            st.session_state[event_key] = suggested
            st.session_state["ec_verified_" + symbol + "_" + suggested.isoformat()] = False
        else:
            st.warning("The provider earnings date changed since the scan. Review the current date and a newly built setup.")
            st.session_state.pop("_ec_pending_calendar", None)
            scan_selection = None
    if event_key not in st.session_state or st.session_state[event_key] == st.session_state.get(default_key):
        st.session_state[event_key] = suggested
    st.session_state[default_key] = suggested
    event = cols[0].date_input("Earnings date · verify", key=event_key)
    cols[1].caption(f"Source: {event_row.get('source', 'No upcoming date · manual date required')} · {event_row.get('status', 'unverified')}\n\nThe engine fills provider dates automatically. Verify the company announcement and session; a date shown without a provider is a planning placeholder.")
    confirmed_event = st.checkbox("I verified the earnings date and will close before the announcement.", key="ec_verified_" + symbol + "_" + event.isoformat())
    history = history_for_ticker(snapshot, symbol)
    if history:
        with st.expander(f"{symbol} · {len(history)} historical SO trades · strategy scorecard"):
            st.dataframe(_scorecard(history), hide_index=True, width="stretch")
    if not cache or cache["symbol"] != symbol:
        st.info("Automatic market data is unavailable. The engine retries after a minute; REFRESH TICKER NOW retries immediately.")
        return
    if cache.get("stale"):
        st.warning("Showing the prior market snapshot after a refresh failure. Live review is disabled until refresh succeeds.")
    spot = float(cache["quote"]["last"])
    st.caption(f"{cache['source']} · {cache['quote'].get('description', symbol)} · Stock {_money(spot)} · Retrieved {datetime.fromtimestamp(cache['loaded_at'], _ET):%I:%M:%S %p ET}; retrieval time is not a quote freshness guarantee.")
    near_dates = [x for x in cache["expiries"] if x > event and x > _today()]
    if len(near_dates) < 2 or event <= _today():
        st.info("Need future earnings and at least two listed expirations after that date.")
        return
    if scan_selection:
        requested_short = parse_date(scan_selection.get("short_expiry"))
        requested_long = parse_date(scan_selection.get("long_expiry"))
        if requested_short in near_dates[:-1] and requested_long in near_dates and requested_long > requested_short:
            st.session_state["ec_short_" + symbol + event.isoformat()] = requested_short
            st.session_state["ec_long_" + symbol + requested_short.isoformat()] = requested_long
            st.session_state["ec_calendar_type"] = "Call calendar" if scan_selection["call_put"] == "CALL" else "Put calendar"
        else:
            st.warning("The scanned expirations are no longer listed. Review the available dates below.")
            st.session_state.pop("_ec_pending_calendar", None)
            scan_selection = None
    cols = st.columns(3)
    short = cols[0].selectbox("SELL · nearer expiration", near_dates[:-1], key="ec_short_" + symbol + event.isoformat())
    far_dates = [x for x in cache["expiries"] if x > short]
    long = cols[1].selectbox("BUY · later expiration", far_dates, index=min(range(len(far_dates)), key=lambda i: abs((far_dates[i] - short).days - 14)), key="ec_long_" + symbol + short.isoformat())
    mode = cols[2].selectbox("Calendar type", ["Call calendar", "Put calendar", "Double calendar · put + call"], key="ec_calendar_type")
    chain_key = (symbol, short, long, source)
    chains = st.session_state.get("_ec_chains")
    if chains is None or chains["key"] != chain_key:
        try:
            with st.spinner("Loading the two expiration chains…"):
                chains = dict(key=chain_key, near=_chain(market, symbol, short, touch_session), far=_chain(market, symbol, long, touch_session), loaded_at=time.time())
                st.session_state["_ec_chains"] = chains
        except Exception as exc:
            st.error(f"Option chains unavailable: {exc}")
            return
    controls = st.columns(2)
    selected = {}
    for idx, kind in enumerate(["PUT", "CALL"] if mode.startswith("Double") else ["PUT" if mode.startswith("Put") else "CALL"]):
        a = {float(r["strike"]) for r in chains["near"] if r.get("call_put") == kind}
        b = {float(r["strike"]) for r in chains["far"] if r.get("call_put") == kind}
        strikes = sorted(a & b)
        if not strikes:
            st.info(f"No matching {kind} strikes in both expiration chains.")
            return
        target = spot * (0.99 if kind == "PUT" and mode.startswith("Double") else 1.01 if kind == "CALL" and mode.startswith("Double") else 1)
        strike_key = "ec_strike_" + kind + str(chain_key)
        if scan_selection and scan_selection["call_put"] == kind:
            if scan_selection["strike"] in strikes:
                st.session_state.pop(strike_key, None)
                target = scan_selection["strike"]
            else:
                st.warning("The scanned strike is no longer available on both dates. Review the current strike selection.")
        selected[kind] = controls[idx].selectbox(f"{kind} strike · same on both dates", strikes, index=min(range(len(strikes)), key=lambda i: abs(strikes[i] - target)), key=strike_key)
    st.session_state.pop("_ec_pending_calendar", None)
    try:
        candidate = build_calendar(symbol=symbol, spot=spot, short_expiry=short, long_expiry=long, earnings_date=event, near_rows=chains["near"], far_rows=chains["far"], call_strike=selected.get("CALL"), put_strike=selected.get("PUT"))
    except ValueError as exc:
        st.info(str(exc))
        return
    if cache.get("stale"):
        candidate["order_eligible"] = False
        candidate["research_stale"] = True
    st.caption("AUTOMATIC SETUP · first listed expiration after earnings, later expiration nearest two weeks beyond it, and strikes nearest spot. These are starting points for review, not a signal to trade. Selected-ticker research refreshes every 60 seconds while active.")
    _compare_expirations(market, symbol, spot, event, short, chains["near"], far_dates, selected, touch_session)
    _timeline(candidate, event)
    _cards([("Indicative mid debit / spread", _money(candidate["spread_mid"] * 100)),
            ("Natural entry debit / spread", _money(candidate["spread_ask"] * 100)),
            ("Relative value · mid / stock", f"{candidate['rv_pct']:.3f}%"),
            ("Expiration gap", f"{(long - short).days} days")])
    for leg in candidate["legs"]:
        buy = leg.get("action") == "BUY_OPEN" or leg.get("sign", 0) > 0
        action = "BUY later" if buy else "SELL nearer"
        st.html(f'<div class="ec-leg {"ec-buy" if buy else ""}"><b>{action}</b> · {leg["expiry"]:%b %d, %Y} · {leg["strike"]:g} {leg["call_put"]} · Bid {_money(leg.get("bid"))} / Ask {_money(leg.get("ask"))}</div>')
    for warning in candidate.get("warnings", []):
        st.warning(str(warning))
    greek_rows = [{"Greek": k.title(), "Net · one spread, 100 multiplier": v} for k, v in candidate.get("net_greeks", {}).items()]
    with st.expander("Greeks, IV and liquidity · each exact leg"):
        st.dataframe(pd.DataFrame(greek_rows), hide_index=True, width="stretch")
        st.dataframe(pd.DataFrame(_leg_greek_rows(candidate["legs"])), hide_index=True, width="stretch")
        st.caption("Leg Greeks are broker values per share; net Greeks apply buy/sell signs and the 100-share multiplier. IV is a percentage. — means missing or marked noncurrent. Volume and open interest are snapshots.")
    with st.expander("Contract source audit · exact broker fields"):
        st.dataframe(pd.DataFrame(candidate["legs"]), hide_index=True, width="stretch")
    st.caption("Midpoints are indicative and may not fill. Natural debit = long asks − short bids. This history lacks comparable entry RV and expiration gaps, so a historical win rate is not used as a buy signal.")
    _scenario(candidate, event)
    _orders(client, touch_session, candidate, prefs, hydrated, vault_key, confirmed_event)


@st.fragment(run_every="60s")
def render_earnings_calendars(client, touch_session, *, vault_key="default") -> None:
    _require_access()
    st.html(_CSS)
    with st.container(key="earnings_calendar_workspace"):
        prefs, hydrated = _preferences(vault_key)
        if not hydrated:
            st.caption("Restoring this browser's calendar preferences…")
        snapshot = _sheet_data()
        if _live(client) and callable(getattr(_raw(client), "_get", None)):
            previous_job = st.session_state.get("_ec_broker_earnings")
            before_attempt = (previous_job or {}).get("last_attempt")
            snapshot, job = refresh_broker_earnings(snapshot, _raw(client), previous_job)
            st.session_state["_ec_broker_earnings"] = job
            if job.get("last_attempt") != before_attempt:
                touch_session()
            progress = snapshot.get("broker_earnings", {})
            retry = f" · retry {job.get('retry_cursor', 0)}/{len(job.get('retry_symbols', []))}" if job.get("phase") == "retry" else ""
            st.caption(f"AUTOMATIC E*TRADE EARNINGS · {progress.get('done', 0)}/{progress.get('total', 0)} history tickers checked · {progress.get('phase', 'waiting')}{retry} · {progress.get('review_count', 0)} require review · one 25-ticker batch per minute while this tab is open; new cycle every 6 hours.")
        # A pending radar selection changes the mode before the radio is created.
        if st.session_state.get("_ec_pending_symbol"):
            st.session_state["ec_view"] = "Build a calendar"
        view = st.radio("Workspace", ["Earnings radar", "Build a calendar", "History & lookup", "Learn visually"], horizontal=True, key="ec_view", label_visibility="collapsed")
        if view == "Earnings radar":
            _radar(snapshot, client, touch_session)
        elif view == "Build a calendar" and not hydrated:
            st.info("Restoring saved preferences before opening the builder…")
        elif view == "Build a calendar":
            _builder(snapshot, client, touch_session, prefs, hydrated, vault_key)
        elif view == "History & lookup":
            _history(snapshot)
        else:
            _learn()

        if hydrated:
            token = hashlib.sha256(str(vault_key).encode()).hexdigest()[:24]
            current = st.session_state.get(st.session_state["_ec_preference_key"], prefs)
            _MEMORY(storage_key="raj-terminal-earnings-calendars-v1:" + token,
                    server_state=current, mode="write", hydrated=True,
                    key="ec_memory_writer_" + token, default=None)
