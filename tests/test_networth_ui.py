"""Offline Networth UI, durable link recovery and saved-tab migration checks."""

from copy import deepcopy
from datetime import date, datetime, time, timezone
from pathlib import Path
from contextlib import contextmanager, redirect_stdout, redirect_stderr
from html.parser import HTMLParser
from io import StringIO
import re
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from src import networth_ui
from src.networth import PlaidConfig
from src.networth_store import NetworthError
from src.networth_ui import _complete_link, _start_link
from src.tab_bar_v4 import _clean_order
from scripts.sync_networth import main as worker_main


ROOT = Path(__file__).resolve().parents[1]


class Store:
    scope = "test-scope"

    def __init__(self):
        self.state = {"version": 1, "items": {}, "accounts": {}, "preferences": {}, "pending_links": {}}
        self.days = {}
        self.fail_next_save = False

    def read_state(self):
        return deepcopy(self.state)

    def update_state(self, callback):
        value = deepcopy(self.state)
        replacement = callback(value)
        if self.fail_next_save:
            self.fail_next_save = False
            raise NetworthError("Storage unavailable")
        self.state = replacement if replacement is not None else value
        return deepcopy(self.state)

    def read_day(self, day):
        return self.days.get(day)


class Plaid:
    config = PlaidConfig("FAKE_ID", "FAKE_SECRET")

    def __init__(self):
        self.calls = []
        self.fail_second = True

    def create_link(self, user_id, access_token=None, products=None):
        self.calls.append(("create", user_id, access_token, products))
        return {"link_token": "FAKE_LINK", "hosted_link_url": "https://secure.plaid.com/link/test",
                "expiration": "2099-01-01T00:00:00Z"}

    def link_results(self, token):
        return {"public_tokens": ["one", "two"], "completed": True, "items": []}

    def exchange(self, token):
        self.calls.append(("exchange", token))
        if token == "two" and self.fail_second:
            self.fail_second = False
            raise NetworthError("PLAID_CONNECTION_FAILED")
        return {"item_id": "item-" + token, "access_token": "PRIVATE-" + token}


class NetworthUITests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.plaid = Plaid()
        self.session = {}

    def test_no_configuration_has_clear_setup_without_exceptions(self):
        app = AppTest.from_string("from src.networth_ui import render_networth\nrender_networth()")
        with patch("src.networth_ui.PlaidConfig.from_runtime", return_value=None), patch(
            "src.networth_ui.StoreConfig.from_runtime", return_value=None
        ):
            app.run()
        self.assertFalse(app.exception)
        self.assertTrue(any("production credentials" in message.value for message in app.info))
        self.assertFalse(app.button)

    def test_link_persists_before_open_and_uses_selected_product(self):
        _start_link(self.store, self.plaid, products=("investments",))
        self.assertEqual(self.plaid.calls[0][-1], ("investments",))
        self.assertEqual(len(self.store.state["pending_links"]), 1)
        self.assertEqual(self.store.state["plaid_environment"], "production")

    def test_multi_item_partial_exchange_resumes_without_reusing_public_token(self):
        self.store.state["pending_links"]["link"] = {"link_token": "FAKE_LINK", "item_id": ""}
        pending = self.store.read_state()["pending_links"]["link"]
        with patch("src.networth_ui.st.session_state", self.session), patch("src.networth_ui.sync_networth"):
            with self.assertRaisesRegex(NetworthError, "PLAID_CONNECTION_FAILED"):
                _complete_link(self.store, self.plaid, "link", pending)
            self.assertIn("link", self.store.state["pending_links"])
            self.assertEqual(self.store.state["pending_links"]["link"]["processed_tokens"], ["one"])
            self.assertTrue(_complete_link(self.store, self.plaid, "link", pending))
        self.assertEqual(self.plaid.calls.count(("exchange", "one")), 1)
        self.assertEqual(set(self.store.state["items"]), {"item-one", "item-two"})
        self.assertFalse(self.store.state["pending_links"])

    def test_reconnect_uses_existing_access_token_without_replacing_accounts(self):
        self.store.state["items"]["bank"] = {"access_token": "PRIVATE_EXISTING", "label": "Synthetic Bank"}
        self.store.state["accounts"]["a"] = {"item_id": "bank", "current": 1200}
        self.store.state["preferences"]["a"] = {"nickname": "Saved nickname", "classification": "Asset"}
        before = self.store.read_state()
        _start_link(self.store, self.plaid, "bank")
        self.assertEqual(self.plaid.calls, [("create", self.store.scope, "PRIVATE_EXISTING", None)])
        for key in ("items", "accounts", "preferences"):
            self.assertEqual(self.store.state[key], before[key])
        self.assertEqual(next(iter(self.store.state["pending_links"].values()))["item_id"], "bank")

    def test_missing_reconnect_token_cannot_create_a_new_item(self):
        for item in (None, {}):
            if item is not None:
                self.store.state["items"]["bank"] = item
            with self.assertRaisesRegex(NetworthError, "no longer linked"):
                _start_link(self.store, self.plaid, "bank")
        self.assertFalse(self.plaid.calls)
        self.assertFalse(self.store.state["pending_links"])

    def test_reconnect_cannot_save_after_the_item_is_disconnected(self):
        self.store.state["items"]["bank"] = {"access_token": "PRIVATE_EXISTING"}
        create = self.plaid.create_link

        def disconnect(*args, **kwargs):
            self.store.state["items"].pop("bank")
            return create(*args, **kwargs)

        with patch.object(self.plaid, "create_link", side_effect=disconnect):
            with self.assertRaisesRegex(NetworthError, "changed during reconnect"):
                _start_link(self.store, self.plaid, "bank")
        self.assertFalse(self.store.state["pending_links"])

    def test_update_mode_preserves_item_and_only_clears_error_after_successful_balance_sync(self):
        from tests.test_networth import MemoryStore, account

        for reply in ({"accounts": [account("a", 1300)]}, NetworthError("PLAID_ITEM_LOGIN_REQUIRED")):
            with self.subTest(success=isinstance(reply, dict)):
                store = MemoryStore({
                    "items": {"bank": {"access_token": "PRIVATE_EXISTING", "label": "Synthetic Bank",
                                       "error": "PLAID_ITEM_LOGIN_REQUIRED", "linked_at": "2026-11-01T00:00:00Z"}},
                    "accounts": {"a": {"account_id": "a", "item_id": "bank", "current": 1200,
                                       "type": "depository", "currency": "USD"}},
                    "preferences": {"a": {"nickname": "Saved nickname", "classification": "Asset"}},
                    "last_errors": {"bank": "PLAID_ITEM_LOGIN_REQUIRED"},
                    "pending_links": {"link": {"link_token": "PRIVATE_LINK", "item_id": "bank"}},
                })
                pending = deepcopy(store.state["pending_links"]["link"])
                before_item = deepcopy(store.state["items"]["bank"])
                before_preferences = deepcopy(store.state["preferences"])

                def balances(token, now=None):
                    self.assertEqual(token, "PRIVATE_EXISTING")
                    self.assertEqual(store.state["items"]["bank"]["error"], "PLAID_ITEM_LOGIN_REQUIRED")
                    if isinstance(reply, Exception):
                        raise reply
                    return reply

                with patch("src.networth_ui.st.session_state", {}), patch.object(
                    self.plaid, "link_results", return_value={"completed": True, "public_tokens": ["update-token"]}
                ), patch.object(self.plaid, "exchange") as exchange, patch.object(
                    self.plaid, "balances", side_effect=balances, create=True
                ) as read:
                    self.assertTrue(_complete_link(store, self.plaid, "link", pending))
                    exchange.assert_not_called()
                    read.assert_called_once()
                self.assertEqual(set(store.state["items"]), {"bank"})
                for field in ("access_token", "label", "linked_at"):
                    self.assertEqual(store.state["items"]["bank"][field], before_item[field])
                self.assertEqual(store.state["preferences"], before_preferences)
                self.assertFalse(store.state["pending_links"])
                self.assertEqual(store.state["accounts"]["a"]["current"], 1300 if isinstance(reply, dict) else 1200)
                self.assertEqual(bool(store.state["last_errors"]), not isinstance(reply, dict))
                self.assertEqual(bool(store.state["items"]["bank"]["error"]), not isinstance(reply, dict))

    def test_other_browser_cannot_exchange_claimed_link(self):
        self.store.state["pending_links"]["link"] = {
            "link_token": "FAKE_LINK", "processing_owner": "another-browser",
            "processing_until": "2099-01-01T00:00:00+00:00",
        }
        with patch("src.networth_ui.st.session_state", self.session):
            self.assertFalse(_complete_link(self.store, self.plaid, "link", self.store.state["pending_links"]["link"]))
        self.assertFalse(self.plaid.calls)

    def test_configured_ui_and_equity_edit_persist_across_reruns(self):
        self.store.state["items"]["i"] = {"label": "Test bank", "access_token": "PRIVATE"}
        self.store.state["accounts"]["a"] = {
            "account_id": "a", "item_id": "i", "name": "Checking", "mask": "5474",
            "type": "depository", "subtype": "checking", "current": 1500,
            "currency": "USD", "as_of": "2026-11-03T15:00:00Z",
        }
        app = AppTest.from_string("from src.networth_ui import render_networth\nrender_networth()")
        with patch("src.networth_ui.PlaidConfig.from_runtime", return_value=self.plaid.config), patch(
            "src.networth_ui.StoreConfig.from_runtime", return_value=object()
        ), patch("src.networth_ui.GitHubNetworthStore", return_value=self.store):
            app.run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertFalse(app.dataframe)
            self.assertEqual(app.multiselect[0].value, ["a"])
            app.selectbox(key="networth_apply_classification").select("Equity")
            next(button for button in app.button if button.label == "SAVE CLASSIFICATIONS").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertEqual(self.store.state["preferences"]["a"]["classification"], "Equity")
            app.run()
            self.assertFalse(app.exception)
            self.assertEqual(self.store.state["preferences"]["a"]["classification"], "Equity")
            app.multiselect[0].set_value([]).run()
            self.assertEqual(self.store.state["selected_accounts"], [])
            restored = AppTest.from_string("from src.networth_ui import render_networth\nrender_networth()")
            restored.run()
            self.assertFalse(restored.exception)
            self.assertEqual(restored.multiselect[0].value, [])

    def test_nickname_save_reopen_and_clear_preserve_classification_and_saved_history(self):
        self.store.state["items"]["i"] = {"label": "Synthetic Bank", "access_token": "PRIVATE"}
        self.store.state["accounts"]["a"] = {
            **statement_account("a", "Synthetic Checking", 1200, "Asset", mask="5474"),
            "item_id": "i", "type": "depository", "subtype": "checking",
            "as_of": "2026-11-03T15:00:00Z",
        }
        self.store.state["preferences"]["a"] = {"classification": "Equity", "custom": "preserved"}
        self.store.days["2026-11-03"] = {"captures": {"first": {
            "captured_at": "2026-11-03T15:00:00Z", "complete": True,
            "accounts": [deepcopy(self.store.state["accounts"]["a"])],
        }}}
        before_history = deepcopy(self.store.days)
        app = AppTest.from_string("from src.networth_ui import render_networth\nrender_networth()")
        with patch("src.networth_ui.PlaidConfig.from_runtime", return_value=self.plaid.config), patch(
            "src.networth_ui.StoreConfig.from_runtime", return_value=object()
        ), patch("src.networth_ui.GitHubNetworthStore", return_value=self.store), patch(
            "src.networth_ui.sync_networth"
        ) as sync:
            app.run()
            self.assertFalse(app.exception)
            app.text_input(key="networth_nickname_a").input("Household Cash")
            next(button for button in app.button if button.label == "SAVE NICKNAME").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertEqual(self.store.state["preferences"]["a"]["nickname"], "Household Cash")
            self.assertEqual(self.store.state["preferences"]["a"]["classification"], "Equity")
            self.assertEqual(self.store.state["preferences"]["a"]["custom"], "preserved")
            restored = AppTest.from_string("from src.networth_ui import render_networth\nrender_networth()")
            restored.run()
            self.assertFalse(restored.exception)
            self.assertEqual(restored.text_input(key="networth_nickname_a").value, "Household Cash")
            self.assertTrue(any(expander.label == "Account nicknames & connections" for expander in restored.expander))
            restored.text_input(key="networth_nickname_a").input("")
            next(button for button in restored.button if button.label == "SAVE NICKNAME").click().run()
            self.assertFalse(restored.exception)
            self.assertNotIn("nickname", self.store.state["preferences"]["a"])
            self.assertEqual(self.store.state["preferences"]["a"]["classification"], "Equity")
            sync.assert_not_called()
        self.assertEqual(self.store.days, before_history)

    def test_multiple_selected_accounts_each_have_an_independent_nickname_editor(self):
        self.store.state["items"]["i"] = {"label": "Synthetic Bank", "access_token": "PRIVATE"}
        self.store.state["accounts"] = {
            "a": {**statement_account("a", "Checking", 1200, "Asset", mask="5474"), "item_id": "i"},
            "b": {**statement_account("b", "Card", 100, "Liability", mask="7777"), "item_id": "i"},
        }
        self.store.state["selected_accounts"] = ["a", "b"]
        self.store.state["preferences"] = {
            "a": {"classification": "Asset", "nickname": "Saved Cash"},
            "b": {"classification": "Liability", "custom": "preserved"},
        }
        before_accounts = deepcopy(self.store.state["accounts"])
        app = AppTest.from_string("from src.networth_ui import render_networth\nrender_networth()")
        with patch("src.networth_ui.PlaidConfig.from_runtime", return_value=self.plaid.config), patch(
            "src.networth_ui.StoreConfig.from_runtime", return_value=object()
        ), patch("src.networth_ui.GitHubNetworthStore", return_value=self.store), patch(
            "src.networth_ui.sync_networth"
        ) as sync:
            app.run()
            self.assertFalse(app.exception)
            self.assertEqual(app.text_input(key="networth_nickname_a").value, "Saved Cash")
            self.assertIn("7777", app.text_input(key="networth_nickname_b").label)
            app.text_input(key="networth_nickname_b").input("Household Card")
            app.button(key="FormSubmitter:networth_nickname_form_b-SAVE NICKNAME").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertEqual(self.store.state["preferences"]["a"], {"classification": "Asset", "nickname": "Saved Cash"})
            self.assertEqual(self.store.state["preferences"]["b"], {
                "classification": "Liability", "custom": "preserved", "nickname": "Household Card"})
            restored = AppTest.from_string("from src.networth_ui import render_networth\nrender_networth()")
            restored.run()
            self.assertFalse(restored.exception)
            self.assertEqual(restored.multiselect[0].value, ["a", "b"])
            self.assertEqual(restored.text_input(key="networth_nickname_b").value, "Household Card")
            sync.assert_not_called()
        self.assertEqual(self.store.state["accounts"], before_accounts)
        self.assertEqual(self.plaid.calls, [])

    def test_legacy_string_preferences_render_and_edit_only_the_selected_account(self):
        self.store.state["items"]["i"] = {"label": "Synthetic Bank", "access_token": "PRIVATE"}
        self.store.state["accounts"] = {
            "a": {**statement_account("a", "Synthetic Checking", 1200, "Asset", mask="5474"),
                  "item_id": "i", "type": "depository", "subtype": "checking"},
            "b": {**statement_account("b", "Synthetic Card", 100, "Liability", mask="7777"),
                  "item_id": "i", "type": "credit", "subtype": "credit card"},
        }
        self.store.state["preferences"] = {"a": "Equity", "b": "Liability"}
        app = AppTest.from_string("from src.networth_ui import render_networth\nrender_networth()")
        with patch("src.networth_ui.PlaidConfig.from_runtime", return_value=self.plaid.config), patch(
            "src.networth_ui.StoreConfig.from_runtime", return_value=object()
        ), patch("src.networth_ui.GitHubNetworthStore", return_value=self.store):
            app.run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertEqual(app.text_input(key="networth_nickname_a").value, "")
            app.text_input(key="networth_nickname_a").input("Household Cash")
            next(button for button in app.button if button.label == "SAVE NICKNAME").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertEqual(self.store.state["preferences"]["a"], {"classification": "Equity", "nickname": "Household Cash"})
            self.assertEqual(self.store.state["preferences"]["b"], "Liability")
            app.multiselect[0].set_value(["b"]).run()
            self.assertFalse(app.error)
            app.selectbox(key="networth_apply_classification").select("Asset")
            next(button for button in app.button if button.label == "SAVE CLASSIFICATIONS").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertEqual(self.store.state["preferences"]["b"], {"classification": "Asset"})
            self.assertEqual(self.store.state["preferences"]["a"], {"classification": "Equity", "nickname": "Household Cash"})

    def test_saved_tab_order_migration_preserves_explicit_order(self):
        self.assertEqual(_clean_order(["HOLDINGS", "PERFORMANCE"])[:3], ["BRIDGE", "HOLDINGS", "NETWORTH"])
        self.assertEqual(_clean_order(["NETWORTH", "GEX", "HOLDINGS"])[:4], ["BRIDGE", "NETWORTH", "GEX", "HOLDINGS"])

    @unittest.skipUnless(shutil.which("node") or Path("/opt/homebrew/bin/node").exists(), "Node required")
    def test_browser_saved_tab_order_migration(self):
        source = (ROOT / "src/components/terminal_tabs_v3/index.html").read_text()
        function = source[source.index("function cleanOrder("):source.index("function persist()")]
        program = function + '''
const allowed = ["HOLDINGS","NETWORTH","PERFORMANCE","ACQUISITION","GEX"];
const migrated = cleanOrder(["HOLDINGS","GEX","PERFORMANCE"], allowed);
if (migrated.join() !== "HOLDINGS,NETWORTH,GEX,PERFORMANCE,ACQUISITION") throw Error(migrated);
const explicit = cleanOrder(["GEX","NETWORTH","HOLDINGS"], allowed);
if (explicit.slice(0,3).join() !== "GEX,NETWORTH,HOLDINGS") throw Error(explicit);
'''
        subprocess.run([shutil.which("node") or "/opt/homebrew/bin/node"], input=program, text=True, check=True, capture_output=True)


def statement_account(account_id, name, amount, classification, currency="USD", mask=""):
    return {"account_id": account_id, "name": name, "current": amount,
            "classification": classification, "currency": currency, "mask": mask}


class NetworthStatementTests(unittest.TestCase):
    def setUp(self):
        self.accounts = [
            statement_account("cash", "Synthetic Checking", 1200, "Asset", mask="5474"),
            statement_account("broker", "Synthetic Brokerage", 800, "Asset"),
            statement_account("card", "Synthetic Card", 500, "Liability"),
            statement_account("credit", "Synthetic Credit", -25, "Liability"),
        ]

    @staticmethod
    def row(rows, label):
        return next(row for row in rows if row["label"] == label)

    def test_nickname_is_trimmed_and_blank_uses_original_name_and_mask(self):
        account = self.accounts[0]
        preferences = {"cash": {"nickname": "  Household Cash  "}}
        self.assertEqual(networth_ui._account_label(account, preferences), "Household Cash")
        preferences["cash"]["nickname"] = "   "
        fallback = networth_ui._account_label(account, preferences)
        self.assertIn("Synthetic Checking", fallback)
        self.assertIn("5474", fallback)
        self.assertEqual(account["name"], "Synthetic Checking")

    def test_legacy_string_preferences_keep_bank_labels_and_classification_math(self):
        account = statement_account("legacy", "Synthetic Legacy", 200, "Asset", mask="7777")
        for classification in ("Equity", "Liability"):
            with self.subTest(classification=classification):
                preferences = {"legacy": classification}
                state = {"accounts": {"legacy": account}, "preferences": preferences}
                rows = networth_ui._statement_rows(networth_ui.account_rows(state), preferences, "USD")
                detail = next(row for row in rows if row.get("account_id") == "legacy")
                self.assertEqual(detail["label"], "Synthetic Legacy • 7777")
                self.assertEqual(detail["classification"], classification)
                self.assertEqual(detail["amount"], -200 if classification == "Liability" else 200)
                self.assertEqual(self.row(rows, "Total Assets:")["amount"], 0)

    def test_statement_balances_negative_liability_rows_and_asset_percentages(self):
        rows = networth_ui._statement_rows(self.accounts, {"cash": {"nickname": "Household Cash"}}, "USD")
        self.assertEqual(self.row(rows, "Assets:")["kind"], "section")
        self.assertEqual(self.row(rows, "Liabilities:")["kind"], "section")
        cash = next(row for row in rows if row.get("account_id") == "cash")
        card = next(row for row in rows if row.get("account_id") == "card")
        credit = next(row for row in rows if row.get("account_id") == "credit")
        self.assertEqual(cash["label"], "Household Cash")
        self.assertEqual((cash["amount"], cash["share"]), (1200, 60))
        self.assertEqual((card["amount"], card["share"]), (-500, -25))
        self.assertEqual((credit["amount"], credit["share"]), (25, 1.25))
        self.assertEqual(self.row(rows, "Total Assets:")["amount"], 2000)
        self.assertEqual(self.row(rows, "Total Liabilities:")["amount"], 475)
        self.assertEqual(self.row(rows, "Equity:")["amount"], 1525)
        grand_total = self.row(rows, "Total Liabilities & Equity:")
        self.assertEqual(grand_total["amount"], 2000)
        self.assertEqual(grand_total["share"], 100)
        self.assertEqual(grand_total["kind"], "grand_total")

    def test_explicit_equity_is_reconciled_without_double_counting_assets(self):
        accounts = self.accounts + [statement_account("owner", "Synthetic Capital", 1000, "Equity")]
        rows = networth_ui._statement_rows(accounts, {"owner": {"nickname": "Owner Capital"}}, "USD")
        explicit = next(row for row in rows if row.get("account_id") == "owner")
        self.assertEqual(explicit["label"], "Owner Capital")
        self.assertEqual(explicit["amount"], 1000)
        self.assertEqual(self.row(rows, "Equity:")["kind"], "section")
        self.assertEqual(self.row(rows, "Unallocated equity")["amount"], 525)
        self.assertEqual(self.row(rows, "Total Equity:")["amount"], 1525)
        self.assertEqual(self.row(rows, "Total Liabilities & Equity:")["amount"], 2000)
        self.assertEqual(self.row(rows, "Total Assets:")["amount"], 2000)

    def test_currency_isolation_and_excluded_unclassified_accounts_are_not_summed(self):
        accounts = self.accounts + [
            statement_account("foreign", "Synthetic Foreign", 9000, "Asset", "CAD"),
            statement_account("omitted", "Synthetic Excluded", 5000, "Excluded"),
            statement_account("unknown", "Synthetic Unclassified", 6000, "Unclassified"),
            statement_account("no-currency", "Synthetic Unknown Currency", 7000, "Asset", "UNKNOWN"),
        ]
        rows = networth_ui._statement_rows(accounts, {}, "USD")
        shown = {row.get("account_id") for row in rows if row.get("account_id")}
        self.assertEqual(shown, {"cash", "broker", "card", "credit"})
        self.assertEqual(self.row(rows, "Total Assets:")["amount"], 2000)
        foreign = networth_ui._statement_rows(accounts, {}, "CAD")
        self.assertEqual(self.row(foreign, "Total Assets:")["amount"], 9000)

    def test_zero_asset_denominator_leaves_percentages_unavailable(self):
        rows = networth_ui._statement_rows([
            statement_account("cash", "Synthetic Zero Cash", 0, "Asset"),
            statement_account("card", "Synthetic Card", 50, "Liability"),
        ], {}, "USD")
        self.assertEqual(self.row(rows, "Total Assets:")["amount"], 0)
        self.assertEqual(self.row(rows, "Equity:")["amount"], -50)
        self.assertTrue(all(row["share"] is None for row in rows))

    def test_missing_asset_amount_propagates_to_totals_equity_and_percentages(self):
        accounts = deepcopy(self.accounts)
        accounts[0]["current"] = None
        rows = networth_ui._statement_rows(accounts, {}, "USD")
        cash = next(row for row in rows if row.get("account_id") == "cash")
        self.assertIsNone(cash["amount"])
        self.assertIsNone(self.row(rows, "Total Assets:")["amount"])
        self.assertIsNone(self.row(rows, "Equity:")["amount"])
        self.assertIsNone(self.row(rows, "Total Liabilities & Equity:")["amount"])
        self.assertEqual(self.row(rows, "Total Liabilities:")["amount"], 475)
        self.assertTrue(all(row["share"] is None for row in rows))

    def test_missing_liability_preserves_known_assets_but_makes_equity_unavailable(self):
        accounts = deepcopy(self.accounts)
        accounts[2]["current"] = None
        rows = networth_ui._statement_rows(accounts, {}, "USD")
        self.assertEqual(self.row(rows, "Total Assets:")["amount"], 2000)
        self.assertIsNone(self.row(rows, "Total Liabilities:")["amount"])
        self.assertIsNone(self.row(rows, "Equity:")["amount"])
        self.assertIsNone(self.row(rows, "Total Liabilities & Equity:")["amount"])

    def test_missing_equity_allocation_does_not_erase_known_residual_equity(self):
        accounts = self.accounts + [statement_account("owner", "Synthetic Unknown Capital", None, "Equity")]
        rows = networth_ui._statement_rows(accounts, {}, "USD")
        self.assertIsNone(next(row for row in rows if row.get("account_id") == "owner")["amount"])
        self.assertIsNone(self.row(rows, "Unallocated equity")["amount"])
        self.assertEqual(self.row(rows, "Total Equity:")["amount"], 1525)
        self.assertEqual(self.row(rows, "Total Liabilities & Equity:")["amount"], 2000)

    def test_nonfinite_nonnumeric_and_unknown_currency_are_never_printed_as_money(self):
        for current in (float("nan"), float("inf"), "not-a-balance", True):
            with self.subTest(current=current):
                accounts = [statement_account("invalid", "Synthetic Invalid", current, "Asset")]
                rows = networth_ui._statement_rows(accounts, {}, "USD")
                self.assertIsNone(next(row for row in rows if row.get("account_id") == "invalid")["amount"])
                self.assertIsNone(self.row(rows, "Total Assets:")["amount"])
        unknown = networth_ui._statement_rows([
            statement_account("unknown", "Synthetic Unknown", 900, "Asset", "UNKNOWN")], {}, "UNKNOWN")
        self.assertIsNone(next(row for row in unknown if row.get("account_id") == "unknown")["amount"])
        self.assertIsNone(self.row(unknown, "Total Assets:")["amount"])

    def test_statement_never_mutates_source_history_or_preferences(self):
        preferences = {"cash": {"nickname": "Household Cash", "classification": "Equity"}}
        before_accounts, before_preferences = deepcopy(self.accounts), deepcopy(preferences)
        rows = networth_ui._statement_rows(self.accounts, preferences, "USD")
        self.assertEqual(self.accounts, before_accounts)
        self.assertEqual(preferences, before_preferences)
        self.assertEqual(self.row(rows, "Total Assets:")["amount"], 2000)
        cash = next(row for row in rows if row.get("account_id") == "cash")
        self.assertEqual(cash["classification"], "Asset")

    def test_statement_html_escapes_nicknames_and_has_three_columns(self):
        nickname = '<script>alert("synthetic")</script> & Household'
        rows = networth_ui._statement_rows(self.accounts, {"cash": {"nickname": nickname}}, "USD")
        markup = networth_ui._statement_html(rows, "USD")
        self.assertNotIn("<script>", markup)
        self.assertIn("&lt;script&gt;", markup)
        self.assertIn("&amp; Household", markup)
        self.assertIn("Account", markup)
        self.assertIn("Balance", markup)
        self.assertIn("% of Assets", markup)
        self.assertNotIn(".stApp", markup)

        class HeaderParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.in_head = False
                self.columns = 0

            def handle_starttag(self, tag, attributes):
                if tag == "thead":
                    self.in_head = True
                if tag == "th" and self.in_head:
                    self.columns += 1

            def handle_endtag(self, tag):
                if tag == "thead":
                    self.in_head = False

        parsed = HeaderParser()
        parsed.feed(markup)
        self.assertEqual(parsed.columns, 3)
        style = markup.split("<style>", 1)[1].split("</style>", 1)[0]
        for selector in re.findall(r"([^{}]+)\{", style):
            if not selector.strip().startswith("@"):
                self.assertTrue(all(".networth-statement" in part for part in selector.split(",")), selector)


class NetworthAccountDetailsTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.state["accounts"] = {"cash": statement_account("cash", "Synthetic Checking", 25, "Asset"),
                                         "card": statement_account("card", "Synthetic Card", 10, "Liability")}
        self.store.state["preferences"] = {
            "cash": {"classification": "Asset", "nickname": "Old Name", "custom": "preserved"},
            "card": {"classification": "Liability", "nickname": "Card Name"},
        }

    def test_save_account_details_preserves_other_preferences_and_current_balances(self):
        before_accounts = deepcopy(self.store.state["accounts"])
        networth_ui._save_account_details(self.store, "cash", "  Household Cash  ", "Equity")
        self.assertEqual(self.store.state["preferences"]["cash"], {
            "classification": "Equity", "nickname": "Household Cash", "custom": "preserved"})
        self.assertEqual(self.store.state["preferences"]["card"]["nickname"], "Card Name")
        self.assertEqual(self.store.state["accounts"], before_accounts)

    def test_nickname_only_save_preserves_latest_classification(self):
        self.store.state["preferences"]["cash"]["classification"] = "Equity"
        networth_ui._save_account_details(self.store, "cash", "Household Cash")
        self.assertEqual(self.store.state["preferences"]["cash"]["classification"], "Equity")
        self.assertEqual(self.store.state["preferences"]["cash"]["nickname"], "Household Cash")

    def test_legacy_string_nickname_save_preserves_class_and_normalizes_only_edited_account(self):
        self.store.state["preferences"] = {"cash": "Equity", "card": "Liability"}
        networth_ui._save_account_details(self.store, "cash", "Household Cash")
        self.assertEqual(self.store.state["preferences"]["cash"], {"classification": "Equity", "nickname": "Household Cash"})
        self.assertEqual(self.store.state["preferences"]["card"], "Liability")
        networth_ui._save_account_details(self.store, "cash", "", "Asset")
        self.assertEqual(self.store.state["preferences"]["cash"], {"classification": "Asset"})
        self.assertEqual(self.store.state["preferences"]["card"], "Liability")

    def test_blank_nickname_removes_override_and_restores_original_label(self):
        networth_ui._save_account_details(self.store, "cash", "  ", "Asset")
        self.assertNotIn("nickname", self.store.state["preferences"]["cash"])
        label = networth_ui._account_label(self.store.state["accounts"]["cash"], self.store.state["preferences"])
        self.assertIn("Synthetic Checking", label)
        self.assertEqual(self.store.state["preferences"]["cash"]["custom"], "preserved")

    def test_nickname_length_classification_and_account_are_validated_before_saving(self):
        before = self.store.read_state()
        for account_id, nickname, classification in (("cash", "x" * 61, "Asset"),
                ("cash", "Name", "Invalid"), ("absent", "Name", "Asset")):
            with self.subTest(account_id=account_id, classification=classification), self.assertRaises(NetworthError):
                networth_ui._save_account_details(self.store, account_id, nickname, classification)
            self.assertEqual(self.store.state, before)
        networth_ui._save_account_details(self.store, "cash", " " + "x" * 60 + " ", "Asset")
        self.assertEqual(self.store.state["preferences"]["cash"]["nickname"], "x" * 60)

    def test_cas_retry_preserves_concurrent_account_preferences(self):
        store = self.store

        def retry(callback):
            callback(deepcopy(store.state))
            store.state["preferences"]["cash"]["new_field"] = "concurrent"
            store.state["preferences"]["card"]["nickname"] = "Concurrent Card"
            latest = deepcopy(store.state)
            result = callback(latest)
            store.state = latest if result is None else result
            return deepcopy(store.state)

        with patch.object(store, "update_state", side_effect=retry):
            networth_ui._save_account_details(store, "cash", "Household Cash", "Asset")
        self.assertEqual(store.state["preferences"]["cash"]["new_field"], "concurrent")
        self.assertEqual(store.state["preferences"]["card"]["nickname"], "Concurrent Card")
        self.assertEqual(store.state["preferences"]["cash"]["nickname"], "Household Cash")

    def test_verified_native_nickname_save_refreshes_readonly_cache(self):
        self.store.state["items"]["bank"] = {"access_token": "PRIVATE_ACCESS_TOKEN"}
        cache_key = ("Synthetic/Portfolio", "networth-data", self.store.scope, "production")
        session = {"_networth_verified_balances": {cache_key: networth_ui._readonly_snapshot(self.store.state)}}
        with patch("src.networth_ui.st.session_state", session):
            networth_ui._save_account_details(self.store, "cash", "New Household Name", cache_key=cache_key)
        cached = session["_networth_verified_balances"][cache_key]
        self.assertEqual(cached["preferences"]["cash"], {
            "nickname": "New Household Name", "classification": "Asset"})
        self.assertEqual(cached, networth_ui._readonly_snapshot(self.store.state))
        self.assertNotIn("PRIVATE_ACCESS_TOKEN", repr(cached))


class NetworthBalanceStatusTests(unittest.TestCase):
    def setUp(self):
        self.accounts = [
            statement_account("cash", "Synthetic Cash", 100, "Asset"),
            statement_account("card", "Synthetic Card", 20, "Liability"),
            statement_account("capital", "Synthetic Capital", 80, "Equity"),
        ]

    def test_independent_equity_reconciles_but_generated_remainder_cannot_hide_gap(self):
        before = deepcopy(self.accounts)
        status = networth_ui._balance_status(self.accounts, "USD")
        self.assertEqual(status, {"state": "balanced", "gap": 0, "stale": False})
        self.accounts[2]["current"] = 75
        status = networth_ui._balance_status(self.accounts, "USD")
        self.assertEqual(status, {"state": "unbalanced", "gap": 5, "stale": False})
        statement = networth_ui._statement_rows(self.accounts, {}, "USD")
        self.assertEqual(next(row["amount"] for row in statement if row["label"] == "Unallocated equity"), 5)
        self.assertEqual(next(row["amount"] for row in statement if row["label"] == "Total Liabilities & Equity:"), 100)
        self.accounts[2]["current"] = 80
        self.assertEqual(self.accounts, before)

    def test_no_independent_equity_is_calculated_instead_of_falsely_verified(self):
        self.assertEqual(networth_ui._balance_status(self.accounts[:2], "USD"),
                         {"state": "calculated", "gap": None, "stale": False})
        self.assertNotEqual(networth_ui._balance_status([], "USD")["state"], "balanced")

    def test_native_currencies_never_offset_each_others_gap_or_staleness(self):
        self.accounts[2]["current"] = 75
        self.accounts.extend([
            {**statement_account("foreign", "Synthetic CAD Cash", 1000, "Asset", "CAD"), "stale": True},
            statement_account("foreign-equity", "Synthetic CAD Equity", 1000, "Equity", "CAD"),
        ])
        self.assertEqual(networth_ui._balance_status(self.accounts, "USD"),
                         {"state": "unbalanced", "gap": 5, "stale": False})
        self.assertEqual(networth_ui._balance_status(self.accounts, "CAD"),
                         {"state": "balanced", "gap": 0, "stale": True})

    def test_signed_credit_and_negative_equity_preserve_accounting_equation(self):
        self.accounts[1]["current"] = -25
        self.accounts[2]["current"] = 125
        self.assertEqual(networth_ui._balance_status(self.accounts, "USD")["state"], "balanced")
        self.accounts[0]["current"] = 0
        self.accounts[1]["current"] = 25
        self.accounts[2]["current"] = -25
        self.assertEqual(networth_ui._balance_status(self.accounts, "USD")["state"], "balanced")

    def test_cent_rounding_avoids_float_noise_without_hiding_a_real_cent(self):
        accounts = [statement_account("one", "Synthetic One", .1, "Asset"),
                    statement_account("two", "Synthetic Two", .2, "Asset"),
                    statement_account("equity", "Synthetic Equity", .3, "Equity")]
        self.assertEqual(networth_ui._balance_status(accounts, "USD")["state"], "balanced")
        self.accounts[2]["current"] = 79.996
        self.assertEqual(networth_ui._balance_status(self.accounts, "USD")["gap"], 0)
        self.accounts[2]["current"] = 79.994
        self.assertEqual(networth_ui._balance_status(self.accounts, "USD"),
                         {"state": "unbalanced", "gap": .01, "stale": False})

    def test_missing_invalid_and_unclassified_inputs_are_incomplete(self):
        for index in range(3):
            for value in (None, float("nan"), float("inf"), "invalid", True):
                with self.subTest(index=index, value=value):
                    accounts = deepcopy(self.accounts)
                    accounts[index]["current"] = value
                    status = networth_ui._balance_status(accounts, "USD")
                    self.assertEqual(status["state"], "incomplete")
                    self.assertIsNone(status["gap"])
        unclassified = self.accounts + [statement_account("unknown", "Synthetic Unknown", 5, "Unclassified")]
        self.assertEqual(networth_ui._balance_status(unclassified, "USD")["state"], "incomplete")
        unknown_currency = [statement_account("unknown", "Synthetic Unknown Currency", 5, "Asset", "UNKNOWN")]
        self.assertEqual(networth_ui._balance_status(unknown_currency, "UNKNOWN")["state"], "incomplete")

    def test_excluded_accounts_do_not_change_balance_or_freshness(self):
        accounts = self.accounts + [{**statement_account("excluded", "Synthetic Excluded", None, "Excluded"),
                                    "stale": True}]
        self.assertEqual(networth_ui._balance_status(accounts, "USD"),
                         {"state": "balanced", "gap": 0, "stale": False})
        accounts[0]["stale"] = True
        self.assertEqual(networth_ui._balance_status(accounts, "USD"),
                         {"state": "balanced", "gap": 0, "stale": True})


class NetworthBucketMoveTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.state["items"]["bank"] = {"label": "Synthetic Bank", "access_token": "PRIVATE_ACCESS_TOKEN"}
        self.store.state["accounts"] = {
            "cash": {**statement_account("cash", "Synthetic Cash", 100, "Asset"),
                     "item_id": "bank", "type": "depository"},
            "card": {**statement_account("card", "Synthetic Card", 20, "Liability"),
                     "item_id": "bank", "type": "credit"},
        }
        self.store.state["preferences"] = {
            "cash": {"classification": "Asset", "nickname": "Household Cash", "custom": "preserved"},
            "card": {"classification": "Liability", "nickname": "Card Name"},
        }
        self.store.state["selected_accounts"] = ["card"]
        self.store.days["2026-11-03"] = {"captures": {"original": {"accounts": deepcopy(
            networth_ui.account_rows(self.store.state))}}}
        self.view_id = "synthetic-current-view"

    def event(self, **changes):
        revision = networth_ui._bucket_revision(networth_ui.account_rows(self.store.state))
        return {"action": "classify", "account_id": "cash", "target_class": "Equity", "base_class": "Asset",
                "event_id": "11111111-1111-4111-8111-111111111111", "view_id": self.view_id,
                "revision": revision, **changes}

    def move(self, event, **kwargs):
        return networth_ui._save_bucket_move(self.store, event, view_id=self.view_id,
                                            revision=self.event()["revision"], **kwargs)

    def test_revision_tracks_only_account_identity_and_effective_classification(self):
        rows = networth_ui.account_rows(self.store.state)
        before = deepcopy(rows)
        revision = networth_ui._bucket_revision(rows)
        self.assertTrue(isinstance(revision, str) and revision)
        self.assertEqual(networth_ui._bucket_revision(list(reversed(rows))), revision)
        changed = deepcopy(rows)
        changed[0].update(name="Another Name", current=900, as_of="2099-01-01T00:00:00Z", stale=True)
        self.assertEqual(networth_ui._bucket_revision(changed), revision)
        changed[0]["classification"] = "Equity"
        self.assertNotEqual(networth_ui._bucket_revision(changed), revision)
        changed = deepcopy(rows)
        changed[0]["account_id"] = "another-account"
        self.assertNotEqual(networth_ui._bucket_revision(changed), revision)
        self.assertEqual(rows, before)

    def test_drop_changes_only_one_classification_and_replaying_it_is_idempotent(self):
        before_accounts = deepcopy(self.store.state["accounts"])
        before_history = deepcopy(self.store.days)
        event = self.event()
        with patch("src.networth_ui.sync_networth") as sync, patch.object(networth_ui.PlaidClient, "balances") as balances:
            result = self.move(event)
            self.assertEqual(result, self.store.state)
            self.assertEqual(result["preferences"]["cash"], {
                "classification": "Equity", "nickname": "Household Cash", "custom": "preserved"})
            first = deepcopy(self.store.state)
            replay = networth_ui._save_bucket_move(self.store, event, view_id=self.view_id, revision=event["revision"])
            self.assertEqual(replay, first)
            sync.assert_not_called()
            balances.assert_not_called()
        self.assertEqual(self.store.state["accounts"], before_accounts)
        self.assertEqual(self.store.state["preferences"]["card"]["nickname"], "Card Name")
        self.assertEqual(self.store.state["selected_accounts"], ["card"])
        self.assertEqual(self.store.days, before_history)

    def test_invalid_shapes_missing_or_extra_fields_never_change_preferences(self):
        event = self.event()
        invalid = [None, [], "classify", True, {**event, "balance": 0}, {**event, "nickname": "Injected"}]
        invalid.extend({key: value for key, value in event.items() if key != missing} for missing in event)
        before = self.store.read_state()
        for candidate in invalid:
            with self.subTest(candidate=candidate), self.assertRaises(NetworthError):
                self.move(candidate)
            self.assertEqual(self.store.state, before)

    def test_invalid_action_account_class_view_revision_or_uuid_is_rejected(self):
        invalid = [
            {"action": "sync"}, {"action": ["classify"]}, {"account_id": "missing"},
            {"account_id": ""}, {"account_id": ["cash"]}, {"target_class": "Invalid"},
            {"target_class": None}, {"base_class": "Invalid"}, {"base_class": None},
            {"view_id": "historical-view"}, {"view_id": None},
            {"revision": "stale-revision"}, {"revision": None}, {"revision": False},
            {"event_id": "invalid"}, {"event_id": None}, {"event_id": "1" * 32},
            {"event_id": " 11111111-1111-4111-8111-111111111111 "},
            {"event_id": "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"},
        ]
        before = self.store.read_state()
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(NetworthError):
                self.move(self.event(**changes))
            self.assertEqual(self.store.state, before)

    def test_stale_account_classification_and_removed_accounts_are_not_overwritten(self):
        event = self.event()
        self.store.state["preferences"]["cash"]["classification"] = "Liability"
        before = self.store.read_state()
        with self.assertRaises(NetworthError):
            networth_ui._save_bucket_move(self.store, event, view_id=self.view_id, revision=event["revision"])
        self.assertEqual(self.store.state, before)
        self.store.state["accounts"].pop("cash")
        before = self.store.read_state()
        with self.assertRaises(NetworthError):
            networth_ui._save_bucket_move(self.store, event, view_id=self.view_id, revision=event["revision"])
        self.assertEqual(self.store.state, before)

    def test_cas_retry_keeps_new_balances_nicknames_and_unrelated_preferences(self):
        event = self.event()

        def retry(callback):
            callback(deepcopy(self.store.state))
            self.store.state["accounts"]["cash"]["current"] = 600
            self.store.state["preferences"]["cash"]["nickname"] = "Latest Household Name"
            self.store.state["preferences"]["cash"]["new_field"] = "concurrent"
            self.store.state["preferences"]["card"]["nickname"] = "Latest Card Name"
            latest = self.store.read_state()
            replacement = callback(latest)
            self.store.state = latest if replacement is None else replacement
            return self.store.read_state()

        with patch.object(self.store, "update_state", side_effect=retry):
            result = self.move(event)
        self.assertEqual(result["accounts"]["cash"]["current"], 600)
        self.assertEqual(result["preferences"]["cash"], {
            "classification": "Equity", "nickname": "Latest Household Name",
            "custom": "preserved", "new_field": "concurrent"})
        self.assertEqual(result["preferences"]["card"]["nickname"], "Latest Card Name")

    def test_legacy_preference_and_default_classification_can_be_moved(self):
        for preference in ("Asset", None):
            with self.subTest(preference=preference):
                self.setUp()
                if preference is None:
                    self.store.state["preferences"].pop("cash")
                else:
                    self.store.state["preferences"]["cash"] = preference
                self.store.state["preferences"]["card"] = "Liability"
                result = self.move(self.event())
                self.assertEqual(result["preferences"]["cash"], {"classification": "Equity"})
                self.assertEqual(result["preferences"]["card"], "Liability")

    def test_verified_save_refreshes_sanitized_session_cache_but_failure_does_not(self):
        cache_key = ("Synthetic/Portfolio", "networth-data", self.store.scope, "production")
        session = {"_networth_verified_balances": {cache_key: networth_ui._readonly_snapshot(self.store.state)}}
        before_cache = deepcopy(session)
        self.store.fail_next_save = True
        with patch("src.networth_ui.st.session_state", session):
            with self.assertRaises(NetworthError):
                self.move(self.event(), cache_key=cache_key)
            self.assertEqual(session, before_cache)
            result = self.move(self.event(), cache_key=cache_key)
        cached = session["_networth_verified_balances"][cache_key]
        self.assertEqual(cached["preferences"]["cash"]["classification"], "Equity")
        self.assertEqual(cached, networth_ui._readonly_snapshot(result))
        self.assertNotIn("PRIVATE_ACCESS_TOKEN", repr(cached))

    def test_component_repeated_event_is_saved_once_and_acknowledged_after_success(self):
        session = {}
        cache_key = ("Synthetic/Portfolio", "networth-data", self.store.scope, "production")
        events = []

        def component(**props):
            if not events:
                events.append(self.event(view_id=props["view_id"], revision=props["revision"]))
            return events[0]

        with patch("src.networth_ui.st.session_state", session), patch("src.networth_ui.st.rerun"), patch(
            "src.networth_ui._networth_buckets", side_effect=component
        ) as board, patch.object(self.store, "update_state", wraps=self.store.update_state) as write, patch(
            "src.networth_ui.sync_networth"
        ) as sync:
            networth_ui._bucket_editor(self.store, self.store.read_state(), cache_key=cache_key)
            self.assertEqual(write.call_count, 1)
            self.assertEqual(self.store.state["preferences"]["cash"]["classification"], "Equity")
            networth_ui._bucket_editor(self.store, self.store.read_state(), cache_key=cache_key)
            self.assertEqual(write.call_count, 1)
            sync.assert_not_called()
        acknowledged = board.call_args.kwargs["ack"]
        self.assertEqual(acknowledged["event_id"], events[0]["event_id"])
        self.assertTrue(acknowledged["ok"])
        self.assertEqual(session["_networth_verified_balances"][cache_key]["preferences"]["cash"]["classification"], "Equity")
        self.assertNotIn("PRIVATE_ACCESS_TOKEN", repr(board.call_args.kwargs))

    def test_component_failed_save_keeps_cache_and_returns_failure_acknowledgment(self):
        cache_key = ("Synthetic/Portfolio", "networth-data", self.store.scope, "production")
        session = {"_networth_verified_balances": {cache_key: networth_ui._readonly_snapshot(self.store.state)}}
        before = deepcopy(session["_networth_verified_balances"])
        events = []

        def component(**props):
            if not events:
                events.append(self.event(view_id=props["view_id"], revision=props["revision"]))
            return events[0]

        self.store.fail_next_save = True
        with patch("src.networth_ui.st.session_state", session), patch("src.networth_ui.st.rerun"), patch(
            "src.networth_ui._networth_buckets", side_effect=component
        ) as board, patch.object(self.store, "update_state", wraps=self.store.update_state) as write:
            networth_ui._bucket_editor(self.store, self.store.read_state(), cache_key=cache_key)
            networth_ui._bucket_editor(self.store, self.store.read_state(), cache_key=cache_key)
            self.assertEqual(write.call_count, 1)
        self.assertFalse(board.call_args.kwargs["ack"]["ok"])
        self.assertEqual(self.store.state["preferences"]["cash"]["classification"], "Asset")
        self.assertEqual(session["_networth_verified_balances"], before)


class NetworthResilienceTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.state["items"]["i"] = {
            "label": "Synthetic Bank", "access_token": "PRIVATE_ACCESS_TOKEN",
            "last_sync": "2026-11-03T16:00:00Z",
        }
        self.store.state["accounts"]["a"] = {
            **statement_account("a", "Synthetic Checking", 1200, "Asset", mask="5474"),
            "item_id": "i", "type": "depository", "subtype": "checking",
            "as_of": "2026-11-03T16:00:00Z",
        }
        self.store.state["preferences"]["a"] = {"nickname": "Household Cash", "classification": "Asset"}
        self.store.state["last_sync"] = "2026-11-03T17:00:00Z"
        self.storage_config = SimpleNamespace(repository="Synthetic/Portfolio", branch="networth-data")
        self.plaid_config = PlaidConfig("FAKE_ID", "FAKE_SECRET")

    @contextmanager
    def configured(self):
        app = AppTest.from_string("from src.networth_ui import render_networth\nrender_networth()")
        with patch("src.networth_ui.PlaidConfig.from_runtime", side_effect=lambda: self.plaid_config), patch(
            "src.networth_ui.StoreConfig.from_runtime", side_effect=lambda: self.storage_config
        ), patch("src.networth_ui.GitHubNetworthStore", return_value=self.store):
            yield app

    def test_manual_storage_or_transport_failure_keeps_loaded_statement(self):
        for failure in (NetworthError("ARCHIVE_UNAVAILABLE"), NetworthError("PLAID_CONNECTION_FAILED"),
                        NetworthError("NETWORTH_SYNC_LEASE_LOST"), RuntimeError("PRIVATE_FAILURE_DETAIL")):
            with self.subTest(failure=type(failure).__name__), self.configured() as app, patch(
                "src.networth_ui.sync_networth", side_effect=failure
            ), patch("src.networth_ui._render_statement", wraps=networth_ui._render_statement) as statement:
                app.run()
                statement.reset_mock()
                next(button for button in app.button if button.label == "SYNC NOW").click().run()
                self.assertFalse(app.exception)
                self.assertFalse(app.error)
                self.assertTrue(any("saved balances" in message.value for message in app.warning))
                self.assertEqual(statement.call_args.args[0][0]["current"], 1200)
                self.assertEqual(self.store.state["accounts"]["a"]["current"], 1200)
                self.assertNotIn("PRIVATE_FAILURE_DETAIL", " ".join(message.value for message in app.warning))

    def test_busy_sync_informs_user_and_preserves_statement(self):
        with self.configured() as app, patch("src.networth_ui.sync_networth",
                side_effect=NetworthError("NETWORTH_SYNC_IN_PROGRESS")), patch(
            "src.networth_ui._render_statement", wraps=networth_ui._render_statement
        ) as statement:
            app.run()
            statement.reset_mock()
            next(button for button in app.button if button.label == "SYNC NOW").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertTrue(any("already running" in message.value for message in app.info))
            self.assertEqual(statement.call_args.args[0][0]["account_id"], "a")

    def test_component_props_are_sanitized_and_history_has_no_second_editable_board(self):
        self.store.state["pending_links"]["link"] = {"link_token": "PRIVATE_LINK_TOKEN", "hosted_link_url": "PRIVATE_URL"}
        day = networth_ui.datetime.now(networth_ui.TIMEZONE).date().isoformat()
        self.store.days[day] = {"captures": {"saved": {
            "captured_at": day + "T10:00:00Z", "complete": True,
            "accounts": deepcopy(networth_ui.account_rows(self.store.state)),
        }}}
        with self.configured() as app, patch("src.networth_ui._pending_links"), patch(
            "src.networth_ui._networth_buckets", return_value=None
        ) as board, patch("src.networth_ui.sync_networth") as sync:
            app.run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertFalse(app.dataframe)
            self.assertEqual(board.call_count, 1)
            props = board.call_args.kwargs
            self.assertEqual(props["key"], "networth_account_buckets")
            self.assertIsNone(props["default"])
            self.assertTrue(props["view_id"])
            self.assertEqual(props["revision"], networth_ui._bucket_revision(networth_ui.account_rows(self.store.state)))
            self.assertEqual(set(props["accounts"][0]), {
                "account_id", "label", "balance", "currency", "classification", "stale"})
            self.assertEqual(props["accounts"][0]["label"], "Household Cash")
            self.assertTrue(any(expander.label == "Daily history & CSV" for expander in app.expander))
            for secret in ("PRIVATE_ACCESS_TOKEN", "PRIVATE_LINK_TOKEN", "PRIVATE_URL"):
                self.assertNotIn(secret, repr(props))
            sync.assert_not_called()

    def test_verified_session_snapshot_has_no_tokens_and_is_read_only_on_storage_outage(self):
        self.store.state["pending_links"]["link"] = {"link_token": "PRIVATE_LINK_TOKEN", "hosted_link_url": "PRIVATE_URL"}
        with self.configured() as app, patch("src.networth_ui._pending_links"), patch(
            "src.networth_ui.sync_networth"
        ) as sync:
            app.run()
            self.assertFalse(app.exception)
            cache = app.session_state["_networth_verified_balances"]
            self.assertNotIn("PRIVATE_ACCESS_TOKEN", repr(cache))
            self.assertNotIn("PRIVATE_LINK_TOKEN", repr(cache))
            self.assertNotIn("PRIVATE_URL", repr(cache))
            self.assertNotIn("pending_links", next(iter(cache.values())))
            before = deepcopy(self.store.state)
            with patch.object(self.store, "read_state", side_effect=NetworthError("STORAGE_UNAVAILABLE")), patch.object(
                self.store, "update_state", wraps=self.store.update_state
            ) as write, patch.object(self.store, "read_day", wraps=self.store.read_day) as history, patch(
                "src.networth_ui._render_statement", wraps=networth_ui._render_statement
            ) as statement, patch("src.networth_ui._networth_buckets") as board:
                app.run()
                self.assertFalse(app.exception)
                self.assertFalse(app.error)
                self.assertTrue(any("read-only" in message.value for message in app.warning))
                self.assertEqual(statement.call_args.args[0][0]["current"], 1200)
                self.assertEqual(statement.call_args.args[1]["a"]["nickname"], "Household Cash")
                self.assertFalse(app.button)
                write.assert_not_called()
                history.assert_not_called()
                sync.assert_not_called()
                board.assert_not_called()
            self.assertEqual(self.store.state, before)

    def test_storage_outage_cannot_reuse_cache_from_another_source_or_environment(self):
        for changed in ("repository", "branch", "scope", "environment"):
            with self.subTest(changed=changed):
                self.setUp()
                with self.configured() as app:
                    app.run()
                    self.assertFalse(app.exception)
                    if changed == "environment":
                        self.plaid_config = PlaidConfig("FAKE_ID", "FAKE_SECRET", "sandbox")
                    elif changed == "scope":
                        self.store.scope = "another-ledger"
                    else:
                        setattr(self.storage_config, changed, "another-source")
                    with patch.object(self.store, "read_state", side_effect=NetworthError("STORAGE_UNAVAILABLE")), patch(
                        "src.networth_ui._render_statement", wraps=networth_ui._render_statement
                    ) as statement, patch.object(self.store, "update_state", wraps=self.store.update_state) as write:
                        app.run()
                        self.assertFalse(app.exception)
                        self.assertTrue(app.error)
                        statement.assert_not_called()
                        write.assert_not_called()

    def test_no_verified_cache_means_storage_failure_cannot_invent_a_statement(self):
        with self.configured() as app, patch.object(self.store, "read_state", side_effect=NetworthError("STORAGE_UNAVAILABLE")), patch(
            "src.networth_ui._render_statement", wraps=networth_ui._render_statement
        ) as statement, patch.object(self.store, "update_state", wraps=self.store.update_state) as write:
            app.run()
            self.assertFalse(app.exception)
            self.assertTrue(app.error)
            statement.assert_not_called()
            write.assert_not_called()

    def test_readonly_cache_retains_legacy_string_classification_and_statement_math(self):
        for classification in ("Equity", "Liability"):
            with self.subTest(classification=classification), self.configured() as app:
                self.store.state["preferences"]["a"] = classification
                snapshot = networth_ui._readonly_snapshot(self.store.state)
                self.assertEqual(snapshot["preferences"]["a"], {"classification": classification})
                key = (self.storage_config.repository, self.storage_config.branch,
                       self.store.scope, self.plaid_config.environment)
                app.session_state["_networth_verified_balances"] = {key: snapshot}
                with patch.object(self.store, "read_state", side_effect=NetworthError("STORAGE_UNAVAILABLE")), patch(
                    "src.networth_ui._render_statement", wraps=networth_ui._render_statement
                ) as statement:
                    app.run()
                    self.assertFalse(app.exception)
                    self.assertFalse(app.error)
                    rows, preferences = statement.call_args.args[:2]
                    self.assertEqual(rows[0]["classification"], classification)
                    presentation = networth_ui._statement_rows(rows, preferences, "USD")
                    total_assets = next(row["amount"] for row in presentation if row["label"] == "Total Assets:")
                    self.assertEqual(total_assets, 0)
                    detail = next(row for row in presentation if row.get("account_id") == "a")
                    self.assertEqual(detail["amount"], -1200 if classification == "Liability" else 1200)
                    self.assertTrue(any("read-only" in message.value for message in app.warning))

    def test_failed_attempt_header_keeps_latest_account_update_distinct(self):
        self.store.state["last_errors"] = {"i": "PLAID_INTERNAL_SERVER_ERROR"}
        self.store.state["items"]["i"]["error"] = "PLAID_INTERNAL_SERVER_ERROR"
        with self.configured() as app:
            app.run()
            self.assertFalse(app.exception)
            captions = [message.value for message in app.caption]
            self.assertTrue(any("Last attempt:" in value for value in captions))
            self.assertFalse(any("Last pull:" in value for value in captions))
            self.assertTrue(any("Most recent account balance update:" in value and "some accounts may be older" in value for value in captions))
        self.assertEqual(networth_ui._latest_account_update(self.store.state), "2026-11-03T16:00:00Z")

    def test_reload_and_new_session_reuse_saved_accounts_without_any_plaid_request(self):
        for error in (None, "PLAID_ITEM_LOGIN_REQUIRED"):
            with self.subTest(error=error):
                self.store.state["selected_accounts"] = []
                self.store.state["items"]["i"]["error"] = error
                self.store.state["last_errors"] = {"i": error} if error else {}
                before = self.store.read_state()
                with self.configured() as app, patch("src.networth_ui.PlaidClient") as client, patch(
                    "src.networth_ui.sync_networth"
                ) as sync:
                    app.run()
                    app.button(key="networth_reload").click().run()
                    next(button for button in app.button if button.label == "RELOAD BALANCES").click().run()
                    restored = AppTest.from_string("from src.networth_ui import render_networth\nrender_networth()")
                    restored.run()
                    self.assertFalse(app.exception)
                    self.assertFalse(restored.exception)
                    self.assertFalse(restored.error)
                    self.assertEqual(restored.multiselect[0].value, [])
                    client.return_value.create_link.assert_not_called()
                    client.return_value.link_results.assert_not_called()
                    client.return_value.exchange.assert_not_called()
                    client.return_value.balances.assert_not_called()
                    sync.assert_not_called()
                    warnings = " ".join(message.value for message in restored.warning)
                    if error:
                        self.assertIn("Synthetic Bank · Bank reauthorization required", warnings)
                        self.assertIn("Saved accounts and balances are retained", warnings)
                        self.assertNotIn("PLAID_ITEM_LOGIN_REQUIRED", warnings)
                    else:
                        self.assertFalse(restored.warning)
                self.assertEqual(self.store.state, before)

    def test_reauthorization_action_targets_only_failed_item_and_reuses_pending_link(self):
        self.store.state["items"]["i"]["error"] = "PLAID_ITEM_LOGIN_REQUIRED"
        self.store.state["items"]["healthy"] = {"label": "Healthy Bank", "access_token": "PRIVATE_HEALTHY"}
        self.store.state["last_errors"] = {"i": "PLAID_ITEM_LOGIN_REQUIRED"}
        before = self.store.read_state()
        self.store.state["pending_links"]["expired"] = {
            "item_id": "i", "expiration": "2000-01-01T00:00:00Z", "link_token": "EXPIRED",
            "hosted_link_url": "https://secure.plaid.com/link/expired",
        }
        with self.configured() as app, patch("src.networth_ui.PlaidClient", return_value=Plaid()) as client, patch(
            "src.networth_ui._pending_links"
        ), patch("src.networth_ui.sync_networth") as sync:
            app.run()
            app.button(key="networth_refresh_reconnect_i").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertEqual(client.return_value.calls, [("create", self.store.scope, "PRIVATE_ACCESS_TOKEN", None)])
            self.assertFalse(any(button.key == "networth_refresh_reconnect_i" for button in app.button))
            links = app.get("link_button")
            self.assertTrue(any(link.proto.label == "OPEN PLAID"
                                and link.proto.url == "https://secure.plaid.com/link/test" for link in links))
            app.button(key="networth_reload").click().run()
            self.assertEqual(len(client.return_value.calls), 1)
            sync.assert_not_called()
        for field in ("items", "accounts", "preferences"):
            self.assertEqual(self.store.state[field], before[field])

    def test_other_refresh_errors_name_institution_without_prompting_bank_login(self):
        self.store.state["last_errors"] = {"i": "PLAID_INTERNAL_SERVER_ERROR"}
        with self.configured() as app:
            app.run()
            self.assertFalse(app.exception)
            self.assertTrue(any("Synthetic Bank: PLAID_INTERNAL_SERVER_ERROR" in message.value for message in app.warning))
            self.assertFalse(any(button.key == "networth_refresh_reconnect_i" for button in app.button))


class NetworthDynamicRecoveryTests(unittest.TestCase):
    setUp = NetworthResilienceTests.setUp
    configured = NetworthResilienceTests.configured

    def pending(self, completed=False):
        pending = {"link_token": "PRIVATE_LINK", "hosted_link_url": "https://secure.plaid.com/link/test",
                   "item_id": "i", "expiration": "2099-01-01T00:00:00Z"}
        if completed:
            pending.update(completed_at="2026-11-16T18:00:00Z", refresh_item_ids=["i"])
        self.store.state["pending_links"]["link"] = pending
        self.store.state["items"]["i"]["error"] = "PLAID_ITEM_LOGIN_REQUIRED"
        self.store.state["last_errors"] = {"i": "PLAID_ITEM_LOGIN_REQUIRED"}
        return deepcopy(pending)

    def monitor(self, revision):
        return networth_ui._pending_links.__wrapped__(self.store, Plaid(), revision, "cache")

    def test_busy_sync_keeps_completed_link_and_resumes_without_another_bank_login(self):
        pending = self.pending()
        self.store.state["sync_lease"] = {"owner": "worker", "expires_at": "2099-01-01T00:00:00Z"}
        client = Plaid()
        with patch("src.networth_ui.st.session_state", {}), patch.object(client, "link_results", wraps=client.link_results) as link, patch(
            "src.networth_ui.sync_networth"
        ) as sync:
            self.assertFalse(_complete_link(self.store, client, "link", pending))
            sync.assert_not_called()
            link.assert_called_once()
        self.assertTrue(self.store.state["pending_links"]["link"]["completed_at"])
        self.assertEqual(self.store.state["pending_links"]["link"]["refresh_item_ids"], ["i"])
        self.assertEqual(self.store.state["accounts"]["a"]["current"], 1200)
        self.store.state.pop("sync_lease")
        with patch("src.networth_ui.st.session_state", {}), patch.object(client, "link_results") as link, patch.object(
            client, "exchange"
        ) as exchange, patch("src.networth_ui.sync_networth") as sync:
            self.assertTrue(_complete_link(self.store, client, "link", self.store.read_state()["pending_links"]["link"]))
            link.assert_not_called()
            exchange.assert_not_called()
            sync.assert_called_once()
        self.assertFalse(self.store.state["pending_links"])

    def test_sync_claim_race_retains_approved_link_for_automatic_retry(self):
        pending = self.pending()
        with patch("src.networth_ui.st.session_state", {}), patch("src.networth_ui.sync_networth",
                side_effect=NetworthError("NETWORTH_SYNC_IN_PROGRESS")):
            self.assertFalse(_complete_link(self.store, Plaid(), "link", pending))
        self.assertTrue(self.store.state["pending_links"]["link"]["completed_at"])

    def test_already_saved_refresh_is_not_repeated_when_pending_cleanup_is_retried(self):
        pending = self.pending(completed=True)
        self.store.state["items"]["i"].update(last_attempt="2026-11-16T18:01:00Z", error=None)
        client = Plaid()
        with patch("src.networth_ui.st.session_state", {}), patch.object(client, "link_results") as link, patch(
            "src.networth_ui.sync_networth"
        ) as sync:
            self.assertTrue(_complete_link(self.store, client, "link", pending))
            link.assert_not_called()
            sync.assert_not_called()
        self.assertFalse(self.store.state["pending_links"])

    def test_older_worker_observation_does_not_finish_post_approval_refresh(self):
        pending = self.pending(completed=True)
        self.store.state["items"]["i"]["last_attempt"] = "2026-11-16T17:59:00Z"
        with patch("src.networth_ui.st.session_state", {}), patch("src.networth_ui.sync_networth") as sync:
            self.assertTrue(_complete_link(self.store, Plaid(), "link", pending))
            sync.assert_called_once()

    def test_refresh_failure_retains_completed_checkpoint_and_original_balances(self):
        pending = self.pending()
        with patch("src.networth_ui.st.session_state", {}), patch("src.networth_ui.sync_networth",
                side_effect=NetworthError("ARCHIVE_UNAVAILABLE")):
            with self.assertRaisesRegex(NetworthError, "ARCHIVE_UNAVAILABLE"):
                _complete_link(self.store, Plaid(), "link", pending)
        self.assertTrue(self.store.state["pending_links"]["link"]["completed_at"])
        self.assertEqual(self.store.state["accounts"]["a"]["current"], 1200)

    def test_repeated_reconnect_reuses_pending_approval_instead_of_opening_another_link(self):
        client = Plaid()
        for completed in (False, True):
            with self.subTest(completed=completed):
                self.pending(completed=completed)
                _start_link(self.store, client, "i")
        self.assertFalse(client.calls)

    def test_busy_approved_connection_shows_progress_and_short_centered_controls(self):
        self.pending(completed=True)
        self.store.state["sync_lease"] = {"expires_at": "2099-01-01T00:00:00Z"}
        with self.configured() as app, patch("src.networth_ui._pending_links"):
            app.run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertTrue(app.button(key="networth_sync").disabled)
            self.assertEqual(app.button(key="networth_sync").label, "SYNCING")
            self.assertTrue(any("Bank approved" in item.value for item in app.info))
            self.assertFalse(any("reauthorization required" in item.value for item in app.warning))
            self.assertFalse(any(button.key == "networth_refresh_reconnect_i" for button in app.button))
            self.assertFalse(app.get("link_button"))

    def test_expired_attempts_do_not_poll_plaid_or_clutter_connection_controls(self):
        self.pending()
        self.store.state["pending_links"]["link"]["expiration"] = "2000-01-01T00:00:00Z"
        with self.configured() as app, patch("src.networth_ui._complete_link") as complete:
            app.run()
            self.assertFalse(app.exception)
            self.assertFalse(any("Expired" in item.value or "Waiting for" in item.value for item in app.caption))
            self.assertFalse(any(button.label == "DISMISS" for button in app.button))
            complete.assert_not_called()

    def test_idle_live_monitor_reads_storage_only_and_does_not_rerun_unchanged_page(self):
        revision = networth_ui._refresh_revision(self.store.state)
        with patch("src.networth_ui.st.session_state", {}), patch("src.networth_ui._complete_link") as complete, patch(
            "src.networth_ui.st.rerun"
        ) as rerun, patch.object(self.store, "read_state", wraps=self.store.read_state) as read, patch.object(
            self.store, "update_state", wraps=self.store.update_state
        ) as write:
            self.monitor(revision)
            read.assert_called_once()
            complete.assert_not_called()
            write.assert_not_called()
            rerun.assert_not_called()

    def test_monitor_refreshes_changed_balances_without_manual_reload_and_caches_no_tokens(self):
        revision = networth_ui._refresh_revision(self.store.state)
        self.store.state["accounts"]["a"]["current"] = 1300
        self.store.state["items"]["i"]["error"] = None
        self.store.state["last_errors"] = {}
        session = {}
        with patch("src.networth_ui.st.session_state", session), patch("src.networth_ui.st.rerun") as rerun, patch(
            "src.networth_ui.sync_networth"
        ) as sync:
            self.monitor(revision)
            rerun.assert_called_once()
            sync.assert_not_called()
        cache = session["_networth_verified_balances"]["cache"]
        self.assertEqual(cache["accounts"]["a"]["current"], 1300)
        self.assertNotIn("PRIVATE_ACCESS_TOKEN", repr(cache))

    def test_approved_link_waits_for_active_worker_without_more_claims_or_bank_calls(self):
        self.pending(completed=True)
        self.store.state["sync_lease"] = {"expires_at": "2099-01-01T00:00:00Z"}
        revision = networth_ui._refresh_revision(self.store.state)
        with patch("src.networth_ui._complete_link") as complete, patch("src.networth_ui.st.rerun") as rerun, patch.object(
            self.store, "update_state", wraps=self.store.update_state
        ) as write:
            self.monitor(revision)
            complete.assert_not_called()
            rerun.assert_not_called()
            write.assert_not_called()

    def test_sync_lease_expiry_updates_button_state_even_without_a_storage_write(self):
        self.store.state["sync_lease"] = {"expires_at": "2099-01-01T00:00:00Z"}
        revision = networth_ui._refresh_revision(self.store.state)
        with patch("src.networth_ui._sync_active", return_value=False), patch(
            "src.networth_ui.st.session_state", {}
        ), patch("src.networth_ui.st.rerun") as rerun:
            self.monitor(revision)
            rerun.assert_called_once()

    def test_transient_status_failure_preserves_balances_and_redacts_error_details(self):
        with patch.object(self.store, "read_state", side_effect=NetworthError("PRIVATE_ERROR")), patch(
            "src.networth_ui.st.caption"
        ) as caption:
            self.monitor("revision")
            self.assertNotIn("PRIVATE_ERROR", caption.call_args.args[0])
        self.assertEqual(self.store.state["accounts"]["a"]["current"], 1200)

    def test_bank_outage_does_not_request_another_login(self):
        for error in ("PLAID_INSTITUTION_NOT_AVAILABLE", "PLAID_INSTITUTION_DOWN", "PLAID_INSTITUTION_NOT_RESPONDING"):
            self.store.state["last_errors"] = {"i": error}
            self.store.state["items"]["i"]["error"] = error
            with self.subTest(error=error), self.configured() as app:
                app.run()
                self.assertFalse(app.exception)
                warnings = " ".join(item.value for item in app.warning)
                self.assertIn("Synthetic Bank · Bank connection temporarily unavailable", warnings)
                self.assertIn("Your login is saved", warnings)
                self.assertNotIn("reauthorization required", warnings)
                self.assertFalse(any(button.key == "networth_refresh_reconnect_i" for button in app.button))

    def test_status_retry_backs_off_without_changing_bank_approval_or_balances(self):
        self.pending(completed=True)
        revision = networth_ui._refresh_revision(self.store.state)
        session = {}
        with patch("src.networth_ui.st.session_state", session), patch("src.networth_ui._complete_link",
                side_effect=NetworthError("PRIVATE_ERROR")) as complete, patch("src.networth_ui.st.caption") as caption:
            self.monitor(revision)
            self.monitor(revision)
            complete.assert_called_once()
            self.assertNotIn("PRIVATE_ERROR", caption.call_args.args[0])
        self.assertTrue(self.store.state["pending_links"]["link"]["completed_at"])
        self.assertEqual(self.store.state["accounts"]["a"]["current"], 1200)


class NetworthWorkerTests(unittest.TestCase):
    def test_manual_worker_does_not_claim_a_scheduled_slot(self):
        store = Store()
        store.state["items"]["i"] = {"access_token": "PRIVATE_TOKEN"}
        with patch.dict("os.environ", {"NETWORTH_TRIGGER": "workflow_dispatch"}), patch(
            "scripts.sync_networth.PlaidConfig.from_runtime", return_value=Plaid.config
        ), patch("scripts.sync_networth.StoreConfig.from_runtime", return_value=object()), patch(
            "scripts.sync_networth.GitHubNetworthStore", return_value=store
        ), patch("scripts.sync_networth.sync_networth", return_value=store.state) as sync, redirect_stdout(StringIO()):
            self.assertEqual(worker_main(), 0)
        self.assertIsNone(sync.call_args.kwargs["scheduled_slot"])

    def test_missing_configuration_fails_with_safe_actionable_message(self):
        output = StringIO()
        with patch("scripts.sync_networth.PlaidConfig.from_runtime", return_value=None), patch(
            "scripts.sync_networth.StoreConfig.from_runtime", return_value=None
        ), redirect_stderr(output):
            self.assertEqual(worker_main(), 1)
        self.assertIn("Actions secrets", output.getvalue())

    def test_unlinked_worker_does_not_write_empty_snapshots(self):
        output = StringIO()
        with patch("scripts.sync_networth.PlaidConfig.from_runtime", return_value=Plaid.config), patch(
            "scripts.sync_networth.StoreConfig.from_runtime", return_value=object()
        ), patch("scripts.sync_networth.scheduled_slot", return_value="DUE"), patch(
            "scripts.sync_networth.GitHubNetworthStore", return_value=Store()
        ), patch("scripts.sync_networth.sync_networth") as sync, redirect_stdout(output):
            self.assertEqual(worker_main(), 0)
        sync.assert_not_called()

    def test_incomplete_worker_fails_without_logging_financial_payload(self):
        store = Store()
        store.state["items"]["i"] = {"access_token": "PRIVATE_TOKEN"}
        output = StringIO()
        with patch("scripts.sync_networth.PlaidConfig.from_runtime", return_value=Plaid.config), patch(
            "scripts.sync_networth.StoreConfig.from_runtime", return_value=object()
        ), patch("scripts.sync_networth.scheduled_slot", return_value="DUE"), patch(
            "scripts.sync_networth.GitHubNetworthStore", return_value=store
        ), patch("scripts.sync_networth.sync_networth", return_value={
            "items": store.state["items"], "last_errors": {"i": "PRIVATE_ERROR"}
        }), redirect_stdout(output):
            self.assertEqual(worker_main(), 1)
        self.assertNotIn("PRIVATE", output.getvalue())

    def test_manual_worker_missing_balance_is_incomplete(self):
        store = Store()
        store.state["items"]["i"] = {"access_token": "PRIVATE_TOKEN"}
        with patch.dict("os.environ", {"NETWORTH_TRIGGER": "workflow_dispatch"}), patch(
            "scripts.sync_networth.PlaidConfig.from_runtime", return_value=Plaid.config
        ), patch("scripts.sync_networth.StoreConfig.from_runtime", return_value=object()), patch(
            "scripts.sync_networth.GitHubNetworthStore", return_value=store
        ), patch("scripts.sync_networth.sync_networth", return_value={"last_capture_complete": False}), redirect_stdout(StringIO()):
            self.assertEqual(worker_main(), 1)


class NetworthPullCostTests(unittest.TestCase):
    def test_full_pull_counts_connections_including_excluded_and_unselected_accounts(self):
        state = {
            "items": {"first": {}, "second": {}},
            "accounts": {str(index): {"item_id": "first" if index < 3 else "second"}
                         for index in range(5)},
            "preferences": {str(index): {"classification": "Excluded"} for index in range(5)},
            "selected_accounts": [], "pricing": {"balance_request_usd": .05},
        }
        expected = "Estimated full pull: $0.1000 · 2 requests × $0.0500 · $0.10/day at 12 noon ET"
        self.assertEqual(networth_ui._pull_cost_summary(state), expected)
        state["accounts"] = {}
        self.assertEqual(networth_ui._pull_cost_summary(state), expected)

    def test_unset_invalid_and_nonfinite_rates_are_not_presented_as_free(self):
        for value in (None, -1, float("nan"), float("inf"), -float("inf"), True, False, "0.05"):
            with self.subTest(rate=value):
                state = {"items": {"first": {}, "second": {}}, "pricing": {"balance_request_usd": value}}
                self.assertEqual(networth_ui._pull_cost_summary(state),
                                 "2 Balance requests per full pull · rate not configured")
        self.assertEqual(networth_ui._pull_cost_summary({"items": {"first": {}}}),
                         "1 Balance requests per full pull · rate not configured")

    def test_explicit_zero_and_fractional_rates_keep_their_precision(self):
        state = {"items": {"first": {}, "second": {}}, "pricing": {"balance_request_usd": 0}}
        self.assertEqual(networth_ui._pull_cost_summary(state),
                         "Estimated full pull: $0.0000 · 2 requests × $0.0000 · $0.00/day at 12 noon ET")
        state["pricing"]["balance_request_usd"] = .0149
        self.assertEqual(networth_ui._pull_cost_summary(state),
                         "Estimated full pull: $0.0298 · 2 requests × $0.0149 · $0.03/day at 12 noon ET")


class NetworthEmailAndCostUITests(unittest.TestCase):
    setUp = NetworthResilienceTests.setUp
    configured = NetworthResilienceTests.configured

    def test_fractional_rate_saves_without_rounding_or_changing_accounts(self):
        self.store.state["items"]["second"] = {"label": "Synthetic Other Bank", "access_token": "FAKE_SECOND_TOKEN"}
        before = deepcopy(self.store.state["accounts"])
        with self.configured() as app, patch("src.networth_ui.EmailConfig.from_runtime", return_value=None):
            app.run()
            rate = next(field for field in app.number_input if field.label == "Balance request rate (USD)")
            self.assertIsNone(rate.value)
            rate.set_value(.0149)
            next(button for button in app.button if button.label == "SAVE RATE").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(self.store.state["pricing"]["balance_request_usd"], .0149)
            self.assertEqual(self.store.state["accounts"], before)
            self.assertTrue(any("$0.0298" in caption.value and "$0.0149" in caption.value for caption in app.caption))

    def test_recipient_save_validates_normalizes_and_preserves_automatic_flag(self):
        raw = "First@EXAMPLE.TEST, second@example.test\nfirst@example.test"
        expected = {"recipients": ["First@example.test", "second@example.test"], "scheduled_enabled": True}
        with self.configured() as app, patch("src.networth_ui.EmailConfig.from_runtime", return_value=None), patch(
            "src.networth_ui.send_email_snapshot"
        ) as send:
            app.run()
            next(field for field in app.text_area if field.label == "Recipients").set_value(raw)
            next(field for field in app.checkbox if field.label == "Automatic email delivery").check()
            next(button for button in app.button if button.label == "SAVE EMAIL SETTINGS").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(self.store.state["email_settings"], expected)
            self.assertTrue(next(button for button in app.button if button.label == "SEND SNAPSHOT").disabled)
            self.assertTrue(any("sender configuration" in warning.value for warning in app.warning))
            send.assert_not_called()
        with self.configured() as reopened, patch("src.networth_ui.EmailConfig.from_runtime", return_value=None):
            reopened.run()
            self.assertEqual(next(field for field in reopened.text_area if field.label == "Recipients").value,
                             "First@example.test\nsecond@example.test")
            self.assertTrue(next(field for field in reopened.checkbox if field.label == "Automatic email delivery").value)

    def test_invalid_recipient_or_enabled_empty_list_does_not_replace_saved_settings(self):
        for raw, automatic in (("not-an-address", False), ("", True)):
            with self.subTest(recipients=raw, automatic=automatic):
                self.setUp()
                original = {"recipients": ["saved@example.test"], "scheduled_enabled": False}
                self.store.state["email_settings"] = deepcopy(original)
                with self.configured() as app, patch("src.networth_ui.EmailConfig.from_runtime", return_value=None), patch(
                    "src.networth_ui.send_email_snapshot"
                ) as send:
                    app.run()
                    next(field for field in app.text_area if field.label == "Recipients").set_value(raw)
                    next(field for field in app.checkbox if field.label == "Automatic email delivery").set_value(automatic)
                    next(button for button in app.button if button.label == "SAVE EMAIL SETTINGS").click().run()
                    self.assertFalse(app.exception)
                    self.assertEqual(self.store.state["email_settings"], original)
                    self.assertTrue(app.warning)
                    send.assert_not_called()

    def test_empty_disabled_recipient_list_can_be_saved_without_sending(self):
        self.store.state["email_settings"] = {"recipients": ["saved@example.test"], "scheduled_enabled": True}
        with self.configured() as app, patch("src.networth_ui.EmailConfig.from_runtime", return_value=None), patch(
            "src.networth_ui.send_email_snapshot"
        ) as send:
            app.run()
            next(field for field in app.text_area if field.label == "Recipients").set_value("")
            next(field for field in app.checkbox if field.label == "Automatic email delivery").uncheck()
            next(button for button in app.button if button.label == "SAVE EMAIL SETTINGS").click().run()
            self.assertEqual(self.store.state["email_settings"], {"recipients": [], "scheduled_enabled": False})
            self.assertTrue(next(button for button in app.button if button.label == "SEND SNAPSHOT").disabled)
            send.assert_not_called()

    def test_manual_send_requires_a_click_and_uses_the_saved_expected_recipients(self):
        recipients = ["first@example.test", "second@example.test"]
        self.store.state["email_settings"] = {"recipients": recipients[:], "scheduled_enabled": True}
        sender = SimpleNamespace(from_email="sender@example.test")
        with self.configured() as app, patch("src.networth_ui.EmailConfig.from_runtime", return_value=sender), patch(
            "src.networth_ui.send_email_snapshot", return_value={"status": "sent", "count": 2}
        ) as send, patch("src.networth_ui.sync_networth") as sync:
            app.run()
            app.run()
            send.assert_not_called()
            next(field for field in app.text_area if field.label == "Recipients").set_value("unsaved@example.test")
            next(button for button in app.button if button.label == "SEND SNAPSHOT").click().run()
            self.assertFalse(app.exception)
            send.assert_called_once()
            self.assertIs(send.call_args.args[0], self.store)
            self.assertIs(send.call_args.args[1], sender)
            self.assertEqual(send.call_args.kwargs["expected_recipients"], recipients)
            self.assertRegex(send.call_args.kwargs["manual_id"], r"^[0-9a-f]{32}$")
            self.assertTrue(any("2 recipient(s)" in message.value for message in app.success))
            app.run()
            send.assert_called_once()
            sync.assert_not_called()

    def test_failed_prepared_delivery_keeps_its_id_until_confirmed_new_email(self):
        self.store.state["email_settings"] = {"recipients": ["old@example.test"], "scheduled_enabled": False}
        sender = SimpleNamespace(from_email="sender@example.test")
        prepared = {}

        def prepare_and_send(store, config, *, manual_id, expected_recipients):
            if manual_id in prepared:
                if prepared[manual_id] != expected_recipients:
                    raise NetworthError("Email recipients changed after this delivery was prepared.")
            else:
                prepared[manual_id] = expected_recipients[:]
                if expected_recipients == ["old@example.test"]:
                    raise NetworthError("Email provider rejected the prepared delivery.")
            return {"status": "sent", "count": len(expected_recipients)}

        with self.configured() as app, patch("src.networth_ui.EmailConfig.from_runtime", return_value=sender), patch(
            "src.networth_ui.send_email_snapshot", side_effect=prepare_and_send
        ) as send:
            app.run()
            self.assertFalse(any(button.label == "START NEW EMAIL" for button in app.button))
            next(button for button in app.button if button.label == "SEND SNAPSHOT").click().run()
            original_id = app.session_state["_networth_email_send_id"]
            self.assertTrue(next(button for button in app.button if button.label == "START NEW EMAIL").disabled)
            next(field for field in app.text_area if field.label == "Recipients").set_value("new@example.test")
            next(button for button in app.button if button.label == "SAVE EMAIL SETTINGS").click().run()
            self.assertEqual(app.session_state["_networth_email_send_id"], original_id)
            self.assertEqual(send.call_count, 1)
            next(button for button in app.button if button.label == "SEND SNAPSHOT").click().run()
            self.assertEqual(send.call_args.kwargs["manual_id"], original_id)
            self.assertTrue(any("recipients changed" in warning.value for warning in app.warning))
            next(field for field in app.checkbox if field.label == "I checked delivery status and want to start a new email").check().run()
            self.assertEqual(app.session_state["_networth_email_send_id"], original_id)
            self.assertEqual(send.call_count, 2)
            next(button for button in app.button if button.label == "START NEW EMAIL").click().run()
            self.assertNotIn("_networth_email_send_id", app.session_state)
            self.assertNotIn("_networth_email_retry_review", app.session_state)
            self.assertEqual(send.call_count, 2)
            next(button for button in app.button if button.label == "SEND SNAPSHOT").click().run()
            self.assertFalse(app.exception)
            self.assertNotEqual(send.call_args.kwargs["manual_id"], original_id)
            self.assertEqual(send.call_args.kwargs["expected_recipients"], ["new@example.test"])
            self.assertFalse(any(button.label == "START NEW EMAIL" for button in app.button))

    def test_unconfirmed_delivery_does_not_rotate_on_rerun_recipient_or_sender_changes(self):
        self.store.state["email_settings"] = {"recipients": ["old@example.test"], "scheduled_enabled": False}
        sender = SimpleNamespace(from_email="sender@example.test")
        with self.configured() as app, patch("src.networth_ui.EmailConfig.from_runtime", return_value=sender), patch(
            "src.networth_ui.send_email_snapshot", return_value={"status": "unconfirmed"}
        ) as send:
            app.run()
            next(button for button in app.button if button.label == "SEND SNAPSHOT").click().run()
            original_id = app.session_state["_networth_email_send_id"]
            app.run()
            self.assertEqual(send.call_count, 1)
            sender.from_email = "changed-sender@example.test"
            next(field for field in app.text_area if field.label == "Recipients").set_value("changed@example.test")
            next(button for button in app.button if button.label == "SAVE EMAIL SETTINGS").click().run()
            self.assertEqual(app.session_state["_networth_email_send_id"], original_id)
            self.assertEqual(send.call_count, 1)
            self.assertTrue(next(button for button in app.button if button.label == "START NEW EMAIL").disabled)
            next(field for field in app.checkbox if field.label == "I checked delivery status and want to start a new email").check().run()
            self.assertEqual(app.session_state["_networth_email_send_id"], original_id)
            self.assertEqual(send.call_count, 1)
            next(button for button in app.button if button.label == "SEND SNAPSHOT").click().run()
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.kwargs["manual_id"], original_id)
            self.assertEqual(send.call_args.kwargs["expected_recipients"], ["changed@example.test"])
            self.assertEqual(app.session_state["_networth_email_send_id"], original_id)
            self.assertTrue(next(button for button in app.button if button.label == "START NEW EMAIL").disabled)

    def test_known_in_progress_delivery_keeps_same_id_and_does_not_offer_reset(self):
        self.store.state["email_settings"] = {"recipients": ["saved@example.test"], "scheduled_enabled": False}
        sender = SimpleNamespace(from_email="sender@example.test")
        with self.configured() as app, patch("src.networth_ui.EmailConfig.from_runtime", return_value=sender), patch(
            "src.networth_ui.send_email_snapshot", side_effect=[NetworthError("Temporary failure"), {"status": "in_progress"}]
        ) as send:
            app.run()
            next(button for button in app.button if button.label == "SEND SNAPSHOT").click().run()
            original_id = app.session_state["_networth_email_send_id"]
            self.assertTrue(any(button.label == "START NEW EMAIL" for button in app.button))
            next(button for button in app.button if button.label == "SEND SNAPSHOT").click().run()
            self.assertEqual(send.call_args.kwargs["manual_id"], original_id)
            self.assertEqual(app.session_state["_networth_email_send_id"], original_id)
            self.assertFalse(any(button.label == "START NEW EMAIL" for button in app.button))
            self.assertTrue(any("already in progress" in message.value for message in app.info))


class NetworthCustomEmailScheduleTests(unittest.TestCase):
    configured = NetworthResilienceTests.configured

    def setUp(self):
        NetworthResilienceTests.setUp(self)
        self.store.state["selected_accounts"] = ["a"]

    def save_button(self, app):
        return next(button for button in app.button if button.label == "SAVE EMAIL SETTINGS")

    def test_once_date_and_minute_save_explicitly_and_restore_after_reopen(self):
        before = self.store.read_state()
        with self.configured() as app, patch("src.networth_ui.EmailConfig.from_runtime", return_value=None), patch(
            "src.networth_ui.sync_networth"
        ) as sync, patch("src.networth_ui.send_email_snapshot") as send:
            app.run()
            app.selectbox(key="networth_email_mode").select("Once").run()
            self.assertNotIn("email_settings", self.store.state)
            app.text_area(key="networth_email_recipients").set_value("reader@example.test")
            app.checkbox(key="networth_email_enabled").check()
            app.date_input(key="networth_email_start_date").set_value(date(2030, 1, 2))
            app.time_input(key="networth_email_time").set_value(time(9, 17))
            self.save_button(app).click().run()
            self.assertFalse(app.exception)
            settings = self.store.state["email_settings"]
            self.assertEqual(settings["recipients"], ["reader@example.test"])
            self.assertTrue(settings["scheduled_enabled"])
            self.assertEqual({key: value for key, value in settings["schedule"].items() if key != "active_from"},
                             {"mode": "once", "start_date": "2030-01-02", "time": "09:17"})
            self.assertIsNotNone(datetime.fromisoformat(settings["schedule"]["active_from"].replace("Z", "+00:00")).tzinfo)
            self.assertEqual(app.time_input(key="networth_email_time").value, time(9, 17))
            self.assertTrue(any("Next email (ET):" in value.value and "09:17 AM EST" in value.value for value in app.caption))
            self.assertTrue(any("every 10 minutes" in value.value and "GitHub" in value.value for value in app.caption))
            self.assertEqual(self.store.state["accounts"], before["accounts"])
            self.assertEqual(self.store.state["preferences"], before["preferences"])
            sync.assert_not_called()
            send.assert_not_called()
        with self.configured() as reopened, patch("src.networth_ui.EmailConfig.from_runtime", return_value=None):
            reopened.run()
            self.assertEqual(reopened.selectbox(key="networth_email_mode").value, "Once")
            self.assertEqual(reopened.date_input(key="networth_email_start_date").value, date(2030, 1, 2))
            self.assertEqual(reopened.time_input(key="networth_email_time").value, time(9, 17))

    def test_interval_controls_save_days_without_irrelevant_weekdays(self):
        with self.configured() as app, patch("src.networth_ui.EmailConfig.from_runtime", return_value=None):
            app.run()
            app.selectbox(key="networth_email_mode").select("Every N days").run()
            app.text_area(key="networth_email_recipients").set_value("reader@example.test")
            app.checkbox(key="networth_email_enabled").check()
            app.date_input(key="networth_email_start_date").set_value(date(2030, 1, 2))
            app.time_input(key="networth_email_time").set_value(time(18, 43))
            app.number_input(key="networth_email_interval").set_value(3)
            self.save_button(app).click().run()
            self.assertFalse(app.exception)
            schedule = self.store.state["email_settings"]["schedule"]
            self.assertEqual(schedule["interval_days"], 3)
            self.assertEqual(schedule["time"], "18:43")
            self.assertNotIn("weekdays", schedule)
            self.assertFalse(any(field.label == "Days of week" for field in app.multiselect))

    def test_weekday_schedule_rejects_empty_days_then_saves_selected_days(self):
        original = {"recipients": ["saved@example.test"], "scheduled_enabled": True}
        self.store.state["email_settings"] = deepcopy(original)
        with self.configured() as app, patch("src.networth_ui.EmailConfig.from_runtime", return_value=None):
            app.run()
            app.selectbox(key="networth_email_mode").select("Selected weekdays").run()
            app.date_input(key="networth_email_start_date").set_value(date(2030, 1, 2))
            app.time_input(key="networth_email_time").set_value(time(7, 26))
            app.multiselect(key="networth_email_weekdays").set_value([])
            self.save_button(app).click().run()
            self.assertFalse(app.exception)
            self.assertEqual(self.store.state["email_settings"], original)
            self.assertTrue(any("weekday" in value.value for value in app.warning))
            app.multiselect(key="networth_email_weekdays").set_value(["Thu", "Mon"])
            self.save_button(app).click().run()
            self.assertEqual(self.store.state["email_settings"]["schedule"]["weekdays"], [0, 3])
            self.assertEqual(self.store.state["email_settings"]["schedule"]["time"], "07:26")

    def test_activation_changes_only_for_new_reenabled_or_edited_custom_timing(self):
        schedule = {"mode": "interval", "start_date": "2030-01-02", "time": "09:17", "interval_days": 3}
        moments = [datetime(2026, 12, 8, hour, 0, tzinfo=timezone.utc) for hour in (12, 13, 14, 15, 16)]
        with patch("src.networth_ui.datetime") as clock:
            clock.now.side_effect = moments
            networth_ui._save_email_settings(self.store, "first@example.test", False, schedule)
            activation = self.store.state["email_settings"]["schedule"]["active_from"]
            self.assertEqual(activation, "2026-12-08T12:00:00Z")
            networth_ui._save_email_settings(self.store, "second@example.test", False, schedule)
            self.assertEqual(self.store.state["email_settings"]["schedule"]["active_from"], activation)
            networth_ui._save_email_settings(self.store, "second@example.test", True, schedule)
            self.assertEqual(self.store.state["email_settings"]["schedule"]["active_from"], "2026-12-08T14:00:00Z")
            networth_ui._save_email_settings(self.store, "third@example.test", True, schedule)
            self.assertEqual(self.store.state["email_settings"]["schedule"]["active_from"], "2026-12-08T14:00:00Z")
            networth_ui._save_email_settings(self.store, "third@example.test", True, {**schedule, "time": "10:17"})
            self.assertEqual(self.store.state["email_settings"]["schedule"]["active_from"], "2026-12-08T16:00:00Z")

    def test_legacy_save_merges_current_unknown_settings_and_preserves_delivery_state(self):
        self.store.state["email_settings"] = {"recipients": ["old@example.test"], "scheduled_enabled": False,
                                              "future_setting": {"preserved": True}}
        self.store.state["email_deliveries"] = {"synthetic": {"status": "sent"}}
        original = self.store.update_state

        def concurrent(callback):
            self.store.state["email_settings"]["concurrent_setting"] = "kept"
            self.store.state["preferences"]["a"]["nickname"] = "Concurrent nickname"
            return original(callback)

        with patch.object(self.store, "update_state", side_effect=concurrent):
            networth_ui._save_email_settings(self.store, "new@example.test", True, {"mode": "after_pull"})
        self.assertEqual(self.store.state["email_settings"], {"recipients": ["new@example.test"],
            "scheduled_enabled": True, "future_setting": {"preserved": True}, "concurrent_setting": "kept"})
        self.assertEqual(self.store.state["email_deliveries"], {"synthetic": {"status": "sent"}})
        self.assertEqual(self.store.state["preferences"]["a"]["nickname"], "Concurrent nickname")

    def test_invalid_custom_dates_times_intervals_and_recipients_do_not_write(self):
        base = {"mode": "once", "start_date": "2030-01-02", "time": "09:17"}
        invalid = [{**base, "start_date": "2030-02-30"}, {**base, "time": "25:00"},
                   {**base, "mode": "weekly", "weekdays": []}]
        invalid += [{**base, "mode": "interval", "interval_days": value} for value in (0, 366, 1.5, True)]
        before = self.store.read_state()
        with patch.object(self.store, "update_state", wraps=self.store.update_state) as write:
            for schedule in invalid:
                with self.subTest(schedule=schedule), self.assertRaises(NetworthError):
                    networth_ui._save_email_settings(self.store, "reader@example.test", True, schedule)
            for recipients in ("", "not-an-address"):
                with self.subTest(recipients=recipients), self.assertRaises(NetworthError):
                    networth_ui._save_email_settings(self.store, recipients, True, base)
            write.assert_not_called()
        self.assertEqual(self.store.state, before)

    def test_saved_custom_settings_refresh_in_same_session_without_implicit_save(self):
        self.store.state["email_settings"] = {"recipients": ["saved@example.test"], "scheduled_enabled": True,
            "schedule": {"mode": "interval", "start_date": "2030-01-02", "time": "09:17", "interval_days": 3,
                         "active_from": "2026-12-08T12:00:00Z"}}
        with self.configured() as app, patch("src.networth_ui.EmailConfig.from_runtime", return_value=None), patch.object(
            self.store, "update_state", wraps=self.store.update_state
        ) as write:
            app.run()
            self.assertEqual(app.number_input(key="networth_email_interval").value, 3)
            self.store.state["email_settings"] = {"recipients": ["changed@example.test"], "scheduled_enabled": False,
                "schedule": {"mode": "weekly", "start_date": "2030-02-04", "time": "14:02", "weekdays": [1, 4],
                             "active_from": "2026-12-08T12:00:00Z"}}
            app.run()
            self.assertEqual(app.selectbox(key="networth_email_mode").value, "Selected weekdays")
            self.assertEqual(app.text_area(key="networth_email_recipients").value, "changed@example.test")
            self.assertFalse(app.checkbox(key="networth_email_enabled").value)
            self.assertEqual(app.multiselect(key="networth_email_weekdays").value, ["Tue", "Fri"])
            self.assertEqual(app.time_input(key="networth_email_time").value, time(14, 2))
            write.assert_not_called()

    def test_custom_email_with_balance_auto_off_keeps_manual_send_without_plaid_pull(self):
        self.store.state["schedule_enabled"] = False
        self.store.state["email_settings"] = {"recipients": ["saved@example.test"], "scheduled_enabled": True,
            "schedule": {"mode": "once", "start_date": "2030-01-02", "time": "09:17",
                         "active_from": "2026-12-08T12:00:00Z"}}
        sender = SimpleNamespace(from_email="sender@example.test")
        with self.configured() as app, patch("src.networth_ui.EmailConfig.from_runtime", return_value=sender), patch(
            "src.networth_ui.send_email_snapshot", return_value={"status": "sent", "count": 1}
        ) as send, patch("src.networth_ui.sync_networth") as sync:
            app.run()
            self.assertTrue(any("Next email (ET):" in value.value for value in app.caption))
            self.assertFalse(next(button for button in app.button if button.label == "SEND SNAPSHOT").disabled)
            send.assert_not_called()
            next(button for button in app.button if button.label == "SEND SNAPSHOT").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(send.call_args.kwargs["expected_recipients"], ["saved@example.test"])
            self.assertFalse(self.store.state["schedule_enabled"])
            sync.assert_not_called()


class NetworthScheduleSwitchTests(unittest.TestCase):
    configured = NetworthResilienceTests.configured

    def setUp(self):
        NetworthResilienceTests.setUp(self)
        self.store.state["selected_accounts"] = ["a"]

    def test_existing_ledger_defaults_on_without_writing_or_pulling(self):
        with self.configured() as app, patch.object(self.store, "update_state", wraps=self.store.update_state) as write, patch(
            "src.networth_ui.sync_networth"
        ) as sync:
            app.run()
            self.assertFalse(app.exception)
            self.assertTrue(app.toggle(key="networth_auto_pull").value)
            captions = " ".join(value.value for value in app.caption)
            self.assertIn("OFF · Manual sync only", captions)
            self.assertIn("AUTO PULL · 12 noon ET daily", captions)
            self.assertNotIn("9 AM", captions)
            self.assertNotIn("10 PM", captions)
            write.assert_not_called()
            sync.assert_not_called()

    def test_off_and_on_persist_across_visits_without_changing_accounts(self):
        before = self.store.read_state()
        with self.configured() as app, patch("src.networth_ui.sync_networth") as sync:
            app.run()
            app.toggle(key="networth_auto_pull").set_value(False).run()
            self.assertFalse(app.exception)
            self.assertEqual(self.store.state, {**before, "schedule_enabled": False})
            self.assertFalse(next(button for button in app.button if button.label == "SYNC NOW").disabled)
            sync.assert_not_called()
        with self.configured() as reopened, patch("src.networth_ui.sync_networth") as sync:
            reopened.run()
            self.assertFalse(reopened.toggle(key="networth_auto_pull").value)
            reopened.toggle(key="networth_auto_pull").set_value(True).run()
            self.assertTrue(self.store.state["schedule_enabled"])
            self.assertEqual(self.store.state["accounts"], before["accounts"])
            self.assertEqual(self.store.state["preferences"], before["preferences"])
            sync.assert_not_called()

    def test_manual_sync_remains_available_while_automatic_pulls_are_off(self):
        self.store.state["schedule_enabled"] = False
        with self.configured() as app, patch("src.networth_ui.sync_networth", return_value=self.store.read_state()) as sync:
            app.run()
            next(button for button in app.button if button.label == "SYNC NOW").click().run()
            self.assertFalse(app.exception)
            sync.assert_called_once()
            self.assertNotIn("scheduled_slot", sync.call_args.kwargs)
            self.assertFalse(self.store.state["schedule_enabled"])

    def test_failed_save_restores_persisted_switch_without_losing_preferences(self):
        before = self.store.read_state()
        with self.configured() as app, patch("src.networth_ui.sync_networth") as sync:
            app.run()
            self.store.fail_next_save = True
            app.toggle(key="networth_auto_pull").set_value(False).run()
            self.assertFalse(app.exception)
            self.assertEqual(self.store.state, before)
            self.assertTrue(app.toggle(key="networth_auto_pull").value)
            self.assertTrue(any("Could not save the pull schedule" in value.value for value in app.warning))
            sync.assert_not_called()

    def test_rerender_uses_other_sessions_saved_setting_without_overwriting_it(self):
        revision = networth_ui._refresh_revision(self.store.state)
        with self.configured() as app, patch.object(self.store, "update_state", wraps=self.store.update_state) as write:
            app.run()
            self.store.state["schedule_enabled"] = False
            self.assertNotEqual(networth_ui._refresh_revision(self.store.state), revision)
            app.run()
            self.assertFalse(app.toggle(key="networth_auto_pull").value)
            self.assertFalse(self.store.state["schedule_enabled"])
            write.assert_not_called()

    def test_off_has_zero_scheduled_cost_but_retains_manual_pull_estimate(self):
        state = {"items": {"one": {}, "two": {}}, "schedule_enabled": False,
                 "pricing": {"balance_request_usd": .05}}
        self.assertEqual(networth_ui._pull_cost_summary(state),
                         "Estimated full pull: $0.1000 · 2 requests × $0.0500 · $0.00/day automatically · auto pull off")
        state.pop("pricing")
        self.assertEqual(networth_ui._pull_cost_summary(state),
                         "2 Balance requests per full pull · rate not configured · auto pull off")


if __name__ == "__main__":
    unittest.main()
