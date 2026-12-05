"""Validate E*TRADE GEX inputs without inventing prices, Greeks or model inputs.

This GEX-only dependency deliberately uses no broker, UI or pricing imports.
Freshness limits below are application policies, not exchange guarantees.
"""

from __future__ import annotations

import copy
import math
from datetime import date, datetime, timezone
from typing import Any


FRESHNESS_BUDGET_SECONDS = 300
_FUTURE_TOLERANCE_SECONDS = 60
ASSUMPTIONS = (
    "Calls contribute positive GEX and puts negative GEX; open interest does not identify dealer inventory.",
    "Gamma is the broker's reported sensitivity estimate; its pricing inputs and Greek valuation time are not independently verified.",
    "Standard, unadjusted contracts use a 100-share or 100-dollar index multiplier.",
    "GEX is gamma × open interest × 100 × spot² × 0.01, aggregated by strike.",
    "Call wall selects maximum call OI; put wall selects minimum combined net GEX. Ties use the lowest strike; walls are not forced above/below spot or ordered.",
    "Open interest is the broker-reported outstanding position count, not intraday options volume.",
    "Quote and chain reads are separate observations; simultaneous Greek valuation is not verified.",
    "The 300-second age/skew budget and 60-second future-clock allowance are application policies.",
)
_COUNTERS = (
    "optionRowsReceived", "contractsUsed", "zeroOpenInterestContracts",
    "missingIvContracts", "zeroGammaContracts", "unverifiedGreeksContracts",
    "scopeUnverifiedContracts", "missingOptionTimestampContracts",
)
_CLOSED_TYPES = {"CLOSING", "EH_CLOSED", "EH_BEFORE_OPEN"}
_REALTIME_TYPES = {"REALTIME", "EH_REALTIME"}


def _field(value: Any, *names: str) -> Any:
    if not isinstance(value, dict):
        return None
    for name in names:
        for key, item in value.items():
            if str(key).casefold() == name.casefold() and item is not None:
                return item
    return None


def _items(value: Any) -> list:
    return value if isinstance(value, list) else ([] if value is None else [value])


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _now(now: datetime | None) -> datetime:
    value = now if now is not None else datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("GEX quality requires a timezone-aware observation time")
    return value.astimezone(timezone.utc)


def _timestamp(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = _number(value)
        if number is not None:
            parsed = datetime.fromtimestamp(number, timezone.utc) if number > 0 else None
        elif isinstance(value, str):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return None
        else:
            return None
        return parsed.astimezone(timezone.utc).isoformat() if parsed else None
    except (ValueError, OverflowError, OSError):
        return None


def _issue(issues: list[str], message: str) -> None:
    if message not in issues:
        issues.append(message)


def _symbol(record: dict) -> str:
    product = _field(record, "Product")
    value = _field(product, "symbol") or _field(record, "symbol")
    if value is None:
        for name in ("All", "Intraday"):
            value = _field(_field(record, name), "symbol")
            if value is not None:
                break
    return str(value or "").strip().upper()


def read_quote(payload: dict, *, symbol: str, now: datetime | None = None) -> dict:
    """Read a broker last price and retain separate source/observation times."""
    observed = _now(now).isoformat()
    outer = _field(payload, "QuoteResponse") or payload
    records = _items(_field(outer, "QuoteData")) or [outer]
    records = [record for record in records if isinstance(record, dict)]
    requested = str(symbol).strip().upper()
    matching = [record for record in records if _symbol(record) == requested]
    if len(matching) > 1:
        raise ValueError(f"{requested}: ambiguous duplicate broker quote records")
    if matching:
        record = matching[0]
    elif len(records) == 1 and not _symbol(records[0]):
        record = records[0]
    else:
        raise ValueError(f"{requested}: quote did not identify the requested symbol")
    issues: list[str] = []
    if not _symbol(record):
        _issue(issues, "QUOTE_SYMBOL_UNVERIFIED: broker quote has no symbol")
    spot = None
    price_container = record
    for container in (_field(record, "All"), _field(record, "Intraday"), record):
        raw = _field(container, "lastTrade", "lastPrice")
        if raw is not None:
            spot = _number(raw)
            price_container = container
            break
    if spot is None or spot <= 0:
        raise ValueError(f"{requested}: missing or invalid broker last price; no midpoint/previous-close substitution")
    as_of = _timestamp(_field(record, "dateTimeUTC"))
    last_trade_time = _field(price_container, "timeOfLastTrade")
    if last_trade_time is None:
        last_trade_time = _field(record, "timeOfLastTrade")
    last_trade_as_of = _timestamp(last_trade_time)
    quote_type = str(_field(record, "quoteStatus", "quoteType") or "UNKNOWN").strip().upper()
    if as_of is None:
        _issue(issues, "QUOTE_TIMESTAMP_UNVERIFIED: missing or invalid broker dateTimeUTC")
    if last_trade_as_of is None:
        _issue(issues, "QUOTE_TRADE_TIMESTAMP_UNVERIFIED: last trade time is unavailable; quote response time is not a trade timestamp")
    if quote_type == "UNKNOWN":
        _issue(issues, "QUOTE_TYPE_UNVERIFIED: broker quote type is missing")
    return {"spot": spot, "asOf": as_of, "lastTradeAsOf": last_trade_as_of, "quoteType": quote_type,
            "priceBasis": "BROKER_LAST", "observedAt": observed, "issues": issues}


def _scope(option: dict, label: str, issues: list[str]) -> bool:
    category = _field(option, "optionCategory")
    if category is not None and str(category).strip().upper() != "STANDARD":
        raise ValueError(f"{label}: non-standard option category {category}")
    adjusted = _field(option, "adjustedFlag")
    if adjusted is True or (isinstance(adjusted, str) and adjusted.strip().lower() == "true"):
        raise ValueError(f"{label}: adjusted contracts are outside standard GEX scope")
    if adjusted is not None and adjusted is not False and not (
        isinstance(adjusted, str) and adjusted.strip().lower() == "false"
    ):
        raise ValueError(f"{label}: invalid adjustedFlag")
    for name in ("optionMultiplier", "multiplier", "contractSize"):
        raw = _field(option, name)
        if raw is not None and _number(raw) != 100.0:
            raise ValueError(f"{label}: {name} must be 100 for standard GEX scope")
    unverified = category is None or adjusted is None
    if unverified:
        _issue(issues, "SCOPE_UNVERIFIED: some returned options omit standard/adjusted metadata")
    return unverified


def parse_chain(chain: dict, *, symbol: str, expiration: str, dte: int,
                now: datetime | None = None) -> tuple[list[dict], dict]:
    """Require OI and feed gamma; preserve zeros and leave unavailable IV empty."""
    observed = _now(now).isoformat()
    outer = _field(chain, "OptionChainResponse") or chain
    pairs = _items(_field(outer, "OptionPair", "optionPairs"))
    issues: list[str] = []
    report = {name: 0 for name in _COUNTERS}
    report.update(expiration=str(expiration), dte=int(dte), optionRows=0,
                  quoteType=str(_field(outer, "quoteType") or "UNKNOWN").strip().upper(),
                  asOf=_timestamp(_field(outer, "timeStamp")), observedAt=observed,
                  optionAsOfMin=None, optionAsOfMax=None, issues=issues)
    if report["asOf"] is None:
        _issue(issues, "CHAIN_TIMESTAMP_UNVERIFIED: missing or invalid broker response timestamp")
    if report["quoteType"] == "UNKNOWN":
        _issue(issues, "CHAIN_TYPE_UNVERIFIED: broker chain quote type is missing")
    expected_expiry = date.fromisoformat(expiration)
    selected = _field(outer, "SelectedED", "selected")
    if selected is None:
        _issue(issues, "EXPIRATION_UNVERIFIED: broker chain omits SelectedED")
    else:
        parts = [_number(_field(selected, field)) for field in ("year", "month", "day")]
        if any(part is None or not part.is_integer() for part in parts):
            raise ValueError(f"{symbol} {expiration}: invalid broker SelectedED")
        try:
            selected_expiry = date(*(int(part) for part in parts))
        except ValueError as exc:
            raise ValueError(f"{symbol} {expiration}: invalid broker SelectedED") from exc
        if selected_expiry != expected_expiry:
            raise ValueError(f"{symbol} {expiration}: broker SelectedED expiration mismatch")
    contracts: list[dict] = []
    option_times: list[str] = []
    identities: set[tuple[str, float]] = set()
    for index, pair in enumerate(pairs):
        if not isinstance(pair, dict):
            raise ValueError(f"{symbol} {expiration}: invalid option pair {index + 1}")
        for cp, side in (("C", "Call"), ("P", "Put")):
            option = _field(pair, side)
            if option is None:
                continue
            label = f"{symbol} {expiration} {side} row {index + 1}"
            if not isinstance(option, dict):
                raise ValueError(f"{label}: invalid option record")
            report["optionRowsReceived"] += 1
            strike = _number(_field(option, "strikePrice", "strike"))
            if strike is None or strike <= 0:
                raise ValueError(f"{label}: missing or invalid positive strike")
            label += f" strike {strike:g}"
            identity = (cp, strike)
            if identity in identities:
                raise ValueError(f"{label}: duplicate option side/strike for the requested expiration")
            identities.add(identity)
            underlying = _field(option, "symbol")
            if underlying is not None and str(underlying).strip().upper() != str(symbol).strip().upper():
                raise ValueError(f"{label}: option underlying symbol mismatch")
            oi = _number(_field(option, "openInterest", "open_interest", "oi"))
            if oi is None or oi < 0 or not oi.is_integer():
                raise ValueError(f"{label}: missing or invalid nonnegative integral open interest")
            unverified_scope = _scope(option, label, issues)
            option_type = _field(option, "optionType")
            if option_type is not None and str(option_type).upper() != side.upper():
                raise ValueError(f"{label}: option type conflicts with chain side")
            option_time = _timestamp(_field(option, "timeStamp"))
            if option_time is not None:
                option_times.append(option_time)
            if oi == 0:
                report["zeroOpenInterestContracts"] += 1
                continue
            greeks = _field(option, "OptionGreeks", "optionGreek") or {}
            gamma = _number(_field(greeks, "gamma"))
            if gamma is None or gamma < 0:
                raise ValueError(f"{label}: positive open interest requires finite nonnegative broker gamma")
            iv_raw = _field(greeks, "iv", "impliedVolatility", "implied_volatility")
            if iv_raw is None:
                iv_raw = _field(option, "iv", "impliedVolatility", "implied_volatility")
            iv = _number(iv_raw)
            if iv is None or iv <= 0:
                iv = None
                report["missingIvContracts"] += 1
            if gamma == 0:
                report["zeroGammaContracts"] += 1
            if _field(greeks, "currentValue") is not True:
                report["unverifiedGreeksContracts"] += 1
            if option_time is None:
                report["missingOptionTimestampContracts"] += 1
            if unverified_scope:
                report["scopeUnverifiedContracts"] += 1
            contracts.append({"cp": cp, "strike": strike, "dte": int(dte), "oi": oi,
                              "iv": iv, "iv_from_feed": iv is not None, "gamma_now": gamma})
    if not report["optionRowsReceived"]:
        raise ValueError(f"{symbol} {expiration}: option chain contained no option rows")
    report["optionRows"] = report["optionRowsReceived"]
    report["contractsUsed"] = len(contracts)
    report["callOpenInterest"] = sum(row["oi"] for row in contracts if row["cp"] == "C")
    report["putOpenInterest"] = sum(row["oi"] for row in contracts if row["cp"] == "P")
    report["strikeMin"] = min((row["strike"] for row in contracts), default=None)
    report["strikeMax"] = max((row["strike"] for row in contracts), default=None)
    if option_times:
        report["optionAsOfMin"], report["optionAsOfMax"] = min(option_times), max(option_times)
    for counter, message in (
        ("missingIvContracts", "IV_UNAVAILABLE: some positive-OI options lack usable broker IV; no IV default was inserted"),
        ("unverifiedGreeksContracts", "GREEKS_CURRENT_UNVERIFIED: currentValue is false/missing; its freshness interval is undocumented"),
        ("missingOptionTimestampContracts", "OPTION_TIMESTAMP_UNVERIFIED: some positive-OI options lack an option timestamp"),
    ):
        if report[counter]:
            _issue(issues, message)
    return contracts, report


def make_quality(quote: dict, reports: list[dict], contracts: list[dict], *,
                 now: datetime | None = None) -> dict:
    """Describe validated current exposure independently of the unavailable flip."""
    quality = {
        "schemaVersion": 1, "currentGexUsable": True, "gammaSource": "BROKER",
        "gammaFallbackContracts": 0, "ivDefaultContracts": 0,
        "quote": copy.deepcopy(quote), "chains": copy.deepcopy(reports),
        "observedAt": _now(now).isoformat(), "assumptions": list(ASSUMPTIONS),
        "flipStatus": "UNAVAILABLE",
        "flipReason": "No modeled flip: validated rate, dividend/carry and exact-expiry-time inputs were not provided; no defaults were inserted.",
    }
    for counter in _COUNTERS:
        quality[counter] = sum(report[counter] for report in reports)
    if quality["contractsUsed"] != len(contracts) or not contracts:
        raise ValueError("GEX quality requires matching nonempty validated contract reports")
    return review_quality(quality, now=now)


def review_quality(quality: dict, *, now: datetime | None = None) -> dict:
    """Reassess source metadata using explicit app policy; never infer a session."""
    result = copy.deepcopy(quality)
    current = _now(now)
    issues: list[str] = []
    unverified = False
    as_of_snapshot = False
    quote = result.get("quote") if isinstance(result.get("quote"), dict) else {}
    chains = result.get("chains") if isinstance(result.get("chains"), list) else []
    source_times: list[float] = []
    for label, source in [("QUOTE", quote), *[(f"CHAIN {row.get('expiration', '')}", row) for row in chains if isinstance(row, dict)]]:
        source_issues = source.get("issues") or []
        if not isinstance(source_issues, list) or any(not isinstance(issue, str) for issue in source_issues):
            source_issues = [f"{label}_METADATA_UNVERIFIED: invalid source issue list"]
        for issue in source_issues:
            _issue(issues, issue)
        if source_issues:
            unverified = True
        stamp = _timestamp(source.get("asOf"))
        kind = str(source.get("quoteType") or "UNKNOWN").upper()
        source["ageSeconds"] = None
        if stamp is None:
            _issue(issues, f"{label}_ASOF_UNVERIFIED: source timestamp unavailable")
            unverified = True
        else:
            seconds = datetime.fromisoformat(stamp).timestamp()
            source_times.append(seconds)
            age = current.timestamp() - seconds
            source["ageSeconds"] = age
            if age < -_FUTURE_TOLERANCE_SECONDS:
                _issue(issues, f"{label}_FUTURE_TIMESTAMP: exceeds the application's 60-second clock allowance")
                unverified = True
            if kind in _REALTIME_TYPES and age > FRESHNESS_BUDGET_SECONDS:
                _issue(issues, f"{label}_AGE_EXCEEDED: exceeds the application's 300-second budget")
                unverified = True
        if kind in _CLOSED_TYPES:
            as_of_snapshot = True
        elif kind not in _REALTIME_TYPES:
            _issue(issues, f"{label}_TYPE_UNVERIFIED: broker reports {kind}")
            unverified = True
    trade_stamp = _timestamp(quote.get("lastTradeAsOf"))
    quote["lastTradeAgeSeconds"] = None
    if trade_stamp is None:
        _issue(issues, "QUOTE_TRADE_TIMESTAMP_UNVERIFIED: underlying last trade age is unavailable")
        unverified = True
    else:
        trade_age = current.timestamp() - datetime.fromisoformat(trade_stamp).timestamp()
        quote["lastTradeAgeSeconds"] = trade_age
        if trade_age < -_FUTURE_TOLERANCE_SECONDS:
            _issue(issues, "QUOTE_TRADE_FUTURE_TIMESTAMP: exceeds the application's 60-second clock allowance")
            unverified = True
        if quote.get("quoteType") in _REALTIME_TYPES and trade_age > FRESHNESS_BUDGET_SECONDS:
            _issue(issues, "QUOTE_TRADE_AGE_EXCEEDED: exceeds the application's 300-second budget")
            unverified = True
    skew = max(source_times) - min(source_times) if len(source_times) > 1 else None
    result["quoteChainSkewSeconds"] = skew
    if skew is not None and skew > FRESHNESS_BUDGET_SECONDS:
        _issue(issues, "SOURCE_SKEW_EXCEEDED: quote/chain response times span more than the application's 300-second budget; Greek valuation synchronization is not verified")
        unverified = True
    if not chains:
        _issue(issues, "CHAIN_PROVENANCE_UNVERIFIED: no chain reports")
        unverified = True
    result["status"] = "UNVERIFIED" if unverified else ("ASOF" if as_of_snapshot else "REPORTED")
    result["issues"] = issues
    result["reviewedAt"] = current.isoformat()
    return result


def quality_error(result: dict, *, now: datetime | None = None) -> str:
    """Reject legacy/substituted or inconsistent results at the export boundary."""
    if not isinstance(result, dict) or result.get("gexMethod") != "ETRADE_FEED_GAMMA_V1":
        return "Refresh E*TRADE GEX: the result does not use validated broker gamma."
    quality = result.get("dataQuality")
    if not isinstance(quality, dict) or type(quality.get("schemaVersion")) is not int or quality["schemaVersion"] != 1:
        return "Refresh E*TRADE GEX: input-quality metadata is missing or legacy."
    if quality.get("currentGexUsable") is not True or quality.get("gammaSource") != "BROKER":
        return "Refresh E*TRADE GEX: broker-gamma inputs are not usable."
    for name in ("gammaFallbackContracts", "ivDefaultContracts"):
        if type(quality.get(name)) is not int or quality[name] != 0:
            return "Refresh E*TRADE GEX: substituted gamma or IV is not permitted."
    for name in _COUNTERS:
        value = quality.get(name)
        if type(value) is not int or value < 0:
            return f"Refresh E*TRADE GEX: invalid quality count {name}."
    quote = quality.get("quote")
    spot = _number(result.get("spot"))
    if not isinstance(quote, dict) or spot is None or spot <= 0 or _number(quote.get("spot")) != spot or quote.get("priceBasis") != "BROKER_LAST":
        return "Refresh E*TRADE GEX: invalid or inconsistent broker spot provenance."
    chains = quality.get("chains")
    if not isinstance(chains, list) or not chains or any(not isinstance(row, dict) for row in chains):
        return "Refresh E*TRADE GEX: chain provenance is missing."
    for name in _COUNTERS:
        values = [row.get(name) for row in chains]
        if any(type(value) is not int or value < 0 for value in values) or sum(values) != quality[name]:
            return f"Refresh E*TRADE GEX: inconsistent chain count {name}."
    used = quality["contractsUsed"]
    if used <= 0 or type(result.get("contractsUsed")) is not int or result["contractsUsed"] != used or quality["optionRowsReceived"] != used + quality["zeroOpenInterestContracts"]:
        return "Refresh E*TRADE GEX: incomplete contract coverage counts."
    if any(quality[name] > used for name in _COUNTERS[3:]):
        return "Refresh E*TRADE GEX: impossible input-quality counts."
    if _number(result.get("netCurrent")) is None:
        return "Refresh E*TRADE GEX: net exposure is missing or nonfinite."
    for name, value_key in (("callWall", "value"), ("putWall", "value"),
                            ("maxCallOi", "call_oi"), ("maxPutOi", "put_oi")):
        row = result.get(name)
        strike = _number(row.get("strike")) if isinstance(row, dict) else None
        value = _number(row.get(value_key)) if isinstance(row, dict) else None
        if strike is None or strike <= 0 or value is None or (value_key != "value" and (value < 0 or not value.is_integer())):
            return f"Refresh E*TRADE GEX: invalid packed output {name}."
    top = result.get("topGex")
    if not isinstance(top, list) or not top:
        return "Refresh E*TRADE GEX: ranked strike outputs are missing."
    for row in top:
        strike = _number(row.get("strike")) if isinstance(row, dict) else None
        if strike is None or strike <= 0 or _number(row.get("net_gex")) is None:
            return "Refresh E*TRADE GEX: ranked strike outputs are nonfinite."
    if quality.get("flipStatus") != "UNAVAILABLE" or result.get("gammaFlip") is not None:
        return "Refresh E*TRADE GEX: an unconfigured modeled flip is not permitted."
    review_quality(quality, now=now)
    return ""
