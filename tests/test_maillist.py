"""Reading the mailing list, offline.  Uses saved pages from
www.postgresql.org.

Run with: python3 -m unittest discover -s tests
"""

import calendar
import json
import os
import sys
import unittest
import urllib.error
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import (LAST_ID, NEW_BUG, NOW, PATCH_V1, PLAIN,   # noqa: E402
                     ROOT_ID, TSGIST, V2_ID, BUG_FORM, MailBase, fixture,
                     flat, list_html, thread_html)
from pgthreads import __version__, tools                    # noqa: E402
from pgthreads.app import App                               # noqa: E402
from pgthreads.maillist import (Fetcher, FetchError,        # noqa: E402
                                MailSource, parse_list_page,
                                parse_thread_page)
from pgthreads.patch import Error, NotFound                 # noqa: E402


class ParseListTest(unittest.TestCase):
    def test_real_page(self):
        page = parse_list_page(fixture('list-20261125.html'))
        msgs = page['messages']
        self.assertEqual(len(msgs), 200)
        self.assertEqual(page['next'], '/list/pgsql-bugs/since/202612010000')
        self.assertEqual(msgs[0], {
            'msgid': 'f31a1c75-10e6-4bc6-b812-88ab95f4310f@gmail.com',
            'subject': 'Re: Inactive physical replication slot can bypass '
                       'synchronized_standby_slots confirmation',
            'author': 'Zhijie Hou',
            'ts': calendar.timegm((2026, 11, 25, 2, 28, 0)),
            'attach': False})
        # the day comes from the <h2> above each table, not from the first
        self.assertEqual(max(m['ts'] for m in msgs) // 86400,
                         calendar.timegm((2026, 12, 1, 0, 0, 0)) // 86400)
        by_id = {m['msgid']: m for m in msgs}
        m = by_id['3c8f821f1a210dd19dd16e4370077364@stjohn.se']
        self.assertTrue(m['attach'])
        self.assertEqual(m['subject'], 'Re: Timing issue in pg_basebackup')
        self.assertFalse(by_id['19937-59d2a563ceecb0ab@postgresql.org']
                         ['attach'])
        # HTML entities are decoded, ids are unquoted
        self.assertIn('CAHGQGwF=yZdHvy=U6wVOm0rH=m+sJEKyCYnuKAvyODinFAAPOg'
                      '@mail.gmail.com', by_id)
        self.assertTrue(any('"LOG: consistent recovery' in m['subject']
                            for m in msgs))

    def test_page_without_messages(self):
        page = parse_list_page('<html><h2>Quick Links</h2><p>Sorry</p></html>')
        self.assertEqual(page, {'messages': [], 'next': None})

    def test_ignores_links_that_are_not_messages(self):
        page = parse_list_page(
            '<a href="/list/pgsql-bugs/since/209901010000">Prev</a>'
            '<a href="/list/other/since/209901010000">Next</a>'
            '<h2>Dec. 1, 2026</h2><table><tr><th>'
            '<a href="/message-id/flat/x%40y">not a mail row</a></th>'
            '<td>A</td><td>10:00</td></tr>'
            '<tr><th><a href="/message-id/ok%40y">fine</a></th>'
            '<td>A</td><td>nope</td></tr></table>')
        self.assertEqual(page, {'messages': [], 'next': None})


class ParseThreadTest(unittest.TestCase):
    def setUp(self):
        self.t = parse_thread_page(fixture('thread-bug19780.html'))

    def test_messages(self):
        t = self.t
        self.assertEqual(t['subject'], 'BUG #19780: gtsvector_picksplit() '
                         'reads uninitialized data when called with three '
                         'entries')
        self.assertEqual(len(t['messages']), 8)
        self.assertEqual(t['messages'][0]['msgid'], ROOT_ID)
        self.assertEqual(t['messages'][-1]['msgid'], LAST_ID)
        self.assertEqual(t['messages'][0]['ts'],
                         calendar.timegm((2026, 10, 21, 18, 0, 1)))
        self.assertEqual(t['messages'][3]['from'],
                         'Michael Paquier <michael(at)paquier(dot)xyz>')
        self.assertEqual([m['ts'] for m in t['messages']],
                         sorted(m['ts'] for m in t['messages']))

    def test_body_keeps_lines_and_quotes(self):
        body = self.t['messages'][2]['body'].split('\n')
        self.assertEqual(body[0], 'Hi,')
        self.assertEqual(body[1], '')
        self.assertEqual(body[2], 'On Wed, 4 Nov 2026 at 11:13, shihao zhong '
                         '<zhong950419(at)gmail(dot)com> wrote:')
        self.assertEqual(body[3], '>')
        self.assertEqual(body[4], '> Thanks for the report. With only two '
                         'entries, the cache of the second')
        self.assertEqual(body[-1], 'Ayush')
        first = self.t['messages'][0]['body']
        self.assertIn("(i tsvector_ops (siglen = '1800'), j\ntsvector_ops);",
                      first)
        self.assertIn('Logged by:          Alexander Lakhin', first)
        self.assertNotIn('<br>', first)
        self.assertNotIn('&#x27;', first)

    def test_attachments(self):
        atts = [(k, a['id'], a['name'], a['size'])
                for k, m in enumerate(self.t['messages'])
                for a in m['attachments']]
        self.assertEqual(atts, [
            (1, 208154, 'v1-0001-Fix-gtsvector_picksplit-with-only-two-'
                        'entries.patch', '3.5 KB'),
            (5, 208479, 'v2-0001-Fix-gtsvector_picksplit-with-only-two-'
                        'entries.patch', '3.6 KB')])
        self.assertEqual(self.t['messages'][5]['attachments'][0]['path'],
                         '/message-id/attachment/208479/v2-0001-Fix-'
                         'gtsvector_picksplit-with-only-two-entries.patch')

    def test_attachment_links_elsewhere_are_dropped(self):
        page = thread_html('s', [('a@b', 'A <a(at)b>', '2026-12-01 00:00:00',
                                  'x', [(7, 'ok.patch')])])
        page = page.replace(
            '<tbody>',
            '<tbody><tr><th><a href="https://evil.example/x.patch">x.patch'
            '</a></th><td>t</td><td>1</td></tr>'
            '<tr><th><a href="/message-id/attachment/9/../../../etc/passwd">'
            'p</a></th><td>t</td><td>1</td></tr>'
            '<tr><th><a href="/account/attachment/9/y.patch">y.patch</a></th>'
            '<td>t</td><td>1</td></tr>')
        t = parse_thread_page(page)
        self.assertEqual([a['name'] for a in t['messages'][0]['attachments']],
                         ['ok.patch'])

    def test_not_a_thread_page(self):
        t = parse_thread_page('<html><body><h1>Not found</h1></body></html>')
        self.assertEqual(t['messages'], [])


class FetcherTest(unittest.TestCase):
    class Resp:
        def __init__(self, data):
            self.data = data

        def read(self, n):
            return self.data[:n]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def make(self, min_interval, fail=None):
        self.reqs, self.slept, self.t = [], [], [100.0]

        def opener(req, timeout=None):
            self.reqs.append(req)
            self.t[0] += 0.2            # each request takes 0.2 s
            if fail:
                raise fail
            return self.Resp(b'hello')

        def sleep(s):
            self.slept.append(s)
            self.t[0] += s

        return Fetcher(min_interval, opener=opener, clock=lambda: self.t[0],
                       sleep=sleep)

    def test_requests_are_spaced_and_anonymous(self):
        f = self.make(0)                # asking for no delay is not honoured
        self.assertEqual(f.get('/list/pgsql-bugs/since/202612010000/'),
                         b'hello')
        self.assertEqual(self.slept, [])
        f.get('/message-id/flat/x%40y')
        f.get('/message-id/flat/z%40y')
        self.assertEqual(len(self.slept), 2)
        for s in self.slept:
            self.assertGreaterEqual(s, 1.0 - 1e-9)
        for r in self.reqs:
            self.assertEqual(r.get_method(), 'GET')
            self.assertIsNone(r.data)
            self.assertTrue(r.full_url.startswith(
                'https://www.postgresql.org/'))
            self.assertEqual(dict(r.header_items())['User-agent'],
                             'pgthreads/' + __version__)
            self.assertNotIn('Authorization', dict(r.header_items()))
            self.assertNotIn('Cookie', dict(r.header_items()))

    def test_only_paths_on_the_archive(self):
        f = self.make(1)
        for bad in ('https://evil.example/x', '//evil.example/x', 'x'):
            with self.assertRaises(FetchError):
                f.get(bad)
        self.assertEqual(self.reqs, [])

    def test_network_errors_become_fetch_errors(self):
        f = self.make(1, urllib.error.URLError('no route to host'))
        with self.assertRaises(FetchError) as cm:
            f.get('/list/pgsql-bugs/since/202612010000/')
        self.assertIn('could not reach www.postgresql.org', str(cm.exception))
        self.assertTrue(cm.exception.transient)
        for code, transient in ((503, True), (429, True), (404, False),
                                (403, False)):
            f = self.make(1, urllib.error.HTTPError('u', code, 'x', {}, None))
            with self.assertRaises(FetchError) as cm:
                f.get('/list/pgsql-bugs/since/202612010000/')
            self.assertIn('HTTP %d' % code, str(cm.exception))
            self.assertEqual(cm.exception.transient, transient)

    def test_size_limit(self):
        f = self.make(1)
        with self.assertRaises(FetchError):
            f.get('/x', limit=3)


class SyncTest(MailBase):
    def test_first_sync(self):
        st = self.src.sync()
        self.assertIsNone(st['error'])
        self.assertEqual(st['state'], 'idle')
        self.assertEqual(st['synced_at'], NOW)
        t = self.topics()
        plain = [n for n in t if n.startswith('m-')]
        self.assertEqual(sorted(t), sorted(['bug-19780', 'bug-19999'] + plain))
        self.assertEqual(len(plain), 1)
        bug = t['bug-19780']
        self.assertEqual(bug['title'], 'BUG #19780')
        # named after the first mail, though we asked for a "Re:" one
        self.assertEqual(bug['subject'], 'BUG #19780: gtsvector_picksplit() '
                         'reads uninitialized data when called with three '
                         'entries')
        self.assertEqual(bug['bug'], 19780)
        self.assertEqual(bug['reporter'], 'Alexander Lakhin')
        self.assertEqual(bug['replies'], 7)
        self.assertTrue(bug['has_patches'])
        self.assertEqual(bug['mtime'],
                         calendar.timegm((2026, 11, 11, 0, 33, 16)))
        new = t['bug-19999']
        self.assertEqual((new['replies'], new['has_patches'],
                          new['reporter']), (0, False, 'Ada Example'))
        self.assertEqual(t[plain[0]]['title'], '')
        self.assertEqual(t[plain[0]]['reporter'], 'Bo Example')
        # newest activity first
        self.assertEqual([x['name'] for x in self.app.topics()],
                         [plain[0], 'bug-19999', 'bug-19780'])
        # two mails of one thread were on the list page: one thread fetch
        self.assertEqual(len(self.fetch.flats()), 3)
        self.assertEqual(self.app.topics('lakhin')[0]['name'], 'bug-19780')

    def test_threads_are_read_before_patches(self):
        self.src.sync()
        kinds = ['att' if '/attachment/' in c else 'flat'
                 for c in self.fetch.calls if not c.startswith('/list/')]
        self.assertEqual(kinds, ['flat'] * 3 + ['att'] * 2)

    def test_second_sync_fetches_only_what_is_new(self):
        self.src.sync()
        self.fetch.calls[:] = []
        self.now[0] = NOW + 600
        self.fetch.pages['/list/pgsql-bugs/since/202612041200/'] = list_html(
            [(NEW_BUG, 'BUG #19999: it crashes', 'PG Bug reporting form',
              'Dec. 4, 2026', '09:15')])
        st = self.src.sync()
        self.assertIsNone(st['error'])
        self.assertEqual(self.fetch.calls,
                         ['/list/pgsql-bugs/since/202612041200/'])

        # a reply arrives: only that thread is read again
        self.fetch.calls[:] = []
        self.now[0] = NOW + 1200
        reply = 'reply-1@example.org'
        self.fetch.pages['/list/pgsql-bugs/since/202612041210/'] = list_html(
            [(reply, 'Re: BUG #19999: it crashes', 'Tom Example',
              'Dec. 5, 2026', '12:10')])
        self.fetch.pages[flat(reply)] = thread_html(
            'BUG #19999: it crashes', [
                (NEW_BUG, 'PG Bug reporting form <noreply(at)postgresql(dot)'
                 'org>', '2026-12-04 09:15:00', BUG_FORM, []),
                (reply, 'Tom Example <tom(at)example(dot)org>',
                 '2026-12-05 12:10:00', 'Try this.',
                 [(300001, 'fix-it.diff')])])
        self.fetch.pages['/message-id/attachment/300001/fix-it.diff'] = \
            PATCH_V1
        st = self.src.sync()
        self.assertIsNone(st['error'])
        self.assertEqual(self.fetch.flats(), [flat(reply)])
        t = self.topics()['bug-19999']
        self.assertEqual((t['replies'], t['has_patches']), (1, True))
        sets = self.app.topic('bug-19999')['sets']
        self.assertEqual([s['id'] for s in sets], ['tom-example-2026-12-05'])
        self.assertEqual(sets[0]['label'], 'Tom Example · 2026-12-05')

    def test_follows_next_pages(self):
        first = '/list/pgsql-bugs/since/202611051200/'
        rows = [(NEW_BUG, 'BUG #19999: it crashes', 'PG Bug reporting form',
                 'Dec. 4, 2026', '09:15')]
        self.fetch.pages[first] = list_html(
            [], '/list/pgsql-bugs/since/202611120000')
        self.fetch.pages['/list/pgsql-bugs/since/202611120000'] = list_html(
            rows, '/list/pgsql-bugs/since/202612050000')
        self.fetch.pages['/list/pgsql-bugs/since/202612050000'] = list_html(
            [], '/list/pgsql-bugs/since/202612120000')   # in the future
        self.assertIsNone(self.src.sync()['error'])
        self.assertEqual(
            [c for c in self.fetch.calls if c.startswith('/list/')],
            [first, '/list/pgsql-bugs/since/202611120000',
             '/list/pgsql-bugs/since/202612050000'])
        self.assertEqual(list(self.topics()), ['bug-19999'])

    def test_a_next_link_that_goes_nowhere_ends_the_walk(self):
        first = '/list/pgsql-bugs/since/202611051200/'
        self.fetch.pages[first] = list_html(
            [], '/list/pgsql-bugs/since/202611051200')
        self.assertIsNone(self.src.sync()['error'])
        self.assertEqual(self.fetch.calls, [first])

    def test_network_down_before_anything_is_cached(self):
        self.fetch.down = True
        st = self.src.sync()
        self.assertIn('could not reach www.postgresql.org', st['error'])
        self.assertEqual(st['state'], 'idle')
        self.assertIsNone(st['synced_at'])
        self.assertEqual(self.app.topics(), [])

    def test_network_down_later_keeps_the_cache(self):
        self.src.sync()
        rev = self.app.rev()
        self.fetch.down = True
        self.now[0] = NOW + 3600
        st = self.src.sync()
        self.assertIn('could not reach', st['error'])
        self.assertEqual(st['error_at'], NOW + 3600)
        self.assertEqual(st['synced_at'], NOW)
        self.assertEqual(len(self.app.topics()), 3)
        self.assertNotEqual(self.app.rev(), rev)    # the UI hears about it
        # a new process on the same cache, still without network
        src = MailSource(self.tmp.name, fetcher=self.fetch,
                         now=lambda: self.now[0])
        app = App(src)
        self.assertEqual(len(app.topics()), 3)
        ps = app.patchset('bug-19780')
        self.assertEqual(ps['set']['id'], 'v2')
        self.assertEqual(ps['patches'][0]['files'][1]['path'], TSGIST)
        # and it recovers
        self.fetch.down = False
        self.fetch.pages['/list/pgsql-bugs/since/202612041200/'] = \
            list_html([])
        self.assertIsNone(self.src.sync()['error'])

    def test_the_list_index_alone_fills_the_list(self):
        real_get = self.fetch.get

        def get(path, limit=None, host=None):
            if path.startswith('/message-id/flat/'):
                raise FetchError('could not reach www.postgresql.org: reset',
                                 True)
            return real_get(path, limit, host)

        self.fetch.get = get
        self.src.sync()
        self.assertEqual(self.app.topics(), [])
        rows = self.app.topics(pending=True)
        self.assertEqual([(t['title'], t['replies'], t['reporter'], t['ref'])
                          for t in rows], [
            ('', 0, 'Bo Example', PLAIN),
            ('BUG #19999', 0, 'PG Bug reporting form', NEW_BUG),
            # only replies were seen: who began it and how many answered
            # is not known yet
            ('BUG #19780', None, '', LAST_ID)])
        self.assertEqual(rows[2]['subject'], 'BUG #19780: gtsvector_picksplit'
                         '() reads uninitialized data when called with three '
                         'entries')
        self.fetch.get = real_get
        self.assertEqual(self.app.open_ref(rows[2]['ref'], None, False),
                         {'topic': 'bug-19780'})
        self.assertEqual(len([t for t in self.app.topics(pending=True)
                              if t.get('pending')]), 2)

    def test_changed_page_layout_is_reported(self):
        self.fetch.pages['/list/pgsql-bugs/since/202611051200/'] = \
            '<html><body>We redesigned the site.</body></html>'
        st = self.src.sync()
        self.assertIn('layout may have changed', st['error'])

        self.fetch.pages['/list/pgsql-bugs/since/202611051200/'] = list_html(
            [(NEW_BUG, 'BUG #19999: it crashes', 'x', 'Dec. 4, 2026',
              '09:15')])
        self.fetch.pages[flat(NEW_BUG)] = '<html>nothing here</html>'
        st = self.src.sync()
        self.assertIn('layout may have changed', st['error'])
        self.assertEqual(self.app.topics(), [])

    def test_one_broken_thread_does_not_hide_the_rest(self):
        del self.fetch.pages[flat(PLAIN)]
        st = self.src.sync()
        self.assertIn('HTTP 404', st['error'])
        self.assertEqual(sorted(self.topics()), ['bug-19780', 'bug-19999'])
        # the site keeps saying no: ask three times in all, then give up
        self.fetch.pages['/list/pgsql-bugs/since/202612041200/'] = \
            list_html([])
        for _ in range(4):
            self.src.sync()
        self.assertEqual(self.fetch.calls.count(flat(PLAIN)), 3)

    def test_an_outage_does_not_make_us_give_up_on_mail(self):
        self.fetch.pages['/list/pgsql-bugs/since/202612041200/'] = \
            self.fetch.pages['/list/pgsql-bugs/since/202611051200/']
        real_get = self.fetch.get

        def flaky(path, limit=None):
            if path.startswith('/message-id/flat/'):
                self.fetch.calls.append(path)
                raise FetchError('could not reach www.postgresql.org: reset',
                                 True)
            return real_get(path, limit)

        self.fetch.get = flaky
        for _ in range(5):              # five outages in a row
            st = self.src.sync()
            self.assertIn('could not reach', st['error'])
        # each outage stops the sync at once instead of trying every mail
        self.assertEqual(len(self.fetch.flats()), 5)
        self.assertEqual(self.app.topics(), [])
        self.fetch.get = real_get
        self.assertIsNone(self.src.sync()['error'])
        self.assertEqual(len(self.app.topics()), 3)

    def test_missing_attachment_is_fetched_when_the_patch_is_opened(self):
        key = ('/message-id/attachment/208479/v2-0001-Fix-gtsvector_'
               'picksplit-with-only-two-entries.patch')
        saved = self.fetch.pages.pop(key)
        st = self.src.sync()
        self.assertIn('HTTP 404', st['error'])
        ps = self.app.patchset('bug-19780', 'v2')
        self.assertIn('HTTP 404', ps['patches'][0]['error'])
        self.fetch.pages[key] = saved
        ps = self.app.patchset('bug-19780', 'v2')
        self.assertNotIn('error', ps['patches'][0])
        self.assertEqual(ps['patches'][0]['files'][1]['path'], TSGIST)

    def test_offline_never_fetches(self):
        self.src.sync()
        self.fetch.calls[:] = []
        src = MailSource(self.tmp.name, fetcher=self.fetch, offline=True,
                         now=lambda: self.now[0])
        self.assertEqual(len(App(src).topics()), 3)
        with self.assertRaises(Error):
            src.sync()
        with self.assertRaises(Error):
            src.request_sync()
        self.assertEqual(self.fetch.calls, [])

    def test_no_fetch_until_sync_is_asked_for(self):
        import time
        self.src.start()                # the default: manual only
        time.sleep(0.3)
        self.assertEqual(self.fetch.calls, [])
        self.assertIsNone(self.src.status()['synced_at'])
        self.src.request_sync()
        for _ in range(100):
            if self.src.status()['synced_at']:
                break
            time.sleep(0.05)
        self.assertEqual(len(self.app.topics()), 3)
        n = len(self.fetch.calls)
        time.sleep(0.3)
        self.assertEqual(len(self.fetch.calls), n)   # and not again by itself

    def test_same_bug_number_in_two_threads(self):
        other = 'other-root@example.org'
        self.fetch.pages['/list/pgsql-bugs/since/202611051200/'] = list_html([
            (LAST_ID, 'Re: BUG #19780: x', 'Michael Paquier',
             'Nov. 11, 2026', '00:33'),
            (other, 'BUG #19780: again', 'Eve', 'Dec. 1, 2026', '10:00')])
        self.fetch.pages[flat(other)] = thread_html('BUG #19780: again', [
            (other, 'Eve <e(at)example(dot)org>', '2026-12-01 10:00:00',
             'Same number, new thread.', [])])
        self.assertIsNone(self.src.sync()['error'])
        names = sorted(self.topics())
        self.assertEqual(len(names), 2)
        self.assertIn('bug-19780', names)
        self.assertTrue(names[1].startswith('m-'))


class WindowTest(MailBase):
    days = 7

    def test_old_threads_are_not_listed(self):
        self.fetch.pages['/list/pgsql-bugs/since/202611281200/'] = \
            self.fetch.pages['/list/pgsql-bugs/since/202611051200/']
        self.assertIsNone(self.src.sync()['error'])
        self.assertNotIn('bug-19780', self.topics())
        self.assertIn('bug-19999', self.topics())
        # mail older than the window does not even cost a thread fetch
        self.assertNotIn(flat(V2_ID), self.fetch.calls)
        self.assertNotIn(flat(LAST_ID), self.fetch.calls)


    def test_unread_rows_keep_to_the_window_too(self):
        self.fetch.pages['/list/pgsql-bugs/since/202611281200/'] = \
            self.fetch.pages['/list/pgsql-bugs/since/202611051200/']
        real_get = self.fetch.get

        def get(path, limit=None, host=None):
            if path.startswith('/message-id/flat/'):
                raise FetchError('could not reach www.postgresql.org: reset',
                                 True)
            return real_get(path, limit, host)

        self.fetch.get = get
        self.src.sync()
        # the index page also listed mail from early November
        self.assertEqual(sorted(t['title'] or t['subject']
                                for t in self.app.topics(pending=True)),
                         ['BUG #19999', 'Odd behaviour of foo'])

    def test_load_older_reads_only_the_missing_part(self):
        self.fetch.pages['/list/pgsql-bugs/since/202611281200/'] = \
            list_html([])
        self.src.sync()
        self.fetch.calls[:] = []
        self.src.set_days(30)
        self.assertEqual(self.src.status()['days'], 30)
        # the older part ends where the first sync began (Nov 28 12:00)
        self.fetch.pages['/list/pgsql-bugs/since/202611051201/'] = list_html(
            [(LAST_ID, 'Re: BUG #19780: x', 'Michael Paquier',
              'Nov. 11, 2026', '00:33')],
            '/list/pgsql-bugs/since/202611290000')
        self.fetch.pages['/list/pgsql-bugs/since/202612041200/'] = \
            list_html([])
        self.now[0] = NOW + 60
        self.assertIsNone(self.src.sync()['error'])
        self.assertEqual(
            [c for c in self.fetch.calls if c.startswith('/list/')],
            ['/list/pgsql-bugs/since/202611051201/',
             '/list/pgsql-bugs/since/202612041200/'])
        self.assertIn('bug-19780', self.topics())
        # the choice survives a restart; an explicit --days wins
        self.assertEqual(MailSource(self.tmp.name, fetcher=self.fetch).days,
                         30)
        self.assertEqual(MailSource(self.tmp.name, days=3,
                                    fetcher=self.fetch).days, 3)
        for bad in (0, -5, 4000, '30', None, True):
            with self.assertRaises(Error):
                self.src.set_days(bad)
        self.assertEqual(self.src.days, 30)


class OpenRefTest(MailBase):
    days = 7

    def setUp(self):
        MailBase.setUp(self)
        self.fetch.pages['/list/pgsql-bugs/since/202611281200/'] = \
            list_html([])
        self.src.sync()
        self.fetch.calls[:] = []
        self.search = '/search/?m=1&q=%22BUG+%2319780%22&l=&d=-1&s=d'
        self.fetch.pages[self.search] = fixture('search-bug19780.html')

    def test_by_bug_number(self):
        self.assertEqual(self.app.topics(), [])
        self.assertEqual(self.app.open_ref('BUG #19780'),
                         {'topic': 'bug-19780'})
        self.assertEqual(self.fetch.calls[:2], [self.search, flat(ROOT_ID)])
        # older than the 7 day window, listed all the same
        t = self.topics()['bug-19780']
        self.assertEqual(t['replies'], 7)
        self.assertEqual(self.app.patchset('bug-19780')['set']['id'], 'v2')
        # asking again, or syncing, costs nothing and keeps it listed
        self.fetch.calls[:] = []
        self.assertEqual(self.app.open_ref('19780')['topic'], 'bug-19780')
        self.assertEqual(self.fetch.calls, [])
        self.fetch.pages['/list/pgsql-bugs/since/202612041200/'] = \
            list_html([])
        self.src.sync()
        self.src.refresh('bug-19780')
        self.assertIn('bug-19780', self.topics())

    def test_by_link_and_message_id(self):
        for ref in ('https://www.postgresql.org/message-id/flat/' +
                    quote(V2_ID, safe=''),
                    'https://www.postgresql.org/message-id/' +
                    quote(V2_ID, safe=''),
                    '<%s>' % V2_ID, V2_ID):
            self.assertEqual(self.app.open_ref(ref)['topic'], 'bug-19780')
        # one fetch for the first, the rest were answered from the cache
        self.assertEqual(self.fetch.calls[0], flat(V2_ID))
        self.assertEqual(len(self.fetch.flats()), 1)
        self.assertNotIn(self.search, self.fetch.calls)

    def test_what_cannot_be_opened(self):
        for bad in ('', None, 'fix the planner', '12', 'a b@c'):
            with self.assertRaises(Error):
                self.app.open_ref(bad)
        self.assertEqual(self.fetch.calls, [])
        self.fetch.pages['/search/?m=1&q=%22BUG+%2311111%22&l=&d=-1&s=d'] = \
            fixture('search-bug19780.html')     # hits, but for another bug
        with self.assertRaises(NotFound):
            self.app.open_ref('11111')
        with self.assertRaises(FetchError):
            self.app.open_ref('nobody@example.org')
        self.assertEqual(self.app.topics(), [])
        src = MailSource(self.tmp.name, fetcher=self.fetch, offline=True)
        with self.assertRaises(Error):
            src.open_ref('19780')

    def test_as_a_tool(self):
        r = tools.handle(self.app, {
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'open_thread',
                       'arguments': {'ref': '19780'}}})['result']
        self.assertFalse(r['isError'])
        self.assertEqual(json.loads(r['content'][0]['text']),
                         {'topic': 'bug-19780'})


if __name__ == '__main__':
    unittest.main()
