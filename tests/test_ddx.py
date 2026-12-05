"""pg.ddx.io as the archive: search for what is new, threads as mbox.

The mails here are made up, in the shape the archive serves them.

Run with: python3 -m unittest discover -s tests
"""

import calendar
import gzip
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from email.message import EmailMessage
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import NOW, PATCH_V1, PATCH_V2, FakeFetcher     # noqa: E402
from pgthreads import __version__, tools                    # noqa: E402
from pgthreads.app import App                               # noqa: E402
from pgthreads.maillist import (Fetcher, FetchError, Lists,  # noqa: E402
                                MailSource, parse_mail, parse_thread_mbox)
from pgthreads.patch import Error, NotFound                 # noqa: E402
from pgthreads.server import Server                         # noqa: E402

DDX = 'https://pg.ddx.io'
REPORT = '19999-aaaa@postgresql.org'
FIX = 'fix-1@example.org'
FIX2 = 'fix-2@example.org'
OTHER = 'other-1@example.org'
FORM = ('The following bug has been logged on the website:\n\n'
        'Bug reference:      19999\nLogged by:          Ada Example\n\n'
        'It crashes.\nFrom here on nothing works.')


def mail(msgid, sender, date, subject, body, reply_to=None, refs=None,
         atts=()):
    """One mail as bytes, the way it sits in an mbox."""
    m = EmailMessage()
    m['Message-ID'] = '<%s>' % msgid
    m['From'] = sender
    m['To'] = 'pgsql-bugs@lists.postgresql.org'
    m['Subject'] = subject
    m['Date'] = date
    if reply_to:
        m['In-Reply-To'] = '<%s>' % reply_to
    if refs or reply_to:
        m['References'] = ' '.join('<%s>' % r for r in refs or [reply_to])
    m.set_content(body)
    for name, data in atts:
        m.add_attachment(data.encode('utf-8'), maintype='application',
                         subtype='octet-stream', filename=name)
    raw = re.sub(rb'(?m)^(>*From )', rb'>\1', m.as_bytes())
    return b'From someone@example.org Fri Dec  4 09:15:00 2026\n' + raw + b'\n'


def mbox(*mails):
    return gzip.compress(b''.join(mails))


THREAD = [
    mail(REPORT, 'PG Bug reporting form <noreply@postgresql.org>',
         'Fri, 04 Dec 2026 09:15:00 +0000', 'BUG #19999: it crashes', FORM),
    mail(FIX, 'Tom Example <tom@example.org>',
         'Fri, 04 Dec 2026 05:00:00 -0500', 'Re: BUG #19999: it crashes',
         'Here is a fix.', REPORT, atts=[('v1-0001-fix.patch', PATCH_V1)]),
    mail(FIX2, 'Tom Example <tom@example.org>',
         'Fri, 04 Dec 2026 11:00:00 +0000', 'Re: BUG #19999: it crashes',
         'v2 attached, with a script.', FIX, refs=[REPORT, FIX],
         atts=[('v2-0001-fix.patch', PATCH_V2), ('repro.sql', 'select 1;')]),
]


def thread_key(msgid, list_name='pgsql-bugs'):
    return '%s/m/%s/%s/t.mbox.gz' % (DDX, list_name, quote(msgid, safe='@'))


def search_key(day, offset=0, list_name='pgsql-bugs'):
    return '%s/m/%s/?q=after:%s&format=json&limit=1000&o=%d' % (
        DDX, list_name, day, offset)


def search_json(rows, has_more=False):
    return json.dumps({'total': len(rows), 'has_more': has_more, 'results': [
        {'message_id': m, 'date_unix': ts, 'subject': s, 'from': f,
         'inbox': 'pgsql-bugs'} for m, ts, s, f in rows]})


def ts(*parts):
    return calendar.timegm(parts)


class ParseMailTest(unittest.TestCase):
    def test_fields(self):
        raw = mail(FIX, '=?UTF-8?q?J=C3=BCrgen?= <j@example.org>',
                   'Wed, 04 Nov 2026 00:42:55 -0500', 'Re: a subject',
                   'Grüße,\n\n> quoted\nJürgen', REPORT,
                   atts=[('v1-0001-fix.patch', PATCH_V1)])
        m = parse_mail(raw.split(b'\n', 1)[1])
        self.assertEqual((m['msgid'], m['from'], m['subject']),
                         (FIX, 'Jürgen <j@example.org>', 'Re: a subject'))
        # the Date header, as UTC
        self.assertEqual((m['date'], m['ts']), (
            '2026-11-04 05:42:55', ts(2026, 11, 4, 5, 42, 55)))
        self.assertEqual(m['body'], 'Grüße,\n\n> quoted\nJürgen')
        self.assertEqual(m['in_reply_to'], REPORT)
        a = m['attachments'][0]
        self.assertEqual((a['name'], a['of'], a['path'], a['size']),
                         ('v1-0001-fix.patch', FIX, '', '%d bytes'
                          % len(PATCH_V1.encode())))
        self.assertEqual(a['data'].decode('utf-8'), PATCH_V1)
        # the number made up for it is the same every time
        self.assertEqual(a['id'], parse_mail(raw.split(b'\n', 1)[1])[
            'attachments'][0]['id'])
        self.assertGreater(a['id'], 0)

    def test_odd_mails(self):
        self.assertIsNone(parse_mail(b'Subject: no id\n\nbody\n'))
        m = parse_mail(b'Message-ID: <x@y>\nDate: not a date\n'
                       b'References: <a@b> <c@d>\n'
                       b'Content-Type: text/html; charset=utf-8\n\n'
                       b'<p>Hello<br>there &amp; <b>you</b></p>'
                       b'<script>alert(1)</script>\n')
        self.assertEqual((m['ts'], m['from'], m['attachments']),
                         (0, '', []))
        self.assertEqual(m['body'], 'Hello\nthere & you')
        # no In-Reply-To: the last reference is the parent
        self.assertEqual(m['in_reply_to'], 'c@d')
        m = parse_mail(b'Message-ID: <x@y>\nContent-Type: text/plain; '
                       b'charset=no-such-charset\n\ncaf\xc3\xa9\n')
        self.assertEqual(m['body'], 'café')

    def test_a_thread(self):
        t = parse_thread_mbox(mbox(THREAD[2], THREAD[0], THREAD[1],
                                   THREAD[0]))
        self.assertEqual(t['subject'], 'BUG #19999: it crashes')
        # oldest first, each mail once, whatever the order in the file
        self.assertEqual([m['msgid'] for m in t['messages']],
                         [REPORT, FIX, FIX2])
        self.assertEqual([m['in_reply_to'] for m in t['messages']],
                         ['', REPORT, FIX])
        # a line of the body that starts with "From " is still there
        self.assertTrue(t['messages'][0]['body'].endswith(
            'It crashes.\nFrom here on nothing works.'))
        self.assertEqual([a['name'] for a in t['messages'][2]['attachments']],
                         ['v2-0001-fix.patch', 'repro.sql'])
        plain = parse_thread_mbox(gzip.decompress(mbox(*THREAD)))
        self.assertEqual(len(plain['messages']), 3)
        self.assertEqual(parse_thread_mbox(b''),
                         {'subject': '', 'messages': []})
        self.assertEqual(parse_thread_mbox(b'<html>not found</html>')[
            'messages'], [])
        with self.assertRaises(FetchError):
            parse_thread_mbox(b'\x1f\x8bnot really gzip')


class PaceTest(unittest.TestCase):
    class Resp:
        def read(self, n):
            return b'ok'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def make(self, answers):
        self.slept, self.asked, self.t = [], [], [0.0]

        def opener(req, timeout=None):
            self.asked.append(req)
            self.t[0] += 0.1
            code = answers.pop(0) if answers else 200
            if code != 200:
                raise urllib.error.HTTPError(
                    req.full_url, code, 'x',
                    {'Retry-After': '7'} if code == 429 else {}, None)
            return self.Resp()

        def sleep(s):
            self.slept.append(s)
            self.t[0] += s

        return Fetcher(1, opener=opener, clock=lambda: self.t[0], sleep=sleep)

    def test_two_seconds_on_ddx_one_elsewhere(self):
        f = self.make([])
        f.get('/m/pgsql-bugs/x@y/t.mbox.gz', host='pg.ddx.io')
        f.get('/m/pgsql-bugs/z@y/t.mbox.gz', host='pg.ddx.io')
        f.get('/message-id/flat/x%40y')
        # two seconds before the second request to pg.ddx.io, one before
        # the request to www.postgresql.org
        self.assertEqual(self.slept, [2.0, 1.0])
        self.assertEqual(f.count, 3)
        r = self.asked[0]
        self.assertEqual((r.get_method(), r.data), ('GET', None))
        self.assertEqual(dict(r.header_items())['User-agent'],
                         'pgthreads/' + __version__)
        self.assertNotIn('@', dict(r.header_items())['User-agent'])

    def test_429_means_wait_and_ask_again(self):
        f = self.make([429, 429, 200])
        self.assertEqual(f.get('/m/pgsql-bugs/info.json', host='pg.ddx.io'),
                         b'ok')
        # longer each time, and never shorter than the server asked
        self.assertEqual(self.slept[0], 10.0)
        self.assertIn(20.0, self.slept)
        self.assertEqual((len(self.asked), f.count), (3, 3))
        # it does not go on for ever
        f = self.make([429] * 9)
        with self.assertRaises(FetchError) as cm:
            f.get('/m/pgsql-bugs/info.json', host='pg.ddx.io')
        self.assertTrue(cm.exception.transient)
        self.assertEqual(len(self.asked), 4)
        f = self.make([404])
        with self.assertRaises(FetchError) as cm:
            f.get('/m/pgsql-bugs/info.json', host='pg.ddx.io')
        self.assertFalse(cm.exception.transient)
        self.assertEqual(len(self.asked), 1)


class DdxBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fetch = FakeFetcher()
        self.now = [NOW]
        self.src = self.source()
        self.app = App(self.src)
        p = self.fetch.pages
        p[search_key('2026-11-05')] = search_json([
            (FIX2, ts(2026, 12, 4, 11, 0, 0), 'Re: BUG #19999: it crashes',
             'Tom Example <tom@example.org>'),
            (REPORT, ts(2026, 12, 4, 9, 15, 0), 'BUG #19999: it crashes',
             'PG Bug reporting form <noreply@postgresql.org>'),
            (OTHER, ts(2026, 12, 5, 8, 0, 0), 'Odd behaviour of foo',
             'Bo Example <bo@example.org>')])
        for msgid in (REPORT, FIX, FIX2):
            p[thread_key(msgid)] = mbox(*THREAD)
        p[thread_key(OTHER)] = mbox(mail(
            OTHER, 'Bo Example <bo@example.org>',
            'Sat, 05 Dec 2026 08:00:00 +0000', 'Odd behaviour of foo',
            'Hello,\n\nsee https://commitfest.postgresql.org/patch/4460/'))
        # the end of a sync asks about the entry of each thread with a patch
        p[DDX + '/api/v2/related?ref=' + REPORT] = \
            '{"related": {"commitfest": []}}'

    def tearDown(self):
        self.tmp.cleanup()

    def source(self, **kw):
        kw.setdefault('archive', 'pg.ddx.io')
        return MailSource(self.tmp.name, fetcher=self.fetch,
                          now=lambda: self.now[0], **kw)

    def paths(self):
        return [c[len(DDX):] if c.startswith(DDX) else c
                for c in self.fetch.calls]


class DdxSyncTest(DdxBase):
    def test_first_sync(self):
        st = self.src.sync()
        self.assertEqual((st['error'], st['synced_at'], st['archive']),
                         (None, NOW, 'pg.ddx.io'))
        # one search, one request per thread, and the patches came with the
        # threads: nothing else was asked for
        self.assertEqual(self.paths(), [
            '/m/pgsql-bugs/?q=after:2026-11-05&format=json&limit=1000&o=0',
            '/m/pgsql-bugs/other-1@example.org/t.mbox.gz',
            '/m/pgsql-bugs/fix-2@example.org/t.mbox.gz',
            # the thread with a patch, not the one without
            '/api/v2/related?ref=19999-aaaa@postgresql.org'])
        self.assertFalse([c for c in self.fetch.calls if 'postgresql.org/'
                          in c.replace('pg.ddx.io', '')])
        rows = {t['name']: t for t in self.app.topics()}
        other = next(n for n in rows if n.startswith('m-'))
        self.assertEqual(sorted(rows), sorted(['bug-19999', other]))
        bug = rows['bug-19999']
        self.assertEqual((bug['title'], bug['reporter'], bug['replies'],
                          bug['has_patches'], bug['mtime']),
                         ('BUG #19999', 'Ada Example', 2, True,
                          ts(2026, 12, 4, 11, 0, 0)))
        self.assertEqual(rows[other]['cf'], [4460])

        d = self.app.topic('bug-19999')
        self.assertEqual([s['id'] for s in d['sets']], ['v1', 'v2'])
        self.assertEqual(d['sets'][1]['label'],
                         'v2 · Tom Example · 2026-12-04')
        # who answers whom is known now
        self.assertEqual([m['reply_to'] for m in d['messages']],
                         [None, 1, 2])
        self.assertEqual([m['date'] for m in d['messages']], [
            '2026-12-04 09:15:00', '2026-12-04 10:00:00',
            '2026-12-04 11:00:00'])
        last = d['messages'][2]['attachments']
        self.assertEqual([(a['name'], a['patch']) for a in last],
                         [('v2-0001-fix.patch', True), ('repro.sql', False)])
        self.assertTrue(last[1]['url'].startswith(
            'https://www.postgresql.org/message-id/fix-2'))
        # only what can be reviewed is kept from the attachments
        kept = sorted(x for _d, _s, files in os.walk(os.path.join(
            self.src.dir, 'att')) for x in files)
        self.assertEqual(kept, ['v1-0001-fix.patch', 'v2-0001-fix.patch'])
        ps = self.app.patchset('bug-19999')
        self.assertEqual((ps['set']['id'],
                          [f['path'] for f in ps['patches'][0]['files']]),
                         ('v2', ['/COMMIT_MSG', 'src/foo.c', 'src/new.c']))
        self.app.post_review('bug-19999', 'v1', 'bot', 'ok', [
            {'file': 'src/foo.c', 'line': 13, 'body': 'why?'}])
        # addresses come as they are, so "mine" needs no guessing
        self.app.set_me('tom@example.org')
        self.assertEqual(self.app.me()['name'], 'Tom Example')
        self.assertEqual([t['name'] for t in self.app.topics() if t['mine']],
                         ['bug-19999'])

    def stall(self):
        """From now on thread requests fail as if the network went away."""
        real_get = self.fetch.get

        def get(path, limit=None, host=None):
            if path.endswith('/t.mbox.gz'):
                raise FetchError('could not reach pg.ddx.io: reset', True)
            return real_get(path, limit, host)

        self.fetch.get = get
        return real_get

    def test_the_list_is_there_before_the_threads_are_read(self):
        real_get = self.stall()
        st = self.src.sync()
        self.assertIn('could not reach', st['error'])
        # nothing was read, yet the one search already says what is there
        self.assertEqual(self.app.topics(), [])
        self.app.set_me('bo@example.org')
        rows = self.app.topics(pending=True)
        self.assertEqual([(t['subject'], t['title'], t['replies'], t['ref'],
                           t['reporter'], t['mine'], t['mtime'])
                          for t in rows], [
            ('Odd behaviour of foo', '', 0, OTHER, 'Bo Example', True,
             ts(2026, 12, 5, 8, 0, 0)),
            ('BUG #19999: it crashes', 'BUG #19999', 1, FIX2,
             'PG Bug reporting form', False, ts(2026, 12, 4, 11, 0, 0))])
        for t in rows:
            self.assertTrue(t['pending'])
            self.assertEqual((t['has_patches'], t['cf'], t['open_threads']),
                             (False, [], 0))
            self.assertNotIn('addrs', t)
        # agents get real topics only, and are told that more is coming
        r = tools.handle(self.app, {
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'list_topics', 'arguments': {}}})['result']
        out = json.loads(r['content'][0]['text'])
        self.assertEqual(out['topics'], [])
        self.assertIn('2 more threads are known but not read yet',
                      out['not_read_yet'])

        # clicking one reads it now; it is not kept beyond its time
        self.fetch.get = real_get
        self.assertEqual(self.app.open_ref(FIX2, None, False),
                         {'topic': 'bug-19999'})
        self.assertFalse(self.src.idx['threads']['bug-19999']['pinned'])
        rows = self.app.topics(pending=True)
        self.assertEqual([(t['name'], t.get('pending', False))
                          for t in rows],
                         [('pending:' + OTHER, True), ('bug-19999', False)])
        self.assertEqual(rows[1]['reporter'], 'Ada Example')
        self.fetch.pages[search_key('2026-12-04')] = \
            self.fetch.pages[search_key('2026-11-05')]
        self.assertIsNone(self.src.sync()['error'])
        self.assertFalse([t for t in self.app.topics(pending=True)
                          if t.get('pending')])
        # the subjects are not kept once the threads are read
        self.assertFalse([m for m in self.src.idx['messages'].values()
                          if 's' in m or 'f' in m])

    def test_new_mail_in_a_known_thread_is_not_a_second_row(self):
        self.src.sync()
        self.now[0] = NOW + 600
        self.fetch.pages[search_key('2026-12-04')] = search_json([
            ('reply-9@example.org', ts(2026, 12, 5, 12, 5, 0),
             'Re: BUG #19999: it crashes', 'Ada Example <ada@example.org>'),
            ('new-1@example.org', ts(2026, 12, 5, 12, 6, 0),
             'A brand new thread', 'Cy Example <cy@example.org>')])
        self.stall()
        self.src.sync()
        rows = self.app.topics(pending=True)
        self.assertEqual(sorted((t['subject'], t.get('pending', False))
                                for t in rows), [
            ('A brand new thread', True),
            ('BUG #19999: it crashes', False),
            ('Odd behaviour of foo', False)])

    def test_next_sync_asks_for_a_day_back_and_reads_only_new_threads(self):
        self.src.sync()
        self.fetch.calls[:] = []
        self.now[0] = NOW + 600
        reply = 'reply-9@example.org'
        self.fetch.pages[search_key('2026-12-04')] = search_json([
            (FIX2, ts(2026, 12, 4, 11, 0, 0), 's', 'f'),
            (reply, ts(2026, 12, 5, 12, 5, 0), 's', 'f')])
        self.fetch.pages[thread_key(reply)] = mbox(*(THREAD + [mail(
            reply, 'Ada Example <ada@example.org>',
            'Sat, 05 Dec 2026 12:05:00 +0000', 'Re: BUG #19999: it crashes',
            'Works for me.', FIX2)]))
        self.assertIsNone(self.src.sync()['error'])
        self.assertEqual(self.paths(), [
            '/m/pgsql-bugs/?q=after:2026-12-04&format=json&limit=1000&o=0',
            '/m/pgsql-bugs/reply-9@example.org/t.mbox.gz'])
        d = self.app.topic('bug-19999')
        self.assertEqual((len(d['messages']), d['messages'][3]['reply_to']),
                         (4, 3))

    def test_a_long_list_comes_in_pages(self):
        first = [(FIX2, ts(2026, 12, 4, 11, 0, 0), 's', 'f'),
                 (REPORT, ts(2026, 12, 4, 9, 15, 0), 's', 'f')]
        self.fetch.pages[search_key('2026-11-05')] = search_json(first, True)
        self.fetch.pages[search_key('2026-11-05', 2)] = search_json(
            [(OTHER, ts(2026, 12, 5, 8, 0, 0), 's', 'f')])
        self.assertIsNone(self.src.sync()['error'])
        self.assertEqual(self.paths()[:2], [
            '/m/pgsql-bugs/?q=after:2026-11-05&format=json&limit=1000&o=0',
            '/m/pgsql-bugs/?q=after:2026-11-05&format=json&limit=1000&o=2'])
        self.assertEqual(len(self.app.topics()), 2)

    def test_what_can_go_wrong(self):
        good = self.fetch.pages[search_key('2026-11-05')]
        for bad in ('<html>maintenance</html>', '{"results": "soon"}',
                    '{"total": 3}', '{"results": [{"subject": "x"}]}'):
            self.fetch.pages[search_key('2026-11-05')] = bad
            st = self.src.sync()
            self.assertIn('API may have changed', st['error'], bad)
        self.assertEqual(self.app.topics(), [])
        self.fetch.pages[search_key('2026-11-05')] = good
        self.fetch.pages[thread_key(OTHER)] = b'<html>gone</html>'
        st = self.src.sync()
        self.assertIn('no mail found in the thread', st['error'])
        self.assertEqual([t['name'] for t in self.app.topics()],
                         ['bug-19999'])
        self.fetch.down = True
        self.now[0] = NOW + 60
        st = self.src.sync()
        self.assertIn('could not reach', st['error'])
        self.assertEqual(len(self.app.topics()), 1)

    def test_open_a_bug_by_number(self):
        key = DDX + '/m/pgsql-bugs/?q=intitle:19999&format=json&limit=200'
        self.fetch.pages[key] = search_json([
            (FIX2, 3, 'Re: BUG #19999: it crashes', 'f'),
            ('unrelated@example.org', 2, 'Version 19999 of my patch', 'f'),
            (REPORT, 1, 'BUG #19999: it crashes', 'f')])
        self.assertEqual(self.app.open_ref('BUG #19999'),
                         {'topic': 'bug-19999'})
        self.assertEqual(self.paths(), [
            '/m/pgsql-bugs/?q=intitle:19999&format=json&limit=200',
            '/m/pgsql-bugs/19999-aaaa@postgresql.org/t.mbox.gz'])
        self.fetch.pages[DDX + '/m/pgsql-bugs/?q=intitle:12345&format=json'
                         '&limit=200'] = search_json(
            [('x@example.org', 1, 'Port 12345 is taken', 'f')])
        with self.assertRaises(NotFound):
            self.app.open_ref('12345')

    def test_a_patch_file_that_went_missing_is_read_again(self):
        self.src.sync()
        ps = self.app.patchset('bug-19999', 'v1')
        rel = ps['set']['files'][0]
        path = self.src.patch_file('bug-19999', rel)
        os.remove(path)
        self.fetch.calls[:] = []
        self.assertEqual(self.src.patch_file('bug-19999', rel), path)
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(self.paths(),
                         ['/m/pgsql-bugs/fix-1@example.org/t.mbox.gz'])
        # the same cache opened with the other source says what to do
        os.remove(path)
        other = self.source(archive='postgresql.org')
        with self.assertRaises(Error) as cm:
            other.patch_file('bug-19999', rel)
        self.assertIn('pg.ddx.io', str(cm.exception))
        with self.assertRaises(Error):
            self.source(archive='example.org')

    def test_two_lists_share_one_pace_and_one_name(self):
        hackers = MailSource(self.tmp.name, 'pgsql-hackers',
                             fetcher=self.fetch, now=lambda: self.now[0],
                             archive='pg.ddx.io')
        app = App(Lists([self.src, hackers]))
        # hackers shows a week; the bug thread was sent there too
        self.fetch.pages[search_key('2026-11-28', 0, 'pgsql-hackers')] = \
            search_json([(FIX, ts(2026, 12, 4, 10, 0, 0), 's', 'f')])
        self.fetch.pages[thread_key(FIX, 'pgsql-hackers')] = mbox(*THREAD)
        self.src.sync()
        self.assertIsNone(hackers.sync()['error'])
        self.assertEqual([t['name'] for t in app.topics(None,
                                                        'pgsql-hackers')],
                         ['bug-19999'])
        self.assertEqual(app.src.archive, 'pg.ddx.io')


class SyncAsksCommitFestTest(DdxBase):
    def test_committed_threads_leave_the_list_with_the_sync(self):
        self.fetch.pages[DDX + '/api/v2/related?ref=' + REPORT] = json.dumps(
            {'related': {'commitfest': [
                {'title': 'Fix the crash (Committed)',
                 'relations': ['commitfest-link'],
                 'url': 'https://commitfest.postgresql.org/55/5924/'}]}})
        st = self.src.sync()
        self.assertEqual((st['error'], st['state'], st['phase']),
                         (None, 'idle', ''))
        rows = {t['subject']: (t['mark'], t['mark_auto'])
                for t in self.app.topics()}
        self.assertEqual(rows, {
            'BUG #19999: it crashes': ('committed', True),
            'Odd behaviour of foo': (None, False)})
        related = '/api/v2/related?ref=19999-aaaa@postgresql.org'

        def sync_at(seconds, day, rows=()):
            # day: what the search is asked for, a day before the last sync
            self.fetch.calls[:] = []
            self.now[0] = NOW + seconds
            self.fetch.pages[search_key(day)] = search_json(list(rows))
            self.assertIsNone(self.src.sync()['error'])
            return self.paths()

        # not asked again the same day, nor the next day while the thread
        # is quiet
        self.assertNotIn(related, sync_at(600, '2026-12-04'))
        self.assertNotIn(related, sync_at(90000, '2026-12-04'))
        # new mail in it (a commit comes with a mail): asked again
        reply = 'pushed-1@example.org'
        self.fetch.pages[thread_key(reply)] = mbox(*(THREAD + [mail(
            reply, 'Cy Committer <cy@example.org>',
            'Sun, 06 Dec 2026 13:10:00 +0000', 'Re: BUG #19999: it crashes',
            'Pushed.', FIX2)]))
        self.assertEqual(sync_at(2 * 86400, '2026-12-05', [
            (reply, ts(2026, 12, 6, 13, 10, 0), 's', 'f')])[-1], related)
        # and once a week in any case
        self.assertNotIn(related, sync_at(5 * 86400, '2026-12-06'))
        self.assertEqual(sync_at(10 * 86400, '2026-12-09')[-1], related)

    def test_an_outage_there_does_not_undo_the_sync(self):
        real_get = self.fetch.get

        def get(path, limit=None, host=None):
            if path.startswith('/api/v2/related'):
                raise FetchError('could not reach pg.ddx.io: reset', True)
            return real_get(path, limit, host)

        self.fetch.get = get
        st = self.src.sync()
        self.assertIn('could not reach', st['error'])
        # the threads were read: that part counts as done
        self.assertEqual((st['synced_at'], st['threads']), (NOW, 2))
        self.assertEqual(len(self.app.topics()), 2)
        # an entry that cannot be read for another reason is not an error
        self.fetch.get = real_get
        del self.fetch.pages[DDX + '/api/v2/related?ref=' + REPORT]
        self.now[0] = NOW + 60
        self.fetch.pages[search_key('2026-12-04')] = search_json([])
        self.assertIsNone(self.src.sync()['error'])

    def test_the_other_source_and_a_bare_source_ask_nothing(self):
        self.fetch.calls[:] = []
        bare = self.source()            # no App around it
        self.assertIsNone(bare.cf_hook)
        self.assertIsNone(bare.sync()['error'])
        self.assertFalse([c for c in self.fetch.calls if '/api/v2/' in c])


class DdxCommitFestTest(DdxBase):
    def setUp(self):
        DdxBase.setUp(self)
        self.src.cf_hook = None         # these tests ask by hand
        self.src.sync()
        self.fetch.calls[:] = []
        self.key = DDX + '/api/v2/related?ref=' + REPORT
        self.fetch.pages[self.key] = json.dumps({
            'partial': False, 'related': {'docs': [], 'git': [], 'commitfest': [
                {'title': 'Fix the crash (really) (Needs review)',
                 'url': 'https://commitfest.postgresql.org/55/5924/',
                 'relations': ['commitfest-link', 'mentions-identifier'],
                 'evidence': 'the entry tracks this thread'},
                {'title': 'No status here', 'relations': ['commitfest-link'],
                 'url': 'https://commitfest.postgresql.org/patch/6001/'},
                # about the same thing, but another patch: not this thread's
                {'title': 'Another crash fix (Committed)', 'score': 0.7,
                 'relations': ['mentions-identifier'],
                 'url': 'https://commitfest.postgresql.org/54/5001/'},
                {'title': 'No relations given (Committed)',
                 'url': 'https://commitfest.postgresql.org/54/5002/'},
                {'title': 'Elsewhere (Committed)',
                 'relations': ['commitfest-link'],
                 'url': 'https://example.org/55/7/'}]}})

    def test_asked_once_when_a_thread_is_opened(self):
        d = self.app.topic('bug-19999')
        self.assertEqual((d['cf'], d['cf_asked']), ([], False))
        got = self.app.cf_lookup('bug-19999')
        self.assertEqual([(e['id'], e['name'], e['status'], e['cf'],
                           e['via'], e['url']) for e in got], [
            (5924, 'Fix the crash (really)', 'Needs review', 'CommitFest 55',
             'index', 'https://commitfest.postgresql.org/patch/5924/'),
            (6001, 'No status here', '', '', 'index',
             'https://commitfest.postgresql.org/patch/6001/')])
        # found by Message-ID: no second question
        self.assertEqual(self.paths(), [
            '/api/v2/related?ref=19999-aaaa@postgresql.org'])
        d = self.app.topic('bug-19999')
        self.assertEqual(([e['id'] for e in d['cf']], d['cf_asked']),
                         ([5924, 6001], True))
        row = next(t for t in self.app.topics() if t['name'] == 'bug-19999')
        self.assertEqual(row['cf'], [5924, 6001])
        # not again today, and it is on disk for the next start
        self.app.cf_lookup('bug-19999')
        App(self.source()).cf_lookup('bug-19999')
        self.assertEqual(len(self.fetch.calls), 1)
        # tomorrow the state may have moved
        self.now[0] = NOW + 90000
        self.fetch.pages[self.key] = json.dumps({'related': {'commitfest': [
            {'title': 'Fix the crash (really) (Committed)',
             'relations': ['commitfest-link'],
             'url': 'https://commitfest.postgresql.org/55/5924/'}]}})
        self.assertEqual(self.app.cf_lookup('bug-19999')[0]['status'],
                         'Committed')
        self.assertEqual(len(self.fetch.calls), 2)

    def answer(self, *entries):
        self.fetch.pages[self.key] = json.dumps({'related': {'commitfest': [
            {'title': '%s (%s)' % (name, status), 'relations': rel,
             'url': 'https://commitfest.postgresql.org/55/%d/' % n}
            for n, name, status, rel in entries]}})

    def row(self, name='bug-19999'):
        return next(t for t in self.app.topics() if t['name'] == name)

    def test_a_committed_entry_sets_the_thread_aside(self):
        link = ['commitfest-link']
        self.answer((5924, 'Fix the crash', 'Committed', link),
                    (5001, 'Another crash fix', 'Committed', ['similar']))
        self.assertEqual((self.row()['mark'], self.row()['mark_auto']),
                         (None, False))
        self.app.cf_lookup('bug-19999')
        self.assertEqual((self.row()['mark'], self.row()['mark_auto']),
                         ('committed', True))
        d = self.app.topic('bug-19999')
        self.assertEqual((d['mark'], d['mark_auto']), ('committed', True))
        r = tools.handle(self.app, {
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'list_topics', 'arguments': {}}})['result']
        self.assertNotIn('bug-19999', [x['name'] for x in json.loads(
            r['content'][0]['text'])['topics']])
        # put back by hand: it stays, also when the entry is looked at again
        self.app.set_mark('bug-19999', None)
        self.assertEqual((self.row()['mark'], self.row()['mark_auto']),
                         (None, False))
        self.now[0] = NOW + 90000
        self.app.cf_lookup('bug-19999')
        self.assertIsNone(self.row()['mark'])
        self.assertIsNone(self.app.topic('bug-19999')['mark'])
        # what the user says counts over what the CommitFest says
        self.app.set_mark('bug-19999', 'ignored')
        self.assertEqual((self.row()['mark'], self.row()['mark_auto']),
                         ('ignored', False))

    def test_what_does_not_set_a_thread_aside(self):
        link = ['commitfest-link']
        # one of its two entries is still open
        self.answer((5924, 'Fix the crash', 'Committed', link),
                    (5925, 'Fix the crash, part 2', 'Needs review', link))
        self.app.cf_lookup('bug-19999')
        self.assertIsNone(self.row()['mark'])
        # an entry that is only about the same thing
        self.now[0] = NOW + 90000
        self.answer((5001, 'Another crash fix', 'Committed', ['similar']))
        self.app.cf.idx['entries'].clear()
        self.app.cf._by_msgid = None
        self.app.cf_lookup('bug-19999')
        self.assertEqual((self.app.topic('bug-19999')['cf'],
                          self.row()['mark']), ([], None))
        # an entry a mail merely links to, though it is Committed
        other = next(t['name'] for t in self.app.topics()
                     if t['name'] != 'bug-19999')
        self.fetch.pages[DDX + '/api/v2/related?ref=' + OTHER] = \
            '{"related": {"commitfest": []}}'
        self.fetch.pages[DDX + '/api/v2/commitfest/search?cf=current&limit=20'
                         '&q=' + quote('odd behaviour of foo')] = json.dumps(
            {'results': [{'cf_id': 4460, 'title': 'Row pattern recognition',
                          'status': 'Committed', 'cf_name': 'PG20-4'}]})
        self.assertEqual([(e['id'], e['status'], e['via'])
                          for e in self.app.cf_lookup(other)],
                         [(4460, 'Committed', 'mail')])
        self.assertIsNone(self.row(other)['mark'])
        self.assertIsNone(self.app.topic(other)['mark'])
        # and a thread nobody put aside can simply be put back
        self.app.set_mark(other, None)
        self.assertEqual(self.app.store.marks(), {})

    def test_answers_from_before_the_fix_are_dropped(self):
        # 0.6.0 tied every related entry to the thread and wrote no version
        path = os.path.join(self.tmp.name, 'commitfest', 'index.json')
        os.makedirs(os.path.dirname(path))
        with open(path, 'w') as f:
            json.dump({'entries': {
                '5924': {'id': 5924, 'name': 'Fix the crash (really)',
                         'status': 'Needs review', 'threads': [REPORT]},
                '5001': {'id': 5001, 'name': 'Another crash fix',
                         'status': 'Committed', 'threads': [REPORT]},
                '4237': {'id': 4237, 'name': 'From the entry pages',
                         'status': 'x', 'threads': ['other@example.org']}},
                'asked': {REPORT: NOW}, 'synced_at': NOW}, f)
        app = App(self.source())
        self.assertEqual(app.topic('bug-19999')['cf'], [])
        self.assertFalse(app.topic('bug-19999')['cf_asked'])
        # what the entry pages said is kept
        self.assertEqual(app.cf.lookup(['other@example.org'])[0]['id'], 4237)
        self.assertEqual([e['id'] for e in app.cf_lookup('bug-19999')],
                         [5924, 6001])

    def test_a_new_entry_is_found_by_its_title(self):
        # the archive knows the entry but has not tied it to the thread
        self.fetch.pages[self.key] = '{"related": {"commitfest": []}}'
        search = (DDX + '/api/v2/commitfest/search?cf=current&limit=20&q=' +
                  quote('it crashes badly on standby'))
        other = next(t['name'] for t in self.app.topics()
                     if t['name'] != 'bug-19999')
        row = self.src.idx['threads']['bug-19999']
        row['subject'] = 'BUG #19999: It crashes, badly, on standby'
        th = self.src._thread('bug-19999')
        th['subject'] = row['subject']
        self.fetch.pages[search] = json.dumps({'results': [
            {'cf_id': 7798, 'title': 'It crashes badly on standby',
             'status': 'Needs review', 'cf_name': 'PG20-4'},
            {'cf_id': 7001, 'title': 'It crashes badly on standby too',
             'status': 'Needs review', 'cf_name': 'PG20-4'},
            {'cf_id': 7002, 'title': 'Crashes on standby',
             'status': 'Committed', 'cf_name': 'PG20-4'},
            # the bug number settles it, whatever else the title says
            {'cf_id': 7003, 'title': 'BUG #19999: crash (shorter title)',
             'status': 'Needs review', 'cf_name': 'PG20-4'},
            {'cf_id': 7004, 'title': 'BUG #18888: It crashes badly on standby',
             'status': 'Needs review', 'cf_name': 'PG20-4'}]})
        got = self.app.cf_lookup('bug-19999')
        # the same title or the same bug only, and it says how it was found
        self.assertEqual([(e['id'], e['name'], e['status'], e['cf'],
                           e['via']) for e in got], [
            (7798, 'It crashes badly on standby', 'Needs review', 'PG20-4',
             'title'),
            (7003, 'BUG #19999: crash (shorter title)', 'Needs review',
             'PG20-4', 'title')])
        c = self.app.cf
        self.assertTrue(c._same('Re: It crashes, badly', 'it crashes badly'))
        self.assertFalse(c._same('It crashes badly', 'It crashes badly too'))
        self.assertFalse(c._same('BUG #1: same words', 'BUG #2: same words'))
        self.assertEqual(self.paths(), [
            '/api/v2/related?ref=19999-aaaa@postgresql.org',
            '/api/v2/commitfest/search?cf=current&limit=20&q=' +
            quote('it crashes badly on standby')])
        # the same answer names an entry that a mail only linked to; a
        # search that answers nonsense is not an error
        self.fetch.calls[:] = []
        self.fetch.pages[DDX + '/api/v2/related?ref=' + OTHER] = \
            '{"related": {"commitfest": []}}'
        key = (DDX + '/api/v2/commitfest/search?cf=current&limit=20&q=' +
               quote('odd behaviour of foo'))
        self.fetch.pages[key] = '<html>'
        self.assertEqual([(e['id'], e['name'], e['via'])
                          for e in self.app.cf_lookup(other)],
                         [(4460, '', 'mail')])
        self.assertEqual(len(self.fetch.calls), 2)
        self.now[0] = NOW + 90000
        self.fetch.pages[key] = json.dumps({'results': [
            {'cf_id': 4460, 'title': 'Row pattern recognition',
             'status': 'Needs review', 'cf_name': 'PG20-4'},
            {'cf_id': 4461, 'title': 'Something else',
             'status': 'Needs review', 'cf_name': 'PG20-4'}]})
        self.assertEqual([(e['id'], e['name'], e['status'], e['via'])
                          for e in self.app.cf_lookup(other)],
                         [(4460, 'Row pattern recognition', 'Needs review',
                           'mail')])
        self.assertEqual(self.app.cf._title_key('Re: BUG #7: Fix  the-thing!'),
                         'fix the thing')

    def test_what_can_go_wrong(self):
        self.fetch.pages[self.key] = '{"related": {"git": []}}'
        with self.assertRaises(FetchError) as cm:
            self.app.cf_lookup('bug-19999')
        self.assertIn('API may have changed', str(cm.exception))
        self.assertFalse(self.app.topic('bug-19999')['cf_asked'])
        with self.assertRaises(NotFound):
            self.app.cf_lookup('bug-1')
        # offline, and with the other source, nobody is asked
        self.fetch.calls[:] = []
        off = App(self.source(offline=True))
        self.assertEqual(off.cf_lookup('bug-19999'), [])
        pg = App(self.source(archive='postgresql.org'))
        self.assertEqual(pg.cf_lookup('bug-19999'), [])
        self.assertTrue(pg.topic('bug-19999')['cf_asked'])
        self.assertEqual(self.fetch.calls, [])

    def test_http(self):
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
            self.assertEqual(req('/api/config')[1]['archive'], 'pg.ddx.io')
            # the page reloads itself when this differs from what it loaded
            self.assertEqual(req('/api/rev')[1]['version'], __version__)
            code, cf = req('/api/cf/lookup', {'topic': 'bug-19999'})
            self.assertEqual((code, [e['id'] for e in cf]),
                             (200, [5924, 6001]))
            self.assertEqual(req('/api/cf/lookup', {'topic': 'nope'})[0], 404)
            self.fetch.down = True
            other = next(t['name'] for t in self.app.topics()
                         if t['name'] != 'bug-19999')
            code, out = req('/api/cf/lookup', {'topic': other})
            self.assertEqual(code, 502)
            self.assertIn('could not reach', out['error'])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()
