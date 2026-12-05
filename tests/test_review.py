"""Comments, agent reviews, submitted patches, the MCP tools and the HTTP API.

Run with: python3 -m unittest discover -s tests
"""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import (GOOD_DIFF, PATCH_V1, PATCH_V2, ROOT, TSGIST,  # noqa: E402
                     MailBase)
from pgthreads import tools                                 # noqa: E402
from pgthreads.local import check_patch                     # noqa: E402
from pgthreads.patch import COMMIT_MSG, Error, NotFound     # noqa: E402
from pgthreads.server import Server                         # noqa: E402
from pgthreads.store import Store, StoreError               # noqa: E402

BUG = 'bug-19999'       # has no patch on the list; tests give it local ones


class Synced(MailBase):
    def setUp(self):
        MailBase.setUp(self)
        self.src.sync()

    def give_patches(self):
        self.app.submit_patch(BUG, 'v1-0001-fix.patch', PATCH_V1, 'tom')
        self.app.submit_patch(BUG, 'v2-0001-fix.patch', PATCH_V2, 'tom')


class TopicTest(Synced):
    def test_topic_detail(self):
        d = self.app.topic('bug-19780')
        self.assertEqual(d['title'], 'BUG #19780')
        self.assertEqual(d['reporter'], 'Alexander Lakhin')
        self.assertEqual(len(d['messages']), 8)
        self.assertEqual([s['id'] for s in d['sets']], ['v1', 'v2'])
        self.assertEqual(d['default_set'], 'v2')
        self.assertEqual(d['sets'][1]['label'],
                         'v2 · shihao zhong · 2026-11-08')
        self.assertEqual(d['messages'][5]['set'], 'v2')
        self.assertIsNone(d['messages'][0]['set'])
        self.assertEqual(d['messages'][2]['name'], 'Ayush Tiwari')
        self.assertEqual(d['url'], 'https://www.postgresql.org/message-id/'
                         'flat/19780-93fb5c0e4ec2af18%40postgresql.org')
        with self.assertRaises(NotFound):
            self.app.topic('bug-1')


class CommentTest(Synced):
    def setUp(self):
        Synced.setUp(self)
        self.give_patches()

    def post(self, **kw):
        return self.app.post_comment(BUG, 'body', 'me', **kw)

    def test_anchor_rules(self):
        post = self.post
        # removed line: old side only
        t = post(set_id='local-1', file='src/foo.c', side='old', line=12)
        self.assertEqual(t['line_text'], '\tfor (i = 0; i < n - 1; i++)')
        self.assertEqual(t['patch'], 'v1-0001-fix.patch')
        for bad in (dict(file='src/foo.c', side='new', line=112),
                    dict(file='src/foo.c', side='old', line=18),
                    dict(file='src/nope.c', line=1),
                    dict(file='src/foo.c', side='middle', line=13),
                    dict(file='src/foo.c', line=True),
                    dict(line=3)):
            with self.assertRaises(Error):
                post(set_id='local-1', **bad)
        with self.assertRaises(NotFound):
            post(set_id='v9', file='src/foo.c', line=13)
        # commit message, whole file, the set as a whole
        self.assertEqual(post(set_id='local-1', file=COMMIT_MSG,
                              line=3)['line_text'],
                         'The loop stopped one entry early.')
        self.assertIsNone(post(set_id='local-1', file='src/new.c')['line'])
        g = post(set_id='local-1')
        self.assertEqual((g['set_id'], g['file']), ('local-1', ''))
        # no set given: the newest one
        self.assertEqual(post(file='src/foo.c', line=14)['set_id'],
                         'local-2')
        with self.assertRaises(StoreError):
            self.app.post_comment(BUG, '   ', 'me')
        with self.assertRaises(StoreError):
            self.app.post_comment(BUG, 'body', '', force_kind='agent')

    def test_comments_belong_to_patches(self):
        plain = next(t['name'] for t in self.app.topics()
                     if t['name'].startswith('m-'))
        with self.assertRaises(NotFound) as cm:
            self.app.post_comment(plain, 'x', 'me')
        self.assertIn('has no patches', str(cm.exception))
        # the lines of a mail can no longer take comments
        with self.assertRaises(Error):
            self.post(file='mail/01-pg-bug-reporting-form.txt', line=1)
        self.assertEqual(self.app.store.threads(plain), [])

    def test_reply_resolve_and_rev(self):
        t = self.app.post_comment(BUG, 'first', 'me', file='src/foo.c',
                                  line=14)
        rev = self.app.rev()
        t = self.app.reply(t['id'], 'second', {'name': 'bot', 'kind': 'agent',
                                               'model': 'm1'})
        self.assertEqual([c['body'] for c in t['comments']],
                         ['first', 'second'])
        self.assertEqual(t['comments'][1]['model'], 'm1')
        self.assertNotEqual(self.app.rev(), rev)
        row = next(x for x in self.app.topics() if x['name'] == BUG)
        self.assertEqual(row['open_threads'], 1)
        t = self.app.resolve(t['id'], True, 'me')
        self.assertTrue(t['resolved'])
        self.assertEqual(t['resolved_by'], 'me')
        row = next(x for x in self.app.topics() if x['name'] == BUG)
        self.assertEqual(row['open_threads'], 0)
        self.assertFalse(self.app.resolve(t['id'], False, 'me')['resolved'])
        with self.assertRaises(StoreError):
            self.app.reply(9999, 'x', 'me')

    def test_review_posts_all_or_nothing(self):
        good = {'file': 'src/foo.c', 'line': 13, 'body': 'why <= not <?'}
        with self.assertRaises(Error) as cm:
            self.app.post_review(BUG, 'local-1', 'bot', 'sum', [
                good, {'file': 'src/foo.c', 'line': 500, 'body': 'x'}])
        self.assertIn('comment 2', str(cm.exception))
        self.assertIn('10-18', str(cm.exception))     # tells the valid lines
        self.assertEqual(self.app.store.threads(BUG), [])
        for nothing in (('', []), ('   ', None)):
            with self.assertRaises(Error):
                self.app.post_review(BUG, 'local-1', 'bot', *nothing)

        out = self.app.post_review(BUG, 'local-1', 'bot', 'Overall fine.',
                                   [good], force_kind='agent')
        t = self.app.store.threads(BUG)
        self.assertEqual(out, {'set': 'local-1',
                               'summary_thread_id': t[0]['id'],
                               'thread_ids': [t[1]['id']]})
        # the summary is an ordinary comment on the set as a whole
        self.assertEqual((t[0]['file'], t[0]['set_id'],
                          t[0]['comments'][0]['body']),
                         ('', 'local-1', 'Overall fine.'))
        self.assertEqual(t[1]['line_text'], '\tfor (i = 0; i < n; i++)')
        self.assertEqual(t[1]['comments'][0]['author_kind'], 'agent')
        out = self.app.post_review(BUG, 'local-1', 'bot', '', [good])
        self.assertIsNone(out['summary_thread_id'])
        self.assertEqual(len(out['thread_ids']), 1)

    def test_review_of_a_list_patch(self):
        ps = self.app.patchset('bug-19780', 'v2')
        f = next(f for f in ps['patches'][0]['files'] if f['path'] == TSGIST)
        added = next(l for hk in f['hunks'] for l in hk['lines']
                     if l[0] == '+')
        out = self.app.post_review(
            'bug-19780', None, {'name': 'claude', 'kind': 'agent'}, '',
            [{'file': TSGIST, 'line': added[2], 'body': 'Why here?'}])
        self.assertEqual(out['set'], 'v2')
        th = self.app.store.threads('bug-19780')
        self.assertEqual((th[0]['line_text'], th[0]['set_id']),
                         (added[3], 'v2'))
        cmp = self.app.compare('bug-19780', 'v1', 'v2')
        self.assertEqual([f['path'] for f in cmp['files']],
                         ['/COMMIT_MSG (patch 1)'])


class SetAsideTest(Synced):
    def names(self, **kw):
        return sorted(t['name'] for t in self.app.topics(**kw)
                      if not t['mark'])

    def test_ignore_or_mark_committed_and_put_back(self):
        self.assertEqual([t['mark'] for t in self.app.topics()],
                         [None, None, None])
        self.assertIsNone(self.app.topic('bug-19780')['mark'])
        rev = self.app.rev()
        self.assertEqual(self.app.set_mark('bug-19780', 'committed'),
                         {'topic': 'bug-19780', 'mark': 'committed'})
        self.app.set_mark(BUG, 'ignored')
        self.assertNotEqual(self.app.rev(), rev)    # the page hears of it
        marks = {t['name']: t['mark'] for t in self.app.topics()}
        self.assertEqual((marks['bug-19780'], marks[BUG]),
                         ('committed', 'ignored'))
        self.assertEqual(len(self.names()), 1)
        self.assertEqual(self.app.topic('bug-19780')['mark'], 'committed')
        # they are still there to look at, and comments are untouched
        self.app.post_comment('bug-19780', 'still here', 'me')
        self.assertEqual(len(self.app.topic('bug-19780')['messages']), 8)
        # a sync does not bring them back
        self.fetch.pages['/list/pgsql-bugs/since/202612041200/'] = \
            self.fetch.pages['/list/pgsql-bugs/since/202611051200/']
        self.src.sync()
        self.assertEqual(len(self.names()), 1)
        # one mark replaces the other; null puts the thread back
        self.app.set_mark(BUG, 'committed')
        self.assertEqual(self.app.topic(BUG)['mark'], 'committed')
        self.app.set_mark(BUG, None)
        self.assertIsNone(self.app.topic(BUG)['mark'])
        self.assertEqual(len(self.names()), 2)
        for bad in ('done', '', 'IGNORED', 5, True):
            with self.assertRaises(StoreError):
                self.app.set_mark(BUG, bad)
        with self.assertRaises(NotFound):
            self.app.set_mark('bug-1', 'ignored')
        self.assertIsNone(self.app.topic(BUG)['mark'])

    def test_agents_see_the_same_list(self):
        self.app.set_mark('bug-19780', 'committed')

        def listed(**args):
            r = tools.handle(self.app, {
                'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': 'list_topics',
                           'arguments': args}})['result']
            return json.loads(r['content'][0]['text'])['topics']

        self.assertNotIn('bug-19780', [t['name'] for t in listed()])
        self.assertEqual(len(listed()), 2)
        self.assertEqual([(t['name'], t['set_aside_as'])
                          for t in listed(only='set_aside')],
                         [('bug-19780', 'committed')])
        self.assertEqual(listed(only='has_patches'), [])


class SubmitPatchTest(Synced):
    def test_submit_and_review(self):
        rev = self.app.rev()
        out = self.app.submit_patch(
            BUG, 'v1-0001-fix-crash.patch', PATCH_V1,
            {'name': 'claude', 'model': 'm1'}, 'Fixes the crash. Ran check.',
            force_kind='agent')
        self.assertEqual(out, {'topic': BUG, 'set': 'local-1',
                               'file': 'v1-0001-fix-crash.patch',
                               'local_only': True})
        self.assertNotEqual(self.app.rev(), rev)
        row = next(x for x in self.app.topics() if x['name'] == BUG)
        self.assertTrue(row['has_patches'])
        d = self.app.topic(BUG)
        s = d['sets'][0]
        self.assertEqual((s['id'], s['origin'], s['author'],
                          s['author_kind'], s['note'], s['version']),
                         ('local-1', 'local', 'claude', 'agent',
                          'Fixes the crash. Ran check.', 1))
        self.assertEqual(d['default_set'], 'local-1')
        ps = self.app.patchset(BUG)
        self.assertEqual([f['path'] for f in ps['patches'][0]['files']],
                         ['/COMMIT_MSG', 'src/foo.c', 'src/new.c'])
        self.app.post_review(BUG, 'local-1', 'me', 'ok',
                             [{'file': 'src/new.c', 'line': 2, 'body': 'y?'}])
        self.assertIn('not posted to the list', self.app.patch_text(BUG))
        # a second patch of the same series, then a new set
        self.app.submit_patch(BUG, 'v1-0002-more.diff', GOOD_DIFF, 'claude',
                              set_id='local-1')
        out = self.app.submit_patch(BUG, 'v2-0001-fix-crash.patch', PATCH_V1,
                                    'me')
        self.assertEqual(out['set'], 'local-2')
        sets = self.app.topic(BUG)['sets']
        self.assertEqual([(s['id'], len(s['files'])) for s in sets],
                         [('local-1', 2), ('local-2', 1)])
        # nothing of this went to the network
        self.assertFalse([c for c in self.fetch.calls if 'local' in c])

    def test_local_set_next_to_list_sets(self):
        self.app.submit_patch('bug-19780', 'v3-0001-alt.patch', PATCH_V1,
                              'me')
        d = self.app.topic('bug-19780')
        self.assertEqual([s['id'] for s in d['sets']],
                         ['v1', 'v2', 'local-1'])
        self.assertEqual(d['default_set'], 'local-1')    # the newest
        self.assertEqual(self.app.patchset('bug-19780', 'v2')['set']['origin'],
                         'list')

    def test_rejects_what_is_not_a_patch(self):
        cut = PATCH_V1[:PATCH_V1.index('+\tfor (i = 0; i < n; i++)')]
        bad = [
            ('v1-0001-x.patch', 'Hello, please fix the bug.', 'not a patch'),
            ('v1-0001-x.patch', '', 'must not be empty'),
            ('v1-0001-x.patch', cut, 'cut off or damaged'),
            ('v1-0001-x.patch', 'diff --git a/x b/x\n', 'not a patch'),
            ('v1-0001-x.patch', GOOD_DIFF + '\0', 'must be text'),
            ('../v1-0001-x.patch', GOOD_DIFF, 'plain file name'),
            ('a/b.patch', GOOD_DIFF, 'plain file name'),
            ('.hidden.patch', GOOD_DIFF, 'plain file name'),
            ('notes.txt', GOOD_DIFF, '.patch or .diff'),
            (None, GOOD_DIFF, 'plain file name'),
            ('big.patch', GOOD_DIFF + '+x\n' * 1100000, 'larger than'),
        ]
        for name, text, want in bad:
            with self.assertRaises(Error) as cm:
                self.app.submit_patch(BUG, name, text, 'me')
            self.assertIn(want, str(cm.exception), name)
        with self.assertRaises(NotFound):
            self.app.submit_patch('bug-1', 'a.patch', GOOD_DIFF, 'me')
        with self.assertRaises(StoreError):
            self.app.submit_patch(BUG, 'a.patch', GOOD_DIFF, '',
                                  force_kind='agent')
        with self.assertRaises(Error) as cm:
            self.app.submit_patch(BUG, 'a.patch', GOOD_DIFF, 'me',
                                  set_id='v2')
        self.assertIn('not a local patch set', str(cm.exception))
        with self.assertRaises(Error):
            self.app.submit_patch(BUG, 'a.patch', GOOD_DIFF, 'me',
                                  set_id='local-7')
        self.assertEqual(self.app.topic(BUG)['sets'], [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, 'local')))
        # the good ones do pass the same check
        check_patch('v1-0001-x.patch', GOOD_DIFF)
        check_patch('v1-0001-x.patch', PATCH_V1)
        self.app.submit_patch(BUG, 'a.patch', GOOD_DIFF, 'me')
        with self.assertRaises(Error) as cm:
            self.app.submit_patch(BUG, 'a.patch', GOOD_DIFF, 'me',
                                  set_id='local-1')
        self.assertIn('already has a file', str(cm.exception))


class ToolsTest(Synced):
    def rpc(self, method, params=None, req_id=1):
        return tools.handle(self.app, {'jsonrpc': '2.0', 'id': req_id,
                                       'method': method,
                                       'params': params or {}})

    def call(self, name, ok=True, **args):
        r = self.rpc('tools/call', {'name': name, 'arguments': args})['result']
        self.assertEqual(r['isError'], not ok, r['content'][0]['text'])
        return r['content'][0]['text']

    def test_protocol(self):
        r = self.rpc('initialize', {'protocolVersion': '2025-03-26'})
        self.assertEqual(r['result']['protocolVersion'], '2025-03-26')
        self.assertIn('tools', r['result']['capabilities'])
        r = self.rpc('initialize', {'protocolVersion': '1999-01-01'})
        self.assertEqual(r['result']['protocolVersion'], tools.PROTOCOLS[0])
        self.assertIsNone(tools.handle(self.app, {
            'jsonrpc': '2.0', 'method': 'notifications/initialized'}))
        for t in self.rpc('tools/list')['result']['tools']:
            self.assertEqual(t['inputSchema']['type'], 'object')
        self.assertEqual(self.rpc('nope')['error']['code'], -32601)

    def test_the_tools_are_these_eight(self):
        names = [t['name'] for t in self.rpc('tools/list')['result']['tools']
                 if not t['name'].startswith('sandbox_')]  # test_sandbox.py
        self.assertEqual(sorted(names), [
            'get_email_draft', 'get_patch', 'get_source', 'get_symbol',
            'get_topic', 'list_topics',
            'open_thread', 'post_review', 'reply', 'submit_patch'])
        for gone in ('post_comment', 'resolve_thread', 'get_file',
                     'compare_patch_sets', 'list_review_requests',
                     'claim_review_request', 'list_threads'):
            self.assertEqual(self.rpc('tools/call', {'name': gone})
                             ['error']['code'], -32602)

    def test_read_a_bug(self):
        out = json.loads(self.call('list_topics', only='unanswered'))
        self.assertEqual(sorted(t['replies'] for t in out['topics']), [0, 0])
        self.assertNotIn('bug-19780', [t['name'] for t in out['topics']])
        out = json.loads(self.call('list_topics', only='has_patches'))
        self.assertEqual([t['name'] for t in out['topics']], ['bug-19780'])
        self.assertEqual(out['topics'][0]['last_activity'],
                         '2026-11-11 00:33 UTC')
        for name in ('bug-19780', '19780', 'BUG #19780'):
            t = json.loads(self.call('get_topic', topic=name))
            self.assertEqual(t['name'], 'bug-19780')
        self.assertEqual((t['mails'], t['reporter']),
                         (8, 'Alexander Lakhin'))
        self.assertTrue(t['thread'].startswith('--- mail 1 of 8\n'))
        self.assertIn('Reproduced on REL_14_STABLE .. master.', t['thread'])
        self.assertIn('[attachment: v2-0001-Fix-gtsvector_picksplit',
                      t['thread'])
        self.assertEqual([s['id'] for s in t['patch_sets']], ['v1', 'v2'])
        last = json.loads(self.call('get_topic', topic='19780',
                                    from_mail=8))['thread']
        self.assertTrue(last.startswith('--- mail 8 of 8\n'))
        self.assertNotIn('--- mail 7 of 8', last)
        self.call('get_topic', ok=False, topic='19780', from_mail=9)
        text = self.call('get_patch', topic='19780')
        self.assertIn('# Patch set v2 of bug-19780', text)
        self.assertIn('Posted to the list by shihao zhong on 2026-11-08',
                      text)
        self.call('get_topic', ok=False, topic='bug-424242')

    def test_a_long_thread_is_cut_with_a_way_to_go_on(self):
        text = self.src.thread_text('bug-19780', limit=3000)
        self.assertIn('[cut here; call get_topic again with from_mail=3',
                      text)
        self.assertNotIn('--- mail 3 of 8', text)
        rest = self.src.thread_text('bug-19780', 3)
        self.assertTrue(rest.startswith('--- mail 3 of 8\n'))
        self.assertIn('--- mail 8 of 8', rest)

    def test_agent_review_round_trip(self):
        self.give_patches()
        text = self.call('get_patch', topic=BUG)
        self.assertIn('Patch set local-2', text)
        self.assertIn('   12       -| \tfor (i = 0; i < n - 1; i++)', text)
        self.assertIn('         14 +| \tfor (i = j; i < n; i++)', text)

        text = self.call('post_review', ok=False, topic=BUG, author='bot',
                         comments=[{'file': 'src/foo.c', 'line': 999,
                                    'body': 'x'}])
        self.assertIn('nothing was posted', text)
        self.assertEqual(self.app.store.threads(BUG), [])

        # a verdict from an older client is not an error, and not kept
        out = json.loads(self.call(
            'post_review', topic='19999', author='bot', model='m1',
            verdict='approve', summary='ok overall',
            comments=[{'file': 'src/foo.c', 'line': 14,
                       'body': 'j is always 0'}]))
        self.assertEqual(out['set'], 'local-2')
        tid = out['thread_ids'][0]
        rows = json.loads(self.call('get_topic', topic=BUG))[
            'comment_threads']
        self.assertEqual([r['thread_id'] for r in rows],
                         [out['summary_thread_id'], tid])
        self.assertEqual(rows[1]['comments'], [{
            'author': 'bot', 'kind': 'agent', 'body': 'j is always 0',
            'sent_to_list': False}])
        self.assertEqual((rows[1]['file'], rows[1]['line'], rows[1]['set']),
                         ('src/foo.c', 14, 'local-2'))
        out = json.loads(self.call('reply', thread_id=tid, author='bot',
                                   body='more'))
        self.assertEqual(out, {'thread_id': tid, 'comments': 2})
        self.call('reply', ok=False, thread_id=tid, author='bot', body=' ')
        self.call('post_review', ok=False, author='bot')     # no topic

    def test_submit_patch_as_agent(self):
        out = json.loads(self.call(
            'submit_patch', topic='19999', author='claude (ada)', model='m1',
            filename='v1-0001-fix.patch', patch=PATCH_V1,
            note='Tested with make check.'))
        self.assertEqual((out['set'], out['local_only']), ('local-1', True))
        s = self.app.topic(BUG)['sets'][0]
        self.assertEqual((s['author'], s['author_kind'], s['model']),
                         ('claude (ada)', 'agent', 'm1'))
        text = self.call('submit_patch', ok=False, topic='19999',
                         author='claude', filename='x.patch',
                         patch='no diff here')
        self.assertIn('not a patch', text)
        text = self.call('submit_patch', ok=False, topic='19999',
                         author='claude', filename='x.patch')
        self.assertIn('must not be empty', text)

    def test_stdio(self):
        msgs = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
             'params': {'protocolVersion': '2025-06-18'}},
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
             'params': {'name': 'list_topics',
                        'arguments': {'query': '19780'}}},
        ]
        # --offline: the test must not reach the network; --days: the saved
        # mail is from 2026 whenever this runs
        out = subprocess.run(
            [sys.executable, os.path.join(ROOT, 'bin', 'pgthreads'), 'mcp',
             '--data-dir', self.tmp.name, '--offline', '--days', '3660'],
            input='\n'.join(json.dumps(m) for m in msgs) + '\nnot json\n',
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = [json.loads(l) for l in out.stdout.splitlines()]
        self.assertEqual([l.get('id') for l in lines], [1, 2, None])
        self.assertEqual(lines[0]['result']['serverInfo']['name'],
                         'pgthreads')
        topics = json.loads(lines[1]['result']['content'][0]['text'])
        self.assertEqual([t['name'] for t in topics['topics']],
                         ['bug-19780'])
        self.assertEqual(lines[2]['error']['code'], -32700)


class HttpTest(Synced):
    def setUp(self):
        Synced.setUp(self)
        self.give_patches()
        self.srv = Server(self.app, '127.0.0.1', 0)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        Synced.tearDown(self)

    def req(self, path, body=None, headers=None, raw=None):
        h = {}
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            h['Content-Type'] = 'application/json'
        h.update(headers or {})
        r = urllib.request.Request('http://127.0.0.1:%d%s' % (self.port, path),
                                   data=data, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                text = resp.read().decode()
                return resp.status, (json.loads(text) if text and
                                     'json' in resp.headers['Content-Type']
                                     else text)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def test_ui_and_api(self):
        status, html = self.req('/')
        self.assertEqual(status, 200)
        self.assertIn('/static/app.js', html)
        self.assertEqual(self.req('/static/app.js')[0], 200)
        self.assertEqual(self.req('/static/../server.py')[0], 404)
        self.assertEqual(self.req('/api/config')[1]['lists'], ['pgsql-bugs'])
        code, rev = self.req('/api/rev')
        st = rev['sync']['pgsql-bugs']
        self.assertEqual((st['state'], st['threads'], st['error']),
                         ('idle', 3, None))
        self.assertEqual(rev['cf']['entries'], 0)
        code, topics = self.req('/api/topics?q=19780')
        self.assertEqual([t['name'] for t in topics], ['bug-19780'])
        status, ps = self.req('/api/patchset?topic=%s&set=local-1' % BUG)
        self.assertEqual(ps['patches'][0]['files'][0]['path'], COMMIT_MSG)
        self.assertEqual(ps['set']['origin'], 'local')
        self.assertEqual(self.req('/api/patchset?topic=nope')[0], 404)
        self.assertEqual(self.req('/api/topic')[0], 400)

        status, t = self.req('/api/threads', {
            'topic': BUG, 'set': 'local-1', 'file': 'src/foo.c', 'line': 13,
            'body': 'hello', 'author': {'name': 'me', 'kind': 'human'}})
        self.assertEqual(status, 200, t)
        self.assertEqual(self.req('/api/threads', {
            'topic': BUG, 'set': 'local-1', 'file': 'src/foo.c',
            'line': 4000, 'body': 'x', 'author': 'me'})[0], 400)
        status, act = self.req('/api/activity?topic=' + BUG)
        self.assertEqual(len(act['threads']), 1)
        self.assertEqual(act['rev'], self.req('/api/rev')[1]['rev'])

    def test_set_aside_over_http(self):
        code, out = self.req('/api/mark', {'topic': BUG, 'mark': 'ignored'})
        self.assertEqual((code, out), (200, {'topic': BUG,
                                             'mark': 'ignored'}))
        row = next(x for x in self.req('/api/topics')[1] if x['name'] == BUG)
        self.assertEqual(row['mark'], 'ignored')
        self.assertEqual(self.req('/api/topic?name=' + BUG)[1]['mark'],
                         'ignored')
        self.assertEqual(self.req('/api/mark', {'topic': BUG,
                                                'mark': 'later'})[0], 400)
        self.assertEqual(self.req('/api/mark', {'topic': 'nope',
                                                'mark': 'ignored'})[0], 404)
        code, out = self.req('/api/mark', {'topic': BUG, 'mark': None})
        self.assertEqual((code, out['mark']), (200, None))
        self.assertIsNone(self.req('/api/topic?name=' + BUG)[1]['mark'])

    def test_what_was_removed_is_gone(self):
        for path in ('/api/file?topic=%s&path=mail/01-x.txt' % BUG,
                     '/api/requests'):
            self.assertEqual(self.req(path)[0], 404, path)
        for path in ('/api/requests', '/api/requests/update'):
            self.assertEqual(self.req(path, {'topic': BUG})[0], 404, path)

    def test_submit_patch(self):
        code, out = self.req('/api/patches', {
            'topic': BUG, 'filename': 'a.patch', 'patch': GOOD_DIFF,
            'author': 'me', 'note': 'n'})
        self.assertEqual((code, out['set']), (200, 'local-3'))
        code, out = self.req('/api/patches', {
            'topic': BUG, 'filename': 'b.patch', 'patch': 'junk',
            'author': 'me'})
        self.assertEqual(code, 400)
        self.assertIn('not a patch', out['error'])
        code, out = self.req('/api/patches', {
            'topic': 'nope', 'filename': 'a.patch', 'patch': GOOD_DIFF,
            'author': 'me'})
        self.assertEqual(code, 404)

    def test_guards(self):
        body = {'topic': BUG, 'body': 'x', 'author': 'me'}
        # another site in the browser cannot post
        self.assertEqual(self.req('/api/threads', body,
                                  {'Origin': 'http://evil.example'})[0], 403)
        # a form post (no JSON content type) is refused
        self.assertEqual(self.req('/api/threads', raw=json.dumps(body).encode(),
                                  headers={'Content-Type': 'text/plain'})[0],
                         415)
        # DNS rebinding: wrong Host header
        self.assertEqual(self.req('/api/topics',
                                  headers={'Host': 'evil.example'})[0], 403)
        self.assertEqual(self.app.store.threads(BUG), [])
        # same origin is fine
        origin = 'http://127.0.0.1:%d' % self.port
        self.assertEqual(self.req('/api/threads', body,
                                  {'Origin': origin})[0], 200)

    def test_mcp_over_http(self):
        status, r = self.req('/mcp', {
            'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call',
            'params': {'name': 'post_review', 'arguments': {
                'topic': BUG, 'author': 'bot', 'summary': 'general'}}})
        self.assertEqual(status, 200)
        self.assertFalse(r['result']['isError'])
        status, _ = self.req('/mcp', {'jsonrpc': '2.0',
                                      'method': 'notifications/initialized'})
        self.assertEqual(status, 202)
        t = self.app.store.threads(BUG)[0]
        self.assertEqual(t['comments'][0]['author_kind'], 'agent')

    def test_refresh_one_thread_reports_a_dead_network(self):
        self.fetch.down = True
        code, out = self.req('/api/sync', {'topic': 'bug-19780'})
        self.assertEqual(code, 502)
        self.assertIn('could not reach www.postgresql.org', out['error'])
        self.fetch.down = False
        code, out = self.req('/api/sync', {'topic': 'bug-19780'})
        self.assertEqual(code, 200)


class OldDatabaseTest(unittest.TestCase):
    """A database written by the first version (pgfix) keeps working."""

    OLD = """
    CREATE TABLE meta(k TEXT PRIMARY KEY, v INTEGER NOT NULL);
    INSERT INTO meta(k, v) VALUES('rev', 7);
    CREATE TABLE reviews(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        topic TEXT NOT NULL, set_id TEXT NOT NULL,
        author TEXT NOT NULL, author_kind TEXT NOT NULL, model TEXT,
        verdict TEXT NOT NULL, summary TEXT NOT NULL,
        created_at REAL NOT NULL);
    CREATE TABLE threads(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        topic TEXT NOT NULL, set_id TEXT NOT NULL DEFAULT '',
        patch TEXT NOT NULL DEFAULT '', file TEXT NOT NULL DEFAULT '',
        side TEXT NOT NULL DEFAULT 'new', line INTEGER, line_text TEXT,
        resolved INTEGER NOT NULL DEFAULT 0, resolved_by TEXT,
        created_at REAL NOT NULL, updated_at REAL NOT NULL);
    CREATE TABLE comments(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        thread_id INTEGER NOT NULL REFERENCES threads(id),
        review_id INTEGER,
        author TEXT NOT NULL, author_kind TEXT NOT NULL, model TEXT,
        body TEXT NOT NULL, created_at REAL NOT NULL);
    CREATE TABLE requests(id INTEGER PRIMARY KEY, topic TEXT);
    INSERT INTO reviews VALUES(1, 'bug-1', 'v2', 'bot', 'agent', 'm1',
                               'request_changes', 'Needs a test.', 100.0);
    INSERT INTO reviews VALUES(2, 'bug-1', 'v2', 'me', 'human', NULL,
                               'comment', '', 101.0);
    INSERT INTO threads(id, topic, set_id, patch, file, line, line_text,
                        created_at, updated_at)
        VALUES(1, 'bug-1', 'v2', 'a.patch', 'src/x.c', 3, 'int x;', 100.0,
               100.0);
    INSERT INTO comments VALUES(1, 1, 1, 'bot', 'agent', 'm1', 'why int?',
                                100.0);
    """

    def test_comments_survive_and_summaries_become_comments(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'pgfix.db')
            c = sqlite3.connect(path)
            c.executescript(self.OLD)
            c.commit()
            c.close()
            for _ in range(2):          # opening it twice changes nothing
                rows = Store(path).threads('bug-1')
            self.assertEqual(len(rows), 2)
            old, adopted = rows
            self.assertEqual((old['file'], old['line'],
                              old['comments'][0]['body'],
                              old['comments'][0]['sent_at']),
                             ('src/x.c', 3, 'why int?', None))
            self.assertEqual((adopted['set_id'], adopted['file']),
                             ('v2', ''))
            self.assertEqual(adopted['comments'][0]['body'],
                             '**Changes requested.** Needs a test.')
            self.assertEqual(adopted['comments'][0]['author_kind'], 'agent')
            # and the new features work on it
            s = Store(path)
            s.mark_sent([old['comments'][0]['id']], 4, 'm@x', 200.0)
            self.assertEqual(s.thread(1)['comments'][0]['sent_n'], 4)


if __name__ == '__main__':
    unittest.main()
