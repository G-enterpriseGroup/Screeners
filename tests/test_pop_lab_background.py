"""Durable P.O.P encryption, owner isolation, CAS and SQLite round trips."""
from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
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
    def test_automatic_runner_continuation_does_not_override_concurrent_cancel(self):
        store, http = fixture()
        manifest = store.submit(["XSP"], SETTINGS, credentials(), "owner")
        cancelled = store.cancel(manifest)
        dispatches = sum(path.endswith("/dispatches") for _,path,_ in http.calls)
        with self.assertRaisesRegex(BackgroundError,"Automatic continuation cancelled"):
            store.resume(manifest, automatic=True)
        latest = store.get_manifest(manifest["job_id"])
        self.assertEqual(latest["generation"],cancelled["generation"])
        self.assertTrue(latest["cancel_requested"])
        self.assertEqual(sum(path.endswith("/dispatches") for _,path,_ in http.calls),dispatches)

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

    def test_worker_slow_read_recovers_without_changing_request(self):
        for method in ("GET", "HEAD"):
            for failure in (Response(502), requests.Timeout("private failure text"), requests.ConnectionError("private failure text")):
                with self.subTest(method=method, failure=type(failure).__name__):
                    store, http = fixture(); store.rate_wait = True
                    elapsed, calls = [0.], []
                    def request(*args, **kwargs):
                        calls.append((args, deepcopy(kwargs)))
                        if len(calls) == 1:
                            elapsed[0] += 45
                            if isinstance(failure, Exception):
                                raise failure
                            return failure
                        return Response(200)
                    def sleep_for(seconds):
                        elapsed[0] += seconds
                    with patch.object(http, "request", side_effect=request), \
                         patch("src.pop_lab_background.time.monotonic", side_effect=lambda: elapsed[0]), \
                         patch("src.pop_lab_background.time.sleep", side_effect=sleep_for) as sleep:
                        response = store._api(method, "/git/blobs/" + "a"*40, conditional_etag='"verified"')
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[0], calls[1])
                    self.assertEqual(calls[0][1]["timeout"], (5, 45))
                    self.assertEqual(calls[0][1]["headers"]["If-None-Match"], '"verified"')
                    self.assertIs(calls[0][1]["allow_redirects"], False)
                    sleep.assert_called_once_with(.5)

    def test_worker_persistent_slow_reads_keep_three_attempt_bound(self):
        for method in ("GET", "HEAD"):
            with self.subTest(method=method):
                store, http = fixture(); store.rate_wait = True
                elapsed = [0.]
                def request(*args, **kwargs):
                    elapsed[0] += 45
                    return Response(502)
                def sleep_for(seconds):
                    elapsed[0] += seconds
                with patch.object(http, "request", side_effect=request) as calls, \
                     patch("src.pop_lab_background.time.monotonic", side_effect=lambda: elapsed[0]), \
                     patch("src.pop_lab_background.time.sleep", side_effect=sleep_for) as sleep:
                    with self.assertRaisesRegex(BackgroundError, "temporarily unavailable.*502") as error:
                        store._api(method, "/git/blobs/" + "a"*40)
                self.assertEqual(calls.call_count, 3)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], [.5, 1.])
                self.assertEqual(elapsed[0], 136.5)
                self.assertEqual(error.exception.diagnostic["operation"], "git_blob")
                self.assertEqual(error.exception.diagnostic["category"], "service")

    def test_worker_read_window_includes_planned_backoff(self):
        for elapsed_before_backoff, expected_calls in ((179.4, 2), (179.5, 1), (181., 1)):
            with self.subTest(elapsed=elapsed_before_backoff):
                store, http = fixture(); store.rate_wait = True
                elapsed = [0.]
                def request(*args, **kwargs):
                    if elapsed[0] == 0:
                        elapsed[0] = elapsed_before_backoff
                        return Response(502)
                    return Response(200)
                def sleep_for(seconds):
                    elapsed[0] += seconds
                with patch.object(http, "request", side_effect=request) as calls, \
                     patch("src.pop_lab_background.time.monotonic", side_effect=lambda: elapsed[0]), \
                     patch("src.pop_lab_background.time.sleep", side_effect=sleep_for) as sleep:
                    if expected_calls == 2:
                        self.assertEqual(store._api("GET", "/git/blobs/" + "a"*40).status_code, 200)
                    else:
                        with self.assertRaises(BackgroundError):
                            store._api("GET", "/git/blobs/" + "a"*40)
                self.assertEqual(calls.call_count, expected_calls)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], [.5] if expected_calls == 2 else [])

    def test_worker_slow_mutations_keep_the_original_retry_policy(self):
        for method, suffix in (("PUT", "/contents/pop-lab/v1/check.enc"),
                               ("POST", "/actions/workflows/pop-lab-scan.yml/dispatches")):
            with self.subTest(method=method):
                store, http = fixture(); store.rate_wait = True
                with patch.object(http, "request", return_value=Response(502)) as calls, \
                     patch("src.pop_lab_background.time.monotonic", side_effect=[0., 9.]), \
                     patch("src.pop_lab_background.time.sleep") as sleep:
                    with self.assertRaises(BackgroundError):
                        store._api(method, suffix, json={"content": "ciphertext"})
                calls.assert_called_once(); sleep.assert_not_called()

    def test_worker_read_auth_denials_and_ssl_are_never_retried(self):
        failures = (Response(401), Response(403, {"message": "Resource not accessible by integration"}),
                    Response(403, {"message": "Unknown denial"}), requests.exceptions.SSLError("private certificate text"))
        for failure in failures:
            with self.subTest(failure=type(failure).__name__, status=getattr(failure, "status_code", None)):
                store, http = fixture(); store.rate_wait = True
                behavior = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
                with patch.object(http, "request", **behavior) as calls, patch("src.pop_lab_background.time.sleep") as sleep:
                    with self.assertRaises(BackgroundError) as error:
                        store._api("GET", "/git/blobs/" + "a"*40)
                calls.assert_called_once(); sleep.assert_not_called()
                self.assertNotIn("private certificate text", str(error.exception))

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
        for status, headers, expected in ((401, {}, "authorization"), (403, {}, "cause unknown"),
                (429, {"Retry-After": "120"}, "rate limit"), (403, {"X-RateLimit-Remaining": "0"}, "rate limit")):
            with self.subTest(status=status, headers=headers):
                store, http = fixture(); response = Response(status); response.headers = headers
                with patch.object(http, "request", return_value=response) as request, patch("src.pop_lab_background.time.sleep") as sleep:
                    with self.assertRaisesRegex(BackgroundError, expected): store._api("GET", "/contents/pop-lab/v1/check.enc")
                request.assert_called_once(); sleep.assert_not_called()

    def test_secondary_rate_body_without_headers_waits_only_in_worker(self):
        response = Response(403, {"message": "You have exceeded a secondary rate limit."})
        for worker, expected_calls, expected_waits in ((False, 1, []), (True, 2, [60])):
            with self.subTest(worker=worker):
                store, http = fixture(); store.rate_wait = worker
                with patch.object(http, "request", side_effect=[response, Response(200)]) as request, \
                     patch("src.pop_lab_background.time.sleep") as sleep:
                    if worker:
                        self.assertEqual(store._api("GET", "/contents/pop-lab/v1/check.enc").status_code, 200)
                    else:
                        with self.assertRaises(BackgroundError) as error:
                            store._api("GET", "/contents/pop-lab/v1/check.enc")
                        self.assertEqual(error.exception.diagnostic["category"], "secondary_rate")
                self.assertEqual(request.call_count, expected_calls)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], expected_waits)

    def test_worker_rate_recovery_has_three_attempt_bound_and_identical_put(self):
        store, http = fixture(); store.rate_wait = True
        response = Response(403, {"message": "You have exceeded a secondary rate limit."})
        response.headers = {"Retry-After": "1"}
        body = {"content": "unchanged-encrypted-document", "sha": "old-sha"}
        with patch.object(http, "request", return_value=response) as request, \
             patch("src.pop_lab_background.time.sleep") as sleep:
            with self.assertRaisesRegex(BackgroundError, "secondary rate limit"):
                store._api("PUT", "/contents/pop-lab/v1/manifest.enc", json=body)
        self.assertEqual(request.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])
        self.assertTrue(all(call.kwargs["json"] == body for call in request.call_args_list))
        self.assertTrue(all(call.kwargs["allow_redirects"] is False for call in request.call_args_list))

    def test_repeated_secondary_default_does_not_retry_before_required_increase(self):
        store, http = fixture(); store.rate_wait = True
        response = Response(403, {"message": "You have exceeded a secondary rate limit."})
        with patch.object(http, "request", return_value=response) as request, \
             patch("src.pop_lab_background.time.sleep") as sleep:
            with self.assertRaisesRegex(BackgroundError, "Wait before resuming"):
                store._api("GET", "/contents/pop-lab/v1/check.enc")
        self.assertEqual(request.call_count, 2)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [60])

    def test_primary_reset_controls_wait_even_with_short_retry_after(self):
        instant = datetime(2026, 12, 21, 7, tzinfo=timezone.utc)
        for reset_seconds, expected_calls, waits in ((120, 1, []), (10, 2, [11])):
            store, http = fixture(); store.rate_wait = True
            response = Response(403, {"message": "API rate limit exceeded"})
            response.headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(instant.timestamp())+reset_seconds),
                                "retry-after": "1"}
            with patch.object(http, "request", side_effect=[response, Response(200)]) as request, \
                 patch("src.pop_lab_background._now", return_value=instant), \
                 patch("src.pop_lab_background.time.sleep") as sleep:
                if reset_seconds > 60:
                    with self.assertRaisesRegex(BackgroundError, "primary rate limit.*Wait before resuming"):
                        store._api("GET", "/contents/pop-lab/v1/check.enc")
                else:
                    self.assertEqual(store._api("GET", "/contents/pop-lab/v1/check.enc").status_code, 200)
            self.assertEqual(request.call_count, expected_calls)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], waits)

    def test_permission_payload_and_unknown_denied_never_retry_in_worker(self):
        for message, category, description in (
                ("Resource not accessible by integration", "permission", "authorization"),
                ("Request entity too large", "payload_policy", "payload policy"),
                ("Request rejected by upstream policy", "unknown_denied", "cause unknown")):
            store, http = fixture(); store.rate_wait = True
            response = Response(403, {"message": message})
            with patch.object(http, "request", return_value=response) as request, \
                 patch("src.pop_lab_background.time.sleep") as sleep:
                with self.assertRaisesRegex(BackgroundError, description) as error:
                    store._api("PUT", "/contents/pop-lab/v1/checkpoint-opaque.enc", json={"content": "ciphertext"})
            request.assert_called_once(); sleep.assert_not_called()
            self.assertEqual(error.exception.diagnostic["category"], category)
            self.assertEqual(error.exception.diagnostic["provider_message"], message)
            if category != "permission": self.assertNotIn("permissions", str(error.exception))

    def test_exhausted_primary_reset_fences_explicit_secondary_with_short_retry(self):
        instant = datetime(2026, 12, 21, 7, tzinfo=timezone.utc)
        store, http = fixture(); store.rate_wait = True
        response = Response(403, {"message": "You have exceeded a secondary rate limit."})
        response.headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(instant.timestamp())+120), "Retry-After": "1"}
        with patch.object(http, "request", return_value=response) as request, \
             patch("src.pop_lab_background._now", return_value=instant), \
             patch("src.pop_lab_background.time.sleep") as sleep:
            with self.assertRaisesRegex(BackgroundError, "Wait before resuming"):
                store._api("GET", "/contents/pop-lab/v1/check.enc")
        request.assert_called_once(); sleep.assert_not_called()

    def test_unknown_denied_retains_only_bounded_redacted_message_and_safe_metadata(self):
        store, http = fixture(); store.rate_wait = True
        pat, bearer, query = "github_pat_fakePATsecret123", "sensitive-bearer-value", "private-query-value"
        message = "Policy: " + store.config.github_token + " " + store.config.runner_key + " " + pat + " Bearer " + bearer + " https://example.test/?secret=" + query + "\x1b\n" + "x"*500
        response = Response(403, {"message": message, "private_body": "do-not-copy-body"})
        response.headers = {"X-GitHub-Request-Id": "A12B:3456:7890", "X-RateLimit-Remaining": "123",
                            "Authorization": "private-header", "X-RateLimit-Limit": "1000", "Retry-After": "malformed-secret"}
        body = {"content": "private-encrypted-request-content"}
        with patch.object(http, "request", return_value=response), patch("src.pop_lab_background.time.sleep") as sleep:
            with self.assertRaises(BackgroundError) as error:
                store._api("PUT", "/contents/pop-lab/v1/jobs/opaque/checkpoint-opaque.enc", json=body)
        diagnostic, text = error.exception.diagnostic, str(error.exception)
        self.assertEqual((diagnostic["category"], diagnostic["method"], diagnostic["operation"]),
                         ("unknown_denied", "PUT", "contents/checkpoint"))
        self.assertEqual((diagnostic["request_id"], diagnostic["rate_remaining"], diagnostic["rate_limit"]),
                         ("A12B:3456:7890", 123, 1000))
        self.assertEqual(diagnostic["request_bytes"], len(json.dumps(body).encode()))
        self.assertLessEqual(len(diagnostic["provider_message"]), 200)
        self.assertTrue(diagnostic["provider_message"].isprintable())
        for secret in (store.config.github_token, store.config.runner_key, pat, bearer, query, "private-header", "do-not-copy-body", body["content"], "malformed-secret"):
            self.assertNotIn(secret, text)
        self.assertNotIn("permissions", text); sleep.assert_not_called()

    def test_malformed_request_id_is_not_logged_and_missing_message_is_explicit(self):
        store, http = fixture()
        response = Response(403)
        response.headers = {"X-GitHub-Request-Id": "unsafe\nheader value", "X-RateLimit-Remaining": "not-a-number"}
        with patch.object(http, "request", return_value=response):
            with self.assertRaises(BackgroundError) as error: store._api("GET", "/contents/pop-lab/v1/check.enc")
        self.assertNotIn("request_id", error.exception.diagnostic)
        self.assertNotIn("rate_remaining", error.exception.diagnostic)
        self.assertEqual(error.exception.diagnostic["provider_message"], "unavailable")

    def test_dispatch_and_long_or_invalid_rate_delays_are_not_retried(self):
        cases = (("POST", "/actions/workflows/pop-lab-scan.yml/dispatches", "1"),
                 ("GET", "/contents/pop-lab/v1/check.enc", "61"),
                 ("GET", "/contents/pop-lab/v1/check.enc", "invalid"))
        for method, suffix, retry_after in cases:
            store, http = fixture(); store.rate_wait = True
            response = Response(403, {"message": "You have exceeded a secondary rate limit."})
            response.headers = {"Retry-After": retry_after}
            with patch.object(http, "request", return_value=response) as request, \
                 patch("src.pop_lab_background.time.sleep") as sleep:
                with self.assertRaises(BackgroundError): store._api(method, suffix)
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


class AuthorizationResumeTests(unittest.TestCase):
    def setUp(self):
        self.clock = datetime(2026, 12, 22, 4, 30, tzinfo=timezone.utc)
        self.store, self.http = fixture()
        self.old = {**credentials(), "issued_at": self.clock.timestamp()-3600}
        with patch("src.pop_lab_background._now", return_value=self.clock), \
             patch("src.pop_lab_background.time.time", return_value=self.clock.timestamp()):
            manifest = self.store.submit(["XSP"], SETTINGS, self.old, "owner")
            self.stopped = self.store._mutate_manifest(manifest["job_id"], lambda m: {
                **m, "status": "failed", "error": "E*TRADE authorization rejected; reconnect and submit a new scan.",
                "run_url": "https://github.com/G-enterpriseGroup/Screeners/actions/runs/123"})
        self.fresh = {**self.old, "oauth_token": "new-private-oauth", "oauth_token_secret": "new-private-secret",
                      "issued_at": self.clock.timestamp()-60}

    def resume(self, credentials=None, **kwargs):
        options = {"credentials": self.fresh if credentials is None else credentials,
                   "vaultkey": "owner", "environment": "live", **kwargs}
        with patch("src.pop_lab_background._now", return_value=self.clock), \
             patch("src.pop_lab_background.time.time", return_value=self.clock.timestamp()):
            return self.store.resume(self.stopped, **options)

    def assert_rejected_unchanged(self, credentials=None, **kwargs):
        before = self.store.get_manifest(self.stopped["job_id"])
        files = deepcopy(self.http.files)
        self.http.calls.clear()
        with self.assertRaises(BackgroundError) as raised:
            self.resume(credentials, **kwargs)
        self.assertEqual(self.store.get_manifest(self.stopped["job_id"]), before)
        self.assertEqual(self.http.files, files)
        self.assertFalse(any(method != "GET" for method, _, _ in self.http.calls))
        for key in ("oauth_token", "oauth_token_secret", "consumer_secret"):
            self.assertNotIn(self.fresh[key], str(raised.exception))

    def test_rotated_authorization_preserves_checkpoint_criteria_cursors_and_old_request(self):
        job = start_job(["XSP"], SETTINGS)
        job.advance(RecordedClosingClient(), now=NOW, max_reads=3, max_models=1)
        with job._connect() as db:
            before_sql = tuple(db.iterdump())
        self.stopped = self.store.checkpoint(self.stopped, job, "safe saved log", status="failed")
        original_path = self.store._job_path(self.stopped["job_id"], "request")
        original_cipher = deepcopy(self.http.files[original_path])
        original_request = self.store.load_document(original_path)
        resumed = self.resume()
        self.assertEqual(resumed["job_id"], self.stopped["job_id"])
        self.assertEqual(resumed["generation"], self.stopped["generation"]+1)
        for key in ("settings", "symbols", "signature", "scan_signature", "checkpoint", "summary"):
            self.assertEqual(resumed[key], self.stopped[key])
        self.assertEqual(resumed["previous_run_ids"], ["123"])
        self.assertEqual(self.http.files[original_path], original_cipher)
        self.assertEqual(self.store.load_document(original_path), original_request)
        next_request = self.store.load_document(self.store._job_path(resumed["job_id"], resumed["request"]))
        self.assertEqual(next_request["credentials"]["oauth_token"], self.fresh["oauth_token"])
        self.assertEqual(next_request["expires_at"], "2026-12-22T05:00:00+00:00")
        self.assertEqual(resumed["expires_at"], next_request["expires_at"])
        restored = self.store.restore_job(resumed)
        with restored._connect() as db:
            self.assertEqual(tuple(db.iterdump()), before_sql)
        self.assertEqual(self.store.log_text(resumed), "safe saved log")
        with self.assertRaisesRegex(BackgroundError, "generation"):
            self.store.cancel(self.stopped)
        for value in (self.fresh["oauth_token"], self.fresh["oauth_token_secret"], self.fresh["consumer_secret"]):
            self.assertNotIn(value, repr(self.http.files))
            self.assertNotIn(value, json.dumps(resumed))
        dispatch = [kwargs["json"]["inputs"] for method, suffix, kwargs in self.http.calls if suffix.endswith("/dispatches")]
        self.assertTrue(all(value == {"job_id": resumed["job_id"]} for value in dispatch))

    def test_current_credentials_require_owner_scope_same_production_environment_and_app(self):
        for kwargs in ({"vaultkey": None}, {"vaultkey": ""}, {"vaultkey": "other"},
                       {"environment": None}, {"environment": "sandbox"}):
            with self.subTest(kwargs=kwargs):
                self.assert_rejected_unchanged(**kwargs)
        for key, value in (("environment", "sandbox"), ("consumer_key", "other-app"),
                           ("consumer_secret", "other-app-secret")):
            with self.subTest(key=key):
                self.assert_rejected_unchanged({**self.fresh, key: value})

    def test_missing_invalid_future_and_expired_current_authorizations_are_rejected(self):
        for key in ("consumer_key", "consumer_secret", "oauth_token", "oauth_token_secret", "issued_at"):
            candidate = {k: v for k, v in self.fresh.items() if k != key}
            with self.subTest(missing=key):
                self.assert_rejected_unchanged(candidate)
        for issued in (None, True, "2026-12-22", float("nan"), float("inf"), 0, 10**1000,
                       self.clock.timestamp()+1, self.clock.timestamp()-86400):
            with self.subTest(issued=issued):
                self.assert_rejected_unchanged({**self.fresh, "issued_at": issued})
        for key in ("consumer_key", "consumer_secret", "oauth_token", "oauth_token_secret"):
            for value in (False, 123, "", " "):
                with self.subTest(key=key, value=value):
                    self.assert_rejected_unchanged({**self.fresh, key: value})

    def test_rejected_or_expired_same_token_cannot_gain_time_from_claimed_issue_date(self):
        for error, expiry in (("E*TRADE authorization rejected", "2026-12-22T05:00:00+00:00"),
                              ("", "2026-12-21T05:00:00+00:00")):
            self.stopped = self.store._mutate_manifest(self.stopped["job_id"], lambda m: {**m, "error": error})
            path = self.store._job_path(self.stopped["job_id"], self.stopped.get("request", "request"))
            request = self.store.load_document(path)
            # A synthetic old-date fixture; real requests stay immutable in the API.
            self.store.save_document(path, {**request, "expires_at": expiry})
            for candidate in ({**self.old, "issued_at": self.clock.timestamp()-1},
                              {**self.fresh, "oauth_token": self.old["oauth_token"]},
                              {**self.fresh, "oauth_token_secret": self.old["oauth_token_secret"]}):
                with self.subTest(error=error, token_changed=candidate["oauth_token"] != self.old["oauth_token"]):
                    self.assert_rejected_unchanged(candidate)
        resumed = self.resume()
        self.assertEqual(resumed["expires_at"], "2026-12-22T05:00:00+00:00")

    def test_valid_unchanged_authorization_keeps_original_request_and_expiry(self):
        self.stopped = self.store._mutate_manifest(self.stopped["job_id"], lambda m: {**m, "error": ""})
        path = self.store._job_path(self.stopped["job_id"], "request")
        original = deepcopy(self.http.files[path])
        resumed = self.resume({**self.old, "issued_at": self.clock.timestamp()-1})
        self.assertNotIn("request", resumed)
        self.assertEqual(self.http.files[path], original)
        self.assertEqual(resumed["expires_at"], self.stopped["expires_at"])

    def test_new_authorization_save_failure_and_stale_generation_do_not_mutate_manifest(self):
        with patch.object(self.store, "ensure_document", side_effect=BackgroundError("request save unavailable")):
            self.assert_rejected_unchanged()
        resumed = self.resume()
        self.assertEqual(resumed["generation"], 2)
        self.assert_rejected_unchanged()

    def test_recorded_comparisons_reject_authorization_without_enqueuing(self):
        store, http, source, _ = RecordedComparisonTests.source()
        created = store.submit_recorded(source, ["XSP"], source["settings"], "owner")
        stopped = store.cancel(created)
        before, files = deepcopy(stopped), deepcopy(http.files)
        with self.assertRaisesRegex(BackgroundError, "must not receive"):
            store.resume(stopped, credentials=credentials(), vaultkey="owner", environment="live")
        self.assertEqual(store.get_manifest(stopped["job_id"]), before)
        self.assertEqual(http.files, files)


class RecordedComparisonTests(unittest.TestCase):
    @staticmethod
    def source(symbols=None):
        from src.pop_lab_jobs import start_job
        from tests.test_pop_lab_jobs import RecordedClosingClient
        store, http = fixture()
        symbols = symbols or ["XSP"]
        settings = {**SETTINGS, "scan_depth": "Deep"}
        manifest = store.submit(symbols, settings, credentials(), "owner")
        job = start_job(symbols, settings)
        client = RecordedClosingClient(fail_symbols=("MISS",))
        for _ in range(12):
            summary = job.advance(client, max_reads=4, max_models=500, seconds=1., now=NOW)
            if summary["state"] not in {"RUNNING", "PAUSED"}: break
        manifest = store.checkpoint(manifest, job, "original source log", status="complete")
        return store,http,manifest,job

    def test_new_request_has_bound_origin_and_no_credentials_or_raw_pointer_copy(self):
        from src.pop_lab_background import comparison_signature
        store,http,source,original = self.source()
        originals={path:deepcopy(value) for path,value in http.files.items() if source["job_id"] in path}
        settings={**source["settings"],"min_pop":80,"min_rr":.2}
        created=store.submit_recorded(source,["XSP"],settings,"owner")
        request=store.load_document(store._job_path(created["job_id"],"request"))
        self.assertEqual(created["kind"],"recorded_comparison")
        self.assertNotEqual(created["job_id"],source["job_id"])
        self.assertNotEqual(created["signature"],source["signature"])
        self.assertEqual(created["signature"],comparison_signature(request["recorded_source"],["XSP"],settings))
        for key in ("credentials","environment","expires_at"):
            self.assertNotIn(key,request)
        self.assertEqual(created["raw_cache"],[])
        self.assertEqual(created["raw_cache_count"],0)
        self.assertEqual(request["recorded_source"]["checkpoint"],source["checkpoint"])
        for path,value in originals.items():self.assertEqual(http.files[path],value)
        self.assertTrue(Path(original.path).is_file())
        with self.assertRaises(BackgroundError):store.submit_recorded(source,["XSP"],settings,"owner")

    def test_owner_active_stale_order_scope_and_version_rejections(self):
        store,_,source,_=self.source(["XSP","MISS"])
        for snapshot,symbols,settings,owner in (
            (source,["XSP","MISS"],source["settings"],"someone-else"),
            ({**source,"checkpoint":"checkpoint-"+"a"*32},["XSP","MISS"],source["settings"],"owner"),
            (source,["MISS","XSP"],source["settings"],"owner"),
            (source,["XSP","MISS"],{**source["settings"],"max_dte":90},"owner"),
            (source,["XSP","MISS"],{**source["settings"],"allow_closing":False},"owner")):
            with self.subTest(owner=owner,symbols=symbols),self.assertRaises(BackgroundError):
                store.submit_recorded(snapshot,symbols,settings,owner)
        running=store._mutate_manifest(source["job_id"],lambda m:{**m,"status":"running"})
        with self.assertRaises(BackgroundError):store.submit_recorded(running,["XSP","MISS"],source["settings"],"owner")
        source=store._mutate_manifest(source["job_id"],lambda m:{**m,"status":"complete","engine_schema":999})
        with self.assertRaises(BackgroundError):store.submit_recorded(source,["XSP","MISS"],source["settings"],"owner")

    def test_same_comparison_reservation_blocks_interleaved_pre_manifest_submit(self):
        store,http,source,_=self.source()
        original=store.save_document; checked=[False]
        def interleave(path,data):
            if data.get("kind") == "recorded_comparison" and path.endswith("/request.enc") and not checked[0]:
                checked[0]=True
                with self.assertRaisesRegex(BackgroundError,"matching recorded comparison"):
                    store.submit_recorded(source,["XSP"],source["settings"],"owner")
            return original(path,data)
        with patch.object(store,"save_document",side_effect=interleave):
            created=store.submit_recorded(source,["XSP"],source["settings"],"owner")
        self.assertTrue(checked[0])
        self.assertEqual(len([p for p in http.files if p.endswith("/request.enc")]),2)
        self.assertEqual(created["status"],"queued")

    def test_incompatible_quick_mode_is_safe_error_before_new_dispatch(self):
        store,http,source,_=self.source()
        before=len([call for call in http.calls if call[0]=="POST"])
        with self.assertRaises(BackgroundError):
            store.submit_recorded(source,["XSP"],{**source["settings"],"scan_depth":"Quick"},"owner")
        self.assertEqual(len([call for call in http.calls if call[0]=="POST"]),before)

    def test_class_alias_raw_filter_preserves_original_wire_arguments_and_digest(self):
        for canonical,wire in (("BRK-B","BRK.B"),("BF-B","BF.B")):
            store,_=fixture()
            manifest=store.submit([canonical],SETTINGS,credentials(),"owner")
            manifest=store._mutate_manifest(manifest["job_id"],lambda m:{**m,"status":"running","lease":"worker"})
            recorder=RawMarketRecorder(store,manifest);self.addCleanup(recorder.close)
            arguments={"args":["/v1/market/quote/"+wire,{"detailFlag":"ALL"}],"kwargs":{}}
            response={"observed_wire_symbol":wire,"last":100.}
            recorder.record("quote",arguments,response,NOW.isoformat())
            saved=recorder.flush(manifest)
            records=list(store.source_backlog(saved,canonical))
            self.assertEqual(len(records),1)
            self.assertEqual(records[0]["arguments"],arguments)
            self.assertEqual(records[0]["response"],response)
            self.assertEqual(records[0]["response_sha256"],hashlib.sha256(_canonical(response)).hexdigest())
            # Legacy metadata can omit receipt symbols; hash and wire bytes stay authoritative.
            pointer=dict(saved["raw_cache"][0]);document=store.load_document(pointer["path"])
            for receipt in document["receipts"]:receipt.pop("symbols",None)
            pointer["sha256"]=hashlib.sha256(_canonical(document)).hexdigest()
            pointer["path"]=store._job_path(saved["job_id"],"raw-"+str(pointer["generation"])+"-"+pointer["sha256"])
            pointer["symbols"]=[wire]
            store.save_document(pointer["path"],document)
            saved=store._mutate_manifest(saved["job_id"],lambda m:{**m,"raw_cache":[pointer]})
            self.assertEqual(list(store.source_backlog(saved,canonical))[0]["arguments"],arguments)
            self.assertEqual(list(store.source_backlog(saved,canonical.replace("-",""))),[])
            self.assertEqual(list(store.source_backlog(saved,canonical[:-1]+"A")),[])

    def test_app_validation_cleans_only_its_new_private_copies(self):
        import tempfile
        store,_,source,original=self.source()
        made=[];create=tempfile.mkdtemp
        def capture(*args,**kwargs):
            value=create(*args,**kwargs)
            if kwargs.get("prefix") in {"pop-recorded-source-","raj-pop-recorded-"}:made.append(Path(value))
            return value
        with patch("src.pop_lab_background.tempfile.mkdtemp",side_effect=capture):
            store.submit_recorded(source,["XSP"],source["settings"],"owner")
        self.assertEqual(len(made),2)
        self.assertTrue(all(not folder.exists() for folder in made))
        self.assertTrue(Path(original.path).is_file())

    def test_pin_stays_immutable_after_source_continues_and_comparison_resumes_without_oauth(self):
        store,_,source,job=self.source()
        created=store.submit_recorded(source,["XSP"],source["settings"],"owner")
        pin=created["recorded_source"]
        store.checkpoint(source,job,"source continued",status="partial")
        old=store.restore_recorded_source(pin,source["scope"])
        self.assertEqual(old.signature(),job.signature())
        paused=store._mutate_manifest(created["job_id"],lambda m:{**m,"status":"partial"})
        with patch("src.pop_lab_background._now",return_value=datetime(2099,1,1,tzinfo=timezone.utc)):
            resumed=store.resume(paused)
        self.assertEqual(resumed["generation"],2)
        self.assertEqual(resumed["recorded_source"],pin)
        request=store.load_document(store._job_path(resumed["job_id"],"request"))
        self.assertNotIn("credentials",request)


class CheckpointStorageTests(unittest.TestCase):
    """Chunk storage tests use real SQLite and an in-memory Contents API only."""

    def test_larger_checkpoints_reduce_uploads_and_restore_old_one_mib_chunks(self):
        path = Path(self.directory.name)/"compatibility.sqlite"
        path.write_bytes(os.urandom(8*1024*1024+731))
        prefix = "pop-lab/v1/checkpoints/chunks/"
        with patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES",1024*1024):
            legacy = self.store._publish_sqlite_checkpoint(path)
        old_puts = sum(p.startswith(prefix) for p in self.http.put_paths)
        self.assertEqual(old_puts,9)
        # A fresh reader must accept the existing 1 MiB descriptor unchanged.
        reader = BackgroundStore(self.store.config,self.http)
        old_copy = Path(self.directory.name)/"old-restored.sqlite"
        reader._restore_sqlite_checkpoint(legacy,old_copy)
        self.assertEqual(self.digest(path),self.digest(old_copy))
        current = self.store._publish_sqlite_checkpoint(path)
        new_puts = sum(p.startswith(prefix) for p in self.http.put_paths)-old_puts
        self.assertLessEqual(new_puts,3)
        self.assertEqual(current["chunk_bytes"],4*1024*1024)
        self.assertEqual(len(current["chunks"]),3)
        new_copy = Path(self.directory.name)/"new-restored.sqlite"
        reader._restore_sqlite_checkpoint(current,new_copy)
        self.assertEqual(self.digest(path),self.digest(new_copy))
        self.assertLess(max(self.http.put_sizes),11_000_000)
        # A declared arbitrary block size must not relax size/count validation.
        with self.assertRaises(ValueError):
            reader._restore_sqlite_checkpoint({**current,"chunk_bytes":2*1024*1024},new_copy)

    class GitHub(MemoryGitHub):
        def __init__(self):
            super().__init__()
            self.put_sizes, self.put_paths, self.get_paths = [], [], []

        def request(self, method, url, **kwargs):
            suffix = url.split("/Screeners", 1)[1]
            if not suffix.startswith("/contents/"):
                return super().request(method, url, **kwargs)
            path = suffix[len("/contents/"):]
            self.calls.append((method, suffix, {}))
            if method == "GET":
                self.get_paths.append(path)
                files = self.commits.get(kwargs.get("params", {}).get("ref"), self.files)
                return Response(200, files[path]) if path in files else Response(404)
            data = kwargs["json"]
            old = self.files.get(path)
            if data.get("sha") != (old or {}).get("sha"):
                return Response(409)
            self.put_paths.append(path)
            self.put_sizes.append(len(_canonical(data)))
            sha = hashlib.sha1(data["content"].encode()).hexdigest()
            record = {"encoding": "base64", "content": data["content"], "sha": sha}
            self.files[path] = record
            commit = hashlib.sha1((sha+str(len(self.calls))).encode()).hexdigest()
            # Read-back verification asks for the single file written by this commit.
            self.commits[commit] = {path: record}
            return Response(201, {"commit": {"sha": commit}})

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pop-checkpoint-test-")
        self.addCleanup(self.directory.cleanup)
        self.http = self.GitHub()
        self.store = BackgroundStore(BackgroundConfig("synthetic-token", Fernet.generate_key().decode()), self.http)

    def track(self, job):
        import shutil
        self.addCleanup(lambda: shutil.rmtree(Path(job.path).parent, ignore_errors=True))
        return job

    def job(self, blocks=0, closing=False):
        job = self.track(start_job(["XSP"], {**SETTINGS, "scan_depth": "Deep"}))
        if closing:
            for _ in range(12):
                if job.advance(RecordedClosingClient(), max_reads=4, now=NOW)["state"] == "COMPLETE":
                    break
        if blocks:
            with job._connect() as connection:
                connection.execute("CREATE TABLE synthetic_checkpoint_noise(id INTEGER PRIMARY KEY, payload BLOB)")
                for number in range(blocks):
                    connection.execute("INSERT INTO synthetic_checkpoint_noise VALUES (?,?)", (number+1, os.urandom(1024*1024)))
        return job

    def saved(self, blocks=0, closing=False):
        job = self.job(blocks, closing)
        manifest = self.store.submit(["XSP"], {**SETTINGS, "scan_depth": "Deep"}, credentials(), "owner")
        saved = self.store.checkpoint(manifest, job, "original log", status="partial")
        return saved, job

    @staticmethod
    def digest(path):
        with Path(path).open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()

    def test_large_real_sqlite_has_bounded_puts_exact_roundtrip_and_incremental_tail(self):
        saved, job = self.saved(blocks=37)
        parent = self.store.load_document(self.store._job_path(saved["job_id"], saved["checkpoint"]))
        descriptor = parent["sqlite"]
        self.assertGreater(descriptor["bytes"], 36_000_000)
        self.assertEqual(descriptor["format"], "pop-lab-sqlite-bundles-v1")
        self.assertEqual(len(descriptor["bundles"]), 5)
        self.assertLess(max(self.http.put_sizes), 43_000_000)
        restored = self.track(self.store.restore_job(saved))
        self.assertEqual(self.digest(restored.path), descriptor["sha256"])
        with job._connect() as before, restored._connect() as after:
            self.assertEqual(list(before.execute("SELECT id,payload FROM synthetic_checkpoint_noise")),
                             list(after.execute("SELECT id,payload FROM synthetic_checkpoint_noise")))
        chunk_prefix = "pop-lab/v1/checkpoints/bundles/"
        puts = sum(path.startswith(chunk_prefix) for path in self.http.put_paths)
        reads = sum(path.startswith(chunk_prefix) for path in self.http.get_paths)
        saved = self.store.checkpoint(saved, job, "unchanged")
        self.assertEqual(sum(path.startswith(chunk_prefix) for path in self.http.put_paths), puts)
        self.assertEqual(sum(path.startswith(chunk_prefix) for path in self.http.get_paths), reads)
        with job._connect() as connection:
            with connection.blobopen("synthetic_checkpoint_noise", "payload", 37) as blob:
                blob.seek(1024*1024-4096)
                blob.write(os.urandom(4096))
        saved = self.store.checkpoint(saved, job, "tail changed")
        changed = sum(path.startswith(chunk_prefix) for path in self.http.put_paths)-puts
        self.assertGreater(changed, 0)
        self.assertLessEqual(changed, 4)
        changed_parent = self.store.load_document(self.store._job_path(saved["job_id"], saved["checkpoint"]))
        self.assertEqual(self.digest(self.track(self.store.restore_job(saved)).path), changed_parent["sqlite"]["sha256"])
        self.assertLess(max(self.http.put_sizes), 43_000_000)

    def test_direct_chunk_roundtrip_is_exact_and_fresh_store_verifies_existing_objects(self):
        import base64
        import zlib
        path = Path(self.directory.name)/"source.sqlite"
        path.write_bytes(os.urandom(2*1024*1024+731))
        descriptor = self.store._publish_sqlite_checkpoint(path)
        # Content addresses bind raw bytes, independent of valid zlib encodings.
        pointer = descriptor["chunks"][0]
        data = self.store.load_document(pointer["path"])
        raw = base64.b64decode(data["content"])
        data["content"] = base64.b64encode(zlib.compress(zlib.decompress(raw), 1)).decode()
        self.store.save_document(pointer["path"], data)
        other = BackgroundStore(self.store.config, self.http)
        puts = len(self.http.put_paths)
        self.assertEqual(other._publish_sqlite_checkpoint(path), descriptor)
        self.assertEqual(len(self.http.put_paths), puts)

        restored = Path(self.directory.name)/"restored.sqlite"
        other._restore_sqlite_checkpoint(descriptor, restored)
        self.assertEqual(self.digest(restored), self.digest(path))
        self.assertEqual(restored.stat().st_mode & 0o777, 0o600)
        resumed = BackgroundStore(self.store.config, self.http)
        resumed._restore_sqlite_checkpoint(descriptor, restored)
        reads, puts = len(self.http.get_paths), len(self.http.put_paths)
        self.assertEqual(resumed._publish_sqlite_checkpoint(restored), descriptor)
        self.assertEqual(len(self.http.get_paths), reads)
        self.assertEqual(len(self.http.put_paths), puts)

    def test_chunk_cache_retains_a_complete_snapshot_above_2048_objects(self):
        path=Path(self.directory.name)/"many-chunks.sqlite"
        path.write_bytes(os.urandom(2050*4096))
        restored=Path(self.directory.name)/"many-chunks-restored.sqlite"
        with patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES",4096):
            descriptor=self.store._publish_sqlite_checkpoint(path)
            reader=BackgroundStore(self.store.config,self.http)
            reader._restore_sqlite_checkpoint(descriptor,restored)
            self.assertEqual(len(reader._verified_checkpoint_chunks),2050)
            before=len(self.http.calls)
            self.assertEqual(reader._publish_sqlite_checkpoint(restored),descriptor)
            self.assertEqual(len(self.http.calls),before)
            with restored.open("r+b") as stream:
                stream.seek(1025*4096);value=stream.read(1)
                stream.seek(1025*4096);stream.write(bytes([value[0]^1]))
            with patch.object(reader,"_ensure_sqlite_chunk",wraps=reader._ensure_sqlite_chunk) as ensure:
                changed=reader._publish_sqlite_checkpoint(restored)
                self.assertEqual(ensure.call_count,1)
            self.assertEqual(len(reader._verified_checkpoint_chunks),2050)
            self.assertEqual(changed["sha256"],self.digest(restored))
            previous=reader._verified_checkpoint_chunks
            for index in (0,1900):
                with restored.open("r+b") as stream:
                    stream.seek(index*4096);value=stream.read(1)
                    stream.seek(index*4096);stream.write(bytes([value[0]^1]))
            ensure=reader._ensure_sqlite_chunk
            calls=[]
            def interrupted(path,raw,digest):
                calls.append(digest)
                if len(calls)==2: raise BackgroundError("middle publication interrupted")
                return ensure(path,raw,digest)
            with patch.object(reader,"_ensure_sqlite_chunk",side_effect=interrupted):
                with self.assertRaisesRegex(BackgroundError,"middle publication"):
                    reader._publish_sqlite_checkpoint(restored)
            self.assertIs(reader._verified_checkpoint_chunks,previous)
            with self.assertRaises(ValueError):
                reader._restore_sqlite_checkpoint({**changed,"sha256":"0"*64},path)
            self.assertIs(reader._verified_checkpoint_chunks,previous)

    def test_bundle_cache_and_pointers_retain_only_the_complete_large_snapshot(self):
        path=Path(self.directory.name)/"many-bundles.sqlite"
        path.write_bytes(os.urandom(2050*2*4096))
        restored=Path(self.directory.name)/"many-bundles-restored.sqlite"
        with patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES",4096):
            descriptor=self.store._publish_sqlite_bundles(path)
            reader=BackgroundStore(self.store.config,self.http)
            reader._restore_sqlite_checkpoint(descriptor,restored)
            self.assertEqual(len(reader._verified_checkpoint_bundles),2050)
            self.assertEqual(len(reader._checkpoint_bundle_pointers),2050)
            before=len(self.http.calls)
            with patch("src.pop_lab_background.zlib.compress",side_effect=AssertionError("Unchanged blocks must not recompress")):
                self.assertEqual(reader._publish_sqlite_bundles(restored),descriptor)
            self.assertEqual(len(self.http.calls),before)
            with restored.open("r+b") as stream:
                stream.seek(2100*4096);value=stream.read(1)
                stream.seek(2100*4096);stream.write(bytes([value[0]^1]))
            with patch.object(reader,"_ensure_sqlite_bundle",wraps=reader._ensure_sqlite_bundle) as ensure:
                changed=reader._publish_sqlite_bundles(restored)
                self.assertEqual(ensure.call_count,1)
            self.assertEqual(changed["sha256"],self.digest(restored))
            self.assertEqual(len(reader._verified_checkpoint_bundles),2050)
            self.assertEqual(len(reader._checkpoint_bundle_pointers),2050)
            previous=(reader._verified_checkpoint_bundles,reader._checkpoint_bundle_pointers)
            for index in (0,3000):
                with restored.open("r+b") as stream:
                    stream.seek(index*4096);value=stream.read(1)
                    stream.seek(index*4096);stream.write(bytes([value[0]^1]))
            ensure=reader._ensure_sqlite_bundle
            calls=[]
            def interrupted(path,data,digest):
                calls.append(digest)
                if len(calls)==2: raise BackgroundError("middle bundle publication interrupted")
                return ensure(path,data,digest)
            with patch.object(reader,"_ensure_sqlite_bundle",side_effect=interrupted):
                with self.assertRaisesRegex(BackgroundError,"middle bundle"):
                    reader._publish_sqlite_bundles(restored)
            self.assertIs(reader._verified_checkpoint_bundles,previous[0])
            self.assertIs(reader._checkpoint_bundle_pointers,previous[1])
            with self.assertRaises(ValueError):
                reader._restore_sqlite_checkpoint({**changed,"sha256":"0"*64},path)
            self.assertIs(reader._verified_checkpoint_bundles,previous[0])
            self.assertIs(reader._checkpoint_bundle_pointers,previous[1])

    def test_failed_parent_cas_does_not_replace_complete_object_caches(self):
        saved,job=self.saved()
        names=("_verified_checkpoint_chunks","_verified_checkpoint_bundles","_checkpoint_bundle_pointers")
        previous={name:getattr(self.store,name,None) for name in names}
        with job._connect() as connection:
            connection.execute("CREATE TABLE parent_failure_fixture(value BLOB)")
            connection.execute("INSERT INTO parent_failure_fixture VALUES (?)",(os.urandom(4096),))
        with patch.object(self.store,"_mutate_manifest",side_effect=BackgroundError("parent CAS interrupted")):
            with self.assertRaisesRegex(BackgroundError,"parent CAS"):
                self.store.checkpoint(saved,job,"must not replace verified parent")
        latest=self.store.get_manifest(saved["job_id"])
        self.assertEqual((latest["checkpoint"],latest["log"]),(saved["checkpoint"],saved["log"]))
        for name in names:
            self.assertIs(getattr(self.store,name,None),previous[name])

    def test_bundles_reduce_file_requests_and_reuse_verified_objects(self):
        path = Path(self.directory.name)/"source-bundled.sqlite"
        path.write_bytes(os.urandom(32*1024*1024))
        old = self.store._publish_sqlite_checkpoint(path)
        legacy_writes = sum(p.startswith("pop-lab/v1/checkpoints/chunks/") for p in self.http.put_paths)
        descriptor = self.store._publish_sqlite_bundles(path)
        bundle_writes = sum(p.startswith("pop-lab/v1/checkpoints/bundles/") for p in self.http.put_paths)
        self.assertEqual((legacy_writes,bundle_writes),(8,4))
        self.assertEqual(old["sha256"],descriptor["sha256"])
        restored = Path(self.directory.name)/"bundle-restored.sqlite"
        fresh = BackgroundStore(self.store.config,self.http)
        before = len(self.http.get_paths)
        fresh._restore_sqlite_checkpoint(descriptor,restored)
        self.assertEqual(len(self.http.get_paths)-before,4)
        self.assertEqual(self.digest(path),self.digest(restored))
        before = len(self.http.calls)
        with patch("src.pop_lab_background.zlib.compress",side_effect=AssertionError("Verified unchanged blocks must not recompress")):
            self.assertEqual(fresh._publish_sqlite_bundles(restored),descriptor)
        self.assertEqual(len(self.http.calls),before)
        self.assertLess(max(self.http.put_sizes),22_000_000)

    def test_rule_service_timeout_falls_back_to_cached_individual_chunks(self):
        path=Path(self.directory.name)/"rule-timeout.sqlite"
        path.write_bytes(os.urandom(10*1024*1024))
        legacy=self.store._publish_sqlite_checkpoint(path)
        restored=Path(self.directory.name)/"rule-timeout-copy.sqlite"
        self.store._restore_sqlite_checkpoint(legacy,restored)
        with path.open("r+b") as stream:
            stream.seek(-1,2);changed=bytes([stream.read(1)[0]^1])
            stream.seek(-1,2);stream.write(changed)
        original_request=self.http.request
        denied=[]
        def request(method,url,**kwargs):
            if method=="PUT" and "/checkpoints/bundles/" in url:
                denied.append(url)
                response=Response(403,{"message":"The rule did not run because of a timeout."})
                response.headers={"X-RateLimit-Remaining":"3998"}
                return response
            return original_request(method,url,**kwargs)
        before=len(self.http.put_paths)
        with patch.object(self.http,"request",side_effect=request):
            descriptor=self.store._publish_sqlite_bundles(path)
            self.assertEqual(descriptor["format"],"pop-lab-sqlite-chunks-v1")
            self.assertEqual(len(denied),1)
            # The two unchanged 4 MiB blocks retain their verified content addresses.
            self.assertEqual(len(self.http.put_paths)-before,1)
            self.assertEqual(descriptor["chunks"][:2],legacy["chunks"][:2])
            self.store._restore_sqlite_checkpoint(descriptor,restored)
            self.assertEqual(self.digest(path),self.digest(restored))
            self.assertEqual(self.store._publish_sqlite_bundles(path),descriptor)
            self.assertEqual(len(denied),1)
        self.assertTrue(self.store.fork_for_checkpoint(session=self.http)._checkpoint_use_chunks)

    def test_other_provider_denials_preserve_verified_checkpoint_and_never_fallback(self):
        saved,job=self.saved()
        with job._connect() as connection:
            connection.execute("CREATE TABLE denied_fixture(value BLOB)")
            connection.execute("INSERT INTO denied_fixture VALUES (?)",(os.urandom(1024*1024),))
        cases=[{"category":"permission","method":"PUT","provider_message":"The rule did not run because of a timeout."},
               {"category":"primary_rate","method":"PUT","provider_message":"The rule did not run because of a timeout."},
               {"category":"secondary_rate","method":"PUT","provider_message":"The rule did not run because of a timeout."},
               {"category":"unknown_denied","method":"GET","provider_message":"The rule did not run because of a timeout."},
               {"category":"unknown_denied","method":"PUT","provider_message":"Repository rule rejected this file."}]
        for diagnostic in cases:
            with self.subTest(diagnostic=diagnostic), \
                 patch.object(self.store,"_ensure_sqlite_bundle",side_effect=BackgroundError("denied",diagnostic=diagnostic)), \
                 patch.object(self.store,"_publish_sqlite_checkpoint",side_effect=AssertionError("Other denials cannot change transport")):
                with self.assertRaisesRegex(BackgroundError,"denied"):
                    self.store.checkpoint(saved,job,"must retain prior snapshot")
            latest=self.store.get_manifest(saved["job_id"])
            for key in ("checkpoint","log","summary","settings","signature","generation"):
                self.assertEqual(latest[key],saved[key])
            self.assertFalse(getattr(self.store,"_checkpoint_use_chunks",False))

    def test_previous_four_chunk_bundle_descriptor_still_restores(self):
        path=Path(self.directory.name)/"old-four-block-bundle.sqlite"
        path.write_bytes(b"".join(bytes([i])*4*1024*1024 for i in range(4)))
        with patch("src.pop_lab_background._CHECKPOINT_BUNDLE_CHUNKS",4):
            descriptor=self.store._publish_sqlite_bundles(path)
        self.assertEqual(descriptor["bundle_chunks"],4)
        restored=Path(self.directory.name)/"old-four-block-restored.sqlite"
        self.store._restore_sqlite_checkpoint(descriptor,restored)
        self.assertEqual(self.digest(path),self.digest(restored))

    def test_restored_legacy_transport_is_reused_only_for_its_own_job(self):
        self.store._checkpoint_use_chunks=True
        saved,job=self.saved(blocks=9)
        self.store._checkpoint_use_chunks=False
        reader=BackgroundStore(self.store.config,self.http)
        restored=self.track(reader.restore_job(saved))
        publisher=reader.fork_for_checkpoint(session=self.http)
        before=sum("/checkpoints/chunks/" in path for path in self.http.put_paths)
        with patch.object(publisher,"_publish_sqlite_bundles",side_effect=AssertionError("Do not migrate a restored legacy job")):
            updated=publisher.checkpoint(saved,restored,"same transport",status="partial")
        self.assertEqual(sum("/checkpoints/chunks/" in path for path in self.http.put_paths),before)
        descriptor=publisher.load_document(publisher._job_path(updated["job_id"],updated["checkpoint"]))["sqlite"]
        self.assertEqual(descriptor["format"],"pop-lab-sqlite-chunks-v1")
        again=self.track(reader.restore_job(updated))
        self.assertEqual(self.digest(again.path),descriptor["sha256"])
        self.assertEqual(again.query(),job.query())
        fresh=self.job()
        request=publisher.submit(["XSP"],{**SETTINGS,"scan_depth":"Deep"},credentials(),"fresh-owner")
        result=publisher.checkpoint(request,fresh,"fresh default",status="partial")
        descriptor=publisher.load_document(publisher._job_path(result["job_id"],result["checkpoint"]))["sqlite"]
        self.assertEqual((descriptor["format"],descriptor["bundle_chunks"]),("pop-lab-sqlite-bundles-v1",2))

    def test_bundle_descriptor_and_individual_chunks_reject_corruption(self):
        import base64
        import zlib
        path = Path(self.directory.name)/"bundle-corruption.sqlite"
        path.write_bytes(b"".join(bytes([index])*4*1024*1024 for index in range(4))+b"tail"*4+b"!")
        descriptor = self.store._publish_sqlite_bundles(path)
        output = Path(self.directory.name)/"bundle-corruption-restored.sqlite"
        for mutate in (lambda d:d["bundles"].reverse(),lambda d:d["bundles"].pop(),
                       lambda d:d["bundles"][0].update(path="pop-lab/v1/checkpoints/bundles/"+"0"*64+".enc"),
                       lambda d:d["bundles"][0].update(bytes=1),lambda d:d.update(bundle_chunks=3),
                       lambda d:d.update(chunk_bytes=1024*1024),lambda d:d.update(bytes=True),
                       lambda d:d.update(sha256="0"*64)):
            bad=deepcopy(descriptor);mutate(bad)
            with self.assertRaises((ValueError,BackgroundError)):
                self.store._restore_sqlite_checkpoint(bad,output)
        original=self.store.load_document(descriptor["bundles"][0]["path"])
        for mutate in (lambda d:d["chunks"].reverse(),lambda d:d["chunks"].pop(),
                       lambda d:d["chunks"][0].update(bytes=True),
                       lambda d:d["chunks"][0].update(sha256="0"*64),
                       lambda d:d["chunks"][0].update(content=base64.b64encode(zlib.compress(b"x"*(4*1024*1024+1))).decode()),
                       lambda d:d["chunks"][0].update(content=base64.b64encode(base64.b64decode(d["chunks"][0]["content"])+b"trailing").decode())):
            data=deepcopy(original);mutate(data)
            digest=hashlib.sha256(_canonical(data)).hexdigest()
            bad=deepcopy(descriptor)
            bad["bundles"][0].update(path="pop-lab/v1/checkpoints/bundles/"+digest+".enc",sha256=digest)
            self.store.ensure_document(bad["bundles"][0]["path"],data)
            with self.assertRaises((ValueError,BackgroundError)):
                self.store._restore_sqlite_checkpoint(bad,output)
        record=self.http.files.pop(descriptor["bundles"][0]["path"])
        with self.assertRaises((ValueError,BackgroundError)):
            self.store._restore_sqlite_checkpoint(descriptor,output)
        self.http.files[descriptor["bundles"][0]["path"]]=record

    def test_large_restore_resolves_tree_once_without_bypassing_pinned_readback(self):
        class LargeGitHub(self.GitHub):
            tree_mode = "complete"
            def request(inner,method,url,**kwargs):
                suffix=url.split("/Screeners",1)[1]
                if suffix.startswith("/git/trees/"):
                    inner.calls.append((method,suffix,{}))
                    if inner.tree_mode == "missing": return Response(404)
                    entries=[{"path":path,"type":"blob","sha":value["sha"]} for path,value in inner.files.items()]
                    if inner.tree_mode == "partial": entries=entries[:-1]
                    return Response(200,{"sha":"a"*40,"truncated":inner.tree_mode=="truncated","tree":entries})
                if suffix.startswith("/git/blobs/"):
                    inner.calls.append((method,suffix,{}))
                    value=next((value for value in inner.files.values() if value["sha"]==suffix.rsplit("/",1)[-1]),None)
                    return Response(200,value) if value else Response(404)
                result=super().request(method,url,**kwargs)
                if method == "GET" and result.status_code == 200:
                    value=result.json()
                    if len(value.get("content",""))>1_000_000:
                        return Response(200,{"encoding":"none","sha":value["sha"]})
                return result
        http=LargeGitHub()
        writer=BackgroundStore(self.store.config,http)
        path=Path(self.directory.name)/"legacy-large-restore.sqlite"
        path.write_bytes(os.urandom(32*1024*1024))
        descriptor=writer._publish_sqlite_checkpoint(path)
        restored=Path(self.directory.name)/"tree-resolved.sqlite"
        reader=BackgroundStore(self.store.config,http)
        before=len(http.calls)
        reader._restore_sqlite_checkpoint(descriptor,restored)
        reads=http.calls[before:]
        self.assertEqual(len(reads),9)  # One tree plus eight blobs, versus sixteen per-path reads.
        self.assertEqual(sum(suffix.startswith("/contents/") for _,suffix,_ in reads),0)
        self.assertEqual(self.digest(path),self.digest(restored))
        last=descriptor["chunks"][-1]["path"]
        before=len(http.calls)
        reader._read(last,ref=next(reversed(http.commits)),blob=http.files[last]["sha"])
        self.assertTrue(http.calls[before][1].startswith("/contents/"))
        for mode in ("missing","truncated","partial"):
            http.tree_mode=mode
            before=len(http.calls)
            reader._restore_sqlite_checkpoint(descriptor,restored)
            self.assertEqual(self.digest(path),self.digest(restored))
            count=sum(suffix.startswith("/contents/") for _,suffix,_ in http.calls[before:])
            self.assertEqual(count,1 if mode=="partial" else 8)
        # Tree metadata cannot substitute another path's otherwise valid ciphertext.
        http.tree_mode="complete"
        first=descriptor["chunks"][0]["path"]
        original=http.files[first]
        http.files[first]=http.files[last]
        with self.assertRaises(BackgroundError): reader._restore_sqlite_checkpoint(descriptor,restored)
        http.files[first]=original

    def test_capture_pins_counters_and_rows_while_live_job_advances(self):
        job=self.job()
        with job._connect() as connection:
            connection.execute("CREATE TABLE snapshot_fixture(value TEXT)")
            connection.execute("INSERT INTO snapshot_fixture VALUES ('before')")
        manifest=self.store.submit(["XSP"],{**SETTINGS,"scan_depth":"Deep"},credentials(),"owner")
        with self.store.capture_checkpoint(manifest,job) as capture:
            copied=Path(capture.job.path)
            before=deepcopy(capture.summary)
            with job._connect() as connection:
                connection.execute("UPDATE snapshot_fixture SET value='after'")
            for _ in range(4):
                job.advance(RecordedClosingClient(),max_reads=4,now=NOW)
            self.assertGreater(job.summary()["evaluated"],before["evaluated"])
            publisher=self.store.fork_for_checkpoint(session=self.http)
            self.assertIs(publisher._http_gate,self.store._http_gate)
            saved=publisher.publish_checkpoint(manifest,capture,"captured log",status="partial")
            self.assertEqual(saved["summary"],before)
            restored=self.track(self.store.restore_job(saved))
            self.assertEqual(restored.summary()["evaluated"],before["evaluated"])
            with restored._connect() as connection:
                self.assertEqual(connection.execute("SELECT value FROM snapshot_fixture").fetchone()[0],"before")
            with self.assertRaises(BackgroundError):
                publisher.publish_checkpoint({**manifest,"generation":2},capture,"wrong generation")
        self.assertFalse(copied.exists())

    def test_legacy_base64_zlib_restores_normal_and_recorded_paths(self):
        import base64
        import zlib
        saved, job = self.saved(closing=True)
        parent_path = self.store._job_path(saved["job_id"], saved["checkpoint"])
        parent = self.store.load_document(parent_path)
        snapshot = self.track(self.store.restore_job(saved))
        parent["sqlite"] = base64.b64encode(zlib.compress(Path(snapshot.path).read_bytes(), 6)).decode()
        self.store.save_document(parent_path, parent)
        for restored in (self.track(self.store.restore_job(saved)),
                         self.track(self.store.restore_recorded_source(saved, saved["scope"]))):
            self.assertEqual(restored.query(), job.query())
            self.assertEqual(restored.signature(), job.signature())
        descriptor = self.store._publish_sqlite_checkpoint(Path(snapshot.path))
        parent["sqlite"] = descriptor
        self.store.save_document(parent_path, parent)
        self.assertEqual(self.track(self.store.restore_recorded_source(saved, saved["scope"])).query(), job.query())

    def test_descriptor_order_path_size_hash_and_truncation_are_rejected(self):
        saved, job = self.saved(blocks=5)
        parent_path = self.store._job_path(saved["job_id"], saved["checkpoint"])
        original = self.store.load_document(parent_path)
        original["sqlite"] = self.store._publish_sqlite_checkpoint(Path(job.path))
        self.store.save_document(parent_path, original)
        def wrong_path(value): value["chunks"][0]["path"] = "pop-lab/v1/checkpoints/chunks/"+"0"*64+".enc"
        def short_middle(value): value["chunks"][0]["bytes"] -= 1
        changes = [lambda d: d["chunks"].reverse(), lambda d: d["chunks"].pop(), wrong_path, short_middle,
                   lambda d: d.update(bytes=150_000_001), lambda d: d.update(bytes=0),
                   lambda d: d.update(sha256="0"*64), lambda d: d.update(chunk_bytes=1024),
                   lambda d: d.update(bytes=True), lambda d: d.update(format="unknown")]
        for change in changes:
            with self.subTest(change=change):
                bad = deepcopy(original)
                change(bad["sqlite"])
                self.store.save_document(parent_path, bad)
                with self.assertRaises(BackgroundError): self.store.restore_job(saved)
                with self.assertRaises(BackgroundError): self.store.restore_recorded_source(saved, saved["scope"])
        self.store.save_document(parent_path, original)
        self.assertEqual(self.digest(self.track(self.store.restore_job(saved)).path), original["sqlite"]["sha256"])

    def test_missing_corrupt_trailing_and_overexpanded_chunks_fail_closed(self):
        import base64
        import zlib
        path = Path(self.directory.name)/"source.sqlite"
        path.write_bytes(os.urandom(4*1024*1024+9))
        descriptor = self.store._publish_sqlite_checkpoint(path)
        pointer = descriptor["chunks"][0]["path"]
        original = self.store.load_document(pointer)
        modifications = [lambda d: d.update(content=d["content"][:-4]),
            lambda d: d.update(content=base64.b64encode(base64.b64decode(d["content"])+b"trailing").decode()),
            lambda d: d.update(content=base64.b64encode(zlib.compress(b"x"*(4*1024*1024+1))).decode()),
            lambda d: d.update(content=base64.b64encode(zlib.compress(b"x"*(4*1024*1024))).decode()),
            lambda d: d.update(sha256="0"*64), lambda d: d.update(bytes=True)]
        for change in modifications:
            with self.subTest(change=change):
                bad = deepcopy(original); change(bad)
                self.store.save_document(pointer, bad)
                with self.assertRaises((ValueError, BackgroundError)):
                    self.store._restore_sqlite_checkpoint(descriptor, Path(self.directory.name)/"bad.sqlite")
        record = self.http.files.pop(pointer)
        with self.assertRaises(ValueError):
            self.store._restore_sqlite_checkpoint(descriptor, Path(self.directory.name)/"missing.sqlite")
        self.http.files[pointer] = record

    def test_chunked_checkpoint_crosses_legacy_cap_and_checks_real_disk_space(self):
        from src import pop_lab_background as background
        path = Path(self.directory.name)/"larger.sqlite"
        with path.open("wb") as target:
            target.truncate(3*1024*1024)
        with patch.object(background,"_CHECKPOINT_SQLITE_LIMIT",2*1024*1024):
            descriptor = self.store._publish_sqlite_checkpoint(path)
            restored = Path(self.directory.name)/"larger-restored.sqlite"
            self.store._restore_sqlite_checkpoint(descriptor,restored)
            self.assertEqual(self.digest(path),self.digest(restored))
        calls=len(self.http.calls)
        with patch.object(background.shutil,"disk_usage",return_value=SimpleNamespace(free=1024)):
            with self.assertRaisesRegex(BackgroundError,"temporary disk space"):
                self.store._restore_sqlite_checkpoint(descriptor,Path(self.directory.name)/"no-space.sqlite")
        self.assertEqual(len(self.http.calls),calls)

    def test_real_sqlite_above_previous_aggregate_cap_roundtrips_without_whole_file_reads(self):
        saved, job = self.saved(closing=True)
        original = deepcopy(self.http.files[self.store._job_path(saved["job_id"], saved["checkpoint"])])
        before_rows = job.query()
        before_near = job.query(qualified=False)
        with job._connect() as connection:
            connection.execute("CREATE TABLE capacity_fixture(payload BLOB)")
            connection.execute("INSERT INTO capacity_fixture VALUES (zeroblob(?))", (151_000_000,))
        connection.close()
        sizes = []
        ensure = self.store._ensure_sqlite_bundle
        def bounded_bundle(path, data, digest):
            sizes.extend(chunk["bytes"] for chunk in data["chunks"])
            self.assertTrue(all(chunk["bytes"] <= 4*1024*1024 for chunk in data["chunks"]))
            self.assertLessEqual(len(data["chunks"]), 2)
            return ensure(path, data, digest)
        with patch.object(Path, "read_bytes", side_effect=AssertionError("Whole-file reads are forbidden")), \
             patch.object(self.store, "_ensure_sqlite_bundle", side_effect=bounded_bundle):
            updated = self.store.checkpoint(saved, job, "large streamed checkpoint", status="partial")
            descriptor = self.store.load_document(self.store._job_path(updated["job_id"], updated["checkpoint"]))["sqlite"]
            restored = self.track(self.store.restore_job(updated))
            self.assertEqual(self.digest(restored.path), descriptor["sha256"])
        self.assertGreater(descriptor["bytes"], 150_000_000)
        self.assertLess(descriptor["bytes"], 512*1024*1024)
        self.assertEqual(descriptor["chunk_bytes"], 4*1024*1024)
        self.assertEqual(len(descriptor["bundles"]), (descriptor["bytes"]+8*1024*1024-1)//(8*1024*1024))
        self.assertEqual(max(sizes), 4*1024*1024)
        self.assertLess(max(self.http.put_sizes), 43_000_000)
        for key in ("job_id", "settings", "symbols", "signature", "scan_signature"):
            self.assertEqual(updated[key], saved[key])
        self.assertEqual(restored.signature(), job.signature())
        self.assertEqual(restored.query(), before_rows)
        self.assertEqual(restored.query(qualified=False), before_near)
        with restored._connect() as connection:
            self.assertEqual(connection.execute("SELECT length(payload) FROM capacity_fixture").fetchone()[0], 151_000_000)
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(self.http.files[self.store._job_path(saved["job_id"], saved["checkpoint"])], original)

    def test_scaled_exact_aggregate_boundary_legacy_and_overcap_preserve_manifest(self):
        import base64
        import zlib
        saved, job = self.saved()
        size = 2*1024*1024
        boundary = Path(self.directory.name)/"boundary.sqlite"
        with boundary.open("wb") as target:
            target.truncate(size)
        with patch("src.pop_lab_background._CHECKPOINT_SQLITE_LIMIT", size):
            descriptor = self.store._publish_sqlite_checkpoint(boundary)
            self.assertEqual(descriptor["bytes"], size)
            restored = Path(self.directory.name)/"boundary-restored.sqlite"
            self.store._restore_sqlite_checkpoint(descriptor, restored)
            self.assertEqual(self.digest(boundary), self.digest(restored))
            packed = base64.b64encode(zlib.compress(b"x"*size)).decode()
            self.store._restore_sqlite_checkpoint(packed, restored)
            self.assertEqual(self.digest(restored), hashlib.sha256(b"x"*size).hexdigest())
            before = len(self.http.calls)
            for value in ({**descriptor, "bytes": size+1}, base64.b64encode(zlib.compress(b"x"*(size+1))).decode()):
                with self.assertRaises(ValueError):
                    self.store._restore_sqlite_checkpoint(value, restored)
            self.assertEqual(len(self.http.calls), before)
            with job._connect() as connection:
                connection.execute("CREATE TABLE over_capacity_fixture(payload BLOB)")
                connection.execute("INSERT INTO over_capacity_fixture VALUES (zeroblob(?))", (size+1,))
            before = len(self.http.calls)
            with patch("src.pop_lab_background.shutil.disk_usage",return_value=SimpleNamespace(free=1024)), \
                 self.assertRaisesRegex(BackgroundError, "temporary disk space"):
                self.store.checkpoint(saved, job, "must not publish")
            self.assertEqual(len(self.http.calls), before)
        latest = self.store.get_manifest(saved["job_id"])
        for key in ("checkpoint", "log", "generation", "signature", "scan_signature", "settings"):
            self.assertEqual(latest[key], saved[key])
        self.assertEqual(self.store.log_text(latest), "original log")

    def test_partial_chunk_publication_does_not_move_checkpoint_or_log_pointer(self):
        saved, job = self.saved()
        previous = self.store.load_document(self.store._job_path(saved["job_id"], saved["checkpoint"]))
        with job._connect() as connection:
            connection.execute("CREATE TABLE synthetic_checkpoint_noise(payload BLOB)")
            connection.execute("INSERT INTO synthetic_checkpoint_noise VALUES (?)", (os.urandom(20*1024*1024),))
        ensure = self.store._ensure_sqlite_bundle
        published = []
        def fail_second(path, data, digest):
            if len(published) == 1: raise BackgroundError("Synthetic interrupted chunk publication")
            ensure(path, data, digest); published.append(path)
        count = len(self.http.put_paths)
        with patch.object(self.store, "_ensure_sqlite_bundle", side_effect=fail_second):
            with self.assertRaisesRegex(BackgroundError, "interrupted"):
                self.store.checkpoint(saved, job, "must not replace")
        latest = self.store.get_manifest(saved["job_id"])
        self.assertEqual(latest["checkpoint"], saved["checkpoint"])
        self.assertEqual(latest["log"], saved["log"])
        self.assertEqual(self.store.log_text(latest), "original log")
        self.assertTrue(all("/checkpoints/bundles/" in path for path in self.http.put_paths[count:]))
        self.assertEqual(self.digest(self.track(self.store.restore_job(latest)).path), previous["sqlite"]["sha256"])
        repaired = self.store.checkpoint(latest, job, "resumed publication")
        self.assertNotEqual(repaired["checkpoint"], latest["checkpoint"])
        self.assertEqual(self.store.log_text(repaired), "resumed publication")

    def test_legacy_trailing_data_truncation_and_expansion_budget_reject(self):
        import base64
        import zlib
        raw = b"x"*(3*1024*1024)
        packed = zlib.compress(raw)
        values = [base64.b64encode(packed+b"trailing").decode(), base64.b64encode(packed[:-1]).decode()]
        for value in values:
            with self.assertRaises(ValueError):
                self.store._restore_sqlite_checkpoint(value, Path(self.directory.name)/"bad.sqlite")
        with patch("src.pop_lab_background._CHECKPOINT_SQLITE_LIMIT", 2*1024*1024):
            with self.assertRaises(ValueError):
                self.store._restore_sqlite_checkpoint(base64.b64encode(packed).decode(), Path(self.directory.name)/"large.sqlite")


class BulkCheckpointReadTests(unittest.TestCase):
    GitHub = CheckpointStorageTests.GitHub
    setUp = CheckpointStorageTests.setUp
    track = CheckpointStorageTests.track
    job = CheckpointStorageTests.job
    saved = CheckpointStorageTests.saved
    digest = staticmethod(CheckpointStorageTests.digest)

    def bulk_fixture(self, bundles=False):
        import base64
        saved, job = self.saved(closing=True)
        with job._connect() as connection:
            connection.execute("CREATE TABLE bulk_fixture(payload BLOB)")
            connection.execute("INSERT INTO bulk_fixture VALUES (?)", (os.urandom(96*1024),))
        with self.store.capture_checkpoint(saved, job) as capture:
            descriptor = (self.store._publish_sqlite_bundles(Path(capture.job.path)) if bundles else
                          self.store._publish_sqlite_checkpoint(Path(capture.job.path)))
        parent_path = self.store._job_path(saved["job_id"], saved["checkpoint"])
        parent = self.store.load_document(parent_path)
        self.store.save_document(parent_path, {**parent, "sqlite": descriptor})
        objects = {}
        for pointer in descriptor.get("chunks", descriptor.get("bundles", [])):
            path = pointer["path"]
            encrypted = base64.b64decode(self.http.files[path]["content"])
            sha = hashlib.sha1(b"blob "+str(len(encrypted)).encode()+b"\0"+encrypted).hexdigest()
            self.http.files[path]["sha"] = sha
            objects[path] = {"sha": sha, "size": len(encrypted), "encrypted": encrypted}
        return saved, job, descriptor, {"objects": objects, "commit": "c"*40, "tree": "d"*40}

    @contextmanager
    def transport(self, reader, metadata, *, object_error=None, git_denial=False, git_mismatch=None):
        state = {"commands": [], "fetches": [], "processes": [], "folders": [], "askpass": []}
        original_request = self.http.request
        def request(method, url, **kwargs):
            suffix = url.split("/Screeners", 1)[1]
            if suffix.startswith(("/git/ref/", "/git/commits/", "/git/trees/")):
                self.http.calls.append((method, suffix, {}))
                if metadata.get("deny"):
                    return Response(metadata["deny"], {"message": "Denied"})
                if suffix.startswith("/git/ref/"):
                    return Response(200, {"object": {"type": "commit", "sha": metadata["commit"]}})
                if suffix.startswith("/git/commits/"):
                    return Response(200, {"sha": metadata["commit"], "tree": {"sha": metadata["tree"]}})
                entries = [{"path": path, "mode": "100644", "type": "blob", "sha": value["sha"], "size": value["size"]}
                           for path, value in metadata["objects"].items()]
                if metadata.get("missing"):
                    entries.pop()
                return Response(200, {"sha": metadata["tree"], "truncated": metadata.get("truncated", False), "tree": entries})
            if suffix.startswith("/git/blobs/"):
                value = next((item for item in self.http.files.values() if item["sha"] == suffix.rsplit("/", 1)[-1]), None)
                self.http.calls.append((method, suffix, {}))
                return Response(200, value) if value else Response(404)
            return original_request(method, url, **kwargs)
        prefix = reader._checkpoint_git_command("/synthetic/git")
        def run(command, directory, environment, *, input=None):
            args = command[len(prefix):]
            state["commands"].append(args)
            self.assertNotIn(reader.config.github_token, repr(command))
            self.assertNotIn(reader.config.runner_key, repr(environment))
            self.assertEqual(environment["GIT_CONFIG_GLOBAL"], os.devnull)
            if args[0] == "init":
                Path(args[-1]).mkdir(); state["folders"].append(Path(directory))
            if args[0] == "fetch":
                self.assertEqual(environment["POP_CHECKPOINT_GIT_TOKEN"], reader.config.github_token)
                home = Path(environment["HOME"])
                self.assertEqual(home.parent, Path(directory).parent)
                self.assertEqual(home.stat().st_mode & 0o777, 0o700)
                self.assertEqual(list(home.iterdir()), [])
                askpass = Path(environment["GIT_ASKPASS"])
                state["askpass"].append(askpass.read_text())
                self.assertNotIn(reader.config.github_token, askpass.read_text())
                self.assertEqual(askpass.stat().st_mode & 0o777, 0o700)
                self.assertEqual(askpass.parent.stat().st_mode & 0o777, 0o700)
                if git_denial:
                    raise BackgroundError("Bulk encrypted checkpoint transfer failed; saved checkpoints are preserved. No alternate transport was attempted.")
                if input is not None:
                    state["fetches"].append(input.decode().splitlines())
                else:
                    self.assertEqual(args[-1], metadata["commit"])
                    self.assertIn("--depth=1", args)
                self.assertIn("--filter=blob:none", args)
            else:
                self.assertNotIn("POP_CHECKPOINT_GIT_TOKEN", environment)
            if args[0] == "rev-parse":
                tree = args[-1].endswith("^{tree}")
                identity = "e"*40 if git_mismatch == ("tree" if tree else "commit") else metadata["tree"] if tree else metadata["commit"]
                return (identity+"\n").encode()
            if args[0] == "rev-list": return b"2\n" if git_mismatch == "depth" else b"1\n"
            return b""
        self_test = self
        class Process:
            def __init__(self, command, *, cwd, env, **kwargs):
                self.buffer = b""; self.closed = False
                self_test.assertNotIn("POP_CHECKPOINT_GIT_TOKEN", env)
                self_test.assertEqual(env["GIT_NO_LAZY_FETCH"], "1")
                self_test.assertIn("protocol.https.allow=never", command)
                self_test.assertIs(kwargs["shell"], False)
                self.stdin = self.Input(self); self.stdout = self.Output(self)
                state["processes"].append(self)
            class Input:
                def __init__(self, owner): self.owner = owner
                def write(self, line):
                    sha = line.decode().strip()
                    item = next(value for value in metadata["objects"].values() if value["sha"] == sha)
                    raw = item["encrypted"]
                    header = (sha+" blob "+str(len(raw))+"\n").encode()
                    if object_error == "missing": header = (sha+" missing\n").encode(); raw = b""
                    if object_error == "type": header = (sha+" tree "+str(len(raw))+"\n").encode()
                    if object_error == "size": header = (sha+" blob "+str(len(raw)+1)+"\n").encode()
                    if object_error == "hash": raw = bytes([raw[0]^1])+raw[1:]
                    if object_error == "truncated": raw = raw[:-1]
                    self.owner.buffer += header+raw+b"\n"
                def flush(self): pass
                def close(self): self.owner.closed = True
            class Output:
                def __init__(self, owner): self.owner = owner
                def readline(self, limit):
                    length = min(limit, self.owner.buffer.index(b"\n")+1)
                    return self.read(length)
                def read(self, length):
                    value, self.owner.buffer = self.owner.buffer[:length], self.owner.buffer[length:]
                    return value
                def close(self): pass
            def wait(self, timeout=None): return 0
            def kill(self): self.closed = True
        with patch.object(self.http, "request", side_effect=request), \
             patch.object(reader, "_checkpoint_git", return_value="/synthetic/git"), \
             patch.object(reader, "_run_checkpoint_git", side_effect=run), \
             patch("src.pop_lab_background.subprocess.Popen", Process):
            yield state

    def test_chunk_and_bundle_full_job_restores_are_exact_and_bounded(self):
        for bundles in (False, True):
            with self.subTest(bundles=bundles), patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES", 4096):
                saved, job, descriptor, metadata = self.bulk_fixture(bundles)
                reader = BackgroundStore(self.store.config, self.http, bulk_checkpoint_reads=True)
                self.assertTrue(reader.fork_for_checkpoint(session=self.http).bulk_checkpoint_reads)
                limit = max(item["size"] for item in metadata["objects"].values())*2+1
                before = len(self.http.calls)
                with patch("src.pop_lab_background._CHECKPOINT_READ_BATCH_OBJECTS", 3), \
                     patch("src.pop_lab_background._CHECKPOINT_READ_BATCH_BYTES", limit), \
                     self.transport(reader, metadata) as state:
                    restored = self.track(reader.restore_job(saved))
                self.assertEqual(self.digest(restored.path), descriptor["sha256"])
                self.assertEqual(restored.summary(), job.summary())
                self.assertGreater(len(state["fetches"]), 1)
                sizes = {item["sha"]: item["size"] for item in metadata["objects"].values()}
                self.assertTrue(all(len(batch) <= 3 and sum(sizes[sha] for sha in batch) <= limit for batch in state["fetches"]))
                self.assertTrue(all(process.closed for process in state["processes"]))
                self.assertTrue(all(not folder.exists() for folder in state["folders"]))
                self.assertNotIn("_checkpoint_bulk_read", reader.__dict__)
                reads = self.http.calls[before:]
                self.assertFalse(any(suffix.startswith("/git/blobs/") or "/contents/pop-lab/v1/checkpoints/" in suffix for _, suffix, _ in reads))
                self.assertFalse(any(args[0] == "checkout" for args in state["commands"]))

    def test_missing_metadata_and_initial_disk_shortage_use_serial_before_git(self):
        with patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES", 4096):
            saved, _, descriptor, metadata = self.bulk_fixture()
            for reason in ("missing", "truncated", "space"):
                reader = BackgroundStore(self.store.config, self.http, bulk_checkpoint_reads=True)
                data = {**metadata, reason: True}
                largest = sum(item["size"] for item in metadata["objects"].values())
                free = descriptor["bytes"]+3*largest+128*1024*1024-1
                disk = patch("src.pop_lab_background.shutil.disk_usage", return_value=SimpleNamespace(free=free)) if reason == "space" else patch.dict({}, {})
                with self.subTest(reason=reason), disk, self.transport(reader, data) as state:
                    restored = self.track(reader.restore_job(saved))
                self.assertEqual(self.digest(restored.path), descriptor["sha256"])
                self.assertEqual(state["fetches"], [])
                self.assertEqual(state["commands"], [])

    def test_git_denials_and_missing_corrupt_objects_stop_without_serial_fallback(self):
        with patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES", 4096):
            saved, _, _, metadata = self.bulk_fixture()
            for error in ("denied", "missing", "type", "size", "hash", "truncated"):
                reader = BackgroundStore(self.store.config, self.http, bulk_checkpoint_reads=True)
                previous = reader._verified_checkpoint_chunks = {"previous-complete-snapshot"}
                before = len(self.http.calls)
                with self.subTest(error=error), self.transport(reader, metadata, object_error=error, git_denial=error == "denied") as state:
                    with self.assertRaises(BackgroundError): reader.restore_job(saved)
                self.assertIs(reader._verified_checkpoint_chunks, previous)
                self.assertTrue(all(not folder.exists() for folder in state["folders"]))
                self.assertTrue(all(process.closed for process in state["processes"]))
                self.assertNotIn("_checkpoint_bulk_read", reader.__dict__)
                self.assertFalse(any(suffix.startswith("/git/blobs/") for _, suffix, _ in self.http.calls[before:]))

    def test_metadata_authorization_and_rate_errors_never_switch_transport(self):
        with patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES", 4096):
            saved, _, _, metadata = self.bulk_fixture()
            for status in (401, 403, 429):
                reader = BackgroundStore(self.store.config, self.http, bulk_checkpoint_reads=True)
                with self.subTest(status=status), self.transport(reader, {**metadata, "deny": status}) as state:
                    with self.assertRaises(BackgroundError): reader.restore_job(saved)
                self.assertEqual(state["commands"], [])
                self.assertNotIn("_checkpoint_bulk_read", reader.__dict__)

    def test_subprocess_failures_redact_stderr_and_never_put_token_in_argv(self):
        import subprocess
        token = self.store.config.github_token
        with patch("src.pop_lab_background.subprocess.run", return_value=subprocess.CompletedProcess(["git"], 128, stdout=b"", stderr=("HTTP403 "+token).encode())) as call:
            with self.assertRaises(BackgroundError) as error:
                self.store._run_checkpoint_git(["git", "fetch"], Path(self.directory.name), {"POP_CHECKPOINT_GIT_TOKEN": token})
        self.assertNotIn(token, str(error.exception))
        self.assertNotIn(token, repr(call.call_args.args))
        self.assertIs(call.call_args.kwargs["shell"], False)

    def test_exact_disk_boundary_and_large_plan_count_byte_limits(self):
        reader = BackgroundStore(self.store.config, self.http, bulk_checkpoint_reads=True)
        objects = {"pop-lab/v1/checkpoints/chunks/"+f"{index:064x}"+".enc":
                   {"sha": f"{index:040x}", "size": 1, "encrypted": b"x"} for index in range(129)}
        metadata = {"objects": objects, "commit": "c"*40, "tree": "d"*40}
        value = {"format": "pop-lab-sqlite-chunks-v1", "bytes": 4096,
                 "chunks": [{"path": name} for name in objects]}
        path = Path(self.directory.name)/"plan.sqlite"
        with self.transport(reader, metadata), patch("src.pop_lab_background.shutil.disk_usage", return_value=SimpleNamespace(free=100*1024**3)):
            plan = reader._checkpoint_bulk_plan(value, path, "/synthetic/git")
            self.assertEqual([len(batch) for batch in plan["batches"]], [128, 1])
            for item in objects.values(): item["size"] = 45_000_000
            plan = reader._checkpoint_bulk_plan(value, path, "/synthetic/git")
            self.assertTrue(all(len(batch)*45_000_000 <= 512*1024*1024 for batch in plan["batches"]))
            for invalid in (True, 45_000_001):
                for item in objects.values(): item["size"] = invalid
                self.assertIsNone(reader._checkpoint_bulk_plan(value, path, "/synthetic/git"))
            for item in objects.values(): item["size"] = 1
        boundary = value["bytes"]+3*128+128*1024*1024
        for adjustment in (0, -1):
            with self.transport(reader, metadata), patch("src.pop_lab_background.shutil.disk_usage", return_value=SimpleNamespace(free=boundary+adjustment)):
                plan = reader._checkpoint_bulk_plan(value, path, "/synthetic/git")
            self.assertEqual(plan is not None, adjustment == 0)

    def test_default_and_unsupported_git_keep_serial_and_pinned_reads_ignore_bulk(self):
        with patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES", 4096):
            saved, _, descriptor, metadata = self.bulk_fixture()
            for enabled in (False, True):
                reader = BackgroundStore(self.store.config, self.http, bulk_checkpoint_reads=enabled)
                with patch.object(reader, "_checkpoint_git", return_value=None) as git:
                    restored = self.track(reader.restore_job(saved))
                self.assertEqual(self.digest(restored.path), descriptor["sha256"])
                self.assertEqual(git.call_count, int(enabled))
            name = descriptor["chunks"][-1]["path"]
            self.store._checkpoint_bulk_read = ({name}, lambda _: self.fail("Pinned API verification must not use bulk"))
            self.store._read(name, ref=next(reversed(self.http.commits)))
            self.store._read(name, conditional=True)
            del self.store._checkpoint_bulk_read

    def test_environment_and_generated_askpass_are_isolated(self):
        import subprocess
        from src.pop_lab_background import BackgroundStore
        inherited = {"GIT_TRACE": "/private/tmp/forbidden-trace", "GIT_SSL_NO_VERIFY": "1",
                     "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_VALUE_0": "Authorization: inherited-token"}
        with patch.dict(os.environ, inherited):
            environment = BackgroundStore._checkpoint_git_environment()
        self.assertFalse(set(inherited) & set(environment))
        command = BackgroundStore._checkpoint_git_command("git")
        for setting in ("http.sslVerify=true", "http.followRedirects=false", "credential.helper=", "http.extraHeader="):
            self.assertIn(setting, command)
        with patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES", 4096):
            saved, _, _, metadata = self.bulk_fixture()
            reader = BackgroundStore(self.store.config, self.http, bulk_checkpoint_reads=True)
            with patch.dict(os.environ, {"HOME": "/private/tmp/synthetic-parent-home-never-read"}), self.transport(reader, metadata) as state:
                self.track(reader.restore_job(saved))
                self.assertEqual(os.environ["HOME"], "/private/tmp/synthetic-parent-home-never-read")
        script = Path(self.directory.name)/"verified-askpass.sh"
        script.write_text(state["askpass"][0]); script.chmod(0o700)
        for prompt, expected in (("Username for 'https://github.com':", b"x-access-token\n"),
                                 ("Password for 'https://github.com':", self.store.config.github_token.encode()+b"\n"),
                                 ("Unexpected prompt", b"")):
            result = subprocess.run([str(script), prompt], env={"POP_CHECKPOINT_GIT_TOKEN": self.store.config.github_token},
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5, shell=False)
            self.assertEqual(result.stdout, expected)
            self.assertEqual(result.returncode, 1 if prompt == "Unexpected prompt" else 0)

    def test_bulk_ciphertext_path_and_final_whole_hash_still_fail_closed(self):
        with patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES", 4096):
            saved, _, descriptor, metadata = self.bulk_fixture()
            reader = BackgroundStore(self.store.config, self.http, bulk_checkpoint_reads=True)
            first, second = list(metadata["objects"])[:2]
            swapped = deepcopy(metadata)
            swapped["objects"][first] = swapped["objects"][second]
            with self.transport(reader, swapped):
                with self.assertRaisesRegex(BackgroundError, "authentication or format"):
                    reader.restore_job(saved)
            parent_path = self.store._job_path(saved["job_id"], saved["checkpoint"])
            parent = self.store.load_document(parent_path)
            parent["sqlite"]["sha256"] = "0"*64
            self.store.save_document(parent_path, parent)
            with self.transport(reader, metadata):
                with self.assertRaisesRegex(BackgroundError, "SQLite checkpoint failed validation"):
                    reader.restore_job(saved)

    def test_pinned_commit_tree_and_depth_mismatches_stop_and_clean_up(self):
        with patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES", 4096):
            saved, _, _, metadata = self.bulk_fixture()
            for mismatch in ("commit", "tree", "depth"):
                reader = BackgroundStore(self.store.config, self.http, bulk_checkpoint_reads=True)
                with self.subTest(mismatch=mismatch), self.transport(reader, metadata, git_mismatch=mismatch) as state:
                    with self.assertRaises(BackgroundError): reader.restore_job(saved)
                self.assertEqual(state["fetches"], [])
                self.assertTrue(all(not folder.exists() for folder in state["folders"]))
                self.assertNotIn("_checkpoint_bulk_read", reader.__dict__)

    def test_mid_restore_disk_shortage_stops_without_alternate_transport(self):
        with patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES", 4096):
            saved, _, _, metadata = self.bulk_fixture()
            reader = BackgroundStore(self.store.config, self.http, bulk_checkpoint_reads=True)
            calls = []
            def space(_):
                calls.append(1)
                return SimpleNamespace(free=10*1024**3 if len(calls) <= 3 else 0)
            with self.transport(reader, metadata) as state, \
                 patch("src.pop_lab_background._CHECKPOINT_READ_BATCH_OBJECTS", 2), \
                 patch("src.pop_lab_background._CHECKPOINT_READ_PREFETCH", 1), \
                 patch("src.pop_lab_background.shutil.disk_usage", side_effect=space):
                with self.assertRaisesRegex(BackgroundError, "Insufficient temporary disk space"):
                    reader.restore_job(saved)
            self.assertEqual(len(state["fetches"]), 1)
            self.assertTrue(all(not folder.exists() for folder in state["folders"]))
            self.assertNotIn("_checkpoint_bulk_read", reader.__dict__)


class PageCheckpointTests(unittest.TestCase):
    """Independent SQLite-content oracles for the exact page checkpoint format."""
    GitHub = CheckpointStorageTests.GitHub
    setUp = CheckpointStorageTests.setUp
    track = CheckpointStorageTests.track
    digest = staticmethod(CheckpointStorageTests.digest)
    PACK_PREFIX = "pop-lab/v1/checkpoints/pages/"
    INDEX_PREFIX = "pop-lab/v1/checkpoints/page-indexes/"

    def page_store(self):
        return BackgroundStore(self.store.config, self.http, page_checkpoint_writes=True)

    def keep_state(self, store):
        state = getattr(store, "_page_checkpoint_state", None)
        if state is not None:
            self.addCleanup(state.close)
        return state

    def page_source(self, representation="chunks4"):
        saved, original, legacy = self.legacy_source(representation)
        store = self.page_store()
        job = self.track(store.restore_job(saved))
        self.keep_state(store)
        return store, saved, job, legacy

    @staticmethod
    def page_descriptor(store, saved):
        return store.load_document(store._job_path(saved["job_id"], saved["checkpoint"]))["sqlite"]

    def page_save(self, store, saved, job, text="exact page save"):
        saved = store.checkpoint(saved, job, text, status="partial")
        self.keep_state(store)
        descriptor = self.page_descriptor(store, saved)
        self.assertEqual(descriptor["format"], "pop-lab-sqlite-pages-v1")
        self.assertEqual(descriptor["page_bytes"], 4096)
        return saved, descriptor

    def index_records(self, store, descriptor):
        import base64
        import zlib
        records = []
        for pointer in descriptor["indexes"]:
            document = store.load_document(pointer["path"])
            raw = zlib.decompress(base64.b64decode(document["content"]))
            self.assertEqual(hashlib.sha256(raw).hexdigest(), pointer["sha256"])
            self.assertEqual(len(raw), pointer["bytes"])
            shard = json.loads(raw)
            self.assertEqual(len(shard), pointer["items"])
            records.extend(shard)
        return records

    def replace_index(self, store, descriptor, records):
        import base64
        import zlib
        raw = _canonical(records)
        digest = hashlib.sha256(raw).hexdigest()
        path = self.INDEX_PREFIX+digest+".enc"
        original = store.load_document(descriptor["indexes"][0]["path"])
        document = {**original, "bytes": len(raw), "sha256": digest, "items": len(records),
                    "content": base64.b64encode(zlib.compress(raw, 3)).decode()}
        store.save_document(path, document)
        return {**deepcopy(descriptor), "indexes": [{"path": path, "bytes": len(raw),
                                                  "sha256": digest, "items": len(records)}]}

    def install_descriptor(self, store, saved, descriptor):
        path = store._job_path(saved["job_id"], saved["checkpoint"])
        original = store.load_document(path)
        store.save_document(path, {**original, "sqlite": descriptor})

    def assert_bad_descriptor(self, store, saved, descriptor):
        self.install_descriptor(store, saved, descriptor)
        reader = self.page_store()
        made = []
        create = tempfile.mkdtemp
        def capture(*args, **kwargs):
            folder = Path(create(*args, **kwargs)); made.append(folder)
            return str(folder)
        with patch("src.pop_lab_background.tempfile.mkdtemp", side_effect=capture):
            with self.assertRaises(BackgroundError): reader.restore_job(saved)
        self.assertTrue(all(not folder.exists() for folder in made))
        self.assertIsNone(getattr(reader, "_page_checkpoint_state", None))

    def legacy_source(self, representation="chunks4"):
        import base64
        import zlib
        from tests.test_pop_lab_jobs import BatchClosingClient
        settings = {**SETTINGS, "filter_policy_version": 2, "strategy": "Automatic", "min_pop_enabled": True,
                    "min_pop": 1, "min_rr_enabled": True, "min_rr": 2, "max_risk_enabled": False,
                    "min_oi_enabled": False, "min_volume_enabled": False, "earnings_enabled": False,
                    "assignment_free": False, "scan_depth": "Deep", "search_mode": "Deep"}
        job = self.track(start_job(["XSP"], settings))
        client = BatchClosingClient(dense=True)
        for _ in range(16):
            summary = job.advance(client, max_reads=8, max_models=1, seconds=1, now=NOW)
            if summary["pending"] == 0 and summary["prepared"] == 1:
                break
        else:
            self.fail("Synthetic source loading did not complete")
        manifest = self.store.submit(["XSP"], settings, credentials(), "owner")
        saved = self.store.checkpoint(manifest, job, "legacy source", status="partial")
        with self.store.capture_checkpoint(saved, job) as capture:
            source = Path(capture.job.path)
            if representation == "legacy_zlib":
                descriptor = base64.b64encode(zlib.compress(source.read_bytes(), 6)).decode()
            elif representation.startswith("bundles"):
                with patch("src.pop_lab_background._CHECKPOINT_BUNDLE_CHUNKS", int(representation[-1])):
                    descriptor = self.store._publish_sqlite_bundles(source)
            else:
                with patch("src.pop_lab_background._CHECKPOINT_CHUNK_BYTES", int(representation[-1])*1024*1024):
                    descriptor = self.store._publish_sqlite_checkpoint(source)
        parent = self.store._job_path(saved["job_id"], saved["checkpoint"])
        document = self.store.load_document(parent)
        self.store.save_document(parent, {**document, "sqlite": descriptor})
        return saved, job, descriptor

    def oracle(self, job):
        import sqlite3
        with job._connect() as connection:
            logical = tuple(connection.iterdump())
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchall()[0][0], "ok")
        return {"logical": logical, "summary": json.loads(_canonical(job.summary())),
                "candidates": job.query(), "near": job.query(qualified=False)}

    def assert_restored_exact(self, store, manifest, expected, descriptor):
        restored = self.track(store.restore_job(manifest))
        self.assertEqual(self.digest(restored.path), descriptor["sha256"])
        self.assertEqual(self.oracle(restored), expected)
        return restored

    @staticmethod
    def advance_captured(job, models=100):
        class Forbidden:
            def __getattr__(self, name):
                raise AssertionError("Page persistence tests cannot read a broker")
        return job.advance(Forbidden(), max_reads=0, max_models=models, seconds=1, now=NOW)

    def test_default_writer_preserves_all_existing_checkpoint_representations(self):
        import base64
        import zlib
        for representation in ("chunks1", "chunks4", "bundles2", "bundles4", "legacy_zlib"):
            with self.subTest(representation=representation):
                saved, job, descriptor = self.legacy_source(representation)
                expected = self.oracle(job)
                reader = BackgroundStore(self.store.config, self.http)
                reference = descriptor if isinstance(descriptor, dict) else {
                    "sha256": hashlib.sha256(zlib.decompress(base64.b64decode(descriptor))).hexdigest()}
                restored = self.assert_restored_exact(reader, saved, expected, reference)
                updated = reader.checkpoint(saved, restored, "default remains compatible", status="partial")
                parent = reader.load_document(reader._job_path(updated["job_id"], updated["checkpoint"]))
                self.assertIn(parent["sqlite"]["format"], {"pop-lab-sqlite-chunks-v1", "pop-lab-sqlite-bundles-v1"})

    def test_multiple_page_saves_preserve_complete_results_cursors_and_flat_base(self):
        store, saved, job, _ = self.page_source()
        base_path = store._job_path(saved["job_id"], saved["checkpoint"])
        base_pin = None
        old_page_parents = []
        for _ in range(3):
            self.advance_captured(job)
            expected = self.oracle(job)
            saved, descriptor = self.page_save(store, saved, job)
            if base_pin is None: base_pin = descriptor["base"]
            self.assertEqual(descriptor["base"], base_pin)
            self.assertEqual(base_pin["path"], base_path)
            self.assertEqual(descriptor["job_id"], saved["job_id"])
            self.assertEqual(descriptor["scope"], saved["scope"])
            self.assertEqual(descriptor["generation"], job.generation)
            self.assertGreater(descriptor["pages"], 0)
            cold = BackgroundStore(store.config, self.http)
            self.assert_restored_exact(cold, saved, expected, descriptor)
            self.keep_state(cold)
            old_page_parents.append(store._job_path(saved["job_id"], saved["checkpoint"]))
        for path in old_page_parents[:-1]: self.http.files.pop(path)
        cold = self.page_store()
        self.assert_restored_exact(cold, saved, expected, descriptor)
        self.keep_state(cold)
        recorded = self.track(cold.restore_recorded_source(saved, saved["scope"]))
        self.assertEqual(self.oracle(recorded), expected)
        self.keep_state(cold)

    def test_unchanged_page_publication_reuses_verified_objects_without_network(self):
        store, saved, job, _ = self.page_source()
        self.advance_captured(job)
        saved, descriptor = self.page_save(store, saved, job)
        state = self.keep_state(store)
        self.assertEqual(len(state.hashes), descriptor["bytes"]//4096*32)
        self.assertEqual(json.loads(state.descriptor), descriptor)
        self.assertEqual(json.loads(state.base), descriptor["base"])
        with store.capture_checkpoint(saved, job) as capture:
            before = len(self.http.calls)
            repeated, pending = store._publish_sqlite_pages(Path(capture.job.path), state, "checkpoint-"+"f"*32)
            self.addCleanup(pending.close)
        self.assertEqual(repeated, descriptor)
        self.assertEqual(len(self.http.calls), before)

    def test_fork_clones_page_map_and_failed_parent_cas_preserves_verified_state(self):
        store, saved, job, _ = self.page_source()
        self.advance_captured(job)
        expected = self.oracle(job)
        saved, descriptor = self.page_save(store, saved, job)
        original = self.keep_state(store)
        original_map = self.digest(original.path)
        publisher = store.fork_for_checkpoint(session=self.http)
        cloned = self.keep_state(publisher)
        self.assertIsNot(original, cloned)
        self.assertNotEqual(original.path, cloned.path)
        self.assertEqual((original.identity, original.base, original.hashes),
                         (cloned.identity, cloned.base, cloned.hashes))
        self.advance_captured(job)
        for wrong in ({**saved, "signature": "0"*64}, saved):
            guard = patch.object(publisher, "_mutate_manifest", side_effect=BackgroundError("page parent CAS interrupted")) if wrong is saved else patch.dict({}, {})
            with guard, self.assertRaises(BackgroundError):
                publisher.checkpoint(wrong, job, "must not replace verified state")
            self.assertIs(publisher._page_checkpoint_state, cloned)
            self.assertTrue(cloned.path.is_file())
            self.assertEqual(self.digest(original.path), original_map)
        self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])
        cold = BackgroundStore(store.config, self.http)
        self.assert_restored_exact(cold, saved, expected, descriptor)
        self.keep_state(cold)

    def test_appended_pages_and_valid_vacuum_shrink_round_trip_exactly(self):
        store, saved, job, legacy = self.page_source()
        with job._connect() as connection:
            connection.execute("CREATE TABLE page_capacity(id INTEGER PRIMARY KEY,payload BLOB)")
            connection.execute("INSERT INTO page_capacity VALUES (1,?)", (os.urandom(300_000),))
        grown_expected = self.oracle(job)
        saved, grown = self.page_save(store, saved, job)
        self.assertGreater(grown["bytes"], legacy["bytes"])
        cold = self.page_store()
        self.assert_restored_exact(cold, saved, grown_expected, grown)
        self.keep_state(cold)
        with job._connect() as connection:
            connection.execute("DROP TABLE page_capacity"); connection.commit()
            connection.execute("VACUUM")
        shrunk_expected = self.oracle(job)
        saved, shrunk = self.page_save(store, saved, job)
        self.assertLess(shrunk["bytes"], grown["bytes"])
        cold = self.page_store()
        restored = self.assert_restored_exact(cold, saved, shrunk_expected, shrunk)
        self.keep_state(cold)
        self.assertEqual(Path(restored.path).stat().st_size, shrunk["bytes"])

    def test_descriptor_owner_base_hash_size_and_count_corruption_fail_closed(self):
        store, saved, job, _ = self.page_source()
        self.advance_captured(job)
        saved, descriptor = self.page_save(store, saved, job)
        changes = [("page_bytes", True), ("page_bytes", 8192), ("bytes", descriptor["bytes"]-1),
                   ("sha256", "0"*64), ("pages", descriptor["pages"]+1), ("pages", True),
                   ("packs", descriptor["packs"]+1), ("packs", True), ("indexes", []),
                   ("job_id", "f"*32), ("scope", "f"*64), ("signature", "f"*64),
                   ("scan_signature", "f"*64), ("generation", "f"*32)]
        for key, value in changes:
            with self.subTest(field=key, value=value):
                bad = deepcopy(descriptor); bad[key] = value
                self.assert_bad_descriptor(store, saved, bad)
        for key, value in (("bytes", descriptor["base"]["bytes"]+4096), ("sha256", "0"*64),
                           ("scope", "0"*64), ("job_id", "0"*32), ("signature", "0"*64),
                           ("scan_signature", "0"*64), ("generation", "0"*32),
                           ("path", store._job_path("0"*32, "checkpoint-"+"0"*32))):
            with self.subTest(base_field=key):
                bad = deepcopy(descriptor); bad["base"][key] = value
                self.assert_bad_descriptor(store, saved, bad)
        self.install_descriptor(store, saved, descriptor)

    def test_index_duplicates_order_bounds_ordinals_and_missing_appends_are_rejected(self):
        store, saved, job, _ = self.page_source()
        self.advance_captured(job)
        saved, descriptor = self.page_save(store, saved, job)
        records = self.index_records(store, descriptor)
        page_positions = [index for index, row in enumerate(records) if row[0] == 1]
        self.assertGreaterEqual(len(page_positions), 2)
        first, second = page_positions[:2]
        variants = []
        bad = deepcopy(records); bad[second][1] = bad[first][1]; variants.append((bad, {}))
        bad = deepcopy(records); bad[first], bad[second] = bad[second], bad[first]; variants.append((bad, {}))
        for field, value in ((1, -1), (1, descriptor["bytes"]//4096), (1, True), (2, 10_000_000), (3, -1), (3, 10_000_000)):
            bad = deepcopy(records); bad[first][field] = value; variants.append((bad, {}))
        bad = deepcopy(records)
        for row in bad:
            row[1 if row[0] == 0 else 2] += 1
        variants.append((bad, {}))
        appended = next(index for index in page_positions if records[index][1] >= descriptor["base"]["bytes"]//4096)
        bad = deepcopy(records); bad.pop(appended); variants.append((bad, {"pages": descriptor["pages"]-1}))
        for number, (bad, updates) in enumerate(variants):
            with self.subTest(variant=number):
                altered = {**self.replace_index(store, descriptor, bad), **updates}
                self.assert_bad_descriptor(store, saved, altered)
        self.install_descriptor(store, saved, descriptor)

    def test_authenticated_pack_record_hash_order_bounds_and_shape_are_checked(self):
        import base64
        import struct
        import zlib
        store, saved, job, _ = self.page_source()
        self.advance_captured(job)
        saved, descriptor = self.page_save(store, saved, job)
        records = self.index_records(store, descriptor)
        table_position = next(index for index, row in enumerate(records) if row[0] == 0)
        table = records[table_position]
        original = store.load_document(self.PACK_PREFIX+table[2]+".enc")
        raw = zlib.decompress(base64.b64decode(original["content"]))
        self.assertGreaterEqual(struct.unpack_from(">I", raw, 12)[0], 2)
        changed = bytearray(raw); changed[32] ^= 1
        variants = [bytes(changed), b"BADMAGIC"+raw[8:], raw[:-1], raw+b"x"]
        changed = bytearray(raw)
        struct.pack_into(">Q", changed, 24+40+4096, struct.unpack_from(">Q", raw, 24)[0])
        variants.append(bytes(changed))
        changed = bytearray(raw); struct.pack_into(">Q", changed, 24, original["file_pages"])
        variants.append(bytes(changed))
        changed = bytearray(raw); struct.pack_into(">I", changed, 8, 8192)
        variants.append(bytes(changed))
        for number, altered in enumerate(variants):
            with self.subTest(variant=number):
                digest = hashlib.sha256(altered).hexdigest()
                document = {**original, "bytes": len(altered), "sha256": digest,
                            "content": base64.b64encode(zlib.compress(altered, 3)).decode()}
                store.save_document(self.PACK_PREFIX+digest+".enc", document)
                changed_records = deepcopy(records)
                changed_records[table_position][2:4] = [digest, len(altered)]
                bad = self.replace_index(store, descriptor, changed_records)
                self.assert_bad_descriptor(store, saved, bad)
        self.install_descriptor(store, saved, descriptor)

    def test_compact_index_shards_cover_every_page_with_actual_object_counts(self):
        store, saved, job, _ = self.page_source()
        with job._connect() as connection:
            connection.execute("CREATE TABLE shard_capacity(payload BLOB)")
            connection.execute("INSERT INTO shard_capacity VALUES (?)", (os.urandom(1_100_000),))
        expected = self.oracle(job)
        with patch("src.pop_lab_background._CHECKPOINT_PAGE_RAW_BYTES", 4200):
            saved, descriptor = self.page_save(store, saved, job)
            self.assertGreater(len(descriptor["indexes"]), 1)
            records = self.index_records(store, descriptor)
            tables = [row for row in records if row[0] == 0]
            pages = [row for row in records if row[0] == 1]
            self.assertEqual([row[1] for row in tables], list(range(descriptor["packs"])))
            self.assertEqual(len(pages), descriptor["pages"])
            self.assertEqual([row[1] for row in pages], sorted({row[1] for row in pages}))
            self.assertEqual(descriptor["packs"], descriptor["pages"])
            self.assertEqual(sum(item["items"] for item in descriptor["indexes"]), len(records))
            self.assertTrue(all(item["bytes"] <= 4200 for item in descriptor["indexes"]))
            self.assertEqual(sum(path.startswith(self.PACK_PREFIX) for path in self.http.files), descriptor["packs"])
            self.assertEqual(sum(path.startswith(self.INDEX_PREFIX) for path in self.http.files), len(descriptor["indexes"]))
            cold = self.page_store()
            self.assert_restored_exact(cold, saved, expected, descriptor)
            self.keep_state(cold)

    def test_page_upload_denials_preserve_parent_cache_and_never_rewrite_legacy(self):
        for prefix in (self.PACK_PREFIX, self.INDEX_PREFIX):
            for status in (401, 403, 429):
                with self.subTest(prefix=prefix, status=status):
                    store, saved, job, _ = self.page_source()
                    previous = self.keep_state(store)
                    self.advance_captured(job)
                    request = self.http.request
                    def denied(method, url, **kwargs):
                        if method == "PUT" and "/contents/"+prefix in url:
                            return Response(status, {"message": "Denied"})
                        return request(method, url, **kwargs)
                    before = len(self.http.put_paths)
                    with patch.object(self.http, "request", side_effect=denied):
                        with self.assertRaises(BackgroundError): store.checkpoint(saved, job, "denied page publication")
                    self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])
                    self.assertIs(store._page_checkpoint_state, previous)
                    self.assertTrue(previous.path.is_file())
                    self.assertFalse(any("/checkpoints/chunks/" in path or "/checkpoints/bundles/" in path for path in self.http.put_paths[before:]))

    def test_reverted_page_with_file_growth_has_a_distinct_immutable_pack(self):
        import struct
        import base64
        import zlib
        store, saved, job, _ = self.page_source()
        payload = os.urandom(48_000)
        with job._connect() as connection:
            connection.execute("CREATE TABLE reversion_fixture(id INTEGER PRIMARY KEY,payload BLOB)")
            connection.execute("INSERT INTO reversion_fixture VALUES (1,?)", (payload,))
        with patch("src.pop_lab_background._CHECKPOINT_PAGE_RAW_BYTES", 4200):
            saved, first = self.page_save(store, saved, job)
            first_hashes = self.keep_state(store).hashes
            first_records = self.index_records(store, first)
            with job._connect() as connection:
                with connection.blobopen("reversion_fixture", "payload", 1) as blob:
                    blob.seek(8192); blob.write(bytes([payload[8192]^1]))
            saved, _ = self.page_save(store, saved, job)
            changed_hashes = self.keep_state(store).hashes
            with job._connect() as connection:
                connection.execute("INSERT INTO reversion_fixture VALUES (2,?)", (os.urandom(80_000),))
                with connection.blobopen("reversion_fixture", "payload", 1) as blob:
                    blob.seek(8192); blob.write(payload[8192:8193])
            expected = self.oracle(job)
            saved, grown = self.page_save(store, saved, job)
            grown_hashes = self.keep_state(store).hashes
            self.assertGreater(grown["bytes"], first["bytes"])
            reverted = [index//32 for index in range(0, len(first_hashes), 32)
                        if first_hashes[index:index+32] != changed_hashes[index:index+32]
                        and first_hashes[index:index+32] == grown_hashes[index:index+32]]
            self.assertTrue(reverted)
            grown_records = self.index_records(store, grown)
            def pack_for(records, page):
                ordinal = next(row[2] for row in records if row[0] == 1 and row[1] == page)
                return next(row[2] for row in records if row[0] == 0 and row[1] == ordinal)
            page = reverted[0]
            self.assertNotEqual(pack_for(first_records, page), pack_for(grown_records, page))
            pack = store.load_document(self.PACK_PREFIX+pack_for(grown_records, page)+".enc")
            raw = zlib.decompress(base64.b64decode(pack["content"]))
            self.assertEqual(struct.unpack_from(">Q", raw, 16)[0], grown["bytes"]//4096)
            cold = self.page_store()
            self.assert_restored_exact(cold, saved, expected, grown)
            self.keep_state(cold)

    def test_existing_page_object_reuses_alternate_zlib_encoding(self):
        import base64
        import zlib
        store, saved, job, _ = self.page_source()
        self.advance_captured(job)
        saved, descriptor = self.page_save(store, saved, job)
        table = next(row for row in self.index_records(store, descriptor) if row[0] == 0)
        path = self.PACK_PREFIX+table[2]+".enc"
        original = store.load_document(path)
        raw = zlib.decompress(base64.b64decode(original["content"]))
        alternate = {**original, "content": base64.b64encode(zlib.compress(raw, 1)).decode()}
        self.assertNotEqual(alternate["content"], original["content"])
        store.save_document(path, alternate)
        before = len(self.http.put_paths)
        digest = store._ensure_page_object(raw, self.PACK_PREFIX, "pop-lab-sqlite-page-pack-v1",
            page_bytes=4096, pages=original["pages"], file_pages=original["file_pages"])
        self.assertEqual(digest, table[2])
        self.assertEqual(len(self.http.put_paths), before)
        with self.assertRaises(ValueError):
            store._ensure_page_object(raw, self.PACK_PREFIX, "pop-lab-sqlite-page-pack-v1",
                page_bytes=4096, pages=original["pages"], file_pages=original["file_pages"]+1)
        cold = self.page_store()
        self.assert_restored_exact(cold, saved, self.oracle(job), descriptor)
        self.keep_state(cold)

    def test_page_object_compression_authentication_and_read_denials_fail_closed(self):
        import base64
        import zlib
        store, saved, job, _ = self.page_source()
        self.advance_captured(job)
        saved, descriptor = self.page_save(store, saved, job)
        pack = next(row[2] for row in self.index_records(store, descriptor) if row[0] == 0)
        for path in (descriptor["indexes"][0]["path"], self.PACK_PREFIX+pack+".enc"):
            original = store.load_document(path)
            packed = base64.b64decode(original["content"])
            invalid = [packed[:-1], packed+b"trailing", zlib.compress(b"x"*(original["bytes"]+1))]
            for number, bad in enumerate(invalid):
                with self.subTest(path_kind=path.split("/")[-2], codec=number):
                    store.save_document(path, {**original, "content": base64.b64encode(bad).decode()})
                    self.assert_bad_descriptor(store, saved, descriptor)
            store.save_document(path, original)
            record = deepcopy(self.http.files[path])
            encrypted = base64.b64decode(record["content"])
            self.http.files[path] = {**record, "content": base64.b64encode(bytes([encrypted[0]^1])+encrypted[1:]).decode()}
            try:
                self.assert_bad_descriptor(store, saved, descriptor)
            finally:
                self.http.files[path] = record
            for status in (401, 403, 429):
                request = self.http.request
                def denied(method, url, **kwargs):
                    if method == "GET" and url.endswith("/contents/"+path):
                        return Response(status, {"message": "Denied"})
                    return request(method, url, **kwargs)
                with self.subTest(status=status), patch.object(self.http, "request", side_effect=denied):
                    self.assert_bad_descriptor(store, saved, descriptor)
        self.install_descriptor(store, saved, descriptor)

    def test_disk_guards_preserve_verified_parent_and_cleanup_restore_work(self):
        store, saved, job, _ = self.page_source()
        self.advance_captured(job)
        saved, descriptor = self.page_save(store, saved, job)
        previous = self.keep_state(store)
        self.advance_captured(job)
        with patch("src.pop_lab_background.shutil.disk_usage", return_value=SimpleNamespace(free=0)):
            with self.assertRaises(BackgroundError): store.checkpoint(saved, job, "no space")
            self.assert_bad_descriptor(store, saved, descriptor)
        self.assertIs(store._page_checkpoint_state, previous)
        self.assertTrue(previous.path.is_file())
        self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])

    def test_same_owner_fork_publication_does_not_mutate_original_page_map(self):
        store, saved, job, _ = self.page_source()
        self.advance_captured(job)
        saved, _ = self.page_save(store, saved, job)
        original = self.keep_state(store)
        before = self.digest(original.path)
        publisher = store.fork_for_checkpoint(session=self.http)
        self.keep_state(publisher)
        self.advance_captured(job)
        published, descriptor = self.page_save(publisher, saved, job)
        self.assertIs(store._page_checkpoint_state, original)
        self.assertEqual(self.digest(original.path), before)
        self.assertNotEqual(store._page_checkpoint_state.path, publisher._page_checkpoint_state.path)
        self.assertEqual(publisher._page_checkpoint_state.checkpoint, published["checkpoint"])
        cold = self.page_store()
        self.assert_restored_exact(cold, published, self.oracle(job), descriptor)
        self.keep_state(cold)

    def test_optional_bulk_page_indexes_and_packs_restore_exactly_once(self):
        import base64
        from collections import Counter
        store, saved, job, _ = self.page_source()
        with job._connect() as connection:
            connection.execute("CREATE TABLE bulk_page_capacity(payload BLOB)")
            connection.execute("INSERT INTO bulk_page_capacity VALUES (?)", (os.urandom(1_600_000),))
        expected = self.oracle(job)
        with patch("src.pop_lab_background._CHECKPOINT_PAGE_RAW_BYTES", 4200):
            saved, descriptor = self.page_save(store, saved, job)
            records = self.index_records(store, descriptor)
            indexes = [item["path"] for item in descriptor["indexes"]]
            packs = [self.PACK_PREFIX+row[2]+".enc" for row in records if row[0] == 0]
            self.assertGreaterEqual(len(indexes), 8)
            self.assertGreaterEqual(len(packs), 8)
            objects = {}
            for path in indexes+packs:
                encrypted = base64.b64decode(self.http.files[path]["content"])
                sha = hashlib.sha1(b"blob "+str(len(encrypted)).encode()+b"\0"+encrypted).hexdigest()
                objects[path] = {"sha": sha, "size": len(encrypted), "encrypted": encrypted}
                self.http.files[path]["sha"] = sha
            metadata = {"objects": objects, "commit": "c"*40, "tree": "d"*40}
            reader = BackgroundStore(store.config, self.http, bulk_checkpoint_reads=True, page_checkpoint_writes=True)
            before = len(self.http.calls)
            with BulkCheckpointReadTests.transport(self, reader, metadata) as transport:
                self.assert_restored_exact(reader, saved, expected, descriptor)
            self.keep_state(reader)
            counts = Counter(sha for batch in transport["fetches"] for sha in batch)
            self.assertEqual(counts, Counter(item["sha"] for item in objects.values()))
            self.assertTrue(all(not folder.exists() for folder in transport["folders"]))
            selected = set(indexes+packs)
            selected_blobs = {item["sha"] for item in objects.values()}
            self.assertFalse(any(suffix.removeprefix("/contents/") in selected
                                 or suffix.removeprefix("/git/blobs/") in selected_blobs
                                 for method, suffix, _ in self.http.calls[before:] if method == "GET"))

    def test_metadata_map_copy_reserve_boundary_preserves_original_and_cleans_pending(self):
        from src import pop_lab_background as background
        store, saved, job, _ = self.page_source()
        self.advance_captured(job)
        saved, _ = self.page_save(store, saved, job)
        original = self.keep_state(store)
        before = self.digest(original.path)
        required = 2*original.path.stat().st_size
        boundary = required+2*background._CHECKPOINT_PAGE_RAW_BYTES+64*1024*1024
        with patch("src.pop_lab_background.shutil.disk_usage", return_value=SimpleNamespace(free=boundary)):
            store._require_page_map_space(original.path, required)
        made = []
        create = tempfile.mkdtemp
        def capture(*args, **kwargs):
            folder = Path(create(*args, **kwargs)); made.append(folder)
            return str(folder)
        with patch("src.pop_lab_background.tempfile.mkdtemp", side_effect=capture), \
             patch("src.pop_lab_background.shutil.disk_usage", return_value=SimpleNamespace(free=boundary-1)):
            with self.assertRaises(BackgroundError): store.fork_for_checkpoint(session=self.http)
        self.assertTrue(made)
        self.assertTrue(all(not folder.exists() for folder in made))
        self.assertIs(store._page_checkpoint_state, original)
        self.assertEqual(self.digest(original.path), before)
        self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])

    def test_metadata_restore_reserve_fails_after_raw_sqlite_would_fit(self):
        from src import pop_lab_background as background
        store, saved, job, _ = self.page_source()
        self.advance_captured(job)
        saved, descriptor = self.page_save(store, saved, job)
        original = self.keep_state(store)
        free = 2*background._CHECKPOINT_PAGE_RAW_BYTES+64*1024*1024-1
        self.assertGreater(free, max(descriptor["bytes"], descriptor["base"]["bytes"])+64*1024*1024)
        with patch("src.pop_lab_background.shutil.disk_usage", return_value=SimpleNamespace(free=free)):
            self.assert_bad_descriptor(store, saved, descriptor)
        self.assertIs(store._page_checkpoint_state, original)
        self.assertTrue(original.path.is_file())
        self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])

    def test_metadata_growth_reserve_preserves_verified_state_after_copy_can_fit(self):
        from src import pop_lab_background as background
        store, saved, job, _ = self.page_source()
        self.advance_captured(job)
        saved, _ = self.page_save(store, saved, job)
        original = self.keep_state(store)
        before = self.digest(original.path)
        self.advance_captured(job)
        reserve = 2*background._CHECKPOINT_PAGE_RAW_BYTES+64*1024*1024
        free = reserve+2*original.path.stat().st_size
        with job._connect() as connection:
            raw_bytes = connection.execute("PRAGMA page_count").fetchone()[0]*connection.execute("PRAGMA page_size").fetchone()[0]
        self.assertGreater(free, raw_bytes+64*1024*1024)
        made = []
        create = tempfile.mkdtemp
        def capture(*args, **kwargs):
            folder = Path(create(*args, **kwargs)); made.append(folder)
            return str(folder)
        with patch("src.pop_lab_background.tempfile.mkdtemp", side_effect=capture), \
             patch("src.pop_lab_background.shutil.disk_usage", return_value=SimpleNamespace(free=free)):
            with self.assertRaises(BackgroundError): store.checkpoint(saved, job, "metadata growth cannot fit")
        self.assertTrue(any(folder.name.startswith("pop-page-map-") for folder in made))
        self.assertTrue(all(not folder.exists() for folder in made))
        self.assertIs(store._page_checkpoint_state, original)
        self.assertEqual(self.digest(original.path), before)
        self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])

    def assert_changed_capture_rejected(self, mutation):
        store, saved, job, _ = self.page_source()
        previous = self.keep_state(store)
        before_map = self.digest(previous.path)
        self.advance_captured(job)
        expected = self.oracle(job)
        with store.capture_checkpoint(saved, job) as capture:
            frozen = Path(capture.job.path)
            self.assertGreater(frozen.stat().st_size, len(previous.hashes)//32*4096)
            fingerprint = store._page_fingerprint
            changed = []
            def alter(path, **kwargs):
                result = fingerprint(path, **kwargs)
                if Path(path) == frozen and not changed:
                    changed.append(True)
                    with frozen.open("r+b") as stream:
                        if mutation == "growth":
                            stream.seek(0, 2); stream.write(b"x"*4096)
                        elif mutation == "truncation":
                            stream.truncate(result[0]-4096)
                        else:
                            position = result[0]-4096+64
                            stream.seek(position); value = stream.read(1)
                            stream.seek(position); stream.write(bytes([value[0]^1]))
                return result
            made = []
            create = tempfile.mkdtemp
            def temporary(*args, **kwargs):
                folder = Path(create(*args, **kwargs)); made.append(folder)
                return str(folder)
            with patch.object(store, "_page_fingerprint", side_effect=alter), \
                 patch.object(store, "_mutate_manifest", wraps=store._mutate_manifest) as parent, \
                 patch("src.pop_lab_background.tempfile.mkdtemp", side_effect=temporary):
                with self.assertRaises((BackgroundError, ValueError)):
                    store.publish_checkpoint(saved, capture, "mutated capture must not publish", status="partial")
            parent.assert_not_called()
            self.assertTrue(changed)
            self.assertTrue(all(not folder.exists() for folder in made))
        self.assertFalse(frozen.exists())
        self.assertIs(store._page_checkpoint_state, previous)
        self.assertEqual(self.digest(previous.path), before_map)
        self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])
        self.assertEqual(self.oracle(job), expected)

    def test_captured_growth_and_truncation_cannot_publish_a_mismatched_snapshot(self):
        for mutation in ("growth", "truncation"):
            with self.subTest(mutation=mutation):
                self.assert_changed_capture_rejected(mutation)

    def test_changed_page_bytes_must_match_fingerprints_before_parent_cas(self):
        self.assert_changed_capture_rejected("same_size_changed_page")

    def test_restore_reserves_target_append_and_metadata_growth_together(self):
        from src import pop_lab_background as background
        store, saved, job, _ = self.page_source()
        empty_map_bytes = self.keep_state(store).path.stat().st_size
        with job._connect() as connection:
            connection.execute("CREATE TABLE combined_space_fixture(payload BLOB)")
            connection.execute("INSERT INTO combined_space_fixture VALUES (?)", (os.urandom(1_100_000),))
        saved, descriptor = self.page_save(store, saved, job)
        previous = self.keep_state(store)
        previous_map = self.digest(previous.path)
        append_bytes = descriptor["bytes"]-descriptor["base"]["bytes"]
        metadata_bytes = max(0, 3*(descriptor["pages"]*512+descriptor["packs"]*256)-empty_map_bytes)
        reserve = 2*background._CHECKPOINT_PAGE_RAW_BYTES+64*1024*1024
        free = reserve+max(append_bytes, metadata_bytes)+min(append_bytes, metadata_bytes)//2
        self.assertGreater(free, descriptor["bytes"]+64*1024*1024)
        self.assertGreaterEqual(free, reserve+append_bytes)
        self.assertGreaterEqual(free, reserve+metadata_bytes)
        self.assertLess(free, reserve+append_bytes+metadata_bytes)
        reader = self.page_store()
        made = []
        create = tempfile.mkdtemp
        def capture(*args, **kwargs):
            folder = Path(create(*args, **kwargs)); made.append(folder)
            return str(folder)
        with patch("src.pop_lab_background.shutil.disk_usage", return_value=SimpleNamespace(free=free)), \
             patch("src.pop_lab_background.tempfile.mkdtemp", side_effect=capture), \
             patch.object(reader, "_apply_page_packs", wraps=reader._apply_page_packs) as apply:
            with self.assertRaisesRegex(BackgroundError, "page metadata"):
                reader.restore_job(saved)
        apply.assert_not_called()
        self.assertTrue(all(not folder.exists() for folder in made))
        self.assertIsNone(getattr(reader, "_page_checkpoint_state", None))
        self.assertIs(store._page_checkpoint_state, previous)
        self.assertEqual(self.digest(previous.path), previous_map)
        self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])


class BatchMemoryGitHub(MemoryGitHub):
    """Atomic commits retain full snapshots and real Git ciphertext identities."""
    def __init__(self):
        super().__init__()
        self.head = "0"*40
        self.commits[self.head] = {}
        self.graphql, self.mutations, self.events, self.behaviors = [], [], [], []
        self.query_behaviors = []
        self.commit_metadata, self.proof_reads = {}, []
        self.proof_fault, self.descendant_count = None, 1
        self.put_paths, self.put_sizes, self.get_paths = [], [], []
        self.transform = None

    @staticmethod
    def blob(raw):
        return hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()

    def view(self, identity, variables):
        import base64
        files = self.commits[identity]
        value = {"oid": identity, "tree": {"oid": hashlib.sha1(_canonical(files)).hexdigest()}}
        for key, name in variables.items():
            if key.startswith("p") and key[1:].isdigit():
                record = files.get(name)
                raw = base64.b64decode(record["content"]) if record else None
                value["f"+key[1:]] = None if raw is None else {
                    "mode": 0o100644, "path": name, "object": {"oid": self.blob(raw), "byteSize": len(raw)}}
        return value

    def advance_head(self, files):
        self.files = deepcopy(files)
        self.head = hashlib.sha1(_canonical([self.head, len(self.events), len(self.graphql), self.files])).hexdigest()
        self.commits[self.head] = deepcopy(self.files)
        return self.head

    def request(self, method, url, **kwargs):
        import base64
        if url == "https://api.github.com/graphql":
            return self.graphql_request(kwargs["json"])
        if method == "GET" and url.startswith("https://api.github.com/repos/G-enterpriseGroup/Screeners/git/commits/"):
            identity = url.rsplit("/", 1)[1]; self.proof_reads.append(identity)
            value = deepcopy(self.commit_metadata.get(identity))
            if value is None: return Response(404)
            if self.proof_fault == "unsigned": value["verification"] = {"verified": False, "reason": "unsigned", "signature": None}
            elif self.proof_fault == "wrong_parent": value["parents"] = [{"sha": "f"*40}]
            elif self.proof_fault == "wrong_tree": value["tree"]["sha"] = "f"*40
            elif self.proof_fault == "wrong_oid": value["sha"] = "f"*40
            return Response(200, value)
        response = super().request(method, url, **kwargs)
        suffix = url.split("/Screeners", 1)[1]
        if suffix.startswith("/contents/"):
            path = suffix[len("/contents/"):]
            if method == "PUT" and response.status_code == 201:
                self.head = response.payload["commit"]["sha"]
                self.events.append(("put", path)); self.put_paths.append(path)
                self.put_sizes.append(len(_canonical(kwargs["json"])))
            elif method == "GET":
                self.get_paths.append(path)
                if response.status_code == 200:
                    value = response.json(); raw = base64.b64decode(value["content"])
                    value.update(path=path, type="file", size=len(raw))
                    if self.proof_fault == "wrong_cipher" and kwargs.get("params", {}).get("ref") in self.commit_metadata:
                        value["sha"] = "f"*40
                    response = Response(200, value)
        return response

    def graphql_request(self, body):
        import base64
        self.graphql.append(deepcopy(body)); variables = body["variables"]
        if "input" not in variables:
            action = self.query_behaviors.pop(0) if self.query_behaviors else None
            failure = self.service_reply(action)
            if failure is not None: return failure
            response = {"data": {"repository": {"ref": {"target": self.view(self.head, variables)}}}}
        else:
            self.mutations.append(deepcopy(body))
            action = self.behaviors.pop(0) if self.behaviors else None
            if action == "partial_before":
                item = variables["input"]["fileChanges"]["additions"][0]
                raw = base64.b64decode(item["contents"], validate=True)
                parent = self.head
                identity = self.advance_head({**self.files, item["path"]: {"encoding": "base64", "content": item["contents"], "sha": self.blob(raw)}})
                self.commit_metadata[identity] = {"sha": identity, "tree": {"sha": self.view(identity, {})["tree"]["oid"]},
                    "parents": [{"sha": parent}], "verification": {"verified": True, "reason": "valid", "signature": "synthetic signed commit"}}
                self.events.append(("concurrent", item["path"]))
                raise requests.Timeout("private transport details")
            if action and action.endswith("_before"):
                failure = self.service_reply(action)
                if failure is not None: return failure
            if action == "denied_http": return Response(403, {"message": "Resource not accessible by integration"})
            if action == "denied_graphql":
                return Response(200, {"errors": [{"type": "FORBIDDEN", "message": "private transport details"}], "data": {"createCommitOnBranch": None}})
            if action == "stale":
                self.advance_head({**self.files, "unrelated.txt": {"content": base64.b64encode(b"concurrent").decode(), "encoding": "base64"}})
            data = variables["input"]
            assert data["branch"] == {"repositoryNameWithOwner": "G-enterpriseGroup/Screeners", "branchName": "pop-lab-data"}
            if data["expectedHeadOid"] != self.head:
                return Response(200, {"errors": [{"type": "STALE_DATA", "path": ["createCommitOnBranch"]}], "data": {"createCommitOnBranch": None}})
            parent, files = self.head, deepcopy(self.files)
            additions = data["fileChanges"]["additions"]
            assert len({item["path"] for item in additions}) == len(additions)
            for item in additions:
                assert item["path"] not in files, "Immutable paths must never be overwritten"
                raw = base64.b64decode(item["contents"], validate=True)
                files[item["path"]] = {"encoding": "base64", "content": item["contents"], "sha": self.blob(raw)}
            identity = self.advance_head(files)
            self.events.append(("batch", tuple(item["path"] for item in additions)))
            commit = {**self.view(identity, variables), "parents": {"nodes": [{"oid": parent}]}, "signature": {"isValid": True, "state": "VALID"}}
            self.commit_metadata[identity] = {"sha": identity, "tree": {"sha": commit["tree"]["oid"]},
                "parents": [{"sha": parent}], "verification": {"verified": True, "reason": "valid", "signature": "synthetic signed commit"}}
            response = {"data": {"createCommitOnBranch": {"commit": commit}}}
            if action == "timeout_descendant_after":
                for number in range(self.descendant_count):
                    parent = self.head
                    next_head = self.advance_head({**self.files, f"heartbeat-{number}.txt": {
                        "encoding": "base64", "content": base64.b64encode(str(number).encode()).decode()}})
                    self.commit_metadata[next_head] = {"sha": next_head, "tree": {"sha": self.view(next_head, {})["tree"]["oid"]},
                        "parents": [{"sha": parent}], "verification": {"verified": True, "reason": "valid", "signature": "synthetic signed commit"}}
                raise requests.Timeout("private transport details")
            if action and action.endswith("_after"):
                failure = self.service_reply(action)
                if failure is not None: return failure
        if self.transform: response = self.transform(deepcopy(response), body)
        return Response(200, response)

    @staticmethod
    def service_reply(action):
        if not action: return None
        name = action.removesuffix("_before").removesuffix("_after")
        if name == "timeout": raise requests.Timeout("private transport details")
        if name == "connection": raise requests.ConnectionError("private transport details")
        if name == "ssl": raise requests.exceptions.SSLError("private transport details")
        if name.startswith("http") and name[4:].isdigit():
            return Response(int(name[4:]), {"message": "Synthetic provider failure"})
        malformed = {"http500_errors_empty": [], "http500_errors_null": None, "http500_errors_string": "private transport details"}
        if name in malformed:
            return Response(500, {"data": {"createCommitOnBranch": None}, "errors": malformed[name]})
        if name.startswith("http500_"):
            label = {"http500_forbidden": "FORBIDDEN", "http500_rate": "RATE_LIMITED",
                     "http500_policy": "PAYLOAD_TOO_LARGE", "http500_internal": "INTERNAL"}[name]
            return Response(500, {"data": {"createCommitOnBranch": None}, "errors": [
                {"type": label, "message": "private transport details"}]})
        variants = {
            "internal_type": [{"type": "INTERNAL"}],
            "service_code": [{"extensions": {"code": "SERVICE_UNAVAILABLE"}}],
            "service_both": [{"type": "INTERNAL", "extensions": {"code": "SERVICE_UNAVAILABLE"}}],
            "conflicting_labels": [{"type": "INTERNAL", "extensions": {"code": "FORBIDDEN"}}],
            "mixed_forbidden": [{"type": "INTERNAL"}, {"type": "FORBIDDEN"}],
            "mixed_rate": [{"type": "INTERNAL"}, {"extensions": {"code": "RATE_LIMITED"}}],
            "unknown_type": [{"type": "UNRECOGNIZED"}],
            "untyped": [{}],
        }
        if name not in variants: return None
        errors = [{**item, "message": "private transport details", "path": ["createCommitOnBranch"]} for item in variants[name]]
        return Response(200, {"data": {"createCommitOnBranch": None}, "errors": errors})


class BatchCheckpointTests(unittest.TestCase):
    GitHub = BatchMemoryGitHub
    setUp = CheckpointStorageTests.setUp
    track = CheckpointStorageTests.track
    digest = staticmethod(CheckpointStorageTests.digest)
    PACK_PREFIX = PageCheckpointTests.PACK_PREFIX
    INDEX_PREFIX = PageCheckpointTests.INDEX_PREFIX
    keep_state = PageCheckpointTests.keep_state
    legacy_source = PageCheckpointTests.legacy_source
    page_source = PageCheckpointTests.page_source
    page_save = PageCheckpointTests.page_save
    page_descriptor = staticmethod(PageCheckpointTests.page_descriptor)
    oracle = PageCheckpointTests.oracle
    assert_restored_exact = PageCheckpointTests.assert_restored_exact
    advance_captured = staticmethod(PageCheckpointTests.advance_captured)

    def page_store(self):
        return BackgroundStore(self.store.config, self.http, page_checkpoint_writes=True, batch_checkpoint_writes=True)

    @contextmanager
    def transport(self, store, *, corrupt=False):
        import base64
        @contextmanager
        def batch(plan, names, path):
            snapshot = self.http.commits[plan["commit"]]
            self.assertEqual(plan["tree"], self.http.view(plan["commit"], {})["tree"]["oid"])
            def read(name):
                self.assertIn(name, names)
                raw = base64.b64decode(snapshot[name]["content"], validate=True)
                self.assertEqual(plan["objects"][name], (self.http.blob(raw), len(raw)))
                self.http.events.append(("verified-read", name, plan["commit"]))
                return (raw[:-1]+bytes([raw[-1]^1]) if corrupt else raw), plan["objects"][name][0]
            yield read
        with patch.object(store, "_checkpoint_git", return_value="synthetic-git"), patch.object(store, "_checkpoint_bulk_batch", side_effect=batch), patch("src.pop_lab_background.time.sleep"):
            yield

    def snapshot(self):
        path = Path(self.directory.name)/"capture.sqlite"
        path.write_bytes(b"synthetic immutable capture")
        return path

    def queue(self, store, number):
        raw = _canonical([[1, number, 0, 0]])
        digest = store._ensure_page_object(raw, self.INDEX_PREFIX, "pop-lab-sqlite-page-index-v1", items=1)
        return self.INDEX_PREFIX+digest+".enc", raw

    def test_default_constructor_and_fork_preserve_batch_opt_in(self):
        self.assertFalse(self.store.batch_checkpoint_writes)
        store = self.page_store(); other = store.fork_for_checkpoint(session=self.http)
        self.assertTrue(other.batch_checkpoint_writes)
        self.assertTrue(other.page_checkpoint_writes)
        self.assertIs(other._http_gate, store._http_gate)
        self.assertFalse(hasattr(other, "_checkpoint_write_batch"))

    def test_multiple_bounded_commits_preserve_exact_legacy_ciphertext_and_readback(self):
        import base64
        store, expected = self.page_store(), {}
        with self.transport(store), patch("src.pop_lab_background._CHECKPOINT_BATCH_FILES", 2):
            with store._checkpoint_object_batch(self.snapshot(), max_body_bytes=100_000):
                for number in range(7):
                    name, raw = self.queue(store, number); expected[name] = raw
                    self.queue(store, number)
        self.assertEqual(len(self.http.mutations), 4)
        self.assertEqual(sorted(len(body["variables"]["input"]["fileChanges"]["additions"]) for body in self.http.mutations), [1, 2, 2, 2])
        for body in self.http.mutations:
            self.assertLessEqual(len(json.dumps(body, allow_nan=False).encode()), 100_000)
            for item in body["variables"]["input"]["fileChanges"]["additions"]:
                encrypted = base64.b64decode(item["contents"], validate=True)
                document = store._decrypt_document(item["path"], encrypted)
                self.assertEqual(store._decode_page_object(document, document["sha256"], document["bytes"], document["format"]), expected[item["path"]])
                self.assertEqual(store.load_document(item["path"]), document)
        self.assertCountEqual([event[1] for event in self.http.events if event[0] == "verified-read"], expected)
        self.assertFalse(self.http.put_paths)
        self.assertFalse(hasattr(store, "_checkpoint_write_batch"))

    def test_page_digest_and_buffered_reader_keep_all_standard_hash_bytes(self):
        import io
        from src.pop_lab_background import _checkpoint_buffered_pages, _checkpoint_page_digest
        for length in (0, 1, 2047, 2048, 4095, 4096, 4097, 8192):
            for raw in (b"\0"*length, os.urandom(length)):
                self.assertEqual(_checkpoint_page_digest(raw), hashlib.sha256(raw).digest())
        raw = os.urandom(4*1024*1024+4096+37)
        pages = list(_checkpoint_buffered_pages(io.BytesIO(raw)))
        self.assertEqual(b"".join(pages), raw)
        self.assertTrue(all(len(page) == 4096 for page in pages[:-1]))
        self.assertEqual(len(pages[-1]), 37)

    def test_wire_body_limit_splits_every_object_without_total_coverage_limit(self):
        store, path = self.page_store(), self.snapshot()
        with self.transport(store):
            with store._checkpoint_object_batch(path):
                self.queue(store, 0); self.queue(store, 1)
                limit = len(json.dumps(store._checkpoint_batch_body(list(store._checkpoint_write_batch["entries"].values()), "0"*40), allow_nan=False).encode())-1
        self.http.advance_head({}); self.http.mutations.clear()
        with self.transport(store), store._checkpoint_object_batch(path, max_body_bytes=limit):
            for number in range(5): self.queue(store, number)
        self.assertEqual(len(self.http.mutations), 5)
        self.assertTrue(all(len(json.dumps(body, allow_nan=False).encode()) <= limit for body in self.http.mutations))

    def test_stale_expected_head_rebases_without_overwriting_concurrent_content(self):
        store = self.page_store(); self.http.behaviors = ["stale"]
        with self.transport(store), store._checkpoint_object_batch(self.snapshot()):
            expected = [self.queue(store, number)[0] for number in range(3)]
        self.assertEqual(len(self.http.mutations), 2)
        heads = [body["variables"]["input"]["expectedHeadOid"] for body in self.http.mutations]
        self.assertNotEqual(*heads)
        self.assertIn("unrelated.txt", self.http.files)
        self.assertTrue(all(name in self.http.files for name in expected))
        self.assertFalse(self.http.put_paths)

    def test_ambiguous_mutation_recovers_only_after_fresh_verified_head(self):
        for action in ("timeout_before", "timeout_after"):
            with self.subTest(action=action):
                self.http = self.GitHub(); store = self.page_store(); self.http.behaviors = [action]
                with self.transport(store), store._checkpoint_object_batch(self.snapshot()): name, _ = self.queue(store, 9)
                self.assertEqual(["input" in body["variables"] for body in self.http.graphql],
                                 [False, True, False] if action == "timeout_after" else [False, True, False, True])
                self.assertEqual(len(self.http.mutations), 1 if action == "timeout_after" else 2)
                self.assertFalse(hasattr(store, "_checkpoint_write_batch"))
                self.assertIn(name, self.http.files)
                if action == "timeout_before":
                    self.assertEqual(self.http.mutations[0]["variables"]["input"]["fileChanges"],
                                     self.http.mutations[1]["variables"]["input"]["fileChanges"])
                self.assertTrue(any(event[0] == "verified-read" and event[1] == name for event in self.http.events))
                self.assertFalse(self.http.put_paths)

    def test_existing_objects_require_semantic_identity_and_allow_recompression(self):
        import base64
        import zlib
        store, path = self.page_store(), self.snapshot()
        with self.transport(store), store._checkpoint_object_batch(path): name, raw = self.queue(store, 4)
        document = store.load_document(name); document["content"] = base64.b64encode(zlib.compress(raw, 9)).decode()
        store.save_document(name, document); count = len(self.http.mutations)
        with self.transport(store), store._checkpoint_object_batch(path): self.queue(store, 4)
        self.assertEqual(len(self.http.mutations), count)
        store.save_document(name, {**document, "items": 2})
        with self.transport(store), self.assertRaisesRegex(BackgroundError, "content address"):
            with store._checkpoint_object_batch(path): self.queue(store, 4)
        self.assertEqual(len(self.http.mutations), count)

    def test_full_page_checkpoints_keep_exact_rows_cursors_summary_and_parent_order(self):
        store, saved, job, _ = self.page_source()
        for _ in range(2):
            self.advance_captured(job); expected = self.oracle(job); begin = len(self.http.events)
            with self.transport(store), patch("src.pop_lab_background._CHECKPOINT_PAGE_RAW_BYTES", 4200), patch("src.pop_lab_background._CHECKPOINT_BATCH_FILES", 3):
                saved, descriptor = self.page_save(store, saved, job)
            events = self.http.events[begin:]; parent = store._job_path(saved["job_id"], saved["checkpoint"])
            position = next(i for i, event in enumerate(events) if event[:2] == ("put", parent))
            self.assertTrue(any(event[0] == "batch" for event in events[:position]))
            self.assertTrue(all(event[0] not in {"batch", "verified-read"} for event in events[position:]))
            self.assert_restored_exact(BackgroundStore(store.config, self.http), saved, expected, descriptor)
        puts, mutations, queries = len(self.http.put_paths), len(self.http.mutations), len(self.http.graphql)
        with self.transport(store): saved, _ = self.page_save(store, saved, job, "unchanged exact capture")
        self.assertEqual(len(self.http.mutations), mutations)
        self.assertEqual(len(self.http.put_paths)-puts, 3)
        self.assertEqual(len(self.http.graphql), queries)

    def test_denials_and_bad_readback_preserve_parent_cache_and_full_local_job(self):
        for behavior in ("denied_http", "denied_graphql", "bad_readback"):
            with self.subTest(behavior=behavior):
                self.http = self.GitHub(); self.store = BackgroundStore(self.store.config, self.http)
                store, saved, job, _ = self.page_source(); self.advance_captured(job)
                state = store._page_checkpoint_state; previous_map = self.digest(state.path); expected = self.oracle(job)
                before = len(self.http.put_paths)
                if behavior != "bad_readback": self.http.behaviors = [behavior]
                with self.transport(store, corrupt=behavior == "bad_readback"), self.assertRaises(BackgroundError) as error:
                    store.checkpoint(saved, job, "must remain uncommitted")
                self.assertNotIn("private transport details", str(error.exception))
                self.assertIs(store._page_checkpoint_state, state)
                self.assertEqual(self.digest(state.path), previous_map)
                self.assertEqual(self.oracle(job), expected)
                self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])
                self.assertEqual(len(self.http.put_paths), before)
                self.assertFalse(hasattr(store, "_checkpoint_write_batch"))


    def test_stale_exhaustion_and_malformed_metadata_stop_before_fallback(self):
        for behavior in ("stale", "missing_alias", "wrong_mode", "wrong_oid", "wrong_size", "wrong_path", "wrong_parent", "unsigned", "mixed_stale"):
            with self.subTest(behavior=behavior):
                self.http = self.GitHub(); store = self.page_store()
                if behavior == "stale": self.http.behaviors = ["stale"]*4
                else:
                    def transform(value, body):
                        if "input" in body["variables"]:
                            commit = value["data"]["createCommitOnBranch"]["commit"]
                            if behavior == "missing_alias": commit.pop("f0")
                            elif behavior == "wrong_mode": commit["f0"]["mode"] = "100644"
                            elif behavior == "wrong_oid": commit["f0"]["object"]["oid"] = "f"*40
                            elif behavior == "wrong_size": commit["f0"]["object"]["byteSize"] += 1
                            elif behavior == "wrong_path": commit["f0"]["path"] = "unrelated.txt"
                            elif behavior == "wrong_parent": commit["parents"]["nodes"] = []
                            elif behavior == "mixed_stale":
                                return {"data": {"createCommitOnBranch": None}, "errors": [
                                    {"type": "STALE_DATA", "path": ["createCommitOnBranch"]},
                                    {"type": "FORBIDDEN", "path": ["createCommitOnBranch"]}]}
                            else: commit["signature"]["isValid"] = False
                        return value
                    self.http.transform = transform
                with self.transport(store), self.assertRaises(BackgroundError):
                    with store._checkpoint_object_batch(self.snapshot()): self.queue(store, 3)
                self.assertEqual(len(self.http.mutations), 4 if behavior == "stale" else 1)
                self.assertFalse(self.http.put_paths)

    def test_batch_preconditions_fail_before_network_and_nested_state_is_cleaned(self):
        store, path = self.page_store(), self.snapshot()
        for limit in (0, -1, True, 24*1024*1024+1):
            with self.subTest(limit=limit), self.assertRaises(BackgroundError):
                with store._checkpoint_object_batch(path, max_body_bytes=limit): self.fail("invalid limit entered")
        with patch.object(store, "_checkpoint_git", return_value=None), self.assertRaises(BackgroundError):
            with store._checkpoint_object_batch(path): self.fail("missing reader entered")
        with self.transport(store), patch("src.pop_lab_background.shutil.disk_usage", return_value=SimpleNamespace(free=0)), self.assertRaises(BackgroundError):
            with store._checkpoint_object_batch(path): self.fail("insufficient disk entered")
        with self.transport(store), self.assertRaisesRegex(BackgroundError, "overlap"):
            with store._checkpoint_object_batch(path):
                with store._checkpoint_object_batch(path): self.fail("nested batch entered")
        self.assertFalse(self.http.graphql)
        self.assertFalse(hasattr(store, "_checkpoint_write_batch"))


    def test_parent_conflict_keeps_prior_pointer_and_map_after_verified_child_batches(self):
        store, saved, job, _ = self.page_source(); self.advance_captured(job)
        state = store._page_checkpoint_state; old_map = self.digest(state.path); expected = self.oracle(job)
        mutate = store._mutate_manifest
        def replace_owner(job_id, transition):
            mutate(job_id, lambda current: {**current, "lease": "another-owner"})
            return mutate(job_id, transition)
        with self.transport(store), patch.object(store, "_mutate_manifest", side_effect=replace_owner):
            with self.assertRaisesRegex(BackgroundError, "generation was replaced"):
                store.checkpoint(saved, job, "verified children cannot move pointer")
        self.assertTrue(self.http.mutations)
        self.assertTrue(any(event[0] == "verified-read" for event in self.http.events))
        self.assertIs(store._page_checkpoint_state, state)
        self.assertEqual(self.digest(state.path), old_map)
        self.assertEqual(self.oracle(job), expected)
        self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])
        mutate(saved["job_id"], lambda current: {**current, "lease": saved.get("lease")})
        with self.transport(store): updated, descriptor = self.page_save(store, saved, job, "resume verified immutable children")
        self.assert_restored_exact(BackgroundStore(store.config, self.http), updated, expected, descriptor)

    def test_mixed_existing_objects_are_verified_before_only_missing_objects_commit(self):
        store, path = self.page_store(), self.snapshot()
        with self.transport(store), store._checkpoint_object_batch(path):
            existing = [self.queue(store, number)[0] for number in range(2)]
        begin = len(self.http.events)
        with self.transport(store), store._checkpoint_object_batch(path):
            for number in range(3): self.queue(store, number)
        self.assertEqual(len(self.http.mutations), 2)
        additions = self.http.mutations[-1]["variables"]["input"]["fileChanges"]["additions"]
        self.assertEqual(len(additions), 1)
        self.assertNotIn(additions[0]["path"], existing)
        events = self.http.events[begin:]
        position = next(i for i, event in enumerate(events) if event[0] == "batch")
        self.assertCountEqual([event[1] for event in events[:position] if event[0] == "verified-read"], existing)


    def test_head_missing_file_errors_allow_only_requested_explicit_null_aliases(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                self.http = self.GitHub(); store = self.page_store(); path = self.snapshot()
                if existing:
                    with self.transport(store), store._checkpoint_object_batch(path): self.queue(store, 0)
                before = len(self.http.mutations)
                def missing_files(value, body):
                    if "input" not in body["variables"]:
                        head = value["data"]["repository"]["ref"]["target"]
                        value["errors"] = [{"type": "NOT_FOUND", "path": ["repository", "ref", "target", alias],
                                            "message": "Could not resolve requested file"}
                                           for alias, item in head.items() if alias.startswith("f") and item is None]
                    return value
                self.http.transform = missing_files
                with self.transport(store), store._checkpoint_object_batch(path):
                    expected = [self.queue(store, number)[0] for number in range(3)]
                self.assertEqual(len(self.http.mutations)-before, 1)
                additions = self.http.mutations[-1]["variables"]["input"]["fileChanges"]["additions"]
                self.assertEqual(len(additions), 2 if existing else 3)
                self.assertTrue(all(name in self.http.files for name in expected))
                self.assertFalse(self.http.put_paths)
                self.assertFalse(hasattr(store, "_checkpoint_write_batch"))

    def test_head_missing_file_errors_reject_other_scopes_auth_and_incomplete_metadata(self):
        cases = ("repository", "ref", "target", "null_repository", "null_ref", "null_target",
                 "unrequested_alias", "missing_alias", "nonnull_alias", "invalid_head", "invalid_tree",
                 "mixed_auth", "mixed_rate", "wrong_type", "extra_path", "unhashable_alias")
        for behavior in cases:
            with self.subTest(behavior=behavior):
                self.http = self.GitHub(); store = self.page_store()
                def reject_absence(value, body):
                    if "input" in body["variables"]: return value
                    head = value["data"]["repository"]["ref"]["target"]
                    error = {"type": "NOT_FOUND", "path": ["repository", "ref", "target", "f0"],
                             "message": "private provider response details"}
                    errors = [error]
                    if behavior in {"repository", "ref", "target"}:
                        error["path"] = ["repository", "ref", "target"][:{"repository": 1, "ref": 2, "target": 3}[behavior]]
                    elif behavior == "null_repository": value["data"]["repository"] = None
                    elif behavior == "null_ref": value["data"]["repository"]["ref"] = None
                    elif behavior == "null_target": value["data"]["repository"]["ref"]["target"] = None
                    elif behavior == "unrequested_alias": error["path"][-1] = "f7"; head["f7"] = None
                    elif behavior == "missing_alias": head.pop("f0")
                    elif behavior == "nonnull_alias":
                        head["f0"] = {"mode": 0o100644, "path": body["variables"]["p0"], "object": {"oid": "f"*40, "byteSize": 1}}
                    elif behavior == "invalid_head": head["oid"] = "invalid"
                    elif behavior == "invalid_tree": head["tree"] = {"oid": "invalid"}
                    elif behavior == "mixed_auth": errors.append({"type": "FORBIDDEN", "path": error["path"]})
                    elif behavior == "mixed_rate": errors.append({"type": "RATE_LIMITED", "path": error["path"]})
                    elif behavior == "wrong_type": error["type"] = "OTHER"
                    elif behavior == "unhashable_alias": error["path"][-1] = []
                    else: error["path"].append("object")
                    value["errors"] = errors
                    return value
                self.http.transform = reject_absence
                with self.transport(store), self.assertRaises(BackgroundError) as error:
                    with store._checkpoint_object_batch(self.snapshot()): self.queue(store, 1)
                self.assertNotIn("private provider response details", str(error.exception))
                self.assertFalse(self.http.mutations)
                self.assertFalse(self.http.put_paths)
                self.assertFalse(hasattr(store, "_checkpoint_write_batch"))


    def test_mutation_not_found_is_never_reclassified_as_expected_file_absence(self):
        for error_path in (["createCommitOnBranch", "commit", "f0"], ["repository", "ref", "target", "f0"]):
            with self.subTest(error_path=error_path):
                self.http = self.GitHub(); store = self.page_store()
                def rejected_mutation(value, body):
                    if "input" in body["variables"]:
                        return {"data": {"createCommitOnBranch": None}, "errors": [
                            {"type": "NOT_FOUND", "path": error_path, "message": "private mutation details"}]}
                    return value
                self.http.transform = rejected_mutation
                with self.transport(store), self.assertRaises(BackgroundError) as error:
                    with store._checkpoint_object_batch(self.snapshot()): self.queue(store, 1)
                self.assertNotIn("private mutation details", str(error.exception))
                self.assertEqual(len(self.http.mutations), 1)
                self.assertFalse(any(event[0] == "verified-read" for event in self.http.events))
                self.assertFalse(self.http.put_paths)

    def test_expected_file_absence_requires_the_exact_validated_head_query(self):
        store = self.page_store()
        def missing_files(value, body):
            value["errors"] = [{"type": "NOT_FOUND", "path": ["repository", "ref", "target", "f0"]}]
            return value
        self.http.transform = missing_files
        with self.transport(store), self.assertRaises(BackgroundError):
            with store._checkpoint_object_batch(self.snapshot()):
                self.queue(store, 1)
                entries = list(store._checkpoint_write_batch["entries"].values())
                body = store._checkpoint_batch_body(entries)
                body["query"] += " "
                store._checkpoint_batch_graphql(body)
        self.assertFalse(self.http.mutations)
        self.assertFalse(self.http.put_paths)


    def test_temporary_service_failures_reconcile_before_reusing_identical_payloads(self):
        failures = ("http500", "http500_internal", "http502", "http503", "http504", "connection", "internal_type", "service_code", "service_both")
        for failure in failures:
            for timing in ("before", "after"):
                with self.subTest(failure=failure, timing=timing):
                    self.http = self.GitHub(); store = self.page_store(); self.http.behaviors = [failure+"_"+timing]
                    with self.transport(store), store._checkpoint_object_batch(self.snapshot()):
                        names = [self.queue(store, number)[0] for number in range(2)]
                    mutations = ["input" in body["variables"] for body in self.http.graphql]
                    self.assertEqual(mutations, [False, True, False] if timing == "after" else [False, True, False, True])
                    self.assertEqual(len(self.http.mutations), 1 if timing == "after" else 2)
                    self.assertTrue(all(name in self.http.files for name in names))
                    if timing == "before":
                        self.assertEqual(self.http.mutations[0]["variables"]["input"]["fileChanges"],
                                         self.http.mutations[1]["variables"]["input"]["fileChanges"])
                    self.assertCountEqual([event[1] for event in self.http.events if event[0] == "verified-read"], names*(2 if timing == "after" else 1))
                    self.assertFalse(self.http.put_paths)

    def test_head_service_failures_are_bounded_and_cannot_trigger_blind_mutations(self):
        store = self.page_store(); self.http.query_behaviors = ["http503_before", "connection_before"]
        with self.transport(store), store._checkpoint_object_batch(self.snapshot()): self.queue(store, 1)
        self.assertEqual(["input" in body["variables"] for body in self.http.graphql], [False, False, False, True])
        self.assertEqual(len(self.http.mutations), 1)
        self.http = self.GitHub(); store = self.page_store(); self.http.query_behaviors = ["http503_before"]*5
        with self.transport(store), self.assertRaises(BackgroundError):
            with store._checkpoint_object_batch(self.snapshot()): self.queue(store, 1)
        self.assertEqual(len(self.http.graphql), 5)
        self.assertFalse(self.http.mutations)
        self.assertFalse(self.http.put_paths)

    def test_final_read_only_round_recovers_fourth_applied_lost_response_without_fifth_write(self):
        store = self.page_store(); self.http.behaviors = ["http500_before"]*3+["timeout_after"]
        with self.transport(store), store._checkpoint_object_batch(self.snapshot()): name, _ = self.queue(store, 1)
        self.assertEqual(len(self.http.mutations), 4)
        self.assertEqual(["input" in body["variables"] for body in self.http.graphql], [False, True]*4+[False])
        self.assertIn(name, self.http.files)
        self.assertEqual(sum(event[0] == "verified-read" for event in self.http.events), 2)
        self.assertTrue(all(body["variables"]["input"]["fileChanges"] == self.http.mutations[0]["variables"]["input"]["fileChanges"] for body in self.http.mutations))


    def test_uncertain_partial_commit_stops_without_replacing_saved_pointer_or_local_work(self):
        store, saved, job, _ = self.page_source(); self.advance_captured(job)
        state = store._page_checkpoint_state; old_map = self.digest(state.path); expected = self.oracle(job)
        self.http.behaviors = ["partial_before"]; puts = len(self.http.put_paths)
        with self.transport(store), patch("src.pop_lab_background._CHECKPOINT_PAGE_RAW_BYTES", 4200), \
             patch("src.pop_lab_background._CHECKPOINT_BATCH_FILES", 2), self.assertRaisesRegex(BackgroundError, "missing an original immutable object"):
            store.checkpoint(saved, job, "uncertain atomic write cannot be partially proved")
        self.assertEqual(len(self.http.mutations), 1)
        additions = self.http.mutations[0]["variables"]["input"]["fileChanges"]["additions"]
        self.assertEqual(len(additions), 2)
        self.assertIn(additions[0]["path"], self.http.files)
        self.assertNotIn(additions[1]["path"], self.http.files)
        self.assertIs(store._page_checkpoint_state, state)
        self.assertEqual(self.digest(state.path), old_map)
        self.assertEqual(self.oracle(job), expected)
        self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])
        self.assertEqual(len(self.http.put_paths), puts)

    def test_service_recovery_and_stale_head_share_one_bounded_write_budget(self):
        store = self.page_store(); self.http.behaviors = ["http500_before", "stale", "http503_before"]
        with self.transport(store), store._checkpoint_object_batch(self.snapshot()): self.queue(store, 1)
        self.assertEqual(len(self.http.mutations), 4)
        self.assertEqual(["input" in body["variables"] for body in self.http.graphql], [False, True]*4)
        self.assertIn("unrelated.txt", self.http.files)
        self.assertFalse(self.http.put_paths)

    def test_fatal_policy_auth_rate_unknown_and_tls_errors_never_retry_or_switch_writers(self):
        failures = ("ssl", "http400", "http401", "http403", "http404", "http409", "http422", "http429",
                    "http500_forbidden", "http500_rate", "http500_policy",
                    "http500_errors_empty", "http500_errors_null", "http500_errors_string",
                    "conflicting_labels", "mixed_forbidden", "mixed_rate", "unknown_type", "untyped")
        for failure in failures:
            with self.subTest(failure=failure):
                self.http = self.GitHub(); store = self.page_store(); self.http.behaviors = [failure+"_before"]
                with self.transport(store), self.assertRaises(BackgroundError) as error:
                    with store._checkpoint_object_batch(self.snapshot()): self.queue(store, 1)
                self.assertNotIn("private transport details", str(error.exception))
                self.assertEqual(len(self.http.mutations), 1)
                self.assertEqual(["input" in body["variables"] for body in self.http.graphql], [False, True])
                self.assertFalse(self.http.put_paths)
                self.assertFalse(hasattr(store, "_checkpoint_write_batch"))


    def test_persistent_service_failure_preserves_every_row_cursor_cache_and_remote_pointer(self):
        store, saved, job, _ = self.page_source(); self.advance_captured(job)
        state = store._page_checkpoint_state; previous_map = self.digest(state.path); expected = self.oracle(job)
        puts = len(self.http.put_paths); self.http.behaviors = ["http500_before"]*4
        with self.transport(store), self.assertRaises(BackgroundError) as error:
            store.checkpoint(saved, job, "persistent service failure cannot move pointer")
        self.assertEqual(len(self.http.mutations), 4)
        self.assertEqual(sum("input" not in body["variables"] for body in self.http.graphql), 5)
        self.assertNotIn("private transport details", str(error.exception))
        self.assertIs(store._page_checkpoint_state, state)
        self.assertEqual(self.digest(state.path), previous_map)
        self.assertEqual(self.oracle(job), expected)
        self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])
        self.assertEqual(len(self.http.put_paths), puts)
        self.assertFalse(hasattr(store, "_checkpoint_write_batch"))

    def test_recovered_full_checkpoint_preserves_exact_results_cursors_summary_and_children_order(self):
        for failure in ("http500_before", "http500_after"):
            with self.subTest(failure=failure):
                self.http = self.GitHub(); self.store = BackgroundStore(self.store.config, self.http)
                store, saved, job, _ = self.page_source(); self.advance_captured(job); expected = self.oracle(job)
                self.http.behaviors = [failure]
                with self.transport(store): updated, descriptor = self.page_save(store, saved, job)
                self.assert_restored_exact(BackgroundStore(store.config, self.http), updated, expected, descriptor)
                parent = store._job_path(updated["job_id"], updated["checkpoint"])
                position = next(i for i, event in enumerate(self.http.events) if event[:2] == ("put", parent))
                self.assertTrue(any(event[0] == "verified-read" for event in self.http.events[:position]))
                self.assertFalse(any(event[0] in {"batch", "verified-read"} for event in self.http.events[position:]))

    def test_recovery_diagnostic_is_bounded_and_checks_denials_beyond_display_limit(self):
        store = self.page_store()
        errors = [{"type": "INTERNAL", "path": ["private transport details"]*12, "message": "private transport details"} for _ in range(8)]
        errors.append({"type": "FORBIDDEN", "extensions": {"code": "private transport details"}})
        diagnostic, service = store._checkpoint_batch_diagnostic({"query": "private transport details"}, errors)
        self.assertFalse(service)
        self.assertEqual(diagnostic["category"], "permission")
        self.assertEqual(diagnostic["graphql_error_count"], 9)
        self.assertEqual(len(diagnostic["graphql_errors"]), 8)
        self.assertTrue(all(len(row["path"]) <= 8 for row in diagnostic["graphql_errors"]))
        self.assertNotIn("private transport details", json.dumps(diagnostic))
        with self.transport(store), store._checkpoint_object_batch(self.snapshot()):
            self.assertEqual(store._checkpoint_write_batch["limit"], 20*1024*1024)


    def test_recovered_commit_requires_signed_matching_ancestry_tree_oid_and_cipher(self):
        for fault in ("unsigned", "wrong_parent", "wrong_tree", "wrong_oid", "wrong_cipher"):
            with self.subTest(fault=fault):
                self.http = self.GitHub(); self.store = BackgroundStore(self.store.config, self.http)
                store, saved, job, _ = self.page_source(); self.advance_captured(job)
                state = store._page_checkpoint_state; old_map = self.digest(state.path); expected = self.oracle(job)
                self.http.proof_fault = fault; self.http.behaviors = ["timeout_after"]
                puts = len(self.http.put_paths)
                with self.transport(store), self.assertRaises(BackgroundError):
                    store.checkpoint(saved, job, "invalid signed recovery proof")
                self.assertEqual(len(self.http.mutations), 1)
                self.assertTrue(self.http.proof_reads)
                self.assertIs(store._page_checkpoint_state, state)
                self.assertEqual(self.digest(state.path), old_map)
                self.assertEqual(self.oracle(job), expected)
                self.assertEqual(store.get_manifest(saved["job_id"])["checkpoint"], saved["checkpoint"])
                self.assertEqual(len(self.http.put_paths), puts)

    def test_signed_recovery_walks_bounded_heartbeat_descendants_without_another_write(self):
        for descendants in (1, 7, 8):
            with self.subTest(descendants=descendants):
                self.http = self.GitHub(); store = self.page_store()
                self.http.descendant_count = descendants; self.http.behaviors = ["timeout_descendant_after"]
                if descendants < 8:
                    with self.transport(store), store._checkpoint_object_batch(self.snapshot()): name, _ = self.queue(store, 1)
                    self.assertEqual(len(self.http.proof_reads), descendants+1)
                    self.assertIn(name, self.http.files)
                else:
                    with self.transport(store), self.assertRaisesRegex(BackgroundError, "signed ancestry"):
                        with store._checkpoint_object_batch(self.snapshot()): self.queue(store, 1)
                    self.assertEqual(len(self.http.proof_reads), 8)
                self.assertEqual(len(self.http.mutations), 1)
                self.assertFalse(self.http.put_paths)


if __name__ == "__main__":
    unittest.main()
