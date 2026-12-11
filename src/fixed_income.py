"""Read-only fixed-income summaries from explicit broker evidence and reviewed terms."""

from __future__ import annotations

from datetime import date, datetime
import json
import math
import re
from zoneinfo import ZoneInfo


_NON_FIXED_TYPES = {"EQ", "EQUITY", "ETF", "MF", "MMF", "OPTN", "OPTION", "OPTIONS", "INDX",
                    "MUTUAL_FUND", "MONEY_MARKET_FUND", "EXCHANGE_TRADED_FUND", "EQUITY_ETF",
                    "MUTUAL_FUND_MONEY_MARKET_FUND", "EQUITY_OPTION_ETF", "EQUITY_OPTION",
                    "EQUITY_OPTN", "CLOSED_END_FUND", "PREFERRED"}
_CASH_TYPES = {"CASH", "MMF", "MONEY_MARKET_FUND", "MUTUAL_FUND_MONEY_MARKET_FUND"}


def _get(row, *names):
    """Read named fields only; unrelated nested metadata is never evidence."""
    if not isinstance(row, dict):
        return None
    values = {str(key).casefold(): value for key, value in row.items()}
    return next((values[name.casefold()] for name in names
                 if values.get(name.casefold()) not in (None, "")), None)


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _date(value):
    if isinstance(value, datetime):
        result = value.date()
        return result if type(result) is date else None
    if isinstance(value, date):
        return value
    if isinstance(value, bool) or value in (None, ""):
        return None
    if isinstance(value, (int, float)) or str(value).isdigit() and len(str(value)) > 8:
        try:
            stamp = float(value)
            return datetime.fromtimestamp(stamp / 1000 if stamp > 10_000_000_000 else stamp,
                                          ZoneInfo("America/New_York")).date()
        except (ValueError, OSError, OverflowError):
            return None
    for pattern in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%Y%m%d"):
        try:
            return datetime.strptime(str(value).strip(), pattern).date()
        except ValueError:
            pass
    return None


def _parts(row):
    broker = _get(row, "brokerage") or {}
    product = _get(row, "product") or _get(broker, "product", "productId") or {}
    return broker, product


def _text(row):
    broker, _ = _parts(row)
    return " ".join(str(_get(source, name) or "") for source in (row, broker)
                    for name in ("symbolDescription", "description", "description2", "transactionDescription", "memo"))


def _id(row):
    _, product = _parts(row)
    return str(_get(product, "cusip", "symbol") or _get(row, "cusip", "symbol") or "").strip().upper()


def _security(row):
    _, product = _parts(row)
    return str(_get(product, "securityType", "typeCode") or _get(row, "securityType", "typeCode") or "").upper()


def _currency(row, default="USD"):
    broker, product = _parts(row)
    values = {str(value).upper() for source in (row, broker, product, _get(row, "complete") or {})
              for field in ("currency", "paymentCurrency", "settlementCurrency")
              if (value := _get(source, field)) is not None}
    return next(iter(values)) if len(values) == 1 else "CONFLICT" if values else default


def _kind(row):
    security = _security(row)
    if security in _NON_FIXED_TYPES:
        return None
    _, product = _parts(row)
    text = (str(_get(product, "securitySubType") or "") + " " + _text(row)).upper()
    if security == "CD" or re.search(r"\bCD\b|CERTIFICATE[S]? OF DEPOSIT", text):
        return "CD"
    if security in {"TREASURY", "GOVT", "GOVERNMENT"} or re.search(r"\bTREASURY\b|\bGOVERNMENT\b|\bT-BILL\b", text):
        return "Government"
    return "Bond" if security in {"BOND", "BONDS", "FIXED_INCOME"} or re.search(r"\bBOND\b|\bMUNICIPAL\b", text) else None


def _rows(transactions):
    deduped = {}
    for row in transactions:
        if isinstance(row, dict):
            identity = _get(row, "transactionId")
            deduped[str(identity) if identity is not None else json.dumps(row, sort_keys=True, default=str)] = row
    return list(deduped.values())


def _action(row):
    broker, _ = _parts(row)
    return re.sub(r"[_-]+", " ", str(_get(broker, "transactionType") or _get(row, "transactionType", "transactionShortDesc") or "").upper())


def _cash_flow(row, evidence):
    if _kind(row) or _security(row) not in {"", "CASH", "UNKNOWN", "MOVE", "WILDCARD"} or _id(row) not in {"", "CASH", "USD"}:
        return None
    if re.search(r"\bBUY\b|\bBOUGHT\b|\bSELL\b|\bSOLD\b|\bDIVIDEND\b|\bINTEREST\b|MATUR|REDEMP|REDEEM|\bSWEEP\b|\bINTERNAL\b|\bJOURNAL\b|REINVEST|BANK DEPOSIT PROGRAM|SECURIT(?:Y|IES) TRANSFER|TRANSFER OF SECURITIES|\bACAT\b", evidence):
        return None
    if re.search(r"\bDEPOSIT\b|\bCONTRIBUTION\b|\bWIRE IN\b|\bTRANSFER IN\b|\bACH CREDIT\b", evidence):
        return "deposit"
    if re.search(r"\bWITHDRAW(?:AL|L)?\b|\bDISTRIBUTION\b|\bWIRE OUT\b|\bTRANSFER OUT\b|\bACH DEBIT\b", evidence):
        return "withdrawal"
    return None


def _terms(row, key):
    broker, product = _parts(row)
    text = _text(row).strip()
    def field(*names):
        return next((value for source in (row, product, broker)
                     if (value := _get(source, *names)) is not None), None)
    coupon = _number(field("couponRate", "coupon", "annualCouponRate"))
    if coupon is None:
        labeled = re.findall(r"\b(?:COUPON|CPN)\s*:?\s*(\d+(?:\.\d+)?)\s*%", text, re.I)
        rates = {_number(value) for value in labeled or re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)\s*%", text)}
        coupon = next(iter(rates)) if len(rates) == 1 else None
    maturity = _date(field("maturityDate", "maturity"))
    if maturity is None:
        date_pattern = r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/(?:\d{4}|\d{2}))\b"
        labeled = re.findall(r"\b(?:MATURITY(?: DATE)?|MATURES|DUE)\s*:?\s*" + date_pattern, text, re.I)
        dates = {_date(value) for value in labeled or re.findall(r"\b" + date_pattern, text)}
        maturity = next(iter(dates)) if len(dates) == 1 else None
    principal = _number(field("totalFaceValue", "principalAmount", "principal", "faceAmount"))
    return {"id": key, "issuer": str(field("issuer", "issuerName") or text or key), "kind": _kind(row),
            "principal": principal if principal is not None and principal >= 0 else None,
            "coupon": coupon if coupon is not None and 0 <= coupon <= 100 else None,
            "maturity": maturity, "remaining_interest": None}


def account_label(account):
    name = str(_get(account, "accountName", "accountDesc", "accountType") or "E*TRADE Account").strip()
    number = str(_get(account, "accountId") or "")
    return f"{name} // ••••{number[-4:]}" if number else name


def default_account(accounts):
    matches = [str(_get(account, "accountIdKey") or "") for account in accounts
               if re.search(r"\bparminder\b", " ".join(str(_get(account, field) or "")
                            for field in ("accountName", "accountDesc")).casefold())]
    return matches[0] if len(matches) == 1 else ""


def instrument_rows(transactions, portfolio):
    instruments = {}
    held_ids = {_id(row) or "UNIDENTIFIED:" + str(index) for index, row in enumerate(portfolio)
                if isinstance(row, dict) and _kind(row) and _currency(row) == "USD"}
    for index, row in enumerate([*portfolio, *_rows(transactions)]):
        if not isinstance(row, dict) or not _kind(row) or _currency(row) != "USD":
            continue
        key = _id(row) or "UNIDENTIFIED:" + str(index)
        terms = _terms(row, key)
        if key not in instruments:
            instruments[key] = terms
        else:
            for name in ("principal", "coupon", "maturity"):
                if name == "principal" and key in held_ids:
                    continue
                if instruments[key][name] is None:
                    instruments[key][name] = terms[name]
    for key in held_ids:
        rows = [row for index, row in enumerate(portfolio)
                if isinstance(row, dict) and _currency(row) == "USD" and (_id(row) or "UNIDENTIFIED:" + str(index)) == key]
        instruments[key]["principal"] = _sum_complete([_terms(row, key)["principal"] for row in rows])
    return list(instruments.values())


def _sum_complete(values):
    return sum(values) if all(value is not None for value in values) else None


def build_report(transactions, portfolio, balance, terms, *, as_of, covered_from, covered_through):
    transactions = _rows(transactions)
    instruments = {row["id"]: row for row in instrument_rows(transactions, portfolio)}
    for reviewed in terms:
        if reviewed.get("id") in instruments:
            target = instruments[reviewed["id"]]
            for name in ("issuer", "kind", "principal", "coupon", "maturity", "remaining_interest"):
                if name in reviewed:
                    value = reviewed[name]
                    if name == "maturity":
                        target[name] = _date(value)
                    elif name in {"principal", "coupon", "remaining_interest"}:
                        number = _number(value)
                        target[name] = number if number is not None and number >= 0 and (name != "coupon" or number <= 100) else None
                    elif name == "kind" and value in {"CD", "Government", "Bond"} or name == "issuer" and isinstance(value, str):
                        target[name] = value
    warnings = ["Transaction totals cover the loaded dates; earlier deposits and interest may be unavailable.",
                "Amounts assume USD for broker fields that omit currency."]
    held = {}
    foreign_positions, foreign_transactions, foreign_fixed = 0, 0, False
    for index, position in enumerate(portfolio):
        if not isinstance(position, dict):
            continue
        if _currency(position) != "USD":
            foreign_positions += 1
            foreign_fixed |= bool(_kind(position))
            continue
        if _kind(position):
            key = _id(position) or "UNIDENTIFIED:" + str(index)
            held.setdefault(key, []).append(position)
        elif _security(position) not in _CASH_TYPES:
            warnings.append("Other account holdings are excluded; account cash and deposits are not allocated exclusively to fixed income.")
    deposits, withdrawals, cd_paid, government, other, cash_interest, unmatched = [], [], [], [], [], [], []
    paid = {key: [] for key in instruments}
    redeemed = set()
    for tx in transactions:
        action, text, amount = _action(tx), _text(tx).upper(), _number(_get(tx, "amount"))
        broker, _ = _parts(tx)
        currency = _currency(tx)
        evidence = action + " " + text
        cash_flow = _cash_flow(tx, evidence)
        key = _id(tx)
        if key not in instruments:
            candidates = [candidate for candidate in instruments if re.fullmatch(r"[A-Z0-9]{9}", candidate)
                          and re.search(r"(?<![A-Z0-9])" + re.escape(candidate) + r"(?![A-Z0-9])", text)]
            key = candidates[0] if len(candidates) == 1 else ""
        is_income = bool(re.search(r"\bINTEREST\b|^INT$", action) or re.search(r"\bINTEREST\b", text) or (
                         "DIVIDEND" in action and _security(tx) in _CASH_TYPES))
        if currency != "USD":
            foreign_transactions += 1
            if is_income and _security(tx) not in _NON_FIXED_TYPES - _CASH_TYPES:
                kind = instruments.get(key, {}).get("kind") or _kind(tx)
                {"CD": cd_paid, "Government": government}.get(kind, cash_interest if _security(tx) in _CASH_TYPES else unmatched).append(None)
                if key in paid:
                    paid[key].append(None)
            elif cash_flow == "deposit":
                deposits.append(None)
            elif cash_flow == "withdrawal":
                withdrawals.append(None)
            continue
        if re.search(r"\bMATUR(?:ITY|ED)\b|\bREDEMPTION\b|\bREDEEMED\b", action) and key in instruments:
            redeemed.add(key)
        if is_income:
            if _security(tx) in _NON_FIXED_TYPES - _CASH_TYPES:
                continue
            if re.search(r"\bBUY\b|\bBOUGHT\b|\bSELL\b|\bSOLD\b|MATUR|REDEMP|REDEEM|TRANSFER|DEPOSIT", action):
                amount = _number(_get(tx, "interestAmount"))
                if amount is None:
                    amount = _number(_get(broker, "interestAmount"))
                if amount is None:
                    warnings.append("Principal-bearing activity mentioning interest has no separate interest amount; affected income totals remain unavailable.")
            if re.search(r"REVERS|CANCEL", evidence) and amount is not None and amount > 0:
                amount = None
                warnings.append("A reversal has an ambiguous cash sign; affected interest totals require confirmation.")
            if key in instruments:
                paid[key].append(amount)
                {"CD": cd_paid, "Government": government}.get(instruments[key]["kind"], other).append(amount)
            elif _security(tx) in _CASH_TYPES or re.search(r"\bSWEEP\b|\bCASH INTEREST\b|\bBANK DEPOSIT PROGRAM\b", evidence):
                cash_interest.append(amount)
            elif _kind(tx) == "Government":
                government.append(amount)
            elif _security(tx) not in {"EQ", "EQUITY", "ETF", "OPTN", "OPTION", "MF"}:
                unmatched.append(amount)
            continue
        if key in instruments:
            continue
        if cash_flow == "deposit":
            if re.search(r"REVERS|CANCEL", evidence) and amount is not None and amount > 0:
                amount = None
                warnings.append("A deposit reversal has an ambiguous cash sign; deposit totals require confirmation.")
            deposits.append(amount)
        elif cash_flow == "withdrawal":
            if re.search(r"REVERS|CANCEL", evidence) and amount is not None and amount < 0:
                amount = None
                warnings.append("A withdrawal reversal has an ambiguous cash sign; withdrawal totals require confirmation.")
            withdrawals.append(-amount if amount is not None else None)
    if unmatched:
        warnings.append("Unmatched interest is excluded from CD/government totals pending security identification.")
    for key, instrument in instruments.items():
        current = held.get(key, [])
        value = _sum_complete([_number(_get(row, "marketValue")) for row in current])
        cost = _sum_complete([_number(_get(row, "totalCost")) for row in current])
        gains = []
        for row in current:
            gain = _number(_get(row, "totalGain"))
            mv, basis = _number(_get(row, "marketValue")), _number(_get(row, "totalCost"))
            gains.append(gain if gain is not None else mv - basis if mv is not None and basis is not None else None)
        future, basis = None, "Unavailable"
        overdue = bool(current and instrument["maturity"] and instrument["maturity"] < as_of)
        if current and not overdue:
            future = instrument["remaining_interest"]
            if future is not None:
                basis = "Reviewed estimate"
            elif instrument["kind"] == "CD" and all(instrument[name] is not None for name in ("principal", "coupon", "maturity")):
                future = instrument["principal"] * instrument["coupon"] / 100 * max((instrument["maturity"] - as_of).days, 0) / 365
                basis = "Simple ACT/365 estimate from report date; excludes accrued interest"
        instrument.update(held=bool(current), paid_interest=_sum_complete(paid[key]), market_value=value,
                          cost=cost, gain_loss=_sum_complete(gains), estimated_remaining_interest=future,
                          interest_basis=basis, status="Maturity passed / payment unconfirmed" if overdue else "Held" if current else "Redeemed" if key in redeemed else "Historical")
    current = [row for row in instruments.values() if row["held"]]
    computed = _get(balance, "computed", "computedBalance") or _get(_get(balance, "balanceResponse") or {}, "computed", "computedBalance") or balance
    cash = _number(_get(computed, "cashBalance", "netCash"))
    balance_currencies = {_currency(source, None) for source in (balance, _get(balance, "balanceResponse") or {}, computed)} - {None}
    if balance_currencies - {"USD"}:
        cash = None
        warnings.append("Cash currency is non-USD or conflicting; no USD cash value or combined projection is available.")
    principal = _sum_complete([row["principal"] for row in current])
    remaining = _sum_complete([row["estimated_remaining_interest"] for row in current])
    market_value = _sum_complete([row["market_value"] for row in current])
    gain = _sum_complete([row["gain_loss"] for row in current])
    if foreign_positions:
        warnings.append(f"{foreign_positions} non-USD/conflicting-currency holdings excluded; affected fixed income totals are unavailable.")
    if foreign_fixed:
        principal = remaining = market_value = gain = None
    if foreign_transactions:
        warnings.append(f"{foreign_transactions} non-USD/conflicting-currency transactions excluded; affected income/deposit totals are unavailable.")
    if any(row["status"].startswith("Maturity passed") for row in current):
        warnings.append("A maturity date has passed but the holding remains; payment and remaining interest require confirmation.")
    if any(value is None for value in (principal, remaining, market_value, gain, cash)):
        warnings.append("Missing broker values or security terms remain unavailable; incomplete totals are not shown as zero.")
    if any(row["interest_basis"].startswith("Simple") for row in current):
        warnings.append("Future interest uses simple ACT/365 estimates, excludes already accrued interest and assumes holding to maturity; actual payments can differ.")
    deposit_total, withdrawal_total = _sum_complete(deposits), _sum_complete(withdrawals)
    paid_cd, future_cd = _sum_complete(cd_paid), _sum_complete([row["estimated_remaining_interest"] for row in current if row["kind"] == "CD"])
    if foreign_fixed:
        future_cd = None
    return {"instruments": list(instruments.values()), "deposits": deposit_total, "withdrawals": withdrawal_total,
            "net_deposits": deposit_total - withdrawal_total if deposit_total is not None and withdrawal_total is not None else None,
            "cash": cash, "fixed_income_value": market_value, "principal": principal,
            "paid_cd_interest": paid_cd, "government_interest": _sum_complete(government),
            "other_fixed_income_interest": _sum_complete(other), "cash_interest": _sum_complete(cash_interest),
            "unmatched_interest": _sum_complete(unmatched), "remaining_interest": remaining,
            "remaining_cd_interest": future_cd, "total_cd_interest": _sum_complete([paid_cd, future_cd]),
            "fixed_income_cash_value": _sum_complete([market_value, cash]),
            "unrealized_gain_loss": gain, "projected_value": _sum_complete([cash, principal, remaining]),
            "as_of": as_of, "covered_from": covered_from, "covered_through": covered_through,
            "warnings": list(dict.fromkeys(warnings))}


def _money(value):
    return "Unavailable" if value is None else f"${value:,.2f}" if value >= 0 else f"-${abs(value):,.2f}"


def format_summary(report, account_name):
    lines = [f"CD + Fixed Income Portfolio Summary — {account_name}", f"As of {report['as_of']:%b %d, %Y}", "",
             f"Fixed income + account cash value: {_money(report['fixed_income_cash_value'])}",
             f"Fixed income market value: {_money(report['fixed_income_value'])}",
             f"Current principal (face/par): {_money(report['principal'])}", f"Account cash: {_money(report['cash'])}",
             f"Current fixed income gain/loss (unrealized): {_money(report['unrealized_gain_loss'])}", "",
             f"Deposits in loaded history: {_money(report['deposits'])}", f"Withdrawals: {_money(report['withdrawals'])}",
             f"Net deposits: {_money(report['net_deposits'])}", ""]
    for row in report["instruments"]:
        coupon = f"{row['coupon']:.2f}%" if row["coupon"] is not None else "coupon unavailable"
        lines.append(f"{row['issuer']} — {coupon} — {row['status']}")
        lines.append(f"Interest paid in loaded history: {_money(row['paid_interest'])}")
        if row["held"]:
            maturity = f"{row['maturity']:%b %d, %Y}" if row["maturity"] else "unavailable"
            lines.append(f"Maturity: {maturity}; principal: {_money(row['principal'])}; future interest estimate: {_money(row['estimated_remaining_interest'])}")
        lines.append("")
    lines.extend([f"CD interest paid: {_money(report['paid_cd_interest'])}",
                  f"Government interest paid: {_money(report['government_interest'])}",
                  f"Cash/sweep interest paid: {_money(report['cash_interest'])}",
                  f"Other fixed income interest paid: {_money(report['other_fixed_income_interest'])}",
                  f"Remaining CD interest estimate: {_money(report['remaining_cd_interest'])}",
                  f"Total CD interest (paid in loaded history + estimated future): {_money(report['total_cd_interest'])}",
                  f"Projected cash after current holdings mature: {_money(report['projected_value'])}", "",
                  f"Loaded transaction coverage: {report['covered_from']:%b %d, %Y} – {report['covered_through']:%b %d, %Y}."])
    lines.extend(report["warnings"])
    return "\n".join(lines)
