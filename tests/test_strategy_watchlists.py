"""Watchlist synchronization, daily MA math and native widget state regressions."""

from datetime import datetime, timezone
import shutil
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from src import strategies_ui as strategy, pop_lab_ui as pop
from src.pop_lab_jobs import start_job
from src.watchlist_sources import holding_tickers


class StrategyWatchlistTests(unittest.TestCase):
    def test_filters_combine_tickers_side_and_signed_bounds_without_fabricating_history(self):
        histories = {s:pd.Series([100.] * 250) for s in ['SPY','QQQ','IWM']}
        quotes = {'SPY':105.,'QQQ':95.,'IWM':100.}
        symbols = ['SPY','QQQ','IWM','NEW']
        self.assertEqual(strategy.filter_symbols(symbols,histories,quotes),symbols)
        self.assertEqual(strategy.filter_symbols(symbols,histories,quotes,tickers='spy, qqq',side='Above'),['SPY'])
        self.assertEqual(strategy.filter_symbols(symbols,histories,quotes,side='Below',minimum=-6,maximum=-4),['QQQ'])
        self.assertEqual(strategy.filter_symbols(symbols,histories,quotes,minimum=0,maximum=0),['IWM'])
        with self.assertRaises(ValueError):
            strategy.filter_symbols(symbols,histories,quotes,minimum=5,maximum=-5)

    def test_primary_averages_are_first(self):
        self.assertEqual([entry[0] for entry in strategy.MOVING_AVERAGES[:2]], ["SMA 50", "SMA 200"])

    def test_ma_values_signed_distances_and_missing_windows(self):
        close = pd.Series(range(1, 251), dtype=float)
        row = strategy.average_values(close, 300)
        self.assertAlmostEqual(row["SMA 200"], 150.5)
        self.assertAlmostEqual(row["SMA 200 %"], (300 / 150.5 - 1) * 100)
        self.assertAlmostEqual(row["EMA 21"], close.ewm(span=21, adjust=False).mean().iloc[-1])
        self.assertLess(strategy.average_values(close, 100)["SMA 50 %"], 0)
        short = strategy.average_values(close.iloc[:10])
        self.assertIsNone(short["SMA 200"])
        self.assertIsNone(short["SMA 200 %"])
        self.assertIsNone(strategy.average_values(pd.Series(dtype=float))["Price"])

    def test_holdings_deduplicate_and_exclude_cash_bonds_closed_positions(self):
        rows = [dict(Product=dict(symbol=s, securityType=k), quantity=q) for s, k, q in
                [("AAPL", "EQ", 2), ("AAPL", "OPTN", 1), ("QQQ", "ETF", -2),
                 ("MSFT", "EQ", 0), ("123ABC", "BOND", 1), ("CASH", "CASH", 1)]]
        self.assertEqual(holding_tickers(rows), ["AAPL", "QQQ"])

    def test_gex_is_read_only_and_refreshes_complete_list_in_both_features(self):
        script = '''
import streamlit as st
from src import pop_lab_ui as pop
from src.watchlist_sources import gex_tickers
st.session_state.setdefault('_gex_state', {'tickers':['BRK.B','SPY','SPY','QQQ']})
state = st.session_state.get('watch_state', pop._clean_state({'selected_list':'GEX'}))
watch, selected = pop._watchlist_controls(state)
st.session_state['watch_state'] = {**state, **watch}
st.session_state['source_tickers'] = gex_tickers()
st.session_state['scan_symbols'] = selected
'''
        app = AppTest.from_string(script).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state['source_tickers'], ['BRK.B','SPY','QQQ'])
        self.assertEqual(app.session_state['scan_symbols'], ['BRK-B','SPY','QQQ'])
        self.assertTrue(app.button(key='pop_add').disabled)
        app.session_state['_gex_state'] = {'tickers':['NVDA','TSLA']}
        app.run()
        self.assertEqual(app.session_state['scan_symbols'], ['NVDA','TSLA'])
        app.session_state['_gex_state'] = {'tickers':[]}
        app.run()
        self.assertEqual(app.session_state['scan_symbols'], [])
        self.assertFalse(app.exception)

    def test_watchlist_selection_survives_reruns_and_custom_create_delete(self):
        script = '''
import streamlit as st
from src import pop_lab_ui as pop
state=st.session_state.get('watch_state',pop._clean_state(None))
watch,selected=pop._watchlist_controls(state)
st.session_state['watch_state']={**state,**watch}
if st.session_state.get('_pop_watchlist_pending'):
    st.rerun()
'''
        app = AppTest.from_string(script).run()
        app.text_input(key='pop_new_watchlist').set_value('Mine')
        app.button(key='pop_new_list').click().run()
        self.assertEqual(app.selectbox(key='pop_watchlist_picker').value, 'Mine')
        app.text_input(key='pop_add_tickers').set_value('AAPL, MSFT').run()
        app.button(key='pop_add').click().run()
        self.assertEqual(app.session_state['watch_state']['watchlists']['Mine'], ['AAPL','MSFT'])
        app.run()
        self.assertEqual(app.selectbox(key='pop_watchlist_picker').value,'Mine')
        app.button(key='pop_delete_list').click().run()
        self.assertEqual(app.selectbox(key='pop_watchlist_picker').value,'Cash-Settled Indexes')
        self.assertFalse(app.exception)

    def test_strategy_account_defaults_empty_selection_and_feature_visits(self):
        script = '''
import streamlit as st
import pandas as pd
from src import strategies_ui as ui
class Client:
    def list_accounts(self):
        return [dict(accountIdKey='one',accountId='1235474',accountName='Raj'),dict(accountIdKey='two',accountId='9991111',accountName='Other')]
    def get_portfolio(self,key):
        return [dict(Product=dict(symbol='AAPL' if key=='one' else 'QQQ',securityType='EQ'),quantity=1)]
    def get_quote(self,*args):
        return {}
ui._history=lambda symbols,refresh=0:{s:pd.Series(range(1,251),index=pd.date_range('2026-01-01',periods=250)) for s in symbols}
ui.render_strategies(Client(),vault_key='test')
'''
        app = AppTest.from_string(script).run()
        app.radio(key='strategy_source').set_value('E*TRADE holdings').run()
        self.assertEqual([tab.label for tab in app.tabs], ['SMA'])
        self.assertEqual(app.multiselect(key='strategy_account_picker').value,['one'])
        app.text_input(key='strategy_filter_tickers').set_value('QQQ').run()
        self.assertTrue(any('No tickers match' in item.value for item in app.info))
        app.button(key='strategy_filter_clear').click().run()
        self.assertEqual(app.text_input(key='strategy_filter_tickers').value,'')
        self.assertFalse(app.exception)
        app.multiselect(key='strategy_account_picker').set_value([]).run()
        app.radio(key='strategy_source').set_value('GEX').run()
        app.radio(key='strategy_source').set_value('E*TRADE holdings').run()
        self.assertEqual(app.multiselect(key='strategy_account_picker').value,[])
        app.multiselect(key='strategy_account_picker').set_value(['two']).run()
        self.assertEqual(app.session_state['_strategy_accounts_test'],['two'])
        self.assertFalse(app.exception)

    def test_scan_timing_pause_and_completed_clock_are_stable(self):
        job = start_job(['SPY'], pop.DEFAULT_SETTINGS, vault_key='timer')
        self.addCleanup(shutil.rmtree, str(__import__('pathlib').Path(job.path).parent))
        start = datetime.fromisoformat(job.summary()['started']).timestamp()
        with patch('src.pop_lab_jobs.time.time', return_value=start + 10):
            job.set_paused(True)
        with patch('src.pop_lab_jobs.time.time', return_value=start + 40):
            job.set_paused(False)
        summary = job.summary()
        self.assertEqual(summary['paused_seconds'],30)
        self.assertEqual(summary,job.summary())
        with patch('src.pop_lab_ui.time.time',return_value=start+60):
            text=pop._scan_timing({**summary,'tickers_done':1,'requested':3})
        self.assertIn('Elapsed: 1m 00s',text)
        self.assertIn('~1m 00s',text)
        self.assertIn('paused',pop._scan_timing({**summary,'state':'PAUSED'}))
        self.assertIn('0m 00s',pop._scan_timing({**summary,'state':'COMPLETE','finished_at':start+60}))


if __name__ == '__main__':
    unittest.main()
