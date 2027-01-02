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
        self.assertEqual([tab.label for tab in app.tabs], ['SMA', 'Cash Secured P Income'])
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


class IncomeTests(unittest.TestCase):
    def test_targets_and_quote_guard(self):
        from datetime import date
        from unittest.mock import Mock
        from src.strategy_csp import put_quote, expirations

        feed = Mock()
        feed.get_option_expirations.return_value = {"ExpirationDate": [
            dict(year=2027, month=1, day=8), dict(year=2029, month=1, day=19)]}
        puts = [dict(strikePrice=95, openInterest=120, bid=1.15, ask=1.25),
                dict(strikePrice=90, openInterest=500, bid=.5, ask=.55),
                dict(strikePrice=94, openInterest=900, optionMultiplier=10)]
        feed.get_option_chain.return_value = {"OptionChainResponse": {
            "OptionPair": [{"Put": p} for p in puts]}}
        row = {"Ticker": "XYZ", "GEX spot": 100, "Put wall": 96, "Max OI": 90}

        def quote(mode="Put wall"):
            today = date(2027, 1, 2)
            return put_quote(feed, row, mode, expirations(feed, "XYZ", today), today)

        self.assertEqual(quote()["Gross / contract"], 115)
        self.assertEqual(quote()["Expiry"], "2029-01-19")
        self.assertEqual(quote("Max OI")["Put strike"], 90)
        self.assertEqual(quote()["Below spot %"], 5)
        row["Put wall"] = 94
        self.assertEqual(quote()["Put strike"], 90)
        row["Put wall"] = 89
        self.assertNotIn("Recommended put", quote())
        row["Put wall"] = None
        self.assertNotIn("Recommended put", quote())
        self.assertEqual(quote()["Basis"], "Expiry OI")
        row["Put wall"] = 90
        puts[1]["bid"] = 1
        self.assertNotIn("Gross / contract", quote())
        puts[1]["bid"] = 0
        self.assertEqual(quote()["Status"], "No qualifying put")

    @patch("src.strategy_csp.market", return_value=("30 High", "25 Fear"))
    @patch("src.strategy_csp.gex_ui._results", return_value={"SPY": {
        "maxDte": 45, "spot": 650, "putWall": {"strike": 625}, "maxPutOi": {"strike": 610}}})
    @patch("src.strategy_csp.put_quote", return_value={"Gross / contract": 120})
    @patch("src.strategy_csp.expirations", return_value=[datetime(2029, 1, 19).date()])
    def test_link_custom_and_cache(self, dates, quote, results, market):
        app = AppTest.from_string("""
from src.strategies_ui import render_strategies
render_strategies(None, vault_key="fixture")
""")
        app.session_state["strategy_view"] = "Cash Secured P Income"
        app.session_state["_gex_state"] = {"tickers": ["SPY"]}
        app.run()
        self.assertEqual(app.dataframe[0].value.iloc[0]["Put wall"], 625)
        app.text_input[0].input("Income")
        app.text_area[0].input("spy, QQQ spy")
        app.button[1].click().run()
        self.assertEqual(list(app.dataframe[0].value["Ticker"]), ["SPY", "QQQ"])
        self.assertEqual(app.session_state["_gex_state"], {"tickers": ["SPY"]})
        app.button[-1].click().run()
        self.assertIn("Gross / contract", app.dataframe[0].value)
        expiry = app.selectbox(key="csp_expiry")
        self.assertEqual(len(expiry.options), 2)
        expiry.set_value(dates.return_value[0]).run()
        self.assertNotIn("Gross / contract", app.dataframe[0].value)
        app.button[-1].click().run()
        self.assertEqual(quote.call_args.args[-1], dates.return_value[0])
        app.selectbox(key="csp_target").set_value("Max OI").run()
        self.assertNotIn("Gross / contract", app.dataframe[0].value)
        app.selectbox(key="csp_edit").set_value("Income").run()
        next(b for b in app.button if b.label == "Delete list").click().run()
        self.assertEqual(app.selectbox(key="csp_list").value, "GEX")
        self.assertFalse(app.exception)


if __name__ == '__main__':
    unittest.main()
