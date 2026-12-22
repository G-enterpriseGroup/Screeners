"""Synthetic OAuth control regression; no broker credentials or live requests."""

import unittest

import streamlit as st
from streamlit.testing.v1 import AppTest


FIXTURE = """
import streamlit as st
from types import SimpleNamespace
from src.etrade_connection_ui_v2 import render_compact_etrade_connection

if not st.session_state.get('etrade_access_token'):
    st.session_state.setdefault('etrade_request', {
        'oauth_token': 'synthetic', 'oauth_token_secret': 'synthetic',
        'authorization_url': 'https://example.invalid/',
    })

def complete(*args):
    if args[4] != 'ABC123':
        raise ValueError('Invalid synthetic verifier')
    count = st.session_state.get('exchange_count', 0) + 1
    st.session_state['exchange_count'] = count
    return {'oauth_token': 'synthetic-access' if count == 1 else 'synthetic-access-' + str(count),
            'oauth_token_secret': 'synthetic-access-secret-' + str(count)}

def renew():
    st.session_state['renew_count'] = st.session_state.get('renew_count', 0) + 1

def clear(**kwargs):
    st.session_state['clear_count'] = st.session_state.get('clear_count', 0) + 1
    st.session_state.pop('etrade_access_token', None)

def begin(*args):
    st.session_state['begin_count'] = st.session_state.get('begin_count', 0) + 1
    return SimpleNamespace(oauth_token='synthetic', oauth_token_secret='synthetic', authorization_url='https://example.invalid/')

render_compact_etrade_connection(
    credentials_factory=lambda: ('synthetic', 'synthetic', 'sandbox'),
    live_client_factory=lambda: SimpleNamespace(renew=renew) if st.session_state.get('etrade_access_token') else None,
    session_timer=lambda connected: st.caption('CONNECTED' if connected else 'DISCONNECTED'),
    begin_authorization=begin,
    complete_authorization=complete,
    etrade_error_type=ValueError,
    touch_session=lambda: None,
    clear_runtime=clear,
    refresh_accounts=lambda client: [],
)
st.caption('SYNTHETIC EXCHANGES // ' + str(st.session_state.get('exchange_count', 0)))
"""


RECOVERY_FIXTURE = """
import streamlit as st
from types import SimpleNamespace
from src.etrade_connection_ui_v2 import render_compact_etrade_connection

if not st.session_state.get('auth_initialized'):
    st.session_state['auth_initialized'] = True
    st.session_state['etrade_request'] = {
        'oauth_token': 'used-request', 'oauth_token_secret': 'synthetic-secret',
        'authorization_url': 'https://example.invalid/used-request',
    }
    st.session_state['_raj_direct_etrade_auth_ready'] = True

def begin(*args):
    st.session_state['begin_count'] = st.session_state.get('begin_count', 0) + 1
    if st.session_state.get('fail_fresh_request'):
        raise ValueError('Synthetic request-token service failure')
    return SimpleNamespace(oauth_token='fresh-request', oauth_token_secret='fresh-secret',
                           authorization_url='https://example.invalid/fresh-request')

def complete(*args):
    attempts = list(st.session_state.get('exchange_attempts', []))
    attempts.append((args[2], args[4]))
    st.session_state['exchange_attempts'] = attempts
    if args[2] == 'used-request':
        raise ValueError('HTTP 401 oauth_problem=token_used')
    if args[4] != 'FRESH123':
        raise ValueError('Incorrect synthetic verifier')
    return {'oauth_token': 'synthetic-access', 'oauth_token_secret': 'synthetic-access-secret'}

def refresh_accounts(client):
    st.session_state['account_refreshes'] = st.session_state.get('account_refreshes', 0) + 1
    if st.session_state.get('fail_accounts'):
        raise ValueError('Synthetic account-read failure')
    return []

DIRECT_PATCH
render_compact_etrade_connection(
    credentials_factory=lambda: ('synthetic', 'synthetic', 'sandbox'),
    live_client_factory=lambda: SimpleNamespace() if st.session_state.get('etrade_access_token') else None,
    session_timer=lambda connected: None, begin_authorization=begin,
    complete_authorization=complete, etrade_error_type=ValueError,
    touch_session=lambda: None, clear_runtime=lambda **kwargs: None,
    refresh_accounts=refresh_accounts,
)
"""


class ETradeConnectionUiTest(unittest.TestCase):
    def _recovery_app(self, *, direct_patch=False, preprimer=False, fixture=RECOVERY_FIXTURE):
        if direct_patch:
            button, link = st.button, st.link_button
            sentinel = object()
            old_flag = getattr(st, '_raj_direct_etrade_connect_patch', sentinel)

            def restore():
                st.button, st.link_button = button, link
                if old_flag is sentinel:
                    if hasattr(st, '_raj_direct_etrade_connect_patch'):
                        del st._raj_direct_etrade_connect_patch
                else:
                    st._raj_direct_etrade_connect_patch = old_flag

            self.addCleanup(restore)
            if hasattr(st, '_raj_direct_etrade_connect_patch'):
                del st._raj_direct_etrade_connect_patch
        install = ('from src.session_persistence import _install_direct_connect_patch\n'
                   '_install_direct_connect_patch()') if direct_patch else ''
        if preprimer:
            install += '''
from unittest.mock import patch
from src.session_persistence import _prepare_direct_etrade_login
st.session_state['etrade_access_unlocked'] = True
with patch('src.session_persistence._etrade_secret', side_effect=lambda name, default='': 'sandbox' if name == 'environment' else 'synthetic'), patch('src.etrade_client.begin_authorization', side_effect=begin):
    _prepare_direct_etrade_login()
'''
        return AppTest.from_string(fixture.replace('DIRECT_PATCH', install)).run()

    def test_connected_session_can_reauthorize_without_discarding_old_pair_on_failure(self):
        old = {'oauth_token':'synthetic-old', 'oauth_token_secret':'synthetic-old-secret', 'issued_at':123.0}
        fixture = FIXTURE.replace("if not st.session_state.get('etrade_access_token'):",
            "st.session_state.setdefault('etrade_access_token', " + repr(old) + ")\n"
            "if not st.session_state.get('etrade_access_token'):", 1)
        fixture = fixture.replace('\nrender_compact_etrade_connection(', '\nDIRECT_PATCH\nrender_compact_etrade_connection(', 1)
        for direct in (False, True):
            with self.subTest(direct_patch=direct):
                app = self._recovery_app(direct_patch=direct,fixture=fixture)
                self.assertFalse(app.text_input)
                self.assertFalse(app.get('link_button'))
                app.button(key='etrade_connect').click().run()
                self.assertFalse(app.exception)
                self.assertEqual(app.session_state['begin_count'],1)
                self.assertEqual(app.session_state['etrade_access_token'],old)
                links = [item for item in app.get('link_button') if item.proto.label == 'OPEN E*TRADE AUTHORIZATION']
                self.assertEqual([item.proto.url for item in links],['https://example.invalid/'])
                self.assertEqual(app.text_input(key='etrade_verifier').value,'')
                app.text_input(key='etrade_verifier').set_value('wrong').run()
                app.button(key='etrade_verify').click().run()
                self.assertTrue(app.error)
                self.assertEqual(app.session_state['etrade_access_token'],old)
                self.assertEqual(app.session_state['begin_count'],1)
                app.text_input(key='etrade_verifier').set_value('ABC123').run()
                app.button(key='etrade_verify').click().run()
                self.assertFalse(app.exception)
                token = app.session_state['etrade_access_token']
                self.assertEqual((token['oauth_token'],token['oauth_token_secret']),
                                 ('synthetic-access','synthetic-access-secret-1'))
                self.assertGreater(token['issued_at'],old['issued_at'])
                self.assertNotIn('etrade_request',app.session_state)
                self.assertFalse(app.text_input)
                self.assertEqual(app.session_state.get('clear_count',0),0)

    def test_used_reauthorization_request_recovers_without_removing_existing_pair(self):
        old = {'oauth_token':'synthetic-old', 'oauth_token_secret':'synthetic-old-secret', 'issued_at':123.0}
        fixture = "import streamlit as st\nst.session_state.setdefault('etrade_access_token', " + repr(old) + ")\n" + RECOVERY_FIXTURE
        for direct in (False, True):
            with self.subTest(direct_patch=direct):
                app = self._recovery_app(direct_patch=direct,fixture=fixture)
                app.text_input(key='etrade_verifier').set_value('OLD123').run()
                app.button(key='etrade_verify').click().run()
                self.assertFalse(app.exception)
                self.assertEqual(app.session_state['etrade_access_token'],old)
                self.assertEqual(app.session_state['etrade_request']['oauth_token'],'fresh-request')
                self.assertEqual(app.session_state['begin_count'],1)
                self.assertEqual(app.session_state['exchange_attempts'],[('used-request','OLD123')])
                self.assertEqual(app.text_input(key='etrade_verifier').value,'')
                links = [item for item in app.get('link_button') if item.proto.label == 'OPEN E*TRADE AUTHORIZATION']
                self.assertEqual([item.proto.url for item in links],['https://example.invalid/fresh-request'])
                app.run()
                self.assertEqual(app.session_state['begin_count'],1)
                self.assertEqual(len(app.session_state['exchange_attempts']),1)
                app.text_input(key='etrade_verifier').set_value('FRESH123').run()
                app.button(key='etrade_verify').click().run()
                self.assertEqual(app.session_state['etrade_access_token']['oauth_token'],'synthetic-access')
                self.assertNotIn('etrade_request',app.session_state)

    def test_connection_strip_buttons(self):
        app = AppTest.from_string(FIXTURE).run()
        app.button(key="etrade_connect").click().run()
        self.assertEqual(app.session_state["begin_count"], 1)
        app.text_input(key="etrade_verifier").set_value("ABC123").run()
        app.button(key="etrade_verify").click().run()
        app.button(key="etrade_renew").click().run()
        self.assertEqual(app.session_state["renew_count"], 1)
        app.button(key="etrade_disconnect").click().run()
        self.assertEqual(app.session_state["clear_count"], 1)
        self.assertNotIn("etrade_access_token", app.session_state)
        app.button(key="etrade_lock_api").click().run()
        self.assertEqual(app.session_state["clear_count"], 2)
        self.assertFalse(app.exception)

    def test_paste_and_verify_share_the_compact_row(self):
        app = AppTest.from_string(FIXTURE).run()
        self.assertFalse(app.exception)
        self.assertTrue(app.button(key="etrade_verify").disabled)
        paste = [element.value for element in app.get("html") if 'id="etrade-oauth-paste"' in element.value]
        self.assertEqual(len(paste), 1)
        self.assertIn("navigator.clipboard.readText()", paste[0])

        app.text_input(key="etrade_verifier").set_value("wrong").run()
        app.button(key="etrade_verify").click().run()
        self.assertFalse(app.exception)
        self.assertTrue(app.error)
        self.assertNotIn("etrade_access_token", app.session_state)

        app.text_input(key="etrade_verifier").set_value("ABC123").run()
        app.button(key="etrade_verify").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state["etrade_access_token"]["oauth_token"], "synthetic-access")
        self.assertNotIn("etrade_request", app.session_state)

    def test_consumed_request_is_replaced_once_and_new_code_completes_without_replay(self):
        app = self._recovery_app()
        app.text_input(key='etrade_verifier').set_value('OLD123').run()
        app.button(key='etrade_verify').click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state['exchange_attempts'], [('used-request', 'OLD123')])
        self.assertEqual(app.session_state['begin_count'], 1)
        self.assertEqual(app.session_state['etrade_request']['oauth_token'], 'fresh-request')
        self.assertTrue(app.session_state['_raj_direct_etrade_auth_ready'])
        self.assertEqual(app.text_input(key='etrade_verifier').value, '')
        self.assertTrue(app.button(key='etrade_verify').disabled)
        self.assertTrue(any('already used' in warning.value for warning in app.warning))
        app.run()
        self.assertEqual(app.session_state['begin_count'], 1)
        self.assertEqual(len(app.session_state['exchange_attempts']), 1)
        app.text_input(key='etrade_verifier').set_value('wrong').run()
        app.button(key='etrade_verify').click().run()
        self.assertTrue(app.error)
        self.assertEqual(app.session_state['begin_count'], 1)
        self.assertEqual(app.session_state['etrade_request']['oauth_token'], 'fresh-request')
        self.assertEqual(app.text_input(key='etrade_verifier').value, 'wrong')
        app.text_input(key='etrade_verifier').set_value('FRESH123').run()
        app.button(key='etrade_verify').click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state['etrade_access_token']['oauth_token'], 'synthetic-access')
        self.assertEqual(app.session_state['account_refreshes'], 1)
        self.assertNotIn('etrade_request', app.session_state)
        self.assertNotIn('_etrade_auth_recovery_notice', app.session_state)
        self.assertEqual(app.session_state['exchange_attempts'], [
            ('used-request', 'OLD123'), ('fresh-request', 'wrong'), ('fresh-request', 'FRESH123'),
        ])

    def test_fresh_request_failure_discards_used_request_and_connect_can_retry(self):
        app = self._recovery_app()
        app.session_state['fail_fresh_request'] = True
        app.text_input(key='etrade_verifier').set_value('OLD123').run()
        app.button(key='etrade_verify').click().run()
        self.assertFalse(app.exception)
        self.assertNotIn('etrade_request', app.session_state)
        self.assertNotIn('_raj_direct_etrade_auth_ready', app.session_state)
        self.assertNotIn('etrade_verifier', app.session_state)
        self.assertEqual(app.session_state['begin_count'], 1)
        self.assertTrue(any('could not be created' in warning.value for warning in app.warning))
        app.session_state['fail_fresh_request'] = False
        app.button(key='etrade_connect').click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state['begin_count'], 2)
        self.assertEqual(app.session_state['etrade_request']['oauth_token'], 'fresh-request')
        self.assertEqual(app.text_input(key='etrade_verifier').value, '')
        self.assertNotIn('_etrade_auth_recovery_notice', app.session_state)
        self.assertFalse(any('could not be created' in warning.value for warning in app.warning))
        app.text_input(key='etrade_verifier').set_value('FRESH123').run()
        app.button(key='etrade_verify').click().run()
        self.assertEqual(len(app.session_state['exchange_attempts']), 2)
        self.assertEqual(app.session_state['etrade_access_token']['oauth_token'], 'synthetic-access')

    def test_real_direct_connect_wrapper_points_to_fresh_request_and_is_restored(self):
        app = self._recovery_app(direct_patch=True)
        self.assertEqual(app.get('link_button')[0].proto.url, 'https://example.invalid/used-request')
        app.text_input(key='etrade_verifier').set_value('OLD123').run()
        app.button(key='etrade_verify').click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.get('link_button')[0].proto.url, 'https://example.invalid/fresh-request')
        self.assertEqual(app.session_state['begin_count'], 1)
        self.assertEqual(len(app.session_state['exchange_attempts']), 1)

    def test_real_preprimer_after_failure_retries_request_without_replaying_verifier(self):
        app = self._recovery_app(direct_patch=True, preprimer=True)
        app.session_state['fail_fresh_request'] = True
        app.text_input(key='etrade_verifier').set_value('OLD123').run()
        app.button(key='etrade_verify').click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state['begin_count'], 2)
        self.assertEqual(app.session_state['exchange_attempts'], [('used-request', 'OLD123')])
        self.assertNotIn('etrade_request', app.session_state)
        self.assertNotIn('etrade_verifier', app.session_state)
        app.session_state['fail_fresh_request'] = False
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state['begin_count'], 3)
        self.assertEqual(app.session_state['etrade_request']['oauth_token'], 'fresh-request')
        self.assertEqual(app.get('link_button')[0].proto.url, 'https://example.invalid/fresh-request')
        self.assertEqual(app.text_input(key='etrade_verifier').value, '')
        self.assertTrue(app.button(key='etrade_verify').disabled)
        self.assertFalse(any('could not be created' in warning.value for warning in app.warning))
        self.assertEqual(len(app.session_state['exchange_attempts']), 1)
        app.run()
        self.assertEqual(app.session_state['begin_count'], 3)
        self.assertEqual(len(app.session_state['exchange_attempts']), 1)

    def test_account_read_failure_keeps_successful_token_and_never_reexchanges(self):
        app = self._recovery_app()
        app.text_input(key='etrade_verifier').set_value('OLD123').run()
        app.button(key='etrade_verify').click().run()
        app.session_state['fail_accounts'] = True
        app.text_input(key='etrade_verifier').set_value('FRESH123').run()
        app.button(key='etrade_verify').click().run()
        self.assertFalse(app.exception)
        self.assertTrue(app.error)
        self.assertEqual(app.session_state['etrade_access_token']['oauth_token'], 'synthetic-access')
        self.assertNotIn('etrade_request', app.session_state)
        self.assertEqual(app.session_state['begin_count'], 1)
        self.assertEqual(len(app.session_state['exchange_attempts']), 2)
        app.run()
        self.assertEqual(len(app.session_state['exchange_attempts']), 2)

    def test_token_used_text_after_successful_exchange_does_not_restart_authorization(self):
        fixture = RECOVERY_FIXTURE.replace('Synthetic account-read failure','HTTP 401 oauth_problem=token_used')
        app = self._recovery_app(fixture=fixture)
        app.text_input(key='etrade_verifier').set_value('OLD123').run()
        app.button(key='etrade_verify').click().run()
        app.session_state['fail_accounts'] = True
        app.text_input(key='etrade_verifier').set_value('FRESH123').run()
        app.button(key='etrade_verify').click().run()
        self.assertFalse(app.exception)
        self.assertTrue(app.error)
        self.assertEqual(app.session_state['etrade_access_token']['oauth_token'],'synthetic-access')
        self.assertNotIn('etrade_request',app.session_state)
        self.assertEqual(app.session_state['begin_count'],1)
        self.assertEqual(len(app.session_state['exchange_attempts']),2)


if __name__ == "__main__":
    unittest.main()
