import copy
import json
import math
import unittest
from unittest.mock import patch

from src.bridge_tickets import (
    build_bridge_preview_payload,
    normalize_ticket,
    parse_ticket,
    queue_bridge_ticket,
    ticket_fingerprint,
    ticket_risk,
)


def vertical(**updates):
    value = {
        "symbol": "AAPL",
        "legs": [
            {"security_type": "OPTN", "action": "BUY_OPEN", "quantity": 2, "expiration": "2099-01-15", "option_type": "CALL", "strike": 200},
            {"security_type": "OPTN", "action": "SELL_OPEN", "quantity": 2, "expiration": "2099-01-15", "option_type": "CALL", "strike": 210},
        ],
        "limit_price": 3.5,
        "price_type": "NET_DEBIT",
    }
    value.update(updates)
    return value


class BridgeTicketTests(unittest.TestCase):
    def test_stock_quick_paste_defaults_gtc_and_never_builds_place_request(self):
        ticket = parse_ticket("BUY 100 AAPL @ 180")
        payload = build_bridge_preview_payload(ticket, "BR123")
        request = payload["PreviewOrderRequest"]
        order = request["Order"][0]
        self.assertEqual(request["orderType"], "EQ")
        self.assertEqual(order["orderTerm"], "GOOD_UNTIL_CANCEL")
        self.assertEqual(order["Instrument"][0]["quantity"], 100)
        self.assertEqual(order["limitPrice"], 180)
        self.assertNotIn("PlaceOrderRequest", payload)

    def test_multileg_text_preserves_every_contract_and_day(self):
        ticket = parse_ticket("BUY_OPEN 2 AAPL 2099-01-15 CALL 200\nSELL_OPEN 2 AAPL 2099-01-15 CALL 210\nNET_DEBIT 3.50 DAY")
        order = build_bridge_preview_payload(ticket)["PreviewOrderRequest"]["Order"][0]
        self.assertEqual(order["orderTerm"], "GOOD_FOR_DAY")
        self.assertEqual(order["priceType"], "NET_DEBIT")
        self.assertEqual([leg["Product"]["strikePrice"] for leg in order["Instrument"]], [200, 210])
        self.assertEqual([leg["quantity"] for leg in order["Instrument"]], [2, 2])

    def test_json_parse_and_normalization_do_not_mutate_scanner_data(self):
        original = vertical(research_only=True, source_status="CLOSING SNAPSHOT // NOT LIVE")
        before = copy.deepcopy(original)
        ticket = parse_ticket(json.dumps(original))
        self.assertEqual(original, before)
        self.assertTrue(ticket["research_only"])
        self.assertEqual(ticket["source_status"], original["source_status"])
        with self.assertRaisesRegex(ValueError, "Research-only"):
            build_bridge_preview_payload(ticket)

    def test_rejects_fractional_nonfinite_boolean_and_out_of_range_quantities(self):
        for quantity in [0, -1, 1.5, float("nan"), float("inf"), True, 10001, "1.2"]:
            with self.subTest(quantity=quantity), self.assertRaises(ValueError):
                value = vertical()
                value["legs"][0]["quantity"] = quantity
                normalize_ticket(value)

    def test_rejects_unsafe_prices_strikes_and_unsupported_pricing(self):
        for price in [0, -1, float("nan"), float("inf"), True, None]:
            with self.subTest(price=price), self.assertRaises(ValueError):
                normalize_ticket(vertical(limit_price=price))
        with self.assertRaises(ValueError):
            normalize_ticket(vertical(price_type="MARKET"))
        value = vertical()
        value["legs"][0]["strike"] = float("inf")
        with self.assertRaises(ValueError):
            normalize_ticket(value)

    def test_net_even_is_exact_zero_native_spread(self):
        payload = build_bridge_preview_payload(vertical(price_type="NET_EVEN", limit_price=0))
        order = payload["PreviewOrderRequest"]["Order"][0]
        self.assertEqual((order["priceType"], order["limitPrice"]), ("NET_EVEN", 0))
        with self.assertRaises(ValueError):
            normalize_ticket(vertical(price_type="NET_EVEN", limit_price=0.1))

    def test_preview_never_silently_rounds_requested_price_precision(self):
        with self.assertRaisesRegex(ValueError, "four decimal"):
            normalize_ticket(vertical(limit_price=1.23456))
        ticket = normalize_ticket(vertical(limit_price=.7000000000000001))
        self.assertEqual(ticket["limit_price"], .7)

    def test_rejects_mixed_underlyings_duplicate_contracts_and_mixed_securities(self):
        value = vertical()
        value["legs"][1]["symbol"] = "MSFT"
        with self.assertRaisesRegex(ValueError, "underlying"):
            normalize_ticket(value)
        value = vertical()
        value["legs"][1]["strike"] = 200
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            normalize_ticket(value)
        value = vertical()
        value["legs"][1] = {"security_type": "EQ", "action": "BUY", "quantity": 100}
        with self.assertRaisesRegex(ValueError, "Mixed"):
            normalize_ticket(value)

    def test_invalid_and_expired_dates_do_not_reach_broker_payload(self):
        value = vertical()
        value["legs"][0]["expiration"] = "2099-02-31"
        with self.assertRaises(ValueError):
            normalize_ticket(value)
        value["legs"][0]["expiration"] = "2000-01-01"
        with self.assertRaisesRegex(ValueError, "passed"):
            build_bridge_preview_payload(value)

    def test_quick_paste_rejects_extra_or_ambiguous_lines(self):
        for value in ["", "BUY 1.5 AAPL @ 10", "BUY 100 AAPL @ 180\nSELL 100 MSFT @ 200", "BUY_OPEN 1 AAPL 2099-01-15 CALL 200", "BUY_OPEN 1 AAPL 2099-01-15 CALL 200\nLIMIT 2\nLIMIT 3", '{"symbol":']:
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_ticket(value)

    def test_review_fingerprint_binds_exact_terms_account_and_connection(self):
        base = ticket_fingerprint(vertical(), "account-a", "connection-1")
        self.assertEqual(base, ticket_fingerprint(normalize_ticket(vertical()), "account-a", "connection-1"))
        self.assertNotEqual(base, ticket_fingerprint(vertical(limit_price=3.6), "account-a", "connection-1"))
        self.assertNotEqual(base, ticket_fingerprint(vertical(), "account-b", "connection-1"))
        self.assertNotEqual(base, ticket_fingerprint(vertical(), "account-a", "connection-2"))
        self.assertNotEqual(base, ticket_fingerprint(vertical(order_term="DAY"), "account-a", "connection-1"))

    def test_debit_vertical_risk_uses_total_contracts(self):
        risk = ticket_risk(vertical())
        self.assertEqual(risk["debit_credit"], "DEBIT")
        self.assertEqual(risk["amount"], 700)
        self.assertEqual(risk["max_loss"], 700)
        self.assertEqual(risk["max_profit"], 1300)
        self.assertTrue(any("assigned" in item for item in risk["warnings"]))

    def test_credit_vertical_risk(self):
        value = vertical(price_type="NET_CREDIT", limit_price=2)
        value["legs"][0]["action"] = "SELL_OPEN"
        value["legs"][1]["action"] = "BUY_OPEN"
        risk = ticket_risk(value)
        self.assertEqual((risk["max_profit"], risk["max_loss"], risk["cash_flow"]), (400, 1600, 400))

    def test_ratio_spread_reports_unbounded_tail_and_correct_order_units(self):
        value = vertical()
        value["legs"][1]["quantity"] = 4
        risk = ticket_risk(value)
        self.assertEqual(risk["amount"], 700)
        self.assertTrue(math.isinf(risk["max_loss"]))

    def test_calendar_and_closing_risk_remain_unavailable(self):
        value = vertical()
        value["legs"][1]["expiration"] = "2099-02-20"
        risk = ticket_risk(value)
        self.assertIsNone(risk["max_loss"])
        self.assertIsNone(risk["max_profit"])
        value = vertical()
        value["legs"][0]["action"] = "BUY_CLOSE"
        self.assertIsNone(ticket_risk(value)["max_loss"])

    def test_stock_closing_does_not_invent_cost_basis(self):
        risk = ticket_risk(parse_ticket("SELL 100 AAPL @ 180"))
        self.assertEqual(risk["amount"], 18000)
        self.assertIsNone(risk["max_loss"])
        self.assertIsNone(risk["max_profit"])

    def test_scanner_handoff_only_queues_and_requests_app_navigation(self):
        import sys
        from types import SimpleNamespace

        state = {}
        calls = []
        fake = SimpleNamespace(session_state=state, rerun=lambda **kwargs: calls.append(kwargs))
        with patch.dict(sys.modules, {"streamlit": fake}):
            queue_bridge_ticket(vertical(research_only=True), "P.O.P Lab")
        self.assertEqual(state["_terminal_requested_tab"], "BRIDGE")
        self.assertEqual(state["bridge_incoming_ticket"]["source"], "P.O.P Lab")
        self.assertTrue(state["bridge_incoming_ticket"]["ticket"]["research_only"])
        self.assertEqual(calls, [{"scope": "app"}])


if __name__ == "__main__":
    unittest.main()
