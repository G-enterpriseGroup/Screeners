"""Synthetic read-only fixed-income accounting and evidence-boundary regressions."""

from datetime import date, datetime, timedelta, timezone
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
            "description": description, "postDate": 1796907600000,
            "brokerage": {"transactionType": action, "paymentCurrency": "USD",
                          "settlementDate": 1796907600000,
                          "Product": {"symbol": symbol, "securityType": security}}}


def report(rows=(), positions=(), terms=(), balance=None):
    return build_report(list(rows), list(positions), balance if balance is not None else {"Computed": {"cashBalance": 1200}},
                        list(terms), as_of=TODAY, covered_from=date(2024, 12, 10), covered_through=TODAY)


def capital_transaction(identifier, action, amount, symbol, quantity, description="", security="BOND"):
    row = transaction(identifier, action, amount, symbol, description, security)
    row["brokerage"]["quantity"] = quantity
    return row


def reconciled_book():
    rows = [transaction(1, "DEPOSIT", 1000),
            capital_transaction(2, "Bought", -1000, "987654AB7", 1000, "Synthetic Old CD 4.00 DUE 12/10/2026"),
            capital_transaction(3, "Redemption", 1000, "987654AB7", -1000),
            transaction(4, "Interest Income", 40, "987654AB7"),
            capital_transaction(5, "Bought", -100, "VRIG", 1, security="EQ"),
            capital_transaction(6, "Sold", 98, "VRIG", -1, security="EQ"),
            capital_transaction(7, "Bought", -900, "123456AB7", 900, "Synthetic New CD 4.00 DUE 12/10/2027"),
            capital_transaction(8, "Bought", -100, "SGOV", 1, security="EQ")]
    current = position(quantity=900, principalAmount=900, pricePaid=100, totalCost=900, marketValue=895, totalGain=-5)
    fund = {"Product": {"symbol": "SGOV", "securityType": "EQ"}, "quantity": 1,
            "totalCost": 100, "marketValue": 99, "totalGain": -1}
    return rows, [current, fund]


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
        historical = report([capital_transaction(1, "REDEMPTION", 10000, "123456AB7", -10000, "Example CD")])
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
        self.assertIn("Account Cash", text)
        self.assertNotIn("earlier deposits and interest may be unavailable", text)
        self.assertNotIn("ACT/365", text)
        self.assertTrue(any("not allocated exclusively" in warning for warning in result["warnings"]))
        self.assertTrue(any("non-USD" in warning for warning in result["warnings"]))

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

    def test_broker_bare_cd_coupon_requires_exact_valid_grammar(self):
        raw = position(symbolDescription="Synthetic Bank CD 4.25 DUE 06/15/2027 0")
        row = instrument_rows([], [raw])[0]
        self.assertEqual(row["issuer"], "Synthetic Bank")
        self.assertEqual(row["coupon"], 4.25)
        self.assertEqual(row["maturity"], date(2027, 6, 15))
        for text in ("Synthetic CD Rate:4250 27JN15", "Synthetic CD 4.25 DUE 99/99/2027",
                     "Synthetic CD 4.25 DUE 06/15/2027 CD 5.00 DUE 06/15/2027"):
            self.assertIsNone(instrument_rows([], [position(symbolDescription=text)])[0]["coupon"])

    def test_bare_current_cusip_inherits_exact_historical_cd_terms(self):
        current = {"Product": {"symbol": "123456AB7", "securityType": "BOND"},
                   "symbolDescription": "123456AB7", "quantity": 12000,
                   "pricePaid": 100, "totalCost": 12000, "marketValue": 11980}
        purchase = transaction(1, "BOUGHT", -12000, "123456AB7", "Synthetic Bank CD 4.25 DUE 06/15/2027 0", "BOND")
        result = report([purchase], [current])
        row = result["instruments"][0]
        self.assertEqual((row["kind"], row["issuer"], row["coupon"], row["principal"]), ("CD", "Synthetic Bank", 4.25, 12000))
        self.assertEqual(row["maturity"], date(2027, 6, 15))
        self.assertIsNotNone(result["projected_value"])
        current["Product"]["securitySubType"] = "CORPORATE"
        row = report([purchase], [current])["instruments"][0]
        self.assertEqual(row["kind"], "Bond")
        self.assertEqual(row["issuer"], "123456AB7")
        self.assertIsNone(row["coupon"])
        self.assertIsNone(row["principal"])
        current["Product"]["securityType"] = "EQ"
        self.assertFalse(any(row["held"] for row in report([purchase], [current])["instruments"]))

    def test_cd_face_quantity_needs_independent_percent_price_cost_reconciliation(self):
        raw = position(quantity=12000, pricePaid=101.5, totalCost=12180)
        raw.pop("principalAmount")
        self.assertEqual(instrument_rows([], [raw])[0]["principal"], 12000)
        for changes in ({"quantity": 12}, {"pricePaid": 1.015}, {"totalCost": 12000},
                        {"quantity": -12000}, {"pricePaid": None}, {"totalCost": None}):
            self.assertIsNone(instrument_rows([], [{**raw, **changes}])[0]["principal"])

    def test_online_account_transfers_are_transparent_funding_components(self):
        rows = [transaction(1, "Online Transfer", 9000, description="ACH DEPOSIT"),
                transaction(2, "Online Transfer", 1000, description="TRANSFER FROM XXXXX1111"),
                transaction(3, "Online Transfer", -200, description="TRANSFER TO XXXXX2222"),
                transaction(4, "Online Transfer", 800, description="TRNSFR MARGIN TO CASH"),
                transaction(5, "Online Transfer", 700, description="INTERNAL FUND TRANSFER FROM XXXXX1111"),
                transaction(6, "Online Transfer", 600, description="SECURITIES TRANSFER FROM XXXXX1111")]
        result = report(rows)
        self.assertEqual((result["deposits"], result["incoming_transfers"], result["outgoing_transfers"]), (9000, 1000, 200))
        self.assertEqual(result["total_funding"], 10000)
        self.assertEqual(result["total_outflows"], 200)
        self.assertEqual(result["net_funding"], 9800)
        text = format_summary(result, "Synthetic Client")
        self.assertIn("Total Deposits + Incoming Transfers: $10,000.00", text)
        self.assertIn("Deposits $9,000.00 + account transfers $1,000.00", text)

    def test_fund_description_is_not_an_unidentified_direct_treasury(self):
        rows = [transaction(1, "Dividend", 2, description="ISHARES SYNTHETIC TREASURY BND"),
                transaction(2, "Dividend", 3, description="SYNTHETIC BOND ETF")]
        result = report(rows)
        self.assertEqual(result["instruments"], [])
        self.assertEqual(result["government_interest"], 0)
        self.assertTrue(any("Unidentified fund" in warning for warning in result["warnings"]))

    def test_supported_fund_values_income_and_direct_maturity_estimate_stay_separate(self):
        fund = {"Product": {"symbol": "SGOV", "securityType": "EQ"}, "quantity": 2,
                "marketValue": 199, "totalCost": 200, "totalGain": -1}
        settled = transaction(2, "Dividend", 2.5, "SGOV", "Treasury fund", "EQ")
        settled["postDate"] = settled["brokerage"]["settlementDate"] = 1796907600000
        bond_fund = transaction(3, "Dividend", 1.5, "VRIG", "Variable rate fund", "EQ")
        bond_fund["postDate"] = bond_fund["brokerage"]["settlementDate"] = 1796907600000
        cd_interest = transaction(1, "INTEREST", 40, "123456AB7")
        result = report([cd_interest, settled, bond_fund], [position(), fund])
        self.assertEqual(result["fixed_income_value"], 10099)
        self.assertEqual(result["fund_market_value"], 199)
        self.assertEqual(result["principal"], 10000)
        self.assertEqual(result["unrealized_gain_loss"], -101)
        self.assertEqual(result["paid_cd_interest"], 40)
        self.assertEqual(result["paid_fund_distributions"], 4)
        self.assertEqual(result["treasury_fund_distributions"], 2.5)
        self.assertEqual(result["bond_fund_distributions"], 1.5)
        self.assertEqual(result["total_paid_income"], 44)
        self.assertEqual(result["projected_value"], 11600)
        text = format_summary(result, "Synthetic Client")
        self.assertNotIn("ACT/365", text)
        self.assertNotIn("future fund distributions assumed", text)
        self.assertNotIn("iShares 0-3 Month Treasury Bond ETF — coupon unavailable", text)

    def test_unposted_fund_duplicates_do_not_add_to_posted_income(self):
        rows = [transaction(1, "Dividend", 2.5, "SGOV", "Treasury fund", "EQ"),
                transaction(2, "Dividend", 2.5, description="ISHARES SYNTHETIC TREASURY BND"),
                transaction(3, "Dividend", 2.5, "SGOV", "Treasury fund", "EQ")]
        for row in rows:
            row["postDate"] = row["brokerage"]["settlementDate"] = 0
        rows[2]["postDate"] = rows[2]["brokerage"]["settlementDate"] = 1796907600000
        result = report(rows)
        self.assertEqual(result["paid_fund_distributions"], 2.5)
        self.assertEqual(len(result["instruments"]), 1)
        self.assertTrue(any("Unposted fund" in warning for warning in result["warnings"]))
        self.assertTrue(any("Unidentified fund" in warning for warning in result["warnings"]))

    def test_fund_review_cannot_create_fixed_principal_coupon_or_maturity(self):
        fund = {"Product": {"symbol": "SGOV", "securityType": "EQ"}, "marketValue": 199, "totalCost": 200}
        terms = [{"id": "SGOV", "kind": "CD", "principal": 50000, "coupon": 12,
                  "maturity": "2027-01-01", "remaining_interest": 900}]
        result = report(positions=[fund], terms=terms)
        row = result["instruments"][0]
        self.assertEqual(row["kind"], "Treasury fund")
        for field in ("principal", "coupon", "maturity", "remaining_interest", "estimated_remaining_interest"):
            self.assertIsNone(row[field])
        self.assertEqual(result["principal"], 0)
        self.assertEqual(result["projected_value"], 1200)

    def test_cd_history_orders_before_current_maturities_and_unclassified_funds_warn(self):
        past = capital_transaction(1, "Redemption", 1000, "987654AB7", -1000, "Synthetic Old Bank CD 3.00 DUE 01/01/2026")
        unknown_fund = {"Product": {"symbol": "FAKE", "securityType": "EQ"}, "symbolDescription": "SYNTHETIC BOND ETF", "marketValue": 1000}
        result = report([past], [position(), unknown_fund])
        self.assertEqual(result["instruments"][0]["id"], "987654AB7")
        self.assertEqual(result["fixed_income_value"], 9900)
        self.assertTrue(any("SGOV and VRIG only" in warning for warning in result["warnings"]))

    def test_client_text_is_compact_and_distinguishes_paid_from_estimated_interest(self):
        past = capital_transaction(1, "Redemption", 1000, "987654AB7", -1000, "Synthetic Old Bank CD 3.00 DUE 01/01/2026")
        paid = transaction(2, "INTEREST", 25, "987654AB7")
        result = report([past, paid], [position()])
        text = format_summary(result, "Synthetic Client")
        self.assertTrue(text.startswith("🟧 CD + Portfolio Summary\nSynthetic Client"))
        self.assertIn("Synthetic Old 3.00% — matured ✅ Jan 01, 2026", text)
        self.assertNotIn("redeemed", text.lower())
        self.assertNotIn("Synthetic Old Bank", text)
        self.assertIn("$25.00 interest paid ✅\n\nExample Bank 4.00%", text)
        self.assertIn("$25.00 interest paid", text)
        self.assertIn("CD Interest Paid: $25.00", text)
        self.assertNotIn("(net)", text)
        self.assertEqual(text.count("🟧"), 1)
        self.assertNotIn("🟩", text)
        self.assertIn("Upcoming CD Interest: Unavailable estimated unpaid at next maturity", text)
        self.assertNotIn("Final CD payment requires confirmed terms", text)
        self.assertNotIn("earlier deposits and interest may be unavailable", text)
        self.assertNotIn("Projected cash after", text)
        self.assertNotIn("Interest paid in loaded history", text)
        self.assertLessEqual(len(text.splitlines()), 52)

    def test_matured_cd_returned_principal_and_fully_closed_fund_cash_gain_reconcile(self):
        rows, positions = reconciled_book()
        result = report(rows, positions, balance={"Computed": {"cashBalance": 38}})
        old = next(row for row in result["instruments"] if row["id"] == "987654AB7")
        self.assertEqual(old["principal_returned"], 1000)
        self.assertEqual(old["redeemed_date"], TODAY)
        self.assertEqual(old["paid_interest"], 40)
        self.assertEqual(result["total_funding"], 1000)
        self.assertEqual(result["realized_gain_loss"], -2)
        self.assertEqual(result["total_gain_loss"], -8)
        self.assertEqual(result["reconciliation_expected"], 1032)
        self.assertEqual(result["reconciliation_difference"], 0)
        self.assertTrue(result["reconciled"])
        text = format_summary(result, "Synthetic Client")
        self.assertIn("$1,000.00 returned + $40.00 interest paid", text)
        self.assertIn("Deposit totals exclude reinvested CD principal", text)
        self.assertIn("Current balance:\n($1,000.00 + $40.00 - $8.00)\n= $1,032.00", text)

    def test_partial_open_sales_and_missing_opening_basis_do_not_guess_realized_gain(self):
        rows = [capital_transaction(1, "Bought", -200, "SGOV", 2, security="EQ"),
                capital_transaction(2, "Sold", 101, "SGOV", -1, security="EQ")]
        fund = {"Product": {"symbol": "SGOV", "securityType": "EQ"}, "quantity": 1,
                "totalCost": 100, "marketValue": 100, "totalGain": 0}
        result = report(rows, [fund])
        self.assertIsNone(result["realized_gain_loss"])
        self.assertFalse(result["reconciled"])
        result = report(rows[1:])
        self.assertIsNone(result["realized_gain_loss"])

    def test_open_buy_only_book_requires_current_quantity_and_cost_match(self):
        rows, positions = reconciled_book()
        for field, value in (("quantity", 899), ("totalCost", 901)):
            current = {**positions[0], field: value}
            result = report(rows, [current, positions[1]])
            self.assertIsNone(result["realized_gain_loss"])
            self.assertFalse(result["reconciled"])

    def test_cash_is_never_derived_from_reconciliation_and_residual_stays_pending(self):
        rows, positions = reconciled_book()
        missing = report(rows, positions, balance={})
        self.assertIsNone(missing["cash"])
        self.assertIsNone(missing["reconciliation_difference"])
        self.assertEqual(missing["reconciliation_expected"], 1032)
        self.assertFalse(missing["reconciled"])
        result = report(rows, positions, balance={"Computed": {"cashBalance": 37}})
        self.assertEqual(result["cash"], 37)
        self.assertEqual(result["reconciliation_difference"], -1)
        self.assertFalse(result["reconciled"])
        text = format_summary(result, "Synthetic Client")
        self.assertIn("Balance check pending (-$1.00 difference)", text)
        self.assertNotIn("Current balance:", text)

    def test_combined_coupon_redemption_splits_principal_and_does_not_add_income_twice(self):
        buy = capital_transaction(1, "Bought", -1000, "987654AB7", 1000, "Synthetic CD 4.00 DUE 12/10/2026")
        redemption = capital_transaction(2, "Redemption", 1040, "987654AB7", -1000, "Synthetic redemption")
        redemption["brokerage"]["interestAmount"] = 40
        result = report([transaction(0, "DEPOSIT", 1000), buy, redemption], balance={"Computed": {"cashBalance": 1040}})
        self.assertEqual(result["instruments"][0]["principal_returned"], 1000)
        self.assertEqual(result["paid_cd_interest"], 40)
        self.assertEqual(result["realized_gain_loss"], 0)
        self.assertTrue(result["reconciled"])
        del redemption["brokerage"]["interestAmount"]
        redemption["description"] = "Synthetic principal and interest redemption"
        result = report([buy, redemption])
        self.assertIsNone(result["instruments"][0]["principal_returned"])
        self.assertIsNone(result["paid_cd_interest"])
        self.assertIsNone(result["realized_gain_loss"])

    def test_unposted_trades_and_principal_are_excluded_from_capital_proof(self):
        rows, positions = reconciled_book()
        pending = capital_transaction(99, "Bought", -100, "VRIG", 1, security="EQ")
        pending["postDate"] = pending["brokerage"]["settlementDate"] = 0
        result = report(rows + [pending], positions, balance={"Computed": {"cashBalance": 38}})
        self.assertEqual(result["realized_gain_loss"], -2)
        self.assertTrue(result["reconciled"])
        redemption = capital_transaction(1, "Redemption", 1000, "987654AB7", -1000, "Synthetic CD")
        redemption["postDate"] = redemption["brokerage"]["settlementDate"] = 0
        result = report([redemption])
        self.assertIsNone(result["instruments"][0]["principal_returned"])
        self.assertIsNone(result["instruments"][0]["redeemed_date"])
        self.assertEqual(result["instruments"][0]["status"], "Historical")

    def test_other_security_cash_flows_block_whole_book_reconciliation(self):
        rows = [capital_transaction(1, "Bought", -100, "AAPL", 1, security="EQ"),
                capital_transaction(2, "Sold", 100, "AAPL", -1, security="EQ")]
        result = report(rows, balance={"Computed": {"cashBalance": 0}})
        self.assertEqual(result["reconciliation_difference"], 0)
        self.assertFalse(result["reconciled"])

    def test_closed_fund_recorded_net_cash_already_includes_broker_fees(self):
        buy = capital_transaction(1, "Bought", -102, "VRIG", 1, security="EQ")
        sale = capital_transaction(2, "Sold", 99, "VRIG", -1, security="EQ")
        buy["brokerage"]["fee"], sale["brokerage"]["fee"] = 2, 1
        result = report([buy, sale])
        self.assertEqual(result["realized_gain_loss"], -3)

    def test_unknown_offsetting_posted_cash_entries_cannot_prove_complete_book(self):
        rows, positions = reconciled_book()
        extra = [transaction(20, "Adjustment", 100), transaction(21, "Service Fee", -100)]
        result = report(rows + extra, positions, balance={"Computed": {"cashBalance": 38}})
        self.assertEqual(result["reconciliation_difference"], 0)
        self.assertFalse(result["reconciled"])

    def test_true_reversal_and_cancel_flags_invalidate_redemption_proof(self):
        for field, value in (("reversalFlag", True), ("isReversal", "Y"), ("cancelled", "true")):
            rows, positions = reconciled_book()
            rows[2][field] = value
            result = report(rows, positions, balance={"Computed": {"cashBalance": 38}})
            old = next(row for row in result["instruments"] if row["id"] == "987654AB7")
            self.assertIsNone(old["principal_returned"])
            self.assertIsNone(old["redeemed_date"])
            self.assertEqual(old["status"], "Historical")
            self.assertIsNone(result["realized_gain_loss"])
            self.assertFalse(result["reconciled"])

    def test_net_redemption_proceeds_label_does_not_claim_face_after_fee(self):
        buy = capital_transaction(1, "Bought", -1000, "987654AB7", 1000, "Synthetic CD 4.00 DUE 12/10/2026")
        redemption = capital_transaction(2, "Redemption", 999, "987654AB7", -1000)
        redemption["brokerage"]["fee"] = 1
        result = report([buy, redemption])
        self.assertEqual(result["instruments"][0]["principal_returned"], 999)
        self.assertEqual(result["realized_gain_loss"], -1)
        self.assertIn("$999.00 returned", format_summary(result, "Synthetic Client"))

    def test_cash_and_sweep_sum_matches_independent_broker_nav_residual(self):
        rows, positions = reconciled_book()
        balance = {"BalanceResponse": {"Computed": {"cashBalance": 0, "netCash": 999},
                   "Cash": {"moneyMktBalance": 38},
                   "RealTimeValues": {"totalAccountValue": 1032, "netMv": 994}}}
        result = report(rows, positions, balance=balance)
        self.assertEqual(result["cash"], 38)
        self.assertTrue(result["reconciled"])
        balance["BalanceResponse"]["RealTimeValues"]["totalAccountValue"] = 1033
        result = report(rows, positions, balance=balance)
        self.assertIsNone(result["cash"])
        self.assertFalse(result["reconciled"])
        self.assertTrue(any("disagree with broker account value" in warning for warning in result["warnings"]))

    def test_sweep_only_requires_broker_nav_proof_and_net_cash_is_not_cash(self):
        balance = {"BalanceResponse": {"Cash": {"moneyMktBalance": 38}}}
        self.assertIsNone(report(balance=balance)["cash"])
        balance["BalanceResponse"]["RealTimeValues"] = {"totalAccountValue": 1032, "netMv": 994}
        self.assertEqual(report(balance=balance)["cash"], 38)
        self.assertIsNone(report(balance={"Computed": {"netCash": 999}})["cash"])
        self.assertEqual(report(balance={"Computed": {"cashBalance": 12}})["cash"], 12)

    def test_sweep_foreign_currency_and_invalid_component_keep_cash_unknown(self):
        for sweep in ({"moneyMktBalance": 38, "currency": "CAD"}, {"moneyMktBalance": "unknown"}):
            balance = {"BalanceResponse": {"Computed": {"cashBalance": 0}, "Cash": sweep}}
            self.assertIsNone(report(balance=balance)["cash"])

    def test_nested_and_conflicting_real_time_nav_must_confirm_cash(self):
        balance = {"BalanceResponse": {"Computed": {"cashBalance": 0, "netCash": 999,
                   "RealTimeValues": {"totalAccountValue": 1032, "netMv": 994}},
                   "Cash": {"moneyMktBalance": 38}}}
        self.assertEqual(report(balance=balance)["cash"], 38)
        real_time = balance["BalanceResponse"]["Computed"]["RealTimeValues"]
        for value in (990, None, "unavailable"):
            real_time["netMv"] = value
            self.assertIsNone(report(balance=balance)["cash"])
        real_time["netMv"] = 994
        balance["BalanceResponse"]["RealTimeValues"] = {"totalAccountValue": 1032, "netMv": 990}
        self.assertIsNone(report(balance=balance)["cash"])

    def test_flagged_income_and_deposits_are_not_confirmed_paid_cash(self):
        income = transaction(1, "Interest Income", 40, "123456AB7")
        income["reversalFlag"] = True
        deposit = transaction(2, "DEPOSIT", 500)
        deposit["brokerage"]["cancelFlag"] = "Y"
        result = report([income, deposit], [position()])
        self.assertIsNone(result["paid_cd_interest"])
        self.assertIsNone(result["deposits"])
        self.assertFalse(result["reconciled"])

    def test_foreign_nav_currency_cannot_confirm_usd_cash(self):
        for nested in (True, False):
            balance = {"BalanceResponse": {"Computed": {"cashBalance": 0}, "Cash": {"moneyMktBalance": 38}}}
            container = balance["BalanceResponse"]["Computed"] if nested else balance["BalanceResponse"]
            container["RealTimeValues"] = {"totalAccountValue": 1032, "netMv": 994, "currency": "CAD"}
            result = report(balance=balance)
            self.assertIsNone(result["cash"])
            self.assertFalse(result["reconciled"])


    def test_next_maturity_replaces_only_current_cd_market_value_with_par_and_unpaid_interest(self):
        rows, positions = reconciled_book()
        result = report(rows, positions, balance={"Computed": {"cashBalance": 38}})
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["next_maturity_date"], MATURITY)
        self.assertEqual(result["next_maturity_interest"], 36)
        self.assertEqual(result["next_maturity_value"], 1073)
        self.assertEqual(result["next_maturity_value"], 38 + 99 + 900 + 36)
        text = format_summary(result, "Synthetic Client")
        self.assertIn("💰 ESTIMATED PORTFOLIO\nAFTER DEC 10, 2027 MATURITY\n~$1,073.00", text)
        self.assertIn("Upcoming CD Interest: ~$36.00 estimated unpaid at next maturity", text)
        self.assertIn("TOTAL CD INTEREST (ESTIMATED): ~$76.00\n________________________\n($40.00 + ~$36.00)", text)

    def test_next_maturity_uses_full_settled_period_and_deducts_current_cd_paid_interest_once(self):
        rows, positions = reconciled_book()
        settlement = date(2026, 6, 10)
        stamp = int(datetime(2026, 6, 10, 17, tzinfo=timezone.utc).timestamp() * 1000)
        rows[6]["transactionDate"] = rows[6]["postDate"] = rows[6]["brokerage"]["settlementDate"] = stamp
        rows.append(transaction(9, "Interest Income", 9, "123456AB7"))
        result = report(rows, positions, balance={"Computed": {"cashBalance": 47}})
        expected_full_interest = 900 * .04 * (MATURITY - settlement).days / 365
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["paid_cd_interest"], 49)
        self.assertAlmostEqual(result["next_maturity_interest"], expected_full_interest - 9)
        self.assertAlmostEqual(result["next_maturity_value"], 47 + 99 + 900 + expected_full_interest - 9)
        self.assertNotAlmostEqual(result["next_maturity_interest"], 900 * .04)
        text = format_summary(result, "Synthetic Client")
        self.assertIn("Interest already paid: $9.00", text)
        self.assertIn("Interest already paid: $9.00 ✅", text)

    def test_next_maturity_holds_later_cd_and_fund_values_flat(self):
        rows, positions = reconciled_book()
        rows.extend([transaction(9, "DEPOSIT", 500),
                     capital_transaction(10, "Bought", -500, "234567AB8", 500,
                                         "Synthetic Later Bank CD 5.00 DUE 12/10/2028")])
        positions.append(position("234567AB8", quantity=500, principalAmount=500, pricePaid=100,
                                  totalCost=500, marketValue=498, totalGain=-2,
                                  symbolDescription="Synthetic Later Bank CD 5.00 DUE 12/10/2028"))
        result = report(rows, positions, balance={"Computed": {"cashBalance": 38}})
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["next_maturity_date"], MATURITY)
        self.assertEqual(result["next_maturity_interest"], 36)
        self.assertEqual(result["next_maturity_value"], 38 + 99 + 498 + 900 + 36)
        self.assertEqual(result["next_maturity_value"], 1571)
        self.assertIn("($900.00 + ~$36.00 + $498.00 + $99.00 + $38.00)", format_summary(result, "Synthetic Client"))

    def test_next_maturity_combines_only_cds_in_the_same_first_maturity_bucket(self):
        rows, positions = reconciled_book()
        rows.extend([transaction(9, "DEPOSIT", 500),
                     capital_transaction(10, "Bought", -500, "234567AB8", 500,
                                         "Synthetic Second Bank CD 5.00 DUE 12/10/2027")])
        positions.append(position("234567AB8", quantity=500, principalAmount=500, pricePaid=100,
                                  totalCost=500, marketValue=498, totalGain=-2,
                                  symbolDescription="Synthetic Second Bank CD 5.00 DUE 12/10/2027"))
        result = report(rows, positions, balance={"Computed": {"cashBalance": 38}})
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["next_maturity_interest"], 36 + 25)
        self.assertEqual(result["next_maturity_value"], 38 + 99 + 900 + 500 + 36 + 25)

    def test_next_maturity_requires_current_lot_cash_and_history_coverage(self):
        rows, positions = reconciled_book()
        cases = [
            (rows[:6] + rows[7:], {"Computed": {"cashBalance": 38}}, date(2024, 12, 10), TODAY),
            (rows, {}, date(2024, 12, 10), TODAY),
            (rows, {"Computed": {"cashBalance": 38}}, date(2024, 12, 10), TODAY - timedelta(days=1)),
            (rows, {"Computed": {"cashBalance": 38}}, TODAY + timedelta(days=1), TODAY),
        ]
        for history, balance, covered_from, covered_through in cases:
            with self.subTest(covered_from=covered_from, covered_through=covered_through, missing_lot=len(history) != len(rows), missing_cash=not balance):
                result = build_report(history, positions, balance, [], as_of=TODAY,
                                      covered_from=covered_from, covered_through=covered_through)
                self.assertEqual(result["next_maturity_date"], MATURITY)
                self.assertIsNone(result["next_maturity_interest"])
                self.assertIsNone(result["next_maturity_value"])
                text = format_summary(result, "Synthetic Client")
                self.assertIn("💰 ESTIMATED PORTFOLIO\nAFTER DEC 10, 2027 MATURITY\nUnavailable", text)

    def test_next_maturity_rejects_manual_remaining_estimate_as_confirmed_projection(self):
        rows, positions = reconciled_book()
        result = report(rows, positions, terms=[{"id": "123456AB7", "remaining_interest": 99}],
                        balance={"Computed": {"cashBalance": 38}})
        self.assertTrue(result["reconciled"])
        self.assertIsNone(result["next_maturity_interest"])
        self.assertIsNone(result["next_maturity_value"])


    def test_client_equations_show_actual_paid_components_and_next_maturity_cash(self):
        rows, positions = reconciled_book()
        rows.extend([transaction(9, "Interest Income", 9, "123456AB7"),
                     transaction(10, "Dividend", 2.5, "SGOV", security="EQ"),
                     transaction(11, "Dividend", 1.5, "VRIG", security="EQ"),
                     transaction(12, "Interest Income", .25, description="CASH INTEREST SWEEP")])
        result = report(rows, positions, balance={"Computed": {"cashBalance": 51.25}})
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["next_maturity_value"], 1077.25)
        text = format_summary(result, "Synthetic Client")
        self.assertNotIn("🟩", text)
        self.assertNotIn("−", text)
        for equation in (
            "CD Interest Paid: $49.00 ✅\n($40.00 + $9.00)",
            "Fund Income Paid: $4.00 ✅\n($2.50 + $1.50)",
            "TOTAL INCOME PAID: $53.25 ✅\n________________________\n($49.00 + $4.00 + $0.25)",
            "TOTAL GAIN/LOSS: -$8.00\n________________________\n(-$2.00 - $6.00)",
            "TOTAL CD INTEREST (ESTIMATED): ~$76.00\n________________________\n($49.00 + ~$27.00)",
            "At next maturity:\n($900.00 + ~$27.00 + $99.00 + $51.25)",
        ):
            self.assertIn(equation, text)
        for line in text.splitlines():
            if "Upcoming CD Interest" in line or "TOTAL CD INTEREST (ESTIMATED)" in line or "estimated unpaid interest at maturity" in line or line.startswith("~$"):
                self.assertNotIn("✅", line)
        self.assertTrue(text.endswith("💰 ESTIMATED PORTFOLIO\nAFTER DEC 10, 2027 MATURITY\n~$1,077.25\n________________________"))
        for footer in ("As of", "History:", "ACT/365", "actual payment may differ", "Final CD payment", "Amounts assume", "earlier deposits"):
            self.assertNotIn(footer, text)

    def test_client_equations_explain_rounding_of_displayed_cents(self):
        rows = [transaction(1, "Interest Income", .004, "123456AB7"),
                transaction(2, "Interest Income", .004, "234567AB8")]
        result = report(rows, [position(), position("234567AB8")])
        self.assertAlmostEqual(result["paid_cd_interest"], .008)
        text = format_summary(result, "Synthetic Client")
        self.assertIn("CD Interest Paid: $0.01 ✅\n($0.00 + $0.00 + $0.01 rounding)", text)

    def test_client_gain_equation_uses_subtraction_for_negative_components(self):
        rows, positions = reconciled_book()
        rows[5]["amount"] = 103
        result = report(rows, positions, balance={"Computed": {"cashBalance": 43}})
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["realized_gain_loss"], 3)
        self.assertEqual(result["total_gain_loss"], -3)
        text = format_summary(result, "Synthetic Client")
        self.assertIn("TOTAL GAIN/LOSS: -$3.00\n________________________\n($3.00 - $6.00)", text)
        self.assertNotIn("+ -$", text)
        self.assertNotIn("TOTAL GAIN/LOSS: -$3.00 ✅", text)
        rows[5]["amount"] = 98.76
        negative = report(rows, positions, balance={"Computed": {"cashBalance": 38.76}})
        self.assertTrue(negative["reconciled"])
        self.assertIn("(-$1.24 - $6.00)", format_summary(negative, "Synthetic Client"))

    def test_client_unknown_totals_have_no_fabricated_equations_or_paid_checks(self):
        result = report([transaction(1, "Interest Income", None, "123456AB7")], [position()])
        text = format_summary(result, "Synthetic Client")
        lines = text.splitlines()
        for label in ("CD Interest Paid: Unavailable", "TOTAL INCOME PAID: Unavailable", "TOTAL GAIN/LOSS: Unavailable", "TOTAL CD INTEREST (ESTIMATED): Unavailable"):
            index = lines.index(label)
            following = next((line for line in lines[index + 1:] if line and line != "________________________"), "")
            self.assertFalse(following.startswith("("))
            self.assertNotIn("✅", lines[index])
        for line in lines:
            if "Unavailable" in line or "$0.00" in line:
                self.assertNotIn("✅", line)
        self.assertTrue(text.endswith("💰 ESTIMATED PORTFOLIO\nAFTER DEC 10, 2027 MATURITY\nUnavailable\n________________________"))
        self.assertNotIn("At next maturity:", text)


    def test_current_balance_equation_explains_subcent_source_rounding(self):
        rows, positions = reconciled_book()
        positions[0]["marketValue"] = 895.006
        result = report(rows, positions, balance={"Computed": {"cashBalance": 38}})
        self.assertTrue(result["reconciled"])
        self.assertAlmostEqual(result["reconciliation_difference"], .006)
        text = format_summary(result, "Synthetic Client")
        self.assertIn("Current balance:\n($1,000.00 + $40.00 - $8.00 + $0.01 rounding)\n= $1,032.01", text)


if __name__ == "__main__":
    unittest.main()
