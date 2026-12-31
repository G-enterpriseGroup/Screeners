"""Focused regression tests for the Vertical Options payload builder."""

from datetime import date
from pathlib import Path
import unittest

from src.vertical_options import (
    build_place_payload,
    build_vertical_preview_payload,
    scan_vertical_candidates,
    validate_vertical,
)


class VerticalOptionsTests(unittest.TestCase):
    def test_explicit_scan_refresh_bypasses_broker_cache_in_every_continued_batch(self):
        from datetime import timedelta
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        from src.etrade_data_cache import CachedETradeClient

        state = {}
        client = MagicMock(spec=CachedETradeClient)
        client.is_offline = False
        client.get_quote.return_value = {"lastTrade": 100}
        expiries = [date.today() + timedelta(days=days) for days in (45, 90)]
        with (patch.object(vo.st, "session_state", state),
              patch.object(vo.st, "progress", return_value=MagicMock()),
              patch.object(vo, "_expirations", return_value=expiries),
              patch.object(vo, "extract_option_rows", side_effect=lambda payload, expiry: [{"expiry": expiry}]),
              patch.object(vo, "record_lookup"),
              patch.object(vo, "_SCAN_BATCH_EXPIRATIONS", 1)):
            partial = vo._scan_all_years(client, "QQQ", lambda: None, refresh=True)
            self.assertFalse(partial["scan_complete"])
            complete = vo._scan_all_years(client, "QQQ", lambda: None)
            self.assertTrue(complete["scan_complete"])
            client.get_quote.assert_called_once_with("QQQ", force_refresh=True)
            self.assertEqual(client.get_option_chain.call_count, 2)
            self.assertTrue(all(call.kwargs["force_refresh"] for call in client.get_option_chain.call_args_list))
            self.assertEqual(partial["scan_id"], complete["scan_id"])
            self.assertIs(vo._scan_all_years(client, "QQQ", lambda: None), complete)
            self.assertEqual(client.get_option_chain.call_count, 2)

    def test_manual_refresh_does_not_relabel_cached_broker_fallback_as_fresh(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        from src.etrade_data_cache import CachedETradeClient

        saved = {"scope": "last-good", "candidates": ["preserved"]}
        state = {"vo_scan_result": saved, "_etrade_cache_last_event": {"stale": True}}
        client = MagicMock(spec=CachedETradeClient)
        client.is_offline = False
        client.get_quote.return_value = {"lastTrade": 100}
        with patch.object(vo.st, "session_state", state):
            with self.assertRaisesRegex(ValueError, "Broker returned cached quotes"):
                vo._scan_all_years(client, "QQQ", lambda: None, refresh=True)
            self.assertIs(state["vo_scan_result"], saved)
            client.get_option_chain.assert_not_called()

        state["_etrade_cache_last_event"] = {"stale": False}
        def cached_chain(*args, **kwargs):
            state["_etrade_cache_last_event"] = {"stale": True}
            return {}
        client.get_option_chain.side_effect = cached_chain
        with (patch.object(vo.st, "session_state", state),
              patch.object(vo.st, "progress", return_value=MagicMock()),
              patch.object(vo, "_expirations", return_value=[date(2029, 1, 19)]),
              patch.object(vo, "extract_option_rows", return_value=[{"expiry": date(2029, 1, 19)}]),
              patch.object(vo, "record_lookup")):
            with self.assertRaisesRegex(ValueError, "cached contracts during refresh"):
                vo._scan_all_years(client, "QQQ", lambda: None, refresh=True)
            self.assertEqual(state["_vo_chain_cache"]["E*TRADE:QQQ"]["rows"], [])
            self.assertIs(state["vo_scan_result"], saved)

    def test_stacked_leg_open_interest_uses_exact_cached_quote_and_keeps_zero(self):
        from copy import deepcopy
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        expiry = date(2029, 1, 19)
        rows = [dict(expiry=expiry, call_put="CALL", strike=100, osi="QQQ-C100",
                     last=6.0, bid=5.9, ask=6.1, open_interest=12345),
                dict(expiry=expiry, call_put="CALL", strike=110, osi="QQQ-C110",
                     last=3.0, bid=2.9, ask=3.1, open_interest=0)]
        raw = {"scan_id": 77, "rows": rows}
        result = {"source": "E*TRADE", "symbol": "QQQ", "raw_scan_id": 77}
        state = {"_vo_chain_cache": {"E*TRADE:QQQ": raw}}
        candidates, annual = scan_vertical_candidates(
            symbol="QQQ", spot_last=100, option_rows=rows, target_breakeven=None,
            max_cost=None, max_per_expiration=None, pricing_mode="SMART FILL",
            desktop_fast_fill=True)
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        before = deepcopy(candidate)
        with patch.object(vo.st, "session_state", state):
            index = vo._table_open_interest(result)
            self.assertIs(index, vo._table_open_interest(result))
            payload = vo._spread_table_row(candidate, annual, contract_open_interest=index)
            self.assertEqual(payload["open_interest"], {"buy": 12345, "sell": 0})
            self.assertEqual(payload["values"], vo._spread_table_row(candidate, annual)["values"])
            self.assertEqual(candidate, before)  # Read-only presentation; no repricing.
            self.assertEqual(vo._table_open_interest({**result, "raw_scan_id": 78}), {})
            self.assertEqual(vo._table_open_interest({**result, "source": "YFINANCE"}), {})
            # A second quote of the same OSI must not steal OI from the chosen quote.
            rows.append({**rows[0], "last": 6.2, "open_interest": 999})
            updated = vo._table_open_interest(result)
            self.assertIsNot(index, updated)
            self.assertEqual(vo._spread_table_row(candidate, annual,
                             contract_open_interest=updated)["open_interest"]["buy"], 12345)
            # Without matching quotes show unknown, not OI from another contract.
            missing = {**candidate, "sell_osi": "OTHER"}
            self.assertIsNone(vo._spread_table_row(missing, annual,
                              contract_open_interest=updated)["open_interest"]["sell"])

    def test_stacked_open_interest_missing_invalid_and_put_leg_identity(self):
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        expiry = date(2029, 1, 19)
        for invalid in (None, "", -1, float("nan"), float("inf"), 1.5, True):
            with self.subTest(oi=invalid):
                row = dict(expiry=expiry, call_put="PUT", strike=110, osi="QQQ-P110",
                           last=3.0, bid=2.9, ask=3.1, open_interest=invalid)
                raw = {"scan_id": 1, "rows": [row]}
                state = {"_vo_chain_cache": {"E*TRADE:QQQ": raw}}
                result = {"source": "E*TRADE", "symbol": "QQQ", "raw_scan_id": 1}
                with patch.object(vo.st, "session_state", state):
                    index = vo._table_open_interest(result)
                self.assertIsNone(index[vo._leg_quote_key(row)])
        buy = dict(expiry=expiry, call_put="PUT", strike=110, osi="QQQ-P110",
                   last=3.0, bid=2.9, ask=3.1, open_interest=2500)
        sell = {**buy, "strike": 100, "osi": "QQQ-P100", "last": 1.0,
                "bid": .9, "ask": 1.1, "open_interest": 777}
        index = {vo._leg_quote_key(buy): 2500, vo._leg_quote_key(sell): 777}
        candidates, annual = scan_vertical_candidates(
            symbol="QQQ", spot_last=100, option_rows=[buy, sell], target_breakeven=None,
            max_cost=None, max_per_expiration=None)
        self.assertEqual(vo._spread_table_row(candidates[0], annual,
                         contract_open_interest=index)["open_interest"], {"buy": 2500, "sell": 777})

    def test_liquid_cash_uses_risk_cash_field_without_changing_trade_state(self):
        from copy import deepcopy
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        account = {"accountIdKey": "cash-a", "accountId": "12345474", "accountDesc": "Trading"}
        state = {"etrade_accounts": [account], "risk_sizing_account": 0,
                 "risk_liquid_balance": 99999, "vo_max_cost": "500", "vo_min_reward_risk": "2",
                 "vo_target_breakeven": "", "vo_scan_result": {"scope": "existing"},
                 "etrade_balances": {"cash-a": {"old": True}}}
        before = deepcopy(state)
        client = MagicMock(is_offline=False)
        client.get_balance.return_value = {"BalanceResponse": {"Computed": {
            "cashAvailableForInvestment": 1234.56, "cashBalance": 9876.54,
            "cashBuyingPower": 50000, "marginBuyingPower": 100000}}}
        touch = MagicMock()
        with patch.object(vo.st, "session_state", state):
            markup = vo._liquid_cash_markup(client, touch)
        self.assertIn('class="vo-liquid-cash"', markup)
        self.assertIn("LIQUID CASH // Trading // x5474", markup)
        self.assertIn("$1,234.56", markup)
        self.assertNotIn("$9,876.54", markup)
        self.assertNotIn("$50,000.00", markup)
        self.assertNotIn("$100,000.00", markup)
        client.get_balance.assert_called_once_with("cash-a")
        client.list_accounts.assert_not_called()
        touch.assert_called_once_with()
        self.assertEqual(state, before)
        self.assertEqual(client.method_calls, [("get_balance", ("cash-a",), {})])

    def test_liquid_cash_follows_default_selected_and_multiple_accounts(self):
        from unittest.mock import MagicMock, call, patch
        import src.vertical_options_ui as vo
        accounts = [{"accountIdKey": "cash-a", "accountId": "12345474", "accountDesc": "Trading"},
                    {"accountIdKey": "cash-b", "accountId": "87651234", "accountDesc": "IRA <B>"}]
        client = MagicMock(is_offline=False)
        client.get_balance.side_effect = lambda key: {"Computed": {
            "cashAvailableForInvestment": {"cash-a": 1000, "cash-b": 2500}[key]}}
        state = {"etrade_accounts": accounts, "risk_sizing_account": 1}
        with patch.object(vo.st, "session_state", state):
            default = vo._liquid_cash_markup(client, MagicMock())
            self.assertIn("$2,500.00", default)
            self.assertNotIn("$1,000.00", default)
            self.assertIn("IRA &lt;B&gt; // x1234", default)
            self.assertNotIn("IRA <B>", default)
            state["vo_accounts"] = ["cash-a"]
            switched = vo._liquid_cash_markup(client, MagicMock())
            self.assertIn("$1,000.00", switched)
            self.assertNotIn("$2,500.00", switched)
            state["vo_accounts"] = ["cash-a", "cash-b"]
            multiple = vo._liquid_cash_markup(client, MagicMock())
            self.assertEqual(multiple.count('class="vo-card'), 2)
            self.assertIn("$1,000.00", multiple)
            self.assertIn("$2,500.00", multiple)
            self.assertNotIn("$3,500.00", multiple)
            state["vo_accounts"] = ["removed-account"]
            fallback = vo._liquid_cash_markup(client, MagicMock())
            self.assertIn("$2,500.00", fallback)
        self.assertEqual(client.get_balance.call_args_list,
                         [call("cash-b"), call("cash-a"), call("cash-a"), call("cash-b"), call("cash-b")])

    def test_liquid_cash_fetches_missing_account_inventory_read_only(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        client = MagicMock(is_offline=False)
        client.list_accounts.return_value = [None, {},
            {"accountIdKey": "cash-a", "accountId": "12345474", "accountDesc": "Trading"}]
        client.get_balance.return_value = {"Computed": {"cashBalance": 321.45}}
        state = {}
        touch = MagicMock()
        with patch.object(vo.st, "session_state", state):
            markup = vo._liquid_cash_markup(client, touch)
        self.assertIn("$321.45", markup)
        client.list_accounts.assert_called_once_with()
        client.get_balance.assert_called_once_with("cash-a")
        self.assertEqual(touch.call_count, 2)
        self.assertEqual(state, {})

    def test_liquid_cash_preserves_zero_negative_and_cash_fallbacks(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        account = {"accountIdKey": "cash-a", "accountId": "12345474"}
        for field, value, expected, tone in (
            ("cashAvailableForInvestment", 0, "$0.00", "green"),
            ("cashAvailableForInvestment", -25.5, "$-25.50", "red"),
            ("cashBalance", 0, "$0.00", "green"),
            ("cashBalance", -10, "$-10.00", "red"),
            ("netCash", 876.54, "$876.54", "green"),
        ):
            with self.subTest(field=field, value=value):
                client = MagicMock(is_offline=False)
                client.get_balance.return_value = {"Computed": {
                    field: value, "cashBuyingPower": 50000, "marginBuyingPower": 100000}}
                with patch.object(vo.st, "session_state", {"etrade_accounts": [account]}):
                    markup = vo._liquid_cash_markup(client, MagicMock())
                self.assertIn(expected, markup)
                self.assertIn('class="vo-card vo-' + tone + '"', markup)
                self.assertNotIn("UNAVAILABLE", markup)

    def test_liquid_cash_missing_nonfinite_or_failed_balance_is_unavailable(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        account = {"accountIdKey": "cash-a", "accountId": "12345474"}
        for payload in ({}, {"Computed": {"marginBuyingPower": 50000, "cashBuyingPower": 30000}},
                        {"Computed": {"cashAvailableForInvestment": float("nan")}},
                        {"Computed": {"cashAvailableForInvestment": float("inf")}},
                        {"Computed": {"cashAvailableForInvestment": "invalid"}}, None):
            with self.subTest(payload=payload):
                client = MagicMock(is_offline=False)
                client.get_balance.return_value = payload
                with patch.object(vo.st, "session_state", {"etrade_accounts": [account]}):
                    markup = vo._liquid_cash_markup(client, MagicMock())
                self.assertIn("UNAVAILABLE", markup)
                self.assertNotIn("$0.00", markup)
        client = MagicMock(is_offline=False)
        client.get_balance.side_effect = RuntimeError("balance down")
        with patch.object(vo.st, "session_state", {"etrade_accounts": [account]}):
            self.assertIn("UNAVAILABLE", vo._liquid_cash_markup(client, MagicMock()))
            self.assertIn("UNAVAILABLE", vo._liquid_cash_markup(None, MagicMock()))
        client.list_accounts.side_effect = RuntimeError("accounts down")
        with patch.object(vo.st, "session_state", {}):
            self.assertIn("UNAVAILABLE", vo._liquid_cash_markup(client, MagicMock()))

    def test_liquid_cash_labels_offline_and_stale_balance_per_account(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        accounts = [{"accountIdKey": "cash-a", "accountDesc": "Trading"},
                    {"accountIdKey": "cash-b", "accountDesc": "IRA"}]
        for offline, resource, stale, cached in (
            (False, "balance", True, True), (True, "balance", False, True),
            (False, "balance", False, False), (False, "quote", True, False),
        ):
            with self.subTest(offline=offline, resource=resource, stale=stale):
                state = {"etrade_accounts": accounts,
                         "_etrade_cache_last_event": {"resource": resource, "stale": stale}}
                client = MagicMock(is_offline=offline)
                client.get_balance.return_value = {"Computed": {"cashAvailableForInvestment": 75}}
                with patch.object(vo.st, "session_state", state):
                    markup = vo._liquid_cash_markup(client, MagicMock())
                self.assertEqual("// CACHED" in markup, cached)
                self.assertIn("$75.00", markup)
        state = {"etrade_accounts": accounts, "vo_accounts": ["cash-a", "cash-b"]}
        client = MagicMock(is_offline=False)
        def balance(key):
            state["_etrade_cache_last_event"] = {"resource": "balance", "stale": key == "cash-a"}
            return {"Computed": {"cashAvailableForInvestment": 75}}
        client.get_balance.side_effect = balance
        with patch.object(vo.st, "session_state", state):
            markup = vo._liquid_cash_markup(client, MagicMock())
        self.assertEqual(markup.count("// CACHED"), 1)
        self.assertIn("Trading // xsh-a // CACHED", markup)
        self.assertNotIn("IRA // xsh-b // CACHED", markup)

    def test_optional_prompt_migration_keeps_inputs_empty(self):
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        state = {"_vo_presentation": {"vo_target_breakeven": vo._NO_BREAKEVEN,
                                       "vo_max_cost": vo._NO_COST_CEILING}}
        with patch.object(vo.st, "session_state", state):
            vo._restore_presentation()
            self.assertEqual(state["vo_target_breakeven"], "")
            self.assertNotIn("vo_max_cost", state)
            state["vo_target_breakeven"] = "125.50"
            vo._remember_scan_inputs()
            vo._restore_presentation()
            self.assertEqual(state["vo_target_breakeven"], "125.50")

    def test_scan_memory_restores_only_scan_state_for_same_vault(self):
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        memories = {}
        with patch.object(vo, "_scan_memory", side_effect=lambda key: memories.setdefault(key, {})):
            state = {"vo_scan_result": {"symbol": "SPY", "loaded_at": 123},
                     "_vo_chain_cache": {"ETRADE:SPY": {"scan_id": "snapshot"}},
                     "vo_review_bundle": {"unsafe": True}, "vo_live_confirm": True}
            with patch.object(vo.st, "session_state", state):
                vo._restore_scan_memory("account-a")
                vo._restore_presentation()
                state["vo_symbol_value"] = "SPY"
                vo._remember_scan_inputs()
                vo._remember_scan_snapshot()
            restored = {}
            with patch.object(vo.st, "session_state", restored):
                vo._restore_scan_memory("account-a")
                vo._restore_presentation()
                self.assertEqual(restored["vo_scan_result"], {"symbol": "SPY", "loaded_at": 123})
                self.assertEqual(restored["vo_symbol_value"], "SPY")
                self.assertNotIn("vo_review_bundle", restored)
                self.assertNotIn("vo_live_confirm", restored)
            for account in ("account-b", "default", ""):
                with patch.object(vo.st, "session_state", {}):
                    vo._restore_scan_memory(account)
                    self.assertNotIn("vo_scan_result", vo.st.session_state)

    def test_continuation_saves_snapshot_and_removes_timer_after_completion(self):
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        partial = {"symbol": "SPY", "scan_complete": False}
        state = {"vo_scan_result": partial, "vo_symbol_value": "SPY", "vo_auto_finish": True}
        with (patch.object(vo.st, "session_state", state),
              patch.object(vo, "_continue_vertical_scan",
                           return_value={"symbol": "SPY", "scan_complete": True}) as advance,
              patch.object(vo, "_remember_scan_snapshot") as remember,
              patch.object(vo.st, "rerun") as rerun):
            vo._render_vertical_scan_continuation.__wrapped__(None, None)
            advance.assert_called_once()
            remember.assert_called_once()
            rerun.assert_called_once()
            self.assertTrue(state["vo_scan_result"]["scan_complete"])

    def test_presentation_defaults_and_widget_cleanup_preserve_user_choices(self):
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        state = {}
        with patch.object(vo.st, "session_state", state):
            vo._restore_presentation()
            self.assertEqual(state["vo_results_view"], "BEST PER YEAR")
            self.assertFalse(state["vo_be_filter_enabled"])
            self.assertEqual(state["vo_be_range_percent"], 5)
            self.assertEqual(state["vo_target_breakeven"], "")
            self.assertNotIn("vo_max_cost", state)
            self.assertEqual(state["vo_min_reward_risk"], "2")
            chosen = {"vo_results_view": "ALL QUALIFIED", "vo_be_filter_enabled": True,
                      "vo_be_range_percent": 0.0, "vo_all_pair_side": "PUT",
                      "vo_all_pair_direction": "DESC", "vo_auto_finish": False,
                      "vo_min_reward_risk": "1.5"}
            for key, value in chosen.items():
                state[key] = value
                vo._remember_presentation(key)
            # Simulate Streamlit deleting controls while another tab is active.
            for key in vo._PRESENTATION_DEFAULTS:
                state.pop(key, None)
            vo._restore_presentation()
            for key, value in chosen.items():
                self.assertEqual(state[key], value)
            # Reproduce defaults arriving from a newly mounted frontend.
            state.update({key: vo._PRESENTATION_DEFAULTS[key] for key in chosen})
            vo._restore_presentation()
            for key, value in chosen.items():
                self.assertEqual(state[key], value)
            vo._restore_presentation()  # Ordinary rerun cannot override choices.
            self.assertEqual(state["vo_results_view"], "ALL QUALIFIED")
        with patch.object(vo.st, "session_state", {}):
            vo._restore_presentation()
            self.assertEqual(vo.st.session_state["vo_results_view"], "BEST PER YEAR")
            self.assertEqual(vo.st.session_state["vo_min_reward_risk"], "2")

    def test_real_streamlit_widget_cleanup_restores_manual_presentation(self):
        from streamlit.testing.v1 import AppTest
        app = AppTest.from_string("""
import streamlit as st
from src.vertical_options_ui import _restore_presentation, _remember_presentation
if st.session_state.get('away'):
    if st.button('RETURN'):
        st.session_state['away'] = False
        st.rerun()
else:
    if st.button('LEAVE'):
        st.session_state['away'] = True
        st.rerun()
    _restore_presentation()
    st.toggle('BE', key='vo_be_filter_enabled', on_change=_remember_presentation,
              args=('vo_be_filter_enabled',))
    st.radio('VIEW', ('BEST PER YEAR', 'ALL QUALIFIED'), key='vo_results_view',
             on_change=_remember_presentation, args=('vo_results_view',))
    st.text_input('MIN R:R', key='vo_min_reward_risk',
                  on_change=_remember_presentation, args=('vo_min_reward_risk',))
""").run()
        self.assertFalse(app.toggle[0].value)
        self.assertEqual(app.radio[0].value, 'BEST PER YEAR')
        self.assertEqual(app.text_input[0].value, '2')
        app.toggle[0].set_value(True).run()
        app.radio[0].set_value('ALL QUALIFIED').run()
        app.text_input[0].set_value('1.5').run()
        app.button[0].click().run()
        app.button[0].click().run()
        self.assertTrue(app.toggle[0].value)
        self.assertEqual(app.radio[0].value, 'ALL QUALIFIED')
        self.assertEqual(app.text_input[0].value, '1.5')
        self.assertFalse(app.exception)

    def test_live_review_bypasses_chain_cache_without_affecting_scans(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo

        class CachedBrokerFixture:
            def __init__(self):
                self.get_option_chain = MagicMock(return_value={"OptionChainResponse": {"OptionPair": []}})

        cached = CachedBrokerFixture()
        touch = MagicMock()
        with patch.object(vo, "CachedETradeClient", CachedBrokerFixture):
            vo._chain(cached, "QQQ", date(2029, 1, 19), touch)
            self.assertNotIn("force_refresh", cached.get_option_chain.call_args.kwargs)
            vo._chain(cached, "QQQ", date(2029, 1, 19), touch, fresh_broker_quote=True)
            self.assertIs(cached.get_option_chain.call_args.kwargs["force_refresh"], True)
            self.assertEqual(touch.call_count, 2)
        direct = MagicMock()
        direct.get_option_chain.return_value = {"OptionChainResponse": {"OptionPair": []}}
        vo._chain(direct, "QQQ", date(2029, 1, 19), touch, fresh_broker_quote=True)
        self.assertNotIn("force_refresh", direct.get_option_chain.call_args.kwargs)

    def test_review_validates_fixed_limit_against_fresh_exact_market(self):
        import time
        from copy import deepcopy
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        expiry = date(2029, 1, 19)
        rows = [self._row(expiry, "CALL", 100, 4.5, bid=4, ask=5),
                self._row(expiry, "CALL", 109, 3, bid=3, ask=3.7)]
        for mode in ("NORMAL", "SMART FILL"):
            candidate = scan_vertical_candidates(
                symbol="QQQ", spot_last=100, option_rows=rows, target_breakeven=None,
                max_cost=None, pricing_mode=mode, desktop_fast_fill=True)[0][0]
            result = {"loaded_at": time.time(), "pricing_policy": vo.VERTICAL_PRICING_POLICY,
                      "pricing_mode": mode, "max_cost": None, "min_reward_risk": 2}
            before = deepcopy(candidate)
            client, touch = MagicMock(), MagicMock()
            with patch.object(vo, "_chain", return_value=rows) as chain:
                vo._validate_current_vertical_limit(client, touch, candidate, result, candidate["debit"])
                self.assertIs(chain.call_args.kwargs["fresh_broker_quote"], True)
            self.assertEqual(candidate, before)
            for changed in ([{**rows[0], "bid": 5, "ask": 6}, rows[1]],
                            [{**rows[0], "bid": 2, "ask": 3}, rows[1]],
                            rows + [rows[0]], [rows[0]]):
                with self.subTest(mode=mode, changed=changed), patch.object(vo, "_chain", return_value=changed):
                    with self.assertRaises(ValueError):
                        vo._validate_current_vertical_limit(client, touch, candidate, result, candidate["debit"])
            client.preview_order.assert_not_called()
            client.place_order.assert_not_called()

    def test_explicit_send_blocks_market_drift_and_preserves_reviewed_payload(self):
        import time
        from contextlib import ExitStack
        from copy import deepcopy
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        expiry = date(2029, 1, 19)
        rows = [self._row(expiry, "CALL", 100, 4.5, bid=4, ask=5),
                self._row(expiry, "CALL", 109, 3, bid=3, ask=3.7)]
        for mode in ("NORMAL", "SMART FILL"):
            candidate = scan_vertical_candidates(
                symbol="QQQ", spot_last=100, option_rows=rows, target_breakeven=None,
                max_cost=None, pricing_mode=mode, desktop_fast_fill=True)[0][0]
            for drift in (False, True):
                with self.subTest(mode=mode, drift=drift), ExitStack() as stack:
                    result = {"source": "E*TRADE", "loaded_at": time.time(),
                              "pricing_policy": vo.VERTICAL_PRICING_POLICY,
                              "pricing_mode": mode, "max_cost": None, "min_reward_risk": 2}
                    payload = build_place_payload(build_vertical_preview_payload(
                        symbol="QQQ", call_put="CALL", expiry=expiry, buy_strike=100,
                        sell_strike=109, quantity=1, limit_price=candidate["debit"]), "synthetic-preview")
                    original = deepcopy(payload)
                    fingerprint = vo._review_fingerprint(
                        symbol="QQQ", call_put="CALL", expiry=expiry, buy_strike=100,
                        sell_strike=109, quantity=1, limit_price=candidate["debit"],
                        min_reward_risk=2, order_term="GOOD_FOR_DAY", account_keys=["fixture-a"])
                    state = {"etrade_accounts": [{"accountIdKey": "fixture-a", "accountId": "12345474"}],
                             "vo_accounts": ["fixture-a"], "_vo_order_candidate": candidate["id"],
                             "vo_review_bundle": {"fingerprint": fingerprint, "previewed_at": time.time(),
                                 "previews": {"fixture-a": {"place_payload": payload, "details": {}}}}}
                    controls = [MagicMock(), MagicMock(), MagicMock()]
                    controls[0].number_input.return_value = 1
                    controls[1].selectbox.return_value = "GOOD_FOR_DAY"
                    controls[2].multiselect.return_value = ["fixture-a"]
                    stack.enter_context(patch.object(vo.st, "session_state", state))
                    stack.enter_context(patch.object(vo.st, "columns", return_value=controls))
                    stack.enter_context(patch.object(vo.st, "button", side_effect=
                        lambda *args, **kwargs: kwargs.get("key") == "vo_send"))
                    for name in ("markdown", "caption", "warning", "info", "error", "success"):
                        stack.enter_context(patch.object(vo.st, name))
                    market = [{**rows[0], "bid": 5, "ask": 6}, rows[1]] if drift else rows
                    chain = stack.enter_context(patch.object(vo, "_chain", return_value=market))
                    client = MagicMock()
                    client.place_order.return_value = {"PlaceOrderResponse": {"OrderIds": [{"orderId": 123}]}}
                    vo._render_selected_order(client, lambda: None, candidate, result, True)
                    self.assertEqual(chain.call_count, 1)
                    self.assertIs(chain.call_args.kwargs["fresh_broker_quote"], True)
                    if drift:
                        client.place_order.assert_not_called()
                    else:
                        client.place_order.assert_called_once_with("fixture-a", original)
                    self.assertEqual(payload, original)
                    client.preview_order.assert_not_called()
                    self.assertNotIn("vo_review_bundle", state)

    def test_preference_storage_failure_does_not_block_scanner(self):
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        state = {"_vo_bootstrap_failed": True}
        with (patch.object(vo.st, "session_state", state),
              patch.object(vo.st, "html"),
              patch.object(vo, "install_native_switch_theme"),
              patch.object(vo, "_restore_scan_memory"),
              patch.object(vo, "_restore_presentation"),
              patch.object(vo, "_render_vertical_options_fragment") as renderer):
            vo.render_vertical_options(None, lambda: None, vault_key="fixture")
            self.assertEqual(state["_vo_workspace_ready"], "fixture")
            self.assertNotIn("_vo_bootstrap_failed", state)
            renderer.assert_called_once()
            self.assertNotIn("_vo_pricing_mode_hydrated", state)

    def test_delayed_preferences_retry_silently_without_blocking_ui(self):
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        state = {}
        with (patch.object(vo.st, "session_state", state),
              patch.object(vo, "_hydrate_vertical_options_pricing", return_value=True) as read,
              patch.object(vo.st, "rerun") as rerun):
            vo._recover_vertical_pricing_without_blocking.__wrapped__()
            read.assert_called_once_with("vo_pricing_background_reader")
            rerun.assert_called_once()
            self.assertNotIn("_vo_pref_recovery_unavailable", state)
        state = {"_vo_pref_recovery_started": 1}
        with (patch.object(vo.st, "session_state", state),
              patch.object(vo, "_hydrate_vertical_options_pricing", return_value=False),
              patch.object(vo.time, "monotonic", return_value=30),
              patch.object(vo.st, "rerun") as rerun,
              patch.object(vo.st, "error") as error):
            vo._recover_vertical_pricing_without_blocking.__wrapped__()
            self.assertTrue(state["_vo_pref_recovery_unavailable"])
            rerun.assert_called_once()
            error.assert_not_called()

    def test_calculation_budget_resumes_all_pairs_without_repricing_old_expirations(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        rows = [self._row(expiry, side, 100 + k, 15 - .2 * k if side == "CALL" else 2 + .2 * k)
                for expiry in (date(2027, 1, 15), date(2028, 1, 21), date(2029, 1, 19))
                for side in ("CALL", "PUT") for k in range(20)]
        raw = {"symbol": "QQQ", "spot": 110, "rows": rows}
        with (patch.object(vo.st, "progress", return_value=MagicMock()),
              patch.object(vo, "_SCAN_RANK_SECONDS", -1),
              patch.object(vo, "scan_vertical_candidates", wraps=scan_vertical_candidates) as calculate):
            for count in (1, 2, 3):
                store, winners, _, _ = vo._rank_cached_vertical_chains(raw, 110, None, "NORMAL")
                self.assertEqual(store.ranked_expirations, count)
                self.assertEqual(calculate.call_count, count)
            vo._rank_cached_vertical_chains(raw, 110, None, "NORMAL")
            self.assertEqual(calculate.call_count, 3)
            expected = scan_vertical_candidates(symbol="QQQ", spot_last=110, option_rows=rows,
                target_breakeven=110, max_cost=None, max_per_expiration=None)
            self.assertEqual((list(store.iter_ranked()), winners), expected)

    def test_streaming_preserves_every_price_and_annual_winner(self):
        from src.vertical_options_store import _rank
        rows = [self._row(date(2027, 1, 15), side, 100 + k,
                         15 - .2 * k if side == "CALL" else 2 + .2 * k,
                         bid=None if k % 3 else 3, ask=None if k % 3 else 3.02)
                for side in ("CALL", "PUT") for k in range(25)]
        rows += [dict(rows[0])]  # Duplicate transport contract.
        for mode in ("NORMAL", "SMART FILL"):
            args = dict(symbol="QQQ", spot_last=110, option_rows=rows,
                        target_breakeven=110, max_cost=None, max_per_expiration=None,
                        pricing_mode=mode)
            expected, winners = scan_vertical_candidates(**args)
            streamed = []
            retained, actual_winners = scan_vertical_candidates(**args, candidate_sink=streamed.append)
            self.assertEqual(retained, [])
            self.assertEqual(sorted(streamed, key=lambda row: _rank(row, 110)), expected)
            self.assertEqual(actual_winners, winners)

    def test_disk_store_all_sorts_filters_pages_selection_and_full_csv(self):
        import csv
        import io
        from src.vertical_options_store import VerticalResultStore
        from src.vertical_options_ui import _sort_qualified_spreads, _QUALIFIED_SORT_FIELDS, _qualified_store_csv
        rows = [self._row(expiry, side, 100 + k,
                         15 - .2 * k if side == "CALL" else 2 + .2 * k)
                for expiry in (date(2027, 1, 15), date(2028, 1, 21))
                for side in ("CALL", "PUT") for k in range(22)]
        # Exercise missing Last values and quoted-only candidates as well.
        rows.extend([self._row(date(2028, 1, 21), "CALL", 130, None, bid=.5, ask=.52),
                     self._row(date(2028, 1, 21), "CALL", 140, None, bid=.1, ask=.12)])
        store = VerticalResultStore("QQQ", 110, 110, None, "NORMAL")
        for expiry in sorted({r["expiry"] for r in rows}):
            store.add_expiration(expiry, [r for r in rows if r["expiry"] == expiry], scan_vertical_candidates)
        expected, annual = scan_vertical_candidates(symbol="QQQ", spot_last=110, option_rows=rows,
            target_breakeven=110, max_cost=None, max_per_expiration=None)
        self.assertGreater(len(store), 900)
        self.assertEqual(len(store), len(expected))
        self.assertEqual(list(store.iter_ranked()), expected)
        self.assertEqual(store.annual_ids, annual)
        self.assertEqual({r["id"] for r in store.annual_rows}, annual)
        for sort_by in _QUALIFIED_SORT_FIELDS:
            for direction in ("ASC", "DESC"):
                ordered = _sort_qualified_spreads(expected, sort_by, direction, 110)
                for offset in (0, 200, len(ordered) - 13):
                    self.assertEqual(store.page(sort_by=sort_by, direction=direction, offset=offset),
                                     ordered[offset:offset + 200], (sort_by, direction, offset))
        for expiry in ("ALL", date(2027, 1, 15), date(2028, 1, 21)):
            for side in ("CALL + PUT", "CALL", "PUT"):
                ordered = _sort_qualified_spreads(expected, "COST", "DESC", 110)
                filtered = [r for r in ordered if (expiry == "ALL" or r["expiry"] == expiry)
                            and (side == "CALL + PUT" or r["call_put"] == side)]
                self.assertEqual(store.count(expiry=expiry, side=side), len(filtered))
                self.assertEqual(store.page(expiry=expiry, side=side, sort_by="COST", direction="DESC"),
                                 filtered[:200])
                data = _qualified_store_csv(store, source="E*TRADE", loaded_at=1000, target=110,
                    max_cost=None, expiry=expiry, side=side, sort_by="COST", direction="DESC")
                exported = list(csv.DictReader(io.StringIO(data)))
                self.assertEqual(len(exported), len(filtered))
                self.assertEqual([float(r["Cost Per Contract ($)"]) for r in exported],
                                 [r["cost"] for r in filtered])
                self.assertEqual(sum(r["Annual Best"] == "YES" for r in exported),
                                 sum(r["id"] in annual for r in filtered))
        late = store.page(offset=800, limit=1)[0]
        self.assertEqual(store.get_many([late["id"], "unknown"]), {late["id"]: late})
        self.assertLessEqual(len(store._indexes), 3)
        from src.vertical_options_store import _rank
        # A display-only range must agree across count, all pages and full CSV.
        edge = abs(expected[0]["breakeven"] - 110)
        for distance in (0, 2.5, 5, edge, 999):
            filtered = _sort_qualified_spreads([r for r in expected
                if abs(r["breakeven"] - 110) <= distance + 1e-8], "TARGET DISTANCE", "ASC", 110)
            self.assertEqual(store.count(max_distance=distance), len(filtered))
            self.assertEqual(list(store.iter_rows(max_distance=distance, sort_by="TARGET DISTANCE")), filtered)
            for offset in range(0, len(filtered), 200):
                self.assertEqual(store.page(max_distance=distance, sort_by="TARGET DISTANCE", offset=offset),
                                 filtered[offset:offset + 200])
            exported = list(csv.DictReader(io.StringIO(_qualified_store_csv(store,
                source="E*TRADE", loaded_at=1000, target=110, max_cost=None,
                max_distance=distance, sort_by="TARGET DISTANCE"))))
            self.assertEqual([float(r["Breakeven ($)"]) for r in exported], [r["breakeven"] for r in filtered])
            winners = {year: min((r for r in filtered if r["year"] == year), key=lambda r: _rank(r, 110))
                       for year in {r["year"] for r in filtered}}
            self.assertEqual({r["year"]: r for r in store.best_by_year(max_distance=distance)}, winners)
            self.assertTrue(all(r["reward_risk"] >= 2 - 1e-8 for r in filtered))
        self.assertEqual(store.count(), len(expected))  # Turning OFF restores every retained pair.
        for invalid in (-1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                store.count(max_distance=invalid)
        with store._connect() as db:
            plan = str(db.execute("EXPLAIN QUERY PLAN SELECT count(*) FROM spreads WHERE distance<=?", [5]).fetchall())
            self.assertIn("target_distance", plan)

    def test_disk_store_keeps_249500_pairs_and_last_page_without_a_cutoff(self):
        from src.vertical_options_store import VerticalResultStore
        expiry = date(2027, 1, 15)
        rows = [self._row(expiry, side, 100 + k,
                         110 - .2 * k if side == "CALL" else 2 + .2 * k,
                         bid=109.99 - .2 * k if side == "CALL" else 1.99 + .2 * k,
                         ask=110.01 - .2 * k if side == "CALL" else 2.01 + .2 * k)
                for side in ("CALL", "PUT") for k in range(500)]
        store = VerticalResultStore("QQQ", 350, 350, None, "NORMAL")
        store.add_expiration(expiry, rows, scan_vertical_candidates)
        self.assertEqual(len(store), 249500)
        self.assertEqual(store.count(side="CALL"), 124750)
        self.assertEqual(store.count(side="PUT"), 124750)
        self.assertEqual(len(store.page(offset=249400)), 100)
        final = store.page(offset=249499, limit=1)[0]
        self.assertEqual(store.get_many([final["id"]]), {final["id"]: final})
        self.assertFalse(store.add_expiration(expiry, rows, scan_vertical_candidates))
        self.assertEqual(len(store), 249500)
        for key in ("CALL", "PUT"):
            self.assertEqual(sum(1 for _ in store.iter_rows(side=key)), 124750)

    def test_disk_store_broad_expiry_page_uses_sort_index_and_refreshes_stats_after_growth(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from src.vertical_options_store import VerticalResultStore
        expiry = date(2029, 1, 19)
        rows = [self._row(expiry, side, 100 + k,
                         110 - .2 * k if side == "CALL" else 2 + .2 * k,
                         bid=109.99 - .2 * k if side == "CALL" else 1.99 + .2 * k,
                         ask=110.01 - .2 * k if side == "CALL" else 2.01 + .2 * k)
                for side in ("CALL", "PUT") for k in range(100)]
        store = VerticalResultStore("QQQ", 350, None, None, "NORMAL")
        store.add_expiration(expiry, rows, scan_vertical_candidates)
        expected, _ = scan_vertical_candidates(symbol="QQQ", spot_last=350,
            option_rows=rows, target_breakeven=None, max_cost=None, max_per_expiration=None)
        filters = {"expiry": [expiry.isoformat()], "breakeven": {"target": None}}
        statements = []
        connect = store._connect

        @contextmanager
        def traced_connection():
            with connect() as db:
                db.set_trace_callback(statements.append)
                yield db

        with patch.object(store, "_connect", traced_connection):
            for _ in range(2):
                self.assertEqual(store.page(column_filters=filters, sort_by="YEAR + FILL",
                                            offset=len(expected) - 200), expected[-200:])
            self.assertEqual(statements.count("ANALYZE"), 1)
            where, args = store._where(column_filters=filters)
            with store._connect() as db:
                plan = [row[3] for row in db.execute(
                    "EXPLAIN QUERY PLAN SELECT rowid FROM spreads" + where
                    + " ORDER BY " + store._order("YEAR + FILL", "ASC", filters)
                    + " LIMIT ? OFFSET ?", args + [200, len(expected) - 200])]
            self.assertTrue(any("USING COVERING INDEX " + store._indexes[("YEAR + FILL", "ASC")]
                                in detail for detail in plan), plan)
            self.assertFalse(any("SEARCH spreads USING INDEX expiry_side" in detail
                                 for detail in plan), plan)
            later = date(2030, 1, 18)
            store.add_expiration(later, [self._row(later, "CALL", 100, 3, bid=2.9, ask=3.1),
                                        self._row(later, "CALL", 105, 2, bid=1.9, ask=2.1)],
                                 scan_vertical_candidates)
            self.assertGreater(len(store), len(expected))
            for _ in range(2):
                self.assertEqual(store.page(column_filters=filters, sort_by="YEAR + FILL",
                                            offset=len(expected) - 200), expected[-200:])
            self.assertEqual(statements.count("ANALYZE"), 2)
            store.page(sort_by="COST")
            self.assertEqual(statements.count("ANALYZE"), 3)

    def test_filterable_html_contains_every_retained_row_and_exact_snapshot_values(self):
        import base64
        import gzip
        import json
        import re
        from src.vertical_options_store import VerticalResultStore, filterable_verticals_html
        expiries = (date(2028, 1, 21), date(2029, 1, 19))
        rows = [self._row(expiry, side, 100 + k,
                         15 - .2 * k if side == "CALL" else 2 + .2 * k,
                         bid=14.99 - .2 * k if side == "CALL" else 1.99 + .2 * k,
                         ask=15.01 - .2 * k if side == "CALL" else 2.01 + .2 * k)
                for expiry in expiries for side in ("CALL", "PUT") for k in range(22)]
        store = VerticalResultStore("QQQ", 110, None, None, "NORMAL")
        for expiry in expiries:
            store.add_expiration(expiry, [row for row in rows if row["expiry"] == expiry],
                                 scan_vertical_candidates)
        filters = {"side": ["PUT"], "cost": {"max": 0}}
        hostile = '</script><img src=x onerror="alert(1)">&\u2028__VERTICAL_DATA__'
        output = filterable_verticals_html(store, source=hostile, loaded_at=1234,
            pricing_mode="NORMAL", column_filters=filters, year=2029,
            contract_open_interest=lambda candidate: {"buy": 0, "sell": None})
        metadata = json.loads(re.search(r'id="vertical-meta"[^>]*>(.*?)</script>', output).group(1))
        packed = re.search(r'id="vertical-data"[^>]*>(.*?)</script>', output).group(1)
        values = json.loads(gzip.decompress(base64.b64decode(packed)))
        expected = list(store.iter_ranked())
        self.assertGreater(len(values), 200)
        self.assertEqual(len(values), len(store))
        self.assertEqual([row[21] for row in values], [row["id"] for row in expected])
        self.assertEqual(metadata["filters"], filters)
        self.assertEqual(metadata["year"], 2029)
        self.assertEqual(metadata["source"], hostile)
        self.assertEqual(metadata["loaded_at"], 1234)
        self.assertEqual(metadata["min_reward_risk"], store.min_reward_risk)
        self.assertNotIn(hostile, output)
        for actual, original in zip(values, expected):
            self.assertEqual(actual[6:8], [0, None])
            self.assertEqual(actual[8:13], [original[key] for key in
                ("debit", "cost", "breakeven", "reward_risk", "max_profit")])
            self.assertEqual(actual[14:17], [original[key] for key in
                ("spread_bid", "spread_mid", "spread_ask")])
        self.assertIn("matching.slice(page*100,page*100+100)", output)
        self.assertIn("message.revision===revision", output)
        self.assertIn("replaceChildren(fragment)", output)
        self.assertNotIn("innerHTML", output)
        self.assertNotIn("<script src=", output)
        self.assertNotIn("fetch(", output)

    def test_filterable_html_worker_matches_store_sorts_filters_and_full_universe_clear(self):
        import json
        import re
        import shutil
        import subprocess
        from src.vertical_options_store import VerticalResultStore, filterable_verticals_html, _SORTS
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is unavailable for standalone JavaScript verification")
        expiry = date(2029, 1, 19)
        rows = [self._row(expiry, side, 100 + k,
                         15 - .2 * k if side == "CALL" else 2 + .2 * k,
                         bid=14.99 - .2 * k if side == "CALL" else 1.99 + .2 * k,
                         ask=15.01 - .2 * k if side == "CALL" else 2.01 + .2 * k)
                for side in ("CALL", "PUT") for k in range(20)]
        rows.extend([self._row(expiry, "CALL", 130, None, bid=.5, ask=.52),
                     self._row(expiry, "CALL", 140, None, bid=.1, ask=.12)])
        store = VerticalResultStore("QQQ", 110, None, None, "NORMAL")
        store.add_expiration(expiry, rows, scan_vertical_candidates)
        output = filterable_verticals_html(store, source="SYNTHETIC", loaded_at=1234,
            pricing_mode="NORMAL", column_filters={"side": ["PUT"], "cost": {"max": 150}})
        script = output.split("<script>", 1)[1].split("</script>", 1)[0]
        metadata = json.loads(re.search(r'id="vertical-meta"[^>]*>(.*?)</script>', output).group(1))
        packed = re.search(r'id="vertical-data"[^>]*>(.*?)</script>', output).group(1)
        cases = []
        for sort_by in _SORTS:
            for direction in ("ASC", "DESC"):
                for filters in ({}, {"side": ["PUT"], "cost": {"max": 150}},
                                {"breakeven": {"target": 113, "percent": 1}}):
                    ordered = store.page(sort_by=sort_by, direction=direction,
                                         column_filters=filters, limit=100)
                    cases.append({"state": {"filters": filters, "sort_by": sort_by,
                        "direction": direction, "year": "", "search": "", "page": 0},
                        "total": store.count(column_filters=filters),
                        "ids": [row["id"] for row in ordered]})
        harness = r'''
const vm=require('vm'),assert=require('assert');const fixture=JSON.parse(require('fs').readFileSync(0,'utf8'));
const context={DecompressionStream,Response,Blob,Uint8Array,atob,setTimeout,clearTimeout,onmessage:null,postMessage:()=>{}};
vm.createContext(context);vm.runInContext(fixture.script.split('\n(()=>{')[0]+'\nverticalsWorker();',context);
(async()=>{await context.onmessage({data:{type:'init',meta:fixture.meta,compressed:fixture.packed}});
let revision=0;for(const item of fixture.cases){const page=await new Promise((resolve,reject)=>{
const timer=setTimeout(()=>reject(Error('Worker response timeout')),3000);
context.postMessage=value=>{if(value.type==='error')reject(Error(value.message));if(value.type==='page'){clearTimeout(timer);resolve(value);}};
context.onmessage({data:{type:'query',revision:++revision,state:item.state}});});
assert.equal(page.total,item.total);assert.deepEqual(Array.from(page.rows,row=>row[21]),item.ids);assert(page.rows.length<=100);}
new vm.Script(fixture.script);console.log('PASS '+fixture.cases.length+' complete-store sort/filter cases');
})().catch(error=>{console.error(error);process.exitCode=1;});'''
        result = subprocess.run([node, "-e", harness], input=json.dumps({"script": script,
            "meta": metadata, "packed": packed, "cases": cases}), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS", result.stdout)

    def test_year_grouped_pages_keep_every_pair_and_one_annual_marker_per_year(self):
        import csv
        import io
        from src.vertical_options_store import VerticalResultStore, _rank
        from src.vertical_options_ui import _qualified_store_csv, _qualified_store_xlsx

        expiries = (date(2027, 1, 15), date(2027, 6, 18), date(2028, 1, 21))
        rows = [self._row(expiry, side, 100 + strike,
                          15 - .2 * strike if side == "CALL" else 2 + .2 * strike)
                for expiry in expiries for side in ("CALL", "PUT")
                for strike in range(20)]
        expected, annual = scan_vertical_candidates(
            symbol="QQQ", spot_last=110, option_rows=rows,
            target_breakeven=110, max_cost=None, max_per_expiration=None,
        )
        expected = sorted(expected, key=lambda row: (row["year"], _rank(row, 110)))
        store = VerticalResultStore("QQQ", 110, 110, None, "NORMAL")
        for expiry in expiries:
            self.assertTrue(store.add_expiration(
                expiry, [row for row in rows if row["expiry"] == expiry],
                scan_vertical_candidates,
            ))

        self.assertEqual(len(expected), 1140)
        self.assertEqual(store.count(), len(expected))
        self.assertEqual([row["id"] for row in store.iter_rows(sort_by="YEAR + FILL")],
                         [row["id"] for row in expected])
        pages = [store.page(sort_by="YEAR + FILL", direction="ASC", offset=offset, limit=200)
                 for offset in range(0, len(expected), 200)]
        self.assertEqual([len(page) for page in pages], [200, 200, 200, 200, 200, 140])
        self.assertEqual([row["id"] for page in pages for row in page],
                         [row["id"] for row in expected])
        self.assertEqual([row["year"] for row in expected].count(2027), 760)
        self.assertEqual([row["year"] for row in expected].count(2028), 380)
        self.assertEqual(store.counts_by_year(), {2027: 760, 2028: 380})
        self.assertEqual(store.annual_ids, annual)
        self.assertEqual(len(annual), 2)
        self.assertEqual({row["year"] for row in store.annual_rows}, {2027, 2028})

        year_rows = [row for row in expected if row["year"] == 2028]
        self.assertEqual(store.count(year=2028), 380)
        self.assertEqual([row["id"] for row in store.iter_rows(
            year=2028, sort_by="YEAR + FILL")], [row["id"] for row in year_rows])
        self.assertEqual([row["id"] for offset in (0, 200)
                          for row in store.page(year=2028, sort_by="YEAR + FILL",
                                                direction="ASC", offset=offset, limit=200)],
                         [row["id"] for row in year_rows])
        self.assertEqual([row["id"] for row in store.best_by_year(year=2028)],
                         [row["id"] for row in store.annual_rows if row["year"] == 2028])
        year_csv = list(csv.DictReader(io.StringIO(_qualified_store_csv(
            store, source="E*TRADE", loaded_at=1000, target=110, max_cost=None,
            sort_by="YEAR + FILL", year=2028,
        ))))
        self.assertEqual(len(year_csv), 380)
        self.assertEqual([row["Expiration"] for row in year_csv],
                         [row["expiry"].isoformat() for row in year_rows])
        self.assertEqual(sum(row["Annual Best"] == "YES" for row in year_csv), 1)

        xlsx_headers, xlsx_rows = self._xlsx_export_rows(_qualified_store_xlsx(
            store, source="E*TRADE", loaded_at=1000, target=110, max_cost=None,
            sort_by="YEAR + FILL",
        ))
        full_csv = list(csv.DictReader(io.StringIO(_qualified_store_csv(
            store, source="E*TRADE", loaded_at=1000, target=110, max_cost=None,
            sort_by="YEAR + FILL",
        ))))
        self.assertEqual(xlsx_headers, list(full_csv[0]))
        self.assertEqual(len(xlsx_rows), 1140)  # More than one displayed page.
        for xlsx_row, csv_row in zip(xlsx_rows, full_csv):
            for header in xlsx_headers:
                workbook_value, csv_value = xlsx_row["values"][header], csv_row[header]
                if workbook_value != csv_value:
                    try:
                        self.assertAlmostEqual(float(workbook_value), float(csv_value), places=8,
                                               msg=header)
                    except (TypeError, ValueError):
                        self.assertEqual(workbook_value, csv_value, header)
        self.assertEqual([(row["values"]["Type"], row["values"]["Expiration"])
                          for row in xlsx_rows],
                         [(row["Type"], row["Expiration"]) for row in full_csv])
        self.assertEqual([row["values"]["Annual Best"] for row in xlsx_rows],
                         [row["Annual Best"] for row in full_csv])
        self.assertEqual({row["values"]["Type"] for row in xlsx_rows}, {"CALL", "PUT"})
        for row in xlsx_rows:
            expected_fill = "A3E635" if row["values"]["Type"] == "CALL" else "EA0101"
            self.assertTrue(row["styles"], row)
            self.assertTrue(all(fill == expected_fill and font == "000000"
                                for fill, font in row["styles"]), row)

        year_xlsx_headers, year_xlsx_rows = self._xlsx_export_rows(_qualified_store_xlsx(
            store, source="E*TRADE", loaded_at=1000, target=110, max_cost=None,
            sort_by="YEAR + FILL", year=2028,
        ))
        self.assertEqual(year_xlsx_headers, xlsx_headers)
        self.assertEqual(len(year_xlsx_rows), len(year_csv))
        self.assertEqual([row["values"]["Annual Best"] for row in year_xlsx_rows],
                         [row["Annual Best"] for row in year_csv])
        self.assertEqual({row["values"]["Expiration"][:4] for row in year_xlsx_rows},
                         {"2028"})

        filters = {"side": ["PUT"], "cost": {"max": 100}}
        filtered = [row for row in expected
                    if row["call_put"] == "PUT" and row["cost"] <= 100 + 1e-8]
        self.assertEqual(len(filtered), 255)
        self.assertEqual(store.count(column_filters=filters), len(filtered))
        self.assertEqual(store.counts_by_year(column_filters=filters),
                         {2027: 170, 2028: 85})
        self.assertEqual([row["id"] for row in store.iter_rows(
            sort_by="YEAR + FILL", column_filters=filters)],
            [row["id"] for row in filtered])
        self.assertEqual([row["id"] for offset in (0, 200)
                          for row in store.page(sort_by="YEAR + FILL", direction="ASC",
                                                offset=offset, limit=200, column_filters=filters)],
                         [row["id"] for row in filtered])
        filtered_year = [row for row in filtered if row["year"] == 2028]
        self.assertEqual(store.count(year=2028, column_filters=filters), len(filtered_year))
        self.assertEqual([row["id"] for row in store.page(
            year=2028, sort_by="YEAR + FILL", column_filters=filters)],
            [row["id"] for row in filtered_year])
        filtered_year_csv = list(csv.DictReader(io.StringIO(_qualified_store_csv(
            store, source="E*TRADE", loaded_at=1000, target=110, max_cost=None,
            sort_by="YEAR + FILL", year=2028, column_filters=filters,
        ))))
        self.assertEqual(len(filtered_year_csv), len(filtered_year))
        self.assertEqual([(row["Type"], row["Expiration"], float(row["Buy Strike"]),
                           float(row["Sell Strike"])) for row in filtered_year_csv],
                         [(row["call_put"], row["expiry"].isoformat(), row["buy_strike"],
                           row["sell_strike"]) for row in filtered_year])
        _, filtered_year_xlsx = self._xlsx_export_rows(_qualified_store_xlsx(
            store, source="E*TRADE", loaded_at=1000, target=110, max_cost=None,
            sort_by="YEAR + FILL", year=2028, column_filters=filters,
        ))
        self.assertEqual(len(filtered_year_xlsx), len(filtered_year_csv))
        self.assertEqual([(row["values"]["Type"], row["values"]["Expiration"],
                           float(row["values"]["Buy Strike"]),
                           float(row["values"]["Sell Strike"]))
                          for row in filtered_year_xlsx],
                         [(row["Type"], row["Expiration"], float(row["Buy Strike"]),
                           float(row["Sell Strike"])) for row in filtered_year_csv])
        within_range = [row for row in filtered
                        if abs(row["breakeven"] - 110) <= 5 + 1e-8]
        self.assertTrue(0 < len(within_range) < len(filtered))
        self.assertEqual(store.count(max_distance=5, column_filters=filters), len(within_range))
        self.assertEqual([row["id"] for row in store.page(
            sort_by="YEAR + FILL", direction="ASC", offset=0, limit=200,
            max_distance=5, column_filters=filters)],
            [row["id"] for row in within_range[:200]])
        filtered_winners = store.best_by_year(max_distance=5, column_filters=filters)
        self.assertEqual(len(filtered_winners), len({row["year"] for row in within_range}))
        self.assertTrue({row["id"] for row in filtered_winners}.issubset(
            {row["id"] for row in within_range}))
        year_winner = store.best_by_year(max_distance=5, column_filters=filters, year=2028)
        self.assertEqual(len(year_winner), 1)
        self.assertEqual(year_winner[0]["year"], 2028)
        self.assertIn(year_winner[0]["id"], {row["id"] for row in within_range})

        # Excluding the unfiltered winner must move the CSV's annual marker to
        # the best remaining spread in this year and active breakeven range.
        original_winner = store.best_by_year(year=2028)[0]
        without_original = {"cost": {"min": original_winner["cost"] + 1}}
        scoped_rows = list(store.iter_rows(
            year=2028, sort_by="YEAR + FILL", max_distance=5,
            column_filters=without_original,
        ))
        self.assertTrue(scoped_rows)
        self.assertNotIn(original_winner["id"], {row["id"] for row in scoped_rows})
        scoped_winner = store.best_by_year(
            year=2028, max_distance=5, column_filters=without_original,
        )
        self.assertEqual(len(scoped_winner), 1)
        scoped_csv = list(csv.DictReader(io.StringIO(_qualified_store_csv(
            store, source="E*TRADE", loaded_at=1000, target=110, max_cost=None,
            sort_by="YEAR + FILL", year=2028, max_distance=5,
            column_filters=without_original,
        ))))
        self.assertEqual(len(scoped_csv), len(scoped_rows))
        self.assertEqual([
            (row["Type"], row["Expiration"], float(row["Buy Strike"]),
             float(row["Sell Strike"]))
            for row in scoped_csv if row["Annual Best"] == "YES"
        ], [
            (scoped_winner[0]["call_put"], scoped_winner[0]["expiry"].isoformat(),
             scoped_winner[0]["buy_strike"], scoped_winner[0]["sell_strike"])
        ])
        _, scoped_xlsx = self._xlsx_export_rows(_qualified_store_xlsx(
            store, source="E*TRADE", loaded_at=1000, target=110, max_cost=None,
            sort_by="YEAR + FILL", year=2028, max_distance=5,
            column_filters=without_original,
        ))
        self.assertEqual([row["values"]["Annual Best"] for row in scoped_xlsx],
                         [row["Annual Best"] for row in scoped_csv])

        for invalid_year in (0, 9999, "2028", True, 2028.0):
            with self.subTest(invalid_year=invalid_year):
                with self.assertRaises(ValueError):
                    store.count(year=invalid_year)
                with self.assertRaises(ValueError):
                    store.page(year=invalid_year)
                with self.assertRaises(ValueError):
                    list(store.iter_rows(year=invalid_year))
                with self.assertRaises(ValueError):
                    store.best_by_year(year=invalid_year)

    def test_xlsx_export_keeps_formula_like_ticker_as_text(self):
        from src.vertical_options_store import VerticalResultStore
        from src.vertical_options_ui import _qualified_store_xlsx

        expiry = date(2028, 1, 21)
        rows = [self._row(expiry, "CALL", 100, 2),
                self._row(expiry, "CALL", 103, 1)]
        store = VerticalResultStore("=1+1", 100, None, None, "NORMAL")
        store.add_expiration(expiry, rows, scan_vertical_candidates)
        _, exported = self._xlsx_export_rows(_qualified_store_xlsx(
            store, source="E*TRADE", loaded_at=1000, target=None, max_cost=None,
            sort_by="YEAR + FILL",
        ))
        self.assertEqual(len(exported), 1)
        self.assertEqual(exported[0]["values"]["Ticker"], "=1+1")
        self.assertNotIn(0, exported[0]["formula_columns"])

    def test_minimum_expiry_prunes_cached_results_and_recomputes_annual_winners(self):
        from datetime import timedelta
        from unittest.mock import MagicMock
        from src.vertical_options_store import VerticalResultStore, _rank

        today = date(2027, 1, 1)
        expiries = [today + timedelta(days=days) for days in (0, 1, 6, 7, 8)]
        expiries.append(date(2028, 1, 21))
        rows = [self._row(expiry, side, 100 + k,
                         15 - .2 * k if side == "CALL" else 2 + .2 * k)
                for expiry in expiries for side in ("CALL", "PUT") for k in range(4)]
        store = VerticalResultStore("QQQ", 110, None, None, "NORMAL")
        for expiry in expiries:
            store.add_expiration(expiry, [row for row in rows if row["expiry"] == expiry],
                                 scan_vertical_candidates)
        original = list(store.iter_ranked())
        original_ids = {row["id"] for row in original}
        self.assertEqual(store.column_filter_choices()["expiry"],
                         [expiry.isoformat() for expiry in expiries])
        self.assertEqual(min(row["expiry"] for row in store.annual_rows), today)

        cutoff = today + timedelta(days=7)
        expected = [row for row in original if row["expiry"] >= cutoff]
        expected_ids = {row["id"] for row in expected}
        self.assertEqual(store.prune_before(cutoff), len(original) - len(expected))
        self.assertEqual(len(store), len(expected))
        self.assertEqual(store.count(), len(expected))
        self.assertEqual(store.ranked_expirations, 3)
        self.assertEqual(store.expirations, expiries[3:])
        self.assertEqual(store.column_filter_choices()["expiry"],
                         [expiry.isoformat() for expiry in expiries[3:]])
        self.assertEqual(list(store.iter_ranked()), expected)
        self.assertEqual({row["id"] for row in store.iter_rows()}, expected_ids)
        self.assertEqual({row["id"] for row in store.page(limit=1000)}, expected_ids)
        self.assertEqual(set(store.get_many(original_ids)), expected_ids)
        self.assertEqual(store.count(expiry=expiries[0]), 0)
        self.assertEqual(store.count(column_filters={"expiry": [expiries[0].isoformat()]}), 0)
        for side in ("CALL", "PUT"):
            self.assertEqual(store.count(side=side),
                             sum(row["call_put"] == side for row in expected))
        self.assertEqual(store.counts_by_year(),
                         {year: sum(row["year"] == year for row in expected)
                          for year in (2027, 2028)})
        self.assertEqual(store.count(year=2027),
                         sum(row["year"] == 2027 for row in expected))
        self.assertEqual({row["id"] for row in store.iter_rows(sort_by="YEAR + FILL")}, expected_ids)
        winners = {year: min((row for row in expected if row["year"] == year),
                             key=lambda row: _rank(row, None))
                   for year in {row["year"] for row in expected}}
        self.assertEqual({row["year"]: row for row in store.annual_rows}, winners)
        self.assertEqual({row["year"]: row for row in store.best_by_year()}, winners)
        self.assertEqual(store.annual_ids, {row["id"] for row in winners.values()})
        self.assertEqual(winners[2027]["expiry"], cutoff)

        calculator = MagicMock()
        self.assertFalse(store.add_expiration(expiries[0], rows[:8], calculator))
        calculator.assert_not_called()
        self.assertEqual(store.prune_before(cutoff), 0)
        self.assertEqual(store.prune_before(today), 0)
        self.assertEqual(len(store), len(expected))
        next_cutoff = cutoff + timedelta(days=1)
        self.assertEqual(store.prune_before(next_cutoff),
                         sum(row["expiry"] == cutoff for row in expected))
        self.assertEqual(min(row["expiry"] for row in store.annual_rows), next_cutoff)
        self.assertNotIn(cutoff.isoformat(), store.column_filter_choices()["expiry"])

        store.prune_before(date(2029, 1, 1))
        self.assertEqual(len(store), 0)
        self.assertEqual(store.count(), 0)
        self.assertEqual(store.ranked_expirations, 0)
        self.assertEqual(store.annual_ids, set())
        self.assertEqual(store.annual_rows, [])
        self.assertEqual(store.best_by_year(), [])
        self.assertEqual(store.expirations, [])
        self.assertEqual(store.column_filter_choices()["expiry"], [])
        self.assertEqual(store.get_many(original_ids), {})
        self.assertEqual(list(store.iter_rows()), [])
        self.assertEqual(store.page(), [])
        for invalid in (None, "2027-01-08"):
            with self.assertRaisesRegex(ValueError, "minimum expiration"):
                store.prune_before(invalid)

    def test_minimum_expiry_exports_preserve_call_put_highlights_and_year_scope(self):
        import csv
        import io
        from datetime import timedelta
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        from src.vertical_options_store import VerticalResultStore

        today = date(2026, 12, 24)
        cutoff = today + timedelta(days=7)
        expiries = [today + timedelta(days=days) for days in (0, 1, 6, 7, 8)]
        rows = [self._row(expiry, side, 100 + k,
                         15 - .2 * k if side == "CALL" else 2 + .2 * k)
                for expiry in expiries for side in ("CALL", "PUT") for k in range(4)]
        all_rows, all_annual = scan_vertical_candidates(
            symbol="QQQ", spot_last=110, option_rows=rows, target_breakeven=None,
            max_cost=None, max_per_expiration=None,
        )
        expected = [row for row in all_rows if row["expiry"] >= cutoff]
        metadata = dict(source="E*TRADE", loaded_at=1000, target=None, max_cost=None)
        with patch.object(vo, "_minimum_expiry_date", return_value=cutoff):
            direct_csv = list(csv.DictReader(io.StringIO(vo._qualified_spreads_csv(
                all_rows, all_annual, **metadata))))
            _, direct_xlsx = self._xlsx_export_rows(vo._qualified_spreads_xlsx(
                all_rows, all_annual, **metadata))
            self.assertEqual(len(direct_csv), len(expected))
            self.assertEqual(len(direct_xlsx), len(expected))
            for export in (vo._qualified_store_csv, vo._qualified_store_xlsx):
                store = VerticalResultStore("QQQ", 110, None, None, "NORMAL")
                for expiry in expiries:
                    store.add_expiration(expiry, [row for row in rows if row["expiry"] == expiry],
                                         scan_vertical_candidates)
                payload = export(store, sort_by="YEAR + FILL", **metadata)
                if isinstance(payload, str):
                    exported = [{"values": row} for row in csv.DictReader(io.StringIO(payload))]
                else:
                    _, exported = self._xlsx_export_rows(payload)
                self.assertEqual(len(exported), len(expected))
                self.assertEqual(len(store), len(expected))
                self.assertEqual(store.expirations, expiries[3:])
                self.assertEqual(sum(row["values"]["Annual Best"] == "YES" for row in exported), 2)
                self.assertEqual({row["values"]["Highlight"] for row in exported}, {"GREEN", "RED"})
                self.assertTrue(any(row["values"]["Annual Best"] == "NO" for row in exported))
                for row in exported:
                    values = row["values"]
                    self.assertGreaterEqual(date.fromisoformat(values["Expiration"]), cutoff)
                    self.assertEqual(values["Highlight"], "GREEN" if values["Type"] == "CALL" else "RED")
                    if "styles" in row:
                        color = "A3E635" if values["Type"] == "CALL" else "EA0101"
                        self.assertTrue(row["styles"])
                        self.assertEqual(set(row["styles"]), {(color, "000000")})
                filtered = export(store, sort_by="YEAR + FILL", year=2027,
                                  column_filters={"side": ["PUT"]}, **metadata)
                if isinstance(filtered, str):
                    filtered_rows = list(csv.DictReader(io.StringIO(filtered)))
                else:
                    _, filtered_workbook = self._xlsx_export_rows(filtered)
                    filtered_rows = [row["values"] for row in filtered_workbook]
                self.assertEqual(len(filtered_rows), 6)
                self.assertEqual({row["Highlight"] for row in filtered_rows}, {"RED"})
                self.assertEqual({row["Expiration"][:4] for row in filtered_rows}, {"2027"})
                self.assertEqual(sum(row["Annual Best"] == "YES" for row in filtered_rows), 1)

    def test_scan_skips_short_expiries_and_prunes_restored_cache_without_refetch(self):
        from datetime import timedelta
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        from src.vertical_options_store import VerticalResultStore

        today = date(2027, 1, 1)
        cutoff = today + timedelta(days=7)
        expiries = [today + timedelta(days=days) for days in (0, 1, 6, 7, 8)]
        rows = [self._row(expiry, side, 100 + k,
                         15 - .2 * k if side == "CALL" else 2 + .2 * k)
                for expiry in expiries for side in ("CALL", "PUT") for k in range(4)]
        client = MagicMock(is_offline=False)
        client.get_quote.return_value = {"lastTrade": 110}
        state = {}
        with (patch.object(vo.st, "session_state", state),
              patch.object(vo.st, "progress", return_value=MagicMock()),
              patch.object(vo, "_minimum_expiry_date", return_value=cutoff),
              patch.object(vo, "options_market_client", return_value=client),
              patch.object(vo, "_expirations", return_value=expiries),
              patch.object(vo, "_chain", side_effect=lambda _, symbol, expiry, touch:
                           [row for row in rows if row["expiry"] == expiry]) as chain,
              patch.object(vo, "record_lookup"),
              patch.object(vo, "_SCAN_BATCH_EXPIRATIONS", 99),
              patch.object(vo, "_SCAN_BATCH_SECONDS", 999)):
            fresh = vo._scan_all_years(client, "QQQ", lambda: None)
            self.assertTrue(fresh["scan_complete"])
            self.assertEqual(fresh["expirations"], expiries[3:])
            self.assertEqual([call.args[2] for call in chain.call_args_list], expiries[3:])
            self.assertEqual(fresh["loaded_expirations"], 2)

            old_store = VerticalResultStore("QQQ", 110, None, None, "NORMAL")
            for expiry in expiries:
                old_store.add_expiration(expiry, [row for row in rows if row["expiry"] == expiry],
                                         scan_vertical_candidates)
            restored = {**fresh, "expirations": expiries, "rows": rows,
                        "loaded_expirations": len(expiries), "next_expiry_index": len(expiries),
                        "scan_complete": False, "failed_expirations": [expiries[0]],
                        "result_stores": {(None, None, "NORMAL", 2.0, vo.VERTICAL_PRICING_POLICY): old_store}}
            state["_vo_chain_cache"]["E*TRADE:QQQ"] = restored
            cached = vo._scan_all_years(client, "QQQ", lambda: None)
            self.assertIs(cached, restored)
            self.assertEqual(cached["expirations"], expiries[3:])
            self.assertEqual({row["expiry"] for row in cached["rows"]}, set(expiries[3:]))
            self.assertEqual(cached["loaded_expirations"], 2)
            self.assertEqual(cached["next_expiry_index"], 2)
            self.assertTrue(cached["scan_complete"])
            self.assertEqual(cached["failed_expirations"], [])
            store, annual, _, _ = vo._rank_cached_vertical_chains(cached, None, None, "NORMAL")
            self.assertIs(store, old_store)
            self.assertEqual(store.expirations, expiries[3:])
            self.assertEqual(store.ranked_expirations, 2)
            self.assertEqual(len(annual), 1)
            self.assertEqual(chain.call_count, 2)
            self.assertEqual(client.get_quote.call_count, 1)
            with patch.object(vo, "_minimum_expiry_date", return_value=cutoff + timedelta(days=1)):
                tomorrow = vo._scan_all_years(client, "QQQ", lambda: None)
                store, _, _, _ = vo._rank_cached_vertical_chains(tomorrow, None, None, "NORMAL")
            self.assertEqual(store.expirations, [expiries[-1]])
            self.assertEqual(store.ranked_expirations, 1)
            self.assertEqual(chain.call_count, 2)
            self.assertEqual(client.get_quote.call_count, 1)
            with patch.object(vo, "_expirations", return_value=expiries[:3]):
                with self.assertRaisesRegex(ValueError, "at least 7 days"):
                    vo._scan_all_years(client, "QQQ", lambda: None, refresh=True)
            self.assertEqual(chain.call_count, 2)
            client.preview_order.assert_not_called()
            client.place_order.assert_not_called()

    def test_column_filters_cover_full_store_pages_and_csv_without_target(self):
        import csv
        import io
        from src.vertical_options_store import VerticalResultStore, _rank
        from src.vertical_options_ui import _qualified_store_csv

        expiries = (date(2027, 1, 15), date(2028, 1, 21))
        rows = [self._row(expiry, side, 100 + strike,
                          30 - .3 * strike if side == "CALL" else 5 + .3 * strike)
                for expiry in expiries for side in ("CALL", "PUT")
                for strike in range(22)]
        store = VerticalResultStore("QQQ", 110, None, None, "NORMAL")
        for expiry in expiries:
            store.add_expiration(expiry, [row for row in rows if row["expiry"] == expiry],
                                 scan_vertical_candidates)
        expected, annual = scan_vertical_candidates(
            symbol="QQQ", spot_last=110, option_rows=rows,
            target_breakeven=None, max_cost=None, max_per_expiration=None,
        )
        self.assertEqual(len(expected), 924)
        self.assertEqual(len(store), len(expected))
        self.assertEqual(list(store.iter_ranked()), expected)
        self.assertEqual(store.annual_ids, annual)

        fields = {"buy": "buy_strike", "sell": "sell_strike",
                  "buy_last": "buy_last", "sell_last": "sell_last",
                  "cost": "cost",
                  "ratio": "reward_risk", "profit": "max_profit"}
        for column, field in fields.items():
            values = sorted(row[field] for row in expected)
            lower, upper = values[len(values) // 3], values[2 * len(values) // 3]
            matching = sum(lower <= row[field] <= upper for row in expected)
            self.assertEqual(store.count(column_filters={column: {"min": lower, "max": upper}}),
                             matching, column)
        for column, value, field in (("ticker", "QQQ", "symbol"),
                                     ("side", "PUT", "call_put"),
                                     ("expiry", expiries[1].isoformat(), "expiry"),
                                     ("basis", "LAST*", "basis")):
            matching = sum((row[field].isoformat() if field == "expiry" else row[field]) == value
                           for row in expected)
            self.assertEqual(store.count(column_filters={column: [value]}), matching, column)

        filters = {"side": ["PUT"], "expiry": [expiries[1].isoformat()],
                   "cost": {"max": 500}, "ratio": {"min": 2}}
        matching = list(store.iter_rows(column_filters=filters))
        self.assertEqual(len(matching), 216)
        self.assertEqual(store.count(column_filters=filters), len(matching))
        self.assertEqual(store.page(column_filters=filters, offset=200), matching[200:])
        self.assertEqual(store.page(column_filters=filters, offset=215, limit=1), matching[215:216])
        self.assertEqual([row["id"] for row in store.best_by_year(column_filters=filters)],
                         [min(matching, key=lambda row: _rank(row, None))["id"]])

        exported = list(csv.DictReader(io.StringIO(_qualified_store_csv(
            store, source="E*TRADE", loaded_at=1000, target=None,
            max_cost=None, column_filters=filters,
        ))))
        self.assertEqual(len(exported), len(matching))
        self.assertEqual([float(row["Cost Per Contract ($)"]) for row in exported],
                         [row["cost"] for row in matching])
        self.assertTrue(all(row["Type"] == "PUT"
                            and row["Expiration"] == expiries[1].isoformat()
                            and float(row["Risk Reward (to 1)"]) >= 2
                            for row in exported))
        self.assertTrue(all(row["Target Breakeven ($)"] == "" for row in exported))

    def test_column_filter_defaults_keep_latest_two_expiration_years_and_optional_target(self):
        from src.vertical_options_ui import _default_column_filters, _NO_BREAKEVEN
        expirations = ["2028-01-21", "2027-01-15", "2026-12-18", "2026-06-19",
                       "2027-12-17", "2026-11-20", "2027-06-18", "2026-12-18", "2027-06-18"]
        original = list(expirations)
        latest = ["2027-01-15", "2027-06-18", "2027-12-17", "2028-01-21"]
        for absent in ("", None, "  ", _NO_BREAKEVEN.upper()):
            self.assertEqual(_default_column_filters(expirations, absent), {"expiry": latest})
            self.assertEqual(_default_column_filters([], absent), {"expiry": []})
        self.assertEqual(_default_column_filters(expirations, "$1,234.50"),
                         {"expiry": latest, "breakeven": {"target": 1234.5, "percent": 5.0}})
        self.assertEqual(_default_column_filters(["2028-01-21"], "103"),
                         {"expiry": ["2028-01-21"], "breakeven": {"target": 103, "percent": 5.0}})
        self.assertEqual(_default_column_filters(["2027-12-17", "2027-01-15", "2027-06-18"]),
                         {"expiry": ["2027-01-15", "2027-06-18", "2027-12-17"]})
        self.assertEqual(expirations, original)
        for invalid in ("0", "-1", "inf", "nan", "bad"):
            with self.subTest(target=invalid), self.assertRaises(ValueError):
                _default_column_filters(expirations, invalid)

    def test_both_scroller_protocols_replay_staged_filters_without_old_mode_selections(self):
        import json
        import re
        import shutil
        import subprocess
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is unavailable for scroller protocol verification")
        harness = r'''
const vm=require('vm'),assert=require('assert');
const fixtures=JSON.parse(require('fs').readFileSync(0,'utf8'));
for(const fixture of fixtures){
 const declarations=fixture.match(/let scope=[\s\S]*?(?=function post\()/)[0];
 const constants=fixture.match(/const (HEAD|KEYS|FILTER_KEYS|NUMERIC)=[^\n]+/g).join('\n');
 const functions=fixture.slice(fixture.indexOf('function normalizedFilters('),fixture.indexOf('function updateFilterHeaders('));
 const closePanel=fixture.slice(fixture.indexOf('function closePanel('),fixture.indexOf('function updateTargetAvailability('));
 const listener=fixture.slice(fixture.indexOf('window.addEventListener("message"'),fixture.indexOf('\n});',fixture.indexOf('window.addEventListener("message"'))+4);
 const stubs=`
let receive,messages=[];
const window={addEventListener:(_,callback)=>receive=callback};
const panel={hidden:true},scroll={scrollTop:0,style:{},setAttribute:()=>{}},space={style:{}},empty={style:{}},ROW_HEIGHT=43;
function post(type,props){if(type==='streamlit:setComponentValue')messages.push(props.value);}
function updateTargetAvailability(){} function updateFilterHeaders(){} function syncHeight(){}
function syncNumericInputs(){} function renderPanel(){} function paint(){} function sizeRows(){}
function configureLiveQuotes(){}
`;
 const checks=`
function same(actual,expected){assert.equal(JSON.stringify(actual),JSON.stringify(expected));}
function render(scope,ack,filters,filter_scope='snapshot-a',sort_view='BEST PER YEAR',sort_by='YEAR + FILL'){
 receive({data:{type:'streamlit:render',args:{scope,filter_scope,sort_view,sort_by,sort_key:'all',rows:[],total_rows:0,
 column_filters:filters,filter_choices:{},filter_ack_revision:ack,selected_ids:[],ack_revision:0}}});
}
render('normal',0,{expiry:['2029-01-19']});
selected=new Set(['old-selected']);pendingSelection=new Set(selected);pendingRevision=revision=4;pendingViewport=200;
changeFilters({cost:{max:250}},-1);
assert.equal(messages.length,0);assert.equal(pendingTypedFilter,true);
render('smart',0,{expiry:['2029-01-19']});
assert.equal(messages.length,1);same(messages.at(-1).column_filters,{cost:{max:250}});
assert.equal(messages.at(-1).filter_scope,'snapshot-a');assert.equal(messages.at(-1).scope,'smart');
same(messages.at(-1).selected_ids,[]);assert.equal(messages.at(-1).revision,0);
assert(!Object.hasOwn(messages.at(-1),'viewport_offset'));assert.equal(pendingSelection,null);
render('normal',0,{expiry:['2029-01-19']});
assert.equal(messages.length,2);same(columnFilters,{cost:{max:250}});
render('normal',1,{cost:{max:250}});
assert.equal(pendingFilters,null);assert.equal(messages.length,2);
changeFilters({cost:{max:200}},-1);
render('normal',0,{}); // Old acknowledgement cannot replace the later typed cap.
same(columnFilters,{cost:{max:200}});assert.equal(pendingTypedFilter,true);
render('smart',1,{cost:{max:250}});
assert.equal(messages.length,3);same(messages.at(-1).column_filters,{cost:{max:200}});
assert.equal(messages.at(-1).filter_revision,2);same(messages.at(-1).selected_ids,[]);
render('smart',2,{cost:{max:200}});
assert.equal(pendingFilters,null);assert.equal(messages.length,3);
changeFilters({},-1);
render('normal',2,{cost:{max:200}});
same(messages.at(-1).column_filters,{});assert.equal(messages.at(-1).filter_revision,3);
render('normal',3,{});assert.equal(pendingFilters,null);
changeFilters({side:[]},-1);
render('smart',3,{});
same(messages.at(-1).column_filters,{side:[]});assert.equal(messages.at(-1).filter_revision,4);
render('smart',4,{side:[]});assert.equal(pendingFilters,null);
sortBy='COST';sortDirection='DESC';changeFilters({cost:{max:150}},-1);
render('smart',4,{side:[]},'snapshot-a','ALL QUALIFIED','FILL + TARGET');
assert.equal(sortBy,'FILL + TARGET'); // The visible view retains its own sort.
render('normal',4,{side:[]},'snapshot-a','ALL QUALIFIED','FILL + TARGET');
assert.equal(messages.at(-1).sort_view,'BEST PER YEAR');
assert.equal(messages.at(-1).sort_by,'COST');assert.equal(messages.at(-1).sort_direction,'DESC');
render('normal',5,{cost:{max:150}},'snapshot-a','ALL QUALIFIED','FILL + TARGET');
assert.equal(pendingFilters,null);assert.equal(pendingSort,null);assert.equal(sortBy,'FILL + TARGET');
changeFilters({cost:{max:75}},-1);
const count=messages.length;
render('fresh-normal',0,{expiry:['2030-01-18']},'snapshot-b');
same(columnFilters,{expiry:['2030-01-18']});assert.equal(filterRevision,0);
assert.equal(pendingFilters,null);assert.equal(pendingTypedFilter,false);assert.equal(messages.length,count);
`;
 vm.runInNewContext(stubs+constants+'\n'+declarations+'\n'+functions+'\n'+closePanel+'\n'+listener+'\n'+checks,
 {assert,setTimeout,clearTimeout});
 new vm.Script(fixture.split('<script>')[1].split('</script>')[0]);
}
console.log('PASS both production scroller filter protocols');
'''
        root = Path(__file__).resolve().parents[1]
        fixtures = [(root / "src/components" / f"{prefix}_spread_scroller_v1/index.html").read_text()
                    for prefix in ("vo", "vp")]
        result = subprocess.run([node, "-e", harness], input=json.dumps(fixtures),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS both production scroller", result.stdout)

    def test_live_quote_bridge_polls_visible_rows_without_mutating_table_or_user_messages(self):
        import json
        import shutil
        import subprocess
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is unavailable for live quote bridge verification")
        harness = r'''
const vm=require('vm'),assert=require('assert');
const fixtures=JSON.parse(require('fs').readFileSync(0,'utf8'));
for(const fixture of fixtures){
 let now=1700000000000,nextTimer=0,timers=new Map(),channels=new Map();
 function later(fn,delay=0){const id=++nextTimer;timers.set(id,{fn,at:now+Math.max(0,delay)});return id;}
 function advance(ms){const until=now+ms;let turns=0;while(true){
  const due=[...timers].filter(([,value])=>value.at<=until).sort((a,b)=>a[1].at-b[1].at||a[0]-b[0])[0];
  if(!due)break;assert(++turns<2000,'Timer loop');now=due[1].at;timers.delete(due[0]);due[1].fn();
 }now=until;}
 class BC{constructor(name){this.name=name;this.closed=false;channels.set(name,[...(channels.get(name)||[]),this]);}
  postMessage(data){assert(!this.closed,'Closed BroadcastChannel');for(const peer of channels.get(this.name)||[])if(peer!==this&&!peer.closed){
   const copy=JSON.parse(JSON.stringify(data));later(()=>{if(!peer.closed)peer.onmessage?.({data:copy});});}}
  close(){this.closed=true;}}
 class ClockDate extends Date{constructor(...args){super(...(args.length?args:[now]));}static now(){return now;}}
 function environment(){
  const listeners={},docListeners={},posts=[],observers=[],ids={};let document,clipOverride=null,intersecting=true;
  class Element{
   constructor(tag,id=''){this.tagName=tag.toUpperCase();this.id=id;this.children=[];this.style={};this.dataset={};this.attributes={};this.className='';this.hidden=false;this._text='';this.scrollTop=0;this.clientHeight=86;this.clientWidth=1600;this.offsetWidth=1600;this.offsetHeight=600;
    this.classList={add:(...names)=>{this.className=[...new Set(this.className.split(/\s+/).filter(Boolean).concat(names))].join(' ');},contains:name=>this.className.split(/\s+/).includes(name),toggle:(name,force)=>{const yes=force??!this.classList.contains(name);this.className=this.className.split(/\s+/).filter(item=>item&&item!==name).concat(yes?[name]:[]).join(' ');return yes;}};}
   set textContent(value){this._text=String(value);this.children=[];}get textContent(){return this._text+this.children.map(child=>child.textContent).join('');}
   appendChild(child){if(child.tagName==='FRAGMENT'){for(const item of [...child.children])this.appendChild(item);return child;}child.parentElement=this;this.children.push(child);return child;}
   append(...children){for(const child of children)this.appendChild(child);}
   replaceChildren(...children){this.children=[];this._text='';this.append(...children);}
   setAttribute(key,value){this.attributes[key]=String(value);}getAttribute(key){return this.attributes[key]??null;}removeAttribute(key){delete this.attributes[key];}
   addEventListener(name,handler){(this.listeners??={})[name]=handler;}
   matches(selector){if(selector.startsWith('[data-')){const match=selector.match(/\[data-([^=]+)="([^"]+)"\]/);return match&&this.dataset[match[1].replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]===match[2];}const tag=selector.match(/^[a-z]+/i)?.[0];return(!tag||tag.toUpperCase()===this.tagName)&&[...selector.matchAll(/\.([\w-]+)/g)].every(match=>this.classList.contains(match[1]));}
   querySelectorAll(selector){const output=[];for(const child of this.children){if(child.matches(selector))output.push(child);output.push(...child.querySelectorAll(selector));}return output;}
   querySelector(selector){return this.querySelectorAll(selector)[0]||null;}
   closest(selector){return this.matches(selector)?this:this.parentElement?.closest(selector)||null;}
   contains(target){return target===this||this.children.some(child=>child.contains(target));}
   focus(){document.activeElement=this;}
   getBoundingClientRect(){if(this.id==='scroll')return{top:43,bottom:43+this.clientHeight,left:0,right:1600,width:1600,height:this.clientHeight};
    const row=this.closest('.row');if(row){const top=43+Number(row.dataset.index)*43-ids.scroll.scrollTop;return{top,bottom:top+43,left:1200,right:1400,width:200,height:43};}
    return{top:0,bottom:600,left:0,right:1600,width:1600,height:600};}
  }
  for(const id of ['table','head','scroll','space','visible','empty','filter-panel','vp-filter-toggle'])ids[id]=new Element('div',id);
  ids['filter-panel'].hidden=true;
  document={hidden:false,activeElement:null,documentElement:new Element('html'),getElementById:id=>ids[id],createElement:tag=>new Element(tag),createDocumentFragment:()=>new Element('fragment'),addEventListener:(name,handler)=>{(docListeners[name]??=[]).push(handler);}};
  const window={innerWidth:1600,innerHeight:2000,parent:{postMessage:message=>posts.push(message)},addEventListener:(name,handler)=>{(listeners[name]??=[]).push(handler);}};
  const context={window,document,console,Date:ClockDate,URL,BroadcastChannel:BC,setTimeout:later,clearTimeout:id=>timers.delete(id),getComputedStyle:()=>({getPropertyValue:()=>43}),ResizeObserver:class{observe(){}},IntersectionObserver:class{constructor(callback){this.callback=callback;this.active=false;observers.push(this);}observe(target){this.active=true;this.target=target;if(observers.length>1)later(()=>{if(this.active)this.callback([{isIntersecting:intersecting,intersectionRect:clipOverride||target.getBoundingClientRect()}]);});}disconnect(){this.active=false;}}};
  vm.createContext(context);
  return{context,ids,posts,observers,document,dispatch:(name,data)=>{for(const handler of listeners[name]||[])handler(data);},visibility:hidden=>{document.hidden=hidden;for(const handler of docListeners.visibilitychange||[])handler();},intersect:(yes,bounds=null,notify=true)=>{intersecting=yes;clipOverride=bounds;if(notify)for(const observer of [...observers])if(observer.active)observer.callback([{isIntersecting:yes,intersectionRect:bounds||ids.scroll.getBoundingClientRect()}]);}};
 }
 const main=environment(),bridge=environment();
 let script=fixture.main.split('<script>')[1].split('</script>')[0];
 const at=script.lastIndexOf('})();');
 script=script.slice(0,at)+`globalThis.api={changeFilters,closePanel,visibleQuoteIDs,state:()=>({pendingTypedFilter,filterRevision,pendingFilters,quoteInFlight,quoteRevision,quoteTimer,quoteIntersecting}),setPendingSelection:value=>{pendingSelection=value?new Set(['row-0']):null;},setPendingViewport:value=>{pendingViewport=value;}};`+script.slice(at);
 vm.runInContext(script,main.context);
 vm.runInContext(fixture.bridge.split('<script>')[1].split('</script>')[0],bridge.context);
 const api=main.context.api,rows=Array.from({length:30},(_,index)=>({id:'row-'+index,values:['SPY','CALL','Jan-15-29','100','105','1.20','.20','$200','$102','1:2','$400','MID'],fill_market:{bid:1,mid:2,ask:3,debit:2,estimate:50}}));
 let args={scope:'normal-1',filter_scope:'snapshot',sort_key:'view-1',rows,total_rows:30,row_offset:0,selected_ids:[],ack_revision:0,column_filters:{},filter_choices:{},filter_ack_revision:0,sort_by:'COST',sort_direction:'ASC',sort_view:'BEST PER YEAR',live_quotes_enabled:true,live_quote_channel:'private-test'};
 let update={revision:0,markets:{},retry_seconds:10};
 function renderMain(){main.dispatch('message',{data:{type:'streamlit:render',args}});}
 function renderBridge(){bridge.dispatch('message',{data:{type:'streamlit:render',args:{channel:args.live_quote_channel,scope:args.scope,sort_key:args.sort_key,live_quotes_enabled:true,live_quote_update:update}}});}
 function intersect(yes){main.intersect(yes);}
 const ticks=()=>bridge.posts.filter(message=>message.type==='streamlit:setComponentValue').map(message=>message.value);
 const mainValues=()=>main.posts.filter(message=>message.type==='streamlit:setComponentValue').map(message=>message.value);
 renderMain();renderBridge();intersect(true);advance(0);
 assert.equal(ticks().length,1);assert.equal(mainValues().length,0);
 assert.deepEqual(ticks()[0].quote_ids,['row-0','row-1']);
 assert.deepEqual(Object.keys(ticks()[0]).sort(),['kind','quote_ids','quote_revision','quote_sort_key','scope']);
 const attacker=new BC('private-test');
 for(const bad of [
  {...ticks()[0]},
  {...ticks()[0],scope:'old-scope',quote_revision:999},
  {...ticks()[0],quote_sort_key:'old-sort',quote_revision:999},
  {...ticks()[0],quote_revision:999,quote_ids:Array.from({length:21},(_,index)=>'row-'+index)},
  {...ticks()[0],quote_revision:999,quote_ids:['row-0','row-0']},
 ])attacker.postMessage(bad);
 advance(0);assert.equal(ticks().length,1,'Bridge rejects duplicate, foreign and unbounded requests');
 const first=main.ids.visible.children[0],select=first.querySelector('.select'),cost=first.querySelector('.cost'),cell=first.querySelector('.fill-scale'),panel=main.ids['filter-panel'];
 const oldCost=cost.textContent,oldRows=JSON.stringify(rows),oldScroll=main.ids.scroll.scrollTop;
 const firstMarker=cell.querySelector('.fill-marker'),firstRuler=cell.querySelector('.fill-ruler');
 advance(10000);assert.equal(ticks().length,1,'No overlapping request');
 update={revision:ticks()[0].quote_revision,retry_seconds:10,markets:{'row-0':{bid:1.2,mid:2.2,ask:3.2,estimate:41,status:'REALTIME',as_of:now/1000-2,fetched_at:now/1000,stale:false}}};
 renderBridge();advance(0);
 assert.strictEqual(main.ids.visible.children[0],first);assert.strictEqual(first.querySelector('.select'),select);assert.strictEqual(first.querySelector('.cost'),cost);assert.strictEqual(main.ids['filter-panel'],panel);
 assert.equal(cost.textContent,oldCost);assert.equal(JSON.stringify(rows),oldRows);assert.equal(main.ids.scroll.scrollTop,oldScroll);
 assert(cell.textContent.includes('1.20'));assert(cell.textContent.includes('DEBIT 2.00'));assert(cell.textContent.includes('RT 2s'));
 assert(cell.getAttribute('aria-label').includes('REALTIME'));assert(cell.getAttribute('aria-label').includes('sorting use the scan snapshot'));
 if(fixture.main.includes('transition:left .7s ease')){
  assert.strictEqual(cell.querySelector('.fill-marker'),firstMarker,'Animation retains the marker node');
  assert.strictEqual(cell.querySelector('.fill-ruler'),firstRuler,'Quote update retains the ruler');
  assert.equal(Number.parseFloat(firstMarker.style.left),40,'Debit moves from midpoint to 40% of new market');
 }
 const filled=cell.textContent;
 const oldUpdate=update;update={revision:0,markets:{'row-0':{bid:99,ask:100,status:'REALTIME',as_of:now/1000}},retry_seconds:10};renderBridge();advance(0);assert.equal(cell.textContent,filled,'Old ACK must not replace quotes');update=oldUpdate;
 panel.hidden=false;advance(10000);assert.equal(ticks().length,1,'Open filter menu pauses polling');panel.hidden=true;
 api.changeFilters({cost:{max:150}},-1);advance(10000);assert.equal(ticks().length,1,'Staged edit pauses polling');assert.equal(mainValues().length,0);assert.equal(api.state().pendingTypedFilter,true);
 api.closePanel();assert.equal(mainValues().length,1);assert.equal(mainValues()[0].column_filters.cost.max,150);
 args={...args,column_filters:{cost:{max:150}},filter_ack_revision:api.state().filterRevision};renderMain();advance(0);
 assert.equal(ticks().length,2);assert.equal(mainValues().length,1,'Quotes never use the main widget value');
 update={...update,revision:ticks().at(-1).quote_revision,retry_seconds:10};renderBridge();advance(0);
 api.setPendingSelection(true);advance(10000);assert.equal(ticks().length,2);api.setPendingSelection(false);
 api.setPendingViewport(200);advance(10000);assert.equal(ticks().length,2);api.setPendingViewport(null);
 main.visibility(true);advance(60000);assert.equal(ticks().length,2,'Hidden documents do not poll');main.visibility(false);advance(0);assert.equal(ticks().length,3);
 update={...update,revision:ticks().at(-1).quote_revision};renderBridge();advance(0);
 intersect(false);advance(60000);assert.equal(ticks().length,3,'Offscreen components do not poll');intersect(true);advance(0);assert.equal(ticks().length,4);
 // A lost reply gets a bounded timeout and recovery, never overlapping requests.
 advance(30000);assert.equal(ticks().length,4);advance(29999);assert.equal(ticks().length,4);advance(1);assert.equal(ticks().length,5);
 // Context changes reject old replies and retain a monotonic client nonce.
 const oldScope=args.scope,previousNonce=ticks().at(-1).quote_revision;
 args={...args,scope:'smart-2',sort_key:'view-2'};renderMain();renderBridge();advance(0);
 assert(ticks().at(-1).quote_revision>previousNonce);assert.equal(ticks().at(-1).scope,'smart-2');
 const before=cell.textContent;new BC('private-test').postMessage({kind:'quote_update',scope:oldScope,quote_sort_key:'view-1',update:{revision:999,markets:{'row-0':{bid:88,ask:90}},retry_seconds:10}});advance(0);
 assert(!main.ids.visible.children[0].querySelector('.fill-scale').textContent.includes('88.00'));
 // Broker time, rather than fetch time, controls the visible age and status.
 const currentCell=main.ids.visible.children[0].querySelector('.fill-scale');
 for(const [status,age,stale,label] of [['DELAYED',900,false,'DLY 15m'],['CLOSING',3600,false,'CLOSE 1h'],['UNKNOWN',2,false,'N/A 2s'],['REALTIME',40,false,'STALE 40s'],['REALTIME',2,true,'STALE 2s']]){
  update={revision:ticks().at(-1).quote_revision,retry_seconds:30,markets:{'row-0':{bid:1.3,mid:2.3,ask:3.3,estimate:35,status,as_of:now/1000-age,fetched_at:now/1000,stale}}};
  renderBridge();advance(0);assert(currentCell.textContent.includes(label),currentCell.textContent);
 }
 if(fixture.main.includes('transition:left .7s ease')){
  update={revision:ticks().at(-1).quote_revision,retry_seconds:30,markets:{'row-0':{bid:1.3,mid:2.3,ask:3.3,status:'DELAYED',as_of:now/1000-900,fetched_at:now/1000-31,stale:false}}};
  renderBridge();advance(0);assert(currentCell.textContent.includes('STALE 15m'),'A stalled delayed feed remains visibly stale');
 }
 const countBeforeBackoff=ticks().length;advance(29999);assert.equal(ticks().length,countBeforeBackoff);advance(1);assert.equal(ticks().length,countBeforeBackoff+1);
 // An unavailable bridge marks old quotes honestly; reconnecting the same
 // channel must reopen it and resume without touching the user value channel.
 new BC('private-test').postMessage({kind:'quote_ready',scope:args.scope,quote_sort_key:args.sort_key,enabled:false});advance(0);
 assert(currentCell.textContent.includes('STALE'));
 const disabledCount=ticks().length;advance(60000);assert.equal(ticks().length,disabledCount);
 args={...args,live_quotes_enabled:false};renderMain();advance(0);
 assert(main.ids.visible.children[0].querySelector('.fill-scale').textContent.includes('SNAP'));
 args={...args,live_quotes_enabled:true};renderMain();renderBridge();advance(0);
 assert(ticks().length>disabledCount,'Same-channel reconnect resumes the bridge');
 // Parent clipping can change without crossing the persistent observer's
 // zero threshold. Every due poll must obtain a fresh intersection sample.
 update={...update,revision:ticks().at(-1).quote_revision,retry_seconds:10};renderBridge();advance(0);
 main.ids.scroll.clientHeight=43*12;renderMain();
 main.intersect(true,{top:43,bottom:86,left:0,right:1600,width:1600,height:43});
 advance(10000);assert.equal(ticks().at(-1).quote_ids.length,1);
 update={...update,revision:ticks().at(-1).quote_revision,retry_seconds:10};renderBridge();advance(0);
 main.intersect(true,{top:43,bottom:559,left:0,right:1600,width:1600,height:516},false);
 advance(10000);assert.equal(ticks().at(-1).quote_ids.length,12,'Fresh sample includes newly revealed rows without a threshold crossing');
 assert(ticks().at(-1).quote_ids.includes('row-11'));
 // A large viewport is still capped at twenty IDs, excluding overscan rows.
 main.ids.scroll.clientHeight=43*30;renderMain();intersect(true);assert.equal(api.visibleQuoteIDs().length,20);
 // Unsupported BroadcastChannel leaves ordinary snapshot rendering available.
 const unsupported=environment();delete unsupported.context.BroadcastChannel;vm.runInContext(fixture.main.split('<script>')[1].split('</script>')[0],unsupported.context);unsupported.dispatch('message',{data:{type:'streamlit:render',args}});
 assert(unsupported.ids.visible.children[0].querySelector('.fill-scale').textContent.includes('SNAP'));
 if(fixture.prefix==='vo'){
  const batchMain=environment(),batchBridge=environment();
  vm.runInContext(script,batchMain.context);
  vm.runInContext(fixture.bridge.split('<script>')[1].split('</script>')[0],batchBridge.context);
  const batchArgs={...args,scope:'coalesced',sort_key:'coalesced-view',live_quote_channel:'coalesced-test'};
  batchMain.dispatch('message',{data:{type:'streamlit:render',args:batchArgs}});
  const batchTicks=()=>batchBridge.posts.filter(message=>message.type==='streamlit:setComponentValue').map(message=>message.value);
  function batchReply(revision){batchBridge.dispatch('message',{data:{type:'streamlit:render',args:{channel:'coalesced-test',scope:batchArgs.scope,sort_key:batchArgs.sort_key,live_quotes_enabled:true,live_quote_update:{revision,markets:{},retry_seconds:10}}}});}
  function coalesced(states){
   batchMain.intersect(states.at(-1),null,false);
   batchMain.observers[0].callback(states.map((yes,index)=>({target:batchMain.ids.scroll,time:index,isIntersecting:yes,intersectionRect:batchMain.ids.scroll.getBoundingClientRect()})));
  }
  batchReply(0);coalesced([false,true]);advance(0);
  assert.equal(batchTicks().length,1,'Coalesced hidden-to-visible delivery starts live polling');
  assert.equal(batchMain.context.api.state().quoteIntersecting,true);
  assert.notEqual(batchMain.context.api.state().quoteTimer,null);
  batchReply(batchTicks()[0].quote_revision);advance(0);
  coalesced([true,false]);
  assert.equal(batchMain.context.api.state().quoteIntersecting,false);
  assert.equal(batchMain.context.api.state().quoteTimer,null,'Coalesced visible-to-hidden delivery cancels the pending timer');
  advance(10000);assert.equal(batchTicks().length,1,'Hidden delivery prevents the next due quote request');
  coalesced([false,true]);advance(0);
  assert.equal(batchTicks().length,2,'A later coalesced visible delivery resumes polling');
 }
}
console.log('PASS both live quote bridges, visible polling, pending edits and in-place quote cells');
'''
        root = Path(__file__).resolve().parents[1]
        bridge = (root / "src/components/vertical_quote_bridge_v1/index.html").read_text()
        fixtures = [{"prefix": prefix, "main": (root / "src/components" / f"{prefix}_spread_scroller_v1/index.html").read_text(),
                     "bridge": bridge} for prefix in ("vo", "vp")]
        result = subprocess.run([node, "-e", harness], input=json.dumps(fixtures),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS both live quote bridges", result.stdout)

    def test_renderer_column_filters_refresh_pricing_and_memory_in_one_update(self):
        from uuid import uuid4
        from streamlit.testing.v1 import AppTest
        import src.vertical_options_ui as vo

        # AppTest can rerun the fragment without re-executing the source's
        # top-level `with` block. Keep its fixture hooks active for the whole
        # test, then restore each production function even if an assertion fails.
        fixture_hooks = (
            "_SPREAD_SCROLL_COMPONENT", "_PRICING_PREFERENCE_COMPONENT",
            "hydrate_gex_snapshots", "_cboe_wall_markup",
            "_ticker_quote_preview", "_scan_all_years",
        )
        for hook in fixture_hooks:
            self.addCleanup(setattr, vo, hook, getattr(vo, hook))

        source = '''
from datetime import date
import time
import streamlit as st
import src.vertical_options_ui as vo

vault = "FIXTURE_VAULT"
class FixtureBroker:
    is_offline = False
    def get_balance(self, key):
        st.session_state.setdefault("fixture_reads", []).append(("balance", key))
        return {"Computed": {"cashAvailableForInvestment": 1000}}
    def cache_age(self, *args):
        return 0
    def __getattr__(self, name):
        st.session_state.setdefault("fixture_reads", []).append(("unexpected", name))
        raise AssertionError("Unexpected broker method: " + name)

def snapshot(scan_id):
    expiries = [date(year, 1, 15) for year in range(2026 + scan_id, 2029 + scan_id)]
    rows = []
    for expiry in expiries:
        for side in ("CALL", "PUT"):
            for strike in range(5):
                price = 2 - .2 * strike if side == "CALL" else .3 + .2 * strike
                rows.append({"expiry": expiry, "call_put": side, "strike": 100 + strike,
                             "last": price, "bid": price - .01, "ask": price + .01,
                             "osi": f"QQQ{expiry:%y%m%d}{side[0]}{(100 + strike) * 1000:08d}"})
    return {"scan_id": scan_id, "loaded_at": time.time(), "symbol": "QQQ",
            "source": "E*TRADE", "spot": 110, "name": "Fixture QQQ",
            "expirations": expiries, "loaded_expirations": len(expiries), "rows": rows,
            "errors": [], "failed_expirations": [], "next_expiry_index": len(expiries),
            "scan_complete": True, "result_stores": {}}

def component(**args):
    st.session_state["fixture_component_args"] = args
    update = st.session_state.pop("fixture_component_update", None)
    if update is not None:
        st.session_state["fixture_consumed_updates"] = st.session_state.get("fixture_consumed_updates", 0) + 1
    return update

def refresh(client, symbol, touch, *, refresh=False):
    st.session_state.setdefault("fixture_scan_calls", []).append((symbol, refresh))
    raw = snapshot(st.session_state["vo_scan_result"]["raw_scan_id"] + 1
                   if "vo_scan_result" in st.session_state else 2)
    st.session_state["_vo_chain_cache"] = {"E*TRADE:QQQ": raw}
    return raw

restoring = st.session_state.get("fixture_restore_only", False)
st.session_state.setdefault("etrade_accounts", [
    {"accountIdKey": "fixture-a", "accountId": "12345474", "accountDesc": "Raj"}])
st.session_state.setdefault("_vo_workspace_ready", vault)
st.session_state.setdefault("_vo_pricing_mode_hydrated", True)
st.session_state.setdefault("_vo_pricing_mode_preference", "SMART FILL" if restoring else "NORMAL")
if not restoring and "vo_scan_result" not in st.session_state and not st.session_state.get("_vo_scan_pending"):
    raw = snapshot(1)
    store, annual, _, _ = vo._rank_cached_vertical_chains(raw, None, None, "NORMAL")
    st.session_state["_vo_chain_cache"] = {"E*TRADE:QQQ": raw}
    st.session_state["vo_symbol_value"] = "QQQ"
    st.session_state["vo_scan_result"] = {
        "symbol": "QQQ", "source": "E*TRADE", "spot": 110, "target": None,
        "max_cost": None, "min_reward_risk": 2, "pricing_mode": "NORMAL",
        "pricing_policy": vo.VERTICAL_PRICING_POLICY,
        "raw_scan_id": 1, "scope": "initial-scope", "loaded_at": raw["loaded_at"],
        "candidates": store, "annual_ids": annual, "listed_years": 3,
        "loaded_expirations": 3, "listed_expirations": 3, "contract_count": len(raw["rows"]),
        "ranked_expirations": 3, "scan_complete": True, "errors": []}
vo._SPREAD_SCROLL_COMPONENT = component
vo._PRICING_PREFERENCE_COMPONENT = lambda **kwargs: None
vo.hydrate_gex_snapshots = lambda *args, **kwargs: False
vo._cboe_wall_markup = lambda *args, **kwargs: "<span></span>"
vo._ticker_quote_preview = lambda *args, **kwargs: {"last": 110, "name": "Fixture QQQ"}
vo._scan_all_years = refresh
vo.render_vertical_options(FixtureBroker(), lambda: None, vault_key=vault)
'''.replace("FIXTURE_VAULT", "filter-renderer-" + uuid4().hex)
        app = AppTest.from_string(source, default_timeout=15).run()
        self.assertFalse(app.exception)
        self.assertEqual([field.label for field in app.text_input],
                         ["Ticker", "MIN RISK:REWARD 1:"])
        args = app.session_state["fixture_component_args"]
        self.assertEqual(args["column_filters"], {"expiry": ["2028-01-15", "2029-01-15"]})
        self.assertEqual(args["total_rows"], 40)
        self.assertEqual(len(app.session_state["vo_scan_result"]["candidates"]), 60)

        filters = {"expiry": ["2028-01-15", "2029-01-15"], "side": ["CALL"],
                   "breakeven": {"target": 101.5, "percent": 1.0}}
        app.session_state["fixture_component_update"] = {
            "scope": args["scope"], "column_filters": filters, "filter_revision": 1,
            "selected_ids": [], "revision": 0, "sort_by": "FILL + TARGET", "sort_direction": "ASC"}
        app.run()
        self.assertFalse(app.exception)
        args = app.session_state["fixture_component_args"]
        self.assertEqual(args["column_filters"], filters)
        self.assertEqual(args["filter_ack_revision"], 1)
        self.assertEqual(app.session_state["fixture_consumed_updates"], 1)
        self.assertGreater(args["total_rows"], 0)
        self.assertLess(args["total_rows"], 40)
        self.assertEqual(app.session_state["vo_target_breakeven"], "101.5")
        self.assertEqual(app.session_state["_vo_manual_targets"]["QQQ"], "101.5")

        # An old policy must migrate even without a mode toggle, preserving
        # snapshot/filter identity while discarding old computed prices/reviews.
        previous = app.session_state["vo_scan_result"]
        old_store = previous["candidates"]
        raw = app.session_state["_vo_chain_cache"]["E*TRADE:QQQ"]
        raw["result_stores"] = {
            (*policy[:-1], "desktop-quote-policy-v2"): value
            for policy, value in raw["result_stores"].items()}
        app.session_state["vo_scan_result"] = {**previous, "pricing_policy": "desktop-quote-policy-v2"}
        app.session_state["vo_review_bundle"] = {"fingerprint": "legacy"}
        app.session_state["_vo_order_candidate"] = "legacy"
        old_scope, old_filter_scope = args["scope"], args["filter_scope"]
        app.run()
        self.assertFalse(app.exception)
        args = app.session_state["fixture_component_args"]
        migrated = app.session_state["vo_scan_result"]
        self.assertEqual(migrated["pricing_policy"], "desktop-quote-policy-v3")
        self.assertEqual(migrated["pricing_mode"], "NORMAL")
        self.assertEqual(migrated["raw_scan_id"], previous["raw_scan_id"])
        self.assertEqual(migrated["loaded_at"], previous["loaded_at"])
        self.assertIsNot(migrated["candidates"], old_store)
        self.assertNotEqual(args["scope"], old_scope)
        self.assertEqual(args["filter_scope"], old_filter_scope)
        self.assertEqual(args["column_filters"], filters)
        self.assertNotIn("vo_review_bundle", app.session_state)
        self.assertNotIn("_vo_order_candidate", app.session_state)
        self.assertNotIn("fixture_scan_calls", app.session_state)
        original_scope = args["scope"]

        app.toggle(key="vo_smart_fill").set_value(True).run()
        self.assertFalse(app.exception)
        args = app.session_state["fixture_component_args"]
        self.assertNotEqual(args["scope"], original_scope)
        self.assertEqual(app.session_state["vo_scan_result"]["raw_scan_id"], 1)
        self.assertEqual(app.session_state["vo_scan_result"]["pricing_mode"], "SMART FILL")
        self.assertEqual(args["column_filters"], filters)
        self.assertEqual(args["filter_ack_revision"], 1)
        self.assertNotIn("fixture_scan_calls", app.session_state)

        next(button for button in app.button if button.label == "SCAN ALL YEARS").click().run()
        self.assertFalse(app.exception)
        args = app.session_state["fixture_component_args"]
        fresh_filters = {"expiry": ["2029-01-15", "2030-01-15"],
                         "breakeven": {"target": 101.5, "percent": 5.0}}
        self.assertEqual(app.session_state["vo_scan_result"]["raw_scan_id"], 2)
        self.assertEqual(args["column_filters"], fresh_filters)
        self.assertEqual(app.session_state["fixture_scan_calls"], [("QQQ", True)])
        restored = AppTest.from_string(source, default_timeout=15)
        restored.session_state["fixture_restore_only"] = True
        restored.run()
        self.assertFalse(restored.exception)
        self.assertEqual(restored.session_state["fixture_component_args"]["column_filters"], fresh_filters)
        self.assertEqual(restored.session_state["vo_target_breakeven"], "101.5")

        app.session_state["fixture_component_update"] = {
            "scope": args["scope"], "column_filters": {"expiry": []}, "filter_revision": 1,
            "selected_ids": [], "revision": 0}
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state["fixture_component_args"]["total_rows"], 0)
        self.assertEqual(app.session_state["vo_target_breakeven"], "")
        restored_empty = AppTest.from_string(source, default_timeout=15)
        restored_empty.session_state["fixture_restore_only"] = True
        restored_empty.run()
        self.assertFalse(restored_empty.exception)
        self.assertEqual(restored_empty.session_state["fixture_component_args"]["column_filters"], {"expiry": []})
        self.assertEqual(restored_empty.session_state["fixture_component_args"]["total_rows"], 0)
        self.assertEqual(restored_empty.session_state["_vo_manual_targets"].get("QQQ", ""), "")
        for session in (app, restored, restored_empty):
            self.assertTrue(all(read[0] == "balance" for read in session.session_state["fixture_reads"]))

    def test_breakeven_menu_target_ranks_complete_store_without_mutating_scan(self):
        import csv
        import io
        from src.vertical_options_store import VerticalResultStore, _rank
        from src.vertical_options_ui import _qualified_store_csv, _sort_qualified_spreads

        expiries = (date(2027, 1, 15), date(2028, 1, 21))
        rows = [self._row(expiry, side, 100 + strike,
                          30 - .3 * strike if side == "CALL" else 5 + .3 * strike)
                for expiry in expiries for side in ("CALL", "PUT")
                for strike in range(22)]
        store = VerticalResultStore("QQQ", 110, 110, None, "NORMAL")
        for expiry in expiries:
            store.add_expiration(expiry, [row for row in rows if row["expiry"] == expiry],
                                 scan_vertical_candidates)
        retained = list(store.iter_ranked())
        original_annual = store.annual_ids
        with store._connect() as db:
            original_distances = db.execute("SELECT id, distance FROM spreads ORDER BY id").fetchall()
        for target in (103.0, 118.5, None, 110.0):
            filters = {"breakeven": {"target": target, "percent": 100}}
            self.assertEqual(store.effective_target(filters), target)
            self.assertEqual(store.count(column_filters=filters), len(retained))
            self.assertEqual(store.counts_by_year(column_filters=filters),
                             {year: sum(row["year"] == year for row in retained)
                              for year in (2027, 2028)})
            for sort_by in ("FILL + TARGET", "TARGET DISTANCE"):
                for direction in ("ASC", "DESC"):
                    ordered = _sort_qualified_spreads(retained, sort_by, direction, target)
                    self.assertEqual(list(store.iter_rows(sort_by=sort_by, direction=direction,
                                                         column_filters=filters)), ordered)
                    self.assertEqual(store.page(sort_by=sort_by, direction=direction,
                                                column_filters=filters, offset=800), ordered[800:1000])
            yearly = sorted(retained, key=lambda row: (row["year"], _rank(row, target)))
            self.assertEqual(list(store.iter_rows(sort_by="YEAR + FILL", column_filters=filters)), yearly)
            winners = {year: min((row for row in retained if row["year"] == year),
                                 key=lambda row: _rank(row, target))
                       for year in (2027, 2028)}
            self.assertEqual({row["year"]: row for row in store.best_by_year(column_filters=filters)},
                             winners)
            exported = list(csv.DictReader(io.StringIO(_qualified_store_csv(
                store, source="E*TRADE", loaded_at=1000, target=target, max_cost=None,
                column_filters=filters, sort_by="YEAR + FILL",
            ))))
            self.assertEqual([float(row["Breakeven ($)"]) for row in exported],
                             [row["breakeven"] for row in yearly])
            self.assertEqual(sum(row["Annual Best"] == "YES" for row in exported), 2)
            self.assertEqual(store.target, 110)
            self.assertEqual(store.annual_ids, original_annual)
        self.assertEqual(len(store), len(retained))
        self.assertEqual(list(store.iter_ranked()), retained)
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT id, distance FROM spreads ORDER BY id").fetchall(),
                             original_distances)

        indexed = dict(store._indexes)
        for target in (104, 105, 106):
            store.page(column_filters={"breakeven": {"target": target, "percent": 100}}, sort_by="YEAR + FILL")
        self.assertEqual(store._indexes, indexed)
        filters = {"breakeven": {"target": 118.5, "percent": 5}, "side": ["CALL"]}
        matching = [row for row in retained if abs(row["breakeven"] - 118.5) <= 118.5 * .05 + 1e-8
                    and row["call_put"] == "CALL"]
        self.assertEqual(store.count(column_filters=filters), len(matching))
        within_range = [row for row in matching if abs(row["breakeven"] - 118.5) <= 1 + 1e-8]
        self.assertEqual(store.count(column_filters=filters, max_distance=1), len(within_range))

    def test_breakeven_menu_target_validation_and_explicit_clear(self):
        from src.vertical_options_store import VerticalResultStore
        store = VerticalResultStore("QQQ", 110, 110, None, "NORMAL")
        self.assertEqual(store.effective_target(), 110)
        self.assertEqual(store.effective_target({"breakeven": {"min": 100}}), 110)
        self.assertIsNone(store.effective_target({"breakeven": {"target": None}}))
        self.assertIsNone(store.effective_target({"breakeven": {"target": ""}}))
        self.assertEqual(store.effective_target({"breakeven": {"target": "105.5"}}), 105.5)
        for invalid in (0, -1, True, float("nan"), float("inf"), "bad", {},
                        "100); DROP TABLE spreads;--"):
            filters = {"breakeven": {"target": invalid}}
            with self.subTest(target=invalid):
                for query in (store.count, store.page, store.best_by_year):
                    with self.assertRaisesRegex(ValueError, "Invalid breakeven target"):
                        query(column_filters=filters)
                with self.assertRaisesRegex(ValueError, "Invalid breakeven target"):
                    list(store.iter_rows(column_filters=filters))
        with self.assertRaisesRegex(ValueError, "Invalid numeric column filter"):
            store.count(column_filters={"cost": {"target": 100}})
        self.assertEqual(store.count(), 0)

    def test_breakeven_target_percentage_and_indicative_fill_score(self):
        from src.vertical_options_store import VerticalResultStore, indicative_fill_score
        expiry = date(2028, 1, 21)
        contracts = [self._row(expiry, "CALL", 100 + i, 30 - i * .3)
                     for i in range(6)]
        store = VerticalResultStore("QQQ", 110, None, None, "NORMAL")
        store.add_expiration(expiry, contracts, scan_vertical_candidates)
        original = list(store.iter_ranked())
        self.assertTrue(original)
        target = original[0]["breakeven"]
        # Shared store must preserve Verti Phone's target-only and MIN/MAX rules.
        self.assertEqual(store.count(column_filters={"breakeven": {"target": target}}),
                         len(original))
        legacy = {"breakeven": {"target": target,
                                "min": target - .01, "max": target + .01}}
        expected_legacy = sum(abs(row["breakeven"] - target) <= .01 + 1e-8
                              for row in original)
        self.assertEqual(store.count(column_filters=legacy), expected_legacy)
        for percent in (0, 5, 20, 100):
            eligible = [row for row in original if
                        abs(row["breakeven"] - target) <= target * percent / 100 + 1e-8]
            filters = {"breakeven": {"target": target, "percent": percent}}
            self.assertEqual(store.count(column_filters=filters), len(eligible))
            self.assertEqual({r["id"] for r in store.iter_rows(column_filters=filters)},
                             {r["id"] for r in eligible})
        self.assertEqual(len(store), len(original))
        for invalid in (-1, 101, float("inf"), "oops", None, True):
            with self.subTest(percent=invalid), self.assertRaises(ValueError):
                store.count(column_filters={"breakeven": {"target": target, "percent": invalid}})
        quote = {"spread_bid": 1, "spread_mid": 1.5, "spread_ask": 2,
                 "debit": 1, "orderable": True}
        self.assertEqual(indicative_fill_score(quote), 5)
        quote["debit"] = 1.5
        self.assertEqual(indicative_fill_score(quote), 50)
        quote["debit"] = 2
        self.assertEqual(indicative_fill_score(quote), 95)
        quote["orderable"] = False
        self.assertIsNone(indicative_fill_score(quote))
        quote["orderable"] = True
        quote["spread_ask"] = quote["spread_bid"]
        self.assertIsNone(indicative_fill_score(quote))

    def test_disk_store_rolls_back_failed_expiration_and_cleans_up(self):
        import gc
        import weakref
        from src.vertical_options_store import VerticalResultStore
        expiry = date(2027, 1, 15)
        rows = [self._row(expiry, side, 100 + k, 15 - .2 * k if side == "CALL" else 2 + .2 * k)
                for side in ("CALL", "PUT") for k in range(30)]
        store = VerticalResultStore("QQQ", 110, 110, None, "NORMAL")
        def fail_after_flush(**kwargs):
            sink = kwargs.pop("candidate_sink")
            count = 0
            def failing_sink(row):
                nonlocal count
                sink(row)
                count += 1
                if count == 600:
                    raise RuntimeError("source failed mid-expiration")
            return scan_vertical_candidates(**kwargs, candidate_sink=failing_sink)
        with self.assertRaisesRegex(RuntimeError, "mid-expiration"):
            store.add_expiration(expiry, rows, fail_after_flush)
        self.assertEqual(len(store), 0)
        self.assertEqual(store.count(side="CALL"), 0)
        self.assertEqual(store.annual_ids, set())
        store.add_expiration(expiry, rows, scan_vertical_candidates)
        self.assertEqual(len(store), 870)
        directory = store.path.parent
        reference = weakref.ref(store)
        del store
        gc.collect()
        self.assertIsNone(reference())
        self.assertFalse(directory.exists())

    def test_incremental_ranking_matches_full_scan_and_only_prices_new_expiries(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        expiries = [date(2027, 1, 15), date(2027, 6, 18), date(2028, 1, 21)]
        rows = [self._row(expiry, side, 100 + k, 10 - .2 * k if side == "CALL" else 2 + .2 * k,
                          bid=9.98 - .2 * k if side == "CALL" else 1.98 + .2 * k,
                          ask=10.02 - .2 * k if side == "CALL" else 2.02 + .2 * k)
                for expiry in expiries for side in ("CALL", "PUT") for k in range(8)]
        raw = {"symbol": "QQQ", "spot": 103, "rows": rows[:16]}
        with (patch.object(vo.st, "progress", return_value=MagicMock()),
              patch.object(vo, "scan_vertical_candidates", wraps=scan_vertical_candidates) as calculate):
            first = vo._rank_cached_vertical_chains(raw, 103, None, "NORMAL")
            self.assertEqual(calculate.call_count, 1)
            raw["rows"] = rows
            complete = vo._rank_cached_vertical_chains(raw, 103, None, "NORMAL")
            self.assertEqual(calculate.call_count, 3)
            self.assertEqual(vo._rank_cached_vertical_chains(raw, 103, None, "NORMAL"), complete)
            self.assertEqual(calculate.call_count, 3)
            for mode in ("SMART FILL", "NORMAL"):
                actual = vo._rank_cached_vertical_chains(raw, 103, None, mode)
                expected = scan_vertical_candidates(symbol="QQQ", spot_last=103, option_rows=rows,
                    target_breakeven=103, max_cost=None, max_per_expiration=None,
                    pricing_mode=mode, desktop_fast_fill=True)
                self.assertEqual((list(actual[0].iter_ranked()), actual[1]), expected)
            self.assertEqual(calculate.call_count, 6)  # NORMAL reused after SMART.
            self.assertTrue(set(first[1]).issubset(complete[0].get_many(first[1])))
            vo._rank_cached_vertical_chains(raw, 104, 100, "NORMAL")
            self.assertEqual(calculate.call_count, 9)
            self.assertEqual(len(raw["result_stores"]), 2)

    def test_incremental_ranking_retains_every_pair_as_universe_grows(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        expiries = [date(2027, 1, 15), date(2028, 1, 21)]
        rows = [self._row(expiry, side, 100 + k, 10 - .2 * k if side == "CALL" else 2 + .2 * k)
                for expiry in expiries for side in ("CALL", "PUT") for k in range(8)]
        raw = {"symbol": "QQQ", "spot": 103, "rows": rows[:16]}
        with (patch.object(vo.st, "progress", return_value=MagicMock()),
              patch.object(vo, "scan_vertical_candidates", wraps=scan_vertical_candidates) as calculate):
            self.assertIsNone(vo._rank_cached_vertical_chains(raw, 103, None, "NORMAL")[2])
            raw["rows"] = rows
            actual = vo._rank_cached_vertical_chains(raw, 103, None, "NORMAL")
            self.assertEqual(calculate.call_count, 2)
            self.assertEqual(actual[2:], (None, 112))
            expected = scan_vertical_candidates(symbol="QQQ", spot_last=103, option_rows=rows,
                target_breakeven=103, max_cost=None, max_per_expiration=None)
            self.assertEqual((list(actual[0].iter_ranked()), actual[1]), expected)

    def test_capped_ranking_preserves_full_scan_winners_and_exact_top_rows(self):
        import random
        rng = random.Random(2031)
        rows = []
        for expiry in (date(2027, 1, 15), date(2027, 6, 18), date(2028, 1, 21)):
            for side in ("CALL", "PUT"):
                for k in range(20):
                    last = 12 - .3 * k if side == "CALL" else 2 + .3 * k
                    rows.append(self._row(expiry, side, 100 + k, last,
                        bid=last - rng.uniform(.01, .08), ask=last + rng.uniform(.01, .08)))
        rng.shuffle(rows)
        for mode in ("NORMAL", "SMART FILL"):
            args = dict(symbol="QQQ", spot_last=110, option_rows=rows,
                        target_breakeven=110, max_cost=None, pricing_mode=mode)
            all_rows, all_winners = scan_vertical_candidates(**args, max_per_expiration=None)
            counts = {}
            expected = []
            for row in all_rows:
                count = counts.get(row["expiry"], 0)
                if count < 7:
                    expected.append(row)
                    counts[row["expiry"]] = count + 1
            actual, winners = scan_vertical_candidates(**args, max_per_expiration=7)
            self.assertEqual(actual, expected)
            self.assertEqual(winners, all_winners)

    def test_pair_count_never_caps_even_massive_universes(self):
        from src.vertical_options_ui import _safe_vertical_pair_limit
        expiry = date(2027, 1, 15)
        small = [
            {"expiry": expiry, "call_put": side, "strike": float(k), "osi": f"{side}{k}"}
            for side in ("CALL", "PUT") for k in range(1, 11)
        ]
        self.assertEqual(_safe_vertical_pair_limit(small), (None, 90))
        # One very liquid expiration: 500 strikes on both sides.
        massive = [
            {"expiry": expiry, "call_put": side, "strike": float(k), "osi": f"{side}{k}"}
            for side in ("CALL", "PUT") for k in range(1, 501)
        ]
        self.assertEqual(_safe_vertical_pair_limit(massive), (None, 249500))
        massive.append(dict(massive[0]))  # duplicate transport row not double-counted
        self.assertEqual(_safe_vertical_pair_limit(massive), (None, 249500))

    def test_auto_continuation_finishes_same_snapshot_without_broker_orders(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        expiries = [date(2027, month, 15) for month in (1, 2, 3)]
        client = MagicMock()
        client.is_offline = False
        client.get_quote.return_value = {"lastTrade": 100}
        def chain(client, symbol, expiry, touch):
            return [self._row(expiry, "CALL", 100, 1.2), self._row(expiry, "CALL", 105, .2)]
        state = {"_vo_checked_spreads": {"ids": {"preserve-me"}}}
        with (patch.object(vo.st, "session_state", state),
              patch.object(vo.st, "progress", return_value=MagicMock()),
              patch.object(vo, "options_market_client", return_value=client),
              patch.object(vo, "quote_summary", return_value={"description": "Test"}),
              patch.object(vo, "find_number", return_value=100),
              patch.object(vo, "_expirations", return_value=expiries) as get_expiries,
              patch.object(vo, "_chain", side_effect=chain) as get_chain,
              patch.object(vo, "record_lookup"), patch.object(vo, "_SCAN_BATCH_EXPIRATIONS", 1)):
            raw = vo._scan_all_years(client, "QQQ", lambda: None)
            store, annual, _, _ = vo._rank_cached_vertical_chains(raw, 100, None, "NORMAL")
            result = {"symbol": "QQQ", "source": "E*TRADE", "raw_scan_id": raw["scan_id"],
                      "loaded_at": raw["loaded_at"], "scope": "stable", "target": 100,
                      "max_cost": None, "pricing_mode": "NORMAL", "candidates": store,
                      "annual_ids": annual, "scan_complete": False}
            original_time = result["loaded_at"]
            for _ in range(2):
                result = vo._continue_vertical_scan(result, client, lambda: None)
            self.assertTrue(result["scan_complete"])
            self.assertEqual(result["next_expiry_index"], 3)
            self.assertEqual(result["loaded_at"], original_time)
            self.assertEqual(result["scope"], "stable")
            self.assertEqual(len(result["candidates"]), 3)
            self.assertEqual(get_chain.call_count, 3)
            self.assertEqual(get_expiries.call_count, 1)
            self.assertEqual(client.get_quote.call_count, 1)
            self.assertEqual(state["_vo_checked_spreads"]["ids"], {"preserve-me"})
            client.preview_order.assert_not_called()
            client.place_order.assert_not_called()
            with patch.object(vo.time, "time", return_value=original_time + 301):
                historical = vo._continue_vertical_scan(result, client, lambda: None)
                self.assertTrue(historical["scan_complete"])
                self.assertEqual(historical["loaded_at"], original_time)
                # Historical cached ranking is allowed; acquiring missing chains is not.
                state["_vo_chain_cache"]["E*TRADE:QQQ"]["scan_complete"] = False
                with self.assertRaisesRegex(ValueError, "EXPIRED"):
                    vo._continue_vertical_scan(result, client, lambda: None)
            self.assertEqual(get_chain.call_count, 3)

    def test_chain_scan_returns_partial_result_and_resumes_without_refetch(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        expiries = [date(2027, i, 15) for i in (1, 2, 3)]
        client = MagicMock()
        client.is_offline = False
        client.get_quote.return_value = {"lastTrade": 100}
        rows_loaded = []
        def load_chain(client, symbol, expiry, touch_session):
            rows_loaded.append(expiry)
            return [{"expiry": expiry, "call_put": "CALL", "strike": 100.0,
                     "last": 1.0, "bid": .95, "ask": 1.05, "osi": "TEST"}]
        state = {}
        with (patch.object(vo.st, "session_state", state),
              patch.object(vo.st, "progress", return_value=MagicMock()),
              patch.object(vo, "options_market_client", return_value=client),
              patch.object(vo, "quote_summary", return_value={"description": "Test"}),
              patch.object(vo, "find_number", return_value=100),
              patch.object(vo, "_expirations", return_value=expiries) as get_expiries,
              patch.object(vo, "_chain", side_effect=load_chain),
              patch.object(vo, "_tradingview_listing_exchange", return_value="NASDAQ"),
              patch.object(vo, "record_lookup"),
              patch.object(vo, "_SCAN_BATCH_SECONDS", -1)):
            partial = vo._scan_all_years(client, "QQQ", lambda: None)
            self.assertFalse(partial["scan_complete"])
            self.assertEqual(partial["next_expiry_index"], 1)
            self.assertEqual(len(partial["rows"]), 1)
            with patch.object(vo, "_SCAN_BATCH_SECONDS", 999):
                complete = vo._scan_all_years(client, "QQQ", lambda: None)
            self.assertTrue(complete["scan_complete"])
            self.assertEqual(complete["next_expiry_index"], 3)
            self.assertEqual(len(complete["rows"]), 3)
            self.assertEqual(complete["loaded_at"], partial["loaded_at"])
            self.assertEqual(complete["scan_id"], partial["scan_id"])
            self.assertEqual(rows_loaded, expiries)
            self.assertEqual(client.get_quote.call_count, 1)
            self.assertEqual(get_expiries.call_count, 1)
            self.assertIs(vo._scan_all_years(client, "QQQ", lambda: None), complete)

    def test_empty_first_batch_remains_resumable_and_expired_snapshot_restarts(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        expiries = [date(2027, 1, 15), date(2028, 1, 21)]
        client = MagicMock(is_offline=False)
        state = {}
        row = self._row(expiries[1], "CALL", 100, 1)
        with (patch.object(vo.st, "session_state", state),
              patch.object(vo.st, "progress", return_value=MagicMock()),
              patch.object(vo, "options_market_client", return_value=client),
              patch.object(vo, "quote_summary", return_value={"description": "Test"}),
              patch.object(vo, "find_number", return_value=100),
              patch.object(vo, "_expirations", return_value=expiries) as expirations,
              patch.object(vo, "_chain", side_effect=[[], [row], [], [row]]) as chains,
              patch.object(vo, "_tradingview_listing_exchange", return_value="NASDAQ"),
              patch.object(vo, "record_lookup"),
              patch.object(vo, "_SCAN_BATCH_EXPIRATIONS", 1),
              patch.object(vo.time, "time", return_value=1000)):
            partial = vo._scan_all_years(client, "QQQ", lambda: None)
            self.assertEqual(partial["rows"], [])
            self.assertFalse(partial["scan_complete"])
            complete = vo._scan_all_years(client, "QQQ", lambda: None)
            self.assertEqual(complete["rows"], [row])
            self.assertTrue(complete["scan_complete"])
            complete["result_stores"] = {"old": "must be discarded"}
            with patch.object(vo.time, "time", return_value=1301):
                restarted = vo._scan_all_years(client, "QQQ", lambda: None)
                self.assertFalse(restarted["scan_complete"])
                self.assertEqual(restarted["next_expiry_index"], 1)
                self.assertEqual(restarted["result_stores"], {})
                self.assertEqual(restarted["loaded_at"], 1301)
            self.assertEqual(expirations.call_count, 2)
            self.assertEqual(chains.call_count, 3)

    def test_empty_expiration_chains_do_not_hide_later_valid_chains(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        expiries = [date(2027, i, 15) for i in (1, 2, 3)]
        client = MagicMock()
        client.is_offline = False
        client.get_quote.return_value = {"lastTrade": 100}
        def chain_for_expiry(client, symbol, expiry, touch_session):
            if expiry == expiries[-1]:
                return [{"expiry": expiry, "call_put": "CALL", "strike": 100,
                         "last": 1, "bid": .9, "ask": 1.1, "osi": "TEST"}]
            return []
        with (patch.object(vo.st, "session_state", {}),
              patch.object(vo.st, "progress", return_value=MagicMock()),
              patch.object(vo, "options_market_client", return_value=client),
              patch.object(vo, "quote_summary", return_value={"description": "Test"}),
              patch.object(vo, "find_number", return_value=100),
              patch.object(vo, "_expirations", return_value=expiries),
              patch.object(vo, "_chain", side_effect=chain_for_expiry) as chains,
              patch.object(vo, "_tradingview_listing_exchange", return_value="NASDAQ"),
              patch.object(vo, "record_lookup"),
              patch.object(vo, "_SCAN_BATCH_SECONDS", 999)):
            result = vo._scan_all_years(client, "QQQ", lambda: None)
            self.assertEqual(result["loaded_expirations"], 1)
            self.assertEqual(len(result["errors"]), 2)
            self.assertTrue(result["scan_complete"])
            self.assertEqual(chains.call_count, 3)

    def test_repeated_chain_failures_stop_without_hammering_broker(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        expiries = [date(2027, i, 15) for i in range(1, 7)]
        client = MagicMock()
        client.is_offline = False
        client.get_quote.return_value = {"lastTrade": 100}
        with (patch.object(vo.st, "session_state", {}),
              patch.object(vo.st, "progress", return_value=MagicMock()),
              patch.object(vo, "options_market_client", return_value=client),
              patch.object(vo, "quote_summary", return_value={"description": "Test"}),
              patch.object(vo, "find_number", return_value=100),
              patch.object(vo, "_expirations", return_value=expiries),
              patch.object(vo, "_chain", side_effect=RuntimeError("HTTP 401")) as chains,
              patch.object(vo, "_tradingview_listing_exchange", return_value="NASDAQ"),
              patch.object(vo, "record_lookup"),
              patch.object(vo, "_SCAN_BATCH_SECONDS", 999)):
            with self.assertRaisesRegex(ValueError, "No option contracts loaded"):
                vo._scan_all_years(client, "QQQ", lambda: None)
            self.assertEqual(chains.call_count, 2)

    def test_single_chain_failure_is_recorded_and_full_retry_clears_it(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        expiries = [date(2027, i, 15) for i in (1, 2, 3)]
        client = MagicMock(is_offline=False)
        rows = {expiry: [self._row(expiry, "CALL", 100, 1)] for expiry in expiries}
        attempts = []

        def chain(_client, _symbol, expiry, _touch):
            attempts.append(expiry)
            if expiry == expiries[1] and attempts.count(expiry) == 1:
                raise RuntimeError("temporary chain error")
            return rows[expiry]

        state = {}
        with (patch.object(vo.st, "session_state", state),
              patch.object(vo.st, "progress", return_value=MagicMock()),
              patch.object(vo, "options_market_client", return_value=client),
              patch.object(vo, "quote_summary", return_value={"description": "Test"}),
              patch.object(vo, "find_number", return_value=100),
              patch.object(vo, "_expirations", return_value=expiries),
              patch.object(vo, "_chain", side_effect=chain),
              patch.object(vo, "_tradingview_listing_exchange", return_value="NASDAQ"),
              patch.object(vo, "record_lookup"),
              patch.object(vo, "_SCAN_BATCH_EXPIRATIONS", 4),
              patch.object(vo, "_SCAN_BATCH_SECONDS", 999)):
            incomplete = vo._scan_all_years(client, "QQQ", lambda: None)
            self.assertTrue(incomplete["scan_complete"])
            self.assertEqual(incomplete["failed_expirations"], [expiries[1]])
            self.assertEqual(incomplete["loaded_expirations"], 2)
            self.assertEqual(attempts, expiries)
            retried = vo._scan_all_years(client, "QQQ", lambda: None, refresh=True)
            self.assertEqual(retried["failed_expirations"], [])
            self.assertEqual(retried["loaded_expirations"], 3)
            self.assertEqual(attempts, expiries + expiries)

    def test_expiration_detail_uses_calendar_days_and_fractional_years(self):
        from src.vertical_options_ui import _expiry_time_label
        self.assertEqual(_expiry_time_label(date(2026, 10, 23), date(2026, 10, 21)), "2d · 0.01y")
        self.assertEqual(_expiry_time_label(date(2028, 10, 21), date(2026, 10, 21)), "731d · 2.00y")
        self.assertEqual(_expiry_time_label(date(2026, 10, 21), date(2026, 10, 21)), "0d · 0.00y")
        self.assertEqual(_expiry_time_label(date(2026, 10, 20), date(2026, 10, 21)), "0d · 0.00y")

    def test_default_breakeven_uses_nearest_valid_exact_ticker_cboe_wall(self):
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        results = {"SPY": {"callWall": {"strike": 110}, "putWall": {"strike": 90}}}
        with patch.object(vo.st, "session_state", {}), patch.object(vo, "cboe_results", return_value=results):
            self.assertEqual(vo._default_breakeven("SPY", 108, "vault"), (110, "CBOE CALL WALL DEFAULT"))
            self.assertEqual(vo._default_breakeven("SPY", 92, "vault"), (90, "CBOE PUT WALL DEFAULT"))
            self.assertEqual(vo._default_breakeven("SPY", 100, "vault")[0], 110)
            self.assertEqual(vo._default_breakeven("SPYM", 99, "vault"), (99, "SPOT DEFAULT"))
            self.assertEqual(vo._default_breakeven("SPY", None, "vault")[0], None)
            results["SPY"]["callWall"]["strike"] = float("nan")
            self.assertEqual(vo._default_breakeven("SPY", 108, "vault")[0], 90)
            results["SPY"]["putWall"]["strike"] = -90
            self.assertEqual(vo._default_breakeven("SPY", 108, "vault"), (108, "SPOT DEFAULT"))

    def test_no_breakeven_default_preserves_manual_target_per_ticker(self):
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        session = {}
        results = {"SPY": {"callWall": {"strike": 110}, "putWall": {"strike": 90}}}
        with (patch.object(vo.st, "session_state", session),
              patch.object(vo, "cboe_results", return_value=results) as cboe):
            vo._seed_breakeven_preset("SPY", 108, "vault")
            self.assertEqual(session["vo_target_breakeven"], "")
            session["vo_target_breakeven"] = "103"
            vo._seed_breakeven_preset("SPY", 108, "vault")
            self.assertEqual(session["vo_target_breakeven"], "103")
            vo._seed_breakeven_preset("QQQ", 400, "vault")
            self.assertEqual(session["vo_target_breakeven"], "")
            vo._seed_breakeven_preset("SPY", 108, "vault")
            self.assertEqual(session["vo_target_breakeven"], "103")
            session["vo_target_breakeven"] = ""
            vo._seed_breakeven_preset("SPY", 108, "vault")
            self.assertEqual(session["vo_target_breakeven"], "")
            vo._seed_breakeven_preset("MSFT", 400, "vault")
            self.assertEqual(session["vo_target_breakeven"], "")
            self.assertNotIn("_vo_auto_target", session)
            cboe.assert_not_called()

    def test_pasted_ticker_table_parses_deduplicates_and_preserves_order(self):
        from src.vertical_options_ui import _parse_ticker_list
        table = """| Ticker |
| ------ |
| FER |
| RELX |
| SONY |
| PEP |
| SCHW |
| LOW |
| GOOG |
| GOOGL |
| SPGI |
| APH |
| LMT |
| AMZN |
| BMY |
| RTX |
| MCD |
| MSFT |
| ABEV |
| AZN |
| LIN |
| SYK |
| RHHBY |
"""
        self.assertEqual(_parse_ticker_list(table), [
            "FER", "RELX", "SONY", "PEP", "SCHW", "LOW", "GOOG", "GOOGL",
            "SPGI", "APH", "LMT", "AMZN", "BMY", "RTX", "MCD", "MSFT",
            "ABEV", "AZN", "LIN", "SYK", "RHHBY",
        ])
        self.assertEqual(_parse_ticker_list("msft, aapl; BRK.B\nMSFT | spy"),
                         ["MSFT", "AAPL", "BRK.B", "SPY"])
        with self.assertRaisesRegex(ValueError, "Invalid ticker"):
            _parse_ticker_list("MSFT\nNOT_A_TICKER")
        with self.assertRaisesRegex(ValueError, "Paste at least one"):
            _parse_ticker_list("| Ticker |\n| ----- |")

    def test_etrade_3031_rejection_is_explained_without_claiming_a_saved_order(self):
        from src.vertical_options_ui import _vertical_preview_error
        raw = (
            'E*TRADE returned HTTP 400: {"Error":{"code":3031,'
            '"message":"We are unable to accept your order as entered since it '
            'would create an unapproved options position for your account when '
            'paired with current positions and/or open orders."}}'
        )
        message = _vertical_preview_error(ValueError(raw))
        self.assertIn("ERROR 3031", message)
        self.assertIn("Level 3", message)
        self.assertIn("existing", message.lower())
        self.assertIn("no order was placed", message.lower())
        self.assertNotIn("SUBMITTED", message)
        self.assertEqual(
            _vertical_preview_error(ValueError("Other brokerage failure")),
            "Other brokerage failure",
        )

    def test_live_place_cta_is_not_a_save_action(self):
        ui = (Path(__file__).resolve().parents[1] / "src" / "vertical_options_ui.py").read_text()
        self.assertIn("PLACE LIVE ORDER //", ui)
        self.assertIn("MAY QUEUE", ui)
        self.assertIn("TERMINAL-ONLY DRAFT", ui)
        self.assertIn("The E*TRADE public API cannot create broker-side Saved orders.", ui)
        self.assertIn("st.session_state.pop(\"vo_review_bundle\", None)", ui)

    def test_save_multiple_spreads_as_local_drafts_without_broker_actions(self):
        import csv
        import io
        from src.vertical_options_ui import _save_checked_spreads, _saved_drafts_csv
        candidates = [
            {
                "id": "MSFT|2029-01-19|CALL|500|520",
                "symbol": "MSFT", "call_put": "CALL",
                "expiry": date(2029, 1, 19), "buy_strike": 500,
                "sell_strike": 520, "basis": "ASK", "debit": 4.25,
                "cost": 425, "breakeven": 504.25, "reward_risk": 3.7,
            },
            {
                "id": "SONY|2028-01-21|PUT|30|25",
                "symbol": "SONY", "call_put": "PUT",
                "expiry": date(2028, 1, 21), "buy_strike": 30,
                "sell_strike": 25, "basis": "MID", "debit": 1.0,
                "cost": 100, "breakeven": 29, "reward_risk": 4.0,
            },
        ]
        drafts = {}
        self.assertEqual(_save_checked_spreads(drafts, candidates, "E*TRADE"), 2)
        self.assertEqual(_save_checked_spreads(drafts, candidates, "E*TRADE"), 0)
        self.assertEqual(len(drafts), 2)
        self.assertEqual(drafts[candidates[0]["id"]]["quantity"], 1)
        drafts[candidates[0]["id"]]["quantity"] = 3
        values = list(csv.DictReader(io.StringIO(_saved_drafts_csv(drafts))))
        self.assertEqual([item["Ticker"] for item in values], ["MSFT", "SONY"])
        self.assertEqual(values[0]["Quantity"], "3")
        self.assertEqual(values[0]["Est. Cost"], "1275.0")
        self.assertEqual(values[0]["Status"], "TERMINAL SESSION DRAFT - NOT SENT")
        self.assertEqual(values[1]["Expiration"], "2028-01-21")
        self.assertEqual(values[1]["Quote Source"], "E*TRADE")
        self.assertNotIn("preview_id", str(drafts))
        self.assertNotIn("place_payload", str(drafts))

    @staticmethod
    def _row(expiry, side, strike, last, *, bid=None, ask=None, osi=""):
        return {
            "expiry": expiry, "call_put": side, "strike": strike,
            "last": last, "bid": bid, "ask": ask,
            "osi": osi or f"{side}-{expiry}-{strike}",
        }

    @staticmethod
    def _xlsx_export_rows(payload):
        import io
        import zipfile
        from datetime import timedelta
        from xml.etree import ElementTree as ET

        ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        with zipfile.ZipFile(io.BytesIO(payload)) as book:
            sheet = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))
            styles = ET.fromstring(book.read("xl/styles.xml"))
            shared = []
            if "xl/sharedStrings.xml" in book.namelist():
                strings = ET.fromstring(book.read("xl/sharedStrings.xml"))
                shared = ["".join(item.itertext()) for item in strings.findall("x:si", ns)]
        xfs = styles.find("x:cellXfs", ns)
        fills = styles.find("x:fills", ns)
        fonts = styles.find("x:fonts", ns)

        def column_index(reference):
            index = 0
            for character in reference:
                if not character.isalpha():
                    break
                index = 26 * index + ord(character) - ord("A") + 1
            return index - 1

        def cell_value(cell):
            if cell.get("t") == "inlineStr":
                inline = cell.find("x:is", ns)
                return "" if inline is None else "".join(inline.itertext())
            value = cell.find("x:v", ns)
            if value is None:
                return ""
            return shared[int(value.text)] if cell.get("t") == "s" else value.text

        def colors(style_index):
            style = xfs[int(style_index)]
            fill = fills[int(style.get("fillId", "0"))]
            font = fonts[int(style.get("fontId", "0"))]
            background = fill.find("x:patternFill/x:fgColor", ns)
            foreground = font.find("x:color", ns)
            return (background.get("rgb", "")[-6:].upper() if background is not None else "",
                    foreground.get("rgb", "")[-6:].upper() if foreground is not None else "")

        report = []
        for xml_row in sheet.findall("x:sheetData/x:row", ns):
            cells = {}
            row_colors = []
            row_formulas = []
            for cell in xml_row.findall("x:c", ns):
                index = column_index(cell.get("r", ""))
                cells[index] = cell_value(cell)
                if int(xml_row.get("r", "0")) > 1:
                    row_colors.append(colors(cell.get("s", xml_row.get("s", "0"))))
                    row_formulas.append(index if cell.find("x:f", ns) is not None else -1)
            report.append((cells, row_colors, row_formulas))
        headers = [report[0][0][index] for index in range(len(report[0][0]))]
        data = []
        for cells, row_colors, formulas in report[1:]:
            values = {header: cells.get(index, "") for index, header in enumerate(headers)}
            expiration = values.get("Expiration", "")
            if expiration and "-" not in expiration:
                values["Expiration"] = (date(1899, 12, 30)
                                        + timedelta(days=float(expiration))).isoformat()
            data.append({
                "values": values, "styles": row_colors,
                "formula_columns": [item for item in formulas if item >= 0],
            })
        return headers, data

    def test_scan_both_canonical_sides_use_ask_when_it_meets_constraints(self):
        expiry = date(2027, 1, 15)
        rows = [
            self._row(expiry, "CALL", 100, 3, bid=2.70, ask=3.10),
            self._row(expiry, "CALL", 105, 2, bid=1.95, ask=2.30),
            self._row(expiry, "PUT", 95, 2, bid=1.95, ask=2.30),
            self._row(expiry, "PUT", 100, 3, bid=2.70, ask=3.10),
        ]
        found, annual = scan_vertical_candidates(
            symbol="spy", spot_last=102.50, option_rows=rows,
            target_breakeven=101.15, max_cost=150,
        )
        self.assertEqual(len(found), 2)
        call, put = found
        self.assertEqual((call["call_put"], call["buy_strike"], call["sell_strike"]),
                         ("CALL", 100, 105))
        self.assertEqual((put["call_put"], put["buy_strike"], put["sell_strike"]),
                         ("PUT", 100, 95))
        self.assertEqual((call["basis"], call["orderable"], call["debit"]), ("ASK", True, 1.15))
        self.assertEqual((call["cost"], call["max_profit"], call["max_loss"]),
                         (115, 385, 115))
        self.assertEqual(call["breakeven"], 101.15)
        self.assertEqual(put["breakeven"], 98.85)
        self.assertEqual((call["buy_last"], call["buy_bid"], call["buy_ask"]),
                         (3, 2.70, 3.10))
        self.assertEqual((call["sell_last"], call["sell_bid"], call["sell_ask"]),
                         (2, 1.95, 2.30))
        self.assertEqual(annual, {call["id"]})

    def test_desktop_smart_near_ask_and_normal_market_limit(self):
        from src.vertical_options import price_vertical_quote
        quoted = dict(buy_last=4.5, sell_last=3, buy_bid=4.0,
                      buy_ask=5.0, sell_bid=3.0, sell_ask=3.7,
                      width=9, max_cost=None)
        smart = price_vertical_quote(**quoted, pricing_mode="SMART FILL",
                                     desktop_fast_fill=True)
        normal = price_vertical_quote(**quoted, pricing_mode="NORMAL",
                                      desktop_fast_fill=True)
        self.assertEqual((smart["basis"], smart["debit"]), ("SMART", 1.94))
        self.assertEqual((normal["basis"], normal["debit"]), ("LIMIT", 1.45))
        self.assertLess(normal["debit"], smart["debit"])
        self.assertGreaterEqual((9-smart["debit"])/smart["debit"], 2)
        self.assertIsNone(price_vertical_quote(**{**quoted, "width": 5},
                        pricing_mode="SMART FILL", desktop_fast_fill=True))
        self.assertIsNotNone(price_vertical_quote(**{**quoted, "width": 5},
                        pricing_mode="NORMAL", desktop_fast_fill=True))
        self.assertIsNone(price_vertical_quote(**{**quoted, "buy_ask": None},
                        pricing_mode="SMART FILL", desktop_fast_fill=True))

    def test_current_modes_never_round_outside_fractional_cent_markets(self):
        from src.vertical_options import price_vertical_quote
        data = dict(buy_last=3, sell_last=2, buy_bid=3, buy_ask=3.02,
                    sell_bid=2, sell_ask=2.012, width=9, max_cost=None,
                    desktop_fast_fill=True)
        normal = price_vertical_quote(**data)
        self.assertEqual(normal["spread_mid"], 1.004)
        self.assertEqual(normal["debit"], 1.01)
        # The old rounded-down MID incorrectly passed the 1:2 gate here.
        self.assertIsNone(price_vertical_quote(**{**data, "width": 3.01}))
        fractional_ask = {**data, "buy_bid": 3.001, "buy_ask": 3.009,
                          "sell_bid": 2.001, "sell_ask": 2.009}
        for mode in ("NORMAL", "SMART FILL"):
            with self.subTest(mode=mode):
                price = price_vertical_quote(**fractional_ask, pricing_mode=mode)
                self.assertEqual(price["spread_ask"], 1.008)
                self.assertEqual(price["debit"], 1.00)
                self.assertLessEqual(price["debit"], price["spread_ask"])
                locked = {**data, "buy_bid": 3.005, "buy_ask": 3.005,
                          "sell_bid": 2, "sell_ask": 2}
                self.assertIsNone(price_vertical_quote(**locked, pricing_mode=mode))

    def test_smart_three_percent_band_intersects_risk_and_budget(self):
        from src.vertical_options import price_vertical_quote, vertical_limit_bounds
        data = dict(buy_last=4.5, sell_last=3, buy_bid=4, buy_ask=5,
                    sell_bid=3, sell_ask=3.7, width=5.85, max_cost=None,
                    desktop_fast_fill=True, pricing_mode="SMART FILL")
        price = price_vertical_quote(**data)
        self.assertEqual(price["debit"], 1.94)  # ASK2.00 fails RR; 3% discount qualifies.
        self.assertGreaterEqual(price["debit"], .97 * price["spread_ask"])
        self.assertGreaterEqual((data["width"] - price["debit"]) / price["debit"], 2)
        for change in ({"width": 5.81}, {"max_cost": 193.99}, {"min_reward_risk": 3}):
            with self.subTest(change=change):
                self.assertIsNone(price_vertical_quote(**{**data, **change}))
        bounds = vertical_limit_bounds(width=5.85, max_cost=195, spread_mid=1.15,
                                       spread_ask=2, pricing_mode="SMART FILL")
        self.assertEqual(bounds, (1.94, 1.95))
        # Tight markets must never put SMART below MID or below NORMAL.
        tight = {**data, "width": 9, "buy_bid": 3, "buy_ask": 3.01,
                 "sell_bid": 2.01, "sell_ask": 2.02}
        smart = price_vertical_quote(**tight)
        normal = price_vertical_quote(**{**tight, "pricing_mode": "NORMAL"})
        self.assertEqual((smart["basis"], smart["debit"]), ("ASK", 1.00))
        self.assertGreaterEqual(smart["debit"], normal["debit"])

    def test_current_mode_prices_satisfy_independent_decimal_constraints(self):
        from decimal import Decimal
        from src.vertical_options import price_vertical_quote
        valid = 0
        for buy_bid, buy_ask, sell_bid, sell_ask in (
            (4, 5, 3, 3.7), (3.001, 3.009, 2.001, 2.009),
            (3, 3.02, 2, 2.012), (2, 2, 1, 1), (.05, .06, .01, .02),
            (8, 9, 2, 3), (3, 3.01, 2.01, 2.02),
        ):
            for width in (3.01, 5.85, 9, 25):
                for budget in (None, 100, 193.99):
                    prices = {}
                    for mode in ("NORMAL", "SMART FILL"):
                        price = price_vertical_quote(
                            buy_last=buy_bid, sell_last=sell_bid,
                            buy_bid=buy_bid, buy_ask=buy_ask,
                            sell_bid=sell_bid, sell_ask=sell_ask,
                            width=width, max_cost=budget, pricing_mode=mode,
                            desktop_fast_fill=True)
                        if price is None:
                            continue
                        valid += 1
                        d = Decimal(str(price["debit"]))
                        bid = Decimal(str(buy_bid)) - Decimal(str(sell_ask))
                        ask = Decimal(str(buy_ask)) - Decimal(str(sell_bid))
                        mid = (bid + ask) / 2
                        self.assertEqual(d * 100, (d * 100).to_integral_value())
                        self.assertGreaterEqual(d, mid)
                        self.assertLessEqual(d, ask)
                        self.assertGreaterEqual(Decimal(str(width)) - d, 2 * d)
                        if budget is not None:
                            self.assertLessEqual(100 * d, Decimal(str(budget)))
                        if mode == "SMART FILL":
                            self.assertGreaterEqual(d, Decimal('.97') * ask)
                        prices[mode] = d
                    if len(prices) == 2:
                        self.assertGreaterEqual(prices["SMART FILL"], prices["NORMAL"])
        self.assertGreater(valid, 50)

    def test_call_put_current_modes_use_identical_economics_and_net_debit(self):
        expiry = date(2029, 1, 19)
        for mode, expected in (("NORMAL", .91), ("SMART FILL", 1.12)):
            rows = [
                self._row(expiry, "CALL", 100, 3, bid=2.70, ask=3.10),
                self._row(expiry, "CALL", 105, 2, bid=1.95, ask=2.30),
                self._row(expiry, "PUT", 95, 2, bid=1.95, ask=2.30),
                self._row(expiry, "PUT", 100, 3, bid=2.70, ask=3.10),
            ]
            found, _ = scan_vertical_candidates(
                symbol="SPY", spot_last=100, option_rows=rows, target_breakeven=None,
                max_cost=None, pricing_mode=mode, desktop_fast_fill=True)
            self.assertEqual(len(found), 2)
            for candidate in found:
                self.assertEqual(candidate["debit"], expected)
                request = build_vertical_preview_payload(
                    symbol=candidate["symbol"], call_put=candidate["call_put"],
                    expiry=expiry, buy_strike=candidate["buy_strike"],
                    sell_strike=candidate["sell_strike"], quantity=1,
                    limit_price=candidate["debit"], client_order_id="TESTPRICING")
                order = request["PreviewOrderRequest"]["Order"][0]
                self.assertEqual(order["priceType"], "NET_DEBIT")
                self.assertEqual(order["limitPrice"], expected)

    def test_smart_fill_improves_on_natural_ask_without_changing_normal(self):
        from src.vertical_options import price_vertical_quote, smart_fill_ladder
        data = dict(
            buy_last=4.5, sell_last=3, buy_bid=4.0, buy_ask=5.0,
            sell_bid=3.0, sell_ask=3.7, width=5, max_cost=150,
        )
        original = price_vertical_quote(**data)
        self.assertEqual((original["basis"], original["debit"]), ("LAST", 1.5))
        smart = price_vertical_quote(**data, pricing_mode="SMART FILL")
        self.assertEqual((smart["basis"], smart["debit"], smart["cost"]),
                         ("SMART", 1.37, 137))
        self.assertEqual(smart["spread_mid"], 1.15)
        self.assertEqual(smart["spread_ask"], 2.0)
        self.assertTrue(smart["orderable"])
        self.assertGreaterEqual((5 - smart["debit"]) / smart["debit"], 2)
        self.assertEqual(
            smart_fill_ladder({**smart, "width": 5}, 150),
            [1.37, 1.42, 1.47],
        )

    def test_smart_fill_liquidity_signal_and_never_chases_above_budget(self):
        from src.vertical_options import price_vertical_quote, smart_fill_ladder
        data = dict(
            buy_last=4.5, sell_last=3.0, buy_bid=4.0, buy_ask=5.0,
            sell_bid=3.0, sell_ask=3.7, width=5, max_cost=120,
            pricing_mode="SMART FILL",
        )
        capped = price_vertical_quote(**data)
        self.assertEqual((capped["basis"], capped["debit"]), ("SMART", 1.20))
        self.assertEqual(smart_fill_ladder({**capped, "width": 5}, 120), [1.2])
        self.assertIsNone(price_vertical_quote(**{**data, "max_cost": 100}))
        active = price_vertical_quote(**{
            **data, "max_cost": 200, "buy_volume": 60, "sell_volume": 70,
            "buy_open_interest": 300, "sell_open_interest": 500,
        })
        self.assertEqual(active["liquidity_signal"], "ACTIVE LEGS")
        self.assertGreater(active["debit"], active["spread_mid"])
        thin = price_vertical_quote(**{
            **data, "max_cost": 200, "buy_volume": 1, "sell_volume": 2,
            "buy_open_interest": 10, "sell_open_interest": 15,
        })
        self.assertEqual(thin["liquidity_signal"], "THIN LEGS")
        self.assertLessEqual(thin["debit"], active["debit"])
        with self.assertRaisesRegex(ValueError, "pricing mode"):
            price_vertical_quote(**{**data, "pricing_mode": "WRONG"})

    def test_smart_mode_scan_keeps_pair_identity_and_recomputes_risk(self):
        expiry = date(2029, 1, 19)
        rows = [
            self._row(expiry, "CALL", 100, 4.5, bid=4.0, ask=5.0),
            self._row(expiry, "CALL", 105, 3.0, bid=3.0, ask=3.7),
        ]
        normal, _ = scan_vertical_candidates(
            symbol="SPY", spot_last=102, option_rows=rows,
            target_breakeven=101, max_cost=None, pricing_mode="NORMAL",
        )
        smart, annual = scan_vertical_candidates(
            symbol="SPY", spot_last=102, option_rows=rows,
            target_breakeven=101, max_cost=None, pricing_mode="SMART FILL",
        )
        self.assertEqual(len(normal), len(smart))
        self.assertEqual(normal[0]["id"], smart[0]["id"])
        self.assertEqual(smart[0]["basis"], "SMART")
        self.assertLess(smart[0]["cost"], normal[0]["cost"])
        self.assertEqual(smart[0]["breakeven"], 101.37)
        self.assertAlmostEqual(smart[0]["reward_risk"],
                               (5 - 1.37) / 1.37)
        self.assertEqual(annual, {smart[0]["id"]})
        self.assertEqual(smart[0]["pricing_mode"], "SMART FILL")

    def test_mode_help_icons_have_distinct_hover_and_keyboard_explanations(self):
        ui = (Path(__file__).resolve().parents[1] / "src" / "vertical_options_ui.py").read_text()
        self.assertIn('aria-label="Normal mode explanation"', ui)
        self.assertIn('aria-label="Smart Fill mode explanation"', ui)
        self.assertEqual(ui.count('role="tooltip"'), 2)
        self.assertIn('tabindex="0"', ui)
        self.assertIn(".vo-mode-help:hover .vo-mode-tooltip", ui)
        self.assertIn(".vo-mode-help:focus .vo-mode-tooltip", ui)
        self.assertIn("NORMAL suggests a limit between the spread midpoint", ui)
        self.assertIn("SMART FILL uses ASK or a limit no more than 3% below ASK", ui)
        self.assertIn("cannot guarantee a fill", ui)
        self.assertIn('pricing_mode = _pricing_mode_flip_switch()', ui)
        self.assertIn('st.toggle(', ui)
        self.assertIn('key="vo_smart_fill"', ui)

    def test_pricing_switch_keeps_native_control_visible_and_browser_frames_zero_height(self):
        ui = (Path(__file__).resolve().parents[1] / "src" / "vertical_options_ui.py").read_text()
        self.assertIn('.st-key-vertical_options_workspace [data-testid="stTextInput"] input,', ui)
        self.assertNotIn('.st-key-vertical_options_workspace input,', ui)
        self.assertNotIn('.st-key-vo_smart_fill label > div:first-of-type', ui)
        self.assertIn('label_visibility="collapsed"', ui)
        self.assertIn('mode_guide_col, mode_switch_col, smart_label_col = st.columns(', ui)
        self.assertIn('st.container(width=250, key="vo_mode_controls")', ui)
        self.assertIn('with st.container(key="vo_toolbar"):', ui)
        self.assertIn('cash_col, portfolio_col = st.columns([.8, 1.1]', ui)
        self.assertIn('.vo-liquid-cash .vo-card{', ui)
        self.assertNotIn('st.container(width=820)', ui)
        self.assertIn('with mode_switch_col:', ui)
        self.assertIn('reader_key: str = "vo_pricing_preference_reader"', ui)
        self.assertIn('key=reader_key, height=0', ui)
        self.assertIn('key="vo_pricing_preference_writer", height=0', ui)

    def test_native_switch_theme_is_scoped_and_emitted_every_session(self):
        from unittest.mock import patch
        import src.theme as theme
        with patch.object(theme.st, "html") as output:
            theme.install_native_switch_theme("vo_smart_fill")
            theme.install_native_switch_theme("vo_smart_fill")
            self.assertEqual(output.call_count, 2)
            css = output.call_args.args[0]
            self.assertIn('.st-key-vo_smart_fill label:has(input[role="switch"])', css)
            self.assertIn("outline:1px solid #fb8b1e!important", css)
            self.assertIn("background-color:#fb8b1e!important", css)
            self.assertIn('input[role="switch"]:checked', css)
            self.assertIn('input[role="switch"]:focus-visible', css)
            self.assertNotIn(":hover", css)
            theme.install_native_switch_theme("risk_capital_source_tactical")
            self.assertIn(".st-key-risk_capital_source_tactical", output.call_args.args[0])
        with self.assertRaises(ValueError):
            theme.install_native_switch_theme("bad key > *")
        root = Path(__file__).resolve().parents[1]
        self.assertIn('install_native_switch_theme("risk_capital_source_tactical")',
                      (root / "src/risk_sizing_ui_v2.py").read_text())
        self.assertIn('install_native_switch_theme("vo_smart_fill")',
                      (root / "src/vertical_options_ui.py").read_text())

    def test_ticker_preview_is_last_only_cached_and_never_loads_chains(self):
        from unittest.mock import Mock, patch
        import src.vertical_options_ui as vo
        broker = Mock(is_offline=False)
        broker.get_quote.return_value = {"lastTrade": 123.45, "companyName": "Test Fund"}
        with patch.object(vo.st, "session_state", {}), patch.object(vo, "options_market_client", return_value=broker):
            first = vo._ticker_quote_preview(broker, "SPY", lambda: None)
            self.assertEqual(first["last"], 123.45)
            self.assertEqual(first["name"], "Test Fund")
            self.assertEqual(first, vo._ticker_quote_preview(broker, "SPY", lambda: None))
            broker.get_quote.assert_called_once_with("SPY")
            broker.get_option_chain.assert_not_called()
            broker.get_option_expirations.assert_not_called()
            self.assertEqual(vo._ticker_quote_preview(broker, "", lambda: None), {})

    def test_preview_falls_back_to_public_and_does_not_invent_last_from_mid(self):
        from unittest.mock import Mock, patch
        import src.vertical_options_ui as vo
        broker = Mock(is_offline=False)
        broker.get_quote.return_value = {"bid": 100, "ask": 102}
        public = Mock()
        public.get_quote.return_value = {"lastTrade": 101.25, "companyName": "Public Fund"}
        with patch.object(vo.st, "session_state", {}), patch.object(vo, "options_market_client", side_effect=[broker, public]):
            quote = vo._ticker_quote_preview(broker, "SPY", lambda: None)
            self.assertEqual((quote["last"], quote["source"]), (101.25, "YFINANCE"))
        with patch.object(vo.st, "session_state", {}), patch.object(vo, "options_market_client", return_value=broker):
            self.assertIsNone(vo._ticker_quote_preview(None, "SPY", lambda: None)["last"])

    def test_walls_use_exact_cboe_ticker_and_correct_vault_only(self):
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        result = {"SPY": {"callWall": {"strike": 110}, "putWall": {"strike": 90}}}
        with patch.object(vo.st, "session_state", {}), patch.object(vo, "cboe_results", return_value=result) as read:
            markup = vo._cboe_wall_markup("SPY", "terminal-vault")
            self.assertIn("CALL WALL $110.00", markup)
            self.assertIn("PUT WALL $90.00", markup)
            read.assert_called_once_with("terminal-vault")
            self.assertIn("Not in GEX", vo._cboe_wall_markup("SPYM", "terminal-vault"))
        with patch.object(vo.st, "session_state", {"_gex_state": {"tickers": []}}), patch.object(vo, "cboe_results", return_value=result):
            self.assertIn("Not in GEX", vo._cboe_wall_markup("SPY", "terminal-vault"))

    def test_pricing_mode_is_hydrated_before_writing_and_restored_after_tab_change(self):
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        session = {"vo_pricing_mode": "NORMAL"}  # Browser value takes precedence.
        with (patch.object(vo.st, "session_state", session),
              patch.object(vo, "_PRICING_PREFERENCE_COMPONENT") as memory,
              patch.object(vo.st, "toggle", return_value=True) as toggle):
            memory.side_effect = [
                None,  # Browser has not yet responded.
                {"ready": True, "mode": "SMART FILL", "available": True},
                None,  # Write the restored mode after hydration.
                None,  # Subsequent render write.
            ]
            # The native widget still renders while the storage reply is pending.
            toggle.side_effect = [False, True, True]
            self.assertEqual(vo._pricing_mode_flip_switch(), "NORMAL")
            self.assertEqual(memory.call_count, 1)  # No default written!
            self.assertFalse(session.get("_vo_pricing_mode_hydrated", False))
            self.assertEqual(vo._pricing_mode_flip_switch(), "SMART FILL")
            self.assertTrue(session["vo_smart_fill"])
            self.assertTrue(session["_vo_pricing_mode_hydrated"])
            self.assertEqual(memory.call_args.kwargs["value"], "SMART FILL")
            self.assertEqual(toggle.call_count, 2)  # Fallback and restored widget both rendered.
            session["vo_smart_fill"] = False  # Returning frontend sends its default.
            self.assertEqual(vo._pricing_mode_flip_switch(), "SMART FILL")
            self.assertTrue(session["vo_smart_fill"])

    def test_pricing_mode_restores_normal_and_persists_explicit_flip(self):
        from unittest.mock import patch
        import src.vertical_options_ui as vo
        session = {}
        with (patch.object(vo.st, "session_state", session),
              patch.object(vo, "_PRICING_PREFERENCE_COMPONENT") as memory,
              patch.object(vo.st, "toggle", return_value=False)):
            memory.side_effect = [
                {"ready": True, "mode": "NORMAL", "available": True},
                None,
                None,
            ]
            self.assertEqual(vo._pricing_mode_flip_switch(), "NORMAL")
            self.assertFalse(session["vo_smart_fill"])
            self.assertEqual(memory.call_args.kwargs["value"], "NORMAL")
        session["vo_smart_fill"] = True
        with (patch.object(vo.st, "session_state", session),
              patch.object(vo, "_PRICING_PREFERENCE_COMPONENT") as memory,
              patch.object(vo.st, "toggle", return_value=True)):
            self.assertEqual(vo._pricing_mode_flip_switch(), "SMART FILL")
            self.assertEqual(session["_vo_pricing_mode_preference"], "SMART FILL")
            self.assertEqual(memory.call_args.kwargs["value"], "SMART FILL")

    def test_pricing_mode_browser_bridge_uses_persistent_local_storage(self):
        browser = (Path(__file__).resolve().parents[1]
                   / "src/components/vo_pricing_preference_v1/index.html").read_text()
        self.assertIn('localStorage.getItem(KEY)', browser)
        self.assertIn('localStorage.setItem(KEY, value)', browser)
        self.assertIn('args.action==="read"', browser)
        self.assertIn('args.action==="write"', browser)
        self.assertIn('streamlit:setFrameHeight",{height:0}', browser)
        self.assertIn('raj-terminal-vo-pricing-mode-v1', browser)

    def test_smart_mode_requotes_and_has_no_automatic_send_controls(self):
        ui = (Path(__file__).resolve().parents[1] / "src" / "vertical_options_ui.py").read_text()
        self.assertIn('mode = "SMART FILL" if smart else "NORMAL"', ui)
        self.assertIn("def _reprice_cached_vertical_scan(", ui)
        self.assertIn('["GOOD_FOR_DAY"] if smart_mode', ui)
        self.assertEqual(ui.count(
            '_validate_current_vertical_limit(client, touch_session, candidate, result, limit_price)'), 2)
        self.assertIn('desktop_fast_fill=True', ui)
        self.assertIn('key="vo_preview"', ui)
        self.assertIn('key="vo_send"', ui)
        self.assertNotIn("client.change_order(", ui)

    def test_msft_stale_last_below_mid_is_not_ranked_as_likely_fill(self):
        expiry = date(2029, 1, 19)
        rows = [
            self._row(expiry, "CALL", 550, 128.20, bid=125.80, ask=128.60),
            self._row(expiry, "CALL", 560, 125.85, bid=120.90, ask=123.70),
        ]
        from src.vertical_options import price_vertical_quote
        priced = price_vertical_quote(
            buy_last=128.20, sell_last=125.85,
            buy_bid=125.80, buy_ask=128.60,
            sell_bid=120.90, sell_ask=123.70,
            width=10, max_cost=1000,
        )
        self.assertIsNone(priced)  # ASK=7.70 and MID=4.90 fail 1:2.
        found, annual = scan_vertical_candidates(
            symbol="MSFT", spot_last=545.34, option_rows=rows,
            target_breakeven=552.35, max_cost=1000,
        )
        self.assertEqual((found, annual), ([], set()))

    def test_in_market_last_is_chosen_ahead_of_mid_for_fill(self):
        from src.vertical_options import price_vertical_quote
        priced = price_vertical_quote(
            buy_last=4.5, sell_last=3.0, buy_bid=4.0, buy_ask=5.0,
            sell_bid=3.0, sell_ask=3.7, width=5, max_cost=150,
        )
        self.assertEqual((priced["basis"], priced["debit"], priced["cost"]), ("LAST", 1.5, 150))
        self.assertTrue(priced["orderable"])
        self.assertEqual(priced["spread_ask"], 2.0)
        self.assertEqual(priced["spread_mid"], 1.15)

    def test_mid_is_used_if_natural_and_stale_last_fail(self):
        from src.vertical_options import price_vertical_quote
        priced = price_vertical_quote(
            buy_last=4.6, sell_last=3.8, buy_bid=4.0, buy_ask=5.0,
            sell_bid=3.1, sell_ask=3.8, width=5, max_cost=150,
        )
        self.assertEqual((priced["basis"], priced["debit"], priced["orderable"]),
                         ("MID", 1.05, True))
        self.assertEqual(priced["spread_ask"], 1.9)

    def test_unquoted_last_is_informational_only(self):
        from src.vertical_options import price_vertical_quote
        priced = price_vertical_quote(
            buy_last=3.0, sell_last=2.0,
            buy_bid=None, buy_ask=None, sell_bid=None, sell_ask=None,
            width=5, max_cost=200,
        )
        self.assertEqual((priced["basis"], priced["orderable"], priced["debit"]),
                         ("LAST*", False, 1.0))

    def test_scan_ratio_boundary_and_cost_cap(self):
        exact = date(2027, 2, 19)
        below = date(2028, 2, 18)
        rows = [
            self._row(exact, "CALL", 100, 2),
            self._row(exact, "CALL", 103, 1),
            self._row(below, "CALL", 100, 2.01),
            self._row(below, "CALL", 103, 1),
        ]
        found, annual = scan_vertical_candidates(
            symbol="SPY", spot_last=100, option_rows=rows,
            target_breakeven=101, max_cost=100,
        )
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["expiry"], exact)
        self.assertEqual(found[0]["reward_risk"], 2)
        self.assertEqual(annual, {found[0]["id"]})
        over_budget, winners = scan_vertical_candidates(
            symbol="SPY", spot_last=100, option_rows=rows,
            target_breakeven=101, max_cost=99,
        )
        self.assertEqual((over_budget, winners), ([], set()))

    def test_custom_reward_risk_floor_changes_scan_and_annual_winners(self):
        rows = []
        for expiry, width, debit in (
            (date(2027, 1, 15), 3, 1),   # Exactly 1:2.
            (date(2028, 1, 21), 5, 2),   # Exactly 1:1.5.
            (date(2029, 1, 19), 4, 1),   # Exactly 1:3.
        ):
            rows.extend((
                self._row(expiry, "CALL", 100, debit + 1, bid=debit + 1, ask=debit + 1),
                self._row(expiry, "CALL", 100 + width, 1, bid=1, ask=1),
            ))
        controls = dict(symbol="SPY", spot_last=100, option_rows=rows,
                        target_breakeven=None, max_cost=None, max_per_expiration=None)
        expected_years = {2.0: {2027, 2029}, 1.5: {2027, 2028, 2029}, 3.0: {2029}}
        for minimum, years in expected_years.items():
            with self.subTest(minimum=minimum):
                found, annual = scan_vertical_candidates(**controls, min_reward_risk=minimum)
                self.assertEqual({row["year"] for row in found}, years)
                self.assertEqual({row["year"] for row in found if row["id"] in annual}, years)
                self.assertTrue(all(row["reward_risk"] >= minimum for row in found))
        default, default_annual = scan_vertical_candidates(**controls)
        explicit, explicit_annual = scan_vertical_candidates(**controls, min_reward_risk=2.0)
        self.assertEqual((default, default_annual), (explicit, explicit_annual))

    def test_disk_store_keeps_reward_risk_policy_across_expirations(self):
        from src.vertical_options_store import VerticalResultStore
        expiries = (date(2027, 1, 15), date(2028, 1, 21))
        rows = [self._row(expiry, "CALL", strike, last, bid=last, ask=last)
                for expiry, legs in zip(expiries,
                    (((100, 2), (103, 1)), ((100, 3), (105, 1))))
                for strike, last in legs]
        for minimum, years in ((2.0, {2027}), (1.5, {2027, 2028}), (3.0, set())):
            with self.subTest(minimum=minimum):
                store = VerticalResultStore("SPY", 100, None, None, "NORMAL",
                                            min_reward_risk=minimum)
                for expiry in expiries:
                    self.assertTrue(store.add_expiration(
                        expiry, [row for row in rows if row["expiry"] == expiry],
                        scan_vertical_candidates))
                self.assertEqual({row["year"] for row in store.iter_ranked()}, years)
                self.assertEqual({row["year"] for row in store.annual_rows}, years)
                self.assertEqual(store.count(), len(years))
        default = VerticalResultStore("SPY", 100, None, None, "NORMAL")
        self.assertEqual(default.min_reward_risk, 2.0)

    def test_cached_scan_does_not_mix_different_reward_risk_thresholds(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        rows = [self._row(expiry, "CALL", strike, last, bid=last, ask=last)
                for expiry, legs in (
                    (date(2027, 1, 15), ((100, 2), (103, 1))),
                    (date(2028, 1, 21), ((100, 3), (105, 1))),
                ) for strike, last in legs]
        raw = {"symbol": "SPY", "spot": 100, "rows": rows}
        with (patch.object(vo.st, "progress", return_value=MagicMock()),
              patch.object(vo, "scan_vertical_candidates", wraps=scan_vertical_candidates) as calculate):
            strict, _, _, _ = vo._rank_cached_vertical_chains(
                raw, None, None, "NORMAL", min_reward_risk=2.0)
            self.assertEqual(strict.count(), 1)
            permissive, _, _, _ = vo._rank_cached_vertical_chains(
                raw, None, None, "NORMAL", min_reward_risk=1.5)
            self.assertEqual(permissive.count(), 1)  # Desktop enforces 1:2 even if input is lower.
            again, _, _, _ = vo._rank_cached_vertical_chains(
                raw, None, None, "NORMAL", min_reward_risk=2.0)
            self.assertIs(again, strict)
            self.assertIsNot(strict, permissive)
            self.assertEqual(strict.count(), 1)
            self.assertEqual(calculate.call_count, 4)  # Two expirations per policy.

    def test_no_target_breakeven_preserves_all_qualifying_pairs(self):
        expiries = (date(2027, 1, 15), date(2028, 1, 21))
        rows = [self._row(expiry, side, 100 + strike,
                          10 - .2 * strike if side == "CALL" else 2 + .2 * strike)
                for expiry in expiries for side in ("CALL", "PUT")
                for strike in range(11)]
        controls = dict(symbol="SPY", spot_last=105, option_rows=rows,
                        max_cost=None, max_per_expiration=None)
        no_target, annual = scan_vertical_candidates(**controls, target_breakeven=None)
        targeted, _ = scan_vertical_candidates(**controls, target_breakeven=105)
        self.assertEqual({row["id"] for row in no_target}, {row["id"] for row in targeted})
        self.assertEqual(len(annual), 2)
        self.assertEqual([row["cost"] for row in no_target],
                         sorted(row["cost"] for row in no_target))
        self.assertTrue(all(row["reward_risk"] >= 2 for row in no_target))

    def test_all_qualified_csv_includes_every_page_and_exact_filter_scope(self):
        import csv
        import io
        from src.vertical_options_ui import (
            _qualified_spreads_csv, _sort_qualified_spreads, _QUALIFIED_SORT_FIELDS,
        )
        expiry = date(2029, 1, 19)
        rows = (
            [self._row(expiry, "CALL", 100 + n, 30 - .3 * n) for n in range(22)]
            + [self._row(expiry, "PUT", 100 + n, 5 + .3 * n) for n in range(22)]
        )
        candidates, annual = scan_vertical_candidates(
            symbol="SPY", spot_last=103, option_rows=rows,
            target_breakeven=103, max_cost=None, max_per_expiration=None,
        )
        self.assertEqual(len(candidates), 462)  # 231 per side; exceeds 200-row screen page.
        self.assertIn("EXPIRATION", _QUALIFIED_SORT_FIELDS)
        ordered = _sort_qualified_spreads(candidates, "R:R", "DESC", 103)
        calls = [item for item in ordered if item["call_put"] == "CALL"]
        self.assertEqual(len(calls), 231)
        kwargs = dict(
            annual_ids=annual, source="E*TRADE", loaded_at=1800000000,
            target=103.0, max_cost=None,
        )
        full = list(csv.DictReader(io.StringIO(_qualified_spreads_csv(ordered, **kwargs))))
        subset = list(csv.DictReader(io.StringIO(_qualified_spreads_csv(calls, **kwargs))))
        self.assertEqual(len(full), 462)
        self.assertEqual(len(subset), 231)
        self.assertEqual(set(item["Type"] for item in full), {"CALL", "PUT"})
        self.assertTrue(all(item["Type"] == "CALL" for item in subset))
        self.assertEqual([item["Risk Reward (to 1)"] for item in full],
                         sorted([item["Risk Reward (to 1)"] for item in full],
                                key=float, reverse=True))
        self.assertEqual(full[0]["Quote Source"], "E*TRADE")
        self.assertEqual(full[0]["Max Cost Filter ($)"], "")
        self.assertEqual(full[0]["Orderable"], "NO")  # LAST* is informational only.
        self.assertEqual(full[0]["Fill Basis"], "LAST*")
        self.assertTrue(full[0]["OptionStrat URL"].startswith("https://optionstrat.com/"))
        self.assertEqual(sum(item["Annual Best"] == "YES" for item in full), len(annual))
        self.assertTrue(full[0]["Quote Snapshot"].startswith("2027-"))

    def test_qualified_sort_is_deterministic_and_does_not_mutate_scan_order(self):
        from src.vertical_options_ui import _sort_qualified_spreads
        expiry1, expiry2 = date(2027, 1, 15), date(2029, 1, 19)
        values = [
            dict(id="A", grade=2, cost=200, reward_risk=2.5,
                 breakeven=103, max_profit=500, expiry=expiry2,
                 buy_strike=100, sell_strike=105, buy_last=4, sell_last=2, width=5),
            dict(id="B", grade=0, cost=100, reward_risk=5.0,
                 breakeven=99, max_profit=900, expiry=expiry1,
                 buy_strike=90, sell_strike=105, buy_last=7, sell_last=6, width=15),
            dict(id="C", grade=1, cost=150, reward_risk=3.5,
                 breakeven=101, max_profit=600, expiry=expiry2,
                 buy_strike=95, sell_strike=110, buy_last=6, sell_last=4.5, width=15),
        ]
        original = [item["id"] for item in values]
        self.assertEqual(
            [item["id"] for item in _sort_qualified_spreads(values, "COST", "ASC", 100)],
            ["B", "C", "A"],
        )
        self.assertEqual(
            [item["id"] for item in _sort_qualified_spreads(values, "COST", "DESC", 100)],
            ["A", "C", "B"],
        )
        self.assertEqual(
            [item["id"] for item in _sort_qualified_spreads(values, "R:R", "DESC", 100)],
            ["B", "C", "A"],
        )
        self.assertEqual(
            [item["id"] for item in _sort_qualified_spreads(values, "FILL + TARGET", "ASC", 100)],
            ["B", "C", "A"],
        )
        self.assertEqual(
            [item["id"] for item in _sort_qualified_spreads(values, "TARGET DISTANCE", "ASC", 100)],
            ["B", "C", "A"],
        )
        self.assertEqual(
            [item["id"] for item in _sort_qualified_spreads(values, "EXPIRATION", "ASC", 100)],
            ["B", "A", "C"],
        )
        self.assertEqual([item["id"] for item in values], original)
        with self.assertRaises(ValueError):
            _sort_qualified_spreads(values, "UNSUPPORTED", "ASC", 100)
        with self.assertRaises(ValueError):
            _sort_qualified_spreads(values, "COST", "BACKWARD", 100)

    def test_exhaustive_pairing_returns_every_unique_call_and_put_vertical(self):
        # 8 distinct strikes -> nC2 = 28 legal combinations per side.
        # Reversing a leg pair would be a credit spread, not another debit.
        expiry = date(2029, 1, 19)
        rows = [
            self._row(expiry, "CALL", 100 + index, 30 - .3 * index)
            for index in range(8)
        ] + [
            self._row(expiry, "PUT", 100 + index, 5 + .3 * index)
            for index in range(8)
        ]
        limited, _ = scan_vertical_candidates(
            symbol="SPY", spot_last=103, option_rows=rows,
            target_breakeven=103, max_cost=None,
        )
        exhaustive, winners = scan_vertical_candidates(
            symbol="SPY", spot_last=103, option_rows=rows,
            target_breakeven=103, max_cost=None,
            max_per_expiration=None,
        )
        self.assertEqual(len(limited), 20)
        self.assertEqual(len(exhaustive), 56)
        self.assertEqual(
            {side: sum(row["call_put"] == side for row in exhaustive)
             for side in ("CALL", "PUT")},
            {"CALL": 28, "PUT": 28},
        )
        self.assertEqual(len({row["id"] for row in exhaustive}), 56)
        self.assertTrue(winners.issubset({row["id"] for row in exhaustive}))
        self.assertTrue(all(row["reward_risk"] >= 2 for row in exhaustive))
        self.assertTrue(all(
            row["buy_strike"] < row["sell_strike"] if row["call_put"] == "CALL"
            else row["buy_strike"] > row["sell_strike"] for row in exhaustive
        ))
        reversed_rows, reversed_winners = scan_vertical_candidates(
            symbol="SPY", spot_last=103, option_rows=reversed(rows),
            target_breakeven=103, max_cost=None, max_per_expiration=None,
        )
        self.assertEqual([row["id"] for row in exhaustive],
                         [row["id"] for row in reversed_rows])
        self.assertEqual(winners, reversed_winners)

    def test_exhaustive_pairing_respects_budget_and_exact_two_to_one_cutoff(self):
        expiry = date(2029, 1, 19)
        rows = [
            self._row(expiry, "CALL", 100, 3),
            self._row(expiry, "CALL", 103, 2),
            self._row(expiry, "CALL", 106, 1),
        ]
        candidates, _ = scan_vertical_candidates(
            symbol="SPY", spot_last=101, option_rows=rows,
            target_breakeven=101, max_cost=100, max_per_expiration=None,
        )
        self.assertEqual(len(candidates), 2)  # 100/103 and 103/106, not 100/106.
        self.assertTrue(all(row["reward_risk"] >= 2 for row in candidates))
        self.assertTrue(all(row["cost"] <= 100 for row in candidates))
        with self.assertRaisesRegex(ValueError, "positive integer"):
            scan_vertical_candidates(
                symbol="SPY", spot_last=101, option_rows=rows,
                target_breakeven=101, max_cost=None, max_per_expiration=0,
            )

    def test_scan_annual_winners_use_all_qualifying_pairs_before_cap(self):
        early = date(2026, 11, 20)
        late = date(2026, 12, 18)
        next_year = date(2027, 1, 15)
        rows = [
            self._row(early, "CALL", 100, 4),
            self._row(early, "CALL", 105, 3),
            self._row(early, "CALL", 110, 2),
            self._row(late, "CALL", 100, 3),
            self._row(late, "CALL", 110, 2),
            self._row(next_year, "CALL", 100, 3),
            self._row(next_year, "CALL", 105, 2),
        ]
        found, annual = scan_vertical_candidates(
            symbol="SPY", spot_last=101, option_rows=(row for row in rows),
            target_breakeven=102, max_cost=300, max_per_expiration=1,
        )
        self.assertEqual(len(found), 3)
        self.assertEqual(len({row["expiry"] for row in found}), 3)
        self.assertEqual(len(annual), 2)
        self.assertEqual({row["year"] for row in found if row["id"] in annual},
                         {2026, 2027})
        self.assertEqual(next(row for row in found if row["year"] == 2026
                              and row["id"] in annual)["expiry"], early)
        self.assertEqual(found[0]["expiry"], early)
        self.assertEqual(found[0]["breakeven"], 102)
        self.assertLess(found[0]["reward_risk"],
                        next(row for row in found if row["expiry"] == late)["reward_risk"])

    def test_scan_cost_breaks_equal_ratio_and_breakeven_ties(self):
        dear = date(2027, 5, 21)
        cheap = date(2027, 6, 18)
        rows = [
            self._row(dear, "CALL", 99, 3),
            self._row(dear, "CALL", 105, 1),
            self._row(cheap, "CALL", 100, 2),
            self._row(cheap, "CALL", 103, 1),
        ]
        found, annual = scan_vertical_candidates(
            symbol="SPY", spot_last=100, option_rows=rows,
            target_breakeven=101, max_cost=200,
        )
        self.assertEqual([row["cost"] for row in found], [100, 200])
        self.assertEqual([row["reward_risk"] for row in found], [2, 2])
        self.assertEqual([row["breakeven"] for row in found], [101, 101])
        self.assertEqual(annual, {found[0]["id"]})

    def test_scan_higher_ratio_breaks_equal_breakeven_and_cost_ties(self):
        low_ratio = date(2027, 7, 16)
        high_ratio = date(2027, 8, 20)
        rows = [
            self._row(low_ratio, "CALL", 100, 2),
            self._row(low_ratio, "CALL", 103, 1),
            self._row(high_ratio, "CALL", 100, 2),
            self._row(high_ratio, "CALL", 105, 1),
        ]
        found, annual = scan_vertical_candidates(
            symbol="SPY", spot_last=100, option_rows=rows,
            target_breakeven=101, max_cost=100,
        )
        self.assertEqual([row["reward_risk"] for row in found], [4, 2])
        self.assertEqual([row["breakeven"] for row in found], [101, 101])
        self.assertEqual([row["cost"] for row in found], [100, 100])
        self.assertEqual(annual, {found[0]["id"]})

    def test_scan_rejects_credit_and_debit_at_or_above_width(self):
        rows = [
            self._row(date(2027, 4, 16), "CALL", 100, 1),
            self._row(date(2027, 4, 16), "CALL", 105, 2),
            self._row(date(2027, 5, 21), "CALL", 100, 6),
            self._row(date(2027, 5, 21), "CALL", 105, 1),
            self._row(date(2027, 6, 18), "PUT", 100, 1),
            self._row(date(2027, 6, 18), "PUT", 105, 7),
        ]
        found, annual = scan_vertical_candidates(
            symbol="SPY", spot_last=100, option_rows=rows,
            target_breakeven=101, max_cost=1000,
        )
        self.assertEqual((found, annual), ([], set()))

    def test_scan_rejects_unusable_last_and_is_input_order_independent(self):
        expiry = date(2027, 3, 19)
        rows = [
            self._row(expiry, "CALL", 100, 3, osi="BUY-C"),
            self._row(expiry, "CALL", 105, 2, osi="SELL-C"),
            self._row(expiry, "PUT", 95, 2, osi="SELL-P"),
            self._row(expiry, "PUT", 100, 3, osi="BUY-P"),
            self._row(expiry, "CALL", 110, None),
            self._row(expiry, "CALL", 115, float("nan")),
            self._row(expiry, "CALL", 120, float("inf")),
            self._row(expiry, "CALL", 125, 0),
            self._row(expiry, "CALL", 130, -1),
        ]
        arguments = dict(symbol="SPY", spot_last=100, target_breakeven=100,
                         max_cost=100)
        first, first_annual = scan_vertical_candidates(option_rows=rows, **arguments)
        reverse, reverse_annual = scan_vertical_candidates(
            option_rows=reversed(rows), **arguments,
        )
        self.assertEqual([row["id"] for row in first],
                         [row["id"] for row in reverse])
        self.assertEqual(first_annual, reverse_annual)
        self.assertEqual(len(first), 2)

    def test_optional_cost_has_no_ceiling_but_preserves_two_to_one_ratio(self):
        from src.vertical_options import price_vertical_quote
        quote = dict(
            buy_last=5, sell_last=2, buy_bid=4.9, buy_ask=5,
            sell_bid=2, sell_ask=2.1, width=10,
        )
        self.assertIsNone(price_vertical_quote(**quote, max_cost=200))
        eligible = price_vertical_quote(**quote, max_cost=None)
        self.assertEqual(eligible["cost"], 300)
        self.assertEqual(eligible["basis"], "ASK")
        expiry = date(2029, 1, 19)
        rows = [self._row(expiry, "CALL", 100, 5, bid=4.9, ask=5),
                self._row(expiry, "CALL", 110, 2, bid=2, ask=2.1)]
        candidates, _ = scan_vertical_candidates(
            symbol="SPY", spot_last=105, option_rows=rows,
            target_breakeven=105, max_cost=None,
        )
        self.assertTrue(candidates)
        self.assertEqual(candidates[0]["cost"], 300)
        self.assertGreaterEqual(candidates[0]["reward_risk"], 2)

    def test_scan_validates_controls(self):
        arguments = dict(symbol="SPY", spot_last=100, option_rows=[],
                         target_breakeven=100, max_cost=100)
        for change in ({"spot_last": float("nan")},
                       {"target_breakeven": 0}, {"max_cost": float("inf")},
                       {"max_per_expiration": 0},
                       {"min_reward_risk": 0}, {"min_reward_risk": -1},
                       {"min_reward_risk": float("nan")},
                       {"min_reward_risk": float("inf")}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                scan_vertical_candidates(**(arguments | change))

    def test_optionstrat_call_and_put_links_use_exact_leg_sides(self):
        from src.vertical_options_ui import _optionstrat_url

        base = {"symbol": "SPY", "expiry": date(2027, 1, 15), "buy_strike": 600}
        call = _optionstrat_url(base | {"call_put": "CALL", "sell_strike": 605})
        put = _optionstrat_url(base | {"call_put": "PUT", "sell_strike": 595})
        self.assertEqual(
            call,
            "https://optionstrat.com/build/bull-call-spread/SPY/"
            ".SPY270115C600,-.SPY270115C605",
        )
        self.assertEqual(
            put,
            "https://optionstrat.com/build/bear-put-spread/SPY/"
            "-.SPY270115P595,.SPY270115P600",
        )

    def test_tradingview_handoff_charts_exact_buy_minus_sell_legs(self):
        from src.vertical_options_ui import _tradingview_spread_url, _spread_table_row
        from urllib.parse import parse_qs, urlsplit

        soxx = {
            "symbol": "SOXX", "expiry": date(2029, 1, 19),
            "call_put": "CALL", "buy_strike": 395, "sell_strike": 890,
        }
        url = _tradingview_spread_url(soxx)
        self.assertEqual(urlsplit(url).scheme, "https")
        self.assertEqual(urlsplit(url).hostname, "www.tradingview.com")
        self.assertEqual(urlsplit(url).path, "/chart/")
        self.assertEqual(parse_qs(urlsplit(url).query)["symbol"],
                         ["OPRA:SOXX290119C395.0-OPRA:SOXX290119C890.0"])
        self.assertEqual(
            parse_qs(urlsplit(_tradingview_spread_url(soxx | {
                "call_put": "PUT", "buy_strike": 890, "sell_strike": 395,
            })).query)["symbol"],
            ["OPRA:SOXX290119P890.0-OPRA:SOXX290119P395.0"],
        )

        candidate = {
            **soxx, "id": "example", "buy_last": 6, "sell_last": 3,
            "cost": 300, "breakeven": 398, "reward_risk": 0.667,
            "max_profit": 200, "basis": "LAST",
        }
        rendered = _spread_table_row(candidate, set())
        self.assertEqual(rendered["tradingview_url"], url)
        self.assertIn("optionstrat.com", rendered["optionstrat_url"])
        self.assertEqual(len(rendered["values"]), 12)

    def test_tradingview_preserves_option_roots_fractional_strikes_and_identity(self):
        from src.vertical_options_ui import (
            _tradingview_spread_formula, _tradingview_spread_url,
        )
        base = {"symbol": "SPX", "expiry": date(2027, 1, 15), "call_put": "CALL",
                "buy_strike": 6000, "sell_strike": 6005,
                "buy_osi": "SPXW  270115C06000000", "sell_osi": "SPXW  270115C06005000"}
        self.assertEqual(
            _tradingview_spread_formula(base),
            "OPRA:SPXW270115C6000.0-OPRA:SPXW270115C6005.0",
        )
        fractional = {"symbol": "SPY", "expiry": date(2027, 1, 15), "call_put": "PUT",
                      "buy_strike": 600.5, "sell_strike": 595.125,
                      "buy_osi": "SPY270115P00600500", "sell_osi": ".SPY270115P595.125"}
        self.assertEqual(
            _tradingview_spread_formula(fractional),
            "OPRA:SPY270115P600.5-OPRA:SPY270115P595.125",
        )
        self.assertEqual(_tradingview_spread_url(base, exchange="NYSE"),
                         _tradingview_spread_url(base, exchange="UNKNOWN"))
        self.assertIn("C6000.125-", _tradingview_spread_formula(base | {
            "buy_strike": 6000.125, "buy_osi": ".SPXW270115C6000.125",
        }))
        for bad in ({"symbol": "SPY"}, base | {"buy_strike": float("nan")},
                    base | {"sell_strike": -1}, base | {"call_put": "OTHER"},
                    base | {"buy_osi": "SPXW270116C06000000"},
                    base | {"buy_osi": "SPXW270115P06000000"},
                    base | {"sell_osi": "SPXW270115C06010000"},
                    base | {"buy_osi": "bad-root"}):
            with self.subTest(bad=bad):
                self.assertEqual(_tradingview_spread_url(bad), "")

    def test_tradingview_existing_quote_listing_mapping(self):
        from src.vertical_options_ui import _tradingview_listing_exchange
        self.assertEqual(_tradingview_listing_exchange("SOXX"), "NASDAQ")
        self.assertEqual(_tradingview_listing_exchange("SPY"), "AMEX")
        self.assertEqual(_tradingview_listing_exchange("SPX"), "SP")
        for primary, expected in [("NYSE", "NYSE"), ("NASDAQ", "NASDAQ"),
                                  ("ARCA", "AMEX"), ("WRONG", "")]:
            quote = {"QuoteResponse": {"QuoteData": [{"All": {"primaryExchange": primary}}]}}
            self.assertEqual(_tradingview_listing_exchange("EXAMPLE", quote), expected)

    def test_tradingview_accepts_documented_etrade_dash_padding(self):
        from src.vertical_options_ui import _tradingview_spread_formula
        from src.option_book import extract_option_rows
        from src.vertical_options import scan_vertical_candidates
        expiry = date(2026, 10, 30)
        payload = {"OptionChainResponse": {"OptionPair": [{"Call": {
            "strikePrice": strike, "lastPrice": price,
            "osiKey": f"SOXX--261030C{strike * 1000:08d}",
        }} for strike, price in [(415, 100), (760, 5)]]}}
        rows = extract_option_rows(payload, expiry=expiry)
        candidates, _ = scan_vertical_candidates(symbol="SOXX", spot_last=511.06,
            option_rows=rows, target_breakeven=510, max_cost=None)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(_tradingview_spread_formula(candidates[0]),
                         "OPRA:SOXX261030C415.0-OPRA:SOXX261030C760.0")
        for root, padding in [("F", "-----"), ("GE", "----"), ("IBM", "---"), ("SPXW", "--")]:
            base = {"symbol": root, "expiry": expiry, "call_put": "PUT",
                    "buy_strike": 101.5, "sell_strike": 100,
                    "buy_osi": f"{root}{padding}261030P00101500",
                    "sell_osi": f"{root}{padding}261030P00100000"}
            self.assertEqual(_tradingview_spread_formula(base),
                             f"OPRA:{root}261030P101.5-OPRA:{root}261030P100.0")
            self.assertEqual(_tradingview_spread_formula(base | {"buy_strike": 102}), "")

    def test_tradingview_links_are_isolated_nontrading_actions(self):
        source = (Path(__file__).resolve().parents[1]
                  / "src" / "components" / "vo_spread_scroller_v1" / "index.html"
                  ).read_text(encoding="utf-8")
        ui = (Path(__file__).resolve().parents[1]
              / "src" / "vertical_options_ui.py").read_text(encoding="utf-8")
        self.assertIn('safeTradingViewUrl(row.tradingview_url)', source)
        self.assertIn('safeOptionStratUrl(row.optionstrat_url)', source)
        self.assertIn('url.hostname==="www.tradingview.com"', source)
        self.assertIn('url.pathname==="/chart/"', source)
        self.assertNotIn('/options/strategies/handbook/', source)
        self.assertIn('open.rel="noopener noreferrer"', source)
        self.assertIn('["SELECT","OS / TV","TICKER"', source)
        self.assertIn('st.columns(2, gap="small")', ui)
        self.assertIn('OPEN SPREAD CHART IN TRADINGVIEW', ui)
        self.assertIn('BUY premium minus SELL premium, per share.', ui)

    def test_scan_controls_accept_prices_and_reward_risk_ratio(self):
        from src.vertical_options_ui import _entered_price, _entered_reward_risk

        self.assertEqual(_entered_price("$1,234.50", "target breakeven"), 1234.5)
        self.assertEqual(_entered_price("$250", "maximum cost"), 250)
        for text, expected in (("2", 2.0), ("1:2", 2.0), ("1:1.5", 1.5), ("3", 3.0)):
            with self.subTest(text=text):
                self.assertEqual(_entered_reward_risk(text), expected)
        for value in ("", "0", "-1", "nan", "inf"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _entered_price(value, "maximum cost")
            with self.subTest(ratio=value), self.assertRaises(ValueError):
                _entered_reward_risk(value)

    def test_optionstrat_uses_actual_weekly_option_root(self):
        from src.vertical_options_ui import _optionstrat_url

        url = _optionstrat_url({
            "symbol": "SPX", "expiry": date(2027, 1, 15), "call_put": "CALL",
            "buy_strike": 6000, "sell_strike": 6005,
            "buy_osi": "SPXW  270115C06000000",
            "sell_osi": "SPXW  270115C06005000",
        })
        self.assertEqual(
            url,
            "https://optionstrat.com/build/bull-call-spread/SPX/"
            ".SPXW270115C6000,-.SPXW270115C6005",
        )

    def test_vertical_dropdown_text_contrast(self):
        """Current Streamlit uses React Aria [data-tag], not BaseWeb chips."""
        source = (Path(__file__).resolve().parents[1]
                  / "src" / "vertical_options_ui.py").read_text(encoding="utf-8")
        self.assertIn(
            '.st-key-vertical_options_workspace [data-testid="stMultiSelect"] [data-tag]',
            source,
        )
        self.assertIn('[data-tag] [title]', source)
        self.assertIn('[data-testid="stMultiSelectDropdown"]', source)
        self.assertIn('background:#fb8b1e!important;', source)
        self.assertIn('-webkit-text-fill-color:#000000!important;', source)
        self.assertNotIn('[data-baseweb="tag"]', source)

    def test_call_debit_vertical_payload(self):
        payload = build_vertical_preview_payload(
            symbol="SPY",
            call_put="CALL",
            expiry=date(2026, 12, 18),
            buy_strike=700,
            sell_strike=705,
            quantity=3,
            limit_price=1.25,
            order_term="GOOD_FOR_DAY",
            client_order_id="VO123",
        )
        request = payload["PreviewOrderRequest"]
        self.assertEqual(request["orderType"], "SPREADS")
        order = request["Order"][0]
        self.assertEqual(order["priceType"], "NET_DEBIT")
        self.assertEqual(order["limitPrice"], 1.25)
        self.assertEqual(order["orderTerm"], "GOOD_FOR_DAY")
        instruments = order["Instrument"]
        self.assertEqual([leg["orderAction"] for leg in instruments], ["BUY_OPEN", "SELL_OPEN"])
        self.assertEqual([leg["Product"]["strikePrice"] for leg in instruments], [700.0, 705.0])
        self.assertTrue(all(leg["orderedQuantity"] == 3 for leg in instruments))

    def test_preview_limit_keeps_five_wide_spread_at_two_to_one_or_better(self):
        args = dict(symbol="SPY", call_put="CALL", expiry=date(2027, 1, 15),
                    buy_strike=100, sell_strike=105, quantity=1)
        accepted = build_vertical_preview_payload(**args, limit_price=1.66)
        self.assertEqual(accepted["PreviewOrderRequest"]["Order"][0]["limitPrice"], 1.66)
        precise = build_vertical_preview_payload(**args, limit_price=1.6666)
        self.assertEqual(precise["PreviewOrderRequest"]["Order"][0]["limitPrice"], 1.6666)
        with self.assertRaisesRegex(ValueError, "1:2"):
            build_vertical_preview_payload(**args, limit_price=1.66666)
        with self.assertRaisesRegex(ValueError, "1:2"):
            build_vertical_preview_payload(**args, limit_price=1.67)
        with self.assertRaises(ValueError):
            build_vertical_preview_payload(**args, limit_price=float("nan"))

    def test_preview_uses_user_reward_risk_floor_on_rounded_debit(self):
        args = dict(symbol="SPY", call_put="CALL", expiry=date(2027, 1, 15),
                    buy_strike=100, sell_strike=105, quantity=1)
        for minimum, edge in ((1.5, 2.0), (3.0, 1.25)):
            with self.subTest(minimum=minimum):
                payload = build_vertical_preview_payload(
                    **args, limit_price=edge, min_reward_risk=minimum)
                self.assertEqual(payload["PreviewOrderRequest"]["Order"][0]["limitPrice"], edge)
                with self.assertRaisesRegex(ValueError, f"1:{minimum:g}"):
                    build_vertical_preview_payload(
                        **args, limit_price=edge + 0.0001, min_reward_risk=minimum)
        rounded = build_vertical_preview_payload(
            **args, limit_price=2.00004, min_reward_risk=1.5)
        self.assertEqual(rounded["PreviewOrderRequest"]["Order"][0]["limitPrice"], 2.0)
        with self.assertRaisesRegex(ValueError, "1:1.5"):
            build_vertical_preview_payload(**args, limit_price=2.00006, min_reward_risk=1.5)
        for invalid in (0, -1, float("nan"), float("inf")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                build_vertical_preview_payload(**args, limit_price=1, min_reward_risk=invalid)

    def test_put_debit_vertical_requires_buy_above_sell(self):
        validate_vertical(
            call_put="PUT",
            buy_strike=700,
            sell_strike=695,
            quantity=1,
        )
        with self.assertRaisesRegex(ValueError, "BUY strike above SELL strike"):
            validate_vertical(
                call_put="PUT",
                buy_strike=695,
                sell_strike=700,
                quantity=1,
            )

    def test_call_debit_vertical_requires_buy_below_sell(self):
        with self.assertRaisesRegex(ValueError, "BUY strike below SELL strike"):
            validate_vertical(
                call_put="CALL",
                buy_strike=705,
                sell_strike=700,
                quantity=1,
            )

    def test_place_payload_carries_preview_id_and_exact_order(self):
        preview = build_vertical_preview_payload(
            symbol="AAPL",
            call_put="CALL",
            expiry=date(2026, 11, 20),
            buy_strike=250,
            sell_strike=255,
            quantity=2,
            limit_price=.90,
            client_order_id="VOABC",
        )
        place = build_place_payload(preview, 987654)
        request = place["PlaceOrderRequest"]
        self.assertEqual(request["PreviewIds"], [{"previewId": 987654}])
        self.assertEqual(request["clientOrderId"], "VOABC")
        self.assertEqual(request["Order"], preview["PreviewOrderRequest"]["Order"])


class PortfolioVerticalsTests(unittest.TestCase):
    def test_popup_survives_full_reruns_and_native_dismiss_stays_closed(self):
        from streamlit.testing.v1 import AppTest
        source = """
import streamlit as st
from unittest.mock import patch
import src.vertical_options_ui as vo

class FixtureBroker:
    is_offline = False
    def get_balance(self, key):
        st.session_state.setdefault("fixture_reads", []).append(("balance", key))
        return {"Computed": {"cashAvailableForInvestment": 100}}
    def get_portfolio(self, key):
        st.session_state.setdefault("fixture_reads", []).append(("portfolio", key))
        return []
    def cache_age(self, *args):
        return 5
    def __getattr__(self, name):
        st.session_state.setdefault("fixture_reads", []).append(("unexpected", name))
        raise AssertionError("Unexpected broker method: " + name)

st.session_state.setdefault("etrade_accounts", [
    {"accountIdKey": "fixture-b", "accountId": "87651234", "accountDesc": "Other"},
    {"accountIdKey": "fixture-a", "accountId": "12345474", "accountDesc": "Raj"}])
st.session_state.setdefault("risk_sizing_account", 0)
st.session_state.setdefault("_vo_workspace_ready", "default")
st.session_state.setdefault("_vo_pricing_mode_hydrated", True)
st.session_state.setdefault("_vo_pricing_mode_preference", "NORMAL")
st.session_state.setdefault("vo_scan_result", {"symbol": "EXISTING", "scope": "retained"})
st.session_state.setdefault("vo_review_bundle", {"fingerprint": "reviewed"})
st.session_state.setdefault("vo_live_confirm", True)
# AppTest has no browser components; hydrate only those read-only preferences.
with (patch.object(vo, "_PRICING_PREFERENCE_COMPONENT", return_value=None),
      patch.object(vo, "hydrate_gex_snapshots", return_value=False)):
    if not st.session_state.get("fixture_hide_feature"):
        vo.render_vertical_options(FixtureBroker(), lambda: None)
"""
        app = AppTest.from_string(source, default_timeout=10).run()
        self.assertFalse(app.exception)
        self.assertEqual(len(app.get("dialog")), 0)
        app.button(key="vo_portfolio_open").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(len(app.get("dialog")), 1)
        self.assertEqual(app.multiselect(key="vo_portfolio_accounts").value, ["fixture-a"])
        self.assertEqual([read for read in app.session_state["fixture_reads"] if read[0] == "portfolio"],
                         [("portfolio", "fixture-a")])
        app.multiselect(key="vo_portfolio_accounts").set_value(["fixture-a", "fixture-b"]).run()
        self.assertCountEqual(app.multiselect(key="vo_portfolio_accounts").value,
                              ["fixture-a", "fixture-b"])
        app.multiselect(key="vo_portfolio_accounts").set_value(["fixture-b"]).run()
        app.run()  # Reproduce a full app rerun while the popup remains open.
        self.assertFalse(app.exception)
        self.assertEqual(len(app.get("dialog")), 1)
        self.assertEqual(app.multiselect(key="vo_portfolio_accounts").value, ["fixture-b"])
        self.assertTrue(app.session_state["_vo_portfolio_dialog_open"])

        # AppTest has no native dialog-close helper; send its actual dismiss event.
        dialog_id = app.get("dialog")[0].proto.dialog.id
        self.assertTrue(dialog_id)
        widget_states = app._tree.get_widget_states()
        widget_states.widgets.add(id=dialog_id, trigger_value=True)
        app._run(widget_states)
        self.assertFalse(app.exception)
        self.assertNotIn("_vo_portfolio_dialog_open", app.session_state)
        self.assertEqual(len(app.get("dialog")), 0)
        reads_after_dismiss = list(app.session_state["fixture_reads"])
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(len(app.get("dialog")), 0)
        self.assertEqual([read for read in app.session_state["fixture_reads"] if read[0] == "portfolio"],
                         [read for read in reads_after_dismiss if read[0] == "portfolio"])
        app.button(key="vo_portfolio_open").click().run()
        self.assertEqual(app.multiselect(key="vo_portfolio_accounts").value, ["fixture-b"])
        app.multiselect(key="vo_portfolio_accounts").set_value([]).run()
        reads_after_clear = list(app.session_state["fixture_reads"])
        app.run()
        self.assertEqual(app.multiselect(key="vo_portfolio_accounts").value, [])
        self.assertEqual([read for read in app.session_state["fixture_reads"] if read[0] == "portfolio"],
                         [read for read in reads_after_clear if read[0] == "portfolio"])
        widget_states = app._tree.get_widget_states()
        widget_states.widgets.add(id=app.get("dialog")[0].proto.dialog.id, trigger_value=True)
        app._run(widget_states)
        app.run()
        self.assertEqual(len(app.get("dialog")), 0)
        app.button(key="vo_portfolio_open").click().run()
        self.assertEqual(app.multiselect(key="vo_portfolio_accounts").value, [])

        # Leaving this tab removes the widget; the user's empty selection survives.
        app.session_state["fixture_hide_feature"] = True
        app.run()
        self.assertNotIn("vo_portfolio_accounts", app.session_state)
        app.session_state["fixture_hide_feature"] = False
        app.run()
        self.assertEqual(app.multiselect(key="vo_portfolio_accounts").value, [])
        app.multiselect(key="vo_portfolio_accounts").set_value(["fixture-b"]).run()
        app.session_state["fixture_hide_feature"] = True
        app.run()
        self.assertNotIn("vo_portfolio_accounts", app.session_state)
        app.session_state["fixture_hide_feature"] = False
        app.run()
        self.assertEqual(app.multiselect(key="vo_portfolio_accounts").value, ["fixture-b"])

        # A removed account cannot stay selected or cause a portfolio read.
        app.session_state["etrade_accounts"] = [app.session_state["etrade_accounts"][1]]
        reads_before_removal = list(app.session_state["fixture_reads"])
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(app.multiselect(key="vo_portfolio_accounts").value, [])
        self.assertEqual([read for read in app.session_state["fixture_reads"] if read[0] == "portfolio"],
                         [read for read in reads_before_removal if read[0] == "portfolio"])
        self.assertTrue(all(read[0] in {"balance", "portfolio"}
                            for read in app.session_state["fixture_reads"]))
        self.assertEqual(app.session_state["vo_scan_result"], {"symbol": "EXISTING", "scope": "retained"})
        self.assertEqual(app.session_state["vo_review_bundle"], {"fingerprint": "reviewed"})
        self.assertTrue(app.session_state["vo_live_confirm"])

        # A fresh session without Raj uses its first valid account, independently of Risk.
        fallback = AppTest.from_string(source, default_timeout=10)
        fallback.session_state["etrade_accounts"] = [None, {},
            {"accountIdKey": "fixture-c", "accountId": "91234444", "accountDesc": "First"},
            {"accountIdKey": "fixture-b", "accountId": "87651234", "accountDesc": "Other"}]
        fallback.session_state["risk_sizing_account"] = 3
        fallback.run()
        fallback.button(key="vo_portfolio_open").click().run()
        self.assertFalse(fallback.exception)
        self.assertEqual(fallback.multiselect(key="vo_portfolio_accounts").value, ["fixture-c"])

    @staticmethod
    def _position(strike, side, *, call_put="CALL", quantity=2, premium=1,
                  gain=0, symbol="SPY", expiry=date(2027, 1, 15), root=None):
        root = root or symbol
        return {
            "Product": {"symbol": symbol, "securityType": "OPTN", "callPut": call_put,
                        "expiryYear": expiry.year, "expiryMonth": expiry.month,
                        "expiryDay": expiry.day, "strikePrice": strike},
            "osiKey": f"{root:<6}{expiry:%y%m%d}{call_put[0]}{round(strike * 1000):08d}",
            "positionType": side, "quantity": quantity, "pricePaid": premium,
            "totalCost": abs(quantity) * premium * 100 * (-1 if side == "SHORT" else 1),
            "totalGain": gain, "marketValue": 99999,
            "Complete": {"optionMultiplier": 100, "optionsAdjustedFlag": False},
        }

    def test_four_vertical_strategies_use_cost_basis_and_quantity(self):
        from src.vertical_options_ui import _portfolio_verticals
        for call_put, buy, sell, buy_premium, sell_premium, strategy, entry, be, gain, loss in (
            ("CALL", 100, 105, 3, 1, "Bull call debit", 2, 102, 600, 400),
            ("PUT", 105, 100, 3, 1, "Bear put debit", 2, 103, 600, 400),
            ("CALL", 105, 100, 1, 3, "Bear call credit", -2, 102, 400, 600),
            ("PUT", 100, 105, 1, 3, "Bull put credit", -2, 103, 400, 600),
        ):
            with self.subTest(strategy=strategy):
                positions = [self._position(buy, "LONG", call_put=call_put,
                                            premium=buy_premium, gain=80),
                             self._position(sell, "SHORT", call_put=call_put,
                                            premium=sell_premium, gain=-30)]
                spreads, unmatched = _portfolio_verticals(positions)
                self.assertEqual(unmatched, [])
                self.assertEqual(len(spreads), 1)
                spread = spreads[0]
                self.assertEqual(spread["symbol"], "SPY")
                self.assertEqual(spread["expiry"], date(2027, 1, 15))
                self.assertEqual(spread["call_put"], call_put)
                self.assertEqual(spread["buy_strike"], buy)
                self.assertEqual(spread["sell_strike"], sell)
                self.assertEqual(spread["quantity"], 2)
                self.assertEqual(spread["strategy"], strategy)
                for field, expected in (("entry", entry), ("breakeven", be),
                                        ("max_gain", gain), ("max_loss", loss), ("pnl", 50)):
                    self.assertAlmostEqual(spread[field], expected)

    def test_unequal_quantities_prorate_pnl_and_keep_residual_leg(self):
        from src.vertical_options_ui import _portfolio_verticals
        spreads, unmatched = _portfolio_verticals([
            self._position(100, "LONG", quantity=3, premium=3, gain=90),
            self._position(105, "SHORT", quantity=2, premium=1, gain=-20),
        ])
        self.assertEqual(len(spreads), 1)
        self.assertEqual(spreads[0]["quantity"], 2)
        self.assertEqual(spreads[0]["entry"], 2)
        self.assertEqual(spreads[0]["pnl"], 40)
        self.assertEqual(spreads[0]["max_gain"], 600)
        self.assertEqual(spreads[0]["max_loss"], 400)
        self.assertEqual(len(unmatched), 1)
        self.assertEqual(unmatched[0]["quantity"], 1)

    def test_signed_short_quantity_is_not_double_negated(self):
        from src.vertical_options_ui import _portfolio_verticals
        spreads, unmatched = _portfolio_verticals([
            self._position(100, "LONG", premium=3, gain=60),
            self._position(105, "SHORT", quantity=-2, premium=1, gain=-10),
        ])
        self.assertEqual(unmatched, [])
        self.assertEqual(spreads[0]["quantity"], 2)
        self.assertEqual(spreads[0]["entry"], 2)
        self.assertEqual(spreads[0]["pnl"], 50)

    def test_pairing_never_crosses_symbol_expiry_type_or_option_root(self):
        from src.vertical_options_ui import _portfolio_verticals
        long = self._position(100, "LONG", premium=3, symbol="SPX", root="SPXW")
        for change in ({"symbol": "SPY"}, {"expiry": date(2027, 2, 19)},
                       {"call_put": "PUT"}, {"root": "SPX"}):
            with self.subTest(change=change):
                short = self._position(105, "SHORT", **({"symbol": "SPX", "root": "SPXW"} | change))
                spreads, unmatched = _portfolio_verticals([long, short])
                self.assertEqual(spreads, [])
                self.assertEqual(len(unmatched), 2)

    def test_ambiguous_same_group_is_unpaired_instead_of_inventing_spreads(self):
        from src.vertical_options_ui import _portfolio_verticals
        spreads, unmatched = _portfolio_verticals([
            self._position(100, "LONG", premium=3),
            self._position(105, "SHORT"),
            self._position(110, "SHORT", premium=.5),
        ])
        self.assertEqual(spreads, [])
        self.assertEqual(len(unmatched), 3)

    def test_same_strike_and_same_direction_are_not_verticals(self):
        from src.vertical_options_ui import _portfolio_verticals
        for strike, side in ((100, "SHORT"), (105, "LONG")):
            with self.subTest(strike=strike, side=side):
                spreads, unmatched = _portfolio_verticals([
                    self._position(100, "LONG", premium=3), self._position(strike, side)])
                self.assertEqual(spreads, [])
                self.assertEqual(len(unmatched), 2)

    def test_incomplete_related_leg_prevents_false_unambiguous_pairing(self):
        from src.vertical_options_ui import _portfolio_verticals
        incomplete = self._position(110, "SHORT", premium=.5)
        incomplete["Complete"].pop("optionMultiplier")
        spreads, unmatched = _portfolio_verticals([
            self._position(100, "LONG", premium=3), self._position(105, "SHORT"), incomplete])
        self.assertEqual(spreads, [])
        self.assertEqual(len(unmatched), 3)

    def test_adjusted_unknown_multiplier_and_malformed_contracts_remain_unpaired(self):
        from copy import deepcopy
        from src.vertical_options_ui import _portfolio_verticals
        base = self._position(100, "LONG", premium=3)
        for field, value in (("quantity", .5), ("quantity", "invalid"),
                             ("positionType", "UNKNOWN"), ("osiKey", "malformed"),
                             ("strikePrice", float("nan")), ("expiryMonth", 13),
                             ("optionMultiplier", 10), ("optionMultiplier", None),
                             ("optionsAdjustedFlag", True), ("Complete", ["malformed"])):
            with self.subTest(field=field, value=value):
                malformed = deepcopy(base)
                target = (malformed["Product"] if field in {"strikePrice", "expiryMonth"}
                          else malformed["Complete"] if field in {
                              "optionMultiplier", "optionsAdjustedFlag"} else malformed)
                if value is None:
                    target.pop(field)
                else:
                    target[field] = value
                spreads, unmatched = _portfolio_verticals([
                    malformed, self._position(105, "SHORT")])
                self.assertEqual(spreads, [])
                self.assertEqual(len(unmatched), 2)

    def test_nonoptions_and_zero_positions_are_ignored(self):
        from src.vertical_options_ui import _portfolio_verticals
        stock = self._position(100, "LONG")
        stock["Product"]["securityType"] = "EQ"
        self.assertEqual(_portfolio_verticals([
            stock, self._position(105, "SHORT", quantity=0), None, {}]), ([], []))

    def test_cost_basis_prefers_total_cost_then_falls_back_to_price_paid(self):
        from src.vertical_options_ui import _portfolio_verticals
        long = self._position(100, "LONG", premium=3)
        short = self._position(105, "SHORT", premium=1)
        long["pricePaid"], short["pricePaid"] = 99, 88
        spreads, _ = _portfolio_verticals([long, short])
        self.assertEqual(spreads[0]["entry"], 2)
        long.pop("totalCost")
        short.pop("totalCost")
        long["pricePaid"], short["pricePaid"] = 3, -1
        spreads, _ = _portfolio_verticals([long, short])
        self.assertEqual(spreads[0]["entry"], 2)

    def test_missing_cost_preserves_pnl_without_using_last_or_market_value(self):
        from src.vertical_options_ui import _portfolio_verticals
        for invalid in (None, float("nan"), float("inf"), "invalid"):
            with self.subTest(invalid=invalid):
                long = self._position(100, "LONG", premium=3, gain=80)
                long["totalCost"] = long["pricePaid"] = invalid
                long["lastTrade"] = long["lastPrice"] = 3
                spreads, unmatched = _portfolio_verticals([
                    long, self._position(105, "SHORT", gain=-30)])
                self.assertEqual(unmatched, [])
                self.assertEqual(spreads[0]["pnl"], 50)
                for field in ("entry", "breakeven", "max_gain", "max_loss"):
                    self.assertIsNone(spreads[0][field])

    def test_missing_pnl_does_not_invent_zero_or_replace_broker_gain(self):
        from src.vertical_options_ui import _portfolio_verticals
        for invalid in (None, float("nan"), float("inf"), "invalid"):
            with self.subTest(invalid=invalid):
                long = self._position(100, "LONG", premium=3)
                long["totalGain"] = invalid
                spreads, unmatched = _portfolio_verticals([
                    long, self._position(105, "SHORT", gain=30)])
                self.assertEqual(unmatched, [])
                self.assertIsNone(spreads[0]["pnl"])
                self.assertEqual(spreads[0]["entry"], 2)
                self.assertEqual(spreads[0]["max_loss"], 400)

    def test_zero_premiums_are_valid_but_impossible_costs_have_no_payoff(self):
        from src.vertical_options_ui import _portfolio_verticals
        spreads, _ = _portfolio_verticals([
            self._position(100, "LONG", premium=0), self._position(105, "SHORT", premium=0)])
        self.assertEqual(spreads[0]["entry"], 0)
        self.assertEqual(spreads[0]["breakeven"], 100)
        self.assertEqual(spreads[0]["max_gain"], 1000)
        self.assertEqual(spreads[0]["max_loss"], 0)
        for buy, sell, buy_premium, sell_premium in ((100, 105, 7, 1), (100, 105, 1, 3),
                                                     (105, 100, 1, 7), (105, 100, 3, 1)):
            with self.subTest(buy=buy, sell=sell, premiums=(buy_premium, sell_premium)):
                spreads, unmatched = _portfolio_verticals([
                    self._position(buy, "LONG", premium=buy_premium),
                    self._position(sell, "SHORT", premium=sell_premium)])
                self.assertEqual(unmatched, [])
                for field in ("breakeven", "max_gain", "max_loss"):
                    self.assertIsNone(spreads[0][field])

    def test_normalization_preserves_broker_positions(self):
        from copy import deepcopy
        from src.vertical_options_ui import _portfolio_verticals
        positions = [self._position(100, "LONG", quantity=3, premium=3, gain=90),
                     self._position(105, "SHORT", quantity=-2, gain=-20)]
        before = deepcopy(positions)
        _portfolio_verticals(positions)
        self.assertEqual(positions, before)

    def test_credit_optionstrat_links_keep_long_short_legs_and_weekly_roots(self):
        from src.vertical_options_ui import _optionstrat_url
        base = {"symbol": "SPX", "expiry": date(2027, 1, 15)}
        call = _optionstrat_url(base | {"call_put": "CALL", "buy_strike": 6005,
            "sell_strike": 6000, "buy_osi": "SPXW  270115C06005000",
            "sell_osi": "SPXW  270115C06000000"})
        put = _optionstrat_url(base | {"call_put": "PUT", "buy_strike": 6000,
            "sell_strike": 6005, "buy_osi": "SPXW  270115P06000000",
            "sell_osi": "SPXW  270115P06005000"})
        self.assertTrue(call.startswith("https://optionstrat.com/build/bear-call-spread/SPX/"))
        self.assertEqual(set(call.rsplit("/", 1)[1].split(",")),
                         {".SPXW270115C6005", "-.SPXW270115C6000"})
        self.assertTrue(put.startswith("https://optionstrat.com/build/bull-put-spread/SPX/"))
        self.assertEqual(set(put.rsplit("/", 1)[1].split(",")),
                         {".SPXW270115P6000", "-.SPXW270115P6005"})

    def test_portfolio_loader_keeps_accounts_separate_and_preserves_trade_state(self):
        from copy import deepcopy
        from unittest.mock import MagicMock, call, patch
        import src.vertical_options_ui as vo
        accounts = [{"accountIdKey": "portfolio-a", "accountId": "12345474", "accountDesc": "Trading"},
                    {"accountIdKey": "portfolio-b", "accountId": "87651234", "accountDesc": "IRA"}]
        state = {"vo_accounts": ["portfolio-a"], "vo_scan_result": {"scope": "existing"},
                 "vo_limit_price": 1.25, "vo_selected_ids": ["checked-spread"],
                 "vo_review": {"fingerprint": "reviewed", "preview_ids": [321]},
                 "vo_confirm_live": True}
        before = deepcopy(state)
        client = MagicMock(is_offline=False)
        client.get_portfolio.side_effect = [[self._position(100, "LONG", premium=3)],
                                            [self._position(105, "SHORT")]]
        client.cache_age.side_effect = [7, 9]
        touch = MagicMock()
        with patch.object(vo.st, "session_state", state):
            snapshots = vo._load_portfolio_verticals(client, touch, accounts)
        self.assertEqual(len(snapshots), 2)
        self.assertEqual([row["account"] for row in snapshots], ["Trading // x5474", "IRA // x1234"])
        self.assertEqual([row["spreads"] for row in snapshots], [[], []])
        self.assertEqual([len(row["unmatched"]) for row in snapshots], [1, 1])
        self.assertEqual([row["age"] for row in snapshots], [7, 9])
        self.assertTrue(all(not row["error"] for row in snapshots))
        self.assertEqual(client.method_calls, [call.get_portfolio("portfolio-a"),
            call.cache_age("portfolio", "portfolio-a"), call.get_portfolio("portfolio-b"),
            call.cache_age("portfolio", "portfolio-b")])
        self.assertEqual(touch.call_count, 2)
        self.assertEqual(state, before)

    def test_portfolio_loader_uses_each_accounts_own_cost_and_pnl(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        accounts = [{"accountIdKey": "portfolio-a"}, {"accountIdKey": "portfolio-b"}]
        client = MagicMock(is_offline=False)
        client.get_portfolio.side_effect = [
            [self._position(100, "LONG", quantity=1, premium=3, gain=20),
             self._position(105, "SHORT", quantity=1, premium=1, gain=-5)],
            [self._position(100, "LONG", quantity=3, premium=4, gain=-90),
             self._position(105, "SHORT", quantity=3, premium=1, gain=30)],
        ]
        with patch.object(vo.st, "session_state", {}):
            snapshots = vo._load_portfolio_verticals(client, MagicMock(), accounts)
        self.assertEqual([row["spreads"][0]["quantity"] for row in snapshots], [1, 3])
        self.assertEqual([row["spreads"][0]["entry"] for row in snapshots], [2, 3])
        self.assertEqual([row["spreads"][0]["pnl"] for row in snapshots], [15, -60])
        self.assertEqual([row["spreads"][0]["max_loss"] for row in snapshots], [200, 900])

    def test_portfolio_loader_cache_flags_are_portfolio_specific(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        accounts = [{"accountIdKey": "portfolio-a"}]
        for offline, resource, stale, expected in (
            (False, "portfolio", False, False), (False, "portfolio", True, True),
            (True, "portfolio", False, True), (False, "balance", True, False),
        ):
            with self.subTest(offline=offline, resource=resource, stale=stale):
                client = MagicMock(is_offline=offline)
                client.get_portfolio.return_value = []
                client.cache_age.return_value = 30
                state = {"_etrade_cache_last_event": {"resource": resource, "stale": stale}}
                with patch.object(vo.st, "session_state", state):
                    snapshot = vo._load_portfolio_verticals(client, MagicMock(), accounts)[0]
                self.assertEqual(snapshot["cached"], expected)
                self.assertEqual(snapshot["age"], 30)
                self.assertFalse(snapshot["error"])

    def test_portfolio_loader_empty_is_distinct_from_missing_or_failed_response(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        accounts = [{"accountIdKey": "portfolio-a"}, {"accountIdKey": "portfolio-b"}]
        for response in ([], None, {}, RuntimeError("portfolio unavailable")):
            with self.subTest(response=response):
                client = MagicMock(is_offline=False)
                client.get_portfolio.side_effect = [response, [
                    self._position(100, "LONG", premium=3), self._position(105, "SHORT")]]
                with patch.object(vo.st, "session_state", {}):
                    snapshots = vo._load_portfolio_verticals(client, MagicMock(), accounts)
                self.assertEqual(bool(snapshots[0]["error"]), response != [])
                self.assertEqual(snapshots[0]["spreads"], [])
                self.assertEqual(snapshots[0]["unmatched"], [])
                self.assertFalse(snapshots[1]["error"])
                self.assertEqual(len(snapshots[1]["spreads"]), 1)

    def test_portfolio_loader_disconnected_does_not_claim_an_empty_portfolio(self):
        from unittest.mock import MagicMock, patch
        import src.vertical_options_ui as vo
        touch = MagicMock()
        with patch.object(vo.st, "session_state", {}):
            snapshots = vo._load_portfolio_verticals(None, touch, [{"accountIdKey": "portfolio-a"}])
        self.assertTrue(snapshots[0]["error"])
        self.assertEqual(snapshots[0]["spreads"], [])
        touch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
