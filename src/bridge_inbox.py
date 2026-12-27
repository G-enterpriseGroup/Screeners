"""Dedicated outbound client for owner-scoped Terminal 8 draft delivery.

The inbox receives tickets and status receipts only. It never reads broker
credentials or calls a broker. Mutating requests are issued once; uncertain
submission reservations must be reconciled rather than retried automatically.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import math
import re
import time
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from src.bridge_tickets import normalize_ticket


DEFAULT_BASE_URL = "https://etrade-bridge.rajsingh-roc.chatgpt.site"
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_HASH = re.compile(r"[a-f0-9]{64}\Z")
_STATES = {"QUEUED", "CLAIMED", "IMPORTED", "PREVIEWED", "SUBMITTING", "SUBMITTED", "UNKNOWN", "REJECTED", "DISMISSED", "EXPIRED"}
_ACTIONS = {"import", "previewed", "reserve_submission", "result", "dismiss"}
_MAX_RESPONSE_BYTES = 512 * 1024


class InboxError(RuntimeError):
    """A credential-free inbox error suitable for displaying in the terminal."""


class InboxConfigurationError(InboxError):
    pass


class InboxAuthError(InboxError):
    pass


class InboxConflictError(InboxError):
    pass


class InboxValidationError(InboxError):
    pass


def _text(value: Any, name: str, *, maximum: int = 256, empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > maximum or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise InboxValidationError(f"Bridge inbox {name} is invalid.")
    value = value.strip()
    if not value and not empty:
        raise InboxValidationError(f"Bridge inbox {name} is required.")
    return value


def _identifier(value: Any, name: str = "draft ID") -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise InboxValidationError(f"Bridge inbox {name} is invalid.")
    return value


def _revision(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= 2**53 - 1:
        raise InboxValidationError("Bridge inbox revision is invalid.")
    return value


def _epoch(value: Any, name: str) -> float:
    try:
        if isinstance(value, str) and not re.fullmatch(r"\d+(?:\.\d+)?", value):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError
            result = parsed.timestamp()
        else:
            if isinstance(value, bool):
                raise ValueError
            result = float(value)
        if not math.isfinite(result) or result <= 0:
            raise ValueError
        return result
    except (TypeError, ValueError, OverflowError, OSError):
        raise InboxValidationError(f"Bridge inbox {name} is invalid.") from None


def _origin(value: str) -> tuple[str, str, int]:
    try:
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError
        return parsed.scheme, parsed.hostname.lower(), parsed.port or 443
    except (ValueError, TypeError):
        raise InboxConfigurationError("Bridge inbox requires a valid HTTPS origin without embedded credentials.") from None


@dataclass(frozen=True)
class InboxConfig:
    api_token: str = field(repr=False)
    site_access_token: str = field(repr=False)
    base_url: str = DEFAULT_BASE_URL
    terminal_id: str = "terminal8"

    def __post_init__(self) -> None:
        for name in ("api_token", "site_access_token"):
            try:
                _text(getattr(self, name), "credential", maximum=8192)
            except InboxValidationError:
                raise InboxConfigurationError("Configure both dedicated [bridge_inbox] api_token and site_access_token values.") from None
        _origin(self.base_url)
        parsed = urlsplit(self.base_url)
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise InboxConfigurationError("Bridge inbox base_url must be an HTTPS origin only.")
        try:
            _identifier(self.terminal_id, "terminal ID")
        except InboxValidationError:
            raise InboxConfigurationError("Bridge inbox terminal_id is invalid.") from None
        object.__setattr__(self, "base_url", self.base_url.rstrip("/"))
        object.__setattr__(self, "api_token", self.api_token.strip())
        object.__setattr__(self, "site_access_token", self.site_access_token.strip())

    @classmethod
    def from_runtime(cls, secrets: Mapping | None = None) -> InboxConfig | None:
        if secrets is None:
            try:
                import streamlit as st

                section = st.secrets.get("bridge_inbox", {})
            except (FileNotFoundError, KeyError):
                return None
        else:
            section = secrets.get("bridge_inbox", {})
        if not isinstance(section, Mapping):
            raise InboxConfigurationError("Bridge inbox settings must use a dedicated [bridge_inbox] section.")
        if not section:
            return None
        allowed = {"base_url", "terminal_id", "api_token", "site_access_token"}
        values = {name: section[name] for name in allowed if name in section}
        if any(not isinstance(value, str) for value in values.values()):
            raise InboxConfigurationError("Bridge inbox settings must be strings.")
        values.setdefault("api_token", "")
        values.setdefault("site_access_token", "")
        return cls(**values)


def _strict_json(value: str) -> Any:
    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = item
        return result

    def constant(_):
        raise ValueError("nonfinite number")

    return json.loads(value, object_pairs_hook=pairs, parse_constant=constant)


def validate_draft(raw: Any, *, now: float | None = None, allow_expired: bool = False) -> dict[str, Any]:
    """Authenticate exact ticket bytes and retain research/account provenance."""
    if not isinstance(raw, dict):
        raise InboxValidationError("Bridge inbox returned an invalid draft.")
    draft_id = _identifier(raw.get("id"))
    revision = _revision(raw.get("revision"))
    state = raw.get("state")
    if not isinstance(state, str) or state not in _STATES:
        raise InboxValidationError("Bridge inbox draft state is invalid.")
    ticket_json = raw.get("ticket_json")
    if not isinstance(ticket_json, str):
        raise InboxValidationError("Bridge inbox draft has no exact ticket JSON.")
    try:
        ticket_bytes = ticket_json.encode("utf-8", errors="strict")
    except UnicodeError:
        raise InboxValidationError("Bridge inbox ticket encoding is invalid.") from None
    digest = raw.get("ticket_hash")
    if (len(ticket_bytes) > 64000 or not isinstance(digest, str) or not _HASH.fullmatch(digest)
            or hashlib.sha256(ticket_bytes).hexdigest() != digest):
        raise InboxValidationError("Bridge inbox ticket integrity check failed.")
    try:
        ticket = normalize_ticket(_strict_json(ticket_json))
    except (ValueError, TypeError, KeyError, RecursionError):
        raise InboxValidationError("Bridge inbox ticket could not be validated; no ticket was imported.") from None
    requested = raw.get("requested_account")
    if requested is not None:
        requested = _text(requested, "requested account", maximum=256, empty=True)
    created = _epoch(raw.get("created_at"), "creation time")
    expires = _epoch(raw.get("expires_at"), "expiration time")
    current = time.time() if now is None else float(now)
    if expires <= created or created > current + 300:
        raise InboxValidationError("Bridge inbox draft times are inconsistent.")
    expired = expires <= current
    if expired and not allow_expired:
        raise InboxValidationError("Bridge inbox draft has expired; request a new draft.")
    source = _text(raw.get("source") or "ChatGPT", "source", maximum=256)
    return {**raw, "id": draft_id, "revision": revision, "state": state, "ticket": ticket,
            "ticket_json": ticket_json, "ticket_hash": digest, "requested_account": requested,
            "created_at": created, "expires_at": expires, "expired": expired, "source": source}


def resolve_requested_account(requested_account: str | None, live_accounts: Any) -> str | None:
    """Resolve only a unique active account; explicit requests never fall back."""
    if requested_account is not None and not isinstance(requested_account, str):
        raise InboxValidationError("Bridge requested account is invalid.")
    query = " ".join(str(requested_account or "").casefold().split())
    accounts = [account for account in (live_accounts or []) if isinstance(account, dict) and account.get("accountIdKey")]
    active = [account for account in accounts if str(account.get("accountStatus") or "ACTIVE").upper() == "ACTIVE"]
    if not query:
        matches = [account for account in active if str(account.get("accountId") or "").endswith("5474")]
        if len(matches) > 1:
            raise InboxValidationError("The default Bridge account is ambiguous; select an account explicitly.")
        return str(matches[0]["accountIdKey"]) if matches else None

    suffix = None
    name = query
    suffix_match = re.fullmatch(r"(?:(.*?)\s*(?:[•(]|ending(?:\s+in)?|x|\*+)\s*)?(\d{4})\)?", query)
    if suffix_match:
        name = (suffix_match.group(1) or "").strip()
        suffix = suffix_match.group(2)
    elif re.fullmatch(r".+\s+\d{4}", query):
        name, suffix = query.rsplit(" ", 1)

    def names(account):
        return {" ".join(str(account.get(field) or "").casefold().split())
                for field in ("accountDesc", "accountName", "selection_name", "account_name")} - {""}

    candidates = [account for account in active if suffix is None or str(account.get("accountId") or "").endswith(suffix)]
    exact = [account for account in candidates if not name or name in names(account)]
    matches = exact or [account for account in candidates if len(name.split()) == 1 and any(value.split()[0] == name for value in names(account))]
    # Duplicate inventory rows for one actual key do not create an ambiguity.
    keys = list(dict.fromkeys(str(account["accountIdKey"]) for account in matches))
    if len(keys) != 1:
        reason = "ambiguous" if keys else "unavailable"
        raise InboxValidationError(f"The requested Bridge account is {reason}; choose the exact account before preview.")
    return keys[0]


class BridgeInboxClient:
    def __init__(self, config: InboxConfig, *, session: Any = None):
        self.config = config
        self._http = session or requests.Session()

    @property
    def safe_status(self) -> str:
        return "Bridge inbox configured."

    def _request(self, method: str, path: str, *, params: dict | None = None, payload: dict | None = None) -> dict:
        if not path.startswith("/api/terminal/") or ".." in path or "?" in path or "#" in path:
            raise InboxValidationError("Bridge inbox request path is invalid.")
        url = self.config.base_url + path
        if _origin(url) != _origin(self.config.base_url):
            raise InboxConfigurationError("Bridge inbox request origin does not match its configuration.")
        try:
            response = self._http.request(method, url, params=params, json=payload,
                headers={"Authorization": "Bearer " + self.config.api_token,
                         "OAI-Sites-Authorization": "Bearer " + self.config.site_access_token,
                         "Accept": "application/json", "Content-Type": "application/json"},
                timeout=15, allow_redirects=False)
        except requests.RequestException:
            raise InboxError("Bridge inbox could not be reached. The request was not automatically retried.") from None
        status = response.status_code
        if 300 <= status < 400 or getattr(response, "history", None):
            raise InboxAuthError("Bridge inbox redirected the request; verify its private Site access configuration.")
        response_url = getattr(response, "url", None)
        if isinstance(response_url, str) and response_url and _origin(response_url) != _origin(self.config.base_url):
            raise InboxAuthError("Bridge inbox response came from an unexpected origin.")
        if status in {401, 403}:
            raise InboxAuthError("Bridge inbox access was denied; verify the dedicated inbox and private Site access credentials.")
        if status in {409, 412}:
            raise InboxConflictError("Bridge draft changed or was claimed elsewhere. Refresh its status before continuing.")
        if status == 404:
            raise InboxError("Bridge inbox or draft was not found; verify the configured service and draft reference.")
        if status == 429:
            raise InboxError("Bridge inbox is rate limited; retry later. No request was automatically retried.")
        if not 200 <= status < 300:
            raise InboxError(f"Bridge inbox request failed (HTTP {int(status)}). No request was automatically retried.")
        try:
            content = response.content
            if len(content) > _MAX_RESPONSE_BYTES:
                raise ValueError
            result = _strict_json(content.decode("utf-8"))
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (ValueError, TypeError, UnicodeError, RecursionError):
            raise InboxValidationError("Bridge inbox returned an invalid or oversized JSON response.") from None

    def list_drafts(self, *, limit: int = 25, cursor: str | None = None) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise InboxValidationError("Bridge inbox page size must be 1 through 100.")
        params = {"terminal_id": self.config.terminal_id, "limit": limit}
        if cursor is not None:
            params["cursor"] = _text(cursor, "cursor", maximum=2048)
        result = self._request("GET", "/api/terminal/inbox", params=params)
        if type(result.get("schema_version")) is not int or result.get("schema_version") != 1 or result.get("terminal_id") != self.config.terminal_id or not isinstance(result.get("drafts"), list):
            raise InboxValidationError("Bridge inbox page schema or terminal scope does not match.")
        cursor = result.get("next_cursor")
        if cursor is not None:
            cursor = _text(cursor, "next cursor", maximum=2048, empty=True) or None
        if len(result["drafts"]) > limit:
            raise InboxValidationError("Bridge inbox page exceeds its requested size.")
        # The inbox can include audit-only EXPIRED/completed records. Loading
        # or claiming still performs the default strict expiration check.
        drafts = [validate_draft(draft, allow_expired=True) for draft in result["drafts"]]
        if any(draft.get("terminal_id", self.config.terminal_id) != self.config.terminal_id for draft in drafts):
            raise InboxValidationError("Bridge inbox draft terminal scope does not match.")
        if len({draft["id"] for draft in drafts}) != len(drafts):
            raise InboxValidationError("Bridge inbox returned duplicate draft IDs.")
        return {**result, "drafts": drafts, "next_cursor": cursor}

    def get_draft(self, draft_id: str, *, allow_expired: bool = False) -> dict[str, Any]:
        draft_id = _identifier(draft_id)
        result = self._request("GET", "/api/terminal/drafts/" + quote(draft_id, safe=""), params={"terminal_id": self.config.terminal_id})
        draft = validate_draft(result.get("draft", result), allow_expired=allow_expired)
        if draft["id"] != draft_id or draft.get("terminal_id", self.config.terminal_id) != self.config.terminal_id:
            raise InboxValidationError("Bridge inbox returned a different draft reference.")
        return draft

    def heartbeat(self, *, connected: bool, expires_at: float | None, accounts: list[dict], client_session_id: str) -> dict:
        if type(connected) is not bool or not isinstance(accounts, list) or len(accounts) > 100:
            raise InboxValidationError("Bridge terminal connection summary is invalid.")
        expires = None if expires_at is None else _epoch(expires_at, "connection expiration")
        safe_accounts = []
        for account in accounts:
            if not isinstance(account, dict):
                raise InboxValidationError("Bridge terminal account summary is invalid.")
            last4 = account.get("last4")
            if not isinstance(last4, str) or not re.fullmatch(r"\d{4}", last4):
                raise InboxValidationError("Bridge terminal account suffix is invalid.")
            safe_accounts.append({"selection_name": _text(account.get("selection_name"), "account selection name"),
                                  "account_name": _text(account.get("account_name"), "account name"),
                                  "last4": last4, "status": _text(account.get("status"), "account status", maximum=40)})
        payload = {"terminal_id": self.config.terminal_id, "connected": connected, "expires_at": expires,
                   "accounts": safe_accounts, "client_session_id": _identifier(client_session_id, "session ID")}
        return self._request("POST", "/api/terminal/heartbeat", payload=payload)

    def claim(self, draft_id: str, expected_revision: int, client_session_id: str) -> dict[str, Any]:
        draft_id = _identifier(draft_id)
        revision = _revision(expected_revision)
        result = self._request("POST", "/api/terminal/claim", payload={"terminal_id": self.config.terminal_id,
            "draft_id": draft_id, "expected_revision": revision, "client_session_id": _identifier(client_session_id, "session ID")})
        draft = validate_draft(result.get("draft"))
        lease = _text(result.get("lease_token"), "claim token", maximum=8192)
        if (draft["id"] != draft_id or draft["revision"] < revision or draft["state"] not in {"CLAIMED", "IMPORTED", "PREVIEWED"}
                or draft.get("terminal_id", self.config.terminal_id) != self.config.terminal_id):
            raise InboxValidationError("Bridge inbox claim does not match the exact draft revision and state.")
        return {**result, "draft": draft, "lease_token": lease}

    def update(self, draft_id: str, expected_revision: int, client_session_id: str, lease_token: str,
               action: str, *, account_selection_name: str | None = None, result: dict | None = None) -> dict[str, Any]:
        draft_id = _identifier(draft_id)
        revision = _revision(expected_revision)
        if action not in _ACTIONS:
            raise InboxValidationError("Bridge inbox update action is invalid.")
        payload = {"terminal_id": self.config.terminal_id, "draft_id": draft_id, "expected_revision": revision,
                   "client_session_id": _identifier(client_session_id, "session ID"),
                   "lease_token": _text(lease_token, "claim token", maximum=8192), "action": action}
        if account_selection_name is not None:
            payload["account_selection_name"] = _text(account_selection_name, "account selection name")
        if action == "reserve_submission" and not payload.get("account_selection_name"):
            raise InboxValidationError("Bridge submission reservation requires the exact reviewed account.")
        if action == "result":
            if (not isinstance(result, dict) or not isinstance(result.get("status"), str)
                    or result.get("status") not in {"SUBMITTED", "UNKNOWN", "REJECTED"}):
                raise InboxValidationError("Bridge submission result status is invalid.")
            safe_result = {"status": result["status"]}
            if result.get("order_id") is not None:
                order_id = result["order_id"]
                if isinstance(order_id, bool) or not isinstance(order_id, (str, int)):
                    raise InboxValidationError("Bridge broker order ID is invalid.")
                safe_result["order_id"] = _text(str(order_id), "broker order ID", maximum=100)
            if result.get("message") is not None:
                safe_result["message"] = _text(result["message"], "result message", maximum=1000, empty=True)
            payload["result"] = safe_result
        elif result is not None:
            raise InboxValidationError("Bridge submission results are only valid for a result update.")
        response = self._request("POST", "/api/terminal/update", payload=payload)
        draft = validate_draft(response.get("draft"), allow_expired=action == "result")
        expected_state = {"import": "IMPORTED", "previewed": "PREVIEWED", "reserve_submission": "SUBMITTING",
                          "dismiss": "DISMISSED", "result": (result or {}).get("status")}[action]
        if (draft["id"] != draft_id or draft["revision"] < revision or draft["state"] != expected_state
                or draft.get("terminal_id", self.config.terminal_id) != self.config.terminal_id):
            raise InboxValidationError("Bridge inbox update does not match the exact draft revision and state.")
        if action == "reserve_submission" and (draft["revision"] <= revision or response.get("reservation_created") is not True):
            raise InboxConflictError("Bridge submission was not newly reserved. Do not retry the broker submission; reconcile this draft first.")
        return {**response, "draft": draft}


def configured_inbox(secrets: Mapping | None = None) -> BridgeInboxClient | None:
    config = InboxConfig.from_runtime(secrets)
    return BridgeInboxClient(config) if config is not None else None
