"""Bounded no-key EOD option observations; never a broker or an intraday feed."""
from __future__ import annotations

import copy
from datetime import date, datetime, time, timezone
import hashlib
import json
import math
import re
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests


SOURCE = "OnclickMedia public EOD options archive"
API_URL = "https://api.onclickmedia.com/options/"
IV_DEFINITION = "OnclickMedia EOD paired call/put mean at nearest quoted common strike; expiry nearest 30 calendar days"
_ET = ZoneInfo("America/New_York")


class ArchiveError(ValueError):
    """A safe public-source availability, identity or storage failure."""


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ArchiveError("Archive dates must be exact YYYY-MM-DD sessions.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ArchiveError("Archive date is invalid.") from None


def _number(value):
    try:
        number = float(value) if not isinstance(value, bool) else math.nan
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


class FreeOptionsArchiveSession:
    """Use only canonical API free scope, not the website's deeper paid API data.

    The provider currently returns six months and sixteen nearest strikes per
    expiry without a key. Returned availability and warnings are authoritative.
    Same-day closes need a nominal basis, or checked split-adjusted history
    without a later split that would change the archived strike scale.
    No cookie, API key, guessed OSI, deliverable or quote clock is manufactured.
    """

    def __init__(self, symbol, *, session=None, now=None, max_bytes=20_000_000,
                 max_dates=40, prices=None, splits=None, corporate_actions_checked=False):
        self.symbol = str(symbol).strip().upper()
        if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", self.symbol) or ".." in self.symbol:
            raise ArchiveError("A valid archive ticker is required.")
        self.session = session or requests.Session()
        self.now = now
        self.max_bytes = min(20_000_000, max(1, int(max_bytes)))
        self.max_dates = min(40, max(1, int(max_dates)))
        self.cache_bytes = 0
        self.receipts, self.errors = [], []
        self._responses, self._chains, self._dates = {}, {}, None
        self._excluded_unclosed_sessions = ()
        self._budget_exhausted = False
        self._visited, self._prices, self._price_conflicts = set(), {}, set()
        self._last_price_date = None
        self._splits = []
        self.corporate_actions_checked = corporate_actions_checked is True
        for row in splits or []:
            if not isinstance(row, dict) or row.get("symbol", self.symbol) != self.symbol:
                continue
            try:
                split_day, ratio = _day(row.get("date")), _number(row.get("ratio"))
                if ratio is None or ratio <= 0:
                    raise ArchiveError("Invalid split ratio.")
                self._splits.append(split_day)
            except ArchiveError:
                self.corporate_actions_checked = False
        self._add_prices(prices)

    def _clock(self):
        value = self.now() if callable(self.now) else self.now
        value = value or datetime.now(timezone.utc)
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ArchiveError("Archive observation clock must include a timezone.")
        return value.astimezone(timezone.utc)

    def _add_prices(self, prices):
        if prices is None:
            return
        if isinstance(prices, dict):
            rows = [{"date": day, **value} if isinstance(value, dict)
                    else {"date": day, "close": value, "adjustment": "unknown"}
                    for day, value in prices.items()]
        else:
            rows = list(prices)
        closed_dates = []
        for row in rows:
            if isinstance(row, dict) and row.get("symbol", self.symbol) == self.symbol:
                try:
                    day = _day(row.get("date"))
                    if self._closed(day) and (_number(row.get("close")) or 0) > 0:
                        closed_dates.append(day)
                except ArchiveError:
                    pass
        self._last_price_date = max([*closed_dates, *([self._last_price_date] if self._last_price_date else [])], default=None)
        for day, price in list(self._prices.items()):
            if price["adjustment"] == "split_adjusted" and any(
                    _day(day) < split <= self._last_price_date for split in self._splits):
                self._prices.pop(day)
        for row in rows:
            if not isinstance(row, dict) or row.get("symbol", self.symbol) != self.symbol:
                continue
            try:
                day = _day(row.get("date")).isoformat()
            except ArchiveError:
                continue
            price = _number(row.get("close"))
            adjustment = row.get("adjustment")
            if "yahoo" in str(row.get("source", "")).lower():
                adjustment = "split_adjusted"
            checked_adjusted = (adjustment == "split_adjusted" and self.corporate_actions_checked
                and self._last_price_date is not None
                and not any(_day(day) < split <= self._last_price_date for split in self._splits))
            if (price is not None and price > 0 and (adjustment == "raw" or checked_adjusted)
                    and isinstance(row.get("source"), str) and row["source"].strip()):
                previous = self._prices.get(day)
                if previous and abs(previous["price"]-price) > 1e-8:
                    self._price_conflicts.add(day)
                    self._prices.pop(day, None)
                elif day not in self._price_conflicts:
                    self._prices[day] = {"price": price, "source": row["source"], "adjustment": adjustment,
                        "basis": ("Observed nominal raw close" if adjustment == "raw" else
                                  "Observed split-adjusted close; no later split in checked history through "+self._last_price_date.isoformat())}

    def _closed(self, day):
        current = self._clock().astimezone(_ET)
        return day < current.date() or day == current.date() and current.time() >= time(16)

    def _request(self, params):
        key = json.dumps(params, sort_keys=True, separators=(",", ":"))
        if key in self._responses:
            return copy.deepcopy(self._responses[key])
        if self._budget_exhausted or self.cache_bytes >= self.max_bytes:
            raise ArchiveError("Historical source cache reached its aggregate byte budget; cached data remains available.")
        try:
            response = self.session.get(API_URL, params=params, timeout=(5, 12), stream=True,
                allow_redirects=False, headers={"User-Agent": "RajTerminal-EarningsResearch/1.0", "Accept": "application/json"})
            body = bytearray()
            try:
                for chunk in response.iter_content(chunk_size=65536):
                    if chunk:
                        body.extend(chunk)
                        if self.cache_bytes+len(body) > self.max_bytes:
                            self._budget_exhausted = True
                            raise ArchiveError("Historical source cache exceeds its aggregate byte budget; response excluded.")
            finally:
                response.close()
        except requests.RequestException:
            raise ArchiveError("Public EOD archive request failed; no observation was filled.") from None
        self.cache_bytes += len(body)
        try:
            content = bytes(body).decode("utf-8")
        except UnicodeError:
            raise ArchiveError("Archive response is not UTF-8 JSON.") from None
        clock = self._clock().isoformat()
        self.receipts.append({"table": "option_archive", "source": SOURCE,
            "url": API_URL+"?"+urlencode(params), "params": copy.deepcopy(params),
            "fetched_at": clock, "read_completed_at": clock, "status": response.status_code,
            "sha256": hashlib.sha256(body).hexdigest(), "content": content})
        if response.status_code != 200:
            raise ArchiveError(f"Public EOD archive returned HTTP {response.status_code}; no observation was filled.")
        try:
            value = json.loads(content.lstrip("\ufeff"))
        except ValueError:
            raise ArchiveError("Public EOD archive returned invalid JSON.") from None
        self._responses[key] = value
        return copy.deepcopy(value)

    def available_dates(self):
        if self._dates is None:
            body = self._request({"ticker": self.symbol, "list": "date"})
            if not isinstance(body, dict) or not isinstance(body.get(self.symbol), list):
                raise ArchiveError("Archive availability does not identify the requested ticker.")
            days = {_day(value) for value in body[self.symbol]}
            excluded = {day for day in days if not self._closed(day)}
            self._excluded_unclosed_sessions = tuple(day.isoformat() for day in sorted(excluded))
            self._dates = tuple(day.isoformat() for day in sorted(days-excluded))
        return self._dates

    def availability_metadata(self):
        days = self.available_dates()
        excluded = self._excluded_unclosed_sessions
        warnings = ([f"Excluded {len(excluded)} future or unclosed archive sessions ({excluded[0]} through {excluded[-1]}); completed history remains available."]
                    if excluded else [])
        return {"source": SOURCE, "first": days[0] if days else None, "last": days[-1] if days else None,
                "sessions": len(days), "excluded_unclosed_sessions": list(excluded), "warnings": warnings,
                "access": "Anonymous canonical API; returned dates only",
                "scope": "Free API currently limits history to six months and nearest sixteen strikes per expiry"}

    def chain(self, day, *, expiration=None, target_dte=30, underlying_price=None, after_date=None):
        day = _day(day).isoformat()
        after_date = _day(after_date).isoformat() if after_date is not None else None
        if not isinstance(target_dte, int) or isinstance(target_dte, bool) or not 1 <= target_dte <= 365:
            raise ArchiveError("Target expiration must be between 1 and 365 calendar days.")
        if not self._closed(_day(day)):
            raise ArchiveError(f"{self.symbol} {day}: future or unclosed archive session; no quote was requested.")
        if day not in self.available_dates():
            raise ArchiveError(f"{self.symbol} {day}: no session is available in the free archive.")
        if day not in self._visited and len(self._visited) >= self.max_dates:
            raise ArchiveError("Historical archive date budget reached; use at most eight finite event windows.")
        self._visited.add(day)
        price = self._prices.get(day)
        if underlying_price is not None:
            # A supplied record must explicitly identify its source and raw
            # adjustment convention; an unexplained number is not an observation.
            if isinstance(underlying_price, dict):
                if underlying_price.get("date") != day:
                    raise ArchiveError("Underlying close must identify this exact historical session.")
                self._add_prices([underlying_price])
                price = self._prices.get(day)
                if price is None:
                    raise ArchiveError("Underlying close must be positive, sourced, and nominal or verified free of later split adjustments.")
            else:
                raise ArchiveError("Supply an observed same-day close with its source and adjustment basis, not an unlabeled price.")
        cache_key = (day, expiration, target_dte, after_date, json.dumps(price, sort_keys=True))
        if cache_key in self._chains:
            return copy.deepcopy(self._chains[cache_key])
        start = len(self.receipts)
        inventory = self._request({"ticker": self.symbol, "date": day, "list": "expiration"})
        if not isinstance(inventory, dict):
            raise ArchiveError("Archive expiration inventory is invalid.")
        values = set()
        for kind in ("call", "put"):
            for value in inventory.get(kind, []):
                expiry = _day(value)
                if expiry > max(_day(day), _day(after_date) if after_date else _day(day)):
                    values.add(expiry.isoformat())
        if not values:
            raise ArchiveError("No future expiration exists for this archived session.")
        if expiration is None:
            expiration = min(values, key=lambda value: (abs((_day(value)-_day(day)).days-target_dte), value))
        else:
            expiration = _day(expiration).isoformat()
            if expiration not in values:
                raise ArchiveError("The exact entry expiration is unavailable on this exit session; no replacement was selected.")
        body = self._request({"ticker": self.symbol, "date": day, "expiration": expiration,
                              "data": "options_all", "output": "json-v1"})
        if not isinstance(body, list):
            raise ArchiveError("Archive option rows must be a JSON list.")
        warnings = ["Free API returns a provider-limited near-money strike subset; this is not a complete chain.",
                    "Per-unit premiums only: standard contract deliverable and multiplier are unverified.",
                    "Historical EOD observations are not live quotes or executable fills."]
        quotes, terms, excluded, conflicts = {}, {}, 0, set()
        for raw in body:
            if isinstance(raw, dict) and raw.get("warning"):
                warnings.append(str(raw["warning"])[:500])
                continue
            try:
                quote = self._quote(raw, day, expiration, price)
                identity = quote["contract_id"]
                term = (quote["expiration"], quote["kind"], quote["strike"])
                if term in terms and terms[term] != identity:
                    conflicts.update((terms[term], identity))
                terms[term] = identity
                if identity in quotes and quote != quotes[identity]:
                    conflicts.add(identity)
                else:
                    quotes[identity] = quote
            except ArchiveError:
                excluded += 1
        for identity in conflicts:
            quotes.pop(identity, None)
        gaps = []
        if excluded or conflicts:
            gaps.append(f"{excluded} invalid and {len(conflicts)} conflicting contract identities excluded.")
        if not quotes:
            gaps.append("No validated historical option quotes are available.")
        result = {"symbol": self.symbol, "date": day, "expiration": expiration,
            "spot": price["price"] if price else None, "underlying_price": price["price"] if price else None,
            "underlying_source": price["source"] if price else None,
            "underlying_adjustment": price["adjustment"] if price else "unknown",
            "underlying_price_basis": price["basis"] if price else "Unverified historical nominal close",
            "source": SOURCE, "asof": day, "date_basis": "Provider row's historical EOD session date; exact quote time unavailable",
            "quotes": sorted(quotes.values(), key=lambda q: (q["kind"], q["strike"])),
            "warnings": list(dict.fromkeys(warnings)), "gaps": gaps, "receipts": copy.deepcopy(self.receipts[start:]),
            "cache_bytes": self.cache_bytes, "max_cache_bytes": self.max_bytes, "availability": self.availability_metadata()}
        self._chains[cache_key] = result
        return copy.deepcopy(result)

    def _quote(self, raw, day, expiration, price):
        if (not isinstance(raw, dict) or raw.get("ticker") != self.symbol or raw.get("date") != day
                or raw.get("expiration") != expiration or raw.get("type") not in {"call", "put"}):
            raise ArchiveError("Historical contract identity does not match its request.")
        strike, bid, ask = (_number(raw.get(key)) for key in ("strike", "bid", "ask"))
        if strike is None or strike <= 0 or bid is None or ask is None or not 0 <= bid <= ask or ask <= 0:
            raise ArchiveError("Historical bid/ask or strike is invalid.")
        kind = raw["type"].upper()
        contract_id = raw.get("osi-key")
        basis = "Provider osi-key"
        if contract_id:
            match = re.fullmatch(r"([A-Z0-9. -]{1,6})(\d{6})([CP])(\d{8})", str(contract_id))
            if (not match or match[1].rstrip(" -") != self.symbol or match[2] != _day(expiration).strftime("%y%m%d")
                    or match[3] != kind[0] or abs(int(match[4])/1000-strike) > 1e-8):
                raise ArchiveError("Provider contract key has a different root, expiry, type or strike.")
        else:
            contract_id = f"OnclickMedia:{self.symbol}:{expiration}:{kind}:{strike:g}"
            basis = "Provider-echoed request tuple; not an OSI identifier"
        iv = _number(raw.get("implied_volatility"))
        if iv is not None and not 0 < iv <= 10:
            iv = None
        return {"symbol": self.symbol, "date": day, "expiration": expiration, "kind": kind, "strike": strike,
            "bid": bid, "ask": ask, "iv": iv, "iv_unit": "decimal", "contract_id": str(contract_id),
            "contract_id_basis": basis, "multiplier": 1, "adjustment": "quote_unit",
            "unit_basis": "Premium per underlying unit; standard deliverable unverified",
            "underlying_price": price["price"] if price else None, "underlying_source": price["source"] if price else None,
            "underlying_price_basis": price["basis"] if price else "Unverified historical nominal close",
            "source": SOURCE, "quote_time": None, "date_basis": "Provider EOD session date; exact source clock unavailable",
            **{field: _number(raw.get(field)) for field in ("bid_size", "ask_size", "volume", "open_interest", "delta")}}

    def historical_iv(self, dates, *, target_dte=30, prices=None):
        self._add_prices(prices)
        days = list(dict.fromkeys(_day(value).isoformat() for value in dates))
        if len(days) > self.max_dates:
            raise ArchiveError("Historical IV request exceeds the finite event-window date budget.")
        definition = IV_DEFINITION if target_dte == 30 else IV_DEFINITION.replace("30 calendar days", f"{target_dte} calendar days")
        rows, errors = [], []
        try:
            availability = self.availability_metadata()
            errors.extend(availability["warnings"])
        except ArchiveError as exc:
            errors.append(str(exc))
            availability = {"source": SOURCE, "sessions": 0, "error": str(exc)}
            days = []
        for day in days:
            try:
                chain = self.chain(day, target_dte=target_dte)
                if chain["spot"] is None:
                    raise ArchiveError("Observed same-day close with verified nominal price basis unavailable; ATM selection was not guessed.")
                pairs = {}
                for quote in chain["quotes"]:
                    if quote["iv"] is not None:
                        pairs.setdefault(quote["strike"], {})[quote["kind"]] = quote
                strikes = [strike for strike, pair in pairs.items() if set(pair) == {"CALL", "PUT"}]
                if not strikes:
                    raise ArchiveError("Paired call/put IV is unavailable at a common strike.")
                strike = min(strikes, key=lambda value: (abs(value-chain["spot"]), value))
                if abs(strike-chain["spot"])/chain["spot"] > .05:
                    raise ArchiveError("No common strike is within 5% of the validated underlying close; adjustment/ATM identity is unverified.")
                pair = pairs[strike]
                rows.append({"symbol": self.symbol, "date": day,
                    "iv": (pair["CALL"]["iv"]+pair["PUT"]["iv"])/2,
                    "source": SOURCE, "definition": definition, "expiration": chain["expiration"],
                    "strike": strike, "dte": (_day(chain["expiration"])-_day(day)).days,
                    "contract_ids": [pair[kind]["contract_id"] for kind in ("CALL", "PUT")]})
                errors.extend(f"{day}: {gap}" for gap in chain["gaps"])
            except ArchiveError as exc:
                errors.append(f"{day}: {exc}")
        self.errors = list(dict.fromkeys([*self.errors, *errors]))
        clock = self._clock().isoformat()
        return {"symbol": self.symbol, "events": [], "iv": rows, "prices": [], "splits": [],
            "sources": [{"table": "iv", "name": SOURCE, "url": API_URL, "last_success": clock if rows else None,
                         "stale": bool(errors), "rows": len(rows)}], "raw_sources": copy.deepcopy(self.receipts),
            "errors": list(dict.fromkeys(errors)), "fetched_at": clock, "stale": bool(errors),
            "corporate_actions_checked": False, "availability": availability,
            "cache_bytes": self.cache_bytes, "max_cache_bytes": self.max_bytes}
