"""Durable P.O.P encryption, owner isolation, CAS and SQLite round trips."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import requests

from cryptography.fernet import Fernet

from src.pop_lab_background import BackgroundConfig, BackgroundError, BackgroundStore, RawMarketRecorder, _canonical
from src.pop_lab_jobs import start_job
from tests.test_pop_lab_jobs import RecordedClosingClient, SETTINGS, NOW


class Response:
    def __init__(self, status, payload=None):
        self.status_code, self.payload = status, payload or {}

    def json(self):
        return deepcopy(self.payload)


class MemoryGitHub:
    def __init__(self):
        self.files, self.commits, self.calls = {}, {}, []
        self.dispatch_status = 204
        self.dispatch_payload = {}
        self.runs = []

    def request(self, method, url, **kwargs):
        suffix = url.split("/Screeners", 1)[1]
        self.calls.append((method, suffix, deepcopy(kwargs)))
        if suffix.endswith("/dispatches"):
            return Response(self.dispatch_status, self.dispatch_payload)
        if suffix.endswith("/runs"):
            return Response(200, {"workflow_runs": self.runs})
        if suffix.startswith("/contents/"):
            path = suffix[len("/contents/"):]
            if method == "GET":
                ref = kwargs.get("params", {}).get("ref")
                files = self.commits.get(ref, self.files)
                return Response(200, files[path]) if path in files else Response(404)
            data = kwargs["json"]
            old = self.files.get(path)
            if data.get("sha") != (old or {}).get("sha"):
                return Response(409)
            sha = hashlib.sha1(data["content"].encode()).hexdigest()
            self.files[path] = {"encoding": "base64", "content": data["content"], "sha": sha}
            commit = hashlib.sha1((sha+str(len(self.calls))).encode()).hexdigest()
            self.commits[commit] = deepcopy(self.files)
            return Response(201, {"commit": {"sha": commit}})
        return Response(404)


def fixture():
    config = BackgroundConfig("dedicated-github-token", Fernet.generate_key().decode())
    http = MemoryGitHub()
    return BackgroundStore(config, http), http


def credentials():
    return {"consumer_key": "consumer-private", "consumer_secret": "consumer-secret-private",
            "oauth_token": "oauth-private", "oauth_token_secret": "oauth-secret-private",
            "issued_at": datetime.now(timezone.utc).timestamp(), "environment": "live"}


class BackgroundTests(unittest.TestCase):
    def test_transient_github_get_recovers_without_changing_request_or_etag(self):
        store, http = fixture()
        calls = []
        def request(method, url, **kwargs):
            calls.append((method, url, deepcopy(kwargs)))
            return Response(502 if len(calls) == 1 else 200, {"ok": True})
        http.request = request
        with patch("src.pop_lab_background.time.sleep") as sleep:
            response = store._api("GET", "/contents/pop-lab/v1/check.enc", conditional_etag='"verified"')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(calls[0][2]["headers"]["If-None-Match"], '"verified"')
        sleep.assert_called_once_with(.5)

    def test_committed_write_with_lost_response_is_verified_without_replaying_callback(self):
        store, original = fixture()
        class AppliedThenUnavailable(MemoryGitHub):
            def __init__(self): super().__init__(); self.lost = False
            def request(self, method, url, **kwargs):
                response = super().request(method, url, **kwargs)
                if method == "PUT" and not self.lost and response.status_code == 201:
                    self.lost = True
                    return Response(502)
                return response
        http = AppliedThenUnavailable(); store.http = http
        path = "pop-lab/v1/transient-test.enc"
        callbacks = []
        def transition(current):
            callbacks.append(current)
            if current is not None:
                raise AssertionError("An already-applied transition was replayed")
            return {"status": "claimed", "lease": "one-owner"}
        with patch("src.pop_lab_background.time.sleep"):
            result = store._update_document(path, transition, None)
        self.assertEqual(result, {"status": "claimed", "lease": "one-owner"})
        self.assertEqual(store.load_document(path), result)
        self.assertEqual(len(callbacks), 1)
        puts = [call for call in http.calls if call[0] == "PUT"]
        self.assertEqual(len(puts), 2)
        self.assertEqual(puts[0][2]["json"], puts[1][2]["json"])
        self.assertEqual(len(http.commits), 1)

    def test_real_cas_conflict_preserves_newer_value_and_requires_rebase(self):
        store, http = fixture()
        path = "pop-lab/v1/conflict-test.enc"
        store.save_document(path, {"newer": True})
        self.assertFalse(store._write(path, {"older": True}, sha="stale"))
        self.assertEqual(store.load_document(path), {"newer": True})
        self.assertFalse(store._write("pop-lab/v1/missing-null.enc", None, sha="stale"))

    def test_persistent_server_failure_is_bounded_and_does_not_blame_token(self):
        store, http = fixture()
        with patch.object(http, "request", return_value=Response(503)) as request, \
             patch("src.pop_lab_background.time.sleep") as sleep:
            with self.assertRaisesRegex(BackgroundError, "temporarily unavailable.*503.*checkpoints") as error:
                store._api("GET", "/contents/pop-lab/v1/check.enc")
        self.assertEqual(request.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [.5, 1.])
        self.assertNotIn("permissions", str(error.exception))

    def test_slow_failed_request_does_not_start_another_retry_window(self):
        store, http = fixture()
        with patch.object(http, "request", return_value=Response(502)) as request, \
             patch("src.pop_lab_background.time.monotonic", side_effect=[0., 9.]), \
             patch("src.pop_lab_background.time.sleep") as sleep:
            with self.assertRaises(BackgroundError): store._api("GET", "/contents/pop-lab/v1/check.enc")
        request.assert_called_once(); sleep.assert_not_called()

    def test_dispatch_server_or_network_failure_is_never_blindly_replayed(self):
        for failure in (Response(502), requests.ConnectionError("credential-like-text-must-not-leak")):
            with self.subTest(failure=type(failure).__name__):
                store, http = fixture()
                kwargs = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
                with patch.object(http, "request", **kwargs) as request, patch("src.pop_lab_background.time.sleep") as sleep:
                    with self.assertRaises(BackgroundError) as error:
                        store._api("POST", "/actions/workflows/pop-lab-scan.yml/dispatches", json={"inputs": {"job_id": "a"*32}})
                request.assert_called_once(); sleep.assert_not_called()
                self.assertNotIn("permissions", str(error.exception))
                self.assertNotIn("credential-like-text", str(error.exception))

    def test_rate_limits_and_authorization_failures_are_not_retried_or_misclassified(self):
        for status, headers, expected in ((401, {}, "authorization"), (403, {}, "authorization"),
                (429, {"Retry-After": "120"}, "rate limit"), (403, {"X-RateLimit-Remaining": "0"}, "rate limit")):
            with self.subTest(status=status, headers=headers):
                store, http = fixture(); response = Response(status); response.headers = headers
                with patch.object(http, "request", return_value=response) as request, patch("src.pop_lab_background.time.sleep") as sleep:
                    with self.assertRaisesRegex(BackgroundError, expected): store._api("GET", "/contents/pop-lab/v1/check.enc")
                request.assert_called_once(); sleep.assert_not_called()

    def test_safe_connection_failure_recovers_but_certificate_validation_is_not_retried(self):
        store, http = fixture()
        with patch.object(http, "request", side_effect=[requests.ConnectionError("offline"), Response(200)]) as request, \
             patch("src.pop_lab_background.time.sleep"):
            self.assertEqual(store._api("GET", "/contents/pop-lab/v1/check.enc").status_code, 200)
            self.assertEqual(request.call_count, 2)
        with patch.object(http, "request", side_effect=requests.exceptions.SSLError("certificate")) as request, \
             patch("src.pop_lab_background.time.sleep") as sleep:
            with self.assertRaises(BackgroundError): store._api("GET", "/contents/pop-lab/v1/check.enc")
        request.assert_called_once(); sleep.assert_not_called()

    def test_dedicated_configuration_missing_partial_and_environment_only(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(BackgroundConfig.from_runtime({"github": {"bridge_token": "must-not-borrow"}}))
            with self.assertRaises(BackgroundError):
                BackgroundConfig.from_runtime({"pop_lab": {"github_token": "only-one"}})
        with patch.dict(os.environ, {"POP_LAB_GITHUB_TOKEN": "dedicated", "POP_LAB_RUNNER_KEY": Fernet.generate_key().decode()}, clear=True):
            config = BackgroundConfig.from_runtime()
            self.assertEqual(config.github_token, "dedicated")
            self.assertNotIn("dedicated", repr(config))

    def test_submit_is_encrypted_dispatch_is_jobid_only_and_history_is_owner_bound(self):
        store, http = fixture()
        secrets = credentials()
        manifest = store.submit(["XSP", "MRUT"], {**SETTINGS, "scan_depth": "Quick"}, secrets, "owner-a")
        dispatch = next(call for call in http.calls if call[0] == "POST")
        self.assertEqual(dispatch[2]["json"], {"ref": "main", "inputs": {"job_id": manifest["job_id"]}})
        written = json.dumps(http.files)
        for value in (secrets["consumer_secret"], secrets["oauth_token"], secrets["oauth_token_secret"], "owner-a"):
            self.assertNotIn(value, written)
        self.assertEqual(store.latest("owner-a")["job_id"], manifest["job_id"])
        self.assertEqual(store.list_history("owner-b"), [])
        with self.assertRaises(BackgroundError):
            store.get_manifest(manifest["job_id"], "owner-b")
        with self.assertRaisesRegex(BackgroundError, "matching scan"):
            store.submit(["XSP", "MRUT"], {**SETTINGS, "scan_depth": "Quick"}, secrets, "owner-a")

    def test_documents_bind_ciphertext_to_exact_path_and_wrong_key_fails(self):
        store, http = fixture()
        first, second = "pop-lab/v1/test/first.enc", "pop-lab/v1/test/second.enc"
        store.save_document(first, {"value": 123})
        http.files[second] = deepcopy(http.files[first])
        with self.assertRaises(BackgroundError):
            store.load_document(second)
        other = BackgroundStore(BackgroundConfig("token", Fernet.generate_key().decode()), http)
        with self.assertRaises(BackgroundError):
            other.load_document(first)
        for path in ("../escape", "pop-lab/v1/../../other", "https://example.com"):
            with self.assertRaises(BackgroundError):
                store.save_document(path, {})

    def test_checkpoint_restores_real_candidates_and_fences_stale_generation_and_lease(self):
        store, _ = fixture()
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        manifest = store._mutate_manifest(manifest["job_id"], lambda m: {**m, "status": "running", "lease": "worker-a"})
        job = start_job(["XSP"], SETTINGS)
        client = RecordedClosingClient()
        for _ in range(5):
            if job.advance(client, now=NOW, max_reads=3)["state"] == "COMPLETE":
                break
        saved = store.checkpoint(manifest, job, "safe raw log\n", status="partial", lease="")
        restored = store.restore_job(saved)
        self.assertEqual(restored.query(), job.query())
        self.assertEqual(restored.summary()["evaluated"], job.summary()["evaluated"])
        self.assertEqual(store.log_text(saved), "safe raw log\n")
        with self.assertRaises(BackgroundError):
            store.checkpoint(manifest, job, "stale log", status="running")
        self.assertEqual(store.log_text(store.get_manifest(saved["job_id"])), "safe raw log\n")
        wrong = start_job(["MRUT"], SETTINGS)
        with self.assertRaisesRegex(BackgroundError, "different scan criteria"):
            store.checkpoint(saved, wrong, "wrong")
        resumed = store.resume(saved)
        self.assertEqual(resumed["generation"], 2)
        with self.assertRaises(BackgroundError):
            store.cancel(saved)
        self.assertEqual(store.restore_job(resumed).query(), job.query())

    def test_resume_dispatch_failure_is_retryable_failed_not_stuck_queued(self):
        store, http = fixture()
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        stopped = store.cancel(manifest)
        http.dispatch_status = 404
        with self.assertRaises(BackgroundError):
            store.resume(stopped)
        self.assertEqual(store.get_manifest(manifest["job_id"])["status"], "failed")

    def test_dispatch_receipt_binds_run_and_resume_poll_cannot_reuse_old_completed_run(self):
        store, http = fixture()
        http.dispatch_status, http.dispatch_payload = 200, {"workflow_run_id": 123}
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        self.assertTrue(manifest["run_url"].endswith("/123"))
        stopped = store.cancel(manifest)
        http.dispatch_status = 204
        resumed = store.resume(stopped)
        self.assertEqual(resumed["run_url"], "")
        self.assertEqual(resumed["previous_run_ids"], ["123"])
        http.runs = [{"id": 123, "display_title": "P.O.P research " + manifest["job_id"],
                      "status": "completed", "created_at": manifest["created_at"], "html_url": manifest["run_url"]}]
        self.assertEqual(store.poll(resumed)["status"], "queued")
        claimed = store._mutate_manifest(resumed["job_id"], lambda m: {**m, "status": "running", "lease": "124"})
        self.assertEqual(claimed["status"], "running")

    def test_engine_version_mismatch_rejects_resume(self):
        store, _ = fixture()
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        stopped = store.cancel(manifest)
        with patch("src.pop_lab_background.MODEL_VERSION", "a-different-model"):
            with self.assertRaisesRegex(BackgroundError, "version"):
                store.resume(stopped)

    def test_owner_index_conflict_reloads_and_merges_concurrent_history(self):
        store, _ = fixture()
        path = "pop-lab/v1/owners/test.enc"
        store.save_document(path, {"jobs": ["old"]})
        original = store._write
        injected = False
        def racing_write(target, data, sha=None):
            nonlocal injected
            if target == path and not injected:
                injected = True
                store.save_document(path, {"jobs": ["other", "old"]})
                return False
            return original(target, data, sha)
        with patch.object(store, "_write", side_effect=racing_write):
            store._update_document(path, lambda old: {"jobs": ["new", *old["jobs"]]}, {"jobs": []})
        self.assertEqual(store.load_document(path)["jobs"], ["new", "other", "old"])

    def test_owner_index_keeps_old_backlog_discoverable_beyond_30_runs(self):
        store, http = fixture()
        path = "pop-lab/v1/owners/"+store.scope_for("owner")+".enc"
        old = [format(n, "032x") for n in range(1, 31)]
        for job_id in old:
            store.save_document(store._job_path(job_id, "manifest"),
                                {"job_id": job_id, "scope": store.scope_for("owner"), "status": "complete"})
        store.save_document(path, {"jobs": old, "active": {}})
        existing_files = set(http.files)
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        self.assertEqual(store.load_document(path)["jobs"], [manifest["job_id"], *old])
        self.assertEqual(store.history_count("owner"), 31)
        self.assertEqual(len(store.list_history("owner")), 30)
        self.assertEqual([m["job_id"] for m in store.list_history("owner", offset=30)], [old[-1]])
        self.assertTrue(existing_files.issubset(http.files))
        http.calls.clear()
        self.assertEqual(store.history_count("owner"), 31)
        self.assertEqual(len(http.calls), 1)
        with self.assertRaises(BackgroundError):
            store.list_history("owner", limit=1000)

    def test_late_dispatch_failure_does_not_fail_replacement_generation(self):
        store, _ = fixture()
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        stopped = store.cancel(manifest)
        def delayed_failure(current):
            store._mutate_manifest(current["job_id"], lambda m: {**m, "generation": m["generation"]+1,
                                                                "status": "queued"})
            raise BackgroundError("delayed dispatch failure")
        with patch.object(store, "_record_dispatch", side_effect=delayed_failure):
            with self.assertRaises(BackgroundError):
                store.resume(stopped)
        current = store.get_manifest(manifest["job_id"])
        self.assertEqual((current["generation"], current["status"]), (3, "queued"))

    def test_raw_market_backlog_round_trips_originals_and_deduplicates_payloads(self):
        store, http = fixture()
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        manifest = store._mutate_manifest(manifest["job_id"], lambda m: {**m, "status": "running", "lease": "worker"})
        source = {"QuoteResponse": {"QuoteData": [{"symbol": "XSP", "bid": 100.25, "timestamp": 1797469199}]}}
        recorder = RawMarketRecorder(store, manifest)
        self.addCleanup(recorder.close)
        recorder.record("quote", {"args": ["XSP"], "kwargs": {}}, source, NOW.isoformat())
        saved = recorder.flush(manifest)
        payload_writes = [c for c in http.calls if c[0] == "PUT" and "/raw/" in c[1]]
        recorder.record("quote", {"args": ["XSP"], "kwargs": {}}, source, (NOW+timedelta(seconds=1)).isoformat())
        saved = recorder.flush(saved)
        self.assertEqual(payload_writes, [c for c in http.calls if c[0] == "PUT" and "/raw/" in c[1]])
        iterator = store.source_backlog(saved)
        self.assertIs(iter(iterator), iterator)
        receipts = list(iterator)
        self.assertEqual(len(receipts), 2)
        self.assertNotEqual(receipts[0]["read_id"], receipts[1]["read_id"])
        self.assertNotEqual(receipts[0]["read_completed_at"], receipts[1]["read_completed_at"])
        for receipt in receipts:
            self.assertEqual(receipt["response"], source)
            self.assertEqual(receipt["response_sha256"], hashlib.sha256(_canonical(source)).hexdigest())
            self.assertEqual((receipt["provider"], receipt["api_version"], receipt["generation"]), ("E*TRADE", "market-v1", 1))
        self.assertEqual((saved["raw_cache_count"], saved["raw_cache_gaps"]), (2, 0))
        self.assertNotIn("QuoteResponse", json.dumps(http.files))

    def test_raw_cache_budgets_and_sensitive_sources_are_explicit_gaps(self):
        store, _ = fixture()
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        manifest = store._mutate_manifest(manifest["job_id"], lambda m: {**m, "status": "running", "lease": "worker"})
        recorder = RawMarketRecorder(store, manifest, ("private-secret",), spool_bytes=1)
        self.addCleanup(recorder.close)
        inputs = [({"quote": 123}, {}), ({"accountId": "refuse"}, {}), ({"quote": "private-secret"}, {}),
                  ({"quote": float("nan")}, {}), ({"quote": 123}, {"oauth_token": "refuse"})]
        for response, args in inputs:
            recorder.record("quote", args, response, NOW.isoformat())
        saved = recorder.flush(manifest)
        receipts = list(store.source_backlog(saved))
        self.assertEqual((saved["raw_cache_count"], saved["raw_cache_gaps"]), (5, 5))
        self.assertTrue(all("response" not in r for r in receipts))
        self.assertNotIn("private-secret", json.dumps(receipts))
        self.assertNotIn("oauth_token", json.dumps(receipts))
        self.assertIn("raw_spool_budget", {r["reason"] for r in receipts})

    def test_raw_cache_chunks_are_bounded_and_corruption_is_rejected(self):
        store, _ = fixture()
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        manifest = store._mutate_manifest(manifest["job_id"], lambda m: {**m, "status": "running", "lease": "worker"})
        recorder = RawMarketRecorder(store, manifest, shard_bytes=1024)
        self.addCleanup(recorder.close)
        source = {"chain": os.urandom(6000).hex()}
        for _ in range(5):
            recorder.record("chain", {"args": ["XSP", 2026, 12, 18]}, source, NOW.isoformat())
        saved = recorder.flush(manifest)
        self.assertGreater(len(saved["raw_cache"]), 1)
        digest = hashlib.sha256(_canonical(source)).hexdigest()
        obj = store.load_document(saved["raw_cache"][0]["path"])["objects"][digest]
        import base64
        for part in obj["chunks"]:
            bundle = store.load_document(part["path"])
            self.assertLessEqual(len(base64.b64decode(bundle["chunks"][part["sha256"]])), 1024)
        self.assertEqual(len(list(store.source_backlog(saved))), 5)
        chunk = obj["chunks"][0]
        broken = store.load_document(chunk["path"])
        broken["chunks"][chunk["sha256"]] = "broken"
        store.save_document(chunk["path"], broken)
        with self.assertRaises(BackgroundError):
            list(store.source_backlog(saved))

    def test_raw_cache_cannot_publish_from_stale_worker_and_keeps_old_generation(self):
        store, http = fixture()
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        manifest = store._mutate_manifest(manifest["job_id"], lambda m: {**m, "status": "running", "lease": "worker"})
        recorder = RawMarketRecorder(store, manifest)
        self.addCleanup(recorder.close)
        recorder.record("expirations", {"args": ["XSP"]}, {"dates": ["2026-12-18"]}, NOW.isoformat())
        saved = recorder.flush(manifest)
        stopped = store._mutate_manifest(saved["job_id"], lambda m: {**m, "status": "partial", "lease": ""})
        resumed = store.resume(stopped)
        recorder.record("quote", {}, {"price": 99}, NOW.isoformat())
        puts = sum(c[0] == "PUT" for c in http.calls)
        with self.assertRaises(BackgroundError):
            recorder.flush(saved)
        self.assertEqual(sum(c[0] == "PUT" for c in http.calls), puts)
        self.assertEqual(len(list(store.source_backlog(resumed))), 1)
        forged = deepcopy(resumed)
        forged["raw_cache"][0]["reads"] += 1
        with self.assertRaises(BackgroundError):
            list(store.source_backlog(forged))

    def test_symbol_filter_matches_complete_tickers_before_loading_payloads(self):
        store, http = fixture()
        manifest = store.submit(["SPY", "SP", "XSP"], SETTINGS, credentials(), "owner")
        manifest = store._mutate_manifest(manifest["job_id"], lambda m: {**m, "status": "running", "lease": "worker"})
        recorder = RawMarketRecorder(store, manifest)
        self.addCleanup(recorder.close)
        recorder.record("quote", {"args": ["/v1/market/quote/SPY,XSP", {"detailFlag": "ALL"}]}, {"batch": True}, NOW.isoformat())
        recorder.record("chain", {"args": ["SP", 2026, 12, 18]}, {"chain": True}, NOW.isoformat())
        saved = recorder.flush(manifest)
        self.assertEqual([r["operation"] for r in store.source_backlog(saved, symbol="sp")], ["chain"])
        self.assertEqual([r["operation"] for r in store.source_backlog(saved, symbol="XSP")], ["quote"])
        http.calls.clear()
        self.assertEqual(list(store.source_backlog(saved, symbol="MSFT")), [])
        self.assertFalse(any("/raw/objects/" in call[1] or "/raw/chunks/" in call[1] for call in http.calls))

    def test_receipt_spool_failure_does_not_fail_market_read_and_reports_gap_count(self):
        store, _ = fixture()
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        manifest = store._mutate_manifest(manifest["job_id"], lambda m: {**m, "status": "running", "lease": "worker"})
        recorder = RawMarketRecorder(store, manifest, shard_bytes=1024)
        self.addCleanup(recorder.close)
        with patch.object(recorder, "_seal", side_effect=OSError("disk full")):
            for _ in range(10):
                recorder.record("quote", {"args": ["XSP"]}, {"price": 100}, NOW.isoformat())
        self.assertEqual(recorder.pending_count, 10)
        saved = recorder.flush(manifest)
        receipts = list(store.source_backlog(saved))
        self.assertEqual(saved["raw_cache_count"], 10)
        self.assertGreater(saved["raw_cache_gaps"], 0)
        gaps = [r for r in receipts if r["cache_status"] == "gap"]
        self.assertEqual(sum(r.get("read_count", 1) for r in gaps), saved["raw_cache_gaps"])
        self.assertTrue(all(r["operation"] == "unknown" and r["timestamp_basis"] == "gap_report_time" for r in gaps))

    def test_550_ticker_cache_http_cost_scales_with_bundle_bytes(self):
        store, http = fixture()
        symbols = ["S"+str(i) for i in range(550)]
        manifest = store.submit(symbols, SETTINGS, credentials(), "owner")
        manifest = store._mutate_manifest(manifest["job_id"], lambda m: {**m, "status": "running", "lease": "worker"})
        recorder = RawMarketRecorder(store, manifest)
        self.addCleanup(recorder.close)
        for offset in range(0, 550, 25):
            batch = symbols[offset:offset+25]
            recorder.record("quote", {"args": [",".join(batch)]}, {"quotes": batch}, NOW.isoformat())
        for symbol in symbols:
            recorder.record("expirations", {"args": [symbol]}, {"symbol": symbol, "dates": ["2026-12-18"]}, NOW.isoformat())
            payload = {"symbol": symbol, "contracts": [{"strike": n, "bid": n/100, "ask": n/100+.05,
                       "identity": hashlib.sha256((symbol+str(n)).encode()).hexdigest()} for n in range(200)]}
            recorder.record("chain", {"args": [symbol, 2026, 12, 18]}, payload, NOW.isoformat())
        http.calls.clear()
        saved = recorder.flush(manifest)
        self.assertEqual(saved["raw_cache_count"], 1122)
        self.assertEqual(saved["raw_cache_gaps"], 0)
        # A previous per-response chunk+descriptor format needed >6,700 calls.
        # This realistic sized fixture stays comfortably inside even the
        # short-lived Actions token's hourly budget before normal checkpoints.
        self.assertLess(len(http.calls), 100)
        self.assertLess(sum(c[0] == "PUT" for c in http.calls), 30)
        self.assertTrue(all("/objects/" not in c[1] and "/chunks/" not in c[1] for c in http.calls))
        filtered = list(store.source_backlog(saved, symbol="S549"))
        self.assertEqual({r["operation"] for r in filtered}, {"quote", "expirations", "chain"})
        self.assertEqual(filtered[-1]["response"]["symbol"], "S549")

    def test_conditional_control_polling_reuses_verified_304_but_observes_cancellation(self):
        store, http = fixture()
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        original = http.request
        statuses = []
        def conditional(method, url, **kwargs):
            result = original(method, url, **kwargs)
            if method == "GET" and "/contents/" in url and result.status_code == 200:
                etag = '"'+result.payload["sha"]+'"'
                if kwargs["headers"].get("If-None-Match") == etag:
                    result = Response(304)
                result.headers = {"ETag": etag}
                statuses.append(result.status_code)
            return result
        http.request = conditional
        first = store.get_manifest(manifest["job_id"], revalidate=True)
        first["cancel_requested"] = "caller mutation must not poison verified cache"
        self.assertFalse(store.get_manifest(manifest["job_id"], revalidate=True)["cancel_requested"])
        self.assertEqual(statuses[-2:], [200, 304])
        store.cancel(manifest)
        self.assertTrue(store.get_manifest(manifest["job_id"], revalidate=True)["cancel_requested"])
        self.assertEqual(statuses[-1], 200)

    def test_large_original_response_continues_across_bounded_bundles(self):
        store, _ = fixture()
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        manifest = store._mutate_manifest(manifest["job_id"], lambda m: {**m, "status": "running", "lease": "worker"})
        recorder = RawMarketRecorder(store, manifest)
        self.addCleanup(recorder.close)
        source = {"original_chain": os.urandom(1200000).hex()}
        recorder.record("chain", {"args": ["XSP", 2026, 12, 18]}, source, NOW.isoformat())
        saved = recorder.flush(manifest)
        receipt_doc = store.load_document(saved["raw_cache"][0]["path"])
        descriptor = next(iter(receipt_doc["objects"].values()))
        self.assertGreater(len({p["path"] for p in descriptor["chunks"]}), 1)
        self.assertEqual(list(store.source_backlog(saved))[0]["response"], source)
        self.assertEqual(saved["raw_cache_gaps"], 0)


if __name__ == "__main__":
    unittest.main()
