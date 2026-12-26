"""Earnings Calendars route and saved browser/server tab-order regression checks."""

import ast
import json
from pathlib import Path
import re
import shutil
import subprocess
from unittest import TestCase


ROOT = Path(__file__).resolve().parents[1]
ROUTE = "EARNINGS CALENDARS"


def _navigation():
    tree = ast.parse((ROOT / "src/tab_bar_v4.py").read_text())
    order = next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "DEFAULT_TAB_ORDER" for target in node.targets)
    )
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_clean_order")
    scope = {"DEFAULT_TAB_ORDER": order}
    exec(compile(ast.Module(body=[function], type_ignores=[]), "<navigation>", "exec", flags=0x1000000), scope)
    return order, scope["_clean_order"]


class EarningsCalendarNavigationTests(TestCase):
    def test_existing_saved_order_inserts_once_beside_pop_and_retains_neighbors(self):
        allowed, clean = _navigation()
        saved = ["GEX", "P.O.P LAB", "HOLDINGS", "R.I.C.", "VERTICAL OPTIONS"]
        migrated = clean(saved)
        self.assertEqual(migrated.index(ROUTE), migrated.index("P.O.P LAB") + 1)
        self.assertEqual([item for item in migrated if item in saved], saved)
        self.assertEqual(migrated.count(ROUTE), 1)
        self.assertEqual(clean(migrated), migrated)
        self.assertEqual(set(migrated), set(allowed))

    def test_explicit_placement_survives_and_legacy_ric_layout_still_discovers_tab(self):
        _, clean = _navigation()
        explicit = [ROUTE, "GEX", "HOLDINGS", "P.O.P LAB", "R.I.C."]
        self.assertEqual(clean(explicit)[:2], ["BRIDGE", ROUTE])
        legacy = clean(["GEX", "R.I.C.", "HOLDINGS"])
        self.assertEqual(legacy.index(ROUTE), legacy.index("P.O.P LAB") + 1)
        self.assertEqual(clean(legacy), legacy)

    def test_browser_and_server_migrations_agree_for_saved_layouts(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is required for the actual browser migration")
        allowed, clean = _navigation()
        html = (ROOT / "src/components/terminal_tabs_v3/index.html").read_text()
        function = re.search(r"    function cleanOrder\(candidate, allowed\) \{.*?\n    \}", html, re.S).group(0)
        layouts = [
            ["GEX", "P.O.P LAB", "HOLDINGS", "R.I.C."],
            [ROUTE, "GEX", "R.I.C.", "HOLDINGS"],
            ["GEX", "VERTICAL OPTIONS", "VERTI PHONE", "HOLDINGS"],
            ["PERFORMANCE", "GEX", "HOLDINGS", "R.I.C."],
        ]
        script = function + "\nconst allowed = " + json.dumps(allowed) + ";\n"
        script += "console.log(JSON.stringify(" + json.dumps(layouts) + ".map(order => cleanOrder(order, allowed))));"
        result = subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(result.stdout), [clean(order) for order in layouts])

    def test_production_route_has_shared_header_and_existing_broker_context(self):
        app = ast.parse((ROOT / "streamlit_app.py").read_text())
        imports = [node for node in app.body if isinstance(node, ast.ImportFrom) and node.module == "src.earnings_calendar_ui"]
        self.assertEqual([[alias.name for alias in node.names] for node in imports], [["render_earnings_calendars"]])
        headers = next(ast.literal_eval(node.value) for node in app.body if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_TERMINAL_PAGE_HEADERS" for t in node.targets))
        self.assertEqual(headers[ROUTE][0], ROUTE)
        calls = [node for node in ast.walk(app) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "render_earnings_calendars"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(ast.unparse(calls[0]), "render_earnings_calendars(_etrade_client(), _touch_etrade_session, vault_key=_trade_access_code_hash())")
        manifest = {}
        exec((ROOT / "src/production_manifest.py").read_text(), manifest)
        self.assertEqual(manifest["FEATURE_ROUTES"]["earnings_calendars"]["owner"], "src/earnings_calendar_ui.py")
