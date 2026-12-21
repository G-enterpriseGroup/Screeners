"""Saved-checkpoint diagnostics never access broker credentials or mutate source."""
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime
import io
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.diagnose_pop_saved_job import (DiagnosticGuard, FrozenClient, ReadOnlyGuard, diagnose,
    export_unit, main, no_model_network, observed_scan_page, parse_probe_time, probe_next_source, safe_settings, select_source_root)
from src import pop_lab_jobs as jobs
from tests.test_pop_lab_jobs import SETTINGS, NOW, EXPIRIES, RecordedClosingClient

JOB_ID = "a"*32


class FakeStore:
    def __init__(self, source):
        self.source = source
        self.config = SimpleNamespace(github_token="diagnostic-private-github", runner_key="diagnostic-private-key")
        self.manifest = dict(job_id=JOB_ID, generation=1, status="failed", checkpoint="checkpoint-"+"b"*32,
            signature="c"*64, scan_signature=source.signature(), engine_schema=2,
            model_version="atm-lognormal-act365-zero-carry-v1", settings=source.settings(), symbols=["XSP"],
            credentials={"oauth_token":"unknown-private-oauth"})
        self.reads = []
        self.copy_path = None

    def get_manifest(self, job_id):
        self.reads.append(job_id)
        return deepcopy(self.manifest)

    def restore_job(self, manifest):
        directory = Path(tempfile.mkdtemp(prefix="pop-background-"))
        self.copy_path = directory/"scan.sqlite"
        with sqlite3.connect(Path(self.source.path).resolve().as_uri()+"?mode=ro", uri=True) as source, sqlite3.connect(self.copy_path) as target:
            source.backup(target)
        return jobs.ScanJob(str(self.copy_path), self.source.generation)

    def load_document(self, path):
        raise AssertionError("No request document is needed")

    def __getattr__(self, name):
        if name in {"save_document","checkpoint","submit","resume","cancel","_write","_mutate_manifest"}:
            raise AssertionError("A remote mutation was attempted")
        raise AttributeError(name)


class SavedDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="saved-diagnostic-test-")
        self.addCleanup(self.directory.cleanup)
        self.source = jobs.start_job(["XSP"], {**SETTINGS,"scan_depth":"Deep"})
        self.addCleanup(shutil.rmtree, Path(self.source.path).parent, True)
        client = RecordedClosingClient(expiries=EXPIRIES[:1], dense_symbol="XSP")
        for _ in range(4):
            self.source.advance(client,max_reads=2,max_models=1,seconds=2,now=NOW)
            with self.source._connect() as connection:
                if connection.execute("SELECT COUNT(*) FROM units WHERE status='LOADED'").fetchone()[0]:
                    break
        self.source.set_paused(True)
        with self.source._connect() as connection:
            self.original = tuple(connection.iterdump())
            unit = connection.execute("SELECT * FROM units WHERE source IS NOT NULL LIMIT 1").fetchone()
            self.loaded = jobs._unpack(unit["source"])
            self.cursor = jobs._unpack(unit["cursor"])
            self.valuation = datetime.fromisoformat(unit["valuation"])
        self.store = FakeStore(self.source)

    def output(self, label):
        return Path(self.directory.name)/label

    def test_exact_cached_cursor_typeerror_is_captured_without_text_locals_or_secrets(self):
        def broken_scan(*args, **kwargs):
            unknown_secret = "not-registered-private-value"
            raise TypeError(unknown_secret)
        with patch.object(jobs,"scan_page",side_effect=broken_scan):
            report = diagnose(self.store,JOB_ID,self.output("failure"))
        self.assertEqual(report["status"],"error")
        self.assertEqual(report["error_type"],"TypeError")
        self.assertEqual(report["frames"][-1]["function"],"broken_scan")
        self.assertTrue(all(set(frame)=={"file","line","function"} for frame in report["frames"]))
        self.assertEqual(report["unit_export"],"unit.json")
        payload=json.loads((self.output("failure")/"unit.json").read_text())
        arguments=jobs._decode(payload["arguments"])
        self.assertEqual(arguments["rows"],self.loaded.quote_rows)
        self.assertEqual(arguments["valuation_time"],self.valuation)
        self.assertEqual(arguments["cursor"],self.cursor)
        self.assertEqual(arguments["settings"]["min_pop"],SETTINGS["min_pop"])
        self.assertEqual(arguments["max_attempts"],2000)
        self.assertTrue(report["remote_source_unchanged"])
        self.assertEqual(report["remote_writes"],0)
        text="\n".join(p.read_text() for p in self.output("failure").iterdir())
        for private in ("not-registered-private-value","unknown-private-oauth",self.store.config.github_token,self.store.config.runner_key,str(Path.home())):
            self.assertNotIn(private,text)
        self.assertFalse(self.store.copy_path.exists())
        with self.source._connect() as connection:self.assertEqual(tuple(connection.iterdump()),self.original)

    def test_cached_modeling_uses_no_broker_and_leaves_original_paused_snapshot_unchanged(self):
        report=diagnose(self.store,JOB_ID,self.output("normal"))
        self.assertEqual(report["status"],"no_cached_model_work")
        self.assertGreater(report["model_units_observed"],0)
        self.assertEqual(report["before"]["result_storage"]["score_null"],0)
        self.assertGreater(report["before"]["result_storage"]["rr_null"],0)
        self.assertGreater(report["before"]["result_storage"]["unbounded"],0)
        self.assertTrue(report["remote_source_unchanged"])
        self.assertEqual(report["settings"],jobs._encode(self.source.settings()))
        self.assertEqual({p.name for p in self.output("normal").iterdir()},{"diagnostic.json","diagnostic.log"})
        with self.source._connect() as connection:self.assertEqual(tuple(connection.iterdump()),self.original)

    def test_forwarding_preserves_argument_identity_result_and_exception_once(self):
        calls=[];capture={};events=[];rows=object();cursor=object();result=SimpleNamespace(attempted=3,evaluated=2,complete=False)
        def original(*args,**kwargs):calls.append((args,kwargs));return result
        wrapped=observed_scan_page(original,lambda stage,**v:events.append(stage),capture)
        args=("XSP",100.,rows,NOW,SETTINGS);kwargs={"cursor":cursor,"max_attempts":7}
        self.assertIs(wrapped(*args,**kwargs),result)
        self.assertEqual(len(calls),1)
        self.assertIs(calls[0][0][2],rows);self.assertIs(calls[0][1]["cursor"],cursor)
        error=TypeError("unlogged-private-value")
        def fails(*args,**kwargs):raise error
        with self.assertRaises(TypeError) as caught:observed_scan_page(fails,lambda *a,**k:None,capture)(*args,**kwargs)
        self.assertIs(caught.exception,error)
        def bad_observer(*args,**kwargs):raise OSError("observer failed")
        self.assertIs(observed_scan_page(original,bad_observer,{ })(*args,**kwargs),result)

    def test_storage_guard_permits_get_and_blocks_all_writes_and_credential_documents(self):
        class Base:
            def __init__(self):self.calls=[]
            def _api(self,*args,**kwargs):self.calls.append((args,kwargs));return "read"
        class Store(ReadOnlyGuard,Base):pass
        store=Store()
        self.assertEqual(store._api("GET","/contents/pop-lab/v1/jobs/"+JOB_ID+"/manifest.enc"),"read")
        for method in ("PUT","POST","DELETE","PATCH","HEAD"):
            with self.assertRaises(DiagnosticGuard):store._api(method,"/contents/pop-lab/v1/test.enc")
        for name in ("request.enc","request-"+"b"*32+".enc"):
            with self.assertRaises(DiagnosticGuard):store._api("GET","/contents/pop-lab/v1/jobs/"+JOB_ID+"/"+name)
        for method in ("_write","save_document","checkpoint","resume","submit","cancel","_mutate_manifest"):
            with self.assertRaises(DiagnosticGuard):getattr(store,method)("unused")
        self.assertEqual(len(store.calls),1)

    def test_source_probe_captures_null_header_scheduler_typeerror_without_reading_or_mutating(self):
        with self.source._connect() as connection:
            connection.execute("UPDATE symbols SET status='PENDING',header=NULL")
            connection.execute("UPDATE units SET status='PENDING'")
            self.source._set(connection,"turn",2)
        with self.source._connect() as connection: before=tuple(connection.iterdump())
        root=Path(__file__).resolve().parents[1]
        report=probe_next_source(self.source,(root,),lambda *a,**k:None)
        self.assertEqual(report["status"],"error")
        self.assertEqual(report["error_type"],"TypeError")
        self.assertEqual(report["frames"][-1]["function"],"_unpack")
        self.assertEqual(report["before"]["scheduler"]["turn"],2)
        self.assertGreater(report["before"]["scheduler"]["pending_null_header_count"],0)
        self.assertEqual(report["before"]["scheduler"]["next_pending_unit"]["header_null"],1)
        self.assertEqual(report["broker_reads"],0)
        self.assertNotIn("request",report)
        with self.source._connect() as connection:self.assertEqual(tuple(connection.iterdump()),before)

    def test_source_probe_stops_before_first_actual_market_operation(self):
        with self.source._connect() as connection:
            connection.execute("UPDATE symbols SET status='PENDING',header=NULL")
            connection.execute("UPDATE units SET status='PENDING'")
            self.source._set(connection,"turn",0)
        with self.source._connect() as connection: before=tuple(connection.iterdump())
        root=Path(__file__).resolve().parents[1]
        report=probe_next_source(self.source,(root,),lambda *a,**k:None)
        self.assertEqual(report["status"],"stopped_before_market_request")
        self.assertEqual(report["request"],{"operation":"quote","arguments":{"args":["XSP"],"kwargs":{}}})
        self.assertEqual(report["broker_reads"],0)
        with self.source._connect() as connection:self.assertEqual(tuple(connection.iterdump()),before)

    def test_source_probe_clock_is_explicit_aware_and_does_not_change_cached_valuation(self):
        original=jobs.ScanJob.advance
        received=[]
        def observed(instance,*args,**kwargs):
            received.append(kwargs.get("now"))
            return original(instance,*args,**kwargs)
        root=Path(__file__).resolve().parents[1]
        with patch.object(jobs.ScanJob,"advance",observed):
            report=probe_next_source(self.source,(root,),lambda *a,**k:None,now=NOW)
        self.assertEqual(received,[NOW])
        self.assertEqual(report["clock"]["probe_time"],NOW.isoformat())
        self.assertEqual(report["clock"]["provenance"],"explicit_cli_timestamp")
        self.assertIsNotNone(datetime.fromisoformat(report["clock"]["observed_at"]).utcoffset())
        self.assertEqual(parse_probe_time("2026-12-21T16:01:17.100397Z").isoformat(),"2026-12-21T16:01:17.100397+00:00")
        for invalid in ("2026-12-21T16:01:17","private-invalid-clock"):
            with self.assertRaises(ValueError):parse_probe_time(invalid)
        with self.assertRaises(ValueError):probe_next_source(self.source,(root,),lambda *a,**k:None,now=datetime(2026,12,21))
        with self.source._connect() as connection:
            self.assertEqual(tuple(connection.iterdump()),self.original)
            self.assertEqual(datetime.fromisoformat(connection.execute("SELECT valuation FROM units WHERE source IS NOT NULL LIMIT 1").fetchone()[0]),self.valuation)

    def test_market_client_and_model_network_are_denied(self):
        with self.assertRaises(DiagnosticGuard):FrozenClient().get_quote("XSP")
        import requests
        with no_model_network():
            with self.assertRaises(DiagnosticGuard):requests.Session().get("https://example.test")
            with self.assertRaises(DiagnosticGuard):socket.create_connection(("example.test",443))

    def test_input_bounds_and_output_escape_fail_without_private_input_echo(self):
        for args in (("--job-id","private-invalid-value"),("--job-id",JOB_ID,"--seconds","19"),
                     ("--job-id",JOB_ID,"--seconds","41"),("--job-id",JOB_ID,"--seconds","nan"),
                     ("--job-id",JOB_ID,"--source-probe-time","2026-12-21T16:01:17"),
                     ("--job-id",JOB_ID,"--source-probe-time","private-invalid-clock"),
                     ("--job-id",JOB_ID,"--source-root","/private-invalid-path"),
                     ("--job-id",JOB_ID,"--output-dir","../private-output-escape")):
            output=io.StringIO()
            with redirect_stdout(output):self.assertEqual(main(list(args)),1)
            self.assertNotIn("private-invalid",output.getvalue())
            self.assertNotIn("private-output",output.getvalue())
        for value in (19,41,float("inf")):
            with self.assertRaises(ValueError):diagnose(self.store,JOB_ID,self.output("invalid"),seconds=value)
        self.assertEqual(select_source_root(),Path(__file__).resolve().parents[1])

    def test_settings_whitelist_and_unit_export_reject_secret_bearing_content(self):
        values={**SETTINGS,"oauth_token":"unknown-private-value","mode":"private-mode"}
        safe=safe_settings(values,jobs._encode,("known-private",))
        self.assertNotIn("oauth_token",safe);self.assertNotIn("mode",safe)
        arguments=dict(symbol="XSP",spot=100,rows=self.loaded.quote_rows,valuation_time=self.valuation,
                       settings=values,cursor=self.cursor,max_attempts=2)
        self.assertIsNone(export_unit(arguments,JOB_ID,jobs._encode,()))
        arguments["settings"]=SETTINGS
        self.assertIsNone(export_unit(arguments,JOB_ID,jobs._encode,("XSP",)))


if __name__=="__main__":unittest.main()
