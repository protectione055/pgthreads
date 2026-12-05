"""Two lists side by side, CommitFest entries, and "my threads".

Run with: python3 -m unittest discover -s tests
"""

import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import (NEW_BUG, NOW, PATCH_V1, PLAIN, V2_ID,   # noqa: E402
                     fixture, flat, list_html, standard_fetcher,
                     thread_html)
from pgthreads import tools                                 # noqa: E402
from pgthreads.app import App                               # noqa: E402
from pgthreads.commitfest import (CommitFest, parse_cf_list,  # noqa: E402
                                  parse_cf_patch)
from pgthreads.maillist import (Fetcher, FetchError, Lists,  # noqa: E402
                                MailSource, cf_links)
from pgthreads.patch import Error, NotFound                 # noqa: E402
from pgthreads.server import Server                         # noqa: E402

H1 = 'h1@example.org'       # a hackers thread with a patch and a CF link
HX = 'hx@example.org'       # a hackers thread that only mentions a bug
ATT = '/message-id/attachment/400001/v1-0001-faster.patch'
CF = 'https://commitfest.postgresql.org'
RPR_ROOT = '20230625.210509.1276733411677577841.t-ishii@sranhm.sra.co.jp'


def name_of(root):
    return 'm-' + hashlib.sha1(root.encode()).hexdigest()[:10]


def cf_patch_html(title, status, roots):
    return ('<html><head><title>%s</title></head><body><table>'
            '<tr><th>Status</th><td><div><a href="/63/">PG20-4</a>: '
            '<span class="badge bg-secondary">%s</span></div><div>'
            '<span class="badge">Older</span></div></td></tr>'
            '<tr><th>Emails</th><td>%s</td></tr></table></body></html>' % (
                title, status, ''.join(
                    '<dl><dt><a href="https://www.postgresql.org/message-id/'
                    'flat/%s">thread</a></dt><dd><a href="https://www.'
                    'postgresql.org/message-id/reply-%d%%40example.org">'
                    'latest attachment</a></dd></dl>' % (r, k)
                    for k, r in enumerate(roots))))


class TwoLists(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fetch = standard_fetcher()
        self.now = [NOW]
        self.bugs = self.source('pgsql-bugs')
        self.hackers = self.source('pgsql-hackers')
        self.app = App(Lists([self.bugs, self.hackers]))
        p = self.fetch.pages
        # hackers shows a week by default: since Nov 28, 12:00
        p['/list/pgsql-hackers/since/202611281200/'] = list_html([
            (H1, 'Make foo faster \U0001F4CE', 'Hana Example',
             'Dec. 3, 2026', '10:00'),
            (HX, 'Re: BUG #19999: it crashes', 'Ivo Example',
             'Dec. 4, 2026', '11:00'),
            # the bug report was sent to both lists
            (NEW_BUG, 'BUG #19999: it crashes', 'PG Bug reporting form',
             'Dec. 4, 2026', '09:15')])
        p[flat(H1)] = thread_html('Make foo faster', [
            (H1, 'Hana Example <hana(at)example(dot)org>',
             '2026-12-03 10:00:00',
             'Patch attached.\n\nEntry: https://commitfest.postgresql.org/'
             'patch/4460/', [(400001, 'v1-0001-faster.patch')])])
        p[flat(HX)] = thread_html('Re: BUG #19999: it crashes', [
            (HX, 'Ivo Example <ivo(at)example(dot)org>',
             '2026-12-04 11:00:00', 'Another thread about that bug.', [])])
        p[ATT] = PATCH_V1

    def tearDown(self):
        self.tmp.cleanup()

    def source(self, name, **kw):
        return MailSource(self.tmp.name, name, fetcher=self.fetch,
                          now=lambda: self.now[0], **kw)

    def names(self, list_name=None):
        return sorted(t['name'] for t in self.app.topics(None, list_name))


class ListsTest(TwoLists):
    def test_each_list_has_its_own_window(self):
        self.assertEqual((self.bugs.days, self.bugs.step), (30, 30))
        self.assertEqual((self.hackers.days, self.hackers.step), (7, 7))
        st = self.app.src.status()
        self.assertEqual(sorted(st), ['pgsql-bugs', 'pgsql-hackers'])
        self.assertEqual((st['pgsql-hackers']['days'],
                          st['pgsql-hackers']['step']), (7, 7))
        self.app.src.set_days(14, 'pgsql-hackers')
        self.assertEqual((self.hackers.days, self.bugs.days), (14, 30))
        self.assertEqual(self.source('pgsql-hackers').days, 14)
        with self.assertRaises(NotFound):
            self.app.src.set_days(14, 'pgsql-nope')
        with self.assertRaises(Error):
            Lists([self.bugs, self.source('pgsql-bugs')])

    def test_a_thread_on_two_lists_is_one_topic(self):
        self.bugs.sync()
        self.assertIsNone(self.hackers.sync()['error'])
        # the report keeps its name from pgsql-bugs; the other thread that
        # has the bug number in its subject does not take or share it
        self.assertEqual(self.names('pgsql-hackers'),
                         sorted(['bug-19999', name_of(H1), name_of(HX)]))
        self.assertEqual(self.app.topic('bug-19999')['lists'],
                         ['pgsql-bugs', 'pgsql-hackers'])
        self.assertEqual(self.app.topic(name_of(HX))['lists'],
                         ['pgsql-hackers'])
        other = self.app.topic(name_of(HX))
        self.assertEqual((other['title'], other['subject'], other['bug']),
                         ('', 'BUG #19999: it crashes', None))
        # every thread once when all lists are shown together
        both = self.names()
        self.assertEqual(len(both), len(set(both)))
        self.assertEqual(len(both), 5)
        self.assertEqual(both.count('bug-19999'), 1)
        self.assertEqual({t['list'] for t in
                          self.app.topics(None, 'pgsql-hackers')},
                         {'pgsql-hackers'})
        with self.assertRaises(NotFound):
            self.app.topics(None, 'pgsql-nope')

    def test_the_order_of_syncing_does_not_split_a_thread(self):
        self.hackers.sync()
        self.bugs.sync()
        topic = self.hackers.idx['roots'][NEW_BUG]
        self.assertEqual(self.bugs.idx['roots'][NEW_BUG], topic)
        self.assertEqual(topic, name_of(NEW_BUG))
        self.assertNotIn('bug-19999', self.names())
        self.assertEqual(self.app.topic(topic)['lists'],
                         ['pgsql-bugs', 'pgsql-hackers'])
        # one set of comments, whichever list it is opened from
        self.app.submit_patch(topic, 'v1-0001-x.patch', PATCH_V1, 'bot')
        self.app.post_comment(topic, 'shared', 'me')
        rows = {t['list']: t for name in ('pgsql-bugs', 'pgsql-hackers')
                for t in self.app.topics(None, name) if t['name'] == topic}
        self.assertEqual([rows[k]['open_threads'] for k in sorted(rows)],
                         [1, 1])

    def test_hackers_patches_are_fetched_when_opened(self):
        self.hackers.sync()
        self.assertNotIn(ATT, self.fetch.calls)
        row = next(t for t in self.app.topics(None, 'pgsql-hackers')
                   if t['name'] == name_of(H1))
        self.assertTrue(row['has_patches'])
        self.assertEqual((row['reporter'], row['title']),
                         ('Hana Example', ''))
        ps = self.app.patchset(name_of(H1))
        self.assertIn(ATT, self.fetch.calls)
        self.assertEqual(ps['patches'][0]['files'][1]['path'], 'src/foo.c')
        # pgsql-bugs still gets its patches with the sync
        self.fetch.calls[:] = []
        self.bugs.sync()
        self.assertEqual(sum('/attachment/' in c for c in self.fetch.calls),
                         2)

    def test_opening_an_old_thread_goes_to_the_list_shown(self):
        with self.assertRaises(Error) as cm:
            self.app.open_ref('19780', 'pgsql-hackers')
        self.assertIn('bug numbers belong to pgsql-bugs', str(cm.exception))
        self.assertEqual(self.fetch.calls, [])
        topic = self.app.open_ref(V2_ID, 'pgsql-hackers')['topic']
        self.assertEqual(self.names('pgsql-hackers'), [topic])
        self.assertEqual(self.names('pgsql-bugs'), [])
        with self.assertRaises(NotFound):
            self.app.open_ref(V2_ID, 'pgsql-nope')

    def test_a_thread_another_list_has_is_not_fetched_twice(self):
        self.bugs.sync()
        self.fetch.calls[:] = []
        for ref in (V2_ID, '19780', 'https://www.postgresql.org/message-id/'
                    'flat/' + V2_ID.replace('@', '%40')):
            self.assertEqual(self.app.open_ref(ref, 'pgsql-hackers'),
                             {'topic': 'bug-19780'})
        self.assertEqual(self.fetch.calls, [])
        self.assertEqual(self.names('pgsql-hackers'), [])
        self.assertEqual(self.app.topic('bug-19780')['lists'],
                         ['pgsql-bugs'])

    def test_last_sync_time_survives_an_unfinished_sync(self):
        real_get = self.fetch.get

        def flaky(path, limit=None, host=None):
            if path.startswith('/message-id/flat/'):
                raise FetchError('could not reach www.postgresql.org: reset',
                                 True)
            return real_get(path, limit, host)

        self.assertIsNone(self.hackers.status()['checked_at'])
        self.fetch.get = flaky
        st = self.hackers.sync()
        self.assertIn('could not reach', st['error'])
        # the list index was read, the threads were not: say when, and that
        # it is not complete
        self.assertEqual((st['checked_at'], st['synced_at']), (NOW, None))
        self.fetch.get = real_get
        self.now[0] = NOW + 60
        self.fetch.pages['/list/pgsql-hackers/since/202612041200/'] = \
            list_html([])
        st = self.hackers.sync()
        self.assertEqual((st['checked_at'], st['synced_at'], st['error']),
                         (NOW + 60, NOW + 60, None))

    def test_tools_and_http(self):
        self.bugs.sync()
        self.hackers.sync()

        def call(name, **args):
            r = tools.handle(self.app, {
                'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': name, 'arguments': args}})['result']
            self.assertFalse(r['isError'], r['content'][0]['text'])
            return json.loads(r['content'][0]['text'])

        rows = call('list_topics', list='pgsql-hackers')['topics']
        self.assertEqual(sorted(t['name'] for t in rows),
                         self.names('pgsql-hackers'))
        self.assertEqual({t['list'] for t in rows}, {'pgsql-hackers'})
        self.assertEqual(call('list_topics')['total'], 5)
        t = call('get_topic', topic=name_of(H1))
        self.assertEqual((t['lists'], t['reporter']),
                         (['pgsql-hackers'], 'Hana Example'))

        srv = Server(self.app, '127.0.0.1', 0)
        base = 'http://127.0.0.1:%d' % srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def req(path, body=None):
            data = json.dumps(body).encode() if body is not None else None
            r = urllib.request.Request(base + path, data=data, headers={
                'Content-Type': 'application/json'} if data else {})
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode())

        try:
            self.assertEqual(req('/api/config')[1]['lists'],
                             ['pgsql-bugs', 'pgsql-hackers'])
            code, rows = req('/api/topics?list=pgsql-hackers')
            self.assertEqual(sorted(t['name'] for t in rows),
                             self.names('pgsql-hackers'))
            self.assertEqual(req('/api/topics?list=pgsql-nope')[0], 404)
            code, st = req('/api/sync', {'list': 'pgsql-hackers', 'days': 21})
            self.assertEqual((code, st['pgsql-hackers']['days'],
                              st['pgsql-bugs']['days']), (200, 21, 30))
            # a bug that is cached opens from wherever it is asked for; one
            # that is not cannot be looked up on pgsql-hackers
            code, out = req('/api/open', {'ref': '19780',
                                          'list': 'pgsql-hackers'})
            self.assertEqual((code, out), (200, {'topic': 'bug-19780'}))
            code, out = req('/api/open', {'ref': '11111',
                                          'list': 'pgsql-hackers'})
            self.assertEqual(code, 400)
        finally:
            srv.shutdown()
            srv.server_close()


class MineTest(TwoLists):
    def test_threads_i_wrote_in(self):
        self.bugs.sync()
        self.hackers.sync()
        self.assertFalse(any(t['mine'] for t in self.app.topics()))
        me = self.app.set_me('Bo@Example.org, hana@example.org')
        self.assertEqual(me['email'], 'bo@example.org, hana@example.org')
        self.assertIn(me['name'], ('Bo Example', 'Hana Example'))
        mine = sorted(t['name'] for t in self.app.topics() if t['mine'])
        self.assertEqual(mine, sorted([name_of(PLAIN), name_of(H1)]))
        self.assertNotIn('addrs', self.app.topics()[0])
        d = self.app.topic(name_of(PLAIN))
        self.assertEqual([m['mine'] for m in d['messages']], [True])
        self.assertEqual([m['mine'] for m in
                          self.app.topic('bug-19999')['messages']], [False])
        r = tools.handle(self.app, {
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'list_topics',
                       'arguments': {'only': 'mine'}}})['result']
        self.assertEqual(sorted(t['name'] for t in
                                json.loads(r['content'][0]['text'])['topics']),
                         mine)

    def test_a_cache_from_an_earlier_version_is_filled_in(self):
        self.bugs.sync()
        self.hackers.sync()
        for src in (self.bugs, self.hackers):
            path = os.path.join(src.dir, 'index.json')
            with open(path) as f:
                idx = json.load(f)
            for row in idx['threads'].values():
                del row['addrs'], row['cf']
            with open(path, 'w') as f:
                json.dump(idx, f)
        app = App(Lists([self.source('pgsql-bugs'),
                         self.source('pgsql-hackers')]))
        app.set_me('bo@example.org')
        self.assertEqual([t['name'] for t in app.topics() if t['mine']],
                         [name_of(PLAIN)])
        self.assertEqual([t['cf'] for t in app.topics()
                          if t['name'] == name_of(H1)], [[4460]])


class CfParseTest(unittest.TestCase):
    def test_links_in_mail_text(self):
        self.assertEqual(cf_links(
            'see https://commitfest.postgresql.org/patch/4460/ and '
            '(http://commitfest.postgresql.org/63/5123) and again '
            'https://commitfest.postgresql.org/patch/4460'), [4460, 5123])
        for other in (
                'https://commitfest.postgresql.org/63/',
                'https://commitfest.postgresql.org/',
                'https://evilcommitfest.postgresql.org/patch/1/',
                'https://commitfest.postgresql.org.evil.example/patch/1/',
                'https://example.org/?u=https://commitfest.postgresql.org'
                '.evil.example/patch/7',
                'https://www.postgresql.org/patch/12/',
                'xhttps://commitfest.postgresql.org/patch/9/',
                'commitfest entry 4460', '', None):
            self.assertEqual(cf_links(other), [], other)

    def test_the_entry_list(self):
        page = parse_cf_list(fixture('cf-open-trimmed.html'))
        self.assertEqual(page['title'], 'PG20-4')
        self.assertEqual(page['entries'][:3], [
            {'id': 4237, 'name': 'Add XMLCanonicalize function',
             'status': 'Ready for Committer'},
            {'id': 4351, 'name': 'Index Prefetching',
             'status': 'Needs review'},
            {'id': 4460, 'name': 'Implement row pattern recognition feature',
             'status': 'Needs review'}])
        self.assertEqual(len(page['entries']), 5)
        self.assertEqual(parse_cf_list('<html><table><tr><td>'
                                       '<a href="/patch/x/">n</a></td><td>1'
                                       '</td><td>s</td></tr><tr><td>'
                                       '<a href="/63/">cf</a></td><td>2</td>'
                                       '<td>s</td></tr></table>'),
                         {'title': '', 'entries': []})

    def test_an_entry_page(self):
        page = parse_cf_patch(fixture('cf-patch-4460.html'))
        self.assertEqual((page['name'], page['status']),
                         ('Implement row pattern recognition feature',
                          'Needs review'))
        # the thread, not every mail the page links to
        self.assertEqual(page['threads'], [RPR_ROOT])
        self.assertEqual(parse_cf_patch(cf_patch_html(
            'T', 'Committed', ['a%40b', 'c%40d', 'a%40b'])),
            {'name': 'T', 'status': 'Committed', 'threads': ['a@b', 'c@d']})
        self.assertEqual(parse_cf_patch('<html>nothing</html>'),
                         {'name': '', 'status': '', 'threads': []})


class CfTest(TwoLists):
    IDS = (4237, 4351, 4460, 4573, 4817)

    def setUp(self):
        TwoLists.setUp(self)
        p = self.fetch.pages
        p[CF + '/open/'] = fixture('cf-open-trimmed.html')
        p[CF + '/patch/4460/'] = fixture('cf-patch-4460.html')
        p[CF + '/patch/4237/'] = cf_patch_html('x', 'y', [H1])
        for n in (4351, 4573, 4817):
            p[CF + '/patch/%d/' % n] = cf_patch_html('x', 'y', [])
        self.cf = self.app.cf

    def cf_calls(self):
        return [c[len(CF):] for c in self.fetch.calls if c.startswith(CF)]

    def test_build_the_index_once(self):
        self.assertEqual(self.cf.status()['entries'], 0)
        st = self.cf.sync()
        self.assertEqual((st['error'], st['state'], st['entries'],
                          st['indexed']), (None, 'idle', 5, 5))
        self.assertIsNotNone(st['synced_at'])
        # no CommitFest in progress is not an error; newest entries first
        self.assertEqual(self.cf_calls(), ['/open/', '/inprogress/'] + [
            '/patch/%d/' % n for n in sorted(self.IDS, reverse=True)])
        # the next time only the lists are read, for the states
        self.fetch.calls[:] = []
        self.fetch.pages[CF + '/open/'] = fixture(
            'cf-open-trimmed.html').replace('Ready for Committer',
                                            'Committed')
        self.assertIsNone(self.cf.sync()['error'])
        self.assertEqual(self.cf_calls(), ['/open/', '/inprogress/'])
        self.assertEqual(self.cf.view(4237, 'index')['status'], 'Committed')
        # and it is all on disk
        again = CommitFest(self.tmp.name, self.fetch)
        self.assertEqual(again.lookup([H1])[0]['id'], 4237)

    def test_a_thread_finds_its_entry(self):
        self.hackers.sync()
        topic = name_of(H1)
        # before the index exists: only what a mail links to, without a name
        self.assertEqual(self.app.topic(topic)['cf'], [{
            'id': 4460, 'name': '', 'status': '', 'cf': '',
            'url': CF + '/patch/4460/', 'via': 'mail'}])
        self.assertEqual(self.app.topic(name_of(HX))['cf'], [])
        self.cf.sync()
        got = self.app.topic(topic)['cf']
        self.assertEqual([(e['id'], e['via'], e['name'], e['status'],
                           e['cf']) for e in got], [
            (4237, 'index', 'Add XMLCanonicalize function',
             'Ready for Committer', 'PG20-4'),
            (4460, 'mail', 'Implement row pattern recognition feature',
             'Needs review', 'PG20-4')])
        rows = {t['name']: t['cf'] for t in self.app.topics()}
        self.assertEqual(rows[topic], [4237, 4460])
        self.assertEqual(rows[name_of(HX)], [])
        self.assertEqual(self.cf.lookup(['nobody@example.org']), [])
        r = tools.handle(self.app, {
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'get_topic',
                       'arguments': {'topic': topic}}})['result']
        self.assertEqual(json.loads(r['content'][0]['text'])['commitfest'][0],
                         {'id': 4237, 'name': 'Add XMLCanonicalize function',
                          'status': 'Ready for Committer',
                          'url': CF + '/patch/4237/'})
        r = tools.handle(self.app, {
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'list_topics',
                       'arguments': {'query': 'foo faster'}}})['result']
        self.assertEqual(json.loads(r['content'][0]['text'])['topics'][0][
            'commitfest'], [4237, 4460])

    def test_a_few_at_a_time_and_after_an_outage(self):
        st = self.cf.sync(limit=2)
        self.assertEqual((st['entries'], st['indexed'], st['error']),
                         (5, 2, None))
        self.assertEqual(self.cf_calls()[2:], ['/patch/4817/',
                                               '/patch/4573/'])
        self.fetch.down = True
        rev = self.app.rev()
        st = self.cf.sync()
        self.assertIn('could not reach', st['error'])
        self.assertEqual((st['state'], st['indexed']), ('idle', 2))
        self.assertNotEqual(self.app.rev(), rev)    # the page hears of it
        self.fetch.down = False
        self.fetch.calls[:] = []
        st = self.cf.sync()
        self.assertEqual((st['indexed'], st['error']), (5, None))
        self.assertEqual(self.cf_calls()[2:], ['/patch/4460/', '/patch/4351/',
                                               '/patch/4237/'])
        for bad in (-1, '3', True):
            with self.assertRaises(Error):
                self.cf.sync(limit=bad)

    def test_what_can_go_wrong(self):
        self.fetch.pages[CF + '/open/'] = '<html>We redesigned.</html>'
        st = self.cf.sync()
        self.assertIn('layout may have changed', st['error'])
        self.assertEqual(st['entries'], 0)
        # an entry that was deleted is not asked for again and again
        self.fetch.pages[CF + '/open/'] = fixture('cf-open-trimmed.html')
        del self.fetch.pages[CF + '/patch/4351/']
        self.assertIsNone(self.cf.sync()['error'])
        self.fetch.calls[:] = []
        self.cf.sync()
        self.assertEqual(self.cf_calls(), ['/open/', '/inprogress/'])
        off = CommitFest(self.tmp.name, self.fetch, offline=True)
        with self.assertRaises(Error):
            off.sync()
        with self.assertRaises(Error):
            off.request_sync()
        self.assertEqual(off.lookup([H1])[0]['id'], 4237)

    def test_started_from_the_page(self):
        # it runs in the background and may be done before we look
        st = self.cf.request_sync(limit=1)
        self.assertIn(st['state'], ('syncing', 'idle'))
        for _ in range(200):
            if self.cf.status()['state'] == 'idle':
                break
            threading.Event().wait(0.02)
        st = self.cf.status()
        self.assertEqual((st['state'], st['indexed'], st['error']),
                         ('idle', 1, None))


class HostsTest(unittest.TestCase):
    def test_two_hosts_and_no_other(self):
        asked = []

        class Resp:
            def read(self, n):
                return b'ok'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def opener(req, timeout=None):
            asked.append(req.full_url)
            return Resp()

        f = Fetcher(1, opener=opener, clock=lambda: 0.0, sleep=lambda s: None)
        f.get('/list/pgsql-hackers/since/202612010000/')
        f.get('/open/', host='commitfest.postgresql.org')
        self.assertEqual(asked, [
            'https://www.postgresql.org/list/pgsql-hackers/since/'
            '202612010000/', 'https://commitfest.postgresql.org/open/'])
        for host in ('evil.example', 'postgresql.org', 'www.postgresql.org.'
                     'evil.example', '', None):
            with self.assertRaises(FetchError):
                f.get('/open/', host=host)
        self.assertEqual(len(asked), 2)


if __name__ == '__main__':
    unittest.main()
