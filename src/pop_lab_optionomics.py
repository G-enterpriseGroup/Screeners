"""Public, provider-reported earnings IV pairs, separate from daily IV history.

The page identifies reaction sessions, not announcement dates. Its archived
call/put IV averages are observations reported by Optionomics; original quote
timestamps, vendor, underlying prices and option identifiers are unavailable.
No announcement date, exact timestamp or missing IV window is reconstructed.
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone
import hashlib
import math
import re
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup


SOURCE = "Optionomics public earnings IV history"
DEFINITION = "Optionomics fixed-strike call/put archived annualized IV mean; expiry nearest 14 days"
_MAX_BYTES = 5_000_000
_ET = ZoneInfo("America/New_York")
_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"


def _clock(value):
    value = value or datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Research clock must include a timezone")
    return value.astimezone(timezone.utc)


def _symbol(value):
    value = str(value or "").strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,14}", value):
        raise ValueError("A valid equity symbol is required")
    return value


def _date(value):
    return datetime.strptime(value, "%B %d, %Y").date()


def _download(url):
    request = Request(url, headers={"User-Agent": "RajTerminal-EarningsResearch/1.0", "Accept": "text/html"})
    with urlopen(request, timeout=12) as response:
        body = response.read(_MAX_BYTES + 1)
    if len(body) > _MAX_BYTES:
        raise ValueError("Public IV source exceeds 5 MB")
    return body.decode("utf-8-sig")


def parse_optionomics_history(body, symbol, *, now=None):
    """Read only the visible IV section; fail closed on changed provenance/schema.

    IV values are decimals. Relative changes and percentage-point changes are
    retained as reported because the displayed IV values are rounded. Dates
    identify observation sessions; exact quote times remain unknown.
    """
    symbol, clock = _symbol(symbol), _clock(now)
    if not isinstance(body, (str, bytes)) or len(body.encode() if isinstance(body, str) else body) > _MAX_BYTES:
        raise ValueError("Public IV source must be HTML of at most 5 MB")
    soup = BeautifulSoup(body, "html.parser")
    heading = soup.find("h1")
    if heading is None or heading.get_text(" ", strip=True) != f"{symbol} earnings moves":
        raise ValueError("Public IV page does not identify the requested symbol")
    section = soup.select_one("section#iv-crush")
    if section is None:
        raise ValueError("Public earnings IV section is unavailable or its schema changed")
    method = next((detail for detail in section.find_all("details") if detail.find("summary")
                   and detail.find("summary").get_text(" ", strip=True) == "How the IV history is measured"), None)
    text = method.get_text(" ", strip=True).lower() if method else ""
    if not all(phrase in text for phrase in ("simple average", "archived iv values", "end-of-day")):
        raise ValueError("Public IV definition is unavailable or changed")
    count_node = section.select_one(".tool-section-head > p")
    counts = re.fullmatch(r"(\d+) of (\d+) events compared", count_node.get_text(" ", strip=True)) if count_node else None
    if counts is None:
        raise ValueError("Public IV coverage counts are unavailable")
    compared, total = (int(value) for value in counts.groups())
    if not 0 <= compared <= total <= 100:
        raise ValueError("Invalid public IV coverage counts")
    url = f"https://www.optionomics.ai/earnings-moves/{quote(symbol, safe='')}"
    events = []
    today = clock.astimezone(_ET).date()

    def base(reaction):
        if reaction is not None and (reaction > today or (
                reaction == today and clock.astimezone(_ET).time() < time(16))):
            raise ValueError("Public IV observation session has not completed")
        day = reaction.isoformat() if reaction is not None else None
        return {"symbol": symbol, "event_date": None, "reaction_date": day,
                "event_date_basis": "Reaction session only; announcement date not supplied",
                "timing": "UNKNOWN", "pre_iv": None, "post_iv": None,
                "pre_quote_time": None, "post_quote_time": None,
                "pre_session": None, "post_session": day,
                "expiry": None, "strike": None, "kind": "CALL/PUT PAIR MEAN",
                "source": SOURCE, "source_url": url, "definition": DEFINITION,
                "iv_unit": "decimal", "relative_change_pct": None, "iv_change_pp": None,
                "quote_origin": "Provider-reported archived contract IV; original vendor unavailable",
                "session_basis": "Provider-reported regular-session end-of-day; exact quote times unavailable",
                "underlying_price": None, "option_symbols": None, "not_live": True}

    for node in section.select(".earnings-iv-row"):
        dates = node.select_one(".earnings-iv-row__date")
        stamp = dates.find("time") if dates else None
        spans = dates.find_all("span", recursive=False) if dates else []
        if stamp is None or len(spans) != 2:
            raise ValueError("Public IV observation dates are incomplete")
        reaction = date.fromisoformat(stamp.get("datetime", ""))
        pre_match = re.fullmatch(r"From (.+) close", spans[0].get_text(" ", strip=True))
        contract = re.fullmatch(r"Expiry (.+) · Strike \$([\d,]+(?:\.\d+)?)", spans[1].get_text(" ", strip=True))
        bars = node.select_one(".earnings-iv-bars")
        values = re.fullmatch(rf"IV before ({_NUMBER})%, after ({_NUMBER})%", bars.get("aria-label", "")) if bars else None
        change = node.select_one(".earnings-iv-row__change")
        relative = change.find("strong") if change else None
        points = change.find("span") if change else None
        relative_match = re.fullmatch(rf"({_NUMBER})%", relative.get_text(strip=True)) if relative else None
        points_match = re.fullmatch(rf"({_NUMBER}) pp", points.get_text(" ", strip=True)) if points else None
        if any(value is None for value in (pre_match, contract, values, relative_match, points_match)):
            raise ValueError("Public IV pair or contract fields are incomplete")
        pre, expiry = _date(pre_match[1]), _date(contract[1])
        strike = float(contract[2].replace(",", ""))
        before, after = (float(value) / 100 for value in values.groups())
        relative_value, points_value = float(relative_match[1]), float(points_match[1])
        if not pre < reaction <= expiry or not all(math.isfinite(value) for value in (
                strike, before, after, relative_value, points_value)) or min(strike, before, after) <= 0:
            raise ValueError("Invalid public IV pair or contract")
        # Two-decimal displayed IVs may not reproduce the provider's changes
        # exactly; reject a contradictory sign without replacing its precision.
        if abs(after - before) > 0.0001 and ((after > before) != (relative_value > 0)
                or (after > before) != (points_value > 0)):
            raise ValueError("Public IV changes contradict the observed pair")
        events.append({**base(reaction), "pre_iv": before, "post_iv": after,
                       "pre_session": pre.isoformat(), "expiry": expiry.isoformat(), "strike": strike,
                       "relative_change_pct": relative_value, "iv_change_pp": points_value,
                       "status": "OBSERVED PAIR", "reason": ""})

    if len(events) != compared:
        raise ValueError("Public IV paired count does not match its observations")
    missing = section.select_one(".earnings-iv-missing")
    for node in missing.select("li") if missing else []:
        spans = node.find_all("span", recursive=False)
        if len(spans) != 2 or not spans[1].get_text(" ", strip=True):
            raise ValueError("Public IV exclusion details are incomplete")
        date_text = spans[0].get_text(" ", strip=True)
        reaction = None if date_text == "Reaction date unavailable" else _date(date_text)
        events.append({**base(reaction), "status": "UNAVAILABLE",
                       "reason": spans[1].get_text(" ", strip=True)})
    dated = [row["reaction_date"] for row in events if row["reaction_date"] is not None]
    if len(events) != total or len(set(dated)) != len(dated):
        raise ValueError("Public IV coverage is incomplete or contains duplicate reaction sessions")
    events.sort(key=lambda row: row["reaction_date"] or "", reverse=True)
    observed = [row for row in events if row["status"] == "OBSERVED PAIR"]
    return {"symbol": symbol, "events": events, "source": SOURCE, "definition": DEFINITION,
            "source_url": url, "fetched_at": clock.isoformat(), "stale": False,
            "coverage": {"reported_events": total, "paired_events": compared,
                         "excluded_events": total - compared,
                         "first_reaction": min((row["reaction_date"] for row in observed), default=None),
                         "last_reaction": max((row["reaction_date"] for row in observed), default=None),
                         "daily_iv_available": False, "announcement_dates_available": False,
                         "exact_quote_times_available": False}}


def load_optionomics_history(symbol, *, now=None, fetch=None):
    """Fetch one ordinary public page; no credentials, retries or hidden API."""
    symbol = _symbol(symbol)
    url = f"https://www.optionomics.ai/earnings-moves/{quote(symbol, safe='')}"
    body = (fetch or _download)(url)
    result = parse_optionomics_history(body, symbol, now=now)
    original = body.decode("utf-8-sig") if isinstance(body, bytes) else body
    result["raw_source"] = {"url": url, "fetched_at": result["fetched_at"],
                            "sha256": hashlib.sha256(original.encode()).hexdigest(), "content": original}
    return result
