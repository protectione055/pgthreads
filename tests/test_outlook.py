"""Tests for personal Outlook OAuth2 (PKCE), Graph MIME sending, Reply-All
headers, and patch comment snippet import."""

import base64
import email
import json
import os
import stat
import sys
import threading
import unittest
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import MailBase, TSGIST
from pgthreads.outlook import (AUTH_URL, GRAPH_ME_URL, GRAPH_SEND_URL,
                               TOKEN_URL, OutlookClient, build_mime,
                               reply_headers)
from pgthreads.patch import Error
from pgthreads.server import Server


class MimeAndReplyHeadersTest(unittest.TestCase):
    def test_build_mime_plain_text_and_threading_headers(self):
        raw, msgid = build_mime(
            from_addr='me@outlook.com',
            from_name='Alice Hacker',
            to_addrs='bob@example.org',
            cc_addrs=['pgsql-hackers@lists.postgresql.org', 'carol@example.org'],
            subject='Re:   [PATCH] Fix foo()  ',
            body='On 2026-12-01, Bob wrote:\n> old line\n\nLooks good to me.',
            in_reply_to='parent-2@example.org',
            references=['root-1@example.org', '<parent-2@example.org>'],
        )
        self.assertIn(b'\r\n', raw)
        msg = email.message_from_bytes(raw)
        self.assertEqual(msg.get_content_type(), 'text/plain')
        self.assertEqual(msg.get_content_charset(), 'utf-8')
        self.assertEqual(msg['From'], 'Alice Hacker <me@outlook.com>')
        self.assertEqual(msg['To'], 'bob@example.org')
        self.assertEqual(
            msg['Cc'],
            'pgsql-hackers@lists.postgresql.org, carol@example.org')
        self.assertEqual(msg['Subject'], 'Re: [PATCH] Fix foo()')
        self.assertEqual(msg['Message-ID'], msgid)
        self.assertEqual(msg['In-Reply-To'], '<parent-2@example.org>')
        self.assertEqual(
            msg['References'],
            '<root-1@example.org> <parent-2@example.org>')
        self.assertIn('Looks good to me.', msg.get_payload(decode=True).decode('utf-8'))

    def test_build_mime_validation(self):
        with self.assertRaises(Error):
            build_mime('bad', '', 'a@b.org', [], 'Subj', 'Body')
        with self.assertRaises(Error):
            build_mime('me@outlook.com', '', '', [], 'Subj', 'Body')
        with self.assertRaises(Error):
            build_mime('me@outlook.com', '', 'a@b.org', [], '  ', 'Body')
        with self.assertRaises(Error):
            build_mime('me@outlook.com', '', 'a@b.org', [], 'Subj', '   ')

    def test_reply_headers_reply_all_and_dedup(self):
        msg = {
            'from': 'Bob <bob@example.org>',
            'to': 'Alice <me@outlook.com>, Carol <carol@example.org>',
            'cc': 'pgsql-hackers@lists.postgresql.org, bob@example.org',
            'subject': 'Re: Re: [PATCH] Fix foo()',
            'msgid': 'm2@example.org',
            'refs': ['m1@example.org'],
        }
        hdrs = reply_headers(
            msg,
            lists=['pgsql-hackers'],
            my_emails=['me@outlook.com'],
        )
        self.assertEqual(hdrs['to'], ['Bob <bob@example.org>'])
        self.assertEqual(
            hdrs['cc'],
            ['Carol <carol@example.org>', 'pgsql-hackers@lists.postgresql.org'])
        self.assertEqual(hdrs['subject'], 'Re: [PATCH] Fix foo()')
        self.assertEqual(hdrs['in_reply_to'], 'm2@example.org')
        self.assertEqual(hdrs['references'], ['m1@example.org', 'm2@example.org'])


class OutlookFlowAndAppTest(MailBase):
    def setUp(self):
        super().setUp()
        self.src.sync()
        self.http_calls = []
        self.clock = [1000.0]

        def fake_http(url, data=None, headers=None, method=None):
            self.http_calls.append({
                'url': url, 'data': data, 'headers': dict(headers or {}),
                'method': method,
            })
            if url == TOKEN_URL:
                form = parse_qs(data.decode('utf-8'))
                gt = form['grant_type'][0]
                if gt == 'authorization_code':
                    return 200, json.dumps({
                        'access_token': 'tok-1',
                        'refresh_token': 'ref-1',
                        'expires_in': 3600,
                    }).encode('utf-8')
                if gt == 'refresh_token':
                    return 200, json.dumps({
                        'access_token': 'tok-2',
                        'refresh_token': 'ref-2',
                        'expires_in': 3600,
                    }).encode('utf-8')
            if url == GRAPH_ME_URL:
                return 200, json.dumps({
                    'mail': 'hacker@outlook.com',
                    'displayName': 'PG Hacker',
                }).encode('utf-8')
            if url == GRAPH_SEND_URL:
                return 202, b''
            raise AssertionError('unexpected URL: %s' % url)

        self.app.outlook = OutlookClient(
            self.tmp.name, self.app.store,
            http_fn=fake_http, now=lambda: self.clock[0])

    def test_pkce_login_refresh_and_send_marks_comments(self):
        cid = '11111111-2222-3333-4444-555555555555'
        st = self.app.outlook_config(cid)
        self.assertTrue(st['configured'])
        self.assertFalse(st['signed_in'])

        auth_url = self.app.outlook_login_url('http://127.0.0.1:8765/api/outlook/callback')
        self.assertTrue(auth_url.startswith(AUTH_URL + '?'))
        q = parse_qs(urlsplit(auth_url).query)
        self.assertEqual(q['client_id'][0], cid)
        self.assertEqual(q['code_challenge_method'][0], 'S256')
        state = q['state'][0]

        res = self.app.outlook_finish(code='auth-code-1', state=state)
        self.assertTrue(res['outlook']['signed_in'])
        self.assertEqual(res['outlook']['email'], 'hacker@outlook.com')
        # Automatically added to me()
        self.assertIn('hacker@outlook.com', res['me']['email'])
        mode = stat.S_IMODE(os.stat(self.app.outlook.token_path).st_mode)
        self.assertEqual(mode, 0o600)

        # Add a patch line comment and fetch snippet for bottom composer
        ps = self.app.patchset('bug-19780', 'v2')
        patch_name = ps['patches'][0]['name']
        c = self.app.post_comment(
            'bug-19780', 'Looks clean, maybe add a comment here.', None,
            set_id='v2', patch=patch_name, file=TSGIST, side='new', line=680)
        cid_num = c['comments'][0]['id']

        snip = self.app.email_snippet('bug-19780', 'v2', [cid_num])
        self.assertIn('> +++ b/' + TSGIST, snip['text'])
        self.assertIn('Looks clean, maybe add a comment here.', snip['text'])
        self.assertEqual(snip['comment_ids'], [cid_num])
        # Legacy drafts table should remain untouched
        self.assertEqual(self.app.store.drafts('bug-19780'), [])

        # Reply headers for the thread
        hdrs = self.app.reply_headers('bug-19780')
        self.assertTrue(hdrs['in_reply_to'])
        self.assertTrue(hdrs['subject'].startswith('Re: '))
        self.assertTrue(any('pgsql-bugs@lists.postgresql.org' in a
                            for a in hdrs['to'] + hdrs['cc']))

        # Advance clock past token expiry to verify automatic refresh
        self.clock[0] += 4000.0
        sent = self.app.outlook_send(
            topic='bug-19780',
            to=hdrs['to'],
            cc=hdrs['cc'],
            subject=hdrs['subject'],
            body='Hi,\n\n' + snip['text'],
            in_reply_to=hdrs['in_reply_to'],
            references=hdrs['references'],
            comment_ids=[cid_num],
        )
        self.assertEqual(sent['from'], 'hacker@outlook.com')
        self.assertEqual(sent['marked_comments'], [cid_num])

        # Verify Graph sendMail was called with refreshed token and base64 MIME
        send_call = [c for c in self.http_calls if c['url'] == GRAPH_SEND_URL][-1]
        self.assertEqual(send_call['headers']['Authorization'], 'Bearer tok-2')
        self.assertEqual(send_call['headers']['Content-Type'], 'text/plain')
        decoded = email.message_from_bytes(base64.b64decode(send_call['data']))
        self.assertEqual(decoded.get_content_type(), 'text/plain')
        self.assertEqual(decoded['In-Reply-To'], '<' + hdrs['in_reply_to'] + '>')

        # Comment should now be marked as sent
        ev = self.app.email('bug-19780', 'v2')
        self.assertEqual([r['comment_id'] for r in ev['sent']], [cid_num])
        self.assertEqual(ev['unsent'], [])

        # Logout clears token
        out = self.app.outlook_logout()
        self.assertFalse(out['signed_in'])

    def test_http_endpoints(self):
        srv = Server(self.app, host='127.0.0.1', port=0)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def get(path):
                with urlopen('http://127.0.0.1:%d%s' % (port, path)) as r:
                    return r.status, json.loads(r.read().decode('utf-8'))

            def post(path, body):
                req = Request(
                    'http://127.0.0.1:%d%s' % (port, path),
                    data=json.dumps(body).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST')
                with urlopen(req) as r:
                    return r.status, json.loads(r.read().decode('utf-8'))

            st, cfg = get('/api/config')
            self.assertEqual(st, 200)
            self.assertIn('outlook', cfg)
            self.assertFalse(cfg['outlook']['signed_in'])

            st, ol = post('/api/outlook/config', {
                'client_id': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'})
            self.assertEqual(st, 200)
            self.assertTrue(ol['configured'])

            st, hdrs = get('/api/reply_headers?topic=bug-19780&mail=1')
            self.assertEqual(st, 200)
            self.assertEqual(hdrs['reply_n'], 1)
            self.assertTrue(hdrs['in_reply_to'])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_login_respects_forwarded_https_proto(self):
        from http.client import HTTPConnection
        self.app.outlook_config('aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee')
        srv = Server(self.app, host='127.0.0.1', port=0,
                     allow_hosts=('pgthreads.example.com',),
                     trust_proxy=True)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = HTTPConnection('127.0.0.1', port, timeout=5)
            conn.request('GET', '/api/outlook/login', headers={
                'Host': 'pgthreads.example.com',
                'X-Forwarded-Proto': 'https',
            })
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 302)
            loc = resp.getheader('Location')
            q = parse_qs(urlsplit(loc).query)
            self.assertEqual(
                q['redirect_uri'][0],
                'https://pgthreads.example.com/api/outlook/callback')
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()
