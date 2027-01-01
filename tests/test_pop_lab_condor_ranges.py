"""Complete scalar-oracle checks for correlated condor range proofs."""
import math
import random
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src import pop_lab_scan as scan
from src.pop_lab_condor_ranges import CondorRangeBounds
from src.pop_lab_jobs import _pack
from tests import test_pop_lab_scan as fixtures

VALUATION, quote = fixtures.VALUATION, fixtures.quote


class CondorRangeTests(unittest.TestCase):
    settings = fixtures.PopLabCondorBoundsTests.settings
    rows = fixtures.PopLabCondorBoundsTests.rows

    def unit(self, puts, calls, priority=()):
        return dict(puts=puts, calls=calls, otm_puts=puts, otm_calls=calls,
                    family="condor", name="Iron condor", priority=priority,
                    priority_excluded=tuple(sorted(priority)))

    def assert_ranges(self, unit, settings, prioritized):
        total = (len(unit["otm_puts"])*(len(unit["otm_puts"])-1)//2
                 *len(unit["otm_calls"])*(len(unit["otm_calls"])-1)//2)
        bounds = CondorRangeBounds(unit, settings)
        ordinal = 0
        while ordinal < total:
            count, rr, premium = bounds.take(unit, ordinal, min(73, total-ordinal), prioritized) if bounds.enabled else (0, 0, 0)
            if count:
                self.assertGreater(count, 0); self.assertLessEqual(count, min(73, total-ordinal))
                actual = {"Reward/risk below selected minimum": 0,
                          "Selected premium does not match the strategy debit/credit structure": 0}
                for offset in range(count):
                    spec = scan._deep_spec(unit, ordinal+offset, prioritized=prioritized)
                    self.assertIsNotNone(spec)
                    reason = scan._deep_prefilter("Iron condor", *spec, settings, validated_legs=True)
                    self.assertIn(reason, actual)
                    actual[reason] += 1
                self.assertEqual((rr, premium), tuple(actual.values()))
                ordinal += count
            else:
                ordinal += 1

    def test_complete_small_cartesian_random_asymmetric_irregular_domains(self):
        rng = random.Random(20310101)
        for case in range(100):
            magnitude = 10**rng.uniform(-9, 85)
            puts, calls = [], []
            for kind, target, start in (("PUT", puts, .5), ("CALL", calls, 1.1)):
                strikes = sorted(rng.sample(range(1, 100), rng.randrange(2, 8)))
                for value in strikes:
                    strike = magnitude*(start+value/1000)
                    bid = magnitude*rng.uniform(0, .2)
                    target.append(quote(kind, float(strike), float(bid), float(bid+magnitude*.0001)))
            settings = self.settings(min_rr=rng.choice([.001, .1, .5, 2., 10., 1e8]),
                fee_per_contract=rng.choice([0., .65, magnitude*.0001]),
                slippage_per_contract=rng.choice([0., magnitude*.00001]))
            total = len(puts)*(len(puts)-1)//2*len(calls)*(len(calls)-1)//2
            priority = tuple(rng.sample(range(total), min(7, total)))
            for prioritized in (False, True):
                with self.subTest(case=case, prioritized=prioritized):
                    self.assert_ranges(self.unit(puts, calls, priority), settings, prioritized)

    def test_linear_whole_product_keeps_priority_holes_and_atm_structure(self):
        for spot in (100., 100.5):
            rows = self.rows(21, "linear")
            units, *_ = scan._deep_units(rows, spot, VALUATION, self.settings())
            self.assertTrue(CondorRangeBounds(units[0], self.settings()).whole_rr)
            for prioritized in (False, True):
                self.assert_ranges(units[0], self.settings(), prioritized)

    def test_correlated_node_adds_a_scalar_verified_proof(self):
        settings = self.settings()
        unit = scan._deep_units(self.rows(61, "linear"), 100.5, VALUATION, settings)[0][0]
        old, new = scan._CondorBounds(unit, settings), CondorRangeBounds(unit, settings)
        long, short = new.puts[:2]
        put = (long, short, scan._condor_subtract((short.strike,)*2, (long.strike,)*2))
        for short_index in range(len(new.calls)-1):
            for low, high in new.quote_nodes:
                if low <= short_index:
                    continue
                if (old._reason(put, old._call_range(short_index, low, high)) is None
                        and new._reason(put, new._call_range(short_index, low, high)) == "Reward/risk below selected minimum"):
                    for index in range(low, high):
                        self.assertEqual(scan._deep_prefilter("Iron condor",
                            (long, short, new.calls[short_index], new.calls[index]),
                            ("BUY", "SELL", "SELL", "BUY"), (1, 1, 1, 1), settings, validated_legs=True),
                            "Reward/risk below selected minimum")
                    return
        self.fail("No additional correlated-node proof was exercised")

    def test_complete_ordered_candidate_pages_and_payloads_remain_identical(self):
        for shape, strategy in (("linear", "Iron condor"), ("flat", "Iron condor"),
                                ("curved", "Iron condor"), ("curved", "Automatic")):
            for version in (1, 2):
                rows, settings = self.rows(15, shape), self.settings(strategy=strategy)
                def complete(factory):
                    scan._cached_page.cache_clear()
                    with patch.object(scan, "_CondorBounds", factory):
                        cursor, pages = None, []
                        if version == 1:
                            first = scan.scan_page("XSP", 100., rows, VALUATION, settings, max_attempts=1)
                            cursor = {**first.next_cursor, "version": 1,
                                      "positions": [0]*len(first.next_cursor["positions"]), "next": 0}
                        while True:
                            page = scan.scan_page("XSP", 100., rows, VALUATION, settings, cursor=cursor, max_attempts=83)
                            pages.append(page)
                            if page.complete: return pages
                            cursor = page.next_cursor
                expected = complete(lambda *_: SimpleNamespace(enabled=False))
                actual = complete(CondorRangeBounds)
                self.assertEqual(actual, expected)
                self.assertEqual([_pack(c) for page in actual for c in page.candidates],
                                 [_pack(c) for page in expected for c in page.candidates])

    def test_boundary_invalid_risk_and_compensated_cancellation_do_not_skip(self):
        for minimum in (1e-10, .001, .1, .5, 2., 10., 1e8):
            for direction in (-math.inf, math.inf):
                credit = minimum/(1+minimum)
                for _ in range(12):
                    credit = math.nextafter(credit, direction)
                    puts = (quote("PUT", 100., 0., .001), quote("PUT", 101., .001+credit/2, .011+credit/2))
                    calls = (quote("CALL", 102., .001+credit/2, .011+credit/2), quote("CALL", 103., 0., .001))
                    unit, settings = self.unit(puts, calls), self.settings(min_rr=minimum, fee_per_contract=0)
                    self.assertEqual(CondorRangeBounds(unit, settings).take(unit, 0, 1, False), (0, 0, 0))
        for credit in (.5, .7, 1., 1e16):
            puts = (quote("PUT", 100., .0001, 1e16 if credit == 1e16 else .001),
                    quote("PUT", 101., credit, max(credit, credit+.01)))
            calls = (quote("CALL", 102., credit, max(credit, credit+.01)), quote("CALL", 103., 0., .001))
            self.assert_ranges(self.unit(puts, calls), self.settings(fee_per_contract=0), False)
        for last_ask in (0., .0001):
            puts = (quote("PUT", 100., .0001, 1e16), quote("PUT", 101., 1., 1.01))
            calls = (quote("CALL", 102., 1e16, 1e16), quote("CALL", 103., 0., last_ask))
            unit, settings = self.unit(puts, calls), self.settings(fee_per_contract=0)
            self.assertEqual(CondorRangeBounds(unit, settings).take(unit, 0, 1, False), (0, 0, 0))

    def test_fee_slippage_and_ratio_edges_match_the_original_scalar_reason(self):
        for scale in (1e-12, 1e-5, 1., 1e12, 1e80):
            for minimum in (.001, .5, 2., 10., 1e8):
                settings = self.settings(min_rr=minimum, fee_per_contract=scale*.065,
                                         slippage_per_contract=scale*.01)
                cost = (8*settings["fee_per_contract"]+4*settings["slippage_per_contract"])/100
                for direction in (-math.inf, math.inf):
                    credit = minimum/(1+minimum)*scale+cost
                    for _ in range(4):
                        credit = math.nextafter(credit, direction)
                        long_ask = .01*scale
                        short_bid = long_ask+credit/2
                        puts = (quote("PUT", 10*scale, 0., long_ask),
                                quote("PUT", 11*scale, short_bid, short_bid+.03*scale))
                        calls = (quote("CALL", 12*scale, short_bid, short_bid+.03*scale),
                                 quote("CALL", 13*scale, 0., long_ask))
                        self.assert_ranges(self.unit(puts, calls), settings, False)

    def test_huge_rejected_product_counts_without_cartesian_decode(self):
        puts = tuple(quote("PUT", float(i+1), float(1+.1*i), float(1+.1*i+.03)) for i in range(1000))
        calls = tuple(quote("CALL", float(1002+i), float(200-.1*i), float(200-.1*i+.03)) for i in range(1000))
        unit, settings = self.unit(puts, calls), self.settings()
        bounds = CondorRangeBounds(unit, settings)
        self.assertTrue(bounds.whole_rr)
        self.assertLess(len(bounds.adjusted_nodes)+len(bounds.group_nodes)+len(bounds.quote_nodes), 7*len(calls))
        total = (1000*999//2)**2
        with patch("src.pop_lab_condor_ranges._pair_at", side_effect=AssertionError("Cartesian decode")):
            self.assertEqual(bounds.take(unit, 0, total, False), (total, total, 0))

    def test_unsupported_cases_retain_original_bounds(self):
        units, *_ = scan._deep_units(self.rows(15, "linear"), 100., VALUATION, self.settings())
        unit = units[0]
        for changed in ({"pricing": "Midpoint"}, {"max_risk_enabled": True}, {"min_rr": 0.},
                        {"filter_policy_version": 1}, {"min_rr_enabled": False}, {"slippage_per_contract": math.nan}):
            settings = self.settings(**changed)
            old, new = scan._CondorBounds(unit, settings), CondorRangeBounds(unit, settings)
            self.assertEqual(old.enabled, new.enabled)
            self.assertFalse(new.correlated)
            if old.enabled:
                self.assertEqual(old.take(unit, 100, 73, True), new.take(unit, 100, 73, True))

    def test_concurrent_cursors_do_not_mutate_shared_range_metadata(self):
        from concurrent.futures import ThreadPoolExecutor
        settings = self.settings()
        unit = scan._deep_units(self.rows(61, "linear"), 100., VALUATION, settings)[0][0]
        bounds = CondorRangeBounds(unit, settings)
        metadata = (dict(bounds.quote_nodes), dict(bounds.group_nodes), dict(bounds.adjusted_nodes))
        inputs = [(unit, position, 10000, True) for position in (96, 145, 514, 1043, 5107)]
        expected = [bounds.take(*args) for args in inputs]
        with ThreadPoolExecutor(max_workers=4) as executor:
            for _ in range(4):
                self.assertEqual(list(executor.map(lambda args: bounds.take(*args), inputs)), expected)
        self.assertEqual((bounds.quote_nodes, bounds.group_nodes, bounds.adjusted_nodes), metadata)


if __name__ == "__main__":
    unittest.main()
