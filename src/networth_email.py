"""Networth-only snapshots and encrypted, idempotent email delivery receipts."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from email.utils import format_datetime, parseaddr
import hashlib
import html
import os
import re
import smtplib
import ssl
import uuid
from zoneinfo import ZoneInfo

import requests

from src.networth import TIMEZONE, account_rows, balance_sheet
from src.networth_store import NetworthError


_ADDRESS = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+\Z")
_LEASE = timedelta(minutes=2)
_KEY_LIFETIME = timedelta(hours=24) - timedelta(minutes=5)
_EMAIL_TIMEZONE = ZoneInfo("America/New_York")


def parse_recipients(raw):
    """Validate a compact address list without accepting display names or headers."""
    if isinstance(raw, str):
        parts = re.split(r"[,;\n]", raw)
    elif isinstance(raw, (list, tuple)) and all(isinstance(value, str) for value in raw):
        parts = [part for value in raw for part in re.split(r"[,;\n]", value)]
    else:
        raise NetworthError("Enter email addresses separated by commas or new lines.")
    result, seen = [], set()
    for part in parts:
        if "\r" in part or re.search(r"[\x00-\x08\x0b-\x1f\x7f]", part):
            raise NetworthError("Email addresses contain an invalid character.")
        address = part.strip()
        if not address:
            continue
        if len(address) > 254 or not _ADDRESS.fullmatch(address) or len(address.split("@", 1)[0]) > 64:
            raise NetworthError("One or more email addresses are invalid.")
        local, domain = address.rsplit("@", 1)
        address = local + "@" + domain.lower()
        if address.casefold() not in seen:
            result.append(address)
            seen.add(address.casefold())
    if len(result) > 50:
        raise NetworthError("Use at most 50 email recipients.")
    return result


@dataclass(frozen=True)
class EmailConfig:
    api_key: str = field(repr=False)
    from_email: str
    smtp_password: str = field(default="", repr=False)

    @property
    def provider(self):
        return "gmail" if self.smtp_password else "resend"

    def __post_init__(self):
        credential = self.smtp_password or self.api_key
        if not isinstance(credential, str) or not credential or len(credential) > 512 or not credential.isascii() or re.search(r"\s|[\x00-\x1f\x7f]", credential):
            raise NetworthError("Networth email credential invalid; check the configured API key or Google App Password.")
        sender = self.from_email
        if not isinstance(sender, str) or len(sender) > 320 or re.search(r"[\x00-\x1f\x7f]", sender):
            raise NetworthError("Networth email sender invalid; configure email_from.")
        name, address = parseaddr(sender)
        try:
            valid = parse_recipients(address)
        except NetworthError:
            valid = []
        if len(valid) != 1 or (name and sender != name + " <" + address + ">") or (not name and sender != address):
            raise NetworthError("Networth email sender invalid; configure email_from.")
        if self.smtp_password and (name or address.rsplit("@", 1)[1].lower() not in ("gmail.com", "googlemail.com")):
            raise NetworthError("Gmail SMTP requires the Gmail account address in email_from.")
        if not self.smtp_password and address.rsplit("@", 1)[1].lower() in ("gmail.com", "googlemail.com"):
            raise NetworthError("Sending from Gmail requires email_smtp_password, a Google App Password.")

    @classmethod
    def from_runtime(cls, secrets=None):
        if secrets is None:
            try:
                import streamlit as st

                secrets = st.secrets
                section = secrets.get("networth", {})
            except Exception:
                section = {}
        else:
            section = secrets.get("networth", {}) if isinstance(secrets, Mapping) else {}
        if not isinstance(section, Mapping):
            raise NetworthError("Networth email settings invalid; use a [networth] section.")
        values = [section.get(key, os.environ.get(env, "")) for key, env in (
            ("email_api_key", "NETWORTH_EMAIL_API_KEY"), ("email_from", "NETWORTH_EMAIL_FROM"),
            ("email_smtp_password", "NETWORTH_EMAIL_SMTP_PASSWORD"))]
        if not all(isinstance(value, str) for value in values):
            raise NetworthError("Networth email settings must be strings.")
        values = [value.strip() for value in values]
        if not any(values):
            return None
        if not values[1] or not (values[0] or values[2]):
            raise NetworthError("Configure email_from and either a Gmail email_smtp_password or email_api_key before sending.")
        return cls(*values)


def _now(value=None):
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        raise NetworthError("Networth email timestamps require a timezone.")
    return value.astimezone(timezone.utc)


def _iso(value):
    return _now(value).isoformat().replace("+00:00", "Z")


def normalize_email_schedule(raw):
    """Validate saved email timing independently of the paid balance schedule."""
    if raw is None:
        return {"mode": "after_pull"}
    if not isinstance(raw, Mapping):
        raise NetworthError("Networth email schedule invalid.")
    mode = raw.get("mode", "after_pull")
    if mode not in ("after_pull", "once", "interval", "weekly"):
        raise NetworthError("Choose a valid email schedule mode.")
    if mode == "after_pull":
        return {"mode": mode}
    start, clock = raw.get("start_date"), raw.get("time")
    try:
        if not isinstance(start, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", start):
            raise ValueError
        date.fromisoformat(start)
        if not isinstance(clock, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock):
            raise ValueError
    except ValueError:
        raise NetworthError("Choose a valid email start date and a time in HH:MM format.") from None
    result = {"mode": mode, "start_date": start, "time": clock}
    if mode == "interval":
        days = raw.get("interval_days")
        if type(days) is not int or not 1 <= days <= 365:
            raise NetworthError("Email interval must be a whole number from 1 to 365 days.")
        result["interval_days"] = days
    if mode == "weekly":
        weekdays = raw.get("weekdays")
        if (not isinstance(weekdays, list) or not weekdays
                or any(type(day) is not int or not 0 <= day <= 6 for day in weekdays)):
            raise NetworthError("Select at least one valid email weekday.")
        result["weekdays"] = sorted(set(weekdays))
    if "active_from" in raw:
        try:
            active = raw["active_from"]
            if not isinstance(active, str):
                raise ValueError
            result["active_from"] = _iso(datetime.fromisoformat(active.replace("Z", "+00:00")))
        except (ValueError, TypeError, NetworthError):
            raise NetworthError("Networth email schedule activation time invalid.") from None
    return result


def _email_occurrences(schedule, first, last):
    start = date.fromisoformat(schedule["start_date"])
    first = max(first, start)
    if first > last:
        return
    mode = schedule["mode"]
    if mode == "once":
        days = [start] if first <= start <= last else []
    else:
        step = schedule.get("interval_days", 1)
        if mode == "interval":
            ordinal = start.toordinal() + ((first - start).days + step - 1) // step * step
            if ordinal > last.toordinal():
                return
            first = date.fromordinal(ordinal)
        days = (date.fromordinal(ordinal) for ordinal in range(first.toordinal(), last.toordinal() + 1, step))
    for day in days:
        if mode == "weekly" and day.weekday() not in schedule["weekdays"]:
            continue
        local = datetime.combine(day, time.fromisoformat(schedule["time"]), _EMAIL_TIMEZONE).replace(fold=0)
        # Fold 0 chooses the first repeated time. A spring gap moves forward by
        # its DST gap through UTC round-trip (02:30 becomes 03:30 Eastern).
        try:
            yield local.astimezone(timezone.utc)
        except OverflowError:
            continue


def email_schedule_slot(settings, now=None):
    """Return the latest due custom slot, with at most 24 hours of recovery."""
    now = _now(now)
    if not settings.get("scheduled_enabled", False) or not parse_recipients(settings.get("recipients", [])):
        return None
    schedule = normalize_email_schedule(settings.get("schedule"))
    if schedule["mode"] == "after_pull" or "active_from" not in schedule:
        return None
    active = datetime.fromisoformat(schedule["active_from"].replace("Z", "+00:00"))
    earliest = max(now - timedelta(hours=24), active)
    if earliest > now:
        return None
    candidates = [slot for slot in _email_occurrences(schedule, earliest.astimezone(_EMAIL_TIMEZONE).date(), now.astimezone(_EMAIL_TIMEZONE).date())
                  if earliest <= slot <= now]
    return _iso(max(candidates)) if candidates else None


def next_email_send(settings, now=None):
    """Preview the next strictly future custom send in an aware UTC datetime."""
    now = _now(now)
    if not settings.get("scheduled_enabled", False):
        return None
    schedule = normalize_email_schedule(settings.get("schedule"))
    if schedule["mode"] == "after_pull":
        return None
    active = datetime.fromisoformat(schedule.get("active_from", _iso(now)).replace("Z", "+00:00"))
    earliest = max(now, active)
    first = max(earliest.astimezone(_EMAIL_TIMEZONE).date(), date.fromisoformat(schedule["start_date"]))
    last = date.fromordinal(min(date.max.toordinal(), first.toordinal() + 366))
    candidates = [slot for slot in _email_occurrences(schedule, first, last) if slot > now and slot >= active]
    return min(candidates) if candidates else None


def _time(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(TIMEZONE).strftime("%b %d, %Y %I:%M %p %Z")
    except (ValueError, TypeError):
        return "Not available"


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (ValueError, TypeError, InvalidOperation):
        return None


def _amount(value):
    return "—" if value is None else f"{value:,.2f}"


def build_email_snapshot(state, capture=None):
    """Render saved balances only; classifications in historical captures stay fixed."""
    rows = deepcopy(capture.get("accounts", [])) if capture is not None else account_rows(state)
    captured_at = capture.get("captured_at") if capture is not None else state.get("last_sync")
    preferences = capture.get("preferences", state.get("preferences", {})) if capture is not None else state.get("preferences", {})
    summaries = {row["currency"]: row for row in balance_sheet(rows)}
    title = "Raj's Terminal · Balance sheet"
    text = [title, "Saved balances as of " + _time(captured_at),
            "Equity = Assets − Liabilities. Named equity accounts are allocations within equity."]
    body = ['<h1 style="font-size:22px;margin:0 0 8px">Balance sheet</h1>',
            '<p style="color:#555">Saved balances as of ' + html.escape(_time(captured_at)) + '</p>',
            '<p>Equity = Assets − Liabilities. Named equity accounts are allocations within equity.</p>']
    warnings = []
    active = [row for row in rows if row.get("classification") != "Excluded"]
    if not active:
        warnings.append("No included saved accounts. This snapshot does not establish a zero net worth.")
    if any(row.get("stale") for row in active):
        warnings.append("Some balances are previously saved values because the latest bank refresh failed.")
    if any(_number(row.get("current")) is None or (row.get("currency") or "UNKNOWN") == "UNKNOWN" for row in active):
        warnings.append("Some balances or currencies are unavailable. Unknown totals are shown as —.")
    if any(row.get("classification") not in ("Asset", "Liability", "Equity") for row in active):
        warnings.append("Unclassified accounts are listed separately and excluded from statement totals.")
    for warning in warnings:
        text.append("Warning: " + warning)
        body.append('<p style="color:#8a5300">' + html.escape(warning) + '</p>')
    for currency, totals in sorted(summaries.items()):
        included = [row for row in active if str(row.get("currency") or "UNKNOWN") == currency]
        groups = {kind: [row for row in included if row.get("classification") == kind]
                  for kind in ("Asset", "Liability", "Equity")}
        assets = _number(totals["assets"]) if currency != "UNKNOWN" and all(_number(row.get("current")) is not None for row in groups["Asset"]) else None
        liabilities = _number(totals["liabilities"]) if currency != "UNKNOWN" and all(_number(row.get("current")) is not None for row in groups["Liability"]) else None
        equity = assets - liabilities if assets is not None and liabilities is not None else None
        text.append("\n" + currency)
        body.append('<h2 style="font-size:18px;margin-top:24px">' + html.escape(currency) + '</h2><table width="100%" cellpadding="7" cellspacing="0" style="border-collapse:collapse">')

        def line(label, value=None, *, total=False, detail=""):
            text.append(label + ": " + _amount(value) + (" · " + detail if detail else ""))
            weight = "font-weight:bold;border-top:1px solid #ddd;" if total else ""
            body.append('<tr style="' + weight + '"><td>' + html.escape(label) +
                        ('<br><small style="color:#666">' + html.escape(detail) + '</small>' if detail else '') +
                        '</td><td align="right" style="white-space:nowrap">' + html.escape(_amount(value)) + '</td></tr>')

        def accounts(kind):
            for row in groups[kind]:
                value = _number(row.get("current"))
                if kind == "Liability" and value is not None:
                    value = -value
                detail = kind + " · captured " + _time(row.get("as_of"))
                if row.get("balance_updated_at"):
                    detail += " · bank updated " + _time(row["balance_updated_at"])
                if row.get("stale"):
                    detail += " · previously saved balance"
                line(label(row), value, detail=detail)

        def label(row):
            pref = preferences.get(row.get("account_id"), {})
            nickname = str(pref.get("nickname") or "").strip() if isinstance(pref, Mapping) else ""
            return nickname or str(row.get("name") or "Account") + (" • " + str(row["mask"]) if row.get("mask") else "")

        accounts("Asset")
        line("Total Assets", assets, total=True)
        accounts("Liability")
        line("Total Liabilities", liabilities, total=True)
        accounts("Equity")
        if groups["Equity"]:
            allocated = _number(totals["equity"]) if all(_number(row.get("current")) is not None for row in groups["Equity"]) else None
            line("Unallocated equity", equity - allocated if equity is not None and allocated is not None else None)
        line("Total Equity", equity, total=True)
        line("Total Liabilities & Equity", liabilities + equity if liabilities is not None and equity is not None else None, total=True)
        for row in included:
            if row.get("classification") not in groups:
                line(label(row), _number(row.get("current")), detail="Unclassified · omitted from totals")
        body.append("</table>")
    return {"subject": title + " · " + _time(captured_at), "text": "\n".join(text),
            "html": '<!doctype html><html><head><meta charset="utf-8"></head><body style="font-family:Arial,sans-serif;color:#222;background:#fff;padding:24px;max-width:760px;margin:auto">' + "".join(body) + "</body></html>"}


def _result(status, job=None):
    job = job or {}
    return {"status": status, "count": job.get("count", len(job.get("recipients", []))),
            "timestamp": job.get("sent_at") or job.get("created_at")}


def _scheduled_capture(store, slot):
    try:
        date = datetime.fromisoformat(slot.replace("Z", "+00:00"))
        if date.tzinfo is None:
            raise ValueError
        day = date.astimezone(TIMEZONE).date().isoformat()
    except (ValueError, TypeError, AttributeError):
        raise NetworthError("Networth scheduled email slot invalid.") from None
    document = store.read_day(day) or {}
    captures = [capture for capture in document.get("captures", {}).values()
                if capture.get("scheduled_slot") == slot and capture.get("complete") is True]
    if not captures:
        raise NetworthError("No complete saved balance snapshot exists for this scheduled email.")
    return max(captures, key=lambda capture: str(capture.get("captured_at", "")))


def _gmail_send(config, job, session=None):
    message = EmailMessage()
    message["From"] = job["from"]
    message["To"] = "undisclosed-recipients:;"
    message["Subject"] = job["snapshot"]["subject"]
    message["Date"] = format_datetime(datetime.fromisoformat(job["created_at"].replace("Z", "+00:00")))
    message["Message-ID"] = "<" + job["idempotency_key"] + "@terminal.invalid>"
    message.set_content(job["snapshot"]["text"])
    message.add_alternative(job["snapshot"]["html"], subtype="html")
    client = None
    try:
        client = session or smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30, context=ssl.create_default_context())
        client.login(config.from_email, config.smtp_password)
        refused = client.send_message(message, from_addr=job["from"], to_addrs=job["recipients"])
        return {"status": "unconfirmed" if refused else "sent", "count": len(job["recipients"]) - len(refused),
                "refused_count": len(refused), "acceptance": "SMTP accepted; mailbox delivery is not confirmed"}
    except (smtplib.SMTPAuthenticationError, smtplib.SMTPConnectError, smtplib.SMTPHeloError,
            smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError):
        raise NetworthError("Networth Gmail did not accept this snapshot. Check the sender and Google App Password, then retry.") from None
    except (smtplib.SMTPException, OSError, UnicodeError):
        return {"status": "unconfirmed", "count": 0,
                "acceptance": "SMTP outcome is uncertain; automatic resend is disabled"}
    finally:
        if session is None and client is not None:
            try:
                client.close()
            except OSError:
                pass


def send_email_snapshot(store, config, *, scheduled_slot=None, manual_id=None, email_slot=None,
                        expected_recipients=None, session=None, now=None):
    """Prepare encrypted mail before sending; retry only the same frozen batch/key."""
    now = _now(now)
    if sum(bool(value) for value in (scheduled_slot, manual_id, email_slot)) != 1:
        raise NetworthError("Choose one balance slot, email slot or manual send ID.")
    if email_slot:
        try:
            email_slot = _iso(datetime.fromisoformat(email_slot.replace("Z", "+00:00")))
        except (ValueError, TypeError, AttributeError, NetworthError):
            raise NetworthError("Networth email slot invalid.") from None
    if manual_id:
        try:
            manual_id = str(uuid.UUID(str(manual_id)))
        except (ValueError, TypeError, AttributeError):
            raise NetworthError("Networth manual email send ID invalid.") from None
        if expected_recipients is None:
            raise NetworthError("Verify and save the email recipients before sending.")
        expected_recipients = parse_recipients(expected_recipients)
    identity = ("scheduled:" + scheduled_slot if scheduled_slot else
                "email:" + email_slot if email_slot else "manual:" + manual_id)
    key = hashlib.sha256((str(store.scope) + ":" + identity).encode()).hexdigest()
    owner = uuid.uuid4().hex
    capture = None
    # Read the immutable archive before the CAS callback; no provider or Plaid reads.
    initial = store.read_state()
    settings = initial.get("email_settings", {})
    schedule = normalize_email_schedule(settings.get("schedule")) if scheduled_slot or email_slot else None
    if (scheduled_slot or email_slot) and not settings.get("scheduled_enabled", False):
        return _result("disabled")
    if scheduled_slot and schedule["mode"] != "after_pull":
        return _result("not_due")
    if email_slot and email_schedule_slot(settings, now) != email_slot:
        return _result("not_due")
    if email_slot and not initial.get("accounts"):
        return _result("no_accounts")
    if not parse_recipients(settings.get("recipients", [])):
        return _result("no_recipients")
    if not isinstance(config, EmailConfig):
        raise NetworthError("Configure the Networth email sender and its email credentials before sending.")
    if scheduled_slot and key not in initial.get("email_deliveries", {}):
        capture = _scheduled_capture(store, scheduled_slot)

    def prepare(latest):
        prefs = latest.get("email_settings", {})
        recipients = parse_recipients(prefs.get("recipients", []))
        if (scheduled_slot or email_slot) and not prefs.get("scheduled_enabled", False):
            return
        if scheduled_slot and normalize_email_schedule(prefs.get("schedule"))["mode"] != "after_pull":
            return
        if email_slot and (normalize_email_schedule(prefs.get("schedule")) != schedule
                           or email_schedule_slot(prefs, now) != email_slot or not latest.get("accounts")):
            return
        if manual_id and recipients != expected_recipients:
            raise NetworthError("Email recipients changed. Review the saved list and send again.")
        if not recipients:
            return
        deliveries = latest.setdefault("email_deliveries", {})
        job = deliveries.get(key)
        if job is None:
            if scheduled_slot and capture is None:
                raise NetworthError("Scheduled email history changed. Reload and retry the same scheduled delivery.")
            snapshot = build_email_snapshot(latest, capture)
            job = {"status": "pending", "created_at": _iso(now), "recipients": recipients,
                   "from": config.from_email, "snapshot": snapshot, "idempotency_key": "networth-" + key,
                   "scheduled_slot": scheduled_slot, "provider": config.provider}
            if email_slot:
                job.update(email_slot=email_slot, email_schedule=schedule)
            deliveries[key] = job
        if job.get("status") == "sent":
            return
        if email_slot and job.get("email_schedule") != schedule:
            raise NetworthError("This email slot was prepared under a different schedule. Review delivery status before starting another send.")
        if job.get("recipients") != recipients:
            raise NetworthError("Email recipients changed after this delivery was prepared. Review before starting a new send.")
        if job.get("provider") != config.provider or job.get("from") != config.from_email:
            raise NetworthError("The email sender changed after this delivery was prepared. Restore its original sender before retrying.")
        first_attempt = job.get("first_attempt_at")
        if config.provider == "resend" and first_attempt and now - datetime.fromisoformat(first_attempt.replace("Z", "+00:00")) >= _KEY_LIFETIME:
            raise NetworthError("Email delivery status is uncertain and its retry window expired. Verify delivery before starting a new send.")
        lease_until = job.get("lease_until")
        if lease_until and datetime.fromisoformat(lease_until.replace("Z", "+00:00")) > now:
            return
        if config.provider == "gmail" and first_attempt and job.get("status") != "failed":
            job.update(status="unconfirmed")
            job.pop("owner", None)
            job.pop("lease_until", None)
            return
        job.update(owner=owner, lease_until=_iso(now + _LEASE))
        job["status"] = "pending"
        job.setdefault("first_attempt_at", _iso(now))
        # Only completed receipts may be pruned; pending payloads must remain durable.
        sent = sorted((name for name, value in deliveries.items() if value.get("status") == "sent"),
                      key=lambda name: deliveries[name].get("sent_at", ""))
        for name in sent[:-100]:
            if now - datetime.fromisoformat(deliveries[name]["sent_at"].replace("Z", "+00:00")) > timedelta(days=30):
                del deliveries[name]

    prepared = store.update_state(prepare)
    settings = prepared.get("email_settings", {})
    if (scheduled_slot or email_slot) and not settings.get("scheduled_enabled", False):
        return _result("disabled")
    if scheduled_slot and normalize_email_schedule(settings.get("schedule"))["mode"] != "after_pull":
        return _result("not_due")
    if email_slot and (normalize_email_schedule(settings.get("schedule")) != schedule
                       or email_schedule_slot(settings, now) != email_slot):
        return _result("not_due")
    if email_slot and not prepared.get("accounts"):
        return _result("no_accounts")
    if not parse_recipients(settings.get("recipients", [])):
        return _result("no_recipients")
    job = prepared.get("email_deliveries", {}).get(key)
    if not job:
        raise NetworthError("Networth email preparation was not saved; no email was sent.")
    if job.get("status") == "sent":
        return _result("already_sent", job)
    if job.get("status") == "unconfirmed":
        return _result("unconfirmed", job)
    if job.get("owner") != owner:
        return _result("in_progress", job)
    if config.provider == "gmail":
        try:
            receipt = _gmail_send(config, job, session)
        except NetworthError:
            def failed(latest):
                saved = latest.get("email_deliveries", {}).get(key, {})
                if saved.get("owner") == owner:
                    saved.update(status="failed")
                    saved.pop("owner", None)
                    saved.pop("lease_until", None)
            store.update_state(failed)
            raise

        def smtp_acknowledge(latest):
            saved = latest.get("email_deliveries", {}).get(key)
            if not saved or saved.get("idempotency_key") != job["idempotency_key"]:
                raise NetworthError("Networth email receipt could not be saved; verify Gmail before sending again.")
            saved.update(receipt, sent_at=_iso(now))
            for name in ("owner", "lease_until"):
                saved.pop(name, None)
            if receipt["status"] == "sent":
                for name in ("snapshot", "recipients", "from"):
                    saved.pop(name, None)
        saved = store.update_state(smtp_acknowledge)
        return _result(receipt["status"], saved["email_deliveries"][key])
    payload = [{"from": job["from"], "to": [recipient], **job["snapshot"]} for recipient in job["recipients"]]
    client = session or requests.Session()
    try:
        response = client.post("https://api.resend.com/emails/batch", json=payload,
                               headers={"Authorization": "Bearer " + config.api_key,
                                        "Idempotency-Key": job["idempotency_key"]},
                               timeout=(5, 30), allow_redirects=False)
        if not 200 <= response.status_code < 300:
            raise NetworthError("Networth email provider did not accept the snapshot. Retry this delivery later.")
        data = response.json()
        ids = data.get("data") if isinstance(data, dict) else None
        if (not isinstance(ids, list) or len(ids) != len(payload)
                or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
                       or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", row["id"]) for row in ids)
                or len({row["id"] for row in ids}) != len(ids)):
            raise NetworthError("Networth email delivery response could not be verified. Retry this same delivery later.")
    except (requests.RequestException, ValueError, TypeError, NetworthError):
        def release(latest):
            saved = latest.get("email_deliveries", {}).get(key, {})
            if saved.get("owner") == owner and saved.get("status") != "sent":
                saved.pop("owner", None)
                saved.pop("lease_until", None)
        try:
            store.update_state(release)
        except NetworthError:
            pass
        raise NetworthError("Networth email delivery could not be confirmed. Retry this same delivery; do not start a new send until its status is resolved.") from None
    finally:
        if session is None:
            client.close()

    def acknowledge(latest):
        saved = latest.get("email_deliveries", {}).get(key)
        if not saved or saved.get("idempotency_key") != job["idempotency_key"]:
            raise NetworthError("Networth email receipt could not be saved; retry this same delivery.")
        saved.update(status="sent", sent_at=_iso(now), count=len(payload), provider_ids=[row["id"] for row in ids])
        for name in ("snapshot", "owner", "lease_until", "recipients", "from"):
            saved.pop(name, None)

    saved = store.update_state(acknowledge)
    return _result("sent", saved["email_deliveries"][key])
