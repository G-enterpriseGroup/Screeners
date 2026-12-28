"""ChatGPT inbox UI acceptance using synthetic tickets and no broker writes."""

from __future__ import annotations

import copy
import hashlib
import json
import time
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from src.bridge_inbox import validate_draft
from src.bridge_tickets import ticket_fingerprint


DRAFT_ID = "t8_" + "a" * 64
ACCOUNTS = [
    {"accountIdKey": "synthetic-raj", "accountId": "00005474", "accountDesc": "Raj Singh", "accountStatus": "ACTIVE"},
    {"accountIdKey": "synthetic-bal", "accountId": "00001234", "accountName": "Baljinder Singh", "accountStatus": "ACTIVE"},
]


def make_draft(*, requested_account="Raj Singh", research=False, ticket=None, **changes):
    raw = ticket or {"symbol": "AAPL", "action": "BUY", "quantity": 100, "limit_price": 180,
           "research_only": research, "source_status": "CLOSING SNAPSHOT // NOT LIVE" if research else "ChatGPT exact ticket"}
    ticket_json = json.dumps(raw, indent=2)
    value = {"id": DRAFT_ID, "revision": 1, "state": "QUEUED", "ticket_json": ticket_json,
             "ticket_hash": hashlib.sha256(ticket_json.encode("utf-8")).hexdigest(),
             "requested_account": requested_account, "created_at": time.time() - 10,
             "expires_at": time.time() + 3600, "source": "ChatGPT"}
    value.update(changes)
    return validate_draft(value, allow_expired=True)


class FakeInbox:
    def __init__(self, value=None):
        self.draft = copy.deepcopy(value or make_draft())
        self.calls = []

    def heartbeat(self, **kwargs):
        self.calls.append(("heartbeat", copy.deepcopy(kwargs)))
        return {"ok": True}

    def list_drafts(self, **kwargs):
        self.calls.append(("list", copy.deepcopy(kwargs)))
        return {"schema_version": 1, "terminal_id": "terminal8", "drafts": [copy.deepcopy(self.draft)], "next_cursor": None}

    def get_draft(self, draft_id, **kwargs):
        self.calls.append(("get", draft_id, kwargs))
        return copy.deepcopy(self.draft)

    def claim(self, draft_id, revision, session):
        self.calls.append(("claim", draft_id, revision, session))
        self.draft.update(revision=revision + 1, state="CLAIMED")
        return {"draft": copy.deepcopy(self.draft), "lease_token": "synthetic-lease"}

    def update(self, draft_id, revision, session, lease, action, **kwargs):
        self.calls.append(("update", action, draft_id, revision, session, lease, copy.deepcopy(kwargs)))
        if action not in {"import", "previewed"}:
            raise AssertionError("This UI fixture may not reserve or submit an order")
        self.draft.update(revision=revision + 1, state={"import": "IMPORTED", "previewed": "PREVIEWED"}[action])
        if "account_selection_name" in kwargs:
            self.draft["account_selection_name"] = kwargs["account_selection_name"]
        return {"draft": copy.deepcopy(self.draft)}


FIXTURE = '''
import time
import streamlit as st
from src.bridge_ui import render_bridge
class Broker:
    is_offline = False
    def list_accounts(self):
        return [dict(accountIdKey='synthetic-raj',accountId='00005474',accountDesc='Raj Singh',accountStatus='ACTIVE'),
                dict(accountIdKey='synthetic-bal',accountId='00001234',accountName='Baljinder Singh',accountStatus='ACTIVE')]
    def list_orders(self,*args,**kwargs):
        st.session_state['order_reads'] = st.session_state.get('order_reads',0)+1
        return {'OrdersResponse':{}}
    def preview_order(self,account,payload):
        st.session_state.setdefault('broker_previews',[]).append((account,payload))
        if st.session_state.get('broker_reject'):
            return {'PreviewOrderResponse':{'Message':[{'type':'ERROR','description':'Synthetic rejection'}]}}
        return {'PreviewOrderResponse':{'PreviewIds':[{'previewId':12345}],
                'estimatedCommission':1.25,'estimatedFees':0.04,'totalOrderValue':18000,
                'Message':[{'type':'WARNING','description':'Synthetic broker warning'}]}}
    def place_order(self,*args,**kwargs):
        st.session_state['broker_places'] = st.session_state.get('broker_places',0)+1
        raise AssertionError('Inbox UI acceptance must never place an order')
    def cancel_order(self,*args,**kwargs):
        raise AssertionError('Inbox UI acceptance must never cancel an order')
render_bridge(Broker() if st.session_state.get('connected',True) else None,
    lambda:None, connection_id=st.session_state.get('connection','synthetic-connection'),
    expires_at=st.session_state.get('expires_at',time.time()+600))
'''

DEEP_LINK_FIXTURE = '''
import streamlit as st
from src.bridge_inbox_ui import prepare_bridge_deep_link
if st.session_state.get('unlocked',False):
    prepare_bridge_deep_link()
st.write('Synthetic terminal gate')
'''

ACK_FIXTURE = '''
import streamlit as st
from src.bridge_inbox_ui import acknowledge_preview
acknowledge_preview(st.session_state['ticket'],st.session_state['selected'],st.session_state['connection'])
st.write('Synthetic preview acknowledgement')
'''

APPLY_FIXTURE = '''
import streamlit as st
from src.bridge_inbox_ui import apply_inbox_import
from tests.test_bridge_inbox_ui import ACCOUNTS
apply_inbox_import({account['accountIdKey']:account for account in ACCOUNTS})
st.write('Synthetic readonly review handoff')
'''


class BridgeInboxUITests(unittest.TestCase):
    def setUp(self):
        self.inbox = FakeInbox()
        self.configured = patch("src.bridge_inbox_ui.configured_inbox", side_effect=lambda: self.inbox).start()
        self.addCleanup(patch.stopall)

    def assert_clean(self, result):
        self.assertFalse(result.exception, [item.message for item in result.exception])

    def app(self, **state):
        result = AppTest.from_string(FIXTURE, default_timeout=30)
        for key, value in state.items():
            result.session_state[key] = value
        result.run()
        self.assert_clean(result)
        return result

    def import_draft(self, result):
        result.button(key="bridge_inbox_import_" + self.inbox.draft["id"]).click().run()
        self.assert_clean(result)
        return result

    def updates(self):
        return [call[1] for call in self.inbox.calls if call[0] == "update"]

    def assert_no_broker_writes(self, result):
        self.assertNotIn("broker_places", result.session_state)
        self.assertFalse(any(call[0] == "update" and call[1] in {"reserve_submission", "result"} for call in self.inbox.calls))

    def assert_submit_unavailable(self, result):
        send = [button for button in result.button if button.key == "bridge_inbox_send"]
        self.assertTrue(not send or send[0].disabled)

    def assert_readonly(self, result):
        self.assertFalse(any(field.key == "bridge_accounts" for field in result.multiselect))
        self.assertFalse(any(field.key == "bridge_symbol" for field in result.text_input))
        self.assertFalse(any(field.key in {"bridge_limit", "bridge_stock_quantity"} for field in result.number_input))

    def test_opaque_deep_link_routes_only_after_existing_unlock_gate(self):
        result = AppTest.from_string(DEEP_LINK_FIXTURE)
        result.query_params["bridge_draft"] = DRAFT_ID
        result.run()
        self.assertNotIn("bridge_inbox_requested", result.session_state)
        result.session_state["unlocked"] = True
        result.run()
        self.assertEqual(result.session_state["bridge_inbox_requested"], DRAFT_ID)
        self.assertEqual(result.session_state["_terminal_requested_tab"], "BRIDGE")
        result.session_state["_terminal_requested_tab"] = "HOLDINGS"
        result.run()
        self.assertEqual(result.session_state["_terminal_requested_tab"], "HOLDINGS")
        self.configured.assert_not_called()
        self.assert_clean(result)

    def test_malformed_deep_links_never_route_or_fetch(self):
        for reference in ["../draft", "https://elsewhere.example/ticket", "t8_123", "t8_" + "g" * 64]:
            result = AppTest.from_string(DEEP_LINK_FIXTURE)
            result.session_state["unlocked"] = True
            result.query_params["bridge_draft"] = reference
            result.run()
            self.assertNotIn("bridge_inbox_requested", result.session_state)
            self.assert_clean(result)
        self.configured.assert_not_called()

    def test_received_ticket_polls_without_import_preview_or_order_submission(self):
        result = self.app()
        self.assertTrue(any(call[0] == "heartbeat" for call in self.inbox.calls))
        self.assertTrue(any(call[0] == "list" for call in self.inbox.calls))
        self.assertFalse(any(call[0] == "claim" for call in self.inbox.calls))
        self.assertNotIn("bridge_inbox_context", result.session_state)
        self.assertNotIn("broker_previews", result.session_state)
        self.assert_no_broker_writes(result)

    def test_review_binds_readonly_exact_ticket_and_account_without_overwriting_manual_preferences(self):
        result = self.app()
        result.multiselect(key="bridge_accounts").set_value(["synthetic-bal"]).run()
        self.import_draft(result)
        self.assert_readonly(result)
        self.assertEqual(result.session_state["bridge_accounts_memory"], ["synthetic-bal"])
        context = result.session_state["bridge_inbox_context"]
        self.assertEqual(context["account_key"], "synthetic-raj")
        self.assertEqual(context["account_selection_name"], "Raj Singh • 5474")
        self.assertEqual(context["draft"]["ticket_hash"], self.inbox.draft["ticket_hash"])
        self.assertEqual(context["draft"]["ticket"], self.inbox.draft["ticket"])
        self.assertEqual(context["draft"]["state"], "PREVIEWED")
        shown = "\n".join(str(item.value) for item in [*result.markdown, *result.caption])
        for expected in ("AAPL", "Raj Singh • 5474", "Buy 100 shares", "$180", "GTC 60"):
            self.assertIn(expected, shown)
        self.assertNotIn("bridge_incoming_ticket", result.session_state)
        self.assertNotIn("bridge_base_ticket", result.session_state)
        self.assertEqual(self.updates(), ["import", "previewed"])
        self.assertEqual(len(result.session_state["broker_previews"]), 1)
        self.assertEqual(result.session_state["broker_previews"][0][0], "synthetic-raj")
        self.assert_submit_unavailable(result)
        self.assert_no_broker_writes(result)

    def test_explicit_account_overrides_default_and_unknown_account_blocks_claim(self):
        self.inbox = FakeInbox(make_draft(requested_account="Baljinder"))
        result = self.import_draft(self.app())
        self.assert_readonly(result)
        self.assertEqual(result.session_state["bridge_inbox_context"]["account_key"], "synthetic-bal")
        self.assertEqual(result.session_state["broker_previews"][0][0], "synthetic-bal")
        self.assert_no_broker_writes(result)
        self.inbox = FakeInbox(make_draft(requested_account="Unknown"))
        result = self.app()
        self.import_draft(result)
        self.assertFalse(any(call[0] == "claim" for call in self.inbox.calls))
        self.assertNotIn("bridge_inbox_context", result.session_state)
        self.assertTrue(any("unavailable" in error.value for error in result.error))
        self.assert_no_broker_writes(result)

    def test_expired_final_or_disconnected_drafts_cannot_be_imported(self):
        for changes, state in [({"state": "UNKNOWN"}, {}), ({"state": "SUBMITTING"}, {}),
                               ({"state": "SUBMITTED"}, {}),
                               ({"created_at": time.time()-120, "expires_at": time.time()-60}, {}),
                               ({}, {"connected": False})]:
            self.inbox = FakeInbox(make_draft(**changes))
            result = self.app(**state)
            self.assertTrue(result.button(key="bridge_inbox_import_" + DRAFT_ID).disabled)
            self.assertFalse(any(call[0] == "claim" for call in self.inbox.calls))
            self.assert_no_broker_writes(result)

    def test_hidden_manual_widget_values_cannot_change_the_primary_mcp_review_or_retry_payload(self):
        result = self.import_draft(self.app())
        immutable = copy.deepcopy(result.session_state["bridge_inbox_context"]["draft"]["ticket"])
        for key, value in {"bridge_symbol": "SYN", "bridge_limit": 1.0, "bridge_stock_quantity": 9,
                           "bridge_accounts": ["synthetic-bal"], "bridge_base_ticket": {"symbol": "SYN"}}.items():
            result.session_state[key] = value
        result.run()
        self.assert_clean(result)
        self.assert_readonly(result)
        self.assertEqual(result.session_state["bridge_inbox_context"]["draft"]["ticket"], immutable)
        self.assertEqual(len(result.session_state["broker_previews"]), 1)
        result.button(key="bridge_preview").click().run()
        self.assert_clean(result)
        self.assertEqual(len(result.session_state["broker_previews"]), 2)
        account, payload = result.session_state["broker_previews"][-1]
        request = payload["PreviewOrderRequest"]["Order"][0]
        self.assertEqual(account, "synthetic-raj")
        self.assertEqual((request["limitPrice"], request["Instrument"][0]["quantity"],
                          request["Instrument"][0]["Product"]["symbol"]), (180, 100, "AAPL"))
        self.assert_submit_unavailable(result)
        self.assert_no_broker_writes(result)

    def test_only_accepted_broker_preview_acknowledges_exact_current_draft(self):
        result = self.import_draft(self.app())
        self.assert_clean(result)
        self.assertEqual(len(result.session_state["broker_previews"]), 1)
        self.assertEqual(result.session_state["broker_previews"][0][0], "synthetic-raj")
        self.assertEqual(self.updates(), ["import", "previewed"])
        self.assertTrue(result.session_state["bridge_preview_bundle"]["inbox_acknowledged"])
        self.assertEqual(result.session_state["bridge_inbox_context"]["draft"]["state"], "PREVIEWED")
        self.assert_submit_unavailable(result)
        result.run()
        result.session_state["bridge_inbox_polled"] = 0
        result.run()
        result.button(key="bridge_inbox_refresh").click().run()
        self.assertEqual(self.updates(), ["import", "previewed"])
        self.assertEqual(len(result.session_state["broker_previews"]), 1)
        self.assertNotIn("bridge_inbox_preview_request", result.session_state)
        self.assert_no_broker_writes(result)

    def test_rejected_broker_preview_and_research_ticket_never_acknowledge(self):
        result = self.import_draft(self.app(broker_reject=True))
        self.assert_clean(result)
        self.assertNotIn("bridge_preview_bundle", result.session_state)
        self.assertEqual(self.updates(), ["import"])
        self.assertEqual(len(result.session_state["broker_previews"]), 1)
        result.run()
        self.assertEqual(len(result.session_state["broker_previews"]), 1)
        self.assert_submit_unavailable(result)
        self.assert_no_broker_writes(result)
        self.inbox = FakeInbox(make_draft(research=True))
        result = self.import_draft(self.app())
        previews = [button for button in result.button if button.key == "bridge_preview"]
        self.assertTrue(not previews or previews[0].disabled)
        self.assert_readonly(result)
        self.assertTrue(result.session_state["bridge_inbox_context"]["draft"]["ticket"]["research_only"])
        self.assertFalse(result.session_state["bridge_inbox_context"]["preview_requested"])
        self.assertNotIn("bridge_inbox_preview_request", result.session_state)
        self.assert_submit_unavailable(result)
        self.assertNotIn("broker_previews", result.session_state)
        self.assertEqual(self.updates(), ["import"])
        self.assert_no_broker_writes(result)

    def test_apply_import_only_queues_an_explicit_preview_request_without_touching_manual_state(self):
        for requested in (True, False):
            with self.subTest(preview_requested=requested):
                value = make_draft(state="IMPORTED", revision=3)
                result = AppTest.from_string(APPLY_FIXTURE, default_timeout=30)
                result.session_state["bridge_inbox_pending"] = {"draft": value, "lease_token": "synthetic-lease",
                    "client_session_id": "synthetic-session", "preview_requested": requested}
                result.session_state["bridge_accounts"] = ["synthetic-bal"]
                result.session_state["bridge_accounts_memory"] = ["synthetic-bal"]
                result.session_state["bridge_preview_bundle"] = {"old": "accepted review"}
                result.run()
                self.assert_clean(result)
                self.assertEqual(result.session_state["bridge_inbox_context"]["draft"]["ticket"], value["ticket"])
                self.assertEqual(result.session_state["bridge_accounts_memory"], ["synthetic-bal"])
                self.assertEqual(result.session_state["bridge_accounts"], ["synthetic-bal"])
                self.assertNotIn("bridge_preview_bundle", result.session_state)
                self.assertNotIn("bridge_incoming_ticket", result.session_state)
                self.assertNotIn("bridge_base_ticket", result.session_state)
                if requested:
                    self.assertEqual(result.session_state["bridge_inbox_preview_request"], (DRAFT_ID, 3))
                else:
                    self.assertNotIn("bridge_inbox_preview_request", result.session_state)
                self.assertNotIn("broker_previews", result.session_state)
        self.assertFalse(self.inbox.calls)

    def test_wrong_draft_or_revision_preview_request_is_consumed_without_broker_preview(self):
        for request in (("t8_" + "b" * 64, 3), (DRAFT_ID, 2), "old-widget-event"):
            with self.subTest(request=request):
                self.inbox = FakeInbox()
                pending = {"draft": make_draft(state="IMPORTED", revision=3), "lease_token": "synthetic-lease",
                           "client_session_id": "synthetic-session", "preview_requested": False}
                result = self.app(bridge_inbox_pending=pending)
                self.assertNotIn("broker_previews", result.session_state)
                result.session_state["bridge_inbox_preview_request"] = request
                result.run()
                self.assert_clean(result)
                self.assertNotIn("bridge_inbox_preview_request", result.session_state)
                self.assertNotIn("broker_previews", result.session_state)
                self.assertFalse(self.updates())
                self.assert_submit_unavailable(result)
                self.assert_no_broker_writes(result)

    def test_missing_bound_account_blocks_review_without_falling_back_to_another_account(self):
        result = self.import_draft(self.app())
        self.assertIn("bridge_preview_bundle", result.session_state)
        result.session_state["etrade_accounts"] = [copy.deepcopy(ACCOUNTS[1])]
        result.run()
        self.assert_clean(result)
        self.assert_readonly(result)
        self.assertEqual(result.session_state["bridge_inbox_context"]["account_key"], "synthetic-raj")
        self.assertTrue(result.button(key="bridge_preview").disabled)
        self.assertNotIn("bridge_preview_bundle", result.session_state)
        self.assertEqual(len(result.session_state["broker_previews"]), 1)
        self.assert_submit_unavailable(result)
        self.assert_no_broker_writes(result)

    def test_draft_expiring_during_open_review_blocks_an_exact_queued_preview_and_submission(self):
        result = self.import_draft(self.app())
        self.assertIn("bridge_preview_bundle", result.session_state)
        context = copy.deepcopy(result.session_state["bridge_inbox_context"])
        context["draft"]["expires_at"] = time.time() - 1
        context["draft"]["expired"] = False
        result.session_state["bridge_inbox_context"] = context
        result.session_state["bridge_inbox_preview_request"] = (DRAFT_ID, context["draft"]["revision"])
        result.run()
        self.assert_clean(result)
        self.assertEqual(len(result.session_state["broker_previews"]), 1)
        self.assertNotIn("bridge_preview_bundle", result.session_state)
        self.assertFalse(any(button.key == "bridge_inbox_send" for button in result.button))
        self.assertTrue(any("This trade expired" in warning.value for warning in result.warning))
        self.assert_no_broker_writes(result)

    def test_readonly_options_show_each_exact_contract_and_preview_the_received_ratios(self):
        expiry = (date.today() + timedelta(days=45)).isoformat()
        raw = {"symbol": "SYN", "legs": [
            {"action": "BUY_OPEN", "quantity": 2, "expiration": expiry, "option_type": "CALL", "strike": 90},
            {"action": "SELL_OPEN", "quantity": 4, "expiration": expiry, "option_type": "CALL", "strike": 100},
            {"action": "BUY_OPEN", "quantity": 2, "expiration": expiry, "option_type": "CALL", "strike": 110}],
            "price_type": "NET_DEBIT", "limit_price": 1.25, "order_term": "GOOD_FOR_DAY"}
        self.inbox = FakeInbox(make_draft(ticket=raw))
        result = self.import_draft(self.app())
        self.assert_readonly(result)
        self.assertEqual(len(result.table), 1)
        shown = result.table[0].value.to_dict("records")
        self.assertEqual([(row["Action"], row["Contracts"], row["Expiration"], row["Type"], row["Strike"]) for row in shown],
                         [("Buy to open", 2, expiry, "CALL", "$90"), ("Sell to open", 4, expiry, "CALL", "$100"),
                          ("Buy to open", 2, expiry, "CALL", "$110")])
        account, payload = result.session_state["broker_previews"][0]
        self.assertEqual(account, "synthetic-raj")
        request = payload["PreviewOrderRequest"]["Order"][0]
        self.assertEqual([leg["orderedQuantity"] for leg in request["Instrument"]], [2, 4, 2])
        self.assertEqual((request["limitPrice"], request["priceType"], request["orderTerm"]), (1.25, "NET_DEBIT", "GOOD_FOR_DAY"))
        self.assert_no_broker_writes(result)

    def test_close_review_clears_preview_context_and_queued_request_before_any_retry(self):
        result = self.app()
        result.multiselect(key="bridge_accounts").set_value(["synthetic-bal"]).run()
        self.import_draft(result)
        context = result.session_state["bridge_inbox_context"]
        self.assertIn("bridge_preview_bundle", result.session_state)
        result.session_state["bridge_inbox_preview_request"] = (DRAFT_ID, context["draft"]["revision"])
        result.button(key="bridge_inbox_close_review").click().run()
        self.assert_clean(result)
        for key in ("bridge_inbox_context", "bridge_preview_bundle", "bridge_inbox_preview_request"):
            self.assertNotIn(key, result.session_state)
        self.assertEqual(len(result.session_state["broker_previews"]), 1)
        self.assertEqual(result.multiselect(key="bridge_accounts").value, ["synthetic-bal"])
        self.assert_no_broker_writes(result)

    def test_stale_wrong_fingerprint_account_or_consumed_preview_cannot_acknowledge(self):
        for change in ("stale", "fingerprint", "account", "ticket", "consumed"):
            self.inbox = FakeInbox()
            value = self.inbox.draft["ticket"]
            context = {"draft": copy.deepcopy(self.inbox.draft), "account_key": "synthetic-raj", "account_selection_name": "Raj Singh • 5474",
                       "client_session_id": "synthetic-session", "lease_token": "synthetic-lease", "consumed": change == "consumed"}
            bundle = {"fingerprint": ticket_fingerprint(value, ["synthetic-raj"], "synthetic-connection"), "previewed_at": time.time()}
            selected = ["synthetic-raj"]
            shown = copy.deepcopy(value)
            if change == "stale":
                bundle["previewed_at"] = time.time() - 121
            elif change == "fingerprint":
                bundle["fingerprint"] = "wrong-connection"
            elif change == "account":
                selected = ["synthetic-bal"]
            elif change == "ticket":
                shown["limit_price"] = 179
            result = AppTest.from_string(ACK_FIXTURE, default_timeout=30)
            for key, item in {"ticket": shown, "selected": selected, "connection": "synthetic-connection", "bridge_inbox_context": context, "bridge_preview_bundle": bundle}.items():
                result.session_state[key] = item
            result.run()
            self.assert_clean(result)
            self.assertFalse(self.inbox.calls, change)


if __name__ == "__main__":
    unittest.main()
