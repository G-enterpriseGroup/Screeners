"""Exact scanner draft handoffs; no live broker requests or submissions."""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from streamlit.testing.v1 import AppTest

from src import bull_debit_ui, earnings_calendar_ui, pop_lab_ui
from src import protective_puts_portfolio_ui, reverse_iron_condor_ui
from src import vertical_options_ui, verti_phone_ui
from src.bridge_tickets import build_bridge_preview_payload, normalize_ticket, ticket_risk


EXPIRY = date.today() + timedelta(days=45)


class BridgeScannerHandoffTests(TestCase):
    def vertical(self, kind="CALL"):
        return {"id": "exact-spread", "symbol": "SPY", "expiry": EXPIRY,
                "call_put": kind, "buy_strike": 100 if kind == "CALL" else 105,
                "sell_strike": 105 if kind == "CALL" else 100,
                "debit": 1.0, "orderable": True}

    def test_desktop_and_phone_retain_exact_contracts_quantity_and_duration(self):
        for owner in (vertical_options_ui, verti_phone_ui):
            for kind in ("CALL", "PUT"):
                with self.subTest(owner=owner.__name__, kind=kind):
                    candidate = self.vertical(kind)
                    ticket = normalize_ticket(owner._bridge_ticket(candidate, {"source": "PUBLIC"}, 3, "GOOD_UNTIL_CANCEL"))
                    self.assertEqual(ticket["source_status"], "PUBLIC")
                    self.assertEqual(ticket["order_term"], "GOOD_UNTIL_CANCEL")
                    self.assertEqual([(leg["action"], leg["strike"], leg["quantity"], leg["option_type"])
                                      for leg in ticket["legs"]],
                                     [("BUY_OPEN", candidate["buy_strike"], 3, kind),
                                      ("SELL_OPEN", candidate["sell_strike"], 3, kind)])
                    self.assertEqual(ticket_risk(ticket)["max_loss"], 300)
                    self.assertEqual(ticket_risk(ticket)["max_profit"], 1200)

    def test_disconnected_handoffs_use_matching_ticket_preferences_without_broker_calls(self):
        for owner, prefix, policy in (
            (vertical_options_ui, "vo", vertical_options_ui.VERTICAL_PRICING_POLICY),
            (verti_phone_ui, "vp", verti_phone_ui.VERTICAL_PRICING_POLICY),
            (reverse_iron_condor_ui, "ric", reverse_iron_condor_ui.RIC_PRICING_POLICY),
        ):
            with self.subTest(owner=owner.__name__):
                candidate = self.vertical()
                candidate.update(put_buy_strike=95, put_sell_strike=90)
                view = MagicMock()
                view.session_state = {f"_{prefix}_order_candidate": candidate["id"],
                                      f"{prefix}_qty": 3, f"{prefix}_duration": "GOOD_UNTIL_CANCEL"}
                broker = MagicMock()
                with patch.object(owner, "st", view), patch("src.bridge_tickets.render_send_to_bridge") as send:
                    owner._render_selected_order(broker, MagicMock(), candidate,
                                                 {"source": "PUBLIC", "pricing_policy": policy}, False)
                draft = normalize_ticket(send.call_args.args[0])
                self.assertEqual({leg["quantity"] for leg in draft["legs"]}, {3})
                self.assertEqual(draft["order_term"], "GOOD_UNTIL_CANCEL")
                self.assertEqual(broker.mock_calls, [])

    def test_unquoted_row_does_not_construct_a_trade(self):
        candidate = self.vertical()
        candidate.update(orderable=False, debit=None)
        view = MagicMock()
        view.session_state = {}
        with patch.object(vertical_options_ui, "st", view), patch("src.bridge_tickets.render_send_to_bridge") as send:
            vertical_options_ui._render_selected_order(None, MagicMock(), candidate,
                {"source": "PUBLIC", "pricing_policy": vertical_options_ui.VERTICAL_PRICING_POLICY}, False)
        send.assert_not_called()

    def test_ric_transfers_all_four_legs_as_one_ticket(self):
        candidate = self.vertical()
        candidate.update(put_sell_strike=90, put_buy_strike=95, buy_strike=105, sell_strike=110)
        ticket = normalize_ticket(reverse_iron_condor_ui._bridge_ticket(candidate, {"source": "E*TRADE"}, 2))
        self.assertEqual([(leg["action"], leg["option_type"], leg["strike"]) for leg in ticket["legs"]],
                         [("SELL_OPEN", "PUT", 90), ("BUY_OPEN", "PUT", 95),
                          ("BUY_OPEN", "CALL", 105), ("SELL_OPEN", "CALL", 110)])
        payload = build_bridge_preview_payload(ticket)
        self.assertEqual(len(payload["PreviewOrderRequest"]["Order"][0]["Instrument"]), 4)
        self.assertEqual(ticket_risk(ticket)["max_loss"], 200)
        self.assertEqual(ticket_risk(ticket)["max_profit"], 800)

    def pop_candidate(self):
        return SimpleNamespace(symbol="XSP", quotes=[SimpleNamespace(root_symbol="XSP", research_only=False)],
            research_only=False, analysis=SimpleNamespace(entry_debit=-.50),
            legs=[SimpleNamespace(action="SELL", kind="PUT", strike=100, expiration=EXPIRY, quantity=1),
                  SimpleNamespace(action="BUY", kind="PUT", strike=95, expiration=EXPIRY, quantity=2)])

    def test_pop_retains_credit_and_ratio_quantities(self):
        ticket = normalize_ticket(pop_lab_ui._bridge_ticket(self.pop_candidate(), 3))
        self.assertEqual(ticket["price_type"], "NET_CREDIT")
        self.assertEqual(ticket["limit_price"], .50)
        self.assertEqual([leg["quantity"] for leg in ticket["legs"]], [3, 6])

    def test_pop_research_and_recorded_sources_remain_preview_blocked(self):
        for recorded, research in ((True, False), (False, True)):
            candidate = self.pop_candidate()
            candidate.research_only = research
            ticket = normalize_ticket(pop_lab_ui._bridge_ticket(candidate, recorded=recorded))
            self.assertTrue(ticket["research_only"])
            with self.assertRaisesRegex(ValueError, "Research-only"):
                build_bridge_preview_payload(ticket)

    def test_pop_single_leg_uses_limit(self):
        candidate = self.pop_candidate()
        candidate.legs = candidate.legs[1:]
        candidate.analysis.entry_debit = 1.5
        self.assertEqual(normalize_ticket(pop_lab_ui._bridge_ticket(candidate))["price_type"], "LIMIT")

    def test_pop_ui_handoff_uses_the_selected_preview_quantity(self):
        checks = SimpleNamespace(pop=.86, pop_disagreement_pp=0, samples=100, consistent_at_99_percent=True)
        with patch.object(pop_lab_ui, "_show_chart"), patch.object(pop_lab_ui, "_verified_gex", return_value="UNVERIFIED"), \
             patch.object(pop_lab_ui, "_selected_checks", return_value=checks), patch.object(pop_lab_ui, "_preview") as preview, \
             patch("src.bridge_tickets.render_send_to_bridge") as send:
            app = AppTest.from_string(
                "from src.pop_lab_ui import _show_results, _clean_state\n"
                "from tests.test_pop_lab_ui import _render_fixture\n"
                "candidate,batch=_render_fixture()\n"
                "state=_clean_state({'settings':{'filter_policy_version':2,'min_pop':60,'min_rr':0,'assignment_free':False,'cash_only':False,'max_risk_enabled':False,'max_contracts':5}})\n"
                "_show_results(None,state,[batch],None)\n"
            ).run(timeout=30)
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
            next(control for control in app.number_input if control.label == "CONTRACTS FOR PREVIEW").set_value(3).run(timeout=30)
            self.assertFalse(app.exception, [repr(x) for x in app.exception])
        self.assertEqual(preview.call_args.args[2], 3)
        self.assertEqual({leg["quantity"] for leg in send.call_args.args[0]["legs"]}, {3})

    def test_calendar_retains_different_expirations_and_closing_actions(self):
        far = EXPIRY + timedelta(days=14)
        candidate = {"symbol": "SPY", "spread_mid": 1.25,
                     "legs": [{"root": "SPY", "action": "SELL_OPEN", "call_put": "CALL", "strike": 100, "expiry": EXPIRY},
                              {"root": "SPY", "action": "BUY_OPEN", "call_put": "CALL", "strike": 100, "expiry": far}]}
        ticket = normalize_ticket(earnings_calendar_ui._bridge_ticket(candidate, 2, 1.10, closing=True))
        self.assertEqual(ticket["price_type"], "NET_CREDIT")
        self.assertEqual(ticket["limit_price"], 1.10)
        self.assertEqual([(leg["action"], leg["expiration"]) for leg in ticket["legs"]],
                         [("BUY_CLOSE", EXPIRY.isoformat()), ("SELL_CLOSE", far.isoformat())])
        self.assertIsNone(ticket_risk(ticket)["max_loss"])

    def test_new_calendar_does_not_inherit_previous_close_action_or_quantity(self):
        far = EXPIRY + timedelta(days=14)
        candidate = {"symbol": "SPY", "spread_mid": 1.25,
                     "legs": [{"osi": "near", "action": "SELL_OPEN", "call_put": "CALL", "strike": 100, "expiry": EXPIRY},
                              {"osi": "far", "action": "BUY_OPEN", "call_put": "CALL", "strike": 100, "expiry": far}]}
        view = MagicMock()
        view.session_state = {"_ec_order_seed": "previous-trade", "ec_quantity": 9,
                              "ec_limit": 7.50, "ec_order_action": "Close matching calendar"}
        with patch.object(earnings_calendar_ui, "st", view), patch("src.bridge_tickets.render_send_to_bridge") as send:
            earnings_calendar_ui._orders(None, MagicMock(), candidate, {}, False, "", False)
        ticket = normalize_ticket(send.call_args.args[0])
        self.assertEqual(ticket["price_type"], "NET_DEBIT")
        self.assertEqual(ticket["limit_price"], 1.25)
        self.assertEqual([leg["quantity"] for leg in ticket["legs"]], [1, 1])
        self.assertEqual([leg["action"] for leg in ticket["legs"]], ["SELL_OPEN", "BUY_OPEN"])

    def test_protective_put_retains_ask_and_selected_contract_quantity(self):
        row = {"Proxy": "QQQ", "Expiration": EXPIRY.strftime("%m-%d-%y"),
               "Strike": 450.0, "Contracts": 4, "Ask": 1.20}
        ticket = normalize_ticket(protective_puts_portfolio_ui._bridge_ticket(row))
        self.assertEqual(ticket["price_type"], "LIMIT")
        self.assertEqual(ticket["legs"][0]["quantity"], 4)
        self.assertEqual(ticket["legs"][0]["option_type"], "PUT")
        self.assertEqual(ticket_risk(ticket)["max_loss"], 480)

    def test_bull_winner_transfers_natural_debit_without_ranking_changes(self):
        winner = {"Expiration": EXPIRY.isoformat(), "Buy Call": 100, "Sell Call": 105, "Natural Debit": 1.25}
        ticket = normalize_ticket(bull_debit_ui._bridge_ticket("SPY", winner))
        self.assertEqual(ticket["limit_price"], 1.25)
        self.assertEqual(ticket["order_term"], "GOOD_UNTIL_CANCEL")
        self.assertEqual(ticket_risk(ticket)["max_loss"], 125)
