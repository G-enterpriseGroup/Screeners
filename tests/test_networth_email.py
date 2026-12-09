"""Synthetic saved balances only; no financial or email provider connections."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import smtplib
import unittest
from unittest.mock import patch
import uuid

import requests

from src.networth_email import EmailConfig, build_email_snapshot, parse_recipients, send_email_snapshot
from src.networth_store import NetworthError


NOW = datetime(2026, 12, 8, 17, tzinfo=timezone.utc)
SLOT = "2026-12-08T12:00:00-05:00"
MANUAL = str(uuid.UUID(int=1))


def state():
    return {"version": 1, "items": {"secret-item": {"access_token": "access-secret", "label": "Example"}},
            "accounts": {
                "secret-account": {"account_id": "secret-account", "item_id": "secret-item", "name": "Cash <script>",
                                   "type": "depository", "current": 1000, "currency": "USD", "as_of": NOW.isoformat()},
                "debt": {"account_id": "debt", "item_id": "secret-item", "name": "Credit", "type": "credit", "current": 200,
                         "currency": "USD", "as_of": NOW.isoformat()}},
            "preferences": {"secret-account": {"nickname": "Savings & <cash>"}}, "pending_links": {"link-secret": {}},
            "last_sync": NOW.isoformat(), "email_settings": {"recipients": ["one@example.com", "two@example.com"], "scheduled_enabled": True}}


class Store:
    scope = "synthetic-ledger"

    def __init__(self):
        self.state = state()
        self.days = {}
        self.before_update = None
        self.fail_receipt = False

    def read_state(self):
        return deepcopy(self.state)

    def read_day(self, day):
        return deepcopy(self.days.get(day))

    def update_state(self, callback):
        if self.before_update:
            action, self.before_update = self.before_update, None
            action(self.state)
        value = deepcopy(self.state)
        replacement = callback(value)
        if replacement is not None:
            value = replacement
        if self.fail_receipt and any(job.get("status") == "sent" for job in value.get("email_deliveries", {}).values()):
            raise NetworthError("Synthetic receipt save failure")
        self.state = value
        return deepcopy(value)


class Session:
    def __init__(self):
        self.calls = []
        self.error = None
        self.code = 200
        self.data = {"data": [{"id": "id-one"}, {"id": "id-two"}]}
        self.during_post = None

    def post(self, url, **kwargs):
        self.calls.append((url, deepcopy(kwargs)))
        if self.during_post:
            self.during_post()
        if self.error:
            raise self.error
        owner = self

        class Response:
            status_code = owner.code

            def json(self):
                return owner.data
        return Response()


class SMTP:
    def __init__(self):
        self.calls = []
        self.refused = {}
        self.error = None

    def login(self, user, password):
        self.calls.append(("login", user))

    def send_message(self, message, **kwargs):
        self.calls.append(("send", message, kwargs))
        if self.error:
            raise self.error
        return self.refused


class EmailTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.config = EmailConfig("synthetic-key", "Terminal <snapshot@example.com>")
        self.session = Session()

    def send(self, **kwargs):
        return send_email_snapshot(self.store, self.config, manual_id=MANUAL,
                                   expected_recipients=["one@example.com", "two@example.com"],
                                   session=self.session, now=NOW, **kwargs)

    def test_recipient_normalization_empty_and_validation(self):
        self.assertEqual(parse_recipients("One@EXAMPLE.com; two@example.com\none@example.com"), ["One@example.com", "two@example.com"])
        self.assertEqual(parse_recipients([]), [])
        self.assertEqual(parse_recipients(""), [])
        for bad in ("a@example.com\r\nBcc: b@example.com", "Name <a@example.com>", "no-at", "a@b", "a..b@example.com", [None]):
            with self.subTest(bad=bad), self.assertRaises(NetworthError):
                parse_recipients(bad)
        with self.assertRaises(NetworthError):
            parse_recipients([f"user{i}@example.com" for i in range(51)])

    def test_runtime_absent_partial_and_secret_redaction(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(EmailConfig.from_runtime({}))
            with self.assertRaises(NetworthError) as error:
                EmailConfig.from_runtime({"networth": {"email_api_key": "sensitive-credential"}})
            self.assertNotIn("sensitive", str(error.exception))
            config = EmailConfig.from_runtime({"networth": {"email_from": "sender@gmail.com", "email_smtp_password": "app-password"}})
            self.assertEqual(config.provider, "gmail")
            self.assertNotIn("app-password", repr(config))
            with self.assertRaises(NetworthError):
                EmailConfig("synthetic-key", "sender@gmail.com")
            with self.assertRaises(NetworthError) as error:
                EmailConfig("", "sender@gmail.com", "sensitive-秘密")
            self.assertNotIn("sensitive", str(error.exception))

    def test_snapshot_escape_equity_allocation_signs_and_no_tokens(self):
        data = state()
        data["accounts"]["allocation"] = {"account_id": "allocation", "name": "Capital", "current": 500, "currency": "USD"}
        data["preferences"]["allocation"] = {"classification": "Equity"}
        snapshot = build_email_snapshot(data)
        self.assertIn("Savings &amp; &lt;cash&gt;", snapshot["html"])
        self.assertIn("Credit: -200.00", snapshot["text"])
        self.assertIn("Total Assets: 1,000.00", snapshot["text"])
        self.assertIn("Total Equity: 800.00", snapshot["text"])
        self.assertIn("Unallocated equity: 300.00", snapshot["text"])
        self.assertIn("Total Liabilities & Equity: 1,000.00", snapshot["text"])
        for secret in ("secret-account", "secret-item", "access-secret", "link-secret"):
            self.assertNotIn(secret, str(snapshot))

    def test_unknown_negative_credit_currency_and_stale(self):
        data = state()
        data["accounts"]["debt"]["current"] = -25
        data["accounts"]["other"] = {"account_id": "other", "name": "Foreign", "current": None, "currency": "EUR", "type": "depository"}
        data["accounts"]["unknown"] = {"account_id": "unknown", "name": "Unclassified", "current": 50, "currency": "UNKNOWN"}
        data["items"]["secret-item"]["error"] = "PLAID_INSTITUTION_DOWN"
        snapshot = build_email_snapshot(data)
        self.assertIn("Total Equity: 1,025.00", snapshot["text"])
        self.assertIn("Total Assets: —", snapshot["text"])
        self.assertIn("EUR", snapshot["text"])
        self.assertIn("Unclassified accounts", snapshot["text"])
        self.assertIn("previously saved", snapshot["text"])
        self.assertNotIn("PLAID_INSTITUTION_DOWN", snapshot["text"])

    def test_resend_batch_private_recipients_and_saved_receipt(self):
        result = self.send()
        self.assertEqual((result["status"], result["count"]), ("sent", 2))
        url, kwargs = self.session.calls[0]
        self.assertEqual(url, "https://api.resend.com/emails/batch")
        self.assertIs(kwargs["allow_redirects"], False)
        self.assertEqual([message["to"] for message in kwargs["json"]], [["one@example.com"], ["two@example.com"]])
        self.assertEqual(self.send()["status"], "already_sent")
        self.assertEqual(len(self.session.calls), 1)
        receipt = next(iter(self.store.state["email_deliveries"].values()))
        self.assertNotIn("snapshot", receipt)

    def test_manual_recipient_cas_change_rejected_without_api(self):
        self.store.before_update = lambda data: data["email_settings"].update(recipients=["changed@example.com"])
        with self.assertRaisesRegex(NetworthError, "recipients changed"):
            self.send()
        self.assertEqual(self.session.calls, [])

    def test_retry_frozen_payload_key_and_redaction(self):
        self.session.error = requests.Timeout("credential account-balance provider-raw")
        with self.assertRaises(NetworthError) as error:
            self.send()
        self.assertNotIn("credential", str(error.exception))
        first = deepcopy(self.session.calls[0])
        self.store.state["accounts"]["secret-account"]["current"] = 999999
        self.session.error = None
        self.assertEqual(self.send()["status"], "sent")
        self.assertEqual(first, self.session.calls[1])

    def test_concurrent_same_job_makes_only_one_api_call(self):
        nested = []
        self.session.during_post = lambda: nested.append(self.send()["status"])
        self.assertEqual(self.send()["status"], "sent")
        self.assertEqual(nested, ["in_progress"])
        self.assertEqual(len(self.session.calls), 1)

    def test_uncertain_old_delivery_never_resubmitted(self):
        self.session.error = requests.Timeout("unknown")
        with self.assertRaises(NetworthError):
            self.send()
        with self.assertRaisesRegex(NetworthError, "retry window expired"):
            send_email_snapshot(self.store, self.config, manual_id=MANUAL,
                                expected_recipients=["one@example.com", "two@example.com"], session=self.session, now=NOW + timedelta(days=2))
        self.assertEqual(len(self.session.calls), 1)

    def test_bad_acceptance_ids_not_marked_sent(self):
        for data in ({"data": []}, {"data": [{"id": "same"}, {"id": "same"}]}, {"error": "raw credential"}):
            self.session.data = data
            with self.assertRaises(NetworthError):
                self.send()
            self.assertNotEqual(next(iter(self.store.state["email_deliveries"].values()))["status"], "sent")

    def test_scheduled_exact_immutable_capture_not_later_manual(self):
        from src.networth import account_rows

        old = state()
        old["accounts"]["secret-account"]["current"] = 333
        self.store.days["2026-12-08"] = {"captures": {
            "scheduled": {"scheduled_slot": SLOT, "complete": True, "captured_at": NOW.isoformat(), "accounts": account_rows(old)},
            "manual": {"scheduled_slot": None, "complete": True, "captured_at": (NOW + timedelta(minutes=2)).isoformat(), "accounts": account_rows(state())}}}
        result = send_email_snapshot(self.store, self.config, scheduled_slot=SLOT, session=self.session, now=NOW)
        self.assertEqual(result["status"], "sent")
        self.assertIn("Total Assets: 333.00", self.session.calls[0][1]["json"][0]["text"])
        self.assertEqual(send_email_snapshot(self.store, self.config, scheduled_slot=SLOT, session=self.session, now=NOW)["status"], "already_sent")

    def test_scheduled_disabled_empty_and_incomplete_never_send(self):
        self.store.state["email_settings"]["scheduled_enabled"] = False
        self.assertEqual(send_email_snapshot(self.store, None, scheduled_slot=SLOT)["status"], "disabled")
        self.store.state["email_settings"].update(scheduled_enabled=True, recipients=[])
        self.assertEqual(send_email_snapshot(self.store, None, scheduled_slot=SLOT)["status"], "no_recipients")
        self.store.state["email_settings"]["recipients"] = ["one@example.com"]
        with self.assertRaises(NetworthError):
            send_email_snapshot(self.store, self.config, scheduled_slot=SLOT, session=self.session)
        self.assertEqual(self.session.calls, [])

    def test_scheduled_receipt_pruning_race_never_falls_back_to_current_rows(self):
        import hashlib

        key = hashlib.sha256((self.store.scope + ":scheduled:" + SLOT).encode()).hexdigest()
        self.store.state["email_deliveries"] = {key: {"status": "sent", "count": 2}}
        self.store.before_update = lambda data: data["email_deliveries"].pop(key)
        with self.assertRaisesRegex(NetworthError, "history changed"):
            send_email_snapshot(self.store, self.config, scheduled_slot=SLOT, session=self.session, now=NOW)
        self.assertEqual(self.session.calls, [])

    def test_gmail_envelope_hides_recipients_and_marks_acceptance(self):
        smtp = SMTP()
        config = EmailConfig("", "sender@gmail.com", "synthetic-app-password")
        result = send_email_snapshot(self.store, config, manual_id=MANUAL, expected_recipients=self.store.state["email_settings"]["recipients"], session=smtp, now=NOW)
        self.assertEqual(result["status"], "sent")
        _, message, kwargs = smtp.calls[1]
        self.assertEqual(str(message["To"]), "undisclosed-recipients:;")
        self.assertIsNone(message["Bcc"])
        self.assertEqual(kwargs["to_addrs"], ["one@example.com", "two@example.com"])
        self.assertNotIn("one@example.com", str(message))
        receipt = next(iter(self.store.state["email_deliveries"].values()))
        self.assertIn("mailbox delivery is not confirmed", receipt["acceptance"])

    def test_gmail_uncertain_timeout_and_partial_never_auto_resend(self):
        config = EmailConfig("", "sender@gmail.com", "synthetic-app-password")
        for outcome in ("timeout", "partial"):
            with self.subTest(outcome=outcome):
                store, smtp = Store(), SMTP()
                if outcome == "timeout":
                    smtp.error = OSError("raw credential provider detail")
                else:
                    smtp.refused = {"two@example.com": (550, b"raw provider error")}
                args = dict(manual_id=MANUAL, expected_recipients=store.state["email_settings"]["recipients"], session=smtp)
                self.assertEqual(send_email_snapshot(store, config, now=NOW, **args)["status"], "unconfirmed")
                self.assertEqual(send_email_snapshot(store, config, now=NOW + timedelta(days=3), **args)["status"], "unconfirmed")
                self.assertEqual(len([row for row in smtp.calls if row[0] == "send"]), 1)
                self.assertNotIn("raw provider", str(store.state["email_deliveries"]))

    def test_gmail_definite_rejection_can_retry_without_raw_error(self):
        config, smtp = EmailConfig("", "sender@gmail.com", "synthetic-app-password"), SMTP()
        smtp.error = smtplib.SMTPDataError(550, b"raw credential")
        args = dict(manual_id=MANUAL, expected_recipients=self.store.state["email_settings"]["recipients"], session=smtp, now=NOW)
        with self.assertRaises(NetworthError) as error:
            send_email_snapshot(self.store, config, **args)
        self.assertNotIn("raw credential", str(error.exception))
        smtp.error = None
        self.assertEqual(send_email_snapshot(self.store, config, **args)["status"], "sent")

    def test_gmail_receipt_failure_does_not_resubmit(self):
        config, smtp = EmailConfig("", "sender@gmail.com", "synthetic-app-password"), SMTP()
        args = dict(manual_id=MANUAL, expected_recipients=self.store.state["email_settings"]["recipients"], session=smtp)
        self.store.fail_receipt = True
        with self.assertRaises(NetworthError):
            send_email_snapshot(self.store, config, now=NOW, **args)
        self.store.fail_receipt = False
        self.assertEqual(send_email_snapshot(self.store, config, now=NOW + timedelta(minutes=3), **args)["status"], "unconfirmed")
        self.assertEqual(len([row for row in smtp.calls if row[0] == "send"]), 1)


if __name__ == "__main__":
    unittest.main()
