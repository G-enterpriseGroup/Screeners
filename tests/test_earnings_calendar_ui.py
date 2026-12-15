"""Earnings Calendars UI regressions with synthetic Sheets, quotes and orders."""
from __future__ import annotations

import copy
import json
from contextlib import ExitStack
from datetime import date, datetime, timedelta
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
from streamlit.testing.v1 import AppTest

from src import earnings_calendar_ui as ui
from src.earnings_calendar import build_calendar, normalize_chain


TODAY = datetime.now(ui._ET).date()
EVENT = TODAY + timedelta(days=14)
NEAR = EVENT + timedelta(days=3)
FAR = NEAR + timedelta(days=7)
ACCOUNTS = [
    {"accountIdKey": "synthetic-one", "accountId": "00005474", "accountName": "Synthetic one"},
    {"accountIdKey": "synthetic-two", "accountId": "00009999", "accountName": "Synthetic two"},
]


def _snapshot():
    history = [
        {"strategy": "call calendar", "pl": .25, "tickers": ["AAPL"], "exit_date": "2026-10-20", "original_trade": "AAPL call calendar"},
        {"strategy": "call calendar", "pl": -.10, "tickers": ["AAPL"], "exit_date": "2026-07-20", "original_trade": "AAPL call calendar"},
        {"strategy": "call calendar", "pl": None, "pl_raw": "-7.7%%", "tickers": ["AAPL"], "exit_date": "2026-04-20", "original_trade": "AAPL call calendar"},
        {"strategy": "put calendar", "pl": .10, "tickers": ["MSFT"], "exit_date": "2026-01-20", "original_trade": "MSFT put calendar"},
    ]
    earnings = [{"ticker": "AAPL", "company": "Synthetic Apple", "earnings_date": EVENT.isoformat(),
                 "status": "DATE_AVAILABLE", "original_status": "DATE_AVAILABLE", "source": "Synthetic provider",
                 "last_pulled": "2026-12-15 10:00 ET", "timing": "Unknown"}]
    return {"history": history, "earnings": earnings, "tickers": ["AAPL", "MSFT"],
            "fetched_at": time.time(), "stale": False, "errors": []}


def _payload(expiry, *, invalid=False, stamp=None, symbol="AAPL"):
    pairs = []
    for strike in [95, 100, 105]:
        pair = {}
        for side in ["CALL", "PUT"]:
            bid = 5.0 if expiry == NEAR else 6.0
            pair[side.title()] = {
                "strikePrice": strike, "bid": bid, "ask": bid - .1 if invalid else bid + .2,
                "osiKey": f"{symbol}{expiry:%y%m%d}{side[0]}{strike * 1000:08d}",
                "optionRootSymbol": symbol, "optionCategory": "STANDARD", "adjustedFlag": False,
                "volume": 100, "openInterest": 500, "bidSize": 10, "askSize": 10,
                "quoteType": "REALTIME", "timeStamp": time.time() if stamp is None else stamp,
                "OptionGreeks": {"delta": .50 if side == "CALL" else -.50, "gamma": .01,
                                 "theta": -.1 if expiry == NEAR else -.08,
                                 "vega": .2 if expiry == NEAR else .25, "rho": .01, "iv": .35},
            }
        pairs.append(pair)
    return {"OptionChainResponse": {"OptionPair": pairs, "SelectedED": {"year": expiry.year, "month": expiry.month, "day": expiry.day}}}


def _candidate():
    return build_calendar(symbol="AAPL", spot=100, short_expiry=NEAR, long_expiry=FAR, earnings_date=EVENT,
                          near_rows=normalize_chain(_payload(NEAR), NEAR, "AAPL"),
                          far_rows=normalize_chain(_payload(FAR), FAR, "AAPL"), call_strike=100, today=TODAY)


class Broker:
    def __init__(self):
        self.previews = []
        self.orders = []
        self.reject_account = None
        self.fail_place_account = None
        self.invalid_quotes = False
        self.inventory = None
        self.portfolio_reads = []
        self.market_reads = []
        self.fail_market = False

    def list_accounts(self):
        return copy.deepcopy(ACCOUNTS)

    def get_quote(self, symbol):
        self.market_reads.append(("quote", symbol))
        if self.fail_market:
            raise ConnectionError("Synthetic market refresh failure")
        return {"QuoteResponse": {"QuoteData": [{"Product": {"symbol": symbol}, "All": {"lastTrade": 100}, "dateTimeUTC": int(time.time())}]}}

    def get_option_expirations(self, symbol):
        self.market_reads.append(("expirations", symbol))
        return {"OptionExpireDateResponse": {"ExpirationDate": [{"year": d.year, "month": d.month, "day": d.day} for d in [NEAR, FAR]]}}

    def get_option_chain(self, symbol, year, month, day, **kwargs):
        self.market_reads.append(("chain", symbol, date(year, month, day)))
        return _payload(date(year, month, day), invalid=self.invalid_quotes, symbol=symbol)

    def get_portfolio(self, account):
        self.portfolio_reads.append(account)
        if self.inventory is not None:
            return copy.deepcopy(self.inventory)
        return [{"Product": {"symbol": "AAPL", "securityType": "OPTN", "callPut": "CALL",
                            "expiryYear": expiry.year, "expiryMonth": expiry.month,
                            "expiryDay": expiry.day, "strikePrice": 100},
                 "quantity": 2, "positionType": side, "Complete": {"optionMultiplier": 100}}
                for expiry, side in [(NEAR, "SHORT"), (FAR, "LONG")]]

    def preview_order(self, account, payload):
        self.previews.append((account, copy.deepcopy(payload)))
        if account == self.reject_account:
            return {"PreviewOrderResponse": {"Messages": {"Message": [{"type": "ERROR", "description": "Synthetic rejection"}]}}}
        return {"PreviewOrderResponse": {"PreviewIds": [{"previewId": "preview-" + account}], "totalOrderValue": 100, "estimatedCommission": 1.30}}

    def place_order(self, account, payload):
        self.orders.append((account, copy.deepcopy(payload)))
        if account == self.fail_place_account:
            raise TimeoutError("Synthetic uncertain broker reply")
        return {"PlaceOrderResponse": {"OrderIds": [{"orderId": "order-" + account}]}}


def _messages(app, kind):
    return "\n".join(element.value for element in getattr(app, kind))


class EarningsCalendarUiTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(ui, "_today", return_value=TODAY))
        self.stack.enter_context(patch.object(ui, "_MEMORY", return_value={"source": "empty", "state": {}}))
        self.ticker = self.stack.enter_context(patch.object(ui, "smart_ticker_selector", return_value="AAPL"))
        self.sheet = self.stack.enter_context(patch.object(ui, "load_sheet_snapshot", return_value=_snapshot()))

    def app(self, *, view="Earnings radar", broker=None):
        broker = broker or Broker()
        self.stack.enter_context(patch.object(ui, "_test_broker", broker, create=True))
        self.stack.enter_context(patch.object(ui, "options_market_client", return_value=broker))
        app = AppTest.from_string("from src import earnings_calendar_ui as ui\nui.render_earnings_calendars(ui._test_broker, lambda: None, vault_key='synthetic-ui')", default_timeout=20)
        app.session_state["etrade_access_unlocked"] = True
        app.session_state["ec_view"] = view
        return app.run()

    def orders(self, broker=None, *, accounts=None, hydrated=True, verified=True):
        broker = broker or Broker()
        self.stack.enter_context(patch.object(ui, "_test_broker", broker, create=True))
        self.stack.enter_context(patch.object(ui, "_test_candidate", _candidate(), create=True))
        self.stack.enter_context(patch.object(ui, "_test_accounts", accounts, create=True))
        self.stack.enter_context(patch.object(ui, "_save_preferences"))
        self.requote = self.stack.enter_context(patch.object(ui, "_review_quote", side_effect=lambda *args: args[-1]))
        app = AppTest.from_string(
            "from src import earnings_calendar_ui as ui\n"
            f"ui._orders(ui._test_broker, lambda: None, ui._test_candidate, ui._clean_preferences({{'accounts': ui._test_accounts}}), {hydrated}, 'synthetic-ui', {verified})", default_timeout=20)
        app.session_state["etrade_access_unlocked"] = True
        app.session_state["etrade_accounts"] = copy.deepcopy(ACCOUNTS)
        return app.run(), broker

    def assertHealthy(self, app):
        self.assertFalse(app.exception, [e.message for e in app.exception])

    def test_all_views_render_and_history_percentages_remain_exact(self):
        app = self.app()
        self.assertHealthy(app)
        self.assertIn("AAPL", app.dataframe[0].value["Ticker"].tolist())
        self.assertFalse(any(button.key in {"ec_preview", "ec_send"} for button in app.button))
        app.radio(key="ec_view").set_value("History & lookup").run()
        self.assertHealthy(app)
        score = app.dataframe[0].value.iloc[0]
        self.assertEqual(score["Win rate"], "50.0%")
        self.assertEqual(score["Average trade return"], "+7.5%")
        self.assertEqual(score["Invalid returns excluded"], 1)
        self.assertEqual(len(app.dataframe[1].value), 3)
        self.assertEqual(app.dataframe[1].value["P/L"].tolist(), ["+25.0%", "-10.0%", "-7.7%%"])
        app.radio(key="ec_view").set_value("Learn visually").run()
        self.assertHealthy(app)
        self.assertTrue(any("1 · Find earnings" in h.value and "5 · Review" in h.value for h in app.get("html")))
        self.assertIn("Close before earnings", _messages(app, "warning"))
        app.radio(key="ec_view").set_value("Build a calendar").run()
        self.assertHealthy(app)
        self.assertEqual(app.selectbox(key="ec_calendar_type").value, "Call calendar")
        self.assertEqual(self.sheet.call_count, 1)

    def test_missing_sheet_data_prompts_refresh_without_broker_actions(self):
        self.sheet.return_value = {"history": [], "earnings": [], "tickers": [], "errors": ["Source unavailable"], "stale": True}
        app = self.app()
        self.assertHealthy(app)
        self.assertIn("No earnings snapshot loaded", _messages(app, "info"))
        self.assertIn("Source unavailable", _messages(app, "warning"))
        self.assertFalse(any(button.key in {"ec_preview", "ec_send"} for button in app.button))

    def test_failed_sheet_refresh_retains_history_and_stale_warning_across_reruns(self):
        app = self.app()
        self.sheet.side_effect = RuntimeError("Synthetic network failure")
        app.button(key="ec_refresh_sheets").click().run()
        self.assertHealthy(app)
        self.assertIn("retained", _messages(app, "warning"))
        self.assertEqual(len(app.session_state["_ec_sheet_snapshot"]["history"]), 4)
        app.run()
        self.assertHealthy(app)
        self.assertIn("SHEETS DATA NEEDS REVIEW", _messages(app, "warning"))

    def test_builder_uses_actual_matching_strikes_and_shows_scenario_and_greeks(self):
        broker = Broker()
        app = self.app(view="Build a calendar", broker=broker)
        self.assertHealthy(app)
        self.assertEqual(app.selectbox(key="ec_calendar_type").value, "Call calendar")
        markup = "\n".join(h.value for h in app.get("html"))
        self.assertIn("SELL nearer", markup)
        self.assertIn("BUY later", markup)
        self.assertIn("$100.00", markup)
        self.assertIn("1.000%", markup)
        self.assertTrue(app.get("plotly_chart"))
        self.assertTrue(any("Greek" in frame.value.columns for frame in app.dataframe))
        self.assertTrue(app.button(key="ec_preview").disabled)
        self.assertEqual(broker.previews, [])
        self.assertEqual(broker.orders, [])

    def test_scenario_axes_stay_readable_and_iv_changes_reprice_without_orders(self):
        broker = Broker()
        app = self.app(view="Build a calendar", broker=broker)
        self.assertHealthy(app)
        chart = app.get("plotly_chart")[0].proto
        original = json.loads(chart.spec)
        self.assertEqual(chart.theme, "")
        self.assertEqual(original["layout"]["modebar"]["color"], "#c8d1dd")
        for axis in ["xaxis", "yaxis"]:
            self.assertEqual(original["layout"][axis]["tickfont"]["color"], "#ddd")
            self.assertEqual(original["layout"][axis]["title"]["font"]["color"], "#ddd")
            self.assertTrue(original["layout"][axis]["automargin"])
        app.slider(key="ec_far_iv").set_value(5).run()
        self.assertHealthy(app)
        changed = json.loads(app.get("plotly_chart")[0].proto.spec)
        self.assertNotEqual(original["data"][0]["y"], changed["data"][0]["y"])
        self.assertEqual(broker.previews, [])
        self.assertEqual(broker.orders, [])

    def test_leg_greeks_show_percent_iv_and_each_exact_double_calendar_contract(self):
        app = self.app(view="Build a calendar", broker=Broker())
        self.assertHealthy(app)
        details = next(frame.value for frame in app.dataframe if "IV" in frame.value.columns)
        self.assertEqual(details["IV"].tolist(), ["35.0%", "35.0%"])
        self.assertEqual(details["Expiry"].tolist(), [NEAR.isoformat(), FAR.isoformat()])
        self.assertEqual(details["Theta/day"].tolist(), ["-0.100", "-0.080"])
        self.assertTrue(any("osi" in frame.value.columns for frame in app.dataframe))
        app.selectbox(key="ec_calendar_type").set_value("Double calendar · put + call").run()
        self.assertHealthy(app)
        details = next(frame.value for frame in app.dataframe if "IV" in frame.value.columns)
        self.assertEqual(details["Type"].tolist(), ["PUT", "PUT", "CALL", "CALL"])
        self.assertEqual(details["Action"].tolist(), ["SELL near", "BUY later"] * 2)
        self.assertEqual(details["Delta"].tolist(), ["-0.500", "-0.500", "0.500", "0.500"])

    def test_leg_greek_display_keeps_missing_zero_and_noncurrent_distinct(self):
        legs = _candidate()["legs"]
        legs[0]["greeks"]["delta"] = None
        legs[0]["greeks"]["gamma"] = float("inf")
        legs[1]["greeks"]["delta"] = 0
        original = copy.deepcopy(legs)
        rows = ui._leg_greek_rows(legs)
        self.assertEqual(rows[0]["Delta"], "—")
        self.assertEqual(rows[0]["Gamma"], "—")
        self.assertEqual(rows[1]["Delta"], "0.000")
        self.assertEqual(legs, original)
        legs[1]["greeks_current"] = False
        row = ui._leg_greek_rows(legs)[1]
        for key in ["IV", "Delta", "Gamma", "Theta/day", "Vega/IV pt"]:
            self.assertEqual(row[key], "—")
        self.assertEqual(row["Volume"], "100")
        self.assertEqual(row["Open interest"], "500")

    def test_invalid_chain_quotes_cannot_reach_broker_review(self):
        broker = Broker()
        broker.invalid_quotes = True
        app = self.app(view="Build a calendar", broker=broker)
        self.assertHealthy(app)
        self.assertIn("noncrossed", _messages(app, "info"))
        self.assertFalse(any(button.key in {"ec_preview", "ec_send"} for button in app.button))
        self.assertEqual(broker.previews, [])
        self.assertEqual(broker.orders, [])

    def test_preferences_wait_for_browser_then_keep_explicit_empty_accounts(self):
        session = {}
        fake_st = SimpleNamespace(session_state=session)
        memory = Mock(side_effect=[None, {"source": "browser", "state": {"accounts": [], "symbol": "MSFT", "revision": 7}}])
        with patch.object(ui, "st", fake_st), patch.object(ui, "_MEMORY", memory):
            _, ready = ui._preferences("synthetic")
            self.assertFalse(ready)
            prefs, ready = ui._preferences("synthetic")
            self.assertTrue(ready)
            self.assertEqual(prefs["accounts"], [])
            self.assertEqual(prefs["symbol"], "MSFT")
            restored, ready = ui._preferences("synthetic")
            self.assertTrue(ready)
            self.assertEqual(restored, prefs)
            self.assertEqual(memory.call_count, 2)
            self.assertTrue(all(c.kwargs["mode"] == "read" for c in memory.call_args_list))

    def test_account_defaults_5474_and_empty_selection_survives_rerun(self):
        app, broker = self.orders()
        self.assertHealthy(app)
        self.assertEqual(app.multiselect(key="ec_accounts").value, ["synthetic-one"])
        app.multiselect(key="ec_accounts").set_value([]).run()
        self.assertHealthy(app)
        self.assertEqual(app.multiselect(key="ec_accounts").value, [])
        app.run()
        self.assertEqual(app.multiselect(key="ec_accounts").value, [])
        self.assertTrue(app.button(key="ec_preview").disabled)
        self.assertEqual(broker.previews, [])

    def test_unhydrated_or_unverified_orders_cannot_preview(self):
        app, broker = self.orders(hydrated=False, verified=False)
        self.assertHealthy(app)
        self.assertFalse(any(button.key == "ec_preview" for button in app.button))
        self.assertIn("Restore browser preferences", _messages(app, "info"))
        self.assertEqual(broker.previews, [])
        self.assertEqual(broker.orders, [])

    def test_preview_confirmation_then_explicit_send_and_no_automatic_repeat(self):
        app, broker = self.orders()
        app.button(key="ec_preview").click().run()
        self.assertHealthy(app)
        self.assertEqual(len(broker.previews), 1)
        self.assertEqual(broker.orders, [])
        self.assertTrue(app.button(key="ec_send").disabled)
        app.checkbox(key="ec_confirm_send").check().run()
        self.assertEqual(broker.orders, [])
        app.button(key="ec_send").click().run()
        self.assertHealthy(app)
        self.assertEqual(len(broker.orders), 1)
        original = broker.previews[0][1]["PreviewOrderRequest"]
        placed = broker.orders[0][1]["PlaceOrderRequest"]
        self.assertEqual(placed["Order"], original["Order"])
        self.assertEqual(placed["clientOrderId"], original["clientOrderId"])
        self.assertEqual(placed["Order"][0]["priceType"], "NET_DEBIT")
        self.assertEqual([x["orderAction"] for x in placed["Order"][0]["Instrument"]], ["SELL_OPEN", "BUY_OPEN"])
        self.assertTrue(self.requote.call_count >= 2)
        app.run()
        self.assertEqual(len(broker.orders), 1)
        self.assertNotIn("_ec_review", app.session_state)

    def test_quantity_change_revokes_the_exact_review(self):
        app, broker = self.orders()
        app.button(key="ec_preview").click().run()
        self.assertHealthy(app)
        app.checkbox(key="ec_confirm_send").check().run()
        app.number_input(key="ec_quantity").set_value(2).run()
        self.assertHealthy(app)
        self.assertFalse(any(button.key == "ec_send" for button in app.button))
        self.assertNotIn("_ec_review", app.session_state)
        self.assertEqual(broker.orders, [])

    def test_one_account_preview_failure_blocks_every_account_send(self):
        broker = Broker()
        broker.reject_account = "synthetic-two"
        app, _ = self.orders(broker, accounts=["synthetic-one", "synthetic-two"])
        app.button(key="ec_preview").click().run()
        self.assertHealthy(app)
        self.assertEqual(len(broker.previews), 2)
        self.assertIn("Preview blocked", _messages(app, "error"))
        self.assertFalse(any(button.key == "ec_send" for button in app.button))
        self.assertEqual(broker.orders, [])

    def test_uncertain_send_stops_batch_and_does_not_repeat(self):
        broker = Broker()
        broker.fail_place_account = "synthetic-one"
        app, _ = self.orders(broker, accounts=["synthetic-one", "synthetic-two"])
        app.button(key="ec_preview").click().run()
        app.checkbox(key="ec_confirm_send").check().run()
        app.button(key="ec_send").click().run()
        self.assertHealthy(app)
        self.assertEqual([account for account, _ in broker.orders], ["synthetic-one"])
        receipt = app.session_state["_ec_send_receipt"]
        self.assertIn("Uncertain", receipt[0]["Status"])
        app.run()
        self.assertEqual(len(broker.orders), 1)

    def test_review_clock_rejects_expired_future_consumed_and_changed_tickets(self):
        fresh = {"fingerprint": "exact", "previewed_at": 1000, "consumed": False}
        self.assertTrue(ui._fresh_bundle(fresh, "exact", now=1050))
        for other, now in [(fresh, 1120), (fresh, 999), (dict(fresh, consumed=True), 1050), (dict(fresh, fingerprint="old"), 1050)]:
            self.assertFalse(ui._fresh_bundle(other, "exact", now=now))
        self.assertFalse(ui._fresh_bundle(dict(fresh, previewed_at="broken"), "exact", now=1050))
        self.assertFalse(ui._fresh_bundle(dict(fresh, previewed_at=float("nan")), "exact", now=1050))

    def test_actual_live_requote_rejects_stale_leg_timestamps(self):
        broker = Broker()
        candidate = _candidate()
        stale = copy.deepcopy(candidate["legs"])
        for leg in stale:
            leg["quote_timestamp"] = time.time() - 121
        with patch.object(ui, "_chain", side_effect=[[stale[0]], [stale[1]]]):
            with self.assertRaisesRegex(ValueError, "recent quote timestamp"):
                ui._review_quote(broker, lambda: None, candidate)

    def test_close_mode_previews_and_sends_opposite_actions_after_signed_inventory_checks(self):
        app, broker = self.orders()
        app.radio(key="ec_order_action").set_value("Close matching calendar").run()
        app.button(key="ec_preview").click().run()
        self.assertHealthy(app)
        self.assertEqual(broker.portfolio_reads, ["synthetic-one"])
        preview = broker.previews[0][1]["PreviewOrderRequest"]["Order"][0]
        self.assertEqual(preview["priceType"], "NET_CREDIT")
        self.assertEqual([leg["orderAction"] for leg in preview["Instrument"]], ["BUY_CLOSE", "SELL_CLOSE"])
        app.checkbox(key="ec_confirm_send").check().run()
        app.button(key="ec_send").click().run()
        self.assertHealthy(app)
        self.assertEqual(broker.portfolio_reads, ["synthetic-one", "synthetic-one"])
        self.assertEqual(len(broker.orders), 1)
        self.assertEqual(broker.orders[0][1]["PlaceOrderRequest"]["Order"][0], preview)

    def test_close_with_missing_or_wrong_signed_leg_never_previews(self):
        broker = Broker()
        broker.inventory = [{"Product": {"symbol": "AAPL", "securityType": "OPTN", "callPut": "CALL",
                                         "expiryYear": NEAR.year, "expiryMonth": NEAR.month,
                                         "expiryDay": NEAR.day, "strikePrice": 100},
                             "quantity": 1, "positionType": "LONG"}]
        app, _ = self.orders(broker)
        app.radio(key="ec_order_action").set_value("Close matching calendar").run()
        app.button(key="ec_preview").click().run()
        self.assertHealthy(app)
        self.assertIn("Matching signed option holdings", _messages(app, "error"))
        self.assertEqual(broker.previews, [])
        self.assertEqual(broker.orders, [])

    def test_switching_open_to_close_revokes_old_preview(self):
        app, broker = self.orders()
        app.button(key="ec_preview").click().run()
        self.assertHealthy(app)
        app.checkbox(key="ec_confirm_send").check().run()
        app.radio(key="ec_order_action").set_value("Close matching calendar").run()
        self.assertHealthy(app)
        self.assertFalse(any(button.key == "ec_send" for button in app.button))
        self.assertNotIn("_ec_review", app.session_state)
        self.assertEqual(broker.orders, [])

    def test_radar_windows_preserve_boundary_and_choose_ticker_into_builder(self):
        app = self.app()
        self.assertHealthy(app)
        best = app.dataframe[0].value.iloc[0]["Most successful recorded strategy"]
        self.assertIn("50% wins", best)
        self.assertIn("+7.5% avg", best)
        self.assertIn("SMALL SAMPLE", best)
        app.selectbox(key="ec_horizon").set_value("Within 7 days").run()
        self.assertIn("No matches", _messages(app, "info"))
        app.selectbox(key="ec_horizon").set_value("Within 14 days").run()
        self.assertEqual(app.dataframe[0].value["Ticker"].tolist(), ["AAPL"])
        app.button(key="ec_use_radar").click().run()
        self.assertHealthy(app)
        self.assertEqual(app.radio(key="ec_view").value, "Build a calendar")
        self.assertEqual(app.selectbox(key="ec_calendar_type").value, "Call calendar")

    def test_double_calendar_and_changed_event_keep_model_controls_valid(self):
        app = self.app(view="Build a calendar", broker=Broker())
        app.selectbox(key="ec_calendar_type").set_value("Double calendar · put + call").run()
        self.assertHealthy(app)
        leg_cards = [h.value for h in app.get("html") if 'class="ec-leg' in h.value]
        self.assertEqual(len(leg_cards), 4)
        self.assertTrue(any(" PUT " in card for card in leg_cards))
        self.assertTrue(any(" CALL " in card for card in leg_cards))
        app.date_input(key="ec_event_AAPL").set_value(EVENT - timedelta(days=4)).run()
        self.assertHealthy(app)
        self.assertLessEqual(app.date_input(key="ec_model_date").value, EVENT - timedelta(days=5))

    def test_close_rejects_supplied_osi_with_other_or_adjusted_root(self):
        for root in ["MSFT", "AAPL1"]:
            with self.subTest(root=root):
                broker = Broker()
                broker.inventory = broker.get_portfolio("synthetic-one")
                broker.inventory[0]["osiKey"] = f"{root}{NEAR:%y%m%d}C00100000"
                app, _ = self.orders(broker)
                app.radio(key="ec_order_action").set_value("Close matching calendar").run()
                app.button(key="ec_preview").click().run()
                self.assertHealthy(app)
                self.assertIn("Matching signed option holdings", _messages(app, "error"))
                self.assertEqual(broker.previews, [])
                self.assertEqual(broker.orders, [])

    def test_close_rejects_unknown_adjusted_status_in_complete_metadata(self):
        broker = Broker()
        broker.inventory = broker.get_portfolio("synthetic-one")
        broker.inventory[0]["Complete"]["optionsAdjustedFlag"] = "UNKNOWN"
        app, _ = self.orders(broker)
        app.radio(key="ec_order_action").set_value("Close matching calendar").run()
        app.button(key="ec_preview").click().run()
        self.assertHealthy(app)
        self.assertIn("Matching signed option holdings", _messages(app, "error"))
        self.assertEqual(broker.previews, [])
        self.assertEqual(broker.orders, [])

    def test_broker_session_change_revokes_the_old_preview(self):
        app, broker = self.orders()
        app.button(key="ec_preview").click().run()
        self.assertHealthy(app)
        app.checkbox(key="ec_confirm_send").check().run()
        app.session_state["etrade_access_token"] = "synthetic-rotated-session"
        app.run()
        self.assertHealthy(app)
        self.assertNotIn("_ec_review", app.session_state)
        self.assertFalse(any(button.key == "ec_send" for button in app.button))
        self.assertEqual(broker.orders, [])

    def test_new_exact_calendar_identity_resets_limit_and_revokes_preview(self):
        broker = Broker()
        self.stack.enter_context(patch.object(ui, "_review_quote", side_effect=lambda *args: args[-1]))
        app = self.app(view="Build a calendar", broker=broker)
        self.assertHealthy(app)
        self.assertEqual(app.number_input(key="ec_limit").value, 1.0)
        app.number_input(key="ec_limit").set_value(.8).run()
        app.checkbox(key="ec_verified_AAPL_" + EVENT.isoformat()).check().run()
        app.button(key="ec_preview").click().run()
        self.assertHealthy(app)
        self.assertEqual(broker.previews[0][1]["PreviewOrderRequest"]["Order"][0]["limitPrice"], .8)
        self.assertTrue(any(button.key == "ec_send" for button in app.button))
        app.selectbox(key="ec_calendar_type").set_value("Double calendar · put + call").run()
        self.assertHealthy(app)
        self.assertEqual(app.number_input(key="ec_limit").value, 2.0)
        self.assertNotIn("_ec_review", app.session_state)
        self.assertFalse(any(button.key == "ec_send" for button in app.button))
        self.assertEqual(broker.orders, [])

    def test_dynamic_flow_shows_exact_call_and_put_dates_and_before_earnings_exit(self):
        app = self.app(view="Build a calendar", broker=Broker())
        exit_day = EVENT - timedelta(days=1)
        while exit_day.weekday() > 4:
            exit_day -= timedelta(days=1)
        for mode, kind in [("Call calendar", "CALL"), ("Put calendar", "PUT")]:
            with self.subTest(kind=kind):
                if app.selectbox(key="ec_calendar_type").value != mode:
                    app.selectbox(key="ec_calendar_type").set_value(mode).run()
                self.assertHealthy(app)
                flow = next(h.value for h in app.get("html") if "1 · OPEN before earnings" in h.value)
                self.assertIn("7–14 days before", flow)
                self.assertIn(f"{EVENT - timedelta(days=14):%b %d}–{EVENT - timedelta(days=7):%b %d}", flow)
                self.assertIn(f"2 · SELL nearer</b>100 {kind} · {NEAR:%b %d, %Y} expiration · AFTER earnings", flow)
                self.assertIn(f"3 · BUY later</b>100 {kind} · {FAR:%b %d, %Y} expiration · AFTER the short expiration", flow)
                self.assertIn(f"4 · CLOSE all legs by</b>{exit_day:%a %b %d, %Y} · BEFORE earnings", flow)
                self.assertIn(f"5 · Earnings · be out</b>{EVENT:%a %b %d, %Y}", flow)
                captions = _messages(app, "caption")
                self.assertIn("BUY_CLOSE the nearer short", captions)
                self.assertIn("SELL_CLOSE the later long", captions)
                self.assertIn("not an automatic entry signal", captions)

    def test_optional_profit_plan_uses_editable_fill_without_automatic_orders(self):
        broker = Broker()
        app = self.app(view="Build a calendar", broker=broker)
        self.assertHealthy(app)
        self.assertEqual(app.number_input(key="ec_profit_target").value, 25.0)
        self.assertIn("$1.25 per share / $125.00 per spread", _messages(app, "caption"))
        self.assertEqual(app.number_input(key="ec_plan_entry").value, 1.0)
        app.number_input(key="ec_plan_entry").set_value(2.0).run()
        self.assertHealthy(app)
        self.assertIn("$2.50 per share / $250.00 per spread", _messages(app, "caption"))
        app.number_input(key="ec_profit_target").set_value(50.0).run()
        self.assertHealthy(app)
        captions = _messages(app, "caption")
        self.assertIn("$3.00 per share / $300.00 per spread", captions)
        self.assertIn("indicative mid", captions)
        self.assertIn("actual filled debit", captions)
        self.assertIn("not an active exit order", captions)
        self.assertIn("close before earnings regardless", captions)
        self.assertEqual(broker.previews, [])
        self.assertEqual(broker.orders, [])

    def test_builder_automatically_loads_and_refreshes_research_without_orders(self):
        broker = Broker()
        app = self.app(view="Build a calendar", broker=broker)
        self.assertHealthy(app)
        self.assertEqual([kind[0] for kind in broker.market_reads], ["quote", "expirations", "chain", "chain"])
        self.assertEqual(app.selectbox(key="ec_calendar_type").value, "Call calendar")
        app.run()
        self.assertHealthy(app)
        self.assertEqual(len(broker.market_reads), 4)
        app.session_state["_ec_market"]["loaded_at"] -= 61
        app.session_state["_ec_market_attempt"]["at"] -= 61
        app.run()
        self.assertHealthy(app)
        self.assertEqual(len(broker.market_reads), 8)
        self.assertEqual(broker.previews, [])
        self.assertEqual(broker.orders, [])

    def test_failed_automatic_research_retains_snapshot_and_blocks_order_review(self):
        broker = Broker()
        app = self.app(view="Build a calendar", broker=broker)
        app.checkbox(key="ec_verified_AAPL_" + EVENT.isoformat()).check().run()
        self.assertFalse(app.button(key="ec_preview").disabled)
        broker.fail_market = True
        app.session_state["_ec_market"]["loaded_at"] -= 61
        app.session_state["_ec_market_attempt"]["at"] -= 61
        app.run()
        self.assertHealthy(app)
        self.assertTrue(app.session_state["_ec_market"]["stale"])
        self.assertIn("prior market snapshot", _messages(app, "warning"))
        self.assertTrue(app.button(key="ec_preview").disabled)
        self.assertEqual(broker.previews, [])
        self.assertEqual(broker.orders, [])

    def test_ticker_change_automatically_reloads_exact_scope_and_clears_preview(self):
        broker = Broker()
        self.stack.enter_context(patch.object(ui, "_review_quote", side_effect=lambda *args: args[-1]))
        app = self.app(view="Build a calendar", broker=broker)
        app.checkbox(key="ec_verified_AAPL_" + EVENT.isoformat()).check().run()
        app.button(key="ec_preview").click().run()
        self.assertHealthy(app)
        self.assertIn("_ec_review", app.session_state)
        self.ticker.return_value = "MSFT"
        app.run()
        self.assertHealthy(app)
        self.assertEqual(app.session_state["_ec_market"]["symbol"], "MSFT")
        self.assertEqual(app.session_state["_ec_chains"]["key"][0], "MSFT")
        self.assertEqual(broker.market_reads[-4][0:2], ("quote", "MSFT"))
        self.assertNotIn("_ec_review", app.session_state)
        self.assertFalse(any(button.key == "ec_send" for button in app.button))
        self.assertEqual(broker.orders, [])

    def test_rendered_month_calendar_places_each_plan_and_expiration_on_its_day(self):
        app = self.app(view="Build a calendar", broker=Broker())
        self.assertHealthy(app)
        markup = next(h.value for h in app.get("html") if 'role="grid"' in h.value)
        calendar = BeautifulSoup(markup, "html.parser")
        entry = TODAY
        while entry.weekday() > 4:
            entry += timedelta(days=1)
        exit_day = EVENT - timedelta(days=1)
        while exit_day.weekday() > 4:
            exit_day -= timedelta(days=1)
        for day, label in [(entry, "OPEN PLAN"), (exit_day, "EXIT PLAN"), (EVENT, "EARN"), (NEAR, "SHORT EXP"), (FAR, "LONG EXP")]:
            with self.subTest(label=label):
                cell = calendar.find(attrs={"data-date": day.isoformat()})
                self.assertIsNotNone(cell)
                self.assertIn(label, [badge.get_text(strip=True) for badge in cell.find_all("b")])
        self.assertTrue(any("AAPL · 100 CALL · TRADE CALENDAR" in h.value for h in app.get("html")))
        opening = calendar.find(attrs={"data-date": entry.isoformat()})["aria-label"]
        closing = calendar.find(attrs={"data-date": exit_day.isoformat()})["aria-label"]
        self.assertIn(f"BUY TO OPEN {FAR:%b %d, %Y} $100 CALL", opening)
        self.assertIn(f"SELL TO OPEN {NEAR:%b %d, %Y} $100 CALL", opening)
        self.assertIn(f"BUY TO CLOSE {NEAR:%b %d, %Y} $100 CALL", closing)
        self.assertIn(f"SELL TO CLOSE {FAR:%b %d, %Y} $100 CALL", closing)

    def test_month_calendar_handles_cross_year_and_leap_day_without_moving_actions(self):
        candidate = {"short_expiry": date(2028, 3, 3), "long_expiry": date(2028, 3, 10), "legs": []}
        markup = ui.calendar_month_markup(candidate, date(2028, 3, 1), date(2027, 12, 29),
                                          date(2027, 12, 29), date(2028, 2, 29))
        calendar = BeautifulSoup(markup, "html.parser")
        months = [grid["aria-label"] for grid in calendar.find_all(attrs={"role": "grid"})]
        self.assertEqual(months, ["December 2027", "February 2028", "March 2028"])
        leap = calendar.find(attrs={"data-date": "2028-02-29"})
        self.assertIn("EXIT PLAN", leap.get_text(" ", strip=True))
        self.assertEqual(leap["data-weekday"], "1")
        self.assertIsNone(calendar.find(attrs={"data-date": "2028-02-30"}))

    def test_opening_deadline_uses_prior_weekday_eastern_cutoff_and_rejects_naive_time(self):
        monday_event = date(2027, 1, 11)
        self.assertEqual(ui._planned_exit_day(monday_event), date(2027, 1, 8))
        self.assertTrue(ui._opening_allowed(monday_event, datetime(2027, 1, 8, 15, 59, tzinfo=ui._ET)))
        self.assertFalse(ui._opening_allowed(monday_event, datetime(2027, 1, 8, 16, 0, tzinfo=ui._ET)))
        self.assertFalse(ui._opening_allowed(monday_event, datetime(2027, 1, 9, 10, 0, tzinfo=ui._ET)))
        self.assertFalse(ui._opening_allowed(monday_event, datetime(2027, 1, 8, 15, 59)))

    def test_past_opening_deadline_blocks_entries_and_preserves_verified_closing(self):
        self.stack.enter_context(patch.object(ui, "_opening_allowed", return_value=False))
        app, broker = self.orders()
        self.assertHealthy(app)
        self.assertTrue(app.button(key="ec_preview").disabled)
        self.assertIn("New openings are disabled", _messages(app, "warning"))
        self.assertEqual(broker.previews, [])
        app.radio(key="ec_order_action").set_value("Close matching calendar").run()
        self.assertHealthy(app)
        self.assertFalse(app.button(key="ec_preview").disabled)
        app.button(key="ec_preview").click().run()
        self.assertHealthy(app)
        self.assertEqual(len(broker.previews), 1)
        self.assertEqual(broker.previews[0][1]["PreviewOrderRequest"]["Order"][0]["priceType"], "NET_CREDIT")
        self.assertEqual(broker.portfolio_reads, ["synthetic-one"])
        self.assertEqual(broker.orders, [])

    def test_opening_deadline_crossed_during_preview_requote_prevents_preview(self):
        allowed = self.stack.enter_context(patch.object(ui, "_opening_allowed", return_value=True))
        app, broker = self.orders()
        def cross_deadline(*args):
            allowed.return_value = False
            return args[-1]
        self.requote.side_effect = cross_deadline
        app.button(key="ec_preview").click().run()
        self.assertHealthy(app)
        self.assertIn("cutoff passed during quote refresh", _messages(app, "error"))
        self.assertEqual(broker.previews, [])
        self.assertEqual(broker.orders, [])

    def test_opening_deadline_crossed_during_send_requote_prevents_every_order(self):
        allowed = self.stack.enter_context(patch.object(ui, "_opening_allowed", return_value=True))
        app, broker = self.orders()
        app.button(key="ec_preview").click().run()
        app.checkbox(key="ec_confirm_send").check().run()
        def cross_deadline(*args):
            allowed.return_value = False
            return args[-1]
        self.requote.side_effect = cross_deadline
        app.button(key="ec_send").click().run()
        self.assertHealthy(app)
        self.assertIn("exit cutoff has passed", _messages(app, "error"))
        self.assertNotIn("_ec_review", app.session_state)
        self.assertEqual(broker.orders, [])

    def test_opening_deadline_crossed_after_first_account_stops_remaining_batch(self):
        allowed = self.stack.enter_context(patch.object(ui, "_opening_allowed", return_value=True))
        app, broker = self.orders(accounts=["synthetic-one", "synthetic-two"])
        app.button(key="ec_preview").click().run()
        app.checkbox(key="ec_confirm_send").check().run()
        original_place = broker.place_order
        def cross_after_first(account, payload):
            response = original_place(account, payload)
            allowed.return_value = False
            return response
        broker.place_order = cross_after_first
        app.button(key="ec_send").click().run()
        self.assertHealthy(app)
        self.assertEqual([account for account, _ in broker.orders], ["synthetic-one"])
        receipt = app.session_state["_ec_send_receipt"]
        self.assertIn("Not sent", receipt[1]["Status"])
        self.assertIn("entry window expired", receipt[1]["Status"])
