"""Run a pinned, unchanged browser gate with failure-only download evidence.

The original fixture retains every action, wait, assertion and Chrome option.
Only its download helper is wrapped, forwarding each call exactly once.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import functools
import hashlib
import importlib.util
import inspect
import json
from pathlib import Path
import sys


def download_failure(driver, folder: Path, key: str, filename: str) -> dict:
    """Read bounded metadata without touching downloads or browser state."""
    folder = Path(folder)
    files = []
    errors = []
    try:
        entries = sorted(folder.iterdir(), key=lambda path: path.name)
        for path in entries[:100]:
            try:
                info = path.lstat()
                files.append({"name": path.name[:256], "bytes": info.st_size,
                              "partial": path.name.endswith(".crdownload"),
                              "symlink": path.is_symlink()})
            except OSError as error:
                files.append({"name": path.name[:256], "error": type(error).__name__})
        file_count = len(entries)
    except OSError as error:
        file_count = None
        errors.append({"read": "directory", "error": type(error).__name__})
    report = {"at": datetime.now(timezone.utc).isoformat(), "key": str(key)[:256],
              "filename": str(filename)[:256], "expected_path": str(folder / filename)[:2048],
              "directory": str(folder)[:2048], "file_count": file_count, "files": files,
              "errors": errors}
    for field in ("current_url", "title"):
        try:
            report[field] = str(getattr(driver, field))[:2048]
        except Exception as error:
            errors.append({"read": field, "error": type(error).__name__})
    try:
        report["page"] = driver.execute_script("""
            const cut=value=>value===null?null:String(value).slice(0,512);
            const app=document.querySelector('[data-testid="stApp"]');
            const area=document.querySelector('.st-key-'+CSS.escape(String(arguments[0])));
            return {readyState:document.readyState,hidden:document.hidden,
              scriptState:app?.getAttribute('data-test-script-state'),
              staleNodes:document.querySelectorAll('[data-stale="true"]').length,
              buttons:[...area?.querySelectorAll('button,a')||[]].slice(0,8).map(item=>({
                tag:item.tagName,text:item.textContent.slice(0,160),connected:item.isConnected,
                href:cut(item.getAttribute('href')),resolvedHref:cut(item.href||null),
                download:cut(item.getAttribute('download')),disabled:item.disabled,
                ariaDisabled:cut(item.getAttribute('aria-disabled')),
                target:cut(item.getAttribute('target')),type:cut(item.getAttribute('type')),
                rect:item.getBoundingClientRect().toJSON()}))};
        """, key)
    except Exception as error:
        errors.append({"read": "page", "error": type(error).__name__})
    return report


def observe_download(original, output_dir: Path):
    """Preserve the helper result or exception, including diagnostic failures."""
    sequence = 0

    @functools.wraps(original)
    def wrapped(*args, **kwargs):
        nonlocal sequence
        try:
            return original(*args, **kwargs)
        except Exception:
            try:
                values = inspect.signature(original).bind(*args, **kwargs).arguments
                report = download_failure(values["driver"], values["folder"],
                                          values["key"], values["filename"])
                sequence += 1
                target = output_dir / f"download-failure-{sequence:03d}.json"
                target.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
                print("Download failure diagnostics:", json.dumps(report, sort_keys=True),
                      file=sys.stderr, flush=True)
            except Exception as diagnostic_error:
                print("Download diagnostics unavailable:", type(diagnostic_error).__name__,
                      file=sys.stderr, flush=True)
            raise

    return wrapped


def run(source_root: Path, output_dir: Path) -> None:
    source_root = source_root.resolve(strict=True)
    script = source_root / "scripts" / "test_vertical_options_scanner_browser.py"
    if not source_root.is_dir() or not script.is_file():
        raise ValueError("Source root must contain the original standalone browser fixture")
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    spec = importlib.util.spec_from_file_location("_pop_original_vertical_browser_gate", script)
    if spec is None or spec.loader is None:
        raise ValueError("Original browser fixture could not be imported")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(source_root))
    spec.loader.exec_module(module)
    original = module.download_file
    metadata = {"source_root": str(source_root), "fixture_sha256":
                hashlib.sha256(script.read_bytes()).hexdigest()}
    (output_dir / "source.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    module.download_file = observe_download(original, output_dir)
    try:
        module.test()
    finally:
        module.download_file = original


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    arguments = parser.parse_args()
    run(arguments.source_root, arguments.output_dir)


if __name__ == "__main__":
    main()
