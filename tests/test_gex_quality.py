"""Offline regressions for GEX-only, substitution-free broker input validation."""

import copy
import json
import unittest
from datetime import datetime, timedelta, timezone

from src import gex_quality as quality
from src.gex_gamma_profile import build_profile


NOW = datetime(2026, 12, 4, 22, 0, tzinfo=timezone.utc)


def quote_payload(**changes):
    row = {"Product": {"symbol": "SPY"}, "All": {"lastTrade": 100.0, "timeOfLastTrade": int(NOW.timestamp())},
           "quoteStatus": "REALTIME", "dateTimeUTC": int(NOW.timestamp())}
    row.update(changes)
    return {"QuoteResponse": {"QuoteData": [row]}}


def chain_payload():
    option = {"strikePrice": 100.0, "openInterest": 12, "adjustedFlag": False,
              "optionCategory": "STANDARD", "timeStamp": int(NOW.timestamp()),
              "OptionGreeks": {"gamma": .02, "iv": .3, "currentValue": True}}
    put = copy.deepcopy(option)
    put["OptionGreeks"]["gamma"] = 0.0
    return {"OptionChainResponse": {"quoteType": "REALTIME", "timeStamp": int(NOW.timestamp()),
                                   "SelectedED": {"year": 2027, "month": 1, "day": 15},
                                   "OptionPair": [{"Call": option, "Put": put}]}}


def parsed(chain=None):
    return quality.parse_chain(chain or chain_payload(), symbol="SPY", expiration="2027-01-15", dte=42, now=NOW)


def valid_result():
    contracts, report = parsed()
    provenance = quality.make_quality(quality.read_quote(quote_payload(), symbol="SPY", now=NOW),
                                      [report], contracts, now=NOW)
    provenance["wallSelection"] = {
        "callWall": "MAX_CALL_GEX", "putWall": "MIN_PUT_GEX", "tieBreak": "LOWEST_STRIKE",
        "candidateScope": "CALL_AT_OR_ABOVE_SPOT_PUT_AT_OR_BELOW_SPOT",
        "callScope": "AT_OR_ABOVE_SPOT", "putScope": "AT_OR_BELOW_SPOT",
        "callWallTies": 1, "putWallTies": 1,
    }
    return {"gexMethod": "ETRADE_FEED_GAMMA_V2", "spot": 100.0,
            "contractsUsed": len(contracts), "dataQuality": provenance,
            "netCurrent": 2400.0, "gammaFlip": None,
            "callWall": {"strike": 100.0, "value": 2400.0},
            "putWall": {"strike": 100.0, "value": 0.0},
            "maxCallOi": {"strike": 100.0, "call_oi": 12},
            "maxPutOi": {"strike": 100.0, "put_oi": 12},
            "topGex": [{"strike": 100.0, "net_gex": 2400.0}]}


class GexQualityTests(unittest.TestCase):
    def test_direct_broker_last_never_silently_substitutes_midpoint_or_previous_close(self):
        for bad in (None, True, False, float("nan"), float("inf"), -1, 0, "bad"):
            payload = quote_payload(All={"lastTrade": bad, "bid": 99, "ask": 101, "previousClose": 100})
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "broker last price"):
                quality.read_quote(payload, symbol="SPY", now=NOW)
        payload = quote_payload(All={"bid": 99, "ask": 101, "previousClose": 100}, ehQuote={"lastPrice": 110})
        with self.assertRaises(ValueError):
            quality.read_quote(payload, symbol="SPY", now=NOW)

    def test_quote_selects_requested_symbol_and_retains_independent_metadata(self):
        payload = quote_payload()
        payload["QuoteResponse"]["QuoteData"].insert(0, {"Product": {"symbol": "QQQ"}, "All": {"lastTrade": 999}})
        result = quality.read_quote(payload, symbol="SPY", now=NOW)
        self.assertEqual(result["spot"], 100)
        self.assertEqual(result["priceBasis"], "BROKER_LAST")
        self.assertEqual(result["asOf"], NOW.isoformat())
        self.assertEqual(result["quoteType"], "REALTIME")
        with self.assertRaisesRegex(ValueError, "requested symbol"):
            quality.read_quote(payload, symbol="IWM", now=NOW)

    def test_zero_gamma_is_used_and_zero_oi_needs_no_greeks(self):
        chain = chain_payload()
        pair = chain["OptionChainResponse"]["OptionPair"][0]
        pair["Call"]["openInterest"] = 0
        pair["Call"].pop("OptionGreeks")
        contracts, report = parsed(chain)
        self.assertEqual(len(contracts), 1)
        self.assertEqual(contracts[0]["gamma_now"], 0)
        self.assertEqual(report["zeroGammaContracts"], 1)
        self.assertEqual(report["zeroOpenInterestContracts"], 1)
        self.assertEqual(report["optionRowsReceived"], 2)

    def test_missing_or_invalid_oi_is_not_inferred_as_zero(self):
        for bad in (None, True, False, float("nan"), float("inf"), -1, 1.2, "bad"):
            chain = chain_payload()
            chain["OptionChainResponse"]["OptionPair"][0]["Call"]["openInterest"] = bad
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "open interest"):
                parsed(chain)

    def test_missing_or_invalid_gamma_is_not_modeled(self):
        for bad in (None, True, False, float("nan"), float("inf"), -1, "bad"):
            chain = chain_payload()
            chain["OptionChainResponse"]["OptionPair"][0]["Call"]["OptionGreeks"]["gamma"] = bad
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "broker gamma"):
                parsed(chain)

    def test_optional_iv_has_no_default_rescaling_or_floor(self):
        for raw, expected in ((None, None), (0, None), (float("nan"), None), (True, None), (6.0, 6.0), (30, 30.0), (.000001, .000001)):
            chain = chain_payload()
            chain["OptionChainResponse"]["OptionPair"][0]["Call"]["OptionGreeks"]["iv"] = raw
            contracts, report = parsed(chain)
            with self.subTest(raw=raw):
                self.assertEqual(contracts[0]["iv"], expected)
                self.assertEqual(contracts[0]["gamma_now"], .02)
                self.assertEqual(report["missingIvContracts"], int(expected is None))

    def test_zero_oi_atm_options_supply_profile_iv_without_requiring_gamma(self):
        chain = chain_payload()
        atm = chain["OptionChainResponse"]["OptionPair"][0]
        farther = copy.deepcopy(atm)
        for side, iv in (("Call", .8), ("Put", .9)):
            farther[side]["strikePrice"] = 110
            farther[side]["OptionGreeks"]["iv"] = iv
        for side, iv in (("Call", .2), ("Put", .4)):
            atm[side]["openInterest"] = 0
            atm[side]["OptionGreeks"] = {"iv": iv}
        chain["OptionChainResponse"]["OptionPair"].append(farther)
        original = copy.deepcopy(chain)
        contracts, report = quality.parse_chain(chain, symbol="SPY", expiration="2027-01-15", dte=42, spot=100, now=NOW)
        self.assertEqual(report["strikeGrid"], [100.0, 110.0])
        self.assertEqual(report["profileIv"]["strike"], 100.0)
        self.assertAlmostEqual(report["profileIv"]["value"], .3)
        self.assertEqual(report["profileIv"]["callIv"], .2)
        self.assertEqual(report["profileIv"]["putIv"], .4)
        self.assertFalse(report["profileIv"]["vendorEquivalent"])
        self.assertEqual(report["zeroOpenInterestContracts"], 2)
        self.assertEqual([contract["iv"] for contract in contracts], [.8, .9])
        self.assertEqual([contract["gamma_now"] for contract in contracts], [.02, 0.0])
        self.assertEqual(chain, original)

    def test_missing_nearest_strike_iv_never_uses_farther_iv_or_a_default(self):
        for missing in (None, 0, True, float("nan")):
            chain = chain_payload()
            atm = chain["OptionChainResponse"]["OptionPair"][0]
            farther = copy.deepcopy(atm)
            for option in farther.values():
                option["strikePrice"] = 110
                option["OptionGreeks"]["iv"] = .6
            for side, iv in (("Call", .2), ("Put", missing)):
                atm[side]["openInterest"] = 0
                atm[side]["OptionGreeks"] = {"iv": iv}
            chain["OptionChainResponse"]["OptionPair"].append(farther)
            contracts, report = quality.parse_chain(chain, symbol="SPY", expiration="2027-01-15", dte=42, spot=100, now=NOW)
            with self.subTest(missing=missing):
                self.assertEqual(report["profileIv"]["strike"], 100.0)
                self.assertIsNone(report["profileIv"]["value"])
                self.assertIsNone(report["profileIv"]["putIv"])
                self.assertEqual([contract["iv"] for contract in contracts], [.6, .6])
                self.assertEqual(report["missingIvContracts"], 0)
                self.assertEqual(report["strikeGrid"], [100.0, 110.0])

    def test_explicit_nonstandard_scope_or_invalid_strike_is_rejected(self):
        for field, value in (("adjustedFlag", True), ("adjustedFlag", "true"), ("optionCategory", "MINI"),
                             ("optionCategory", "ALL"), ("optionMultiplier", 10), ("contractSize", 1),
                             ("multiplier", float("nan")), ("strikePrice", 0), ("strikePrice", True)):
            chain = chain_payload()
            chain["OptionChainResponse"]["OptionPair"][0]["Call"][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                parsed(chain)

    def test_unknown_scope_and_current_flag_are_reported_without_changing_numbers(self):
        chain = chain_payload()
        for option in chain["OptionChainResponse"]["OptionPair"][0].values():
            option.pop("optionCategory")
            option.pop("adjustedFlag")
            option["OptionGreeks"]["currentValue"] = False
        contracts, report = parsed(chain)
        q = quality.make_quality(quality.read_quote(quote_payload(), symbol="SPY", now=NOW), [report], contracts, now=NOW)
        self.assertEqual(q["status"], "UNVERIFIED")
        self.assertEqual(q["scopeUnverifiedContracts"], 2)
        self.assertEqual(q["unverifiedGreeksContracts"], 2)
        self.assertEqual([row["gamma_now"] for row in contracts], [.02, 0])

    def test_reported_closing_and_delayed_states_have_no_calendar_guesses(self):
        base = valid_result()["dataQuality"]
        self.assertEqual(base["status"], "REPORTED")
        for source in [base["quote"], *base["chains"]]:
            source["quoteType"] = "CLOSING"
            source["asOf"] = (NOW - timedelta(days=3)).isoformat()
        base["quote"]["lastTradeAsOf"] = (NOW - timedelta(days=3)).isoformat()
        closed = quality.review_quality(base, now=NOW)
        self.assertEqual(closed["status"], "ASOF")
        self.assertEqual(closed["quote"]["ageSeconds"], 3 * 86400)
        self.assertFalse(closed["issues"])
        base["quote"]["quoteType"] = "DELAYED"
        self.assertEqual(quality.review_quality(base, now=NOW)["status"], "UNVERIFIED")

    def test_age_skew_and_future_policy_boundaries_are_explicit_and_recomputed(self):
        base = valid_result()["dataQuality"]
        for seconds, expected in ((300, "REPORTED"), (301, "UNVERIFIED"), (-60, "REPORTED"), (-61, "UNVERIFIED")):
            q = copy.deepcopy(base)
            q["quote"]["asOf"] = (NOW - timedelta(seconds=seconds)).isoformat()
            with self.subTest(seconds=seconds):
                self.assertEqual(quality.review_quality(q, now=NOW)["status"], expected)
        self.assertEqual(base["status"], "REPORTED")
        self.assertEqual(quality.review_quality(base, now=NOW + timedelta(seconds=301))["status"], "UNVERIFIED")
        q = copy.deepcopy(base)
        q["quote"]["quoteType"] = "CLOSING"
        q["chains"][0]["quoteType"] = "CLOSING"
        q["chains"][0]["asOf"] = (NOW - timedelta(seconds=301)).isoformat()
        self.assertTrue(any("SKEW_EXCEEDED" in issue for issue in quality.review_quality(q, now=NOW)["issues"]))

    def test_missing_metadata_does_not_prevent_current_gex_or_json_export(self):
        chain = chain_payload()["OptionChainResponse"]
        chain.pop("quoteType")
        chain.pop("timeStamp")
        contracts, report = parsed({"OptionChainResponse": chain})
        q = quality.make_quality(quality.read_quote(quote_payload(quoteStatus=None, dateTimeUTC=None), symbol="SPY", now=NOW), [report], contracts, now=NOW)
        result = dict(valid_result(), dataQuality=q)
        q["wallSelection"] = valid_result()["dataQuality"]["wallSelection"]
        self.assertEqual(q["status"], "UNVERIFIED")
        self.assertEqual(quality.quality_error(result, now=NOW), "")
        self.assertEqual(q["gammaProfile"]["status"], "INPUTS_MISSING")
        self.assertEqual(q["gammaProfile"]["model"], "BARCHART_PUBLIC_CLIENT_PROFILE_V1")
        self.assertIsNone(q["gammaProfile"]["gammaFlip"])
        self.assertTrue(q["gammaProfile"]["reason"])
        self.assertEqual(q["gammaFallbackContracts"], 0)
        self.assertEqual(q["ivDefaultContracts"], 0)
        json.dumps(q, allow_nan=False)

    def test_export_boundary_rejects_legacy_substitution_and_tampered_counts_or_spot(self):
        good = valid_result()
        self.assertEqual(quality.quality_error(good, now=NOW), "")
        cases = []
        for key, value in (("gexMethod", "CBOE_CODE_GS_V1"), ("gexMethod", "ETRADE_FEED_GAMMA_V1"),
                           ("spot", float("nan")), ("spot", True), ("contractsUsed", 99)):
            result = copy.deepcopy(good)
            result[key] = value
            cases.append(result)
        for key, value in (("schemaVersion", True), ("currentGexUsable", False), ("gammaSource", "MODEL"),
                           ("gammaFallbackContracts", 1), ("ivDefaultContracts", True), ("missingIvContracts", 99),
                           ("contractsUsed", 3), ("optionRowsReceived", 3)):
            result = copy.deepcopy(good)
            result["dataQuality"][key] = value
            cases.append(result)
        cases.extend([{}, {"gexMethod": "ETRADE_FEED_GAMMA_V2"}])
        for index, result in enumerate(cases):
            with self.subTest(index=index):
                self.assertTrue(quality.quality_error(result, now=NOW))

    def test_timestamp_unit_and_naive_clock_are_not_guessed(self):
        q = quality.read_quote(quote_payload(dateTimeUTC=int(NOW.timestamp()) * 1000), symbol="SPY", now=NOW)
        self.assertIsNone(q["asOf"])
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            quality.read_quote(quote_payload(), symbol="SPY", now=NOW.replace(tzinfo=None))

    def test_export_boundary_rejects_nonfinite_packed_values_and_unconfigured_flip(self):
        for name, field in (("callWall", "strike"), ("putWall", "value"),
                            ("maxCallOi", "call_oi"), ("maxPutOi", "put_oi")):
            result = valid_result()
            result[name][field] = float("nan")
            with self.subTest(name=name, field=field):
                self.assertTrue(quality.quality_error(result, now=NOW))
        for field, bad in (("netCurrent", float("inf")), ("topGex", []), ("gammaFlip", 100.0)):
            result = valid_result()
            result[field] = bad
            with self.subTest(field=field):
                self.assertTrue(quality.quality_error(result, now=NOW))
        result = valid_result()
        result["topGex"][0]["net_gex"] = float("nan")
        self.assertTrue(quality.quality_error(result, now=NOW))

    def test_available_profile_requires_matching_finite_flip_and_declared_model(self):
        profile = build_profile([
            {"cp": "C", "strike": 90, "oi": 12, "iv": .3, "dte": 42, "gamma_now": .02},
            {"cp": "P", "strike": 110, "oi": 12, "iv": .3, "dte": 42, "gamma_now": 0.0},
        ], spot=100, strike_grid=[90, 100, 110])
        self.assertEqual(profile["status"], "AVAILABLE")
        result = valid_result()
        result["gammaFlip"] = profile["gammaFlip"]
        result["dataQuality"].update(gammaProfile=profile, flipStatus="AVAILABLE", flipReason=profile["reason"])
        self.assertEqual(quality.quality_error(result, now=NOW), "")
        for field, bad in (("model", "MODELED_BSM_STICKY_STRIKE"), ("status", "UNKNOWN"),
                           ("sourceAssetSha256", "0" * 64),
                           ("constants", dict(profile["constants"], riskFreeRate=.045)),
                           ("gammaFlip", None), ("gammaFlip", float("nan")), ("gammaFlip", True)):
            changed = copy.deepcopy(result)
            changed["dataQuality"]["gammaProfile"][field] = bad
            with self.subTest(field=field, bad=bad):
                self.assertTrue(quality.quality_error(changed, now=NOW))
        changed = copy.deepcopy(result)
        changed["gammaFlip"] += 1
        self.assertTrue(quality.quality_error(changed, now=NOW))

    def test_explicit_no_crossing_and_missing_inputs_never_authorize_a_numeric_flip(self):
        no_crossing = build_profile([
            {"cp": "C", "strike": 100, "oi": 12, "iv": .3, "dte": 42, "gamma_now": .02},
            {"cp": "P", "strike": 100, "oi": 12, "iv": .3, "dte": 42, "gamma_now": 0.0},
        ], spot=100, strike_grid=[90, 100, 110])
        self.assertEqual(no_crossing["status"], "NO_SIGN_CHANGE")
        for status in ("NO_SIGN_CHANGE", "INPUTS_MISSING"):
            result = valid_result()
            if status == "NO_SIGN_CHANGE":
                result["dataQuality"]["gammaProfile"] = copy.deepcopy(no_crossing)
            profile = result["dataQuality"]["gammaProfile"]
            result["dataQuality"].update(flipStatus=status, flipReason=profile["reason"])
            with self.subTest(status=status):
                self.assertEqual(quality.quality_error(result, now=NOW), "")
                result["gammaFlip"] = 100.0
                self.assertTrue(quality.quality_error(result, now=NOW))

    def test_export_requires_declared_component_wall_selection_and_valid_tie_counts(self):
        for field, bad in (("callWall", "MAX_CALL_OI"), ("putWall", "MIN_NET_GEX"),
                           ("candidateScope", "ALL"), ("callWallTies", 0), ("putWallTies", True)):
            result = valid_result()
            result["dataQuality"]["wallSelection"][field] = bad
            with self.subTest(field=field, bad=bad):
                self.assertTrue(quality.quality_error(result, now=NOW))

    def test_profile_points_roots_and_nearest_flip_must_be_consistent(self):
        profile = build_profile([
            {"cp": "C", "strike": 90, "oi": 12, "iv": .3, "dte": 42, "gamma_now": .02},
            {"cp": "P", "strike": 110, "oi": 12, "iv": .3, "dte": 42, "gamma_now": 0.0},
        ], spot=100, strike_grid=[90, 100, 110])
        result = valid_result()
        # Explicit structural fixture with four linearly interpolated crossings.
        profile.update(grid=[80, 90, 100, 110, 120],
                       profile=[[80, -1], [90, 1], [100, -1], [110, 1], [120, -1]],
                       roots=[85, 95, 105, 115], gammaFlip=105, searchRange=[80, 120])
        profile["brackets"] = [{"lower": left, "upper": right, "gexLower": before, "gexUpper": after}
                               for (left, before), (right, after) in zip(profile["profile"], profile["profile"][1:])]
        result["gammaFlip"] = 105
        result["dataQuality"].update(gammaProfile=profile, flipStatus="AVAILABLE", flipReason=profile["reason"])
        self.assertEqual(quality.quality_error(result, now=NOW), "")
        for mutation in ("missing_point", "wrong_grid_coordinate", "nonfinite_point", "changed_crossing", "farther_root", "no_crossing_claim"):
            changed = copy.deepcopy(result)
            candidate = changed["dataQuality"]["gammaProfile"]
            if mutation == "missing_point":
                candidate["profile"].pop()
            elif mutation == "wrong_grid_coordinate":
                candidate["profile"][0][0] = 81
            elif mutation == "nonfinite_point":
                candidate["profile"][0][1] = float("nan")
            elif mutation == "changed_crossing":
                candidate["roots"][0] = 84
            elif mutation == "farther_root":
                changed["gammaFlip"] = candidate["gammaFlip"] = 85
            else:
                changed["gammaFlip"] = candidate["gammaFlip"] = None
                changed["dataQuality"]["flipStatus"] = candidate["status"] = "NO_SIGN_CHANGE"
                candidate["roots"] = []
            with self.subTest(mutation=mutation):
                self.assertTrue(quality.quality_error(changed, now=NOW))

    def test_review_is_pure_and_malformed_optional_metadata_is_unverified(self):
        q = valid_result()["dataQuality"]
        original = copy.deepcopy(q)
        later = quality.review_quality(q, now=NOW + timedelta(seconds=301))
        self.assertEqual(q, original)
        self.assertEqual(later["status"], "UNVERIFIED")
        q["quote"]["issues"] = 123
        self.assertEqual(quality.review_quality(q, now=NOW)["status"], "UNVERIFIED")

    def test_contract_identity_and_selected_expiration_cannot_silently_change(self):
        duplicate = chain_payload()
        duplicate["OptionChainResponse"]["OptionPair"].append(copy.deepcopy(duplicate["OptionChainResponse"]["OptionPair"][0]))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            parsed(duplicate)
        mismatch = chain_payload()
        mismatch["OptionChainResponse"]["OptionPair"][0]["Call"]["symbol"] = "QQQ"
        with self.assertRaisesRegex(ValueError, "underlying symbol mismatch"):
            parsed(mismatch)
        mismatch = chain_payload()
        mismatch["OptionChainResponse"]["SelectedED"]["day"] = 16
        with self.assertRaisesRegex(ValueError, "expiration mismatch"):
            parsed(mismatch)
        unknown = chain_payload()
        unknown["OptionChainResponse"].pop("SelectedED")
        contracts, report = parsed(unknown)
        self.assertEqual(len(contracts), 2)
        self.assertTrue(any("EXPIRATION_UNVERIFIED" in issue for issue in report["issues"]))

    def test_duplicate_quote_and_actual_trade_timestamp_are_independent_of_response(self):
        duplicate = quote_payload()
        duplicate["QuoteResponse"]["QuoteData"] *= 2
        with self.assertRaisesRegex(ValueError, "ambiguous duplicate"):
            quality.read_quote(duplicate, symbol="SPY", now=NOW)
        payload = quote_payload(All={"lastTrade": 100, "timeOfLastTrade": int((NOW - timedelta(seconds=301)).timestamp())})
        q = quality.read_quote(payload, symbol="SPY", now=NOW)
        self.assertEqual(q["asOf"], NOW.isoformat())
        self.assertEqual(q["lastTradeAsOf"], (NOW - timedelta(seconds=301)).isoformat())
        provenance = valid_result()["dataQuality"]
        provenance["quote"] = q
        reviewed = quality.review_quality(provenance, now=NOW)
        self.assertEqual(reviewed["quote"]["ageSeconds"], 0)
        self.assertEqual(reviewed["quote"]["lastTradeAgeSeconds"], 301)
        self.assertTrue(any("QUOTE_TRADE_AGE_EXCEEDED" in issue for issue in reviewed["issues"]))
        no_trade = quality.read_quote(quote_payload(All={"lastTrade": 100}), symbol="SPY", now=NOW)
        self.assertIsNone(no_trade["lastTradeAsOf"])
        self.assertTrue(any("TRADE_TIMESTAMP_UNVERIFIED" in issue for issue in no_trade["issues"]))


if __name__ == "__main__":
    unittest.main()
