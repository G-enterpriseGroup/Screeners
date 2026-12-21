"""Observed earnings/IV research for Pop Lab; no broker or order operations.

Free observations come from allowlisted Cboe daily volatility-index histories,
AlphaQuery's limited IV chart, and Yahoo's public earnings/daily-price tables.
Imports use explicit IV units and provenance. Missing observations are never
interpolated, and a modeled replay is never historical options P/L.
"""

from __future__ import annotations

import copy
import csv
from datetime import date, datetime, time, timedelta, timezone
import io
import hashlib
import json
import math
import statistics
import zlib
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

ET = ZoneInfo("America/New_York")
OFFSETS = (-29, -7, -1, 1, 7, 29)
IV_DEFINITION = "AlphaQuery 30-day implied volatility mean"
CBOE_IV_INDICES = {"AAPL": "VXAPL", "AMZN": "VXAZN", "GOOG": "VXGOG", "GS": "VXGS", "IBM": "VXIBM"}
_MAX_BYTES = 5_000_000


def _clock(value=None):
    value = value or datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Research clock must include a timezone")
    return value.astimezone(timezone.utc)


def _symbol(value):
    import re
    value = str(value or "").strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,14}", value):
        raise ValueError("A valid equity symbol is required")
    return value


def _timestamp(value):
    if isinstance(value, str):
        value = value.strip()
        if len(value) <= 10 or value[10] not in {"T", " "}:
            return None
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return value if isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None else None


def _day(value):
    if isinstance(value, datetime):
        return value.date() if _timestamp(value) is not None else None
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    try:
        if len(text) == 10:
            return date.fromisoformat(text)
        timestamp = _timestamp(text)
        return timestamp.date() if timestamp is not None else None
    except (ValueError, TypeError):
        return None


def _number(value):
    try:
        number = float(value) if not isinstance(value, bool) else math.nan
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _timing(value):
    value = str(value or "UNKNOWN").strip().upper().replace(" ", "_")
    return {"AM": "BMO", "BEFORE": "BMO", "BEFORE_MARKET": "BMO", "900": "BMO",
            "PM": "AMC", "AFTER": "AMC", "AFTER_MARKET": "AMC", "1630": "AMC",
            "1200": "DURING", "2359": "UNKNOWN"}.get(value, value if value in {"BMO", "AMC", "DURING"} else "UNKNOWN")


def _empty(symbol=None, now=None):
    return {"symbol": symbol, "events": [], "iv": [], "prices": [], "splits": [],
            "sources": [], "fetched_at": _clock(now).isoformat(), "stale": False,
            "errors": [], "corporate_actions_checked": False, "raw_sources": []}


def merge_history_snapshots(previous, current):
    """Retain older observed history; fresh exact-source corrections win."""
    result = copy.deepcopy(current)
    if not isinstance(previous, dict) or previous.get("symbol") != current.get("symbol"):
        return result
    keys = {"events": ("symbol", "event_date"), "iv": ("symbol", "date", "source", "definition"),
            "prices": ("symbol", "date", "source", "adjustment"), "splits": ("symbol", "date", "source")}
    corrected_yahoo = any(row.get("source") == "Yahoo public daily chart" and row.get("adjustment") == "split_adjusted"
                          for row in current.get("prices", []))
    retained = {}
    for table, fields in keys.items():
        values = {tuple(row.get(field) for field in fields): copy.deepcopy(row)
                  for row in previous.get(table, []) if not (table == "prices" and corrected_yahoo
                      and row.get("source") == "Yahoo public daily chart" and row.get("adjustment") == "raw")}
        before = set(values)
        fresh = {tuple(row.get(field) for field in fields): copy.deepcopy(row) for row in current.get(table, [])}
        values.update(fresh)
        result[table] = list(values.values())
        retained[table] = len(before - fresh.keys())
    for name in ("sources", "raw_sources"):
        current_urls = {row.get("url") for row in result.get(name, [])}
        older = [copy.deepcopy(row) for row in previous.get(name, []) if row.get("url") not in current_urls]
        result[name] = [*result.get(name, []), *older]
    result["retained_older_observations"] = retained
    return result


def _unique(rows, fields, errors):
    accepted, conflicts = {}, set()
    for row in rows:
        key = tuple(row[field] for field in fields)
        if key in accepted and accepted[key] != row:
            conflicts.add(key)
        else:
            accepted[key] = row
    for key in conflicts:
        accepted.pop(key, None)
    if conflicts:
        errors.append(f"{len(conflicts)} conflicting duplicate observations excluded")
    return list(accepted.values())


def _normalize(raw, *, iv_unit, now=None):
    if iv_unit not in {"decimal", "percent"}:
        raise ValueError("IV units must be explicitly decimal or percent")
    clock, errors = _clock(now), []
    today = clock.astimezone(ET).date()
    result = _empty(raw.get("symbol"), clock)
    result["corporate_actions_checked"] = raw.get("corporate_actions_checked") is True
    default_source = str(raw.get("source") or "").strip()
    for table in ("events", "iv", "prices", "splits"):
        for index, row in enumerate(raw.get(table, []) or []):
            try:
                if not isinstance(row, dict):
                    raise ValueError("record is not an object")
                symbol = _symbol(row.get("symbol") or raw.get("symbol"))
                original_date = row.get("event_date") if table == "events" else row.get("date")
                day = _day(original_date)
                source = str(row.get("source") or default_source).strip()
                if day is None or not source:
                    raise ValueError("date and source are required")
                if table != "events" and day > today:
                    raise ValueError("future observation")
                timestamp = _timestamp(original_date)
                if table != "events" and timestamp is not None and timestamp > clock:
                    raise ValueError("future observation timestamp")
                if table in {"iv", "prices"} and day == today and clock.astimezone(ET).time() < time(16):
                    raise ValueError("current daily session has not closed")
                if table == "events":
                    reported = row.get("reported", day < today)
                    reported = reported is True or str(reported).lower() in {"true", "1"}
                    announcement = _timestamp(row.get("announcement_time"))
                    if row.get("announcement_time") and (announcement is None or announcement.astimezone(ET).date() != day):
                        raise ValueError("announcement timestamp must be aware and match its Eastern date")
                    if reported and (day > today or day == today and (
                            announcement is None or announcement > clock or _number(row.get("reported_eps")) is None)):
                        raise ValueError("future/today event cannot be marked reported without a verified timestamp")
                    event = {"symbol": symbol, "event_date": day.isoformat(),
                        "timing": _timing(row.get("timing")), "reported": reported, "source": source}
                    if announcement is not None:
                        event.update(announcement_time=announcement.isoformat(),
                            provider_time=str(row.get("provider_time") or ""),
                            timing_basis=str(row.get("timing_basis") or "Provider timestamp; announcement time unverified"),
                            reported_eps=_number(row.get("reported_eps")), eps_estimate=_number(row.get("eps_estimate")))
                    result[table].append(event)
                elif table == "iv":
                    unit = row.get("iv_unit") or iv_unit
                    if unit not in {"decimal", "percent"} or unit != iv_unit:
                        raise ValueError("conflicting or unknown IV units")
                    value = _number(row.get("iv"))
                    definition = str(row.get("definition") or "").strip()
                    value = value / 100 if value is not None and unit == "percent" else value
                    if value is None or not 0 < value <= 10 or not definition:
                        raise ValueError("positive IV and its definition are required")
                    result[table].append({"symbol": symbol, "date": day.isoformat(), "iv": value,
                        "definition": definition, "source": source})
                elif table == "prices":
                    opening, close = _number(row.get("open")), _number(row.get("close"))
                    adjustment = row.get("adjustment", "unknown")
                    if opening is None or close is None or min(opening, close) <= 0:
                        raise ValueError("positive observed open/close are required")
                    if row.get("interpolated") is True:
                        raise ValueError("synthetic/interpolated price bar")
                    if adjustment not in {"raw", "split_adjusted", "total_return_adjusted", "unknown"}:
                        raise ValueError("unknown price-adjustment convention")
                    result[table].append({"symbol": symbol, "date": day.isoformat(), "open": opening,
                        "close": close, "adjustment": adjustment, "source": source})
                else:
                    ratio = _number(row.get("ratio"))
                    if ratio is None or ratio <= 0:
                        raise ValueError("positive split ratio required")
                    result[table].append({"symbol": symbol, "date": day.isoformat(), "ratio": ratio, "source": source})
            except (ValueError, TypeError) as exc:
                errors.append(f"{table} row {index+1}: {exc}")
    for table, fields in (("events", ("symbol", "event_date")),
                          ("iv", ("symbol", "date", "definition", "source")),
                          ("prices", ("symbol", "date", "source", "adjustment")),
                          ("splits", ("symbol", "date", "source"))):
        result[table] = _unique(result[table], fields, errors)
    symbols = {row["symbol"] for table in ("events", "iv", "prices", "splits") for row in result[table]}
    result["symbol"] = next(iter(symbols)) if len(symbols) == 1 else None
    result["errors"] = errors
    return result


def parse_history_import(content, *, format, iv_unit, now=None):
    """Read JSON tables or CSV rows tagged kind=event/iv/price/split.

    IV rows require symbol,date,iv,definition,source. Price rows require
    symbol,date,open,close,source and an explicit adjustment convention for
    return analytics. Events require symbol,event_date,source; timing may be
    BMO, AMC, DURING or UNKNOWN. No time, unit, source or IV is inferred.
    """
    if isinstance(content, bytes):
        content = content.decode("utf-8-sig")
    if not isinstance(content, str) or len(content.encode()) > _MAX_BYTES:
        raise ValueError("Import must be text of at most 5 MB")
    if format.lower() == "json":
        raw = json.loads(content)
        if not isinstance(raw, dict):
            raise ValueError("JSON import must contain events/iv/prices tables")
    elif format.lower() == "csv":
        raw = {"events": [], "iv": [], "prices": [], "splits": []}
        kinds = {"event": "events", "iv": "iv", "price": "prices", "split": "splits"}
        for row in csv.DictReader(io.StringIO(content)):
            table = kinds.get(str(row.pop("kind", "")).lower())
            if table is None:
                raise ValueError("CSV rows need kind=event, iv, price or split")
            raw[table].append(row)
    else:
        raise ValueError("Import format must be csv or json")
    if sum(len(raw.get(table, []) or []) for table in ("events", "iv", "prices", "splits")) > 20_000:
        raise ValueError("Import exceeds 20,000 observations")
    result = _normalize(raw, iv_unit=iv_unit, now=now)
    if raw.get("fetched_at"):
        source_clock = datetime.fromisoformat(str(raw["fetched_at"]).replace("Z", "+00:00"))
        if source_clock.tzinfo is None or source_clock.utcoffset() is None or source_clock > _clock(now):
            raise ValueError("Imported source timestamp must be timezone-aware and not future")
        result["source_fetched_at"] = source_clock.isoformat()
    if raw.get("stale") is True:
        result["stale"] = True
        result["errors"].append("Imported source is marked stale; historical observations are retained")
    result["sources"] = [{"name": "User import", "url": "", "last_success": result["fetched_at"],
                           "stale": False, "rows": sum(len(result[t]) for t in ("events", "iv", "prices"))}]
    return result


def _download(url):
    html_calendar = url.startswith("https://finance.yahoo.com/calendar/earnings?")
    request = Request(url, headers={"User-Agent": "Mozilla/5.0" if html_calendar else "RajTerminal-EarningsResearch/1.0",
                                   "Accept": "text/html" if html_calendar else "application/json,text/html"})
    with urlopen(request, timeout=12) as response:
        body = response.read(_MAX_BYTES+1)
        encoding = str(response.headers.get("Content-Encoding") or "").strip().lower()
    if len(body) > _MAX_BYTES:
        raise ValueError("Public source exceeds 5 MB")
    if encoding == "gzip" or body.startswith(b"\x1f\x8b"):
        decoder = zlib.decompressobj(16+zlib.MAX_WBITS)
        body = decoder.decompress(body, _MAX_BYTES+1)
        if len(body) > _MAX_BYTES or not decoder.eof or decoder.unused_data:
            raise ValueError("Compressed public source exceeds its budget or failed validation")
    elif encoding not in {"", "identity"}:
        raise ValueError("Public source uses an unsupported content encoding")
    return body.decode("utf-8-sig")


def _json(value):
    return json.loads(value) if isinstance(value, (str, bytes)) else value


def _alpha_events(body, symbol):
    soup = BeautifulSoup(body, "html.parser")
    heading = soup.find("h1")
    if heading is None or f"({symbol})" not in heading.get_text(" ", strip=True):
        raise ValueError("Public earnings page does not identify the requested symbol")
    for table in soup.find_all("table"):
        rows = [[cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"])]
                for row in table.find_all("tr")]
        if rows and rows[0][:2] == ["Announcement Date", "Fiscal Quarter End"]:
            return [{"symbol": symbol, "event_date": row[0], "timing": "UNKNOWN",
                     "source": "AlphaQuery public earnings history"} for row in rows[1:] if row]
    raise ValueError("Public earnings table is unavailable or its schema changed")


def _yahoo_events(body, symbol, clock):
    """Preserve explicit provider dates/times and reported-EPS evidence."""
    import re
    if not isinstance(body, (str, bytes)) or len(body.encode() if isinstance(body, str) else body) > _MAX_BYTES:
        raise ValueError("Public earnings HTML must be text of at most 5 MB")
    soup = BeautifulSoup(body, "html.parser")
    expected = ["Symbol", "Company", "Earnings Date", "EPS Estimate", "Reported EPS", "Surprise (%)"]
    tables = [table for table in soup.find_all("table") if table.find_all("tr") and
        [cell.get_text(" ", strip=True) for cell in table.find_all("tr")[0].find_all(["th", "td"])] == expected]
    if len(tables) != 1:
        raise ValueError("No unique public earnings calendar table with the expected schema")
    rows = tables[0].find_all("tr")[1:]
    if not 0 < len(rows) <= 100:
        raise ValueError("Public earnings calendar has no usable bounded history")
    result = []
    for node in rows:
        cells = [cell.get_text(" ", strip=True) for cell in node.find_all(["th", "td"])]
        if len(cells) != len(expected) or cells[0].strip().upper() != symbol:
            raise ValueError("Public earnings calendar does not identify the exact requested symbol")
        match = re.fullmatch(r"(.+ at \d{1,2}(?::\d{2})? [AP]M) (EST|EDT)", cells[2])
        if match is None:
            raise ValueError("Public earnings date has no recognized explicit Eastern timezone")
        naive = datetime.strptime(match[1], "%B %d, %Y at %I:%M %p" if ":" in match[1] else "%B %d, %Y at %I %p")
        stamp = naive.replace(tzinfo=ET)
        if stamp.tzname() != match[2]:
            stamp = stamp.replace(fold=1)
        if stamp.tzname() != match[2] or stamp.astimezone(timezone.utc).astimezone(ET).replace(tzinfo=None) != naive:
            raise ValueError("Public earnings timezone contradicts the observation date")
        reported_eps = _number(cells[4].replace(",", ""))
        reported = reported_eps is not None
        if reported and stamp > clock:
            raise ValueError("Future earnings announcement cannot already have reported results")
        session_time = stamp.time()
        timing = "BMO" if session_time < time(9,30) else "AMC" if session_time >= time(16) else "UNKNOWN"
        result.append({"symbol": symbol, "event_date": stamp.date().isoformat(),
            "timing": timing, "reported": reported, "source": "Yahoo public earnings calendar",
            "announcement_time": stamp.isoformat(), "provider_time": cells[2],
            "timing_basis": "Yahoo provider timestamp; not independently verified announcement time",
            "reported_eps": reported_eps, "eps_estimate": _number(cells[3].replace(",", ""))})
    return result


def _cboe_iv(body, symbol, index):
    """Allowlisted official index points, distinct from an ATM IV series."""
    if CBOE_IV_INDICES.get(symbol) != index:
        raise ValueError("No verified Cboe volatility-index mapping for this ticker")
    if isinstance(body, bytes):
        body = body.decode("utf-8-sig")
    if not isinstance(body, str) or len(body.encode()) > _MAX_BYTES:
        raise ValueError("Cboe history must be CSV text of at most 5 MB")
    reader = csv.DictReader(io.StringIO(body.lstrip("\ufeff")))
    if reader.fieldnames != ["DATE", "OPEN", "HIGH", "LOW", "CLOSE"]:
        raise ValueError("Cboe volatility history schema is unavailable or changed")
    result = []
    for row in reader:
        if len(result) >= 20_000 or None in row:
            raise ValueError("Cboe volatility history exceeds its bounded schema")
        day = datetime.strptime(row["DATE"], "%m/%d/%Y").date()
        opening, high, low, close = (_number(row[key]) for key in ("OPEN", "HIGH", "LOW", "CLOSE"))
        if any(value is None or value <= 0 for value in (opening, high, low, close)) or not low <= min(opening,close) <= max(opening,close) <= high:
            raise ValueError("Invalid observed Cboe volatility-index bar")
        result.append({"symbol": symbol, "date": day.isoformat(), "iv": close/100,
            "source": f"Cboe {index} official daily history",
            "definition": f"Cboe {index} 30-day volatility index close"})
    return result


def _yahoo_prices(payload, symbol, clock):
    result = payload.get("chart", {}).get("result") or []
    if len(result) != 1 or result[0].get("meta", {}).get("symbol", "").upper() != symbol:
        raise ValueError("No unique exact-symbol public price history")
    data = result[0]
    times, quote_rows = data.get("timestamp") or [], data.get("indicators", {}).get("quote") or []
    if len(quote_rows) != 1:
        raise ValueError("Public price fields are unavailable")
    prices, splits = [], []
    for index, timestamp in enumerate(times):
        day = datetime.fromtimestamp(float(timestamp), ET).date()
        if day == clock.astimezone(ET).date() and clock.astimezone(ET).time() < time(16):
            continue  # A still-open session does not have a completed daily close.
        try:
            prices.append({"symbol": symbol, "date": day.isoformat(),
                "open": quote_rows[0]["open"][index], "close": quote_rows[0]["close"][index],
                "adjustment": "split_adjusted", "source": "Yahoo public daily chart"})
        except (KeyError, IndexError, TypeError):
            continue
    for row in data.get("events", {}).get("splits", {}).values():
        splits.append({"symbol": symbol, "date": datetime.fromtimestamp(float(row["date"]), ET).date().isoformat(),
            "ratio": float(row["numerator"])/float(row["denominator"]), "source": "Yahoo public daily chart"})
    return prices, splits


def load_free_history(symbol, *, now=None, fetch=None, previous=None):
    """Fetch three public resources once; failures retain same-symbol prior data.

    No authentication, paywall workaround, retry loop or universe-wide polling.
    Cboe index histories are used only for verified ticker/index mappings.
    Other tickers retain AlphaQuery's roughly three-month/64-row IV window.
    Earnings dates/timing are independent ordinary Yahoo HTML observations.
    """
    symbol, fetch = _symbol(symbol), fetch or _download
    result = _empty(symbol, now)
    prior = previous if isinstance(previous, dict) and previous.get("symbol") == symbol else {}
    index = CBOE_IV_INDICES.get(symbol)
    urls = {
        "iv": (f"https://cdn-api.cboe.com/api/global/us_indices/daily_prices/{index}_History.csv" if index else
            "https://www.alphaquery.com/data/option-statistic-chart?" + urlencode(
            {"ticker": symbol, "perType": "30-Day", "identifier": "iv-mean"})),
        "events": "https://finance.yahoo.com/calendar/earnings?" + urlencode({"symbol": symbol}),
        "prices": f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe='')}?" + urlencode(
            {"range": "5y", "interval": "1d", "events": "splits,div", "includeAdjustedClose": "true"}),
    }
    for table, url in urls.items():
        receipt = {"table": table, "name": f"Cboe {index}" if table == "iv" and index else "AlphaQuery" if table == "iv" else "Yahoo",
                   "url": url, "last_success": None, "stale": False, "rows": 0}
        try:
            body = fetch(url)
            clock = _clock(now)
            raw = {"symbol": symbol}
            if table == "iv":
                if index:
                    raw[table] = _cboe_iv(body, symbol, index)
                else:
                    values = _json(body)
                    if not isinstance(values, list):
                        raise ValueError("Public IV chart is unavailable or its schema changed")
                    raw[table] = [{"symbol": symbol, "date": row.get("x"), "iv": row.get("value"),
                        "definition": IV_DEFINITION, "source": "AlphaQuery public chart"}
                        for row in values[-64:] if isinstance(row, dict)]
            elif table == "events":
                raw[table] = _yahoo_events(body, symbol, clock)
            else:
                raw[table], raw["splits"] = _yahoo_prices(_json(body), symbol, clock)
            clean = _normalize(raw, iv_unit="decimal", now=clock)
            if not clean[table]:
                raise ValueError("Public source supplied no usable observations")
            result[table] = clean[table]
            if table == "prices":
                result["splits"] = clean["splits"]
                result["corporate_actions_checked"] = True
            result["errors"].extend(clean["errors"])
            original = body.decode("utf-8-sig") if isinstance(body, bytes) else body if isinstance(body, str) else json.dumps(body, sort_keys=True)
            result["raw_sources"].append({"table": table, "url": url, "fetched_at": clock.isoformat(),
                "sha256": hashlib.sha256(original.encode()).hexdigest(), "content": original})
            receipt.update(last_success=clock.isoformat(), rows=len(clean[table]))
        except Exception as exc:
            result[table] = copy.deepcopy(prior.get(table, []))
            if table == "prices":
                result["splits"] = copy.deepcopy(prior.get("splits", []))
                result["corporate_actions_checked"] = prior.get("corporate_actions_checked", False)
            old = next((r for r in prior.get("sources", []) if r.get("table") == table and r.get("url") == url), {})
            source = (f"Cboe {index} official daily history" if table == "iv" and index else
                      "AlphaQuery public chart" if table == "iv" else
                      "Yahoo public earnings calendar" if table == "events" else "Yahoo public daily chart")
            receipt.update(last_success=old.get("last_success"), stale=True,
                rows=sum(row.get("source") == source for row in result[table]),
                retained_rows=len(result[table]), error=str(exc))
            result["errors"].append(f"{table}: {exc}; previous observations retained when available")
            result["stale"] = True
            result["raw_sources"].extend(copy.deepcopy([row for row in prior.get("raw_sources", [])
                                                        if row.get("table") == table]))
        result["sources"].append(receipt)
    result["fetched_at"] = _clock(now).isoformat()
    return merge_history_snapshots(prior, result)


def _groups(snapshot, symbol):
    result = {}
    for row in snapshot.get("iv", []):
        if row.get("symbol") == symbol:
            result.setdefault((row["source"], row["definition"]), {})[_day(row["date"])] = row["iv"]
    return result


def _session(event, offset, calendar, today):
    target = event + timedelta(days=offset)
    if target > today:
        return None, "NOT YET OCCURRED"
    choices = [day for day in calendar if day <= target and day < event] if offset < 0 else [day for day in calendar if day >= target and day > event]
    actual = (max(choices) if offset < 0 else min(choices)) if choices else target
    if abs((actual-target).days) > 4 or actual > today:
        return None, "OUTSIDE OBSERVED COVERAGE"
    return actual, "OBSERVED" if actual == target else "NEAREST OBSERVED SESSION"


def _price_pair(snapshot, symbol, first, last, *, opening=False):
    groups = {}
    for row in snapshot.get("prices", []):
        if row.get("symbol") == symbol:
            groups.setdefault((row["source"], row["adjustment"]), {})[_day(row["date"])] = row
    for (_, adjustment), prices in sorted(groups.items()):
        if first not in prices or last not in prices or adjustment not in {"raw", "split_adjusted"}:
            continue
        if adjustment == "raw":
            if not snapshot.get("corporate_actions_checked") or any(
                row["symbol"] == symbol and first < _day(row["date"]) <= last for row in snapshot.get("splits", [])):
                continue
        start, end = prices[first]["close"], prices[last]["open" if opening else "close"]
        return end/start-1, start, end
    return None, None, None


def _stats(values):
    return {"n": len(values), "mean": statistics.fmean(values) if values else None,
            "median": statistics.median(values) if values else None, "small_sample": len(values) < 5}


def earnings_study(snapshot, symbol, *, offsets=OFFSETS, now=None):
    """Pair actual observations; date offsets are calendar days, never forecasts."""
    symbol, clock = _symbol(symbol), _clock(now)
    today = clock.astimezone(ET).date()
    if any(type(offset) is not int or offset == 0 or abs(offset)>365 for offset in offsets):
        raise ValueError("Use nonzero integer calendar-day offsets within one year")
    events = sorted((row for row in snapshot.get("events", []) if row.get("symbol") == symbol),
                    key=lambda row: row["event_date"], reverse=True)
    calendar = sorted({_day(row["date"]) for row in snapshot.get("prices", []) if row.get("symbol") == symbol})
    grouped = _groups(snapshot, symbol)
    rows, movements = [], []
    for event in events:
        day = _day(event["event_date"])
        announcement = _timestamp(event.get("announcement_time"))
        reported = event.get("reported", day < today) and (day < today or day == today and event.get("reported") is True and
            announcement is not None and announcement <= clock and announcement.astimezone(ET).date() == day
            and _number(event.get("reported_eps")) is not None)
        before, _ = _session(day, -1, calendar, today)
        after, _ = _session(day, 1, calendar, today)
        move = _price_pair(snapshot, symbol, before, after)[0] if reported else None
        gap = None
        reaction = ([d for d in calendar if d >= day] if event["timing"] == "BMO" else
                    [d for d in calendar if d > day] if event["timing"] == "AMC" else [])
        if reported and reaction:
            post = min(reaction)
            previous = [d for d in calendar if d < post]
            if previous and 0 <= (post-day).days <= 4:
                gap = _price_pair(snapshot, symbol, max(previous), post, opening=True)[0]
        movements.append((move, gap))
        for (source, definition), observations in (grouped or {("", ""): {}}).items():
            row = {"symbol": symbol, "event_date": day.isoformat(), "timing": event["timing"],
                   "definition": definition, "source": source or event["source"],
                   "status": "OBSERVED EVENT" if reported else "UPCOMING / UNVERIFIED",
                   "event_window_return_pct": move*100 if move is not None else None,
                   "overnight_gap_pct": gap*100 if gap is not None else None,
                   "event_window_start": before.isoformat() if before else None,
                   "event_window_end": after.isoformat() if after else None}
            for offset in offsets:
                prefix = f"iv_{'before' if offset<0 else 'after'}_{abs(offset)}"
                actual, status = _session(day, offset, calendar, today)
                value = observations.get(actual) if actual else None
                row[prefix+"_pct"] = value*100 if value is not None else None
                row[prefix+"_date"] = actual.isoformat() if value is not None else None
                row[prefix+"_status"] = status if value is not None else (status if actual is None else "MISSING OBSERVED IV")
            pre, post = row.get("iv_before_1_pct"), row.get("iv_after_1_pct")
            row["crush_pp"] = pre-post if reported and pre is not None and post is not None else None
            row["crush_pct"] = (1-post/pre)*100 if row["crush_pp"] is not None else None
            rows.append(row)
    iv_summary, crush_summary = [], []
    for source, definition in grouped:
        selected = [row for row in rows if row["source"] == source and row["definition"] == definition
                    and row["status"] == "OBSERVED EVENT"]
        for offset in offsets:
            field = f"iv_{'before' if offset<0 else 'after'}_{abs(offset)}_pct"
            values = [row[field] for row in selected if row[field] is not None]
            stats = _stats(values)
            iv_summary.append({"source": source, "definition": definition, "offset": offset,
                "n": stats["n"], "mean_iv_pct": stats["mean"], "median_iv_pct": stats["median"],
                "excluded": len(selected)-len(values), "small_sample": stats["small_sample"]})
        pairs = [row for row in selected if row["crush_pp"] is not None]
        pp, relative = _stats([r["crush_pp"] for r in pairs]), _stats([r["crush_pct"] for r in pairs])
        crush_summary.append({"source": source, "definition": definition, "n": len(pairs),
            "mean_crush_pp": pp["mean"], "median_crush_pp": pp["median"],
            "mean_crush_pct": relative["mean"], "median_crush_pct": relative["median"],
            "excluded": len(selected)-len(pairs), "small_sample": pp["small_sample"],
            "window": "Calendar D-1 close to D+1 close; not immediate release IV"})
    gaps = _stats([gap*100 for _,gap in movements if gap is not None])
    moves = _stats([move*100 for move,_ in movements if move is not None])
    return {"events": rows, "iv_summary": iv_summary, "crush_summary": crush_summary,
        "gap_summary": {"n": gaps["n"], "mean_gap_pct": gaps["mean"], "median_gap_pct": gaps["median"],
            "event_window_n": moves["n"], "mean_event_return_pct": moves["mean"], "median_event_return_pct": moves["median"],
            "gap_excluded": len(events)-gaps["n"], "small_sample": gaps["small_sample"],
            "label": "Observed stock returns; unknown announcement timing excludes overnight gaps"},
        "coverage": {"events": len(events), "iv_observations": sum(len(v) for v in grouped.values()),
            "iv_definitions": len(grouped), "price_sessions": len(calendar), "stale": bool(snapshot.get("stale"))},
        "warnings": list(snapshot.get("errors", [])) + ["Historical observations are not forecasts. Missing IV stays unavailable; source definitions are never mixed."]}


def replay_candidate(candidate, snapshot, *, entry_offset=-7, exit_offset=-1, now=None):
    """Apply observed stock/IV changes to a current trade as a model scenario.

    A calibrated European flat-IV model change is used, including for American
    legs with an explicit approximation warning. No historical option bid/ask,
    fill, assignment, skew or realized strategy result is inferred.
    """
    from src.pop_lab_math import _black_scholes_value
    if type(entry_offset) is not int or type(exit_offset) is not int or entry_offset >= exit_offset or 0 in (entry_offset, exit_offset):
        raise ValueError("Replay needs ordered, nonzero integer calendar-day offsets")
    symbol, clock = _symbol(candidate.symbol), _clock(now)
    analysis, legs = candidate.analysis, candidate.legs
    if snapshot.get("symbol") not in (None, symbol):
        raise ValueError("Historical source symbol differs from selected candidate")
    fingerprint = tuple((leg.action, leg.kind, float(leg.strike), leg.quantity) for leg in legs)
    if fingerprint != analysis.legs_fingerprint:
        raise ValueError("Selected legs differ from their analyzed position")
    calendar = sorted({_day(row["date"]) for row in snapshot.get("prices", []) if row.get("symbol") == symbol})
    grouped = _groups(snapshot, symbol)
    if len(grouped) > 1:
        raise ValueError("Select exactly one IV source and definition before replay")
    rows = []
    for event in snapshot.get("events", []):
        day = _day(event["event_date"])
        if event.get("symbol") != symbol or not event.get("reported", day < clock.date()) or day >= clock.astimezone(ET).date():
            continue
        entry, _ = _session(day, entry_offset, calendar, clock.astimezone(ET).date())
        exit_day, _ = _session(day, exit_offset, calendar, clock.astimezone(ET).date())
        movement, _, _ = _price_pair(snapshot, symbol, entry, exit_day)
        for (source, definition), observations in grouped.items():
            row = {"symbol": symbol, "event_date": day.isoformat(), "source": source, "definition": definition,
                "entry_date": entry.isoformat() if entry else None, "exit_date": exit_day.isoformat() if exit_day else None,
                "modeled_pnl_dollars": None, "status": "MISSING OBSERVATIONS"}
            iv_entry, iv_exit = observations.get(entry), observations.get(exit_day)
            if movement is not None and iv_entry and iv_exit and entry and exit_day and exit_day > entry:
                duration = (exit_day-entry).days
                years0 = (analysis.settlement_time-analysis.valuation_time).total_seconds()/(365*86400)
                years1 = years0-duration/365
                if years1 <= 0:
                    row["status"] = "REPLAY HORIZON REACHES CURRENT CONTRACT SETTLEMENT"
                else:
                    ratio = iv_exit/iv_entry
                    def mark(spot, years, iv):
                        return sum((1 if leg.action == "BUY" else -1)*leg.quantity*
                            _black_scholes_value(leg.kind,spot,leg.strike,years,iv,analysis.risk_free_rate,
                                                 analysis.dividend_yield) for leg in legs)
                    change = mark(analysis.spot*(1+movement),years1,analysis.atm_iv*ratio)-mark(analysis.spot,years0,analysis.atm_iv)
                    row.update(status="HYPOTHETICAL MODEL REPLAY", stock_return_pct=movement*100,
                        iv_ratio=ratio, horizon_days=duration,
                        modeled_pnl_dollars=change*analysis.contract_multiplier-analysis.fee_dollars-analysis.slippage_dollars)
            rows.append(row)
    values = [row["modeled_pnl_dollars"] for row in rows if row["modeled_pnl_dollars"] is not None]
    stats = _stats(values)
    return {"rows": rows, "summary": {"n": stats["n"], "mean_modeled_pnl": stats["mean"],
            "median_modeled_pnl": stats["median"], "excluded": len(rows)-len(values), "small_sample": stats["small_sample"]},
        "not_actual_options_pnl": True,
        "label": "HYPOTHETICAL REPLAY // Current legs; observed historical stock/IV ratios; flat-IV European approximation, calibrated model change and selected costs. Not actual options P/L.",
        "warnings": ["Historical option quotes/fills, volatility skew, dividends, early exercise and assignment are not modeled."] +
            (["American-option positions use a European approximation; interim/assignment exposure is not capped."]
             if any(getattr(leg,"exercise_style",None) != "EUROPEAN" for leg in legs) else [])}
