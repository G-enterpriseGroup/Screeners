"""Pure, versioned P.O.P filter policy; legacy saved settings stay unchanged."""

from __future__ import annotations

import math
from typing import Any, Mapping


_REMOVED = frozenset({"min_dte", "max_dte", "min_oi", "max_spread",
                      "max_abs_delta", "min_em_protection", "credit_target", "debit_target"})
_SWITCH_DEFAULTS = {"min_pop": True, "min_rr": True, "max_risk": True,
                    "min_volume": False, "earnings_avoid_days": False, "strategy": True}
_MODERN_DEFAULTS = {"min_pop": 80, "min_rr": 2, "max_risk": 500,
                    "min_volume": 1, "earnings_avoid_days": 7}


def is_modern(settings: Mapping[str, Any]) -> bool:
    return type(settings.get("filter_policy_version")) is int and settings["filter_policy_version"] == 2


def filter_enabled(settings: Mapping[str, Any], key: str) -> bool:
    """Legacy ignores new switches; v2 never restores a removed threshold."""
    if not is_modern(settings):
        return True
    if key in _REMOVED:
        return False
    default = _SWITCH_DEFAULTS.get(key)
    if default is None:
        return True
    value = settings.get(key + "_enabled", default)
    return value if isinstance(value, bool) else default


def numeric_limit(settings: Mapping[str, Any], key: str,
                  legacy_default: float | None) -> float | None:
    """Return an enabled finite threshold, preserving observed numeric zero.

    None also represents an invalid enabled threshold. Callers distinguish it
    with filter_enabled and reject that invalid setting rather than bypass it.
    """
    if not filter_enabled(settings, key):
        return None
    default = _MODERN_DEFAULTS.get(key, legacy_default) if is_modern(settings) else legacy_default
    value = settings.get(key, default)
    if is_modern(settings) and isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def expiry_bounds(settings: Mapping[str, Any]) -> tuple[int | None, int | None]:
    if is_modern(settings):
        return None, None
    result = []
    for key, default in (("min_dte", 1), ("max_dte", 45)):
        value = numeric_limit(settings, key, default)
        result.append(int(value) if value is not None else default)
    return result[0], result[1]


def expiry_allowed(days: int, minimum: int | None, maximum: int | None) -> bool:
    """An absent bound adds no limit; elapsed calendar dates are never valid."""
    return bool(type(days) is int and days >= 0
                and (minimum is None or days >= minimum)
                and (maximum is None or days <= maximum))


def selected_strategy(settings: Mapping[str, Any]) -> Any:
    if not filter_enabled(settings, "strategy"):
        return "Automatic"
    return settings.get("strategy", settings.get("strategies", "Automatic"))


def score_budget(settings: Mapping[str, Any]) -> float:
    """Zero removes budget-based ranking; never introduce infinity into JSON."""
    value = numeric_limit(settings, "max_risk", 500)
    return value if value is not None and value > 0 else 0.0
