"""Reserved immutable draft submission using synthetic clients only."""

from __future__ import annotations

import copy
import hashlib
import json
import time
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

from src.bridge_execution import BridgeExecutionError, submit_imported_draft
from src.bridge_tickets import build_bridge_preview_payload, parse_ticket, ticket_fingerprint


NOW = time.time()
ACCOUNT = "synthetic-account"
ACCOUNT_NAME = "Synthetic A • 5474"
CONNECTION = "synthetic-connection"


def bind_ticket(ctx, ticket):
    exact = json.dumps(ticket, sort_keys=True, separators=(",", ":"))
    ctx["draft"].update(ticket_json=exact, ticket_hash=hashlib.sha256(exact.encode()).hexdigest())


class Inbox:
    def __init__(self, draft):
        self.draft = copy.deepcopy(draft)
        self.calls = []
        self.reserve_error = None
        self.result_error = None
        self.reserve_created = True
        self.reserve_change = lambda draft: None
        self.result_change = lambda draft: None

    def update(self, draft_id, revision, session, lease, action, **kwargs):
        self.calls.append((draft_id, revision, session, lease, action, copy.deepcopy(kwargs)))
        assert draft_id == self.draft["id"] and revision == self.draft["revision"]
        if action == "reserve_submission":
            if self.reserve_error:
                raise self.reserve_error
            self.draft.update(state="SUBMITTING", revision=revision + 1,
                              account_selection_name=kwargs["account_selection_name"])
            self.reserve_change(self.draft)
            return {"reservation_created": self.reserve_created, "draft": copy.deepcopy(self.draft)}
        assert action == "result"
        if self.result_error:
            raise self.result_error
        self.draft.update(state=kwargs["result"]["status"], revision=revision + 1,
                          result=copy.deepcopy(kwargs["result"]))
        self.result_change(self.draft)
        return {"draft": copy.deepcopy(self.draft)}


def fixture(ticket=None):
    ticket = ticket or parse_ticket("BUY 2 SYN @ 12.3456 GTC")
    ctx = {"draft": {"id": "synthetic-draft", "revision": 3, "state": "PREVIEWED",
                     "source": "Synthetic ChatGPT", "requested_account": ACCOUNT_NAME,
                     "created_at": NOW - 30, "expires_at": NOW + 600,
                     "account_selection_name": ACCOUNT_NAME},
           "client_session_id": "synthetic-session", "lease_token": "DUMMY-CLAIM-NOT-A-CREDENTIAL",
           "account_key": ACCOUNT, "account_selection_name": ACCOUNT_NAME, "consumed": False}
    bind_ticket(ctx, ticket)
    bundle = {"fingerprint": ticket_fingerprint(ticket, [ACCOUNT], CONNECTION), "previewed_at": NOW - 1,
              "previews": {ACCOUNT: {"summary": {"preview_id": 12345, "has_error": False},
                  "response": {"PreviewOrderResponse": {"PreviewIds": [{"previewId": 12345}]}},
                  "payload": build_bridge_preview_payload(ticket, client_order_id="BRORIGINAL001")}}}
    client = SimpleNamespace(is_offline=False, is_public=False,
        place_order=Mock(return_value={"PlaceOrderResponse": {"OrderIds": [{"orderId": 991}]}}))
    return ctx, ticket, bundle, client, Inbox(ctx["draft"])


def submit(ctx, ticket, bundle, client, inbox, **changes):
    args = dict(account_key=ACCOUNT, account_selection_name=ACCOUNT_NAME, connection_id=CONNECTION,
                expires_at=NOW + 900, confirmed=True, clock=lambda: NOW)
    args.update(changes)
    return submit_imported_draft(client, inbox, ctx, ticket, bundle, **args)


class BridgeExecutionTests(unittest.TestCase):
    def test_one_explicit_stock_submission_keeps_original_preview_and_reports_exact_id(self):
        ctx, ticket, bundle, client, inbox = fixture()
        original_ticket, original_bundle = copy.deepcopy(ticket), copy.deepcopy(bundle)
        def place(account, payload):
            self.assertTrue(ctx["consumed"])
            self.assertEqual(ctx["draft"]["state"], "SUBMITTING")
            self.assertEqual(account, ACCOUNT)
            request = payload["PlaceOrderRequest"]
            self.assertEqual(request["clientOrderId"], "BRORIGINAL001")
            self.assertEqual(request["PreviewIds"], [{"previewId": 12345}])
            self.assertEqual(request["Order"], original_bundle["previews"][ACCOUNT]["payload"]["PreviewOrderRequest"]["Order"])
            return {"PlaceOrderResponse": {"OrderIds": [{"orderId": 991}]}}
        client.place_order.side_effect = place
        receipt = submit(ctx, ticket, bundle, client, inbox)
        self.assertEqual((receipt["status"], receipt["order_id"], receipt["reported"]), ("SUBMITTED", "991", True))
        self.assertEqual([call[4] for call in inbox.calls], ["reserve_submission", "result"])
        self.assertEqual(inbox.calls[0][5], {"account_selection_name": ACCOUNT_NAME})
        self.assertEqual(inbox.calls[1][5]["result"]["order_id"], "991")
        self.assertEqual((ticket, bundle), (original_ticket, original_bundle))
        self.assertIs(ctx["submission_receipt"], receipt)
        with self.assertRaises(BridgeExecutionError):
            submit(ctx, ticket, bundle, client, inbox)
        self.assertEqual(client.place_order.call_count, 1)

    def test_option_ratio_contracts_remain_one_exact_native_order(self):
        expiry = (date.today() + timedelta(days=45)).isoformat()
        ticket = parse_ticket(f"BUY_OPEN 2 SYN {expiry} CALL 90\nSELL_OPEN 4 SYN {expiry} CALL 100\nBUY_OPEN 2 SYN {expiry} CALL 110\nNET_DEBIT 1.25 DAY")
        ctx, ticket, bundle, client, inbox = fixture(ticket)
        receipt = submit(ctx, ticket, bundle, client, inbox)
        self.assertEqual(receipt["status"], "SUBMITTED")
        request = client.place_order.call_args.args[1]["PlaceOrderRequest"]
        self.assertEqual(request["orderType"], "SPREADS")
        self.assertEqual([leg["orderedQuantity"] for leg in request["Order"][0]["Instrument"]], [2, 4, 2])
        self.assertEqual([leg["Product"]["strikePrice"] for leg in request["Order"][0]["Instrument"]], [90, 100, 110])

    def test_explicit_confirmation_current_authorization_and_preview_are_required_without_io(self):
        cases = [dict(confirmed=False), dict(confirmed=1), dict(expires_at=NOW),
                 dict(expires_at=float("nan")), dict(connection_id=""), dict(connection_id="replacement")]
        for changes in cases:
            with self.subTest(changes=changes):
                ctx, ticket, bundle, client, inbox = fixture()
                with self.assertRaises(BridgeExecutionError):
                    submit(ctx, ticket, bundle, client, inbox, **changes)
                client.place_order.assert_not_called()
                self.assertFalse(inbox.calls)
                self.assertFalse(ctx["consumed"])
        for stamp in (NOW - 120, NOW + 1, float("nan"), None):
            with self.subTest(previewed_at=stamp):
                ctx, ticket, bundle, client, inbox = fixture()
                bundle["previewed_at"] = stamp
                with self.assertRaises(BridgeExecutionError):
                    submit(ctx, ticket, bundle, client, inbox)
                self.assertFalse(inbox.calls)
                client.place_order.assert_not_called()

    def test_public_offline_and_disconnected_clients_never_reserve(self):
        for mode in ("is_public", "is_offline", "disconnected"):
            ctx, ticket, bundle, client, inbox = fixture()
            if mode == "disconnected":
                client = None
            else:
                setattr(client, mode, True)
            with self.subTest(mode=mode), self.assertRaises(BridgeExecutionError):
                submit(ctx, ticket, bundle, client, inbox)
            self.assertFalse(inbox.calls)

    def test_mutated_or_expired_import_and_research_ticket_cannot_submit(self):
        for mutation in ("edited", "hash", "expired", "state", "research"):
            with self.subTest(mutation=mutation):
                ctx, ticket, bundle, client, inbox = fixture()
                if mutation == "edited":
                    ticket["legs"][0]["quantity"] = 3
                    bundle["fingerprint"] = ticket_fingerprint(ticket, [ACCOUNT], CONNECTION)
                elif mutation == "hash":
                    ctx["draft"]["ticket_hash"] = "0" * 64
                elif mutation == "expired":
                    ctx["draft"]["expires_at"] = NOW
                elif mutation == "state":
                    ctx["draft"]["state"] = "SUBMITTED"
                else:
                    ticket["research_only"] = True
                    bind_ticket(ctx, ticket)
                    bundle["fingerprint"] = ticket_fingerprint(ticket, [ACCOUNT], CONNECTION)
                with self.assertRaises(BridgeExecutionError):
                    submit(ctx, ticket, bundle, client, inbox)
                self.assertFalse(inbox.calls)
                client.place_order.assert_not_called()

    def test_exactly_one_matching_reviewed_account_and_claim_are_required(self):
        for mutation in ("selected", "name", "draft_name", "extra_preview", "missing_claim"):
            with self.subTest(mutation=mutation):
                ctx, ticket, bundle, client, inbox = fixture()
                if mutation == "selected":
                    ctx["account_key"] = "other"
                elif mutation == "name":
                    ctx["account_selection_name"] = "Other account"
                elif mutation == "draft_name":
                    ctx["draft"]["account_selection_name"] = "Other account"
                elif mutation == "extra_preview":
                    bundle["previews"]["other"] = copy.deepcopy(bundle["previews"][ACCOUNT])
                else:
                    ctx.pop("lease_token")
                with self.assertRaises(BridgeExecutionError):
                    submit(ctx, ticket, bundle, client, inbox)
                self.assertFalse(inbox.calls)
                client.place_order.assert_not_called()

    def test_latest_preview_rejection_missing_id_or_modified_original_payload_blocks_submission(self):
        for mutation in ("error", "summary_error", "missing_id", "ambiguous_id", "mismatch_id", "bool_id", "payload", "client_id", "missing_payload"):
            with self.subTest(mutation=mutation):
                ctx, ticket, bundle, client, inbox = fixture()
                preview = bundle["previews"][ACCOUNT]
                if mutation == "error":
                    preview["response"]["PreviewOrderResponse"]["Messages"] = {"Message": [{"type": "ERROR", "description": "Synthetic rejection"}]}
                elif mutation == "summary_error":
                    preview["summary"]["has_error"] = True
                elif mutation == "missing_id":
                    preview["response"] = {"PreviewOrderResponse": {}}
                elif mutation == "ambiguous_id":
                    preview["response"]["PreviewOrderResponse"]["PreviewIds"].append({"previewId": 23456})
                elif mutation == "mismatch_id":
                    preview["summary"]["preview_id"] = 23456
                elif mutation == "bool_id":
                    preview["summary"]["preview_id"] = True
                elif mutation == "payload":
                    preview["payload"]["PreviewOrderRequest"]["Order"][0]["limitPrice"] = 13
                elif mutation == "client_id":
                    preview["payload"]["PreviewOrderRequest"]["clientOrderId"] = "invalid id"
                else:
                    preview.pop("payload")
                with self.assertRaises(BridgeExecutionError):
                    submit(ctx, ticket, bundle, client, inbox)
                self.assertFalse(inbox.calls)
                client.place_order.assert_not_called()

    def test_failed_lost_or_preexisting_reservation_consumes_context_without_broker_call(self):
        for failure in ("exception", "preexisting", "wrong_state", "wrong_ticket", "wrong_account", "old_revision"):
            with self.subTest(failure=failure):
                ctx, ticket, bundle, client, inbox = fixture()
                if failure == "exception":
                    inbox.reserve_error = TimeoutError("Synthetic lost reply")
                elif failure == "preexisting":
                    inbox.reserve_created = False
                else:
                    def change(draft):
                        if failure == "wrong_state":
                            draft["state"] = "PREVIEWED"
                        elif failure == "wrong_ticket":
                            draft["requested_account"] = "Other requested account"
                        elif failure == "wrong_account":
                            draft["account_selection_name"] = "Other account"
                        else:
                            draft["revision"] -= 1
                    inbox.reserve_change = change
                receipt = submit(ctx, ticket, bundle, client, inbox)
                self.assertEqual(receipt["status"], "UNKNOWN")
                self.assertFalse(receipt["broker_attempted"])
                self.assertFalse(receipt["reported"])
                self.assertTrue(ctx["consumed"])
                self.assertEqual(len(inbox.calls), 1)
                client.place_order.assert_not_called()
                with self.assertRaises(BridgeExecutionError):
                    submit(ctx, ticket, bundle, client, inbox)

    def test_reservation_latency_rechecks_preview_and_authorization_before_broker(self):
        for expired in ("preview", "authorization", "draft"):
            with self.subTest(expired=expired):
                ctx, ticket, bundle, client, inbox = fixture()
                args = {}
                after = NOW + 120
                if expired == "authorization":
                    args["expires_at"] = NOW + 2
                    after = NOW + 3
                elif expired == "draft":
                    ctx["draft"]["expires_at"] = NOW + 2
                    inbox.draft["expires_at"] = NOW + 2
                    after = NOW + 3
                clock = iter([NOW, after, after, after])
                receipt = submit(ctx, ticket, bundle, client, inbox, clock=lambda: next(clock), **args)
                self.assertEqual(receipt["status"], "UNKNOWN")
                self.assertFalse(receipt["broker_attempted"])
                client.place_order.assert_not_called()
                self.assertEqual([call[4] for call in inbox.calls], ["reserve_submission", "result"])

    def test_uncertain_broker_exception_is_reported_once_without_retry(self):
        ctx, ticket, bundle, client, inbox = fixture()
        client.place_order.side_effect = TimeoutError("Synthetic uncertain broker reply")
        receipt = submit(ctx, ticket, bundle, client, inbox)
        self.assertEqual((receipt["status"], receipt["reported"], receipt["broker_attempted"]), ("UNKNOWN", True, True))
        self.assertEqual(inbox.calls[-1][5]["result"]["status"], "UNKNOWN")
        with self.assertRaises(BridgeExecutionError):
            submit(ctx, ticket, bundle, client, inbox)
        self.assertEqual(client.place_order.call_count, 1)

    def test_rejected_and_ambiguous_place_responses_are_not_mislabeled_as_submitted(self):
        responses = [
            ({"PlaceOrderResponse": {"Messages": {"Message": [{"type": "ERROR"}]}}}, "REJECTED"),
            ({"Error": {"message": "Synthetic broker rejection"}}, "REJECTED"),
            ({"PlaceOrderResponse": {}}, "UNKNOWN"),
            ({"orderId": 991}, "UNKNOWN"),
            ({"PlaceOrderResponse": {"OrderIds": [{"orderId": True}]}}, "UNKNOWN"),
            ({"PlaceOrderResponse": {"OrderIds": [{"orderId": "991.0"}]}}, "UNKNOWN"),
            ({"PlaceOrderResponse": {"OrderIds": [{"orderId": 991}, {"orderId": 992}]}}, "UNKNOWN"),
            ({"PlaceOrderResponse": {"OrderIds": [{"orderId": 991}], "Message": [{"type": "ERROR"}]}}, "UNKNOWN"),
        ]
        for response, status in responses:
            with self.subTest(response=response):
                ctx, ticket, bundle, client, inbox = fixture()
                client.place_order.return_value = response
                receipt = submit(ctx, ticket, bundle, client, inbox)
                self.assertEqual(receipt["status"], status)
                self.assertTrue(receipt["reported"])
                self.assertNotIn("order_id", receipt)
                self.assertEqual(client.place_order.call_count, 1)

    def test_result_acknowledgment_failure_keeps_local_receipt_and_blocks_duplicate_send(self):
        for failure in ("exception", "state", "status", "order_id", "account"):
            with self.subTest(failure=failure):
                ctx, ticket, bundle, client, inbox = fixture()
                if failure == "exception":
                    inbox.result_error = TimeoutError("Synthetic result acknowledgment failure")
                else:
                    def change(draft):
                        if failure == "state":
                            draft["state"] = "UNKNOWN"
                        elif failure == "status":
                            draft["result"]["status"] = "UNKNOWN"
                        elif failure == "order_id":
                            draft["result"]["order_id"] = "992"
                        else:
                            draft["account_selection_name"] = "Other account"
                    inbox.result_change = change
                receipt = submit(ctx, ticket, bundle, client, inbox)
                self.assertEqual((receipt["status"], receipt["order_id"]), ("SUBMITTED", "991"))
                self.assertFalse(receipt["reported"])
                self.assertIn("report_error", receipt)
                self.assertIs(ctx["submission_receipt"], receipt)
                self.assertEqual([call[4] for call in inbox.calls], ["reserve_submission", "result"])
                with self.assertRaises(BridgeExecutionError):
                    submit(ctx, ticket, bundle, client, inbox)
                self.assertEqual(client.place_order.call_count, 1)


if __name__ == "__main__":
    unittest.main()
