"""Synthetic read-only fixed-income accounting and evidence-boundary regressions."""

from datetime import date
import unittest

from src.fixed_income import account_label, build_report, default_account, format_summary, instrument_rows


TODAY = date(2026, 12, 10)
MATURITY = date(2027, 12, 10)


def position(symbol="123456AB7", **values):
    return {"Product": {"symbol": symbol, "securityType": "BOND", "securitySubType": "CD"},
            "symbolDescription": "Example Bank CD 4.00% 12/10/2027", "principalAmount": 10000,
            "marketValue": 9900, "totalCost": 10000, "totalGain": -100, **values}


def transaction(identifier, action, amount, symbol="", description="", security=""):
    return {"transactionId": identifier, "transactionDate": 1796907600000, "amount": amount,
            "description": description,
            "brokerage": {"transactionType": action, "paymentCurrency": "USD",
                          "Product": {"symbol": symbol, "securityType": security}}}


def report(rows=(), positions=(), terms=(), balance=None):
    return build_report(list(rows), list(positions), balance if balance is not None else {"Computed": {"cashBalance": 1200}},
                        list(terms), as_of=TODAY, covered_from=date(2024, 12, 10), covered_through=TODAY)


class FixedIncomeTests(unittest.TestCase):
    def test_unique_parminder_default_and_explicit_no_match(self):
        accounts = [{"accountName": "Raj", "accountId": "125474", "accountIdKey": "raj"},
                    {"accountDesc": "PARMINDER IRA", "accountId": "123456", "accountIdKey": "client"}]
        self.assertEqual(default_account(accounts), "client")
        self.assertEqual(default_account(accounts[:1]), "")
        self.assertEqual(default_account(accounts + [{"accountName": "Parminder", "accountIdKey": "second"}]), "")
        self.assertEqual(default_account([{"accountName": "NotParminder", "accountIdKey": "no"}]), "")
        self.assertEqual(account_label(accounts[1]), "PARMINDER IRA // ••••3456")

    def test_description_terms_and_no_quantity_or_cost_as_principal(self):
        raw = position()
        raw.pop("principalAmount")
        raw["quantity"] = 10
        row = instrument_rows([], [raw])[0]
        self.assertEqual(row["coupon"], 4)
        self.assertEqual(row["maturity"], MATURITY)
        self.assertIsNone(row["principal"])
        result = report(positions=[raw])
        self.assertIsNone(result["principal"])
        self.assertIsNone(result["projected_value"])

    def test_signed_interest_reversal_corrections_and_maturity_projection(self):
        rows = [transaction(1, "INTEREST", 450, "123456AB7"),
                transaction(1, "INTEREST", 400, "123456AB7"),
                transaction(2, "INTEREST REVERSAL", -20, "123456AB7")]
        result = report(rows, [position()])
        self.assertEqual(result["paid_cd_interest"], 380)
        self.assertEqual(result["remaining_cd_interest"], 400)
        self.assertEqual(result["projected_value"], 11600)
        self.assertEqual(result["unrealized_gain_loss"], -100)
        self.assertEqual(result["instruments"][0]["interest_basis"],
                         "Simple ACT/365 estimate from report date; excludes accrued interest")
        self.assertNotEqual(result["projected_value"], 11980)

    def test_contributions_exclude_reinvested_redemption_and_trade_cash(self):
        rows = [transaction(1, "TRANSFER", 50000, description="ACH DEPOSIT"),
                transaction(2, "DEPOSIT REVERSAL", -1000),
                transaction(3, "TRANSFER", -500, description="ACH WITHDRAWL"),
                transaction(4, "WITHDRAWAL REVERSAL", 100),
                transaction(5, "REDEMPTION", 25000, "123456AB7", security="BOND"),
                transaction(6, "SELL", 1000, "AAPL", security="EQ"),
                transaction(7, "BUY", -25000, "123456AB7", security="BOND")]
        result = report(rows)
        self.assertEqual(result["deposits"], 49000)
        self.assertEqual(result["withdrawals"], 400)
        self.assertEqual(result["net_deposits"], 48600)

    def test_stock_and_etf_dividends_excluded_cash_and_government_separate(self):
        treasury = {"Product": {"symbol": "912345AB7", "securityType": "BOND"}, "description": "US TREASURY"}
        rows = [transaction(1, "INTEREST", 20, "912345AB7", "US TREASURY", "BOND"),
                transaction(2, "INTEREST", 3, description="CASH INTEREST SWEEP"),
                transaction(3, "DIVIDEND", 9, "AAPL", "Dividend", "EQ"),
                transaction(4, "DIVIDEND", 8, "BND", "Bond ETF interest", "ETF"),
                transaction(5, "DIVIDEND", 7, "MMKT", security="MMF")]
        result = report(rows, [treasury])
        self.assertEqual(result["government_interest"], 20)
        self.assertEqual(result["cash_interest"], 10)
        self.assertEqual(result["paid_cd_interest"], 0)
        self.assertEqual(len(result["instruments"]), 1)
        self.assertIsNone(result["projected_value"])

    def test_exact_cusip_description_match_and_ambiguous_unmatched_interest(self):
        rows = [transaction(1, "INTEREST", 100, description="INTEREST 123456AB7"),
                transaction(2, "INTEREST", 999, description="Example Bank INTEREST"),
                transaction(3, "INTEREST", 999, description="123456AB7 987654AB7 INTEREST")]
        result = report(rows, [position(), position("987654AB7")])
        self.assertEqual(result["paid_cd_interest"], 100)
        self.assertEqual(result["unmatched_interest"], 1998)
        self.assertTrue(any("Unmatched" in warning for warning in result["warnings"]))

    def test_current_principal_never_inherited_from_historical_purchase(self):
        current = position()
        current.pop("principalAmount")
        purchase = transaction(1, "BUY", -25000, "123456AB7", security="BOND")
        purchase["principalAmount"] = 25000
        result = report([purchase], [current])
        self.assertIsNone(result["principal"])

    def test_reviewed_exact_terms_and_interest_estimate_override(self):
        terms = [{"id": "123456AB7", "principal": 5000, "coupon": 5, "maturity": "2027-06-01", "remaining_interest": 123.45},
                 {"id": "unrelated", "principal": 999999}]
        result = report(positions=[position()], terms=terms)
        row = result["instruments"][0]
        self.assertEqual(row["principal"], 5000)
        self.assertEqual(row["maturity"], date(2027, 6, 1))
        self.assertEqual(row["interest_basis"], "Reviewed estimate")
        self.assertEqual(result["projected_value"], 6323.45)

    def test_invalid_review_values_remain_unknown_and_no_metadata_evidence(self):
        raw = position()
        raw.pop("principalAmount")
        raw["metadata"] = {"principalAmount": 99999, "couponRate": 55}
        terms = [{"id": "123456AB7", "principal": -10, "coupon": float("nan"), "remaining_interest": True}]
        result = report(positions=[raw], terms=terms)
        self.assertIsNone(result["principal"])
        self.assertIsNone(result["remaining_interest"])
        self.assertIsNone(result["instruments"][0]["coupon"])

    def test_passed_maturity_does_not_claim_payment_or_matured_status(self):
        result = report(positions=[position(maturityDate="2026-01-01")])
        self.assertEqual(result["instruments"][0]["status"], "Maturity passed / payment unconfirmed")
        self.assertIsNone(result["remaining_cd_interest"])
        self.assertIsNone(result["projected_value"])
        historical = report([transaction(1, "REDEMPTION", 10000, "123456AB7", "Example CD", "BOND")])
        self.assertEqual(historical["instruments"][0]["status"], "Redeemed")

    def test_complete_totals_zero_preserved_and_partial_totals_unknown(self):
        row = position(totalGain=0)
        result = report(positions=[row], balance={"BalanceResponse": {"Computed": {"cashBalance": 0, "netCash": 999}}})
        self.assertEqual(result["cash"], 0)
        self.assertEqual(result["unrealized_gain_loss"], 0)
        broken = position("987654AB7")
        broken.pop("marketValue")
        broken.pop("totalGain")
        result = report(positions=[row, broken])
        self.assertIsNone(result["fixed_income_value"])
        self.assertIsNone(result["unrealized_gain_loss"])

    def test_foreign_income_excluded_and_mixed_account_client_text_is_honest(self):
        row = transaction(1, "INTEREST", 500, "123456AB7")
        row["brokerage"]["paymentCurrency"] = "CAD"
        result = report([row], [position(), {"Product": {"symbol": "AAPL", "securityType": "EQ"}, "marketValue": 100000}])
        self.assertEqual(result["fixed_income_value"], 9900)
        self.assertIsNone(result["paid_cd_interest"])
        text = format_summary(result, "Example Client")
        self.assertIn("4.00%", text)
        self.assertIn("Dec 10, 2027", text)
        self.assertIn("Account cash", text)
        self.assertIn("earlier deposits and interest may be unavailable", text)
        self.assertIn("excludes already accrued interest", text)
        self.assertIn("not allocated exclusively", text)
        self.assertIn("non-USD", text)

    def test_combined_redemption_never_counts_principal_as_interest(self):
        row = transaction(1, "REDEMPTION", 10400, "123456AB7", "CD matured principal and interest", "BOND")
        result = report([row], [position()])
        self.assertIsNone(result["paid_cd_interest"])
        self.assertIsNone(result["instruments"][0]["paid_interest"])
        self.assertTrue(any("Principal-bearing" in warning for warning in result["warnings"]))
        row["brokerage"]["interestAmount"] = 400
        result = report([row], [position()])
        self.assertEqual(result["paid_cd_interest"], 400)
        self.assertEqual(result["deposits"], 0)

    def test_explicit_foreign_positions_are_not_dollar_valued(self):
        foreign = position("987654AB7", Complete={"currency": "CAD"})
        result = report(positions=[position(), foreign])
        self.assertIsNone(result["principal"])
        self.assertIsNone(result["fixed_income_value"])
        self.assertIsNone(result["projected_value"])
        self.assertEqual(len(result["instruments"]), 1)
        self.assertTrue(any("non-USD/conflicting-currency holdings" in warning for warning in result["warnings"]))

    def test_date_and_coupon_description_ambiguity_requires_review(self):
        raw = position(symbolDescription="Example CD 4% yield 5% issued 12/10/2025 call 06/10/2026 mat 12/10/2027")
        row = instrument_rows([], [raw])[0]
        self.assertIsNone(row["coupon"])
        self.assertIsNone(row["maturity"])
        raw["symbolDescription"] = "Example CD COUPON 4% yield 5% issued 12/10/2025 MATURITY 12/10/2027"
        row = instrument_rows([], [raw])[0]
        self.assertEqual(row["coupon"], 4)
        self.assertEqual(row["maturity"], MATURITY)

    def test_per_unit_face_fields_and_non_fixed_type_aliases_are_not_total_par(self):
        raw = position()
        raw.pop("principalAmount")
        raw.update(faceValue=1000, parValue=1000, quantity=10)
        self.assertIsNone(instrument_rows([], [raw])[0]["principal"])
        for security in ("EQUITY_OPTION", "EQUITY_OPTN", "EQUITY_OPTION_ETF", "MUTUAL_FUND_MONEY_MARKET_FUND"):
            raw["Product"]["securityType"] = security
            self.assertEqual(instrument_rows([], [raw]), [])

    def test_action_separators_and_combined_current_value(self):
        rows = [transaction(1, "ACH_DEPOSIT", 500), transaction(2, "ACH-WITHDRAWAL", -100),
                transaction(3, "DIVIDEND_OR_INTEREST", 40, "123456AB7")]
        result = report(rows, [position()])
        self.assertEqual(result["deposits"], 500)
        self.assertEqual(result["withdrawals"], 100)
        self.assertEqual(result["paid_cd_interest"], 40)
        self.assertEqual(result["total_cd_interest"], 440)
        self.assertEqual(result["fixed_income_cash_value"], 11100)

    def test_foreign_balance_and_currency_conflicts_never_form_usd_totals(self):
        result = report(positions=[position()], balance={"BalanceResponse": {"currency": "CAD", "Computed": {"cashBalance": 1500}}})
        self.assertIsNone(result["cash"])
        self.assertIsNone(result["fixed_income_cash_value"])
        self.assertIsNone(result["projected_value"])
        deposit = transaction(1, "ACH_DEPOSIT", 500)
        deposit["brokerage"]["settlementCurrency"] = "CAD"
        result = report([deposit])
        self.assertIsNone(result["deposits"])
        self.assertIsNone(result["net_deposits"])

    def test_ambiguous_reversal_signs_require_confirmation(self):
        rows = [transaction(1, "INTEREST REVERSAL", 20, "123456AB7"),
                transaction(2, "DEPOSIT REVERSAL", 50), transaction(3, "WITHDRAWAL REVERSAL", -10)]
        result = report(rows, [position()])
        self.assertIsNone(result["paid_cd_interest"])
        self.assertIsNone(result["deposits"])
        self.assertIsNone(result["withdrawals"])

    def test_foreign_interest_with_exact_description_id_marks_cd_total_unknown(self):
        row = transaction(1, "INTEREST", 50, description="123456AB7 INTEREST")
        row["brokerage"]["paymentCurrency"] = "CAD"
        result = report([row], [position()])
        self.assertIsNone(result["paid_cd_interest"])
        self.assertIsNone(result["instruments"][0]["paid_interest"])

    def test_combined_redemption_reversal_validates_separate_interest_sign(self):
        row = transaction(1, "REDEMPTION REVERSAL", 10400, "123456AB7", "CD matured principal and interest", "BOND")
        row["brokerage"]["interestAmount"] = 400
        result = report([row], [position()])
        self.assertIsNone(result["paid_cd_interest"])
        self.assertIsNone(result["instruments"][0]["paid_interest"])
        self.assertTrue(any("ambiguous cash sign" in warning for warning in result["warnings"]))
        row["brokerage"]["interestAmount"] = -400
        result = report([row], [position()])
        self.assertEqual(result["paid_cd_interest"], -400)

    def test_generic_cash_transfer_types_require_external_cash_flow_evidence(self):
        rows = [transaction(1, "TRANSFER", 500, description="ACH DEPOSIT", security="UNKNOWN"),
                transaction(2, "TRANSFER", -100, description="ACH WITHDRAWAL", security="MOVE"),
                transaction(3, "TRANSFER IN", 200, security="WILDCARD"),
                transaction(4, "DIVIDEND", 900, description="BANK DEPOSIT PROGRAM", security="UNKNOWN"),
                transaction(5, "TRANSFER", 800, description="INTERNAL SWEEP DEPOSIT", security="MOVE"),
                transaction(6, "BUY", 700, description="DEPOSIT", security="UNKNOWN"),
                transaction(7, "TRANSFER IN", 600, "AAPL", security="MOVE"),
                transaction(8, "TRANSFER IN", 500, description="SECURITY TRANSFER IN", security="UNKNOWN"),
                transaction(9, "TRANSFER", 400, description="BANK DEPOSIT PROGRAM", security="UNKNOWN")]
        result = report(rows)
        self.assertEqual(result["deposits"], 700)
        self.assertEqual(result["withdrawals"], 100)
        self.assertEqual(result["net_deposits"], 600)


if __name__ == "__main__":
    unittest.main()
