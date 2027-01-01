"""Complete-work parity for separate model and structural scan quanta."""
from collections import Counter
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from src import pop_lab_scan as scalar
from src.pop_lab_jobs import _encode
from src.pop_lab_scan_batch import scan_page_batch
from tests.test_pop_lab_scan import PopLabScanTests, PopLabCondorBoundsTests, VALUATION


class BatchScanTests(unittest.TestCase):
    def setUp(self):
        scalar._cached_page.cache_clear()

    @staticmethod
    def json(candidate):
        return json.dumps(_encode(candidate), separators=(",", ":"), allow_nan=False)

    def collect(self, function, rows, settings, *, quantum=97, models=2000, cursor=None):
        pages = []
        for _ in range(20000):
            kwargs = dict(cursor=cursor, max_attempts=quantum)
            if function is scan_page_batch:
                kwargs.update(max_evaluated=models, seconds=100)
            page = function("XSP", 100., rows, VALUATION, settings, **kwargs)
            pages.append(page)
            if page.complete:
                return pages
            cursor = page.next_cursor
        self.fail("finite fixture did not complete")

    def oracle(self, pages):
        rejected, contracts = Counter(), Counter()
        for page in pages:
            rejected.update(dict(page.rejection_counts))
            contracts.update(dict(page.contract_rejection_counts))
        return (tuple(self.json(c) for p in pages for c in p.candidates),
                tuple(sum(getattr(p, name) for p in pages) for name in ("attempted", "prefiltered", "evaluated")),
                rejected, contracts, pages[-1].next_cursor, pages[-1].complete)

    def test_same_structural_boundaries_match_complete_pages(self):
        fixture = PopLabCondorBoundsTests()
        for shape, count in (("curved", 11), ("linear", 15), ("flat", 21)):
            for strategy in ("Automatic", "Iron condor"):
                with self.subTest(shape=shape, strategy=strategy):
                    rows, settings = fixture.rows(count, shape), fixture.settings(strategy=strategy)
                    expected = self.collect(scalar.scan_page, rows, settings)
                    actual = self.collect(scan_page_batch, rows, settings)
                    self.assertEqual(actual, expected)
                    self.assertEqual(self.oracle(actual), self.oracle(expected))

    def test_different_model_quanta_keep_every_result_and_rejection(self):
        fixture = PopLabScanTests()
        rows, settings = fixture._deep_rows(13), fixture._deep_settings(strategy="Automatic")
        baseline = self.collect(scalar.scan_page, rows, settings, quantum=31)
        for models in (1, 7, 64):
            with self.subTest(models=models):
                actual = self.collect(scan_page_batch, rows, settings, quantum=1 << 63, models=models)
                self.assertEqual(self.oracle(actual), self.oracle(baseline))
                self.assertTrue(all(page.evaluated <= models for page in actual))

    def test_old_cursor_resumes_without_repeating_or_losing_work(self):
        fixture = PopLabCondorBoundsTests()
        rows, settings = fixture.rows(15), fixture.settings(strategy="Automatic")
        for version in (1, 2):
            first = scalar.scan_page("XSP", 100., rows, VALUATION, settings, max_attempts=1)
            cursor = {**first.next_cursor, "version": version, "positions": [0]*len(first.next_cursor["positions"]), "next": 0}
            prefix = scalar.scan_page("XSP", 100., rows, VALUATION, settings, cursor=cursor, max_attempts=37)
            expected = [prefix, *self.collect(scalar.scan_page, rows, settings, quantum=37, cursor=prefix.next_cursor)]
            actual = [prefix, *self.collect(scan_page_batch, rows, settings, quantum=1 << 63, models=17, cursor=prefix.next_cursor)]
            self.assertEqual(self.oracle(actual), self.oracle(expected))

    def test_all_rejected_large_product_counts_without_visiting_every_slot(self):
        fixture = PopLabCondorBoundsTests()
        rows = tuple(replace(row, strike=row.strike+1000) for row in fixture.rows(241, "flat"))
        settings = fixture.settings()
        units, _, _, _ = scalar._deep_units(rows, 1100.1, VALUATION, settings)
        expected = sum(unit["count"] for unit in units)
        with patch.object(scalar, "_deep_prefilter", wraps=scalar._deep_prefilter) as prefilter:
            page = scan_page_batch("XSP", 1100.1, rows, VALUATION, settings,
                max_attempts=1 << 63, max_evaluated=7, seconds=100)
        self.assertGreater(expected, 50_000_000)
        self.assertTrue(page.complete)
        self.assertEqual((page.attempted, page.prefiltered, page.evaluated), (expected, expected, 0))
        self.assertFalse(page.candidates)
        self.assertEqual(sum(dict(page.rejection_counts).values()), expected)
        self.assertLess(prefilter.call_count, 1000)

    def test_cooperative_time_yield_keeps_a_resumable_cursor(self):
        fixture = PopLabScanTests()
        rows, settings = fixture._deep_rows(15), fixture._deep_settings(strategy="Automatic")
        with patch("src.pop_lab_scan_batch.time.monotonic", side_effect=lambda: 10.):
            first = scan_page_batch("XSP",100.,rows,VALUATION,settings,max_attempts=32,max_evaluated=2000,seconds=1)
        clock = iter((0., 2.))
        with patch("src.pop_lab_scan_batch.time.monotonic", side_effect=lambda: next(clock)):
            timed = scan_page_batch("XSP",100.,rows,VALUATION,settings,max_attempts=1 << 63,max_evaluated=2000,seconds=1)
        self.assertEqual(timed, first)
        self.assertFalse(timed.complete)
        expected = [first, *self.collect(scalar.scan_page, rows, settings, cursor=first.next_cursor)]
        actual = [timed, *self.collect(scan_page_batch, rows, settings, cursor=timed.next_cursor, quantum=1 << 63,models=100)]
        self.assertEqual(self.oracle(actual), self.oracle(expected))

    def test_invalid_inputs_and_changed_source_reject_original_cursors(self):
        fixture = PopLabScanTests()
        rows, settings = fixture._deep_rows(11), fixture._deep_settings(strategy="Automatic")
        for changes in ({"max_evaluated":0}, {"max_evaluated":True}, {"max_attempts":0},
                        {"seconds":0}, {"seconds":float("inf")}, {"seconds":True}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                scan_page_batch("XSP",100.,rows,VALUATION,settings,**changes)
        page = scan_page_batch("XSP",100.,rows,VALUATION,settings,max_attempts=1)
        changed = (replace(rows[0],bid=rows[0].bid+.001), *rows[1:])
        with self.assertRaisesRegex(ValueError,"cursor does not match"):
            scan_page_batch("XSP",100.,changed,VALUATION,settings,cursor=page.next_cursor)


if __name__ == "__main__":
    unittest.main()
