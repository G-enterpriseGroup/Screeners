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


def missing_profile_report(call_iv=None, put_iv=None):
    chain = chain_payload()
    for side, iv in (("Call", call_iv), ("Put", put_iv)):
        chain["OptionChainResponse"]["OptionPair"][0][side]["OptionGreeks"]["iv"] = iv
    return quality.parse_chain(chain, symbol="SPY", expiration="2027-01-15", dte=42, spot=100, now=NOW)


def option_iv_payload():
    records = []
    for side, iv in (("CALL", .2), ("PUT", .4)):
        records.append({"Product": {"symbol": "SPY", "securityType": "OPTN", "callPut": side,
                                    "expiryYear": 2027, "expiryMonth": 1, "expiryDay": 15, "strikePrice": 100},
                        "Option": {"adjustedFlag": False, "optionCategory": "STANDARD", "optionMultiplier": 100,
                                   "optionGreeks": {"iv": iv, "currentValue": True}},
                        "quoteStatus": "REALTIME", "dateTimeUTC": int(NOW.timestamp())})
    return {"QuoteResponse": {"QuoteData": records}}


class GexQualityTests(unittest.TestCase):
    @staticmethod
    def _spx_chain(*roots):
        chain = chain_payload()
        template = chain["OptionChainResponse"]["OptionPair"][0]
        pairs = []
        for root in roots:
            pair = copy.deepcopy(template)
            for cp, side in (("C", "Call"), ("P", "Put")):
                pair[side].update(symbol="SPX", optionRootSymbol=root,
                                  optionType=side.upper(), strikePrice=7400,
                                  osiKey=f"{root.ljust(6, '-')}270115{cp}07400000")
            pairs.append(pair)
        chain["OptionChainResponse"]["OptionPair"] = pairs
        return chain

    def test_spx_weekly_root_requires_consistent_contract_proof(self):
        for proof in ("both", "root", "osi"):
            chain = self._spx_chain("SPXW")
            for option in chain["OptionChainResponse"]["OptionPair"][0].values():
                option["symbol"] = "SPXW"
                if proof == "root": option.pop("osiKey")
                if proof == "osi": option.pop("optionRootSymbol")
            original = copy.deepcopy(chain)
            contracts, report = quality.parse_chain(chain, symbol="SPX", expiration="2027-01-15",
                                                    dte=42, spot=7400, now=NOW)
            with self.subTest(proof=proof):
                self.assertEqual(len(contracts), 2)
                self.assertEqual(report["optionRoots"], ["SPXW"])
                self.assertEqual(report["profileIv"]["value"], .3)
                self.assertEqual(chain, original)
        quote = quote_payload(Product={"symbol": "SPXW"})
        with self.assertRaisesRegex(ValueError, "requested symbol"):
            quality.read_quote(quote, symbol="SPX", now=NOW)

    def test_spx_root_validation_rejects_unknown_unproven_or_conflicting_contracts(self):
        for mutation in ("unproven", "unknown_root", "unknown_osi", "root_conflict",
                         "date", "side", "strike", "underlying", "malformed_osi"):
            chain = self._spx_chain("SPXW")
            option = chain["OptionChainResponse"]["OptionPair"][0]["Call"]
            if mutation == "unproven":
                option.update(symbol="SPXW")
                option.pop("optionRootSymbol")
                option.pop("osiKey")
            elif mutation == "unknown_root": option["optionRootSymbol"] = "QQQ"
            elif mutation == "unknown_osi": option["osiKey"] = "QQQ---270115C07400000"
            elif mutation == "root_conflict": option["optionRootSymbol"] = "SPX"
            elif mutation == "date": option["osiKey"] = "SPXW--270116C07400000"
            elif mutation == "side": option["osiKey"] = "SPXW--270115P07400000"
            elif mutation == "strike": option["osiKey"] = "SPXW--270115C07401000"
            elif mutation == "underlying": option["symbol"] = "QQQ"
            else: option["osiKey"] = "SPXW"
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                quality.parse_chain(chain, symbol="SPX", expiration="2027-01-15", dte=42, spot=7400, now=NOW)
        chain = self._spx_chain("SPXW")
        with self.assertRaisesRegex(ValueError, "underlying symbol mismatch"):
            quality.parse_chain(chain, symbol="SPY", expiration="2027-01-15", dte=42, spot=7400, now=NOW)

    def test_distinct_spx_roots_are_counted_once_each_without_an_arbitrary_flip_iv(self):
        chain = self._spx_chain("SPX", "SPXW")
        for option in chain["OptionChainResponse"]["OptionPair"][1].values():
            option["OptionGreeks"]["iv"] = .8
        original = copy.deepcopy(chain)
        contracts, report = quality.parse_chain(chain, symbol="SPX", expiration="2027-01-15",
                                                dte=42, spot=7400, now=NOW)
        self.assertEqual(len(contracts), 4)
        self.assertEqual(report["contractsUsed"], 4)
        self.assertEqual(report["callOpenInterest"], 24)
        self.assertEqual(report["putOpenInterest"], 24)
        self.assertEqual(report["optionRoots"], ["SPX", "SPXW"])
        self.assertTrue(report["profileIv"]["rootAmbiguous"])
        self.assertIsNone(report["profileIv"]["value"])
        self.assertEqual(quality.profile_iv_missing_sides(report), [])
        self.assertEqual(quality.apply_profile_iv_recovery(report, chain, symbol="SPX",
                         source="TARGETED_CHAIN", now=NOW), report)
        self.assertEqual(chain, original)
        profile = build_profile([dict(row, profile_iv=None) for row in contracts],
                                spot=7400, strike_grid=report["strikeGrid"])
        self.assertEqual(profile["status"], "INPUTS_MISSING")
        self.assertIsNone(profile["gammaFlip"])
        chain["OptionChainResponse"]["OptionPair"].reverse()
        reversed_contracts, reversed_report = quality.parse_chain(chain, symbol="SPX",
            expiration="2027-01-15", dte=42, spot=7400, now=NOW)
        self.assertEqual(report, reversed_report)
        self.assertCountEqual(contracts, reversed_contracts)

    def test_mixed_spx_roots_need_proof_and_weekly_iv_cannot_recover_without_exact_osi(self):
        chain = self._spx_chain("SPX", "SPXW")
        option = chain["OptionChainResponse"]["OptionPair"][0]["Call"]
        option.pop("optionRootSymbol")
        option.pop("osiKey")
        with self.assertRaisesRegex(ValueError, "explicit root or OSI"):
            quality.parse_chain(chain, symbol="SPX", expiration="2027-01-15", dte=42, spot=7400, now=NOW)
        chain = self._spx_chain("SPXW")
        for option in chain["OptionChainResponse"]["OptionPair"][0].values():
            option.pop("osiKey")
            option["OptionGreeks"]["iv"] = None
        _, report = quality.parse_chain(chain, symbol="SPX", expiration="2027-01-15", dte=42, spot=7400, now=NOW)
        self.assertEqual(quality.profile_iv_missing_sides(report), [])
        self.assertIsNone(report["profileIv"]["value"])

    def test_spx_duplicate_contracts_remain_fatal_with_or_without_osi_padding(self):
        for root in ("SPX", "SPXW"):
            chain = self._spx_chain(root, root)
            for option in chain["OptionChainResponse"]["OptionPair"][1].values():
                option["osiKey"] = option["osiKey"].replace("-", " ")
            with self.subTest(root=root), self.assertRaisesRegex(ValueError, "duplicate"):
                quality.parse_chain(chain, symbol="SPX", expiration="2027-01-15", dte=42, spot=7400, now=NOW)

    def test_exact_option_quotes_recover_reordered_sides_without_changing_exposure_inputs(self):
        contracts, report = missing_profile_report()
        original = copy.deepcopy(report)
        payload = option_iv_payload()
        payload["QuoteResponse"]["QuoteData"].reverse()
        recovered = quality.apply_profile_iv_recovery(report, payload, symbol="SPY", source="OPTION_QUOTE", now=NOW)
        self.assertEqual(quality.profile_iv_missing_sides(report), ["C", "P"])
        self.assertEqual(quality.profile_iv_missing_sides(recovered), [])
        self.assertAlmostEqual(recovered["profileIv"]["value"], .3)
        self.assertEqual(report, original)
        self.assertEqual({key: value for key, value in recovered.items() if key != "profileIv"},
                         {key: value for key, value in original.items() if key != "profileIv"})
        self.assertEqual([contract["iv"] for contract in contracts], [None, None])
        for cp, expected in (("C", .2), ("P", .4)):
            evidence = recovered["profileIv"]["recovery"][cp][0]
            self.assertTrue(evidence["accepted"])
            self.assertEqual(evidence["rawIv"], expected)
            self.assertEqual(evidence["asOf"], NOW.isoformat())
            self.assertEqual(evidence["field"], "Option.OptionGreeks.iv")

    def test_recovery_preserves_good_original_side_and_decimal_six_without_rescaling(self):
        _, report = missing_profile_report(.25, None)
        payload = option_iv_payload()
        payload["QuoteResponse"]["QuoteData"][0]["Option"]["optionGreeks"]["iv"] = 9
        payload["QuoteResponse"]["QuoteData"][1]["Option"]["optionGreeks"]["iv"] = 6.0
        recovered = quality.apply_profile_iv_recovery(report, payload, symbol="SPY", source="OPTION_QUOTE", now=NOW)
        self.assertEqual(quality.profile_iv_missing_sides(report), ["P"])
        self.assertEqual(recovered["profileIv"]["callIv"], .25)
        self.assertEqual(recovered["profileIv"]["putIv"], 6.0)
        self.assertEqual(set(recovered["profileIv"]["recovery"]), {"P"})
        empty = dict(report, contractsUsed=0)
        self.assertEqual(quality.profile_iv_missing_sides(empty), [])
        self.assertEqual(quality.apply_profile_iv_recovery(empty, payload, symbol="SPY", source="OPTION_QUOTE", now=NOW), empty)

    def test_exact_quote_rejects_wrong_or_ambiguous_identity_and_nonstandard_scope(self):
        changes = [("symbol", "QQQ"), ("securityType", "EQ"), ("expiryYear", 2026),
                   ("expiryMonth", 2), ("expiryDay", 16), ("strikePrice", 101), ("callPut", None)]
        for field, value in changes:
            payload = option_iv_payload()
            payload["QuoteResponse"]["QuoteData"][0]["Product"][field] = value
            _, report = missing_profile_report()
            recovered = quality.apply_profile_iv_recovery(report, payload, symbol="SPY", source="OPTION_QUOTE", now=NOW)
            with self.subTest(field=field):
                self.assertIsNone(recovered["profileIv"]["callIv"])
                self.assertEqual(recovered["profileIv"]["putIv"], .4)
        for field, value in (("adjustedFlag", True), ("optionCategory", "MINI"), ("optionMultiplier", 10), ("contractSize", 1)):
            payload = option_iv_payload()
            payload["QuoteResponse"]["QuoteData"][0]["Option"][field] = value
            _, report = missing_profile_report()
            recovered = quality.apply_profile_iv_recovery(report, payload, symbol="SPY", source="OPTION_QUOTE", now=NOW)
            with self.subTest(scope=field):
                self.assertIsNone(recovered["profileIv"]["callIv"])
                self.assertFalse(recovered["profileIv"]["recovery"]["C"][0]["accepted"])
        payload = option_iv_payload()
        payload["QuoteResponse"]["QuoteData"].append(copy.deepcopy(payload["QuoteResponse"]["QuoteData"][0]))
        _, report = missing_profile_report()
        recovered = quality.apply_profile_iv_recovery(report, payload, symbol="SPY", source="OPTION_QUOTE", now=NOW)
        self.assertIsNone(recovered["profileIv"]["callIv"])
        self.assertEqual(recovered["profileIv"]["putIv"], .4)
        for field, value in (("optionUnderlier", "QQQ"), ("optionType", "PUT"),
                             ("strikePrice", 101), ("expiryDay", 16), ("osiKey", "SPY---270115C00101000")):
            payload = option_iv_payload()
            payload["QuoteResponse"]["QuoteData"][0]["Option"][field] = value
            recovered = quality.apply_profile_iv_recovery(report, payload, symbol="SPY", source="OPTION_QUOTE", now=NOW)
            with self.subTest(optional_identity=field):
                self.assertIsNone(recovered["profileIv"]["callIv"])

    def test_missing_invalid_or_unsourced_quote_iv_stays_missing_with_serializable_attempt(self):
        cases = [("iv", value) for value in (None, 0, -1, True, float("nan"), float("inf"))]
        cases += [("dateTimeUTC", None), ("dateTimeUTC", int(NOW.timestamp()) + 61),
                  ("dateTimeUTC", int(NOW.timestamp()) * 1000), ("quoteStatus", None), ("quoteStatus", "INVALID")]
        for field, value in cases:
            payload = option_iv_payload()
            record = payload["QuoteResponse"]["QuoteData"][0]
            if field == "iv":
                record["Option"]["optionGreeks"]["iv"] = value
            else:
                record[field] = value
            _, report = missing_profile_report()
            recovered = quality.apply_profile_iv_recovery(report, payload, symbol="SPY", source="OPTION_QUOTE", now=NOW)
            with self.subTest(field=field, value=value):
                self.assertIsNone(recovered["profileIv"]["callIv"])
                self.assertFalse(recovered["profileIv"]["recovery"]["C"][0]["accepted"])
                json.dumps(recovered, allow_nan=False)
        payload = option_iv_payload()
        record = payload["QuoteResponse"]["QuoteData"][0]
        record["All"] = {"OptionGreeks": {"iv": .9}}
        record["Option"]["optionGreeks"].pop("iv")
        _, report = missing_profile_report()
        recovered = quality.apply_profile_iv_recovery(report, payload, symbol="SPY", source="OPTION_QUOTE", now=NOW)
        self.assertIsNone(recovered["profileIv"]["callIv"])
        for response_error in (False, True):
            payload = option_iv_payload()
            if response_error:
                payload["QuoteResponse"]["Messages"] = {"Message": [{"type": "ERROR", "description": "unavailable"}]}
            else:
                payload["QuoteResponse"]["QuoteData"][0]["errorMessage"] = "invalid quote"
            rejected = quality.apply_profile_iv_recovery(report, payload, symbol="SPY", source="OPTION_QUOTE", now=NOW)
            self.assertIsNone(rejected["profileIv"]["callIv"])

    def test_quote_failure_then_exact_targeted_chain_recovers_only_remaining_sides(self):
        _, report = missing_profile_report(.25, None)
        failed = quality.apply_profile_iv_recovery(report, None, symbol="SPY", source="OPTION_QUOTE", now=NOW, error="broker unavailable")
        target = chain_payload()
        pair = target["OptionChainResponse"]["OptionPair"][0]
        for side in ("Call", "Put"):
            pair[side].update(symbol="SPY", optionType=side.upper())
            pair[side].pop("openInterest")
            pair[side]["OptionGreeks"].pop("gamma")
        pair["Put"]["OptionGreeks"]["iv"] = .45
        recovered = quality.apply_profile_iv_recovery(failed, target, symbol="SPY", source="TARGETED_CHAIN", now=NOW)
        self.assertEqual(recovered["profileIv"]["callIv"], .25)
        self.assertEqual(recovered["profileIv"]["putIv"], .45)
        self.assertEqual([attempt["accepted"] for attempt in recovered["profileIv"]["recovery"]["P"]], [False, True])
        for mutation in ("wrong_expiry", "missing_expiry", "neighbor", "wrong_side", "missing_symbol"):
            changed = copy.deepcopy(target)
            option = changed["OptionChainResponse"]["OptionPair"][0]["Put"]
            if mutation == "wrong_expiry": changed["OptionChainResponse"]["SelectedED"]["day"] = 16
            elif mutation == "missing_expiry": changed["OptionChainResponse"].pop("SelectedED")
            elif mutation == "neighbor": option["strikePrice"] = 101
            elif mutation == "wrong_side": option["optionType"] = "CALL"
            else: option.pop("symbol")
            with self.subTest(mutation=mutation):
                rejected = quality.apply_profile_iv_recovery(failed, changed, symbol="SPY", source="TARGETED_CHAIN", now=NOW)
                self.assertIsNone(rejected["profileIv"]["putIv"])

    def test_recovery_osi_must_match_original_contract_even_with_padding_variation(self):
        chain = chain_payload()
        option = chain["OptionChainResponse"]["OptionPair"][0]["Call"]
        option["OptionGreeks"]["iv"] = None
        option["osiKey"] = "SPY---270115C00100000"
        _, report = quality.parse_chain(chain, symbol="SPY", expiration="2027-01-15", dte=42, spot=100, now=NOW)
        for osi, accepted in (("SPY   270115C00100000", True), ("SPY---270115C00101000", False), (None, False)):
            payload = option_iv_payload()
            payload["QuoteResponse"]["QuoteData"][0]["Option"]["osiKey"] = osi
            recovered = quality.apply_profile_iv_recovery(report, payload, symbol="SPY", source="OPTION_QUOTE", now=NOW)
            with self.subTest(osi=osi):
                self.assertEqual(recovered["profileIv"]["recovery"]["C"][0]["accepted"], accepted)

    def test_recovered_iv_source_age_skew_and_greek_flags_are_reassessed(self):
        contracts, report = missing_profile_report()
        payload = option_iv_payload()
        for record in payload["QuoteResponse"]["QuoteData"]:
            record.update(quoteStatus="CLOSING", dateTimeUTC=int((NOW - timedelta(days=2)).timestamp()))
            record["Option"]["optionGreeks"]["currentValue"] = False
        recovered = quality.apply_profile_iv_recovery(report, payload, symbol="SPY", source="OPTION_QUOTE", now=NOW)
        self.assertAlmostEqual(recovered["profileIv"]["value"], .3)
        q = quality.make_quality(quality.read_quote(quote_payload(), symbol="SPY", now=NOW), [recovered], contracts, now=NOW)
        self.assertEqual(q["status"], "UNVERIFIED")
        self.assertEqual(q["profileIvSourceSkewSeconds"], 2 * 86400)
        self.assertTrue(any("PROFILE_IV" in issue and "AGE_EXCEEDED" in issue for issue in q["issues"]))
        self.assertTrue(any("PROFILE_IV_SOURCE_SKEW_EXCEEDED" in issue for issue in q["issues"]))
        self.assertTrue(any("PROFILE_IV_GREEKS_CURRENT_UNVERIFIED" in issue for issue in q["issues"]))

    def test_export_rejects_recovery_evidence_tampering_and_preserves_current_gex(self):
        contracts, report = missing_profile_report()
        recovered = quality.apply_profile_iv_recovery(report, option_iv_payload(), symbol="SPY", source="OPTION_QUOTE", now=NOW)
        result = valid_result()
        q = quality.make_quality(quality.read_quote(quote_payload(), symbol="SPY", now=NOW), [recovered], contracts, now=NOW)
        q["wallSelection"] = result["dataQuality"]["wallSelection"]
        result["dataQuality"] = q
        self.assertEqual(quality.quality_error(result, now=NOW), "")
        q["gammaProfile"]["expiryInputs"] = [{"expiration": recovered["expiration"], "dte": recovered["dte"], **copy.deepcopy(recovered["profileIv"])}]
        self.assertEqual(quality.quality_error(result, now=NOW), "")
        wrong_profile = copy.deepcopy(result)
        wrong_profile["dataQuality"]["gammaProfile"]["expiryInputs"][0]["value"] = .9
        self.assertIn("expiry inputs", quality.quality_error(wrong_profile, now=NOW))
        for mutation in ("raw_iv", "identity", "endpoint", "future", "scope", "mean", "nearest", "overwrite_original", "accepted_as_text"):
            changed = copy.deepcopy(result)
            profile = changed["dataQuality"]["chains"][0]["profileIv"]
            evidence = profile["recovery"]["C"][0]
            if mutation == "raw_iv": evidence["rawIv"] = .9
            elif mutation == "identity": evidence["identity"]["strike"] = 101
            elif mutation == "endpoint": evidence["endpoint"] = "/wrong"
            elif mutation == "future": evidence["asOf"] = (NOW + timedelta(seconds=61)).isoformat()
            elif mutation == "scope": evidence["scope"]["adjustedFlag"] = True
            elif mutation == "mean": profile["value"] = .9
            elif mutation == "nearest": profile["strike"] = 101
            elif mutation == "overwrite_original": profile["chainIv"]["C"] = .1
            else: evidence["accepted"] = "true"
            with self.subTest(mutation=mutation):
                self.assertTrue(quality.quality_error(changed, now=NOW))
                self.assertEqual(changed["netCurrent"], result["netCurrent"])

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
