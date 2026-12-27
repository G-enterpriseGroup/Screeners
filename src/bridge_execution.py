"""One explicit, reserved submission of an immutable imported Bridge draft.

No Streamlit state or automatic retries live here. The caller retains ``ctx``
and its local receipt even when the inbox cannot acknowledge the broker result.
"""

from __future__ import annotations

import copy
import json
import math
import re
import time
from typing import Any, Callable

from src.bridge_inbox import validate_draft
from src.bridge_tickets import build_bridge_preview_payload, normalize_ticket, ticket_fingerprint
from src.vertical_options import build_place_payload


PREVIEW_MAX_AGE = 120


class BridgeExecutionError(ValueError):
    """A submission guard failed before a broker request could be sent."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise BridgeExecutionError(message)


def _time(value: Any) -> float:
    _require(not isinstance(value, bool), "A valid authorization/review clock is required.")
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        raise BridgeExecutionError("A valid authorization/review clock is required.") from None
    _require(math.isfinite(number), "A valid authorization/review clock is required.")
    return number


def _current(client: Any, draft: dict, bundle: dict, expires_at: Any, now: float) -> None:
    _require(client is not None and not getattr(client, "is_offline", False)
             and not getattr(client, "is_public", False), "A live E*TRADE connection is required.")
    _require(now < _time(expires_at), "The E*TRADE authorization has expired.")
    _require(now < draft["expires_at"], "The imported draft has expired.")
    age = now - _time(bundle.get("previewed_at"))
    _require(0 <= age < PREVIEW_MAX_AGE, "The accepted broker preview has expired; review again.")


def _ids(body: Any, collection: str, field: str) -> list[str] | None:
    if not isinstance(body, dict) or collection not in body:
        return []
    entries = body[collection]
    entries = [entries] if isinstance(entries, dict) else entries
    if not isinstance(entries, list):
        return None
    values = []
    for entry in entries:
        value = entry.get(field) if isinstance(entry, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            return None
        value = str(value)
        if not re.fullmatch(r"[1-9][0-9]{0,99}", value):
            return None
        values.append(value)
    return values


def _has_error(node: Any) -> bool:
    if isinstance(node, dict):
        if str(node.get("type") or "").strip().upper() == "ERROR":
            return True
        return any((key == "Error" and bool(value)) or _has_error(value)
                   for key, value in node.items())
    return isinstance(node, list) and any(_has_error(value) for value in node)


def _immutable(candidate: Any, original: dict, *, now: float) -> dict:
    checked = validate_draft(candidate, now=now, allow_expired=True)
    fields = ("id", "ticket_hash", "ticket_json", "requested_account", "created_at", "expires_at")
    _require(all(checked.get(field) == original.get(field) for field in fields),
             "The inbox changed the immutable imported draft; submission is blocked.")
    _require(checked["revision"] > original["revision"], "The inbox did not advance this draft revision.")
    return checked


def submit_imported_draft(client: Any, inbox: Any, ctx: dict, ticket: dict, preview_bundle: dict, *,
                          account_key: str, account_selection_name: str, connection_id: str,
                          expires_at: float, confirmed: bool,
                          clock: Callable[[], float] = time.time) -> dict[str, Any]:
    """Submit once after exact review and a newly created inbox reservation.

    ``ctx`` contains ``draft``, ``client_session_id``, ``lease_token``, the
    reviewed ``account_key`` / ``account_selection_name`` and ``consumed``.
    Guard failures raise before I/O. Once a reservation is attempted, this
    context is consumed, including on a lost or rejected reservation response.
    """
    _require(isinstance(ctx, dict) and not ctx.get("consumed"), "This draft submission was already consumed; reconcile its status.")
    _require(confirmed is True, "Confirm the exact reviewed order before submitting.")
    _require(isinstance(preview_bundle, dict), "An accepted broker preview is required.")
    _require(isinstance(account_key, str) and bool(account_key.strip())
             and isinstance(account_selection_name, str) and bool(account_selection_name.strip()),
             "One exact reviewed account is required.")
    _require(ctx.get("account_key") == account_key
             and ctx.get("account_selection_name") == account_selection_name,
             "The selected account changed after importing this draft.")
    _require(isinstance(connection_id, str) and bool(connection_id.strip()), "The current broker connection identity is required.")
    _require(isinstance(ctx.get("client_session_id"), str) and bool(ctx["client_session_id"].strip())
             and isinstance(ctx.get("lease_token"), str) and bool(ctx["lease_token"].strip()),
             "An owner-bound imported draft claim is required.")
    now = _time(clock())
    try:
        draft = validate_draft(ctx.get("draft"), now=now)
        normalized = normalize_ticket(ticket)
        _require(draft["state"] == "PREVIEWED", "The imported draft needs a current accepted preview.")
        _require("account_selection_name" not in draft or draft["account_selection_name"] == account_selection_name,
                 "The inbox preview belongs to another reviewed account.")
        _require(not normalized["research_only"], "Research-only tickets cannot be submitted.")
        fingerprint = ticket_fingerprint(normalized, [account_key], connection_id)
        _require(fingerprint == ticket_fingerprint(draft["ticket"], [account_key], connection_id),
                 "The edited ticket differs from the immutable imported draft; request a new draft.")
        _require(preview_bundle.get("fingerprint") == fingerprint, "Ticket, account or broker connection changed after review.")
        previews = preview_bundle.get("previews")
        _require(isinstance(previews, dict) and set(previews) == {account_key}, "Exactly one reviewed account is required.")
        preview = previews[account_key]
        _require(isinstance(preview, dict), "An accepted broker preview is required.")
        summary, response = preview.get("summary"), preview.get("response")
        _require(isinstance(summary, dict) and summary.get("has_error") is False
                 and isinstance(response, dict) and not _has_error(response), "The current broker preview contains a rejection.")
        preview_ids = _ids(response.get("PreviewOrderResponse"), "PreviewIds", "previewId")
        _require(preview_ids is not None and len(preview_ids) == 1
                 and not isinstance(summary.get("preview_id"), bool)
                 and str(summary.get("preview_id")) == preview_ids[0], "The broker preview ID is missing or ambiguous.")
        original = copy.deepcopy(preview.get("payload"))
        request = original.get("PreviewOrderRequest") if isinstance(original, dict) else None
        client_id = request.get("clientOrderId") if isinstance(request, dict) else None
        _require(isinstance(client_id, str) and bool(client_id), "The original reviewed client order ID is required.")
        rebuilt = build_bridge_preview_payload(normalized, client_order_id=client_id)
        _require(json.dumps(original, sort_keys=True, allow_nan=False) == json.dumps(rebuilt, sort_keys=True, allow_nan=False),
                 "The original broker preview payload no longer matches the exact imported ticket.")
        place_payload = copy.deepcopy(build_place_payload(original, summary["preview_id"]))
        _current(client, draft, preview_bundle, expires_at, now)
    except BridgeExecutionError:
        raise
    except (ValueError, TypeError, KeyError, RuntimeError) as exc:
        raise BridgeExecutionError("The imported ticket or broker review could not be verified.") from exc

    ctx["consumed"] = True
    receipt = {"status": "UNKNOWN", "message": "Submission reservation could not be verified; no broker request was sent.",
               "broker_attempted": False, "reported": False}
    ctx["submission_receipt"] = receipt
    try:
        reservation = inbox.update(draft["id"], draft["revision"], ctx["client_session_id"], ctx["lease_token"],
                                   "reserve_submission", account_selection_name=account_selection_name)
        _require(isinstance(reservation, dict) and reservation.get("reservation_created") is True,
                 "This submission reservation was not newly created.")
        reserved = _immutable(reservation.get("draft"), draft, now=_time(clock()))
        _require(reserved["state"] == "SUBMITTING", "The inbox did not reserve this draft for submission.")
        _require(reserved.get("account_selection_name") == account_selection_name,
                 "The inbox reserved this draft for a different account.")
        ctx["draft"] = reserved
    except Exception:
        receipt["report_error"] = "Refresh the inbox and reconcile the reservation before preparing another submission."
        return receipt

    try:
        _current(client, reserved, preview_bundle, expires_at, _time(clock()))
        receipt["broker_attempted"] = True
        response = client.place_order(account_key, place_payload)
        receipt["broker_response"] = copy.deepcopy(response)
        ids = _ids(response.get("PlaceOrderResponse"), "OrderIds", "orderId") if isinstance(response, dict) else None
        rejected = _has_error(response)
        if ids is not None and len(ids) == 1 and not rejected:
            receipt.update(status="SUBMITTED", order_id=ids[0], message="E*TRADE accepted this order ID; execution is not confirmed.")
        elif ids == [] and rejected:
            receipt.update(status="REJECTED", message="E*TRADE explicitly rejected the order. Inspect the broker response before preparing a new draft.")
        else:
            receipt["message"] = "The broker response does not establish one accepted order. Reconcile E*TRADE Orders; do not retry."
    except Exception:
        receipt["message"] = ("The broker outcome is unknown. Reconcile E*TRADE Orders; do not retry."
                              if receipt["broker_attempted"] else
                              "The authorization or review expired after reservation. No broker request was sent; reconcile the draft.")

    result = {key: receipt[key] for key in ("status", "order_id", "message") if key in receipt}
    try:
        updated = inbox.update(reserved["id"], reserved["revision"], ctx["client_session_id"], ctx["lease_token"],
                               "result", result=result)
        acknowledged = _immutable(updated.get("draft"), reserved, now=_time(clock()))
        acknowledged_result = acknowledged.get("result")
        _require(acknowledged["state"] == receipt["status"]
                 and acknowledged.get("account_selection_name") == account_selection_name
                 and isinstance(acknowledged_result, dict)
                 and acknowledged_result.get("status") == receipt["status"]
                 and acknowledged_result.get("order_id") == receipt.get("order_id"),
                 "The inbox did not acknowledge this exact broker outcome.")
        ctx["draft"] = acknowledged
        receipt["reported"] = True
    except Exception:
        receipt["report_error"] = "The inbox could not acknowledge the saved local receipt. Reconcile before any new submission."
    return receipt
