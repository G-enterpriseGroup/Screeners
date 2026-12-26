"""GEX refresh/settings hydration and retained-result display regressions."""

import copy
import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest
from unittest.mock import Mock, patch

from src import gex_ui as core
from src import gex_ui_v3 as ui
from src import gex_ui_v3_base as base


class RerunRequested(Exception):
    pass


class GexRefreshStateTests(unittest.TestCase):
    def test_auto_refresh_waits_for_browser_settings_before_capturing_dte(self):
        key = "settings-hydration-fixture"
        initial = {**copy.deepcopy(core.DEFAULT_STATE), "tickers": ["SPY"],
                   "revision": 1, "gex_dte_mode": "ALL_EXPIRATIONS"}
        desired = {**initial, "revision": 20, "gex_dte_mode": "CUSTOM", "global_dte": 60}
        session, vault = {}, {core._legacy._state_key(key): initial}
        with (patch.object(core.st, "session_state", session),
              patch.object(core._legacy, "_gex_state_vault", return_value=vault),
              patch.object(core._legacy, "_gex_state_component", side_effect=[
                  None, {"source": "browser", "state": desired},
                  {"source": "browser", "state": desired}]) as browser,
              patch.object(core.st, "rerun", side_effect=RerunRequested),
              patch.object(base, "_seed_default_tickers", side_effect=lambda key, state: state) as seed,
              patch.object(core, "_sync_browser_state") as write,
              patch.object(ui, "_etrade_export_busy", return_value=False),
              patch.object(ui._proven, "_background_job", return_value=None),
              patch.object(ui._proven, "_start_background_refresh", return_value=True) as start,
              patch.object(ui.st, "toast")):
            self.assertFalse(ui.maybe_auto_refresh_on_login(
                object(), key, None, background_client_factory=lambda: object(), login_marker="login"))
            start.assert_not_called()
            seed.assert_not_called()
            write.assert_not_called()
            self.assertTrue(browser.call_args.kwargs["report_ready"])
            with self.assertRaises(RerunRequested):
                ui.maybe_auto_refresh_on_login(
                    object(), key, None, background_client_factory=lambda: object(), login_marker="login")
            self.assertTrue(ui.maybe_auto_refresh_on_login(
                object(), key, None, background_client_factory=lambda: object(), login_marker="login"))
            start.assert_called_once()
            captured = start.call_args.args[1]
            self.assertEqual(core._effective_gex_dte(captured, "SPY"), 60)
            self.assertEqual(captured["revision"], 20)

    def test_empty_browser_acknowledges_defaults_without_starting_early(self):
        session = {}
        with (patch.object(core.st, "session_state", session),
              patch.object(core._legacy, "_gex_state_vault", return_value={}),
              patch.object(core._legacy, "_gex_state_component", side_effect=[
                  None, {"source": "empty", "state": copy.deepcopy(core.DEFAULT_STATE)}])):
            core._load_state("fresh")
            self.assertFalse(core._preferences_ready("fresh"))
            core._load_state("fresh")
            self.assertTrue(core._preferences_ready("fresh"))
            self.assertFalse(core._preferences_ready("another-vault"))

    @staticmethod
    def _result():
        from scripts.test_gex_cboe import with_etrade_quality

        return with_etrade_quality({
            "symbol": "SPY", "spot": 100, "maxDte": 365, "allExpirations": True,
            "contractsUsed": 2, "netCurrent": 10,
            "callWall": {"strike": 110, "value": 10},
            "putWall": {"strike": 90, "value": -10},
            "maxCallOi": {"strike": 110, "call_oi": 1},
            "maxPutOi": {"strike": 90, "put_oi": 1},
            "callOpenInterest": 1, "putOpenInterest": 1,
            "topGex": [{"strike": 110, "net_gex": 10}],
            "sourceUrl": "E*TRADE API /v1/market/optionchains",
            "updated": "2026-12-26T17:21:33+00:00",
        })

    def test_last_successful_window_stays_visible_until_matching_refresh_arrives(self):
        from streamlit.testing.v1 import AppTest

        key = "cached-window-fixture"
        state = {**copy.deepcopy(core.DEFAULT_STATE), "tickers": ["SPY"], "global_dte": 60}
        results = {"SPY": self._result()}
        original = copy.deepcopy(results)
        source = f'from src import gex_ui_v3_base as base\nbase.render_gex(None, {key!r}, None)'
        with (patch.object(core, "_load_state", return_value=state),
              patch.object(core, "_preferences_ready", return_value=True),
              patch.object(core, "_results", return_value=results),
              patch.object(core, "_sync_browser_state"),
              patch.object(base, "_seed_default_tickers", side_effect=lambda key, state: state),
              patch.object(base, "_refresh_symbol") as fetch):
            app = AppTest.from_string(source).run()
            self.assertFalse(app.exception)
            markup = "\n".join(m.value for m in app.markdown)
            self.assertIn("$100.00", markup)
            self.assertIn("<td>ALL</td>", markup)
            self.assertNotIn("CACHED // DIFFERENT DTE", markup)
            self.assertNotIn("UNVERIFIED //", markup)
            self.assertTrue(any("LAST SUCCESSFUL" in m.value for m in app.info))
            self.assertFalse(any("1/1 TICKERS REFRESHED" in m.value for m in app.caption))
            self.assertEqual(results, original)
            self.assertFalse(core._result_matches_gex_dte(state, "SPY", results["SPY"]))
            results["SPY"] = dict(results["SPY"], maxDte=60, allExpirations=False)
            app.run()
            self.assertFalse(app.exception)
            self.assertNotIn("CACHED // DIFFERENT DTE", "\n".join(m.value for m in app.markdown))
            self.assertTrue(any("1/1 TICKERS REFRESHED" in m.value for m in app.caption))
            fetch.assert_not_called()

    def test_render_waits_for_settings_before_seeding_or_writing_preferences(self):
        from streamlit.testing.v1 import AppTest

        with (patch.object(core, "_load_state", return_value=copy.deepcopy(core.DEFAULT_STATE)),
              patch.object(core, "_preferences_ready", return_value=False),
              patch.object(base, "_seed_default_tickers") as seed,
              patch.object(core, "_sync_browser_state") as write):
            app = AppTest.from_string(
                'from src import gex_ui_v3_base as base\nbase.render_gex(None,"pending",None)').run()
            self.assertFalse(app.exception)
            self.assertTrue(any("RESTORING SAVED GEX SETTINGS" in c.value for c in app.caption))
            self.assertEqual(len(app.button), 0)
            seed.assert_not_called()
            write.assert_not_called()

    def test_other_window_fallback_requires_validated_broker_inputs(self):
        from streamlit.testing.v1 import AppTest

        state = {**copy.deepcopy(core.DEFAULT_STATE), "tickers": ["SPY", "QQQ"], "global_dte": 60}
        results = {"SPY": self._result(), "QQQ": {"symbol": "QQQ", "spot": 999, "maxDte": 90}}
        original = copy.deepcopy(results)
        displayed = []

        def overview(client, key, touch, current, values):
            displayed.append(copy.deepcopy(values))
            return current

        with (patch.object(core, "_load_state", return_value=state),
              patch.object(core, "_preferences_ready", return_value=True),
              patch.object(core, "_results", return_value=results),
              patch.object(core, "_sync_browser_state"),
              patch.object(base, "_seed_default_tickers", side_effect=lambda key, state: state),
              patch.object(base, "_render_overview", side_effect=overview)):
            app = AppTest.from_string(
                'from src import gex_ui_v3_base as base\nbase.render_gex(None,"quality",None)').run()
        self.assertFalse(app.exception)
        self.assertEqual(set(displayed[-1]), {"SPY"})
        self.assertTrue(displayed[-1]["SPY"]["_overview_scope_mismatch"])
        self.assertEqual(results, original)

    def test_public_fallback_cannot_start_an_etrade_login_refresh(self):
        client = type("PublicClient", (), {"is_yfinance_options_fallback": True})()
        state = {**copy.deepcopy(core.DEFAULT_STATE), "tickers": ["SPY"]}
        with patch.object(ui._proven, "_start_background_refresh") as start:
            self.assertFalse(ui._maybe_start_login_auto_refresh(
                "public", state, client, lambda: client, "retained-token-marker", None))
            start.assert_not_called()

    def test_disconnected_refresh_routes_to_connection_without_public_market_reads(self):
        from streamlit.testing.v1 import AppTest

        calls, connect = [], Mock(return_value=False)

        def render(client, key, touch, **kwargs):
            calls.append((client, kwargs.get("background_client_factory")))
            ui.st.button("REFRESH E*TRADE GEX", key="gexv3_refresh_all")

        with (patch.object(ui, "hydrate_gex_snapshots", return_value=True),
              patch.object(ui, "persist_gex_snapshots"),
              patch.object(ui, "_etrade_export_busy", return_value=False),
              patch.object(ui, "test_connect", connect, create=True),
              patch.object(ui._proven, "render_gex", side_effect=render),
              patch.object(ui._proven, "_start_background_refresh") as start):
            app = AppTest.from_string('''
from types import SimpleNamespace
from src import gex_ui_v3 as ui
ui.render_gex(SimpleNamespace(is_yfinance_options_fallback=True),"public",None,
              background_client_factory=lambda:None,connect_etrade=ui.test_connect)
''').run()
            app.session_state["etrade_access_unlocked"] = True
            app.button(key="gexv3_refresh_all").click().run()
            self.assertFalse(app.exception)
            connect.assert_called_once()
            self.assertTrue(app.session_state["etrade_access_unlocked"])
            self.assertTrue(all(client is None and factory is None for client, factory in calls))
            start.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node is required for preference protocol checks")
    def test_browser_settings_acknowledges_empty_and_existing_storage_without_writer_callbacks(self):
        component = Path(__file__).resolve().parents[1] / "src/components/gex_state_v1/index.html"
        source = re.search(r"<script>(.*?)</script>", component.read_text(), re.S).group(1)
        harness = r'''
const vm=require("vm"),assert=require("assert").strict;
function setup(saved){
 const messages=[],store=new Map(saved ? [["key",JSON.stringify(saved)]] : []),listeners={};
 const window={parent:{postMessage:m=>messages.push(m)},addEventListener:(n,f)=>listeners[n]=f};
 const localStorage={getItem:k=>store.get(k),setItem:(k,v)=>store.set(k,v)};
 vm.runInNewContext(SOURCE,{window,localStorage,console});
 return {render:args=>listeners.message({data:{type:"streamlit:render",args:{storage_key:"key",...args}}}),
 values:()=>messages.filter(m=>m.type==="streamlit:setComponentValue").map(m=>m.value)};
}
const empty=setup();
empty.render({report_ready:true,server_state:{revision:0,tickers:[]}});
assert.equal(empty.values().length,1);assert.equal(empty.values()[0].source,"empty");
empty.render({report_ready:true,server_state:{revision:1,tickers:["SPY"]}});
assert.equal(empty.values().length,1);
const saved={revision:20,tickers:["SPY"],gex_dte_mode:"CUSTOM",global_dte:60};
const reader=setup(saved);
reader.render({report_ready:true,server_state:{revision:0,tickers:[]}});
assert.equal(reader.values()[0].state.global_dte,60);assert.equal(reader.values()[0].source,"browser");
reader.render({report_ready:true,server_state:saved});assert.equal(reader.values().length,1);
const writer=setup();writer.render({server_state:saved});assert.equal(writer.values().length,0);
'''
        program = "const SOURCE=" + json.dumps(source) + ";\n" + harness
        result = subprocess.run([shutil.which("node")], input=program, text=True,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
