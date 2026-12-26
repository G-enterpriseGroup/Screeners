"""Offline CBOE GEX source and routing regression checks.

Run: python scripts/test_gex_cboe.py
Requires production requirements. No live CBOE or broker request is made.
"""

from datetime import datetime, timedelta
from pathlib import Path
from contextlib import ExitStack, contextmanager
import copy
import math
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import gex_cboe
from src import gex_ui as core
from src import gex_ui_v3 as ui
from src import gex_ui_v3_base as base
from src import gex_snapshot_cache as memory
from src import gex_workspace_v2 as workspace
from src import gex_quality
from tests.test_gex_quality import GexQualityTests  # Keep the existing GEX CI entrypoint complete.
from tests.test_gex_gamma_profile import GexGammaProfileTests
from tests.test_gex_interactions import GexTickerIdentityTests, GexIncrementalRecoveryTests, GexOverviewActionTests
from tests.test_gex_refresh_state import GexRefreshStateTests


def occ(symbol: str, expiry, cp: str, strike: float) -> str:
    return f"{symbol}{expiry.strftime('%y%m%d')}{cp}{int(round(strike * 1000)):08d}"


def without_exported_line(payload):
    return "".join(line for line in payload.splitlines(keepends=True) if not line.startswith("Exported: "))


def with_etrade_quality(result, *, greeks_current=True):
    """Bind publication fixtures to explicit broker inputs and source metadata."""
    result = copy.deepcopy(result)
    now = datetime.now(ZoneInfo("UTC"))
    symbol = result["symbol"]
    epoch = int(now.timestamp())
    quote = gex_quality.read_quote({"QuoteResponse": {"QuoteData": [{
        "Product": {"symbol": symbol}, "All": {"lastTrade": result["spot"], "timeOfLastTrade": epoch},
        "quoteStatus": "REALTIME", "dateTimeUTC": epoch,
    }]}}, symbol=symbol, now=now)
    pairs = []
    for index in range(int(result["contractsUsed"])):
        side = "Call" if index % 2 == 0 else "Put"
        pairs.append({side: {
            "symbol": symbol, "strikePrice": 90 + index / 100,
            "openInterest": 1, "optionCategory": "STANDARD", "adjustedFlag": False,
            "timeStamp": epoch,
            "OptionGreeks": {"gamma": .01, "iv": .30, "currentValue": greeks_current},
        }})
    expiration = (now + timedelta(days=30)).date().isoformat()
    expiry = datetime.fromisoformat(expiration)
    contracts, report = gex_quality.parse_chain({"OptionChainResponse": {
        "OptionPair": pairs, "quoteType": "REALTIME", "timeStamp": epoch,
        "SelectedED": {"year": expiry.year, "month": expiry.month, "day": expiry.day},
    }}, symbol=symbol, expiration=expiration, dte=30, now=now)
    result.update(gexMethod="ETRADE_FEED_GAMMA_V2", gammaFlip=None,
                  optionRowsReceived=report["optionRowsReceived"], chainCoverage=[copy.deepcopy(report)],
                  dataQuality=gex_quality.make_quality(quote, [report], contracts, now=now))
    result["dataQuality"]["wallSelection"] = {
        "callWall": "MAX_CALL_GEX", "putWall": "MIN_PUT_GEX", "tieBreak": "LOWEST_STRIKE",
        "candidateScope": "CALL_AT_OR_ABOVE_SPOT_PUT_AT_OR_BELOW_SPOT",
        "callScope": "AT_OR_ABOVE_SPOT", "putScope": "AT_OR_BELOW_SPOT",
        "callWallTies": 1, "putWallTies": 1,
    }
    return result


class GexRenderIsolationTests(unittest.TestCase):
    @staticmethod
    def _callbacks():
        return {
            **{f"st.{name}": getattr(ui.st, name)
               for name in ("html", "markdown", "button")},
            **{f"proven.{name}": getattr(ui._proven, name) for name in (
                "_decorate_overview", "_render_tradingview_pine", "_render_background_status",
            )},
            **{f"base.{name}": getattr(base, name) for name in (
                "_overview_html", "_remove_ticker", "_render_overview", "_refresh_symbol",
                "_after_tickers_added", "_render_etrade_txt_control", "_render_cboe_txt_control",
                "_render_cboe_refresh_all_control", "_run_cboe_refresh_all",
                "_render_cboe_overview", "_render_morningstar_gex",
                "_render_cboe_publication_status", "_render_settings", "_render_tradingview",
            )},
        }

    @contextmanager
    def _render_environment(self, renderer):
        counts = {}

        def toggle(*args, **kwargs):
            key = threading.current_thread().name
            counts[key] = counts.get(key, 0) + 1
            if counts[key] > 1:
                raise RuntimeError("Duplicate keyed toggle: " + str(kwargs.get("key")))
            return True

        with ExitStack() as patches:
            patches.enter_context(patch.object(ui, "hydrate_gex_snapshots", return_value=True))
            patches.enter_context(patch.object(ui, "persist_gex_snapshots"))
            patches.enter_context(patch.object(workspace, "_decorate_gex_running_status",
                                              side_effect=lambda body, key: body))
            for name, value in (("session_state", {}), ("query_params", {}),
                                ("toggle", toggle)):
                patches.enter_context(patch.object(ui.st, name, value))
            for name in ("html", "markdown", "caption", "divider"):
                patches.enter_context(patch.object(ui.st, name))
            patches.enter_context(patch.object(base, "_render_settings",
                                              side_effect=lambda key, state, results: state))
            patches.enter_context(patch.object(ui._proven, "render_gex", side_effect=renderer))
            yield counts

    def _assert_callbacks_restored(self, originals):
        for name, callback in self._callbacks().items():
            self.assertIs(callback, originals[name], name)

    def test_overlapping_production_gex_renders_register_one_toggle_each(self):
        first_entered, second_started, second_entered, release = (
            threading.Event() for _ in range(4)
        )
        errors = []

        def render(client, key, touch, **kwargs):
            if key == "first":
                first_entered.set()
                if not release.wait(5):
                    raise RuntimeError("First renderer timed out")
            else:
                second_entered.set()
            return base._render_settings(key, {"revision": 0, "auto_refresh_on_login": True}, {})

        def run(key):
            try:
                if key == "second":
                    second_started.set()
                workspace._render_with_style_only_html(None, key, None, None, "", None)
            except BaseException as exc:
                errors.append(exc)

        with self._render_environment(render) as counts:
            originals = self._callbacks()
            first = threading.Thread(target=run, args=("first",), name="first", daemon=True)
            second = threading.Thread(target=run, args=("second",), name="second", daemon=True)
            try:
                first.start()
                self.assertTrue(first_entered.wait(3))
                second.start()
                self.assertTrue(second_started.wait(3))
                self.assertFalse(second_entered.wait(.1))
            finally:
                release.set()
                first.join(3)
                if second.ident is not None:
                    second.join(3)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertFalse(errors, errors)
            self.assertEqual(counts, {"first": 1, "second": 1})
            self._assert_callbacks_restored(originals)

    def test_gex_callbacks_and_lock_restore_after_error_rerun_and_repeat(self):
        from streamlit.runtime.scriptrunner import RerunData, RerunException

        interruption = {"error": None}

        def render(client, key, touch, **kwargs):
            self.assertIs(base._render_cboe_refresh_all_control, ui._render_etrade_gex_flow_control)
            base._render_settings(key, {"revision": 0, "auto_refresh_on_login": True}, {})
            if interruption["error"] is not None:
                raise interruption["error"]

        with self._render_environment(render) as counts:
            originals = self._callbacks()
            for error in (RuntimeError("render failed"), RerunException(RerunData()), None, None):
                counts.clear()
                interruption["error"] = error
                with self.subTest(interruption=type(error).__name__):
                    if error is None:
                        workspace._render_with_style_only_html(None, "repeat", None, None, "", None)
                    else:
                        with self.assertRaises(type(error)):
                            workspace._render_with_style_only_html(None, "repeat", None, None, "", None)
                    self.assertEqual(sum(counts.values()), 1)
                    self._assert_callbacks_restored(originals)
                    # A different thread can acquire the render bridge after a
                    # normal exception or Streamlit's BaseException rerun signal.
                    acquired = []
                    def acquire():
                        with workspace._GEX_RENDER_LOCK:
                            acquired.append(True)
                    waiter = threading.Thread(target=acquire, daemon=True)
                    waiter.start()
                    waiter.join(3)
                    self.assertEqual(acquired, [True])


class CboeGexTests(unittest.TestCase):
    def test_retry_control_uses_cached_payload_and_renders_verified_receipt(self):
        from streamlit.testing.v1 import AppTest
        source = '''
import streamlit as st
from src import gex_ui_v3 as ui
snapshot = ui.cboe_snapshot("retry-control")
snapshot.setdefault("publication", {"payload": "saved-payload", "status": "ERROR",
                                    "error": "GitHub HTTP 403", "exported_at": "source-export"})
ui._render_cboe_publication_status("retry-control")
'''
        with (patch.object(ui, "_gex_github_token", return_value="token"),
              patch.object(ui, "publish_latest_gex_cboe", return_value="verified-commit") as publish,
              patch.object(ui, "build_cboe_gex") as fetch):
            app = AppTest.from_string(source).run()
            self.assertFalse(app.exception)
            self.assertIn("GitHub HTTP 403", app.error[0].value)
            self.assertEqual(len(app.get("download_button")), 1)
            app.button(key="gexv3_cboe_retry_publish").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertIn("GITHUB VERIFIED verified-com", app.caption[0].value)
        publish.assert_called_once_with("token", "saved-payload")
        fetch.assert_not_called()

    def test_cached_publication_retry_survives_restart_without_chain_fetch(self):
        key = "publication-recovery"
        snapshot = gex_cboe.cboe_snapshot(key)
        snapshot["results"] = {"SPY": {"symbol": "SPY", "updated": "2026-10-22T12:00:00-04:00"}}
        snapshot["publication"] = {"payload": '"Ticker: SPY\nCALLWALL,800,1"',
                                   "exported_at": "2026-10-22T12:00:00-04:00"}
        with (patch.object(ui, "_gex_github_token", return_value="token"),
              patch.object(ui, "publish_latest_gex_cboe", side_effect=RuntimeError("GitHub HTTP 401")),
              patch.object(ui.st, "session_state", {})):
            ui._publish_cached_cboe_payload(key)
        self.assertEqual(snapshot["publication"]["status"], "ERROR")
        saved_payload = snapshot["publication"]["payload"]
        snapshot.clear()
        snapshot.update(results={}, failures={}, updated="")
        memory._read_server_snapshot(key)
        self.assertEqual(snapshot["publication"]["payload"], saved_payload)
        with (patch.object(ui, "_gex_github_token", return_value="new-token"),
              patch.object(ui, "build_cboe_gex") as fetch,
              patch.object(ui, "publish_latest_gex_cboe", return_value="verified-commit") as publish,
              patch.object(ui.st, "session_state", {})):
            ui._publish_cached_cboe_payload(key)
        fetch.assert_not_called()
        publish.assert_called_once_with("new-token", saved_payload)
        self.assertEqual(snapshot["publication"]["commit"], "verified-commit")
        self.assertEqual(snapshot["results"]["SPY"]["updated"], "2026-10-22T12:00:00-04:00")
        completed = copy.deepcopy(snapshot["publication"])
        snapshot["publication"].update(status="PENDING")
        snapshot["publication"].pop("completed_at")
        memory._restore(key, {"cboe": {"publication": completed}})
        self.assertEqual(snapshot["publication"]["status"], "OK")

    def test_unchanged_levels_have_different_export_bytes_and_valid_pine_rows(self):
        key = "export-freshness"
        result = {"symbol": "SPY", "gammaFlip": 100,
                  "callWall": {"strike": 110, "value": 10},
                  "putWall": {"strike": 90, "value": -10},
                  "maxCallOi": {"strike": 110, "call_oi": 5},
                  "maxPutOi": {"strike": 90, "put_oi": 5},
                  "topGex": [{"strike": 110, "net_gex": 10}],
                  "snapshotFetchedAt": "2026-10-22T12:00:00-04:00"}
        gex_cboe.cboe_snapshot(key)["results"] = {"SPY": result}
        with (patch.object(ui, "_gex_github_token", return_value="token"),
              patch.object(ui, "publish_latest_gex_cboe", return_value="commit") as publish,
              patch.object(ui.st, "session_state", {}),
              patch.object(ui, "_CBOE_MASTER_A6_STATIC_PATH", memory._SERVER_CACHE_DIR / "cboe.txt")):
            ui._publish_cboe_master_a6(key, {"tickers": ["SPY"]})
            ui._publish_cboe_master_a6(key, {"tickers": ["SPY"]})
        payloads = [call.args[1] for call in publish.call_args_list]
        self.assertNotEqual(payloads[0], payloads[1])
        for payload in payloads:
            self.assertTrue(payload.startswith('"Ticker: SPY\n'))
            self.assertIn("CBOE Exported:", payload)
            self.assertEqual(gex_cboe.cboe_results(key)["SPY"]["snapshotFetchedAt"],
                             "2026-10-22T12:00:00-04:00")
            self.assertEqual(ui._cboe_pine_ticker_issues(payload[1:-1], "SPY")[0], [])

    def test_server_backup_skips_unchanged_writes_and_recovers_corrupt_latest(self):
        key = "server-recovery"
        snapshot = gex_cboe.cboe_snapshot(key)
        snapshot["results"] = {"SPY": {"updated": "2026-10-22T12:00:00-04:00", "spot": 100}}
        self.assertTrue(memory._save_server_snapshot(key))
        path = memory._server_snapshot_path(key)
        with patch.object(memory.os, "replace", wraps=memory.os.replace) as replace:
            self.assertTrue(memory._save_server_snapshot(key))
        replace.assert_not_called()
        snapshot["results"]["SPY"]["spot"] = 101
        self.assertTrue(memory._save_server_snapshot(key))
        path.write_text("broken JSON", encoding="utf-8")
        snapshot["results"].clear()
        memory._read_server_snapshot(key)
        self.assertEqual(snapshot["results"]["SPY"]["spot"], 100)

    def test_cache_includes_morningstar_and_background_results_without_ui_sync(self):
        key = "all-gex-sources"
        basket = gex_cboe.cboe_snapshot(key + ":morningstar")
        basket.update(results={"MSFT": {"spot": 500, "updated": "2026-10-22T12:00:00-04:00"}},
                      tickers=["MSFT"], updated="2026-10-22T12:00:00-04:00")
        etrade = {"QQQ": {"spot": 600, "updated": "2026-10-22T12:00:00-04:00"}}
        self.assertTrue(memory._save_server_snapshot(key, etrade_results=etrade))
        self.assertEqual(core._results(key)["QQQ"]["spot"], 600)

        self.assertTrue(memory._save_server_snapshot(key))  # Unrelated later render retains the result.
        basket.clear()
        basket.update(results={})
        core._results(key).clear()
        memory._read_server_snapshot(key)
        self.assertEqual(basket["tickers"], ["MSFT"])
        self.assertEqual(basket["results"]["MSFT"]["spot"], 500)
        self.assertEqual(core._results(key)["QQQ"]["spot"], 600)
        # A later browser backup must also restore its newer basket/list metadata.
        newer = {"morningstar": {"results": {}, "tickers": ["AAPL"],
                                 "updated": "2026-10-22T13:00:00-04:00"}}
        memory._restore(key, newer)
        self.assertEqual(basket["tickers"], ["AAPL"])
        memory._restore(key, {"morningstar": {"results": 123}})

    def test_disk_failure_does_not_abort_publication_or_destroy_memory(self):
        key = "disk-failure"
        snapshot = gex_cboe.cboe_snapshot(key)
        snapshot["publication"] = {"payload": "payload"}
        with (patch.object(memory, "_SERVER_CACHE_DIR", Path("/dev/null/gex")),
              patch.object(memory.logging, "getLogger"),
              patch.object(ui, "_gex_github_token", return_value="token"),
              patch.object(ui, "publish_latest_gex_cboe", return_value="commit"),
              patch.object(ui.st, "session_state", {})):
            ui._publish_cached_cboe_payload(key)
        self.assertEqual(snapshot["publication"]["status"], "OK")

    def test_snapshot_backup_restores_both_sources_only_after_browser_hydration(self):
        state = {}
        cboe = {"results": {"SPY": {"callWall": {"strike": 110}, "snapshotFetchedAt": "2026-10-21T12:00:00-04:00"}},
                "updated": "2026-10-21T12:00:00-04:00", "failures": {}}
        etrade = {"QQQ": {"putWall": {"strike": 500}, "updated": "2026-10-21T12:00:00-04:00"}}
        with (patch.object(memory.st, "session_state", state),
              patch.object(memory, "_MEMORY") as component,
              patch.object(memory, "cboe_snapshot", side_effect=lambda key: (
                  {"results": {}} if key.endswith(":morningstar") else cboe)),
              patch.object(memory.gex_ui, "_results", return_value=etrade)):
            memory.persist_gex_snapshots("first-vault")
            component.assert_not_called()
            component.return_value = None
            self.assertFalse(memory.hydrate_gex_snapshots("first-vault"))
            self.assertEqual(component.call_args.kwargs["mode"], "read")
            component.return_value = {"source": "empty", "state": None}
            self.assertTrue(memory.hydrate_gex_snapshots("first-vault"))
            memory.persist_gex_snapshots("first-vault")
            stored = copy.deepcopy(component.call_args.kwargs["server_state"])
            first_key = component.call_args.kwargs["storage_key"]
            self.assertEqual(memory._unpack(stored), {"cboe": cboe, "etrade": etrade})
            cboe["results"].clear()
            etrade.clear()
            state.clear()  # Simulate fresh process/session with only browser bytes left.
            component.return_value = {"source": "browser", "state": stored}
            self.assertTrue(memory.hydrate_gex_snapshots("first-vault"))
            self.assertEqual(cboe["results"]["SPY"]["callWall"]["strike"], 110)
            self.assertEqual(etrade["QQQ"]["putWall"]["strike"], 500)
            component.return_value = {"source": "empty", "state": None}
            self.assertTrue(memory.hydrate_gex_snapshots("second-vault"))
            self.assertNotEqual(first_key, component.call_args.kwargs["storage_key"])
            # A browser backup must never replace fresher server calculations.
            cboe["results"]["SPY"]["snapshotFetchedAt"] = "2026-10-21T13:00:00-04:00"
            cboe["results"]["SPY"]["callWall"]["strike"] = 120
            memory._restore("first-vault", memory._unpack(stored))
            self.assertEqual(cboe["results"]["SPY"]["callWall"]["strike"], 120)
            self.assertEqual(memory._unpack({"packed": "broken data"}), {})

    def test_failed_cboe_refresh_keeps_last_success_while_pruning_removed_tickers(self):
        saved = {"results": {"SPY": {"callWall": {"strike": 110}}, "REMOVED": {}}, "failures": {}}
        with (patch.object(ui, "build_cboe_gex", side_effect=ValueError("feed unavailable")),
              patch.object(ui, "cboe_snapshot", return_value=saved),
              patch.object(ui, "save_cboe_refresh") as save,
              patch.object(ui.st, "progress")):
            updated, failures = ui._refresh_cboe_batch("vault", dict(core.DEFAULT_STATE), ["SPY"],
                                                       replace_all=True, publish_master=False)
        self.assertEqual(updated, {})
        self.assertIn("SPY", failures)
        self.assertEqual(saved["results"], {"SPY": {"callWall": {"strike": 110}}})
        self.assertEqual(save.call_args.args[2], failures)

    def setUp(self):
        cache_dir = tempfile.TemporaryDirectory()
        self.addCleanup(cache_dir.cleanup)
        cache_patch = patch.object(memory, "_SERVER_CACHE_DIR", Path(cache_dir.name))
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        self.today = datetime.now(ZoneInfo("America/New_York")).date()
        self.expiry = self.today + timedelta(days=30)
        self.source_url = "https://cdn.cboe.com/api/global/delayed_quotes/options/SPY.json"
        self.payload = {
            "data": {
                "current_price": 100.0,
                "options": [
                    {
                        "option": occ("SPY", self.expiry, "C", 95.0),
                        "open_interest": 100,
                        "iv": 0.20,
                        "gamma": 0.010,
                    },
                    {
                        "option": occ("SPY", self.expiry, "P", 95.0),
                        "open_interest": 300,
                        "iv": 0.22,
                        "gamma": 0.012,
                    },
                    {
                        "option": occ("SPY", self.expiry, "C", 105.0),
                        "open_interest": 400,
                        "iv": 0.21,
                        "gamma": 0.015,
                    },
                    {
                        "option": occ("SPY", self.expiry, "P", 105.0),
                        "open_interest": 50,
                        "iv": 0.23,
                        "gamma": 0.009,
                    },
                ],
            }
        }

    def test_cboe_result_shape_and_wall_signs(self):
        with patch.object(
            gex_cboe,
            "_fetch_cboe_chain",
            return_value=(self.payload, self.source_url),
        ), patch.object(gex_cboe, "_estimate_apps_script_gamma_flip", return_value=101.25):
            result = gex_cboe.build_cboe_gex(
                "SPY",
                45,
                "America/New_York",
                "COMPONENT_GEX",
            )

        self.assertEqual(result["symbol"], "SPY")
        self.assertEqual(result["spot"], 100.0)
        self.assertEqual(result["contractsUsed"], 4)
        self.assertEqual(result["sourceUrl"], self.source_url)
        self.assertEqual(result["gammaFlip"], 101.25)
        self.assertEqual(result["callWall"]["strike"], 105.0)
        self.assertEqual(result["putWall"]["strike"], 95.0)
        self.assertGreater(result["callWall"]["value"], 0)
        self.assertLess(result["putWall"]["value"], 0)
        self.assertIn("SPOT,100,0", result["packed"])
        self.assertIn("GFLIP,101.25,0", result["packed"])
        self.assertIn("Source URL: " + self.source_url, result["summaryText"])
        self.assertTrue(result["snapshotFingerprint"])
        self.assertEqual(result["snapshotFingerprintVersion"], "CBOE1")
        self.assertEqual(result["snapshotOptionCount"], len(self.payload["data"]["options"]))
        self.assertIn("CBOE Snapshot Fetched:", result["summaryText"])
        self.assertIn(
            "CBOE GEX Input Fingerprint: CBOE1:" + result["snapshotFingerprint"],
            result["summaryText"],
        )
        bridge_summary = base._google_sheets_summary_text(result)
        self.assertIn("CBOE Snapshot Fetched:", bridge_summary)
        self.assertIn(
            "CBOE GEX Input Fingerprint: CBOE1:" + result["snapshotFingerprint"],
            bridge_summary,
        )
        rows = {row["strike"]: row for row in result["rawRows"]}
        self.assertAlmostEqual(rows[95.0]["call_gex"], 10_000.0)
        self.assertAlmostEqual(rows[95.0]["put_gex"], -36_000.0)
        self.assertAlmostEqual(rows[95.0]["net_gex"], -26_000.0)
        self.assertAlmostEqual(rows[105.0]["call_gex"], 60_000.0)
        self.assertAlmostEqual(rows[105.0]["put_gex"], -4_500.0)


    def test_snapshot_fingerprint_is_stable_and_gex_input_sensitive(self):
        first = gex_cboe._snapshot_fingerprint(self.payload)
        reordered = copy.deepcopy(self.payload)
        reordered["data"]["options"] = list(reversed(reordered["data"]["options"]))
        self.assertEqual(first, gex_cboe._snapshot_fingerprint(reordered))

        changed = copy.deepcopy(self.payload)
        changed["data"]["options"][0]["gamma"] = 0.011
        self.assertNotEqual(first, gex_cboe._snapshot_fingerprint(changed))

        irrelevant = copy.deepcopy(self.payload)
        irrelevant["data"]["options"][0]["bid"] = 99.99
        self.assertEqual(first, gex_cboe._snapshot_fingerprint(irrelevant))

    def test_overview_no_longer_injects_iv_rank_column(self):
        root = Path(__file__).resolve().parents[1]
        ui = (root / "src/gex_ui_v3.py").read_text(encoding="utf-8")
        self.assertNotIn("IV RANK / REF", ui)
        self.assertIn("gexv3-snapshot-fp", ui)
        self.assertIn("snapshotFingerprint", ui)

    def test_code_gs_wall_selection_semantics(self):
        payload = copy.deepcopy(self.payload)
        payload["data"]["options"].extend(
            [
                {
                    "option": occ("SPY", self.expiry, "C", 90.0),
                    "open_interest": 50,
                    "iv": 0.20,
                    "gamma": 0.100,
                },
                {
                    "option": occ("SPY", self.expiry, "P", 90.0),
                    "open_interest": 500,
                    "iv": 0.20,
                    "gamma": 0.012,
                },
                {
                    "option": occ("SPY", self.expiry, "C", 110.0),
                    "open_interest": 1000,
                    "iv": 0.20,
                    "gamma": 0.001,
                },
                {
                    "option": occ("SPY", self.expiry, "P", 110.0),
                    "open_interest": 10,
                    "iv": 0.20,
                    "gamma": 0.001,
                },
            ]
        )

        with patch.object(
            gex_cboe,
            "_fetch_cboe_chain",
            return_value=(payload, self.source_url),
        ), patch.object(
            gex_cboe,
            "_estimate_apps_script_gamma_flip",
            return_value=100.0,
        ):
            component = gex_cboe.build_cboe_gex(
                "SPY", 45, "America/New_York", "COMPONENT_GEX"
            )
            net = gex_cboe.build_cboe_gex(
                "SPY", 45, "America/New_York", "NET_GEX"
            )

        # Supplied Code.gs selects CALLWALL by max call OI, not max call GEX.
        self.assertEqual(component["maxCallOi"]["strike"], 110.0)
        self.assertEqual(component["callWall"]["strike"], 110.0)

        # Supplied Code.gs selects PUTWALL by minimum net GEX, not minimum
        # put-component GEX.  90 has the larger put component, while 95 has
        # the more negative combined GEX.
        rows = {row["strike"]: row for row in component["rawRows"]}
        self.assertLess(rows[90.0]["put_gex"], rows[95.0]["put_gex"])
        self.assertLess(rows[95.0]["net_gex"], rows[90.0]["net_gex"])
        self.assertEqual(component["putWall"]["strike"], 95.0)
        self.assertEqual(net["putWall"]["strike"], 95.0)

    def test_gamma_flip_matches_supplied_code_gs_scan(self):
        contracts = [
            {"cp": "P", "strike": 95.0, "dte": 30, "oi": 500.0, "iv": 0.22},
            {"cp": "C", "strike": 105.0, "dte": 30, "oi": 500.0, "iv": 0.22},
        ]
        spot = 100.0

        def total_gex(test_spot):
            total = 0.0
            for contract in contracts:
                sigma = max(float(contract["iv"]), 0.0001)
                t = max(float(contract["dte"]) / 365.0, 0.5 / 365.0)
                sqrt_t = math.sqrt(t)
                d1 = (
                    math.log(test_spot / float(contract["strike"]))
                    + (core.RISK_FREE_RATE + 0.5 * sigma * sigma) * t
                ) / (sigma * sqrt_t)
                gamma = (
                    math.exp(-0.5 * d1 * d1)
                    / math.sqrt(2.0 * math.pi)
                    / (test_spot * sigma * sqrt_t)
                )
                exposure = (
                    gamma
                    * float(contract["oi"])
                    * core.CONTRACT_SIZE
                    * test_spot
                    * test_spot
                    * 0.01
                )
                total += exposure if contract["cp"] == "C" else -exposure
            return total

        strikes = sorted(contract["strike"] for contract in contracts)
        low = max(0.01, min(strikes[0], spot * 0.50))
        high = max(strikes[-1], spot * 1.50)
        expected = None
        best_distance = None
        prev_px = low
        prev_gex = total_gex(prev_px)
        for index in range(1, gex_cboe.GAMMA_FLIP_STEPS + 1):
            px = low + (high - low) * index / gex_cboe.GAMMA_FLIP_STEPS
            now_gex = total_gex(px)
            crossed = (
                (prev_gex < 0 and now_gex > 0)
                or (prev_gex > 0 and now_gex < 0)
                or now_gex == 0
            )
            if crossed and abs(now_gex - prev_gex) > 0:
                candidate = prev_px - prev_gex * (px - prev_px) / (now_gex - prev_gex)
                distance = abs(candidate - spot)
                if best_distance is None or distance < best_distance:
                    expected = candidate
                    best_distance = distance
            prev_px = px
            prev_gex = now_gex

        actual = gex_cboe._estimate_apps_script_gamma_flip(contracts, spot)
        self.assertIsNotNone(expected)
        self.assertIsNotNone(actual)
        self.assertAlmostEqual(actual, expected, places=8)

    def test_net_wall_mode_matches_production_semantics(self):
        with patch.object(
            gex_cboe,
            "_fetch_cboe_chain",
            return_value=(self.payload, self.source_url),
        ), patch.object(gex_cboe, "_estimate_apps_script_gamma_flip", return_value=100.0):
            component = gex_cboe.build_cboe_gex(
                "SPY", 45, "America/New_York", "COMPONENT_GEX"
            )
            net = gex_cboe.build_cboe_gex(
                "SPY", 45, "America/New_York", "NET_GEX"
            )

        self.assertEqual(component["callWall"]["strike"], net["callWall"]["strike"])
        self.assertEqual(component["putWall"]["strike"], net["putWall"]["strike"])
        self.assertNotEqual(component["callWall"]["value"], net["callWall"]["value"])
        self.assertNotEqual(component["putWall"]["value"], net["putWall"]["value"])

    def test_cboe_tradingview_format_uses_chart_spot_and_removes_garbage(self):
        result = {
            "symbol": "SUN",
            "mode": "BARCHART_STYLE",
            "spot": 74.73,
            "maxDte": 60,
            "contractsUsed": 23,
            "netCurrent": 291787.23,
            "sourceUrl": "https://cdn.cboe.com/api/global/delayed_quotes/options/SUN.json",
            "snapshotFetchedAt": "2026-10-04T16:55:04-04:00",
            "snapshotFingerprint": "abc123",
            "snapshotFingerprintVersion": "CBOE1",
            "snapshotOptionCount": 168,
            "gammaFlip": 70.0913,
            "callWall": {"strike": 80, "value": 124472.87},
            "putWall": {"strike": 72.5, "value": -29353.63},
            "maxCallOi": {"strike": 80, "call_oi": 468},
            "maxPutOi": {"strike": 72.5, "put_oi": 106},
            "topGex": [
                {"strike": 77.5, "net_gex": 154798.78},
                {"strike": 80, "net_gex": 124472.87},
                {"strike": 72.5, "net_gex": -29353.63},
            ],
        }
        block = ui._cboe_tradingview_block(result)
        self.assertIn("Ticker: SUN", block)
        self.assertIn("Source URL: https://cdn.cboe.com/api/global/delayed_quotes/options/SUN.json", block)
        self.assertIn("PASTE EVERYTHING BELOW INTO PINE INPUT: Packed Gamma Levels", block)
        self.assertIn("GFLIP,70.0913,0", block)
        self.assertIn("CALLWALL,80,124472.87", block)
        self.assertIn("PUTWALL,72.5,-29353.63", block)
        self.assertNotIn("\nMode:", block)
        self.assertNotIn("\nSpot:", block)
        self.assertNotIn("\nMax DTE Used:", block)
        self.assertNotIn("\nContracts Used:", block)
        self.assertNotIn("\nNet Current GEX:", block)
        self.assertNotIn("\nCBOE Snapshot Fetched:", block)
        self.assertNotIn("\nCBOE GEX Input Fingerprint:", block)
        self.assertNotIn("\nCBOE Snapshot Option Rows:", block)
        self.assertNotIn("\n------------------------------------------------------------", block)
        self.assertNotIn("\nSPOT,", block)

        issues, count = ui._cboe_pine_ticker_issues(block, "SUN")
        self.assertEqual(issues, [])
        self.assertGreaterEqual(count, 7)

    def test_master_source_migrates_to_etrade_then_retains_explicit_choices(self):
        state = copy.deepcopy(core.DEFAULT_STATE)
        self.assertEqual(state["master_a6_source"], "ETRADE")
        self.assertEqual(state["master_a6_source_version"], 2)
        for legacy in ({}, {"master_a6_source": "CBOE"}, {"master_a6_source_version": 1,
                                                           "master_a6_source": "CBOE"}):
            migrated = core._clean_state(legacy)
            self.assertEqual(migrated["master_a6_source"], "ETRADE")
            self.assertEqual(migrated["master_a6_source_version"], 2)
        for selected in ("CBOE", "ETRADE"):
            state["master_a6_source"] = selected
            for _ in range(3):
                state = core._clean_state(state)
                self.assertEqual(state["master_a6_source"], selected)
        state["master_a6_source"] = "invalid"
        self.assertEqual(core._clean_state(state)["master_a6_source"], "ETRADE")

    def test_morningstar_ticker_import_and_full_strike_csv(self):
        import csv
        import io

        self.assertEqual(
            ui._parse_morningstar_tickers(
                "| Ticker |\n| ------ |\n| MSFT |\n| AAPL |\nMSFT; BRK.B"
            ),
            ["MSFT", "AAPL", "BRK.B"],
        )
        with self.assertRaisesRegex(ValueError, "Invalid ticker"):
            ui._parse_morningstar_tickers("MSFT, BAD_TICKER")
        with self.assertRaisesRegex(ValueError, "Paste at least one"):
            ui._parse_morningstar_tickers("| Ticker |\n| --- |")

        result_map = {
            "MSFT": {
                "spot": 500.0, "maxDte": 90, "gammaFlip": 495.0,
                "putWall": {"strike": 480.0},
                "callWall": {"strike": 520.0},
                "netCurrent": 120000.0,
                "contractsUsed": 200, "snapshotFingerprint": "ABCDEF",
                "rawRows": [
                    {"strike": 490.0, "call_oi": 100, "put_oi": 150,
                     "call_gex": 42, "put_gex": -55, "net_gex": -13,
                     "cum_gex": -13},
                    {"strike": 500.0, "call_oi": 200, "put_oi": 175,
                     "call_gex": 60, "put_gex": -30, "net_gex": 30,
                     "cum_gex": 17},
                ],
            },
        }
        rows = list(csv.DictReader(io.StringIO(
            ui._morningstar_gex_csv(["MSFT", "AAPL"], result_map)
        )))
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["Ticker"] == "MSFT" for row in rows))
        self.assertTrue(all(row["Source"] == "CBOE DELAYED" for row in rows))
        self.assertEqual([row["Strike"] for row in rows], ["490.0", "500.0"])
        self.assertEqual(rows[0]["Gamma Flip"], "495.0")
        self.assertEqual(rows[0]["CBOE Fingerprint"], "ABCDEF")
        self.assertEqual(rows[1]["Net Strike GEX"], "30")

    def test_cboe_and_morningstar_overview_sort_by_column_without_state_mutation(self):
        state = copy.deepcopy(core.DEFAULT_STATE)
        tickers = ["MSFT", "AAPL", "FAILED"]
        state["tickers"] = list(tickers)
        rows = {
            "MSFT": {
                "spot": 500.0, "maxDte": 60, "gammaFlip": 550.0,
                "putWall": {"strike": 490.0}, "callWall": {"strike": 520.0},
                "snapshotFetchedAt": "2026-10-16T16:35:00-04:00",
            },
            "AAPL": {
                "spot": 250.0, "maxDte": 30, "gammaFlip": 240.0,
                "putWall": {"strike": 220.0}, "callWall": {"strike": 260.0},
                "snapshotFetchedAt": "2026-10-16T16:40:00-04:00",
            },
        }
        sort = ui._gex_overview_sorted_tickers
        self.assertEqual(sort(tickers, rows, state, "WATCHLIST ORDER", "ASC"), tickers)
        self.assertEqual(sort(tickers, rows, state, "TICKER", "ASC"),
                         ["AAPL", "FAILED", "MSFT"])
        self.assertEqual(sort(tickers, rows, state, "SPOT", "DESC"),
                         ["MSFT", "AAPL", "FAILED"])
        self.assertEqual(sort(tickers, rows, state, "PUT WALL", "ASC"),
                         ["AAPL", "MSFT", "FAILED"])
        self.assertEqual(sort(tickers, rows, state, "DTE", "ASC"),
                         ["AAPL", "MSFT", "FAILED"])
        self.assertEqual(sort(tickers, rows, state, "RANGE Δ %", "ASC"),
                         ["MSFT", "AAPL", "FAILED"])
        self.assertEqual(sort(tickers, rows, state, "UPDATED", "DESC"),
                         ["AAPL", "MSFT", "FAILED"])
        self.assertEqual(state["tickers"], tickers)

    def test_morningstar_exports_match_visible_columns_order_and_range(self):
        import csv
        import io

        state = copy.deepcopy(core.DEFAULT_STATE)
        state["tickers"] = ["MSFT", "AAPL", "FAILED"]
        results = {
            "MSFT": {
                "spot": 500.0, "maxDte": 60,
                "gammaFlip": 550.0,
                "putWall": {"strike": 490.0},
                "callWall": {"strike": 520.0},
                "snapshotFetchedAt": "2026-10-16T16:35:00-04:00",
                "snapshotFingerprint": "ABCDEF1234567890",
                "updated": "2026-10-16T16:35:00-04:00",
            },
            "AAPL": {
                "spot": 250.0, "maxDte": 60,
                "gammaFlip": 240.0,
                "putWall": {"strike": 220.0},
                "callWall": {"strike": 260.0},
                "snapshotFetchedAt": "2026-10-16T16:40:00-04:00",
                "snapshotFingerprint": "1234567890ABCDEF",
                "updated": "2026-10-16T16:40:00-04:00",
            },
        }
        sorted_tickers = ui._gex_overview_sorted_tickers(
            state["tickers"], results, state, "SPOT", "ASC"
        )
        sorted_state = copy.deepcopy(state)
        sorted_state["tickers"] = sorted_tickers
        rows = list(csv.reader(io.StringIO(
            ui._morningstar_overview_csv(sorted_tickers, results, sorted_state)
        )))
        self.assertEqual(rows[0], [
            "TICKER", "DTE", "SPOT", "PUT WALL", "GAMMA FLIP",
            "CALL WALL", "RANGE", "UPDATED",
        ])
        self.assertEqual([row[0] for row in rows[1:]],
                         ["AAPL", "MSFT", "FAILED"])
        self.assertEqual(rows[1][2:6],
                         ["$250.00", "$220.00", "$240.00", "$260.00"])
        self.assertIn("POSITIVE GAMMA // Δ +4.17%", rows[1][6])
        self.assertIn("NEGATIVE GAMMA // Δ -9.09%", rows[2][6])
        self.assertIn("FP 1234567890AB", rows[1][7])
        self.assertEqual(rows[3][6], "REFRESH")

        markup = ui._decorate_cboe_overview_markup(
            base._overview_html(sorted_state, results), results,
            include_trash=False,
        )
        exported = ui._morningstar_visual_html(markup, len(sorted_tickers))
        self.assertIn("MORNINGSTAR GEX // CBOE OVERVIEW", exported)
        self.assertIn("gexv3-range-dot", exported)
        self.assertIn("gexv3-range-zone", exported)
        self.assertIn("gexv3-snapshot-fp", exported)
        self.assertIn("print-color-adjust:exact", exported)
        self.assertNotIn("gexv3-trash-link\" href=", exported)
        aapl_pos = exported.index('class="sym">AAPL')
        msft_pos = exported.index('class="sym">MSFT')
        self.assertLess(aapl_pos, msft_pos)

    def test_morningstar_refresh_never_publishes_regular_cboe_bridge(self):
        saved = {"results": {}, "failures": {}}
        result = {"symbol": "MSFT", "spot": 500.0}
        with (
            patch.object(ui, "build_cboe_gex", return_value=result),
            patch.object(ui, "cboe_snapshot", return_value=saved),
            patch.object(ui, "save_cboe_refresh"),
            patch.object(ui, "_publish_cboe_master_a6") as publish,
            patch.object(ui.st, "progress"),
        ):
            updated, failed = ui._refresh_cboe_batch(
                "isolated:morningstar", dict(core.DEFAULT_STATE),
                ["MSFT"], replace_all=True, publish_master=False,
            )
        self.assertEqual(updated, {"MSFT": result})
        self.assertEqual(failed, {})
        publish.assert_not_called()

    def test_both_cboe_export_sets_are_visible_before_tables_and_isolated(self):
        from streamlit.testing.v1 import AppTest

        source = """
import streamlit as st
from src import gex_ui_v3 as ui
state = {"dte_overrides": {}, "global_dte": 45}
result = {
    "SPY": {
        "spot": 600.0, "maxDte": 45, "gammaFlip": 590.0,
        "putWall": {"strike": 580.0}, "callWall": {"strike": 610.0},
        "rawRows": [{"strike": 600.0, "call_gex": 20.0, "put_gex": -10.0,
                     "net_gex": 10.0, "cum_gex": 10.0,
                     "call_oi": 100, "put_oi": 50}],
    },
}
ui._render_gex_exports(
    key_prefix="gex_cboe", file_prefix="cboe_gex",
    displayed_tickers=["SPY"], result_map=result, display_state=state,
    html_markup="<table></table>", html_heading="CBOE OVERVIEW",
)
ui._render_gex_exports(
    key_prefix="gex_morningstar", file_prefix="morningstar_gex",
    displayed_tickers=["SPY"], result_map=result, display_state=state,
    html_markup="<table></table>", html_heading="MORNINGSTAR GEX // CBOE OVERVIEW",
)
"""
        app = AppTest.from_string(source).run()
        self.assertFalse(app.exception)
        self.assertEqual(len(app.get("download_button")), 6)
        self.assertTrue(all(not widget.disabled for widget in app.get("download_button")))

        # Download controls must remain discoverable even before a successful run.
        source_without_results = source.replace(
            'result_map=result, display_state=state,',
            'result_map={}, display_state=state,',
        )
        empty = AppTest.from_string(source_without_results).run()
        self.assertFalse(empty.exception)
        self.assertEqual(len(empty.get("download_button")), 6)
        self.assertTrue(all(widget.disabled for widget in empty.get("download_button")))

        import inspect
        cboe = inspect.getsource(ui._render_cboe_overview)
        morningstar = inspect.getsource(ui._render_morningstar_gex)
        self.assertLess(
            cboe.index("_render_gex_exports("),
            cboe.index("st.html(_decorate_cboe_overview_markup("),
        )
        self.assertLess(
            morningstar.index("_render_gex_exports("),
            morningstar.index("st.html(markup)"),
        )
        self.assertIn("CBOE OVERVIEW", ui._morningstar_visual_html(
            "<table></table>", 1, heading="CBOE OVERVIEW",
        ))

    def test_compact_gex_screenshot_layout_is_scoped_to_gex_only(self):
        """Prevent blue full-width export banners and phantom build/receipt gaps."""
        root = Path(__file__).resolve().parents[1]
        workspace = (root / "src/gex_workspace_v2.py").read_text(encoding="utf-8")
        base = (root / "src/gex_ui_v3_base.py").read_text(encoding="utf-8")
        ui = (root / "src/gex_ui_v3.py").read_text(encoding="utf-8")

        self.assertIn('with st.container(key="gexv3_workspace", gap=None):', workspace)
        self.assertIn('st.html(_gex_build_badge())', workspace)
        self.assertLess(
            workspace.index('with st.container(key="gexv3_workspace", gap=None):'),
            workspace.index('st.html(_gex_build_badge())'),
        )
        self.assertLess(
            workspace.index('st.html(_gex_build_badge())'),
            workspace.index('_render_with_style_only_html(\n            client,'),
        )
        self.assertIn(
            '.st-key-gexv3_workspace div[data-testid="stDownloadButton"] button',
            base,
        )
        self.assertIn(
            '.st-key-gexv3_workspace div[data-testid="stLinkButton"] a',
            base,
        )
        self.assertIn(
            '.st-key-gexv3_workspace button[data-testid="stBaseButton-primary"]',
            base,
        )
        self.assertIn('background: #050505 !important;', base)
        self.assertIn('border: 1px solid #fb8b1e !important;', base)
        self.assertIn(
            'cols = st.columns([1.4, 1.35, 1.1, 3.3], gap="small")',
            ui,
        )
        self.assertIn('key=f"{key_prefix}_visual_export"', ui)
        self.assertIn('key=f"{key_prefix}_strikes_export"', ui)
        # Both source overviews and their independent refresh paths remain available.
        self.assertIn('show_etrade_overview = True', base)
        self.assertIn('with cboe_refresh_col:', base)

    def test_cboe_publication_receipt_is_directly_above_add_tickers(self):
        import ast

        root = Path(__file__).resolve().parents[1]
        base_source = (root / "src/gex_ui_v3_base.py").read_text(encoding="utf-8")
        wrapper_source = (root / "src/gex_ui_v3.py").read_text(encoding="utf-8")
        render = next(
            node for node in ast.parse(base_source).body
            if isinstance(node, ast.FunctionDef) and node.name == "render_gex"
        )

        def line_of(name: str) -> int:
            matches = [
                node.lineno for node in ast.walk(render)
                if isinstance(node, ast.Call)
                and (
                    isinstance(node.func, ast.Name) and node.func.id == name
                    or isinstance(node.func, ast.Attribute) and node.func.attr == name
                )
            ]
            self.assertEqual(len(matches), 1, f"Expected one {name} in GEX renderer")
            return matches[0]

        # The previous top-level receipt rendered before the hidden state iframe
        # and CSS-only markup, producing needless space before the ticker entry.
        self.assertLess(line_of("_load_state"), line_of("_render_cboe_publication_status"))
        self.assertLess(line_of("_render_cboe_publication_status"), line_of("text_input"))
        self.assertIn(
            "_proven._base._render_cboe_publication_status = lambda: "
            "_render_master_publication_status(vault_key)",
            wrapper_source,
        )
        self.assertIn(
            "_proven._base._render_cboe_publication_status = original_publication_status",
            wrapper_source,
        )
        self.assertNotIn(
            "    _render_cboe_publication_status(vault_key)\\n    st.html(",
            wrapper_source,
        )

    def test_source_urls_and_tabs_are_separate(self):
        root = Path(__file__).resolve().parents[1]
        base = (root / "src/gex_ui_v3_base.py").read_text(encoding="utf-8")
        bridge = (root / "src/gex_github_bridge.py").read_text(encoding="utf-8")
        ui = (root / "src/gex_ui_v3.py").read_text(encoding="utf-8")

        self.assertIn('"E*TRADE OVERVIEW"', base)
        self.assertIn('"CBOE OVERVIEW"', base)
        self.assertIn('PATH = "bridge/latest_gex.txt"', bridge)
        self.assertIn('CBOE_PATH = "bridge/latest_gex_cboe.txt"', bridge)
        self.assertIn('"MASTER A6 SOURCE"', ui)
        self.assertIn("publish_latest_gex_cboe", ui)
        self.assertIn("def _cboe_tradingview_block", ui)
        self.assertIn("def _cboe_tradingview_master", ui)
        self.assertIn("if not row.startswith(\"SPOT,\")", ui)
        self.assertIn("parser_text = _cboe_tradingview_master(", ui)
        self.assertIn("def _cache_busted_txt_url", ui)
        self.assertIn("_cache_busted_txt_url(_CBOE_BRIDGE_URL)", ui)
        self.assertIn("_cache_busted_txt_url(_etrade_raw_txt_url(vault_key))", ui)
        self.assertIn('"blob/gex-bridge-data/bridge/latest_gex_cboe.txt?plain=1"', ui)
        self.assertIn("def _after_tickers_added", base)
        self.assertIn("_after_tickers_added(vault_key, state, added)", base)
        self.assertIn("_proven._base._after_tickers_added = refresh_added_cboe_tickers", ui)
        self.assertIn("_proven._base._after_tickers_added = original_after_tickers_added", ui)
        self.assertIn("full_existing_snapshot", ui)
        self.assertIn("refresh_tickers = added_tickers if full_existing_snapshot else saved_tickers", ui)
        self.assertIn("replace_all = not full_existing_snapshot", ui)
        self.assertIn("def _publish_current_etrade_master_a6", ui)
        self.assertIn("_proven._base._refresh_symbol = refresh_symbol_with_txt_publish", ui)

    def test_removed_legacy_subtabs_keep_gex_sources_and_session_fallback(self):
        import ast

        root = Path(__file__).resolve().parents[1]
        source = (root / "src/gex_ui_v3_base.py").read_text(encoding="utf-8")
        module = ast.parse(source)
        render = next(
            node for node in module.body
            if isinstance(node, ast.FunctionDef) and node.name == "render_gex"
        )
        subtabs = next(
            node for node in ast.walk(render)
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "subtab_names"
                    for target in node.targets)
        )
        self.assertIsInstance(subtabs.value, ast.BinOp)
        self.assertEqual(ast.literal_eval(subtabs.value.right), [
            "MORNINGSTAR GEX", "SETTINGS", "NOTES",
        ])
        self.assertIn('(["CBOE OVERVIEW"] if CBOE_UI_ENABLED else [])', source)
        self.assertIn('if CBOE_UI_ENABLED:\n        with tabs["CBOE OVERVIEW"]:', source)
        self.assertFalse(base.CBOE_UI_ENABLED)
        toggle = next(
            node for node in ast.walk(render)
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name)
                    and target.id == "show_etrade_overview"
                    for target in node.targets)
        )
        self.assertIs(ast.literal_eval(toggle.value), True)
        self.assertIn('if show_etrade_overview:', source)
        self.assertIn('with tabs["E*TRADE OVERVIEW"]:', source)
        self.assertIn('add_col, cboe_refresh_col = st.columns(', source)
        self.assertIn('[4.85, 1.15], gap="small"', source)
        self.assertIn('refresh_all = False', source)
        self.assertIn(
            'if show_etrade_overview:\n        with etrade_refresh_col:', source,
        )
        self.assertIn('with cboe_refresh_col:', source)
        render_calls = {
            node.func.id for node in ast.walk(render)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertTrue({
            "_render_overview", "_render_cboe_overview",
            "_render_morningstar_gex", "_render_settings", "_render_notes",
        }.issubset(render_calls))
        self.assertTrue({
            "_render_analytics", "_render_raw", "_render_tradingview",
        }.isdisjoint(render_calls))
        self.assertIn('st.session_state.pop("gexv3_active_subtab", None)', source)
        self.assertIn('on_change=_remember_gex_subtab', source)


class EtradePublicationTests(unittest.TestCase):
    def setUp(self):
        from uuid import uuid4

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.key = "etrade-export-" + uuid4().hex
        self.path = Path(directory.name) / "latest_gex.txt"
        for target, attribute, value in (
            (memory, "_SERVER_CACHE_DIR", Path(directory.name) / "cache"),
            (ui, "_MASTER_A6_STATIC_PATH", self.path),
        ):
            replacement = patch.object(target, attribute, value)
            replacement.start()
            self.addCleanup(replacement.stop)
        credentials = patch.object(ui, "_gex_github_token", return_value="fixture-token")
        self.token = credentials.start()
        self.addCleanup(credentials.stop)
        self.commit = "a" * 40
        publisher = patch.object(ui, "publish_latest_gex_verified", return_value=self.commit)
        self.publish = publisher.start()
        self.addCleanup(publisher.stop)
        self.result = with_etrade_quality({
            "symbol": "SPY", "spot": 100.0, "maxDte": 45, "contractsUsed": 250,
            "netCurrent": 10.0,
            "callWall": {"strike": 110, "value": 10},
            "putWall": {"strike": 90, "value": -10},
            "maxCallOi": {"strike": 110, "call_oi": 100},
            "maxPutOi": {"strike": 90, "put_oi": 200},
            "topGex": [{"strike": 110, "net_gex": 10}],
            "sourceUrl": "E*TRADE API /v1/market/optionchains",
            "updated": "2026-12-04T00:00:00-05:00",
        })
        self.state = core._clean_state({**core.DEFAULT_STATE, "tickers": ["SPY"]})
        core._results(self.key).update(SPY=copy.deepcopy(self.result))

    @contextmanager
    def _flow_ui_environment(self):
        state = copy.deepcopy(self.state)
        state["auto_refresh_on_login"] = False
        spies = {}
        with ExitStack() as patches:
            for owner, name, value in (
                (ui, "hydrate_gex_snapshots", True), (ui, "persist_gex_snapshots", None),
                (core, "_load_state", state), (core, "_sync_browser_state", None),
                (core, "_preferences_ready", True),
                (ui, "_render_cboe_overview", None), (ui, "_render_morningstar_gex", None),
                (core, "_build_gex", None), (ui, "build_cboe_gex", None),
                (ui, "publish_latest_gex_cboe", None),
            ):
                spies[name] = patches.enter_context(patch.object(owner, name, return_value=value))
            patches.enter_context(patch.object(base, "_seed_default_tickers", side_effect=lambda key, value: value))
            patches.enter_context(patch.object(base, "_render_overview", side_effect=lambda client, key, touch, value, results: value))
            patches.enter_context(patch.object(base, "_render_settings", side_effect=lambda key, value, results: value))
            patches.enter_context(patch.object(base, "_render_notes", side_effect=lambda key, value: value))
            yield state, spies

    def test_hidden_cboe_ui_uses_flow_slot_and_stale_selection_falls_back(self):
        from streamlit.testing.v1 import AppTest

        source = f'from src import gex_ui_v3 as ui\nui.render_gex(None, {self.key!r}, None)'
        with self._flow_ui_environment() as (state, spies):
            app = AppTest.from_string(source)
            app.session_state["_gex_state"] = state
            app.session_state["_gex_last_subtab"] = "CBOE OVERVIEW"
            app.session_state["gexv3_active_subtab"] = "CBOE OVERVIEW"
            app.run()
            self.assertFalse(app.exception)
            self.assertEqual([tab.label for tab in app.tabs],
                             ["E*TRADE OVERVIEW", "MORNINGSTAR GEX", "SETTINGS", "NOTES"])
            self.assertEqual(app.session_state["_gex_last_subtab"], "E*TRADE OVERVIEW")
            buttons = [item.label for item in app.button]
            self.assertNotIn("REFRESH CBOE GEX", buttons)
            self.assertIn("REFRESH E*TRADE GEX", buttons)
            self.assertFalse(next(item for item in app.button if item.label == "E*TRADE GEX FLOW").disabled)
            self.assertTrue({"E*TRADE TXT ↗", "CBOE TXT ↗"}.issubset({item.value for item in app.link_button}))
            spies["_render_cboe_overview"].assert_not_called()
            spies["_render_morningstar_gex"].assert_called_once()
            spies["_build_gex"].assert_not_called()
            spies["build_cboe_gex"].assert_not_called()
            self.publish.assert_not_called()

    def test_cboe_ui_flag_restores_existing_overview_and_refresh_control(self):
        from streamlit.testing.v1 import AppTest

        source = f'from src import gex_ui_v3 as ui\nui.render_gex(None, {self.key!r}, None)'
        with self._flow_ui_environment() as (state, spies), patch.object(base, "CBOE_UI_ENABLED", True):
            app = AppTest.from_string(source)
            app.session_state["_gex_state"] = state
            app.session_state["_gex_last_subtab"] = "CBOE OVERVIEW"
            app.run()
            self.assertFalse(app.exception)
            self.assertIn("CBOE OVERVIEW", [tab.label for tab in app.tabs])
            self.assertEqual(app.session_state["_gex_last_subtab"], "CBOE OVERVIEW")
            self.assertIn("REFRESH CBOE GEX", [item.label for item in app.button])
            self.assertNotIn("E*TRADE GEX FLOW", [item.label for item in app.button])
            spies["_render_cboe_overview"].assert_called_once()
            spies["build_cboe_gex"].assert_not_called()
            self.publish.assert_not_called()

    def test_flow_popup_click_renders_static_diagram_without_market_or_publish_actions(self):
        import base64
        from streamlit.testing.v1 import AppTest

        source = f'from src import gex_ui_v3 as ui\nui.render_gex(None, {self.key!r}, None)'
        with self._flow_ui_environment() as (state, spies):
            app = AppTest.from_string(source)
            app.session_state["_gex_state"] = state
            app.run()
            self.assertFalse(app.exception)
            next(item for item in app.button if item.label == "E*TRADE GEX FLOW").click().run()
            self.assertFalse(app.exception)
            images = [image for element in app.image for image in element.proto.imgs]
            svg_sources = [base64.b64decode(image.url.split(",", 1)[1]).decode("utf-8")
                           for image in images if image.url.startswith("data:image/svg+xml;base64,")]
            self.assertIn(ui._ETRADE_GEX_FLOW_SVG, svg_sources)
            self.assertTrue({"What is requested from E*TRADE?", "How the levels are calculated",
                             "Missing data, timing and raw TXT updates"}.issubset({item.label for item in app.expander}))
            self.assertTrue(any("detailFlag=OPTIONS" in item.value and "noOfStrikes=2" in item.value
                                for item in app.code))
            for name in ("_build_gex", "build_cboe_gex", "publish_latest_gex_cboe"):
                spies[name].assert_not_called()
            self.publish.assert_not_called()
        with patch.object(ui.st, "button", return_value=True) as button, patch.object(ui, "_etrade_gex_flow_dialog") as dialog:
            self.assertFalse(ui._render_etrade_gex_flow_control(self.key, {"tickers": []}))
            self.assertFalse(button.call_args.kwargs.get("disabled", False))
            dialog.assert_called_once_with()

    def test_overview_iv_rank_metadata_uses_display_copies_preserving_cached_results(self):
        cached = core._results(self.key)
        cached["SPY"]["representativeIv"] = .3
        original = copy.deepcopy(cached)
        state = copy.deepcopy(self.state)
        state["iv_history"] = {"SPY": [{"date": self.result["updated"][:10], "iv": .3}]}
        displayed = []

        def table(table_state, results):
            displayed.append(results)
            return "<table></table>"

        def renderer(client, key, touch, **kwargs):
            base._overview_html(state, cached)

        with (GexRenderIsolationTests()._render_environment(renderer),
              patch.object(base, "_overview_html", side_effect=table)):
            ui.render_gex(None, self.key, None)
        self.assertEqual(cached, original)
        self.assertEqual(displayed[0]["SPY"]["ivRankDisplay"], "IV 30.0% | 1/10")
        self.assertEqual(displayed[0]["SPY"]["ivRankHistoryCount"], 1)
        self.assertIsNot(displayed[0]["SPY"], cached["SPY"])
        self.assertIs(displayed[0]["SPY"]["dataQuality"], cached["SPY"]["dataQuality"])
        self.assertEqual({name: value for name, value in displayed[0]["SPY"].items()
                          if not name.startswith("ivRank")}, original["SPY"])

    def test_prepublication_snapshot_survives_concurrent_production_overview_iv_rank(self):
        fresh = dict(copy.deepcopy(self.result), representativeIv=.3)
        state = copy.deepcopy(self.state)
        state["iv_history"] = {"SPY": [{"date": fresh["updated"][:10], "iv": .3}]}
        cached = core._results(self.key)
        job = {"status": "DONE", "results": {"SPY": fresh}, "failures": {}}
        receipt = memory.etrade_publication(self.key)
        entered, release = threading.Event(), threading.Event()
        outcome, saves, stopped_stack = [], [], []
        save_snapshot = ui._save_server_snapshot

        def save(*args, **kwargs):
            saves.append(receipt.get("status"))
            return save_snapshot(*args, **kwargs)

        def trace(frame, event, arg):
            if (event == "line" and frame.f_code is copy._deepcopy_dict.__code__
                    and frame.f_locals.get("x") is cached.get("SPY")
                    and "key" in frame.f_locals and receipt.get("status") == "PENDING"
                    and not entered.is_set()):
                caller = frame
                while caller is not None:
                    stopped_stack.append(caller.f_code.co_name)
                    caller = caller.f_back
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("Snapshot scheduler barrier timed out")
            return trace

        def publish():
            sys.settrace(trace)
            try:
                ui._run_background_refresh_with_master_export(self.key, state, ["SPY"], lambda: None)
                outcome.append("completed")
            except BaseException as exc:
                outcome.append(exc)
            finally:
                sys.settrace(None)

        def renderer(client, key, touch, **kwargs):
            base._overview_html(state, cached)

        with (patch.dict(ui._proven._BACKGROUND_JOBS, {self.key: job}),
              patch.object(ui, "_ORIGINAL_RUN_BACKGROUND_REFRESH"),
              patch.object(ui, "_save_server_snapshot", side_effect=save),
              GexRenderIsolationTests()._render_environment(renderer)):
            worker = threading.Thread(target=publish, name="snapshot-publication")
            worker.start()
            try:
                self.assertTrue(entered.wait(5), "Pretransport PENDING snapshot was not reached")
                self.assertEqual(receipt["status"], "PENDING")
                self.publish.assert_not_called()
                self.assertTrue(ui._etrade_export_busy(self.key))
                ui.render_gex(None, self.key, None)
                release.set()
                worker.join(5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(outcome, ["completed"])
                self.assertEqual(receipt["status"], "OK")
                self.assertFalse(ui._etrade_export_busy(self.key))
                self.assertEqual(saves, ["REFRESHING", "PENDING", "OK"])
                self.assertTrue({"_run_background_refresh_with_master_export", "_publish_etrade_master_a6",
                                 "_publish_cached_etrade_payload", "_save_server_snapshot"}.issubset(stopped_stack))
                self.assertEqual(cached["SPY"], fresh)
                self.publish.assert_called_once_with("fixture-token", self.path.read_text())
                self.assertEqual(base._packed_gamma_lines(cached["SPY"]), base._packed_gamma_lines(fresh))
            finally:
                release.set()
                worker.join(5)

    def test_receipt_snapshot_and_status_readers_survive_actual_publisher_commit_handoff(self):
        for reader in ("snapshot", "status"):
            with self.subTest(reader=reader):
                receipt = memory.etrade_publication(self.key)
                entered, uploaded, finished = threading.Event(), threading.Event(), threading.Event()
                outcome, shared = [], {}

                def upload(token, payload):
                    uploaded.set()
                    if not entered.wait(5):
                        raise RuntimeError("Receipt reader did not reach the scheduler barrier")
                    return self.commit

                def publish():
                    try:
                        outcome.append(ui._publish_etrade_master_a6(self.key, self.state, {"SPY": self.result}))
                    except BaseException as exc:
                        outcome.append(exc)
                    finally:
                        finished.set()

                def trace(frame, event, arg):
                    value = frame.f_locals.get("x")
                    if (event == "line" and frame.f_code is copy._deepcopy_dict.__code__
                            and isinstance(value, dict) and "key" in frame.f_locals
                            and value.get("qualityAttestation") is shared.get("attestation")
                            and "qualityAttestation" in value and not entered.is_set()):
                        entered.set()
                        if not finished.wait(5):
                            raise RuntimeError("Publisher did not complete the commit handoff")
                    return trace

                self.publish.reset_mock()
                self.publish.side_effect = upload
                with (patch.object(ui.st, "session_state", {}), patch.object(ui.st, "caption"),
                      patch.object(ui.st, "error"), patch.object(ui.st, "button", return_value=False),
                      patch.object(ui.st, "download_button"),
                      patch.object(ui.st, "columns", return_value=[ExitStack(), ExitStack()])):
                    worker = threading.Thread(target=publish, name="receipt-commit-publisher")
                    worker.start()
                    try:
                        self.assertTrue(uploaded.wait(5), "Actual publisher did not reach transport")
                        self.assertEqual(receipt["status"], "PENDING")
                        shared["attestation"] = receipt["qualityAttestation"]
                        sys.settrace(trace)
                        try:
                            if reader == "snapshot":
                                snapshot = memory._snapshot_state(self.key)
                                self.assertEqual(snapshot["etrade_publication"]["status"], "PENDING")
                                self.assertNotIn("commit", snapshot["etrade_publication"])
                                self.assertEqual(snapshot["etrade_publication"]["payload"], receipt["payload"])
                            else:
                                ui._render_etrade_publication_status(self.key)
                        finally:
                            sys.settrace(None)
                        self.assertTrue(entered.is_set(), "Receipt deepcopy was not interrupted")
                        worker.join(5)
                        self.assertFalse(worker.is_alive())
                        self.assertEqual(outcome, [True])
                        self.assertEqual(receipt["status"], "OK")
                        self.assertFalse(ui._etrade_publication_active(self.key))
                        self.publish.assert_called_once_with("fixture-token", self.path.read_text())
                    finally:
                        sys.settrace(None)
                        entered.set()
                        worker.join(5)

    def test_etrade_snapshot_root_survives_actual_cache_writer_adding_ticker(self):
        cached = core._results(self.key)
        entered, finished = threading.Event(), threading.Event()
        outcome = []
        added = {"symbol": "QQQ", "updated": self.result["updated"]}

        def write():
            try:
                if not entered.wait(5):
                    raise RuntimeError("E*TRADE result reader did not reach the scheduler barrier")
                outcome.append(memory._save_server_snapshot(self.key, etrade_results={"QQQ": added}))
            except BaseException as exc:
                outcome.append(exc)
            finally:
                finished.set()

        def trace(frame, event, arg):
            value = frame.f_locals.get("x")
            if (event == "line" and frame.f_code is copy._deepcopy_dict.__code__
                    and isinstance(value, dict) and "key" in frame.f_locals
                    and value.get("SPY") is cached["SPY"] and not entered.is_set()):
                entered.set()
                if not finished.wait(5):
                    raise RuntimeError("E*TRADE result writer did not finish")
            return trace

        worker = threading.Thread(target=write, name="snapshot-result-writer")
        worker.start()
        try:
            sys.settrace(trace)
            try:
                snapshot = memory._snapshot_state(self.key)
            finally:
                sys.settrace(None)
            self.assertTrue(entered.is_set(), "E*TRADE result deepcopy was not interrupted")
            worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(outcome, [True])
            self.assertEqual(set(snapshot["etrade"]), {"SPY"})
            self.assertEqual(snapshot["etrade"]["SPY"], self.result)
            self.assertEqual(set(cached), {"SPY", "QQQ"})
            self.assertEqual(cached["QQQ"], added)
        finally:
            sys.settrace(None)
            entered.set()
            worker.join(5)

    def test_active_publication_blocks_retry_new_receipt_and_fresh_login(self):
        entered, release = threading.Event(), threading.Event()
        uploads, outcome = [], []

        def upload(token, payload):
            uploads.append(payload)
            if len(uploads) == 1:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("Publication scheduler barrier timed out")
            return self.commit

        def publish():
            outcome.append(ui._publish_etrade_master_a6(self.key, self.state, {"SPY": self.result}))

        self.publish.side_effect = upload
        with (patch.object(ui.st, "session_state", {}),
              patch.object(ui._proven, "_background_job", return_value={"status": "DONE"}),
              patch.object(ui._proven, "_start_background_refresh", return_value=True) as start):
            worker = threading.Thread(target=publish, name="active-publication")
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                receipt = memory.etrade_publication(self.key)
                pending = copy.deepcopy(receipt)
                self.assertFalse(ui._publish_cached_etrade_payload(self.key, self.state))
                newer = dict(self.result, netCurrent=self.result["netCurrent"] + 1)
                self.assertFalse(ui._publish_etrade_master_a6(self.key, self.state, {"SPY": newer}))
                self.assertEqual(receipt, pending)
                self.assertEqual(len(uploads), 1)
                other_key = self.key + "-independent"
                self.assertTrue(ui._publish_etrade_master_a6(other_key, self.state, {"SPY": self.result}))
                self.assertEqual(memory.etrade_publication(other_key)["status"], "OK")
                self.assertEqual(receipt, pending)
                self.assertTrue(ui._etrade_publication_active(self.key))
                self.assertFalse(ui._etrade_publication_active(other_key))
                self.assertFalse(ui._maybe_start_login_auto_refresh(
                    self.key, self.state, object(), lambda: None, "new-login", None, rerun_on_start=False))
                start.assert_not_called()
                with (patch.object(ui.st, "caption"), patch.object(ui.st, "error"),
                      patch.object(ui.st, "columns", return_value=[ExitStack(), ExitStack()]),
                      patch.object(ui.st, "button", return_value=False) as button,
                      patch.object(ui.st, "download_button")):
                    ui._render_etrade_publication_status(self.key)
                self.assertTrue(button.call_args.kwargs["disabled"])
                release.set()
                worker.join(5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(outcome, [True])
                self.assertEqual(receipt["status"], "OK")
                self.assertEqual(receipt["commitPayloadSha256"], receipt["payloadSha256"])
                self.assertFalse(ui._etrade_export_busy(self.key))
            finally:
                release.set()
                worker.join(5)

    def test_publication_guard_releases_on_exception_and_orphan_pending_remains_retryable(self):
        with patch.object(ui.st, "session_state", {}):
            self.assertTrue(ui._publish_etrade_master_a6(self.key, self.state, {"SPY": self.result}))
            self.publish.reset_mock()
            with patch.object(ui, "_save_server_snapshot", side_effect=RuntimeError("preflight interrupted")):
                with self.assertRaisesRegex(RuntimeError, "preflight interrupted"):
                    ui._publish_cached_etrade_payload(self.key, self.state)
            self.publish.assert_not_called()
            receipt = memory.etrade_publication(self.key)
            self.assertEqual(receipt["status"], "PENDING")
            self.assertFalse(ui._etrade_export_busy(self.key))
            self.assertTrue(ui._publish_cached_etrade_payload(self.key, self.state))
            self.assertEqual(receipt["status"], "OK")
            self.publish.assert_called_once()

    def test_login_auto_refresh_waits_for_done_jobs_pending_final_snapshot_or_export(self):
        receipt = memory.etrade_publication(self.key)
        with (patch.object(ui.st, "session_state", {}), patch.object(ui.st, "toast"),
              patch.object(ui._proven, "_background_job", return_value={"status": "DONE"}),
              patch.object(ui._proven, "_start_background_refresh", return_value=True) as start):
            for status in ("REFRESHING", "PENDING"):
                receipt.update(status=status)
                with self.subTest(status=status):
                    self.assertFalse(ui._maybe_start_login_auto_refresh(
                        self.key, self.state, object(), lambda: None, "new-login", None, rerun_on_start=False))
            start.assert_not_called()
            # After a restart there is no live job/attempt; old PENDING is not a lock.
            with patch.object(ui._proven, "_background_job", return_value=None):
                self.assertTrue(ui._maybe_start_login_auto_refresh(
                    self.key, self.state, object(), lambda: None, "new-login", None, rerun_on_start=False))
            start.assert_called_once()

    def test_each_refresh_records_fresh_receipt_and_publishes_identical_compact_market_bytes(self):
        original = copy.deepcopy(self.result)
        cboe = {"status": "OK", "payload": "separate-cboe-file"}
        gex_cboe.cboe_snapshot(self.key)["publication"] = copy.deepcopy(cboe)
        with patch.object(ui.st, "session_state", {}):
            self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
            first = self.publish.call_args.args[1]
            first_exported = memory.etrade_publication(self.key)["exported_at"]
            self.assertEqual(self.path.read_text(), first)
            self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
            second = self.publish.call_args.args[1]
        self.assertEqual(self.publish.call_count, 2)
        self.assertEqual(without_exported_line(first), without_exported_line(second))
        self.assertNotEqual(first_exported, memory.etrade_publication(self.key)["exported_at"])
        self.assertEqual(self.path.read_text(), second)
        for payload in (first, second):
            self.assertTrue(payload.startswith('"Ticker: SPY\nExported: '))
            self.assertTrue(payload.endswith('"'))
            rows = payload[1:-1].splitlines()
            self.assertEqual(payload.count("Exported: "), 1)
            self.assertRegex(rows[1], r"^Exported: \d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2} (AM|PM) ET$")
            rows = [line for line in rows if not line.startswith("Exported: ")]
            self.assertEqual(rows[:5], ["Ticker: SPY", "DTE Used: 45", "Contracts Used: 250", "Net Current GEX: 10.00", ""])
            for removed in ("Mode:", "Spot:", "Source URL:", "Data:", "Flip:", "GEX Assumptions:", "GEX Source:", "Data legend:"):
                self.assertNotIn(removed, payload)
            self.assertIn("Contracts Used: 250", rows)
            self.assertIn("SPOT,100,0", rows)
            self.assertIn("CALLWALL,110,10", rows)
            self.assertIn("PUTWALL,90,-10", rows)
        self.assertEqual(core._results(self.key)["SPY"], original)
        self.assertEqual(gex_cboe.cboe_snapshot(self.key)["publication"], cboe)
        self.assertEqual(memory.etrade_publication(self.key)["status"], "OK")

    def test_compact_master_has_exact_headers_numeric_rows_and_three_newline_boundaries(self):
        second = with_etrade_quality({**self.result, "symbol": "QQQ"})
        state = {**self.state, "tickers": ["SPY", "QQQ"]}
        results = {"SPY": self.result, "QQQ": second}
        with patch.object(ui.st, "session_state", {}):
            self.assertTrue(ui._publish_etrade_master_a6(self.key, state, results))
        payload = self.publish.call_args.args[1]
        expected = []
        for ticker, result in results.items():
            expected.append("\n".join([
                f"Ticker: {ticker}", "DTE Used: 45", "Contracts Used: 250",
                "Net Current GEX: 10.00", "", *base._packed_gamma_lines(result),
            ]))
        self.assertEqual(without_exported_line(payload), '"' + "\n\n\n".join(expected) + '"')
        self.assertEqual(payload.count("Exported: "), 1)
        self.assertEqual(ui._proven._pine_master_issues(payload[1:-1], state["tickers"])[0], [])

    def test_global_export_time_uses_eastern_am_pm_and_the_same_receipt_instant(self):
        for instant, expected in (
            ("2026-01-02T05:00:00.123456+00:00", "01/02/2026 12:00:00 AM ET"),
            ("2026-01-02T17:00:00.123456+00:00", "01/02/2026 12:00:00 PM ET"),
            ("2026-07-02T04:01:02.123456+00:00", "07/02/2026 12:01:02 AM ET"),
            ("2026-01-02T04:59:59.123456+00:00", "01/01/2026 11:59:59 PM ET"),
        ):
            fixed = datetime.fromisoformat(instant)

            class FixedDateTime(datetime):
                @classmethod
                def now(cls, tz=None):
                    return fixed if tz is None else fixed.astimezone(tz)

            with (self.subTest(instant=instant),
                  patch.object(ui, "datetime", FixedDateTime),
                  patch.object(gex_quality, "_now", return_value=fixed),
                  patch.object(ui.st, "session_state", {})):
                self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
                receipt = memory.etrade_publication(self.key)
                payload = self.publish.call_args.args[1]
                self.assertEqual(payload.splitlines()[1], "Exported: " + expected)
                self.assertEqual(payload.count("Exported: "), 1)
                self.assertEqual(datetime.fromisoformat(receipt["exported_at"]), fixed)
                self.assertIn(".123456", receipt["exported_at"])
                self.assertEqual(payload, self.path.read_text())

    def test_old_format_cached_receipt_requires_refresh_without_rewriting_or_retrying(self):
        for old_format in (None, "ETRADE_COMPACT_V1"):
            with self.subTest(old_format=old_format), patch.object(ui.st, "session_state", {}):
                self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
                receipt = memory.etrade_publication(self.key)
                if old_format is None:
                    receipt.pop("txtFormat")
                else:
                    receipt["txtFormat"] = old_format
                saved_payload = receipt["payload"]
                self.publish.reset_mock()
                with patch.object(core, "_build_gex") as chains:
                    self.assertEqual(ui._etrade_raw_txt_url(self.key), ui._ETRADE_BRIDGE_URL)
                    self.assertEqual(ui._etrade_saved_txt_url(self.key), ui._ETRADE_BRIDGE_URL)
                    self.assertFalse(ui._publish_cached_etrade_payload(self.key))
                self.assertEqual(receipt["payload"], saved_payload)
                self.assertIn("older export format", receipt["error"])
                self.assertTrue(receipt["refresh_required"])
                self.publish.assert_not_called()
                chains.assert_not_called()

    def test_verified_receipt_binds_saved_link_without_pinning_either_latest_link(self):
        with patch.object(ui.st, "session_state", {"_gex_state": self.state}):
            self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
            receipt = memory.etrade_publication(self.key)
            self.assertEqual(receipt["commit"], self.commit)
            self.assertEqual(receipt["commitPayloadSha256"], receipt["payloadSha256"])
            exact = ui._ETRADE_BRIDGE_URL.replace("/gex-bridge-data/", f"/{self.commit}/")
            self.assertEqual(ui._etrade_raw_txt_url(self.key), ui._ETRADE_BRIDGE_URL)
            self.assertEqual(ui._etrade_saved_txt_url(self.key), exact)
            with patch.object(ui.st, "caption") as caption:
                ui._render_etrade_publication_status(self.key)
            self.assertIn(ui._ETRADE_BRIDGE_URL + "?v=", caption.call_args_list[0].args[0])
            self.assertIn("LATEST PUBLISHED TXT", caption.call_args_list[0].args[0])
            self.assertIn(exact, caption.call_args_list[1].args[0])
            self.assertIn("SAVED EXPORT // BYTES VERIFIED AT PUBLICATION", caption.call_args_list[1].args[0])

        def renderer(client, key, touch, **kwargs):
            base._render_etrade_txt_control()

        with (GexRenderIsolationTests()._render_environment(renderer),
              patch.object(ui.st, "link_button") as button):
            ui.render_gex(None, self.key, None)
        self.assertEqual(button.call_args.args[0], "E*TRADE TXT ↗")
        self.assertTrue(button.call_args.args[1].startswith(ui._ETRADE_BRIDGE_URL + "?v="))

        receipt.clear()
        memory._read_server_snapshot(self.key)
        with patch.object(ui.st, "session_state", {}):
            self.assertEqual(ui._etrade_raw_txt_url(self.key), ui._ETRADE_BRIDGE_URL)
            self.assertEqual(ui._etrade_saved_txt_url(self.key), exact)

    def test_saved_link_falls_back_for_legacy_unbound_changed_mode_or_unverified_receipts(self):
        with patch.object(ui.st, "session_state", {}):
            self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
        receipt = memory.etrade_publication(self.key)
        saved = copy.deepcopy(receipt)
        for change in ("legacy", "invalid_sha", "bool_sha", "hash", "payload", "pending", "error"):
            with self.subTest(change=change):
                receipt.clear()
                receipt.update(copy.deepcopy(saved))
                if change == "legacy":
                    receipt.pop("commit")
                elif change == "invalid_sha":
                    receipt["commit"] = "a" * 12
                elif change == "bool_sha":
                    receipt["commit"] = True
                elif change == "hash":
                    receipt["commitPayloadSha256"] = "b" * 64
                elif change == "payload":
                    receipt["payload"] += " "
                else:
                    receipt["status"] = change.upper()
                with patch.object(ui.st, "session_state", {}):
                    self.assertEqual(ui._etrade_saved_txt_url(self.key), ui._ETRADE_BRIDGE_URL)
        receipt.clear()
        receipt.update(saved)
        changed = {**self.state, "gex_dte_mode": "A_FEW_WEEKS"}
        with patch.object(ui.st, "session_state", {"_gex_state": changed}):
            self.assertEqual(ui._etrade_saved_txt_url(self.key), ui._ETRADE_BRIDGE_URL)

    def test_restored_december_7_receipt_keeps_historical_bytes_without_pinning_latest(self):
        from streamlit.testing.v1 import AppTest

        fixed = datetime.fromisoformat("2026-12-07T06:09:09.909612+00:00")

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed if tz is None else fixed.astimezone(tz)

        with (patch.object(ui, "datetime", FixedDateTime),
              patch.object(gex_quality, "_now", return_value=fixed),
              patch.object(ui.st, "session_state", {"_gex_state": self.state})):
            self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
        receipt = memory.etrade_publication(self.key)
        saved = copy.deepcopy(receipt)
        saved_results = copy.deepcopy(core._results(self.key))
        receipt.clear()
        memory._read_server_snapshot(self.key)
        self.assertEqual(receipt, saved)
        self.publish.reset_mock()
        self.token.reset_mock()
        source = f'from src import gex_ui_v3 as ui\nui._render_etrade_publication_status({self.key!r})'
        with (patch.object(core, "_build_gex") as chains,
              patch("urllib.request.urlopen", side_effect=AssertionError("Link display must not fetch or publish")) as network):
            app = AppTest.from_string(source)
            app.session_state["_gex_state"] = self.state
            app.run()
        self.assertFalse(app.exception)
        captions = [item.value for item in app.caption]
        exact = ui._ETRADE_BRIDGE_URL.replace("/gex-bridge-data/", f"/{self.commit}/")
        self.assertIn(ui._ETRADE_BRIDGE_URL + "?v=", captions[0])
        self.assertIn("LATEST PUBLISHED TXT", captions[0])
        self.assertNotIn(exact, captions[0])
        self.assertTrue(any("SAVED EXPORT // BYTES VERIFIED AT PUBLICATION" in caption
                            and exact in caption and saved["exported_at"] in caption
                            for caption in captions))
        self.assertEqual(receipt, saved)
        self.assertEqual(core._results(self.key), saved_results)
        self.assertEqual(self.path.read_text(), saved["payload"])
        self.publish.assert_not_called()
        self.token.assert_not_called()
        chains.assert_not_called()
        network.assert_not_called()

    def test_new_pending_or_failed_payload_never_borrows_old_commit_and_retry_gets_new_one(self):
        with patch.object(ui.st, "session_state", {}):
            self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
        first = memory.etrade_publication(self.key)["payload"]
        first_exported = memory.etrade_publication(self.key)["exported_at"]

        def reject(token, payload):
            receipt = memory.etrade_publication(self.key)
            self.assertEqual(without_exported_line(payload), without_exported_line(first))
            self.assertNotEqual(receipt["exported_at"], first_exported)
            self.assertEqual(receipt["status"], "PENDING")
            self.assertNotIn("commit", receipt)
            self.assertNotIn("commitPayloadSha256", receipt)
            self.assertEqual(ui._etrade_raw_txt_url(self.key), ui._ETRADE_BRIDGE_URL)
            self.assertEqual(ui._etrade_saved_txt_url(self.key), ui._ETRADE_BRIDGE_URL)
            raise RuntimeError("GitHub HTTP 403")

        self.publish.side_effect = reject
        with patch.object(ui.st, "session_state", {}):
            self.assertFalse(ui._publish_current_etrade_master_a6(self.key, self.state))
            self.assertEqual(ui._etrade_raw_txt_url(self.key), ui._ETRADE_BRIDGE_URL)
        receipt = memory.etrade_publication(self.key)
        failed_payload = receipt["payload"]
        self.publish.side_effect = None
        self.publish.return_value = "b" * 40
        with patch.object(ui.st, "session_state", {}):
            self.assertTrue(ui._publish_cached_etrade_payload(self.key))
            self.assertEqual(receipt["payload"], failed_payload)
            self.assertEqual(receipt["commit"], "b" * 40)
            self.assertIn("/" + "b" * 40 + "/", ui._etrade_saved_txt_url(self.key))
            self.assertEqual(ui._etrade_raw_txt_url(self.key), ui._ETRADE_BRIDGE_URL)

    def test_truthy_non_commit_responses_never_become_verified_receipts(self):
        for response in (True, "commit", "g" * 40, "a" * 39):
            with self.subTest(response=response), patch.object(ui.st, "session_state", {}):
                self.publish.return_value = response
                self.assertFalse(ui._publish_current_etrade_master_a6(self.key, self.state))
                self.assertEqual(memory.etrade_publication(self.key)["status"], "ERROR")
                self.assertEqual(ui._etrade_raw_txt_url(self.key), ui._ETRADE_BRIDGE_URL)
                self.assertEqual(ui._etrade_saved_txt_url(self.key), ui._ETRADE_BRIDGE_URL)

    def test_pending_export_survives_failure_restart_and_exact_payload_retry(self):
        def reject(token, payload):
            receipt = memory.etrade_publication(self.key)
            self.assertEqual(receipt["status"], "PENDING")
            self.assertEqual(receipt["payload"], payload)
            self.assertTrue(memory._server_snapshot_path(self.key).exists())
            raise RuntimeError("GitHub HTTP 403")

        self.publish.side_effect = reject
        with patch.object(ui.st, "session_state", {}):
            self.assertFalse(ui._publish_current_etrade_master_a6(self.key, self.state))
        receipt = memory.etrade_publication(self.key)
        self.assertEqual(receipt["status"], "ERROR")
        self.assertIn("GitHub HTTP 403", receipt["error"])
        payload = receipt["payload"]
        exported = receipt["exported_at"]
        receipt.clear()
        memory._read_server_snapshot(self.key)
        self.assertEqual(receipt["payload"], payload)
        self.assertEqual(receipt["status"], "ERROR")
        self.publish.reset_mock()
        self.publish.side_effect = None
        self.token.return_value = "renewed-fixture-token"
        with (patch.object(ui.st, "session_state", {}),
              patch.object(core, "_build_gex") as fetch):
            self.assertTrue(ui._publish_cached_etrade_payload(self.key))
        fetch.assert_not_called()
        self.publish.assert_called_once_with("renewed-fixture-token", payload)
        self.assertEqual(receipt["exported_at"], exported)
        self.assertEqual(receipt["status"], "OK")
        self.assertEqual(core._results(self.key)["SPY"]["updated"], self.result["updated"])

    def test_unconfirmed_write_and_missing_credentials_never_report_verified(self):
        for token, outcome in (("fixture-token", False), ("", False)):
            with self.subTest(credentials=bool(token)):
                self.token.return_value = token
                self.publish.return_value = outcome
                with patch.object(ui.st, "session_state", {}):
                    self.assertFalse(ui._publish_current_etrade_master_a6(self.key, self.state))
                self.assertEqual(memory.etrade_publication(self.key)["status"], "ERROR")
                self.assertTrue(memory.etrade_publication(self.key)["payload"])

    def test_all_failed_refresh_retains_previous_public_file_without_publish(self):
        for results, failures in (({"SPY": self.result}, {"SPY": "chain unavailable"}),
                                  ({"SPY": {}}, {})):
            with self.subTest(results=bool(results.get("SPY"))):
                self.path.write_text("previous-good-public-file")
                with patch.object(ui.st, "session_state", {}):
                    self.assertFalse(ui._publish_etrade_master_a6(self.key, self.state, results, failures))
                self.assertEqual(self.path.read_text(), "previous-good-public-file")
        self.publish.assert_not_called()
        self.assertEqual(memory.etrade_publication(self.key)["status"], "ERROR")
        self.assertEqual(core._results(self.key)["SPY"]["updated"], self.result["updated"])

    def test_failed_first_ticker_has_no_levels_and_partial_receipt_cannot_hide_extra_rows(self):
        import hashlib

        state = {**self.state, "tickers": ["SPX", "SPY"]}
        with patch.object(ui.st, "session_state", {"_gex_state": state}):
            self.assertTrue(ui._publish_etrade_master_a6(
                self.key, state, {"SPY": self.result}, {"SPX": "No index chain available"}))
            receipt = memory.etrade_publication(self.key)
            self.assertEqual(ui._receipt_quality_error(receipt), "")
            block = ui._proven._pine_ticker_block(receipt["payload"][1:-1], "SPX")
            self.assertIn("Exported:", block)
            self.assertNotIn("SPOT,", block)
            self.assertNotIn("GFLIP,", block)
            self.assertEqual(set(receipt["qualityAttestation"]), {"SPY"})
            valid = copy.deepcopy(receipt)
            receipt["payload"] = receipt["payload"].replace(
                "ERROR: No index chain available", "ERROR: No index chain available\nSPOT,999,0")
            receipt["payloadSha256"] = hashlib.sha256(receipt["payload"].encode()).hexdigest()
            self.assertIn("failed ticker contains invalid export rows", ui._receipt_quality_error(receipt))
            receipt.clear()
            receipt.update(valid)
            receipt["failures"]["SPY"] = "forged failure"
            self.assertIn("failure coverage is invalid", ui._receipt_quality_error(receipt))

    def test_legacy_calculation_without_quality_cannot_replace_complete_public_txt(self):
        legacy = copy.deepcopy(self.result)
        legacy.pop("dataQuality")
        legacy["gexMethod"] = "CBOE_CODE_GS_V1"
        self.path.write_text("previous-validated-public-file")
        with patch.object(ui.st, "session_state", {}):
            self.assertFalse(ui._publish_etrade_master_a6(self.key, self.state, {"SPY": legacy}))
        self.publish.assert_not_called()
        self.assertEqual(self.path.read_text(), "previous-validated-public-file")
        receipt = memory.etrade_publication(self.key)
        self.assertTrue(receipt["refresh_required"])
        self.assertIn("SPY", receipt["failures"])

    def test_overview_updated_column_shows_time_without_quality_labels(self):
        markup = base._overview_html(self.state, {"SPY": self.result})
        self.assertNotIn("REPORTED // REALTIME", markup)
        self.assertNotIn("Broker quote as of", markup)
        self.assertNotIn("BROKER_LAST", markup)
        self.assertIn("NET GEX POSITIVE", markup)
        self.assertNotIn("NEUTRAL GAMMA", markup)
        legacy = copy.deepcopy(self.result)
        legacy.pop("dataQuality")
        legacy["gexMethod"] = "CBOE_CODE_GS_V1"
        markup = base._overview_html(self.state, {"SPY": legacy})
        self.assertNotIn("UNVERIFIED // REFRESH", markup)

    def test_63_ticker_quality_export_fits_pine_and_never_invents_a_gamma_flip(self):
        tickers = ["SPY", "QQQ"] + [f"T{index}" for index in range(61)]
        state = {**self.state, "tickers": tickers}
        results = {}
        for ticker in tickers:
            result = with_etrade_quality({**self.result, "symbol": ticker})
            result["topGex"] = [{"strike": 90 + index, "net_gex": (-1) ** index * (100_000_000 + index)}
                                for index in range(core.TOP_N)]
            results[ticker] = result
        with patch.object(ui.st, "session_state", {}):
            self.assertTrue(ui._publish_etrade_master_a6(self.key, state, results))
        payload = self.publish.call_args.args[1]
        self.assertLessEqual(len(payload), 40_960)
        self.assertLessEqual(len(payload.encode("utf-8")), 40_960)
        self.assertEqual(payload.count("Ticker: "), 63)
        self.assertEqual(payload.count("DTE Used: "), 63)
        self.assertNotIn("Data: ", payload)
        self.assertEqual(payload.count("SPOT,100,0"), 63)
        self.assertEqual(payload.count("CALLWALL,110,10"), 63)
        self.assertEqual(payload.count("PUTWALL,90,-10"), 63)
        self.assertNotIn("GFLIP,", payload)
        self.assertNotIn("ERROR:", payload)
        self.assertEqual(payload, self.path.read_text())
        receipt = memory.etrade_publication(self.key)
        self.assertEqual(receipt["qualitySchemaVersion"], 1)
        self.assertEqual(receipt["txtFormat"], "ETRADE_COMPACT_V2")
        self.assertEqual(set(receipt["qualityAttestation"]), set(tickers))

    def test_real_profile_crossing_reaches_raw_txt_and_bound_publication_provenance(self):
        fixture = EtradeGexParityTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        client, _ = fixture._fixture([30], [80, 100, 120])
        expiry = fixture.today + timedelta(days=30)
        pairs = client.chains[(expiry.year, expiry.month, expiry.day)]["OptionChainResponse"]["OptionPair"]
        for pair in pairs:
            strike = pair["Call"]["strikePrice"]
            pair["Call"]["openInterest"] = 100 if strike == 80 else 0
            pair["Put"]["openInterest"] = 100 if strike == 120 else 0
        result = fixture._build(client)
        profile = result["dataQuality"]["gammaProfile"]
        self.assertEqual(profile["status"], "AVAILABLE")
        self.assertEqual(profile["model"], "BARCHART_PUBLIC_CLIENT_PROFILE_V1")
        self.assertGreater(result["gammaFlip"], 80)
        self.assertLess(result["gammaFlip"], 120)
        self.assertEqual(result["gammaFlip"], profile["gammaFlip"])
        self.assertAlmostEqual(result["netCurrent"], -4000.0)
        core._results(self.key)["SPY"] = result
        with patch.object(ui.st, "session_state", {}):
            self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
        payload = self.publish.call_args.args[1]
        self.assertIn(f"GFLIP,{base._bridge_num(result['gammaFlip'])},0", payload)
        self.assertEqual(payload, self.path.read_text())
        captured = memory.etrade_publication(self.key)["qualityAttestation"]["SPY"]
        self.assertEqual(captured["gammaFlip"], result["gammaFlip"])
        self.assertEqual(captured["dataQuality"]["gammaProfile"]["status"], "AVAILABLE")

    def test_oversized_character_or_utf8_export_preserves_previous_public_file(self):
        for text in ("x" * 41_000, "é" * 21_000):
            with self.subTest(characters=len(text), bytes=len(text.encode("utf-8"))):
                self.path.write_text("previous-validated-public-file")
                memory.etrade_publication(self.key).clear()
                with (patch.object(ui.st, "session_state", {}),
                      patch.object(base, "_google_sheets_summary_text", return_value="Ticker: SPY\n" + text)):
                    self.assertFalse(ui._publish_current_etrade_master_a6(self.key, self.state))
                self.assertEqual(self.path.read_text(), "previous-validated-public-file")
                self.assertEqual(memory.etrade_publication(self.key)["status"], "ERROR")
        self.publish.assert_not_called()

    def test_cached_retry_rejects_legacy_or_tampered_payload_provenance(self):
        self.publish.side_effect = RuntimeError("GitHub HTTP 403")
        with patch.object(ui.st, "session_state", {}):
            self.assertFalse(ui._publish_current_etrade_master_a6(self.key, self.state))
        saved = copy.deepcopy(memory.etrade_publication(self.key))
        self.publish.reset_mock()
        self.publish.side_effect = None
        for change in ("missing_schema", "payload", "attestation"):
            with self.subTest(change=change):
                receipt = memory.etrade_publication(self.key)
                receipt.clear()
                receipt.update(copy.deepcopy(saved))
                if change == "missing_schema":
                    receipt.pop("qualitySchemaVersion")
                elif change == "payload":
                    receipt["payload"] += " "
                else:
                    receipt["qualityAttestation"]["SPY"]["dataQuality"]["quote"]["spot"] = 101.0
                # A fresh current result cannot authorize different cached bytes.
                core._results(self.key)["SPY"] = with_etrade_quality(self.result)
                with (patch.object(ui.st, "session_state", {}),
                      patch.object(core, "_build_gex") as fetch):
                    self.assertFalse(ui._publish_cached_etrade_payload(self.key))
                fetch.assert_not_called()
                self.assertTrue(receipt["refresh_required"])
        self.publish.assert_not_called()

    def test_retry_rejects_new_age_issues_even_when_quality_was_already_unverified(self):
        unverified = with_etrade_quality(self.result, greeks_current=False)
        self.publish.side_effect = RuntimeError("GitHub HTTP 403")
        with patch.object(ui.st, "session_state", {}):
            self.assertFalse(ui._publish_etrade_master_a6(self.key, self.state, {"SPY": unverified}))
        receipt = memory.etrade_publication(self.key)
        self.assertEqual(receipt["qualityStatuses"], {"SPY": "UNVERIFIED"})
        self.assertNotIn("Data:", receipt["payload"])
        original_payload = receipt["payload"]
        captured = receipt["qualityAttestation"]["SPY"]["dataQuality"]
        later = datetime.fromisoformat(captured["reviewedAt"]) + timedelta(seconds=301)
        reviewed = gex_quality.review_quality(captured, now=later)
        self.assertEqual(reviewed["status"], "UNVERIFIED")
        self.assertGreater(len(reviewed["issues"]), len(captured["issues"]))
        self.publish.reset_mock()
        self.publish.side_effect = None
        core._results(self.key)["SPY"] = with_etrade_quality(self.result)
        with (patch.object(ui.st, "session_state", {}),
              patch.object(gex_quality, "_now", return_value=later),
              patch.object(core, "_build_gex") as fetch):
            self.assertFalse(ui._publish_cached_etrade_payload(self.key))
        fetch.assert_not_called()
        self.publish.assert_not_called()
        self.assertTrue(receipt["refresh_required"])
        self.assertEqual(receipt["payload"], original_payload)

    def test_missing_contract_input_retains_prior_result_and_blocks_publication(self):
        fixture = EtradeGexParityTests()
        fixture.today = datetime.now(ZoneInfo("America/New_York")).date()
        client, _ = fixture._fixture([30], [95, 100, 105])
        expiry = fixture.today + timedelta(days=30)
        chain = client.chains[(expiry.year, expiry.month, expiry.day)]
        del chain["OptionChainResponse"]["OptionPair"][0]["Call"]["openInterest"]
        previous = copy.deepcopy(core._results(self.key)["SPY"])
        self.path.write_text("previous-validated-public-file")
        with (patch.object(core, "load_30d_historical_volatility", return_value={"status": "UNAVAILABLE"}),
              patch.object(ui.st, "session_state", {})):
            with self.assertRaises(core._legacy.ETradeError) as error:
                core._refresh_one(client, self.key, self.state, "SPY", None)
            self.assertFalse(ui._publish_current_etrade_master_a6(
                self.key, self.state, {"SPY": str(error.exception)},
            ))
        self.assertEqual(core._results(self.key)["SPY"], previous)
        self.assertEqual(self.path.read_text(), "previous-validated-public-file")
        self.publish.assert_not_called()

    def test_publication_backup_is_source_isolated_and_newest_receipt_wins(self):
        self.assertNotIn("etrade_publication", memory._snapshot_state(self.key))
        receipt = memory.etrade_publication(self.key)
        receipt.update(status="ERROR", payload="pending", attempted_at="2026-12-04T01:00:00+00:00")
        saved = memory._snapshot_state(self.key)
        self.assertEqual(saved["etrade_publication"], receipt)
        self.assertNotIn("etrade_publication", saved["etrade"])
        self.assertEqual(memory.etrade_publication(self.key + "-other"), {})
        completed = {"status": "OK", "payload": "pending", "completed_at": "2026-12-04T02:00:00+00:00"}
        memory._restore(self.key, {"etrade_publication": completed})
        self.assertEqual(receipt, completed)
        memory._restore(self.key, saved)
        self.assertEqual(receipt, completed)

    def test_retry_control_recovers_receipt_without_option_chain_requests(self):
        from streamlit.testing.v1 import AppTest

        self.publish.side_effect = RuntimeError("GitHub HTTP 403")
        with patch.object(ui.st, "session_state", {}):
            self.assertFalse(ui._publish_current_etrade_master_a6(self.key, self.state))
        receipt = memory.etrade_publication(self.key)
        payload = receipt["payload"]
        exported = receipt["exported_at"]
        self.publish.reset_mock()
        self.publish.side_effect = None
        source = f'''from src import gex_ui_v3 as ui
ui._render_etrade_publication_status({self.key!r})
'''
        with patch.object(core, "_build_gex") as fetch:
            app = AppTest.from_string(source).run()
            self.assertFalse(app.exception)
            self.assertIn("GitHub HTTP 403", app.error[0].value)
            self.assertEqual(len(app.get("download_button")), 1)
            app.button(key="gexv3_etrade_retry_publish").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            captions = [caption.value for caption in app.caption]
            self.assertTrue(any("SAVED EXPORT // BYTES VERIFIED AT PUBLICATION" in value and exported in value for value in captions))
        fetch.assert_not_called()
        self.publish.assert_called_once_with("fixture-token", payload)

    def test_source_setting_migrates_old_widget_and_retains_new_explicit_choice(self):
        from streamlit.testing.v1 import AppTest

        source = f'''
import streamlit as st
from src import gex_ui as core, gex_ui_v3 as ui
state = st.session_state.get("_gex_state") or {{"tickers": ["SPY"], "master_a6_source": "CBOE"}}
state = ui._render_master_source_setting({self.key!r}, state)
st.session_state["observed_master_source"] = state
'''
        app = AppTest.from_string(source)
        app.session_state["gexv3_master_a6_source_v1"] = "CBOE"
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(app.selectbox[0].value, "E*TRADE")
        self.assertEqual(app.session_state["observed_master_source"]["master_a6_source_version"], 2)
        app.selectbox[0].select("CBOE").run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state["observed_master_source"]["master_a6_source"], "CBOE")
        app.run()
        self.assertEqual(app.selectbox[0].value, "CBOE")
        # A newer browser/vault revision owns hydration, rather than an older
        # widget value writing itself back over the restored preference.
        newer = {**app.session_state["observed_master_source"], "revision": 20,
                 "master_a6_source": "ETRADE"}
        app.session_state["_gex_state"] = newer
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(app.selectbox[0].value, "E*TRADE")
        self.assertEqual(app.session_state["observed_master_source"]["revision"], 20)
        app.session_state["_gex_state"] = {**newer, "revision": 21, "master_a6_source": "CBOE"}
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(app.selectbox[0].value, "CBOE")

    def test_receipt_dispatch_uses_migrated_or_explicit_selected_source(self):
        for state, expected in (({"master_a6_source": "CBOE"}, "ETRADE"),
                                ({"master_a6_source": "CBOE", "master_a6_source_version": 2}, "CBOE")):
            with (self.subTest(source=expected),
                  patch.object(ui.st, "session_state", {"_gex_state": state}),
                  patch.object(ui.st, "caption"),
                  patch.object(ui, "_render_etrade_publication_status") as etrade,
                  patch.object(ui, "_render_cboe_publication_status") as cboe):
                ui._render_master_publication_status(self.key)
            self.assertEqual(etrade.call_count, int(expected == "ETRADE"))
            self.assertEqual(cboe.call_count, int(expected == "CBOE"))

    def test_partial_background_completion_publishes_successes_and_error_blocks(self):
        failures = {"QQQ": "chain unavailable"}
        state = {**self.state, "tickers": ["SPY", "QQQ"]}
        job = {"status": "DONE_WITH_ERRORS", "results": {"SPY": self.result}, "failures": failures}
        self.path.write_text("previous-complete-published-file")
        with (patch.object(ui, "_ORIGINAL_RUN_BACKGROUND_REFRESH"),
              patch.dict(ui._proven._BACKGROUND_JOBS, {self.key: job}),
              patch.object(ui.st, "session_state", {})):
            ui._run_background_refresh_with_master_export(self.key, state, state["tickers"], lambda: None)
        self.publish.assert_called_once()
        self.assertIn("SPOT,100,0", self.path.read_text())
        self.assertIn("Ticker: QQQ\nERROR: chain unavailable", self.path.read_text())
        self.assertNotIn("SPOT", ui._proven._pine_ticker_block(self.path.read_text(), "QQQ"))
        self.assertEqual(core._results(self.key)["SPY"], self.result)
        receipt = memory.etrade_publication(self.key)
        self.assertEqual(receipt["status"], "OK")
        self.assertFalse(receipt.get("refresh_required"))
        self.assertIn("QQQ", receipt["failures"])

    def test_completed_job_keeps_polling_until_publication_finishes_then_rerenders(self):
        job = {"status": "DONE", "completed": 1, "total": 1, "updated": 1, "failures": {}}
        receipt = memory.etrade_publication(self.key)
        fragment = ui._render_live_background_status_fragment.__wrapped__
        for terminal in ("OK", "ERROR"):
            with (self.subTest(publication=terminal),
                  patch.object(ui.st, "session_state", {}),
                  patch.object(ui._proven, "_background_job", return_value=job),
                  patch.object(ui, "_ORIGINAL_RENDER_BACKGROUND_STATUS"),
                  patch.object(ui.st, "progress"),
                  patch.object(ui.st, "rerun") as rerun):
                receipt.update(status="PENDING")
                with patch.object(ui, "_render_live_background_status_fragment") as poll:
                    ui._render_background_status_live(self.key)
                    poll.assert_called_once_with(self.key)
                fragment(self.key)
                rerun.assert_not_called()
                receipt.update(status=terminal)
                fragment(self.key)
                rerun.assert_called_once_with()
                with patch.object(ui, "_render_live_background_status_fragment") as poll:
                    ui._render_background_status_live(self.key)
                    poll.assert_not_called()

    def test_receipt_handoff_keeps_polling_through_digest_preflight_and_upload(self):
        job = {"status": "DONE", "completed": 1, "total": 1, "updated": 1, "failures": {}}
        receipt = memory.etrade_publication(self.key)
        obsolete = {"refresh_required": True, "failed_result_updates": {"SPY": "old"},
                    "error": "old", "completed_at": "old", "commit": "b" * 40,
                    "commitPayloadSha256": "old", "obsolete_field": True}
        receipt.update(status="REFRESHING", **obsolete)
        entered = [threading.Event(), threading.Event()]
        released = [threading.Event(), threading.Event()]
        uploading, finish_upload = threading.Event(), threading.Event()
        original_digest = ui._quality_attestation_digest
        digest_calls, outcome = [], []

        def blocked_digest(attestation):
            index = len(digest_calls)
            digest_calls.append(index)
            if index < 2:
                entered[index].set()
                if not released[index].wait(5):
                    raise RuntimeError("Receipt handoff test timed out")
            return original_digest(attestation)

        def blocked_upload(token, payload):
            uploading.set()
            if not finish_upload.wait(5):
                raise RuntimeError("Publication test timed out")
            return self.commit

        def publish():
            try:
                outcome.append(ui._publish_etrade_master_a6(self.key, self.state, {"SPY": self.result}))
            except BaseException as exc:
                outcome.append(exc)

        self.publish.side_effect = blocked_upload
        fragment = ui._render_live_background_status_fragment.__wrapped__
        with (patch.object(ui, "_quality_attestation_digest", side_effect=blocked_digest),
              patch.object(ui.st, "session_state", {}),
              patch.object(ui._proven, "_background_job", return_value=job),
              patch.object(ui, "_render_live_background_status_fragment") as poll,
              patch.object(ui, "_ORIGINAL_RENDER_BACKGROUND_STATUS"),
              patch.object(ui.st, "progress"),
              patch.object(ui.st, "rerun") as rerun,
              patch.object(ui.st, "selectbox", return_value=self.state["gex_dte_mode"]) as preset):
            thread = threading.Thread(target=publish)
            thread.start()
            try:
                self.assertTrue(entered[0].wait(5), "Preparation digest was not reached")
                self.assertEqual(receipt["status"], "REFRESHING")
                ui._render_background_status_live(self.key)
                fragment(self.key)
                ui._render_gex_coverage(self.key, self.state)
                self.assertTrue(preset.call_args.kwargs["disabled"])
                rerun.assert_not_called()
                released[0].set()

                self.assertTrue(entered[1].wait(5), "Validation digest was not reached")
                self.assertEqual(receipt["status"], "PENDING")
                self.assertTrue(receipt["payload"])
                self.assertFalse(set(obsolete) & set(receipt))
                ui._render_background_status_live(self.key)
                fragment(self.key)
                self.assertTrue(ui._etrade_export_busy(self.key))
                self.assertEqual(rerun.call_count, 1)
                released[1].set()

                self.assertTrue(uploading.wait(5), "Upload was not reached")
                self.assertEqual(receipt["status"], "PENDING")
                ui._render_background_status_live(self.key)
                fragment(self.key)
                self.assertEqual(poll.call_count, 3)
                self.assertEqual(rerun.call_count, 1)
                finish_upload.set()
                thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(outcome, [True])
                self.assertEqual(receipt["status"], "OK")
                fragment(self.key)
                self.assertEqual(rerun.call_count, 2)
                ui._render_background_status_live(self.key)
                self.assertEqual(poll.call_count, 3)
                self.assertNotIn(ui._GEX_LIVE_STATUS_SESSION_KEY, ui.st.session_state)
                ui._render_gex_coverage(self.key, self.state)
                self.assertFalse(preset.call_args.kwargs["disabled"])
                self.assertFalse(ui._etrade_export_busy(self.key))
            finally:
                for event in released:
                    event.set()
                finish_upload.set()
                thread.join(5)

    def test_ticker_add_queues_background_refresh_without_foreground_market_reads(self):
        for existing in ({"SPY": self.result}, {}):
            current = copy.deepcopy(existing)
            refreshed = []
            notices = []
            state = {**self.state, "tickers": ["SPY", "QQQ"]}

            def refresh(client, key, value, ticker, touch, **kwargs):
                refreshed.append(ticker)
                current[ticker] = {**self.result, "symbol": ticker}
                return current[ticker]

            def renderer(client, key, touch, **kwargs):
                notices.append(base._after_tickers_added(key, state, ["QQQ"]))

            with (self.subTest(previous=list(existing)),
                  GexRenderIsolationTests()._render_environment(renderer),
                  patch.object(core, "_results", return_value=current),
                  patch.object(core, "_refresh_one", side_effect=refresh),
                  patch.object(ui, "_publish_current_etrade_master_a6", return_value=True) as publish,
                  patch.object(ui, "_refresh_cboe_batch") as cboe,
                  patch.object(ui._proven, "_start_background_refresh", return_value=True) as start):
                factory = Mock()
                touch = Mock()
                ui.render_gex(object(), self.key, touch, background_client_factory=factory)
            self.assertEqual(refreshed, [])
            self.assertEqual(current, existing)
            self.assertIn("REFRESH QUEUED", notices[0])
            start.assert_called_once_with(self.key, state, factory)
            touch.assert_called_once()
            factory.assert_not_called()
            publish.assert_not_called()
            cboe.assert_not_called()


class EtradeGexParityTests(unittest.TestCase):
    class Client:
        is_yfinance_options_fallback = False

        def __init__(self, expirations, chains):
            self.expirations = expirations
            self.chains = chains
            self.calls = []

        def get_quote(self, symbol, **kwargs):
            return {"QuoteResponse": {"QuoteData": [{"Product": {"symbol": symbol},
                    "All": {"lastTrade": 100.0, "timeOfLastTrade": int(core._gex_market_now().timestamp())}, "quoteStatus": "REALTIME",
                    "dateTimeUTC": int(core._gex_market_now().timestamp())}]}}

        def get_option_expirations(self, symbol, **kwargs):
            return {"OptionExpireDateResponse": {"ExpirationDate": [
                {"year": expiry.year, "month": expiry.month, "day": expiry.day}
                for expiry in self.expirations
            ]}}

        def get_option_chain(self, symbol, year, month, day, **kwargs):
            self.calls.append(((year, month, day), kwargs))
            response = self.chains[(year, month, day)]
            if isinstance(response, Exception):
                raise response
            return copy.deepcopy(response)

    def setUp(self):
        market_now = datetime.now(ZoneInfo("America/New_York")).replace(hour=12, minute=0, second=0, microsecond=0)
        self.today = market_now.date()
        clock = patch.object(core, "_gex_market_now", return_value=market_now)
        clock.start()
        self.addCleanup(clock.stop)
        # Every read below uses fixtures; even optional IV/HV must remain offline.
        hv = patch.object(core, "load_30d_historical_volatility", return_value={"status": "UNAVAILABLE"})
        hv.start()
        self.addCleanup(hv.stop)

    def _fixture(self, dtes, strikes):
        expirations = [self.today + timedelta(days=dte) for dte in dtes]
        chains, cboe_rows = {}, []
        for expiry in expirations:
            pairs = []
            for index, strike in enumerate(strikes):
                pair = {}
                for cp, side in (("C", "Call"), ("P", "Put")):
                    oi = (index + 2) * (3 if cp == "C" else 2)
                    iv = 0.30 if index % 4 == 1 else 0.22
                    gamma = 0.01 if cp == "C" else 0.014
                    row = {"option": occ("SPY", expiry, cp, strike),
                           "open_interest": oi, "iv": iv, "gamma": gamma}
                    cboe_rows.append(row)
                    pair[side] = {"osiKey": row["option"], "symbol": "SPY", "strikePrice": strike,
                                  "openInterest": oi, "optionCategory": "STANDARD", "adjustedFlag": False,
                                  "timeStamp": int(core._gex_market_now().timestamp()),
                                  "OptionGreeks": {"iv": iv, "gamma": gamma, "currentValue": True}}
                pairs.append(pair)
            chains[(expiry.year, expiry.month, expiry.day)] = {
                "OptionChainResponse": {"OptionPair": pairs, "quoteType": "REALTIME",
                                        "SelectedED": {"year": expiry.year, "month": expiry.month, "day": expiry.day},
                                        "timeStamp": int(core._gex_market_now().timestamp())},
            }
        return self.Client(expirations, chains), {"data": {"current_price": 100.0, "options": cboe_rows}}

    def _build(self, client, max_dte=45, mode="NET_GEX"):
        return core._build_gex(client, "SPY", max_dte, "America/New_York", mode, force_refresh=True)

    def test_full_strike_requests_keep_every_eligible_expiration_and_0dte(self):
        client, _ = self._fixture([-1, 0, 7, 30, 46], range(50, 175))
        result = self._build(client)
        expected_expiries = [(self.today + timedelta(days=dte)).isoformat() for dte in (0, 7, 30)]
        self.assertEqual(result["expiriesUsed"], expected_expiries)
        self.assertEqual(len(client.calls), 3)
        self.assertTrue(all(call[1]["no_of_strikes"] is None for call in client.calls))
        self.assertTrue(all(call[1]["chain_type"] == "CALLPUT" for call in client.calls))
        self.assertEqual(result["contractsUsed"], 750)
        self.assertEqual(len(result["rawRows"]), 125)
        self.assertEqual(result["rawRows"][-1]["strike"], 174.0)
        self.assertEqual(result["optionRowsReceived"], 750)
        self.assertEqual(result["callOpenInterest"], sum((index + 2) * 3 for index in range(125)) * 3)
        self.assertEqual(result["putOpenInterest"], sum((index + 2) * 2 for index in range(125)) * 3)
        self.assertEqual(result["gexMethod"], "ETRADE_FEED_GAMMA_V2")
        self.assertIsNone(result["gammaFlip"])
        self.assertEqual(result["dataQuality"]["gammaFallbackContracts"], 0)
        self.assertEqual(result["dataQuality"]["ivDefaultContracts"], 0)
        self.assertEqual([row["expiration"] for row in result["chainCoverage"]], expected_expiries)
        self.assertEqual([row["dte"] for row in result["chainCoverage"]], [0, 7, 30])
        for row in result["chainCoverage"]:
            self.assertEqual(row["optionRows"], 250)
            self.assertEqual(row["contractsUsed"], 250)
            self.assertEqual(row["strikeMin"], 50.0)
            self.assertEqual(row["strikeMax"], 174.0)

    def test_same_day_expirations_remain_until_close_then_build_and_prefetch_exclude_them(self):
        client, _ = self._fixture([-1, 0, 30, 90], [95, 100, 105])
        dates = [(expiry.year, expiry.month, expiry.day) for expiry in client.expirations]
        before = datetime.now(ZoneInfo("America/New_York")).replace(hour=16, minute=14, second=59, microsecond=0)
        after = before.replace(hour=16, minute=15, second=0)
        with patch.object(core, "_gex_market_now", return_value=before):
            self.assertEqual([row[3] for row in core._gex_eligible_expirations(dates, 90)], [0, 30, 90])
        today_key = (self.today.year, self.today.month, self.today.day)
        client.chains[today_key] = RuntimeError("Closed 0DTE chain must not be requested")
        scheduled = []
        adapter = workspace._GEXBackgroundCachedClient(
            client, "after-close-scope", lambda: client, {"SPY": 90}, "Pacific/Auckland",
        )
        with (patch.object(core, "_gex_market_now", return_value=after),
              patch.object(workspace, "_schedule_gex_prefetch", side_effect=(
                  lambda namespace, resource, key, loader: scheduled.append(key)
              ))):
            adapter._prefetch_eligible_chains("SPY", client.get_option_expirations("SPY"))
            result = core._build_gex(client, "SPY", 90, "Pacific/Auckland", "NET_GEX", force_refresh=True)
        self.assertEqual([row["dte"] for row in result["chainCoverage"]], [30, 90])
        self.assertEqual(result["contractsUsed"], 12)
        self.assertEqual(result["chainErrors"], [])
        self.assertNotIn(today_key, [call[0] for call in client.calls])
        self.assertEqual(scheduled, [
            f"SPY:{(self.today + timedelta(days=dte)).isoformat()}:CALLPUT:ALL" for dte in (30, 90)
        ])

    def test_after_close_does_not_hide_empty_or_denied_future_expirations(self):
        closed = datetime.now(ZoneInfo("America/New_York")).replace(hour=17, minute=0, second=0, microsecond=0)
        for failure in ({"OptionChainResponse": {"OptionPair": []}}, RuntimeError("future chain denied")):
            with self.subTest(failure=type(failure).__name__):
                client, _ = self._fixture([0, 30, 90], [95, 100, 105])
                expiry = self.today + timedelta(days=90)
                client.chains[(expiry.year, expiry.month, expiry.day)] = failure
                previous = {"maxDte": 90, "updated": "previous-success"}
                results = {"SPY": previous}
                state = {**core.DEFAULT_STATE, "tickers": ["SPY"], "global_dte": 90}
                with (patch.object(core, "_gex_market_now", return_value=closed),
                      patch.object(core, "_results", return_value=results)):
                    with self.assertRaises(core._legacy.ETradeError):
                        core._refresh_one(client, "future-chain-failure", state, "SPY", None)
                self.assertIs(results["SPY"], previous)
                self.assertEqual(results["SPY"]["updated"], "previous-success")

    def test_identical_complete_inputs_match_cboe_current_gex_while_wall_methods_are_separate(self):
        for mode in ("NET_GEX", "COMPONENT_GEX"):
            with self.subTest(mode=mode):
                client, payload = self._fixture([-1, 0, 7, 30, 46], [70, 85, 95, 100, 110, 130, 160])
                with patch.object(gex_cboe, "_fetch_cboe_chain", return_value=(payload, "fixture://cboe")):
                    cboe = gex_cboe.build_cboe_gex("SPY", 45, "America/New_York", mode)
                etrade = self._build(client, mode=mode)
                for field in ("contractsUsed", "expiriesUsed", "rawRows", "netCurrent",
                              "maxCallOi", "maxPutOi", "topGex"):
                    self.assertEqual(etrade[field], cboe[field], field)
                self.assertIsNone(etrade["gammaFlip"])
                self.assertNotIn("GFLIP,", etrade["packed"])
                comparable = lambda result: [line for line in result["packed"].splitlines()
                                             if not line.startswith(("GFLIP,", "CALLWALL,", "PUTWALL,"))]
                self.assertEqual(comparable(etrade), comparable(cboe))
                self.assertEqual(etrade["dataQuality"]["gammaProfile"]["status"], "NO_SIGN_CHANGE")
                self.assertEqual(etrade["dataQuality"]["gammaProfile"]["model"], "BARCHART_PUBLIC_CLIENT_PROFILE_V1")
                self.assertIn("E*TRADE", etrade["sourceUrl"])
                self.assertEqual(cboe["sourceUrl"], "fixture://cboe")

    def test_independent_wall_definitions_can_put_put_wall_above_call_wall(self):
        client, _ = self._fixture([30], [30, 31])
        expiry = self.today + timedelta(days=30)
        pairs = client.chains[(expiry.year, expiry.month, expiry.day)]["OptionChainResponse"]["OptionPair"]
        for pair, call_oi, put_oi in ((pairs[0], 2051, 0), (pairs[1], 0, 14292)):
            for side, oi in (("Call", call_oi), ("Put", put_oi)):
                pair[side]["openInterest"] = oi
                pair[side]["OptionGreeks"]["gamma"] = .02
        result = self._build(client)
        self.assertEqual(result["callWall"]["strike"], 30.0)
        self.assertEqual(result["putWall"]["strike"], 31.0)
        self.assertGreater(result["callWall"]["value"], 0)
        self.assertLess(result["putWall"]["value"], 0)
        self.assertEqual(result["dataQuality"]["wallSelection"], {
            "callWall": "MAX_CALL_GEX", "putWall": "MIN_PUT_GEX", "tieBreak": "LOWEST_STRIKE",
            "candidateScope": "CALL_AT_OR_ABOVE_SPOT_PUT_AT_OR_BELOW_SPOT",
            "callScope": "ALL_SIDE_FALLBACK", "putScope": "AT_OR_BELOW_SPOT",
            "callWallTies": 1, "putWallTies": 1,
        })
        self.assertIn("CALLWALL,30,", result["packed"])
        self.assertIn("PUTWALL,31,", result["packed"])

    def test_component_gex_walls_use_spot_side_candidates_while_max_oi_stays_separate(self):
        specifications = {
            80: ((100_000, 1.0), (100, .1)),
            90: ((50_000, .5), (50, .4)),
            100: ((100, .2), (1000, .01)),
            110: ((1000, .01), (100_000, 1.0)),
            120: ((500, .08), (0, 0.0)),
        }
        for mode in ("NET_GEX", "COMPONENT_GEX"):
            with self.subTest(legacy_wall_value_setting=mode):
                client, _ = self._fixture([30], list(specifications))
                expiry = self.today + timedelta(days=30)
                pairs = client.chains[(expiry.year, expiry.month, expiry.day)]["OptionChainResponse"]["OptionPair"]
                for pair in pairs:
                    call, put = specifications[pair["Call"]["strikePrice"]]
                    for side, (oi, gamma) in (("Call", call), ("Put", put)):
                        pair[side]["openInterest"] = oi
                        pair[side]["OptionGreeks"]["gamma"] = gamma
                result = self._build(client, mode=mode)
                self.assertEqual(result["callWall"], {"strike": 120.0, "value": 400_000.0})
                put_annotation = -200_000.0 if mode == "COMPONENT_GEX" else 249_800_000.0
                self.assertEqual(result["putWall"], {"strike": 90.0, "value": put_annotation})
                self.assertEqual(result["maxCallOi"]["strike"], 80.0)
                self.assertEqual(result["maxPutOi"]["strike"], 110.0)
                selected_put = next(row for row in result["rawRows"] if row["strike"] == 90)
                self.assertGreater(selected_put["net_gex"], 0)
                metadata = result["dataQuality"]["wallSelection"]
                self.assertEqual(metadata["callScope"], "AT_OR_ABOVE_SPOT")
                self.assertEqual(metadata["putScope"], "AT_OR_BELOW_SPOT")
                self.assertEqual(metadata["callWallTies"], 1)
                self.assertEqual(metadata["putWallTies"], 1)

    def test_component_gex_wall_ties_choose_lowest_eligible_strike(self):
        client, _ = self._fixture([30], [100, 110])
        expiry = self.today + timedelta(days=30)
        pairs = client.chains[(expiry.year, expiry.month, expiry.day)]["OptionChainResponse"]["OptionPair"]
        for pair in pairs:
            pair["Call"]["openInterest"] = 10
            pair["Call"]["OptionGreeks"]["gamma"] = .02
        result = self._build(client)
        self.assertEqual(result["callWall"]["strike"], 100.0)
        self.assertEqual(result["dataQuality"]["wallSelection"]["callWallTies"], 2)

    def test_missing_broker_gamma_fails_without_replacing_previous_result_or_using_model(self):
        client, _ = self._fixture([30], [95, 100, 105])
        expiry = self.today + timedelta(days=30)
        chain = client.chains[(expiry.year, expiry.month, expiry.day)]
        del chain["OptionChainResponse"]["OptionPair"][1]["Put"]["OptionGreeks"]["gamma"]
        previous = {"spot": 99.0, "updated": "last-success"}
        results = {"SPY": previous}
        state = {**core.DEFAULT_STATE, "global_dte": 45, "tickers": ["SPY"]}
        with (patch.object(core, "_results", return_value=results),
              patch.object(core._legacy, "_bs_gamma") as fallback,
              patch.object(core, "_estimate_gamma_flip") as flip):
            with self.assertRaises(core._legacy.ETradeError):
                core._refresh_one(client, "missing-gamma", state, "SPY", None)
        fallback.assert_not_called()
        flip.assert_not_called()
        self.assertIs(results["SPY"], previous)
        self.assertEqual(previous["updated"], "last-success")

    def test_zero_broker_gamma_and_missing_iv_never_trigger_substitution(self):
        client, _ = self._fixture([30], [95, 100, 105])
        expiry = self.today + timedelta(days=30)
        pairs = client.chains[(expiry.year, expiry.month, expiry.day)]["OptionChainResponse"]["OptionPair"]
        pairs[0]["Call"]["OptionGreeks"]["gamma"] = 0.0
        for pair in pairs:
            for side in ("Call", "Put"):
                pair[side]["OptionGreeks"].pop("iv", None)
        with (patch.object(core._legacy, "_bs_gamma") as fallback,
              patch.object(core, "_estimate_gamma_flip") as flip):
            result = self._build(client)
        fallback.assert_not_called()
        flip.assert_not_called()
        self.assertEqual(result["contractsUsed"], 6)
        self.assertEqual(result["rawRows"][0]["call_gex"], 0.0)
        self.assertIsNone(result["gammaFlip"])
        self.assertNotIn("GFLIP,", result["packed"])
        self.assertEqual(result["dataQuality"]["gammaFallbackContracts"], 0)
        self.assertEqual(result["dataQuality"]["ivDefaultContracts"], 0)
        self.assertEqual(result["dataQuality"]["gammaProfile"]["status"], "INPUTS_MISSING")

    def test_etrade_iv_is_decimal_including_values_above_five(self):
        self.assertEqual(core._normalize_observed_iv(6.0), 6.0)
        client, _ = self._fixture([30], [100])
        expiry = self.today + timedelta(days=30)
        pair = client.chains[(expiry.year, expiry.month, expiry.day)]["OptionChainResponse"]["OptionPair"][0]
        for side in ("Call", "Put"):
            pair[side]["OptionGreeks"]["iv"] = 6.0
        result = self._build(client)
        self.assertEqual(result["representativeIv"], 6.0)
        self.assertIsNone(result["gammaFlip"])

    def test_profile_iv_override_uses_zero_oi_atm_mean_without_mutating_feed_gex_inputs(self):
        client, _ = self._fixture([30], [90, 100, 110])
        expiry = self.today + timedelta(days=30)
        pairs = client.chains[(expiry.year, expiry.month, expiry.day)]["OptionChainResponse"]["OptionPair"]
        for pair in pairs:
            strike = pair["Call"]["strikePrice"]
            for side, iv in (("Call", .2 if strike == 100 else .7), ("Put", .4 if strike == 100 else .8)):
                pair[side]["OptionGreeks"]["iv"] = iv
                if strike == 100:
                    pair[side]["openInterest"] = 0
                    pair[side]["OptionGreeks"].pop("gamma")
        original = copy.deepcopy(client.chains)
        with patch.object(core._gamma_profile, "build_profile", wraps=core._gamma_profile.build_profile) as model:
            result = self._build(client)
        supplied = model.call_args.args[0]
        self.assertEqual([contract["iv"] for contract in supplied], [.7, .8, .7, .8])
        self.assertTrue(all(abs(contract["profile_iv"] - .3) < 1e-15 for contract in supplied))
        self.assertEqual([contract["gamma_now"] for contract in supplied], [.01, .014, .01, .014])
        self.assertEqual(model.call_args.kwargs["strike_grid"], [90, 100, 110])
        self.assertAlmostEqual(result["netCurrent"], 120.0)
        self.assertEqual(result["contractsUsed"], 4)
        self.assertEqual(result["dataQuality"]["zeroOpenInterestContracts"], 2)
        self.assertEqual(client.chains, original)

    def test_strict_gamma_regime_uses_actual_net_exposure_without_a_flip(self):
        client, _ = self._fixture([30], [95, 100, 105])
        validated = self._build(client)
        for net, expected in ((10.0, ("POSITIVE", "positive")),
                              (-10.0, ("NEGATIVE", "negative")),
                              (0.0, ("ZERO NET", "neutral"))):
            result = {**validated, "netCurrent": net, "gammaFlip": None}
            with self.subTest(net=net):
                self.assertEqual(ui._proven._gamma_regime(result), expected)
        invalid = {**validated, "dataQuality": None}
        self.assertEqual(ui._proven._gamma_regime(invalid), ("UNVERIFIED", "neutral"))

    def test_overview_displays_selected_coverage_and_accepts_legacy_snapshots(self):
        from streamlit.testing.v1 import AppTest

        source = '''
import streamlit as st
from src import gex_ui_v3_base as base
state = {"tickers": ["SPY"], "dte_overrides": {}, "global_dte": 45}
result = {"spot": 100.0, "maxDte": 45, "gammaFlip": 99.0,
          "putWall": {"strike": 90.0}, "callWall": {"strike": 110.0},
          "updated": "2026-12-04T00:00:00-05:00", "contractsUsed": 750,
          "gexMethod": "CBOE_CODE_GS_V1", "chainCoverage": [{}, {}, {}],
          "callOpenInterest": 12345, "putOpenInterest": 6789}
if st.session_state.get("legacy_snapshot"):
    for field in ("gexMethod", "chainCoverage", "callOpenInterest", "putOpenInterest"):
        result.pop(field)
base._render_overview(None, "overview-fixture", None, state, {"SPY": result})
'''
        app = AppTest.from_string(source).run()
        self.assertFalse(app.exception)
        expected = ("SPY // CBOE-PARITY MATH // 750 CONTRACTS // 3 EXPIRATIONS // "
                    "CALL OI 12,345 // PUT OI 6,789")
        self.assertIn(expected, [caption.value for caption in app.caption])
        self.assertTrue(app.button[0].disabled)
        app.session_state["legacy_snapshot"] = True
        app.run()
        self.assertFalse(app.exception)
        self.assertNotIn(expected, [caption.value for caption in app.caption])
        self.assertEqual(app.selectbox[0].value, "SPY")

    def test_partial_or_empty_expiry_fails_without_replacing_previous_result(self):
        for failure in (RuntimeError("chain unavailable"), {"OptionChainResponse": {"OptionPair": []}}):
            with self.subTest(failure=type(failure).__name__):
                client, _ = self._fixture([0, 7, 30], [95, 100, 105])
                expiry = self.today + timedelta(days=7)
                client.chains[(expiry.year, expiry.month, expiry.day)] = failure
                old = {"spot": 98.0, "updated": "previous-success", "contractsUsed": 200}
                cached = {"SPY": old}
                state = {"global_dte": 45, "dte_overrides": {}, "timezone": "America/New_York",
                         "wall_value_mode": "NET_GEX"}
                with patch.object(core, "_results", return_value=cached):
                    with self.assertRaises(core._legacy.ETradeError):
                        core._refresh_one(client, "parity-failure", state, "SPY", None)
                self.assertIs(cached["SPY"], old)
                self.assertEqual(cached["SPY"]["updated"], "previous-success")

    def test_background_prefetch_uses_all_strikes_and_only_nonexpired_eligible_dates(self):
        client, _ = self._fixture([-1, 0, 7, 30, 46], [95, 100, 105])
        adapter = workspace._GEXBackgroundCachedClient(
            client, "parity-background", lambda: client, {"SPY": 45}, "America/New_York",
        )
        scheduled = []

        def schedule(namespace, resource, key, loader):
            scheduled.append((namespace, resource, key))
            return loader()

        with patch.object(workspace, "_schedule_gex_prefetch", side_effect=schedule):
            adapter._prefetch_eligible_chains("SPY", client.get_option_expirations("SPY"))
        self.assertEqual(len(scheduled), 3)
        expected_dates = [(self.today + timedelta(days=dte)).isoformat() for dte in (0, 7, 30)]
        self.assertEqual([item[2] for item in scheduled],
                         [f"SPY:{expiry}:CALLPUT:ALL" for expiry in expected_dates])
        self.assertTrue(all(item[1] == "option_chain" for item in scheduled))
        self.assertTrue(all(call[1]["no_of_strikes"] is None for call in client.calls))

    def test_background_cache_reuses_fresh_data_but_never_makes_stale_failure_fresh(self):
        key = ("parity-cache", "option_chain", "SPY:fixture:CALLPUT:ALL")
        old = {"OptionChainResponse": {"OptionPair": [{"Call": {"openInterest": 100}}]}}
        entry = {"loaded_at": 1000.0, "value": old}
        cache = {key: entry}
        with (patch.object(workspace, "_GEX_BACKGROUND_CACHE", cache),
              patch.object(workspace.time, "time", return_value=1001.0),
              patch.object(workspace, "_gex_market_rate_gate") as gate):
            def unexpected_load():
                raise AssertionError("Fresh TTL data should not refetch")
            self.assertIs(workspace._gex_cached_market_read(*key, unexpected_load), old)
            gate.assert_not_called()

        def failed_load():
            raise RuntimeError("live chain denied")

        stale_time = entry["loaded_at"] + workspace._GEX_BACKGROUND_TTLS["option_chain"] + 1
        with (patch.object(workspace, "_GEX_BACKGROUND_CACHE", cache),
              patch.object(workspace.time, "time", return_value=stale_time),
              patch.object(workspace, "_gex_market_rate_gate")):
            with self.assertRaisesRegex(RuntimeError, "live chain denied"):
                workspace._gex_cached_market_read(*key, failed_load)
        self.assertIs(cache[key], entry)
        self.assertIs(entry["value"], old)
        self.assertEqual(entry["loaded_at"], 1000.0)

    def test_each_refresh_gets_a_new_cache_scope_while_workers_share_their_batch(self):
        client, _ = self._fixture([30], [95, 100, 105])
        session = {"_gex_state": {"tickers": ["SPY"], "global_dte": 45},
                   "etrade_access_token": {"oauth_token": "fixture-token",
                                           "oauth_token_secret": "fixture-secret"}}
        scope = {"_etrade_credentials": lambda: ("fixture-key", "fixture-consumer-secret", "live")}
        with (patch.object(workspace.st, "session_state", session),
              patch.object(workspace, "ETradeClient", return_value=client),
              patch.object(workspace.time, "monotonic_ns", side_effect=[100, 200])):
            first = workspace._background_client_factory(scope)
            second = workspace._background_client_factory(scope)
            first_a, first_b, second_a = first(), first(), second()
        self.assertEqual(first_a._namespace, first_b._namespace)
        self.assertNotEqual(first_a._namespace, second_a._namespace)
        self.assertTrue(first_a._namespace.startswith(workspace._gex_cache_namespace("fixture-token") + ":batch:"))

    def test_cache_bound_and_retention_apply_across_refresh_namespaces_without_mixing_data(self):
        first_key = ("batch-a", "quote", "SPY")
        second_key = ("batch-b", "quote", "SPY")
        oldest_live = ("batch-a", "quote", "QQQ")
        expired = ("expired-batch", "quote", "SPY")
        first, second = {"source": "first-batch"}, {"source": "second-batch"}
        cache = {
            second_key: {"loaded_at": 80.0, "value": second},
            first_key: {"loaded_at": 70.0, "value": first},
            oldest_live: {"loaded_at": 60.0, "value": {"source": "oldest-live"}},
            expired: {"loaded_at": 0.0, "value": {"source": "expired"}},
        }
        with (patch.object(workspace, "_GEX_BACKGROUND_CACHE", cache),
              patch.object(workspace, "_GEX_BACKGROUND_CACHE_LIMIT", 2),
              patch.object(workspace, "_GEX_BACKGROUND_CACHE_RETENTION", 50)):
            workspace._prune_gex_background_cache("batch-b", 100.0)
        self.assertNotIn(expired, cache)
        self.assertNotIn(oldest_live, cache)
        self.assertEqual(set(cache), {first_key, second_key})
        self.assertIs(cache[first_key]["value"], first)
        self.assertIs(cache[second_key]["value"], second)
        self.assertNotEqual(cache[first_key]["value"], cache[second_key]["value"])

    def test_bulk_quote_prefetch_requests_all_metadata_and_retains_broker_asof(self):
        from concurrent.futures import Future
        from types import SimpleNamespace

        client, _ = self._fixture([30], [95, 100, 105])
        payload = client.get_quote("SPY")
        calls = []

        def get(path, params):
            calls.append((path, params))
            return payload

        def submit(loader):
            future = Future()
            future.set_result(loader())
            return future

        raw = SimpleNamespace(_get=get)
        cache = {}
        with (patch.object(workspace, "_GEX_CHAIN_PREFETCH_EXECUTOR", SimpleNamespace(submit=submit)),
              patch.object(workspace, "_GEX_BACKGROUND_CACHE", cache),
              patch.object(workspace, "_GEX_BATCH_QUOTE_FUTURES", {}),
              patch.object(workspace, "_gex_market_rate_gate")):
            future = workspace._schedule_gex_batch_quotes("fresh-batch", ["SPY"], lambda: raw)
            self.assertEqual(future.result(), 1)
        self.assertEqual(calls, [("/v1/market/quote/SPY", {
            "detailFlag": "ALL", "overrideSymbolCount": "true", "skipMiniOptionsCheck": "true",
        })])
        cached = cache[("fresh-batch", "quote", "SPY")]["value"]
        self.assertEqual(cached["quoteStatus"], "REALTIME")
        self.assertEqual(cached["dateTimeUTC"], int(core._gex_market_now().timestamp()))
        self.assertEqual(cached["All"]["lastTrade"], 100.0)

    def test_foreground_context_unwraps_only_shared_cache_and_preserves_background_context(self):
        from types import SimpleNamespace

        raw, _ = self._fixture([0, 30], [95, 100, 105])
        token = {"oauth_token": "fixture-token", "oauth_token_secret": "fixture-secret",
                 "issued_at": "fixture-issued"}
        shared = workspace.CachedETradeClient(raw, token)
        independent = workspace._GEXBackgroundCachedClient(
            raw, "independent", lambda: raw, {"SPY": 45}, "America/New_York",
        )
        transport = workspace.ETradeClient("fixture-key", "fixture-secret", "fixture-token", "fixture-token-secret")
        touch = lambda: None
        for supplied, expected in ((shared, raw), (transport, transport), (independent, independent)):
            with self.subTest(client=type(supplied).__name__):
                scope = SimpleNamespace(
                    _live_etrade_client=lambda: supplied,
                    _trade_access_code_hash=lambda: "fixture-vault",
                    _touch_etrade_session=touch,
                    _etrade_credentials=lambda: ("fixture-key", "fixture-consumer-secret", "live"),
                )
                state = {"etrade_access_token": token,
                         "_gex_state": {"tickers": ["SPY"], "global_dte": 45}}
                with (patch.dict(workspace.sys.modules, {"__main__": scope}),
                      patch.object(workspace.inspect, "stack", return_value=[]),
                      patch.object(workspace.st, "session_state", state),
                      patch.object(workspace, "options_market_client", side_effect=lambda client: client) as source):
                    client, vault, callback, background, marker, connect = workspace._discover_terminal_context()
                if supplied is independent:
                    self.assertIs(client, independent)
                else:
                    self.assertIsInstance(client, workspace._GEXForegroundMarketClient)
                    self.assertIs(client._client, expected)
                source.assert_called_once_with(client)
                self.assertEqual(vault, "fixture-vault")
                self.assertIs(callback, touch)
                self.assertTrue(marker)
                self.assertIsNone(connect)
                adapter = background()
                self.assertIsInstance(adapter, workspace._GEXBackgroundCachedClient)
                self.assertEqual(adapter._dte_by_symbol, {"SPY": 45})
                self.assertTrue(adapter._namespace.startswith(workspace._gex_cache_namespace("fixture-token") + ":"))

    def test_foreground_live_failure_cannot_retimestamp_shared_cached_chain(self):
        from types import SimpleNamespace
        from src import etrade_data_cache as market_cache

        raw, _ = self._fixture([30], [95, 100, 105])
        expiry = self.today + timedelta(days=30)
        date_key = (expiry.year, expiry.month, expiry.day)
        saved_chain = copy.deepcopy(raw.chains[date_key])
        raw.chains[date_key] = RuntimeError("foreground live chain unavailable")
        shared = workspace.CachedETradeClient(raw, {"oauth_token": "foreground-fixture-token"})
        loaded_at = datetime.now(ZoneInfo("America/New_York")).timestamp() - market_cache.CACHE_TTLS["option_chain"] - 1
        resource = f"SPY:{expiry.isoformat()}:CALLPUT:ALL"
        cache = {"entries": {(shared._namespace, "option_chain", resource):
                             {"loaded_at": loaded_at, "value": saved_chain}},
                 "stats": {}, "lock": threading.RLock()}
        scope = SimpleNamespace(_live_etrade_client=lambda: shared,
                                _trade_access_code_hash=lambda: "foreground-vault")
        state = {"global_dte": 45, "dte_overrides": {}, "timezone": "America/New_York",
                 "wall_value_mode": "NET_GEX"}
        old = {"updated": "previous-success", "spot": 98.0}
        results = {"SPY": old}
        with (patch.object(market_cache, "_cache_vault", return_value=cache),
              patch.object(workspace.st, "session_state", {}),
              patch.dict(workspace.sys.modules, {"__main__": scope}),
              patch.object(workspace.inspect, "stack", return_value=[]),
              patch.object(workspace, "options_market_client", side_effect=lambda client: client),
              patch.object(workspace, "_gex_market_rate_gate"),
              patch.object(core, "_results", return_value=results)):
            # The shared wrapper deliberately preserves stale data for other tabs.
            self.assertEqual(shared.get_option_chain("SPY", *date_key, no_of_strikes=None,
                                                     force_refresh=True), saved_chain)
            self.assertTrue(workspace.st.session_state["_etrade_cache_last_event"]["stale"])
            client, vault, *_ = workspace._discover_terminal_context()
            self.assertIsInstance(client, workspace._GEXForegroundMarketClient)
            self.assertIs(client._client, raw)
            with self.assertRaisesRegex(core._legacy.ETradeError, "foreground live chain unavailable"):
                core._refresh_one(client, vault, state, "SPY", None)
        self.assertIs(results["SPY"], old)
        self.assertEqual(results["SPY"]["updated"], "previous-success")

    def test_foreground_proxy_gates_each_market_read_and_strips_force_refresh(self):
        events = []

        class StrictRaw:
            label = object()

            def get_quote(self, symbol):
                events.append(("quote", symbol))
                return {"quote": symbol}

            def get_option_expirations(self, symbol):
                events.append(("expirations", symbol))
                return {"expirations": symbol}

            def get_option_chain(self, symbol, year, month, day, no_of_strikes, chain_type):
                events.append(("chain", symbol, year, month, day, no_of_strikes, chain_type))
                return {"chain": symbol}

            def non_market_read(self):
                return "unchanged"

        raw = StrictRaw()
        client = workspace._GEXForegroundMarketClient(raw)
        with patch.object(workspace, "_gex_market_rate_gate", side_effect=lambda: events.append("gate")) as gate:
            self.assertEqual(core._legacy._call_api(client, "get_quote", "SPY", force_refresh=True),
                             {"quote": "SPY"})
            self.assertEqual(core._legacy._call_api(client, "get_option_expirations", "SPY", force_refresh=True),
                             {"expirations": "SPY"})
            self.assertEqual(core._legacy._call_api(client, "get_option_chain", "SPY", 2027, 1, 15,
                                                   no_of_strikes=None, chain_type="CALLPUT", force_refresh=True),
                             {"chain": "SPY"})
            self.assertIs(client.label, raw.label)
            self.assertEqual(client.non_market_read(), "unchanged")
        self.assertEqual(gate.call_count, 3)
        self.assertEqual(events, ["gate", ("quote", "SPY"), "gate", ("expirations", "SPY"),
                                  "gate", ("chain", "SPY", 2027, 1, 15, None, "CALLPUT")])

    def test_full_chain_transport_omits_strike_limit_and_keeps_standard_weekly_both_sides(self):
        client = workspace.ETradeClient("fixture-key", "fixture-secret", "fixture-token", "fixture-token-secret")
        with patch.object(client, "_get", return_value={"fixture": True}) as get:
            self.assertEqual(client.get_option_chain("spy", 2027, 1, 15, no_of_strikes=None),
                             {"fixture": True})
        get.assert_called_once_with("/v1/market/optionchains", {
            "symbol": "SPY", "expiryYear": 2027, "expiryMonth": 1, "expiryDay": 15,
            "chainType": "CALLPUT", "includeWeekly": "true", "skipAdjusted": "true",
            "optionCategory": "STANDARD", "priceType": "ALL",
        })


class EtradeProfileIvAcquisitionTests(unittest.TestCase):
    Client = EtradeGexParityTests.Client
    _fixture = EtradeGexParityTests._fixture
    _build = EtradeGexParityTests._build

    def setUp(self):
        EtradeGexParityTests.setUp(self)
        market_now = datetime(2026, 12, 6, 12, tzinfo=ZoneInfo("America/New_York"))
        self.today = market_now.date()
        clock = patch.object(core, "_gex_market_now", return_value=market_now)
        clock.start()
        self.addCleanup(clock.stop)
        network = patch("requests.sessions.Session.request", side_effect=AssertionError("Real HTTP is forbidden"))
        network.start()
        self.addCleanup(network.stop)

    def _option_quotes(self, symbol, expiry, strike, sides=("C", "P"), ivs=(.2, .4)):
        epoch = int(core._gex_market_now().timestamp())
        return {"QuoteResponse": {"QuoteData": [{
            "Product": {"symbol": symbol, "securityType": "OPTN", "callPut": "CALL" if cp == "C" else "PUT",
                        "expiryYear": expiry.year, "expiryMonth": expiry.month, "expiryDay": expiry.day,
                        "strikePrice": strike},
            "Option": {"osiKey": occ(symbol, expiry, cp, strike), "contractSize": 100,
                       "optionMultiplier": 100, "adjustedFlag": False,
                       "optionGreeks": {"iv": iv, "currentValue": True}},
            "dateTimeUTC": epoch, "quoteStatus": "REALTIME",
        } for cp, iv in zip(sides, ivs)]}}

    def _targeted_chain(self, symbol, expiry, strike, ivs=(.26, .34)):
        return {"OptionChainResponse": {
            "SelectedED": {"year": expiry.year, "month": expiry.month, "day": expiry.day},
            "quoteType": "REALTIME", "timeStamp": int(core._gex_market_now().timestamp()),
            "OptionPair": [{side: {
                "symbol": symbol, "optionType": "CALL" if cp == "C" else "PUT", "strikePrice": strike,
                "osiKey": occ(symbol, expiry, cp, strike), "optionCategory": "STANDARD",
                "adjustedFlag": False, "contractSize": 100, "OptionGreeks": {"iv": iv, "currentValue": True},
            } for cp, side, iv in zip(("C", "P"), ("Call", "Put"), ivs)}],
        }}

    def _missing_atm_fixture(self, missing=("C", "P")):
        client, _ = self._fixture([30], [90, 100, 110])
        expiry = self.today + timedelta(days=30)
        pairs = client.chains[(expiry.year, expiry.month, expiry.day)]["OptionChainResponse"]["OptionPair"]
        for pair in pairs:
            strike = pair["Call"]["strikePrice"]
            for cp, side in (("C", "Call"), ("P", "Put")):
                option = pair[side]
                option["OptionGreeks"]["iv"] = .2 if cp == "C" else .4
                option["openInterest"] = ({"C": 40, "P": 1} if strike == 90 else {"C": 1, "P": 60})[cp]
                if strike == 100:
                    option["openInterest"] = 0
                    if cp in missing:
                        option["OptionGreeks"].pop("iv")
        client.get_option_quotes = Mock(return_value=self._option_quotes("SPY", expiry, 100))
        client.get_profile_iv_chain = Mock(side_effect=AssertionError("Targeted chain was not expected"))
        return client, expiry

    def test_all_15_original_missing_pairs_request_both_exact_contracts_without_changing_strike(self):
        targets = [
            ("TQQQ", 24, 49.5), ("LMT", 18, 627.5), ("LMT", 24, 627.5),
            ("TSM", 18, 357.5), ("TSM", 24, 357.5), ("APA", 24, 45.5),
            ("XOM", 24, 162.5), ("NVDA", 24, 139), ("MU", 18, 727.5),
            ("MU", 24, 727.5), ("CVX", 24, 212.5), ("CAT", 18, 587.5),
            ("CAT", 24, 587.5), ("RTX", 24, 207.5), ("AVGO", 24, 317.5),
        ]
        for symbol, day, strike in targets:
            with self.subTest(symbol=symbol, day=day, strike=strike):
                expiry = datetime(2026, 12, day).date()
                chain = self._targeted_chain(symbol, expiry, strike)
                for option in chain["OptionChainResponse"]["OptionPair"][0].values():
                    option.update(openInterest=1, timeStamp=int(core._gex_market_now().timestamp()))
                    option["OptionGreeks"] = {"gamma": .02, "currentValue": True}
                _, report = gex_quality.parse_chain(chain, symbol=symbol, expiration=expiry.isoformat(),
                                                    dte=(expiry - self.today).days, spot=strike,
                                                    now=core._gex_market_now())
                original = copy.deepcopy(report)
                client = Mock()
                client.get_option_quotes.return_value = self._option_quotes(symbol, expiry, strike)
                recovered = core._recover_profile_iv(client, symbol, report, force_refresh=True)
                client.get_option_quotes.assert_called_once_with(
                    symbol, 2026, 12, day, strike, sides=("C", "P"), force_refresh=True,
                )
                client.get_profile_iv_chain.assert_not_called()
                self.assertEqual(report, original)
                self.assertEqual(recovered["profileIv"]["strike"], strike)
                self.assertAlmostEqual(recovered["profileIv"]["value"], .3)
                for side in ("C", "P"):
                    attempt = recovered["profileIv"]["recovery"][side][-1]
                    self.assertTrue(attempt["accepted"])
                    self.assertEqual(attempt["source"], "OPTION_QUOTE")

    def test_same_contract_quote_recovers_real_profile_and_packed_flip_without_changing_feed_gex(self):
        client, expiry = self._missing_atm_fixture()
        original = copy.deepcopy(client.chains)
        result = self._build(client)
        complete, _ = self._missing_atm_fixture(missing=())
        reference = self._build(complete)
        self.assertEqual(result["rawRows"], reference["rawRows"])
        self.assertEqual(result["callWall"], reference["callWall"])
        self.assertEqual(result["putWall"], reference["putWall"])
        self.assertEqual(result["netCurrent"], reference["netCurrent"])
        self.assertEqual(result["dataQuality"]["flipStatus"], "AVAILABLE")
        self.assertEqual(result["gammaFlip"], reference["gammaFlip"])
        self.assertIn("GFLIP,", result["packed"])
        self.assertEqual(gex_quality.quality_error(result, now=core._gex_market_now()), "")
        self.assertEqual(result["contractsUsed"], 4)
        self.assertEqual(client.chains, original)
        client.get_option_quotes.assert_called_once_with(
            "SPY", expiry.year, expiry.month, expiry.day, 100, sides=("C", "P"), force_refresh=True,
        )
        client.get_profile_iv_chain.assert_not_called()
        complete.get_option_quotes.assert_not_called()

    def test_invalid_quote_identity_falls_back_to_exact_strike_chain_without_selecting_neighbor(self):
        client, expiry = self._missing_atm_fixture()
        client.get_option_quotes.return_value = self._option_quotes("SPY", expiry, 101)
        targeted = self._targeted_chain("SPY", expiry, 100)
        neighbor = self._targeted_chain("SPY", expiry, 99, (5.0, 5.0))
        targeted["OptionChainResponse"]["OptionPair"].insert(0, neighbor["OptionChainResponse"]["OptionPair"][0])
        client.get_profile_iv_chain = Mock(return_value=targeted)
        result = self._build(client)
        report = result["dataQuality"]["chains"][0]
        self.assertEqual(report["profileIv"]["strike"], 100)
        self.assertAlmostEqual(report["profileIv"]["value"], .3)
        self.assertEqual(result["dataQuality"]["flipStatus"], "AVAILABLE")
        client.get_profile_iv_chain.assert_called_once_with(
            "SPY", expiry.year, expiry.month, expiry.day, 100, force_refresh=True,
        )
        for side in ("C", "P"):
            attempts = report["profileIv"]["recovery"][side]
            self.assertEqual([attempt["source"] for attempt in attempts], ["OPTION_QUOTE", "TARGETED_CHAIN"])
            self.assertFalse(attempts[0]["accepted"])
            self.assertTrue(attempts[1]["accepted"])

    def test_failed_recovery_keeps_explicit_missing_flip_and_original_current_exposure(self):
        client, _ = self._missing_atm_fixture()
        client.get_option_quotes.side_effect = RuntimeError("option quote unavailable")
        client.get_profile_iv_chain.side_effect = RuntimeError("targeted chain unavailable")
        result = self._build(client)
        complete, _ = self._missing_atm_fixture(missing=())
        reference = self._build(complete)
        for key in ("rawRows", "callWall", "putWall", "netCurrent", "contractsUsed"):
            self.assertEqual(result[key], reference[key])
        self.assertEqual(result["dataQuality"]["flipStatus"], "INPUTS_MISSING")
        self.assertIsNone(result["gammaFlip"])
        self.assertNotIn("GFLIP,", result["packed"])
        self.assertEqual(gex_quality.quality_error(result, now=core._gex_market_now()), "")
        for side in ("C", "P"):
            attempts = result["dataQuality"]["chains"][0]["profileIv"]["recovery"][side]
            self.assertEqual(len(attempts), 2)
            self.assertTrue(all(not attempt["accepted"] for attempt in attempts))
            self.assertIn("unavailable", attempts[0]["reason"])
            self.assertIn("unavailable", attempts[1]["reason"])

    def test_only_missing_side_is_requested_and_existing_call_iv_is_preserved(self):
        client, expiry = self._missing_atm_fixture(missing=("P",))
        client.get_option_quotes.return_value = self._option_quotes("SPY", expiry, 100, ("P",), (.6,))
        result = self._build(client)
        pair = result["dataQuality"]["chains"][0]["profileIv"]
        self.assertEqual(pair["callIv"], .2)
        self.assertEqual(pair["putIv"], .6)
        self.assertAlmostEqual(pair["value"], .4)
        client.get_option_quotes.assert_called_once_with(
            "SPY", expiry.year, expiry.month, expiry.day, 100, sides=("P",), force_refresh=True,
        )
        client.get_profile_iv_chain.assert_not_called()

    def test_complete_iv_zero_oi_only_expiry_and_yfinance_never_fetch_recovery(self):
        client, _ = self._fixture([15, 30], [90, 100, 110])
        expiry = self.today + timedelta(days=15)
        for pair in client.chains[(expiry.year, expiry.month, expiry.day)]["OptionChainResponse"]["OptionPair"]:
            for option in pair.values():
                option["openInterest"] = 0
                option["OptionGreeks"].pop("iv")
        client.get_option_quotes = Mock(side_effect=AssertionError("No recovery was needed"))
        client.get_profile_iv_chain = Mock(side_effect=AssertionError("No recovery was needed"))
        result = self._build(client)
        self.assertEqual(result["dataQuality"]["chains"][0]["contractsUsed"], 0)
        self.assertEqual(result["dataQuality"]["chains"][1]["contractsUsed"], 6)
        client.get_option_quotes.assert_not_called()
        client.get_profile_iv_chain.assert_not_called()
        fallback, _ = self._missing_atm_fixture()
        fallback.is_yfinance_options_fallback = True
        result = self._build(fallback)
        self.assertIsNone(result["dataQuality"])
        self.assertIn("yfinance", result["sourceUrl"])
        fallback.get_option_quotes.assert_not_called()
        fallback.get_profile_iv_chain.assert_not_called()

    def test_foreground_iv_transport_gates_actual_requests_and_uses_exact_documented_params(self):
        from urllib.parse import unquote

        raw = Mock()
        raw._get.side_effect = [{"quote": True}, {"chain": True}]
        client = workspace._GEXForegroundMarketClient(raw)
        with patch.object(workspace, "_gex_market_rate_gate") as gate:
            self.assertEqual(client.get_option_quotes(" spy ", 2026, 12, 24, 627.5,
                                                     sides=("P",), force_refresh=True), {"quote": True})
            self.assertEqual(client.get_profile_iv_chain("spy", 2026, 12, 24, 627.5,
                                                        force_refresh=True), {"chain": True})
        self.assertEqual(gate.call_count, 2)
        quote_call, chain_call = raw._get.call_args_list
        self.assertEqual(unquote(quote_call.args[0]), "/v1/market/quote/SPY:2026:12:24:PUT:627.5")
        self.assertEqual(quote_call.args[1], {"detailFlag": "OPTIONS"})
        self.assertEqual(chain_call.args, ("/v1/market/optionchains", {
            "symbol": "SPY", "expiryYear": 2026, "expiryMonth": 12, "expiryDay": 24,
            "strikePriceNear": "627.5", "noOfStrikes": 2, "chainType": "CALLPUT",
            "includeWeekly": "true", "skipAdjusted": "true", "optionCategory": "STANDARD", "priceType": "ALL",
        }))
        self.assertTrue(all(not call.kwargs for call in raw._get.call_args_list))

    def test_background_iv_cache_deduplicates_only_within_batch_without_equity_quote_poisoning(self):
        raw = Mock()
        raw._get.side_effect = [{"iv": "first"}, {"chain": "first"}, {"iv": "new-batch"}]
        first = workspace._GEXBackgroundCachedClient(raw, "iv-batch-a", lambda: raw, {"SPY": 45}, "America/New_York")
        same = workspace._GEXBackgroundCachedClient(raw, "iv-batch-a", lambda: raw, {"SPY": 45}, "America/New_York")
        fresh = workspace._GEXBackgroundCachedClient(raw, "iv-batch-b", lambda: raw, {"SPY": 45}, "America/New_York")
        equity = {"QuoteData": {"Product": {"symbol": "SPY"}, "All": {"lastTrade": 100}}}
        cache = {("iv-batch-a", "quote", "SPY"): {"loaded_at": 1000.0, "value": equity}}
        with (patch.object(workspace, "_GEX_BACKGROUND_CACHE", cache),
              patch.object(workspace.time, "time", return_value=1001.0),
              patch.object(workspace, "_schedule_gex_batch_quotes") as batch,
              patch.object(workspace, "_gex_market_rate_gate") as gate):
            first_value = first.get_option_quotes("SPY", 2026, 12, 24, 100, force_refresh=True)
            self.assertIs(same.get_option_quotes("SPY", 2026, 12, 24, 100, force_refresh=True), first_value)
            self.assertEqual(first.get_profile_iv_chain("SPY", 2026, 12, 24, 100), {"chain": "first"})
            self.assertEqual(fresh.get_option_quotes("SPY", 2026, 12, 24, 100), {"iv": "new-batch"})
        self.assertEqual(raw._get.call_count, 3)
        self.assertEqual(gate.call_count, 3)
        batch.assert_not_called()
        self.assertIs(cache[("iv-batch-a", "quote", "SPY")]["value"], equity)
        self.assertEqual({key[1] for key in cache}, {"quote", "option_iv_quote", "profile_iv_chain"})


class EtradeDteModeTests(unittest.TestCase):
    Client = EtradeGexParityTests.Client
    _fixture = EtradeGexParityTests._fixture
    setUp = EtradeGexParityTests.setUp

    @staticmethod
    def _state(mode="CUSTOM", tickers=None):
        return core._clean_state({
            **core.DEFAULT_STATE, "tickers": tickers or ["SPY"],
            "global_dte": 45, "dte_overrides": {"SPY": 60},
            "gex_dte_mode": mode,
        })

    def test_modes_round_trip_without_erasing_saved_custom_dte_or_other_preferences(self):
        self.assertEqual(core.GEX_DTE_MODES, {"A_FEW_WEEKS": 90, "SIX_EIGHT_WEEKS": 120})
        self.assertEqual(core._clean_state({})["gex_dte_mode"], "CUSTOM")
        state = self._state(tickers=["SPY", "QQQ"])
        state.update(dte_overrides={"SPY": 23, "QQQ": 0}, auto_refresh_on_login=False)
        original = copy.deepcopy(state)
        for mode in ("A_FEW_WEEKS", "SIX_EIGHT_WEEKS", "CUSTOM"):
            state["gex_dte_mode"] = mode
            for _ in range(3):
                state = core._clean_state(copy.deepcopy(state))
            self.assertEqual(state["gex_dte_mode"], mode)
            self.assertEqual(state["dte_overrides"], {"SPY": 23, "QQQ": 0})
            self.assertEqual(state["tickers"], original["tickers"])
            self.assertEqual(state["master_a6_source"], original["master_a6_source"])
            self.assertFalse(state["auto_refresh_on_login"])
        for invalid in (None, "unknown", {}, 90):
            self.assertEqual(core._clean_state({**state, "gex_dte_mode": invalid})["gex_dte_mode"], "CUSTOM")
        self.assertEqual(core._effective_gex_dte(state, "SPY"), 23)
        self.assertEqual(core._effective_gex_dte(state, "QQQ"), 0)

    def test_preset_scope_applies_to_all_63_old_overrides_and_custom_restores_them(self):
        tickers = ["SPY", "QQQ"] + [f"T{index}" for index in range(61)]
        state = self._state(tickers=tickers)
        state["dte_overrides"] = dict.fromkeys(tickers, 60)
        for mode, expected in core.GEX_DTE_MODES.items():
            state["gex_dte_mode"] = mode
            self.assertEqual(core._gex_dte_scope(state), dict.fromkeys(tickers, expected))
            self.assertEqual(state["dte_overrides"], dict.fromkeys(tickers, 60))
            self.assertTrue(core._result_matches_gex_dte(state, "SPY", {"maxDte": expected}))
            self.assertFalse(core._result_matches_gex_dte(state, "SPY", {"maxDte": 60}))
            self.assertFalse(core._result_matches_gex_dte(state, "SPY", {}))
        state["gex_dte_mode"] = "CUSTOM"
        self.assertEqual(core._gex_dte_scope(state), dict.fromkeys(tickers, 60))

    def test_foreground_presets_include_0dte_and_exact_upper_boundary_with_all_strikes(self):
        dates = [-1, 0, 30, 89, 90, 91, 119, 120, 121]
        for mode, cutoff in core.GEX_DTE_MODES.items():
            with self.subTest(mode=mode):
                client, _ = self._fixture(dates, [95, 100, 105])
                cached = {}
                state = self._state(mode)
                with patch.object(core, "_results", return_value=cached):
                    result = core._refresh_one(client, "mode-foreground", state, "SPY", None)
                eligible = [dte for dte in dates if 0 <= dte <= cutoff]
                self.assertEqual(result["maxDte"], cutoff)
                self.assertEqual([row["dte"] for row in result["chainCoverage"]], eligible)
                self.assertEqual(result["expiriesUsed"], [
                    (self.today + timedelta(days=dte)).isoformat() for dte in eligible
                ])
                self.assertEqual(result["contractsUsed"], len(eligible) * 6)
                self.assertEqual(result["callOpenInterest"], len(eligible) * 27)
                self.assertEqual(result["putOpenInterest"], len(eligible) * 18)
                self.assertTrue(all(call[1]["no_of_strikes"] is None for call in client.calls))
                self.assertIs(cached["SPY"], result)

    def test_background_worker_uses_preset_instead_of_saved_60dte_override(self):
        for mode, cutoff in core.GEX_DTE_MODES.items():
            key = f"mode-worker-{mode}"
            state = self._state(mode)
            job = {"status": "QUEUED", "results": {}, "failures": {}, "active": set(), "completed": 0}
            result = {"symbol": "SPY", "maxDte": cutoff}
            with (self.subTest(mode=mode),
                  patch.dict(ui._proven._BACKGROUND_JOBS, {key: job}),
                  patch.object(core, "_build_gex", return_value=result) as build):
                ui._ORIGINAL_RUN_BACKGROUND_REFRESH(key, state, ["SPY"], lambda: object())
            self.assertEqual(build.call_args.args[2], cutoff)
            self.assertEqual(job["status"], "DONE")
            self.assertEqual(job["results"], {"SPY": result})

    def test_all_scope_bounds_ticker_workers_while_numeric_windows_keep_existing_concurrency(self):
        tickers = [f"T{index}" for index in range(25)]
        for mode, cutoff, expected in (("ALL_EXPIRATIONS", None, 4), ("A_FEW_WEEKS", 90, 20)):
            key = f"worker-limit-{mode}"
            state = self._state(mode, tickers)
            with (self.subTest(mode=mode),
                  patch.dict(ui._proven._BACKGROUND_JOBS, {}, clear=True)):
                with patch.object(ui._proven.threading, "Thread") as thread:
                    self.assertTrue(ui._proven._start_background_refresh(key, state, lambda: object()))
                    thread.return_value.start.assert_called_once_with()
                job = ui._proven._BACKGROUND_JOBS[key]
                self.assertEqual(job["workers"], expected)
                with patch.object(core, "_build_gex", return_value={"maxDte": cutoff}) as build:
                    ui._ORIGINAL_RUN_BACKGROUND_REFRESH(key, state, tickers, lambda: object())
                self.assertEqual(job["workers"], expected)
                self.assertEqual(job["status"], "DONE")
                self.assertEqual(build.call_count, len(tickers))
                self.assertTrue(all(call.args[2] == cutoff for call in build.call_args_list))

    def test_background_factory_captures_mode_and_prefetch_matches_calculation_scope(self):
        dates = [-1, 0, 30, 89, 90, 91, 119, 120, 121]
        for mode, cutoff in {**core.GEX_DTE_MODES, "ALL_EXPIRATIONS": None}.items():
            state = self._state(mode)
            session = {"_gex_state": state, "etrade_access_token": {
                "oauth_token": "fixture-mode-token", "oauth_token_secret": "fixture-mode-secret",
            }}
            client, _ = self._fixture(dates, [95, 100, 105])
            with (self.subTest(mode=mode),
                  patch.object(workspace.st, "session_state", session),
                  patch.object(workspace, "ETradeClient", return_value=client)):
                factory = workspace._background_client_factory({
                    "_etrade_credentials": lambda: ("fixture-key", "fixture-secret", "live"),
                })
                self.assertIsNotNone(factory)
                # Worker settings are captured before leaving the UI thread.
                state["gex_dte_mode"] = "CUSTOM"
                adapter = factory()
                scheduled = []
                with patch.object(workspace, "_schedule_gex_prefetch", side_effect=(
                    lambda namespace, resource, key, loader: scheduled.append(key)
                )):
                    adapter._prefetch_eligible_chains("SPY", client.get_option_expirations("SPY"))
            eligible = [dte for dte in dates if dte >= 0 and (cutoff is None or dte <= cutoff)]
            self.assertEqual(scheduled, [
                f"SPY:{(self.today + timedelta(days=dte)).isoformat()}:CALLPUT:ALL" for dte in eligible
            ])

    def test_all_available_expirations_have_no_artificial_dte_limit_and_match_only_all_scope(self):
        state = self._state("ALL_EXPIRATIONS", ["SPY", "QQQ"])
        state["dte_overrides"] = {"SPY": 60, "QQQ": 0}
        restored = core._clean_state(copy.deepcopy(state))
        self.assertEqual(restored["gex_dte_mode"], "ALL_EXPIRATIONS")
        self.assertEqual(core._gex_dte_scope(restored), {"SPY": None, "QQQ": None})
        self.assertEqual(restored["dte_overrides"], {"SPY": 60, "QQQ": 0})
        client, _ = self._fixture([-1, 0, 30, 120, 365, 730], [95, 100, 105])
        with patch.object(core, "_results", return_value={}):
            result = core._refresh_one(client, "all-expirations", restored, "SPY", None)
        self.assertTrue(result["allExpirations"])
        self.assertEqual(result["maxDte"], 730)
        self.assertEqual([row["dte"] for row in result["chainCoverage"]], [0, 30, 120, 365, 730])
        self.assertEqual(result["contractsUsed"], 30)
        self.assertTrue(core._result_matches_gex_dte(restored, "SPY", result))
        self.assertFalse(core._result_matches_gex_dte(restored, "SPY", {"maxDte": 730}))
        state["gex_dte_mode"] = "CUSTOM"
        self.assertFalse(core._result_matches_gex_dte(state, "SPY", result))

    def test_failed_new_window_retains_old_result_timestamp_and_dte_editor_cannot_override_preset(self):
        state = self._state("SIX_EIGHT_WEEKS")
        old = {"maxDte": 60, "updated": "previous-success"}
        client, _ = self._fixture([30, 90, 120], [95, 100, 105])
        expiry = self.today + timedelta(days=120)
        client.chains[(expiry.year, expiry.month, expiry.day)] = RuntimeError("120 DTE chain unavailable")
        with patch.object(core, "_results", return_value={"SPY": old}) as results:
            with self.assertRaisesRegex(core._legacy.ETradeError, "120 DTE chain unavailable"):
                core._refresh_one(client, "mode-failure", state, "SPY", None)
            self.assertIs(results.return_value["SPY"], old)
            self.assertEqual(old["updated"], "previous-success")
        with (patch.object(ui.st, "session_state", {"_gex_state": state}),
              patch.object(core, "_call_api") as api,
              patch.object(core, "_save_state") as save,
              patch.object(ui, "_publish_current_etrade_master_a6") as publish):
            with self.assertRaises(ValueError):
                ui._save_ticker_dte(object(), "mode-editor", "SPY", 60, None)
        api.assert_not_called()
        save.assert_not_called()
        publish.assert_not_called()

    def test_after_close_dte_editor_snaps_to_next_unexpired_broker_date(self):
        state = self._state()
        client, _ = self._fixture([0, 7, 30], [95, 100, 105])
        closed = datetime.now(ZoneInfo("America/New_York")).replace(hour=17, minute=0, second=0, microsecond=0)
        refreshed = {"symbol": "SPY", "maxDte": 7, "updated": "fresh-after-close"}
        with (patch.object(ui.st, "session_state", {"_gex_state": state}),
              patch.object(core, "_gex_market_now", return_value=closed),
              patch.object(core, "_call_api", return_value=client.get_option_expirations("SPY")),
              patch.object(core, "_build_gex", return_value=refreshed) as build,
              patch.object(core, "_results", return_value={}),
              patch.object(ui._proven, "_background_job", return_value=None),
              patch.object(ui._proven, "_sync_background_results"),
              patch.object(ui, "_publish_current_etrade_master_a6") as publish):
            snapped, expiry = ui._save_ticker_dte(object(), "after-close-editor", "SPY", 0, None)
        self.assertEqual(snapped, 7)
        self.assertEqual(expiry, self.today + timedelta(days=7))
        self.assertEqual(build.call_args.args[2], 7)
        publish.assert_called_once()

    def test_settings_mode_save_preserves_recovery_cache_custom_and_blocks_busy_change(self):
        from streamlit.testing.v1 import AppTest

        state = self._state()
        source = f'''
import copy
import streamlit as st
from src import gex_ui_v3_base as base
state = st.session_state.get("_gex_state") or {state!r}
results = st.session_state.setdefault("mode_results", {{"SPY": {{"maxDte": 60}}}})
state = base._render_settings("mode-settings", state, results,
                              dte_mode_busy=st.session_state.get("mode_busy", False))
st.session_state["observed_mode_state"] = copy.deepcopy(state)
'''
        app = AppTest.from_string(source).run()
        self.assertFalse(app.exception)
        mode_box = next(item for item in app.selectbox if item.label == "E*TRADE EXPIRATION COVERAGE")
        self.assertTrue(any("90 DTE" in value for value in mode_box.options))
        mode_box.select("A_FEW_WEEKS")
        next(item for item in app.button if item.label == "SAVE GLOBAL SETTINGS").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state["observed_mode_state"]["gex_dte_mode"], "A_FEW_WEEKS")
        self.assertEqual(app.session_state["observed_mode_state"]["dte_overrides"], {"SPY": 60})
        self.assertEqual(app.session_state["mode_results"], {"SPY": {"maxDte": 60}})
        self.assertTrue(next(item for item in app.selectbox if item.label == "DTE OVERRIDE").disabled)
        self.assertTrue(next(item for item in app.button if item.label == "SAVE TICKER DTE").disabled)
        app.run()
        self.assertEqual(next(item for item in app.selectbox if item.label == "E*TRADE EXPIRATION COVERAGE").value, "A_FEW_WEEKS")
        app.session_state["mode_busy"] = True
        app.run()
        mode_box = next(item for item in app.selectbox if item.label == "E*TRADE EXPIRATION COVERAGE")
        self.assertTrue(mode_box.disabled)
        save_button = next(item for item in app.button if item.label == "SAVE GLOBAL SETTINGS")
        self.assertTrue(save_button.disabled)
        self.assertEqual(app.session_state["observed_mode_state"]["gex_dte_mode"], "A_FEW_WEEKS")
        self.assertTrue(app.info)
        app.session_state["mode_busy"] = False
        app.run()
        next(item for item in app.selectbox if item.label == "E*TRADE EXPIRATION COVERAGE").select("CUSTOM")
        next(item for item in app.button if item.label == "SAVE GLOBAL SETTINGS").click().run()
        self.assertFalse(app.exception)
        restored = app.session_state["observed_mode_state"]
        self.assertEqual(restored["gex_dte_mode"], "CUSTOM")
        self.assertEqual(core._effective_gex_dte(restored, "SPY"), 60)
        app.session_state["_gex_state"] = {
            **restored, "revision": restored["revision"] + 10,
            "gex_dte_mode": "SIX_EIGHT_WEEKS",
        }
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(next(item for item in app.selectbox if item.label == "E*TRADE EXPIRATION COVERAGE").value,
                         "SIX_EIGHT_WEEKS")


class EtradeDteModePublicationTests(unittest.TestCase):
    setUp = EtradePublicationTests.setUp

    def test_cboe_60dte_table_does_not_open_etrade_preset_editor(self):
        from contextlib import nullcontext

        results = {"SPY": {**self.result, "maxDte": 60, "sourceUrl": "fixture://cboe"}}
        for mode, has_editor in (("A_FEW_WEEKS", False), ("CUSTOM", True)):
            state = {**self.state, "gex_dte_mode": mode, "dte_overrides": {"SPY": 60}}
            original = copy.deepcopy(state)
            with (self.subTest(mode=mode),
                  patch.object(ui, "cboe_results", return_value=results),
                  patch.object(ui, "cboe_snapshot", return_value={"results": results, "failures": {}}),
                  patch.object(ui, "_gex_overview_sort_controls", return_value=["SPY"]),
                  patch.object(ui, "_render_gex_exports"),
                  patch.object(ui.st, "query_params", {}),
                  patch.object(ui.st, "html") as render,
                  patch.object(ui.st, "caption"),
                  patch.object(ui.st, "columns", return_value=(nullcontext(), nullcontext())),
                  patch.object(ui.st, "selectbox", return_value="SPY"),
                  patch.object(ui.st, "button", return_value=False),
                  patch.object(ui, "_refresh_cboe_batch") as refresh):
                ui._render_cboe_overview(self.key, state, base._overview_html)
            markup = render.call_args.args[0]
            self.assertRegex(markup, r">60(?:</button>)?</td>")
            self.assertEqual('data-gex-action="dte"' in markup, has_editor)
            self.assertEqual(state, original)
            self.assertEqual(results["SPY"]["maxDte"], 60)
            refresh.assert_not_called()

    def test_old_60dte_snapshots_are_not_reexported_under_a_new_preset(self):
        self.state.update(gex_dte_mode="A_FEW_WEEKS", dte_overrides={"SPY": 60})
        core._results(self.key).clear()
        memory._restore(self.key, {"etrade": {"SPY": {**self.result, "maxDte": 60}}})
        self.assertEqual(core._results(self.key)["SPY"]["maxDte"], 60)
        self.path.write_text("previous-published-window")
        with patch.object(ui.st, "session_state", {"_gex_state": self.state}):
            self.assertFalse(ui._publish_current_etrade_master_a6(self.key, self.state))
        self.publish.assert_not_called()
        self.assertEqual(self.path.read_text(), "previous-published-window")
        self.assertEqual(memory.etrade_publication(self.key)["status"], "ERROR")

    def test_incomplete_master_exports_error_only_for_missing_empty_and_wrong_scope_tickers(self):
        self.state["tickers"] = ["SPY", "QQQ"]
        for other in (None, {}, {**self.result, "symbol": "QQQ", "maxDte": 90}):
            with self.subTest(other=other):
                results = {"SPY": self.result}
                if other is not None:
                    results["QQQ"] = other
                self.path.write_text("previous-complete-txt")
                with patch.object(ui.st, "session_state", {"_gex_state": self.state}):
                    self.assertTrue(ui._publish_etrade_master_a6(self.key, self.state, results))
                self.assertIn("SPOT,100,0", self.path.read_text())
                failed_block = ui._proven._pine_ticker_block(self.path.read_text()[1:-1], "QQQ")
                self.assertIn("ERROR:", failed_block)
                self.assertNotIn("SPOT,", failed_block)
                self.assertNotIn("CALLWALL,", failed_block)
                receipt = memory.etrade_publication(self.key)
                self.assertEqual(receipt["status"], "OK")
                self.assertFalse(receipt.get("refresh_required"))
                self.assertIn("QQQ", receipt["failures"])
                self.assertEqual(set(receipt["qualityAttestation"]), {"SPY"})
                self.assertEqual(ui._receipt_quality_error(receipt), "")

    def test_partial_batch_updates_successes_without_reusing_failed_ticker_levels(self):
        self.state["tickers"] = ["SPY", "QQQ"]
        results = core._results(self.key)
        results["QQQ"] = {**self.result, "symbol": "QQQ"}
        with patch.object(ui.st, "session_state", {"_gex_state": self.state}):
            self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
        complete_payload = self.path.read_text()
        self.publish.reset_mock()
        refreshed = with_etrade_quality({**self.result, "spot": 101.0, "updated": "2026-12-04T12:01:00-05:00"})
        job = {"status": "DONE_WITH_ERRORS", "results": {"SPY": refreshed},
               "failures": {"QQQ": "future expiration unavailable"}}
        with (patch.object(ui, "_ORIGINAL_RUN_BACKGROUND_REFRESH"),
              patch.dict(ui._proven._BACKGROUND_JOBS, {self.key: job}),
              patch.object(ui.st, "session_state", {"_gex_state": self.state})):
            ui._run_background_refresh_with_master_export(self.key, self.state, self.state["tickers"], lambda: None)
            self.assertEqual(results["SPY"]["updated"], refreshed["updated"])
            self.assertNotEqual(self.path.read_text(), complete_payload)
            self.assertIn("SPOT,101,0", self.path.read_text())
            self.assertNotIn("SPOT", ui._proven._pine_ticker_block(self.path.read_text()[1:-1], "QQQ"))
            # SPY succeeding again must not silently erase QQQ's failed read.
            results["SPY"] = {**refreshed, "updated": "2026-12-04T12:02:00-05:00"}
            self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
            self.assertTrue(ui._publish_cached_etrade_payload(self.key, self.state))
            self.assertNotEqual(self.path.read_text(), complete_payload)
            self.assertNotIn("SPOT", ui._proven._pine_ticker_block(self.path.read_text()[1:-1], "QQQ"))
            receipt = memory.etrade_publication(self.key)
            self.assertEqual(set(receipt["failures"]), {"QQQ"})
            self.assertFalse(receipt.get("refresh_required"))
            results["QQQ"] = {**results["QQQ"], "updated": "2026-12-04T12:03:00-05:00"}
            self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
        self.assertEqual(self.publish.call_count, 4)
        payload = self.publish.call_args.args[1]
        self.assertEqual(self.path.read_text(), payload)
        self.assertNotEqual(payload, complete_payload)
        self.assertEqual(payload.count("Ticker: "), 2)
        self.assertNotIn("ERROR:", payload)
        self.assertEqual(receipt["status"], "OK")
        self.assertFalse(receipt.get("refresh_required"))

    def test_always_visible_coverage_picker_coexists_with_settings_and_preserves_recovered_cache(self):
        from streamlit.testing.v1 import AppTest

        observed = []
        cached = copy.deepcopy(core._results(self.key))

        def overview(client, key, touch, state, result_map):
            observed.append(copy.deepcopy(result_map))
            return state

        source = f'from src import gex_ui_v3 as ui\nui.render_gex(None, {self.key!r}, None)'
        with (patch.object(ui, "hydrate_gex_snapshots", return_value=True),
              patch.object(ui, "persist_gex_snapshots"),
              patch.object(core, "_preferences_ready", return_value=True),
              patch.object(base, "_render_overview", side_effect=overview),
              patch.object(ui, "_render_cboe_overview"),
              patch.object(ui, "_render_morningstar_gex")):
            app = AppTest.from_string(source)
            app.session_state["_gex_state"] = copy.deepcopy(self.state)
            app.session_state["_gex_last_subtab"] = "SETTINGS"
            app.run()
            self.assertFalse(app.exception)
            self.assertTrue(any(item.label == "E*TRADE GEX // ASSUMPTIONS & DATA QUALITY"
                                for item in app.expander))
            captions = [item.value for item in app.caption]
            for assumption in gex_quality.ASSUMPTIONS:
                self.assertIn(assumption, captions)
            picker = next(item for item in app.selectbox if item.label == "E*TRADE GEX PRESET // EXPIRATION COVERAGE")
            self.assertEqual(picker.value, "CUSTOM")
            self.assertIn("All available expirations", picker.options)
            self.assertFalse(any("few weeks" in option.lower() or "6–8 weeks" in option for option in picker.options))
            self.assertTrue(any(item.label == "E*TRADE EXPIRATION COVERAGE" for item in app.selectbox))
            picker.select("ALL_EXPIRATIONS").run()
            self.assertFalse(app.exception)
            self.assertEqual(app.session_state["_gex_state"]["gex_dte_mode"], "ALL_EXPIRATIONS")
            self.assertEqual(set(observed[-1]), set(cached))
            self.assertTrue(observed[-1]["SPY"]["_overview_scope_mismatch"])
            self.assertEqual(observed[-1]["SPY"]["maxDte"], cached["SPY"]["maxDte"])
            self.assertEqual(core._results(self.key), cached)
            next(item for item in app.selectbox
                 if item.label == "E*TRADE GEX PRESET // EXPIRATION COVERAGE").select("CUSTOM").run()
            self.assertFalse(app.exception)
            self.assertEqual(observed[-1], cached)
            self.assertEqual(core._results(self.key), cached)
            with patch.object(ui, "_etrade_export_busy", return_value=True):
                app.run()
                self.assertFalse(app.exception)
                self.assertTrue(next(item for item in app.selectbox
                                     if item.label == "E*TRADE GEX PRESET // EXPIRATION COVERAGE").disabled)

    def test_main_renderer_filters_view_without_deleting_recovery_cache_across_hydration(self):
        from streamlit.testing.v1 import AppTest

        self.state.update(gex_dte_mode="A_FEW_WEEKS", tickers=["SPY", "QQQ"])
        results = {"SPY": {**self.result, "maxDte": 60},
                   "QQQ": {**self.result, "symbol": "QQQ", "maxDte": 90}}
        observed = []

        def overview(client, key, touch, state, result_map):
            observed.append(copy.deepcopy(result_map))
            return state

        source = f'from src import gex_ui_v3_base as base\nbase.render_gex(None, {self.key!r}, None)'
        with (patch.object(core, "_load_state", return_value=self.state),
              patch.object(core, "_preferences_ready", return_value=True),
              patch.object(core, "_results", return_value=results),
              patch.object(core, "_sync_browser_state"),
              patch.object(base, "_seed_default_tickers", side_effect=lambda key, state: state),
              patch.object(base, "_render_overview", side_effect=overview),
              patch.object(base, "_render_cboe_overview"),
              patch.object(base, "_render_morningstar_gex"),
              patch.object(base, "_render_settings", side_effect=lambda key, state, values: state),
              patch.object(base, "_render_notes", side_effect=lambda key, state: state)):
            app = AppTest.from_string(source).run()
            self.assertFalse(app.exception)
            self.assertTrue(observed)
            self.assertEqual(set(observed[-1]), {"SPY", "QQQ"})
            self.assertTrue(observed[-1]["SPY"]["_overview_scope_mismatch"])
            self.assertNotIn("_overview_scope_mismatch", observed[-1]["QQQ"])
            self.assertEqual(set(results), {"SPY", "QQQ"})
            self.assertEqual(results["SPY"]["maxDte"], 60)
            self.state.update(gex_dte_mode="CUSTOM", dte_overrides={"SPY": 60, "QQQ": 90})
            app.run()
        self.assertFalse(app.exception)
        self.assertEqual(set(observed[-1]), {"SPY", "QQQ"})
        self.assertEqual(observed[-1]["SPY"]["maxDte"], 60)
        self.assertNotIn("_overview_scope_mismatch", observed[-1]["SPY"])

    def test_compact_txt_records_dte_while_receipt_keeps_mode_and_scope(self):
        for mode, cutoff in core.GEX_DTE_MODES.items():
            self.state["gex_dte_mode"] = mode
            core._results(self.key)["SPY"]["maxDte"] = cutoff
            with (self.subTest(mode=mode),
                  patch.object(ui.st, "session_state", {"_gex_state": self.state})):
                self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
            payload = self.publish.call_args.args[1]
            self.assertEqual(payload, self.path.read_text())
            self.assertNotIn("GEX Mode:", payload)
            self.assertIn(f"DTE Used: {cutoff}", payload)
            self.assertIn(str(cutoff), payload.split("PASTE EVERYTHING BELOW", 1)[0])
            self.assertEqual(memory.etrade_publication(self.key)["dte_scope"], {"SPY": cutoff})
            self.assertEqual(memory.etrade_publication(self.key)["dte_mode"], mode)
            self.assertIn("SPOT,100,0", payload.splitlines())
            self.assertIn("CALLWALL,110,10", payload.splitlines())
            self.assertIn("PUTWALL,90,-10", payload.splitlines())
            self.assertNotIn("ERROR:", payload)

    def test_retry_rejects_previous_scope_without_publishing_or_fetching_chains(self):
        from streamlit.testing.v1 import AppTest

        self.state["gex_dte_mode"] = "A_FEW_WEEKS"
        core._results(self.key)["SPY"]["maxDte"] = 90
        with patch.object(ui.st, "session_state", {"_gex_state": self.state}):
            self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
        receipt = memory.etrade_publication(self.key)
        saved_payload = receipt["payload"]
        self.state["gex_dte_mode"] = "SIX_EIGHT_WEEKS"
        self.publish.reset_mock()
        with (patch.object(ui.st, "session_state", {"_gex_state": self.state}),
              patch.object(core, "_build_gex") as chains):
            self.assertFalse(ui._publish_cached_etrade_payload(self.key, self.state))
        self.publish.assert_not_called()
        chains.assert_not_called()
        self.assertEqual(receipt["payload"], saved_payload)
        self.assertIn(receipt["status"], {"ERROR", "STALE"})
        source = f'from src import gex_ui_v3 as ui\nui._render_etrade_publication_status({self.key!r})'
        app = AppTest.from_string(source)
        app.session_state["_gex_state"] = self.state
        app.run()
        self.assertFalse(app.exception)
        self.assertTrue(app.error)
        self.assertTrue(all(item.disabled for item in app.button
                            if item.key == "gexv3_etrade_retry_publish"))

    def test_same_90dte_scope_still_requires_new_export_when_mode_label_changes(self):
        from streamlit.testing.v1 import AppTest

        self.state.update(gex_dte_mode="CUSTOM", global_dte=90, dte_overrides={"SPY": 90})
        core._results(self.key)["SPY"]["maxDte"] = 90
        with patch.object(ui.st, "session_state", {"_gex_state": self.state}):
            self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
        receipt = memory.etrade_publication(self.key)
        old_payload = receipt["payload"]
        old_exported = receipt["exported_at"]
        old_scope = copy.deepcopy(receipt["dte_scope"])
        self.assertEqual(receipt["dte_mode"], "CUSTOM")
        self.state["gex_dte_mode"] = "A_FEW_WEEKS"
        self.assertEqual(core._gex_dte_scope(self.state), old_scope)
        self.publish.reset_mock()
        with (patch.object(ui.st, "session_state", {"_gex_state": self.state}),
              patch.object(core, "_build_gex") as chains):
            self.assertFalse(ui._publish_cached_etrade_payload(self.key, self.state))
        self.publish.assert_not_called()
        chains.assert_not_called()
        self.assertEqual(receipt["status"], "STALE")
        self.assertEqual(receipt["payload"], old_payload)
        source = f'from src import gex_ui_v3 as ui\nui._render_etrade_publication_status({self.key!r})'
        app = AppTest.from_string(source)
        app.session_state["_gex_state"] = self.state
        app.run()
        self.assertFalse(app.exception)
        self.assertTrue(app.error)
        self.assertFalse(any("SAVED EXPORT // BYTES VERIFIED AT PUBLICATION" in item.value for item in app.caption))
        with patch.object(ui.st, "session_state", {"_gex_state": self.state}):
            self.assertTrue(ui._publish_current_etrade_master_a6(self.key, self.state))
        self.assertEqual(receipt["status"], "OK")
        self.assertEqual(receipt["dte_mode"], "A_FEW_WEEKS")
        self.assertEqual(receipt["dte_scope"], old_scope)
        self.assertNotIn("GEX Mode:", receipt["payload"])
        self.assertEqual(without_exported_line(receipt["payload"]), without_exported_line(old_payload))
        self.assertNotEqual(receipt["exported_at"], old_exported)
        self.publish.assert_called_once()
        app.run()
        self.assertFalse(app.exception)
        self.assertFalse(app.error)
        self.assertTrue(any("SAVED EXPORT // BYTES VERIFIED AT PUBLICATION" in item.value for item in app.caption))


def live_source_smoke() -> None:
    payload, url = gex_cboe._fetch_cboe_chain("SPY")
    options = ((payload.get("data") or {}).get("options") or [])
    spot = gex_cboe._extract_spot(payload)
    if not options:
        raise AssertionError("CBOE SPY response contained no options")
    if spot is None or spot <= 0:
        raise AssertionError("CBOE SPY response contained no usable spot price")
    fingerprint = gex_cboe._snapshot_fingerprint(payload)
    print(f"LIVE CBOE PASS // SPY // {len(options)} OPTIONS // SPOT {spot} // FP {fingerprint[:12].upper()} // {url}")


if __name__ == "__main__":
    if "--live" in sys.argv:
        live_source_smoke()
    else:
        unittest.main()
