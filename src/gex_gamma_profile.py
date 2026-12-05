"""Independent implementation of Barchart's observed public gamma profile math.

The source and digest identify the inspected public client, not a guarantee of
matching Barchart data, frozen daily IV, dates, inventory or future releases.
Current E*TRADE exposure continues to use broker gamma outside this helper.
"""

from __future__ import annotations

import math

import numpy as np


MODEL = "BARCHART_PUBLIC_CLIENT_PROFILE_V1"
SOURCE_URL = "https://assets.barchart.com/build/module-OptionsGammaLevels-FZK2BJAE.js"
SOURCE_SHA256 = "dce20c89da31c689a374df28f5f87db3335622cb53807dff2b8e0062497a3acb"
CONSTANTS = {
    "riskFreeRate": 0.0, "dividendYield": 0.0, "calendarDaysPerYear": 365,
    "zeroDteYearFraction": 1.0 / 262.0, "damping": 25.0,
    "contractMultiplier": 100, "moveFraction": 0.01,
}


def _number(value, label: str) -> float:
    if value is None or isinstance(value, (bool, str)):
        raise ValueError(f"{label}: a finite numeric input is required")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label}: a finite numeric input is required")
    return number


def build_profile(contracts, *, spot, strike_grid=None) -> dict:
    """Model signed gamma on returned strikes and linearly interpolate crossings.

    Positive-OI records require cp, strike, oi, decimal iv, integral calendar dte
    and gamma_now. Explicit profile_iv/profile_dte fields override the model
    inputs when a caller has sourced different profile conventions; no automatic
    expiry averaging or date adjustment occurs here. A legitimate reported
    gamma=0 is still modeled from its profile IV.
    ``strike_grid`` must contain all returned strikes, including zero-OI rows.
    When omitted, all supplied contract strikes supply that grid. No IV/rate
    substitution, enlarged price range, boundary root or zero-valued flip exists.
    """
    result = {
        "status": "INPUTS_MISSING", "gammaFlip": None, "reason": "",
        "model": MODEL, "sourceUrl": SOURCE_URL, "sourceAssetSha256": SOURCE_SHA256,
        "constants": dict(CONSTANTS), "grid": [], "profile": [], "roots": [],
        "brackets": [], "searchRange": None, "modeledNetAtSpot": None,
        "reportedNetAtSpot": None, "discrepancy": None,
        "policy": {
            "grid": "ALL_RETURNED_STRIKES_INCLUDING_ZERO_OI",
            "scope": "ALL_PROVIDED_POSITIVE_OI_CONTRACTS",
            "time": "CALENDAR_DTE_DIV_365_ZERO_DTE_1_DIV_262",
            "pricing": "BSM_ZERO_RATE_ZERO_DIVIDEND_WITH_VENDOR_DAMPING",
            "crossing": "STRICT_OPPOSITE_SIGNS_ON_ADJACENT_RETURNED_STRIKES",
            "interpolation": "LINEAR", "rootSelection": "NEAREST_TO_SPOT",
            "positionSign": "CALLS_POSITIVE_PUTS_NEGATIVE_NOT_OBSERVED_INVENTORY",
        },
        "inputCounts": {"received": len(contracts) if isinstance(contracts, (list, tuple)) else 0,
                        "positiveOpenInterest": 0, "zeroOpenInterest": 0,
                        "zeroReportedGamma": 0, "calls": 0, "puts": 0, "modeled": 0,
                        "explicitProfileIv": 0, "explicitProfileDte": 0},
    }
    try:
        price = _number(spot, "spot")
        if price <= 0:
            raise ValueError("spot must be positive")
        if not isinstance(contracts, (list, tuple)) or not contracts:
            raise ValueError("a nonempty complete contract scope is required")
        rows, all_strikes, reported_terms = [], [], []
        counts = result["inputCounts"]
        for index, contract in enumerate(contracts):
            if not isinstance(contract, dict):
                raise ValueError(f"contract {index + 1}: invalid record")
            label = f"contract {index + 1}"
            strike = _number(contract.get("strike"), f"{label} strike")
            oi = _number(contract.get("oi"), f"{label} OI")
            if strike <= 0 or oi < 0 or not oi.is_integer():
                raise ValueError(f"{label}: positive strike and nonnegative integral OI are required")
            all_strikes.append(strike)
            if oi == 0:
                counts["zeroOpenInterest"] += 1
                continue
            counts["positiveOpenInterest"] += 1
            cp = str(contract.get("cp") or "").upper()
            if cp not in {"C", "P"}:
                raise ValueError(f"{label}: invalid call/put side")
            iv = _number(contract.get("profile_iv", contract.get("iv")), f"{label} profile IV")
            gamma = _number(contract.get("gamma_now"), f"{label} reported gamma")
            dte = _number(contract.get("profile_dte", contract.get("dte")), f"{label} profile DTE")
            if iv <= 0 or gamma < 0 or dte < 0 or not dte.is_integer():
                raise ValueError(f"{label}: positive IV, nonnegative gamma and integral nonnegative DTE are required")
            years = dte / 365.0 if dte else 1.0 / 262.0
            sigma_time = iv * math.sqrt(years)
            drift = 0.5 * iv * iv * years
            if not math.isfinite(sigma_time) or not math.isfinite(drift) or sigma_time <= 0:
                raise ValueError(f"{label}: model inputs exceed numerical range")
            sign = 1.0 if cp == "C" else -1.0
            rows.append((strike, sigma_time, drift, sign * oi))
            reported_terms.append(sign * gamma * oi * price * price)
            counts["zeroReportedGamma"] += gamma == 0
            counts["explicitProfileIv"] += "profile_iv" in contract
            counts["explicitProfileDte"] += "profile_dte" in contract
            counts["calls" if cp == "C" else "puts"] += 1
        if not rows:
            raise ValueError("no positive-open-interest contracts were provided")
        if strike_grid is None:
            grid = sorted(set(all_strikes))
        else:
            if not isinstance(strike_grid, (list, tuple, np.ndarray)) or not len(strike_grid):
                raise ValueError("strike_grid must contain all returned positive strikes")
            grid = sorted({_number(value, "grid strike") for value in strike_grid})
            if grid[0] <= 0 or not set(all_strikes).issubset(grid):
                raise ValueError("strike_grid must include every supplied contract strike and only positive prices")
        counts["modeled"] = len(rows)
        result["grid"] = grid
        result["searchRange"] = {"lower": grid[0], "upper": grid[-1]}
        data = np.asarray(rows, dtype=float)
        strikes, sigma_time, drift, signed_oi = (data[:, column] for column in range(4))
        normalizer = math.sqrt(2.0 * math.pi)

        def evaluate(test_price):
            with np.errstate(over="raise", invalid="raise", divide="raise", under="ignore"):
                d1 = (np.log(test_price / strikes) + drift) / sigma_time
                gamma = np.exp(-0.5 * d1 * d1) / normalizer / (test_price * sigma_time)
                distance = (test_price - strikes) / test_price
                damped = gamma * np.exp(-25.0 * distance * distance)
                exposure = damped * signed_oi * 100.0 * test_price * test_price * 0.01
                total = float(np.sum(exposure))
            if not math.isfinite(total):
                raise ValueError("scenario exposure is numerically nonfinite")
            return total

        profile = [[point, evaluate(point)] for point in grid]
        result["profile"] = profile
        modeled = evaluate(price)
        reported = math.fsum(reported_terms)
        if not math.isfinite(reported):
            raise ValueError("reported net exposure is numerically nonfinite")
        result["modeledNetAtSpot"] = modeled
        result["reportedNetAtSpot"] = reported
        difference = modeled - reported
        if not math.isfinite(difference):
            raise ValueError("modeled-versus-reported discrepancy is numerically nonfinite")
        relative = difference / abs(reported) if reported else None
        result["discrepancy"] = {"modeledMinusReported": difference,
                                 "relativeToAbsReported": relative if relative is not None and math.isfinite(relative) else None}
        for (left, before), (right, after) in zip(profile, profile[1:]):
            if (before < 0 and after > 0) or (before > 0 and after < 0):
                # Scaling preserves the vendor's linear interpolation without an
                # overflowing after-before subtraction for large finite totals.
                scale = max(abs(before), abs(after))
                low, high = before / scale, after / scale
                root = left - low * (right - left) / (high - low)
                if not math.isfinite(root) or not left < root < right:
                    raise ValueError("a sign-crossing interpolation is numerically invalid")
                result["roots"].append(root)
                result["brackets"].append({"lower": left, "upper": right,
                                           "gexLower": before, "gexUpper": after})
        if result["roots"]:
            # The observed JS reduce chooses the later root for equal distance.
            nearest = result["roots"][0]
            for candidate in result["roots"][1:]:
                if abs(candidate - price) <= abs(nearest - price):
                    nearest = candidate
            result.update(status="AVAILABLE", gammaFlip=nearest,
                          reason="Nearest modeled crossing on the returned-strike grid using the cited public client method.")
        else:
            result.update(status="NO_SIGN_CHANGE",
                          reason="No strict adjacent-strike sign crossing; no boundary or zero-valued flip is invented.")
    except (ValueError, TypeError, ArithmeticError) as exc:
        result.update(status="INPUTS_MISSING", gammaFlip=None, reason=str(exc), roots=[], brackets=[])
    return result
