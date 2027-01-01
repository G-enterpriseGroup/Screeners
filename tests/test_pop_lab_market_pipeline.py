"""Bounded market overlap retains pacing, exact receipts and read boundaries."""
from datetime import datetime, timedelta, timezone
import threading
import time
import unittest
from unittest.mock import patch

from scripts.run_pop_lab_scan import MarketReadPipeline, WorkerStop
from src.etrade_client import ETradeError


class MarketPipelineTests(unittest.TestCase):
    def pipeline(self, factory, **kwargs):
        self.receipts = []
        pipeline = MarketReadPipeline(factory, raw_quotes=False, guard=lambda: None,
            source_sink=lambda *a, **k: self.receipts.append((a, k)),
            expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat(), **kwargs)
        self.addCleanup(pipeline.close)
        return pipeline

    def test_overlapping_sessions_share_one_request_pace_and_receipt_stream(self):
        starts, sessions = [], []
        overlapping = threading.Barrier(3)
        class Raw:
            def __init__(self):
                sessions.append(self)
            def get_option_chain(self, symbol, year, month, day, **kwargs):
                starts.append((time.monotonic(), id(self), symbol))
                overlapping.wait(timeout=4)
                return {"symbol": symbol, "date": [year, month, day], "kwargs": kwargs}
        pipeline = self.pipeline(Raw, workers=3, interval=.35)
        expected = {}
        for symbol in ("AAPL", "MSFT", "SPY"):
            key, future = pipeline._submit("get_option_chain", (symbol, 2027, 1, 8),
                {"no_of_strikes": None, "chain_type": "CALLPUT"})
            expected[symbol] = future
        for symbol, future in expected.items():
            self.assertEqual(pipeline.client.get_option_chain(symbol, 2027, 1, 8), future.result())
        ordered = sorted(starts)
        self.assertTrue(all(b[0]-a[0] >= .33 for a, b in zip(ordered, ordered[1:])))
        self.assertEqual(len({row[1] for row in starts}), 3)
        self.assertEqual(len(self.receipts), 3)
        self.assertTrue(all(row[0][0] == "chain" for row in self.receipts))
        self.assertFalse(pipeline.futures)

    def test_same_prefetch_consumed_once_then_force_refresh_reads_again(self):
        calls = []
        class Raw:
            def get_option_chain(self, *args, **kwargs):
                calls.append((args, kwargs))
                return {"read": len(calls)}
        pipeline = self.pipeline(Raw, workers=1)
        args, kwargs = ("AAPL", 2027, 1, 8), {"no_of_strikes": None, "chain_type": "CALLPUT"}
        key, first = pipeline._submit("get_option_chain", args, kwargs)
        self.assertIs(pipeline._submit("get_option_chain", args, kwargs)[1], first)
        self.assertEqual(pipeline.client.get_option_chain(*args), {"read": 1})
        self.assertEqual(pipeline.client.get_option_chain(*args, force_refresh=True), {"read": 2})
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.receipts), 2)

    def test_quote_dictionary_arguments_and_path_guard_remain_exact(self):
        calls = []
        class Raw:
            def _get(self, path, params=None):
                calls.append((path, params))
                return {"exact": params}
        pipeline = self.pipeline(Raw)
        pipeline.client.raw.raw_quotes = True
        response = pipeline.client.get_quote("AAPL,MSFT", force_refresh=True)
        self.assertEqual(calls, [("/v1/market/quote/AAPL,MSFT",
            {"detailFlag": "ALL", "requireEarningsDate": "true"})])
        self.assertEqual(response, {"exact": calls[0][1]})
        with self.assertRaisesRegex(Exception, "quote discovery only"):
            pipeline.client._get("/v1/accounts/anything")
        self.assertEqual(len(calls), 1)

    def test_rate_and_authorization_errors_stop_without_retry(self):
        for code in (401, 403, 429):
            with self.subTest(code=code):
                calls = []
                class Raw:
                    def get_quote(self, *args, **kwargs):
                        calls.append(args)
                        raise ETradeError(f"E*TRADE returned HTTP {code}: private response")
                pipeline = self.pipeline(Raw, workers=1)
                with self.assertRaises(WorkerStop):
                    pipeline.client.get_quote("AAPL")
                with self.assertRaises(WorkerStop):
                    pipeline.client.get_quote("MSFT")
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(self.receipts), 1)
                self.assertEqual(self.receipts[0][1], {"error_type": "ETradeError"})
                pipeline.close()

    def test_expired_authorization_performs_no_network_read(self):
        calls = []
        class Raw:
            def get_quote(self, *args, **kwargs):
                calls.append(args)
                return {}
        pipeline = self.pipeline(Raw)
        pipeline.expires_at = (datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
        with self.assertRaises(WorkerStop):
            pipeline.client.get_quote("AAPL")
        self.assertFalse(calls)
        self.assertFalse(self.receipts)

    def test_expiry_is_checked_again_after_pacing_wait(self):
        pipeline = self.pipeline(lambda: None, previous=time.monotonic())
        def expire(_seconds):
            pipeline.expires_at = (datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
            return False
        with patch.object(pipeline.stopped, "wait", side_effect=expire):
            with self.assertRaises(WorkerStop):
                pipeline._network_guard()

    def test_prior_sequential_request_keeps_aggregate_pace_at_handoff(self):
        starts = []
        class Raw:
            def get_quote(self, symbol):
                starts.append(time.monotonic())
                return {"symbol": symbol}
        previous = time.monotonic()
        pipeline = self.pipeline(Raw, previous=previous, interval=.35)
        pipeline.client.get_quote("AAPL")
        self.assertGreaterEqual(starts[0]-previous, .33)

    def test_draining_error_does_not_leave_other_completed_receipts_queued(self):
        pipeline = self.pipeline(lambda: None)
        captured = []
        def append(receipt):
            captured.append(receipt)
            if len(captured) == 1:
                raise OSError("fixture append warning")
        pipeline.source_sink = append
        pipeline.records.put(((1,), {}))
        pipeline.records.put(((2,), {}))
        with self.assertRaises(OSError):
            pipeline.close()
        self.assertEqual(captured, [1, 2])
        self.assertTrue(pipeline.records.empty())

    def test_close_cancels_pending_reads_and_joins_running_receipts(self):
        entered, release = threading.Event(), threading.Event()
        calls = []
        class Raw:
            def get_quote(self, symbol):
                calls.append(symbol)
                entered.set()
                if not release.wait(2):
                    raise AssertionError("test read was not released")
                return {"symbol": symbol}
        pipeline = self.pipeline(Raw, workers=1)
        pipeline._submit("get_quote", ("AAPL",), {})
        self.assertTrue(entered.wait(1))
        pipeline._submit("get_quote", ("MSFT",), {})
        release.set()
        pipeline.close()
        self.assertEqual(calls, ["AAPL"])
        self.assertEqual(len(self.receipts), 1)
        self.assertFalse(pipeline.futures)


if __name__ == "__main__":
    unittest.main()
