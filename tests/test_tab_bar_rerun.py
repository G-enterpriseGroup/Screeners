"""A changed top tab must not render content with stale component props."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from src import tab_bar_v4 as nav
from tests.test_terminal_tabs_component import TerminalTabsComponentTests


class RerunRequested(Exception):
    pass


class TabBarRerunTest(TestCase):
    def test_ric_migrates_beside_verticals_and_performance_stays_hidden(self):
        saved = ["GEX", "PERFORMANCE", "VERTICAL OPTIONS", "VERTI PHONE", "HOLDINGS"]
        migrated = nav._clean_order(saved)
        self.assertNotIn("PERFORMANCE", migrated)
        self.assertIn("PERFORMANCE", nav.DISABLED_TAB_ROUTES)
        self.assertEqual(migrated.index("R.I.C."), migrated.index("VERTI PHONE") + 1)
        self.assertEqual(nav._clean_active("PERFORMANCE", migrated), "BRIDGE")
        self.assertEqual(nav._clean_order(migrated), migrated)

    def test_explicit_ric_placement_survives_migration(self):
        saved = ["R.I.C.", "GEX", "HOLDINGS", "VERTICAL OPTIONS", "VERTI PHONE"]
        migrated = nav._clean_order(saved)
        self.assertEqual(migrated[:2], ["BRIDGE", "R.I.C."])
        self.assertLess(migrated.index("GEX"), migrated.index("VERTICAL OPTIONS"))

    def test_pop_lab_migrates_beside_ric_and_keeps_explicit_position(self):
        saved = ["GEX", "HOLDINGS", "VERTICAL OPTIONS", "VERTI PHONE", "R.I.C."]
        migrated = nav._clean_order(saved)
        self.assertEqual(migrated.index("P.O.P LAB"), migrated.index("R.I.C.") + 1)
        self.assertEqual(nav._clean_order(migrated), migrated)
        explicitly_placed = nav._clean_order(["P.O.P LAB", *saved])
        self.assertEqual(explicitly_placed[:2], ["BRIDGE", "P.O.P LAB"])

    def test_bridge_leads_default_saved_and_reordered_layouts(self):
        self.assertEqual(nav.DEFAULT_TAB_ORDER[0], "BRIDGE")
        saved = ["GEX", "HOLDINGS", "BRIDGE", "VERTICAL OPTIONS"]
        migrated = nav._clean_order(saved)
        self.assertEqual(migrated[:3], ["BRIDGE", "GEX", "HOLDINGS"])
        self.assertEqual(migrated.count("BRIDGE"), 1)
        self.assertEqual(nav._clean_order(migrated), migrated)

    def test_scanner_route_rejects_old_component_value_until_matching_revision(self):
        session = {"terminal_tab_state": {
            "order": list(nav.DEFAULT_TAB_ORDER), "active": "P.O.P LAB",
        }, "_terminal_requested_tab": "BRIDGE"}
        rendered = []
        response = {"order": list(nav.DEFAULT_TAB_ORDER), "active": "P.O.P LAB", "route_revision": 0}

        def component(**kwargs):
            rendered.append((kwargs["active"], kwargs["route_revision"]))
            return response

        def rerun():
            raise RerunRequested

        fake_st = SimpleNamespace(
            session_state=session, html=lambda _: None,
            container=lambda **_: nullcontext(), rerun=rerun,
        )
        with (patch.object(nav, "st", fake_st),
              patch.object(nav, "_terminal_tabs", component),
              patch.object(nav, "_tab_state_vault", lambda: {})):
            self.assertEqual(nav.render_terminal_tab_bar("synthetic-handoff")[1], "BRIDGE")
            self.assertEqual(rendered[-1], ("BRIDGE", 1))
            self.assertNotIn("_terminal_requested_tab", session)
            self.assertEqual(nav.render_terminal_tab_bar("synthetic-handoff")[1], "BRIDGE")
            response.update(active="HOLDINGS", route_revision=1)
            with self.assertRaises(RerunRequested):
                nav.render_terminal_tab_bar("synthetic-handoff")
            self.assertEqual(session["terminal_tab_state"]["active"], "HOLDINGS")

    def test_repeated_handoffs_get_a_new_revision(self):
        session = {"terminal_tab_state": {
            "order": list(nav.DEFAULT_TAB_ORDER), "active": "VERTI PHONE",
        }, "_terminal_requested_tab": "BRIDGE", "_terminal_navigation_revision": 4}
        fake_st = SimpleNamespace(
            session_state=session, html=lambda _: None,
            container=lambda **_: nullcontext(), rerun=lambda: None,
        )
        with (patch.object(nav, "st", fake_st),
              patch.object(nav, "_terminal_tabs", lambda **kwargs: {"active": "VERTI PHONE", "route_revision": 4}),
              patch.object(nav, "_tab_state_vault", lambda: {})):
            self.assertEqual(nav.render_terminal_tab_bar("synthetic-repeat")[1], "BRIDGE")
            self.assertEqual(session["_terminal_navigation_revision"], 5)

    def test_selection_reruns_before_rendering_new_route(self):
        session = {"terminal_tab_state": {
            "order": list(nav.DEFAULT_TAB_ORDER), "active": "HOLDINGS",
        }}
        rendered = []

        def component(**kwargs):
            rendered.append(kwargs["active"])
            return {"order": kwargs["tabs"], "active": "GEX"}

        def rerun():
            raise RerunRequested

        fake_st = SimpleNamespace(
            session_state=session, html=lambda _: None,
            container=lambda **_: nullcontext(), rerun=rerun,
        )
        with (patch.object(nav, "st", fake_st),
              patch.object(nav, "_terminal_tabs", component),
              patch.object(nav, "_tab_state_vault", lambda: {})):
            with self.assertRaises(RerunRequested):
                nav.render_terminal_tab_bar("synthetic-vault")
            self.assertEqual(rendered, ["HOLDINGS"])
            self.assertEqual(session["terminal_tab_state"]["active"], "GEX")

            self.assertEqual(nav.render_terminal_tab_bar("synthetic-vault")[1], "GEX")
            self.assertEqual(rendered, ["HOLDINGS", "GEX"])
