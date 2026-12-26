"""Account isolation, coverage retention and real Streamlit Fixed Income rendering."""

from datetime import date
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from src import fixed_income_ui as ui
from src import tab_bar_v4 as nav


ROOT = Path(__file__).resolve().parents[1]


class Client:
    is_offline = False

    def __init__(self):
        self.calls = []
        self.fail = False

    def get_portfolio(self, account):
        self.calls.append(("portfolio", account))
        return [{"Product": {"symbol": "123456AB1", "securityType": "BOND"},
                 "symbolDescription": "AMERIS BANK CD 4.35% 07/16/2027", "principal": 25000,
                 "marketValue": 24990, "totalCost": 25000, "totalGain": -10}]

    def get_balance(self, account):
        self.calls.append(("balance", account))
        return {"BalanceResponse": {"Computed": {"cashBalance": 1047.79}}}

    def get_transactions(self, account, **kwargs):
        self.calls.append(("transactions", account, kwargs))
        if self.fail:
            raise RuntimeError("fixture failure")
        return [{"transactionId": "1", "transactionDate": 1775001600000,
                 "transactionType": "DEPOSIT", "amount": 25000}]


class SnapshotTest(unittest.TestCase):

    def test_message_preview_escapes_html_and_marks_subtotals_and_grand_value(self):
        text = ('Synthetic <script>alert("unsafe")</script> & client\n'
                'TOTAL INCOME PAID: $4.00\n'
                '💰 ESTIMATED PORTFOLIO\nAFTER DEC 10, 2027 MATURITY\n'
                '~$5.00 <img src=x onerror="unsafe">')
        html = ui._message_html(text)
        self.assertNotIn("<script>", html)
        self.assertNotIn("<img ", html)
        self.assertIn('&lt;script&gt;alert(&quot;unsafe&quot;)&lt;/script&gt; &amp; client', html)
        self.assertIn('<span class="fi-total">TOTAL INCOME PAID: $4.00</span>', html)
        self.assertIn('<span class="fi-grand-heading">💰 ESTIMATED PORTFOLIO</span>', html)
        self.assertIn('<span class="fi-grand-value">~$5.00 &lt;img', html)

    def test_source_export_contains_only_selected_financial_sources(self):
        import json
        snapshot = {"portfolio": [{"quantity": 10000}], "balance": {"Computed": {"cashBalance": 12}},
                    "history": {"rows": [{"transactionId": "fixture"}], "covered_from": date(2025, 1, 1),
                                "covered_through": date(2026, 12, 10), "synced_at": 123},
                    "portfolio_at": 124, "balance_at": 125, "token": "MUST-NOT-EXPORT",
                    "unrelated_account": {"amount": 999}}
        text = ui._source_export(snapshot, "Example account")
        result = json.loads(text)
        self.assertEqual(result["positions"], snapshot["portfolio"])
        self.assertEqual(result["balance"], snapshot["balance"])
        self.assertEqual(result["transactions"], snapshot["history"]["rows"])
        self.assertNotIn("MUST-NOT-EXPORT", text)
        self.assertNotIn("unrelated_account", text)

    def setUp(self):
        self.state = {}
        self.client = Client()
        self.fake_st = SimpleNamespace(session_state=self.state)

    def load(self, account="parminder", **kwargs):
        with patch.object(ui, "st", self.fake_st), patch.object(ui, "_archived_history", return_value=None):
            return ui._load_snapshot(self.client, "private-fixture", account, today=date(2026, 12, 10), **kwargs)

    def test_reruns_do_not_refetch_and_account_scope_is_separate(self):
        saved, errors = self.load()
        self.assertFalse(errors)
        self.assertEqual(len(self.client.calls), 3)
        self.load()
        self.assertEqual(len(self.client.calls), 3)
        self.load("raj")
        self.assertEqual(len(self.client.calls), 6)
        self.assertEqual(len(self.state), 2)
        self.assertEqual(saved["history"]["covered_through"], date(2026, 12, 10))

    def test_new_report_day_refreshes_recent_history_without_inventing_coverage(self):
        self.load()
        with patch.object(ui, "st", self.fake_st), patch.object(ui, "_archived_history", return_value=None):
            saved, errors = ui._load_snapshot(self.client, "private-fixture", "parminder", today=date(2026, 12, 11))
            self.assertFalse(errors)
            self.assertEqual(saved["history"]["covered_through"], date(2026, 12, 11))
            self.assertEqual(len([call for call in self.client.calls if call[0] == "transactions"]), 2)
            self.client.fail = True
            retained, errors = ui._load_snapshot(self.client, "private-fixture", "parminder", today=date(2026, 12, 12))
        self.assertTrue(errors)
        self.assertEqual(retained["history"]["covered_through"], date(2026, 12, 11))
        self.assertTrue(retained["history_error"])

    def test_failed_refresh_retains_history_and_checkpoint(self):
        saved, _ = self.load()
        self.client.fail = True
        refreshed, errors = self.load(force=True)
        self.assertTrue(errors)
        self.assertEqual(saved["history"], refreshed["history"])
        self.assertTrue(refreshed["history_error"])
        self.assertEqual(self.client.calls[-1][2]["start_date"], date(2026, 12, 3))

    def test_existing_archive_older_rows_are_retained_and_recent_corrections_win(self):
        archive = {"rows": [{"transactionId": "old", "amount": 5000},
                            {"transactionId": "1", "amount": 1}],
                   "covered_from": date(2020, 1, 1), "covered_through": date(2026, 12, 1), "synced_at": 1}
        with patch.object(ui, "st", self.fake_st), patch.object(ui, "_archived_history", return_value=archive):
            saved, errors = ui._load_snapshot(self.client, "private-fixture", "parminder", today=date(2026, 12, 10))
        self.assertFalse(errors)
        self.assertEqual(saved["history"]["covered_from"], date(2020, 1, 1))
        by_id = {row["transactionId"]: row for row in saved["history"]["rows"]}
        self.assertEqual(by_id["1"]["amount"], 25000)
        self.assertIn("old", by_id)

    def test_offline_does_not_call_transactions_and_marks_prior_values(self):
        self.client.is_offline = True
        saved, errors = self.load()
        self.assertEqual([call[0] for call in self.client.calls], ["portfolio", "balance"])
        self.assertTrue(saved["portfolio_stale"])
        self.assertTrue(errors)
        self.assertNotIn("history", saved)

    def test_later_restored_older_archive_adds_history_without_reverting_corrections(self):
        self.load()
        archive = {"rows": [{"transactionId": "old", "amount": 5000},
                            {"transactionId": "1", "amount": 1}],
                   "covered_from": date(2020, 1, 1), "covered_through": date(2026, 1, 1), "synced_at": 1}
        with patch.object(ui, "st", self.fake_st), patch.object(ui, "_archived_history", return_value=archive):
            saved, _ = ui._load_snapshot(self.client, "private-fixture", "parminder", today=date(2026, 12, 10))
        self.assertEqual(saved["history"]["covered_from"], date(2020, 1, 1))
        self.assertEqual(saved["history"]["covered_through"], date(2026, 12, 10))
        self.assertEqual({r["transactionId"]: r["amount"] for r in saved["history"]["rows"]}, {"old": 5000, "1": 25000})
        self.assertEqual(len(self.client.calls), 3)

    def test_review_estimates_expire_and_holding_changes_invalidate_manual_terms(self):
        defaults = [{"id": "CD", "principal": None, "coupon": 4, "remaining_interest": None}]
        saved = {"CD": {"values": {"principal": 10000, "remaining_interest": 125},
                        "position": "same", "estimate_date": "2026-12-10"}}
        terms, warnings = ui._reviewed_terms(defaults, saved, {"CD": "same"}, date(2026, 12, 10))
        self.assertEqual(terms[0]["remaining_interest"], 125)
        self.assertFalse(warnings)
        terms, _ = ui._reviewed_terms(defaults, saved, {"CD": "same"}, date(2026, 12, 11))
        self.assertIsNone(terms[0]["remaining_interest"])
        self.assertEqual(terms[0]["principal"], 10000)
        terms, warnings = ui._reviewed_terms(defaults, saved, {"CD": "changed"}, date(2026, 12, 10))
        self.assertIsNone(terms[0]["principal"])
        self.assertTrue(warnings)

    def test_disjoint_archive_and_broker_ranges_keep_visible_history_gap(self):
        archive = {"rows": [{"transactionId": "old", "amount": 5000}],
                   "covered_from": date(2020, 1, 1), "covered_through": date(2022, 1, 1), "synced_at": 1}
        with patch.object(ui, "st", self.fake_st), patch.object(ui, "_archived_history", return_value=archive):
            saved, errors = ui._load_snapshot(self.client, "private-fixture", "parminder", today=date(2026, 12, 10))
        self.assertEqual(len(saved["history"]["coverage_ranges"]), 2)
        self.assertTrue(any("History gap:" in message for message in errors))
        _, errors = self.load()
        self.assertTrue(any("History gap:" in message for message in errors))
        merged = ui._coverage_ranges(saved["history"], {"covered_from": date(2022, 1, 2), "covered_through": date(2025, 1, 1)})
        self.assertEqual(merged, [(date(2020, 1, 1), date(2026, 12, 10))])

    def test_explicit_empty_account_preference_is_preserved(self):
        self.state["widget"] = ""
        self.state["preference"] = "parminder"
        with patch.object(ui, "st", self.fake_st):
            ui._remember_account("preference", "widget")
        self.assertEqual(self.state["preference"], "")

    def test_saved_navigation_inserts_only_missing_fixed_income(self):
        migrated = nav._clean_order(["GEX", "ACQUISITION", "HOLDINGS"])
        self.assertEqual(migrated.index("FIXED INCOME"), migrated.index("ACQUISITION") + 1)
        self.assertEqual(nav._clean_order(migrated), migrated)
        explicit = nav._clean_order(["FIXED INCOME", "GEX", "ACQUISITION"])
        self.assertEqual(explicit[:2], ["BRIDGE", "FIXED INCOME"])


class FixedIncomeAppTest(unittest.TestCase):
    def test_default_copy_text_account_switch_and_explicit_empty_rerun(self):
        script = '''
import streamlit as st
from tests.test_fixed_income_ui import Client
from src.fixed_income_ui import render_fixed_income
st.session_state['etrade_accounts'] = [
 {'accountIdKey':'raj','accountName':'Raj Singh','accountId':'12345474'},
 {'accountIdKey':'parminder','accountName':'Parminder','accountId':'12341234'}]
if '_fixture_client' not in st.session_state:
 st.session_state['_fixture_client'] = Client()
render_fixed_income(st.session_state['_fixture_client'], vault_key='fixture')
'''
        with patch.object(ui, "_archived_history", return_value=None):
            app = AppTest.from_string(script, default_timeout=30).run()
            self.assertFalse(app.exception, [e.message for e in app.exception])
            self.assertEqual(app.selectbox[0].value, "parminder")
            self.assertIn("Parminder", app.text_area[0].value)
            self.assertIn("4.35", app.text_area[0].value)
            previews = [element.value for element in app.get("html") if 'class="fi-client-message"' in element.value]
            self.assertEqual(len(previews), 1)
            self.assertIn("Parminder", previews[0])
            app.number_input[0].set_value(20000)
            next(button for button in app.button if button.label == "UPDATE SUMMARY").click().run()
            self.assertFalse(app.exception, [e.message for e in app.exception])
            self.assertIn("$20,000.00", app.text_area[0].value)
            self.assertFalse(app.get("data_editor"))
            app.selectbox[0].set_value("raj").run()
            self.assertFalse(app.exception)
            self.assertIn("Raj Singh", app.text_area[0].value)
            self.assertNotIn("Parminder", app.text_area[0].value)
            app.selectbox[0].set_value("").run()
            self.assertFalse(app.exception)
            self.assertEqual(len(app.text_area), 0)
            app.run()
            self.assertEqual(app.selectbox[0].value, "")


    def test_clipboard_and_download_omit_footer_while_review_retains_source_notes(self):
        script = '''
import streamlit as st
from tests.test_fixed_income_ui import Client
from src.fixed_income_ui import render_fixed_income
st.session_state['etrade_accounts'] = [{'accountIdKey':'synthetic','accountName':'Parminder Synthetic','accountId':'00001234'}]
render_fixed_income(Client(), vault_key='synthetic-equations')
'''
        downloads = []
        native_download = ui.st.download_button
        def capture_download(label, data, *args, **kwargs):
            downloads.append((label, data))
            return native_download(label, data, *args, **kwargs)
        with (patch.object(ui, "_archived_history", return_value=None),
              patch.object(ui, "_copy_text") as copy,
              patch.object(ui.st, "download_button", side_effect=capture_download)):
            app = AppTest.from_string(script, default_timeout=30).run()
        self.assertFalse(app.exception, [e.message for e in app.exception])
        text = app.text_area[0].value
        self.assertEqual(copy.call_args.kwargs["data"], text)
        self.assertEqual(dict(downloads)["DOWNLOAD CLIENT TEXT"], text)
        for footer in ("Data:", "As of", "History:", "History synced", "ACT/365", "earlier deposits"):
            self.assertNotIn(footer, text)
        review = next(block for block in app.expander if block.label == "FIXED INCOME HOLDINGS + INTEREST REVIEW")
        notes = "\n".join(caption.value for caption in review.get("caption"))
        self.assertIn("History synced", notes)
        self.assertIn("History:", notes)
        self.assertIn("ACT/365 from settlement", notes)
        self.assertIn("earlier deposits and interest may be unavailable", notes)
        previews = [element.value for element in app.get("html") if 'class="fi-client-message"' in element.value]
        self.assertEqual(len(previews), 1)
        self.assertIn('class="fi-total"', previews[0])
        self.assertIn('class="fi-grand-heading"', previews[0])
        self.assertIn('class="fi-grand-value"', previews[0])


if __name__ == "__main__":
    unittest.main()
