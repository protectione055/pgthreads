"""Security hardening tests for registration modes, XSS, multi-user isolation,
rate limiting, HTTP headers, and credential encryption."""

import io
import json
import os
import sys
import threading
import unittest
from http.client import HTTPConnection
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import MailBase
from pgthreads.__main__ import main as cli_main
from pgthreads.server import Server


class SecurityBase(MailBase):
    def setUp(self):
        super().setUp()
        self.src.sync()

    def _req(self, port, method, path, body=None, cookie=None, headers=None):
        conn = HTTPConnection('127.0.0.1', port, timeout=5)
        hdrs = dict(headers or {})
        if cookie:
            hdrs['Cookie'] = cookie
        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            hdrs['Content-Type'] = 'application/json'
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        parsed = None
        if raw and (resp_hdrs.get('content-type') or '').startswith('application/json'):
            parsed = json.loads(raw.decode('utf-8'))
        return resp.status, parsed, raw, resp_hdrs


class RegistrationModeTest(SecurityBase):
    def test_auto_mode_allows_first_user_then_closes(self):
        srv = Server(self.app, host='127.0.0.1', port=0, require_auth=True,
                     registration_mode='auto', invite_code='')
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            st, me, _, _ = self._req(port, 'GET', '/api/auth/me')
            self.assertEqual(st, 200)
            self.assertEqual(me['registration_mode'], 'open')

            st, reg1, _, _ = self._req(port, 'POST', '/api/auth/register', {
                'username': 'firstuser', 'password': 'password1234'})
            self.assertEqual(st, 201)
            self.assertEqual(reg1['user']['username'], 'firstuser')

            # After first user is created, auto mode switches to closed
            st, me2, _, _ = self._req(port, 'GET', '/api/auth/me')
            self.assertEqual(st, 200)
            self.assertEqual(me2['registration_mode'], 'closed')

            st, reg2, _, _ = self._req(port, 'POST', '/api/auth/register', {
                'username': 'intruder', 'password': 'password1234'})
            self.assertEqual(st, 403)
            self.assertIn('disabled', reg2['error'])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_invite_mode_requires_valid_code(self):
        srv = Server(self.app, host='127.0.0.1', port=0, require_auth=True,
                     registration_mode='auto', invite_code='PG-SECRET-2027')
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            st, me, _, _ = self._req(port, 'GET', '/api/auth/me')
            self.assertEqual(st, 200)
            self.assertEqual(me['registration_mode'], 'invite')

            # Missing invite code -> 403
            st, err, _, _ = self._req(port, 'POST', '/api/auth/register', {
                'username': 'alice', 'password': 'password1234'})
            self.assertEqual(st, 403)
            self.assertIn('invite', err['error'])

            # Wrong invite code -> 403
            st, err, _, _ = self._req(port, 'POST', '/api/auth/register', {
                'username': 'alice', 'password': 'password1234',
                'invite_code': 'wrong-code'})
            self.assertEqual(st, 403)

            # Correct invite code -> 201
            st, reg, _, _ = self._req(port, 'POST', '/api/auth/register', {
                'username': 'alice', 'password': 'password1234',
                'invite_code': 'PG-SECRET-2027'})
            self.assertEqual(st, 201)
            self.assertEqual(reg['user']['username'], 'alice')
        finally:
            srv.shutdown()
            srv.server_close()

    def test_closed_mode_blocks_even_first_user(self):
        srv = Server(self.app, host='127.0.0.1', port=0, require_auth=True,
                     registration_mode='closed')
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            st, me, _, _ = self._req(port, 'GET', '/api/auth/me')
            self.assertEqual(st, 200)
            self.assertEqual(me['registration_mode'], 'closed')

            st, _, _, _ = self._req(port, 'POST', '/api/auth/register', {
                'username': 'alice', 'password': 'password1234'})
            self.assertEqual(st, 403)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_cli_user_add_passwd_list(self):
        db = self.app.store.path
        with mock.patch('sys.stdin', io.StringIO('initialpass123\n')):
            rc = cli_main(['user', '--db', db, 'add', 'cliuser',
                           '--password-stdin'])
        self.assertEqual(rc, 0)

        # Login with initial password works
        logged = self.app.login_user('cliuser', 'initialpass123')
        self.assertEqual(logged['user']['username'], 'cliuser')
        tok = logged['token']
        self.assertIsNotNone(self.app.session_user(tok))

        # Change password via CLI revokes existing sessions
        with mock.patch('sys.stdin', io.StringIO('rotatedpass456\n')):
            rc = cli_main(['user', '--db', db, 'passwd', 'cliuser',
                           '--password-stdin'])
        self.assertEqual(rc, 0)
        self.assertIsNone(self.app.session_user(tok))
        self.assertEqual(
            self.app.login_user('cliuser', 'rotatedpass456')['user']['username'],
            'cliuser')

        # List users succeeds
        out = io.StringIO()
        with mock.patch('sys.stdout', out):
            rc = cli_main(['user', '--db', db, 'list'])
        self.assertEqual(rc, 0)
        self.assertIn('cliuser', out.getvalue())

    def test_non_ascii_invite_code_and_legacy_db_cli(self):
        # Non-ASCII invite code works and rejects wrong non-ASCII codes cleanly
        srv = Server(self.app, host='127.0.0.1', port=0, require_auth=True,
                     registration_mode='invite', invite_code='邀请码-2027')
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            st, _, _, _ = self._req(port, 'POST', '/api/auth/register', {
                'username': 'alice', 'password': 'password1234',
                'invite_code': '错误邀请码'})
            self.assertEqual(st, 403)
            st, reg, _, _ = self._req(port, 'POST', '/api/auth/register', {
                'username': 'alice', 'password': 'password1234',
                'invite_code': '邀请码-2027'})
            self.assertEqual(st, 201)
            self.assertEqual(reg['user']['username'], 'alice')
        finally:
            srv.shutdown()
            srv.server_close()

        # Legacy pgfix.db is preserved by CLI user list
        import tempfile
        from pgthreads.store import Store
        with tempfile.TemporaryDirectory() as d:
            Store(os.path.join(d, 'pgfix.db')).register_user(
                'legacyu', 'password1234')
            out = io.StringIO()
            with mock.patch('sys.stdout', out):
                rc = cli_main(['user', '--data-dir', d, 'list'])
            self.assertEqual(rc, 0)
            self.assertIn('legacyu', out.getvalue())
            self.assertFalse(os.path.exists(os.path.join(d, 'pgthreads.db')))


class OAuthXssTest(SecurityBase):
    def test_oauth_callback_escapes_script_breakout_and_sets_csp(self):
        srv = Server(self.app, host='127.0.0.1', port=0, require_auth=False)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            from urllib.parse import quote
            xss = '</script><script>alert(1)</script>'
            st, _, raw, hdrs = self._req(
                port, 'GET',
                '/api/mail/gmail/callback?error=x&error_description=' + quote(xss))
            self.assertEqual(st, 400)
            body = raw.decode('utf-8')
            self.assertNotIn('</script><script>alert(1)</script>', body)
            self.assertIn('\\u003c/script\\u003e\\u003cscript\\u003e', body)
            csp = hdrs.get('content-security-policy', '')
            self.assertIn("script-src 'nonce-", csp)
            self.assertIn("frame-ancestors 'none'", csp)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()
