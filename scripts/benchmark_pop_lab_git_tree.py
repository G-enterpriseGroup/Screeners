"""Isolated synthetic proof of automatic bot signatures, tree content and strict ref CAS."""
from __future__ import annotations

import argparse
import base64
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

from scripts.benchmark_pop_lab_storage import (API, REPO_API, REPOSITORY, OID, GuardedSession,
    canonical, cleanup, owner_marker, provider_base64)

TRUSTED_REF = "refs/heads/codex/pop-git-tree-probe-20261231"
PREFIX = "pop-lab/v1/checkpoints/pages/"
INDEX_PREFIX = "pop-lab/v1/checkpoints/page-indexes/"
FORMAT = "pop-lab-sqlite-page-pack-v1"
INDEX_FORMAT = "pop-lab-sqlite-page-index-v1"
LIMIT = 32 * 1024 * 1024
BODY_LIMIT = 24 * 1024 * 1024
MESSAGE = "Synthetic encrypted storage capability probe"
REPO_QUERY = "query($owner:String!,$name:String!){repository(owner:$owner,name:$name){id}}"
CAS_QUERY = "mutation($input:UpdateRefsInput!){updateRefs(input:$input){clientMutationId}}"


def identity():
    if (os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("GITHUB_REPOSITORY") != REPOSITORY
            or os.environ.get("GITHUB_REF") != TRUSTED_REF
            or os.environ.get("GITHUB_EVENT_NAME") not in {"push", "workflow_dispatch"}):
        raise RuntimeError("Probe requires its exact trusted Actions branch")
    run, attempt = os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if not re.fullmatch(r"[0-9]{1,20}", run) or not re.fullmatch(r"[0-9]{1,6}", attempt):
        raise RuntimeError("Invalid Actions identity")
    folder = Path(os.environ["RUNNER_TEMP"]) / "pop-git-tree-probe"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return "pop-git-tree-probe-" + run + "-" + attempt, folder


def signature_body(commit, paths):
    definitions = ",".join(f"$p{i}:String!" for i in range(len(paths)))
    fields = " ".join(f"f{i}:file(path:$p{i}){{mode path object{{oid ...on Blob{{byteSize}}}}}}" for i in range(len(paths)))
    query = (f"query($owner:String!,$name:String!,$oid:GitObjectID!,{definitions}){{repository(owner:$owner,name:$name)"
             f"{{object(oid:$oid){{...on Commit{{oid tree{{oid}} parents(first:2){{nodes{{oid}}}} "
             f"signature{{isValid state wasSignedByGitHub}} {fields}}}}}}}}}")
    return {"query": query, "variables": {"owner": "G-enterpriseGroup", "name": "Screeners", "oid": commit,
            **{f"p{i}": path for i, path in enumerate(paths)}}}


class TreeSession(GuardedSession):
    """Add only staged synthetic trees, bot-default commits and verified own-ref CAS."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.head = self.base_tree = self.tree = self.commit = self.repository_id = None
        self.pending = []
        self.verified_commit = None

    def register(self, path, encrypted):
        if path not in self.expected or not (path.startswith(PREFIX) or path.startswith(INDEX_PREFIX)):
            raise RuntimeError("Unexpected synthetic path")
        envelope = json.loads(self.cipher.decrypt(encrypted))
        if (envelope.get("format") != "pop-lab-fernet-v1" or envelope.get("path") != path
                or hashlib.sha256(canonical(envelope.get("data"))).hexdigest() != self.expected[path]["document_sha"]):
            raise RuntimeError("Synthetic envelope mismatch")
        digest = hashlib.sha256(encrypted).hexdigest()
        old = self.written.get(path)
        if old and old["cipher_sha"] != digest:
            raise RuntimeError("Synthetic immutable object changed")
        if old is None:
            if self.ciphertext_bytes + len(encrypted) > LIMIT:
                raise RuntimeError("Synthetic ciphertext bound exceeded")
            self.ciphertext_bytes += len(encrypted)
            self.written[path] = {"cipher_sha": digest, "bytes": len(encrypted),
                "oid": hashlib.sha1(b"blob " + str(len(encrypted)).encode() + b"\0" + encrypted).hexdigest()}

    def request(self, method, url, **kwargs):
        body = kwargs.get("json") or {}
        custom = None
        mutating = False
        if method == "POST" and url == REPO_API + "/git/trees":
            rows = body.get("tree") or []
            if (set(body) != {"base_tree", "tree"} or body["base_tree"] != (self.tree or self.base_tree)
                    or not OID.fullmatch(self.base_tree or "") or not 1 <= len(rows) <= 8
                    or len({row.get("path") for row in rows}) != len(rows)
                    or len(self.pending) + len(rows) > 64 or any(row.get("path") in self.pending for row in rows)):
                raise RuntimeError("Unexpected tree scope")
            for row in rows:
                if set(row) != {"path", "mode", "type", "content"} or row["mode"] != "100644" or row["type"] != "blob":
                    raise RuntimeError("Unexpected tree entry")
                self.register(row["path"], row["content"].encode("ascii"))
            self.pending.extend(row["path"] for row in rows)
            custom, mutating = "tree", True
        elif method == "POST" and url == REPO_API + "/git/commits":
            if body != {"message": MESSAGE, "tree": self.tree, "parents": [self.head]} or not OID.fullmatch(self.tree or ""):
                raise RuntimeError("Custom commit identity or unexpected parent/tree")
            custom, mutating = "commit", True
        elif method == "POST" and url == API + "/graphql":
            variables = body.get("variables") or {}
            if body == {"query": REPO_QUERY, "variables": {"owner": "G-enterpriseGroup", "name": "Screeners"}}:
                custom = "repository"
            elif self.commit and body == signature_body(self.commit, self.pending):
                custom = "signature"
            elif body.get("query") == CAS_QUERY:
                expected = {"repositoryId": self.repository_id, "refUpdates": [{"name": "refs/heads/" + self.branch,
                            "beforeOid": self.head, "afterOid": self.commit, "force": False}]}
                if (set(body) != {"query", "variables"} or variables != {"input": expected}
                        or not self.repository_id or self.verified_commit != (self.commit, self.head, self.tree)):
                    raise RuntimeError("Ref advance requires exact verified own-branch CAS")
                custom, mutating = "cas", True
            else:
                additions = ((variables.get("input") or {}).get("fileChanges") or {}).get("additions", [])
                for row in additions:
                    self.register(row.get("path"), base64.b64decode(row.get("contents", ""), validate=True))
        if custom is None:
            return super().request(method, url, **kwargs)
        if len(json.dumps(body, allow_nan=False).encode()) > BODY_LIMIT:
            raise RuntimeError("Probe request exceeds its bounded body")
        if mutating and time.monotonic() >= self.deadline:
            raise RuntimeError("Probe deadline reached")
        paced = max(0, 1 - (time.monotonic() - self.last_mutation)) if mutating else 0
        time.sleep(paced)
        started = time.monotonic()
        response = self.session.request(method, url, **{**kwargs, "allow_redirects": False})
        event = {"method": method, "kind": custom, "mutation": mutating, "status": response.status_code,
                 "seconds": time.monotonic() - started, "paced_seconds": paced,
                 "body_bytes": len(response.request.body or b""), "response_bytes": len(response.content)}
        for key in ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-used"):
            if response.headers.get(key, "").isdigit(): event[key] = int(response.headers[key])
        self.calls.append(event)
        if mutating: self.last_mutation = time.monotonic()
        value = response.json()
        if response.status_code == 201 and custom == "tree":
            self.tree = value.get("sha")
        elif response.status_code == 201 and custom == "commit":
            self.commit = value.get("sha")
            for path in self.pending: self.written[path]["commit"] = self.commit
        if custom in {"repository", "signature", "cas"}:
            errors = value.get("errors") or []
            event["graphql_error_count"] = len(errors) if isinstance(errors, list) else 1
            allowed = {"NOT_FOUND", "FORBIDDEN", "RATE_LIMITED", "STALE_DATA", "UNPROCESSABLE"}
            event["graphql_error_types"] = sorted({item.get("type") for item in errors if isinstance(item, dict) and item.get("type") in allowed})
        return response


def objects(count, target):
    pages = (target - 24) // 4136
    total = count * pages
    entries = []
    for pack in range(count):
        parts = []
        for number in range(pack * pages, (pack + 1) * pages):
            page = os.urandom(4096)
            parts.append(struct.pack(">Q32s", number, hashlib.sha256(page).digest()) + page)
        raw = b"POPPGv1\0" + struct.pack(">IIQ", 4096, pages, total) + b"".join(parts)
        entries.append(entry(raw, PREFIX, FORMAT, page_bytes=4096, pages=pages, file_pages=total, start=pack * pages))
    ordered = sorted(entries, key=lambda item: item["digest"])
    rows = [[0, i, item["digest"], len(item["raw"]), pages, total] for i, item in enumerate(ordered)]
    positions = {item["digest"]: i for i, item in enumerate(ordered)}
    rows += [[1, item["start"] + slot, positions[item["digest"]], slot] for item in entries for slot in range(pages)]
    entries.append(entry(canonical(rows), INDEX_PREFIX, INDEX_FORMAT, items=len(rows)))
    return entries


def entry(raw, prefix, format, **fields):
    start = fields.pop("start", None)
    digest = hashlib.sha256(raw).hexdigest()
    data = {"format": format, "encoding": "base64+zlib", "bytes": len(raw), "sha256": digest,
            "content": base64.b64encode(zlib.compress(raw, 3)).decode(), **fields}
    return {"path": prefix + digest + ".enc", "raw": raw, "data": data, "digest": digest,
            "raw_bytes": len(raw), "format": format, "fields": fields, "start": start}


def verify_bytes(store, transport, entries):
    for item in entries:
        path = item["path"]; expected = transport.written[path]
        document = store._json(store._api("GET", "/contents/" + path, params={"ref": expected["commit"]}))
        if document.get("sha") != expected["oid"]: raise RuntimeError("Pinned path identity mismatch")
        blob = store._json(store._api("GET", "/git/blobs/" + expected["oid"]))
        payload = provider_base64(blob["content"])
        if (blob.get("sha") != expected["oid"] or len(payload) != expected["bytes"]
                or hashlib.sha256(payload).hexdigest() != expected["cipher_sha"]
                or hashlib.sha1(b"blob " + str(len(payload)).encode() + b"\0" + payload).hexdigest() != expected["oid"]):
            raise RuntimeError("Ciphertext identity mismatch")
        data = store._decrypt_document(path, payload)
        raw = store._decode_page_object(data, item["digest"], item["raw_bytes"], item["format"])
        if raw != item["raw"] or data != item["data"]: raise RuntimeError("Complete raw-byte/document mismatch")


def rest_publish(store, transport, entries, scratch, metrics):
    if not 1 <= len(entries) <= 64: raise RuntimeError("Invalid staged object count")
    transport.head = transport.base_tree = transport.tree = transport.commit = transport.verified_commit = None
    transport.pending = []
    for start in range(0, len(entries), 8):
        group = entries[start:start + 8]
        metrics["phase"] = "tree_head_group_" + str(start // 8 + 1)
        data = store._checkpoint_batch_graphql(store._checkpoint_batch_body(group))
        head = ((data.get("repository") or {}).get("ref") or {}).get("target")
        if store._checkpoint_batch_commit(head, group): raise RuntimeError("Fresh synthetic path unexpectedly exists")
        if transport.head is None:
            transport.head, transport.base_tree = head["oid"], head["tree"]["oid"]
        elif (head["oid"], head["tree"]["oid"]) != (transport.head, transport.base_tree):
            raise RuntimeError("Captured benchmark head changed during staging")
        for item in group:
            data = {**item["data"], "content": base64.b64encode(zlib.compress(item["raw"], 3)).decode()}
            item["payload"] = store.cipher.encrypt(canonical({"format": "pop-lab-fernet-v1", "path": item["path"], "data": data}))
        metrics["phase"] = "tree_stage_group_" + str(start // 8 + 1)
        tree = store._json(store._api("POST", "/git/trees", json={"base_tree": transport.tree or transport.base_tree,
            "tree": [{"path": item["path"], "mode": "100644", "type": "blob", "content": item["payload"].decode("ascii")} for item in group]}))
        if not OID.fullmatch(tree.get("sha", "")): raise RuntimeError("Missing staged tree identity")
    metrics["phase"] = "commit_create"
    commit = store._json(store._api("POST", "/git/commits", json={"message": MESSAGE, "tree": tree["sha"], "parents": [transport.head]}))
    metrics["phase"] = "commit_signature"
    if not OID.fullmatch(commit.get("sha", "")): raise RuntimeError("Missing staged commit identity")
    for value in (commit, store._json(store._api("GET", "/git/commits/" + commit["sha"]))):
        signature = value.get("verification") or {}
        metrics["rest_signature"] = {"verified": signature.get("verified") is True,
            "reason": signature.get("reason") if signature.get("reason") in {"valid", "unsigned", "invalid", "gpgverify_unavailable"} else "UNKNOWN"}
        if (signature.get("verified") is not True or signature.get("reason") != "valid"
                or not isinstance(signature.get("signature"), str) or not signature["signature"]
                or value.get("sha") != transport.commit or (value.get("tree") or {}).get("sha") != transport.tree
                or [parent.get("sha") for parent in value.get("parents", [])] != [transport.head]):
            raise RuntimeError("Automatic bot signature or exact ancestry unsupported")
    data = store._checkpoint_batch_graphql(signature_body(transport.commit, [item["path"] for item in entries]))
    node = (data.get("repository") or {}).get("object")
    if (not isinstance(node, dict) or node.get("oid") != transport.commit
            or (node.get("tree") or {}).get("oid") != transport.tree):
        raise RuntimeError("Signed commit metadata identity mismatch")
    expected = {item["path"]: (transport.written[item["path"]]["oid"], transport.written[item["path"]]["bytes"]) for item in entries}
    store._checkpoint_batch_commit(node, entries, expected=expected, parent=transport.head)
    if (node.get("signature") or {}).get("wasSignedByGitHub") is not True: raise RuntimeError("Commit was not GitHub signed")
    transport.verified_commit = (transport.commit, transport.head, transport.tree)
    metrics["phase"] = "verified_ref_cas"
    store._checkpoint_batch_graphql({"query": CAS_QUERY, "variables": {"input": {"repositoryId": transport.repository_id,
        "refUpdates": [{"name": "refs/heads/" + transport.branch, "beforeOid": transport.head, "afterOid": transport.commit, "force": False}]}}})
    if store._json(store._api("GET", "/git/ref/heads/" + transport.branch))["object"]["sha"] != transport.commit:
        raise RuntimeError("Exact ref CAS was not confirmed")
    metrics["phase"] = "pinned_git_readback"
    store._checkpoint_batch_readback(node, entries, scratch, expected=expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__); parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args(); branch, folder = identity()
    import requests
    from cryptography.fernet import Fernet
    from src.pop_lab_background import BackgroundConfig, BackgroundStore
    key = Fernet.generate_key(); session = requests.Session(); session.trust_env = False
    transport = TreeSession(session, branch, Fernet(key))
    store = BackgroundStore(BackgroundConfig(os.environ["POP_TREE_TOKEN"], key.decode(), branch=branch), transport)
    path = folder / "metrics.json"
    metrics = json.loads(path.read_text()) if args.cleanup and path.exists() else {"synthetic": True, "live_data_writes": False,
        "source_commit": os.environ["GITHUB_SHA"], "phase": "branch_preflight", "cases": [], "http_counts_exclude_git_protocol": True,
        "ciphertext_limit_bytes": LIMIT}
    failed = False
    try:
        if not args.cleanup:
            if (folder / "owner.json").exists() or store._api("GET", "/git/ref/heads/" + branch).status_code != 404:
                raise RuntimeError("Probe ref already exists")
            base = store._json(store._api("GET", "/git/ref/heads/pop-lab-data"))["object"]["sha"]
            if not OID.fullmatch(base): raise RuntimeError("Live data head was not pinned")
            owner_marker(folder, branch, base, "intent")
            created = store._api("POST", "/git/refs", json={"ref": "refs/heads/" + branch, "sha": base})
            if created.status_code != 201:
                (folder / "owner.json").unlink(); raise RuntimeError("Probe ref was not created")
            owner_marker(folder, branch, base, "created")
            transport.repository_id = store._checkpoint_batch_graphql({"query": REPO_QUERY, "variables": {"owner": "G-enterpriseGroup", "name": "Screeners"}})["repository"]["id"]
            with tempfile.TemporaryDirectory(prefix="pop-tree-synthetic-") as temporary:
                scratch = Path(temporary) / "snapshot.sqlite"; scratch.touch()
                for name, packs, size in (("rest-small-signing", 2, 65536), ("rest-sixty-four", 63, 128*1024), ("graphql-sixty-four", 63, 128*1024)):
                    metrics["phase"] = name + ":generation"
                    entries = objects(packs, size)
                    for item in entries: transport.expected[item["path"]] = {"document_sha": hashlib.sha256(canonical(item["data"])).hexdigest()}
                    first = len(transport.calls); started = time.monotonic()
                    if name.startswith("rest"):
                        rest_publish(store, transport, entries, scratch, metrics)
                    else:
                        metrics["phase"] = "native_graphql_publication"
                        with store._checkpoint_object_batch(scratch, max_body_bytes=BODY_LIMIT):
                            for item in entries: store._ensure_page_object(item["raw"], PREFIX if item["format"] == FORMAT else INDEX_PREFIX, item["format"], **item["fields"])
                    published = time.monotonic(); metrics["phase"] = name + ":independent_verification"
                    verify_bytes(store, transport, entries)
                    row = {"case": name, "objects": len(entries), "raw_bytes": sum(len(item["raw"]) for item in entries),
                        "ciphertext_bytes": sum(transport.written[item["path"]]["bytes"] for item in entries),
                        "publication_seconds": published-started, "verified_seconds": time.monotonic()-started,
                        "branch_commits": sum(call.get("commit_confirmed", False) or call["kind"] == "commit" and call["status"] == 201
                                              for call in transport.calls[first:]),
                        "staged_tree_groups": sum(call["kind"] == "tree" and call["status"] == 201 for call in transport.calls[first:]),
                        "exact_cipher_git_path_raw_checks": True, "http_calls": transport.calls[first:]}
                    if name.startswith("rest"):
                        row.update(rest_signature_verified_before_cas=True, github_signed_before_cas=True, exact_before_oid_cas=True)
                    metrics["cases"].append(row)
                    print(json.dumps({key: value for key, value in row.items() if key != "http_calls"}), flush=True)
            metrics.update(status="passed", phase="complete")
    except Exception as exc:
        failed = True; metrics.update(status="failed", error_type=type(exc).__name__)
        print("Synthetic tree probe failed ("+type(exc).__name__+") // phase="+metrics["phase"], flush=True)
    finally:
        try: metrics["cleanup_verified"] = cleanup(store, branch, folder)
        except Exception as exc:
            failed = True; metrics.update(cleanup_verified=False, cleanup_error_type=type(exc).__name__)
        if not args.cleanup:
            metrics["total_ciphertext_bytes"] = transport.ciphertext_bytes; metrics["all_calls"] = transport.calls
            metrics["production_source_sha256"] = hashlib.sha256((Path(__file__).resolve().parents[1]/"src/pop_lab_background.py").read_bytes()).hexdigest()
        path.write_text(json.dumps(metrics, indent=2)+"\n"); session.close()
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
