"""Optional encrypted recovery of an existing E*TRADE authorization.

Uses only the dedicated Pop background store/key. No accounts, OAuth request
tokens, verifiers, passwords, consumer secrets or order approvals are persisted.
A token must be saved before process loss; the first rollout cannot recover an
authorization that existed only in the previous process's memory.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import threading
import time

import requests

from src.pop_lab_background import BackgroundConfig, BackgroundStore


class SessionResumeError(RuntimeError):
    """Credential-free recovery/disconnect failure suitable for the terminal."""


class _AuthHttp(requests.Session):
    def request(self, method, url, **kwargs):
        kwargs["timeout"] = (3, 6)
        return super().request(method, url, **kwargs)


def _finite(value):
    try:
        value = float(value) if not isinstance(value, bool) else math.nan
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _token(value):
    if not isinstance(value, dict):
        return None
    pair = {key: value.get(key) for key in ("oauth_token", "oauth_token_secret")}
    issued = _finite(value.get("issued_at"))
    if issued is None or issued <= 0 or any(not isinstance(v, str) or not v or len(v)>4096 for v in pair.values()):
        return None
    return {**pair, "issued_at": issued}


def _valid(token, activity, inactivity_seconds, timezone, now):
    from src.session_persistence import _expiry_times
    activity = _finite(activity)
    if token is None or activity is None or token["issued_at"] > activity or activity > now:
        return False
    expiry, hard_expiry = _expiry_times(token, activity, inactivity_seconds, timezone)
    return now < expiry and now < hard_expiry


def broker_authorization_check(token, consumer_key, consumer_secret, environment, *, revoke=False):
    """Verify once without activity touch, or explicitly revoke on disconnect."""
    from src.etrade_client import ETradeClient
    client = None
    try:
        token = _token(token)
        if token is None:
            return False
        client = ETradeClient(consumer_key, consumer_secret, token["oauth_token"], token["oauth_token_secret"], environment)
        response = client.session.get(client.base + ("/oauth/revoke_access_token" if revoke else "/v1/market/quote/SPY"),
            params={} if revoke else {"detailFlag": "ALL"},
            headers={"Accept": "text/plain" if revoke else "application/json"},
            timeout=(3, 6), allow_redirects=False)
        if response.status_code != 200:
            return False
        if revoke:
            return response.text.strip().lower() == "revoked access token"
        records = response.json().get("QuoteResponse", {}).get("QuoteData", [])
        records = records if isinstance(records, list) else [records]
        return any(isinstance(row, dict) and isinstance(row.get("Product"), dict)
            and row["Product"].get("symbol") == "SPY" and row.get("quoteStatus") != "INVALID" for row in records)
    except Exception:
        return False
    finally:
        if client is not None:
            try:
                client.session.close()
            except Exception:
                pass


class SessionResumeStore:
    def __init__(self, store, vault_key, consumer_key, consumer_secret, environment="live", *,
                 clock=time.time, verify=None, revoke=None):
        if not vault_key or vault_key == "default" or not consumer_key or not consumer_secret or environment not in {"live", "sandbox"}:
            raise SessionResumeError("Session recovery requires an unlocked, configured terminal scope.")
        self.store, self.clock = store, clock
        self._consumer_key, self._consumer_secret = consumer_key, consumer_secret
        self.environment = environment
        self._key = base64.urlsafe_b64decode(store.config.runner_key)
        self.scope = hmac.new(self._key, b"etrade-resume-owner-v1:" + json.dumps(
            [str(vault_key), consumer_key, environment], separators=(",", ":")).encode(), hashlib.sha256).hexdigest()
        self.path = "pop-lab/v1/oauth/" + self.scope + ".enc"
        self._lock = threading.RLock()
        self._last_id, self._last_activity, self._next_save = None, None, 0.0
        self._failed_id, self._retry_save_at, self._retry_restore_at = None, 0.0, 0.0
        self._revoked_ids = set()
        self._verify = verify or (lambda token: broker_authorization_check(token, consumer_key, consumer_secret, environment))
        self._revoke = revoke or (lambda token: broker_authorization_check(token, consumer_key, consumer_secret, environment, revoke=True))

    def _identity(self, token):
        return hmac.new(self._key, b"etrade-authorization-v1:" + json.dumps(
            token, sort_keys=True, separators=(",", ":")).encode(), hashlib.sha256).hexdigest()

    def _checked(self, document):
        if not isinstance(document, dict) or document.get("schema") != 1 or document.get("purpose") != "etrade-resume-v1" or document.get("scope") != self.scope:
            raise SessionResumeError("Saved authorization failed scope/format validation.")
        if document.get("state") == "revoked":
            revoked = _finite(document.get("revoked_at"))
            if revoked is None or not 0 < revoked <= self.clock():
                raise SessionResumeError("Saved revocation failed validation.")
        elif document.get("state") == "active":
            token = _token(document.get("token"))
            activity = _finite(document.get("last_activity_at"))
            if (token is None or document.get("session_id") != self._identity(token) or activity is None
                    or not token["issued_at"] <= activity <= self.clock()):
                raise SessionResumeError("Saved authorization failed identity validation.")
        else:
            raise SessionResumeError("Saved authorization failed status validation.")
        return document

    def save(self, token, activity, *, inactivity_seconds, timezone):
        """Checkpoint real activity at most every five minutes, without renewal."""
        token, now = _token(token), self.clock()
        if not _valid(token, activity, inactivity_seconds, timezone, now):
            return False
        identity = self._identity(token)
        with self._lock:
            if identity in self._revoked_ids or identity == self._failed_id and now < self._retry_save_at:
                return False
            if identity == self._last_id and (activity == self._last_activity or now < self._next_save):
                return True
            try:
                def update(current):
                    if current:
                        current = self._checked(current)
                        if current["state"] == "revoked" and token["issued_at"] <= current["revoked_at"]:
                            raise SessionResumeError("This authorization was disconnected.")
                        if current["state"] == "active" and current["session_id"] != identity and token["issued_at"] <= current["token"]["issued_at"]:
                            raise SessionResumeError("A newer authorization is already preserved.")
                    saved_activity = max(float(activity), current["last_activity_at"]) if current and current.get("session_id") == identity else float(activity)
                    return {"schema": 1, "purpose": "etrade-resume-v1", "scope": self.scope,
                        "state": "active", "session_id": identity, "token": token,
                        "last_activity_at": saved_activity}
                self.store._update_document(self.path, update, None)
            except Exception:
                self._failed_id, self._retry_save_at = identity, now+30
                return False
            self._last_id, self._last_activity, self._next_save = identity, activity, now+300
            self._failed_id, self._retry_save_at, self._retry_restore_at = None, 0, 0
            return True

    def restore(self, *, inactivity_seconds, timezone):
        """Read current authority after unlock and verify; do not touch activity."""
        now = self.clock()
        with self._lock:
            if now < self._retry_restore_at:
                return None
            try:
                document = self.store.load_document(self.path)
                if not document:
                    self._retry_restore_at = now+30
                    return None
                document = self._checked(document)
                if document["state"] != "active":
                    self._retry_restore_at = now+30
                    return None
                token, activity = _token(document["token"]), document.get("last_activity_at")
                if not _valid(token, activity, inactivity_seconds, timezone, now) or not self._verify(token):
                    self._retry_restore_at = now+30
                    return None
                # Disconnect/new authorization may have won while the broker
                # check was in flight. Recheck authority before returning it.
                current = self._checked(self.store.load_document(self.path))
                if current["state"] != "active" or current["session_id"] != document["session_id"]:
                    self._retry_restore_at = self.clock()+30
                    return None
                activity = current["last_activity_at"]
                # Neither broker nor store I/O may cross the original timers.
                if not _valid(token, activity, inactivity_seconds, timezone, self.clock()):
                    return None
                return {"token": token, "last_activity_at": activity, "accounts": []}
            except Exception:
                self._retry_restore_at = now+30
                return None

    def clear(self, current_token=None):
        """Confirm a CAS tombstone or broker revoke before caller forgets memory."""
        now, token = self.clock(), _token(current_token)
        with self._lock:
            try:
                def tombstone(current):
                    if current:
                        current = self._checked(current)
                    revoked = max(now, current.get("revoked_at", 0)) if current else now
                    return {"schema": 1, "purpose": "etrade-resume-v1", "scope": self.scope,
                            "state": "revoked", "revoked_at": revoked}
                self.store._update_document(self.path, tombstone, None)
            except Exception:
                # An old encrypted record cannot restore a broker-revoked token:
                # every durable restore performs an uncached authorization check.
                try:
                    confirmed = token is not None and self._revoke(token)
                except Exception:
                    confirmed = False
                if not confirmed:
                    raise SessionResumeError("Disconnect could not be confirmed. The authorization was not forgotten; retry Disconnect.") from None
            if token is not None:
                self._revoked_ids.add(self._identity(token))
            self._last_id, self._last_activity, self._next_save = None, None, now+30
            self._retry_restore_at = now+30
            return True


_STORES = {}
_STORES_LOCK = threading.Lock()


def configured_store(vault_key, consumer_key, consumer_secret, environment="live"):
    """Use dedicated configuration only; absent config retains memory behavior."""
    config = BackgroundConfig.from_runtime()
    if config is None:
        return None
    if not consumer_key or not consumer_secret or not vault_key or vault_key == "default" or environment not in {"live", "sandbox"}:
        raise SessionResumeError("Session recovery requires an unlocked, configured terminal scope.")
    identity = hashlib.sha256(json.dumps([vault_key, consumer_key, consumer_secret, environment,
        config.github_token, config.runner_key], separators=(",", ":")).encode()).hexdigest()
    with _STORES_LOCK:
        if identity not in _STORES:
            if len(_STORES) >= 64:
                _STORES.pop(next(iter(_STORES)))
            _STORES[identity] = SessionResumeStore(BackgroundStore(config, session=_AuthHttp()),
                vault_key, consumer_key, consumer_secret, environment)
        return _STORES[identity]
