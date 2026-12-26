"""Native Bridge integration with synthetic broker responses and zero trades."""

from __future__ import annotations

import copy
import time
import unittest
from unittest.mock import Mock, patch

from streamlit.testing.v1 import AppTest

from src import bridge_ui as ui
from src.bridge_tickets import parse_ticket
from src.etrade_client import ETradeClient


FIXTURE = '''
import streamlit as st
from src.bridge_ui import render_bridge
class Client:
    is_offline = False
    def list_accounts(self):
        st.session_state['inventory_reads'] = st.session_state.get('inventory_reads',0)+1
        return [dict(accountIdKey='synthetic-a', accountId='00005474', accountDesc='Synthetic A', accountStatus='ACTIVE'),
                dict(accountIdKey='synthetic-b', accountId='00001234', accountDesc='Synthetic B', accountStatus='ACTIVE')]
    def preview_order(self, account, payload):
        st.session_state.setdefault('previews', []).append((account,payload))
        if st.session_state.get('reject_account') == account:
            return {'PreviewOrderResponse': {'Message': [{'type':'ERROR','description':'Synthetic rejection'}]}}
        return {'PreviewOrderResponse': {'PreviewIds':[{'previewId':12345}], 'totalOrderValue':18000,
                'estimatedCommission':1.25,'estimatedFees':0.04,
                'Message':[{'type':'WARNING','description':'Synthetic broker warning'}]}}
    def list_orders(self, account, status=None, count=100, marker=None):
        st.session_state.setdefault('order_reads', []).append((account,status,marker))
        if st.session_state.get('orders_fail'):
            raise ValueError('Synthetic broker unavailable')
        return {'OrdersResponse': {'marker':'page-2' if marker is None else '',
            'Order':[{'orderId':7 if marker is None else 8,'OrderDetail':[{'status':'OPEN', 'limitPrice':180,
            'priceType':'LIMIT','Instrument':[{'Product':{'symbol':'AAPL','securityType':'EQ'},
            'orderAction':'BUY','orderedQuantity':100,'filledQuantity':0}]}]}]}}
    def place_order(self,*args,**kwargs):
        raise AssertionError('Bridge must never place an order')
    def cancel_order(self,*args,**kwargs):
        raise AssertionError('Bridge must never cancel an order')
render_bridge(Client() if st.session_state.get('connected',True) else None,
    lambda:None, connection_id=st.session_state.get('connection','synthetic-connection'),
    expires_at=st.session_state.get('expires_at'))
'''


def app(connected=True):
    result = AppTest.from_string(FIXTURE, default_timeout=30)
    result.session_state["connected"] = connected
    return result.run()


def load_stock(result):
    result.text_area(key="bridge_quick_paste").set_value("BUY 100 AAPL @ 180").run()
    result.button(key="bridge_load").click().run()
    return result


class BridgeUITests(unittest.TestCase):
    def assert_clean(self, result):
        self.assertFalse(result.exception, [error.message for error in result.exception])

    def test_disconnected_can_import_without_any_broker_reads(self):
        result = load_stock(app(False))
        self.assert_clean(result)
        self.assertTrue(result.button(key="bridge_preview").disabled)
        self.assertEqual(result.session_state["bridge_base_ticket"]["symbol"], "AAPL")
        self.assertNotIn("previews", result.session_state)
        self.assertNotIn("order_reads", result.session_state)

    def test_connect_after_disconnected_defaults_to_5474(self):
        result = app(False)
        result.session_state["connected"] = True
        result.run()
        self.assert_clean(result)
        self.assertEqual(result.multiselect(key="bridge_accounts").value, ["synthetic-a"])

    def test_account_selection_and_empty_selection_survive_reruns(self):
        result = app()
        picker = result.multiselect(key="bridge_accounts")
        self.assertEqual(picker.value, ["synthetic-a"])
        picker.set_value(["synthetic-b"]).run()
        result.run()
        self.assertEqual(result.multiselect(key="bridge_accounts").value, ["synthetic-b"])
        result.multiselect(key="bridge_accounts").set_value([]).run()
        result.run()
        self.assertEqual(result.multiselect(key="bridge_accounts").value, [])
        self.assert_clean(result)

    def test_stock_preview_has_fees_warnings_and_never_places(self):
        result = load_stock(app())
        result.button(key="bridge_preview").click().run()
        self.assert_clean(result)
        self.assertEqual(len(result.session_state["previews"]), 1)
        account, payload = result.session_state["previews"][0]
        self.assertEqual(account, "synthetic-a")
        self.assertIn("PreviewOrderRequest", payload)
        self.assertEqual(payload["PreviewOrderRequest"]["Order"][0]["orderTerm"], "GOOD_UNTIL_CANCEL")
        self.assertIn("$1.25", [metric.value for metric in result.metric])
        self.assertIn("$0.04", [metric.value for metric in result.metric])
        self.assertTrue(any("Synthetic broker warning" in warning.value for warning in result.warning))
        self.assertFalse(any("PLACE" in button.label or "SUBMIT" in button.label for button in result.button))

    def test_ticket_account_connection_and_time_invalidate_preview(self):
        result = load_stock(app())
        for change in ("limit", "account", "connection", "time", "disconnect"):
            result.button(key="bridge_preview").click().run()
            self.assertIn("bridge_preview_bundle", result.session_state)
            if change == "limit":
                result.number_input(key="bridge_limit").set_value(179.0).run()
            elif change == "account":
                result.multiselect(key="bridge_accounts").set_value(["synthetic-b"]).run()
            elif change == "connection":
                result.session_state["connection"] = "replacement-connection"
                result.run()
            elif change == "time":
                bundle = copy.deepcopy(result.session_state["bridge_preview_bundle"])
                bundle["previewed_at"] = time.time() - ui.PREVIEW_MAX_AGE - 1
                result.session_state["bridge_preview_bundle"] = bundle
                result.run()
            else:
                result.session_state["connected"] = False
                result.run()
            self.assertNotIn("bridge_preview_bundle", result.session_state)
            self.assert_clean(result)

    def test_incoming_options_keep_all_legs_and_research_guard(self):
        result = app()
        ticket = parse_ticket("BUY_OPEN 2 AAPL 2027-01-15 CALL 200\nSELL_OPEN 2 AAPL 2027-01-15 CALL 210\nNET_DEBIT 3.50 GTC")
        ticket["research_only"] = True
        result.session_state["bridge_incoming_ticket"] = {"ticket": ticket, "source": "Synthetic research"}
        result.run()
        self.assert_clean(result)
        self.assertEqual(result.selectbox(key="bridge_kind").value, "OPTIONS")
        self.assertEqual(len(result.session_state["bridge_base_ticket"]["legs"]), 2)
        self.assertTrue(result.button(key="bridge_preview").disabled)
        result.number_input(key="bridge_limit").set_value(3.25).run()
        self.assertTrue(result.button(key="bridge_preview").disabled)
        self.assertNotIn("previews", result.session_state)

    def test_orders_are_cached_refreshable_and_pageable(self):
        result = app()
        self.assertEqual(len(result.session_state["order_reads"]), 1)
        result.run()
        self.assertEqual(len(result.session_state["order_reads"]), 1)
        result.button(key="bridge_more_synthetic-a_OPEN").click().run()
        self.assertEqual(result.session_state["order_reads"][-1][2], "page-2")
        snapshot = next(iter(result.session_state["bridge_order_pages"].values()))
        self.assertEqual([order["orderId"] for order in snapshot["orders"]], [7, 8])
        result.button(key="bridge_orders_refresh").click().run()
        self.assertEqual(len(result.session_state["order_reads"]), 3)
        self.assert_clean(result)

    def test_broker_failure_retains_order_snapshot_with_visible_error(self):
        result = app()
        snapshot = copy.deepcopy(result.session_state["bridge_order_pages"])
        result.session_state["orders_fail"] = True
        result.button(key="bridge_orders_refresh").click().run()
        self.assertEqual(snapshot, result.session_state["bridge_order_pages"])
        self.assertTrue(any("Orders refresh failed" in error.value for error in result.error))
        self.assert_clean(result)

    def test_all_accounts_must_accept_before_retaining_review(self):
        result = load_stock(app())
        result.multiselect(key="bridge_accounts").set_value(["synthetic-a", "synthetic-b"]).run()
        result.session_state["reject_account"] = "synthetic-b"
        result.button(key="bridge_preview").click().run()
        self.assertNotIn("bridge_preview_bundle", result.session_state)
        self.assertEqual(len(result.session_state["previews"]), 2)
        self.assert_clean(result)

    def test_session_draft_save_restore_performs_no_preview(self):
        result = load_stock(app(False))
        result.button(key="bridge_save_draft").click().run()
        result.button(key="bridge_new").click().run()
        result.button(key="bridge_load_draft_0").click().run()
        self.assert_clean(result)
        self.assertEqual(result.text_input(key="bridge_symbol").value, "AAPL")
        self.assertNotIn("previews", result.session_state)

    def test_expired_connection_blocks_broker_reads_and_preview(self):
        result = AppTest.from_string(FIXTURE, default_timeout=30)
        result.session_state["expires_at"] = time.time() - 1
        result.run()
        load_stock(result)
        self.assertTrue(result.button(key="bridge_preview").disabled)
        self.assertNotIn("order_reads", result.session_state)
        self.assert_clean(result)

    def test_page_parser_reads_next_marker_without_following_url(self):
        orders, marker = ui._order_page({"OrdersResponse": {"Order": [], "next": "https://example.invalid/orders?marker=opaque%2Bpage"}})
        self.assertEqual((orders, marker), ([], "opaque+page"))

    def test_instrument_charges_are_never_reported_as_ticket_totals(self):
        summary = ui._preview_summary({"PreviewOrderResponse": {"PreviewIds": [{"previewId": 1}], "Order": [{
            "Instrument": [{"estimatedCommission": .65, "estimatedFees": .01},
                           {"estimatedCommission": .65, "estimatedFees": .01}]}]}})
        self.assertIsNone(summary["estimated_commission"])
        self.assertIsNone(summary["estimated_fees"])
        summary = ui._preview_summary({"PreviewOrderResponse": {"Order": [{
            "estimatedCommission": 1.3, "estimatedFees": .02, "estimatedTotalAmount": 500,
            "Messages": {"Message": [{"type": "ERROR", "description": "Rejected"}]}}]}})
        self.assertEqual(summary["estimated_commission"], 1.3)
        self.assertEqual(summary["estimated_fees"], .02)
        self.assertEqual(summary["total_order_value"], 500)
        self.assertTrue(summary["has_error"])

    def test_order_transport_passes_marker_without_changing_other_callers(self):
        client = object.__new__(ETradeClient)
        client._get = Mock(return_value={})
        client.list_orders("test-account", status="OPEN", marker="opaque-page")
        self.assertEqual(client._get.call_args.args[1], {"count": 100, "status": "OPEN", "marker": "opaque-page"})
        client.list_orders("test-account")
        self.assertNotIn("marker", client._get.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
