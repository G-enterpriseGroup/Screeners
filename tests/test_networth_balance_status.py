"""Pure production-helper checks; Streamlit integration is tested separately."""

import ast
from collections.abc import Mapping
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import html
import math
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class StatementOutput:
    def __init__(self):
        self.markup = []
        self.captions = []
        self.warnings = []

    def html(self, value):
        self.markup.append(value)

    def caption(self, value):
        self.captions.append(value)

    def warning(self, value):
        self.warnings.append(value)


def production_helpers():
    """Run the actual pure helpers without initializing Streamlit or providers."""
    namespace = {
        "Mapping": Mapping, "Decimal": Decimal, "InvalidOperation": InvalidOperation,
        "html": html, "math": math,
    }
    owners = {
        "src/networth.py": {"_number", "default_classification", "balance_sheet"},
        "src/networth_ui.py": {
            "_balance_status", "_balance_status_html", "_account_label", "_statement_rows",
            "_statement_html", "_render_statement",
        },
    }
    for relative, names in owners.items():
        path = ROOT / relative
        tree = ast.parse(path.read_text(encoding="utf-8"))
        helpers = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
        if {node.name for node in helpers} != names:
            raise AssertionError("Production helper missing from " + relative)
        exec(compile(ast.Module(body=helpers, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


def account(account_id, value, classification):
    return {
        "account_id": account_id, "name": "Synthetic " + account_id, "current": value,
        "classification": classification, "currency": "USD",
    }


class NetworthBalanceStatusWordingTests(unittest.TestCase):
    def setUp(self):
        self.helpers = production_helpers()
        self.accounts = [account("cash", 100, "Asset"), account("debt", 20, "Liability"),
                         account("capital", 75, "Equity")]

    def statement_amounts(self, accounts):
        return {row["label"]: row["amount"]
                for row in self.helpers["_statement_rows"](accounts, {}, "USD")}

    def test_positive_gap_is_unallocated_equity_while_statement_totals_agree(self):
        markup = self.helpers["_balance_status_html"](self.accounts, "USD")
        amounts = self.statement_amounts(self.accounts)
        self.assertIn("UNALLOCATED EQUITY · USD +5.00", markup)
        self.assertIn("nw-check-unbalanced", markup)
        self.assertNotIn("OUT OF BALANCE", markup)
        self.assertIn("including the unallocated remainder", markup)
        self.assertEqual(amounts["Unallocated equity"], 5)
        self.assertEqual(amounts["Total Equity:"], 80)
        self.assertEqual(amounts["Total Liabilities & Equity:"], amounts["Total Assets:"])

    def test_negative_gap_remains_a_visible_allocation_warning(self):
        self.accounts[2]["current"] = 100
        markup = self.helpers["_balance_status_html"](self.accounts, "USD")
        amounts = self.statement_amounts(self.accounts)
        self.assertIn("EQUITY ALLOCATION GAP · USD -20.00", markup)
        self.assertIn("nw-check-unbalanced", markup)
        self.assertNotIn("✓ BALANCED", markup)
        self.assertEqual(amounts["Unallocated equity"], -20)
        self.assertEqual(amounts["Total Liabilities & Equity:"], amounts["Total Assets:"])

    def test_calculated_and_incomplete_values_are_not_falsely_verified(self):
        calculated = self.helpers["_balance_status_html"](self.accounts[:2], "USD")
        self.assertIn("EQUITY CALCULATED", calculated)
        self.assertNotIn("✓ BALANCED", calculated)
        self.accounts[0].update(current=None, stale=True)
        incomplete = self.helpers["_balance_status_html"](self.accounts, "USD")
        self.assertIn("CHECK INCOMPLETE", incomplete)
        self.assertIn("saved balances", incomplete)
        self.assertNotIn("UNALLOCATED EQUITY · USD", incomplete)
        self.assertNotIn("✓ BALANCED", incomplete)

    def test_brokerage_hint_explains_classification_without_counting_it_twice(self):
        accounts = self.accounts[:2] + [account("brokerage", 200, "Equity")]
        before = deepcopy(accounts)
        output = StatementOutput()
        self.helpers["st"] = output
        self.helpers["_render_statement"](accounts, {}, key="synthetic")
        self.assertTrue(any("Brokerage and stock accounts belong in Assets" in text for text in output.captions))
        amounts = self.statement_amounts(accounts)
        self.assertEqual(amounts["Total Assets:"], 100)
        self.assertEqual(amounts["Total Equity:"], 80)
        self.assertEqual(amounts["Unallocated equity"], -120)
        self.assertEqual(accounts, before)


if __name__ == "__main__":
    unittest.main()
