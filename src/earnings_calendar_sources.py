"""Read-only SteadyOptions Sheets history for the earnings-calendar workspace.

OWNERSHIP: this feature alone owns these imports, normalization and statistics.
No Google sharing changes, subscriber-data source files or broker writes occur.
"""

from __future__ import annotations

import copy
import csv
from datetime import date, datetime, timedelta, timezone
import io
import math
import re
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


SHEET_ID = "1t3mYI6bgWKf-Bq_JmvrxZZf_OyZAwJzviHftEVu348g"
SHEET_URL = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"
HISTORY_GID = 1681682304
EARNINGS_GID = 1991498735
HISTORY_HEADERS = ("Entry Date", "Exit Date", "Held", "Trade", "P/L", "Portfolio Value")
EARNINGS_HEADERS = ("Ticker", "Company", "Earnings Date", "Days Until Earnings", "Status", "Source", "Last Pulled (ET)", "Detail")
KNOWN_MINIMUM_COUNTS = dict(zip(range(2026, 2010, -1), (226, 136, 187, 282, 215, 270, 194, 232, 161, 138, 127, 129, 150, 186, 271, 90)))
ET = ZoneInfo("America/New_York")
_SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-^$]{0,14}$")
_PERCENT = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)%$")


class SheetDataError(ValueError):
    """A source is unavailable or incomplete; keep its previous valid snapshot."""


def _text(value):
    return "" if value is None else str(value).strip()


def parse_date(value):
    """Accept the actual en-US Sheet dates, ISO dates and native date serials."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if math.isfinite(value) and 1 <= value <= 100000:
            return date(1899, 12, 30) + timedelta(days=int(value))
        return None
    text = _text(value)
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def parse_pl(value):
    """P/L is a fraction; plain text without a percent sign is ambiguous."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if math.isfinite(value) else None
    text = _text(value)
    return float(text[:-1]) / 100 if _PERCENT.fullmatch(text) else None


def parse_history_grid(values, *, minimum_counts=None):
    """Flatten every six-field yearly block, preserving repeated real trades."""
    if not values or len(values) < 2:
        raise SheetDataError("History has no completed yearly tables.")
    header = list(values[0])
    while header and not _text(header[-1]):
        header.pop()
    if not header or (len(header) + 1) % 7:
        raise SheetDataError("History yearly table headers are incomplete.")
    trades, seen_years = [], set()
    for start in range(0, len(header), 7):
        if tuple(_text(x) for x in header[start:start + 6]) != HISTORY_HEADERS:
            raise SheetDataError(f"History header changed at column {start + 1}.")
        if start + 6 < len(header) and any(len(row) > start + 6 and _text(row[start + 6]) for row in values):
            raise SheetDataError("Unexpected content between yearly history tables.")
        block, year = [], None
        for row_number, source in enumerate(values[1:], 2):
            row = list(source[start:start + 6])
            row += [""] * (6 - len(row))
            if not any(_text(x) for x in row):
                continue
            if any(not _text(x) or re.match(r"^(#|Loading(?:\.{3}|…)?$)", _text(x), re.I) for x in row):
                raise SheetDataError(f"History import is incomplete at row {row_number}, column {start + 1}.")
            entry, exit_date = parse_date(row[0]), parse_date(row[1])
            if exit_date is None:
                raise SheetDataError(f"History exit date is invalid at row {row_number}, column {start + 1}.")
            if year is not None and exit_date.year != year:
                raise SheetDataError("A yearly history table mixes exit years.")
            year = exit_date.year
            description = _text(row[3])
            pieces = description.split(None, 1)
            tickers = pieces[0].upper().split("/")
            if len(pieces) != 2 or not tickers or any(not _SYMBOL.fullmatch(ticker) for ticker in tickers):
                raise SheetDataError(f"History ticker or strategy is invalid at row {row_number}.")
            held = re.fullmatch(r"(\d+)\s+Days?", _text(row[2]), re.I)
            try:
                portfolio = float(_text(row[5]).replace(",", ""))
                if not math.isfinite(portfolio):
                    portfolio = None
            except ValueError:
                portfolio = None
            issues = []
            if entry is None:
                issues.append("Source entry date is invalid; original text retained.")
            elif entry > exit_date:
                issues.append("Source entry date follows exit date; original dates retained.")
            block.append({
                "entry_date": entry.isoformat() if entry else None, "exit_date": exit_date.isoformat(),
                "entry_date_raw": _text(row[0]), "exit_date_raw": _text(row[1]), "issues": issues,
                "held_days": int(held[1]) if held else None, "held": _text(row[2]),
                "strategy": " ".join(pieces[1].split()).lower(), "pl": parse_pl(row[4]),
                "pl_raw": row[4], "portfolio_value": portfolio, "original_trade": description,
                "tickers": list(dict.fromkeys(tickers)), "year": year,
                "source_row": row_number, "source_block": start // 7,
            })
        if not block or year in seen_years:
            raise SheetDataError("History contains an empty or repeated yearly table.")
        seen_years.add(year)
        trades.extend(block)
    counts = {year: sum(row["year"] == year for row in trades) for year in seen_years}
    if any(counts.get(year, 0) < count for year, count in (minimum_counts or {}).items()):
        raise SheetDataError("History has fewer trades than the verified yearly source coverage.")
    return sorted(trades, key=lambda row: row["exit_date"], reverse=True)


def parse_earnings_grid(values, *, today=None):
    """Read all raw source statuses; calculate countdowns locally every visit."""
    today = today or datetime.now(ET).date()
    if len(values) < 5 or tuple(_text(x) for x in values[4][:8]) != EARNINGS_HEADERS:
        raise SheetDataError("Earnings source header is missing or changed.")
    rows, seen = [], set()
    for number, source in enumerate(values[5:], 6):
        if not any(_text(x) for x in source):
            continue
        row = list(source[:8]) + [""] * max(0, 8 - len(source))
        ticker = _text(row[0]).lstrip("'").upper()
        if not _SYMBOL.fullmatch(ticker) or ticker in seen:
            raise SheetDataError(f"Earnings ticker is invalid or repeated at row {number}.")
        seen.add(ticker)
        earned = parse_date(row[2])
        original_status = _text(row[4]) or "UNKNOWN"
        status = original_status
        detail = _text(row[7]).lstrip("'")
        if _text(row[2]) and earned is None:
            status, detail = "ERROR", "Source earnings date is invalid. " + detail
        elif earned is not None and earned < today and status == "DATE_AVAILABLE":
            status = "PAST_DATE"
        rows.append({
            "ticker": ticker, "company": _text(row[1]).lstrip("'"),
            "earnings_date": earned.isoformat() if earned else None,
            "days_until": (earned - today).days if earned else None,
            "status": status, "original_status": original_status,
            "source": _text(row[5]), "last_pulled": _text(row[6]), "detail": detail,
            "source_row": number, "timing": "Unknown", "confirmed": False,
        })
    if not rows:
        raise SheetDataError("Earnings source has no completed rows.")
    return rows


def history_for_ticker(snapshot, ticker):
    ticker = _text(ticker).upper()
    return [row for row in snapshot.get("history", []) if ticker in row["tickers"]] if ticker else []


def strategy_statistics(history):
    """Match Sheets: win rate, mean P/L, sample count, then strategy name."""
    groups = {}
    for row in history:
        group = groups.setdefault(row["strategy"], {"strategy": row["strategy"], "n": 0, "wins": 0, "total": 0.0, "invalid_pl": 0})
        pl = row.get("pl")
        if pl is None or not isinstance(pl, (int, float)) or not math.isfinite(pl):
            group["invalid_pl"] += 1
            continue
        group["n"] += 1
        group["wins"] += pl > 0
        group["total"] += pl
    result = []
    for group in groups.values():
        n = group["n"]
        result.append({**group, "win_rate": group["wins"] / n if n else None,
                       "avg_pl": group["total"] / n if n else None, "small_sample": n < 3})
    return sorted(result, key=lambda x: (x["n"] == 0, -(x["win_rate"] or 0), -(x["avg_pl"] or 0), -x["n"], x["strategy"]))


def upcoming_earnings(snapshot, *, today=None, start_days=0, end_days=30, history_only=False):
    today = today or datetime.now(ET).date()
    tickers = set(snapshot.get("tickers", []))
    result = []
    for original in snapshot.get("earnings", []):
        earned = parse_date(original.get("earnings_date"))
        if earned is None or original.get("original_status", original.get("status")) != "DATE_AVAILABLE":
            continue
        days = (earned - today).days
        if start_days <= days <= end_days and (not history_only or original["ticker"] in tickers):
            result.append({**original, "days_until": days})
    return sorted(result, key=lambda row: (row["earnings_date"], row["ticker"]))


def _download_csv(url):
    request = Request(url, headers={"User-Agent": "RajTerminal-Earnings/1.0", "Accept": "text/csv"})
    with urlopen(request, timeout=30) as response:
        content_type = response.headers.get("Content-Type", "").lower()
        if "text/csv" not in content_type or "accounts.google.com" in response.url:
            raise SheetDataError("The existing Sheet export requires Google access; sharing was not changed.")
        raw = response.read(20_000_001)
    if len(raw) > 20_000_000:
        raise SheetDataError("The Sheet export exceeds the safe download size.")
    return raw.decode("utf-8-sig")


def load_sheet_snapshot(previous=None, *, fetch=None, now=None, minimum_counts=None):
    """Read existing exports only; a failed source retains its prior valid data.

    `fetched_at` records this retrieval attempt; each source's successful read time
    is separate. Sheet earnings `last_pulled` is the broker snapshot time.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    today = now.astimezone(ET).date()
    fetch = fetch or _download_csv
    prior = previous or {}
    result = {"history": [], "earnings": [], "errors": [], "stale": False,
              "fetched_at": now.isoformat(), "source_url": SHEET_URL, "source_reads": {}}
    for name, gid in (("history", HISTORY_GID), ("earnings", EARNINGS_GID)):
        try:
            payload = fetch(f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/export?format=csv&gid={gid}")
            values = list(csv.reader(io.StringIO(payload)))
            parsed = parse_history_grid(values, minimum_counts=KNOWN_MINIMUM_COUNTS if minimum_counts is None else minimum_counts) if name == "history" else parse_earnings_grid(values, today=today)
            if name == "history" and prior.get("history"):
                old_counts = prior.get("coverage", {}).get("per_year", {})
                if not old_counts:
                    old_counts = {year: sum(row["year"] == year for row in prior["history"]) for year in {row["year"] for row in prior["history"]}}
                if any(sum(row["year"] == int(year) for row in parsed) < count for year, count in old_counts.items()):
                    raise SheetDataError("History shrank; the previous complete history was retained.")
            result[name] = parsed
            result["source_reads"][name] = {"last_success": now.isoformat(), "stale": False, "rows": len(parsed)}
        except Exception as error:
            result[name] = copy.deepcopy(prior.get(name, []))
            old_read = prior.get("source_reads", {}).get(name, {})
            result["source_reads"][name] = {"last_success": old_read.get("last_success"), "stale": True, "rows": len(result[name])}
            reason = str(error) if isinstance(error, SheetDataError) else "Google Sheets could not be read. Retry the sync or open the source Sheet."
            result["errors"].append(f"{name.title()}: {reason}")
            result["stale"] = True
    for row in result["earnings"]:
        earned = parse_date(row.get("earnings_date"))
        row["days_until"] = (earned - today).days if earned else None
        if earned and row.get("original_status") == "DATE_AVAILABLE":
            row["status"] = "PAST_DATE" if earned < today else "DATE_AVAILABLE"
    result["tickers"] = sorted({ticker for row in result["history"] for ticker in row["tickers"]})
    result["strategies"] = sorted({row["strategy"] for row in result["history"]})
    years = sorted({row["year"] for row in result["history"]})
    statuses = sorted({row["status"] for row in result["earnings"]})
    result["coverage"] = {
        "trade_count": len(result["history"]), "years": years,
        "per_year": {year: sum(row["year"] == year for row in result["history"]) for year in years},
        "ticker_count": len(result["tickers"]), "earnings_rows": len(result["earnings"]),
        "status_counts": {status: sum(row["status"] == status for row in result["earnings"]) for status in statuses},
        "invalid_pl": sum(row["pl"] is None for row in result["history"]),
        "source_issue_rows": sum(bool(row.get("issues")) for row in result["history"]),
    }
    return result


def _broker_date(value):
    text = _text(value)
    if not re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", text):
        return None
    return parse_date(text)


def _broker_earnings_rows(payload, symbols, today, stamp):
    quotes = payload.get("QuoteResponse", {}).get("QuoteData", []) if isinstance(payload, dict) else []
    quotes = quotes if isinstance(quotes, list) else [quotes]
    result = {}
    for symbol in symbols:
        matches = [row for row in quotes if isinstance(row, dict)
                   and isinstance(row.get("Product"), dict) and row["Product"].get("symbol") == symbol]
        row = matches[0] if len(matches) == 1 else None
        if row is None or row["Product"].get("securityType") != "EQ":
            result[symbol] = {"ok": False, "status": "ERROR", "detail": "No unique exact-symbol equity quote returned.", "attempted_at": stamp}
            continue
        all_fields = row.get("All") if isinstance(row.get("All"), dict) else {}
        raw = all_fields.get("nextEarningDate")
        event = _broker_date(raw)
        if row.get("quoteStatus") == "INVALID":
            problem = ("INVALID_SYMBOL", "Broker marked the symbol invalid.")
        elif not raw:
            problem = ("NO_DATE", "Broker did not supply an earnings date.")
        elif event is None:
            problem = ("ERROR", "Broker supplied an invalid earnings date.")
        elif event < today:
            problem = ("PAST_DATE", "Broker supplied a past earnings date; next date remains unverified.")
        else:
            problem = None
        if problem:
            result[symbol] = {"ok": False, "status": problem[0], "detail": problem[1], "attempted_at": stamp}
        else:
            result[symbol] = {"ok": True, "attempted_at": stamp, "row": {
                "ticker": symbol, "company": _text(all_fields.get("companyName")),
                "earnings_date": event.isoformat(), "days_until": (event - today).days,
                "status": "DATE_AVAILABLE", "original_status": "DATE_AVAILABLE",
                "source": "E*TRADE automatic", "last_pulled": stamp,
                "detail": "Provider date; announcement session and confirmation are unavailable.",
                "timing": "Unknown", "confirmed": False, "needs_review": False,
            }}
    return result


def _overlay_broker_earnings(snapshot, state, today, stamp):
    result = copy.deepcopy(snapshot)
    base = copy.deepcopy(snapshot.get("sheet_earnings", snapshot.get("earnings", [])))
    result["sheet_earnings"] = base
    rows = {row["ticker"]: copy.deepcopy(row) for row in base}
    for symbol, override in state.get("overrides", {}).items():
        previous = rows.get(symbol, {"ticker": symbol, "company": "", "earnings_date": None,
                                    "source": "E*TRADE automatic", "last_pulled": "",
                                    "timing": "Unknown", "confirmed": False})
        if override.get("ok"):
            row = copy.deepcopy(override["row"])
            row["company"] = row["company"] or previous.get("company", "")
            event = parse_date(row.get("earnings_date"))
            row["days_until"] = (event - today).days if event else None
            if event and event < today:
                row.update(status="PAST_DATE", needs_review=True)
            rows[symbol] = row
        else:
            # A missing/failed response must never erase a known Sheet/broker date.
            previous_broker = override.get("previous_row")
            if previous_broker and parse_date(previous_broker.get("earnings_date")):
                previous = copy.deepcopy(previous_broker)
            event = parse_date(previous.get("earnings_date"))
            previous.update(status="DATE_RETAINED_NEEDS_REVIEW" if event else override.get("status", "ERROR"),
                            original_status="DATE_AVAILABLE" if event else override.get("status", "ERROR"),
                            needs_review=True, broker_refresh_status=override.get("status", "ERROR"),
                            broker_attempted_at=override.get("attempted_at"), detail=override.get("detail", "Refresh failed."),
                            days_until=(event - today).days if event else None)
            rows[symbol] = previous
    result["earnings"] = list(rows.values())
    result["broker_earnings"] = {"checked_at": stamp, "phase": state.get("phase"),
        "done": state.get("cursor", 0), "total": state.get("total", 0),
        "completed_at": state.get("completed_at"), "last_full_success": state.get("last_full_success"),
        "review_count": len(state.get("failed", {})), "next_attempt_at": state.get("next_attempt_at")}
    result.setdefault("coverage", {})["earnings_rows"] = len(result["earnings"])
    statuses = {row.get("status", "UNKNOWN") for row in result["earnings"]}
    result["coverage"]["status_counts"] = {value: sum(row.get("status") == value for row in result["earnings"]) for value in statuses}
    return result


def refresh_broker_earnings(snapshot, client, state=None, *, now=None, force=False, batch_size=25):
    """Advance one read-only quote batch; reruns never cause rapid broker polling.

    The caller supplies the existing authenticated client and a session-local
    state. No threads, timers, broker orders, authentication or Sheet writes are
    started here. A pass refreshes historical tickers, prioritizing upcoming
    saved dates, then retries failures once. Completed partial passes wait six
    hours too, avoiding a failed-source retry loop.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    timestamp, stamp = now.timestamp(), now.isoformat()
    today = now.astimezone(ET).date()
    current = copy.deepcopy(state or {})
    completed = current.get("completed_at")
    due = not current or (current.get("phase") == "complete" and
                         (completed is None or timestamp - completed >= 6 * 3600))
    if force or due:
        raw_symbols = list(dict.fromkeys(_text(ticker).upper() for ticker in snapshot.get("tickers", [])))
        valid = [ticker for ticker in raw_symbols if _SYMBOL.fullmatch(ticker)]
        invalid = [ticker for ticker in raw_symbols if not _SYMBOL.fullmatch(ticker)]
        base = snapshot.get("sheet_earnings", snapshot.get("earnings", []))
        upcoming = {row.get("ticker"): parse_date(row.get("earnings_date")) for row in base}
        valid.sort(key=lambda ticker: (upcoming.get(ticker) is None or upcoming[ticker] < today,
                                     upcoming.get(ticker) or date.max, ticker))
        current = {"symbols": valid, "cursor": 0, "total": len(valid), "phase": "initial",
                   "retry_symbols": [], "retry_cursor": 0, "failed": {}, "errors": {},
                   "invalid_symbols": invalid, "overrides": current.get("overrides", {}),
                   "last_attempt": current.get("last_attempt"), "next_attempt_at": current.get("next_attempt_at", 0),
                   "last_full_success": current.get("last_full_success"), "completed_at": None,
                   "started_at": timestamp, "request_failures": 0}
        for ticker in invalid:
            current["errors"][ticker] = "Invalid historical ticker retained for review; not sent to broker."
    if not callable(getattr(client, "_get", None)) or current.get("phase") == "complete":
        return _overlay_broker_earnings(snapshot, current, today, stamp), current
    last_attempt = current.get("last_attempt")
    if (last_attempt is not None and timestamp - last_attempt < 60) or timestamp < current.get("next_attempt_at", 0):
        return _overlay_broker_earnings(snapshot, current, today, stamp), current
    initial = current.get("phase") == "initial"
    symbols = current.get("symbols", []) if initial else current.get("retry_symbols", [])
    cursor_key = "cursor" if initial else "retry_cursor"
    cursor = current.get(cursor_key, 0)
    size = max(1, min(25, int(batch_size)))
    batch = symbols[cursor:cursor + size]
    if batch:
        current["last_attempt"] = timestamp
        try:
            path = "/v1/market/quote/" + ",".join(quote(ticker, safe="") for ticker in batch)
            payload = client._get(path, {"detailFlag": "ALL", "requireEarningsDate": "true"})
            updates = _broker_earnings_rows(payload, batch, today, stamp)
            current["request_failures"] = 0
        except Exception:
            current["request_failures"] = current.get("request_failures", 0) + 1
            updates = {ticker: {"ok": False, "status": "ERROR", "detail": "Broker earnings request failed; known date retained for review.", "attempted_at": stamp} for ticker in batch}
        current["next_attempt_at"] = timestamp + min(900, 60 * 2 ** min(current["request_failures"], 4))
        for ticker, override in updates.items():
            old = current["overrides"].get(ticker, {})
            if not override["ok"]:
                retained = old.get("row") if old.get("ok") else old.get("previous_row")
                if retained:
                    override["previous_row"] = copy.deepcopy(retained)
                current["failed"][ticker] = override["detail"]
                current["errors"][ticker] = override["detail"]
            else:
                current["failed"].pop(ticker, None)
                current["errors"].pop(ticker, None)
            current["overrides"][ticker] = override
        current[cursor_key] = cursor + len(batch)
    if current[cursor_key] >= len(symbols):
        if initial and current["failed"]:
            current.update(phase="retry", retry_symbols=list(current["failed"]), retry_cursor=0)
        else:
            current.update(phase="complete", completed_at=timestamp)
            if not current["failed"] and not current["invalid_symbols"]:
                current["last_full_success"] = timestamp
    return _overlay_broker_earnings(snapshot, current, today, stamp), current


def _calendar_scan_record(symbol, event, client, touch_session, now, filters):
    from src.earnings_calendar import normalize_chain, scan_calendars
    from src.etrade_client import option_expiration_dates, quote_summary

    stamp, today = now.isoformat(), now.astimezone(ET).date()
    record = {"ticker": symbol, "input_earnings_date": event.isoformat(),
              "effective_earnings_date": event.isoformat(), "as_of": stamp,
              "source": "E*TRADE", "quote_status": "UNKNOWN", "stale": False,
              "status": "DATA_ERROR", "error": "", "warnings": [], "candidates": [],
              "checked_by_type": {"CALL": 0, "PUT": 0}, "rejected": [],
              "short_expiry": None, "long_expiry": None, "spot": None,
              "confirmed": False, "timing": "Unknown"}
    try:
        if callable(getattr(client, "_get", None)):
            payload = client._get("/v1/market/quote/" + quote(symbol, safe=""),
                                  {"detailFlag": "ALL", "requireEarningsDate": "true"})
        else:
            payload = client.get_quote(symbol)
        touch_session()
        quote_data = payload.get("QuoteResponse", {}).get("QuoteData", [])
        quote_data = quote_data if isinstance(quote_data, list) else [quote_data]
        matches = [row for row in quote_data if isinstance(row, dict)
                   and isinstance(row.get("Product"), dict) and row["Product"].get("symbol") == symbol]
        if len(matches) != 1 or len(quote_data) != 1:
            raise SheetDataError("Underlying quote identity is missing, ambiguous or mismatched.")
        raw_quote = matches[0]
        if raw_quote["Product"].get("securityType") not in (None, "EQ") or raw_quote.get("quoteStatus") == "INVALID":
            raise SheetDataError("Underlying quote is not a valid equity quote.")
        summary = quote_summary(payload)
        if summary.get("symbol") != symbol:
            raise SheetDataError("Underlying quote does not match the selected ticker.")
        spot = summary.get("last")
        if isinstance(spot, bool) or not isinstance(spot, (int, float)) or not math.isfinite(spot) or spot <= 0:
            raise SheetDataError("Underlying quote has no positive finite stock price.")
        record["spot"] = float(spot)
        record["quote_status"] = _text(raw_quote.get("quoteStatus")) or "UNKNOWN"
        record["source"] = "Yahoo public / delayed" if _text(payload.get("_source")).upper() == "YFINANCE" else "E*TRADE"
        all_fields = raw_quote.get("All") if isinstance(raw_quote.get("All"), dict) else {}
        raw_event = all_fields.get("nextEarningDate")
        if raw_event:
            refreshed = _broker_date(raw_event)
            if refreshed is None:
                raise SheetDataError("Broker supplied an invalid earnings date; previous event needs review.")
            if refreshed <= today:
                record.update(status="INVALID_EVENT", error="Broker earnings date is today or past; no new pre-earnings calendar was scanned.")
                return record
            if refreshed != event:
                record["warnings"].append("Provider earnings date changed; verify the company announcement and session.")
            event = refreshed
        else:
            record["warnings"].append("No fresh earnings date supplied; using the saved provider date, pending company verification.")
        record["effective_earnings_date"] = event.isoformat()
        record["warnings"].append("Provider dates and report sessions are not company-confirmed. Research only; re-quote before order review.")
        expiry_payload = client.get_option_expirations(symbol)
        touch_session()
        expiries = []
        for parts in option_expiration_dates(expiry_payload):
            try:
                expiry = date(*parts)
            except (TypeError, ValueError):
                continue
            if expiry > event:
                expiries.append(expiry)
        expiries = sorted(set(expiries))
        if len(expiries) < 2:
            record.update(status="NO_EXPIRATIONS", error="Two listed expirations strictly after earnings are unavailable.")
            return record
        short = expiries[0]
        target = short + timedelta(days=14)
        long = min(expiries[1:], key=lambda expiry: (abs((expiry - target).days), expiry))
        record.update(short_expiry=short, long_expiry=long)
        near = client.get_option_chain(symbol, short.year, short.month, short.day, no_of_strikes=None, chain_type="CALLPUT")
        touch_session()
        far = client.get_option_chain(symbol, long.year, long.month, long.day, no_of_strikes=None, chain_type="CALLPUT")
        touch_session()
        near_rows = normalize_chain(near or {}, short, symbol)
        far_rows = normalize_chain(far or {}, long, symbol)
        scanned = scan_calendars(symbol=symbol, spot=float(spot), earnings_date=event,
                                 short_expiry=short, long_expiry=long,
                                 near_rows=near_rows, far_rows=far_rows, today=today, **filters)
        record["candidates"] = scanned["candidates"]
        record["checked_by_type"] = scanned["checked_by_type"]
        record["rejected"] = scanned["rejected"]
        record["status"] = "QUALIFIED" if record["candidates"] else "NO_QUALIFYING"
        if not near_rows or not far_rows:
            missing = ([f"nearer {short.isoformat()}"] if not near_rows else []) + ([f"later {long.isoformat()}"] if not far_rows else [])
            record.update(status="NO_CHAIN_DATA", error="Option-chain data is unavailable for " + " and ".join(missing) + ". Review the provider response before scanning again.")
        elif not record["candidates"]:
            record["error"] = "No calendar passed the stated strike, liquidity and debit filters; inspect rejection reasons."
        return record
    except Exception as error:
        record["error"] = str(error) if isinstance(error, SheetDataError) else "Market-data read or calendar analysis failed; no result was inferred."
        return record


def _calendar_scan_summary(current):
    records = current["records"]
    current["total"] = len(current["events"])
    current["done"] = current["total"] - len(current["queue"])
    current["progress"] = {"done": current["done"], "total": current["total"],
                           "fraction": current["done"] / current["total"] if current["total"] else 0.0}
    current["candidates"] = [candidate for record in records.values() if not record.get("stale")
                             for candidate in record.get("candidates", [])]
    current["checked_by_type"] = {kind: sum(record.get("checked_by_type", {}).get(kind, 0)
                                             for record in records.values() if not record.get("stale"))
                                    for kind in ("CALL", "PUT")}
    current["errors"] = {ticker: record["error"] for ticker, record in records.items()
                         if record.get("error") and record.get("status") != "NO_QUALIFYING"}
    return current


def refresh_calendar_scans(events, client, state=None, *, touch_session=lambda: None,
                           session_key="", max_distance_pct=10, min_open_interest=100,
                           max_width_pct=100, max_debit_dollars=1000, force=False,
                           now=None, advance=True):
    """Reconcile a radar universe and advance at most one CALL+PUT ticker scan.

    All state belongs to the caller's feature session. Ordinary reruns retain
    records; date changes, removed events, filter changes and session changes
    cannot retain actionable results from a different scope. `advance=False`
    still reconciles scope but performs no reads. Force is a manual immediate
    step, never a background retry or an order action.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    timestamp, today = now.timestamp(), now.astimezone(ET).date()
    filters = {"max_distance_pct": float(max_distance_pct), "min_open_interest": float(min_open_interest),
               "max_width_pct": float(max_width_pct), "max_debit_dollars": float(max_debit_dollars)}
    if (any(not math.isfinite(value) or value < 0 for value in filters.values())
            or filters["max_debit_dollars"] <= 0):
        raise ValueError("Calendar scan filters must be finite and nonnegative, with a positive maximum debit.")
    current = copy.deepcopy(state or {})
    if current.get("session_key") != session_key or current.get("filters") != filters:
        current = {"session_key": session_key, "filters": filters, "records": {},
                   "events": {}, "queue": [], "last_attempt": current.get("last_attempt"),
                   "completed_at": None, "cycle_started_at": timestamp}
    normalized, invalid, conflicts = {}, {}, set()
    for raw in events:
        ticker = _text(raw.get("ticker")).upper()
        event = parse_date(raw.get("earnings_date"))
        raw_day = event.isoformat() if event else _text(raw.get("earnings_date"))
        if ticker in normalized and normalized[ticker] != raw_day:
            conflicts.add(ticker)
        normalized[ticker] = raw_day
        if not _SYMBOL.fullmatch(ticker):
            invalid[ticker] = "Invalid ticker; no broker request was made."
        elif event is None or event <= today:
            invalid[ticker] = "Earnings date is invalid, today or past; no new pre-earnings scan was proposed."
    for ticker in conflicts:
        invalid[ticker] = "Conflicting earnings dates for this ticker; verify the source before scanning."
    old_events = current.get("events", {})
    current["records"] = {ticker: record for ticker, record in current.get("records", {}).items()
                          if ticker in normalized and old_events.get(ticker) == normalized[ticker]}
    current["events"] = normalized
    for ticker, error in invalid.items():
        current["records"][ticker] = {"ticker": ticker, "input_earnings_date": normalized[ticker],
            "effective_earnings_date": normalized[ticker], "as_of": now.isoformat(),
            "source": "Input event review", "status": "INVALID_EVENT", "error": error,
            "candidates": [], "checked_by_type": {"CALL": 0, "PUT": 0}, "rejected": [], "stale": False}
    for ticker in list(current["records"]):
        if (ticker not in invalid and current["records"][ticker].get("status") == "INVALID_EVENT"
                and current["records"][ticker].get("source") == "Input event review"):
            del current["records"][ticker]
    completed = current.get("completed_at")
    refresh_due = completed is not None and timestamp - completed >= 6 * 3600
    manual_new_cycle = force and not current.get("queue")
    if refresh_due or manual_new_cycle:
        for ticker, record in current["records"].items():
            if ticker not in invalid:
                record["stale"] = True
        current.update(completed_at=None, cycle_started_at=timestamp)
    pending = {ticker for ticker in normalized if ticker not in invalid and
               (ticker not in current["records"] or current["records"][ticker].get("stale"))}
    queue = [ticker for ticker in current.get("queue", []) if ticker in pending]
    queue.extend(sorted(pending - set(queue), key=lambda ticker: (normalized[ticker], ticker)))
    current["queue"] = queue
    current["phase"] = "SCANNING" if queue else "COMPLETE" if normalized else "EMPTY"
    if not advance or not queue:
        if not queue and current.get("completed_at") is None:
            current["completed_at"] = timestamp
        return _calendar_scan_summary(current)
    last_attempt = current.get("last_attempt")
    if not force and last_attempt is not None and timestamp - last_attempt < 60:
        return _calendar_scan_summary(current)
    if client is None:
        current["phase"] = "WAITING_CONNECTION"
        return _calendar_scan_summary(current)
    ticker = queue.pop(0)
    current["last_attempt"] = timestamp
    current["records"][ticker] = _calendar_scan_record(ticker, date.fromisoformat(normalized[ticker]),
                                                       client, touch_session, now, filters)
    if not queue:
        current.update(phase="COMPLETE", completed_at=timestamp)
    return _calendar_scan_summary(current)
