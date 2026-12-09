"""Synthetic saved balances only; no financial or email provider connections."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import smtplib
import unittest
from unittest.mock import patch
import uuid

import requests

from src.networth_email import (EmailConfig, build_email_snapshot, email_schedule_slot,
                               next_email_send, normalize_email_schedule, parse_recipients, send_email_snapshot)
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


def custom_settings(mode="interval", **fields):
    schedule = {"mode": mode, "start_date": "2026-12-08", "time": "12:00",
                "active_from": "2026-12-08T16:00:00Z"}
    if mode == "interval":
        schedule["interval_days"] = 1
    if mode == "weekly":
        schedule["weekdays"] = [0, 4]
    schedule.update(fields)
    return {"recipients": ["one@example.com", "two@example.com"], "scheduled_enabled": True, "schedule": schedule}


class EmailScheduleTests(unittest.TestCase):
    def test_canonical_validation_drafts_and_irrelevant_fields(self):
        self.assertEqual(normalize_email_schedule(None), {"mode": "after_pull"})
        self.assertEqual(normalize_email_schedule({"mode": "after_pull", "time": "invalid"}), {"mode": "after_pull"})
        draft = {"mode": "weekly", "start_date": "2026-12-08", "time": "12:00", "weekdays": [4, 0, 4], "interval_days": 2}
        self.assertEqual(normalize_email_schedule(draft), {"mode": "weekly", "start_date": "2026-12-08", "time": "12:00", "weekdays": [0, 4]})
        invalid = [[], {"mode": "hourly"}]
        for field, value in (("start_date", "2026-02-30"), ("start_date", "20261208"), ("time", "24:00"),
                             ("time", "1:30"), ("time", "1٢:30"), ("time", "12:3٤"),
                             ("interval_days", 0), ("interval_days", 366),
                             ("interval_days", True), ("interval_days", 1.5), ("active_from", "2026-12-08T12:00:00")):
            invalid.append({**custom_settings()["schedule"], field: value})
        for weekdays in ([], [7], [True], "Monday"):
            invalid.append({**custom_settings("weekly")["schedule"], "weekdays": weekdays})
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(NetworthError):
                normalize_email_schedule(value)
        value = normalize_email_schedule(custom_settings(active_from="2026-12-08T11:00:00-05:00")["schedule"])
        self.assertEqual(value["active_from"], "2026-12-08T16:00:00Z")

    def test_once_due_next_and_24_hour_recovery_boundary(self):
        settings = custom_settings("once")
        self.assertEqual(next_email_send(settings, NOW - timedelta(seconds=1)), NOW)
        self.assertIsNone(email_schedule_slot(settings, NOW - timedelta(seconds=1)))
        self.assertEqual(email_schedule_slot(settings, NOW), "2026-12-08T17:00:00Z")
        self.assertIsNone(next_email_send(settings, NOW))
        self.assertEqual(email_schedule_slot(settings, NOW + timedelta(hours=24)), "2026-12-08T17:00:00Z")
        self.assertIsNone(email_schedule_slot(settings, NOW + timedelta(hours=24, seconds=1)))

    def test_interval_uses_calendar_start_date_and_next_future(self):
        settings = custom_settings(interval_days=3)
        self.assertEqual(next_email_send(settings, NOW), NOW + timedelta(days=3))
        self.assertEqual(email_schedule_slot(settings, NOW + timedelta(days=3, minutes=10)), "2026-12-11T17:00:00Z")
        self.assertIsNone(email_schedule_slot(settings, NOW + timedelta(days=2)))
        future = custom_settings(start_date="2027-01-01")
        self.assertIsNone(email_schedule_slot(future, NOW))
        self.assertEqual(next_email_send(future, NOW), datetime(2027, 1, 1, 17, tzinfo=timezone.utc))

    def test_weekdays_respect_start_date_and_multiple_selections(self):
        settings = custom_settings("weekly")
        friday = datetime(2026, 12, 11, 17, tzinfo=timezone.utc)
        self.assertIsNone(email_schedule_slot(settings, NOW))
        self.assertEqual(next_email_send(settings, NOW), friday)
        self.assertEqual(email_schedule_slot(settings, friday + timedelta(minutes=20)), "2026-12-11T17:00:00Z")
        self.assertEqual(next_email_send(settings, friday), datetime(2026, 12, 14, 17, tzinfo=timezone.utc))

    def test_activation_disallows_retroactive_send_and_disable_is_independent(self):
        settings = custom_settings("once", active_from="2026-12-08T17:00:01Z")
        self.assertIsNone(email_schedule_slot(settings, NOW + timedelta(minutes=10)))
        self.assertIsNone(next_email_send(settings, NOW))
        settings = custom_settings()
        settings["schedule"].pop("active_from")
        self.assertIsNone(email_schedule_slot(settings, NOW))
        settings["scheduled_enabled"] = False
        self.assertIsNone(next_email_send(settings, NOW))
        settings = custom_settings()
        settings["recipients"] = []
        self.assertIsNone(email_schedule_slot(settings, NOW))
        self.assertIsNone(email_schedule_slot({"scheduled_enabled": True}, NOW))

    def test_dst_spring_gap_moves_forward_and_fall_fold_occurs_once(self):
        spring = custom_settings("once", start_date="2026-03-08", time="02:30", active_from="2026-03-07T00:00:00Z")
        spring_time = datetime(2026, 3, 8, 7, 30, tzinfo=timezone.utc)
        self.assertEqual(next_email_send(spring, spring_time - timedelta(hours=1)), spring_time)
        self.assertIsNone(email_schedule_slot(spring, spring_time - timedelta(seconds=1)))
        self.assertEqual(email_schedule_slot(spring, spring_time), "2026-03-08T07:30:00Z")
        fall = custom_settings("once", start_date="2026-11-01", time="01:30", active_from="2026-10-31T00:00:00Z")
        first = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
        self.assertEqual(next_email_send(fall, first - timedelta(seconds=1)), first)
        self.assertEqual(email_schedule_slot(fall, first), "2026-11-01T05:30:00Z")
        self.assertEqual(email_schedule_slot(fall, first + timedelta(hours=1)), "2026-11-01T05:30:00Z")
        self.assertIsNone(next_email_send(fall, first))

    def test_daily_clock_stays_eastern_across_dst(self):
        settings = custom_settings(start_date="2026-03-07", active_from="2026-03-07T00:00:00Z")
        saturday = datetime(2026, 3, 7, 17, tzinfo=timezone.utc)
        self.assertEqual(next_email_send(settings, saturday), datetime(2026, 3, 8, 16, tzinfo=timezone.utc))

    def test_custom_send_uses_current_saved_state_without_archive_or_plaid(self):
        store, session = Store(), Session()
        store.state["schedule_enabled"] = False
        store.state["email_settings"] = custom_settings()
        store.state["accounts"]["secret-account"]["current"] = 345
        config = EmailConfig("synthetic-key", "snapshot@example.com")
        with patch.object(store, "read_day", side_effect=AssertionError("Archive must not be read")), patch(
            "src.networth.PlaidClient.balances", side_effect=AssertionError("Plaid must not be called")
        ):
            result = send_email_snapshot(store, config, email_slot="2026-12-08T17:00:00Z", session=session, now=NOW)
        self.assertEqual(result["status"], "sent")
        self.assertIn("Total Assets: 345.00", session.calls[0][1]["json"][0]["text"])
        result = send_email_snapshot(store, config, email_slot="2026-12-08T17:00:00Z", session=session, now=NOW)
        self.assertEqual(result["status"], "already_sent")
        self.assertEqual(len(session.calls), 1)

    def test_custom_initial_and_cas_gates_skip_disabled_edited_empty_and_notdue(self):
        config = EmailConfig("synthetic-key", "snapshot@example.com")
        for change in ("disabled", "edited", "semantic_edit", "empty", "notdue"):
            for concurrent in (False, True):
                with self.subTest(change=change, concurrent=concurrent):
                    store, session = Store(), Session()
                    store.state["email_settings"] = custom_settings()

                    def alter(data):
                        if change == "disabled":
                            data["email_settings"]["scheduled_enabled"] = False
                        elif change == "edited":
                            data["email_settings"]["schedule"]["interval_days"] = 2
                            data["email_settings"]["schedule"]["active_from"] = "2026-12-08T17:00:01Z"
                        elif change == "semantic_edit":
                            data["email_settings"]["schedule"]["interval_days"] = 2
                        elif change == "empty":
                            data["accounts"] = {}
                        else:
                            data["email_settings"]["schedule"]["time"] = "13:00"
                    if concurrent:
                        store.before_update = alter
                    else:
                        alter(store.state)
                    if change == "semantic_edit" and not concurrent:
                        continue
                    result = send_email_snapshot(store, config, email_slot="2026-12-08T17:00:00Z", session=session, now=NOW)
                    self.assertIn(result["status"], ("disabled", "not_due", "no_accounts"))
                    self.assertFalse(session.calls)
                    self.assertFalse(store.state.get("email_deliveries"))

    def test_custom_retry_retains_frozen_snapshot_and_provider_key(self):
        store, session = Store(), Session()
        store.state["email_settings"] = custom_settings()
        config = EmailConfig("synthetic-key", "snapshot@example.com")
        session.error = requests.Timeout("private provider error")
        args = dict(email_slot="2026-12-08T17:00:00Z", session=session, now=NOW)
        with self.assertRaises(NetworthError):
            send_email_snapshot(store, config, **args)
        first = deepcopy(session.calls[0])
        store.state["accounts"]["secret-account"]["current"] = 999999
        session.error = None
        self.assertEqual(send_email_snapshot(store, config, **args)["status"], "sent")
        self.assertEqual(first, session.calls[1])

    def test_custom_gmail_uncertain_is_not_repeated_and_legacy_path_is_exclusive(self):
        store, smtp = Store(), SMTP()
        store.state["email_settings"] = custom_settings()
        config = EmailConfig("", "sender@gmail.com", "synthetic-password")
        smtp.error = OSError("unknown")
        args = dict(email_slot="2026-12-08T17:00:00Z", session=smtp)
        self.assertEqual(send_email_snapshot(store, config, now=NOW, **args)["status"], "unconfirmed")
        self.assertEqual(send_email_snapshot(store, config, now=NOW + timedelta(minutes=3), **args)["status"], "unconfirmed")
        self.assertEqual(len([call for call in smtp.calls if call[0] == "send"]), 1)
        with patch.object(store, "read_day", side_effect=AssertionError("Not an after-pull schedule")):
            self.assertEqual(send_email_snapshot(store, config, scheduled_slot=SLOT, session=smtp, now=NOW)["status"], "not_due")

    def test_date_limit_has_no_overflow_and_naive_now_is_rejected(self):
        settings = custom_settings(start_date="9999-12-31", interval_days=365)
        self.assertEqual(next_email_send(settings, NOW), datetime(9999, 12, 31, 17, tzinfo=timezone.utc))
        settings["schedule"]["time"] = "23:30"
        self.assertIsNone(next_email_send(settings, NOW))
        with self.assertRaises(NetworthError):
            email_schedule_slot(custom_settings(), datetime(2026, 12, 8, 12))


if __name__ == "__main__":
    unittest.main()
