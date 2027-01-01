"""Exact full-coverage pages with separate model and structural work quanta."""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import replace
from datetime import datetime
import json
import math
import time

from src import pop_lab_scan as scalar
from src.pop_lab_condor_ranges import CondorRangeBounds


def _candidates(pending, symbol, spot, valuation_time, settings, ranked, rejected):
    from src.pop_lab_batch_math import analyze_batch

    groups = {}
    analyses = [None] * len(pending)
    for index, (unit, quotes, legs, fees, slippage, iv) in enumerate(pending):
        key = (iv, unit["settlement"], fees, slippage)
        groups.setdefault(key, []).append(index)
    for (iv, settlement, fees, slippage), indices in groups.items():
        batch = analyze_batch([pending[index][2] for index in indices], spot=spot,
            atm_iv=iv, valuation_time=valuation_time, settlement_time=settlement,
            pricing=str(settings.get("pricing", "Natural")).lower(),
            fee_dollars=fees, slippage_dollars=slippage,
            assignment_free_only=bool(settings.get("assignment_free", True)))
        for row, index in enumerate(indices):
            try:
                analyses[index] = batch.materialize(row)
            except (ValueError, TypeError, ArithmeticError) as exc:
                analyses[index] = exc
    results = []
    evaluated = 0
    for (unit, quotes, legs, fees, slippage, iv), analysis in zip(pending, analyses):
        if isinstance(analysis, Exception):
            rejected[str(analysis).split(";", 1)[0][:100]] += 1
            continue
        evaluated += 1
        liquidity, execution = scalar._liquidity(quotes), scalar._execution(quotes)
        reliability, notes = scalar._reliability(quotes, unit["atm_pair"], valuation_time, bounded=ranked)
        assignment = any(leg.action == "SELL" and leg.exercise_style == "AMERICAN" for leg in legs)
        research = assignment or any(scalar._value(q, "research_only", False) for q in quotes)
        research_reasons = (("American short options: expiration-only payoff; early assignment/interim losses are not bounded",)
                            if assignment else ())
        if assignment:
            reliability = min(50.0, max(0.0, reliability - 30))
            notes = (*notes, *research_reasons)
        score = scalar._score(analysis, liquidity, reliability, execution, scalar.score_budget(settings), legs)
        candidate = scalar.Candidate(symbol, spot, unit["name"], unit["expiry"], legs, analysis, score, (), iv,
            analysis.expected_move, liquidity, quotes, scalar._net_greeks(legs),
            settings.get("earnings_date"), bool(settings.get("is_index", False)),
            reliability, notes, execution, research, research_reasons)
        results.append(replace(candidate, reasons=scalar.qualification(candidate, settings)))
    return tuple(results), evaluated


def scan_page_batch(symbol, spot, rows, valuation_time, settings, *, cursor=None,
                    max_attempts=500, max_evaluated=2000, seconds=1.0):
    """Visit every slot while bounding expensive models and cooperative latency.

    Proven rejected ranges count in full. They do not consume the model quantum.
    The original cursor format and scalar fallback cover every remaining slot.
    """
    if type(max_attempts) is not int or max_attempts < 1:
        raise ValueError("max_attempts must be a positive integer")
    if type(max_evaluated) is not int or max_evaluated < 1:
        raise ValueError("max_evaluated must be a positive integer")
    if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
            or not math.isfinite(seconds) or seconds <= 0):
        raise ValueError("seconds must be finite and positive")
    if not isinstance(valuation_time, datetime) or valuation_time.tzinfo is None:
        raise ValueError("Valuation timestamp must include a timezone")
    started = time.monotonic()
    symbol = str(symbol or "").strip().upper()
    value = scalar._finite(spot)
    if not symbol or value is None or value <= 0:
        return scalar.ScanPage((), None, 0, 0, 0, 0, ("Underlying quote unavailable",), (), True, symbol)
    search_mode = settings.get("search_mode", "Deep")
    if search_mode not in {"Deep", "Ranked"}:
        raise ValueError("Unsupported search mode")
    ranked = search_mode == "Ranked"
    if ranked:
        # Compatibility-only limited requests retain their existing semantics.
        return scalar.scan_page(symbol, value, rows, valuation_time, settings,
                                cursor=cursor, max_attempts=min(max_attempts, max_evaluated))
    fixed_rows = tuple(rows)
    try:
        hash(fixed_rows)
        prepare = scalar._cached_page
    except TypeError:
        prepare = scalar._prepare_page
    units, valid, notes, contract_rejections, signature = prepare(
        symbol, value, fixed_rows, valuation_time, json.dumps(settings, sort_keys=True, default=str),
        (valuation_time.isoformat(), tuple(repr(row) for row in fixed_rows)))
    diagnostics = list(notes)
    version = cursor.get("version") if isinstance(cursor, dict) else 2
    if cursor is not None:
        if (not isinstance(cursor, dict) or version not in (1, 2) or cursor.get("scope") != signature
                or not isinstance(cursor.get("positions"), list) or len(cursor["positions"]) != len(units)
                or any(type(n) is not int or not 0 <= n <= unit["count"] for n, unit in zip(cursor["positions"], units))
                or type(cursor.get("next")) is not int or not 0 <= cursor["next"] < max(1, len(units))):
            raise ValueError("Scan cursor does not match the fixed source, settings or valuation snapshot")
        positions, start = list(cursor["positions"]), cursor["next"]
    else:
        positions, start = [0] * len(units), 0
        diagnostics.append("Search order checks near-spot and varied-width combinations first; all remaining combinations stay queued")
        diagnostics.extend(f"{count} contracts excluded before combinations: {reason}"
                           for reason, count in sorted(contract_rejections.items()))
    active = deque(i for i in (*range(start, len(units)), *range(start)) if positions[i] < units[i]["count"])
    pending, rejected = [], Counter()
    attempted = prefiltered = iterations = 0
    while active and attempted < max_attempts and len(pending) < max_evaluated:
        if iterations and iterations % 32 == 0 and time.monotonic() - started >= seconds:
            break
        iterations += 1
        index = active.popleft()
        unit = units[index]
        if not active and unit["family"] == "condor":
            bounds = unit.get("batch_condor_bounds")
            if bounds is None:
                bounds = unit["batch_condor_bounds"] = CondorRangeBounds(unit, settings)
            if bounds.enabled:
                count, rr_count, premium_count = bounds.take(unit, positions[index],
                    max_attempts - attempted, version == 2)
                if count:
                    positions[index] += count
                    attempted += count
                    prefiltered += count
                    if rr_count:
                        rejected["Reward/risk below selected minimum"] += rr_count
                    if premium_count:
                        rejected["Selected premium does not match the strategy debit/credit structure"] += premium_count
                    if positions[index] < unit["count"]:
                        active.append(index)
                    continue
        spec = scalar._deep_spec(unit, positions[index], prioritized=version == 2)
        positions[index] += 1
        attempted += 1
        if positions[index] < unit["count"]:
            active.append(index)
        if spec is None:
            prefiltered += 1
            rejected["Outside the selected strategy structure"] += 1
            continue
        quotes, sides, quantities = spec
        reason = scalar._deep_prefilter(unit["name"], quotes, sides, quantities, settings, validated_legs=True)
        if reason:
            prefiltered += 1
            rejected[reason] += 1
            continue
        try:
            cache = unit.setdefault("batch_legs", {})
            legs = []
            for quote, side, quantity in zip(quotes, sides, quantities):
                key = (id(quote), side, quantity)
                previous = cache.get(key)
                if previous is None or previous[0] is not quote:
                    previous = cache[key] = (quote, quote.to_leg(side, quantity))
                legs.append(previous[1])
            legs = tuple(legs)
            if unit["name"] in {"Bull call debit spread", "Bear put debit spread"}:
                scalar.validate_vertical(call_put=legs[0].kind, buy_strike=legs[0].strike,
                    sell_strike=legs[1].strike, quantity=legs[0].quantity)
            fees = sum(quantities) * 2 * float(settings.get("fee_per_contract", .65) or 0)
            slippage = sum(quantities) * float(settings.get("slippage_per_contract", 0) or 0)
            iv = sum(unit["atm_pair"]) / 2
        except (ValueError, TypeError, ArithmeticError) as exc:
            rejected[str(exc).split(";", 1)[0][:100]] += 1
            continue
        pending.append((unit, quotes, legs, fees, slippage, iv))
    candidates, evaluated = _candidates(pending, symbol, value, valuation_time, settings, False, rejected) if pending else ((), 0)
    complete = not active
    next_cursor = None if complete else {"version": version, "scope": signature,
                                         "positions": positions, "next": active[0]}
    diagnostics.append("Full-strike work complete" if complete else "Full-strike work in progress; resume the returned cursor")
    return scalar.ScanPage(candidates, next_cursor, attempted, prefiltered, evaluated, len(valid),
        tuple(diagnostics), tuple(sorted(rejected.items())), complete, symbol,
        tuple(sorted(contract_rejections.items())) if cursor is None else ())
