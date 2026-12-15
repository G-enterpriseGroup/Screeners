"""Independent financial/contract regressions for the earnings-calendar owner."""
from copy import deepcopy
from datetime import date, timedelta
import math
import unittest

from src.earnings_calendar import (
    bs_price, build_calendar, build_calendar_preview_payload, comparable_history,
    normalize_chain, review_fingerprint, scan_calendars, scenario_curve,
)


TODAY = date(2026, 12, 15)
EARNINGS = date(2026, 12, 22)
NEAR = date(2026, 12, 24)
FAR = date(2027, 1, 8)


def row(expiry, side="CALL", strike=100, bid=4, ask=4.2, **overrides):
    value = dict(expiry=expiry, call_put=side, strike=strike, bid=bid, ask=ask,
                 osi=f"ABC{expiry:%y%m%d}{side[0]}{round(strike*1000):08d}",
                 standard=True, multiplier=100, adjusted=False, underlying="ABC", root="ABC",
                 greeks=dict(iv=.4, delta=.5 if side == "CALL" else -.5, gamma=.03,
                             theta=-.1, vega=.2, rho=.03),
                 open_interest=100, volume=20, source="ETRADE", quote_type="REALTIME", quote_timestamp=1797343200)
    value.update(overrides)
    return value


def setup(double=False, **overrides):
    near = [row(NEAR)]
    far = [row(FAR, bid=5.2, ask=5.4, greeks=dict(iv=.35, delta=.55, gamma=.02, theta=-.06, vega=.3, rho=.05))]
    if double:
        near.append(row(NEAR, "PUT", 95, bid=2, ask=2.2))
        far.append(row(FAR, "PUT", 95, bid=3, ask=3.2))
    values = dict(symbol="ABC", spot=100, short_expiry=NEAR, long_expiry=FAR,
                  earnings_date=EARNINGS, near_rows=near, far_rows=far,
                  call_strike=100, put_strike=95 if double else None, today=TODAY)
    values.update(overrides)
    return build_calendar(**values)


class CalendarEconomicsTests(unittest.TestCase):
    def test_single_calendar_uses_long_minus_short_and_contract_scaling(self):
        value = setup(quantity=3, fee_per_contract=.65)
        self.assertAlmostEqual(value["spread_bid"],1)
        self.assertAlmostEqual(value["spread_mid"],1.2)
        self.assertAlmostEqual(value["spread_ask"],1.4)
        self.assertAlmostEqual(value["rv_pct"],1.2)
        self.assertAlmostEqual(value["premium_risk"],360)
        self.assertAlmostEqual(value["fees"],3.9)
        self.assertAlmostEqual(value["debit_risk"],363.9)
        self.assertAlmostEqual(value["net_greeks"]["delta"],15)
        self.assertAlmostEqual(value["net_greeks"]["gamma"],-3)
        self.assertAlmostEqual(value["net_greeks"]["theta"],12)
        self.assertAlmostEqual(value["net_greeks"]["vega"],30)

    def test_double_rv_is_full_four_leg_cost(self):
        value = setup(double=True)
        self.assertEqual(len(value["legs"]),4)
        self.assertEqual(value["strategy"],"double calendar")
        self.assertAlmostEqual(value["debit"],2.2)
        self.assertAlmostEqual(value["rv_pct"],2.2)
        self.assertEqual(value["expiry_gap_days"],15)

    def test_put_calendar_preserves_signed_negative_delta(self):
        near = row(NEAR,"PUT",delta=-.4)
        near["greeks"]["delta"] = -.4
        far = row(FAR,"PUT",bid=5,ask=5.2)
        far["greeks"]["delta"] = -.45
        value=setup(call_strike=None,put_strike=100,near_rows=[near],far_rows=[far])
        self.assertAlmostEqual(value["net_greeks"]["delta"],-5)

    def test_missing_greek_is_unknown(self):
        far=row(FAR,bid=5,ask=5.2)
        far["greeks"]["vega"]=None
        value=setup(far_rows=[far])
        self.assertIsNone(value["net_greeks"]["vega"])
        self.assertIsNotNone(value["net_greeks"]["delta"])

    def test_limit_changes_rv_and_risk_without_mutating_quotes(self):
        value=setup(limit_debit=1.1)
        self.assertAlmostEqual(value["rv_pct"],1.1)
        self.assertAlmostEqual(value["premium_risk"],110)
        self.assertAlmostEqual(value["spread_mid"],1.2)

    def test_invalid_economics_rejected(self):
        for overrides in (dict(spot=float("nan")),dict(quantity=True),dict(quantity=1.5),
                          dict(fee_per_contract=-1),dict(limit_debit=float("inf")),
                          dict(call_strike=float("nan")),dict(earnings_date=TODAY),
                          dict(short_expiry=EARNINGS-timedelta(days=1)),dict(long_expiry=NEAR),
                          dict(call_strike=None,put_strike=None)):
            with self.subTest(overrides=overrides),self.assertRaises(ValueError):
                setup(**overrides)

    def test_crossed_zero_and_missing_market_never_replaced_with_last(self):
        for overrides in (dict(bid=5,ask=4),dict(bid=0),dict(ask=None),dict(bid=float("nan"))):
            with self.subTest(overrides=overrides),self.assertRaises(ValueError):
                setup(near_rows=[row(NEAR,last=9,**overrides)])

    def test_unverified_nonstandard_mixed_root_and_duplicate_rejected(self):
        for overrides in (dict(multiplier=10),dict(standard=False),dict(adjusted=True),
                          dict(root="XYZ"),dict(underlying="XYZ"),dict(identity_valid=False),
                          dict(osi=f"XYZ{NEAR:%y%m%d}C00100000")):
            with self.subTest(overrides=overrides),self.assertRaises(ValueError):
                setup(near_rows=[row(NEAR,**overrides)])
        with self.assertRaises(ValueError):
            setup(near_rows=[row(NEAR),row(NEAR)])

    def test_no_positive_debit_is_rejected(self):
        with self.assertRaises(ValueError):
            setup(far_rows=[row(FAR,bid=1,ask=1.2)])

    def test_short_expiring_on_earnings_day_is_not_assumed_to_include_event(self):
        with self.assertRaisesRegex(ValueError,"after the earnings date"):
            setup(short_expiry=EARNINGS,near_rows=[row(EARNINGS)])


class ChainNormalizationTests(unittest.TestCase):
    def payload(self):
        source=dict(strikePrice=100,bid=4,ask=4.2,osiKey=f"ABC{NEAR:%y%m%d}C00100000",
                    optionRootSymbol="ABC",optionCategory="STANDARD",adjustedFlag=False,
                    optionMultiplier=100,openInterest=100,volume=12,
                    OptionGreeks=dict(iv=.5,delta=.3,gamma=.02,theta=-.1,vega=.15,rho=.01))
        return {"OptionChainResponse":{"quoteType":"REALTIME","timeStamp":1797343200000,"OptionPair":[{"Call":source}]}}

    def test_retains_exact_greeks_root_and_standard_terms(self):
        value=normalize_chain(self.payload(),NEAR,"ABC")[0]
        self.assertEqual(value["greeks"]["theta"],-.1)
        self.assertEqual(value["greeks"]["iv"],.5)
        self.assertEqual(value["multiplier"],100)
        self.assertTrue(value["standard"])
        self.assertTrue(value["identity_valid"])
        self.assertEqual(value["quote_timestamp"],1797343200)

    def test_timestamp_seconds_milliseconds_iso_and_unknown_status(self):
        for raw in (1797343200,1797343200000,"2026-12-15T14:00:00Z"):
            payload=self.payload();payload["OptionChainResponse"]["timeStamp"]=raw
            value=normalize_chain(payload,NEAR,"ABC")[0]
            self.assertEqual(value["quote_timestamp"],1797343200)
        payload=self.payload();payload["OptionChainResponse"]["timeStamp"]="2026-12-15T14:00:00"
        self.assertIsNone(normalize_chain(payload,NEAR,"ABC")[0]["quote_timestamp"])
        for status in ("","DELAYED","CLOSING","INDICATIVE"):
            candidate=setup(near_rows=[row(NEAR,quote_type=status)])
            self.assertFalse(candidate["order_eligible"])

    def test_false_string_flag_is_not_true(self):
        payload=self.payload()
        payload["OptionChainResponse"]["OptionPair"][0]["Call"]["adjustedFlag"]="false"
        self.assertTrue(normalize_chain(payload,NEAR,"ABC")[0]["standard"])

    def test_actual_etrade_dash_padding_is_not_part_of_root(self):
        payload=self.payload()
        payload["OptionChainResponse"]["OptionPair"][0]["Call"]["osiKey"]=f"ABC---{NEAR:%y%m%d}C00100000"
        normalized=normalize_chain(payload,NEAR,"ABC")[0]
        self.assertEqual(normalized["root"],"ABC")
        self.assertTrue(normalized["identity_valid"])
        value=setup(near_rows=[normalized])
        self.assertEqual(value["legs"][0]["root"],"ABC")

    def test_high_decimal_iv_is_not_guessed_to_be_percent(self):
        payload=self.payload();payload["OptionChainResponse"]["OptionPair"][0]["Call"]["OptionGreeks"]["iv"]=6
        self.assertEqual(normalize_chain(payload,NEAR,"ABC")[0]["greeks"]["iv"],6)

    def test_broker_noncurrent_greeks_are_preserved_but_not_modeled(self):
        payload=self.payload();payload["OptionChainResponse"]["OptionPair"][0]["Call"]["OptionGreeks"]["currentValue"]=False
        normalized=normalize_chain(payload,NEAR,"ABC")[0]
        self.assertEqual(normalized["greeks"]["iv"],.5)
        value=setup(near_rows=[normalized])
        self.assertTrue(all(greek is None for greek in value["net_greeks"].values()))
        with self.assertRaises(ValueError):scenario_curve(value,[100],valuation_date=TODAY)

    def test_missing_or_conflicting_metadata_is_not_invented(self):
        for key,value in (("adjustedFlag",True),("optionMultiplier",10),("optionRootSymbol","XYZ")):
            payload=self.payload();payload["OptionChainResponse"]["OptionPair"][0]["Call"][key]=value
            normalized=normalize_chain(payload,NEAR,"ABC")[0]
            self.assertFalse(normalized["identity_valid"] and normalized["standard"] and normalized["multiplier"]==100)
        payload=self.payload();del payload["OptionChainResponse"]["OptionPair"][0]["Call"]["adjustedFlag"]
        self.assertFalse(normalize_chain(payload,NEAR,"ABC")[0]["standard"])

    def test_duplicate_strike_evidence_cannot_join_a_random_greek(self):
        payload=self.payload();payload["OptionChainResponse"]["OptionPair"]*=2
        values=normalize_chain(payload,NEAR,"ABC")
        self.assertTrue(all(value["duplicate_identity"] and not value["identity_valid"] for value in values))

    def test_response_wrong_expiry_is_invalid(self):
        payload=self.payload();payload["OptionChainResponse"]["SelectedED"]=dict(year=2026,month=12,day=31)
        self.assertFalse(normalize_chain(payload,NEAR,"ABC")[0]["identity_valid"])

    def test_public_quotes_never_enable_live_orders(self):
        value=setup(near_rows=[row(NEAR,source="YFINANCE")])
        self.assertFalse(value["order_eligible"])
        with self.assertRaises(ValueError):
            build_calendar_preview_payload(value,quantity=1,limit_price=1.2,today=TODAY)


class CalendarOrderTests(unittest.TestCase):
    def test_atomic_two_and_four_leg_opening_requests(self):
        for double in (False,True):
            candidate=setup(double=double)
            payload=build_calendar_preview_payload(candidate,quantity=2,limit_price=1.25,today=TODAY)
            request=payload["PreviewOrderRequest"];order=request["Order"][0]
            self.assertEqual(request["orderType"],"SPREADS")
            self.assertEqual(order["priceType"],"NET_DEBIT")
            self.assertEqual(order["limitPrice"],1.25)
            self.assertEqual(len(order["Instrument"]),4 if double else 2)
            self.assertEqual({leg["quantity"] for leg in order["Instrument"]},{2})
            self.assertEqual([leg["orderAction"] for leg in order["Instrument"]],["SELL_OPEN","BUY_OPEN"]*(2 if double else 1))

    def test_close_reverses_exact_legs_as_net_credit(self):
        payload=build_calendar_preview_payload(setup(),quantity=1,limit_price=1.5,closing=True,today=EARNINGS)
        order=payload["PreviewOrderRequest"]["Order"][0]
        self.assertEqual(order["priceType"],"NET_CREDIT")
        self.assertEqual([leg["orderAction"] for leg in order["Instrument"]],["BUY_CLOSE","SELL_CLOSE"])

    def test_no_new_entry_on_earnings_day(self):
        with self.assertRaises(ValueError):
            build_calendar_preview_payload(setup(),quantity=1,limit_price=1.2,today=EARNINGS)

    def test_preview_rejects_short_expiry_equal_to_changed_earnings_date(self):
        candidate=setup()
        candidate["earnings_date"]=NEAR
        with self.assertRaisesRegex(ValueError,"after the earnings date"):
            build_calendar_preview_payload(candidate,quantity=1,limit_price=1.2,today=TODAY)

    def test_order_validates_again_if_candidate_was_tampered(self):
        for change in (lambda x:x["legs"][0].update(action="BUY_OPEN"),
                       lambda x:x["legs"][0].update(strike=95),
                       lambda x:x["legs"][0].update(multiplier=10),
                       lambda x:x["legs"][0].update(quote_type="CLOSING"),
                       lambda x:x["legs"][0].update(source="YFINANCE"),
                       lambda x:x["legs"].append(x["legs"][0]),
                       lambda x:x.update(earnings_date=None)):
            candidate=setup();change(candidate)
            with self.assertRaises(ValueError):
                build_calendar_preview_payload(candidate,quantity=1,limit_price=1.2,today=TODAY)

    def test_fractional_quantity_and_subcent_limit_rejected(self):
        for quantity,price in ((True,1),(1.5,1),(1,float("inf")),(1,1.234),(1,0)):
            with self.subTest(quantity=quantity,price=price),self.assertRaises(ValueError):
                build_calendar_preview_payload(setup(),quantity=quantity,limit_price=price,today=TODAY)

    def test_review_identity_changes_with_every_financial_edit(self):
        candidate=setup()
        args=dict(quantity=1,limit_price=1.2,order_term="GOOD_FOR_DAY",account_keys=["a","b"])
        original=review_fingerprint(candidate,**args)
        self.assertEqual(original,review_fingerprint(candidate,**{**args,"account_keys":["b","a"]}))
        for changes in (dict(quantity=2),dict(limit_price=1.21),dict(account_keys=["a"]),dict(closing=True),dict(order_term="GOOD_UNTIL_CANCEL")):
            self.assertNotEqual(original,review_fingerprint(candidate,**{**args,**changes}))
        candidate["earnings_date"]+=timedelta(days=1)
        self.assertNotEqual(original,review_fingerprint(candidate,**args))


class ScenarioTests(unittest.TestCase):
    def test_bs_known_atm_value_and_put_call_parity(self):
        call=bs_price(100,100,1,.2,"CALL",.05)
        put=bs_price(100,100,1,.2,"PUT",.05)
        self.assertAlmostEqual(call,10.45058357,places=7)
        self.assertAlmostEqual(call-put,100-100*math.exp(-.05),places=9)

    def test_same_date_model_is_anchored_to_observed_debit(self):
        points=scenario_curve(setup(),[100],valuation_date=TODAY,quantity=2,fee_total=2.6)
        self.assertAlmostEqual(points[0]["modeled_value"],1.2)
        self.assertAlmostEqual(points[0]["pnl"],-2.6)
        self.assertIn("no earnings jump",points[0]["model"])

    def test_near_and_far_iv_shifts_have_opposite_signs(self):
        candidate=setup()
        near=scenario_curve(candidate,[100],valuation_date=TODAY,near_iv_shift=.05)[0]
        far=scenario_curve(candidate,[100],valuation_date=TODAY,far_iv_shift=.05)[0]
        self.assertLess(near["pnl"],0)
        self.assertGreater(far["pnl"],0)

    def test_scenarios_do_not_mutate_candidate_and_are_quantity_scaled(self):
        candidate=setup();before=deepcopy(candidate)
        one=scenario_curve(candidate,[95,100,105],valuation_date=TODAY+timedelta(days=3))
        two=scenario_curve(candidate,[95,100,105],valuation_date=TODAY+timedelta(days=3),quantity=2)
        self.assertEqual(candidate,before)
        for a,b in zip(one,two):self.assertAlmostEqual(a["pnl"]*2,b["pnl"])

    def test_missing_iv_invalid_shift_and_postexpiry_are_blocked(self):
        for kwargs in (dict(valuation_date=FAR),dict(valuation_date=TODAY,near_iv_shift=-1)):
            with self.assertRaises(ValueError):scenario_curve(setup(),[100],**kwargs)
        candidate=setup();candidate["legs"][0]["greeks"]["iv"]=None
        with self.assertRaises(ValueError):scenario_curve(candidate,[100],valuation_date=TODAY)

    def test_calibrated_model_cannot_create_negative_liquidation_value(self):
        candidate=setup(limit_debit=.01)
        values=scenario_curve(candidate,[.01,20,100,500,10000],valuation_date=NEAR,near_iv_shift=.5,far_iv_shift=-.3)
        self.assertTrue(all(value["modeled_value"]>=0 for value in values))
        self.assertTrue(all(value["pnl"]>=-1-1e-8 for value in values))


class CalendarScannerTests(unittest.TestCase):
    def scan(self, **overrides):
        values = dict(symbol="ABC", spot=100, short_expiry=NEAR, long_expiry=FAR,
                      earnings_date=EARNINGS, today=TODAY,
                      near_rows=[row(NEAR, side, strike) for side in ("CALL", "PUT") for strike in (95,100,105)],
                      far_rows=[row(FAR, side, strike, bid=5,ask=5.2) for side in ("CALL", "PUT") for strike in (95,100,105)])
        values.update(overrides)
        return scan_calendars(**values)

    def test_scans_both_call_and_put_strikes_and_orders_by_distance_not_return(self):
        result=self.scan()
        self.assertEqual(result["checked_by_type"],{"CALL":3,"PUT":3})
        self.assertEqual(len(result["candidates"]),6)
        self.assertEqual([(value["call_put"],value["strike"]) for value in result["candidates"]],
                         [("CALL",100),("PUT",100),("CALL",95),("CALL",105),("PUT",95),("PUT",105)])
        self.assertEqual(result["rejected"],[])
        for candidate in result["candidates"]:
            self.assertEqual(len(candidate["legs"]),2)
            self.assertAlmostEqual(candidate["spread_mid"],1)
            self.assertAlmostEqual(candidate["width_pct"],40)
            self.assertEqual({leg["call_put"] for leg in candidate["legs"]},{candidate["call_put"]})

    def test_puts_only_market_is_scanned_even_without_calls(self):
        result=self.scan(near_rows=[row(NEAR,"PUT")],far_rows=[row(FAR,"PUT",bid=5,ask=5.2)])
        self.assertEqual(result["checked_by_type"],{"CALL":0,"PUT":1})
        self.assertEqual([value["call_put"] for value in result["candidates"]],["PUT"])
        self.assertTrue(any(value["type"]=="CALL" and "No CALL" in value["reason"] for value in result["rejected"]))

    def test_missing_oi_is_rejected_when_required_but_not_invented_when_disabled(self):
        kwargs=dict(near_rows=[row(NEAR,open_interest=None)],far_rows=[row(FAR,bid=5,ask=5.2)])
        rejected=self.scan(**kwargs)
        self.assertEqual(rejected["candidates"],[])
        self.assertTrue(any("Open interest is missing" in value["reason"] for value in rejected["rejected"]))
        permitted=self.scan(**kwargs,min_open_interest=0)
        self.assertEqual(len(permitted["candidates"]),1)
        self.assertIsNone(permitted["candidates"][0]["min_open_interest"])
        self.assertIsNone(kwargs["near_rows"][0]["open_interest"])

    def test_crossed_call_does_not_hide_valid_put_calendar(self):
        result=self.scan(near_rows=[row(NEAR,bid=5,ask=4),row(NEAR,"PUT")],
                         far_rows=[row(FAR,bid=6,ask=6.2),row(FAR,"PUT",bid=5,ask=5.2)])
        self.assertEqual(result["checked_by_type"],{"CALL":1,"PUT":1})
        self.assertEqual([value["call_put"] for value in result["candidates"]],["PUT"])
        self.assertTrue(any(value["type"]=="CALL" and "noncrossed" in value["reason"] for value in result["rejected"]))

    def test_unmatched_or_duplicate_contracts_are_visible_rejections(self):
        missing=self.scan(near_rows=[row(NEAR)],far_rows=[row(FAR,strike=105,bid=5,ask=5.2)])
        self.assertEqual(missing["checked_by_type"],{"CALL":2,"PUT":0})
        self.assertEqual(missing["candidates"],[])
        self.assertEqual(len([r for r in missing["rejected"] if r["type"]=="CALL"]),2)
        duplicate=self.scan(near_rows=[row(NEAR),row(NEAR)],far_rows=[row(FAR,bid=5,ask=5.2)])
        self.assertTrue(any("exactly one CALL" in value["reason"] for value in duplicate["rejected"]))

    def test_exact_expiration_and_event_order_are_enforced_per_candidate(self):
        wrong=self.scan(near_rows=[row(NEAR+timedelta(days=1))],far_rows=[row(FAR,bid=5,ask=5.2)])
        self.assertEqual(wrong["candidates"],[])
        self.assertTrue(any("selected expiration" in value["reason"] for value in wrong["rejected"]))
        for changes in (dict(earnings_date=NEAR),dict(short_expiry=FAR),dict(earnings_date="invalid")):
            result=self.scan(**changes)
            self.assertEqual(result["candidates"],[])
            self.assertTrue(all("after the earnings date" in value["reason"] for value in result["rejected"]))

    def test_bad_identity_is_rejected_without_promoting_other_side_or_source(self):
        result=self.scan(near_rows=[row(NEAR,osi=f"XYZ{NEAR:%y%m%d}C00100000")],far_rows=[row(FAR,bid=5,ask=5.2)])
        self.assertEqual(result["candidates"],[])
        self.assertTrue(any("identity/root" in value["reason"] for value in result["rejected"]))
        public=self.scan(near_rows=[row(NEAR,source="YFINANCE",quote_type="")],far_rows=[row(FAR,bid=5,ask=5.2)])
        self.assertEqual(len(public["candidates"]),1)
        self.assertFalse(public["candidates"][0]["order_eligible"])

    def test_limits_are_inclusive_and_outside_values_are_explained(self):
        boundary=self.scan(max_distance_pct=5,min_open_interest=100,max_width_pct=40,max_debit_dollars=100)
        self.assertEqual(len(boundary["candidates"]),6)
        for changes,reason in ((dict(max_distance_pct=4.9),"Strike distance"),
                               (dict(min_open_interest=101),"Open interest"),
                               (dict(max_width_pct=39.9),"bid/ask width"),
                               (dict(max_debit_dollars=99.9),"dollar cap")):
            result=self.scan(**changes)
            self.assertTrue(any(reason in value["reason"] for value in result["rejected"]),result)
        self.assertEqual(len(self.scan(max_distance_pct=0)["candidates"]),2)

    def test_missing_greeks_stay_unknown_and_inputs_are_unchanged(self):
        near=[row(NEAR,"CALL"),row(NEAR,"PUT")]
        far=[row(FAR,"CALL",bid=5,ask=5.2),row(FAR,"PUT",bid=5,ask=5.2)]
        near[0]["greeks"]["delta"]=None
        before=deepcopy((near,far))
        result=self.scan(near_rows=near,far_rows=far)
        self.assertEqual((near,far),before)
        call=next(value for value in result["candidates"] if value["call_put"]=="CALL")
        self.assertIsNone(call["net_greeks"]["delta"])
        self.assertTrue(any("missing" in warning.lower() for warning in call["warnings"]))

    def test_malformed_rows_and_invalid_limits_fail_visibly(self):
        result=self.scan(near_rows=[None,{"call_put":"PUT","strike":float("nan")}],far_rows=[])
        self.assertEqual(result["candidates"],[])
        self.assertTrue(any("Invalid contract row" in value["reason"] for value in result["rejected"]))
        self.assertTrue(any("positive finite strike" in value["reason"] for value in result["rejected"]))
        for changes in (dict(spot=0),dict(max_distance_pct=-1),dict(min_open_interest=float("nan")),
                        dict(max_width_pct=float("inf")),dict(max_debit_dollars=0)):
            with self.subTest(changes=changes),self.assertRaises(ValueError):self.scan(**changes)


class ComparableHistoryTests(unittest.TestCase):
    def test_exact_ticker_strategy_and_gap_no_inference(self):
        history=[dict(tickers=["ABC"],strategy="call calendar",pl_pct=20,rv_pct=.5,expiry_gap_days=7),
                 dict(tickers=["ABC"],strategy="call calendar",pl_pct=-10),
                 dict(tickers=["ABCD"],strategy="call calendar",pl_pct=100,expiry_gap_days=7)]
        comparable=comparable_history(history,"ABC",strategy="call calendar",expiry_gap_days=7)
        self.assertEqual(comparable["count"],1)
        self.assertEqual(comparable["average_pl_pct"],20)
        self.assertEqual(comparable["median_rv_pct"],.5)
        self.assertTrue(comparable["small_sample"])
        general=comparable_history(history,"ABC")
        self.assertEqual(general["count"],2)
        self.assertEqual(general["average_pl_pct"],5)
        self.assertEqual(general["win_rate_pct"],50)

    def test_missing_return_and_rv_are_not_zero(self):
        value=comparable_history([dict(tickers=["ABC"],strategy="calendar",pl_pct=None)],"ABC")
        self.assertIsNone(value["average_pl_pct"])
        self.assertIsNone(value["median_rv_pct"])
        self.assertEqual(value["excluded_returns"],1)


if __name__ == "__main__":
    unittest.main()
