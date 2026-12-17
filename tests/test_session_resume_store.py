"""Encrypted authorization recovery: synthetic credentials and in-memory HTTP only."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import requests

from src import session_persistence as persistence
from src import session_resume_store as resume
from src.pop_lab_background import BackgroundError
from tests.test_pop_lab_background import fixture


ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 16, 15, tzinfo=timezone.utc).timestamp()
POLICY = {"inactivity_seconds": 7200, "timezone": ET}


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.store, self.http = fixture()
        self.clock = [NOW]
        self.token = {"oauth_token": "synthetic-access-private", "oauth_token_secret": "synthetic-secret-private",
                      "issued_at": NOW - 600}
        self.verify, self.revoke = Mock(return_value=True), Mock(return_value=True)
        self.resume = self.new_resume()

    def new_resume(self, **kwargs):
        return resume.SessionResumeStore(self.store, kwargs.pop("vault", "terminal-private"),
            kwargs.pop("consumer", "consumer-private"), "consumer-secret-private", kwargs.pop("environment", "live"),
            clock=lambda: self.clock[0], verify=kwargs.pop("verify", self.verify),
            revoke=kwargs.pop("revoke", self.revoke), **kwargs)

    def save(self, token=None, activity=None, target=None):
        return (target or self.resume).save(token or self.token, NOW - 10 if activity is None else activity, **POLICY)

    def puts(self):
        return sum(call[0] == "PUT" for call in self.http.calls)

    def test_lost_process_restores_only_original_authorization_and_activity(self):
        original = {**self.token, "accounts": [{"accountId": "must-not-persist"}], "verifier": "must-not-persist"}
        self.assertTrue(self.save(original))
        recovered = self.new_resume().restore(**POLICY)
        self.assertEqual(recovered, {"token": self.token, "last_activity_at": NOW-10, "accounts": []})
        self.verify.assert_called_once_with(self.token)
        document = self.store.load_document(self.resume.path)
        self.assertEqual(set(document), {"schema", "purpose", "scope", "state", "session_id", "token", "last_activity_at"})
        self.assertEqual(set(document["token"]), {"oauth_token", "oauth_token_secret", "issued_at"})
        wire = json.dumps(self.http.files)
        for secret in (*self.token.values(), "terminal-private", "consumer-secret-private", "must-not-persist"):
            self.assertNotIn(str(secret), wire)

    def test_unsaved_authorization_cannot_be_recovered(self):
        self.assertIsNone(self.new_resume().restore(**POLICY))
        self.verify.assert_not_called()

    def test_owner_consumer_and_environment_are_separate(self):
        self.assertTrue(self.save())
        for kwargs in ({"vault": "other-terminal"}, {"consumer": "other-consumer"}, {"environment": "sandbox"}):
            other = self.new_resume(**kwargs)
            self.assertNotEqual(other.path, self.resume.path)
            self.assertIsNone(other.restore(**POLICY))
        self.assertNotIn("terminal-private", self.resume.path)

    def test_default_or_invalid_scope_is_rejected(self):
        for kwargs in ({"vault": "default"}, {"vault": ""}, {"consumer": ""}, {"environment": "unknown"}):
            with self.assertRaises(resume.SessionResumeError):
                self.new_resume(**kwargs)
        self.assertEqual(self.http.calls, [])

    def test_ciphertext_copy_wrong_path_and_tamper_fail_closed(self):
        self.assertTrue(self.save())
        other = self.new_resume(vault="other")
        self.http.files[other.path] = deepcopy(self.http.files[self.resume.path])
        self.assertIsNone(other.restore(**POLICY))
        self.http.files[self.resume.path]["content"] = "invalid-ciphertext"
        self.assertIsNone(self.new_resume().restore(**POLICY))
        self.verify.assert_not_called()

    def test_malformed_and_future_records_fail_closed(self):
        self.assertTrue(self.save())
        valid = self.store.load_document(self.resume.path)
        for changes in ({"purpose": "other"}, {"scope": "other"}, {"session_id": "other"},
                        {"last_activity_at": NOW+1}, {"last_activity_at": float("nan")},
                        {"state": "revoked", "revoked_at": NOW+1}):
            with self.subTest(changes=changes):
                malformed = {**valid, **changes}
                # Nonfinite values cannot even be serialized by the shared store.
                if changes.get("last_activity_at") != changes.get("last_activity_at"):
                    with self.assertRaises(ValueError):
                        self.store.save_document(self.resume.path, malformed)
                    continue
                self.store.save_document(self.resume.path, malformed)
                self.assertIsNone(self.new_resume().restore(**POLICY))
        self.verify.assert_not_called()

    def test_inactivity_boundary_preserves_original_timer(self):
        self.assertTrue(self.save())
        self.clock[0] = NOW-10+7200
        self.assertIsNone(self.new_resume().restore(**POLICY))
        self.verify.assert_not_called()

    def test_midnight_hard_expiry_and_dst_use_issued_day(self):
        for day, hours in (((2026, 3, 8), 22.5), ((2026, 11, 1), 24.5)):
            issued = datetime(*day, 0, 30, tzinfo=ET).timestamp()
            token = {**self.token, "issued_at": issued}
            end, hard = persistence._expiry_times(token, issued, 172800, ET)
            self.assertEqual(end, hard)
            self.assertEqual((hard-issued)/3600, hours)
            self.clock[0] = issued
            local = self.new_resume(vault=str(day))
            self.assertTrue(local.save(token, issued, inactivity_seconds=172800, timezone=ET))
            self.clock[0] = hard
            self.assertIsNone(local.restore(inactivity_seconds=172800, timezone=ET))

    def test_verification_cannot_extend_activity_or_cross_expiry(self):
        self.assertTrue(self.save())
        self.clock[0] = NOW-10+7199
        def expire_during_read(token):
            self.clock[0] += 2
            return True
        self.assertIsNone(self.new_resume(verify=expire_during_read).restore(**POLICY))
        self.assertEqual(self.store.load_document(self.resume.path)["last_activity_at"], NOW-10)

    def test_disconnect_during_verification_cannot_resurrect_authorization(self):
        self.assertTrue(self.save())
        def disconnect_during_read(token):
            self.new_resume().clear(token)
            return True
        self.assertIsNone(self.new_resume(verify=disconnect_during_read).restore(**POLICY))
        self.assertEqual(self.store.load_document(self.resume.path)["state"], "revoked")

    def test_new_authorization_during_verification_cannot_restore_old_token(self):
        self.assertTrue(self.save())
        newer = {**self.token, "oauth_token": "newer-during-restore", "issued_at": NOW}
        def replace_during_read(token):
            self.assertTrue(self.save(newer, NOW, target=self.new_resume()))
            return True
        self.assertIsNone(self.new_resume(verify=replace_during_read).restore(**POLICY))
        self.assertEqual(self.store.load_document(self.resume.path)["token"], newer)

    def test_changed_activity_is_checkpointed_at_most_every_five_minutes(self):
        self.assertTrue(self.save())
        count = len(self.http.calls)
        for seconds in (1, 30, 150, 299):
            self.clock[0] = NOW+seconds
            self.assertTrue(self.save(activity=self.clock[0]))
        self.assertEqual(len(self.http.calls), count)
        self.clock[0] = NOW+300
        self.assertTrue(self.save(activity=self.clock[0]))
        self.assertEqual(self.puts(), 2)
        self.clock[0] += 500
        count = len(self.http.calls)
        self.assertTrue(self.save(activity=NOW+300))
        self.assertEqual(len(self.http.calls), count)

    def test_new_authorization_is_saved_immediately_and_older_cannot_replace(self):
        self.assertTrue(self.save())
        self.clock[0] += 1
        newer = {**self.token, "oauth_token": "new-synthetic", "issued_at": self.clock[0]}
        self.assertTrue(self.save(newer, self.clock[0]))
        self.assertEqual(self.puts(), 2)
        self.assertFalse(self.save(target=self.new_resume()))
        self.assertEqual(self.new_resume().restore(**POLICY)["token"], newer)

    def test_save_and_missing_restore_errors_back_off(self):
        with patch.object(self.store, "_update_document", side_effect=BackgroundError("synthetic")) as write:
            self.assertFalse(self.save())
            self.assertFalse(self.save(activity=NOW))
            self.assertEqual(write.call_count, 1)
            self.clock[0] += 30
            self.assertFalse(self.save(activity=self.clock[0]))
            self.assertEqual(write.call_count, 2)
        missing = self.new_resume(vault="missing")
        self.assertIsNone(missing.restore(**POLICY))
        calls = len(self.http.calls)
        self.assertIsNone(missing.restore(**POLICY))
        self.assertEqual(len(self.http.calls), calls)

    def test_invalid_token_and_future_activity_never_write(self):
        for token, activity in (({**self.token, "issued_at": None}, NOW),
                ({**self.token, "issued_at": float("inf")}, NOW),
                ({**self.token, "oauth_token_secret": ""}, NOW),
                (self.token, NOW+1), (self.token, NOW-601), (self.token, float("nan"))):
            self.assertFalse(self.resume.save(token, activity, **POLICY))
        self.assertEqual(self.http.calls, [])

    def test_tombstone_fences_old_writer_across_processes(self):
        self.assertTrue(self.save())
        old_writer = self.new_resume()
        self.assertTrue(self.resume.clear(self.token))
        document = self.store.load_document(self.resume.path)
        self.assertEqual(document["state"], "revoked")
        self.assertNotIn("token", document)
        self.assertFalse(self.save(target=old_writer))
        self.assertIsNone(self.new_resume().restore(**POLICY))
        self.clock[0] += 1
        newer = {**self.token, "oauth_token": "new-after-disconnect", "issued_at": self.clock[0]}
        self.assertTrue(self.save(newer, self.clock[0], target=self.new_resume()))
        self.revoke.assert_not_called()

    def test_cas_reread_sees_tombstone_and_rejects_stale_save(self):
        self.assertTrue(self.save())
        write = self.store._write
        raced = [False]
        def revoke_between_read_and_write(path, data, sha=None):
            if not raced[0]:
                raced[0] = True
                self.new_resume().clear(self.token)
            return write(path, data, sha)
        self.clock[0] += 301
        with patch.object(self.store, "_write", side_effect=revoke_between_read_and_write):
            self.assertFalse(self.save(activity=self.clock[0], target=self.new_resume()))
        self.assertEqual(self.store.load_document(self.resume.path)["state"], "revoked")

    def test_failed_tombstone_uses_confirmed_current_token_revoke(self):
        self.assertTrue(self.save())
        revoked = set()
        target = self.new_resume(revoke=lambda token: not revoked.add(token["oauth_token"]))
        with patch.object(self.store, "_update_document", side_effect=BackgroundError("synthetic")):
            self.assertTrue(target.clear(self.token))
        stale = self.new_resume(verify=lambda token: token["oauth_token"] not in revoked)
        self.assertIsNone(stale.restore(**POLICY))
        self.assertEqual(self.store.load_document(self.resume.path)["state"], "active")

    def test_unconfirmed_disconnect_does_not_forget_memory(self):
        self.assertTrue(self.save())
        target = self.new_resume(revoke=Mock(return_value=False))
        state = {"etrade_access_token": self.token, "_etrade_resume_saved": True}
        vault = {"owner": {"token": self.token, "durable": True}}
        with patch.object(self.store, "_update_document", side_effect=BackgroundError("do-not-print-token")), \
             patch.object(persistence, "_resume_store", return_value=target), \
             patch.object(persistence, "_etrade_session_vault", return_value=vault), \
             patch.object(persistence.st, "session_state", state):
            with self.assertRaisesRegex(resume.SessionResumeError, "authorization was not forgotten") as error:
                persistence.clear_etrade_session("owner")
        self.assertNotIn("do-not-print-token", str(error.exception))
        self.assertIn("owner", vault)
        self.assertTrue(state["_etrade_resume_saved"])
        self.assertEqual(state["etrade_access_token"], self.token)

    def test_configuration_error_revoke_occurs_once_before_memory_clear(self):
        state = {"etrade_access_token": self.token, "_etrade_resume_saved": True}
        vault = {"owner": {"token": self.token, "durable": True}}
        with patch.object(persistence, "_resume_store", side_effect=ValueError("invalid config")), \
             patch.object(persistence, "_revoke_current", return_value=True) as revoke, \
             patch.object(persistence, "_etrade_session_vault", return_value=vault), \
             patch.object(persistence.st, "session_state", state):
            persistence.clear_etrade_session("owner")
        revoke.assert_called_once_with(self.token)
        self.assertNotIn("owner", vault)
        self.assertNotIn("_etrade_resume_saved", state)

    def test_save_hook_and_process_loss_restore_after_unlock(self):
        state, vault = {"etrade_access_unlocked": True}, {}
        with patch.object(persistence, "_resume_store", return_value=self.resume), \
             patch.object(persistence, "_etrade_session_vault", return_value=vault), \
             patch.object(persistence.st, "session_state", state), patch.object(persistence.time, "time", return_value=NOW):
            self.assertTrue(persistence.save_etrade_session("owner", token=self.token, last_activity_at=NOW-10,
                accounts=[{"accountId": "local-only"}], **POLICY))
            self.assertTrue(state["_etrade_resume_saved"])
            vault.clear()
            restored = persistence.restore_etrade_session("owner", **POLICY)
            self.assertEqual(restored["token"], self.token)
            self.assertEqual(restored["last_activity_at"], NOW-10)
            self.assertEqual(restored["accounts"], [])
            self.assertEqual(restored["expires_at"], NOW-10+7200)

    def test_locked_restore_performs_no_remote_read_or_authorization_request(self):
        with patch.object(persistence.st, "session_state", {}), \
             patch.object(persistence, "_resume_store") as configured, \
             patch.object(persistence, "_prepare_direct_etrade_login") as prepare:
            self.assertIsNone(persistence.restore_etrade_session("owner", **POLICY))
        configured.assert_not_called()
        prepare.assert_not_called()

    def test_authoritative_tombstone_overrides_old_memory(self):
        self.assertTrue(self.save())
        self.resume.clear(self.token)
        target = self.new_resume()
        vault = {"owner": {"token": self.token, "last_activity_at": NOW-10}}
        with patch.object(persistence.st, "session_state", {"etrade_access_unlocked": True}), \
             patch.object(persistence, "_resume_store", return_value=target), \
             patch.object(persistence, "_etrade_session_vault", return_value=vault), \
             patch.object(persistence, "_prepare_direct_etrade_login") as prepare:
            self.assertIsNone(persistence.restore_etrade_session("owner", **POLICY))
        self.assertNotIn("owner", vault)
        prepare.assert_called_once()

    def test_missing_config_preserves_existing_memory_only_flow(self):
        vault, state = {}, {"etrade_access_unlocked": True}
        with patch.object(persistence.st, "session_state", state), \
             patch.object(persistence, "_resume_store", return_value=None), \
             patch.object(persistence, "_etrade_session_vault", return_value=vault), \
             patch.object(persistence.time, "time", return_value=NOW):
            self.assertTrue(persistence.save_etrade_session("owner", token=self.token, last_activity_at=NOW-10,
                accounts=[{"accountId": "memory-only"}], **POLICY))
            self.assertEqual(persistence.restore_etrade_session("owner", **POLICY)["accounts"], [{"accountId": "memory-only"}])
            persistence.clear_etrade_session("owner")
        self.assertEqual(vault, {})
        self.assertEqual(self.http.calls, [])

    def test_configured_store_reuses_throttle_and_uses_only_dedicated_config(self):
        with patch.object(resume.BackgroundConfig, "from_runtime", return_value=None):
            self.assertIsNone(resume.configured_store("owner", "consumer", "secret"))
        with patch.object(resume.BackgroundConfig, "from_runtime", return_value=self.store.config):
            first = resume.configured_store("synthetic-test-owner", "consumer", "secret")
            self.assertIs(first, resume.configured_store("synthetic-test-owner", "consumer", "secret"))
            self.assertIsNot(first, resume.configured_store("synthetic-test-owner", "consumer", "secret", "sandbox"))
            with self.assertRaises(resume.SessionResumeError):
                resume.configured_store("default", "consumer", "secret")

    def test_broker_check_is_uncached_read_only_and_revoke_is_official_get(self):
        response = Mock(status_code=200, text="Revoked Access Token")
        response.json.return_value = {"QuoteResponse": {"QuoteData": [{"Product": {"symbol": "SPY"}, "quoteStatus": "REALTIME"}]}}
        client = Mock(base="https://api.etrade.com")
        client.session.get.return_value = response
        with patch("src.etrade_client.ETradeClient", return_value=client):
            self.assertTrue(resume.broker_authorization_check(self.token, "consumer", "secret", "live"))
            first = client.session.get.call_args
            self.assertEqual(first.args, ("https://api.etrade.com/v1/market/quote/SPY",))
            self.assertEqual(first.kwargs["params"], {"detailFlag": "ALL"})
            self.assertEqual(first.kwargs["timeout"], (3, 6))
            self.assertIs(first.kwargs["allow_redirects"], False)
            self.assertTrue(resume.broker_authorization_check(self.token, "consumer", "secret", "live", revoke=True))
            self.assertEqual(client.session.get.call_args.args, ("https://api.etrade.com/oauth/revoke_access_token",))
            self.assertEqual(client.session.get.call_args.kwargs["params"], {})
            response.text = "unconfirmed"
            self.assertFalse(resume.broker_authorization_check(self.token, "consumer", "secret", "live", revoke=True))
            response.status_code = 401
            self.assertFalse(resume.broker_authorization_check(self.token, "consumer", "secret", "live"))
            response.status_code = 200
            response.json.return_value = {"QuoteResponse": {"QuoteData": {"Product": {"symbol": "SPY"}, "quoteStatus": "INVALID"}}}
            self.assertFalse(resume.broker_authorization_check(self.token, "consumer", "secret", "live"))
            client.session.get.side_effect = requests.Timeout("must-not-expose-credential")
            self.assertFalse(resume.broker_authorization_check(self.token, "consumer", "secret", "live"))
        self.assertEqual(client.session.close.call_count, 6)

    def test_auth_github_transport_enforces_short_timeouts(self):
        with patch.object(requests.Session, "request", return_value=Mock()) as request:
            resume._AuthHttp().request("GET", "https://example.invalid", timeout=(5,45), allow_redirects=False)
        self.assertEqual(request.call_args.kwargs["timeout"], (3,6))


if __name__ == "__main__":
    unittest.main()
