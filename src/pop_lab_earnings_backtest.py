"""Pure earnings-window studies from observed prices and historical option quotes.

No current scan candidate, broker operation, historical fill, synthetic strike,
IV interpolation or expiry settlement is inferred. Entry rules are fixed before
looking at exit quotes; missing exact exit contracts remain exclusions.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
import math
import re
import statistics
from zoneinfo import ZoneInfo


STRATEGIES = ("Long straddle", "Bull put credit spread", "Bear call credit spread", "Iron condor")
WINDOWS = ((-29, -7), (-29, -1), (-7, -1), (-7, 1), (-1, 1), (-1, 7))
DEFAULT_WINDOWS = ((-7, -1), (-1, 1))
_ET = ZoneInfo("America/New_York")
_PER_UNIT = "PER UNDERLYING UNIT // DELIVERABLE UNVERIFIED"
_PER_CONTRACT = "VERIFIED STANDARD 100-SHARE CONTRACT"
_WARNINGS = (
    "Historical end-of-day quote simulation, not actual option fills or guaranteed executable spreads.",
    "Windows may overlap; event averages are not a compounded portfolio return or a forecast.",
    "Holding American options can involve early exercise or assignment; those events are not simulated.",
)


def _clock(value):
    value = value or datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Backtest clock must include a timezone")
    return value.astimezone(_ET)


def _symbol(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,14}", value.strip().upper()):
        raise ValueError("A valid equity symbol is required")
    return value.strip().upper()


def _day(value):
    if isinstance(value, datetime):
        return value.astimezone(_ET).date() if value.tzinfo is not None and value.utcoffset() is not None else None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value) if isinstance(value, str) and len(value) == 10 else None
    except ValueError:
        return None


def _number(value):
    try:
        value = float(value) if not isinstance(value, bool) else math.nan
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _settings(windows, max_events):
    if type(max_events) is not int or not 1 <= max_events <= 8:
        raise ValueError("Choose one to eight completed earnings events")
    try:
        values = tuple(tuple(window) for window in windows)
    except TypeError:
        raise ValueError("Use the declared earnings windows") from None
    if (not values or len(values) > len(WINDOWS)
            or any(len(window) != 2 or any(type(offset) is not int for offset in window)
                   or window not in WINDOWS for window in values) or len(set(values)) != len(values)):
        raise ValueError("Use distinct declared calendar-day earnings windows")
    return values


def _closed(day, clock):
    return day is not None and (day < clock.date() or day == clock.date() and clock.time() >= time(16))


def _price_groups(snapshot, symbol, clock):
    groups, conflicts = {}, set()
    for row in snapshot.get("prices", []):
        day, close = _day(row.get("date")), _number(row.get("close"))
        if row.get("symbol") != symbol or not _closed(day, clock) or close is None or close <= 0:
            continue
        key = (str(row.get("source") or ""), row.get("adjustment", "unknown"))
        if not key[0]:
            continue
        values = groups.setdefault(key, {})
        if day in values and values[day] != close:
            conflicts.add((key, day))
        values[day] = close
    for key, day in conflicts:
        groups[key].pop(day, None)
    return groups


def _split_crossing(snapshot, symbol, first, last):
    return any(row.get("symbol") == symbol and (day := _day(row.get("date"))) is not None
               and first < day <= last for row in snapshot.get("splits", []))


def _price_return(snapshot, symbol, first, last, groups):
    for (source, adjustment), prices in sorted(groups.items()):
        if first not in prices or last not in prices or adjustment not in {"raw", "split_adjusted"}:
            continue
        if adjustment == "raw" and (snapshot.get("corporate_actions_checked") is not True
                                     or _split_crossing(snapshot, symbol, first, last)):
            continue
        movement = (prices[last] / prices[first] - 1) * 100
        if not math.isfinite(movement):
            continue
        return {"stock_return_pct": movement,
                "stock_entry_close": prices[first], "stock_exit_close": prices[last],
                "price_source": source, "price_adjustment": adjustment}
    return None


def _summaries(rows, windows, *, stock=False, strategy=""):
    result = []
    field = "stock_return_pct" if stock else "pnl_value"
    for entry, exit in windows:
        selected = [row for row in rows if (row["entry_offset"], row["exit_offset"]) == (entry, exit)]
        bases = {row.get("pnl_unit_basis") for row in selected if row.get("pnl_unit_basis")}
        bases = [None] if stock else sorted(bases) or [None]
        if not stock and len(bases) > 1 and any(not row.get("pnl_unit_basis") for row in selected):
            bases.append(None)
        for basis in bases:
            cohort = selected if stock or len(bases) == 1 else [row for row in selected if row.get("pnl_unit_basis") == basis]
            values = [row[field] for row in cohort if row.get(field) is not None]
            wins, losses = sum(value > 0 for value in values), sum(value < 0 for value in values)
            mean, median = statistics.fmean(values) if values else None, statistics.median(values) if values else None
            result.append({"strategy": "Observed stock return" if stock else strategy,
                "entry_offset": entry, "exit_offset": exit, "n": len(values), "wins": wins, "losses": losses,
                "breakevens": len(values) - wins - losses, "win_rate_pct": 100 * wins / len(values) if values else None,
                "mean_return_pct" if stock else "mean_pnl": mean,
                "median_return_pct" if stock else "median_pnl": median,
                **({} if stock else {"pnl_unit_basis": basis,
                    "mean_pnl_per_unit": mean if basis == _PER_UNIT else None,
                    "median_pnl_per_unit": median if basis == _PER_UNIT else None,
                    "mean_pnl_dollars": mean if basis == _PER_CONTRACT else None,
                    "median_pnl_dollars": median if basis == _PER_CONTRACT else None}),
                "excluded": len(cohort) - len(values),
                "reasons": dict(Counter(row["status"] for row in cohort if row.get(field) is None)),
                "small_sample": len(values) < 8})
    return result


def plan_backtest_dates(snapshot, symbol, *, windows=DEFAULT_WINDOWS, max_events=8, now=None):
    """Plan fixed calendar offsets using only observed, completed price sessions.

    D-1/D+1 mean calendar targets relative to the actual announcement date,
    not the first pre/post-release close. Weekend/holiday shifts of at most four
    days are disclosed. Unknown timing supports this wider stock window only.
    """
    symbol, clock = _symbol(symbol), _clock(now)
    windows = _settings(windows, max_events)
    if snapshot.get("symbol") not in (None, symbol):
        raise ValueError("Historical source symbol differs from the requested ticker")
    groups = _price_groups(snapshot, symbol, clock)
    calendar = sorted({day for prices in groups.values() for day in prices})
    events = {}
    for row in snapshot.get("events", []):
        day = _day(row.get("event_date"))
        if row.get("symbol") != symbol or day is None or day >= clock.date() or row.get("reported") is False:
            continue
        timing = str(row.get("timing") or "UNKNOWN").upper()
        timing = timing if timing in {"AMC", "BMO", "DURING"} else "UNKNOWN"
        item = events.setdefault(day, {"timings": set(), "sources": set()})
        item["timings"].add(timing)
        item["sources"].add(str(row.get("source") or "Unknown"))
    plans, stock_rows = [], []
    for event, details in sorted(events.items(), reverse=True)[:max_events]:
        known = details["timings"] & {"AMC", "BMO", "DURING"}
        timing = next(iter(known)) if len(known) == 1 else "UNKNOWN"
        conflict = len(known) > 1
        for entry_offset, exit_offset in windows:
            row = {"symbol": symbol, "event_date": event.isoformat(), "timing": timing,
                   "event_sources": sorted(details["sources"]), "entry_offset": entry_offset,
                   "exit_offset": exit_offset, "entry_date": None, "exit_date": None,
                   "entry_target": (event + timedelta(days=entry_offset)).isoformat(),
                   "exit_target": (event + timedelta(days=exit_offset)).isoformat(),
                   "status": "READY", "reason": "", "stock_return_pct": None,
                   "date_basis": "Calendar offsets from announcement; observed closing sessions"}
            if conflict:
                row.update(status="CONFLICTING EARNINGS TIMING", reason="Sources disagree on announcement timing")
            elif not calendar:
                row.update(status="MISSING PRICE CALENDAR", reason="No completed observed trading sessions")
            else:
                sessions = []
                for offset in (entry_offset, exit_offset):
                    target = event + timedelta(days=offset)
                    choices = [day for day in calendar if day <= target and day < event] if offset < 0 else [
                        day for day in calendar if day >= target and (day >= event if timing == "BMO" else day > event)]
                    actual = (max(choices) if offset < 0 else min(choices)) if choices else None
                    sessions.append(actual if actual is not None and abs((actual - target).days) <= 4 else None)
                first, last = sessions
                row.update(entry_date=first.isoformat() if first else None, exit_date=last.isoformat() if last else None)
                if first is None or last is None or first >= last:
                    row.update(status="MISSING WINDOW SESSIONS", reason="No ordered observed sessions within four calendar days")
                else:
                    observed = _price_return(snapshot, symbol, first, last, groups)
                    if observed:
                        row.update(observed)
                    row["session_shifted"] = (first != event + timedelta(days=entry_offset)
                                               or last != event + timedelta(days=exit_offset))
            plans.append(row)
            stock_rows.append({**row, "status": "OBSERVED STOCK WINDOW" if row.get("stock_return_pct") is not None
                               else row["status"] if row["status"] != "READY" else "UNVERIFIED STOCK PRICE BASIS"})
    return {"symbol": symbol, "windows": windows, "plans": plans,
            "excluded": sum(row["status"] != "READY" for row in plans),
            "stock_rows": stock_rows, "stock_summary": _summaries(stock_rows, windows, stock=True),
            "warnings": ["Stock windows need no IV; unknown/during-session timing does not establish an overnight earnings gap.",
                         "Calendar targets and actual observed sessions are retained; missing sessions are not interpolated."]}


def _quotes(rows, symbol, day):
    if isinstance(rows, dict):
        if rows.get("symbol", symbol) != symbol or _day(rows.get("date", day)) != day:
            return {}, "CHAIN SYMBOL OR DATE MISMATCH"
        rows = rows.get("quotes", [])
    if not isinstance(rows, (list, tuple)) or not rows:
        return {}, "MISSING HISTORICAL CHAIN"
    values, conflicts = {}, set()
    for row in rows:
        if not isinstance(row, dict) or row.get("symbol") != symbol or _day(row.get("date")) != day:
            return {}, "CHAIN SYMBOL OR DATE MISMATCH"
        identity, expiry = row.get("contract_id"), _day(row.get("expiration"))
        bid, ask, strike, spot = (_number(row.get(key)) for key in ("bid", "ask", "strike", "underlying_price"))
        multiplier = _number(row.get("multiplier"))
        basis = _PER_CONTRACT if multiplier == 100 and row.get("adjustment") == "standard" else (
            _PER_UNIT if multiplier == 1 and row.get("adjustment") == "quote_unit"
            and isinstance(row.get("unit_basis"), str) and row["unit_basis"] else None)
        if (not isinstance(identity, str) or not identity or len(identity) > 256 or expiry is None
                or row.get("kind") not in {"CALL", "PUT"} or basis is None
                or not isinstance(row.get("source"), str) or not row["source"].strip()
                or any(value is None or value <= 0 for value in (bid, ask, strike, spot)) or bid > ask):
            if isinstance(identity, str):
                conflicts.add(identity)
            continue
        clean = {**row, "expiration": expiry.isoformat(), "date": day.isoformat(),
                 "bid": bid, "ask": ask, "strike": strike, "underlying_price": spot,
                 "multiplier": int(multiplier), "pnl_unit_basis": basis, "iv": _number(row.get("iv"))}
        if identity in values and values[identity] != clean:
            conflicts.add(identity)
        values[identity] = clean
    for identity in conflicts:
        values.pop(identity, None)
    # A single close must have one underlying price/source, not mixed snapshots.
    if (len({row["source"] for row in values.values()}) > 1 or len({row["underlying_price"] for row in values.values()}) > 1
            or len({row["pnl_unit_basis"] for row in values.values()}) > 1):
        return {}, "INCONSISTENT HISTORICAL SNAPSHOT"
    return values, "" if values else "NO VALID HISTORICAL QUOTES WITH DECLARED UNITS"


def select_entry_legs(rows, symbol, entry_date, exit_date, strategy="Long straddle", target_dte=30):
    """Choose from entry quotes only; exit availability never affects this choice."""
    symbol, first, last = _symbol(symbol), _day(entry_date), _day(exit_date)
    if strategy not in STRATEGIES or type(target_dte) is not int or not 1 <= target_dte <= 365:
        raise ValueError("Choose a supported strategy and target DTE from one to 365")
    if first is None or last is None or first >= last:
        raise ValueError("Ordered entry and exit dates are required")
    result = {"status": "NO ELIGIBLE ENTRY STRUCTURE", "reason": "No entry-only structure covers the planned exit",
              "legs": [], "expiration": None, "underlying_price": None, "source": None,
              "entry_debit": None, "entry_debit_dollars": None, "entry_debit_per_unit": None,
              "pnl_unit_basis": None, "contract_count": None, "leg_count": 0}
    quotes, error = _quotes(rows, symbol, first)
    if error:
        return {**result, "status": error, "reason": error}
    spot = next(iter(quotes.values()))["underlying_price"]
    choices = []
    for expiry in sorted({_day(row["expiration"]) for row in quotes.values() if _day(row["expiration"]) > last}):
        inventory = {kind: sorted((row for row in quotes.values() if row["kind"] == kind
                                   and row["expiration"] == expiry.isoformat()),
                                  key=lambda row: (row["strike"], row["contract_id"])) for kind in ("PUT", "CALL")}
        def nearest(kind, target, predicate):
            available = [row for row in inventory[kind] if predicate(row["strike"])]
            return min(available, key=lambda row: (abs(row["strike"] - target), row["strike"], row["contract_id"])) if available else None
        legs = []
        if strategy == "Long straddle":
            pairs = [(put, call) for put in inventory["PUT"] for call in inventory["CALL"] if put["strike"] == call["strike"]]
            if pairs:
                put, call = min(pairs, key=lambda pair: (abs(pair[0]["strike"] - spot), pair[0]["strike"],
                                                        pair[0]["contract_id"], pair[1]["contract_id"]))
                legs = [("BUY", put), ("BUY", call)]
        else:
            if strategy in {"Bull put credit spread", "Iron condor"}:
                short = nearest("PUT", spot * .95, lambda strike: strike < spot)
                long = nearest("PUT", short["strike"] - spot * .025, lambda strike: strike < short["strike"]) if short else None
                if long:
                    legs += [("BUY", long), ("SELL", short)]
            if strategy in {"Bear call credit spread", "Iron condor"}:
                short = nearest("CALL", spot * 1.05, lambda strike: strike > spot)
                long = nearest("CALL", short["strike"] + spot * .025, lambda strike: strike > short["strike"]) if short else None
                if long:
                    legs += [("SELL", short), ("BUY", long)]
        required = 4 if strategy == "Iron condor" else 2
        if len(legs) != required:
            continue
        try:
            debit = math.fsum((row["ask"] if action == "BUY" else -row["bid"]) * row["multiplier"] for action, row in legs)
        except (OverflowError, ValueError):
            continue
        if not math.isfinite(debit) or (strategy == "Long straddle" and debit <= 0) or (strategy != "Long straddle" and debit >= 0):
            continue
        if strategy != "Long straddle":
            widths = [max(row["strike"] for _, row in legs if row["kind"] == kind)
                      - min(row["strike"] for _, row in legs if row["kind"] == kind)
                      for kind in ("PUT", "CALL") if any(row["kind"] == kind for _, row in legs)]
            if -debit >= max(widths) * legs[0][1]["multiplier"]:
                continue  # Conflicting leg marks must not create a free credit spread.
        choices.append(((abs((expiry - first).days - target_dte), expiry), legs, debit))
    if not choices:
        return result
    _, legs, debit = min(choices, key=lambda item: item[0])
    basis = legs[0][1]["pnl_unit_basis"]
    return {**result, "status": "SELECTED", "reason": "", "expiration": legs[0][1]["expiration"],
            "underlying_price": spot, "source": legs[0][1]["source"], "entry_debit": debit,
            "entry_debit_dollars": debit if basis == _PER_CONTRACT else None,
            "entry_debit_per_unit": debit if basis == _PER_UNIT else None, "pnl_unit_basis": basis,
            "contract_count": len(legs) if basis == _PER_CONTRACT else None, "leg_count": len(legs),
            "legs": [{**row, "action": action, "quantity": 1,
                      "quantity_basis": "underlying quote units" if basis == _PER_UNIT else "contracts"} for action, row in legs],
            "selection_rule": "Entry-only nearest eligible expiry; ATM paired strike or 5% OTM shorts / 2.5%-spot wings; lower-strike ties"}


def backtest_earnings_quotes(snapshot, symbol, chains, *, strategy="Long straddle", target_dte=30,
                             max_events=8, windows=DEFAULT_WINDOWS, fee_per_contract=.65,
                             slippage_per_contract=0, fee_per_unit=None, slippage_per_unit=None, now=None):
    """Simulate one position per window using historical natural entry/exit marks.

    Verified 100-share contracts use dollar costs per contract per side. A
    quote_unit snapshot instead requires explicit fee_per_unit and
    slippage_per_unit; no contract multiplier or dollar P/L is inferred for it.
    Both sides are charged. Exact exit IDs AND terms must match entry.
    """
    fee, slip = _number(fee_per_contract), _number(slippage_per_contract)
    if fee is None or slip is None or min(fee, slip) < 0 or not isinstance(chains, dict):
        raise ValueError("Nonnegative finite per-contract costs and dated chains are required")
    unit_fee, unit_slip = _number(fee_per_unit), _number(slippage_per_unit)
    if ((fee_per_unit is not None and (unit_fee is None or unit_fee < 0))
            or (slippage_per_unit is not None and (unit_slip is None or unit_slip < 0))):
        raise ValueError("Per-unit costs must be explicit nonnegative finite values")
    if strategy not in STRATEGIES or type(target_dte) is not int or not 1 <= target_dte <= 365:
        raise ValueError("Choose a supported strategy and target DTE from one to 365")
    plan = plan_backtest_dates(snapshot, symbol, windows=windows, max_events=max_events, now=now)
    rows = []
    for item in plan["plans"]:
        row = {**item, "strategy": strategy, "pnl_value": None, "pnl_dollars": None,
               "pnl_per_unit": None, "pnl_unit_basis": None, "legs": [],
               "entry_debit": None, "exit_mark": None, "fees": None, "slippage": None,
               "entry_debit_dollars": None, "exit_mark_dollars": None,
               "fees_dollars": None, "slippage_dollars": None}
        if item["status"] != "READY":
            rows.append(row)
            continue
        first, last = _day(item["entry_date"]), _day(item["exit_date"])
        if _split_crossing(snapshot, plan["symbol"], first, last):
            row.update(status="CORPORATE ACTION IN WINDOW", reason="Exact standard deliverables cannot be assumed across a split")
            rows.append(row)
            continue
        selected = select_entry_legs(chains.get(first.isoformat(), []), plan["symbol"], first, last, strategy, target_dte)
        row.update(selected)
        if selected["status"] != "SELECTED":
            rows.append(row)
            continue
        per_unit = selected["pnl_unit_basis"] == _PER_UNIT
        if per_unit and (unit_fee is None or unit_slip is None):
            row.update(status="MISSING QUOTE-UNIT COST BASIS", reason="Declare fees and slippage per underlying quote unit")
            rows.append(row)
            continue
        exits, error = _quotes(chains.get(last.isoformat(), []), plan["symbol"], last)
        held, marks = [], []
        if not error:
            for leg in selected["legs"]:
                closing = exits.get(leg["contract_id"])
                terms = ("symbol", "expiration", "kind", "strike", "multiplier", "adjustment", "source")
                if closing is None:
                    error = "MISSING EXACT EXIT CONTRACT"
                    break
                if any(closing[field] != leg[field] for field in terms):
                    error = "EXIT CONTRACT TERMS MISMATCH"
                    break
                mark = closing["bid"] if leg["action"] == "BUY" else -closing["ask"]
                marks.append(mark * leg["quantity"] * leg["multiplier"])
                held.append({**leg, "entry_bid": leg["bid"], "entry_ask": leg["ask"],
                             "exit_bid": closing["bid"], "exit_ask": closing["ask"],
                             "exit_date": last.isoformat()})
        if error:
            row.update(status=error, reason=error)
        else:
            costs = (unit_fee if per_unit else fee) * selected["leg_count"] * 2
            slippage = (unit_slip if per_unit else slip) * selected["leg_count"] * 2
            try:
                exit_mark = math.fsum(marks)
            except (OverflowError, ValueError):
                exit_mark = math.nan
            pnl = exit_mark - selected["entry_debit"] - costs - slippage
            if not all(math.isfinite(value) for value in (exit_mark, pnl, costs, slippage)):
                row.update(status="NONFINITE SIMULATION RESULT", reason="Historical marks or costs exceed finite arithmetic")
            else:
                row.update(status="HISTORICAL QUOTE SIMULATION", reason="", legs=held, pnl_value=pnl,
                           pnl_per_unit=pnl if per_unit else None, pnl_dollars=None if per_unit else pnl,
                           exit_mark=exit_mark, fees=costs, slippage=slippage,
                           exit_mark_dollars=None if per_unit else exit_mark,
                           fees_dollars=None if per_unit else costs, slippage_dollars=None if per_unit else slippage)
        rows.append(row)
    return {"symbol": plan["symbol"], "strategy": strategy, "windows": plan["windows"], "rows": rows,
            "summary": _summaries(rows, plan["windows"], strategy=strategy),
            "stock_rows": plan["stock_rows"], "stock_summary": plan["stock_summary"],
            "not_actual_fills": True, "warnings": [*_WARNINGS, *plan["warnings"]]}
