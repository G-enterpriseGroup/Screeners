"""E*TRADE OAuth 1.0a client for Raj's Terminal.

Account and market calls are read-only except for explicitly reviewed order
requests. Option Book remains preview-only; Risk Sizing may use preview, place,
order-list, and explicit cancel methods for its confirmed live stock workflow.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable
from urllib.parse import quote

from requests_oauthlib import OAuth1Session


LIVE_BASE = "https://api.etrade.com"
SANDBOX_BASE = "https://apisb.etrade.com"
AUTHORIZE_URL = "https://us.etrade.com/e/t/etws/authorize"


class ETradeError(RuntimeError):
    pass


@dataclass(frozen=True)
class RequestCredentials:
    oauth_token: str
    oauth_token_secret: str
    authorization_url: str


def _base(environment: str) -> str:
    return LIVE_BASE if str(environment).lower() == "live" else SANDBOX_BASE


def _json_response(response) -> dict[str, Any]:
    if response.status_code == 401:
        raise ETradeError(
            "E*TRADE rejected the token. Renew it if it is still the same day, "
            "or reconnect and enter a new verification code."
        )
    try:
        response.raise_for_status()
    except Exception as exc:
        message = response.text.strip()[:500]
        raise ETradeError(f"E*TRADE returned HTTP {response.status_code}: {message}") from exc
    try:
        return response.json()
    except Exception as exc:
        raise ETradeError("E*TRADE returned a response that was not JSON.") from exc


def begin_authorization(
    consumer_key: str,
    consumer_secret: str,
    environment: str = "live",
) -> RequestCredentials:
    base = _base(environment)
    oauth = OAuth1Session(
        consumer_key,
        client_secret=consumer_secret,
        callback_uri="oob",
    )
    try:
        token = oauth.fetch_request_token(f"{base}/oauth/request_token")
    except Exception as exc:
        raise ETradeError(f"Could not start E*TRADE authorization: {exc}") from exc

    request_key = token.get("oauth_token")
    request_secret = token.get("oauth_token_secret")
    if not request_key or not request_secret:
        raise ETradeError("E*TRADE did not return a complete request token.")

    url = f"{AUTHORIZE_URL}?key={quote(consumer_key)}&token={quote(request_key)}"
    return RequestCredentials(request_key, request_secret, url)


def complete_authorization(
    consumer_key: str,
    consumer_secret: str,
    request_token: str,
    request_token_secret: str,
    verifier: str,
    environment: str = "live",
) -> dict[str, str]:
    oauth = OAuth1Session(
        consumer_key,
        client_secret=consumer_secret,
        resource_owner_key=request_token,
        resource_owner_secret=request_token_secret,
        verifier=str(verifier).strip(),
    )
    try:
        token = oauth.fetch_access_token(f"{_base(environment)}/oauth/access_token")
    except Exception as exc:
        raise ETradeError(f"E*TRADE could not verify that code: {exc}") from exc

    access_key = token.get("oauth_token")
    access_secret = token.get("oauth_token_secret")
    if not access_key or not access_secret:
        raise ETradeError("E*TRADE did not return a complete access token.")
    return {"oauth_token": access_key, "oauth_token_secret": access_secret}


class ETradeClient:
    """Authenticated E*TRADE client with explicit preview/place order transport."""

    def __init__(
        self,
        consumer_key: str,
        consumer_secret: str,
        oauth_token: str,
        oauth_token_secret: str,
        environment: str = "live",
    ) -> None:
        self.base = _base(environment)
        self.session = OAuth1Session(
            consumer_key,
            client_secret=consumer_secret,
            resource_owner_key=oauth_token,
            resource_owner_secret=oauth_token_secret,
        )

    def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        allow_no_content: bool = False,
    ) -> dict[str, Any]:
        response = self.session.get(
            f"{self.base}{path}",
            params=params or {},
            headers={"Accept": "application/json"},
            timeout=30,
        )
        if allow_no_content and response.status_code == 204:
            return {}
        return _json_response(response)

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """POST JSON to an authenticated E*TRADE endpoint."""
        response = self.session.post(
            f"{self.base}{path}",
            json=payload,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=30,
        )
        return _json_response(response)

    def _put(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """PUT JSON to an authenticated E*TRADE endpoint."""
        response = self.session.put(
            f"{self.base}{path}",
            json=payload,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=30,
        )
        return _json_response(response)

    def renew(self) -> None:
        response = self.session.get(
            f"{self.base}/oauth/renew_access_token",
            headers={"Accept": "text/plain"},
            timeout=30,
        )
        if not response.ok:
            _json_response(response)

    def list_accounts(self) -> list[dict[str, Any]]:
        data = self._get("/v1/accounts/list")
        accounts = _find_key(data, "account")
        return _as_list(accounts)

    def get_balance(self, account_id_key: str) -> dict[str, Any]:
        return self._get(
            f"/v1/accounts/{quote(account_id_key, safe='')}/balance",
            {"instType": "BROKERAGE", "realTimeNAV": "true"},
        )

    def get_portfolio(self, account_id_key: str) -> list[dict[str, Any]]:
        all_positions: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self._get(
                f"/v1/accounts/{quote(account_id_key, safe='')}/portfolio",
                {
                    "count": 50,
                    "pageNumber": page,
                    "totalsRequired": "true",
                    "view": "COMPLETE",
                },
            )
            positions = _as_list(_find_key(data, "position"))
            all_positions.extend(p for p in positions if isinstance(p, dict))
            total_pages = _coerce_int(_find_key(data, "totalNoOfPages"), default=1)
            if page >= total_pages:
                break
            page += 1
        return all_positions

    def get_position_lots(self, account_id_key: str, position_id: str | int) -> dict[str, Any]:
        """Read E*TRADE's detailed tax lots for one currently held position.

        Unlike the usual Portfolio list response, this endpoint exposes
        acquiredDate, remainingQty, and lot price even for old positions.
        The Acquisition tab alone calls this method for unreconciled holdings.
        """
        account_id_key = str(account_id_key or "").strip()
        position_id = str(position_id or "").strip()
        if not account_id_key or not position_id or not position_id.isdigit():
            raise ETradeError("Valid account and numeric position ID required for lot details.")
        return self._get(
            f"/v1/accounts/{quote(account_id_key, safe='')}/portfolio/{quote(position_id, safe='')}",
            allow_no_content=True,
        )

    def get_transactions(
        self,
        account_id_key: str,
        *,
        start_date: Any | None = None,
        end_date: Any | None = None,
        sort_order: str = "ASC",
        count: int = 50,
    ) -> list[dict[str, Any]]:
        """Return brokerage transactions, following E*TRADE marker pagination."""
        account_id_key = str(account_id_key or "").strip()
        if not account_id_key:
            raise ETradeError("A valid E*TRADE account is required for transactions.")

        def format_date(value: Any | None) -> str | None:
            if value is None:
                return None
            if hasattr(value, "strftime"):
                return value.strftime("%m%d%Y")
            text = str(value).strip()
            if len(text) == 8 and text.isdigit():
                return text
            if len(text) == 10 and text[4] == "-" and text[7] == "-":
                year, month, day = text.split("-")
                return f"{month}{day}{year}"
            raise ETradeError("Transaction dates must be date objects, MMDDYYYY, or YYYY-MM-DD.")

        order = str(sort_order or "ASC").strip().upper()
        if order not in {"ASC", "DESC"}:
            raise ETradeError("Transaction sort order must be ASC or DESC.")
        page_count = max(1, min(50, int(count or 50)))
        start = format_date(start_date)
        end = format_date(end_date)
        if bool(start) != bool(end):
            raise ETradeError("Provide both start_date and end_date for transaction history.")

        params: dict[str, Any] = {"count": page_count, "sortOrder": order}
        if start and end:
            params["startDate"] = start
            params["endDate"] = end

        transactions: list[dict[str, Any]] = []
        marker = ""
        seen_markers: set[str] = set()
        while True:
            page_params = dict(params)
            if marker:
                page_params["marker"] = marker
            data = self._get(
                f"/v1/accounts/{quote(account_id_key, safe='')}/transactions",
                page_params,
                allow_no_content=True,
            )
            if not data:
                break
            batch = _as_list(_find_key(data, "Transaction"))
            transactions.extend(row for row in batch if isinstance(row, dict))
            next_marker = str(_find_key(data, "marker") or "").strip()
            if not next_marker or next_marker == marker or next_marker in seen_markers:
                break
            seen_markers.add(next_marker)
            marker = next_marker
        return transactions

    def get_transaction_details(
        self,
        account_id_key: str,
        transaction_id: str | int,
        *,
        store_id: int = 0,
    ) -> dict[str, Any]:
        """Read one transaction's broker details, including its order reference."""
        account_id_key = str(account_id_key or "").strip()
        identifier = str(transaction_id or "").strip()
        if not account_id_key:
            raise ETradeError("A valid E*TRADE account is required for transaction details.")
        if (isinstance(transaction_id, bool) or not identifier.isascii()
                or not identifier.isdigit() or not any(char != "0" for char in identifier)):
            raise ETradeError("A positive numeric transaction ID is required for transaction details.")
        if isinstance(store_id, bool) or not isinstance(store_id, int) or store_id < 0:
            raise ETradeError("Transaction store_id must be a nonnegative integer.")
        data = self._get(
            f"/v1/accounts/{quote(account_id_key, safe='')}/transactions/{quote(identifier, safe='')}",
            {"storeId": store_id},
        )
        if not isinstance(data, dict):
            raise ETradeError("E*TRADE did not return transaction details as an object.")
        return data

    def get_quote(self, symbol: str) -> dict[str, Any]:
        symbol = str(symbol).strip().upper()
        if not symbol:
            raise ETradeError("Enter a symbol first.")
        return self._get(
            f"/v1/market/quote/{quote(symbol, safe='')}",
            {"detailFlag": "ALL"},
        )

    def preview_order(
        self,
        account_id_key: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Broker-validate an order without placing or executing it."""
        account_id_key = str(account_id_key or "").strip()
        if not account_id_key:
            raise ETradeError("A valid E*TRADE account is required for order preview.")
        if not isinstance(payload, dict) or "PreviewOrderRequest" not in payload:
            raise ETradeError("A valid PreviewOrderRequest payload is required.")
        return self._post(
            f"/v1/accounts/{quote(account_id_key, safe='')}/orders/preview.json",
            payload,
        )

    def place_order(
        self,
        account_id_key: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Submit a previously previewed order to E*TRADE."""
        account_id_key = str(account_id_key or "").strip()
        if not account_id_key:
            raise ETradeError("A valid E*TRADE account is required for order placement.")
        if not isinstance(payload, dict) or "PlaceOrderRequest" not in payload:
            raise ETradeError("A valid PlaceOrderRequest payload is required.")
        request = payload.get("PlaceOrderRequest") or {}
        preview_ids = request.get("PreviewIds") if isinstance(request, dict) else None
        if not preview_ids:
            raise ETradeError("E*TRADE placement requires a successful preview ID.")
        return self._post(
            f"/v1/accounts/{quote(account_id_key, safe='')}/orders/place.json",
            payload,
        )

    def list_orders(
        self,
        account_id_key: str,
        *,
        status: str | None = None,
        symbol: str | None = None,
        count: int = 100,
        marker: str | None = None,
    ) -> dict[str, Any]:
        """Return recent E*TRADE orders for fill/status verification."""
        account_id_key = str(account_id_key or "").strip()
        if not account_id_key:
            raise ETradeError("A valid E*TRADE account is required to list orders.")
        params: dict[str, Any] = {"count": max(1, min(100, int(count or 100)))}
        if status:
            params["status"] = str(status).strip().upper()
        if symbol:
            params["symbol"] = str(symbol).strip().upper()
        if marker:
            params["marker"] = str(marker)
        return self._get(
            f"/v1/accounts/{quote(account_id_key, safe='')}/orders",
            params,
            allow_no_content=True,
        )

    def cancel_order(
        self,
        account_id_key: str,
        order_id: int | str,
    ) -> dict[str, Any]:
        """Submit an explicit cancellation request for one existing E*TRADE order."""
        account_id_key = str(account_id_key or "").strip()
        if not account_id_key:
            raise ETradeError("A valid E*TRADE account is required to cancel an order.")
        try:
            order_number = int(str(order_id).strip())
        except (TypeError, ValueError) as exc:
            raise ETradeError("A numeric E*TRADE order ID is required for cancellation.") from exc
        if order_number <= 0:
            raise ETradeError("A positive E*TRADE order ID is required for cancellation.")
        return self._put(
            f"/v1/accounts/{quote(account_id_key, safe='')}/orders/cancel",
            {"CancelOrderRequest": {"orderId": order_number}},
        )

    def get_option_expirations(self, symbol: str) -> dict[str, Any]:
        symbol = str(symbol).strip().upper()
        if not symbol:
            raise ETradeError("Enter a symbol first.")
        return self._get(
            "/v1/market/optionexpiredate",
            {"symbol": symbol, "expiryType": "ALL"},
        )

    def get_option_chain(
        self,
        symbol: str,
        expiry_year: int,
        expiry_month: int,
        expiry_day: int,
        no_of_strikes: int | None = 100,
        chain_type: str = "CALLPUT",
    ) -> dict[str, Any]:
        symbol = str(symbol).strip().upper()
        if not symbol:
            raise ETradeError("Enter a symbol first.")

        params: dict[str, Any] = {
            "symbol": symbol,
            "expiryYear": int(expiry_year),
            "expiryMonth": int(expiry_month),
            "expiryDay": int(expiry_day),
            "chainType": str(chain_type).upper(),
            "includeWeekly": "true",
            "skipAdjusted": "true",
            "optionCategory": "STANDARD",
            "priceType": "ALL",
        }
        if no_of_strikes is not None:
            params["noOfStrikes"] = int(no_of_strikes)

        return self._get("/v1/market/optionchains", params)


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _coerce_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def walk_dicts(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_dicts(child)


def _find_key(value: Any, wanted: str) -> Any:
    wanted = wanted.casefold()
    for node in walk_dicts(value):
        for key, child in node.items():
            if str(key).casefold() == wanted:
                return child
    return None


def find_number(value: Any, *keys: str) -> float | None:
    """Find the first usable numeric value, honoring the requested key priority."""
    for key in keys:
        child = _find_key(value, key)
        try:
            return float(child)
        except (TypeError, ValueError):
            continue
    return None


def option_expiration_dates(payload: dict[str, Any]) -> list[tuple[int, int, int]]:
    """Return option expirations as sorted (year, month, day) tuples."""
    raw = _find_key(payload, "ExpirationDate")
    dates: list[tuple[int, int, int]] = []
    for item in _as_list(raw):
        if not isinstance(item, dict):
            continue
        try:
            dates.append((
                int(item.get("year")),
                int(item.get("month")),
                int(item.get("day")),
            ))
        except (TypeError, ValueError):
            continue
    return sorted(set(dates))


def gamma_wall_summary(payload: dict[str, Any], spot: float) -> dict[str, Any]:
    """Estimate call/put gamma walls from one E*TRADE option-chain expiry.

    Exposure is approximated as gamma × open interest × 100 × spot² × 1%.
    Puts are signed negative for display. If gamma is unavailable for the
    entire side, open interest is used only as a fallback ranking measure.
    """
    try:
        spot = float(spot)
    except (TypeError, ValueError) as exc:
        raise ETradeError("A usable underlying price is required for gamma walls.") from exc
    if spot <= 0:
        raise ETradeError("A positive underlying price is required for gamma walls.")

    pairs = _as_list(_find_key(payload, "OptionPair"))
    call_gex: dict[float, float] = {}
    put_gex: dict[float, float] = {}
    call_oi: dict[float, float] = {}
    put_oi: dict[float, float] = {}

    for pair in pairs:
        if not isinstance(pair, dict):
            continue
        for side, signed_map, oi_map, sign in (
            ("Call", call_gex, call_oi, 1.0),
            ("Put", put_gex, put_oi, -1.0),
        ):
            option = pair.get(side) or pair.get(side.lower())
            if not isinstance(option, dict):
                continue
            strike = find_number(option, "strikePrice", "strike")
            open_interest = find_number(option, "openInterest")
            greeks = (
                option.get("OptionGreeks")
                or option.get("optionGreeks")
                or option.get("optionGreek")
                or {}
            )
            gamma = find_number(greeks, "gamma") if isinstance(greeks, dict) else None
            if strike is None or open_interest is None or open_interest < 0:
                continue
            strike = float(strike)
            oi_map[strike] = oi_map.get(strike, 0.0) + float(open_interest)
            if gamma is None or gamma < 0:
                continue
            exposure = float(gamma) * float(open_interest) * 100.0 * spot * spot * 0.01
            signed_map[strike] = signed_map.get(strike, 0.0) + sign * exposure

    method = "GAMMA×OI"
    if call_gex:
        call_wall, call_value = max(call_gex.items(), key=lambda item: item[1])
    elif call_oi:
        method = "OPEN INTEREST FALLBACK"
        call_wall, call_value = max(call_oi.items(), key=lambda item: item[1])
    else:
        call_wall = call_value = None

    if put_gex:
        put_wall, put_value = min(put_gex.items(), key=lambda item: item[1])
    elif put_oi:
        method = "OPEN INTEREST FALLBACK"
        put_wall, put_value = max(put_oi.items(), key=lambda item: item[1])
        put_value = -float(put_value)
    else:
        put_wall = put_value = None

    if call_wall is None or put_wall is None:
        raise ETradeError(
            "E*TRADE option chain did not contain enough open-interest/Greek data "
            "to estimate both gamma walls."
        )

    return {
        "call_wall": float(call_wall),
        "put_wall": float(put_wall),
        "call_exposure": float(call_value),
        "put_exposure": float(put_value),
        "method": method,
        "contracts_seen": len(pairs),
    }


def quote_summary(payload: dict[str, Any]) -> dict[str, Any]:
    quote_data = _as_list(_find_key(payload, "quoteData"))
    record = quote_data[0] if quote_data and isinstance(quote_data[0], dict) else payload

    last = find_number(record, "lastTrade", "lastPrice")
    bid = find_number(record, "bid")
    ask = find_number(record, "ask")
    if last is None and bid is not None and ask is not None:
        last = (bid + ask) / 2.0
    if last is None:
        raise ETradeError("The quote response did not contain a usable last price.")

    symbol = _find_key(record, "symbol") or ""
    description = _find_key(record, "companyName") or _find_key(record, "securityName") or ""
    return {
        "symbol": str(symbol),
        "description": str(description),
        "last": last,
        "bid": bid,
        "ask": ask,
        "change": find_number(record, "changeClose", "change"),
        "change_pct": find_number(record, "changeClosePercentage", "changePct"),
        "quote_status": _find_key(record, "dateTimeUTC") or _find_key(record, "dateTime"),
    }


def total_account_value(payload: dict[str, Any]) -> float | None:
    return find_number(payload, "totalAccountValue", "netAccountValue")


def normalize_position(position: dict[str, Any]) -> dict[str, Any]:
    product = _find_key(position, "Product")
    product = product if isinstance(product, dict) else {}
    symbol = _find_key(product, "symbol") or _find_key(position, "symbol") or ""
    security_type = _find_key(product, "securityType") or _find_key(position, "securityType") or ""
    quantity = find_number(position, "quantity") or 0.0
    price_paid = find_number(position, "pricePaid", "costPerShare")
    last_price = find_number(position, "lastTrade", "price", "marketPrice")
    market_value = find_number(position, "marketValue")
    total_cost = find_number(position, "totalCost")
    day_gain = find_number(position, "daysGain")
    day_gain_pct = find_number(position, "daysGainPct")
    total_gain = find_number(position, "totalGain")
    total_gain_pct = find_number(position, "totalGainPct")
    pct_portfolio = find_number(position, "pctOfPortfolio")
    week_52_high = find_number(position, "week52High")
    week_52_low = find_number(position, "week52Low")
    from_52_week_high = None
    if last_price is not None and week_52_high not in (None, 0):
        from_52_week_high = (last_price / week_52_high - 1.0) * 100.0
    return {
        "Symbol": str(symbol),
        "Type": str(security_type),
        "Quantity": quantity,
        "Last": last_price,
        "Price Paid": price_paid,
        "Market Value": market_value,
        "Total Cost": total_cost,
        "Day Gain/Loss": day_gain,
        "Day Gain/Loss %": day_gain_pct,
        "Gain/Loss": total_gain,
        "Gain/Loss %": total_gain_pct,
        "% Portfolio": pct_portfolio,
        "52W High": week_52_high,
        "52W Low": week_52_low,
        "% From 52W High": from_52_week_high,
    }
