"""P.O.P-owned dashboard for independent Actions jobs and saved checkpoints."""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import io
import json
from pathlib import Path
import shutil
import time
from typing import Any
import zipfile

import streamlit as st

from src.pop_lab_background import BackgroundConfig, BackgroundError, BackgroundStore


_ACTIVE = {"queued", "discovering", "running"}


def _progress_timing(manifest: dict, local: dict, *, now=None) -> dict:
    """Time this worker generation and estimate from newly observed progress."""
    now = time.time() if now is None else now
    summary = manifest.get("summary") or {}
    status = manifest.get("status", "queued")
    def timestamp(value):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except (AttributeError, TypeError, ValueError):
            return None
    started = (timestamp(manifest.get("dispatched_at")) or timestamp(summary.get("started"))
               or timestamp(manifest.get("created_at")))
    end = now if status in _ACTIVE else timestamp(manifest.get("updated_at")) or summary.get("finished_at") or now
    timing = {**summary, "state": status.upper(), "started": summary.get("started"),
              "elapsed_seconds": max(0, end-started) if started is not None else None,
              "paused_seconds": 0}
    done = summary.get("tickers_done", 0)
    if status == "running":
        key = (manifest.get("job_id"), manifest.get("generation"))
        sample = local.get("timing_sample")
        if not sample or sample["key"] != key or done < sample["done"]:
            sample = local["timing_sample"] = {"key": key, "done": done, "at": now}
        timing.update(tickers_done=done-sample["done"],
                      requested=max(0, summary.get("requested", 0)-sample["done"]),
                      active_seconds=max(0, now-sample["at"]))
    else:
        local.pop("timing_sample", None)
        if status in _ACTIVE:
            timing["tickers_done"] = 0
    return timing


def _credentials(client: Any) -> dict[str, Any] | None:
    if client is None or getattr(client, "is_offline", False) or st.session_state.get("_etrade_offline_mode"):
        return None
    token = st.session_state.get("etrade_access_token") or {}
    try:
        section = st.secrets.get("etrade", {})
        credentials = {"consumer_key": section.get("consumer_key"), "consumer_secret": section.get("consumer_secret"),
                       "oauth_token": token.get("oauth_token"), "oauth_token_secret": token.get("oauth_token_secret"),
                       "environment": section.get("environment", "live"), "issued_at": token.get("issued_at")}
    except Exception:
        return None
    return credentials if all(credentials.get(key) for key in
        ("consumer_key", "consumer_secret", "oauth_token", "oauth_token_secret")) else None


def _forget_checkpoint(state: dict, new_job=None) -> None:
    previous = state.pop("restored", None)
    if previous is not None and previous is not new_job:
        directory = Path(previous.path).parent
        if directory.name.startswith("pop-background-"):
            shutil.rmtree(directory, ignore_errors=True)
    state.pop("checkpoint", None)
    state.pop("log", None)


def _action_bar():
    st.html("""<style>
      .st-key-pop_background_actions [data-testid="stHorizontalBlock"]{align-items:stretch}
      .st-key-pop_background_actions button{width:100%;min-height:2.75rem;height:100%;white-space:normal!important}
      .st-key-pop_background_actions button :is(p,span){white-space:normal!important;overflow:visible!important;text-overflow:clip!important}
      @media(max-width:600px){
        .st-key-pop_background_actions [data-testid="stHorizontalBlock"]{display:grid!important;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
        .st-key-pop_background_actions [data-testid="stColumn"]{width:100%!important;min-width:0!important;flex:none!important}
      }
    </style>""")
    with st.container(key="pop_background_actions"):
        return st.columns((1, 1, 1, 1), gap="small")


def render_background_scan(client: Any, state: dict, symbols: list[str], *, vault_key: str,
                            history_only: bool = False) -> None:
    from src import pop_lab_ui as ui

    try:
        config = BackgroundConfig.from_runtime()
    except BackgroundError as exc:
        st.error(str(exc))
        return
    if config is None:
        st.warning("BACKGROUND NOT CONFIGURED // Add the dedicated GitHub token and worker encryption key before starting an Actions scan.")
        st.caption("Setup: src/POP_LAB_SETUP.md. Browser-session scans depend on an open connection; they are not durable background jobs.")
        st.button("SCAN NOW", key="pop_run", disabled=True)
        return
    namespace = "_pop_background_" + hashlib.sha256(vault_key.encode()).hexdigest()[:24]
    local = st.session_state.setdefault(namespace, {})
    if "store" not in local or not callable(getattr(local["store"], "submit_recorded", None)):
        local["store"] = BackgroundStore(config)
    store = local["store"]
    if not local.get("hydrated"):
        try:
            local["manifest"] = store.latest(vault_key)
            local["hydrated"] = True
        except BackgroundError as exc:
            st.error(str(exc))
            return
    manifest = local.get("manifest")
    selected = None
    if history_only:
        st.subheader("SAVED RUNS / RAW TXT LOGS")
        def load_history(offset):
            count = store.history_count(vault_key)
            offset = min(max(0, offset), max(0, (count-1)//30*30))
            history = store.list_history(vault_key, limit=30, offset=offset)
            local.update(history=history, history_offset=offset, history_count=count)

        if (st.button("LOAD RUN HISTORY", key="pop_background_history_load")
                or "history" not in local or "history_count" not in local):
            try:
                load_history(local.get("history_offset", 0))
            except BackgroundError as exc:
                st.error(str(exc))
        count, offset = local.get("history_count", 0), local.get("history_offset", 0)
        pages = st.columns((1, 1, 3), gap="small")
        newer = pages[0].button("NEWER", key="pop_background_history_newer", disabled=offset == 0)
        older = pages[1].button("OLDER", key="pop_background_history_older", disabled=offset+30 >= count)
        if newer or older:
            try:
                load_history(offset-30 if newer else offset+30)
                st.rerun()
            except BackgroundError as exc:
                st.error(str(exc))
            count, offset = local.get("history_count", 0), local.get("history_offset", 0)
        pages[2].caption(f"RUNS {offset+1 if count else 0:,}–{min(offset+30, count):,} OF {count:,} // newest first")
        history = {item["job_id"]: item for item in local.get("history", [])}
        if history:
            if st.session_state.get("pop_saved_run") not in history:
                st.session_state.pop("pop_saved_run", None)
            selected = st.selectbox("SAVED RUN", list(history), format_func=lambda key:
                f"{history[key].get('created_at', '')} / {history[key]['status']} / {key[:8]}", key="pop_saved_run")
        else:
            st.info("No saved manifests are available on this page. Load history again or choose a newer page."
                    if count else "No durable runs have been saved for this terminal yet.")
    controls = _action_bar()
    if history_only and controls[0].button("OPEN SAVED RUN", key="pop_background_open",
                                         disabled=selected is None, width="stretch"):
        try:
            local["manifest"] = store.get_manifest(selected, vault_key)
            _forget_checkpoint(local)
            manifest = local["manifest"]
            for key in ("pop_selected_result", "_pop_selected_candidate", "_pop_result_snapshot"):
                st.session_state.pop(key, None)
        except BackgroundError as exc:
            st.error(str(exc))
    credentials = _credentials(client)
    active = bool(manifest and manifest.get("status") in _ACTIVE)
    can_recheck = bool(manifest and manifest.get("checkpoint") and not active and symbols)
    resume_auth = ({} if not manifest or manifest.get("kind") == "recorded_comparison"
                   or (manifest.get("summary") or {}).get("source_frozen")
                   else {"credentials": credentials, "vaultkey": vault_key})
    if resume_auth and credentials is not None:
        resume_auth["environment"] = "live" if getattr(client, "base", None) == "https://api.etrade.com" else None
    start = (controls[0].button("SCAN NOW", type="primary", key="pop_run",
                              disabled=active or not symbols or credentials is None, width="stretch") if not history_only else False)
    if start:
        try:
            with st.spinner("Saving the encrypted job and starting GitHub Actions…"):
                manifest = store.submit(symbols, state["settings"], credentials, vault_key)
            _forget_checkpoint(local)
            local["manifest"] = manifest
            for key in ("pop_selected_result", "_pop_selected_candidate", "_pop_result_snapshot", "pop_result_page"):
                st.session_state.pop(key, None)
            active = True
            st.rerun()
        except BackgroundError as exc:
            st.error(str(exc))
    if manifest and active:
        if controls[1].button("STOP & SAVE", key="pop_background_cancel", width="stretch"):
            try:
                manifest = local["manifest"] = store.cancel(manifest)
                st.rerun()
            except BackgroundError as exc:
                st.error(str(exc))
    elif manifest and manifest.get("status") in {"partial", "cancelled", "failed"}:
        if controls[1].button("RESUME SAVED JOB", key="pop_background_resume", width="stretch"):
            try:
                manifest = local["manifest"] = store.resume(manifest, **resume_auth)
                local.pop("log", None)
                active = True
                st.rerun()
            except BackgroundError as exc:
                st.error(str(exc))
    elif manifest and manifest.get("status") == "complete" and (manifest.get("summary") or {}).get("depth") == "Quick":
        if controls[1].button("CONTINUE IN DEEP", key="pop_background_deepen", width="stretch"):
            try:
                manifest = local["manifest"] = store.resume(manifest, depth="Deep", **resume_auth)
                local.pop("log", None)
                st.rerun()
            except BackgroundError as exc:
                st.error(str(exc))
    else:
        controls[1].button("RESUME SAVED JOB", key="pop_background_resume", disabled=True, width="stretch")
    update = controls[2].button("UPDATE RESULTS", key="pop_background_update", disabled=manifest is None, width="stretch")
    if controls[3].button("RECHECK SAVED QUOTES", key="pop_background_recorded", disabled=not can_recheck, width="stretch",
            help="Rebuild strategies from this run's captured closing quotes using your current criteria. No new quotes are fetched."):
        try:
            with st.spinner("Saving a recorded closing-quote comparison…"):
                manifest = store.submit_recorded(manifest, symbols, state["settings"], vault_key)
            _forget_checkpoint(local)
            local["manifest"] = manifest
            for key in ("pop_selected_result", "_pop_selected_candidate", "_pop_result_snapshot", "pop_result_page"):
                st.session_state.pop(key, None)
            active = True
            st.rerun()
        except BackgroundError as exc:
            st.error(str(exc))
    st.caption("GitHub Actions continues when this browser closes or your Mac sleeps. Saved checkpoints and TXT logs restore when you return.")
    if credentials is None and not history_only:
        st.caption("Connect E*TRADE for a new market scan. Saved closing quotes can be rechecked without reconnecting.")
    if not manifest:
        st.info("Choose a universe, criteria and search depth, then start an independent background scan.")
        return

    @st.fragment(run_every=timedelta(seconds=5) if active else None)
    def progress():
        prior = local["manifest"]
        activity = st.empty()
        with activity.container():
            ui._scan_activity(prior.get("status") in _ACTIVE, "Checking status")
        poll_failed = False
        try:
            latest = store.poll(prior)
            local["manifest"] = latest
        except BackgroundError as exc:
            poll_failed = True
            st.warning(str(exc))
            latest = prior
        activity.empty()
        with activity.container():
            label = ("Checking status" if poll_failed else "Saving" if latest.get("cancel_requested")
                     else {"queued": "Queued", "discovering": "Preparing scan", "running": "Scanning"}.get(latest.get("status"), ""))
            ui._scan_activity(latest.get("status") in _ACTIVE, label)
        saved_summary = latest.get("summary") or {}
        working = latest.get("live_progress")
        live = (latest.get("status") in _ACTIVE and isinstance(working, dict)
                and working.get("generation") == latest.get("generation")
                and isinstance(working.get("summary"), dict))
        summary = working["summary"] if live else saved_summary
        fraction = summary.get("tickers_done", 0) / max(summary.get("requested", len(symbols)), 1)
        status = "CHECKING STATUS" if poll_failed else latest["status"].upper()
        if summary.get("depth") == "Quick":
            status = ("QUICK COMPLETE // LIMITED COVERAGE" if latest["status"] == "complete" else "QUICK // " + status)
        if latest.get("kind") == "recorded_comparison":
            status = "RECORDED // " + status
        if summary.get("search_mode") == "Ranked":
            status = "RANKED // " + status
        text = (f"{status} // {summary.get('tickers_done', 0):,}/{summary.get('requested', len(symbols)):,} tickers"
                f" finished ({summary.get('tickers_failed', 0):,} failed) // {summary.get('prepared', 0):,} checked"
                f" // {summary.get('done', 0):,}/{summary.get('n', 0):,} dates complete"
                f" // {summary.get('evaluated', 0):,} modeled // {summary.get('qualified', 0):,} matches"
                + (" (working)" if live else " (saved)"))
        timing = {**_progress_timing({**latest, "summary": summary}, local), "state": status}
        text += " // " + ui._scan_timing(timing).replace("Elapsed:", "Elapsed this run:", 1)
        st.progress(min(1., max(0., fraction)), text=text)
        if live:
            st.caption(f"Last verified checkpoint: {saved_summary.get('evaluated', 0):,} models / "
                       f"{saved_summary.get('qualified', 0):,} matches. Working totals are saved at the next checkpoint.")
        if latest.get("cancel_requested") and latest.get("status") in _ACTIVE:
            st.caption("Stop requested. The worker will finish its current bounded step and preserve the checkpoint.")
        if latest.get("error"):
            st.warning(str(latest["error"]))
        needs_first = latest.get("checkpoint") and not prior.get("checkpoint")
        completed = prior.get("status") in _ACTIVE and latest.get("status") not in _ACTIVE
        if needs_first or completed:
            st.rerun()

    progress()
    manifest = local["manifest"]
    if (manifest.get("summary") or {}).get("search_mode") == "Ranked":
        st.caption("RANKED COVERAGE // Up to 64 model candidates per captured eligible date; not an exhaustive search of all combinations.")
    if manifest.get("status") in _ACTIVE and manifest.get("checkpoint"):
        st.caption("Results show the last verified checkpoint. Large scans save less often to avoid repeated uploads; the worker continues between saves. Stop & Save asks the worker to finish its current step and save.")
    recorded_source = manifest.get("recorded_source") if manifest.get("kind") == "recorded_comparison" else None
    if recorded_source:
        st.caption("RECORDED CLOSING COMPARISON // NOT LIVE // Comparison criteria applied to captured quotes and original model timestamps from source run "
                   + str(recorded_source.get("job_id", ""))[:8] + ". Missing sources remain data gaps.")
        coverage = (manifest.get("summary") or {}).get("recorded_coverage") or {}
        if coverage:
            st.caption(f"FROZEN SOURCE COVERAGE // {coverage.get('captured_symbols', 0):,}/{coverage.get('requested_symbols', 0):,} tickers"
                       f" // {coverage.get('captured_dates', 0):,} captured dates // {coverage.get('missing_symbols', 0):,} missing tickers"
                       f" // {coverage.get('missing_dates', 0):,} missing dates"
                       + (" // PARTIAL SOURCE COVERAGE" if coverage.get("partial") else ""))
    if manifest.get("run_url"):
        st.link_button("OPEN ACTIONS RUN", manifest["run_url"])
    checkpoint = manifest.get("checkpoint")
    if checkpoint and (update or history_only and local.get("restored") is None):
        try:
            with st.spinner("Loading the verified saved results…"):
                restored = store.restore_job(manifest)
            _forget_checkpoint(local, restored)
            local.update(restored=restored, checkpoint=checkpoint)
        except BackgroundError as exc:
            st.error(str(exc))
    if manifest.get("settings") and manifest["settings"] != state["settings"]:
        st.caption("Showing the saved run's criteria. Current control changes apply to the next scan.")
    discovery = manifest.get("discovery") or {}
    if discovery:
        with st.expander("UNIVERSE / EARNINGS DATE COVERAGE", expanded=False):
            import pandas as pd
            st.caption(f"{discovery.get('mode', '')} // {len(discovery.get('symbols', [])):,} selected from {discovery.get('scope_size', 0):,} discovery tickers.")
            if discovery.get("rows"):
                st.dataframe(pd.DataFrame(discovery["rows"]), hide_index=True, width="stretch")
            for warning in discovery.get("warnings", []):
                st.caption(str(warning))
    restored = local.get("restored")
    if restored is not None:
        # Saved jobs own their original policy; current toggle defaults must
        # never leak into a legacy checkpoint that predates those switches.
        settings = {**restored.settings(), "scan_depth": restored.summary().get("depth", "Deep")}
        summary = {**restored.summary(), "worker_status": manifest["status"]}
        if manifest["status"] in {"failed", "partial", "cancelled"} and summary["state"] == "RUNNING":
            summary = {**summary, "state": "PAUSED"}
        ui._render_job_results(client, {**state, "settings": settings}, restored, summary, vault_key, recorded=True)
    elif checkpoint:
        st.info("Saved results are available. UPDATE RESULTS loads the verified checkpoint; scan progress continues above.")
    else:
        st.info("The worker has not published its first model checkpoint yet. This page does not need to stay open.")
    with st.expander("RAW TXT LOG", expanded=history_only):
        if recorded_source:
            st.caption("This comparison fetches no market data. Original broker responses and TXT logs remain in the source run.")
            if st.button("OPEN SOURCE RUN", key="pop_background_source_open"):
                try:
                    source_manifest = store.get_manifest(recorded_source["job_id"], vault_key)
                    if source_manifest is None:
                        raise BackgroundError("The original source run is unavailable; the comparison remains saved.")
                    _forget_checkpoint(local)
                    local["manifest"] = source_manifest
                    for key in ("pop_selected_result", "_pop_selected_candidate", "_pop_result_snapshot", "pop_result_page"):
                        st.session_state.pop(key, None)
                    st.rerun()
                except BackgroundError as exc:
                    st.error(str(exc))
        if st.button("LOAD TXT LOG", key="pop_background_log"):
            try:
                local["log"] = store.log_text(manifest)
            except BackgroundError as exc:
                st.error(str(exc))
        if local.get("log"):
            st.download_button("DOWNLOAD RAW TXT", local["log"],
                file_name=f"pop-{manifest['job_id']}.txt", mime="text/plain")
            log_key = "pop_background_log_" + hashlib.sha256(local["log"].encode()).hexdigest()[:16]
            st.text_area("SCAN LOG", local["log"], height=180, disabled=True, key=log_key)
    if manifest.get("raw_cache_count") or manifest.get("raw_cache_gaps"):
        with st.expander("ORIGINAL MARKET DATA / GITHUB BACKLOG", expanded=False):
            captured = max(0, manifest.get("raw_cache_count", 0) - manifest.get("raw_cache_gaps", 0))
            st.caption(f"{captured:,} fully captured market reads // {manifest.get('raw_cache_gaps', 0):,} explicit cache gaps. Original responses and timestamps are encrypted on GitHub; this download never refreshes or reprices them.")
            cached_symbols = sorted(set(manifest.get("resolved_symbols") or manifest.get("symbols") or symbols))
            if cached_symbols:
                if st.session_state.get("pop_cached_ticker") not in cached_symbols:
                    st.session_state.pop("pop_cached_ticker", None)
                selected = st.selectbox("CACHED SOURCE TICKER", cached_symbols, key="pop_cached_ticker")
                archive_key = (manifest["job_id"],manifest.get("generation"),selected,
                    hashlib.sha256(json.dumps(manifest.get("raw_cache",[]),sort_keys=True,default=str).encode()).hexdigest())
                if st.button("PREPARE TICKER DATA ZIP", key="pop_background_sources"):
                    try:
                        buffer, count = io.BytesIO(), 0
                        with zipfile.ZipFile(buffer,"w",compression=zipfile.ZIP_DEFLATED) as archive:
                            for count, receipt in enumerate(store.source_backlog(manifest,symbol=selected),1):
                                if count > 5000 or buffer.tell() > 64_000_000:
                                    raise BackgroundError("Source download exceeds its size budget; saved GitHub data remains intact.")
                                archive.writestr(f"{count:05d}-market-response.json",json.dumps(receipt,indent=2,default=str))
                        if buffer.tell() > 64_000_000:
                            raise BackgroundError("Source download exceeds its size budget; saved GitHub data remains intact.")
                        if count:
                            local["source_zip"] = (*archive_key,buffer.getvalue())
                        else:
                            st.info("No original response was captured for this ticker; inspect the cache-gap count.")
                    except (BackgroundError, ValueError) as exc:
                        st.error(str(exc))
                saved = local.get("source_zip")
                if saved and saved[:4] == archive_key:
                    st.download_button("DOWNLOAD ORIGINAL SOURCE DATA",saved[4],
                        file_name=f"pop-{manifest['job_id']}-{selected}-sources.zip",mime="application/zip")
