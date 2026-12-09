"""Offline checks for scheduled Networth email handoff and balance durability."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from io import StringIO
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts.sync_networth import main
from src.networth import PlaidConfig, scheduled_slot
from src.networth_email import EmailConfig, send_email_snapshot
from src.networth_store import NetworthError


NOW = datetime(2026, 12, 8, 17, 0, tzinfo=timezone.utc)
SLOT = scheduled_slot(NOW)


class MemoryStore:
    scope = "synthetic-worker-ledger"

    def __init__(self):
        self.state = {"version": 1, "items": {"bank": {"access_token": "SYNTHETIC_TOKEN"}},
                      "accounts": {}, "preferences": {}, "pending_links": {},
                      "email_settings": {"recipients": ["reader@example.com"], "scheduled_enabled": True},
                      "last_capture_complete": True, "completed_slots": {SLOT: NOW.isoformat()}}
        self.days = {}

    def read_state(self):
        return deepcopy(self.state)

    def update_state(self, callback):
        latest = deepcopy(self.state)
        updated = callback(latest)
        self.state = deepcopy(latest if updated is None else updated)
        return self.read_state()

    def read_day(self, date):
        return deepcopy(self.days.get(date))

    def save_capture(self, date, capture_id, capture):
        self.days.setdefault(date, {"version": 1, "captures": {}})["captures"][capture_id] = deepcopy(capture)


def custom_store():
    store = MemoryStore()
    store.state["email_settings"]["schedule"] = {
        "mode": "once", "start_date": "2026-12-08", "time": "12:00",
        "active_from": "2026-12-08T16:00:00Z",
    }
    store.state.update({"accounts": {"cash": {"account_id": "cash", "item_id": "bank", "name": "Cash",
                        "type": "depository", "current": 100, "currency": "USD", "as_of": "2026-12-07T17:00:00Z"}},
                        "last_sync": "2026-12-07T17:00:00Z"})
    return store


class NetworthEmailWorkerTests(unittest.TestCase):
    @contextmanager
    def worker(self, store=None, *, trigger="schedule", real_sync=False, now=NOW, email_only=False):
        store = store or MemoryStore()
        client = Mock(config=PlaidConfig("SYNTHETIC_CLIENT", "SYNTHETIC_SECRET"))
        output, errors = StringIO(), StringIO()
        with ExitStack() as stack:
            stack.enter_context(patch.dict("os.environ", {"NETWORTH_TRIGGER": trigger,
                                                         "NETWORTH_EMAIL_ONLY": str(email_only).lower()}))
            clock = stack.enter_context(patch("scripts.sync_networth.datetime"))
            clock.now.return_value = now
            plaid_config = stack.enter_context(patch("scripts.sync_networth.PlaidConfig.from_runtime", return_value=client.config))
            stack.enter_context(patch("scripts.sync_networth.StoreConfig.from_runtime", return_value=object()))
            stack.enter_context(patch("scripts.sync_networth.GitHubNetworthStore", return_value=store))
            client_factory = stack.enter_context(patch("scripts.sync_networth.PlaidClient", return_value=client))
            email_config = stack.enter_context(patch("scripts.sync_networth.EmailConfig.from_runtime", return_value=object()))
            sender = stack.enter_context(patch("scripts.sync_networth.send_email_snapshot", return_value={"status": "sent"}))
            sync = None if real_sync else stack.enter_context(
                patch("scripts.sync_networth.sync_networth", return_value=store.state)
            )
            stack.enter_context(redirect_stdout(output))
            stack.enter_context(redirect_stderr(errors))
            yield SimpleNamespace(store=store, client=client, email_config=email_config,
                                  sender=sender, sync=sync, output=output, errors=errors,
                                  plaid_config=plaid_config, client_factory=client_factory, clock=clock)

    def test_saved_auto_pull_off_skips_plaid_configuration_client_sync_and_email(self):
        store = MemoryStore()
        store.state["schedule_enabled"] = False
        for _ in range(2):
            with self.worker(store) as worker:
                worker.plaid_config.side_effect = AssertionError("OFF must not require Plaid configuration")
                self.assertEqual(main(), 0)
                self.assertIn("automatic balance pulls are OFF", worker.output.getvalue())
                worker.plaid_config.assert_not_called()
                worker.client_factory.assert_not_called()
                worker.sync.assert_not_called()
                worker.email_config.assert_not_called()
                worker.sender.assert_not_called()
                self.assertIs(store.state["schedule_enabled"], False)

    def test_manual_workflow_dispatch_still_pulls_with_saved_auto_pull_off(self):
        with self.worker(trigger="workflow_dispatch") as worker:
            worker.store.state["schedule_enabled"] = False
            self.assertEqual(main(), 0)
            worker.client_factory.assert_called_once()
            worker.sync.assert_called_once()
            self.assertIsNone(worker.sync.call_args.kwargs["scheduled_slot"])
            worker.email_config.assert_not_called()
            worker.sender.assert_not_called()

    def test_auto_pull_off_during_sync_skips_incomplete_status_and_scheduled_email(self):
        for returned_off in (False, True):
            with self.subTest(returned_off=returned_off), self.worker() as worker:
                def finish_sync(*args, **kwargs):
                    result = deepcopy(worker.store.state)
                    if returned_off:
                        result.update({"schedule_enabled": False, "last_capture_complete": False})
                    else:
                        worker.store.state["schedule_enabled"] = False
                    return result
                worker.sync.side_effect = finish_sync
                self.assertEqual(main(), 0)
                self.assertIn("after-pull email skipped", worker.output.getvalue())
                worker.email_config.assert_not_called()
                worker.sender.assert_not_called()

    def test_scheduled_worker_never_pulls_outside_noon_eastern_window(self):
        for month, hours in ((12, (5, 14, 16, 18, 22)), (7, (4, 13, 15, 17, 21))):
            for hour in hours:
                now = datetime(2026, month, 8, hour, 0, tzinfo=timezone.utc)
                with self.subTest(now=now), self.worker(now=now) as worker:
                    self.assertEqual(main(), 0)
                    worker.plaid_config.assert_not_called()
                    worker.client_factory.assert_not_called()
                    worker.sync.assert_not_called()
                    worker.email_config.assert_not_called()
                    worker.sender.assert_not_called()

    def test_complete_scheduled_capture_sends_exact_slot_without_manual_identity(self):
        with self.worker() as worker:
            self.assertEqual(main(), 0)
            worker.email_config.assert_called_once_with({})
            worker.sender.assert_called_once_with(worker.store, worker.email_config.return_value,
                                                  scheduled_slot=SLOT, now=NOW)

    def test_email_only_tick_at_noon_never_loads_plaid_with_auto_pull_on_or_off(self):
        for auto_pull in (False, True):
            store = custom_store()
            store.state["schedule_enabled"] = auto_pull
            before = deepcopy(store.state)
            with self.subTest(auto_pull=auto_pull), self.worker(store, email_only=True) as worker:
                self.assertEqual(main(), 0)
                worker.plaid_config.assert_not_called()
                worker.client_factory.assert_not_called()
                worker.sync.assert_not_called()
                worker.sender.assert_called_once_with(store, worker.email_config.return_value,
                                                       email_slot="2026-12-08T17:00:00Z", now=NOW)
                self.assertEqual(store.state, before)

    def test_custom_email_on_balance_job_is_independent_of_auto_pull_off(self):
        store = custom_store()
        store.state["schedule_enabled"] = False
        with self.worker(store) as worker:
            self.assertEqual(main(), 0)
            worker.plaid_config.assert_not_called()
            worker.client_factory.assert_not_called()
            worker.sync.assert_not_called()
            self.assertEqual(worker.sender.call_args.kwargs, {"email_slot": "2026-12-08T17:00:00Z", "now": NOW})

    def test_email_only_not_due_disabled_empty_or_legacy_is_cheap(self):
        for case in ("not_due", "disabled", "no_recipients", "after_pull"):
            store = custom_store()
            if case == "not_due":
                store.state["email_settings"]["schedule"]["time"] = "13:00"
            elif case == "disabled":
                store.state["email_settings"]["scheduled_enabled"] = False
            elif case == "no_recipients":
                store.state["email_settings"]["recipients"] = []
            else:
                store.state["email_settings"].pop("schedule")
            with self.subTest(case=case), self.worker(store, email_only=True) as worker:
                self.assertEqual(main(), 0)
                worker.plaid_config.assert_not_called()
                worker.client_factory.assert_not_called()
                worker.sync.assert_not_called()
                worker.email_config.assert_not_called()
                worker.sender.assert_not_called()

    def test_manual_dispatch_never_sends_custom_mail_even_if_email_only_flag_is_set(self):
        store = custom_store()
        store.state["schedule_enabled"] = False
        with self.worker(store, trigger="workflow_dispatch", email_only=True) as worker:
            self.assertEqual(main(), 0)
            worker.sync.assert_called_once()
            self.assertIsNone(worker.sync.call_args.kwargs["scheduled_slot"])
            worker.email_config.assert_not_called()
            worker.sender.assert_not_called()

    def test_custom_mode_sends_due_saved_snapshot_instead_of_after_pull_archive(self):
        with self.worker(custom_store()) as worker:
            self.assertEqual(main(), 0)
            worker.sync.assert_called_once()
            self.assertEqual(worker.sync.call_args.kwargs["scheduled_slot"], SLOT)
            self.assertEqual(worker.sender.call_args.kwargs, {"email_slot": "2026-12-08T17:00:00Z", "now": NOW})

    def test_failed_balance_capture_still_attempts_due_custom_email_without_muting_failure(self):
        for sync_error in (False, True):
            store = custom_store()
            store.state.update({"last_capture_complete": False, "last_errors": {"bank": "PLAID_SYNC_FAILED"}})
            store.state["items"]["bank"]["error"] = "PLAID_SYNC_FAILED"
            with self.subTest(sync_error=sync_error), self.worker(store) as worker:
                if sync_error:
                    worker.sync.side_effect = NetworthError("NETWORTH_SYNC_IN_PROGRESS")
                before = deepcopy(store.state)
                self.assertEqual(main(), 1)
                worker.sender.assert_called_once()
                self.assertEqual(worker.sender.call_args.kwargs,
                                 {"email_slot": "2026-12-08T17:00:00Z", "now": NOW})
                self.assertEqual(store.state, before)
                self.assertIn("NETWORTH_SYNC_IN_PROGRESS" if sync_error else "capture incomplete",
                              worker.errors.getvalue() + worker.output.getvalue())

    def test_custom_email_send_failure_is_redacted_without_a_balance_pull(self):
        for failure in (NetworthError("PRIVATE_RECIPIENT"), RuntimeError("PRIVATE_PROVIDER_RESPONSE")):
            with self.subTest(failure=type(failure)), self.worker(custom_store(), email_only=True) as worker:
                before = deepcopy(worker.store.state)
                worker.sender.side_effect = failure
                self.assertEqual(main(), 1)
                self.assertEqual(worker.store.state, before)
                worker.sync.assert_not_called()
                worker.plaid_config.assert_not_called()
                self.assertIn("Saved balances retained", worker.errors.getvalue())
                self.assertNotIn("PRIVATE", worker.output.getvalue() + worker.errors.getvalue())

    def test_bank_failure_emails_saved_balances_with_stale_warning_and_keeps_failed_status(self):
        store = custom_store()
        store.state["completed_slots"] = {}
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {"data": [{"id": "synthetic-message"}]}
        with self.worker(store, real_sync=True) as worker:
            worker.client.balances.side_effect = NetworthError("PLAID_SYNC_FAILED")
            worker.email_config.return_value = EmailConfig("synthetic-key", "sender@example.com")
            worker.sender.side_effect = lambda store, config, **kwargs: send_email_snapshot(store, config, session=session, **kwargs)
            self.assertEqual(main(), 1)
            worker.client.balances.assert_called_once()
            session.post.assert_called_once()
            self.assertIn("latest bank refresh failed", session.post.call_args.kwargs["json"][0]["text"])
            self.assertEqual(store.state["accounts"]["cash"]["current"], 100)
            self.assertIs(store.state["last_capture_complete"], False)
            self.assertIn("bank", store.state["last_errors"])
            self.assertNotIn(SLOT, store.state["completed_slots"])

    def test_custom_email_due_tick_reuses_outbox_without_duplicate_send_or_plaid(self):
        store = custom_store()
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {"data": [{"id": "synthetic-message"}]}
        with self.worker(store, email_only=True) as worker:
            worker.email_config.return_value = EmailConfig("synthetic-key", "sender@example.com")
            worker.sender.side_effect = lambda store, config, **kwargs: send_email_snapshot(store, config, session=session, **kwargs)
            for minute in (5, 15, 25):
                worker.clock.now.return_value = NOW + timedelta(minutes=minute)
                self.assertEqual(main(), 0)
            session.post.assert_called_once()
            worker.sync.assert_not_called()
            worker.plaid_config.assert_not_called()
            self.assertEqual(store.state["accounts"]["cash"]["current"], 100)
            self.assertEqual(store.days, {})
            self.assertEqual(len(store.state["email_deliveries"]), 1)

    def test_custom_uncertain_smtp_delivery_requires_attention_and_never_retries_send(self):
        store = custom_store()
        with self.worker(store, email_only=True) as worker, patch(
            "src.networth_email._gmail_send", return_value={"status": "unconfirmed", "count": 0}
        ) as provider:
            worker.email_config.return_value = EmailConfig("", "sender@gmail.com", "synthetic-password")
            worker.sender.side_effect = send_email_snapshot
            for minute in (5, 15, 25):
                worker.clock.now.return_value = NOW + timedelta(minutes=minute)
                self.assertEqual(main(), 1)
            provider.assert_called_once()
            worker.sync.assert_not_called()
            worker.plaid_config.assert_not_called()
            self.assertIn("delivery is unconfirmed", worker.errors.getvalue())
            self.assertEqual(store.state["accounts"]["cash"]["current"], 100)

    def test_disabled_empty_and_unconfigured_settings_never_load_sender_config(self):
        for settings in (None, {}, {"scheduled_enabled": False, "recipients": ["reader@example.com"]},
                         {"scheduled_enabled": True, "recipients": []}):
            with self.subTest(settings=settings), self.worker() as worker:
                worker.store.state["email_settings"] = settings
                self.assertEqual(main(), 0)
                worker.email_config.assert_not_called()
                worker.sender.assert_not_called()

    def test_manual_workflow_dispatch_does_not_email_even_when_enabled(self):
        with self.worker(trigger="workflow_dispatch") as worker:
            self.assertEqual(main(), 0)
            self.assertIsNone(worker.sync.call_args.kwargs["scheduled_slot"])
            worker.email_config.assert_not_called()
            worker.sender.assert_not_called()

    def test_incomplete_capture_never_emails(self):
        for fields in ({"last_capture_complete": False}, {"last_errors": {"bank": "SYNTHETIC_ERROR"}},
                       {"completed_slots": {}}):
            with self.subTest(fields=fields), self.worker() as worker:
                worker.store.state.update(fields)
                self.assertEqual(main(), 1)
                worker.email_config.assert_not_called()
                worker.sender.assert_not_called()

    def test_sync_failure_never_emails(self):
        with self.worker() as worker:
            worker.sync.side_effect = NetworthError("NETWORTH_SYNC_IN_PROGRESS")
            self.assertEqual(main(), 1)
            worker.email_config.assert_not_called()
            worker.sender.assert_not_called()

    def test_enabled_email_without_sender_configuration_fails_after_capture(self):
        with self.worker() as worker:
            worker.email_config.return_value = None
            self.assertEqual(main(), 1)
            self.assertIn(SLOT, worker.store.state["completed_slots"])
            self.assertIn("balance capture saved", worker.output.getvalue().lower())
            self.assertIn("Actions secrets", worker.errors.getvalue())
            worker.sender.assert_not_called()

    def test_provider_failure_is_redacted_and_preserves_balance_checkpoint(self):
        for failure in (NetworthError("PRIVATE_ADDRESS_TOKEN_BALANCE"), RuntimeError("PRIVATE_PROVIDER_BODY")):
            with self.subTest(failure=type(failure)), self.worker() as worker:
                worker.sender.side_effect = failure
                self.assertEqual(main(), 1)
                self.assertIn(SLOT, worker.store.state["completed_slots"])
                self.assertIn("scheduled email delivery failed", worker.errors.getvalue())
                self.assertNotIn("PRIVATE", worker.output.getvalue() + worker.errors.getvalue())

    def test_unconfirmed_or_in_progress_delivery_fails_without_losing_balance_checkpoint(self):
        for status in ("unconfirmed", "in_progress"):
            with self.subTest(status=status), self.worker() as worker:
                worker.sender.return_value = {"status": status, "payload": "PRIVATE_ADDRESS_TOKEN_BALANCE"}
                self.assertEqual(main(), 1)
                self.assertIn(SLOT, worker.store.state["completed_slots"])
                self.assertIn("Balance capture saved", worker.errors.getvalue())
                self.assertIn("email delivery is unconfirmed", worker.errors.getvalue())
                self.assertNotIn("PRIVATE", worker.output.getvalue() + worker.errors.getvalue())

    def test_email_retry_uses_completed_slot_without_another_paid_pull_or_current_snapshot(self):
        store = MemoryStore()
        store.state["completed_slots"] = {}
        with self.worker(store, real_sync=True) as worker:
            worker.client.balances.return_value = {"accounts": [{"account_id": "cash", "name": "Cash",
                "type": "depository", "balances": {"current": 100, "iso_currency_code": "USD"}}]}
            worker.sender.side_effect = NetworthError("EMAIL_TEMPORARILY_UNAVAILABLE")
            self.assertEqual(main(), 1)
            self.assertIn(SLOT, store.state["completed_slots"])
            capture = deepcopy(store.days)
            store.state["last_capture_id"] = "LATER_MANUAL_CAPTURE"
            store.state["accounts"]["cash"]["current"] = 999
            worker.sender.side_effect = None
            worker.sender.return_value = {"status": "already_sent"}
            for minute in (10, 20):
                worker.clock.now.return_value = NOW + timedelta(minutes=minute)
                self.assertEqual(main(), 0)
            worker.client.balances.assert_called_once()
            self.assertEqual(worker.sender.call_count, 3)
            self.assertEqual(worker.sender.call_args.kwargs,
                             {"scheduled_slot": SLOT, "now": NOW + timedelta(minutes=20)})
            self.assertEqual(store.days, capture)
            self.assertEqual(store.state["last_capture_id"], "LATER_MANUAL_CAPTURE")

    def test_no_due_slot_or_no_links_never_loads_email_configuration(self):
        for no_links in (False, True):
            early = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
            with self.subTest(no_links=no_links), self.worker(now=NOW if no_links else early) as worker:
                if no_links:
                    worker.store.state["items"] = {}
                self.assertEqual(main(), 0)
                worker.sync.assert_not_called()
                worker.email_config.assert_not_called()
                worker.sender.assert_not_called()


if __name__ == "__main__":
    unittest.main()
