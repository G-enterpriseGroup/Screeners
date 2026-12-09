"""Networth's browser-independent scheduled balance capture (no trading APIs)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.networth import PlaidClient, PlaidConfig, scheduled_slot, sync_networth
from src.networth_email import EmailConfig, email_schedule_slot, normalize_email_schedule, send_email_snapshot
from src.networth_store import GitHubNetworthStore, NetworthError, StoreConfig


def _send_scheduled_email(store, now, *, scheduled_slot=None, email_slot=None) -> int:
    saved = "Saved balances retained" if email_slot else "Balance capture saved"
    try:
        email_config = EmailConfig.from_runtime({})
        if email_config is None:
            print("Networth: " + saved + "; configure Networth email sender Actions secrets first.", file=sys.stderr)
            return 1
        identity = {"email_slot": email_slot} if email_slot else {"scheduled_slot": scheduled_slot}
        delivery = send_email_snapshot(store, email_config, now=now, **identity)
    except Exception:
        print("Networth: " + saved + "; scheduled email delivery failed. Review email configuration and retry.", file=sys.stderr)
        return 1
    if delivery.get("status") in ("unconfirmed", "in_progress"):
        print("Networth: " + saved + "; scheduled email delivery is unconfirmed. Review email status in Networth.", file=sys.stderr)
        return 1
    return 0


def _send_custom_email(store, now, state=None) -> int:
    try:
        state = store.read_state() if state is None else state
        settings = state.get("email_settings") or {}
        if not settings.get("scheduled_enabled") or not settings.get("recipients"):
            return 0
        due = email_schedule_slot(settings, now=now)
        if due is None:
            return 0
    except Exception:
        print("Networth: scheduled email configuration could not be read. Review email settings and retry.", file=sys.stderr)
        return 1
    return _send_scheduled_email(store, now, email_slot=due)


def main() -> int:
    custom_scheduled = False
    try:
        # Explicit empty secrets prevents a headless worker importing Streamlit.
        storage = StoreConfig.from_runtime({})
        if storage is None:
            raise NetworthError("Configure Networth Plaid and encrypted-storage Actions secrets first.")
        now = datetime.now(timezone.utc)
        trigger = os.environ.get("NETWORTH_TRIGGER", "schedule")
        scheduled = trigger != "workflow_dispatch"
        slot = scheduled_slot(now) if scheduled else None
        store = GitHubNetworthStore(storage)
        initial = store.read_state()
        custom_scheduled = trigger == "schedule"
        if custom_scheduled and os.environ.get("NETWORTH_EMAIL_ONLY", "").lower() == "true":
            return _send_custom_email(store, now, initial)
        if scheduled and slot is None:
            print("Networth: no scheduled capture is due in the noon Eastern window.")
            return _send_custom_email(store, now, initial) if custom_scheduled else 0
        if scheduled and initial.get("schedule_enabled") is False:
            print("Networth: automatic balance pulls are OFF.")
            return _send_custom_email(store, now, initial) if custom_scheduled else 0
        plaid = PlaidConfig.from_runtime({})
        if plaid is None:
            raise NetworthError("Configure Networth Plaid and encrypted-storage Actions secrets first.")
        if not initial.get("items"):
            print("Networth: no linked institutions. Complete Plaid linking in the Networth tab first.")
            return _send_custom_email(store, now, initial) if custom_scheduled else 0
        state = sync_networth(store, PlaidClient(plaid), now=now, scheduled_slot=slot)
        if scheduled and (state.get("schedule_enabled") is False
                          or store.read_state().get("schedule_enabled") is False):
            print("Networth: automatic balance pulls are OFF; after-pull email skipped.")
            return _send_custom_email(store, now) if custom_scheduled else 0
        if (state.get("last_errors") or state.get("last_capture_complete") is False
                or (slot is not None and slot not in state.get("completed_slots", {}))):
            print("Networth: capture incomplete. Review connection and balance status in the Networth tab.")
            if custom_scheduled:
                _send_custom_email(store, now)
            return 1
        print("Networth: balance capture saved and verified.")
        email_settings = state.get("email_settings") or {}
        if (slot is not None and email_settings.get("scheduled_enabled") and email_settings.get("recipients")
                and normalize_email_schedule(email_settings.get("schedule"))["mode"] == "after_pull"):
            return _send_scheduled_email(store, now, scheduled_slot=slot)
        return _send_custom_email(store, now) if custom_scheduled else 0
    except NetworthError as exc:
        print("Networth: " + str(exc), file=sys.stderr)
        if custom_scheduled:
            _send_custom_email(store, now)
        return 1
    except Exception:
        # Financial payloads and access tokens must never reach workflow logs.
        print("Networth: unexpected worker failure. Review configuration and retry.", file=sys.stderr)
        if custom_scheduled:
            _send_custom_email(store, now)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
