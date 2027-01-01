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


class MultiUserIsolationTest(SecurityBase):
    def test_outlook_tokens_and_state_isolated_per_user(self):
        from pgthreads.outlook import OutlookClient
        from pgthreads.patch import Error

        u1 = self.app.register_user('alice', 'password1234')['user']['id']
        u2 = self.app.register_user('bob', 'password5678')['user']['id']

        ol = OutlookClient(self.tmp.name, self.app.store)
        with self.app.as_user(u1):
            ol.set_client_id('11111111-2222-3333-4444-555555555555')
            ol._save_token({'access_token': 'tok-alice', 'email': 'a@outlook.com'})
            self.assertTrue(ol.status()['signed_in'])
            url = ol.start_auth('http://127.0.0.1:8765/api/outlook/callback')
            from urllib.parse import parse_qs, urlsplit
            state = parse_qs(urlsplit(url).query)['state'][0]

        with self.app.as_user(u2):
            self.assertFalse(ol.status()['signed_in'])
            self.assertEqual(ol.status()['email'], '')
            with self.assertRaises(Error):
                ol.finish_auth(code='c', state=state)

        # A different SQLite DB sharing the same data_dir has a distinct db_id
        from pgthreads.store import Store
        other_store = Store(os.path.join(self.tmp.name, 'other.db'))
        other_u1 = other_store.register_user('alice2', 'password1234')['id']
        other_ol = OutlookClient(self.tmp.name, other_store)
        with other_store.as_user(other_u1):
            self.assertFalse(other_ol.status()['signed_in'])

    def test_local_patches_isolated_per_user(self):
        u1 = self.app.register_user('alice', 'password1234')['user']['id']
        u2 = self.app.register_user('bob', 'password5678')['user']['id']
        patch_text = (
            '--- a/src/foo.c\n+++ b/src/foo.c\n@@ -1,1 +1,1 @@\n-old\n+new\n'
        )
        # Pre-existing legacy shared patch occupies local-1
        self.app.submit_patch('bug-19780', 'v0-legacy.patch', patch_text, 'legacy')
        with self.app.as_user(u1):
            res = self.app.submit_patch('bug-19780', 'v1-fix.patch', patch_text,
                                        'alice')
            self.assertEqual(res['set'], 'local-2')
            self.assertIn('bug-19780', self.app.local.topics())
            self.assertEqual(len(self.app.local.sets('bug-19780')), 1)

        with self.app.as_user(u2):
            self.assertNotIn('bug-19780', self.app.local.topics())
            self.assertEqual(self.app.local.sets('bug-19780'), [])

    def test_sandbox_disabled_and_owner_isolation(self):
        from pgthreads import sandbox
        from pgthreads.patch import NotFound

        # Disabled via env var blocks HTTP and MCP
        with mock.patch.dict(os.environ, {'PGTHREADS_ENABLE_SANDBOX': '0'}):
            self.assertFalse(sandbox.sandbox_enabled())
            with self.assertRaises(sandbox.SandboxDisabled):
                sandbox.http_get(self.app, '/api/sandbox', {})
            with self.assertRaises(sandbox.SandboxDisabled):
                sandbox.http_post(self.app, '/api/sandbox/create', {'topic': 'bug-19780'})
            with self.assertRaises(sandbox.SandboxDisabled):
                sandbox.call_tool(self.app, 'sandbox_status', {})

        # Owner isolation on Sandboxes state (including owner_key='0' stdio MCP)
        mgr = sandbox.Sandboxes(self.tmp.name)
        st = {
            'name': 'pgthreads-sb-abcdef',
            'state': 'ready',
            'owner_key': 'db1_1',
            'topic': 'bug-19780',
            'created': 100.0,
            'steps': [],
        }
        mgr._save(st)
        self.assertEqual(len(mgr.list(owner_key='db1_1')), 1)
        self.assertEqual(len(mgr.list(owner_key='db1_2')), 0)
        self.assertEqual(len(mgr.list(owner_key='0')), 0)
        self.assertEqual(len(mgr.list(owner_key=None)), 1)
        for bad_owner in ('db1_2', '0'):
            with self.assertRaises(NotFound):
                mgr.status('pgthreads-sb-abcdef', owner_key=bad_owner)
            with self.assertRaises(NotFound):
                mgr.exec('pgthreads-sb-abcdef', 'echo hi', owner_key=bad_owner)
            with self.assertRaises(NotFound):
                mgr.destroy('pgthreads-sb-abcdef', owner_key=bad_owner)


class AuthRateLimitAndPasswordTest(SecurityBase):
    def test_min_password_length_and_change_password_and_logout_all(self):
        from pgthreads.store import StoreError

        with self.assertRaises(StoreError):
            self.app.register_user('shortpw', '123456789')  # 9 chars

        srv = Server(self.app, host='127.0.0.1', port=0, require_auth=True,
                     registration_mode='open')
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            st, _, _, h1 = self._req(port, 'POST', '/api/auth/register', {
                'username': 'alice', 'password': 'password1234'})
            self.assertEqual(st, 201)
            c1 = h1['set-cookie'].split(';', 1)[0]

            # Second session for alice
            st, _, _, h2 = self._req(port, 'POST', '/api/auth/login', {
                'username': 'alice', 'password': 'password1234'})
            self.assertEqual(st, 200)
            c2 = h2['set-cookie'].split(';', 1)[0]

            # Change password revokes old sessions and returns a fresh cookie
            st, _, _, h3 = self._req(port, 'POST', '/api/auth/password', {
                'current_password': 'password1234',
                'new_password': 'newpassword5678',
            }, cookie=c1)
            self.assertEqual(st, 200)
            c3 = h3['set-cookie'].split(';', 1)[0]

            # Old cookies are invalid, new cookie works
            self.assertEqual(
                self._req(port, 'GET', '/api/config', cookie=c1)[0], 401)
            self.assertEqual(
                self._req(port, 'GET', '/api/config', cookie=c2)[0], 401)
            self.assertEqual(
                self._req(port, 'GET', '/api/config', cookie=c3)[0], 200)

            # logout_all revokes current session too
            st, _, _, _ = self._req(port, 'POST', '/api/auth/logout_all',
                                    {}, cookie=c3)
            self.assertEqual(st, 200)
            self.assertEqual(
                self._req(port, 'GET', '/api/config', cookie=c3)[0], 401)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_login_rate_limiting_and_lockout(self):
        self.app.register_user('alice', 'password1234')
        srv = Server(self.app, host='127.0.0.1', port=0, require_auth=True,
                     registration_mode='closed')
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # 5 failed attempts -> 401
            for _ in range(5):
                st, _, _, _ = self._req(port, 'POST', '/api/auth/login', {
                    'username': 'alice', 'password': 'wrongpassword'})
                self.assertEqual(st, 401)

            # 6th attempt for same username -> 429 with Retry-After
            st, body, _, hdrs = self._req(port, 'POST', '/api/auth/login', {
                'username': 'alice', 'password': 'password1234'})
            self.assertEqual(st, 429)
            self.assertIn('retry-after', hdrs)
            self.assertIn('too many', body['error'])
        finally:
            srv.shutdown()
            srv.server_close()


class HttpHardeningTest(SecurityBase):
    def test_security_headers_and_proxy_trust_boundary(self):
        # trust_proxy=False ignores X-Forwarded-Proto
        srv = Server(self.app, host='127.0.0.1', port=0, require_auth=False,
                     trust_proxy=False)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            st, _, _, hdrs = self._req(
                port, 'GET', '/api/auth/me',
                headers={'X-Forwarded-Proto': 'https'})
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get('x-frame-options'), 'DENY')
            self.assertEqual(hdrs.get('referrer-policy'), 'same-origin')
            self.assertEqual(hdrs.get('x-content-type-options'), 'nosniff')
            self.assertIn("frame-ancestors 'none'",
                          hdrs.get('content-security-policy', ''))
            self.assertNotIn('strict-transport-security', hdrs)
        finally:
            srv.shutdown()
            srv.server_close()

        # trust_proxy=True honors X-Forwarded-Proto and adds HSTS
        srv2 = Server(self.app, host='127.0.0.1', port=0, require_auth=False,
                      trust_proxy=True)
        port2 = srv2.server_address[1]
        t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
        t2.start()
        try:
            st, _, _, hdrs = self._req(
                port2, 'GET', '/api/auth/me',
                headers={'X-Forwarded-Proto': 'https'})
            self.assertEqual(st, 200)
            self.assertIn('max-age=',
                          hdrs.get('strict-transport-security', ''))
        finally:
            srv2.shutdown()
            srv2.server_close()

        # PGTHREADS_ALLOW_HOSTS env var adds allowed Host header names
        with mock.patch.dict(os.environ, {'PGTHREADS_ALLOW_HOSTS': 'pg.example.com, alt.example.com'}):
            srv3 = Server(self.app, host='127.0.0.1', port=0, require_auth=False)
            self.assertIn('pg.example.com', srv3.allowed_hosts)
            self.assertIn('alt.example.com', srv3.allowed_hosts)
            srv3.server_close()

    def test_internal_error_does_not_leak_exception_details(self):
        srv = Server(self.app, host='127.0.0.1', port=0, require_auth=False)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with mock.patch.object(self.app, 'rev',
                                   side_effect=RuntimeError('/secret/path/boom')):
                st, body, _, _ = self._req(port, 'GET', '/api/rev')
            self.assertEqual(st, 500)
            self.assertEqual(body['error'], 'internal server error')
            self.assertNotIn('/secret/path', body['error'])
        finally:
            srv.shutdown()
            srv.server_close()


class CredentialEncryptionTest(SecurityBase):
    def test_db_permissions_and_encrypted_mail_credentials(self):
        import stat
        from pgthreads.patch import Error

        # SQLite DB file should be 0600
        db_mode = stat.S_IMODE(os.stat(self.app.store.path).st_mode)
        self.assertEqual(db_mode, 0o600)

        u1 = self.app.register_user('alice', 'password1234')['user']['id']
        with mock.patch.dict(os.environ, {'PGTHREADS_SECRET_KEY': 'super-secret-master-key'}):
            with self.app.as_user(u1):
                self.app.mail.set_config(
                    'gmail_oauth',
                    client_id='1234567890-abc.apps.googleusercontent.com',
                    client_secret='GOCSPX-topsecretvalue')
                raw_db_val = self.app.store.setting('gmail_client_secret')
                self.assertTrue(raw_db_val.startswith('enc:v1:'))
                self.assertNotIn('GOCSPX-topsecretvalue', raw_db_val)
                self.assertEqual(
                    self.app.mail.gmail_client_secret(),
                    'GOCSPX-topsecretvalue')

                self.app.mail._save_token({
                    'provider': 'gmail_smtp',
                    'email': 'alice@gmail.com',
                    'app_password': 'abcdefghijklmnop',
                })
                tpath = self.app.mail._token_path()
                self.assertEqual(stat.S_IMODE(os.stat(tpath).st_mode), 0o600)
                self.assertEqual(
                    stat.S_IMODE(os.stat(os.path.dirname(tpath)).st_mode),
                    0o700)
                with open(tpath, 'r', encoding='utf-8') as f:
                    on_disk = f.read()
                self.assertIn('"_enc"', on_disk)
                self.assertNotIn('abcdefghijklmnop', on_disk)

                loaded = self.app.mail._load_token()
                self.assertEqual(loaded['app_password'], 'abcdefghijklmnop')

        # Wrong key fails closed
        with mock.patch.dict(os.environ, {'PGTHREADS_SECRET_KEY': 'wrong-key'}):
            with self.app.as_user(u1):
                with self.assertRaises(Error):
                    self.app.mail.gmail_client_secret()
                with self.assertRaises(Error):
                    self.app.mail._load_token()


if __name__ == '__main__':
    unittest.main()
