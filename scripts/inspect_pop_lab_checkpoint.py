"""Inspect authenticated metadata without reading checkpoint database data packs."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REPOSITORY = "G-enterpriseGroup/Screeners"
TRUSTED_REF = "refs/heads/codex/pop-checkpoint-inspect-20261231"
JOB_ID = "721ba03463024b52896916fcf81ef5a0"
REPO_API = "https://api.github.com/repos/" + REPOSITORY
DATA_REF = "refs/heads/pop-lab-data"
REF_ENDPOINT = REPO_API + "/git/ref/heads/pop-lab-data"
JOB_PREFIX = "pop-lab/v1/jobs/" + JOB_ID + "/"
INDEX_PREFIX = "pop-lab/v1/checkpoints/page-indexes/"
MANIFEST = JOB_PREFIX + "manifest.enc"
OID = re.compile(r"[a-f0-9]{40}\Z")
SHA256 = re.compile(r"[a-f0-9]{64}\Z")


def require(condition):
    if not condition:
        raise RuntimeError("Checkpoint metadata validation failed")


class ReadOnlyMetadataSession:
    """Deny mutations, other hosts and base/data-pack endpoints before I/O."""

    def __init__(self, session):
        self.session, self.head = session, None
        self.paths, self.blobs, self.requests = {MANIFEST}, {}, 0

    def allow(self, path):
        require(isinstance(path, str) and (
            re.fullmatch(re.escape(JOB_PREFIX)+r"checkpoint-[a-f0-9]{32}\.enc", path)
            or re.fullmatch(re.escape(INDEX_PREFIX)+r"[a-f0-9]{64}\.enc", path)))
        self.paths.add(path)

    @staticmethod
    def ciphertext(record, identity, size):
        require(record.get("encoding") == "base64" and isinstance(record.get("content"), str))
        encoded = record["content"].encode("ascii").translate(None, b" \t\r\n\v\f")
        raw = base64.b64decode(encoded, validate=True)
        require(len(raw) == size and hashlib.sha1(b"blob "+str(size).encode()+b"\0"+raw).hexdigest() == identity)

    def request(self, method, url, **kwargs):
        require(method == "GET" and not any(kwargs.get(key) is not None for key in ("json", "data", "files")))
        params = kwargs.get("params") or {}
        if url == REF_ENDPOINT:
            require(self.head is None and not params)
            kind, name = "ref", None
        elif url.startswith(REPO_API+"/contents/"):
            kind, name = "contents", url[len(REPO_API+"/contents/"):]
            require(self.head is not None and name in self.paths and params == {"ref": self.head})
        elif url.startswith(REPO_API+"/git/blobs/"):
            kind, name = "blob", url[len(REPO_API+"/git/blobs/"):]
            require(self.head is not None and name in self.blobs and not params)
        else:
            raise RuntimeError("Checkpoint diagnostic endpoint is not allowed")
        self.requests += 1
        response = self.session.request(method, url, **{**kwargs, "allow_redirects": False})
        if response.status_code == 200:
            record = response.json(); require(isinstance(record, dict))
            if kind == "ref":
                value = record.get("object") or {}
                require(record.get("ref") == DATA_REF and value.get("type") == "commit"
                        and isinstance(value.get("sha"), str) and OID.fullmatch(value["sha"]))
                self.head = value["sha"]
            elif kind == "contents":
                identity, size = record.get("sha"), record.get("size")
                require(record.get("path") == name and record.get("type") == "file"
                        and isinstance(identity, str) and OID.fullmatch(identity)
                        and type(size) is int and 0 < size <= 45_000_000)
                require(identity not in self.blobs or self.blobs[identity] == size)
                self.blobs[identity] = size
                if record.get("encoding") == "base64" and record.get("content"):
                    self.ciphertext(record, identity, size)
            else:
                require(record.get("sha") == name and record.get("size") == self.blobs[name])
                self.ciphertext(record, name, self.blobs[name])
        return response


def descriptor_for(store, manifest, parent):
    from src.pop_lab_background import _check_version
    _check_version(manifest); _check_version(parent)
    require(manifest.get("job_id") == JOB_ID and isinstance(manifest.get("scope"), str) and manifest["scope"])
    promotion = manifest.get("promotion") or {}
    require(isinstance(promotion, dict))
    signature = promotion.get("signature", manifest.get("signature"))
    scan = promotion.get("scan_signature", manifest.get("scan_signature"))
    require(isinstance(signature, str) and SHA256.fullmatch(signature)
            and isinstance(scan, str) and SHA256.fullmatch(scan)
            and parent.get("signature") == signature and parent.get("scan_signature") == scan)
    if promotion:
        previous = dict(promotion["settings"])
        require(previous.get("scan_depth") == "Quick" and {**previous, "scan_depth": "Deep"} == manifest["settings"])
    value = parent.get("sqlite")
    require(isinstance(value, dict) and value.get("format") == "pop-lab-sqlite-pages-v1")
    identity = (JOB_ID, manifest["scope"], signature, scan, parent.get("generation"))
    require(store._page_identity(value) == identity)
    base, indexes = value.get("base"), value.get("indexes")
    size, pages, packs = value.get("bytes"), value.get("pages"), value.get("packs")
    require(isinstance(base, dict) and store._page_identity(base) == identity
            and type(value.get("page_bytes")) is int and value["page_bytes"] == 4096
            and type(size) is int and size > 0 and size % 4096 == 0
            and isinstance(value.get("sha256"), str) and SHA256.fullmatch(value["sha256"])
            and type(base.get("bytes")) is int and base["bytes"] > 0 and base["bytes"] % 4096 == 0
            and isinstance(base.get("sha256"), str) and SHA256.fullmatch(base["sha256"])
            and isinstance(base.get("path"), str)
            and re.fullmatch(re.escape(JOB_PREFIX)+r"checkpoint-[a-f0-9]{32}\.enc", base["path"])
            and base["path"] != JOB_PREFIX+manifest["checkpoint"]+".enc"
            and type(pages) is int and 0 <= pages <= size//4096
            and type(packs) is int and 0 <= packs <= pages
            and isinstance(indexes, list) and bool(indexes) == bool(pages))
    for item in indexes:
        require(isinstance(item, dict) and type(item.get("bytes")) is int and 0 < item["bytes"] <= 4*1024*1024
                and type(item.get("items")) is int and item["items"] > 0
                and isinstance(item.get("sha256"), str) and SHA256.fullmatch(item["sha256"])
                and item.get("path") == INDEX_PREFIX+item["sha256"]+".enc")
    return value


def inspect_checkpoint(session, token, key):
    from src.pop_lab_background import BackgroundConfig, BackgroundStore, _check_version
    class PinnedMetadataStore(BackgroundStore):
        def load_document(self, path):
            return self._read(path, ref=transport.head)[0]

        def _require_page_map_space(self, path, required_bytes):
            # Metadata inspection never allocates the declared target database.
            # Keep the original metadata/batch reserves after deducting that allocation.
            BackgroundStore._require_page_map_space(path, max(0, required_bytes-self.metadata_growth))

    transport = ReadOnlyMetadataSession(session)
    store = PinnedMetadataStore(BackgroundConfig(token, key), transport)
    require(store._api("GET", "/git/ref/heads/pop-lab-data").status_code == 200 and transport.head is not None)
    manifest = store.load_document(MANIFEST)
    require(isinstance(manifest, dict) and manifest.get("job_id") == JOB_ID)
    _check_version(manifest)
    checkpoint = manifest.get("checkpoint")
    require(isinstance(checkpoint, str) and re.fullmatch(r"checkpoint-[a-f0-9]{32}", checkpoint))
    parent_path = JOB_PREFIX+checkpoint+".enc"
    transport.allow(parent_path)
    parent = store.load_document(parent_path)
    require(isinstance(parent, dict))
    value = descriptor_for(store, manifest, parent)
    for item in value["indexes"]: transport.allow(item["path"])
    store.metadata_growth = max(0, value["bytes"]-value["base"]["bytes"])
    directory, mapping = store._empty_page_map()
    try:
        with store._page_map(mapping) as connection:
            store._read_page_indexes(value, connection)
            pages = connection.execute("SELECT COUNT(*) FROM overlay").fetchone()[0]
            packs, records, raw_bytes = connection.execute(
                "SELECT COUNT(*),COALESCE(SUM(pages),0),COALESCE(SUM(bytes),0) FROM packs").fetchone()
            return {"metadata_only": True, "full_database_verified": False,
                    "overlay_pages": pages, "current_packs": packs,
                    "declared_pack_pages": records, "declared_pack_raw_bytes": raw_bytes,
                    "index_objects": len(value["indexes"]),
                    "index_raw_bytes": sum(item["bytes"] for item in value["indexes"]),
                    "base_bytes": value["base"]["bytes"], "target_bytes": value["bytes"],
                    "metadata_http_requests": transport.requests}
    finally:
        directory.cleanup()


def main():
    require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("GITHUB_REPOSITORY") == REPOSITORY
            and os.environ.get("GITHUB_REF") == TRUSTED_REF
            and os.environ.get("GITHUB_EVENT_NAME") in {"push", "workflow_dispatch"})
    folder = Path(os.environ["RUNNER_TEMP"])/"pop-checkpoint-inspect"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    import requests
    session = requests.Session(); session.trust_env = False
    try:
        result = inspect_checkpoint(session, os.environ["POP_INSPECT_TOKEN"], os.environ["POP_LAB_RUNNER_KEY"])
        status = 0
    except Exception as error:
        result = {"metadata_only": True, "full_database_verified": False, "status": "failed", "error_type": type(error).__name__}
        status = 1
    finally:
        session.close()
    target = folder/"metrics.json"
    target.write_text(json.dumps(result, sort_keys=True, indent=2)+"\n"); target.chmod(0o600)
    print(json.dumps(result, sort_keys=True), flush=True)
    return status


if __name__ == "__main__":
    try:
        code = main()
    except Exception as error:
        print(json.dumps({"metadata_only": True, "full_database_verified": False,
                          "status": "failed", "error_type": type(error).__name__}), flush=True)
        code = 1
    raise SystemExit(code)
