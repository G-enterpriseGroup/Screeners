"""P.O.P-only encrypted durable jobs and GitHub Actions handoff.

Credentials never enter workflow inputs, checkpoints, logs or artifacts.
This module does not import Streamlit until configuration is requested.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from typing import Any
from urllib.parse import quote, unquote
import uuid
import zlib
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
import requests

from src.pop_lab_jobs import ScanJob, job_signature, _lock

_ID = re.compile(r"[a-f0-9]{32}\Z")
_MAX_DOCUMENT = 45_000_000
_PREFIX = "pop-lab/v1/"
_RAW_PREFIX = _PREFIX + "raw/"
_RAW_LIMIT = 16 * 1024 * 1024
_LEGACY_CHECKPOINT_CHUNK_BYTES = 1024 * 1024
_CHECKPOINT_CHUNK_BYTES = 4 * 1024 * 1024
_CHECKPOINT_SQLITE_LIMIT = 512 * 1024 * 1024  # Legacy single-payload decompression guard only.
_CHECKPOINT_CHUNK_PREFIX = _PREFIX + "checkpoints/chunks/"
_CHECKPOINT_BUNDLE_PREFIX = _PREFIX + "checkpoints/bundles/"
_CHECKPOINT_BUNDLE_CHUNKS = 2
ENGINE_SCHEMA = 2
MODEL_VERSION = "atm-lognormal-act365-zero-carry-v1"


class BackgroundError(RuntimeError):
    """Safe, noncredential-bearing configuration or job failure."""

    def __init__(self, message, *, diagnostic=None):
        self.diagnostic = diagnostic or {}
        super().__init__(message)


@dataclass(frozen=True)
class CheckpointCapture:
    job: ScanJob
    summary: dict
    signature: str
    scan_signature: str
    owner: tuple
    _directory: Any = field(repr=False)

    def close(self):
        self._directory.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _canonical(value) -> bytes:
    def dates(item):
        if isinstance(item, datetime):
            return item.isoformat()
        raise TypeError("Durable documents contain only JSON values and aware timestamps.")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=dates).encode()


def _market_symbols(arguments):
    args = arguments.get("args", []) if isinstance(arguments, dict) else []
    first = args[0] if args and isinstance(args[0], str) else ""
    prefix = "/v1/market/quote/"
    names = unquote(first[len(prefix):] if first.startswith(prefix) else first).upper().split(",")
    return list(dict.fromkeys(name for name in names if re.fullmatch(r"[A-Z][A-Z0-9.-]{0,11}", name)))


def criteria_signature(symbols, settings) -> str:
    return hashlib.sha256(_canonical([ENGINE_SCHEMA, MODEL_VERSION, symbols, settings])).hexdigest()


def comparison_signature(source, symbols, settings):
    """Bind comparison criteria to one immutable captured source checkpoint."""
    pin = {key: source.get(key) for key in ("job_id", "scope", "generation", "signature", "scan_signature", "checkpoint", "engine_schema", "model_version")}
    return hashlib.sha256(_canonical(["recorded_comparison", criteria_signature(symbols, settings), pin])).hexdigest()


def _check_version(document):
    if document.get("engine_schema") != ENGINE_SCHEMA or document.get("model_version") != MODEL_VERSION:
        raise BackgroundError("Saved scan engine/model version differs; start a new scan without reusing this checkpoint.")


def _job_id(value) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise BackgroundError("Invalid background job identity.")
    return value


@dataclass(frozen=True)
class BackgroundConfig:
    github_token: str = field(repr=False)
    runner_key: str = field(repr=False)
    repository: str = "G-enterpriseGroup/Screeners"
    branch: str = "pop-lab-data"
    workflow: str = "pop-lab-scan.yml"
    ref: str = "main"

    def __post_init__(self):
        if not self.github_token or not self.runner_key:
            raise BackgroundError("Configure dedicated POP_LAB_GITHUB_TOKEN and POP_LAB_RUNNER_KEY.")
        try:
            Fernet(self.runner_key.encode("ascii"))
        except (ValueError, UnicodeError):
            raise BackgroundError("POP_LAB_RUNNER_KEY must be a valid Fernet key.") from None
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", self.repository):
            raise BackgroundError("Invalid P.O.P background repository.")
        if self.branch in {"main", "master", self.ref} or not re.fullmatch(r"[\w./-]+", self.branch) or ".." in self.branch:
            raise BackgroundError("Use a dedicated P.O.P data branch, never the application branch.")

    @classmethod
    def from_runtime(cls, secrets=None):
        env_token = str(os.environ.get("POP_LAB_GITHUB_TOKEN") or "").strip()
        env_key = str(os.environ.get("POP_LAB_RUNNER_KEY") or "").strip()
        if env_token and env_key:
            return cls(env_token, env_key)
        if secrets is None:
            try:
                import streamlit as st
                secrets = dict(st.secrets)
            except Exception:
                secrets = {}
        try:
            section = secrets.get("pop_lab", {})
            token = str(env_token or secrets.get("POP_LAB_GITHUB_TOKEN") or section.get("github_token") or "").strip()
            key = str(env_key or secrets.get("POP_LAB_RUNNER_KEY") or section.get("runner_key") or "").strip()
        except Exception:
            raise BackgroundError("Invalid P.O.P background configuration.") from None
        if not token and not key:
            return None
        return cls(token, key)


class BackgroundStore:
    def __init__(self, config: BackgroundConfig, session=None, *, rate_wait=False):
        self.config = config
        self.http = session or requests.Session()
        self.rate_wait = bool(rate_wait)
        self.cipher = Fernet(config.runner_key.encode("ascii"))
        self._cache: dict[str, tuple[float, dict]] = {}
        self._conditional_reads = {}
        self._http_gate = threading.RLock()

    def fork_for_checkpoint(self, *, session=None):
        """Give the publisher its own HTTP session and verified-object caches."""
        other = BackgroundStore(self.config, session, rate_wait=self.rate_wait)
        other._verified_checkpoint_chunks = set(getattr(self, "_verified_checkpoint_chunks", ()))
        other._verified_checkpoint_bundles = set(getattr(self, "_verified_checkpoint_bundles", ()))
        other._checkpoint_bundle_pointers = dict(getattr(self, "_checkpoint_bundle_pointers", {}))
        other._checkpoint_use_chunks = getattr(self, "_checkpoint_use_chunks", False)
        other._legacy_checkpoint_jobs = set(getattr(self, "_legacy_checkpoint_jobs", ()))
        other._http_gate = self._http_gate
        return other

    def scope_for(self, vaultkey: str) -> str:
        if not vaultkey or vaultkey == "default":
            raise BackgroundError("Unlock the terminal before using durable scans.")
        return hmac.new(base64.urlsafe_b64decode(self.config.runner_key),
                        b"pop-owner-v1:" + str(vaultkey).encode(), hashlib.sha256).hexdigest()

    def _api(self, method, suffix, *, conditional_etag=None, **kwargs):
        headers = {"Authorization": "Bearer " + self.config.github_token,
                   "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2026-03-10"}
        if conditional_etag:
            headers["If-None-Match"] = conditional_etag
        # Replaying an identical Contents write is CAS-safe: an already applied
        # write returns 409/422 and the caller rereads before publishing again.
        # Dispatch POSTs have an ambiguous outcome on failure and are not replayed.
        retryable = method in {"GET", "HEAD"} or method == "PUT" and suffix.startswith("/contents/")
        retry_window = 180 if self.rate_wait and method in {"GET", "HEAD"} else 8
        started = time.monotonic()
        diagnostic = {}
        for attempt in range(3 if retryable else 1):
            try:
                with self._http_gate:
                    response = self.http.request(method, "https://api.github.com/repos/" + self.config.repository + suffix,
                        headers=headers, timeout=(5, 45), allow_redirects=False, **kwargs)
            except requests.RequestException as exc:
                temporary = isinstance(exc, (requests.ConnectionError, requests.Timeout)) and not isinstance(exc, requests.exceptions.SSLError)
                if temporary and retryable and attempt < 2 and time.monotonic()-started + .5 * 2**attempt < retry_window:
                    time.sleep(.5 * 2**attempt)
                    continue
                raise BackgroundError("GitHub background service is temporarily unavailable; saved checkpoints are preserved. Retry or resume the saved job.") from None
            if response.status_code in {500, 502, 503, 504} and retryable and attempt < 2 and time.monotonic()-started + .5 * 2**attempt < retry_window:
                time.sleep(.5 * 2**attempt)
                continue
            if response.status_code not in {200, 201, 204, 304, 404, 409, 422}:
                diagnostic = self._api_diagnostic(response, method, suffix, kwargs)
                wait = self._rate_delay(diagnostic, attempt)
                if self.rate_wait and retryable and attempt < 2 and wait is not None:
                    time.sleep(wait)
                    continue
            break
        status = response.status_code
        if status not in {200, 201, 204, 304, 404, 409, 422}:
            category = diagnostic.get("category")
            if category in {"primary_rate", "secondary_rate"}:
                label = "primary" if category == "primary_rate" else "secondary"
                message = f"GitHub background {label} rate limit reached (HTTP {status}); saved checkpoints are preserved. Wait before resuming."
            elif category == "permission":
                message = f"GitHub background authorization failed (HTTP {status}); check dedicated token access and permissions."
            elif category == "payload_policy":
                message = f"GitHub background payload policy rejected the request (HTTP {status}); saved checkpoints are preserved."
            elif status == 403:
                message = "GitHub background request was denied (HTTP 403; cause unknown); saved checkpoints are preserved."
            elif status >= 500:
                operation = "Dispatch confirmation is unavailable; check the Actions run before resuming." if method == "POST" and suffix.endswith("/dispatches") else "Retry or resume the saved job."
                message = f"GitHub background service is temporarily unavailable (HTTP {status}); saved checkpoints are preserved. {operation}"
            else:
                message = f"GitHub background request failed (HTTP {status}); saved checkpoints are preserved."
            raise BackgroundError(message + " Diagnostic: " + json.dumps(diagnostic, sort_keys=True), diagnostic=diagnostic)
        return response

    def _api_diagnostic(self, response, method, suffix, kwargs):
        # Only the provider's message field and explicitly allowlisted metadata
        # can enter an error. Never serialize response bodies, headers or inputs.
        def clean(value):
            text = str(value)
            for secret in (self.config.github_token, self.config.runner_key):
                text = text.replace(secret, "[REDACTED]")
            text = re.sub(r"https?://\S+", "[URL]", text)
            text = re.sub(r"(?i)bearer\s+\S+|(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)", "[REDACTED]", text)
            text = "".join(char if char.isprintable() else " " for char in text)
            return " ".join(text.split())[:200]
        try:
            body = response.json()
            message = body.get("message", "") if isinstance(body, dict) else ""
            message = clean(message) if isinstance(message, str) else ""
        except (ValueError, TypeError):
            message = ""
        headers = {str(k).lower(): str(v) for k, v in (getattr(response, "headers", {}) or {}).items()}
        numbers = {}
        for key, header in (("retry_after", "retry-after"), ("rate_remaining", "x-ratelimit-remaining"),
                            ("rate_reset", "x-ratelimit-reset"), ("rate_limit", "x-ratelimit-limit"),
                            ("rate_used", "x-ratelimit-used")):
            value = headers.get(header, "")
            if re.fullmatch(r"[0-9]{1,12}", value):
                numbers[key] = int(value)
        lower = message.lower()
        status = response.status_code
        if status in {403, 429} and ("secondary rate limit" in lower or "abuse detection" in lower):
            category = "secondary_rate"
        elif status in {403, 429} and (numbers.get("rate_remaining") == 0 or "api rate limit exceeded" in lower or "primary rate limit" in lower):
            category = "primary_rate"
        elif status == 429 or status == 403 and "retry_after" in numbers:
            category = "secondary_rate"
        elif status == 413 or status in {400, 403} and any(phrase in lower for phrase in
                ("request entity too large", "payload too large", "blob is too large", "file size exceeds", "exceeds the maximum size", "content size limit")):
            category = "payload_policy"
        elif status == 401 or status == 403 and any(phrase in lower for phrase in
                ("resource not accessible by integration", "resource not accessible by personal access token",
                 "bad credentials", "requires authentication", "insufficient permissions", "permission denied", "must have write access")):
            category = "permission"
        else:
            category = "unknown_denied" if status == 403 else "service" if status >= 500 else "request"
        operation = "contents" if suffix.startswith("/contents/") else "git_blob" if suffix.startswith("/git/blobs/") else "workflow_dispatch" if suffix.endswith("/dispatches") else "actions_run" if suffix.startswith("/actions/runs") else "repository"
        if operation == "contents":
            name = suffix.rsplit("/", 1)[-1]
            operation += "/" + next((kind for kind in ("checkpoint", "manifest", "request", "log", "raw") if name.startswith(kind)), "document")
        diagnostic = {"category": category, "method": method if method in {"GET", "HEAD", "PUT", "POST", "PATCH", "DELETE"} else "OTHER",
                      "operation": operation, "request_bytes": 0, **numbers}
        if "json" in kwargs:
            diagnostic["request_bytes"] = len(json.dumps(kwargs["json"], allow_nan=False).encode())
        elif isinstance(kwargs.get("data"), (str, bytes)):
            diagnostic["request_bytes"] = len(kwargs["data"].encode() if isinstance(kwargs["data"], str) else kwargs["data"])
        request_id = clean(headers.get("x-github-request-id", ""))
        if re.fullmatch(r"[A-Za-z0-9:-]{1,100}", request_id):
            diagnostic["request_id"] = request_id
        diagnostic["provider_message"] = message or "unavailable"
        if "retry-after" in headers and "retry_after" not in numbers:
            diagnostic["retry_after_invalid"] = True
        return diagnostic

    @staticmethod
    def _rate_delay(diagnostic, attempt=0):
        if diagnostic.get("category") not in {"primary_rate", "secondary_rate"} or diagnostic.get("retry_after_invalid"):
            return None
        if diagnostic["category"] == "secondary_rate":
            delay = diagnostic.get("retry_after", 60) * 2**attempt
        elif "rate_reset" in diagnostic:
            delay = max(diagnostic.get("retry_after", 0), diagnostic["rate_reset"] - int(_now().timestamp()) + 1, 0)
        elif "retry_after" in diagnostic:
            delay = diagnostic["retry_after"]
        else:
            return None
        if diagnostic.get("rate_remaining") == 0:
            if "rate_reset" not in diagnostic:
                return None
            delay = max(delay, diagnostic["rate_reset"] - int(_now().timestamp()) + 1)
        return delay if 0 <= delay <= 60 else None

    def _path(self, path):
        if not isinstance(path, str) or not path.startswith(_PREFIX) or ".." in path or not re.fullmatch(r"[a-zA-Z0-9/_.-]+", path):
            raise BackgroundError("Invalid durable document path.")
        return path

    @staticmethod
    def _json(response):
        try:
            value = response.json()
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (ValueError, TypeError):
            raise BackgroundError("GitHub returned an invalid background-service response.") from None

    def _read(self, path, ref=None, *, conditional=False, blob=None):
        path = self._path(path)
        cached = self._conditional_reads.get(path) if conditional and ref is None else None
        blob = blob if ref is None and not conditional else None
        result = (self._api("GET", "/git/blobs/"+blob) if blob else
                  self._api("GET", "/contents/" + path, params={"ref": ref or self.config.branch},
                            conditional_etag=cached[0] if cached else None))
        if result.status_code == 304:
            if cached is None:
                raise BackgroundError("Conditional scan state has no verified local value.")
            return json.loads(_canonical(cached[1])), cached[2]
        if result.status_code == 404:
            if blob:
                return self._read(path, ref, conditional=conditional)
            return None, None
        record = self._json(result)
        if blob and record.get("sha") != blob:
            raise BackgroundError("Durable scan blob identity failed validation.")
        if record.get("encoding") != "base64" or not record.get("content"):
            record = self._json(self._api("GET", "/git/blobs/" + str(record.get("sha", ""))))
        try:
            encrypted = base64.b64decode(record["content"])
            if len(encrypted) > _MAX_DOCUMENT:
                raise ValueError
            envelope = json.loads(self.cipher.decrypt(encrypted))
            if envelope.get("format") != "pop-lab-fernet-v1" or envelope.get("path") != path:
                raise ValueError
            data, sha = envelope["data"], record.get("sha")
            etag = getattr(result, "headers", {}).get("ETag")
            if conditional and ref is None and etag:
                self._conditional_reads[path] = (etag, json.loads(_canonical(data)), sha)
            return data, sha
        except (ValueError, KeyError, InvalidToken, TypeError):
            raise BackgroundError("Durable scan document failed authentication or format validation.") from None

    def _prefetch_checkpoint_blobs(self, paths):
        """Resolve immutable restore objects once; their ciphertext still authenticates each path."""
        allowed = re.compile(re.escape(_PREFIX)+r"checkpoints/(?:chunks|bundles)/[a-f0-9]{64}\.enc\Z")
        if len(paths) < 8 or any(not isinstance(path, str) or not allowed.fullmatch(path) for path in paths):
            return {}
        result = self._api("GET", "/git/trees/"+quote(self.config.branch, safe=""), params={"recursive": "1"})
        if result.status_code == 404:
            return {}
        value = self._json(result)
        if (value.get("truncated") is not False or not isinstance(value.get("tree"), list)
                or not isinstance(value.get("sha"), str) or not re.fullmatch(r"[a-f0-9]{40}", value["sha"])):
            return {}
        wanted, resolved = set(paths), {}
        for item in value["tree"]:
            if not isinstance(item, dict) or item.get("path") not in wanted:
                continue
            path, identity = item["path"], item.get("sha")
            if (path in resolved or item.get("type") != "blob" or not isinstance(identity, str)
                    or not re.fullmatch(r"[a-f0-9]{40}", identity)):
                return {}
            resolved[path] = identity
        return resolved

    def load_document(self, path):
        return self._read(path)[0]

    def _write(self, path, data, sha=None):
        path = self._path(path)
        data = json.loads(_canonical(data))
        payload = self.cipher.encrypt(_canonical({"format": "pop-lab-fernet-v1", "path": path, "data": data}))
        if len(payload) > _MAX_DOCUMENT:
            raise BackgroundError("Durable checkpoint reached its size budget; retain the last verified checkpoint.")
        body = {"message": "Update encrypted P.O.P scan state", "branch": self.config.branch,
                "content": base64.b64encode(payload).decode()}
        if sha:
            body["sha"] = sha
        result = self._api("PUT", "/contents/" + path, json=body)
        if result.status_code in {409, 422}:
            # A transient response can hide an already committed write. Verify
            # its authenticated value before retrying a state-transition callback.
            restored, restored_sha = self._read(path)
            return isinstance(restored_sha, str) and re.fullmatch(r"[a-f0-9]{40}", restored_sha) is not None and restored == data
        if result.status_code not in {200, 201}:
            raise BackgroundError("Create the dedicated pop-lab-data branch before starting scans.")
        commit = (self._json(result).get("commit") or {}).get("sha")
        if not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit):
            raise BackgroundError("GitHub did not verify the durable write commit.")
        restored = self._read(path, ref=commit)[0]
        if restored != data:
            raise BackgroundError("Durable checkpoint read-back verification failed.")
        return True

    def save_document(self, path, data):
        for _ in range(4):
            _, sha = self._read(path)
            if self._write(path, data, sha):
                return data
        raise BackgroundError("Durable state changed concurrently; retry safely.")

    def ensure_document(self, path, data):
        """Content-addressed source documents are immutable, including on retry."""
        for _ in range(4):
            current, _ = self._read(path)
            if current is not None:
                if current != data:
                    raise BackgroundError("Immutable source object does not match its content address.")
                return
            if self._write(path, data):
                return
        raise BackgroundError("Raw source object publication conflicted; retry safely.")

    def append_raw_cache(self, manifest, shards):
        def append(m):
            self._same_job(m, manifest)
            if not manifest.get("lease") or m.get("lease") != manifest.get("lease"):
                raise BackgroundError("Raw cache worker lease was replaced.")
            pointers = list(m.get("raw_cache", []))
            present = {item["path"] for item in pointers}
            pointers.extend(item for item in shards if item["path"] not in present)
            uncached = m.get("raw_cache_uncached_reads", 0)
            return {**m, "raw_cache": pointers,
                    "raw_cache_count": sum(p["reads"] for p in pointers)+uncached,
                    "raw_cache_bytes": sum(p["bytes"] for p in pointers),
                    "raw_cache_gaps": sum(p["gaps"] for p in pointers)+uncached, "raw_cache_pending": 0}
        return self._mutate_manifest(manifest["job_id"], append)

    def source_backlog(self, manifest, symbol=""):
        """Yield verified original source reads for audit; never reprice from them."""
        from src.pop_lab_data import _canonical_underlying
        symbol = _canonical_underlying(symbol)
        if symbol and not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,11}", symbol):
            raise BackgroundError("Choose one exact ticker for the raw source archive.")
        current = self.get_manifest(manifest["job_id"])
        if not current or current.get("scope") != manifest.get("scope"):
            raise BackgroundError("Raw source backlog belongs to another terminal scope.")
        allowed = {p["path"]: p for p in current.get("raw_cache", [])}
        for pointer in manifest.get("raw_cache", []):
            if allowed.get(pointer.get("path")) != pointer:
                raise BackgroundError("Raw receipt pointer is not part of the verified job history.")
            if symbol and "symbols" in pointer and symbol not in {_canonical_underlying(value) for value in pointer["symbols"]}:
                continue
            try:
                yield from self._source_shard(manifest, pointer, symbol)
            except (KeyError, IndexError, AttributeError, TypeError, ValueError, OverflowError, zlib.error):
                raise BackgroundError("Raw source backlog failed integrity validation.") from None

    def _source_shard(self, manifest, pointer, symbol):
        from src.pop_lab_data import _canonical_underlying
        expected_path = self._job_path(manifest["job_id"], "raw-"+str(pointer["generation"])+"-"+pointer["sha256"])
        if pointer["path"] != expected_path:
            raise BackgroundError("Raw receipt path failed content-address validation.")
        document = self.load_document(pointer["path"])
        if (not isinstance(document, dict) or document.get("schema") not in {1, 2}
                or hashlib.sha256(_canonical(document)).hexdigest() != pointer["sha256"]
                or document.get("job_id") != manifest["job_id"] or document.get("scope") != manifest["scope"]
                or document.get("generation") != pointer["generation"]
                or document["generation"] > manifest["generation"]
                or sum(r.get("read_count", 1) for r in document["receipts"]) != pointer["reads"]
                or sum(r.get("response_bytes", 0) for r in document["receipts"]) != pointer["bytes"]
                or sum(r.get("read_count", 1) for r in document["receipts"] if r["cache_status"] == "gap") != pointer["gaps"]):
            raise BackgroundError("Raw source receipt shard failed integrity validation.")
        payload_cache = {}
        for receipt in document["receipts"]:
            if (receipt["schema"] != 1 or receipt["provider"] != "E*TRADE" or receipt["api_version"] != "market-v1"
                    or (receipt["operation"] not in {"quote", "expirations", "chain"}
                        and not (receipt["cache_status"] == "gap" and receipt["operation"] == "unknown"))
                    or receipt["cache_status"] not in {"captured", "gap"}):
                raise BackgroundError("Raw source receipt has an unsupported schema or provider.")
            if datetime.fromisoformat(receipt["read_completed_at"]).utcoffset() is None:
                raise BackgroundError("Raw source receipt timestamp has no timezone.")
            symbols = receipt.get("symbols", _market_symbols(receipt["arguments"]))
            if symbol and _canonical_underlying(symbol) not in {_canonical_underlying(value) for value in symbols}:
                continue
            output = {**receipt, "job_id": manifest["job_id"], "generation": document["generation"],
                      "signature": document["signature"]}
            if receipt.get("cache_status") == "captured":
                if not re.fullmatch(r"[a-f0-9]{64}", receipt["response_sha256"]):
                    raise BackgroundError("Raw source response identity is invalid.")
                if document["schema"] == 2:
                    obj = document["objects"].get(receipt["response_sha256"])
                else:
                    obj = self.load_document(_RAW_PREFIX + "objects/" + receipt["response_sha256"] + ".enc")
                if (not obj or obj.get("schema") != 1 or obj.get("response_sha256") != receipt["response_sha256"]
                        or obj.get("provider") != "E*TRADE" or obj.get("api_version") != "market-v1"
                        or obj.get("codec") != "zlib-json" or obj.get("uncompressed_bytes") != receipt.get("response_bytes")
                        or not 0 <= obj.get("uncompressed_bytes", _RAW_LIMIT+1) <= _RAW_LIMIT):
                    raise BackgroundError("Raw response object failed validation.")
                compressed = bytearray()
                for part in obj["chunks"]:
                    if not re.fullmatch(r"[a-f0-9]{64}", part["sha256"]):
                        raise BackgroundError("Raw source chunk identity is invalid.")
                    if document["schema"] == 2:
                        bundle_sha = part["bundle_sha256"]
                        if (not re.fullmatch(r"[a-f0-9]{64}", bundle_sha)
                                or part["path"] != _RAW_PREFIX+"bundles/"+bundle_sha+".enc"):
                            raise BackgroundError("Raw payload bundle identity is invalid.")
                        if part["path"] not in payload_cache:
                            bundle = self.load_document(part["path"])
                            if (bundle.get("schema") != 2 or bundle.get("kind") != "payload"
                                    or bundle.get("provider") != "E*TRADE" or bundle.get("api_version") != "market-v1"
                                    or len(_canonical(bundle)) > 3*1024*1024
                                    or hashlib.sha256(_canonical(bundle)).hexdigest() != bundle_sha):
                                raise BackgroundError("Raw payload bundle failed canonical integrity validation.")
                            payload_cache.clear()
                            payload_cache[part["path"]] = bundle
                        chunk = {"schema": 1, "sha256": part["sha256"],
                                 "data": payload_cache[part["path"]]["chunks"][part["sha256"]]}
                    else:
                        if part["path"] != _RAW_PREFIX+"chunks/"+part["sha256"]+".enc":
                            raise BackgroundError("Raw source chunk path is invalid.")
                        chunk = self.load_document(part["path"])
                    raw = base64.b64decode(chunk["data"], validate=True)
                    if (chunk.get("schema") != 1 or chunk.get("sha256") != part["sha256"]
                            or hashlib.sha256(raw).hexdigest() != part["sha256"]):
                        raise BackgroundError("Raw source chunk failed its canonical hash.")
                    compressed.extend(raw)
                    if len(compressed) > _RAW_LIMIT*2:
                        raise BackgroundError("Compressed source object exceeds its bounded budget.")
                decoder = zlib.decompressobj()
                raw = decoder.decompress(bytes(compressed), _RAW_LIMIT+1)
                if (not decoder.eof or decoder.unused_data or len(compressed) != obj["compressed_bytes"]
                        or len(raw) != obj["uncompressed_bytes"]
                        or hashlib.sha256(raw).hexdigest() != receipt["response_sha256"]):
                    raise BackgroundError("Raw response failed canonical SHA256 validation.")
                output["response"] = json.loads(raw)
            yield output

    def _update_document(self, path, callback, initial):
        for _ in range(4):
            current, sha = self._read(path)
            updated = callback(current if current is not None else initial)
            if self._write(path, updated, sha):
                return updated
        raise BackgroundError("Durable state changed concurrently; retry safely.")

    def _mutate_manifest(self, job_id, callback):
        path = self._job_path(job_id, "manifest")
        for _ in range(4):
            manifest, sha = self._read(path)
            if not manifest:
                raise BackgroundError("Background job was not found.")
            updated = callback(dict(manifest))
            updated["updated_at"] = _now().isoformat()
            if self._write(path, updated, sha):
                self._cache.pop(job_id, None)
                return json.loads(_canonical(updated))
        raise BackgroundError("Background job changed concurrently; retry safely.")

    @staticmethod
    def _job_path(job_id, name):
        return _PREFIX + "jobs/" + _job_id(job_id) + "/" + name + ".enc"

    def _dispatch(self, job_id):
        result = self._api("POST", "/actions/workflows/" + self.config.workflow + "/dispatches",
                           json={"ref": self.config.ref, "inputs": {"job_id": _job_id(job_id)}})
        if result.status_code not in {200, 204}:
            raise BackgroundError("P.O.P Actions workflow is unavailable on the configured application branch.")
        if result.status_code == 200:
            data = self._json(result)
            run_id = data.get("workflow_run_id") or data.get("id")
            if not run_id:
                match = re.search(r"/actions/runs/(\d+)", str(data.get("run_url", "")))
                run_id = match[1] if match else None
            if run_id is not None and str(run_id).isdigit():
                return "https://github.com/" + self.config.repository + "/actions/runs/" + str(run_id)
        return ""

    def _record_dispatch(self, manifest):
        url = self._dispatch(manifest["job_id"])
        def dispatched(m):
            self._same_job(m, manifest)
            return {**m, "run_url": url, "dispatch_pending": False}
        return self._mutate_manifest(manifest["job_id"], dispatched)

    def get_manifest(self, job_id, vaultkey=None, *, revalidate=False):
        manifest = self._read(self._job_path(job_id, "manifest"), conditional=revalidate)[0]
        if manifest and manifest.get("job_id") != job_id:
            raise BackgroundError("Durable manifest identity does not match its encrypted path.")
        if manifest and vaultkey is not None and manifest.get("scope") != self.scope_for(vaultkey):
            raise BackgroundError("Background job belongs to a different terminal scope.")
        return manifest

    def submit(self, symbols, settings, credentials, vaultkey):
        symbols = list(dict.fromkeys(str(s).strip().upper() for s in symbols))
        if not 1 <= len(symbols) <= 1000 or any(not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,11}", s) for s in symbols):
            raise BackgroundError("Select 1 to 1,000 valid tickers for the background scan.")
        required = ("consumer_key", "consumer_secret", "oauth_token", "oauth_token_secret")
        if not isinstance(credentials, dict) or not all(isinstance(credentials.get(k), str) and credentials[k] for k in required):
            raise BackgroundError("Connect E*TRADE before starting an Actions scan.")
        if any(any(word in str(key).lower() for word in ("token", "secret", "password", "credential")) for key in settings):
            raise BackgroundError("Scan settings must not contain credentials.")
        try:
            issued = float(credentials.get("issued_at") or time.time())
            issued_et = datetime.fromtimestamp(issued, ZoneInfo("America/New_York"))
        except (TypeError, ValueError, OverflowError):
            raise BackgroundError("E*TRADE authorization issue time is invalid.") from None
        expires = datetime.combine(issued_et.date()+timedelta(days=1), datetime.min.time(), ZoneInfo("America/New_York"))
        if expires <= _now() or issued > time.time():
            raise BackgroundError("E*TRADE authorization has expired; reconnect before starting a new job.")
        scope, job_id = self.scope_for(vaultkey), uuid.uuid4().hex
        signature = criteria_signature(symbols, settings)
        request = {"schema": 1, "job_id": job_id, "scope": scope, "symbols": symbols, "settings": settings,
                   "engine_schema": ENGINE_SCHEMA, "model_version": MODEL_VERSION,
                   "credentials": {k: credentials[k] for k in required}, "environment": credentials.get("environment", "live"),
                   "expires_at": expires.astimezone(timezone.utc).isoformat(), "signature": signature}
        manifest = {"job_id": job_id, "scope": scope, "generation": 1, "signature": signature,
                    "engine_schema": ENGINE_SCHEMA, "model_version": MODEL_VERSION,
                    "settings": dict(settings), "symbols": list(symbols),
                    "status": "queued", "summary": {}, "created_at": _now().isoformat(), "updated_at": _now().isoformat(),
                    "run_url": "", "checkpoint": None, "discovery": None, "error": "", "cancel_requested": False,
                    "expires_at": request["expires_at"]}
        manifest.update(raw_cache=[], raw_cache_count=0, raw_cache_bytes=0, raw_cache_gaps=0, raw_cache_pending=0)
        manifest["dispatch_pending"] = True
        manifest["dispatched_at"] = datetime.fromtimestamp(int(time.time()), timezone.utc).isoformat()
        index_path = _PREFIX + "owners/" + scope + ".enc"
        def reserve(index):
            index = dict(index)
            active = dict(index.get("active", {}))
            previous = active.get(signature)
            if previous:
                existing = self.get_manifest(previous["job_id"])
                if ((existing is None and datetime.fromisoformat(previous["until"]) > _now())
                        or (existing and existing.get("signature") == signature and existing["status"] in {"queued", "discovering", "running"}
                            and datetime.fromisoformat(existing["expires_at"]) > _now())):
                    raise BackgroundError("A matching scan is already queued or active; reload its saved status.")
            active[signature] = {"job_id": job_id, "until": (_now()+timedelta(minutes=3)).isoformat()}
            return {"jobs": [job_id, *[j for j in index.get("jobs", []) if j != job_id]], "active": active}
        self._update_document(index_path, reserve, {"jobs": []})
        try:
            self.save_document(self._job_path(job_id, "request"), request)
            self.save_document(self._job_path(job_id, "manifest"), manifest)
        except BackgroundError:
            def release(index):
                active = dict(index.get("active", {}))
                if (active.get(signature) or {}).get("job_id") == job_id:
                    active.pop(signature, None)
                return {**index, "active": active, "jobs": [j for j in index.get("jobs", []) if j != job_id]}
            try:
                self._update_document(index_path, release, {"jobs": []})
            except BackgroundError:
                pass
            raise
        try:
            manifest = self._record_dispatch(manifest)
        except BackgroundError as exc:
            def failed(m):
                self._same_job(m, manifest)
                return {**m, "status": "failed", "error": str(exc)}
            manifest = self._mutate_manifest(job_id, failed)
            raise
        return manifest

    def submit_recorded(self, source_manifest, symbols, settings, vaultkey):
        """Fork only verified captured research into a new broker-free job."""
        source = self.get_manifest(_job_id(source_manifest.get("job_id")), vaultkey, revalidate=True)
        if not source or source.get("status") not in {"complete", "partial", "cancelled", "failed"} or not source.get("checkpoint"):
            raise BackgroundError("Wait for the source scan to stop and publish its verified checkpoint.")
        pin_fields = ("job_id", "scope", "generation", "signature", "scan_signature", "checkpoint", "engine_schema", "model_version")
        if any(source_manifest.get(key) != source.get(key) for key in pin_fields):
            raise BackgroundError("The source checkpoint changed; reload its saved status before comparing.")
        _check_version(source)
        symbols = list(symbols)
        expected_symbols = source.get("resolved_symbols", source["symbols"])
        if symbols != expected_symbols or not symbols:
            raise BackgroundError("Recorded comparison requires the exact saved ticker order and universe.")
        if any(any(word in str(key).lower() for word in ("token", "secret", "password", "credential")) for key in settings):
            raise BackgroundError("Recorded comparison settings must not contain credentials.")
        settings = json.loads(_canonical(settings))
        source_pin = {key: source[key] for key in pin_fields}
        source_pin.update(settings=source["settings"], symbols=source["symbols"], resolved_symbols=expected_symbols,
                          created_at=source["created_at"], source_started=(source.get("summary") or {}).get("started"),
                          source_last_data=(source.get("summary") or {}).get("last_data"))
        if source.get("kind") == "recorded_comparison":
            source_pin["recorded_source"] = source["recorded_source"]
        if source.get("promotion"):
            source_pin["promotion"] = source["promotion"]
        previous = self.restore_recorded_source(source_pin, source["scope"])
        # The helper is also the authoritative compatibility/closing-data gate.
        from src.pop_lab_jobs import replay_recorded_job
        validated = None
        try:
            validated = replay_recorded_job(previous, symbols, {k:v for k,v in settings.items() if k != "universe_mode"})
        except ValueError as exc:
            raise BackgroundError("Recorded comparison is incompatible with the saved closing sources: "+str(exc)) from None
        finally:
            if validated is not None and Path(validated.path).parent != Path(previous.path).parent:
                self._discard_recorded_copy(validated, "raj-pop-recorded-")
            self._discard_recorded_copy(previous)
        job_id, scope = uuid.uuid4().hex, source["scope"]
        signature = comparison_signature(source_pin, symbols, settings)
        request = {"schema": 1, "kind": "recorded_comparison", "job_id": job_id, "scope": scope,
                   "symbols": symbols, "settings": settings, "recorded_source": source_pin,
                   "engine_schema": ENGINE_SCHEMA, "model_version": MODEL_VERSION, "signature": signature}
        manifest = {"job_id": job_id, "kind": "recorded_comparison", "scope": scope, "generation": 1,
                    "signature": signature, "engine_schema": ENGINE_SCHEMA, "model_version": MODEL_VERSION,
                    "settings": settings, "symbols": symbols, "resolved_symbols": symbols,
                    "recorded_source": source_pin, "status": "queued", "summary": {},
                    "created_at": _now().isoformat(), "updated_at": _now().isoformat(), "checkpoint": None,
                    "run_url": "", "discovery": None, "error": "", "cancel_requested": False,
                    "dispatch_pending": True, "dispatched_at": datetime.fromtimestamp(int(time.time()), timezone.utc).isoformat(),
                    "raw_cache": [], "raw_cache_count": 0, "raw_cache_bytes": 0, "raw_cache_gaps": 0, "raw_cache_pending": 0}
        index_path = _PREFIX+"owners/"+scope+".enc"
        def reserve(index):
            active = dict(index.get("active", {}))
            old = active.get(signature)
            if old:
                other = self.get_manifest(old["job_id"])
                if ((other is None and datetime.fromisoformat(old["until"]) > _now())
                        or (other and other.get("signature") == signature and other.get("scope") == scope
                            and other.get("status") in {"queued", "discovering", "running"})):
                    raise BackgroundError("A matching recorded comparison is already queued or active.")
            active[signature] = {"job_id": job_id, "until": (_now()+timedelta(minutes=3)).isoformat()}
            return {**index, "active": active, "jobs": [job_id, *index.get("jobs", [])]}
        self._update_document(index_path, reserve, {"jobs": []})
        try:
            self.save_document(self._job_path(job_id, "request"), request)
            self.save_document(self._job_path(job_id, "manifest"), manifest)
        except BackgroundError:
            def release(index):
                active = dict(index.get("active", {}))
                if (active.get(signature) or {}).get("job_id") == job_id:
                    active.pop(signature, None)
                return {**index, "active": active, "jobs": [j for j in index.get("jobs", []) if j != job_id]}
            self._update_document(index_path, release, {"jobs": []})
            raise
        try:
            return self._record_dispatch(manifest)
        except BackgroundError as exc:
            self._mutate_manifest(job_id, lambda m: {**m, "status": "failed", "error": str(exc)})
            raise

    @staticmethod
    def _discard_recorded_copy(job, prefix="pop-recorded-source-"):
        folder = Path(job.path).parent
        if folder.name.startswith(prefix) and folder.parent.resolve() == Path(tempfile.gettempdir()).resolve():
            shutil.rmtree(folder)

    def restore_recorded_source(self, pin, scope):
        return self._checkpoint_cache_operation(self._restore_recorded_source, pin, scope)

    def _restore_recorded_source(self, pin, scope):
        """Read an immutable checkpoint pin, without reading its credential request."""
        directory = None
        try:
            if not isinstance(pin, dict) or pin.get("scope") != scope:
                raise ValueError
            _check_version(pin)
            job_id = _job_id(pin["job_id"])
            if not re.fullmatch(r"checkpoint-[a-f0-9]{32}", pin["checkpoint"]):
                raise ValueError
            if type(pin["generation"]) is not int or pin["generation"] < 1:
                raise ValueError
            current = self.get_manifest(job_id)
            if not current or current.get("scope") != scope:
                raise ValueError
            if criteria_signature(pin["symbols"], pin["settings"]) != pin["signature"]:
                # A source may itself be an owner-verified recorded comparison.
                if not pin.get("recorded_source") or comparison_signature(pin["recorded_source"],pin["symbols"],pin["settings"]) != pin["signature"]:
                    raise ValueError
            promotion = pin.get("promotion") or {}
            expected_signature = promotion.get("signature", pin["signature"])
            expected_scan = promotion.get("scan_signature", pin["scan_signature"])
            data = self.load_document(self._job_path(job_id, pin["checkpoint"]))
            _check_version(data or {})
            if not data or data.get("signature") != expected_signature or data.get("scan_signature") != expected_scan:
                raise ValueError
            directory = Path(tempfile.mkdtemp(prefix="pop-recorded-source-")); directory.chmod(0o700)
            path = directory/"scan.sqlite"
            self._restore_sqlite_checkpoint(data["sqlite"], path)
            with sqlite3.connect(path) as connection:
                if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError
            job = ScanJob(str(path), data["generation"])
            if not job.valid() or job.signature() != expected_scan:
                raise ValueError
            previous = dict(promotion.get("settings", pin["settings"])); previous.pop("universe_mode", None); previous.pop("scan_depth", None)
            if job.settings() != previous:
                raise ValueError
            return job
        except (ValueError, KeyError, TypeError, sqlite3.Error, zlib.error):
            if directory is not None:
                shutil.rmtree(directory)
            raise BackgroundError("Recorded source checkpoint failed owner, pin, version or SQLite validation.") from None
        except BaseException:
            if directory is not None:
                shutil.rmtree(directory)
            raise

    def list_history(self, vaultscope, limit=30, offset=0):
        if (not isinstance(limit, int) or not 1 <= limit <= 100
                or not isinstance(offset, int) or offset < 0):
            raise BackgroundError("History pages require 1 to 100 runs and a nonnegative offset.")
        scope = self.scope_for(vaultscope)
        index = self.load_document(_PREFIX + "owners/" + scope + ".enc") or {"jobs": []}
        return [m for job in index["jobs"][offset:offset+limit] if (m := self.get_manifest(job, vaultscope))]

    def history_count(self, vaultscope):
        scope = self.scope_for(vaultscope)
        index = self.load_document(_PREFIX + "owners/" + scope + ".enc") or {"jobs": []}
        return len(index["jobs"])

    def latest(self, vaultscope):
        scope = self.scope_for(vaultscope)
        index = self.load_document(_PREFIX + "owners/" + scope + ".enc") or {"jobs": []}
        for job_id in index["jobs"]:
            manifest = self.get_manifest(job_id, vaultscope)
            if manifest:
                return manifest
        return None

    def poll(self, manifest):
        job_id = _job_id(manifest["job_id"])
        cached = self._cache.get(job_id)
        if cached and time.monotonic()-cached[0] < 5:
            return cached[1]
        latest = self.get_manifest(job_id)
        if not latest or latest.get("scope") != manifest.get("scope"):
            raise BackgroundError("Background job scope changed.")
        if latest["status"] in {"queued", "discovering", "running"}:
            latest = self._runner_status(latest)
        self._cache[job_id] = (time.monotonic(), latest)
        return latest

    def _runner_status(self, manifest):
        match = re.search(r"/actions/runs/(\d+)$", manifest.get("run_url", ""))
        run = None
        if match:
            response = self._api("GET", "/actions/runs/" + match[1])
            run = self._json(response) if response.status_code == 200 else None
        elif (_now()-datetime.fromisoformat(manifest.get("dispatched_at", manifest["created_at"]))).total_seconds() > 20:
            response = self._api("GET", "/actions/workflows/" + self.config.workflow + "/runs",
                                 params={"event": "workflow_dispatch", "per_page": 30})
            if response.status_code == 200:
                run = next((r for r in self._json(response).get("workflow_runs", [])
                            if r.get("display_title") == "P.O.P research " + manifest["job_id"]
                            and str(r.get("id")) not in manifest.get("previous_run_ids", [])
                            and datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")) >=
                                datetime.fromisoformat(manifest.get("dispatched_at", manifest["created_at"]))), None)
        if run and run.get("status") == "completed":
            def stopped(m):
                self._same_job(m, manifest)
                if m["status"] not in {"queued", "discovering", "running"}:
                    return m
                return {**m, "status": "partial" if m.get("checkpoint") else "failed", "lease": "",
                        "run_url": run.get("html_url", m.get("run_url", "")),
                        "error": "Actions stopped before final publication; the last verified checkpoint remains available."}
            return self._mutate_manifest(manifest["job_id"], stopped)
        return manifest

    def cancel(self, manifest):
        def stop(m):
            self._same_job(m, manifest)
            return {**m, "cancel_requested": True,
                    "status": "cancelled" if m["status"] == "queued" else m["status"]}
        return self._mutate_manifest(manifest["job_id"], stop)

    @staticmethod
    def _same_job(current, supplied):
        if any(current.get(key) != supplied.get(key) for key in ("scope", "signature", "generation")):
            raise BackgroundError("Background job scope or generation changed; reload its status.")

    def resume(self, manifest, *, depth=None, credentials=None, vaultkey=None, environment=None, automatic=False):
        if credentials is not None:
            latest = self.get_manifest(manifest["job_id"], vaultkey if vaultkey is not None else "")
            if latest is None:
                raise BackgroundError("Background job was not found.")
            self._same_job(latest, manifest)
            manifest = latest
            if manifest["status"] in {"queued", "discovering", "running"}:
                raise BackgroundError("This background scan is already active.")
        request = self.load_document(self._job_path(manifest["job_id"], manifest.get("request", "request")))
        _check_version(request)
        _check_version(manifest)
        recorded = request.get("kind") == "recorded_comparison"
        rotated = None
        rejected = str(manifest.get("error", "")).startswith("E*TRADE authorization rejected")
        expired = not recorded and datetime.fromisoformat(request["expires_at"]) <= _now()
        if credentials is not None:
            if recorded:
                raise BackgroundError("Recorded comparisons must not receive broker authorization.")
            if (request.get("job_id") != manifest["job_id"] or request.get("scope") != manifest["scope"]
                    or request.get("signature") != manifest["signature"]
                    or request.get("symbols") != manifest.get("symbols") or request.get("settings") != manifest.get("settings")
                    or criteria_signature(request["symbols"], request["settings"]) != manifest["signature"]):
                raise BackgroundError("Saved scan request does not match its owner or immutable criteria.")
            required = ("consumer_key", "consumer_secret", "oauth_token", "oauth_token_secret")
            if not isinstance(credentials, dict) or not all(isinstance(credentials.get(k), str) and credentials[k].strip() for k in required):
                raise BackgroundError("Connect E*TRADE with a valid current authorization before resuming this scan.")
            previous = request["credentials"]
            if environment != "live" or credentials.get("environment") != "live" or request.get("environment") != "live":
                raise BackgroundError("Resume authorization must use the same production E*TRADE environment.")
            if any(credentials[key] != previous.get(key) for key in ("consumer_key", "consumer_secret")):
                raise BackgroundError("Resume authorization must use the same E*TRADE consumer application.")
            issued = credentials.get("issued_at")
            clock = _now()
            if (type(issued) not in (int, float) or issued <= 0 or issued > clock.timestamp()
                    or not math.isfinite(issued)):
                raise BackgroundError("Current E*TRADE authorization issue time is invalid or in the future.")
            try:
                issued_et = datetime.fromtimestamp(issued, ZoneInfo("America/New_York"))
                expires = datetime.combine(issued_et.date()+timedelta(days=1), datetime.min.time(), ZoneInfo("America/New_York"))
            except (ValueError, OverflowError, OSError):
                raise BackgroundError("Current E*TRADE authorization issue time is invalid.") from None
            if expires <= clock:
                raise BackgroundError("Current E*TRADE authorization has expired; reconnect before resuming this scan.")
            same_token = credentials["oauth_token"] == previous.get("oauth_token")
            same_secret = credentials["oauth_token_secret"] == previous.get("oauth_token_secret")
            if same_token and same_secret and not rejected and not expired:
                pass  # A still-valid unchanged authorization keeps its original expiry.
            elif same_token or same_secret:
                raise BackgroundError("The current E*TRADE connection still uses the rejected or expired authorization; reconnect to obtain a new token before resuming. Saved work is preserved.")
            else:
                rotated = {**request, "credentials": {key: credentials[key] for key in required},
                           "expires_at": expires.astimezone(timezone.utc).isoformat()}
        elif not recorded and rejected:
            raise BackgroundError("Reconnect E*TRADE with a new authorization before resuming this saved scan; rejected credentials cannot resume market reads.")
        elif expired:
            raise BackgroundError("E*TRADE authorization expired; reconnect before resuming this saved scan. Saved results remain available.")
        promoted = None
        if depth is not None:
            if recorded:
                raise BackgroundError("Recorded comparisons retain their explicitly selected depth; start a new comparison to change it.")
            if depth != "Deep" or request["settings"].get("scan_depth", "Deep") != "Quick" or not manifest.get("checkpoint"):
                raise BackgroundError("Only a saved Quick checkpoint can continue into Deep coverage.")
            settings = {**request["settings"], "scan_depth": "Deep"}
            promoted = {**(rotated or request), "settings": settings, "signature": criteria_signature(request["symbols"], settings)}
        next_request = promoted or rotated or request
        if promoted or rotated:
            name = "request-" + uuid.uuid4().hex
            self.ensure_document(self._job_path(manifest["job_id"], name), next_request)
        index_path = _PREFIX + "owners/" + manifest["scope"] + ".enc"
        def reserve_resume(index):
            active = dict(index.get("active", {}))
            existing = active.get(next_request["signature"])
            if existing and existing["job_id"] != manifest["job_id"]:
                other = self.get_manifest(existing["job_id"])
                if (other is None or (other.get("signature") == next_request["signature"]
                                      and other["status"] in {"queued", "discovering", "running"})):
                    raise BackgroundError("A matching scan is already queued or active.")
            active[next_request["signature"]] = {"job_id": manifest["job_id"], "until": next_request.get("expires_at", (_now()+timedelta(minutes=3)).isoformat())}
            return {**index, "active": active}
        self._update_document(index_path, reserve_resume, {"jobs": [manifest["job_id"]]})
        def restart(m):
            self._same_job(m, manifest)
            if automatic and m.get("cancel_requested"):
                raise BackgroundError("Automatic continuation cancelled; saved coverage is retained.")
            if m["status"] in {"queued", "discovering", "running"}:
                raise BackgroundError("This background scan is already active.")
            update = {**m, "generation": m["generation"]+1, "status": "queued", "cancel_requested": False,
                      "error": "", "lease": "", "run_url": "",
                      "dispatch_pending": True,
                      "dispatched_at": datetime.fromtimestamp(int(time.time()), timezone.utc).isoformat()}
            old_run = re.search(r"/actions/runs/(\d+)$", m.get("run_url", ""))
            update["previous_run_ids"] = [*m.get("previous_run_ids", []), *([old_run[1]] if old_run else [])][-30:]
            if promoted or rotated:
                update.update(request=name, expires_at=next_request["expires_at"])
            if promoted:
                update.update(settings=promoted["settings"], signature=promoted["signature"],
                    promotion={"signature": m["signature"], "scan_signature": m["scan_signature"],
                               "settings": m["settings"]})
            return update
        updated = self._mutate_manifest(manifest["job_id"], restart)
        try:
            updated = self._record_dispatch(updated)
        except BackgroundError as exc:
            def failed(m):
                self._same_job(m, updated)
                return {**m, "status": "failed", "error": str(exc)}
            self._mutate_manifest(updated["job_id"], failed)
            raise
        return updated

    @staticmethod
    def _decode_sqlite_chunk(data, digest, size):
        if (not isinstance(data, dict) or data.get("format") != "pop-lab-sqlite-chunk-v1"
                or data.get("encoding") != "base64+zlib" or data.get("sha256") != digest
                or type(data.get("bytes")) is not int or data["bytes"] != size
                or not isinstance(data.get("content"), str)
                or len(data["content"]) > 4*((_CHECKPOINT_CHUNK_BYTES+65536+2)//3)):
            raise ValueError
        packed = base64.b64decode(data["content"], validate=True)
        decoder = zlib.decompressobj()
        raw = decoder.decompress(packed, size+1)
        if (len(raw) != size or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
                or hashlib.sha256(raw).hexdigest() != digest):
            raise ValueError
        return raw

    def _ensure_sqlite_chunk(self, path, raw, digest):
        data = None
        for _ in range(4):
            current, _ = self._read(path)
            if current is not None:
                try:
                    self._decode_sqlite_chunk(current, digest, len(raw))
                except (ValueError, zlib.error):
                    raise BackgroundError("Stored SQLite checkpoint chunk failed hash or size validation.") from None
                return
            if data is None:
                data = {"format": "pop-lab-sqlite-chunk-v1", "encoding": "base64+zlib", "sha256": digest,
                        "bytes": len(raw), "content": base64.b64encode(zlib.compress(raw, 6)).decode()}
            if self._write(path, data):
                return
        raise BackgroundError("SQLite checkpoint chunk publication conflicted; retain the last verified checkpoint.")

    def _publish_sqlite_checkpoint(self, path):
        """Publish verified immutable chunks before exposing their descriptor."""
        size = path.stat().st_size
        if size <= 0:
            raise BackgroundError("Durable SQLite checkpoint is empty; retain the last verified checkpoint.")
        verified = getattr(self, "_verified_checkpoint_chunks", ())
        current = set()
        chunks, whole, total = [], hashlib.sha256(), 0
        with path.open("rb") as source:
            while raw := source.read(_CHECKPOINT_CHUNK_BYTES):
                total += len(raw)
                whole.update(raw)
                digest = hashlib.sha256(raw).hexdigest()
                chunk_path = _CHECKPOINT_CHUNK_PREFIX + digest + ".enc"
                if digest not in verified and digest not in current:
                    self._ensure_sqlite_chunk(chunk_path, raw, digest)
                current.add(digest)
                chunks.append({"path": chunk_path, "sha256": digest, "bytes": len(raw)})
        if total != size:
            raise BackgroundError("SQLite checkpoint changed during publication; retain the last verified checkpoint.")
        self._verified_checkpoint_chunks = current
        return {"format": "pop-lab-sqlite-chunks-v1", "chunk_bytes": _CHECKPOINT_CHUNK_BYTES,
                "bytes": total, "sha256": whole.hexdigest(), "chunks": chunks}

    def _ensure_sqlite_bundle(self, path, data, digest):
        for _ in range(4):
            current, _ = self._read(path)
            if current is not None:
                if hashlib.sha256(_canonical(current)).hexdigest() != digest or current != data:
                    raise BackgroundError("Stored SQLite checkpoint bundle failed validation.")
                return
            if self._write(path, data):
                return
        raise BackgroundError("SQLite checkpoint bundle publication conflicted; retain the last verified checkpoint.")

    def _publish_sqlite_bundles(self, path):
        """Batch verified blocks, reducing payload size only for a known rule-service timeout."""
        if getattr(self, "_checkpoint_use_chunks", False):
            return self._publish_sqlite_checkpoint(path)
        bundle_chunks = _CHECKPOINT_BUNDLE_CHUNKS
        size = path.stat().st_size
        if size <= 0:
            raise BackgroundError("Durable SQLite checkpoint is empty; retain the last verified checkpoint.")
        verified = getattr(self, "_verified_checkpoint_bundles", ())
        pointers = getattr(self, "_checkpoint_bundle_pointers", {})
        current, current_pointers = set(), {}
        bundles, whole, total = [], hashlib.sha256(), 0
        with path.open("rb") as source:
            while True:
                blocks, bundle_bytes = [], 0
                for _ in range(bundle_chunks):
                    raw = source.read(_CHECKPOINT_CHUNK_BYTES)
                    if not raw:
                        break
                    total += len(raw)
                    bundle_bytes += len(raw)
                    whole.update(raw)
                    blocks.append((hashlib.sha256(raw).hexdigest(),raw))
                if not blocks:
                    break
                identity = tuple((digest,len(raw)) for digest,raw in blocks)
                prior = current_pointers.get(identity) or pointers.get(identity)
                if prior and (prior[0] in verified or prior[0] in current):
                    current.add(prior[0])
                    current_pointers[identity] = prior
                    bundles.append({"path": _CHECKPOINT_BUNDLE_PREFIX+prior[0]+".enc",
                                    "sha256": prior[0], "bytes": prior[1]})
                    continue
                chunks = [{"format": "pop-lab-sqlite-chunk-v1", "encoding": "base64+zlib",
                           "sha256": digest, "bytes": len(raw),
                           "content": base64.b64encode(zlib.compress(raw, 6)).decode()} for digest,raw in blocks]
                data = {"format": "pop-lab-sqlite-bundle-v1", "chunks": chunks}
                digest = hashlib.sha256(_canonical(data)).hexdigest()
                bundle_path = _CHECKPOINT_BUNDLE_PREFIX + digest + ".enc"
                if digest not in verified and digest not in current:
                    try:
                        self._ensure_sqlite_bundle(bundle_path, data, digest)
                    except BackgroundError as exc:
                        diagnostic = exc.diagnostic
                        if (bundle_chunks == 2 and diagnostic.get("category") == "unknown_denied"
                                and diagnostic.get("method") == "PUT"
                                and diagnostic.get("provider_message") == "The rule did not run because of a timeout."):
                            self._checkpoint_use_chunks = True
                            return self._publish_sqlite_checkpoint(path)
                        raise
                current.add(digest)
                current_pointers[identity] = (digest,bundle_bytes)
                bundles.append({"path": bundle_path, "sha256": digest, "bytes": bundle_bytes})
        if total != size:
            raise BackgroundError("SQLite checkpoint changed during publication; retain the last verified checkpoint.")
        self._verified_checkpoint_bundles = current
        self._checkpoint_bundle_pointers = current_pointers
        return {"format": "pop-lab-sqlite-bundles-v1", "chunk_bytes": _CHECKPOINT_CHUNK_BYTES,
                "bundle_chunks": bundle_chunks, "bytes": total,
                "sha256": whole.hexdigest(), "bundles": bundles}

    def _restore_sqlite_bundles(self, value, path, target):
        size, digest, bundles = value.get("bytes"), value.get("sha256"), value.get("bundles")
        bundle_chunks = value.get("bundle_chunks")
        if type(bundle_chunks) is not int or bundle_chunks not in {2, 4}:
            raise ValueError
        bundle_size = _CHECKPOINT_CHUNK_BYTES*bundle_chunks
        if (type(size) is not int or size <= 0 or value.get("chunk_bytes") != _CHECKPOINT_CHUNK_BYTES
                or type(value.get("chunk_bytes")) is not int
                or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or not isinstance(bundles, list) or len(bundles) != (size+bundle_size-1)//bundle_size):
            raise ValueError
        self._require_checkpoint_space(path, size)
        blobs = self._prefetch_checkpoint_blobs([item.get("path") if isinstance(item, dict) else None for item in bundles])
        whole, total = hashlib.sha256(), 0
        current, current_pointers = set(), {}
        for index, bundle in enumerate(bundles):
            expected = min(bundle_size, size-index*bundle_size)
            if not isinstance(bundle, dict):
                raise ValueError
            identity = bundle.get("sha256")
            if (not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity)
                    or type(bundle.get("bytes")) is not int or bundle["bytes"] != expected
                    or bundle.get("path") != _CHECKPOINT_BUNDLE_PREFIX+identity+".enc"):
                raise ValueError
            data = self._read(bundle["path"], blob=blobs.get(bundle["path"]))[0]
            if (not isinstance(data, dict) or data.get("format") != "pop-lab-sqlite-bundle-v1"
                    or hashlib.sha256(_canonical(data)).hexdigest() != identity
                    or not isinstance(data.get("chunks"), list)
                    or len(data["chunks"]) != (expected+_CHECKPOINT_CHUNK_BYTES-1)//_CHECKPOINT_CHUNK_BYTES):
                raise ValueError
            for number, chunk in enumerate(data["chunks"]):
                if not isinstance(chunk, dict):
                    raise ValueError
                chunk_digest = chunk.get("sha256")
                if not isinstance(chunk_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", chunk_digest):
                    raise ValueError
                length = min(_CHECKPOINT_CHUNK_BYTES, expected-number*_CHECKPOINT_CHUNK_BYTES)
                raw = self._decode_sqlite_chunk(chunk, chunk_digest, length)
                target.write(raw)
                whole.update(raw)
                total += len(raw)
            current.add(identity)
            current_pointers[tuple((chunk["sha256"],chunk["bytes"]) for chunk in data["chunks"])] = (identity,expected)
        if total != size or whole.hexdigest() != digest:
            raise ValueError
        self._verified_checkpoint_bundles = current
        self._checkpoint_bundle_pointers = current_pointers

    def _restore_sqlite_checkpoint(self, value, path):
        """Reconstruct new chunks or legacy zlib without a full raw copy in memory."""
        whole, total = hashlib.sha256(), 0
        with path.open("wb") as target:
            path.chmod(0o600)
            if isinstance(value, str):
                # Existing immutable checkpoints have one base64/zlib value.
                decoder = zlib.decompressobj()
                if not value or len(value) % 4:
                    raise ValueError
                for offset in range(0, len(value), 1024 * 1024):
                    packed = base64.b64decode(value[offset:offset+1024*1024], validate=True)
                    if decoder.eof:
                        raise ValueError
                    while packed:
                        raw = decoder.decompress(packed, min(_CHECKPOINT_CHUNK_BYTES, _CHECKPOINT_SQLITE_LIMIT-total+1))
                        total += len(raw)
                        if total > _CHECKPOINT_SQLITE_LIMIT or decoder.unused_data:
                            raise ValueError
                        target.write(raw)
                        packed = decoder.unconsumed_tail
                if not decoder.eof or decoder.unused_data or not total:
                    raise ValueError
                return
            if isinstance(value, dict) and value.get("format") == "pop-lab-sqlite-bundles-v1":
                return self._restore_sqlite_bundles(value, path, target)
            if not isinstance(value, dict) or value.get("format") != "pop-lab-sqlite-chunks-v1":
                raise ValueError
            size, digest, chunks = value.get("bytes"), value.get("sha256"), value.get("chunks")
            chunk_bytes = value.get("chunk_bytes")
            if (type(size) is not int or size <= 0
                    or type(chunk_bytes) is not int or chunk_bytes not in {_LEGACY_CHECKPOINT_CHUNK_BYTES, _CHECKPOINT_CHUNK_BYTES}
                    or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                    or not isinstance(chunks, list) or len(chunks) != (size+chunk_bytes-1)//chunk_bytes):
                raise ValueError
            self._require_checkpoint_space(path, size)
            blobs = self._prefetch_checkpoint_blobs([item.get("path") if isinstance(item, dict) else None for item in chunks])
            current = set()
            for index, chunk in enumerate(chunks):
                expected_size = min(chunk_bytes, size-index*chunk_bytes)
                if not isinstance(chunk, dict):
                    raise ValueError
                chunk_digest = chunk.get("sha256")
                if (not isinstance(chunk_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", chunk_digest)
                        or type(chunk.get("bytes")) is not int or chunk["bytes"] != expected_size
                        or chunk.get("path") != _CHECKPOINT_CHUNK_PREFIX+chunk_digest+".enc"):
                    raise ValueError
                data = self._read(chunk["path"], blob=blobs.get(chunk["path"]))[0]
                raw = self._decode_sqlite_chunk(data, chunk_digest, expected_size)
                current.add(chunk_digest)
                target.write(raw)
                whole.update(raw)
                total += len(raw)
            if total != size or whole.hexdigest() != digest:
                raise ValueError
            self._verified_checkpoint_chunks = current

    @staticmethod
    def _require_checkpoint_space(path, size):
        if size + 64*1024*1024 > shutil.disk_usage(path.parent).free:
            raise BackgroundError("Insufficient temporary disk space for this checkpoint; the last verified checkpoint remains saved.")

    def restore_job(self, manifest):
        return self._checkpoint_cache_operation(self._restore_job, manifest)

    def _restore_job(self, manifest):
        if not manifest.get("checkpoint"):
            return None
        _check_version(manifest)
        current = self.get_manifest(manifest["job_id"])
        if not current or current.get("scope") != manifest.get("scope") or current.get("signature") != manifest.get("signature"):
            raise BackgroundError("Checkpoint belongs to a different background job scope.")
        data = self.load_document(self._job_path(manifest["job_id"], manifest["checkpoint"]))
        _check_version(data or {})
        promotion = manifest.get("promotion") or {}
        expected_signature = promotion.get("signature", manifest["signature"])
        expected_scan = promotion.get("scan_signature", manifest.get("scan_signature"))
        if not data or data.get("signature") != expected_signature:
            raise BackgroundError("Checkpoint criteria do not match this scan.")
        directory = None
        try:
            directory = Path(tempfile.mkdtemp(prefix="pop-background-"))
            directory.chmod(0o700)
            path = directory / "scan.sqlite"
            self._restore_sqlite_checkpoint(data["sqlite"], path)
            with sqlite3.connect(path) as connection:
                if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError
            job = ScanJob(str(path), data["generation"])
            if not job.valid() or job.signature() != data.get("scan_signature") or data.get("scan_signature") != expected_scan:
                raise ValueError
            if promotion:
                previous = dict(promotion["settings"])
                if previous.get("scan_depth") != "Quick" or {**previous, "scan_depth": "Deep"} != manifest["settings"]:
                    raise ValueError
            sqlite = data["sqlite"]
            if (isinstance(sqlite, dict) and sqlite.get("format") == "pop-lab-sqlite-chunks-v1"
                    and sqlite.get("chunk_bytes") == _CHECKPOINT_CHUNK_BYTES):
                jobs = getattr(self, "_legacy_checkpoint_jobs", None)
                if jobs is None:
                    jobs = self._legacy_checkpoint_jobs = set()
                if len(jobs) >= 128:
                    jobs.clear()
                jobs.add((manifest["job_id"], manifest["scope"]))
            return job
        except (ValueError, KeyError, TypeError, sqlite3.Error, zlib.error):
            if directory is not None:
                shutil.rmtree(directory)
            raise BackgroundError("Durable SQLite checkpoint failed validation.") from None
        except BaseException:
            if directory is not None:
                shutil.rmtree(directory)
            raise

    def log_text(self, manifest):
        if not manifest.get("log"):
            return ""
        data = self.load_document(self._job_path(manifest["job_id"], manifest["log"]))
        return str((data or {}).get("text", ""))

    def capture_checkpoint(self, manifest, job):
        """Freeze SQLite and its counters before publishing off the scan thread."""
        _check_version(manifest)
        settings = dict(manifest["settings"])
        settings.pop("universe_mode", None)
        expected = job_signature(manifest.get("resolved_symbols", manifest["symbols"]), settings)
        if job.signature() != expected:
            raise BackgroundError("SQLite checkpoint belongs to different scan criteria.")
        directory = tempfile.TemporaryDirectory(prefix="pop-checkpoint-")
        try:
            path = Path(directory.name) / "snapshot.sqlite"
            with _lock(job.path), job._connect() as source, sqlite3.connect(path) as target:
                required = source.execute("PRAGMA page_count").fetchone()[0] * source.execute("PRAGMA page_size").fetchone()[0]
                self._require_checkpoint_space(path, required)
                source.backup(target)
            path.chmod(0o600)
            frozen = ScanJob(str(path), job.generation)
            if not frozen.valid() or frozen.signature() != expected:
                raise BackgroundError("SQLite checkpoint changed while being captured.")
            owner = tuple(manifest.get(key) for key in ("job_id", "scope", "generation", "lease"))
            return CheckpointCapture(frozen, json.loads(_canonical(frozen.summary())), manifest["signature"], expected, owner, directory)
        except BaseException:
            directory.cleanup()
            raise

    def publish_checkpoint(self, manifest, capture, log_text, **updates):
        return self._checkpoint_cache_operation(self._publish_checkpoint, manifest, capture, log_text, **updates)

    def _checkpoint_cache_operation(self, operation, *args, **kwargs):
        cache_names = ("_verified_checkpoint_chunks", "_verified_checkpoint_bundles", "_checkpoint_bundle_pointers")
        previous = {name: getattr(self, name, None) for name in cache_names}
        try:
            return operation(*args, **kwargs)
        except BaseException:
            for name, value in previous.items():
                if value is None:
                    self.__dict__.pop(name, None)
                else:
                    setattr(self, name, value)
            raise

    def _publish_checkpoint(self, manifest, capture, log_text, **updates):
        _check_version(manifest)
        if (capture.owner != tuple(manifest.get(key) for key in ("job_id", "scope", "generation", "lease"))
                or capture.signature != manifest["signature"]
                or capture.scan_signature != capture.job.signature()):
            raise BackgroundError("SQLite checkpoint belongs to different scan criteria.")
        preserve_chunks = (manifest["job_id"],manifest["scope"]) in getattr(self, "_legacy_checkpoint_jobs", ())
        publish = self._publish_sqlite_checkpoint if preserve_chunks else self._publish_sqlite_bundles
        data = {"signature": capture.signature, "generation": capture.job.generation,
                "scan_signature": capture.scan_signature, "engine_schema": ENGINE_SCHEMA,
                "model_version": MODEL_VERSION, "sqlite": publish(Path(capture.job.path))}
        name = "checkpoint-" + uuid.uuid4().hex
        log_name = "log-" + uuid.uuid4().hex
        self.save_document(self._job_path(manifest["job_id"], name), data)
        self.save_document(self._job_path(manifest["job_id"], log_name), {"text": log_text})
        def progress(m):
            self._same_job(m, manifest)
            if m.get("lease") != manifest.get("lease"):
                raise BackgroundError("Background scan generation was replaced.")
            return {**m, **updates, "checkpoint": name, "log": log_name, "promotion": None,
                    "scan_signature": capture.scan_signature, "summary": capture.summary}
        return self._mutate_manifest(manifest["job_id"], progress)

    def checkpoint(self, manifest, job, log_text, **updates):
        with self.capture_checkpoint(manifest, job) as capture:
            return self.publish_checkpoint(manifest, capture, log_text, **updates)


class RawMarketRecorder:
    """Bounded private spool of original market responses and immutable receipts."""
    _SENSITIVE = {"oauth", "oauthtoken", "oauthtokensecret", "accesstoken", "authorization", "headers",
                  "consumerkey", "consumersecret", "password", "credentials", "account", "accounts",
                  "accountid", "accountidkey", "accountnumber", "cookies", "cookie"}

    def __init__(self, store, manifest, secrets=(), *, shard_bytes=1024*1024, spool_bytes=64*1024*1024):
        self.store, self.manifest = store, manifest
        self.secrets = tuple(token for value in secrets if value
                             for token in {str(value).encode(), _canonical(str(value))[1:-1]})
        self.shard_bytes, self.spool_limit = min(1024*1024, max(1024, shard_bytes)), spool_bytes
        self.directory = tempfile.TemporaryDirectory(prefix="pop-raw-spool-")
        self.path = Path(self.directory.name)
        self.path.chmod(0o700)
        self.receipts, self.shards, self.objects, self.chunks = [], [], {}, {}
        self.buffer_bytes = self.spool_size = 0
        self.unspooled = 0

    @classmethod
    def _sensitive(cls, value):
        if isinstance(value, dict):
            return any((name := re.sub(r"[^a-z0-9]", "", str(key).lower())) in cls._SENSITIVE
                       or name.startswith(("oauth", "account", "credential")) or name.endswith(("secret", "password"))
                       or cls._sensitive(item)
                       for key, item in value.items())
        return isinstance(value, list) and any(cls._sensitive(item) for item in value)

    @property
    def pending_count(self):
        return self.unspooled + sum(r.get("read_count", 1) for r in self.receipts) + sum(count for _, count in self.shards)

    def record(self, operation, arguments, response, completed_at, error_type=None):
        if operation not in {"quote", "expirations", "chain"}:
            return
        if self.pending_count >= 10000:
            self.unspooled += 1
            return
        receipt = {"schema": 1, "provider": "E*TRADE", "api_version": "market-v1", "operation": operation,
                   "arguments": arguments, "read_completed_at": completed_at, "read_id": uuid.uuid4().hex,
                   "cache_status": "gap", "reason": "read_failed" if error_type else "source_refused"}
        try:
            args = _canonical(arguments)
            if len(args) > 16384 or self._sensitive(arguments) or any(secret in args for secret in self.secrets):
                receipt["arguments"] = {"refused": True}
            else:
                receipt["symbols"] = _market_symbols(arguments)
            if receipt["arguments"].get("refused"):
                pass
            elif error_type:
                receipt["error_type"] = error_type
            else:
                raw = _canonical(response)
                if len(raw) > _RAW_LIMIT or self._sensitive(response) or any(secret in raw for secret in self.secrets):
                    receipt["reason"] = "sensitive_or_oversize_source"
                else:
                    digest = hashlib.sha256(raw).hexdigest()
                    compressed = zlib.compress(raw, 6)
                    if self.spool_size+len(compressed) > self.spool_limit:
                        receipt["reason"] = "raw_spool_budget"
                    else:
                        parts = []
                        for offset in range(0, len(compressed), self.shard_bytes):
                            part = compressed[offset:offset+self.shard_bytes]
                            sha = hashlib.sha256(part).hexdigest()
                            if sha not in self.chunks:
                                path = self.path / (sha + ".bin")
                                path.write_bytes(part)
                                path.chmod(0o600)
                                self.chunks[sha] = path
                                self.spool_size += len(part)
                            parts.append({"sha256": sha, "path": _RAW_PREFIX+"chunks/"+sha+".enc"})
                        self.objects[digest] = {"schema": 1, "provider": "E*TRADE", "api_version": "market-v1",
                            "codec": "zlib-json", "response_sha256": digest, "uncompressed_bytes": len(raw),
                            "compressed_bytes": len(compressed), "chunks": parts}
                        receipt.update(cache_status="captured", response_sha256=digest, response_bytes=len(raw))
                        receipt.pop("reason", None)
        except Exception:
            receipt["arguments"] = {"unavailable": True}
            receipt["reason"] = "source_encoding_or_spool_failure"
        try:
            size = len(_canonical(receipt))
            if self.receipts and self.buffer_bytes+size > self.shard_bytes:
                self._seal()
            self.receipts.append(receipt)
            self.buffer_bytes += size
        except Exception:
            # Caching must not transform a successful market read into a broker
            # failure. Preserve a bounded, explicit count if the spool fails.
            self.unspooled += 1

    def _seal(self):
        if not self.receipts:
            return
        document = {"schema": 1, "job_id": self.manifest["job_id"], "scope": self.manifest["scope"],
                    "generation": self.manifest["generation"], "signature": self.manifest["signature"],
                    "receipts": self.receipts}
        path = self.path / ("receipts-"+uuid.uuid4().hex+".json")
        path.write_bytes(_canonical(document))
        path.chmod(0o600)
        self.shards.append((path, sum(r.get("read_count", 1) for r in self.receipts)))
        self.receipts, self.buffer_bytes = [], 0

    def flush(self, manifest):
        try:
            return self._flush(manifest)
        except BackgroundError:
            raise
        except Exception:
            raise BackgroundError("Raw source cache could not be verified or published.") from None

    def _flush(self, manifest):
        if not self.pending_count:
            return manifest
        current = self.store.get_manifest(manifest["job_id"])
        self.store._same_job(current, manifest)
        if current.get("lease") != manifest.get("lease") or not manifest.get("lease"):
            raise BackgroundError("Raw cache worker lease was replaced.")
        if self.unspooled:
            self.receipts.append({"schema": 1, "provider": "E*TRADE", "api_version": "market-v1", "operation": "unknown",
                "arguments": {"unavailable": True}, "read_completed_at": _now().isoformat(),
                "read_id": uuid.uuid4().hex, "read_count": self.unspooled, "cache_status": "gap",
                "reason": "receipt_budget_or_spool_failure", "timestamp_basis": "gap_report_time"})
            self.unspooled = 0
        try:
            self._seal()
        except OSError:
            raise BackgroundError("Raw source receipt spool could not be published.") from None
        # Pack many independently hashed responses into bounded payload bundles.
        # Publication costs scale with bytes/checkpoints, not broker read count.
        locations, payloads, payload_bytes = {}, {}, 0
        def publish_payload():
            if not payloads:
                return
            document = {"schema": 2, "kind": "payload", "provider": "E*TRADE",
                        "api_version": "market-v1", "chunks": dict(payloads)}
            digest = hashlib.sha256(_canonical(document)).hexdigest()
            remote = _RAW_PREFIX+"bundles/"+digest+".enc"
            self.store.ensure_document(remote, document)
            for sha in payloads:
                locations[sha] = {"sha256": sha, "path": remote, "bundle_sha256": digest}
        for sha, path in sorted(self.chunks.items()):
            raw = path.read_bytes()
            if payloads and payload_bytes+len(raw) > self.shard_bytes:
                publish_payload()
                payloads, payload_bytes = {}, 0
            payloads[sha] = base64.b64encode(raw).decode()
            payload_bytes += len(raw)
        publish_payload()
        objects = {sha: {**document, "chunks": [locations[part["sha256"]] for part in document["chunks"]]}
                   for sha, document in self.objects.items()}
        pointers, receipts, receipt_objects, receipt_bytes = [], [], {}, 0
        def publish_receipts():
            if not receipts:
                return
            document = {"schema": 2, "job_id": self.manifest["job_id"], "scope": self.manifest["scope"],
                        "generation": self.manifest["generation"], "signature": self.manifest["signature"],
                        "receipts": list(receipts), "objects": dict(receipt_objects)}
            digest = hashlib.sha256(_canonical(document)).hexdigest()
            remote = self.store._job_path(manifest["job_id"], "raw-"+str(manifest["generation"])+"-"+digest)
            self.store.ensure_document(remote, document)
            pointers.append({"path": remote, "sha256": digest, "generation": manifest["generation"], "schema": 2,
                "reads": sum(r.get("read_count", 1) for r in receipts),
                "bytes": sum(r.get("response_bytes", 0) for r in receipts),
                "gaps": sum(r.get("read_count", 1) for r in receipts if r["cache_status"] != "captured"),
                "symbols": sorted({name for r in receipts for name in r.get("symbols", [])})})
        for path, _ in self.shards:
            for receipt in json.loads(path.read_bytes())["receipts"]:
                sha = receipt.get("response_sha256")
                obj = objects[sha] if sha else None
                size = len(_canonical(receipt)) + (len(_canonical(obj)) if obj and sha not in receipt_objects else 0)
                if receipts and receipt_bytes+size > self.shard_bytes:
                    publish_receipts()
                    receipts, receipt_objects, receipt_bytes = [], {}, 0
                    size = len(_canonical(receipt)) + (len(_canonical(obj)) if obj else 0)
                receipts.append(receipt)
                if obj:
                    receipt_objects[sha] = obj
                receipt_bytes += size
        publish_receipts()
        updated = self.store.append_raw_cache(manifest, pointers)
        for path in self.path.iterdir():
            path.unlink()
        self.shards, self.objects, self.chunks = [], {}, {}
        self.spool_size = 0
        return updated

    def close(self):
        self.directory.cleanup()
