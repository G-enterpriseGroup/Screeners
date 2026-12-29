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
    def test_header_filter_sort_logic_uses_numeric_distance_and_keeps_missing_last(self):
        import subprocess
        from pathlib import Path
        html=Path(strategy.__file__).with_name("components").joinpath("strategy_ma_grid_v1/index.html").read_text()
        core=html.split("/* MODEL START */")[1].split("/* MODEL END */")[0]
        checks="""
const assert=require('assert');
const cols=[{key:'ticker',kind:'text'},{key:'SMA 50',kind:'ma'}];
const rows=[{ticker:'SPY',averages:{'SMA 50':{value:100,distance:10}}},
{ticker:'QQQ',averages:{'SMA 50':{value:200,distance:-2}}},
{ticker:'NEW',averages:{'SMA 50':{value:null,distance:null}}}];
assert.deepStrictEqual(filterRows(rows,cols,{}, {key:'SMA 50',metric:'distance',direction:'asc'}).map(r=>r.ticker),['QQQ','SPY','NEW']);
assert.deepStrictEqual(filterRows(rows,cols,{}, {key:'SMA 50',metric:'value',direction:'desc'}).map(r=>r.ticker),['QQQ','SPY','NEW']);
assert.deepStrictEqual(filterRows(rows,cols,{'ticker':{text:'sp'},'SMA 50':{metric:'distance',min:0,max:11}},null).map(r=>r.ticker),['SPY']);
assert.equal(filterRows(rows,cols,{'SMA 50':{metric:'distance',min:0,max:0}},null).length,0);
assert.equal(filterRows(rows,cols,{},null).length,3);
"""
        subprocess.run(['node','-e',core+checks],check=True,capture_output=True,text=True)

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
        app.selectbox(key='strategy_source').set_value('E*TRADE holdings').run()
        self.assertEqual([tab.label for tab in app.tabs], ['SMA'])
        self.assertEqual(app.multiselect(key='strategy_account_picker').value,['one'])
        self.assertIn('S&P 500 Companies', app.selectbox(key='strategy_source').options)
        app.multiselect(key='strategy_account_picker').set_value([]).run()
        app.selectbox(key='strategy_source').set_value('GEX').run()
        app.selectbox(key='strategy_source').set_value('E*TRADE holdings').run()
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
