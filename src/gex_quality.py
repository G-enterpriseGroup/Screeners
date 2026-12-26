"""Validate E*TRADE GEX inputs without inventing prices, Greeks or model inputs.

This GEX-only dependency deliberately uses no broker, UI or pricing imports.
Freshness limits below are application policies, not exchange guarantees.
"""

from __future__ import annotations

import copy
import math
import re
from datetime import date, datetime, timezone
from typing import Any


FRESHNESS_BUDGET_SECONDS = 300
_FUTURE_TOLERANCE_SECONDS = 60
CURRENT_METHOD = "ETRADE_FEED_GAMMA_V2"
PROFILE_MODEL = "BARCHART_PUBLIC_CLIENT_PROFILE_V1"
ASSUMPTIONS = (
    "Calls contribute positive GEX and puts negative GEX; open interest does not identify dealer inventory.",
    "Gamma is the broker's reported sensitivity estimate; its pricing inputs and Greek valuation time are not independently verified.",
    "Standard, unadjusted contracts use a 100-share or 100-dollar index multiplier.",
    "GEX is gamma × open interest × 100 × spot² × 0.01, aggregated by strike.",
    "Call wall selects maximum call GEX at/above spot; put wall selects maximum put-GEX magnitude at/below spot. If that side has no candidates, use all strikes on that side. Ties use the lowest strike; max OI is separate.",
    "Flip follows the inspected Barchart public client: zero rate/dividend, DTE/365 (0DTE uses 1/262), exponential moneyness damping 25, returned-strike grid and linear nearest crossing. These are disclosed vendor model constants, not observed rates or dividends.",
    "E*TRADE profile IV is the mean reported call/put IV at the nearest returned strike per expiry; calendar DTE uses New York dates. Barchart supplies its own expiry-average IV/DTE, so identical vendor values are not asserted.",
    "Missing nearest-contract IV may be recovered only from the same option's OPTIONS quote or targeted chain, with identity/timestamp/source evidence; no rescaling, farther strike or IV default is used.",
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
_IV_QUOTE_TYPES = _CLOSED_TYPES | _REALTIME_TYPES | {"DELAYED", "INDICATIVE_REALTIME"}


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


def _chain_contract_root(option: dict, symbol: str, expiration: str, cp: str,
                         strike: float, label: str) -> str:
    """Keep SPX/SPXW contract identity distinct without accepting arbitrary aliases."""
    requested = str(symbol).strip().upper()
    reported = str(_field(option, "symbol") or "").strip().upper()
    if requested != "SPX":
        if reported and reported != requested:
            raise ValueError(f"{label}: option underlying symbol mismatch")
        return requested

    # Cboe lists SPXW as the PM-settled root on the SPX index. E*TRADE
    # documents optionRootSymbol and the full contract identity in osiKey.
    allowed = {"SPX", "SPXW"}
    declared = str(_field(option, "optionRootSymbol") or "").strip().upper()
    if declared and declared not in allowed:
        raise ValueError(f"{label}: option root is outside the requested SPX index")
    osi_root = ""
    osi_raw = _field(option, "osiKey")
    if osi_raw is not None:
        osi = _osi_identity(osi_raw)
        if not isinstance(osi, tuple) or osi[0] not in allowed or (
            osi[1] != expiration.replace("-", "")[2:] or osi[2] != cp
            or not math.isclose(int(osi[3]), strike * 1000, rel_tol=0, abs_tol=1e-7)
        ):
            raise ValueError(f"{label}: OSI key conflicts with the requested SPX contract")
        osi_root = osi[0]
    if declared and osi_root and declared != osi_root:
        raise ValueError(f"{label}: option root conflicts with its OSI key")
    root = osi_root or declared or requested
    if reported and reported != requested and (
        reported != root or not (declared or osi_root)
    ):
        raise ValueError(f"{label}: option underlying symbol mismatch")
    return root


def parse_chain(chain: dict, *, symbol: str, expiration: str, dte: int, spot: float | None = None,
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
    identities: set[tuple[str, str, float]] = set()
    contract_roots: set[str] = set()
    unverified_spx_root = False
    strike_grid: set[float] = set()
    iv_by_strike: dict[float, dict[str, float]] = {}
    osi_by_strike: dict[float, dict[str, str]] = {}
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
            root = _chain_contract_root(option, symbol, expiration, cp, strike, label)
            contract_roots.add(root)
            if str(symbol).strip().upper() == "SPX" and not (
                _field(option, "optionRootSymbol") or _field(option, "osiKey")
            ):
                unverified_spx_root = True
            strike_grid.add(strike)
            osi = _field(option, "osiKey")
            if osi is not None:
                osi_by_strike.setdefault(strike, {})[cp] = str(osi).strip()
            identity = (root, cp, strike)
            if identity in identities:
                raise ValueError(f"{label}: duplicate option side/strike for the requested expiration")
            identities.add(identity)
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
            greeks = _field(option, "OptionGreeks", "optionGreek") or {}
            iv_raw = _field(greeks, "iv", "impliedVolatility", "implied_volatility")
            if iv_raw is None:
                iv_raw = _field(option, "iv", "impliedVolatility", "implied_volatility")
            iv = _number(iv_raw)
            if iv is not None and iv > 0:
                iv_by_strike.setdefault(strike, {})[cp] = iv
            if oi == 0:
                report["zeroOpenInterestContracts"] += 1
                continue
            gamma = _number(_field(greeks, "gamma"))
            if gamma is None or gamma < 0:
                raise ValueError(f"{label}: positive open interest requires finite nonnegative broker gamma")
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
            contracts.append({"cp": cp, "strike": strike, "expiration": str(expiration), "dte": int(dte), "oi": oi,
                              "iv": iv, "iv_from_feed": iv is not None, "gamma_now": gamma})
    if not report["optionRowsReceived"]:
        raise ValueError(f"{symbol} {expiration}: option chain contained no option rows")
    report["optionRows"] = report["optionRowsReceived"]
    report["contractsUsed"] = len(contracts)
    report["callOpenInterest"] = sum(row["oi"] for row in contracts if row["cp"] == "C")
    report["putOpenInterest"] = sum(row["oi"] for row in contracts if row["cp"] == "P")
    report["strikeMin"] = min((row["strike"] for row in contracts), default=None)
    report["strikeMax"] = max((row["strike"] for row in contracts), default=None)
    report["strikeGrid"] = sorted(strike_grid)
    nearest = min(strike_grid, key=lambda value: (abs(value - spot), value)) if _number(spot) is not None and spot > 0 and strike_grid else None
    atm = iv_by_strike.get(nearest, {})
    call_iv, put_iv = atm.get("C"), atm.get("P")
    average = (call_iv / 2 + put_iv / 2) if call_iv is not None and put_iv is not None else None
    report["profileIv"] = {
        "basis": "ETRADE_NEAREST_STRIKE_CALL_PUT_MEAN", "strike": nearest,
        "callIv": call_iv, "putIv": put_iv, "value": average,
        "chainIv": {"C": call_iv, "P": put_iv}, "osiKeys": osi_by_strike.get(nearest, {}),
        "vendorEquivalent": False,
        "reason": "Mean of reported call/put IV at the nearest returned strike; no alternate strike or IV default." if average is not None else "The nearest returned strike needs both reported call and put IV; no IV default or farther-strike substitution.",
    }
    if str(symbol).strip().upper() == "SPX":
        report["optionRoots"] = sorted(contract_roots)
        report["profileIv"]["optionRoot"] = next(iter(contract_roots), None) if len(contract_roots) == 1 else None
        if len(contract_roots) > 1:
            if unverified_spx_root:
                raise ValueError(f"{symbol} {expiration}: mixed SPX roots require an explicit root or OSI key on every contract")
            # The profile currently has one IV per expiry, not per settlement
            # root. Do not let response order select one of two distinct roots.
            report["profileIv"].update(
                callIv=None, putIv=None, value=None, chainIv={"C": None, "P": None},
                osiKeys={}, rootAmbiguous=True,
                reason="Multiple SPX option roots share this expiration; current GEX includes each contract, but the single-expiry flip model has no unambiguous root IV.",
            )
            _issue(issues, "PROFILE_IV_ROOTS_AMBIGUOUS: multiple SPX settlement roots; no root IV was selected for the flip model")
    report["symbol"] = str(symbol).strip().upper()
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


def profile_iv_missing_sides(report: dict) -> list[str]:
    """Keep the fixed nearest strike; only request absent IV for used expiries."""
    if not report.get("contractsUsed"):
        return []
    profile = report.get("profileIv") or {}
    if profile.get("rootAmbiguous") is True:
        return []
    return [cp for cp, name in (("C", "callIv"), ("P", "putIv"))
            if not (profile.get("optionRoot") == "SPXW" and not (profile.get("osiKeys") or {}).get(cp))
            if (value := _number(profile.get(name))) is None or value <= 0]


def _iv_identity(symbol: str, expiration: str, strike: Any, cp: str) -> dict:
    return {"symbol": str(symbol).strip().upper(), "securityType": "OPTN",
            "callPut": "CALL" if cp == "C" else "PUT", "expiration": expiration,
            "strike": _number(strike)}


def _iv_expiration(value: Any) -> str | None:
    parts = [_number(_field(value, name)) for name in ("expiryYear", "expiryMonth", "expiryDay")]
    if any(part is None or not part.is_integer() for part in parts):
        return None
    try:
        return date(*(int(part) for part in parts)).isoformat()
    except ValueError:
        return None


def _osi_identity(value: Any) -> Any:
    text = str(value or "").strip().upper()
    match = re.fullmatch(r"(.+?)(\d{6})([CP])(\d{8})", text)
    return (match[1].rstrip(" -"), *match.groups()[1:]) if match else text


def _iv_endpoint(identity: dict, source: str) -> str:
    return ("/v1/market/quote/" + ":".join((identity["symbol"], *identity["expiration"].split("-"),
                                          identity["callPut"], str(identity["strike"])))
            if source == "OPTION_QUOTE" else "/v1/market/optionchains")


def _iv_evidence_error(evidence: dict, expected: dict, original_osi: Any) -> str:
    if evidence.get("identity") != expected:
        return "The response does not identify the exact requested option contract."
    if type(evidence["identity"].get("strike")) not in (int, float):
        return "The IV source strike identity is invalid."
    if evidence.get("source") not in {"OPTION_QUOTE", "TARGETED_CHAIN"}:
        return "The IV source is not an approved exact-contract read."
    expected_field = "Option.OptionGreeks.iv" if evidence["source"] == "OPTION_QUOTE" else "OptionPair." + expected["callPut"].title() + ".OptionGreeks.iv"
    if evidence.get("field") != expected_field or evidence.get("endpoint") != _iv_endpoint(expected, evidence["source"]):
        return "The reported IV field or endpoint is missing."
    raw_iv = _number(evidence.get("rawIv"))
    if raw_iv is None or raw_iv <= 0 or type(evidence.get("iv")) not in (int, float) or evidence["iv"] != raw_iv:
        return "The exact contract has no finite positive reported decimal IV."
    if original_osi and _osi_identity(original_osi) != _osi_identity(evidence.get("osiKey")):
        return "The response OSI key does not match the original selected contract."
    if evidence.get("osiKey"):
        osi = _osi_identity(evidence["osiKey"])
        if not isinstance(osi, tuple) or osi[1] != expected["expiration"].replace("-", "")[2:] or osi[2] != expected["callPut"][0] or not math.isclose(int(osi[3]), expected["strike"] * 1000, rel_tol=0, abs_tol=1e-7):
            return "The response OSI key conflicts with the requested date, side or strike."
    optional = evidence.get("reportedIdentity")
    if not isinstance(optional, list) or any(not isinstance(row, dict) for row in optional):
        return "The IV source optional identity evidence is invalid."
    year, month, day = (int(value) for value in expected["expiration"].split("-"))
    for row in optional:
        for name in ("symbol", "optionUnderlier"):
            if name in row and str(row[name]).strip().upper() != expected["symbol"]:
                return "An optional IV response underlying conflicts with the requested contract."
        for name in ("optionType", "callPut"):
            if name in row and str(row[name]).upper() != expected["callPut"]:
                return "An optional IV response side conflicts with the requested contract."
        for name, value in (("strikePrice", expected["strike"]), ("expiryYear", year), ("expiryMonth", month), ("expiryDay", day)):
            if name in row and _number(row[name]) != value:
                return "An optional IV response strike or expiration conflicts with the requested contract."
    if not isinstance(evidence.get("scope"), dict) or not isinstance(evidence.get("issues"), list) or any(not isinstance(issue, str) for issue in evidence["issues"]):
        return "The IV source scope or issue metadata is invalid."
    try:
        _scope(evidence["scope"], "Recovered profile IV", [])
    except ValueError as exc:
        return str(exc)
    as_of, observed = _timestamp(evidence.get("asOf")), _timestamp(evidence.get("observedAt"))
    if as_of is None or observed is None:
        return "The IV source has no valid response or observation timestamp."
    if (datetime.fromisoformat(as_of) - datetime.fromisoformat(observed)).total_seconds() > _FUTURE_TOLERANCE_SECONDS:
        return "The IV source timestamp exceeds the 60-second future-clock allowance."
    if evidence.get("quoteType") not in _IV_QUOTE_TYPES:
        return "The IV source quote type is missing, invalid or unrecognized."
    return ""


def apply_profile_iv_recovery(report: dict, payload: Any, *, symbol: str, source: str,
                              now: datetime | None = None, error: Any = None) -> dict:
    """Fill missing nearest-contract IV only, retaining every recovery attempt."""
    if source not in {"OPTION_QUOTE", "TARGETED_CHAIN"}:
        raise ValueError("Unsupported exact-contract IV recovery source")
    result = copy.deepcopy(report)
    missing = profile_iv_missing_sides(result)
    if not missing:
        return result
    observed = _now(now).isoformat()
    profile = result["profileIv"]
    profile.setdefault("chainIv", {"C": profile.get("callIv"), "P": profile.get("putIv")})
    recovery = profile.setdefault("recovery", {})
    expiry, strike = str(result.get("expiration") or ""), profile.get("strike")
    outer = _field(payload, "QuoteResponse" if source == "OPTION_QUOTE" else "OptionChainResponse") or payload
    records = _items(_field(outer, "QuoteData")) if source == "OPTION_QUOTE" else []
    messages = _items(_field(_field(outer, "Messages"), "Message"))
    response_error = "Broker IV response contains an explicit error message." if any(
        str(_field(message, "type") or "").upper() in {"ERROR", "FATAL"} for message in messages
    ) else ""
    selected_error = ""
    if source == "TARGETED_CHAIN":
        selected = _field(outer, "SelectedED")
        selected_date = _iv_expiration({"expiry" + name.title(): _field(selected, name) for name in ("year", "month", "day")})
        if selected_date != expiry:
            selected_error = "Targeted chain SelectedED does not match the requested expiration."
    for cp in missing:
        expected = _iv_identity(symbol, expiry, strike, cp)
        candidates = []
        if source == "OPTION_QUOTE":
            candidates = [record for record in records if str(_field(_field(record, "Product"), "callPut") or "").upper() == expected["callPut"]]
        else:
            for pair in _items(_field(outer, "OptionPair", "optionPairs")):
                option = _field(pair, expected["callPut"].title())
                if isinstance(option, dict) and _number(_field(option, "strikePrice")) == _number(strike):
                    candidates.append(option)
        record = candidates[0] if len(candidates) == 1 else {}
        option = (_field(record, "Option") or {}) if source == "OPTION_QUOTE" else record
        product = _field(record, "Product") or {}
        identity = {"symbol": str(_field(product if source == "OPTION_QUOTE" else option, "symbol") or "").strip().upper(),
                    "securityType": str(_field(product, "securityType") or "").upper() if source == "OPTION_QUOTE" else "OPTN",
                    "callPut": str(_field(product, "callPut") or "").upper() if source == "OPTION_QUOTE" else str(_field(option, "optionType") or "").upper(),
                    "expiration": _iv_expiration(product) if source == "OPTION_QUOTE" else (expiry if not selected_error else None),
                    "strike": _number(_field(product if source == "OPTION_QUOTE" else option, "strikePrice"))}
        greeks = _field(option, "OptionGreeks") or {}
        raw = _field(greeks, "iv")
        raw_safe = raw if isinstance(raw, (str, int, float, bool)) or raw is None else repr(raw)
        if isinstance(raw_safe, float) and not math.isfinite(raw_safe):
            raw_safe = str(raw_safe)
        scope, scope_error, optional_identity = {}, "", []
        for container in (product, _field(record, "All"), option):
            identity_fields = {}
            for name in ("symbol", "optionUnderlier", "optionType", "callPut", "strikePrice", "expiryYear", "expiryMonth", "expiryDay"):
                value = _field(container, name)
                if value is not None:
                    identity_fields[name] = value if isinstance(value, (str, int, float, bool)) and not (isinstance(value, float) and not math.isfinite(value)) else str(value)
            if identity_fields:
                optional_identity.append(identity_fields)
            for name in ("optionCategory", "adjustedFlag", "optionMultiplier", "multiplier", "contractSize"):
                value = _field(container, name)
                if value is not None:
                    if not isinstance(value, (str, int, float, bool)) or isinstance(value, float) and not math.isfinite(value):
                        value = str(value)
                    if name in scope and scope[name] != value:
                        scope_error = "Conflicting option scope metadata in the IV response."
                    scope[name] = value
        issues = []
        try:
            _scope(scope, "Recovered profile IV", issues)
        except ValueError as exc:
            scope_error = str(exc)
        current = _field(greeks, "currentValue")
        if current is not True:
            _issue(issues, "PROFILE_IV_GREEKS_CURRENT_UNVERIFIED: broker Greek valuation time is not verified")
        evidence = {"source": source, "accepted": False, "identity": identity,
                    "endpoint": _iv_endpoint(expected, source),
                    "field": "Option.OptionGreeks.iv" if source == "OPTION_QUOTE" else "OptionPair." + expected["callPut"].title() + ".OptionGreeks.iv",
                    "rawIv": raw_safe, "iv": _number(raw), "scope": scope, "reportedIdentity": optional_identity,
                    "asOf": _timestamp(_field(record, "dateTimeUTC") if source == "OPTION_QUOTE" else _field(outer, "timeStamp")),
                    "quoteType": str(_field(record, "quoteStatus") if source == "OPTION_QUOTE" else _field(outer, "quoteType") or "UNKNOWN").strip().upper(),
                    "observedAt": observed, "currentValue": current if isinstance(current, bool) else None,
                    "osiKey": str(_field(option, "osiKey")) if _field(option, "osiKey") is not None else None, "issues": issues}
        reason = str(error) if error is not None else response_error or selected_error or scope_error
        if not reason and _field(record, "errorMessage"):
            reason = "Exact option quote contains an explicit error message."
        if not reason and len(candidates) != 1:
            reason = "Exact contract IV response is missing or ambiguous (duplicate records)."
        reason = reason or _iv_evidence_error(evidence, expected, (profile.get("osiKeys") or {}).get(cp))
        evidence.update(accepted=not bool(reason), reason=reason or "Reported decimal IV from the exact selected contract; no substitution.")
        recovery.setdefault(cp, []).append(evidence)
        if evidence["accepted"]:
            profile["callIv" if cp == "C" else "putIv"] = evidence["iv"]
    call, put = _number(profile.get("callIv")), _number(profile.get("putIv"))
    profile["value"] = call / 2 + put / 2 if call is not None and call > 0 and put is not None and put > 0 else None
    profile["reason"] = ("Mean of reported call/put IV at the fixed nearest returned strike, including validated exact-contract recovery; no alternate strike or default."
                         if profile["value"] is not None else "The fixed nearest returned strike still lacks validated call/put IV; see per-side recovery attempts. No alternate strike or default.")
    return result


def _profile_iv_recovery_error(report: dict, spot: float) -> str:
    profile = report.get("profileIv") or {}
    if not isinstance(profile, dict):
        return "Profile IV metadata is invalid."
    if "recovery" not in profile:
        return ""
    recovery, original = profile.get("recovery"), profile.get("chainIv")
    grid = report.get("strikeGrid")
    if not isinstance(recovery, dict) or set(recovery) - {"C", "P"} or not isinstance(original, dict) or not isinstance(profile.get("osiKeys", {}), dict) or not isinstance(grid, list) or not grid:
        return "Recovered profile IV has invalid original-input or recovery metadata."
    if any(type(strike) not in (int, float) or _number(strike) is None or strike <= 0 for strike in grid):
        return "Recovered profile IV has an invalid original strike grid."
    nearest = min(grid, key=lambda strike: (abs(strike - spot), strike))
    if profile.get("strike") != nearest or not report.get("symbol") or profile.get("basis") != "ETRADE_NEAREST_STRIKE_CALL_PUT_MEAN" or profile.get("vendorEquivalent") is not False:
        return "Recovered profile IV changed the fixed nearest contract."
    for cp, name in (("C", "callIv"), ("P", "putIv")):
        value = original.get(cp)
        if value is not None and (type(value) not in (int, float) or _number(value) is None or value <= 0):
            return "Recovered profile IV has an invalid original side IV."
        attempts = recovery.get(cp, [])
        if not isinstance(attempts, list):
            return "Recovered profile IV has invalid attempt records."
        for evidence in attempts:
            if not isinstance(evidence, dict) or type(evidence.get("accepted")) is not bool or not evidence.get("reason"):
                return "Recovered profile IV has incomplete per-side evidence."
            if evidence["accepted"]:
                if value is not None:
                    return "Recovered profile IV overwrote an already reported side."
                error = _iv_evidence_error(evidence, _iv_identity(report["symbol"], report["expiration"], nearest, cp), (profile.get("osiKeys") or {}).get(cp))
                if error:
                    return "Recovered profile IV evidence is invalid: " + error
                value = evidence["iv"]
        if profile.get(name) != value:
            return "Recovered profile IV does not match its original and accepted source evidence."
    call, put = profile.get("callIv"), profile.get("putIv")
    average = call / 2 + put / 2 if call is not None and put is not None else None
    if profile.get("value") != average:
        return "Recovered profile IV mean does not match its validated sides."
    return ""


def make_quality(quote: dict, reports: list[dict], contracts: list[dict], *,
                 now: datetime | None = None) -> dict:
    """Describe current feed exposure separately from the configured flip model."""
    quality = {
        "schemaVersion": 1, "currentGexUsable": True, "gammaSource": "BROKER",
        "gammaFallbackContracts": 0, "ivDefaultContracts": 0,
        "quote": copy.deepcopy(quote), "chains": copy.deepcopy(reports),
        "observedAt": _now(now).isoformat(), "assumptions": list(ASSUMPTIONS),
        "flipStatus": "INPUTS_MISSING",
        "flipReason": "Gamma profile has not been calculated; no defaults were inserted.",
        "gammaProfile": {"model": PROFILE_MODEL, "status": "INPUTS_MISSING", "gammaFlip": None,
                         "reason": "Gamma profile has not been calculated; no defaults were inserted."},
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
    iv_sources = []
    for row in chains:
        profile_iv = row.get("profileIv") if isinstance(row, dict) else None
        recovery = profile_iv.get("recovery") if isinstance(profile_iv, dict) else None
        if isinstance(recovery, dict):
            for cp, attempts in recovery.items():
                if isinstance(attempts, list):
                    iv_sources.extend((f"PROFILE_IV {row.get('expiration', '')} {cp}", evidence)
                                      for evidence in attempts if isinstance(evidence, dict) and evidence.get("accepted") is True)
    source_times: list[float] = []
    iv_times: list[float] = []
    for label, source in [("QUOTE", quote), *[(f"CHAIN {row.get('expiration', '')}", row) for row in chains if isinstance(row, dict)], *iv_sources]:
        is_iv_source = label.startswith("PROFILE_IV ")
        source_issues = source.get("issues") or []
        if not isinstance(source_issues, list) or any(not isinstance(issue, str) for issue in source_issues):
            source_issues = [f"{label}_METADATA_UNVERIFIED: invalid source issue list"]
        for issue in source_issues:
            _issue(issues, issue)
        if source_issues:
            unverified = True
        if is_iv_source:
            scope_issues: list[str] = []
            try:
                _scope(source.get("scope") or {}, label, scope_issues)
            except ValueError as exc:
                scope_issues.append(str(exc))
            if source.get("currentValue") is not True:
                scope_issues.append("PROFILE_IV_GREEKS_CURRENT_UNVERIFIED: broker Greek valuation time is not verified")
            for issue in scope_issues:
                _issue(issues, issue)
                unverified = True
        stamp = _timestamp(source.get("asOf"))
        kind = str(source.get("quoteType") or "UNKNOWN").upper()
        source["ageSeconds"] = None
        if stamp is None:
            _issue(issues, f"{label}_ASOF_UNVERIFIED: source timestamp unavailable")
            unverified = True
        else:
            seconds = datetime.fromisoformat(stamp).timestamp()
            (iv_times if is_iv_source else source_times).append(seconds)
            age = current.timestamp() - seconds
            source["ageSeconds"] = age
            if age < -_FUTURE_TOLERANCE_SECONDS:
                _issue(issues, f"{label}_FUTURE_TIMESTAMP: exceeds the application's 60-second clock allowance")
                unverified = True
            if (kind in _REALTIME_TYPES or is_iv_source) and age > FRESHNESS_BUDGET_SECONDS:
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
    if iv_times:
        all_times = source_times + iv_times
        result["profileIvSourceSkewSeconds"] = max(all_times) - min(all_times)
        if result["profileIvSourceSkewSeconds"] > FRESHNESS_BUDGET_SECONDS:
            _issue(issues, "PROFILE_IV_SOURCE_SKEW_EXCEEDED: IV and quote/chain response times span more than the application's 300-second budget")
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
    if not isinstance(result, dict) or result.get("gexMethod") != CURRENT_METHOD:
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
    for report in chains:
        error = _profile_iv_recovery_error(report, spot)
        if error:
            return "Refresh E*TRADE GEX: " + error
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
    selection = quality.get("wallSelection") or {}
    if selection.get("callWall") != "MAX_CALL_GEX" or selection.get("putWall") != "MIN_PUT_GEX" or selection.get("candidateScope") != "CALL_AT_OR_ABOVE_SPOT_PUT_AT_OR_BELOW_SPOT":
        return "Refresh E*TRADE GEX: gamma-wall selection metadata is missing or legacy."
    if any(type(selection.get(name)) is not int or selection[name] < 1 for name in ("callWallTies", "putWallTies")):
        return "Refresh E*TRADE GEX: invalid gamma-wall tie metadata."
    profile = quality.get("gammaProfile")
    if not isinstance(profile, dict) or profile.get("model") != PROFILE_MODEL or not profile.get("reason") or profile.get("status") != quality.get("flipStatus"):
        return "Refresh E*TRADE GEX: gamma-profile provenance is missing or inconsistent."
    status = profile.get("status")
    if status not in {"AVAILABLE", "NO_SIGN_CHANGE", "INPUTS_MISSING"}:
        return "Refresh E*TRADE GEX: gamma-profile status is invalid."
    recovered_reports = [row for row in chains if (row.get("profileIv") or {}).get("recovery")]
    if recovered_reports and (status != "INPUTS_MISSING" or "expiryInputs" in profile):
        inputs = profile.get("expiryInputs")
        if not isinstance(inputs, list) or any(not isinstance(row, dict) for row in inputs):
            return "Refresh E*TRADE GEX: recovered IV model-input provenance is missing."
        for report in recovered_reports:
            expected_input = {"expiration": report["expiration"], "dte": report["dte"], **report["profileIv"]}
            matching = [row for row in inputs if row.get("expiration") == report["expiration"]]
            compared = copy.deepcopy([expected_input, *matching])
            for row in compared:
                recorded_recovery = row.get("recovery")
                if not isinstance(recorded_recovery, dict) or any(not isinstance(attempts, list) for attempts in recorded_recovery.values()):
                    return "Refresh E*TRADE GEX: recovered IV model-input evidence is invalid."
                for attempts in recorded_recovery.values():
                    for evidence in attempts:
                        if not isinstance(evidence, dict):
                            return "Refresh E*TRADE GEX: recovered IV model-input evidence is invalid."
                        evidence.pop("ageSeconds", None)  # Recomputed review age is not a model input.
            if len(matching) != 1 or compared[0] != compared[1]:
                return "Refresh E*TRADE GEX: recovered IV disagrees with gamma-profile expiry inputs."
    if status == "INPUTS_MISSING":
        if result.get("gammaFlip") is not None or profile.get("gammaFlip") is not None:
            return "Refresh E*TRADE GEX: missing profile inputs cannot produce a numeric flip."
    else:
        modeled_count = (profile.get("inputCounts") or {}).get("modeled")
        if profile.get("sourceAssetSha256") != "dce20c89da31c689a374df28f5f87db3335622cb53807dff2b8e0062497a3acb" or type(modeled_count) is not int or modeled_count != used:
            return "Refresh E*TRADE GEX: gamma-profile source or contract coverage is inconsistent."
        constants = profile.get("constants") or {}
        expected = {"riskFreeRate": 0.0, "dividendYield": 0.0, "calendarDaysPerYear": 365,
                    "zeroDteYearFraction": 1 / 262, "damping": 25.0, "contractMultiplier": 100, "moveFraction": 0.01}
        if constants != expected:
            return "Refresh E*TRADE GEX: gamma-profile model constants are not validated."
        roots = profile.get("roots")
        grid = profile.get("grid")
        if not isinstance(roots, list) or any(_number(value) is None or _number(value) <= 0 for value in roots) or not isinstance(grid, list) or not grid or any(_number(value) is None or _number(value) <= 0 for value in grid) or any(type(value) not in (int, float) for value in grid) or grid != sorted(set(grid)):
            return "Refresh E*TRADE GEX: gamma-profile grid or crossings are invalid."
        points = profile.get("profile")
        if not isinstance(points, list) or len(points) != len(grid) or any(
            not isinstance(point, (list, tuple)) or len(point) != 2 or point[0] != grid[index] or _number(point[1]) is None
            for index, point in enumerate(points)
        ):
            return "Refresh E*TRADE GEX: gamma-profile points do not match the declared grid."
        crossings = []
        for (left, before), (right, after) in zip(points, points[1:]):
            before, after = float(before), float(after)
            if (before < 0 < after) or (after < 0 < before):
                scale = max(abs(before), abs(after))
                low, high = before / scale, after / scale
                crossings.append(left - low * (right - left) / (high - low))
        if len(roots) != len(crossings) or any(not math.isclose(float(root), crossing, rel_tol=1e-12, abs_tol=1e-9) for root, crossing in zip(roots, crossings)):
            return "Refresh E*TRADE GEX: gamma-flip crossings disagree with the recorded profile."
        flip = _number(result.get("gammaFlip"))
        if status == "AVAILABLE" and (flip is None or flip <= 0 or flip != _number(profile.get("gammaFlip")) or flip not in roots or not grid[0] < flip < grid[-1]):
            return "Refresh E*TRADE GEX: numeric flip does not match a validated crossing."
        if status == "AVAILABLE":
            nearest = roots[0]
            for candidate in roots[1:]:
                if abs(candidate - spot) <= abs(nearest - spot):
                    nearest = candidate
            if flip != nearest:
                return "Refresh E*TRADE GEX: selected gamma flip is not the nearest recorded crossing."
        if status == "NO_SIGN_CHANGE" and (roots or result.get("gammaFlip") is not None or profile.get("gammaFlip") is not None):
            return "Refresh E*TRADE GEX: a no-crossing profile cannot contain a numeric flip."
    review_quality(quality, now=now)
    return ""
