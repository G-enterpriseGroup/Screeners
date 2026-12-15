"""Earnings Calendars' isolated pricing, scenarios and atomic order validation.

All premiums are per share; standard US equity contracts contain 100 shares.
Scenarios use European Black-Scholes, separate near/far volatility assumptions,
and no earnings-jump distribution. They are neither forecasts nor probabilities.
No function in this module contacts a broker or submits an order.
"""
from __future__ import annotations

from datetime import date, datetime
import hashlib
import json
import math
import re
import secrets
from typing import Any
from zoneinfo import ZoneInfo

from src.option_book import extract_option_rows


GREEKS = ("delta", "gamma", "theta", "vega", "rho")
MODEL_LABEL = "Black-Scholes scenario estimate, anchored to entry debit and floored at zero; separate near/far IV; no earnings jump or early-exercise model"


def _number(value: Any, *, positive: bool = False) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) and (not positive or number > 0) else None


def _day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def market_today() -> date:
    return datetime.now(ZoneInfo("America/New_York")).date()


def _truth(value: Any) -> bool:
    return value is True or str(value).strip().lower() in {"true", "1", "yes"}


def _epoch(value: Any) -> float | None:
    number = _number(value)
    if number is not None:
        if number > 10_000_000_000:
            number /= 1000
        return number if 946684800 <= number <= 4102444800 else None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo is not None else None


def _root(osi: Any, expiry: date, side: str, strike: float) -> str | None:
    text = str(osi or "").strip().upper().replace(" ", "")
    match = re.fullmatch(r"([A-Z][A-Z.\-]{0,5}?)-{0,5}(\d{6})([CP])(\d{8})", text)
    if (not match or match[2] != expiry.strftime("%y%m%d") or match[3] != side[0]
            or abs(int(match[4]) / 1000 - strike) > 1e-8):
        return None
    return match[1]


def _pair_records(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    for key, value in payload.items():
        if key.lower() == "optionpair":
            return value if isinstance(value, list) else [value]
    for value in payload.values():
        found = _pair_records(value)
        if found:
            return found
    return []


def normalize_chain(payload: dict[str, Any], expiry: date, symbol: str) -> list[dict[str, Any]]:
    """Retain shared row parsing, joining exact raw Greeks/contract evidence.

    Standard 100-share status is established by an explicit standard category,
    an unadjusted flag, and a matching nonnumeric option root. Public yfinance's
    regular OCC identity is retained for analysis; it never authorizes trading.
    Duplicate raw identities remain rejected rather than guessed.
    """
    symbol = str(symbol).strip().upper()
    public = str(payload.get("_source") or "").upper() == "YFINANCE"
    response = payload.get("OptionChainResponse") or {}
    source_index: dict[tuple, list[dict[str, Any]]] = {}
    for pair in _pair_records(payload):
        if not isinstance(pair, dict):
            continue
        for side in ("CALL", "PUT"):
            raw = pair.get(side.title()) or pair.get(side.lower()) or pair.get(side)
            if isinstance(raw, dict):
                strike = _number(raw.get("strikePrice", raw.get("strike")), positive=True)
                source_index.setdefault((side, strike), []).append(raw)
    rows = []
    for row in extract_option_rows(payload, expiry):
        candidates = source_index.get((row["call_put"], row["strike"]), [])
        raw = candidates[0] if len(candidates) == 1 else {}
        greek = raw.get("OptionGreeks") or raw.get("optionGreeks") or {}
        greek = greek if isinstance(greek, dict) else {}
        values = {key: _number(greek.get(key)) for key in (*GREEKS, "iv")}
        if values["iv"] is not None and values["iv"] <= 0:
            values["iv"] = None
        identity_root = _root(row["osi"], expiry, row["call_put"], row["strike"])
        stated_root = str(raw.get("optionRootSymbol") or identity_root or "").strip().upper()
        flags = [raw[key] for key in ("adjustedFlag", "optionsAdjustedFlag", "adjusted", "nonstandard") if key in raw]
        adjusted = any(_truth(flag) for flag in flags)
        category = str(raw.get("optionCategory") or "").upper()
        standard = (public or (category == "STANDARD" and bool(flags))) and not adjusted
        multiplier_fields = [raw[key] for key in ("optionMultiplier", "contractSize", "multiplier") if key in raw]
        multiplier = 100 if standard and all(_number(value) == 100 for value in multiplier_fields) else None
        selected = response.get("SelectedED") or response.get("selected") or {}
        returned_expiry = expiry
        if selected:
            try:
                returned_expiry = date(int(selected["year"]), int(selected["month"]), int(selected["day"]))
            except (KeyError, TypeError, ValueError):
                returned_expiry = None
        row.update(
            underlying=symbol, root=stated_root, multiplier=multiplier,
            standard=standard, adjusted=adjusted, greeks=values,
            greeks_current=greek.get("currentValue") is not False,
            identity_valid=bool(raw and identity_root == stated_root == symbol and returned_expiry == expiry),
            quote_timestamp=_epoch(raw.get("timeStamp", response.get("timeStamp"))),
            quote_type=str(raw.get("quoteType") or response.get("quoteType") or "").upper(),
            bid_size=_number(raw.get("bidSize")), ask_size=_number(raw.get("askSize")),
            source="YFINANCE" if public else "ETRADE", duplicate_identity=len(candidates) != 1,
        )
        rows.append(row)
    return rows


def _validated_leg(row: dict[str, Any], symbol: str, expiry: date, side: str, strike: float) -> dict[str, Any]:
    leg = dict(row)
    if (_day(leg.get("expiry")) != expiry or str(leg.get("call_put")).upper() != side
            or _number(leg.get("strike")) != strike):
        raise ValueError("Calendar leg does not match its selected expiration, type and strike.")
    bid, ask = _number(leg.get("bid")), _number(leg.get("ask"), positive=True)
    if bid is None or bid <= 0 or ask is None or bid > ask:
        raise ValueError("Each calendar leg needs a positive, noncrossed bid/ask quote.")
    if (leg.get("standard") is not True or _number(leg.get("multiplier")) != 100
            or _truth(leg.get("adjusted")) or _truth(leg.get("nonstandard"))):
        raise ValueError("Calendar engine requires verified standard, unadjusted 100-share contracts.")
    root = _root(leg.get("osi"), expiry, side, strike)
    if (root != symbol or leg.get("identity_valid") is False
            or str(leg.get("root") or root).upper() != symbol
            or str(leg.get("underlying") or symbol).upper() != symbol):
        raise ValueError("Calendar contract identity/root differs from the requested ticker.")
    leg.update(expiry=expiry, call_put=side, strike=strike, bid=bid, ask=ask, root=root,
               multiplier=100, underlying=symbol, identity_valid=True)
    return leg


def build_calendar(*, symbol: str, spot: float, short_expiry: date, long_expiry: date,
                   earnings_date: date, near_rows: list[dict[str, Any]], far_rows: list[dict[str, Any]],
                   call_strike: float | None = None, put_strike: float | None = None,
                   quantity: int = 1, limit_debit: float | None = None, fee_per_contract: float = 0,
                   today: date | None = None) -> dict[str, Any]:
    """Build one/two equal-quantity same-strike time spreads, before earnings.

    Spread bid = long bid minus short ask; ask = long ask minus short bid.
    RV = full selected setup's per-share debit / stock price × 100. A double
    calendar's RV must therefore be compared only with double-calendar history.
    """
    ticker = str(symbol or "").strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z.\-]{0,5}", ticker):
        raise ValueError("A valid standard-equity ticker is required.")
    spot_value = _number(spot, positive=True)
    quantity_value = _number(quantity, positive=True)
    fee = _number(fee_per_contract)
    short, long, earnings = _day(short_expiry), _day(long_expiry), _day(earnings_date)
    current = _day(today) if today is not None else market_today()
    if spot_value is None or quantity_value is None or not quantity_value.is_integer():
        raise ValueError("Spot must be positive and quantity a positive whole number.")
    if fee is None or fee < 0:
        raise ValueError("Fee estimate per contract must be finite and nonnegative.")
    if not current or not short or not long or not earnings or not current < earnings < short < long:
        raise ValueError("Use future earnings, a short expiration after the earnings date, and a later long expiration.")
    if call_strike is None and put_strike is None:
        raise ValueError("Choose a call calendar, put calendar, or both.")
    legs = []
    for side, value in (("PUT", put_strike), ("CALL", call_strike)):
        if value is None:
            continue
        strike = _number(value, positive=True)
        if strike is None:
            raise ValueError("Calendar strikes must be positive finite amounts.")
        for rows, expiry, action, sign in ((near_rows, short, "SELL_OPEN", -1), (far_rows, long, "BUY_OPEN", 1)):
            matches = [r for r in rows if str(r.get("call_put")).upper() == side and _number(r.get("strike")) == strike]
            if len(matches) != 1:
                raise ValueError(f"Need exactly one {side} {strike:g} contract in each selected expiration.")
            leg = _validated_leg(matches[0], ticker, expiry, side, strike)
            leg.update(action=action, sign=sign)
            legs.append(leg)
    if len(legs) == 4 and float(put_strike) > float(call_strike):
        raise ValueError("Double-calendar put strike must be at or below the call strike.")
    bid = sum(leg["sign"] * leg["bid" if leg["sign"] > 0 else "ask"] for leg in legs)
    ask = sum(leg["sign"] * leg["ask" if leg["sign"] > 0 else "bid"] for leg in legs)
    mid = (bid + ask) / 2
    debit = mid if limit_debit is None else _number(limit_debit, positive=True)
    if mid <= 0 or debit is None or debit <= 0:
        raise ValueError("Calendar setup must have a positive net debit; check the quotes.")
    share_greeks = {}
    for key in GREEKS:
        values = [_number((leg.get("greeks") or {}).get(key)) for leg in legs]
        share_greeks[key] = None if any(v is None for v in values) or any(leg.get("greeks_current") is False for leg in legs) else sum(leg["sign"] * value for leg, value in zip(legs, values))
    qty = int(quantity_value)
    fees = len(legs) * fee * qty
    warnings = []
    if any(_number(leg.get("open_interest")) is None for leg in legs):
        warnings.append("Open interest is incomplete.")
    if any(_number(leg.get("volume")) is None for leg in legs):
        warnings.append("Volume is incomplete.")
    if any(_number((leg.get("greeks") or {}).get("iv"), positive=True) is None for leg in legs):
        warnings.append("IV is incomplete; scenario valuation unavailable.")
    if any(value is None for value in share_greeks.values()):
        warnings.append("Some net Greeks are unavailable; missing values are not zero.")
    if any(leg.get("greeks_current") is False for leg in legs):
        warnings.append("Broker marks some Greeks as noncurrent; model/aggregate Greeks are unavailable.")
    live_status = all(leg.get("quote_type") == "REALTIME" and _epoch(leg.get("quote_timestamp")) is not None for leg in legs)
    if not live_status:
        warnings.append("Quote status/time is not verified realtime; refresh broker quotes before review.")
    return {
        "symbol": ticker, "spot": spot_value, "valuation_date": current, "short_expiry": short, "long_expiry": long,
        "earnings_date": earnings, "expiry_gap_days": (long - short).days,
        "strategy": "double calendar" if len(legs) == 4 else f"{legs[0]['call_put'].lower()} calendar",
        "call_strike": None if call_strike is None else float(call_strike),
        "put_strike": None if put_strike is None else float(put_strike),
        "legs": legs, "spread_bid": bid, "spread_mid": mid, "spread_ask": ask,
        "debit": debit, "rv_pct": debit / spot_value * 100,
        "quantity": qty, "premium_risk": debit * 100 * qty, "fees": fees,
        "debit_risk": debit * 100 * qty + fees,
        "per_share_greeks": share_greeks,
        "net_greeks": {key: None if value is None else value * 100 * qty for key, value in share_greeks.items()},
        "min_open_interest": min((leg.get("open_interest") for leg in legs), default=None) if all(_number(leg.get("open_interest")) is not None for leg in legs) else None,
        "bid_ask_width": ask - bid, "warnings": warnings,
        "order_eligible": live_status and all(leg.get("source") == "ETRADE" for leg in legs),
        "risk_note": "Debit plus fees is the intact option-position risk; assignment can create stock exposure. Close before earnings.",
    }


def scan_calendars(*, symbol: str, spot: float, short_expiry: date, long_expiry: date,
                   earnings_date: date, near_rows: list[dict[str, Any]], far_rows: list[dict[str, Any]],
                   max_distance_pct: float = 10, min_open_interest: float = 100,
                   max_width_pct: float = 100, max_debit_dollars: float = 1000,
                   today: date | None = None) -> dict[str, Any]:
    """Independently inspect every call and put calendar in one expiration pair.

    Checked counts cover unique positive finite strikes offered by either chain;
    unmatched strikes are therefore counted and rejected visibly. Each setup
    passes the existing calendar validator before the requested distance, OI,
    bid/ask-width and one-spread midpoint cost filters. Zero minimum OI disables
    that filter without inventing unavailable liquidity. Ordering by distance
    from spot is descriptive, never a predicted-profit or probability ranking.
    This function performs no market-data reads, previews or order submission.
    """
    spot_value = _number(spot, positive=True)
    distance_limit, oi_limit, width_limit = (_number(value) for value in
                                            (max_distance_pct, min_open_interest, max_width_pct))
    cost_limit = _number(max_debit_dollars, positive=True)
    if (spot_value is None or cost_limit is None or any(value is None or value < 0
            for value in (distance_limit, oi_limit, width_limit))):
        raise ValueError("Scanner needs positive spot/cost cap and finite nonnegative distance, OI and width limits.")
    if not isinstance(near_rows, (list, tuple)) or not isinstance(far_rows, (list, tuple)):
        raise ValueError("Both scanner expiration chains must be lists of contract rows.")
    checked = {"CALL": 0, "PUT": 0}
    strikes = {"CALL": set(), "PUT": set()}
    rejected, candidates = [], []
    clean_chains = []
    for chain in (near_rows, far_rows):
        clean = []
        for row in chain:
            if not isinstance(row, dict):
                rejected.append({"type": "UNKNOWN", "strike": None, "reason": "Invalid contract row; expected an option record."})
                continue
            side = str(row.get("call_put") or "").upper()
            strike = _number(row.get("strike"), positive=True)
            if side not in strikes or strike is None:
                rejected.append({"type": side or "UNKNOWN", "strike": strike,
                                 "reason": "Contract needs CALL/PUT type and a positive finite strike."})
                continue
            strikes[side].add(strike)
            clean.append(row)
        clean_chains.append(clean)
    for side in ("CALL", "PUT"):
        if not strikes[side]:
            rejected.append({"type": side, "strike": None,
                             "reason": f"No {side} contracts available across either selected expiration."})
        for strike in sorted(strikes[side]):
            checked[side] += 1
            try:
                candidate = build_calendar(
                    symbol=symbol, spot=spot_value, short_expiry=short_expiry,
                    long_expiry=long_expiry, earnings_date=earnings_date,
                    near_rows=clean_chains[0], far_rows=clean_chains[1],
                    call_strike=strike if side == "CALL" else None,
                    put_strike=strike if side == "PUT" else None, today=today,
                )
                distance = abs(strike - spot_value) / spot_value * 100
                width = (candidate["spread_ask"] - candidate["spread_bid"]) / candidate["spread_mid"] * 100
                if distance > distance_limit + 1e-9:
                    raise ValueError(f"Strike distance {distance:.3f}% exceeds {distance_limit:g}% from spot.")
                interests = [_number(leg.get("open_interest")) for leg in candidate["legs"]]
                if oi_limit > 0 and any(value is None or value < oi_limit for value in interests):
                    raise ValueError(f"Open interest is missing or below {oi_limit:g} on a calendar leg.")
                if width > width_limit + 1e-9:
                    raise ValueError(f"Calendar bid/ask width {width:.3f}% exceeds {width_limit:g}% of midpoint.")
                if candidate["spread_mid"] * 100 > cost_limit + 1e-9:
                    raise ValueError(f"Midpoint cost per spread exceeds the {cost_limit:g} dollar cap.")
                candidate.update(call_put=side, strike=strike, distance_pct=distance, width_pct=width)
                candidates.append(candidate)
            except (ValueError, TypeError, KeyError, AttributeError) as error:
                rejected.append({"type": side, "strike": strike, "reason": str(error)})
    candidates.sort(key=lambda row: (row["distance_pct"], row["call_put"], row["strike"]))
    return {"candidates": candidates, "checked_by_type": checked, "rejected": rejected}


def build_calendar_preview_payload(candidate: dict[str, Any], *, quantity: int, limit_price: float,
                                   order_term: str = "GOOD_FOR_DAY", closing: bool = False,
                                   client_order_id: str | None = None, today: date | None = None) -> dict[str, Any]:
    """Validate exact standard identities and build a single 2/4-leg limit order.

    Closing requires the UI to verify matching open positions first. The payload
    only closes the selected exact contracts; no function infers holdings.
    """
    qty, price = _number(quantity, positive=True), _number(limit_price, positive=True)
    if qty is None or not qty.is_integer() or price is None or abs(price * 100 - round(price * 100)) > 1e-7:
        raise ValueError("Use a positive whole-number quantity and whole-cent limit.")
    if order_term not in {"GOOD_FOR_DAY", "GOOD_UNTIL_CANCEL"}:
        raise ValueError("Order term must be DAY or GTC.")
    if not candidate.get("order_eligible"):
        raise ValueError("Only freshly reviewed broker contracts may be ordered.")
    current = _day(today) if today is not None else market_today()
    earnings = _day(candidate.get("earnings_date"))
    if not closing and (not current or not earnings or not current < earnings):
        raise ValueError("New pre-earnings entries must be before the earnings day.")
    symbol = str(candidate.get("symbol") or "").upper()
    short, long = _day(candidate.get("short_expiry")), _day(candidate.get("long_expiry"))
    if not short or not long or not short < long or not current or current > short:
        raise ValueError("Calendar expirations must be unexpired and ordered near before far.")
    if not closing and (earnings is None or earnings >= short):
        raise ValueError("The short expiration must be after the earnings date, including when announcement timing is unknown.")
    legs = candidate.get("legs") or []
    if len(legs) not in {2, 4}:
        raise ValueError("A calendar order contains exactly two or four legs.")
    pairs = {}
    instruments = []
    for leg in legs:
        expiry, side, strike = _day(leg.get("expiry")), str(leg.get("call_put")).upper(), _number(leg.get("strike"), positive=True)
        if expiry not in {short, long} or side not in {"CALL", "PUT"} or strike is None:
            raise ValueError("Invalid calendar leg.")
        checked = _validated_leg(leg, symbol, expiry, side, strike)
        if (leg.get("source") != "ETRADE" or leg.get("quote_type") != "REALTIME"
                or _epoch(leg.get("quote_timestamp")) is None):
            raise ValueError("Each order leg needs verified realtime broker quote metadata.")
        expected = "SELL_OPEN" if expiry == short else "BUY_OPEN"
        if leg.get("action") != expected or leg.get("sign") != (-1 if expiry == short else 1):
            raise ValueError("A calendar must sell near and buy far with matched signs.")
        pairs.setdefault((side, strike), []).append(expiry)
        action = {"SELL_OPEN": "BUY_CLOSE", "BUY_OPEN": "SELL_CLOSE"}[expected] if closing else expected
        instruments.append({"Product": {"symbol": checked["root"], "securityType": "OPTN", "callPut": side,
                                      "expiryYear": expiry.year, "expiryMonth": expiry.month,
                                      "expiryDay": expiry.day, "strikePrice": strike},
                            "orderAction": action, "quantity": int(qty), "orderedQuantity": int(qty)})
    if any(sorted(expiries) != [short, long] for expiries in pairs.values()) or len(pairs) != len(legs) // 2:
        raise ValueError("Each selected type/strike needs exactly one near short and one far long.")
    if len(legs) == 4 and {side for side, _ in pairs} != {"CALL", "PUT"}:
        raise ValueError("A double calendar needs one call pair and one put pair.")
    if len(legs) == 4:
        strikes = {side: strike for side, strike in pairs}
        if strikes["PUT"] > strikes["CALL"]:
            raise ValueError("Double-calendar put strike must be at or below the call strike.")
    client_id = str(client_order_id or "EC" + secrets.token_hex(8).upper())
    if not client_id.isascii() or not client_id.isalnum() or len(client_id) > 20:
        raise ValueError("Client order ID must be 1–20 ASCII letters/numbers.")
    return {"PreviewOrderRequest": {"orderType": "SPREADS", "clientOrderId": client_id,
            "Order": [{"allOrNone": False, "priceType": "NET_CREDIT" if closing else "NET_DEBIT",
                       "limitPrice": round(price, 2), "stopPrice": 0.0, "orderTerm": order_term,
                       "marketSession": "REGULAR", "Instrument": instruments}]}}


def review_fingerprint(candidate: dict[str, Any], *, quantity: int, limit_price: float,
                       order_term: str, account_keys: list[str], closing: bool = False) -> str:
    """Bind approval to exact legs, earnings date, limit, size and account set."""
    identity = {key: str(candidate.get(key)) for key in ("symbol", "short_expiry", "long_expiry", "earnings_date")}
    identity.update(quantity=quantity, limit_price=limit_price, order_term=order_term,
                    account_keys=sorted(set(account_keys)), closing=closing,
                    legs=[{key: str(leg.get(key)) for key in ("osi", "expiry", "call_put", "strike", "action", "sign", "root", "multiplier")} for leg in candidate.get("legs", [])])
    return hashlib.sha256(json.dumps(identity, sort_keys=True, allow_nan=False).encode()).hexdigest()


def bs_price(spot: float, strike: float, years: float, iv: float, call_put: str,
             rate: float = 0, dividend_yield: float = 0) -> float:
    """European model premium per share, using ACT/365 and decimal IV/rates."""
    s, k, t, vol, r, q = (_number(value) for value in (spot, strike, years, iv, rate, dividend_yield))
    side = str(call_put).upper()
    if None in (s, k, t, vol, r, q) or s <= 0 or k <= 0 or t < 0 or vol <= 0 or side not in {"CALL", "PUT"}:
        raise ValueError("Scenario needs positive spot/strike/IV, nonnegative time, finite rates and CALL/PUT.")
    if t == 0:
        return max(0, s-k if side == "CALL" else k-s)
    root_t = math.sqrt(t)
    d1 = (math.log(s/k) + (r-q+vol*vol/2)*t) / (vol*root_t)
    d2 = d1-vol*root_t
    cdf = lambda x: (1+math.erf(x/math.sqrt(2)))/2
    if side == "CALL":
        return s*math.exp(-q*t)*cdf(d1)-k*math.exp(-r*t)*cdf(d2)
    return k*math.exp(-r*t)*cdf(-d2)-s*math.exp(-q*t)*cdf(-d1)


def scenario_curve(candidate: dict[str, Any], spot_values: list[float], *, valuation_date: date,
                   near_iv_shift: float = 0, far_iv_shift: float = 0, entry_debit: float | None = None,
                   quantity: int = 1, rate: float = 0, dividend_yield: float = 0,
                   fee_total: float = 0) -> list[dict[str, float | str]]:
    """Model pre-short-expiry marks, with independent decimal IV point shifts.

    Reprice changes relative to today's same-model spread, anchored to the
    observed/entered debit, floored at zero liquidation value. This removes an
    artificial initial model gain and caps modeled option loss at the debit.
    Fees represent caller-supplied total opening+closing estimates, in dollars.
    """
    day, short = _day(valuation_date), _day(candidate.get("short_expiry"))
    start = _day(candidate.get("valuation_date")) or market_today()
    if not day or not short or not start <= day <= short:
        raise ValueError("Scenario date must be from today through the short expiration.")
    qty, entry, fee = _number(quantity, positive=True), _number(candidate.get("debit") if entry_debit is None else entry_debit, positive=True), _number(fee_total)
    if qty is None or not qty.is_integer() or entry is None or fee is None or fee < 0:
        raise ValueError("Scenario requires positive debit, whole quantity and nonnegative fees.")
    near_shift, far_shift = _number(near_iv_shift), _number(far_iv_shift)
    if near_shift is None or far_shift is None:
        raise ValueError("IV shifts must be finite decimal volatility points.")
    legs = candidate.get("legs") or []
    if len(legs) not in {2, 4}:
        raise ValueError("Scenario requires a selected calendar.")
    baseline = 0.0
    prepared = []
    for leg in legs:
        iv = _number((leg.get("greeks") or {}).get("iv"), positive=True)
        expiry = _day(leg.get("expiry"))
        if iv is None or not expiry or leg.get("greeks_current") is False:
            raise ValueError("Every leg needs its own observed IV and expiration.")
        shift = near_shift if expiry == short else far_shift
        if iv + shift <= 0:
            raise ValueError("An IV shift cannot reduce a leg's volatility to zero or below.")
        baseline += leg["sign"] * bs_price(candidate["spot"], leg["strike"], (expiry-start).days/365, iv, leg["call_put"], rate, dividend_yield)
        prepared.append((leg, expiry, iv + shift))
    results = []
    for spot in spot_values:
        model_value = sum(leg["sign"] * bs_price(spot, leg["strike"], (expiry-day).days/365, iv, leg["call_put"], rate, dividend_yield) for leg, expiry, iv in prepared)
        mark = max(0.0, entry + model_value - baseline)
        results.append({"spot": float(spot), "modeled_value": mark,
                        "pnl": (mark-entry)*100*int(qty)-fee,
                        "model": MODEL_LABEL})
    return results


def comparable_history(history: list[dict[str, Any]], symbol: str, *, strategy: str | None = None,
                       expiry_gap_days: int | None = None) -> dict[str, Any]:
    """Summarize only explicitly comparable records; never infer missing RV/gaps.

    History P/L is an individual published trade return, not portfolio return,
    a current probability of profit or a matched-expiration backtest.
    """
    ticker = str(symbol).strip().upper()
    selected = []
    for row in history:
        tickers = row.get("tickers") or [row.get("symbol")]
        if isinstance(tickers, str):
            tickers = tickers.split("/")
        if ticker not in {str(value).strip().upper() for value in tickers}:
            continue
        if strategy is not None and " ".join(str(row.get("strategy") or "").lower().split()) != " ".join(strategy.lower().split()):
            continue
        if expiry_gap_days is not None and row.get("expiry_gap_days") != expiry_gap_days:
            continue
        selected.append(row)
    returns = [_number(row.get("pl_pct")) for row in selected]
    usable = [value for value in returns if value is not None]
    rv = [_number(row.get("rv_pct"), positive=True) for row in selected]
    rv = sorted(value for value in rv if value is not None)
    return {"rows": selected, "count": len(selected), "valid_returns": len(usable),
            "excluded_returns": len(selected)-len(usable),
            "win_rate_pct": None if not usable else sum(value > 0 for value in usable)/len(usable)*100,
            "average_pl_pct": None if not usable else sum(usable)/len(usable),
            "small_sample": len(usable) < 3, "rv_count": len(rv),
            "median_rv_pct": None if not rv else (rv[(len(rv)-1)//2]+rv[len(rv)//2])/2,
            "comparison_note": "Same ticker and explicitly selected strategy/expiry gap only; missing setup terms are not inferred."}
