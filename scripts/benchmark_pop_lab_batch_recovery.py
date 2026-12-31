"""Isolated synthetic proof of the bounded production checkpoint writer."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.benchmark_pop_lab_storage import (
    API, REPO_API, REPOSITORY, PREFIX, FORMAT, OID, GuardedSession,
    canonical, cleanup, owner_marker, synthetic_pack, verify,
)

TRUSTED_REF = "refs/heads/codex/pop-batch-recovery-20261231"
BODY_LIMIT = 20 * 1024 * 1024


def identity():
    if (os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("GITHUB_REPOSITORY") != REPOSITORY
            or os.environ.get("GITHUB_REF") != TRUSTED_REF
            or os.environ.get("GITHUB_EVENT_NAME") not in {"push", "workflow_dispatch"}):
        raise RuntimeError("Proof requires its exact trusted Actions branch")
    run, attempt = os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if not re.fullmatch(r"[0-9]{1,20}", run) or not re.fullmatch(r"[0-9]{1,6}", attempt):
        raise RuntimeError("Invalid Actions run identity")
    folder = Path(os.environ["RUNNER_TEMP"]) / "pop-batch-recovery"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return "pop-batch-recovery-" + run + "-" + attempt, folder


class RecoverySession(GuardedSession):
    """Reuse the audited branch/cipher guard with a strict 20 MiB wire cap."""

    def __init__(self, *args):
        super().__init__(*args)
        self.commits, self.compare = set(), None

    def request(self, method, url, **kwargs):
        if url == API + "/graphql" and len(json.dumps(kwargs.get("json") or {}, allow_nan=False).encode()) > BODY_LIMIT:
            raise RuntimeError("Production request bound exceeded")
        if method == "GET":
            suffix = url.removeprefix(REPO_API)
            allowed = suffix in {"/git/ref/heads/" + self.branch, "/git/ref/heads/pop-lab-data"}
            allowed |= suffix == self.compare
            allowed |= suffix.startswith("/git/commits/") and suffix.rsplit("/", 1)[1] in self.commits
            allowed |= suffix.startswith("/git/blobs/") and suffix.rsplit("/", 1)[1] in {v["oid"] for v in self.written.values()}
            if suffix.startswith("/contents/"):
                allowed |= suffix[len("/contents/"):] in self.expected and (kwargs.get("params") or {}).get("ref") in self.commits
            if not allowed:
                raise RuntimeError("Unexpected proof read")
        if url == API + "/graphql":
            candidate = ((kwargs.get("json") or {}).get("variables") or {}).get("input") or {}
            if OID.fullmatch(candidate.get("expectedHeadOid", "")):
                self.commits.add(candidate["expectedHeadOid"])
        try:
            response = super().request(method, url, **kwargs)
        except Exception as error:
            if type(error).__name__ in {"ConnectionError", "Timeout", "ConnectTimeout", "ReadTimeout", "SSLError"}:
                self.calls.append({"method": method, "kind": "graphql", "transport_error_type": type(error).__name__})
            raise
        if response.status_code == 200:
            value = response.json()
            if url == API + "/graphql":
                repository = (value.get("data") or {}).get("repository") or {}
                target = (repository.get("ref") or {}).get("target") or {}
                if OID.fullmatch(target.get("oid", "")):
                    self.commits.add(target["oid"])
            elif method == "GET" and url.startswith(REPO_API + "/git/ref/heads/"):
                oid = (value.get("object") or {}).get("sha", "")
                if OID.fullmatch(oid):
                    self.commits.add(oid)
            elif method == "GET" and url.startswith(REPO_API + "/git/commits/"):
                for parent in value.get("parents") or []:
                    if isinstance(parent, dict) and OID.fullmatch(parent.get("sha", "")):
                        self.commits.add(parent["sha"])
        return response


def recording_store_type():
    from src.pop_lab_background import BackgroundError, BackgroundStore, _CheckpointBatchServiceError

    class RecordingStore(BackgroundStore):
        service_observations = 0
        signed_recoveries = 0

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.proof_diagnostics = []

        def _checkpoint_batch_graphql(self, body, **kwargs):
            try:
                return super()._checkpoint_batch_graphql(body, **kwargs)
            except BackgroundError as error:
                if isinstance(error, _CheckpointBatchServiceError):
                    self.service_observations += 1
                diagnostic = error.diagnostic
                record = {name: diagnostic[name] for name in ("request_bytes", "rate_remaining", "rate_limit", "graphql_error_count")
                          if type(diagnostic.get(name)) is int}
                categories = {"service", "permission", "rate", "payload_policy", "graphql_denied", "request", "unknown_denied", "primary_rate", "secondary_rate"}
                record["category"] = diagnostic.get("category") if diagnostic.get("category") in categories else "UNKNOWN"
                codes = {"INTERNAL", "SERVICE_UNAVAILABLE", "FORBIDDEN", "UNAUTHORIZED", "INSUFFICIENT_SCOPES", "RATE_LIMITED",
                         "NOT_FOUND", "STALE_DATA", "UNPROCESSABLE", "GRAPHQL_VALIDATION_FAILED", "RESOURCE_LIMITS_EXCEEDED",
                         "MAX_NODE_LIMIT_EXCEEDED", "PAYLOAD_TOO_LARGE", "UNKNOWN"}
                record["graphql_error_codes"] = sorted({code for item in diagnostic.get("graphql_errors", [])
                    if isinstance(item, dict) for code in item.get("codes", []) if isinstance(code, str) and code in codes})
                self.proof_diagnostics.append(record)
                raise

        def _checkpoint_batch_recover(self, *args, **kwargs):
            result = super()._checkpoint_batch_recover(*args, **kwargs)
            self.signed_recoveries += 1
            return result
    return RecordingStore


def verify_final_head(store, transport, paths, base):
    value = store._json(store._api("GET", "/git/ref/heads/" + transport.branch))
    final = (value.get("object") or {}).get("sha", "")
    if value.get("ref") != "refs/heads/" + transport.branch or not OID.fullmatch(final):
        raise RuntimeError("Invalid final synthetic head")
    transport.commits.update((base, final))
    transport.compare = "/compare/" + base + "..." + final
    comparison = store._json(store._api("GET", transport.compare))
    commits = comparison.get("commits")
    if (comparison.get("status") != "ahead" or comparison.get("ahead_by") != 4
            or comparison.get("behind_by") != 0 or comparison.get("total_commits") != 4
            or not isinstance(commits, list) or len(commits) != 4):
        raise RuntimeError("Expected exactly four production commits")
    parent = base
    for item in commits:
        sha = item.get("sha", "") if isinstance(item, dict) else ""
        if not OID.fullmatch(sha):
            raise RuntimeError("Invalid synthetic ancestry")
        transport.commits.add(sha)
        commit = store._json(store._api("GET", "/git/commits/" + sha))
        verification, parents = commit.get("verification") or {}, commit.get("parents")
        if (commit.get("sha") != sha or not isinstance(parents, list) or len(parents) != 1
                or parents[0].get("sha") != parent or verification.get("verified") is not True
                or verification.get("reason") != "valid" or not isinstance(verification.get("signature"), str)
                or not verification["signature"] or not OID.fullmatch((commit.get("tree") or {}).get("sha", ""))):
            raise RuntimeError("Signed linear ancestry failed verification")
        parent = sha
    if parent != final:
        raise RuntimeError("Incomplete final ancestry")
    # Applied-but-lost responses need no response commit: pin every independent
    # ciphertext/Git/path/Fernet/raw verification to the actual final head.
    for path in paths:
        transport.written[path]["commit"] = final
    verify(store, transport, paths)
    check = store._json(store._api("GET", "/git/ref/heads/" + transport.branch))
    if check.get("ref") != value["ref"] or (check.get("object") or {}).get("sha") != final:
        raise RuntimeError("Synthetic head changed during verification")
    return 4


def benchmark(store, transport, scratch, metrics, base):
    from src.pop_lab_background import _CHECKPOINT_BATCH_BODY_BYTES
    if _CHECKPOINT_BATCH_BODY_BYTES != BODY_LIMIT:
        raise RuntimeError("Proof requires the exact 20 MiB production default")
    metrics["phase"] = "generation"
    started = time.monotonic()
    objects, paths = [], []
    for _ in range(8):
        raw, fields = synthetic_pack(4 * 1024 * 1024)
        digest = hashlib.sha256(raw).hexdigest(); path = PREFIX + digest + ".enc"
        data = {"format": FORMAT, "encoding": "base64+zlib", "bytes": len(raw), "sha256": digest,
                "content": base64.b64encode(zlib.compress(raw, 3)).decode(), **fields}
        transport.expected[path] = {"document_sha": hashlib.sha256(canonical(data)).hexdigest(),
                                    "raw_sha": digest, "raw_bytes": len(raw)}
        objects.append((raw, fields)); paths.append(path)
    generated = time.monotonic()
    metrics["phase"] = "production_publication"
    with store._checkpoint_object_batch(scratch):
        for raw, fields in objects:
            store._ensure_page_object(raw, PREFIX, FORMAT, **fields)
    published = time.monotonic()
    metrics["phase"] = "final_head_independent_verification"
    commits = verify_final_head(store, transport, paths, base)
    finished = time.monotonic()
    row = {"case": "production-default-20-eight-full-packs", "body_cap_mib": 20, "objects": 8,
           "raw_bytes": sum(len(raw) for raw, _ in objects), "ciphertext_bytes": transport.ciphertext_bytes,
           "generation_seconds": generated - started, "publication_seconds": published - generated,
           "independent_verification_seconds": finished - published, "verified_seconds": finished - generated,
           "branch_commits": commits, "service_observations": store.service_observations,
           "signed_recoveries": store.signed_recoveries,
           "signed_linear_ancestry": True, "final_head_pinned_verification": True,
           "exact_ciphertext_git_path_raw_checks": True}
    metrics["cases"].append(row)
    print(json.dumps(row), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args()
    branch, folder = identity()
    import requests
    from cryptography.fernet import Fernet
    from src.pop_lab_background import BackgroundConfig
    session = requests.Session(); session.trust_env = False
    key = Fernet.generate_key()
    transport = RecoverySession(session, branch, Fernet(key))
    store = recording_store_type()(BackgroundConfig(os.environ["POP_RECOVERY_TOKEN"], key.decode(), branch=branch), transport)
    metrics_path = folder / "metrics.json"
    metrics = json.loads(metrics_path.read_text()) if args.cleanup and metrics_path.exists() else {
        "synthetic": True, "live_data_writes": False, "source_commit": os.environ["GITHUB_SHA"],
        "phase": "branch_preflight", "http_counts_exclude_git_protocol_readback": True, "cases": []}
    failed = False
    try:
        if not args.cleanup:
            if (folder / "owner.json").exists() or store._api("GET", "/git/ref/heads/" + branch).status_code != 404:
                raise RuntimeError("Synthetic ref already exists")
            head = store._json(store._api("GET", "/git/ref/heads/pop-lab-data"))
            base = (head.get("object") or {}).get("sha", "")
            if head.get("ref") != "refs/heads/pop-lab-data" or not OID.fullmatch(base):
                raise RuntimeError("Live data head was not pinned")
            owner_marker(folder, branch, base, "intent")
            metrics["phase"] = "temporary_ref_creation"
            response = store._api("POST", "/git/refs", json={"ref": "refs/heads/" + branch, "sha": base})
            if response.status_code != 201:
                raise RuntimeError("Synthetic ref creation was not confirmed")
            owner_marker(folder, branch, base, "created")
            with tempfile.TemporaryDirectory(prefix="pop-recovery-synthetic-") as temporary:
                scratch = Path(temporary) / "snapshot.sqlite"; scratch.touch()
                benchmark(store, transport, scratch, metrics, base)
            metrics.update(status="passed", phase="complete")
    except Exception as error:
        failed = True
        metrics.update(status="failed", error_type=type(error).__name__)
        print("Synthetic recovery proof failed (" + type(error).__name__ + ") // phase=" + metrics["phase"], flush=True)
    finally:
        try:
            metrics["cleanup_verified"] = cleanup(store, branch, folder)
        except Exception as error:
            failed = True
            metrics.update(cleanup_verified=False, cleanup_error_type=type(error).__name__, status="failed")
        if not args.cleanup:
            metrics["total_ciphertext_bytes"] = transport.ciphertext_bytes
            metrics["all_calls"] = transport.calls
            metrics["service_observations"] = store.service_observations
            metrics["signed_recoveries"] = store.signed_recoveries
            metrics["safe_diagnostics"] = store.proof_diagnostics
            metrics["production_source_sha256"] = hashlib.sha256((ROOT / "src/pop_lab_background.py").read_bytes()).hexdigest()
            metrics["benchmark_source_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        metrics_path.write_text(json.dumps(metrics, indent=2) + "\n")
        session.close()
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
