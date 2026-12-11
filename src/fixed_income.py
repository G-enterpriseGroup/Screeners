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
_FIXED_FUNDS = {
    "SGOV": ("Treasury fund", "iShares 0-3 Month Treasury Bond ETF"),
    "VRIG": ("Bond fund", "Invesco Variable Rate Investment Grade ETF"),
}
_FUND_KINDS = {"Treasury fund", "Bond fund"}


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
    if _id(row) in _FIXED_FUNDS and security in {"EQ", "EQUITY", "ETF", "EXCHANGE_TRADED_FUND", "EQUITY_ETF"}:
        return _FIXED_FUNDS[_id(row)][0]
    if security in _NON_FIXED_TYPES:
        return None
    _, product = _parts(row)
    text = (str(_get(product, "securitySubType") or "") + " " + _text(row)).upper()
    if security not in {"CD", "BOND", "BONDS", "FIXED_INCOME"} and re.search(r"\bETF\b|\bISHARES\b", text):
        return None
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
    if re.search(r"\bBUY\b|\bBOUGHT\b|\bSELL\b|\bSOLD\b|\bDIVIDEND\b|\bINTEREST\b|MATUR|REDEMP|REDEEM|\bSWEEP\b|\bINTERNAL\b|\bJOURNAL\b|\bMARGIN\b|TRANSFER (?:FROM|TO) CASH\b|REINVEST|BANK DEPOSIT PROGRAM|SECURIT(?:Y|IES) TRANSFER|TRANSFER OF SECURITIES|\bACAT\b", evidence):
        return None
    if _action(row) == "ONLINE TRANSFER":
        if re.search(r"\bTRANSFER FROM\b", evidence):
            return "incoming_transfer"
        if re.search(r"\bTRANSFER TO\b", evidence):
            return "outgoing_transfer"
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
        bare_cd = [rate for rate, maturity in re.findall(r"\bCD\s+(\d+(?:\.\d+)?)\s+DUE\s+(\d{1,2}/\d{1,2}/\d{4})\b", text, re.I) if _date(maturity)]
        rates = {_number(value) for value in labeled or bare_cd or re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)\s*%", text)}
        coupon = next(iter(rates)) if len(rates) == 1 else None
    maturity = _date(field("maturityDate", "maturity"))
    if maturity is None:
        date_pattern = r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/(?:\d{4}|\d{2}))\b"
        labeled = re.findall(r"\b(?:MATURITY(?: DATE)?|MATURES|DUE)\s*:?\s*" + date_pattern, text, re.I)
        dates = {_date(value) for value in labeled or re.findall(r"\b" + date_pattern, text)}
        maturity = next(iter(dates)) if len(dates) == 1 else None
    principal = _number(field("totalFaceValue", "principalAmount", "principal", "faceAmount"))
    issuer = str(field("issuer", "issuerName") or text or key)
    if not field("issuer", "issuerName") and (match := re.match(r"(.+?)\s+CD\s+\d+(?:\.\d+)?%?(?:\s+DUE)?\s+\d{1,2}/\d{1,2}/\d{4}\b", text, re.I)):
        issuer = match[1].strip()
    if _kind(row) in _FUND_KINDS:
        issuer = _FIXED_FUNDS[key][1]
        principal = coupon = maturity = None
    return {"id": key, "issuer": issuer, "kind": _kind(row),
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
    history = _rows(transactions)
    for index, row in enumerate([*portfolio, *history]):
        if not isinstance(row, dict) or not _kind(row) or _currency(row) != "USD":
            continue
        key = _id(row) or "UNIDENTIFIED:" + str(index)
        terms = _terms(row, key)
        if key not in instruments:
            instruments[key] = terms
        else:
            if (key in held_ids and instruments[key]["kind"] == "Bond" and terms["kind"] == "CD"
                    and any(not _can_inherit_cd(current) for current in portfolio
                            if _id(current) == key and _kind(current))):
                continue
            if key not in held_ids and instruments[key]["kind"] == "Bond" and terms["kind"] == "CD":
                instruments[key]["kind"] = "CD"
            if (instruments[key]["issuer"] == key or instruments[key]["issuer"].upper().startswith("EAID:")) and not terms["issuer"].upper().startswith("EAID:"):
                instruments[key]["issuer"] = terms["issuer"]
            for name in ("principal", "coupon", "maturity"):
                if name == "principal" and key in held_ids:
                    continue
                if instruments[key][name] is None:
                    instruments[key][name] = terms[name]
    for key in held_ids:
        rows = [row for index, row in enumerate(portfolio)
                if isinstance(row, dict) and _currency(row) == "USD" and (_id(row) or "UNIDENTIFIED:" + str(index)) == key]
        if (instruments[key]["kind"] == "Bond" and re.fullmatch(r"[A-Z0-9]{9}", key)
                and all(_can_inherit_cd(row) for row in rows)
                and any(_id(row) == key and _kind(row) == "CD" and _currency(row) == "USD" for row in history)):
            instruments[key]["kind"] = "CD"
        instruments[key]["principal"] = _sum_complete([_position_principal(row, instruments[key]["kind"]) for row in rows])
    return list(instruments.values())


def _can_inherit_cd(row):
    _, product = _parts(row)
    subtype = _get(product, "securitySubType") or _get(row, "securitySubType")
    return (not subtype and _security(row) in {"BOND", "BONDS", "FIXED_INCOME"}
            and _text(row).strip().upper() in {"", _id(row)})


def _position_principal(row, kind):
    principal = _terms(row, _id(row))["principal"]
    if principal is not None or kind != "CD":
        return principal
    quantity, price, cost = (_number(_get(row, field)) for field in ("quantity", "pricePaid", "totalCost"))
    if (quantity is not None and quantity > 0 and price is not None and price > 0
            and cost is not None and cost > 0
            and math.isclose(quantity * price / 100, cost, rel_tol=1e-8, abs_tol=.02)):
        return quantity
    return None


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
                    if target["kind"] in _FUND_KINDS and name != "issuer":
                        continue
                    value = reviewed[name]
                    if name == "maturity":
                        target[name] = _date(value)
                    elif name in {"principal", "coupon", "remaining_interest"}:
                        number = _number(value)
                        target[name] = number if number is not None and number >= 0 and (name != "coupon" or number <= 100) else None
                    elif name == "kind" and value == target["kind"] or name == "issuer" and isinstance(value, str):
                        target[name] = value
    warnings = ["Transaction totals cover the loaded dates; earlier deposits and interest may be unavailable.",
                "Amounts assume USD for broker fields that omit currency."]
    held = {}
    foreign_positions, foreign_transactions, foreign_fixed, foreign_redeemable, foreign_funds = 0, 0, False, False, False
    for index, position in enumerate(portfolio):
        if not isinstance(position, dict):
            continue
        if _currency(position) != "USD":
            foreign_positions += 1
            foreign_fixed |= bool(_kind(position))
            foreign_funds |= _kind(position) in _FUND_KINDS
            foreign_redeemable |= bool(_kind(position)) and _kind(position) not in _FUND_KINDS
            continue
        if _kind(position):
            key = _id(position) or "UNIDENTIFIED:" + str(index)
            held.setdefault(key, []).append(position)
        elif _security(position) not in _CASH_TYPES:
            warnings.append("Other account holdings are excluded; account cash and deposits are not allocated exclusively to fixed income.")
    deposits, withdrawals, incoming, outgoing, cd_paid, government, other, cash_interest, unmatched = [], [], [], [], [], [], [], [], []
    fund_distributions = {kind: [] for kind in _FUND_KINDS}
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
        fund_kind = _kind(tx) if _kind(tx) in _FUND_KINDS else None
        if "DIVIDEND" in action and fund_kind:
            posted, settled = _date(_get(tx, "postDate")), _date(_get(broker, "settlementDate"))
            if posted is None or settled is None or posted.year < 1970 or settled.year < 1970:
                warnings.append("Unposted fund distributions are excluded pending broker settlement.")
                continue
            if currency != "USD":
                foreign_transactions += 1
                amount = None
            if re.search(r"REVERS|CANCEL", evidence) and amount is not None and amount > 0:
                amount = None
                warnings.append("A fund distribution reversal has an ambiguous cash sign; distributions require confirmation.")
            fund_distributions[fund_kind].append(amount)
            if key in paid:
                paid[key].append(amount)
            continue
        if "DIVIDEND" in action and not _security(tx) and re.search(r"\bISHARES\b|\bETF\b", text):
            warnings.append("Unidentified fund distributions are excluded pending security and settlement confirmation.")
            continue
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
            elif cash_flow == "incoming_transfer":
                incoming.append(None)
            elif cash_flow == "outgoing_transfer":
                outgoing.append(None)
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
        if cash_flow in {"deposit", "incoming_transfer"}:
            if re.search(r"REVERS|CANCEL", evidence) and amount is not None and amount > 0:
                amount = None
                warnings.append("A deposit reversal has an ambiguous cash sign; deposit totals require confirmation.")
            (deposits if cash_flow == "deposit" else incoming).append(amount)
        elif cash_flow in {"withdrawal", "outgoing_transfer"}:
            if re.search(r"REVERS|CANCEL", evidence) and amount is not None and amount < 0:
                amount = None
                warnings.append("A withdrawal reversal has an ambiguous cash sign; withdrawal totals require confirmation.")
            (withdrawals if cash_flow == "withdrawal" else outgoing).append(-amount if amount is not None else None)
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
        if current and not overdue and instrument["kind"] not in _FUND_KINDS:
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
    redeemable = [row for row in current if row["kind"] not in _FUND_KINDS]
    funds = [row for row in current if row["kind"] in _FUND_KINDS]
    computed = _get(balance, "computed", "computedBalance") or _get(_get(balance, "balanceResponse") or {}, "computed", "computedBalance") or balance
    cash = _number(_get(computed, "cashBalance", "netCash"))
    balance_currencies = {_currency(source, None) for source in (balance, _get(balance, "balanceResponse") or {}, computed)} - {None}
    if balance_currencies - {"USD"}:
        cash = None
        warnings.append("Cash currency is non-USD or conflicting; no USD cash value or combined projection is available.")
    principal = _sum_complete([row["principal"] for row in redeemable])
    remaining = _sum_complete([row["estimated_remaining_interest"] for row in redeemable])
    market_value = _sum_complete([row["market_value"] for row in current])
    fund_value = _sum_complete([row["market_value"] for row in funds])
    gain = _sum_complete([row["gain_loss"] for row in current])
    if foreign_positions:
        warnings.append(f"{foreign_positions} non-USD/conflicting-currency holdings excluded; affected fixed income totals are unavailable.")
    if foreign_fixed:
        market_value = gain = None
    if foreign_redeemable:
        principal = remaining = None
    if foreign_funds:
        fund_value = None
    if foreign_transactions:
        warnings.append(f"{foreign_transactions} non-USD/conflicting-currency transactions excluded; affected income/deposit totals are unavailable.")
    if any(row["status"].startswith("Maturity passed") for row in current):
        warnings.append("A maturity date has passed but the holding remains; payment and remaining interest require confirmation.")
    if any(value is None for value in (principal, remaining, market_value, gain, cash)):
        warnings.append("Missing broker values or security terms remain unavailable; incomplete totals are not shown as zero.")
    if any(row["interest_basis"].startswith("Simple") for row in current):
        warnings.append("Future interest uses simple ACT/365 estimates, excludes already accrued interest and assumes holding to maturity; actual payments can differ.")
    if funds:
        warnings.append("Maturity cash projection excludes fund holdings and future fund distributions; funds have no fixed principal repayment or maturity.")
    if any(_kind(row) is None and re.search(r"\bETF\b|\bISHARES\b", _text(row), re.I) for row in portfolio):
        warnings.append("Unclassified funds are excluded. Automatic fixed income fund classification currently covers SGOV and VRIG only.")
    deposit_total, withdrawal_total = _sum_complete(deposits), _sum_complete(withdrawals)
    incoming_total, outgoing_total = _sum_complete(incoming), _sum_complete(outgoing)
    funding, outflows = _sum_complete([deposit_total, incoming_total]), _sum_complete([withdrawal_total, outgoing_total])
    paid_cd, future_cd = _sum_complete(cd_paid), _sum_complete([row["estimated_remaining_interest"] for row in current if row["kind"] == "CD"])
    if foreign_redeemable:
        future_cd = None
    fund_paid = _sum_complete([value for values in fund_distributions.values() for value in values])
    ordered = sorted(instruments.values(), key=lambda row: (row["held"], row["maturity"] or date.max, row["issuer"]))
    return {"instruments": ordered, "deposits": deposit_total, "withdrawals": withdrawal_total,
            "incoming_transfers": incoming_total, "outgoing_transfers": outgoing_total,
            "total_funding": funding, "total_outflows": outflows,
            "net_funding": funding - outflows if funding is not None and outflows is not None else None,
            "net_deposits": deposit_total - withdrawal_total if deposit_total is not None and withdrawal_total is not None else None,
            "cash": cash, "fixed_income_value": market_value, "principal": principal,
            "fund_market_value": fund_value,
            "paid_fund_distributions": fund_paid,
            "treasury_fund_distributions": _sum_complete(fund_distributions["Treasury fund"]),
            "bond_fund_distributions": _sum_complete(fund_distributions["Bond fund"]),
            "total_paid_income": _sum_complete([paid_cd, _sum_complete(government), _sum_complete(other), _sum_complete(cash_interest), fund_paid]),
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
    def estimate(value):
        return f"~{_money(value)}" if value is not None else "Unavailable"

    lines = ["🟧 CD + Portfolio Summary", account_name.replace(" // ", " · "), "",
             f"Total Portfolio Value (fixed income + cash): {_money(report['fixed_income_cash_value'])}",
             f"CD/Bond Principal: {_money(report['principal'])}",
             f"Fixed Income Funds: {_money(report['fund_market_value'])}",
             f"Account Cash: {_money(report['cash'])}",
             f"Total Deposits + Incoming Transfers: {_money(report['total_funding'])}",
             f"(Deposits {_money(report['deposits'])} + account transfers {_money(report['incoming_transfers'])})"]
    if report["total_outflows"] != 0:
        lines.extend([f"Withdrawals {_money(report['withdrawals'])} + outgoing transfers {_money(report['outgoing_transfers'])}",
                      f"Net Funding: {_money(report['net_funding'])}"])
    lines.append("")
    for row in report["instruments"]:
        if row["kind"] in _FUND_KINDS:
            continue
        issuer = re.split(r"\s+CD\b", row["issuer"], maxsplit=1, flags=re.I)[0].strip()
        coupon = f"{row['coupon']:.2f}%" if row["coupon"] is not None else "coupon unavailable"
        if row["held"]:
            maturity = f"{row['maturity']:%b %d, %Y}" if row["maturity"] else "unavailable"
            status = "payment unconfirmed" if row["status"].startswith("Maturity passed") else "matures"
            lines.extend([f"{issuer} {coupon} — {status} {maturity}",
                          f"Principal {_money(row['principal'])}; remaining interest estimate {estimate(row['estimated_remaining_interest'])}"])
            if row["paid_interest"] != 0:
                lines.append(f"Interest already paid: {_money(row['paid_interest'])}")
        else:
            status = "matured / redeemed ✅" if row["status"] == "Redeemed" else "historical"
            lines.append(f"{issuer} {coupon} — {status} — {_money(row['paid_interest'])} interest paid")
    for row in report["instruments"]:
        if row["kind"] in _FUND_KINDS:
            value = f"{_money(row['market_value'])} value; " if row["held"] else ""
            lines.append(f"{row['id']} — {value}{_money(row['paid_interest'])} distributions paid")
    lines.extend(["", f"🟧 CD Interest Paid: {_money(report['paid_cd_interest'])}",
                  f"🟧 Fund Income Paid: {_money(report['paid_fund_distributions'])} (Treasury {_money(report['treasury_fund_distributions'])}; bond {_money(report['bond_fund_distributions'])})",
                  f"🟧 Cash/Sweep Interest: {_money(report['cash_interest'])}",
                  f"🟧 Total Income Paid: {_money(report['total_paid_income'])}",
                  f"🟧 Current Fixed Income Gain/Loss: {_money(report['unrealized_gain_loss'])} (unrealized)",
                  f"🟧 Upcoming CD Interest: {estimate(report['remaining_cd_interest'])} estimated",
                  f"🟧 Total CD Interest: {estimate(report['total_cd_interest'])} (paid + future estimate)"])
    if report["government_interest"] != 0 or report["other_fixed_income_interest"] != 0:
        lines.append(f"Government bond interest {_money(report['government_interest'])}; other bond interest {_money(report['other_fixed_income_interest'])}")
    lines.extend(["", f"As of {report['as_of']:%b %d, %Y} • History: {report['covered_from']:%b %d, %Y}–{report['covered_through']:%b %d, %Y}",
                  "Available records only; earlier deposits and interest may be unavailable.",
                  "Future CD interest uses simple ACT/365, excludes accrued interest and assumes holding to maturity.",
                  "CD estimate excludes funds; SGOV/VRIG distributions vary. Final CD payment requires confirmed terms."])
    material = []
    for warning in report["warnings"]:
        lower = warning.lower()
        if lower.startswith(("transaction totals", "amounts assume", "future interest", "maturity cash projection")):
            continue
        if "unposted fund" in lower or "unidentified fund" in lower:
            warning = "Pending or unidentified fund payments are excluded."
        elif "non-usd" in lower or "currency" in lower:
            warning = "Non-USD or conflicting-currency amounts are excluded; affected totals are unavailable."
        elif "other account holdings" in lower:
            warning = "Other holdings are excluded; cash and deposits are account-wide."
        elif "missing broker values" in lower:
            warning = "Some security details are unavailable; confirm them before sharing."
        elif "unclassified funds" in lower:
            warning = "Only SGOV and VRIG funds are classified; other funds are excluded."
        elif "unmatched interest" in lower:
            warning = "Unmatched interest is excluded pending confirmation."
        material.append(warning)
    lines.extend(dict.fromkeys(material))
    return "\n".join(lines)
