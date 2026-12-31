"""Bounded synthetic provider benchmark; never accesses market credentials or job state."""
from __future__ import annotations

import argparse
import base64
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import sys
import tempfile
import time
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REPOSITORY = "G-enterpriseGroup/Screeners"
TRUSTED_REF = "refs/heads/codex/pop-batch-checkpoints-20261231"
API = "https://api.github.com"
REPO_API = API + "/repos/" + REPOSITORY
PREFIX = "pop-lab/v1/checkpoints/pages/"
FORMAT = "pop-lab-sqlite-page-pack-v1"
CIPHERTEXT_LIMIT = 64 * 1024 * 1024
BODY_LIMIT = 24 * 1024 * 1024
PAGE_BYTES = 4096
OID = re.compile(r"[a-f0-9]{40}\Z")
ERROR_TYPES = {"FORBIDDEN", "INSUFFICIENT_SCOPES", "NOT_FOUND", "STALE_DATA", "RATE_LIMITED",
               "GRAPHQL_VALIDATION_FAILED", "UNPROCESSABLE", "INTERNAL", "SERVICE_UNAVAILABLE",
               "MAX_NODE_LIMIT_EXCEEDED", "RESOURCE_LIMITS_EXCEEDED"}
ERROR_PATH_FIELDS = {"repository", "ref", "target", "createCommitOnBranch", "commit", *(f"f{i}" for i in range(8))}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def provider_base64(value):
    return base64.b64decode(value.translate(str.maketrans("", "", " \t\r\n")), validate=True)


def identity():
    if (os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("GITHUB_REPOSITORY") != REPOSITORY
            or os.environ.get("GITHUB_REF") != TRUSTED_REF
            or os.environ.get("GITHUB_EVENT_NAME") not in {"push", "workflow_dispatch"}):
        raise RuntimeError("Benchmark requires its exact trusted Actions branch")
    run, attempt = os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if not re.fullmatch(r"[0-9]{1,20}", run) or not re.fullmatch(r"[0-9]{1,6}", attempt):
        raise RuntimeError("Invalid Actions run identity")
    folder = Path(os.environ["RUNNER_TEMP"]) / "pop-storage-benchmark"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return "pop-checkpoint-bench-" + run + "-" + attempt, folder


def graphql_mutation(body, branch, expected):
    variables = body.get("variables") or {}
    paths = {key: value for key, value in variables.items() if re.fullmatch(r"p[0-7]", key)}
    if (not 1 <= len(paths) <= 8 or set(paths) != {f"p{i}" for i in range(len(paths))}
            or any(value not in expected for value in paths.values())):
        raise RuntimeError("Unexpected GraphQL object selection")
    definitions = ",".join(f"$p{i}:String!" for i in range(len(paths)))
    selection = " ".join(f"f{i}:file(path:$p{i}){{mode path object{{oid ...on Blob{{byteSize}}}}}}" for i in range(len(paths)))
    query = (f"query($owner:String!,$name:String!,$ref:String!,{definitions}){{repository(owner:$owner,name:$name)"
             f"{{ref(qualifiedName:$ref){{target{{...on Commit{{oid tree{{oid}} {selection}}}}}}}}}}}")
    if body.get("query") == query and variables == {**paths, "owner": "G-enterpriseGroup", "name": "Screeners", "ref": "refs/heads/" + branch}:
        return False
    mutation = (f"mutation($input:CreateCommitOnBranchInput!,{definitions}){{createCommitOnBranch(input:$input)"
                f"{{commit{{oid tree{{oid}} parents(first:2){{nodes{{oid}}}} signature{{isValid state}} {selection}}}}}}}")
    if body.get("query") != mutation or set(variables) != {*paths, "input"}:
        raise RuntimeError("Unexpected GraphQL operation")
    additions = (variables["input"].get("fileChanges") or {}).get("additions") or []
    if [item.get("path") for item in additions] != [paths[f"p{i}"] for i in range(len(paths))]:
        raise RuntimeError("GraphQL addition selection mismatch")
    return True


class GuardedSession:
    """Limit every mutation to this run's ref and declared synthetic objects."""

    def __init__(self, session, branch, cipher=None):
        self.session, self.branch, self.cipher = session, branch, cipher
        self.expected, self.written, self.calls = {}, {}, []
        self.ciphertext_bytes, self.last_mutation = 0, 0.
        self.deadline = time.monotonic() + 15 * 60

    def request(self, method, url, **kwargs):
        if not (url.startswith(REPO_API + "/") or url == API + "/graphql"):
            raise RuntimeError("Unexpected provider endpoint")
        body = kwargs.get("json") or {}
        additions = []
        kind = "graphql" if url == API + "/graphql" else url[len(REPO_API):].split("/", 2)[1]
        mutating = graphql_mutation(body, self.branch, self.expected) if kind == "graphql" else method not in {"GET", "HEAD"}
        if mutating:
            if method != "DELETE" and time.monotonic() >= self.deadline:
                raise RuntimeError("Synthetic benchmark deadline reached")
            if method == "POST" and url == REPO_API + "/git/refs":
                if body.get("ref") != "refs/heads/" + self.branch or not OID.fullmatch(body.get("sha", "")):
                    raise RuntimeError("Unexpected benchmark ref creation")
            elif method == "DELETE" and url == REPO_API + "/git/refs/heads/" + self.branch:
                pass
            elif method == "PUT" and url.startswith(REPO_API + "/contents/"):
                if body.get("branch") != self.branch:
                    raise RuntimeError("Unexpected Contents branch")
                additions = [(url[len(REPO_API + "/contents/"):], body.get("content", ""))]
            elif method == "POST" and url == API + "/graphql":
                value = (body.get("variables") or {}).get("input") or {}
                if (value.get("branch") != {"repositoryNameWithOwner": REPOSITORY, "branchName": self.branch}
                        or not OID.fullmatch(value.get("expectedHeadOid", ""))
                        or (value.get("fileChanges") or {}).get("deletions")):
                    raise RuntimeError("Unexpected GraphQL mutation scope")
                additions = [(item.get("path"), item.get("contents", ""))
                             for item in (value.get("fileChanges") or {}).get("additions", [])]
                if not additions or len(additions) > 8 or len(json.dumps(body, allow_nan=False).encode()) > BODY_LIMIT:
                    raise RuntimeError("Unexpected GraphQL mutation size")
            else:
                raise RuntimeError("Unexpected benchmark mutation")
            for path, content in additions:
                if path not in self.expected or self.cipher is None:
                    raise RuntimeError("Unexpected synthetic object path")
                encrypted = base64.b64decode(content, validate=True)
                envelope = json.loads(self.cipher.decrypt(encrypted))
                if (envelope.get("format") != "pop-lab-fernet-v1" or envelope.get("path") != path
                        or hashlib.sha256(canonical(envelope.get("data"))).hexdigest() != self.expected[path]["document_sha"]):
                    raise RuntimeError("Synthetic object authentication mismatch")
                digest = hashlib.sha256(encrypted).hexdigest()
                previous = self.written.get(path)
                if previous and previous["cipher_sha"] != digest:
                    raise RuntimeError("Unexpected immutable object rewrite")
                if previous is None:
                    if self.ciphertext_bytes + len(encrypted) > CIPHERTEXT_LIMIT:
                        raise RuntimeError("Synthetic ciphertext bound exceeded")
                    self.ciphertext_bytes += len(encrypted)
                    self.written[path] = {"cipher_sha": digest, "bytes": len(encrypted),
                        "oid": hashlib.sha1(b"blob " + str(len(encrypted)).encode() + b"\0" + encrypted).hexdigest()}
            paced = max(0, 1 - (time.monotonic() - self.last_mutation))
            time.sleep(paced)
        else:
            paced = 0
        started = time.monotonic()
        response = self.session.request(method, url, **{**kwargs, "allow_redirects": False})
        elapsed = time.monotonic() - started
        event = {"method": method, "kind": kind, "mutation": mutating, "status": response.status_code,
                 "seconds": elapsed, "paced_seconds": paced,
                 "body_bytes": len(response.request.body or b""), "response_bytes": len(response.content)}
        for name in ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-used"):
            value = response.headers.get(name, "")
            if value.isdigit():
                event[name] = int(value)
        self.calls.append(event)
        if kind == "graphql":
            try:
                errors = response.json().get("errors") or []
                event["graphql_error_count"] = len(errors) if isinstance(errors, list) else 1
                event["graphql_error_types"] = sorted({value for item in errors if isinstance(item, dict)
                    for value in (item.get("type"), (item.get("extensions") or {}).get("code")) if value in ERROR_TYPES})
                event["graphql_error_operations"] = sorted({item["path"][0] for item in errors
                    if isinstance(item, dict) and isinstance(item.get("path"), list) and item["path"]
                    and item["path"][0] in {"createCommitOnBranch", "repository"}})
                event["graphql_error_paths"] = [path if isinstance(path, list) and 0 < len(path) <= 8
                    and all(isinstance(part, str) and part in ERROR_PATH_FIELDS for part in path) else "UNKNOWN"
                    for item in errors[:8] if isinstance(item, dict) for path in [item.get("path")]]
            except (ValueError, TypeError, AttributeError):
                event["graphql_invalid_response"] = True
        if mutating:
            self.last_mutation = time.monotonic()
            try:
                result = response.json()
                commit = ((result.get("data") or {}).get("createCommitOnBranch") or {}).get("commit", {}).get("oid") if kind == "graphql" else (result.get("commit") or {}).get("sha")
                if OID.fullmatch(commit or ""):
                    for path, _ in additions:
                        self.written[path]["commit"] = commit
                    event["commit_confirmed"] = bool(additions)
            except (ValueError, AttributeError):
                pass
        return response


def cleanup(store, branch, folder):
    marker = folder / "owner.json"
    if not marker.exists():
        return True
    owner = json.loads(marker.read_text())
    if (not isinstance(owner, dict) or set(owner) != {"branch", "base", "state"}
            or owner["branch"] != branch or not OID.fullmatch(owner.get("base", ""))
            or owner.get("state") not in {"intent", "created"}):
        raise RuntimeError("Benchmark ownership marker mismatch")
    suffix = "/git/refs/heads/" + branch
    current = store._api("GET", "/git/ref/heads/" + branch)
    if current.status_code != 404:
        value = store._json(current)
        if (value.get("ref") != "refs/heads/" + branch
                or not OID.fullmatch((value.get("object") or {}).get("sha", ""))
                or owner["state"] == "intent" and value["object"]["sha"] != owner["base"]):
            raise RuntimeError("Ambiguous benchmark ref ownership")
        response = store._api("DELETE", suffix)
        if response.status_code != 204:
            raise RuntimeError("Benchmark ref deletion not confirmed")
    if store._api("GET", "/git/ref/heads/" + branch).status_code != 404:
        raise RuntimeError("Benchmark ref remains present")
    marker.unlink()
    return True


def owner_marker(folder, branch, base, state):
    path = folder / "owner.next.json"
    path.write_text(json.dumps({"branch": branch, "base": base, "state": state}))
    path.chmod(0o600)
    path.replace(folder / "owner.json")


def synthetic_pack(target_bytes):
    count = (target_bytes - 24) // (PAGE_BYTES + 40)
    records = []
    for number in range(count):
        page = os.urandom(PAGE_BYTES)
        records.append(struct.pack(">Q32s", number, hashlib.sha256(page).digest()) + page)
    raw = b"POPPGv1\0" + struct.pack(">IIQ", PAGE_BYTES, count, count) + b"".join(records)
    return raw, {"page_bytes": PAGE_BYTES, "pages": count, "file_pages": count}


def verify(store, transport, paths):
    for path in paths:
        expected, written = transport.expected[path], transport.written[path]
        commit = written.get("commit", "")
        if not OID.fullmatch(commit):
            raise RuntimeError("Provider did not confirm immutable commit")
        entry = store._json(store._api("GET", "/contents/" + path, params={"ref": commit}))
        if entry.get("sha") != written["oid"]:
            raise RuntimeError("Pinned synthetic path identity mismatch")
        blob = store._json(store._api("GET", "/git/blobs/" + written["oid"]))
        encrypted = provider_base64(blob["content"])
        if (blob.get("sha") != written["oid"] or len(encrypted) != written["bytes"]
                or hashlib.sha256(encrypted).hexdigest() != written["cipher_sha"]
                or hashlib.sha1(b"blob " + str(len(encrypted)).encode() + b"\0" + encrypted).hexdigest() != written["oid"]):
            raise RuntimeError("Synthetic ciphertext Git identity mismatch")
        data = store._decrypt_document(path, encrypted)
        raw = store._decode_page_object(data, expected["raw_sha"], expected["raw_bytes"], FORMAT)
        if hashlib.sha256(canonical(data)).hexdigest() != expected["document_sha"] or hashlib.sha256(raw).hexdigest() != expected["raw_sha"]:
            raise RuntimeError("Synthetic raw document mismatch")


def benchmark(store, transport, scratch, metrics):
    cases = [("contents-small", 65536, None), ("batch-small", 65536, 16),
             ("contents-before", 4 * 1024 * 1024, None), ("batch-16", 4 * 1024 * 1024, 16),
             ("batch-24", 4 * 1024 * 1024, 24), ("contents-after", 4 * 1024 * 1024, None)]
    for name, size, cap in cases:
        metrics["phase"] = name + ":generation"
        started = time.monotonic()
        objects, paths = [], []
        for _ in range(2):
            raw, fields = synthetic_pack(size)
            digest = hashlib.sha256(raw).hexdigest()
            path = PREFIX + digest + ".enc"
            data = {"format": FORMAT, "encoding": "base64+zlib", "bytes": len(raw), "sha256": digest,
                    "content": base64.b64encode(zlib.compress(raw, 3)).decode(), **fields}
            transport.expected[path] = {"document_sha": hashlib.sha256(canonical(data)).hexdigest(),
                                        "raw_sha": digest, "raw_bytes": len(raw)}
            objects.append((raw, fields)); paths.append(path)
        generated = time.monotonic()
        first = len(transport.calls)
        metrics["phase"] = name + ":publication"
        context = store._checkpoint_object_batch(scratch, max_body_bytes=cap * 1024 * 1024) if cap else nullcontext()
        with context:
            for raw, fields in objects:
                store._ensure_page_object(raw, PREFIX, FORMAT, **fields)
        published = time.monotonic()
        publication_calls = transport.calls[first:]
        metrics["phase"] = name + ":independent_verification"
        verify(store, transport, paths)
        finished = time.monotonic()
        row = {"case": name, "body_cap_mib": cap, "objects": 2,
               "raw_bytes": sum(len(item[0]) for item in objects),
               "ciphertext_bytes": sum(transport.written[path]["bytes"] for path in paths),
               "generation_seconds": generated - started, "publication_seconds": published - generated,
               "independent_verification_seconds": finished - published,
               "verified_seconds": finished - generated, "http_calls": publication_calls,
               "branch_commits": sum(item.get("commit_confirmed", False) for item in publication_calls),
               "exact_ciphertext_git_path_raw_checks": True}
        metrics["cases"].append(row)
        print(json.dumps({key: value for key, value in row.items() if key != "http_calls"}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args()
    branch, folder = identity()
    import requests
    from cryptography.fernet import Fernet
    from src.pop_lab_background import BackgroundConfig, BackgroundStore
    token = os.environ["POP_BENCH_TOKEN"]
    key = Fernet.generate_key()
    cipher = Fernet(key)
    session = requests.Session(); session.trust_env = False
    transport = GuardedSession(session, branch, cipher)
    store = BackgroundStore(BackgroundConfig(token, key.decode(), branch=branch), transport)
    metrics_path = folder / "metrics.json"
    if args.cleanup:
        metrics = json.loads(metrics_path.read_text()) if metrics_path.exists() else {}
        try:
            metrics["cleanup_verified"] = cleanup(store, branch, folder)
        except Exception as exc:
            metrics.update(cleanup_verified=False, cleanup_error_type=type(exc).__name__)
        metrics_path.write_text(json.dumps(metrics, indent=2) + "\n")
        session.close()
        return int(not metrics["cleanup_verified"])
    metrics = {"synthetic": True, "live_data_writes": False, "source_commit": os.environ["GITHUB_SHA"], "phase": "branch_preflight",
               "http_counts_exclude_git_protocol_readback": True, "cases": []}
    failed = False
    try:
        if (folder / "owner.json").exists() or store._api("GET", "/git/ref/heads/" + branch).status_code != 404:
            raise RuntimeError("Benchmark ref already exists")
        base = store._json(store._api("GET", "/git/ref/heads/pop-lab-data"))["object"]["sha"]
        if not OID.fullmatch(base):
            raise RuntimeError("Live data head was not pinned")
        marker = folder / "owner.json"
        owner_marker(folder, branch, base, "intent")
        metrics["phase"] = "temporary_ref_creation"
        created = store._api("POST", "/git/refs", json={"ref": "refs/heads/" + branch, "sha": base})
        if created.status_code != 201:
            marker.unlink()
            raise RuntimeError("Benchmark ref was not created")
        owner_marker(folder, branch, base, "created")
        with tempfile.TemporaryDirectory(prefix="pop-storage-synthetic-") as temporary:
            scratch = Path(temporary) / "snapshot.sqlite"; scratch.touch()
            benchmark(store, transport, scratch, metrics)
        metrics["status"] = "passed"
        metrics["phase"] = "complete"
    except Exception as exc:
        failed = True
        metrics.update(status="failed", error_type=type(exc).__name__)
        print("Synthetic storage benchmark failed (" + type(exc).__name__ + ") // phase=" + metrics["phase"], flush=True)
    finally:
        try:
            metrics["cleanup_verified"] = cleanup(store, branch, folder)
        except Exception as exc:
            failed = True
            metrics.update(cleanup_verified=False, cleanup_error_type=type(exc).__name__)
        metrics["total_ciphertext_bytes"] = transport.ciphertext_bytes
        metrics["all_calls"] = transport.calls
        metrics["production_source_sha256"] = hashlib.sha256((Path(__file__).resolve().parents[1] / "src/pop_lab_background.py").read_bytes()).hexdigest()
        metrics_path.write_text(json.dumps(metrics, indent=2) + "\n")
        session.close()
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
