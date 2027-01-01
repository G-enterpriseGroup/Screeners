"""Exact, bounded P.O.P analysis batches over a fixed model snapshot.

The scalar analyzer remains the compatibility/error oracle.  The proved path
uses float64 element operations in its original leg/segment order, with the
original scalar transcendental functions and decimal rounding.  All analysis
values, including stress and touch values, are computed before this function
returns; materialization only constructs the public dataclass.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
from typing import Sequence

import numpy as np

from src import pop_lab_math as model
from src.pop_lab_math import Analysis, Leg


_STRESSES = (("IV -15%", .85), ("IV +15%", 1.15),
             ("IV +25%", 1.25), ("IV +50%", 1.5))
_GREEKS = ("delta", "gamma", "theta", "vega", "rho")
_OPTIONAL = ("max_profit", "reward_risk", "return_on_risk", "max_profit_probability")
_SCALARS = ("years_to_settlement", "spot", "contract_multiplier", "atm_iv",
            "risk_free_rate", "dividend_yield", "entry_debit", "natural_debit",
            "midpoint_debit", "max_profit", "max_loss", "pop", "pop_before_costs",
            "expected_value", "reward_risk", "return_on_risk",
            "max_profit_probability", "max_loss_probability", "expected_move",
            "fee_dollars", "slippage_dollars")


@dataclass(frozen=True)
class AnalysisBatch:
    """Columnar complete results, with an explicit outcome for every input row.

    ``nullable[name]`` is true where that optional numerical value is present.
    Error rows have NaN numerical columns and their original scalar exception.
    ``fallback`` identifies rows processed by the existing scalar analyzer.
    Arrays are read-only.  Variable-size fields use counts and padded columns;
    their padding is not part of the materialized result.
    """

    columns: dict[str, np.ndarray]
    nullable: dict[str, np.ndarray]
    errors: tuple[Exception | None, ...]
    fallback: np.ndarray
    fallback_reasons: tuple[str | None, ...]
    stats: dict[str, int]
    _common: dict
    _metadata: tuple[dict | None, ...]
    _scalar: tuple[Analysis | None, ...]

    def __len__(self) -> int:
        return len(self.errors)

    @property
    def valid(self) -> np.ndarray:
        return self.columns["valid"]

    def materialize(self, index: int) -> Analysis:
        """Construct one already-computed Analysis, or rethrow its row error."""
        error = self.errors[index]
        if error is not None:
            raise error
        scalar = self._scalar[index]
        if scalar is not None:
            return scalar
        metadata = self._metadata[index]
        fields = dict(self._common)
        for name in _SCALARS:
            if name in fields:
                continue
            fields[name] = (None if name in self.nullable and not self.nullable[name][index]
                            else float(self.columns[name][index]))
        fields.update(metadata)
        count = int(self.columns["breakeven_count"][index])
        fields["breakevens"] = tuple(float(value) for value in self.columns["breakevens"][index, :count])
        short_strikes = fields.pop("_short_strikes")
        fields["short_strike_touch"] = tuple((kind, strike, float(probability))
            for (kind, strike), probability in zip(short_strikes, self.columns["short_strike_touch"][index]))
        fields["stress_pop"] = tuple((label, float(value))
            for (label, _), value in zip(_STRESSES, self.columns["stress_pop"][index]))
        fields["net_greeks"] = tuple((name, float(self.columns["net_greeks"][index, offset])
            if self.nullable["net_greeks"][index, offset] else None)
            for offset, name in enumerate(_GREEKS))
        return Analysis(**fields)


class _DistributionValues:
    """Deduplicate exact binary64 arguments while retaining scalar math calls."""

    def __init__(self, spot, sigma, years, carry, stats):
        self.cdf, self.moment = model._distribution(spot, sigma, years, carry)
        self.cdfs = {}
        self.moments = {}
        self.stats = stats
        stats["distributions"] += 1

    def values(self, arguments, *, moment=False):
        arguments = np.asarray(arguments, dtype=np.float64)
        bits, inverse = np.unique(arguments.view(np.uint64), return_inverse=True)
        cache = self.moments if moment else self.cdfs
        function = self.moment if moment else self.cdf
        result = np.empty(len(bits), dtype=np.float64)
        for offset, (key, value) in enumerate(zip(bits, bits.view(np.float64))):
            identity = int(key)
            if identity not in cache:
                cache[identity] = function(float(value))
                self.stats["moment_calls" if moment else "cdf_calls"] += 1
            result[offset] = cache[identity]
        return result[inverse].reshape(arguments.shape)


def _plain_number(value, *, positive=False):
    # The bounded range excludes integer-conversion/overflow differences and
    # extreme cases whose scalar error ordering has not been proved here.
    return (type(value) in (int, float) and math.isfinite(value)
            and abs(value) <= 2 ** 50 and (not positive or value > 0))


def _prepare_row(legs, *, valuation_time, settlement_time, assignment_free_only):
    if type(legs) is not tuple or len(legs) not in (2, 3, 4) or any(type(leg) is not Leg for leg in legs):
        return None
    for leg in legs:
        if (not _plain_number(leg.strike, positive=True)
                or type(leg.quantity) is not int or leg.quantity not in (1, 2)
                or not _plain_number(leg.bid) or not _plain_number(leg.ask)
                or leg.bid < 0 or leg.ask <= 0 or leg.bid > leg.ask
                or leg.action == "SELL" and leg.bid == 0
                or leg.expiration != settlement_time.date() or leg.multiplier != 100
                or assignment_free_only and leg.action == "SELL"
                    and (leg.exercise_style != "EUROPEAN" or leg.settlement != "CASH")):
            return None
        if leg.quote_time is not None and (type(leg.quote_time) is not datetime
                or leg.quote_time.tzinfo is None or leg.quote_time > valuation_time):
            return None
        if any(value is not None and not _plain_number(value)
               for value in (getattr(leg, name) for name in _GREEKS)):
            return None
    strategy = model._check_position(legs)
    points = tuple(sorted({0.0, *(float(leg.strike) for leg in legs)}))
    fingerprint = tuple((leg.action, leg.kind, float(leg.strike), leg.quantity) for leg in legs)
    short_strikes = tuple(sorted({(leg.kind, leg.strike) for leg in legs if leg.action == "SELL"}))
    warnings = []
    if any(leg.action == "BUY" and leg.exercise_style == "AMERICAN" for leg in legs):
        warnings.append("Long American options can be automatically exercised at expiration.")
    if any(leg.action == "SELL" and leg.exercise_style != "EUROPEAN" for leg in legs):
        warnings.append("Short options may be assigned early or have unverified exercise style.")
    greeks = []
    for name in _GREEKS:
        observations = [getattr(leg, name) for leg in legs]
        greeks.append(None if any(value is None for value in observations) else sum(
            (1 if leg.action == "BUY" else -1) * leg.quantity * model._finite(value, name)
            for leg, value in zip(legs, observations)))
    return {"strategy": strategy, "legs_fingerprint": fingerprint,
            "exercise_warnings": tuple(warnings), "_short_strikes": short_strikes}, points, greeks


def _clamp_probability(values):
    return np.where(values <= 0, 0.0, np.where(values >= 1, 1.0, values))


def _isclose(left, right):
    difference = np.abs(left - right)
    return ((difference <= np.abs(1e-9 * left)) | (difference <= np.abs(1e-9 * right))
            | (difference <= 1e-7))


def _outcome(points, values, slopes, minimum, maximum, finite_maximum,
             distribution, *, cash_adjustment=0.0, full=False):
    count, width = points.shape
    pop = np.zeros(count)
    ev = np.zeros(count)
    max_profit_probability = np.zeros(count)
    max_loss_probability = np.zeros(count)
    highs = np.empty_like(points)
    highs[:, :-1] = points[:, 1:]
    highs[:, -1] = math.inf
    low_masses = distribution.values(points)
    high_masses = distribution.values(highs)
    if full:
        low_moments = distribution.values(points, moment=True)
        high_moments = distribution.values(highs, moment=True)
    for segment in range(width):
        low, high = points[:, segment], highs[:, segment]
        slope = slopes[:, segment]
        left = values[:, segment] + cash_adjustment
        low_mass, high_mass = low_masses[:, segment], high_masses[:, segment]
        mass = high_mass - low_mass
        flat = slope == 0
        if full:
            # Each ufunc is a separate scalar operation, in the old order.
            first = slope * (high_moments[:, segment] - low_moments[:, segment])
            second = (left - slope * low) * mass
            ev += first + second
            np.add(max_profit_probability, mass, out=max_profit_probability,
                   where=flat & finite_maximum & _isclose(left, maximum))
            np.add(max_loss_probability, mass, out=max_loss_probability,
                   where=flat & _isclose(left, minimum))
        np.add(pop, mass, out=pop, where=flat & (left > 0))
        moving = ~flat
        if np.any(moving):
            zero = low[moving] - left[moving] / slope[moving]
            clipped = np.maximum(low[moving], np.minimum(high[moving], zero))
            probability = distribution.values(clipped)
            contribution = np.where(slope[moving] > 0,
                                    high_mass[moving] - probability, probability - low_mass[moving])
            pop[moving] += contribution
    return _clamp_probability(pop), ev, max_profit_probability, max_loss_probability


def _group(positions, prepared, indices, columns, nullable, *, pricing, fee, slip,
           distributions, common):
    legs_count = len(positions[indices[0]])
    legs = [positions[index] for index in indices]
    points = np.array([prepared[index][1] for index in indices], dtype=np.float64)
    strikes = np.array([[leg.strike for leg in row] for row in legs], dtype=np.float64)
    signs = np.array([[(1 if leg.action == "BUY" else -1) * leg.quantity
                       for leg in row] for row in legs], dtype=np.int64)
    calls = np.array([[leg.kind == "CALL" for leg in row] for row in legs], dtype=np.bool_)
    bids = np.array([[leg.bid for leg in row] for row in legs], dtype=np.float64)
    asks = np.array([[leg.ask for leg in row] for row in legs], dtype=np.float64)
    natural = np.zeros(len(indices))
    midpoint = np.zeros(len(indices))
    for leg in range(legs_count):
        natural += signs[:, leg] * np.where(signs[:, leg] > 0, asks[:, leg], bids[:, leg])
        midpoint += signs[:, leg] * (bids[:, leg] + asks[:, leg]) / 2
    entry = natural if pricing == "natural" else midpoint
    base = -entry * 100 - fee - slip
    values = np.broadcast_to(base[:, None], points.shape).copy()
    slopes = np.zeros(points.shape, dtype=np.int64)
    tail = np.zeros(len(indices), dtype=np.int64)
    for leg in range(legs_count):
        strike = strikes[:, leg, None]
        intrinsic = np.where(calls[:, leg, None], points - strike, strike - points)
        intrinsic = np.where(intrinsic < 0, 0.0, intrinsic)
        values += signs[:, leg, None] * intrinsic * 100
        direction = np.where(calls[:, leg, None] & (points >= strike), 1,
                             np.where(~calls[:, leg, None] & (points < strike), -1, 0))
        slopes += signs[:, leg, None] * direction
        tail += np.where(calls[:, leg], signs[:, leg], 0)
    slopes *= 100
    tail *= 100
    minimum = values[:, 0].copy()
    maximum = values[:, 0].copy()
    for segment in range(1, points.shape[1]):
        minimum = np.where(values[:, segment] < minimum, values[:, segment], minimum)
        maximum = np.where(values[:, segment] > maximum, values[:, segment], maximum)
    finite_maximum = tail == 0
    if np.any(tail < 0) or np.any(minimum >= 0) or not np.all(np.isfinite(values)):
        # Let the scalar oracle decide each exceptional row in original order.
        raise ValueError("Unproved or invalid payoff geometry")
    risk = -minimum
    pop, ev, max_profit_probability, max_loss_probability = _outcome(
        points, values, slopes, minimum, maximum, finite_maximum, distributions[0], full=True)
    before = _outcome(points, values, slopes, minimum, maximum, finite_maximum,
                      distributions[0], cash_adjustment=fee + slip)[0]
    stresses = [_outcome(points, values, slopes, minimum, maximum, finite_maximum,
                         distribution)[0] for distribution in distributions[1:]]
    ratio = np.where(maximum <= 0, 0.0, maximum) / risk
    return_on_risk = maximum / risk
    roots = np.full(points.shape, np.nan)
    root_valid = np.zeros(points.shape, dtype=np.bool_)
    for segment in range(points.shape[1] - 1):
        left, right = points[:, segment], points[:, segment + 1]
        left_value, right_value = values[:, segment], values[:, segment + 1]
        crossing = left_value * right_value < 0
        roots[crossing, segment] = (left[crossing] + (right[crossing] - left[crossing])
            * -left_value[crossing] / (right_value[crossing] - left_value[crossing]))
        left_zero = ~crossing & (left_value == 0)
        right_zero = ~crossing & ~left_zero & (right_value == 0)
        roots[left_zero, segment] = left[left_zero]
        roots[right_zero, segment] = right[right_zero]
        root_valid[:, segment] = crossing | left_zero | right_zero
    rising = tail > 0
    tail_root = points[rising, -1] - values[rising, -1] / tail[rising]
    roots[rising, -1] = tail_root
    root_valid[rising, -1] = tail_root > points[rising, -1]
    outputs = {"entry_debit": entry, "natural_debit": natural, "midpoint_debit": midpoint,
               "max_profit": maximum, "max_loss": risk, "pop": pop,
               "pop_before_costs": before, "expected_value": ev, "reward_risk": ratio,
               "return_on_risk": return_on_risk, "max_profit_probability": max_profit_probability,
               "max_loss_probability": max_loss_probability}
    if any(not np.all(np.isfinite(value)) for value in outputs.values()):
        raise ValueError("Unproved nonfinite batch arithmetic")
    for name, value in outputs.items():
        columns[name][indices] = value
    for name in _OPTIONAL:
        nullable[name][indices] = finite_maximum
        columns[name][np.array(indices)[~finite_maximum]] = np.nan
    for offset, stress in enumerate(stresses):
        columns["stress_pop"][indices, offset] = stress
    for offset, index in enumerate(indices):
        breakevens = sorted(set(round(float(value), 10)
                                for value in roots[offset, root_valid[offset]]))
        columns["breakeven_count"][index] = len(breakevens)
        columns["breakevens"][index, :len(breakevens)] = breakevens
        for name in ("years_to_settlement", "spot", "contract_multiplier", "atm_iv",
                     "risk_free_rate", "dividend_yield", "expected_move",
                     "fee_dollars", "slippage_dollars"):
            columns[name][index] = common[name]


def analyze_batch(
    positions: Sequence[tuple[Leg, ...]], *, spot: float, atm_iv: float,
    valuation_time: datetime, settlement_time: datetime, pricing: str = "natural",
    fee_dollars: float = 0.0, slippage_dollars: float = 0.0,
    risk_free_rate: float = 0.0, dividend_yield: float = 0.0,
    assignment_free_only: bool = True,
) -> AnalysisBatch:
    """Analyze every row against the same snapshot, preserving scalar results.

    No row is discarded.  Unproved types/shapes and numerical exceptional
    cases use ``analyze`` immediately, retaining its result or exact exception.
    """
    positions = tuple(positions)
    count = len(positions)
    columns = {name: np.full(count, np.nan) for name in _SCALARS}
    columns.update(breakevens=np.full((count, 5), np.nan), breakeven_count=np.zeros(count, dtype=np.int64),
                   short_strike_touch=np.full((count, 4), np.nan), short_strike_count=np.zeros(count, dtype=np.int64),
                   short_strikes=np.full((count, 4), np.nan), stress_pop=np.full((count, 4), np.nan),
                   net_greeks=np.full((count, 5), np.nan), valid=np.zeros(count, dtype=np.bool_))
    nullable = {name: np.zeros(count, dtype=np.bool_) for name in _OPTIONAL}
    nullable["net_greeks"] = np.zeros((count, 5), dtype=np.bool_)
    errors = [None] * count
    fallback = np.zeros(count, dtype=np.bool_)
    fallback_reasons = [None] * count
    metadata = [None] * count
    scalar_results = [None] * count
    prepared = {}
    groups = {}
    stats = {"rows": count, "batch_rows": 0, "fallback_rows": 0,
             "distributions": 0, "cdf_calls": 0, "moment_calls": 0, "touch_calls": 0}
    kwargs = dict(spot=spot, atm_iv=atm_iv, valuation_time=valuation_time,
                  settlement_time=settlement_time, pricing=pricing, fee_dollars=fee_dollars,
                  slippage_dollars=slippage_dollars, risk_free_rate=risk_free_rate,
                  dividend_yield=dividend_yield, assignment_free_only=assignment_free_only)

    def scalar(index, reason):
        fallback[index] = True
        fallback_reasons[index] = reason
        stats["fallback_rows"] += 1
        try:
            result = model.analyze(positions[index], **kwargs)
            scalar_results[index] = result
            columns["valid"][index] = True
            for name in _SCALARS:
                value = getattr(result, name)
                if value is not None:
                    columns[name][index] = value
                if name in nullable:
                    nullable[name][index] = value is not None
            columns["breakeven_count"][index] = len(result.breakevens)
            columns["breakevens"][index, :len(result.breakevens)] = result.breakevens
            columns["stress_pop"][index] = [value for _, value in result.stress_pop]
            columns["short_strike_count"][index] = len(result.short_strike_touch)
            for offset, (_, strike, probability) in enumerate(result.short_strike_touch):
                columns["short_strikes"][index, offset] = strike
                columns["short_strike_touch"][index, offset] = probability
            for offset, (_, value) in enumerate(result.net_greeks):
                if value is not None:
                    columns["net_greeks"][index, offset] = value
                    nullable["net_greeks"][index, offset] = True
        except Exception as exc:
            errors[index] = exc
            for name, array in columns.items():
                if name in ("valid", "breakeven_count", "short_strike_count"):
                    array[index] = 0
                else:
                    array[index] = np.nan
            for array in nullable.values():
                array[index] = False

    common = {}
    try:
        proved = (pricing in ("natural", "midpoint")
                  and type(valuation_time) is datetime and type(settlement_time) is datetime
                  and valuation_time.tzinfo is not None and settlement_time.tzinfo is not None
                  and settlement_time > valuation_time
                  and _plain_number(spot, positive=True) and _plain_number(atm_iv, positive=True)
                  and _plain_number(risk_free_rate) and _plain_number(dividend_yield)
                  and _plain_number(fee_dollars) and fee_dollars >= 0
                  and _plain_number(slippage_dollars) and slippage_dollars >= 0)
        if proved:
            years = (settlement_time - valuation_time).total_seconds() / (365 * 86400)
            fee, slip = float(fee_dollars), float(slippage_dollars)
            carry = risk_free_rate - dividend_yield
            common = dict(model=(f"ATM lognormal / risk-neutral; assumed annual r={risk_free_rate:.2%}, "
                                 f"q={dividend_yield:.2%}; no skew fit"),
                          valuation_time=valuation_time, settlement_time=settlement_time,
                          years_to_settlement=years, spot=spot, contract_multiplier=100, atm_iv=atm_iv,
                          risk_free_rate=risk_free_rate, dividend_yield=dividend_yield,
                          expected_move=spot * atm_iv * math.sqrt(years), fee_dollars=fee, slippage_dollars=slip)
            distributions = [_DistributionValues(spot, sigma, years, carry, stats)
                             for sigma in (atm_iv, *(atm_iv * factor for _, factor in _STRESSES))]
    except Exception:
        proved = False
    if not proved:
        for index in range(count):
            scalar(index, "Unproved shared model inputs")
    else:
        for index, legs in enumerate(positions):
            try:
                row = _prepare_row(legs, valuation_time=valuation_time, settlement_time=settlement_time,
                                   assignment_free_only=assignment_free_only)
                if row is None:
                    scalar(index, "Unproved leg types, shape or quote validation")
                    continue
                prepared[index] = row
                metadata[index] = row[0]
                for offset, value in enumerate(row[2]):
                    if value is not None:
                        columns["net_greeks"][index, offset] = value
                        nullable["net_greeks"][index, offset] = True
                groups.setdefault((len(legs), len(row[1])), []).append(index)
            except Exception:
                scalar(index, "Scalar strategy or validation compatibility")
        touch_cache = {}
        for indices in groups.values():
            try:
                with np.errstate(all="raise"):
                    _group(positions, prepared, indices, columns, nullable, pricing=pricing, fee=fee,
                           slip=slip, distributions=distributions, common=common)
                for index in indices:
                    short_strikes = metadata[index]["_short_strikes"]
                    columns["short_strike_count"][index] = len(short_strikes)
                    for offset, (kind, strike) in enumerate(short_strikes):
                        key = kind, np.float64(strike).view(np.uint64).item()
                        if key not in touch_cache:
                            touch_cache[key] = model._touch_probability(kind, strike, spot, atm_iv, years, carry)
                            stats["touch_calls"] += 1
                        columns["short_strikes"][index, offset] = strike
                        columns["short_strike_touch"][index, offset] = touch_cache[key]
                    columns["valid"][index] = True
                stats["batch_rows"] += len(indices)
            except Exception:
                for index in indices:
                    scalar(index, "Scalar numerical compatibility")
    for array in (*columns.values(), *nullable.values(), fallback):
        array.flags.writeable = False
    return AnalysisBatch(columns, nullable, tuple(errors), fallback, tuple(fallback_reasons), stats,
                         common, tuple(metadata), tuple(scalar_results))
