"""GEX ticker identity and incremental result recovery regressions."""

from copy import deepcopy
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from src import gex_snapshot_cache as memory
from src import gex_ui_v3_base as base
from src import gex_ui_v3_proven as proven


class RerunRequested(Exception):
    pass


class GexTickerIdentityTests(TestCase):
    def test_known_index_aliases_never_resolve_to_fuzzy_equities(self):
        with patch.object(base, "_yfinance_search_quotes", return_value=(
            {"symbol": "SPXC", "name": "SPX Technologies", "exchange": "NYSE"},
        )) as search:
            for symbol, aliases in (
                ("SPX", ("SPX", "$SPX", "^SPX", "^GSPC", "spx")),
                ("XSP", ("XSP", "^XSP")),
                ("NDX", ("NDX", "^NDX", "$NDX")),
                ("RUT", ("RUT", "^RUT", "$RUT")),
            ):
                for alias in aliases:
                    with self.subTest(alias=alias):
                        self.assertEqual(base._yfinance_match(alias)["symbol"], symbol)
            search.assert_not_called()

    def test_unresolved_weekly_option_root_is_not_substituted_with_the_index(self):
        with patch.object(base, "_yfinance_search_quotes", return_value=()):
            for symbol in ("SPXW", "$SPXW", "^SPXW"):
                self.assertEqual(base._resolve_yfinance_additions(symbol), ([], [symbol]))

    def test_ticker_typo_does_not_add_an_unrelated_fuzzy_symbol(self):
        with patch.object(base, "_yfinance_search_quotes", return_value=(
            {"symbol": "AAPL", "name": "Apple", "exchange": "NASDAQ"},
        )):
            for typo in ("ZZZZ", "zzzz", "Zzzz"):
                self.assertEqual(base._resolve_yfinance_additions(typo), ([], [typo]))
            self.assertIsNone(base._yfinance_match("$ZZZZ"))
            self.assertEqual(base._resolve_yfinance_additions("Apple"), (["AAPL"], []))
            self.assertEqual(base._resolve_yfinance_additions("apple"), (["AAPL"], []))
            self.assertEqual(base._resolve_yfinance_additions("APPLE"), (["AAPL"], []))
            self.assertEqual(base._resolve_yfinance_additions("Apple Inc"), (["AAPL"], []))

    def test_exact_stock_and_index_batch_keep_requested_identities(self):
        with patch.object(base, "_yfinance_search_quotes", return_value=(
            {"symbol": "QQQX", "name": "Related fund", "exchange": "NYSE"},
            {"symbol": "QQQ", "name": "Invesco QQQ", "exchange": "NASDAQ"},
        )):
            self.assertEqual(base._resolve_yfinance_additions("SPX ^GSPC QQQ ^NDX"),
                             (["SPX", "QQQ", "NDX"], []))
            self.assertEqual(base._resolve_yfinance_additions("SPX, QQQ, $RUT"),
                             (["SPX", "QQQ", "RUT"], []))


class GexIncrementalRecoveryTests(TestCase):
    def setUp(self):
        self.key = "incremental-fixture"
        self.results = {}
        self.job = {"status": "RUNNING", "results": {}, "synced": set()}
        self.source = {"symbol": "SPY", "spot": 100,
                       "updated": "2026-12-26T10:00:00-05:00"}
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.baskets = {}
        for target, attribute, value in (
            (memory, "_SERVER_CACHE_DIR", Path(temporary.name)),
            (memory, "_SERVER_DIGESTS", {}),
            (memory, "_SERVER_LOADED", set()),
            (memory, "_ETRADE_PUBLICATIONS", {}),
            (proven, "_BACKGROUND_JOBS", {self.key: self.job}),
        ):
            active = patch.object(target, attribute, value)
            active.start()
            self.addCleanup(active.stop)
        active = patch.object(base.core, "_results", return_value=self.results)
        active.start()
        self.addCleanup(active.stop)
        active = patch.object(memory, "cboe_snapshot", side_effect=lambda key:
                              self.baskets.setdefault(key, {"results": {}}))
        active.start()
        self.addCleanup(active.stop)

    def test_running_batch_survives_memory_loss_before_last_ticker_finishes(self):
        self.job["results"]["SPY"] = deepcopy(self.source)
        auth = {"etrade_access_unlocked": True,
                "etrade_access_token": {"oauth_token": "fixture-token"}}
        with patch.object(proven.st, "session_state", auth):
            self.assertEqual(proven._sync_background_results(self.key), 1)
            self.assertEqual(self.job["status"], "RUNNING")
            self.assertEqual(self.job["synced"], {"SPY"})
            self.results.clear()
            memory._read_server_snapshot(self.key)
            self.assertEqual(self.results["SPY"], self.source)
            self.assertTrue(auth["etrade_access_unlocked"])
            self.assertEqual(auth["etrade_access_token"]["oauth_token"], "fixture-token")
            self.assertEqual(proven._sync_background_results(self.key), 0)

    def test_old_worker_result_cannot_replace_newer_manual_or_restored_snapshot(self):
        newer = dict(self.source, spot=101, updated="2026-12-26T10:01:00-05:00")
        self.results["SPY"] = deepcopy(newer)
        self.job["results"]["SPY"] = deepcopy(self.source)
        proven._sync_background_results(self.key)
        self.assertEqual(self.results["SPY"], newer)
        self.results.clear()
        memory._read_server_snapshot(self.key)
        self.assertEqual(self.results["SPY"], newer)

    def test_failed_disk_write_retains_visible_result_and_retries_next_sync(self):
        self.job["results"]["SPY"] = deepcopy(self.source)
        with (patch.object(memory.os, "replace", side_effect=OSError("disk unavailable")),
              patch.object(memory.logging, "getLogger")):
            self.assertEqual(proven._sync_background_results(self.key), 1)
        self.assertEqual(self.results["SPY"], self.source)
        self.assertEqual(self.job["synced"], set())
        self.assertEqual(proven._sync_background_results(self.key), 1)
        self.assertEqual(self.job["synced"], {"SPY"})
        self.results.clear()
        memory._read_server_snapshot(self.key)
        self.assertEqual(self.results["SPY"], self.source)

    def test_publication_of_previous_job_cannot_acknowledge_new_job_results(self):
        self.job["results"]["SPY"] = deepcopy(self.source)
        replacement = {"status": "RUNNING", "results": {}, "synced": set()}
        save = memory._save_server_snapshot

        def replace_job(*args, **kwargs):
            proven._BACKGROUND_JOBS[self.key] = replacement
            return save(*args, **kwargs)

        with patch.object(memory, "_save_server_snapshot", side_effect=replace_job):
            proven._sync_background_results(self.key)
        self.assertEqual(replacement["synced"], set())


class GexOverviewActionTests(TestCase):
    def setUp(self):
        self.state = {**deepcopy(base.core.DEFAULT_STATE), "tickers": ["SPY", "QQQ"], "revision": 10}
        self.session = {"_gex_state": self.state, "etrade_access_unlocked": True,
                        "etrade_access_token": {"oauth_token": "synthetic-test-only"}}
        active = patch.object(proven.st, "session_state", self.session)
        active.start()
        self.addCleanup(active.stop)

    def test_dte_action_reruns_once_without_navigating_or_forgetting_login(self):
        event = {"action": "dte", "ticker": "SPY", "context": "current", "nonce": "one"}
        with patch.object(proven.st, "rerun", side_effect=RerunRequested) as rerun:
            with self.assertRaises(RerunRequested):
                proven._handle_overview_action(event, "fixture", "current", "event")
            self.assertEqual(self.session["gex_dte_edit_ticker"], "SPY")
            proven._handle_overview_action(event, "fixture", "current", "event")
            rerun.assert_called_once_with()
        self.assertTrue(self.session["etrade_access_unlocked"])
        self.assertEqual(self.session["etrade_access_token"]["oauth_token"], "synthetic-test-only")

    def test_delete_uses_current_saved_ticker_and_native_rerun(self):
        event = {"action": "delete", "ticker": "QQQ", "context": "current", "nonce": "one"}
        results = {"SPY": {"spot": 100}, "QQQ": {"spot": 200}}
        with (patch.object(base.core, "_results", return_value=results),
              patch.object(base.core, "_save_state", side_effect=lambda key, state: state) as save,
              patch.object(proven.st, "rerun", side_effect=RerunRequested)):
            with self.assertRaises(RerunRequested):
                proven._handle_overview_action(event, "fixture", "current", "event")
        self.assertEqual(save.call_args.args[1]["tickers"], ["SPY"])
        self.assertEqual(results, {"SPY": {"spot": 100}})
        self.assertTrue(self.session["etrade_access_unlocked"])
        self.assertEqual(self.session["etrade_access_token"]["oauth_token"], "synthetic-test-only")

    def test_old_context_unknown_symbol_invalid_action_and_bad_nonce_are_ignored(self):
        original = deepcopy(self.session)
        valid = {"action": "delete", "ticker": "SPY", "context": "current", "nonce": "one"}
        with (patch.object(proven.st, "rerun") as rerun,
              patch.object(base, "_remove_ticker") as remove):
            for replacement in ({"context": "old"}, {"ticker": "AAPL"}, {"action": "connect"},
                                {"nonce": ""}, {"nonce": []}, {"nonce": "x" * 129}):
                proven._handle_overview_action({**valid, **replacement}, "fixture", "current", "event")
            rerun.assert_not_called()
            remove.assert_not_called()
        self.assertEqual(self.session, original)

    def test_revised_watchlist_rejects_previous_component_value(self):
        calls = []
        previous = {}

        def component(**kwargs):
            calls.append(kwargs)
            return previous.get("value")

        with (patch.object(proven, "_overview_actions", side_effect=component),
              patch.object(proven.st, "rerun") as rerun):
            proven._render_overview_actions("table", "fixture", ["style"], 0)
            previous["value"] = {"action": "dte", "ticker": "SPY", "nonce": "one",
                                  "context": calls[0]["context"]}
            self.state["revision"] += 1
            proven._render_overview_actions("table", "fixture", ["style"], 0)
            rerun.assert_not_called()
        self.assertNotEqual(calls[0]["context"], calls[1]["context"])
        self.assertIn("style", calls[0]["styles"])
        self.assertNotIn("gex_dte_edit_ticker", self.session)

    def test_trash_markup_is_a_button_with_no_query_navigation(self):
        markup = proven._inject_row_trash(
            '<table class="gexv3-summary"><tr><td class="sym">SPY</td><td>45</td></tr></table>')
        self.assertIn('data-gex-action="delete"', markup)
        self.assertIn('data-gex-ticker="SPY"', markup)
        self.assertNotIn("href=", markup)
        self.assertNotIn("target=", markup)

    @skipUnless(shutil.which("node"), "Node is required for component protocol checks")
    def test_component_click_protocol_preserves_document_and_reports_measured_height(self):
        path = Path(__file__).resolve().parents[1] / "src/components/gex_overview_v1/index.html"
        source = re.search(r"<script>(.*?)</script>", path.read_text(), re.S).group(1)
        harness = r'''
const vm = require("vm"), assert = require("assert").strict;
const messages = [], listeners = new Map(), clicks = new Map();
let writes = 0, measuredHeight = 240, uuid = 0;
const root = {addEventListener:(name, callback) => clicks.set(name, callback),
  getBoundingClientRect:() => ({height:measuredHeight}), contains:control => Boolean(control),
  set innerHTML(value) { writes += 1; }};
const parent = {postMessage:value => messages.push(value)};
Object.defineProperty(parent, "document", {get() { throw new Error("Parent DOM access"); }});
Object.defineProperty(parent, "location", {get() { throw new Error("Navigation attempted"); }});
const window = {parent, addEventListener:(name, callback) => listeners.set(name, callback)};
const document = {getElementById:() => root};
const ResizeObserver = class { constructor(callback) {this.callback=callback;} observe() {this.callback();} };
vm.runInNewContext(SOURCE, {window,document,ResizeObserver,crypto:{randomUUID:() => "event-" + (++uuid)},
  requestAnimationFrame:callback => callback(), console});
function render(context) { listeners.get("message")({source:parent,
  data:{type:"streamlit:render",args:{markup:"table",styles:"style",context}}}); }
function values() {return messages.filter(value => value.type === "streamlit:setComponentValue");}
render("first"); render("second"); assert.equal(writes,1);
let prevented = 0;
const control = {dataset:{gexAction:"dte",gexTicker:"SPY"}};
clicks.get("click")({target:{closest:() => control},preventDefault:() => prevented++});
assert.equal(prevented,1); assert.equal(values().length,1);
assert.equal(values()[0].value.context,"second"); assert.equal(values()[0].value.ticker,"SPY");
assert.equal(values()[0].value.action,"dte"); assert.equal(values()[0].value.nonce,"event-1");
control.dataset.gexAction = "delete";
clicks.get("click")({target:{closest:() => control},preventDefault:() => prevented++});
assert.equal(values()[1].value.action,"delete");
control.dataset.gexAction = "connect";
clicks.get("click")({target:{closest:() => control},preventDefault:() => prevented++});
assert.equal(values().length,2);
measuredHeight=640; listeners.get("resize")();
assert.equal(messages.at(-1).height,640);
measuredHeight=18000; listeners.get("resize")();
assert.equal(messages.at(-1).height,12000);
'''
        program = "const SOURCE = " + json.dumps(source) + ";\n" + harness
        result = subprocess.run([shutil.which("node")], input=program, text=True,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
