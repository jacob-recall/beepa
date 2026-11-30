#!/usr/bin/env python3
"""Synthetic Google pairing regressions: no live cookies, bridge or messages."""
import importlib.util
import io
import json
from email.message import Message
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'gmessages-connect'))
import connect
import connect_server as server


class PairingTests(unittest.TestCase):
    def setUp(self):
        server._login_id = server._login_step = None
        self.handler = object.__new__(server._make_handler())
        self.replies = []
        self.handler._json = lambda code, obj, **kw: self.replies.append((code, obj))
        self.secret = patch.object(connect, 'shared_secret', return_value='synthetic-secret')
        self.secret.start()
        self.addCleanup(self.secret.stop)

    def transport(self, body, status=200, returncode=0):
        return patch.object(connect.subprocess, 'run', return_value=SimpleNamespace(
            returncode=returncode, stdout=(json.dumps(body)+'\n'+str(status)).encode(), stderr=b'secret stderr'))

    def test_transport_keeps_secrets_off_argv_and_handles_spaced_json(self):
        with self.transport({'type': 'complete'}) as run:
            self.assertEqual(connect.api('/test', 'secret', body={'SID': 'private'}), {'type': 'complete'})
        argv = run.call_args.args[0]
        self.assertNotIn('secret', str(argv))
        self.assertNotIn('private', str(argv))
        self.assertNotIn('sh', argv)
        self.assertIn(b'private', run.call_args.kwargs['input'])

    def test_http_500_is_failure_not_timeout_and_does_not_leak_body(self):
        with self.transport({'error': 'secret session details and pairing: 3/32', 'errcode': 'M_UNKNOWN'}, 500):
            with self.assertRaises(connect.BridgeError) as caught:
                connect.api('/test', 'secret')
        self.assertEqual(caught.exception.code, 'bridge_failed')
        self.assertNotIn('secret', str(caught.exception))

    def test_only_explicit_timeout_is_timeout(self):
        for rc, code in [(28, 'timeout'), (7, 'transport_failed')]:
            with self.transport({}, returncode=rc):
                with self.assertRaises(connect.BridgeError) as caught:
                    connect.api('/test', 'secret')
            self.assertEqual(caught.exception.code, code)
        with self.transport({'errcode': 'FI.MAU.GMESSAGES.PAIR_INCORRECT_EMOJI'}, 400):
            with self.assertRaises(connect.BridgeError) as caught:
                connect.api('/test', 'secret')
        self.assertEqual(caught.exception.code, 'wrong_emoji')

    def test_empty_or_malformed_success_fails(self):
        for body in [b'', b'\n200', b'not-json\n200', b'[]\n200']:
            with patch.object(connect.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=body)):
                with self.assertRaises(connect.BridgeError):
                    connect.api('/test', 'secret')

    def test_override_uses_only_server_owned_login_and_url_encodes_it(self):
        with patch.object(connect, 'api', side_effect=[{'login_ids': ['a@b/123']}, {'type': 'cookies'}]) as api:
            connect.begin_login('secret')
            self.assertEqual(api.call_args.kwargs['login_id'], 'a@b/123')
        with self.transport({}) as run:
            connect.api('/login/start/google', 'secret', login_id='a@b/123&other=x')
        self.assertIn('&login_id=a%40b%2F123%26other%3Dx', run.call_args.args[0][-1])

    def test_page_response_is_identified_without_echoing_contents(self):
        with self.assertRaises(connect.SessionInputError) as caught:
            connect.parse_session('["20261124", "PRIVATE RESPONSE"]')
        self.assertIn("page response", str(caught.exception))
        self.assertNotIn("PRIVATE RESPONSE", str(caught.exception))

    def test_login_ids_reject_non_strings_and_unbounded_values(self):
        for value in (None, 123, {}, [], "../bad", "x" * 129):
            self.assertFalse(connect.valid_login_id(value))

    def test_multiple_accounts_are_not_guessed(self):
        with patch.object(connect, 'api', return_value={'login_ids': ['a', 'b']}) as api:
            with self.assertRaises(connect.BridgeError): connect.begin_login('secret')
            self.assertEqual(api.call_count, 1)

    def test_start_reuses_session_without_cookie_access(self):
        step = {'login_id': 'safe_id', 'type': 'display_and_wait', 'step_id': 'fi.mau.gmessages.emoji',
                'display_and_wait': {'data': '🧢'}, 'private': 'never-return'}
        with patch.object(connect, 'begin_login', return_value=step): self.handler._start()
        self.assertEqual(self.replies, [(200, {'status': 'waiting', 'emoji': '🧢'})])
        self.assertEqual(server._login_id, 'safe_id')

    def test_session_required_and_submission(self):
        with patch.object(connect, 'begin_login', return_value={'login_id': 'safe', 'type': 'cookies', 'step_id': connect.STEP_ID}):
            self.handler._start()
        self.assertEqual(self.replies[-1], (200, {'status': 'session_required'}))
        complete = {'login_id': 'safe', 'type': 'complete', 'complete': {'user_login_id': 'account/phone'}}
        with patch.object(connect, 'api', return_value=complete) as api:
            self.handler._session({'SID': 'synthetic'})
            self.assertEqual(api.call_args.kwargs['body'], {'SID': 'synthetic'})
        self.assertEqual(self.replies[-1], (200, {'status': 'complete', 'account': 'account'}))
        self.assertIsNone(server._login_id)

    def test_invalid_step_does_not_leave_a_stale_login(self):
        for step in [{'login_id': '../bad', 'type': 'cookies', 'step_id': connect.STEP_ID},
                     {'login_id': 'safe', 'type': 'display_and_wait', 'step_id': 'unexpected'}]:
            with patch.object(connect, 'begin_login', return_value=step): self.handler._start()
            self.assertEqual(self.replies[-1][0], 502)
            self.assertIsNone(server._login_id)

    def test_failed_restart_clears_previous_session(self):
        server._login_id, server._login_step = 'old', 'cookies'
        with patch.object(connect, 'api', return_value={}), patch.object(connect, 'begin_login', side_effect=connect.BridgeError()):
            self.handler._start()
        self.assertIsNone(server._login_id)
        with patch.object(connect, 'api') as api:
            self.handler._session({'SID': 'synthetic'})
            api.assert_not_called()
        self.assertEqual(self.replies[-1][0], 409)

    def test_wait_failure_is_terminal_and_safe(self):
        server._login_id, server._login_step = 'safe', 'display_and_wait'
        with patch.object(connect, 'api', side_effect=connect.BridgeError('wrong_emoji')):
            self.handler._wait()
        self.assertEqual(self.replies[-1][1]['status'], 'failed')
        self.assertIsNone(server._login_id)
        self.handler._wait()
        self.assertEqual(self.replies[-1][0], 409)

    def test_origin_and_headers_gate_session_before_read_or_bridge(self):
        for origin, marker, ctype in [(None, '1', 'application/json'), ('https://evil.test', '1', 'application/json'),
                                      ('http://localhost:8011', None, 'application/json'),
                                      ('http://localhost:8011', '1', 'text/plain')]:
            h = self.handler
            h.path = '/connect/gmessages/session'; h.command = 'POST'; h.headers = Message()
            if origin: h.headers['Origin'] = origin
            if marker: h.headers['X-Beepa-Connect'] = marker
            h.headers['Content-Type'] = ctype
            h._bounded_body = Mock(side_effect=AssertionError('unauthorized body read'))
            with patch.object(connect, 'api') as api:
                h.do_POST(); api.assert_not_called()
            self.assertIn(self.replies[-1][0], (403, 415))

    def test_status_is_read_only_and_redacts_provider_details(self):
        h = self.handler
        h.path = '/connect/gmessages/status'; h.command = 'POST'; h.headers = Message()
        h.headers['Origin'] = 'http://127.0.0.1:8011'
        h.headers['Content-Type'] = 'application/json'; h.headers['X-Beepa-Connect'] = '1'
        h._discard_body = lambda: True
        server._login_id, server._login_step = 'pending', 'cookies'
        with patch.object(connect, 'api', return_value={'logins': [{
            'id': 'fixture@example.test/phone-id', 'state': {'state_event': 'CONNECTED', 'secret': 'PRIVATE'},
            'metadata': {'cookies': 'PRIVATE'}}]}) as api:
            h.do_POST()
            self.assertEqual(api.call_args.args[0], '/whoami')
            self.assertEqual(api.call_args.kwargs['method'], 'GET')
        self.assertEqual(self.replies[-1], (200, {'logins': [{'name': 'fixture@example.test', 'state': 'CONNECTED'}]}))
        self.assertEqual(server._login_id, 'pending')
        self.assertNotIn('PRIVATE', json.dumps(self.replies))

    def test_session_parsing_is_data_only_and_drops_unneeded_values(self):
        jar = {key: 'synthetic' for key in connect.REQUIRED_COOKIES}
        jar['unrelated'] = 'discard'
        self.assertNotIn('unrelated', connect.parse_session(json.dumps(jar)))
        header = '; '.join(k+'='+v for k, v in jar.items())
        for option in ['-b', '-H']:
            text = "curl 'https://messages.google.com/web/config' " + option + " '" + ('Cookie: ' if option == '-H' else '') + header + "'"
            with patch.object(connect.subprocess, 'run', side_effect=AssertionError('execution')):
                self.assertEqual(connect.parse_session(text)['SID'], 'synthetic')
        with self.assertRaises(ValueError): connect.parse_session('curl https://evil.test -b "SID=secret"')
        with self.assertRaises(ValueError): connect.parse_session('{"SID": "incomplete"}')
        with self.assertRaises(ValueError): connect.parse_session(json.dumps(dict(jar, SID='has\nnewline')))


if __name__ == '__main__': unittest.main()
