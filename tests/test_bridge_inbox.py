import copy
import hashlib
import json
import time
import unittest
from unittest.mock import Mock, patch

import requests

from src.bridge_inbox import (
    BridgeInboxClient,
    InboxAuthError,
    InboxConfig,
    InboxConfigurationError,
    InboxConflictError,
    InboxError,
    InboxValidationError,
    configured_inbox,
    resolve_requested_account,
    validate_draft,
)


def ticket(**changes):
    value = {"symbol": "AAPL", "action": "BUY", "quantity": 100, "limit_price": 180}
    value.update(changes)
    return value


def draft(**changes):
    text = json.dumps(ticket(), indent=2)
    value = {"id": "draft_001", "revision": 1, "state": "QUEUED", "ticket_json": text,
             "ticket_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
             "requested_account": "Raj Singh", "created_at": time.time() - 10,
             "expires_at": time.time() + 3600, "source": "ChatGPT"}
    value.update(changes)
    return value


class Response:
    def __init__(self, value=None, status=200, *, url=None, content=None):
        self.status_code = status
        self.content = json.dumps(value).encode("utf-8") if content is None else content
        self.url = url
        self.history = []


def client_with(*responses):
    http = Mock()
    http.request.side_effect = list(responses)
    config = InboxConfig(api_token="inbox-secret", site_access_token="site-secret")
    return BridgeInboxClient(config, session=http), http


class InboxConfigurationTests(unittest.TestCase):
    def test_absent_config_is_disabled_and_other_feature_keys_are_not_used(self):
        self.assertIsNone(configured_inbox({}))
        self.assertIsNone(configured_inbox({"pop_lab": {"runner_key": "unrelated"}, "github": {"bridge_token": "unrelated"}}))

    def test_dedicated_config_defaults_and_safe_representation(self):
        client = configured_inbox({"bridge_inbox": {"api_token": "inbox-secret", "site_access_token": "site-secret"}})
        self.assertEqual(client.config.terminal_id, "terminal8")
        self.assertEqual(client.config.base_url, "https://etrade-bridge.rajsingh-roc.chatgpt.site")
        for display in (repr(client.config), client.safe_status):
            self.assertNotIn("inbox-secret", display)
            self.assertNotIn("site-secret", display)

    def test_incomplete_config_rejects_without_leaking_values(self):
        with self.assertRaises(InboxConfigurationError) as caught:
            configured_inbox({"bridge_inbox": {"api_token": "sensitive-value"}})
        self.assertNotIn("sensitive-value", str(caught.exception))
        for section in ["bad", {"api_token": 123, "site_access_token": "secret"}]:
            with self.subTest(section=section), self.assertRaises(InboxConfigurationError):
                configured_inbox({"bridge_inbox": section})

    def test_requires_https_origin_without_path_auth_query_or_fragment(self):
        for base in ["http://example.com", "https://user:password@example.com", "https://example.com/path", "https://example.com?token=secret", "https://example.com#secret", "//example.com", "https://example.com:bad"]:
            with self.subTest(base=base), self.assertRaises(InboxConfigurationError):
                InboxConfig(api_token="a", site_access_token="b", base_url=base)
        with self.assertRaises(InboxConfigurationError):
            InboxConfig(api_token="secret\r\ninjected", site_access_token="b")


class InboxDraftTests(unittest.TestCase):
    def test_exact_utf8_hash_is_checked_before_normalizing(self):
        original = draft()
        before = copy.deepcopy(original)
        value = validate_draft(original)
        self.assertEqual(value["ticket"]["legs"][0]["quantity"], 100)
        self.assertEqual(value["ticket_json"], original["ticket_json"])
        self.assertEqual(original, before)
        with self.assertRaisesRegex(InboxValidationError, "integrity"):
            validate_draft({**original, "ticket_json": json.dumps(ticket())})
        with self.assertRaisesRegex(InboxValidationError, "integrity"):
            validate_draft({**original, "ticket_hash": "0" * 64})

    def test_research_provenance_survives_validated_inbox_import(self):
        text = json.dumps(ticket(research_only=True, source_status="CLOSING SNAPSHOT // NOT LIVE"))
        value = validate_draft(draft(ticket_json=text, ticket_hash=hashlib.sha256(text.encode()).hexdigest()))
        self.assertTrue(value["ticket"]["research_only"])
        self.assertEqual(value["ticket"]["source_status"], "CLOSING SNAPSHOT // NOT LIVE")

    def test_rejects_duplicate_json_keys_nonfinite_and_invalid_model_ticket(self):
        for text in ['{"symbol":"AAPL","symbol":"MSFT"}', json.dumps(ticket(quantity=1.5)), json.dumps(ticket(limit_price=float("nan"))), "[]"]:
            with self.subTest(text=text), self.assertRaises(InboxValidationError):
                validate_draft(draft(ticket_json=text, ticket_hash=hashlib.sha256(text.encode()).hexdigest()))

    def test_rejects_malformed_envelope_fields_and_excessive_bytes(self):
        for changes in [{"id": "../another"}, {"revision": True}, {"revision": 0}, {"state": "APPROVED"}, {"state": []}, {"requested_account": {"alias": "Raj"}}, {"created_at": float("inf")}, {"expires_at": 0}, {"created_at": time.time() + 600}, {"source": "bad\nsource"}]:
            with self.subTest(changes=changes), self.assertRaises(InboxValidationError):
                validate_draft(draft(**changes))
        text = " " * 64001
        with self.assertRaises(InboxValidationError):
            validate_draft(draft(ticket_json=text, ticket_hash=hashlib.sha256(text.encode()).hexdigest()))

    def test_expired_draft_cannot_be_imported_but_can_be_audited(self):
        value = draft(created_at=time.time() - 120, expires_at=time.time() - 60)
        with self.assertRaisesRegex(InboxValidationError, "expired"):
            validate_draft(value)
        self.assertTrue(validate_draft(value, allow_expired=True)["expired"])

    def test_iso_timestamps_are_normalized_with_explicit_timezone(self):
        value = validate_draft(draft(created_at="2026-01-01T00:00:00Z", expires_at="2099-01-01T00:00:00+00:00"))
        self.assertIsInstance(value["expires_at"], float)
        with self.assertRaises(InboxValidationError):
            validate_draft(draft(created_at="2026-01-01T00:00:00"))


class InboxAccountTests(unittest.TestCase):
    def setUp(self):
        self.accounts = [
            {"accountIdKey": "raj-key", "accountId": "12345474", "accountDesc": "Raj Singh", "accountStatus": "ACTIVE"},
            {"accountIdKey": "bal-key", "accountId": "12341234", "accountName": "Baljinder Singh", "accountStatus": "ACTIVE"},
            {"accountIdKey": "closed-key", "accountId": "12349876", "accountDesc": "Closed Account", "accountStatus": "CLOSED"},
        ]

    def test_exact_fullname_unique_firstname_and_suffix_resolution(self):
        for query in ["Raj Singh", "RAJ", "5474", "Raj Singh • 5474", "Raj Singh (5474)", "Raj Singh 5474", "ending in 5474", "x5474"]:
            with self.subTest(query=query):
                self.assertEqual(resolve_requested_account(query, self.accounts), "raj-key")
        self.assertEqual(resolve_requested_account("Baljinder", self.accounts), "bal-key")

    def test_explicit_unknown_ambiguous_or_inactive_request_never_defaults(self):
        for query in ["Unknown", "Closed Account", "9876", "Raj Singh 1234", "Baljinder 5474"]:
            with self.subTest(query=query), self.assertRaises(InboxValidationError):
                resolve_requested_account(query, self.accounts)
        self.accounts.append({"accountIdKey": "raj-other", "accountId": "99995555", "accountName": "Raj Another", "accountStatus": "ACTIVE"})
        with self.assertRaisesRegex(InboxValidationError, "ambiguous"):
            resolve_requested_account("Raj", self.accounts)
        self.assertEqual(resolve_requested_account("Raj Singh", self.accounts), "raj-key")

    def test_no_requested_account_defaults_only_to_available_5474(self):
        self.assertEqual(resolve_requested_account(None, self.accounts), "raj-key")
        self.assertIsNone(resolve_requested_account(None, self.accounts[1:]))


class InboxHttpTests(unittest.TestCase):
    def test_list_request_is_private_scoped_bounded_and_has_no_redirects(self):
        inbox, http = client_with(Response({"schema_version": 1, "terminal_id": "terminal8", "drafts": [draft()], "next_cursor": "page-2"}))
        page = inbox.list_drafts(cursor="page-1")
        self.assertEqual(page["next_cursor"], "page-2")
        method, url = http.request.call_args.args
        kwargs = http.request.call_args.kwargs
        self.assertEqual((method, url), ("GET", inbox.config.base_url + "/api/terminal/inbox"))
        self.assertEqual(kwargs["params"], {"terminal_id": "terminal8", "limit": 25, "cursor": "page-1"})
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer inbox-secret")
        self.assertEqual(kwargs["headers"]["OAI-Sites-Authorization"], "Bearer site-secret")
        self.assertEqual(kwargs["timeout"], 15)
        self.assertFalse(kwargs["allow_redirects"])
        self.assertNotIn("secret", url)

    def test_page_checks_scope_and_preserves_empty_pages_with_cursor(self):
        inbox, _ = client_with(Response({"schema_version": 1, "terminal_id": "terminal8", "drafts": [], "next_cursor": "keep-going"}))
        self.assertEqual(inbox.list_drafts()["next_cursor"], "keep-going")
        for changes in [{"terminal_id": "someone-else"}, {"schema_version": 2}, {"schema_version": True}, {"drafts": [draft(), draft()]}, {"drafts": [draft(terminal_id="another-terminal")]}]:
            value = {"schema_version": 1, "terminal_id": "terminal8", "drafts": [], "next_cursor": None, **changes}
            inbox, _ = client_with(Response(value))
            with self.subTest(changes=changes), self.assertRaises(InboxValidationError):
                inbox.list_drafts()

    def test_get_rejects_different_reference_or_path_injection_before_request(self):
        inbox, http = client_with(Response(draft(id="different")))
        with self.assertRaises(InboxValidationError):
            inbox.get_draft("draft_001")
        with self.assertRaises(InboxValidationError):
            inbox.get_draft("../other")
        self.assertEqual(http.request.call_count, 1)

    def test_claim_returns_exact_advanced_draft_and_opaque_lease(self):
        inbox, http = client_with(Response({"draft": draft(revision=2, state="CLAIMED"), "lease_token": "lease-secret"}))
        value = inbox.claim("draft_001", 1, "session_001")
        self.assertEqual(value["draft"]["revision"], 2)
        self.assertEqual(value["lease_token"], "lease-secret")
        self.assertEqual(http.request.call_args.kwargs["json"], {"terminal_id": "terminal8", "draft_id": "draft_001", "expected_revision": 1, "client_session_id": "session_001"})
        inbox, _ = client_with(Response({"draft": draft(), "lease_token": "lease-secret"}))
        with self.assertRaises(InboxValidationError):
            inbox.claim("draft_001", 1, "session_001")

    def test_same_session_claim_and_safe_update_replays_may_keep_revision(self):
        inbox, http = client_with(Response({"draft": draft(revision=2, state="CLAIMED"), "lease_token": "same-lease"}),
                                  Response({"draft": draft(revision=3, state="IMPORTED")}))
        claimed = inbox.claim("draft_001", 2, "session_001")
        self.assertEqual(claimed["lease_token"], "same-lease")
        imported = inbox.update("draft_001", 3, "session_001", "same-lease", "import")
        self.assertEqual(imported["draft"]["revision"], 3)
        self.assertEqual(http.request.call_count, 2)

    def test_reserve_and_results_are_single_cas_posts_without_broker_credentials(self):
        inbox, http = client_with(Response({"draft": draft(revision=5, state="SUBMITTING"), "reservation_created": True}), Response({"draft": draft(revision=6, state="UNKNOWN")}))
        reserved = inbox.update("draft_001", 4, "session_001", "lease-secret", "reserve_submission", account_selection_name="Raj Singh")
        self.assertEqual(reserved["draft"]["state"], "SUBMITTING")
        done = inbox.update("draft_001", 5, "session_001", "lease-secret", "result", result={"status": "UNKNOWN", "message": "Broker response unavailable"})
        self.assertEqual(done["draft"]["state"], "UNKNOWN")
        self.assertEqual(http.request.call_count, 2)
        for call in http.request.call_args_list:
            self.assertEqual(call.args[0], "POST")
            self.assertNotIn("oauth", json.dumps(call.kwargs["json"]))
        with self.assertRaises(InboxValidationError):
            inbox.update("draft_001", 4, "session_001", "lease-secret", "reserve_submission")
        self.assertEqual(http.request.call_count, 2)

    def test_reservation_must_be_new_and_advance_revision_even_if_response_succeeds(self):
        for response in [{"draft": draft(revision=5, state="SUBMITTING")},
                         {"draft": draft(revision=4, state="SUBMITTING"), "reservation_created": True},
                         {"draft": draft(revision=5, state="SUBMITTING"), "reservation_created": False}]:
            inbox, http = client_with(Response(response))
            with self.subTest(response=response), self.assertRaises(InboxConflictError):
                inbox.update("draft_001", 4, "session_001", "lease-secret", "reserve_submission", account_selection_name="Raj Singh")
            self.assertEqual(http.request.call_count, 1)

    def test_heartbeat_sends_only_safe_account_inventory(self):
        inbox, http = client_with(Response({"ok": True}))
        inbox.heartbeat(connected=True, expires_at=time.time() + 600, accounts=[{"selection_name": "Raj", "account_name": "Raj Singh", "last4": "5474", "status": "ACTIVE", "accountIdKey": "must-not-send", "oauth_token": "must-not-send"}], client_session_id="session_001")
        encoded = json.dumps(http.request.call_args.kwargs["json"])
        self.assertNotIn("must-not-send", encoded)
        self.assertNotIn("accountIdKey", encoded)
        self.assertNotIn("oauth_token", encoded)

    def test_auth_conflict_redirect_and_network_errors_are_safe_and_never_retried(self):
        for status, error in [(401, InboxAuthError), (403, InboxAuthError), (302, InboxAuthError), (409, InboxConflictError), (412, InboxConflictError), (404, InboxError), (429, InboxError), (500, InboxError)]:
            inbox, http = client_with(Response({"error": "inbox-secret site-secret"}, status=status))
            with self.subTest(status=status), self.assertRaises(error) as caught:
                inbox.claim("draft_001", 1, "session_001")
            self.assertEqual(http.request.call_count, 1)
            self.assertNotIn("inbox-secret", str(caught.exception))
            self.assertNotIn("site-secret", str(caught.exception))
        inbox, http = client_with(requests.Timeout("secret-full-url"))
        with self.assertRaises(InboxError) as caught:
            inbox.claim("draft_001", 1, "session_001")
        self.assertEqual(http.request.call_count, 1)
        self.assertNotIn("secret-full-url", str(caught.exception))

    def test_response_origin_and_format_are_checked(self):
        for response in [Response({}, url="https://another.example/api/terminal/inbox"), Response(content=b"not json"), Response(content=b"{" + b" " * (512 * 1024) + b"}")]:
            inbox, _ = client_with(response)
            with self.subTest(response=response), self.assertRaises(InboxError):
                inbox.list_drafts()


if __name__ == "__main__":
    unittest.main()
