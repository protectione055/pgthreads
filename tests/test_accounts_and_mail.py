"""Tests for multi-user accounts, full per-user data isolation, legacy data
adoption, multi-email recognition, Gmail OAuth2 API, and Gmail SMTP sending."""

import base64
import email
import json
import os
import stat
import sys
import threading
import unittest
from http.client import HTTPConnection
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import MailBase, TSGIST
from pgthreads.mail import (GMAIL_AUTH_URL, GMAIL_SEND_URL, GMAIL_TOKEN_URL,
                            GMAIL_USERINFO_URL, MailManager)
from pgthreads.server import Server


class _FakeSMTP:
    def __init__(self, log, host, port, use_ssl, fail_ports=()):
        if port in fail_ports:
            raise OSError('port %d blocked' % port)
        self.log = log
        self.host = host
        self.port = port
        self.use_ssl = use_ssl
        self.logged_in = None

    def login(self, user, pw):
        self.logged_in = (user, pw)
        self.log.append(('login', self.host, self.port, self.use_ssl, user, pw))

    def sendmail(self, from_addr, rcpts, raw_mime):
        self.log.append(('sendmail', self.port, from_addr, list(rcpts), raw_mime))

    def quit(self):
        pass


class AccountsAndMailTest(MailBase):
    def setUp(self):
        super().setUp()
        self.src.sync()
        self.http_calls = []
        self.smtp_calls = []
        self.fail_smtp_ports = set()
        self.clock = [2000.0]

        def fake_http(url, data=None, headers=None, method=None):
            self.http_calls.append({
                'url': url, 'data': data, 'headers': dict(headers or {}),
                'method': method,
            })
            if url == GMAIL_TOKEN_URL:
                form = parse_qs(data.decode('utf-8'))
                gt = form['grant_type'][0]
                if gt == 'authorization_code':
                    return 200, json.dumps({
                        'access_token': 'gtok-1',
                        'refresh_token': 'gref-1',
                        'expires_in': 3600,
                    }).encode('utf-8')
                if gt == 'refresh_token':
                    return 200, json.dumps({
                        'access_token': 'gtok-2',
                        'expires_in': 3600,
                    }).encode('utf-8')
            if url == GMAIL_USERINFO_URL:
                return 200, json.dumps({
                    'email': 'alice@gmail.com',
                    'name': 'Alice Dev',
                }).encode('utf-8')
            if url == GMAIL_SEND_URL:
                return 200, json.dumps({'id': 'gmail-msg-1'}).encode('utf-8')
            raise AssertionError('unexpected URL: %s' % url)

        def fake_smtp(host, port, use_ssl):
            return _FakeSMTP(self.smtp_calls, host, port, use_ssl,
                             fail_ports=self.fail_smtp_ports)

        self.app.mail = MailManager(
            self.tmp.name, self.app.store,
            http_fn=fake_http, smtp_fn=fake_smtp, now=lambda: self.clock[0])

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
        set_cookie = resp.getheader('Set-Cookie')
        loc = resp.getheader('Location')
        conn.close()
        parsed = None
        if raw and (resp.getheader('Content-Type') or '').startswith('application/json'):
            parsed = json.loads(raw.decode('utf-8'))
        return resp.status, parsed, set_cookie, loc

    def test_auth_legacy_adoption_and_full_user_isolation(self):
        # Create pre-multiuser legacy data (user_id=0)
        self.app.set_me('legacy@outlook.com')
        self.app.set_mark('bug-19780', 'ignored')
        self.app.post_comment('bug-19780', 'Legacy note before accounts', None)

        srv = Server(self.app, host='127.0.0.1', port=0, require_auth=True,
                     registration_mode='open')
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # Unauthenticated API call is rejected with 401
            st, body, _, _ = self._req(port, 'GET', '/api/config')
            self.assertEqual(st, 401)

            st, me_auth, _, _ = self._req(port, 'GET', '/api/auth/me')
            self.assertEqual(st, 200)
            self.assertTrue(me_auth['auth_required'])
            self.assertFalse(me_auth['authenticated'])
            self.assertFalse(me_auth['has_users'])

            # First user registers and starts completely clean (does not inherit legacy data)
            st, reg1, sc1, _ = self._req(port, 'POST', '/api/auth/register', {
                'username': 'alice', 'password': 'password123'})
            self.assertEqual(st, 201)
            self.assertEqual(reg1['user']['username'], 'alice')
            cookie1 = sc1.split(';', 1)[0]

            st, cfg1, _, _ = self._req(port, 'GET', '/api/config', cookie=cookie1)
            self.assertEqual(st, 200)
            self.assertEqual(cfg1['user']['username'], 'alice')
            self.assertEqual(cfg1['me']['email'], '')

            st, _, _, _ = self._req(port, 'POST', '/api/threads', {
                'topic': 'bug-19780', 'body': 'Alice private comment'},
                cookie=cookie1)
            self.assertEqual(st, 200)
            st, top1, _, _ = self._req(port, 'GET', '/api/activity?topic=bug-19780',
                                       cookie=cookie1)
            self.assertEqual(st, 200)
            self.assertEqual(len(top1['threads']), 1)
            alice_tid = top1['threads'][0]['id']

            # Second user registers and gets a completely isolated workspace
            st, reg2, sc2, _ = self._req(port, 'POST', '/api/auth/register', {
                'username': 'bob', 'password': 'password456'})
            self.assertEqual(st, 201)
            cookie2 = sc2.split(';', 1)[0]

            st, cfg2, _, _ = self._req(port, 'GET', '/api/config', cookie=cookie2)
            self.assertEqual(st, 200)
            self.assertEqual(cfg2['me']['email'], '')

            st, top2, _, _ = self._req(port, 'GET', '/api/activity?topic=bug-19780',
                                       cookie=cookie2)
            self.assertEqual(st, 200)
            self.assertEqual(top2['threads'], [])

            # Bob cannot reply to or resolve Alice's thread
            st, _, _, _ = self._req(port, 'POST', '/api/threads/reply', {
                'thread_id': alice_tid, 'body': 'intrusion'}, cookie=cookie2)
            self.assertEqual(st, 400)

            # Bob posts his own comment; Alice cannot see it
            st, bob_th, _, _ = self._req(port, 'POST', '/api/threads', {
                'topic': 'bug-19780', 'body': 'Bob private comment'},
                cookie=cookie2)
            self.assertEqual(st, 200)
            st, top1_after, _, _ = self._req(
                port, 'GET', '/api/activity?topic=bug-19780', cookie=cookie1)
            self.assertEqual(len(top1_after['threads']), 1)

            # Logout invalidates session
            st, _, _, _ = self._req(port, 'POST', '/api/auth/logout', {},
                                    cookie=cookie2)
            self.assertEqual(st, 200)
            st, _, _, _ = self._req(port, 'GET', '/api/config', cookie=cookie2)
            self.assertEqual(st, 401)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_gmail_oauth_and_smtp_and_multi_email(self):
        reg = self.app.register_user('alice', 'secret1234')
        uid = reg['user']['id']

        with self.app.as_user(uid):
            # User starts with an old Outlook address for filtering
            me = self.app.set_me('old-alice@outlook.com')
            self.assertEqual(me['email'], 'old-alice@outlook.com')

            # Configure Gmail OAuth 2.0 and sign in
            st = self.app.mail_config('gmail_oauth',
                                      client_id='1234567890.apps.googleusercontent.com',
                                      client_secret='GOCSPX-secret')
            self.assertTrue(st['configs']['gmail_oauth']['configured'])
            self.assertTrue(st['configs']['gmail_oauth']['has_secret'])

            url = self.app.mail_login_url(
                'gmail_oauth',
                'https://pgthreads.example.com/api/mail/gmail/callback')
            self.assertTrue(url.startswith(GMAIL_AUTH_URL + '?'))
            q = parse_qs(urlsplit(url).query)
            self.assertEqual(
                q['redirect_uri'][0],
                'https://pgthreads.example.com/api/mail/gmail/callback')

            fin = self.app.mail_finish('gmail_oauth', code='g-code-1',
                                       state=q['state'][0])
            self.assertTrue(fin['mail']['signed_in'])
            self.assertEqual(fin['mail']['provider'], 'gmail_oauth')
            self.assertEqual(fin['mail']['email'], 'alice@gmail.com')
            # Connecting a sending mailbox does NOT silently overwrite/mutate registered filter emails
            self.assertEqual(fin['me']['email'], 'old-alice@outlook.com')
            mode = stat.S_IMODE(
                os.stat(self.app.mail._token_path(uid)).st_mode)
            self.assertEqual(mode, 0o600)

            # Expire token and send via Gmail REST API
            ps = self.app.patchset('bug-19780', 'v2')
            c = self.app.post_comment(
                'bug-19780', 'Nice patch, one minor nit here.', None,
                set_id='v2', patch=ps['patches'][0]['name'],
                file=TSGIST, side='new', line=680)
            cid_num = c['comments'][0]['id']

            self.clock[0] += 4000.0
            hdrs = self.app.reply_headers('bug-19780')
            res = self.app.mail_send(
                topic='bug-19780', to=hdrs['to'], cc=hdrs['cc'],
                subject=hdrs['subject'], body='Thanks for the patch.',
                in_reply_to=hdrs['in_reply_to'],
                references=hdrs['references'],
                comment_ids=[cid_num])
            self.assertEqual(res['provider'], 'gmail_oauth')
            self.assertEqual(res['from'], 'alice@gmail.com')
            self.assertEqual(res['marked_comments'], [cid_num])

            send_call = [x for x in self.http_calls
                         if x['url'] == GMAIL_SEND_URL][-1]
            self.assertEqual(send_call['headers']['Authorization'],
                             'Bearer gtok-2')
            raw_b64 = json.loads(send_call['data'].decode('utf-8'))['raw']
            decoded = email.message_from_bytes(base64.urlsafe_b64decode(raw_b64))
            self.assertEqual(decoded.get_content_type(), 'text/plain')
            self.assertEqual(decoded['In-Reply-To'],
                             '<' + hdrs['in_reply_to'] + '>')

            # Switch active sending account to Gmail SMTP (with 465 blocked -> fallback 587)
            self.fail_smtp_ports.add(465)
            smtp_res = self.app.mail_connect_smtp(
                'alice.work@gmail.com', 'abcd efgh ijkl mnop', name='Alice Work')
            self.assertEqual(smtp_res['mail']['provider'], 'gmail_smtp')
            self.assertEqual(smtp_res['mail']['email'], 'alice.work@gmail.com')
            self.assertEqual(smtp_res['me']['email'], 'old-alice@outlook.com')

            sent2 = self.app.mail_send(
                topic='bug-19780', to=hdrs['to'], cc=hdrs['cc'],
                subject=hdrs['subject'], body='Sent via Gmail SMTP.',
                in_reply_to=hdrs['in_reply_to'],
                references=hdrs['references'])
            self.assertEqual(sent2['provider'], 'gmail_smtp')
            self.assertEqual(sent2['from'], 'alice.work@gmail.com')
            send_ev = [e for e in self.smtp_calls if e[0] == 'sendmail'][-1]
            self.assertEqual(send_ev[1], 587)
            self.assertEqual(send_ev[2], 'alice.work@gmail.com')

    def test_attachments_mime_limit_and_send(self):
        from pgthreads.outlook import MAX_ATTACHMENT_BYTES, build_mime
        from pgthreads.patch import Error

        patch_bytes = b'diff --git a/foo.c b/foo.c\n+int x = 1;\n'
        bin_bytes = b'\x89PNG\r\n\x1a\n\x00\x01\x02'

        raw, _mid = build_mime(
            from_addr='alice@gmail.com', from_name='Alice',
            to_addrs='pgsql-hackers@lists.postgresql.org', cc_addrs=[],
            subject='Re: [PATCH] test', body='See attached v3 patch.',
            in_reply_to='parent@example.org',
            attachments=[
                {'filename': 'v3-0001-fix.patch',
                 'data_b64': base64.b64encode(patch_bytes).decode('ascii')},
                {'filename': 'trace.bin',
                 'data_b64': base64.b64encode(bin_bytes).decode('ascii')},
            ],
        )
        msg = email.message_from_bytes(raw)
        self.assertEqual(msg.get_content_type(), 'multipart/mixed')
        self.assertEqual(msg['In-Reply-To'], '<parent@example.org>')
        parts = msg.get_payload()
        self.assertEqual(len(parts), 3)
        self.assertEqual(parts[0].get_content_type(), 'text/plain')
        self.assertIn('See attached v3 patch.',
                      parts[0].get_payload(decode=True).decode('utf-8'))
        self.assertEqual(parts[1].get_content_type(), 'text/x-patch')
        self.assertEqual(parts[1].get_filename(), 'v3-0001-fix.patch')
        self.assertEqual(parts[1].get_payload(decode=True), patch_bytes)
        self.assertEqual(parts[2].get_content_type(), 'application/octet-stream')
        self.assertEqual(parts[2].get_filename(), 'trace.bin')
        self.assertEqual(parts[2].get_payload(decode=True), bin_bytes)

        # Reject > 3 MB total attachments
        too_big = base64.b64encode(b'x' * (MAX_ATTACHMENT_BYTES + 1)).decode('ascii')
        with self.assertRaises(Error):
            build_mime(
                from_addr='alice@gmail.com', from_name='Alice',
                to_addrs='a@b.org', cc_addrs=[], subject='Big', body='Hi',
                attachments=[{'filename': 'huge.bin', 'data_b64': too_big}],
            )

        # End-to-end send via Gmail SMTP with attachment
        reg = self.app.register_user('charlie', 'secret7890')
        with self.app.as_user(reg['user']['id']):
            self.app.mail_connect_smtp('charlie@gmail.com', 'abcd efgh ijkl mnop')
            hdrs = self.app.reply_headers('bug-19780')
            sent = self.app.mail_send(
                topic='bug-19780', to=hdrs['to'], cc=hdrs['cc'],
                subject=hdrs['subject'], body='Attached patch.',
                in_reply_to=hdrs['in_reply_to'],
                references=hdrs['references'],
                attachments=[{
                    'filename': 'v3-0001-fix.patch',
                    'data_b64': base64.b64encode(patch_bytes).decode('ascii'),
                }],
            )
            self.assertEqual(sent['attachments'], ['v3-0001-fix.patch'])
            send_ev = [e for e in self.smtp_calls if e[0] == 'sendmail'][-1]
            decoded = email.message_from_bytes(send_ev[4])
            self.assertEqual(decoded.get_content_type(), 'multipart/mixed')
            self.assertEqual(decoded.get_payload()[1].get_filename(),
                             'v3-0001-fix.patch')


if __name__ == '__main__':
    unittest.main()
