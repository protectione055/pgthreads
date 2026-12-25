"""pg.ddx.io as the archive: search for what is new, threads as mbox.

The mails here are made up, in the shape the archive serves them.

Run with: python3 -m unittest discover -s tests
"""

import calendar
import gzip
import http.client
import io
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
from unittest import mock
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import NOW, PATCH_V1, PATCH_V2, FakeFetcher, StreamResp  # noqa: E402
from pgthreads import __version__, tools                    # noqa: E402
from pgthreads.app import App                               # noqa: E402
from pgthreads.maillist import (CHUNK_SIZE, MAX_BULK_PAGES,  # noqa: E402
                                PARSE_BATCH, USER_AGENT, Fetcher, FetchError,
                                Lists, MailSource, _bg_fetch, parse_mail,
                                parse_thread_mbox)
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


def bulk_key(day, offset=0, list_name='pgsql-bugs'):
    return '%s/m/%s/?q=after:%s&x=m&o=%d' % (DDX, list_name, day, offset)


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

    def test_on_batch_emits_deduplicated_batches(self):
        mails = [mail('m%d@example.org' % i, 'A <a@example.org>',
                      'Fri, 04 Dec 2026 09:00:00 +0000', 'S%d' % i, 'body')
                 for i in range(PARSE_BATCH * 2 + 5)]
        # include a duplicate and an invalid mail without Message-ID
        invalid = b'From x Fri Dec  4 09:00:00 2026\nSubject: no id\n\nb\n\n'
        raw = mbox(mails[0], invalid, *mails)
        batches = []
        parsed = parse_thread_mbox(raw, on_batch=lambda b: batches.append(
            [m['msgid'] for m in b]))
        self.assertEqual([len(b) for b in batches],
                         [PARSE_BATCH, PARSE_BATCH, 5])
        self.assertEqual(len(parsed['messages']), PARSE_BATCH * 2 + 5)
        self.assertEqual(
            [m for b in batches for m in b],
            ['m%d@example.org' % i for i in range(PARSE_BATCH * 2 + 5)])


class PaceTest(unittest.TestCase):
    class Resp:
        def __init__(self, body=b'ok', headers=None):
            self.body = body
            self.headers = headers or {}

        def read(self, n):
            return self.body[:n]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def make(self, answers, body=b'ok', headers=None):
        self.slept, self.asked, self.t = [], [], [0.0]

        def opener(req, timeout=None):
            self.asked.append(req)
            self.t[0] += 0.1
            code = answers.pop(0) if answers else 200
            if code != 200:
                raise urllib.error.HTTPError(
                    req.full_url, code, 'x',
                    {'Retry-After': '7'} if code == 429 else {}, None)
            return self.Resp(body, headers)

        def sleep(s):
            self.slept.append(s)
            self.t[0] += s

        return Fetcher(1, opener=opener, clock=lambda: self.t[0], sleep=sleep)

    def test_ddx_cheap_paths_at_four_per_second_and_heavy_serial(self):
        f = self.make([])
        f.get('/m/pgsql-bugs/x@y/t.mbox.gz', host='pg.ddx.io')
        f.get('/m/pgsql-bugs/z@y/t.mbox.gz', host='pg.ddx.io')
        f.get('/message-id/flat/x%40y')
        f.get('/message-id/flat/z%40y')
        # 0.25s start-to-start on pg.ddx.io cheap paths (0.1s elapsed in
        # opener -> 0.15s wait), no cross-host wait for www.postgresql.org,
        # then 1.0s end-to-start before the next pg.org request
        self.assertEqual(len(self.slept), 2)
        self.assertAlmostEqual(self.slept[0], 0.15)
        self.assertAlmostEqual(self.slept[1], 1.0)
        self.assertEqual(f.count, 4)
        # heavy paths on pg.ddx.io stay serial at >= 1.0s end-to-start
        self.slept.clear()
        f.get('/m/pgsql-bugs/?q=after:2026-12-01&x=m', host='pg.ddx.io')
        f.get('/m/pgsql-bugs/?q=after:2026-12-01&x=m&o=1000', host='pg.ddx.io')
        self.assertEqual(len(self.slept), 1)
        self.assertAlmostEqual(self.slept[0], 1.0)
        r = self.asked[0]
        hdrs = dict(r.header_items())
        self.assertEqual((r.get_method(), r.data), ('GET', None))
        self.assertEqual(hdrs['User-agent'], USER_AGENT)
        self.assertIn('https://github.com/protectione055/pgthreads',
                      hdrs['User-agent'])
        self.assertNotIn('@', hdrs['User-agent'])
        self.assertEqual(hdrs['Accept-encoding'], 'gzip')

    def test_ddx_allows_concurrent_in_flight_requests(self):
        started = threading.Event()
        release = threading.Event()
        in_flight = [0]
        peak = [0]
        lock = threading.Lock()

        def opener(req, timeout=None):
            with lock:
                in_flight[0] += 1
                peak[0] = max(peak[0], in_flight[0])
                if in_flight[0] >= 4:
                    started.set()
            release.wait(2.0)
            with lock:
                in_flight[0] -= 1
            return self.Resp()

        now = [0.0]

        def clock():
            with lock:
                return now[0]

        def sleep(s):
            with lock:
                now[0] += s

        f = Fetcher(1, opener=opener, clock=clock, sleep=sleep)
        threads = [threading.Thread(
            target=f.get, args=('/m/pgsql-bugs/m%d@y/t.mbox.gz' % i,),
            kwargs={'host': 'pg.ddx.io'}) for i in range(6)]
        for t in threads:
            t.start()
        self.assertTrue(started.wait(2.0))
        release.set()
        for t in threads:
            t.join(2.0)
        # capped at 4 in flight even with 6 callers
        self.assertEqual(peak[0], 4)
        self.assertEqual(f.count, 6)

    def test_ddx_foreground_preempts_queued_background_waiters(self):
        lock = threading.Lock()
        t = [0.0]
        order = []
        bg_queued = threading.Event()
        bg_entered = [0]
        bg_woke = set()
        fg_queued = threading.Event()
        fg_done = threading.Event()

        def clock():
            with lock:
                return t[0]

        def sleep(s):
            name = threading.current_thread().name
            if name.startswith('bg-'):
                first = False
                with lock:
                    if name not in bg_woke:
                        bg_woke.add(name)
                        first = True
                        bg_entered[0] += 1
                        if bg_entered[0] == 3:
                            bg_queued.set()
                if first:
                    fg_queued.wait(2.0)
                    # Wake BG slightly ahead of FG so priority is enforced by
                    # the waiter queue, not wakeup luck.
                    with lock:
                        t[0] = max(t[0], 0.25)
                else:
                    fg_done.wait(2.0)
                    with lock:
                        t[0] += s
            else:
                fg_queued.set()
                threading.Event().wait(0.02)
                with lock:
                    t[0] = max(t[0], 0.25)

        def opener(req, timeout=None):
            with lock:
                order.append(req.selector)
            if req.selector == '/fg':
                fg_done.set()
            return self.Resp()

        f = Fetcher(1, opener=opener, clock=clock, sleep=sleep)
        # Prime slot 0 so _next_at == 0.25
        f.get('/init', host='pg.ddx.io')
        order.clear()

        def run_bg(i):
            with _bg_fetch(f):
                f.get('/bg-%d' % i, host='pg.ddx.io')

        bgs = [threading.Thread(name='bg-%d' % i, target=run_bg, args=(i,))
               for i in range(3)]
        for th in bgs:
            th.start()
        self.assertTrue(bg_queued.wait(2.0))
        fg = threading.Thread(name='fg', target=f.get, args=('/fg',),
                              kwargs={'host': 'pg.ddx.io'})
        fg.start()
        fg.join(2.0)
        for th in bgs:
            th.join(2.0)
        self.assertFalse(fg.is_alive())
        self.assertFalse(any(th.is_alive() for th in bgs))
        self.assertEqual(order[0], '/fg')
        self.assertEqual(len(order), 4)
        self.assertEqual(f.count, 5)
        self.assertFalse(f._waiters[('pg.ddx.io', 'cheap')])

    def test_ddx_background_waiters_are_fifo_fair(self):
        lock = threading.Lock()
        t = [0.0]
        order = []
        sent_first = threading.Event()
        w1_waiting = threading.Event()
        w2_waiting = threading.Event()
        w0_reentered = threading.Event()
        others_done = threading.Event()
        w0_woke = [False]

        def clock():
            with lock:
                return t[0]

        def sleep(s):
            name = threading.current_thread().name
            if name == 'bg-1' and not w1_waiting.is_set():
                w1_waiting.set()
                w0_reentered.wait(2.0)
                with lock:
                    t[0] = max(t[0], 0.25)
            elif name == 'bg-2' and not w2_waiting.is_set():
                w2_waiting.set()
                w0_reentered.wait(2.0)
                with lock:
                    t[0] = max(t[0], 0.25)
            elif name == 'bg-0' and not w0_woke[0]:
                w0_woke[0] = True
                w0_reentered.set()
                with lock:
                    t[0] = max(t[0], 0.25)
            elif name == 'bg-0':
                # Wait for bg-1 and bg-2 to actually enter opener so GIL
                # scheduling between lock release and opener cannot invert
                # order[] after bg-0 already lost the queue check.
                others_done.wait(2.0)
                with lock:
                    t[0] += s
            else:
                with lock:
                    t[0] += s

        def opener(req, timeout=None):
            with lock:
                order.append(req.selector)
                if len(order) == 3 and req.selector != '/bg-0-b':
                    others_done.set()
            if req.selector == '/bg-0-a':
                sent_first.set()
                w1_waiting.wait(2.0)
                w2_waiting.wait(2.0)
                with lock:
                    t[0] = 0.08
            return self.Resp()

        f = Fetcher(1, opener=opener, clock=clock, sleep=sleep)

        def run_w0():
            with _bg_fetch(f):
                f.get('/bg-0-a', host='pg.ddx.io')
                f.get('/bg-0-b', host='pg.ddx.io')

        def run_other(i):
            sent_first.wait(2.0)
            with _bg_fetch(f):
                f.get('/bg-%d' % i, host='pg.ddx.io')

        t0 = threading.Thread(name='bg-0', target=run_w0)
        t1 = threading.Thread(name='bg-1', target=run_other, args=(1,))
        t2 = threading.Thread(name='bg-2', target=run_other, args=(2,))
        for th in (t0, t1, t2):
            th.start()
        for th in (t0, t1, t2):
            th.join(2.0)
        self.assertFalse(any(th.is_alive() for th in (t0, t1, t2)))
        # bg-0 finishes early and re-enters before t=0.25, yet must go behind
        # the already-waiting bg-1 and bg-2 (strict FIFO).
        self.assertEqual(order[0], '/bg-0-a')
        self.assertEqual(order[-1], '/bg-0-b')
        self.assertEqual(sorted(order[1:3]), ['/bg-1', '/bg-2'])
        self.assertFalse(f._waiters[('pg.ddx.io', 'cheap')])

    def test_gzip_response_is_decompressed(self):
        f = self.make([], body=gzip.compress(b'hello gzip'),
                      headers={'Content-Encoding': 'gzip'})
        self.assertEqual(f.get('/m/pgsql-bugs/info.json', host='pg.ddx.io'),
                         b'hello gzip')
        f = self.make([], body=b'\x1f\x8bnot gzip',
                      headers={'Content-Encoding': 'gzip'})
        with self.assertRaises(FetchError):
            f.get('/m/pgsql-bugs/info.json', host='pg.ddx.io')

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

    def test_concurrent_request_rechecks_shared_429_backoff(self):
        lock = threading.Lock()
        t = [0.0]
        sent = []
        a_sent = threading.Event()
        b_sleeping = threading.Event()
        a_got_429 = threading.Event()
        b_rechecked = threading.Event()
        a_failed = [False]
        b_sleeps = []

        def clock():
            with lock:
                return t[0]

        def sleep(s):
            name = threading.current_thread().name
            if name == 'worker-b' and not b_sleeping.is_set():
                b_sleeps.append(s)
                b_sleeping.set()
                a_got_429.wait(2.0)
                with lock:
                    t[0] = max(t[0], 0.25)
            elif name == 'worker-a' and not a_got_429.is_set():
                a_got_429.set()
                b_rechecked.wait(2.0)
                with lock:
                    t[0] = max(t[0], 10.05)
            elif name == 'worker-b' and not b_rechecked.is_set():
                b_rechecked.set()
                b_sleeps.append(s)
                with lock:
                    t[0] = max(t[0], 10.05)
            else:
                with lock:
                    t[0] += s

        def opener(req, timeout=None):
            with lock:
                sent.append((req.selector, t[0]))
            if req.selector == '/a' and not a_failed[0]:
                a_failed[0] = True
                a_sent.set()
                b_sleeping.wait(2.0)
                with lock:
                    t[0] = 0.05
                raise urllib.error.HTTPError(
                    req.full_url, 429, 'too many', {'Retry-After': '7'}, None)
            return self.Resp()

        f = Fetcher(1, opener=opener, clock=clock, sleep=sleep)
        ta = threading.Thread(
            name='worker-a', target=f.get, args=('/a',),
            kwargs={'host': 'pg.ddx.io'})
        tb = threading.Thread(
            name='worker-b', target=f.get, args=('/b',),
            kwargs={'host': 'pg.ddx.io'})
        ta.start()
        self.assertTrue(a_sent.wait(2.0))
        tb.start()
        ta.join(2.0)
        tb.join(2.0)
        self.assertFalse(ta.is_alive())
        self.assertFalse(tb.is_alive())
        self.assertEqual(b_sleeps, [0.25, 9.8])
        after = [ts for path, ts in sent if not (path == '/a' and ts == 0.0)]
        self.assertEqual(len(after), 2)
        self.assertGreaterEqual(min(after), 10.05)
        self.assertAlmostEqual(max(after) - min(after), 0.25)

    def test_final_429_updates_shared_backoff(self):
        f = self.make([429] * 4 + [200])
        with self.assertRaises(FetchError) as cm:
            f.get('/m/pgsql-bugs/a.json', host='pg.ddx.io')
        self.assertTrue(cm.exception.transient)
        self.assertEqual(len(self.asked), 4)
        self.slept.clear()
        self.assertEqual(f.get('/m/pgsql-bugs/b.json', host='pg.ddx.io'),
                         b'ok')
        self.assertEqual(len(self.slept), 1)
        self.assertAlmostEqual(self.slept[0], 40.0)

    def test_keepalive_pool_only_reuses_fully_read_responses(self):
        class MemSock:
            def __init__(self, raw):
                self.buf = io.BytesIO(raw)
                self.closed = False

            def makefile(self, mode):
                return self.buf

            def sendall(self, data):
                pass

            def close(self):
                self.closed = True

        conns = []
        responses = [
            b'HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n0123456789',
            b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok',
            b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok',
        ]

        class MemConn(http.client.HTTPConnection):
            def __init__(self, host, timeout=None, context=None):
                super().__init__(host, timeout=timeout)
                self.mem_sock = MemSock(responses.pop(0))
                self.sock = self.mem_sock
                conns.append(self)

            def connect(self):
                pass

        t = [0.0]
        f = Fetcher(1, clock=lambda: t[0],
                    sleep=lambda s: t.__setitem__(0, t[0] + s))
        f._use_proxy = False
        with mock.patch('http.client.HTTPSConnection', MemConn):
            # oversized keep-alive response is read partially -> closed, not pooled
            with self.assertRaises(FetchError) as cm:
                f.get('/x', limit=3, host='pg.ddx.io')
            self.assertIn('larger than 3 bytes', str(cm.exception))
            self.assertTrue(f._pools['pg.ddx.io'].empty())
            self.assertTrue(conns[0].mem_sock.closed)

            # next normal request gets a fresh connection and is pooled on completion
            self.assertEqual(f.get('/y', limit=10, host='pg.ddx.io'), b'ok')
            self.assertEqual(f._pools['pg.ddx.io'].qsize(), 1)
            self.assertEqual(len(conns), 2)
            self.assertFalse(conns[1].mem_sock.closed)

            # subsequent request reuses the pooled connection (second response
            # appended to the same socket buffer)
            conns[1].mem_sock.buf = io.BytesIO(responses.pop(0))
            self.assertEqual(f.get('/z', limit=10, host='pg.ddx.io'), b'ok')
            self.assertEqual(len(conns), 2)
            self.assertEqual(f._pools['pg.ddx.io'].qsize(), 1)

    def test_opener_streaming_progress_throttle_and_read1_fallback(self):
        body = b'a' * (CHUNK_SIZE * 2 + 100)
        clock = [0.0]
        read_sizes = []
        used = []

        class SpyResp(StreamResp):
            def _read1(self, n=-1):
                used.append('read1')
                read_sizes.append(n)
                clock[0] += 0.1
                return self._next(n)

            def read(self, n=-1):
                used.append('read')
                read_sizes.append(n)
                clock[0] += 0.1
                return self._next(n)

        def opener(req, timeout=None):
            return SpyResp(body, headers={'Content-Length': str(len(body))},
                           chunk=CHUNK_SIZE)

        events = []
        f = Fetcher(1, opener=opener, clock=lambda: clock[0],
                    sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        data, _hdrs = f.get_with_headers(
            '/m/pgsql-bugs/?q=after:2026-12-01&x=m&o=0',
            limit=len(body), host='pg.ddx.io',
            on_progress=lambda got, total: events.append((got, total)))
        self.assertEqual(data, body)
        self.assertTrue(all(u == 'read1' for u in used))
        self.assertTrue(all(s <= CHUNK_SIZE for s in read_sizes))
        # initial (0, total), first chunk at 0.1s, chunk 2 at 0.2s throttled,
        # final chunk guaranteed at EOF (0.3s -> 0.2s elapsed < 0.25s)
        self.assertEqual(events, [
            (0, len(body)),
            (CHUNK_SIZE, len(body)),
            (len(body), len(body)),
        ])

        # without Content-Length and without read1(): falls back to read()
        events.clear()
        used.clear()

        class ReadOnlyResp(StreamResp):
            def read(self, n=-1):
                used.append('read')
                clock[0] += 0.3
                return self._next(n)

        f2 = Fetcher(1, opener=lambda req, timeout=None: ReadOnlyResp(
            b'x' * 50, has_read1=False, chunk=20),
            clock=lambda: clock[0],
            sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        data, _hdrs = f2.get_with_headers(
            '/m/pgsql-bugs/x', limit=50, host='pg.ddx.io',
            on_progress=lambda got, total: events.append((got, total)))
        self.assertEqual(data, b'x' * 50)
        self.assertEqual(used[:3], ['read', 'read', 'read'])
        self.assertEqual(events, [(0, None), (20, None), (40, None),
                                  (50, None)])

        # limit + 1 fails on streaming path too
        with self.assertRaises(FetchError) as cm:
            f2.get_with_headers('/m/pgsql-bugs/big', limit=49, host='pg.ddx.io',
                                on_progress=lambda g, t: None)
        self.assertIn('larger than 49 bytes', str(cm.exception))

        # truncated Content-Length fails with transient FetchError
        f3 = Fetcher(1, opener=lambda req, timeout=None: StreamResp(
            b'short', headers={'Content-Length': '20'}, chunk=3),
            clock=lambda: clock[0],
            sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        with self.assertRaises(FetchError) as cm:
            f3.get_with_headers('/m/pgsql-bugs/trunc', limit=100,
                                host='pg.ddx.io',
                                on_progress=lambda g, t: None)
        self.assertTrue(cm.exception.transient)
        self.assertIn('incomplete response', str(cm.exception))

    def test_keepalive_streaming_reuses_fixed_and_zero_length_responses(self):
        class MemSock:
            def __init__(self, raw):
                self.buf = io.BytesIO(raw)
                self.closed = False

            def makefile(self, mode):
                return self.buf

            def sendall(self, data):
                pass

            def close(self):
                self.closed = True

        conns = []

        class MemConn(http.client.HTTPConnection):
            def __init__(self, host, timeout=None, context=None):
                super().__init__(host, timeout=timeout)
                self.mem_sock = MemSock(
                    b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok')
                self.sock = self.mem_sock
                conns.append(self)

            def connect(self):
                pass

        clock = [0.0]
        f = Fetcher(1, clock=lambda: clock[0],
                    sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        f._use_proxy = False
        events = []
        with mock.patch('http.client.HTTPSConnection', MemConn):
            data, _ = f.get_with_headers(
                '/one', limit=100, host='pg.ddx.io',
                on_progress=lambda g, t: events.append((g, t)))
            self.assertEqual(data, b'ok')
            self.assertEqual(len(conns), 1)
            self.assertEqual(f._pools['pg.ddx.io'].qsize(), 1)
            self.assertFalse(conns[0].mem_sock.closed)
            # Second fixed-length (zero-length) response reuses same conn
            conns[0].mem_sock.buf = io.BytesIO(
                b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n')
            events.clear()
            data, _ = f.get_with_headers(
                '/zero', limit=100, host='pg.ddx.io',
                on_progress=lambda g, t: events.append((g, t)))
            self.assertEqual(data, b'')
            self.assertEqual(events, [(0, 0)])
            self.assertEqual(len(conns), 1)
            self.assertEqual(f._pools['pg.ddx.io'].qsize(), 1)
            self.assertFalse(conns[0].mem_sock.closed)

    def test_keepalive_streaming_progress_retries_and_encodings(self):
        class MemSock:
            def __init__(self, raw, reset_after=None):
                self.buf = io.BytesIO(raw)
                self.reset_after = reset_after
                self.read_calls = 0
                self.closed = False

            def makefile(self, mode):
                sock = self

                class Wrap:
                    def read1(self, n=-1):
                        if sock.reset_after is not None and \
                                sock.read_calls >= sock.reset_after:
                            raise ConnectionResetError('reset mid-body')
                        if sock.reset_after is not None and n == 64:
                            sock.read_calls += 1
                        return sock.buf.read(n)

                    def read(self, n=-1):
                        return sock.buf.read(n)

                    def readline(self, n=-1):
                        return sock.buf.readline(n)

                    def flush(self):
                        pass

                    def close(self):
                        pass

                return Wrap()

            def sendall(self, data):
                pass

            def close(self):
                self.closed = True

        # Raw wire response for gzipped mbox inside HTTP Content-Encoding: gzip
        plain_mbox = gzip.decompress(mbox(THREAD[0]))
        mbox_gz = gzip.compress(plain_mbox)
        double_gz = gzip.compress(mbox_gz)

        conns = []
        queue_resps = [
            # 1: 302 redirect (body must not emit progress)
            (b'HTTP/1.1 302 Found\r\nLocation: /final\r\n'
             b'Connection: close\r\nContent-Length: 4\r\n\r\nmove', None),
            # 2: 429 response (body must not emit progress)
            (b'HTTP/1.1 429 Too Many Requests\r\nRetry-After: 1\r\n'
             b'Connection: close\r\nContent-Length: 4\r\n\r\nwait', None),
            # 3: double-gzip 200 response
            (b'HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\n'
             b'Content-Length: %d\r\n\r\n%s' % (len(double_gz), double_gz),
             None),
        ]

        class MemConn(http.client.HTTPConnection):
            def __init__(self, host, timeout=None, context=None):
                super().__init__(host, timeout=timeout)
                raw, reset_after = queue_resps.pop(0)
                self.mem_sock = MemSock(raw, reset_after=reset_after)
                self.sock = self.mem_sock
                conns.append(self)

            def connect(self):
                pass

        clock = [0.0]
        events = []
        f = Fetcher(1, clock=lambda: clock[0],
                    sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        f._use_proxy = False
        with mock.patch('http.client.HTTPSConnection', MemConn):
            data, hdrs = f.get_with_headers(
                '/start', limit=10000, host='pg.ddx.io',
                on_progress=lambda g, t: events.append((g, t)))
        # progress reflects wire bytes (double_gz), decoded data is mbox_gz
        self.assertEqual(data, mbox_gz)
        self.assertEqual(hdrs.get('Content-Encoding'), 'gzip')
        self.assertEqual(len(parse_thread_mbox(data)['messages']), 1)
        self.assertEqual(events, [(0, len(double_gz)),
                                  (len(double_gz), len(double_gz))])
        # verify single-layer HTTP gzip and plain mbox parse too
        self.assertEqual(len(parse_thread_mbox(plain_mbox)['messages']), 1)
        self.assertEqual(len(parse_thread_mbox(mbox_gz)['messages']), 1)

        # truncated keep-alive response fails and is not returned to pool
        f._pools['pg.ddx.io'] = __import__('queue').LifoQueue(maxsize=4)
        queue_resps[:] = [
            (b'HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\nshort', None),
        ]
        conns.clear()
        with mock.patch('http.client.HTTPSConnection', MemConn):
            with self.assertRaises(FetchError) as cm:
                f.get_with_headers('/trunc', limit=100, host='pg.ddx.io',
                                   on_progress=lambda g, t: None)
        self.assertTrue(cm.exception.transient)
        self.assertTrue(f._pools['pg.ddx.io'].empty())
        self.assertTrue(conns[0].mem_sock.closed)

        # stale keep-alive reset mid-download resets progress to (0, None)
        payload = b'Z' * 100
        # prime pooled connection
        queue_resps[:] = [
            (b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok', None),
            (b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s'
             % (len(payload), payload), None),
        ]
        conns.clear()
        events.clear()
        with mock.patch('http.client.HTTPSConnection', MemConn):
            self.assertEqual(f.get('/prime', limit=10, host='pg.ddx.io'),
                             b'ok')
            pooled = conns[0]
            # next read on reused socket fails with ConnectionResetError
            # right after headers & first chunk
            pooled.mem_sock.buf = io.BytesIO(
                b'HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n'
                + b'A' * 100)
            orig_getresp = pooled.getresponse

            def partial_then_reset():
                r = orig_getresp()
                orig_read1 = r.read1
                calls = [0]

                def flaky_read1(n=-1):
                    calls[0] += 1
                    if calls[0] == 1:
                        return orig_read1(min(n, 16))
                    raise ConnectionResetError('stale socket')

                r.read1 = flaky_read1
                return r

            pooled.getresponse = partial_then_reset
            data, _h = f.get_with_headers(
                '/retry', limit=1000, host='pg.ddx.io',
                on_progress=lambda g, t: events.append((g, t)))
        self.assertEqual(data, payload)
        self.assertEqual(events, [
            (0, 100), (16, 100), (0, None), (0, 100), (100, 100)])

    def test_retries_transient_ssl_eof_on_get(self):
        import ssl
        calls, sleeps, clock = [0], [], [0.0]

        def opener(req, timeout=None):
            calls[0] += 1
            if calls[0] <= 2:
                raise urllib.error.URLError(
                    ssl.SSLEOFError(8, 'EOF occurred in violation of protocol'))
            return self.Resp(b'recovered')

        def sleep(s):
            sleeps.append(s)
            clock[0] += s

        f = Fetcher(1, opener=opener, clock=lambda: clock[0], sleep=sleep)
        self.assertEqual(f.get('/m/pgsql-bugs/x/t.mbox.gz', host='pg.ddx.io'),
                         b'recovered')
        self.assertEqual(calls[0], 3)
        self.assertEqual(sleeps[:2], [0.5, 1.0])

    def test_retries_exhausted_on_persistent_ssl_eof(self):
        import ssl
        calls, clock = [0], [0.0]

        def opener(req, timeout=None):
            calls[0] += 1
            raise urllib.error.URLError(
                ssl.SSLEOFError(8, 'EOF occurred in violation of protocol'))

        f = Fetcher(1, opener=opener, clock=lambda: clock[0],
                    sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        with self.assertRaises(FetchError) as cm:
            f.get('/m/pgsql-bugs/x/t.mbox.gz', host='pg.ddx.io')
        self.assertTrue(cm.exception.transient)
        self.assertEqual(calls[0], 4)

    def test_proxy_opener_uses_configured_ssl_context(self):
        import ssl
        f = Fetcher(1)
        if hasattr(ssl, 'OP_IGNORE_UNEXPECTED_EOF'):
            self.assertTrue(f._ssl_ctx.options & ssl.OP_IGNORE_UNEXPECTED_EOF)
        self.assertIsNotNone(f._proxy_opener)

    def test_http_proxy_uses_keepalive_tunnel(self):
        from pgthreads.maillist import _parse_http_proxy
        self.assertEqual(
            _parse_http_proxy('http://127.0.0.1:7897'),
            ('127.0.0.1', 7897, {}))
        host, port, hdrs = _parse_http_proxy('http://u:p@proxy.local:8080')
        self.assertEqual((host, port), ('proxy.local', 8080))
        self.assertTrue(hdrs['Proxy-Authorization'].startswith('Basic '))
        self.assertIsNone(_parse_http_proxy('socks5://127.0.0.1:1080'))

        tunnels = []
        created = []

        class TunnelConn:
            def __init__(self, host, port=None, timeout=None, context=None):
                created.append((host, port))

            def set_tunnel(self, host, port=None, headers=None):
                tunnels.append((host, port, headers))

            def request(self, method, path, body=None, headers=None):
                pass

            def getresponse(self):
                class R:
                    status = 200
                    reason = 'OK'
                    headers = {'Content-Length': '2'}
                    will_close = False

                    def read(self, n=-1):
                        return b'ok'

                    def isclosed(self):
                        return True
                return R()

            def close(self):
                pass

        clock = [0.0]
        with mock.patch('urllib.request.getproxies',
                        return_value={'https': 'http://127.0.0.1:7897'}), \
             mock.patch('urllib.request.proxy_bypass', return_value=False), \
             mock.patch('http.client.HTTPSConnection', TunnelConn):
            f = Fetcher(1, clock=lambda: clock[0],
                        sleep=lambda s: clock.__setitem__(0, clock[0] + s))
            self.assertEqual(f.get('/a', host='pg.ddx.io'), b'ok')
            self.assertEqual(f.get('/b', host='pg.ddx.io'), b'ok')
        # Second request reuses the pooled tunneled connection
        self.assertEqual(created, [('127.0.0.1', 7897)])
        self.assertEqual(tunnels, [('pg.ddx.io', 443, None)])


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
        self.assertTrue(self.app.cf.wait_idle(5.0))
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
        self.assertTrue(self.app.cf.wait_idle(5.0))
        # bulk mbox is tried first; on 404 it falls back to JSON search +
        # one request per thread, with patches coming in the thread mbox
        got = self.paths()
        self.assertEqual(got[:2], [
            '/m/pgsql-bugs/?q=after:2026-11-05&x=m&o=0',
            '/m/pgsql-bugs/?q=after:2026-11-05&format=json&limit=1000&o=0'])
        self.assertEqual(sorted(got[2:4]), sorted([
            '/m/pgsql-bugs/other-1@example.org/t.mbox.gz',
            '/m/pgsql-bugs/fix-2@example.org/t.mbox.gz']))
        # the thread with a patch, not the one without
        self.assertEqual(
            got[4:], ['/api/v2/related?ref=19999-aaaa@postgresql.org'])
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
        self.assertTrue(self.app.cf.wait_idle(5.0))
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
            '/m/pgsql-bugs/?q=after:2026-12-04&x=m&o=0',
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
        self.assertEqual(self.paths()[:3], [
            '/m/pgsql-bugs/?q=after:2026-11-05&x=m&o=0',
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
        self.assertTrue(self.app.cf.wait_idle(5.0))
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

    def test_concurrent_same_bug_number_keeps_distinct_topics(self):
        a, b = 'a@x', 'b@x'
        sa = 'BUG #42: crash during startup'
        sb = 'BUG #42: additional reproduction'
        self.fetch.pages[thread_key(a)] = mbox(mail(
            a, 'Ada <ada@example.org>', 'Fri, 04 Dec 2026 09:00:00 +0000',
            sa, 'First report.'))
        self.fetch.pages[thread_key(b)] = mbox(mail(
            b, 'Bo <bo@example.org>', 'Fri, 04 Dec 2026 10:00:00 +0000',
            sb, 'Second report.'))
        self.src._seen(a, ts(2026, 12, 4, 9, 0, 0), sa, 'Ada')
        self.src._seen(b, ts(2026, 12, 4, 10, 0, 0), sb, 'Bo')

        barrier = threading.Barrier(2, timeout=5.0)
        real_write = self.src._write_json

        def sync_write(path, obj):
            if os.sep + 'threads' + os.sep in path:
                barrier.wait()
            return real_write(path, obj)

        self.src._write_json = sync_write
        self.assertIsNone(self.src._fetch_pending_ddx([a, b]))
        ta = self.src.idx['roots'][a]
        tb = self.src.idx['roots'][b]
        self.assertNotEqual(ta, tb)
        self.assertEqual(sorted([ta == 'bug-42', tb == 'bug-42']),
                         [False, True])
        for msgid, topic in ((a, ta), (b, tb)):
            path = os.path.join(self.src.dir, 'threads', topic + '.json')
            self.assertTrue(os.path.isfile(path))
            self.assertEqual(self.src.idx['threads'][topic]['root'], msgid)
            with open(path) as fp:
                self.assertEqual(json.load(fp)['root'], msgid)

    def test_pending_fetch_progress_counts_completed_requests(self):
        a, b, c = 'a@x', 'b@x', 'c@x'
        for msgid, subj in ((a, 'Topic A'), (b, 'Topic B'), (c, 'Topic C')):
            self.fetch.pages[thread_key(msgid)] = mbox(mail(
                msgid, 'Ada <ada@example.org>',
                'Fri, 04 Dec 2026 09:00:00 +0000', subj, 'Body.'))
            self.src._seen(msgid, ts(2026, 12, 4, 9, 0, 0), subj, 'Ada')

        release_b = threading.Event()
        release_c = threading.Event()
        progress = []
        real_get = self.fetch.get
        real_status = self.src._set_status

        def gated_get(path, limit=None, host=None):
            if path.endswith('/b@x/t.mbox.gz'):
                release_b.wait(5.0)
            elif path.endswith('/c@x/t.mbox.gz'):
                release_c.wait(5.0)
            return real_get(path, limit, host)

        def spy_status(**kw):
            real_status(**kw)
            if 'done' in kw:
                progress.append(kw['done'])
                if len(progress) == 1:
                    release_b.set()
                elif len(progress) == 2:
                    release_c.set()

        self.fetch.get = gated_get
        self.src._set_status = spy_status
        self.assertIsNone(self.src._fetch_pending_ddx([a, b, c]))
        self.assertEqual(progress, [1, 2, 3])

        # one thread fetch resolving multiple pending mails counts all of them
        self.fetch.get = real_get
        self.fetch.calls[:] = []
        progress.clear()
        self.src._seen(FIX2, ts(2026, 12, 4, 11, 0, 0),
                       'Re: BUG #19999: it crashes', 'Tom')
        self.src._seen(REPORT, ts(2026, 12, 4, 9, 15, 0),
                       'BUG #19999: it crashes', 'Ada')
        self.assertIsNone(self.src._fetch_pending_ddx([FIX2, REPORT]))
        self.assertEqual(progress, [2])
        self.assertEqual(self.paths(),
                         ['/m/pgsql-bugs/fix-2@example.org/t.mbox.gz'])

    def test_concurrent_same_thread_renamed_subject_serializes_att_write(self):
        root = 'part-root@example.org'
        reply1 = 'part-reply1@example.org'
        reply2 = 'part-reply2@example.org'
        subj1 = 'Partitioned index marked valid while a partition is pending detach'
        subj2 = 'Partitioned index marked valid while a partition has no index'
        thread_mbox = mbox(
            mail(root, 'Ada <ada@example.org>',
                 'Fri, 04 Dec 2026 09:00:00 +0000', subj1,
                 'Initial patch.', atts=[('v1-0001-fix.patch', PATCH_V1)]),
            mail(reply1, 'Bo <bo@example.org>',
                 'Fri, 04 Dec 2026 10:00:00 +0000', 'Re: ' + subj1,
                 'Reply 1.', root),
            mail(reply2, 'Cy <cy@example.org>',
                 'Fri, 04 Dec 2026 10:00:16 +0000', 'Re: ' + subj2,
                 'Reply 2.', reply1, refs=[root, reply1]),
        )
        self.fetch.pages[thread_key(reply1)] = thread_mbox
        self.fetch.pages[thread_key(reply2)] = thread_mbox
        self.src._seen(reply1, ts(2026, 12, 4, 10, 0, 0), 'Re: ' + subj1, 'Bo')
        self.src._seen(reply2, ts(2026, 12, 4, 10, 0, 16), 'Re: ' + subj2, 'Cy')

        barrier = threading.Barrier(2, timeout=5.0)
        real_save = self.src._save_patch_atts

        def sync_save(msgs):
            barrier.wait()
            return real_save(msgs)

        real_replace = os.replace
        att_root = os.path.join(self.src.dir, 'att') + os.sep
        rep_lock = threading.Lock()
        in_replace = set()
        att_replaces = []

        def checked_replace(src, dst):
            if dst.startswith(att_root):
                key = os.path.normcase(os.path.abspath(dst))
                with rep_lock:
                    if key in in_replace:
                        raise PermissionError(5, 'Access is denied', dst)
                    in_replace.add(key)
                    att_replaces.append(dst)
                try:
                    return real_replace(src, dst)
                finally:
                    with rep_lock:
                        in_replace.discard(key)
            return real_replace(src, dst)

        self.src._save_patch_atts = sync_save
        with mock.patch('pgthreads.maillist.os.replace',
                        side_effect=checked_replace):
            self.assertIsNone(self.src._fetch_pending_ddx([reply2, reply1]))

        self.assertEqual(len(att_replaces), 1)
        att_path = att_replaces[0]
        self.assertTrue(os.path.isfile(att_path))
        with open(att_path, 'rb') as fp:
            self.assertEqual(fp.read(), PATCH_V1.encode('utf-8'))
        leftover = [f for f in os.listdir(os.path.dirname(att_path))
                    if '.tmp.' in f]
        self.assertEqual(leftover, [])
        self.assertEqual(self.src.idx['messages'][reply1]['topic'],
                         self.src.idx['messages'][reply2]['topic'])

    def test_write_att_cleans_up_tmp_and_allows_distinct_paths_concurrently(self):
        att1 = os.path.join(self.src.dir, 'att', '101', 'a.patch')
        att2 = os.path.join(self.src.dir, 'att', '102', 'b.patch')

        with mock.patch('pgthreads.maillist.os.replace',
                        side_effect=PermissionError(5, 'Access is denied', att1)):
            with self.assertRaises(PermissionError):
                self.src._write_att(att1, b'diff-a')
        self.assertFalse(os.path.exists(att1))
        self.assertEqual(os.listdir(os.path.dirname(att1)), [])

        # Lock is released after failure and distinct paths can write in parallel
        barrier = threading.Barrier(2, timeout=5.0)
        real_replace = os.replace

        def parallel_replace(src, dst):
            if dst in (att1, att2):
                barrier.wait()
            return real_replace(src, dst)

        errors = []

        def run(path, data):
            try:
                self.src._write_att(path, data)
            except BaseException as e:
                errors.append(e)

        with mock.patch('pgthreads.maillist.os.replace',
                        side_effect=parallel_replace):
            t1 = threading.Thread(target=run, args=(att1, b'diff-a'))
            t2 = threading.Thread(target=run, args=(att2, b'diff-b'))
            t1.start()
            t2.start()
            t1.join(5.0)
            t2.join(5.0)
        self.assertEqual(errors, [])
        with open(att1, 'rb') as fp:
            self.assertEqual(fp.read(), b'diff-a')
        with open(att2, 'rb') as fp:
            self.assertEqual(fp.read(), b'diff-b')

    def test_sync_logs_traceback_on_unexpected_error(self):
        with mock.patch.object(self.src, '_sync',
                               side_effect=RuntimeError('boom')):
            with self.assertLogs('pgthreads', level='ERROR') as cm:
                st = self.src.sync()
        self.assertIn("RuntimeError('boom')", st['error'])
        joined = '\n'.join(cm.output)
        self.assertIn('sync pgsql-bugs failed with unexpected error', joined)
        self.assertIn('Traceback (most recent call last):', joined)
        self.assertIn('RuntimeError: boom', joined)


class DdxBulkSyncTest(DdxBase):
    def setUp(self):
        DdxBase.setUp(self)
        self.other_mail = mail(
            OTHER, 'Bo Example <bo@example.org>',
            'Sat, 05 Dec 2026 08:00:00 +0000', 'Odd behaviour of foo',
            'Hello,\n\nsee https://commitfest.postgresql.org/patch/4460/')
        self.fetch.pages[bulk_key('2026-11-05')] = mbox(
            self.other_mail, *reversed(THREAD))

    def test_bulk_sync_avoids_per_thread_requests(self):
        st = self.src.sync()
        self.assertIsNone(st['error'])
        self.assertTrue(self.app.cf.wait_idle(5.0))
        # only one bulk mbox request + CommitFest check; zero t.mbox.gz
        self.assertEqual(self.paths(), [
            '/m/pgsql-bugs/?q=after:2026-11-05&x=m&o=0',
            '/api/v2/related?ref=19999-aaaa@postgresql.org'])
        d = self.app.topic('bug-19999')
        self.assertEqual([m['msgid'] for m in d['messages']],
                         [REPORT, FIX, FIX2])
        self.assertEqual([s['id'] for s in d['sets']], ['v1', 'v2'])
        # patches were extracted from the bulk mbox
        ps = self.app.patchset('bug-19999')
        self.assertEqual(ps['set']['id'], 'v2')

    def test_incremental_bulk_appends_to_cached_thread(self):
        self.assertIsNone(self.src.sync()['error'])
        self.assertTrue(self.app.cf.wait_idle(5.0))
        self.fetch.calls[:] = []
        self.now[0] = NOW + 600
        reply = 'reply-9@example.org'
        reply_mail = mail(
            reply, 'Ada Example <ada@example.org>',
            'Sat, 05 Dec 2026 12:05:00 +0000', 'Re: BUG #19999: it crashes',
            'Works for me.', FIX2, refs=[REPORT, FIX, FIX2])
        self.fetch.pages[bulk_key('2026-12-04')] = mbox(reply_mail)
        self.assertIsNone(self.src.sync()['error'])
        # merged directly into cached thread without fetching t.mbox.gz
        self.assertEqual(self.paths(), [
            '/m/pgsql-bugs/?q=after:2026-12-04&x=m&o=0'])
        d = self.app.topic('bug-19999')
        self.assertEqual([m['msgid'] for m in d['messages']],
                         [REPORT, FIX, FIX2, reply])
        self.assertEqual(d['messages'][3]['reply_to'], 3)

    def test_incremental_bulk_missing_parent_fetches_full_thread(self):
        self.fetch.pages[bulk_key('2026-11-05')] = mbox(THREAD[0])
        self.assertIsNone(self.src.sync()['error'])
        self.assertTrue(self.app.cf.wait_idle(5.0))
        self.fetch.calls[:] = []
        self.now[0] = NOW + 600
        # THREAD[2] references both cached REPORT (A) and missing FIX (B)
        self.fetch.pages[bulk_key('2026-12-04')] = mbox(THREAD[2])
        self.assertIsNone(self.src.sync()['error'])
        self.assertIn('/m/pgsql-bugs/fix-2@example.org/t.mbox.gz',
                      self.paths())
        d = self.app.topic('bug-19999')
        self.assertEqual([m['msgid'] for m in d['messages']],
                         [REPORT, FIX, FIX2])
        ps = self.app.patchset('bug-19999', 'v1')
        self.assertEqual(ps['set']['id'], 'v1')
        self.assertNotIn('error', ps['patches'][0])

    def test_revived_pre_window_thread_fetches_full_history(self):
        old_root = 'old-root@example.org'
        revived = 'revived-1@example.org'
        old_mail = mail(
            old_root, 'Old Author <old@example.org>',
            'Mon, 05 Oct 2026 08:00:00 +0000', 'Old topic', 'Initial post.')
        revived_mail = mail(
            revived, 'New Author <new@example.org>',
            'Sat, 05 Dec 2026 09:00:00 +0000', 'Re: Old topic',
            'Bumping this.', old_root)
        # bulk batch only contains the recent reply, not old_root
        self.fetch.pages[bulk_key('2026-11-05')] = mbox(
            revived_mail, self.other_mail)
        self.fetch.pages[thread_key(revived)] = mbox(old_mail, revived_mail)
        self.assertIsNone(self.src.sync()['error'])
        # other_mail was complete in bulk; only revived_mail needed t.mbox.gz
        self.assertEqual(self.paths(), [
            '/m/pgsql-bugs/?q=after:2026-11-05&x=m&o=0',
            '/m/pgsql-bugs/revived-1@example.org/t.mbox.gz'])
        topics = {t['subject']: t for t in self.app.topics()}
        self.assertEqual(topics['Old topic']['replies'], 1)
        self.assertEqual(topics['Old topic']['reporter'], 'Old Author')

    def test_paginated_bulk_merges_across_pages(self):
        k0 = bulk_key('2026-11-05', 0)
        k1 = bulk_key('2026-11-05', 2)
        # split THREAD across two pages
        self.fetch.pages[k0] = mbox(THREAD[2], THREAD[1])
        self.fetch.headers[k0] = {'X-Result-Truncated': 'true'}
        self.fetch.pages[k1] = mbox(THREAD[0], self.other_mail)
        self.fetch.headers[k1] = {'X-Result-Truncated': 'false'}
        seen_atts = []
        real_ingest = self.src._ingest_bulk_mbox

        def spy_ingest(msgs):
            seen_atts.extend(dict(a) for m in msgs for a in m['attachments'])
            return real_ingest(msgs)

        self.src._ingest_bulk_mbox = spy_ingest
        self.assertIsNone(self.src.sync()['error'])
        self.assertTrue(self.app.cf.wait_idle(5.0))
        self.assertTrue(seen_atts)
        self.assertFalse(any('data' in a for a in seen_atts))
        self.assertEqual(self.paths(), [
            '/m/pgsql-bugs/?q=after:2026-11-05&x=m&o=0',
            '/m/pgsql-bugs/?q=after:2026-11-05&x=m&o=2',
            '/api/v2/related?ref=19999-aaaa@postgresql.org'])
        self.assertEqual(len(self.app.topic('bug-19999')['messages']), 3)
        for ver in ('v1', 'v2'):
            ps = self.app.patchset('bug-19999', ver)
            self.assertNotIn('error', ps['patches'][0])
            rel = ps['set']['files'][0]
            with open(self.src.patch_file('bug-19999', rel), 'rb') as fp:
                self.assertTrue(fp.read())

    def test_empty_bulk_response_falls_back_to_json(self):
        # (a) HTTP 200 HTML falls back to JSON and succeeds
        self.fetch.pages[bulk_key('2026-11-05')] = \
            b'<html><body>Service unavailable</body></html>'
        st = self.src.sync()
        self.assertIsNone(st['error'])
        self.assertTrue(self.app.cf.wait_idle(5.0))
        self.assertEqual(self.paths()[:2], [
            '/m/pgsql-bugs/?q=after:2026-11-05&x=m&o=0',
            '/m/pgsql-bugs/?q=after:2026-11-05&format=json&limit=1000&o=0'])
        self.assertEqual(len(self.app.topics()), 2)

        # (b) HTTP 200 HTML + invalid JSON fails without advancing cursor
        saved_cursor = self.src.idx['cursor']
        self.fetch.calls[:] = []
        self.now[0] = NOW + 600
        self.fetch.pages[bulk_key('2026-12-04')] = \
            b'<html><body>Service unavailable</body></html>'
        self.fetch.pages[search_key('2026-12-04')] = '<html>bad json</html>'
        st = self.src.sync()
        self.assertIn('API may have changed', st['error'])
        self.assertEqual(self.src.idx['cursor'], saved_cursor)

        # (c) valid empty mbox + empty JSON succeeds
        self.assertTrue(self.app.cf.wait_idle(5.0))
        self.fetch.calls[:] = []
        self.fetch.pages[bulk_key('2026-12-04')] = gzip.compress(b'')
        self.fetch.pages[search_key('2026-12-04')] = search_json([])
        st = self.src.sync()
        self.assertIsNone(st['error'])
        self.assertEqual(self.paths(), [
            '/m/pgsql-bugs/?q=after:2026-12-04&x=m&o=0',
            '/m/pgsql-bugs/?q=after:2026-12-04&format=json&limit=1000&o=0'])
        self.assertEqual(self.src.idx['cursor'], self.now[0])

    def test_bulk_progress_does_not_bump_rev_and_clears_stage(self):
        rev_by_stage = {}
        stages = []
        real_set_progress = self.src._set_progress

        def spy_progress(**kw):
            real_set_progress(**kw)
            st = self.src.status()
            if st.get('stage'):
                stages.append(st['stage'])
                rev_by_stage.setdefault(st['stage'], []).append(self.src._rev)

        self.src._set_progress = spy_progress
        self.fetch.headers[bulk_key('2026-11-05')] = {
            'Content-Length': str(len(self.fetch.pages[bulk_key('2026-11-05')]))}
        self.assertIsNone(self.src.sync()['error'])
        self.assertIn('waiting', stages)
        self.assertIn('downloading', stages)
        self.assertIn('parsing', stages)
        self.assertIn('indexing', stages)
        # pure download/waiting/indexing progress updates never bumped _rev
        dl_revs = set(rev_by_stage['waiting']) | set(rev_by_stage['downloading'])
        self.assertEqual(len(dl_revs), 1)
        self.assertEqual(len(set(rev_by_stage['indexing'])), 1)
        # publishing pending mails during parse bumped _rev once
        self.assertEqual(max(rev_by_stage['indexing']), max(dl_revs) + 1)
        st = self.src.status()
        self.assertEqual((st['stage'], st['page'], st['received_bytes'],
                          st['total_bytes']), ('', 0, 0, None))

        # legacy fetcher without on_progress param works without duplicate call
        calls = []
        raw = self.fetch.pages[bulk_key('2026-11-05')]

        class LegacyFetcher:
            def get_with_headers(self, path, limit=None, host=None):
                calls.append(path)
                return raw, {}

            def get(self, path, limit=None, host=None):
                raise AssertionError('should not fall back to get()')

        tmp2 = tempfile.TemporaryDirectory()
        try:
            s2 = MailSource(tmp2.name, fetcher=LegacyFetcher(),
                            now=lambda: self.now[0], archive='pg.ddx.io')
            self.assertIsNone(s2.sync()['error'])
            self.assertEqual(calls,
                             ['/m/pgsql-bugs/?q=after:2026-11-05&x=m&o=0'])
        finally:
            tmp2.cleanup()

        # fallback to JSON clears stage fields too
        self.fetch.pages[bulk_key('2026-12-04')] = b'<html>nope</html>'
        self.fetch.pages[search_key('2026-12-04')] = search_json([])
        self.now[0] = NOW + 600
        self.assertIsNone(self.src.sync()['error'])
        st = self.src.status()
        self.assertEqual((st['stage'], st['page'], st['received_bytes'],
                          st['total_bytes']), ('', 0, 0, None))

    def test_pending_topics_visible_during_bulk_parse_without_saving(self):
        mails = [mail('p-%d@example.org' % i, 'Ada <ada@example.org>',
                      'Fri, 04 Dec 2026 %02d:%02d:00 +0000' % (i // 60, i % 60),
                      'Pending topic %d' % i, 'Body %d.' % i)
                 for i in range(PARSE_BATCH + 5)]
        self.fetch.pages[bulk_key('2026-11-05')] = mbox(*mails)

        # Verify pending visibility between batch 1 and batch 2 with no
        # lock held: intercept parse_mail on mail #51.
        tmp2 = tempfile.TemporaryDirectory()
        try:
            s2 = MailSource(tmp2.name, fetcher=self.fetch,
                            now=lambda: self.now[0], archive='pg.ddx.io')
            a2 = App(s2)
            idx2 = os.path.join(s2.dir, 'index.json')
            start_rev = s2._rev
            gate = threading.Event()
            resume = threading.Event()
            import pgthreads.maillist as ml
            real_parse_mail = ml.parse_mail
            count = [0]

            def paused_parse(raw):
                count[0] += 1
                if count[0] == PARSE_BATCH + 1:
                    gate.set()
                    resume.wait(5.0)
                return real_parse_mail(raw)

            with mock.patch.object(ml, 'parse_mail', side_effect=paused_parse):
                th = threading.Thread(target=s2.sync)
                th.start()
                try:
                    self.assertTrue(gate.wait(5.0))
                    pending = a2.topics(pending=True)
                    self.assertEqual(len(pending), PARSE_BATCH)
                    self.assertTrue(all(p['pending'] for p in pending))
                    self.assertGreater(s2._rev, start_rev)
                    self.assertFalse(os.path.exists(idx2))
                    self.assertIsNone(s2.idx['cursor'])
                    self.assertIsNone(s2.idx['covered_from'])
                    self.assertIsNone(s2.idx['synced_at'])
                finally:
                    resume.set()
                    th.join(5.0)
            self.assertFalse(th.is_alive())
            self.assertTrue(os.path.exists(idx2))
            self.assertEqual(s2.idx['cursor'], NOW)
            self.assertEqual(len(a2.topics()), PARSE_BATCH + 5)
            self.assertFalse([x for x in a2.topics(pending=True)
                              if x.get('pending')])
        finally:
            tmp2.cleanup()

        # Page 2 transient failure leaves cursor/covered_from/synced_at intact
        tmp3 = tempfile.TemporaryDirectory()
        try:
            f3 = FakeFetcher()
            f3.pages[bulk_key('2026-11-05', 0)] = mbox(THREAD[0])
            f3.headers[bulk_key('2026-11-05', 0)] = {
                'X-Result-Truncated': 'true'}
            real_get = f3.get

            def fail_p2(path, limit=None, host=None):
                if 'o=1' in path:
                    raise FetchError('could not reach pg.ddx.io: reset', True)
                return real_get(path, limit, host)

            f3.get = fail_p2
            s3 = MailSource(tmp3.name, fetcher=f3, now=lambda: self.now[0],
                            archive='pg.ddx.io')
            a3 = App(s3)
            st = s3.sync()
            self.assertIn('could not reach', st['error'])
            self.assertEqual(len(a3.topics(pending=True)), 1)
            self.assertIsNone(s3.idx['cursor'])
            self.assertIsNone(s3.idx['covered_from'])
            self.assertIsNone(s3.idx['synced_at'])
            self.assertFalse(os.path.exists(os.path.join(s3.dir,
                                                         'index.json')))
        finally:
            tmp3.cleanup()

    def test_paginated_bulk_three_pages_and_boundaries(self):
        # 3 pages, forward order (A -> B -> C)
        k0 = bulk_key('2026-11-05', 0)
        k1 = bulk_key('2026-11-05', 1)
        k2 = bulk_key('2026-11-05', 2)
        self.fetch.pages[k0] = mbox(THREAD[0])
        self.fetch.headers[k0] = {'X-Result-Truncated': 'true'}
        self.fetch.pages[k1] = mbox(THREAD[1])
        self.fetch.headers[k1] = {'X-Result-Truncated': 'true'}
        self.fetch.pages[k2] = mbox(THREAD[2])
        self.fetch.headers[k2] = {'X-Result-Truncated': 'false'}
        self.assertIsNone(self.src.sync()['error'])
        self.assertFalse([p for p in self.paths() if p.endswith('/t.mbox.gz')])
        self.assertEqual([m['msgid'] for m in
                          self.app.topic('bug-19999')['messages']],
                         [REPORT, FIX, FIX2])

        # Trailing empty valid mbox ends pagination cleanly
        tmp_e = tempfile.TemporaryDirectory()
        try:
            fe = FakeFetcher()
            fe.pages[bulk_key('2026-11-05', 0)] = mbox(THREAD[0])
            fe.headers[bulk_key('2026-11-05', 0)] = {
                'X-Result-Truncated': 'true'}
            fe.pages[bulk_key('2026-11-05', 1)] = gzip.compress(b'')
            se = MailSource(tmp_e.name, fetcher=fe, now=lambda: self.now[0],
                            archive='pg.ddx.io')
            self.assertIsNone(se.sync()['error'])
            self.assertEqual(len(App(se).topics()), 1)
        finally:
            tmp_e.cleanup()

        # Page 2 returning only duplicates -> no-progress error, cursor intact
        # (reuse identical compressed fixture, and also verify differing gzip
        # mtime metadata is still caught via decompressed digest)
        dup_page = mbox(THREAD[0])
        tmp_np = tempfile.TemporaryDirectory()
        try:
            fnp = FakeFetcher()
            fnp.pages[bulk_key('2026-11-05', 0)] = dup_page
            fnp.headers[bulk_key('2026-11-05', 0)] = {
                'X-Result-Truncated': 'true'}
            fnp.pages[bulk_key('2026-11-05', 1)] = dup_page
            fnp.headers[bulk_key('2026-11-05', 1)] = {
                'X-Result-Truncated': 'true'}
            snp = MailSource(tmp_np.name, fetcher=fnp, now=lambda: self.now[0],
                             archive='pg.ddx.io')
            st = snp.sync()
            self.assertIn('no progress', st['error'])
            self.assertIsNone(snp.idx['cursor'])
            self.assertIsNone(snp.idx['covered_from'])
        finally:
            tmp_np.cleanup()

        tmp_gz = tempfile.TemporaryDirectory()
        try:
            plain = gzip.decompress(dup_page)
            fgz = FakeFetcher()
            fgz.pages[bulk_key('2026-11-05', 0)] = gzip.compress(
                plain, mtime=1)
            fgz.headers[bulk_key('2026-11-05', 0)] = {
                'X-Result-Truncated': 'true'}
            fgz.pages[bulk_key('2026-11-05', 1)] = gzip.compress(
                plain, mtime=2)
            fgz.headers[bulk_key('2026-11-05', 1)] = {
                'X-Result-Truncated': 'false'}
            sgz = MailSource(tmp_gz.name, fetcher=fgz, now=lambda: self.now[0],
                             archive='pg.ddx.io')
            st = sgz.sync()
            self.assertIn('no progress', st['error'])
            self.assertIsNone(sgz.idx['cursor'])
        finally:
            tmp_gz.cleanup()

        # Page 2 returning HTML error body does not silently commit cursor
        tmp_h = tempfile.TemporaryDirectory()
        try:
            fh = FakeFetcher()
            fh.pages[bulk_key('2026-11-05', 0)] = mbox(THREAD[0])
            fh.headers[bulk_key('2026-11-05', 0)] = {
                'X-Result-Truncated': 'true'}
            fh.pages[bulk_key('2026-11-05', 1)] = b'<html>error</html>'
            sh = MailSource(tmp_h.name, fetcher=fh, now=lambda: self.now[0],
                            archive='pg.ddx.io')
            st = sh.sync()
            self.assertIn('returned no mails', st['error'])
            self.assertIsNone(sh.idx['cursor'])
        finally:
            tmp_h.cleanup()

        # Truncated after MAX_BULK_PAGES fails without advancing cursor
        tmp_lim = tempfile.TemporaryDirectory()
        try:
            fl = FakeFetcher()
            for i in range(MAX_BULK_PAGES):
                k = bulk_key('2026-11-05', i)
                fl.pages[k] = mbox(mail(
                    'u-%d@example.org' % i, 'A <a@example.org>',
                    'Fri, 04 Dec 2026 09:00:00 +0000', 'Subj %d' % i, 'body'))
                fl.headers[k] = {'X-Result-Truncated': 'true'}
            sl = MailSource(tmp_lim.name, fetcher=fl, now=lambda: self.now[0],
                            archive='pg.ddx.io')
            st = sl.sync()
            self.assertIn('remained truncated', st['error'])
            self.assertIsNone(sl.idx['cursor'])
            self.assertIsNone(sl.idx['covered_from'])
        finally:
            tmp_lim.cleanup()

    def test_open_pending_thread_concurrently_with_bulk_and_dedup_fetch(self):
        # User opens pending thread (gets full THREAD) while bulk ingest is
        # paused right before storing THREAD[0:2]; result has all 3 mails once.
        self.fetch.pages[bulk_key('2026-11-05')] = mbox(THREAD[0], THREAD[1])
        self.fetch.pages[thread_key(FIX)] = mbox(*THREAD)
        in_ingest = threading.Event()
        release_ingest = threading.Event()
        real_ingest = self.src._ingest_bulk_mbox

        def paused_ingest(msgs):
            in_ingest.set()
            release_ingest.wait(5.0)
            return real_ingest(msgs)

        self.src._ingest_bulk_mbox = paused_ingest
        t_sync = threading.Thread(target=self.src.sync)
        t_sync.start()
        try:
            self.assertTrue(in_ingest.wait(5.0))
            opened = self.app.open_ref(FIX, None, False)
            self.assertEqual(opened['topic'], 'bug-19999')
        finally:
            release_ingest.set()
            t_sync.join(5.0)
        self.assertFalse(t_sync.is_alive())
        msgs = self.app.topic('bug-19999')['messages']
        self.assertEqual([m['msgid'] for m in msgs], [REPORT, FIX, FIX2])

        # Concurrent _fetch_thread calls for the same msgid only fetch once
        tmp2 = tempfile.TemporaryDirectory()
        try:
            f2 = FakeFetcher()
            f2.pages[thread_key(FIX)] = mbox(*THREAD)
            real_get = f2.get
            entered = threading.Event()
            go = threading.Event()
            fetch_count = [0]
            lock = threading.Lock()

            def gated(path, limit=None, host=None):
                with lock:
                    fetch_count[0] += 1
                    first = fetch_count[0] == 1
                if first:
                    entered.set()
                    go.wait(5.0)
                return real_get(path, limit, host)

            f2.get = gated
            s2 = MailSource(tmp2.name, fetcher=f2, now=lambda: self.now[0],
                            archive='pg.ddx.io')
            out, errs = [], []
            waiter_ready = threading.Event()

            def run_t1():
                try:
                    out.append(s2._fetch_thread(FIX, patches=False, save=True))
                except BaseException as e:
                    errs.append(e)

            def run_t2():
                try:
                    out.append(s2._fetch_thread(FIX, patches=False, save=True))
                except BaseException as e:
                    errs.append(e)

            t1 = threading.Thread(target=run_t1)
            t2 = threading.Thread(target=run_t2)
            t1.start()
            self.assertTrue(entered.wait(5.0))
            with s2._lock:
                inflight_ev = s2._thread_inflight[FIX]['event']
            orig_wait = inflight_ev.wait

            def spy_wait(timeout=None):
                waiter_ready.set()
                return orig_wait(timeout)

            inflight_ev.wait = spy_wait
            t2.start()
            try:
                self.assertTrue(waiter_ready.wait(5.0))
            finally:
                go.set()
                t1.join(5.0)
                t2.join(5.0)
            self.assertFalse(t1.is_alive())
            self.assertFalse(t2.is_alive())
            self.assertEqual(errs, [])
            self.assertEqual(fetch_count[0], 1)
            self.assertEqual(out, ['bug-19999', 'bug-19999'])
        finally:
            tmp2.cleanup()

    def test_concurrent_overlapping_snapshots_share_one_canonical_topic(self):
        # THREAD[1:3] ([B, C]) and THREAD[0:3] ([A, B, C]) race directly into
        # _store_thread; both must serialize onto one canonical topic with
        # consistent reverse mappings for A, B, and C.
        a = mail('ol-a@example.org', 'A <a@example.org>',
                 'Fri, 04 Dec 2026 08:00:00 +0000', 'Overlap topic', 'first')
        b = mail('ol-b@example.org', 'B <b@example.org>',
                 'Fri, 04 Dec 2026 09:00:00 +0000', 'Re: Overlap topic',
                 'second', 'ol-a@example.org')
        c = mail('ol-c@example.org', 'C <c@example.org>',
                 'Fri, 04 Dec 2026 10:00:00 +0000', 'Re: Overlap topic',
                 'third', 'ol-b@example.org')
        msgs_bc = parse_thread_mbox(mbox(b, c))['messages']
        msgs_abc = parse_thread_mbox(mbox(a, b, c))['messages']
        first_writing = threading.Event()
        second_waiting = threading.Event()
        release = threading.Event()
        real_write = self.src._write_json
        orig_cond_wait = self.src._store_cond.wait

        def spy_cond_wait(timeout=None):
            second_waiting.set()
            return orig_cond_wait(timeout)

        def paused_write(path, obj):
            if os.sep + 'threads' + os.sep in path and \
                    not first_writing.is_set():
                first_writing.set()
                release.wait(5.0)
            return real_write(path, obj)

        self.src._write_json = paused_write
        self.src._store_cond.wait = spy_cond_wait
        results, errs = [], []

        def store_one(msgs):
            try:
                results.append(self.src._store_thread(msgs, save=False))
            except BaseException as e:
                errs.append(e)

        t1 = threading.Thread(target=store_one, args=(msgs_bc,))
        t2 = threading.Thread(target=store_one, args=(msgs_abc,))
        t1.start()
        try:
            self.assertTrue(first_writing.wait(5.0))
            t2.start()
            self.assertTrue(second_waiting.wait(5.0))
        finally:
            release.set()
            t1.join(5.0)
            t2.join(5.0)
            self.src._write_json = real_write
            self.src._store_cond.wait = orig_cond_wait
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertEqual(errs, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        topic = results[0]
        self.assertEqual(list(self.src.idx['threads']), [topic])
        self.assertEqual(self.src.idx['threads'][topic]['n'], 3)
        for mid in ('ol-a@example.org', 'ol-b@example.org', 'ol-c@example.org'):
            self.assertEqual(self.src.idx['messages'][mid]['topic'], topic)
        self.assertEqual(len(self.app.topic(topic)['messages']), 3)

        # Failed store leaves no orphan root mapping
        fail_root = 'fail-root@example.org'
        fail_msg = parse_thread_mbox(mbox(mail(
            fail_root, 'A <a@example.org>',
            'Fri, 04 Dec 2026 08:00:00 +0000', 'Fail', '1')))['messages']
        real_write = self.src._write_json
        self.src._write_json = mock.Mock(side_effect=OSError('disk full'))
        try:
            with self.assertRaises(OSError):
                self.src._store_thread(fail_msg, save=False)
        finally:
            self.src._write_json = real_write
        self.assertNotIn(fail_root, self.src.idx['roots'])

        # Bridging two existing cached topics keeps both accessible (so
        # comments, marks, drafts, and local patches on t_right stay intact)
        t_left = self.src._store_thread(
            parse_thread_mbox(mbox(mail(
                'br-1@example.org', 'A <a@example.org>',
                'Fri, 04 Dec 2026 08:00:00 +0000', 'Bridge', '1')))['messages'],
            save=False)
        t_right = self.src._store_thread(
            parse_thread_mbox(mbox(mail(
                'br-2@example.org', 'B <b@example.org>',
                'Fri, 04 Dec 2026 09:00:00 +0000', 'Bridge', '2')))['messages'],
            save=False)
        self.assertNotEqual(t_left, t_right)
        self.app.submit_patch(t_right, 'v1-0001-x.patch', PATCH_V1, 'bot')
        self.app.post_comment(t_right, 'keep me accessible', 'me')
        # Read error on peer aborts safely without mutating either topic
        orig_thread = self.src._thread
        self.src._thread = lambda t: (
            (_ for _ in ()).throw(OSError('unreadable'))
            if t == t_right else orig_thread(t))
        try:
            with self.assertRaises(OSError):
                self.src._store_thread(
                    parse_thread_mbox(mbox(
                        mail('br-1@example.org', 'A <a@example.org>',
                             'Fri, 04 Dec 2026 08:00:00 +0000', 'Bridge', '1'),
                        mail('br-2@example.org', 'B <b@example.org>',
                             'Fri, 04 Dec 2026 09:00:00 +0000', 'Bridge', '2'),
                        mail('br-3@example.org', 'C <c@example.org>',
                             'Fri, 04 Dec 2026 10:00:00 +0000', 'Bridge', '3'),
                    ))['messages'],
                    save=False)
        finally:
            self.src._thread = orig_thread
        self.assertIn(t_right, self.src.idx['threads'])
        self.assertEqual(self.src.idx['messages']['br-2@example.org']['topic'],
                         t_right)
        merged_topic = self.src._store_thread(
            parse_thread_mbox(mbox(
                mail('br-1@example.org', 'A <a@example.org>',
                     'Fri, 04 Dec 2026 08:00:00 +0000', 'Bridge', '1'),
                mail('br-2@example.org', 'B <b@example.org>',
                     'Fri, 04 Dec 2026 09:00:00 +0000', 'Bridge', '2'),
                mail('br-3@example.org', 'C <c@example.org>',
                     'Fri, 04 Dec 2026 10:00:00 +0000', 'Bridge', '3'),
            ))['messages'],
            save=False)
        self.assertEqual(merged_topic, t_left)
        self.assertIn(t_right, self.src.idx['threads'])
        self.assertEqual(self.src.idx['messages']['br-1@example.org']['topic'],
                         t_left)
        self.assertEqual(self.src.idx['messages']['br-2@example.org']['topic'],
                         t_right)
        self.assertEqual(self.src.idx['messages']['br-3@example.org']['topic'],
                         t_left)
        self.assertEqual(len(self.app.activity(t_right)['threads']), 1)
        self.assertEqual(self.src.idx['threads'][t_left]['n'], 3)

        # _ingest_bulk_mbox with an already-indexed multi-topic bridge merges
        # into canonical topic without dropping either topic
        b1 = parse_thread_mbox(mbox(mail(
            'ib-1@example.org', 'A <a@example.org>',
            'Fri, 04 Dec 2026 08:00:00 +0000', 'IB', '1')))['messages']
        b2 = parse_thread_mbox(mbox(mail(
            'ib-2@example.org', 'B <b@example.org>',
            'Fri, 04 Dec 2026 09:00:00 +0000', 'IB', '2',
            'ib-1@example.org')))['messages']
        tb1 = self.src._store_thread(b1, save=False)
        tb2 = self.src._store_thread([dict(b2[0], in_reply_to='', refs=[])],
                                     save=False)
        self.src._ingest_bulk_mbox(b1 + b2)
        self.assertEqual(self.src.idx['threads'][tb1]['n'], 2)
        self.assertIn(tb2, self.src.idx['threads'])

    def test_pagination_offset_duplicates_and_truncated_empty_pages(self):
        # 2-record page size with archive [A, A, A, B] -> offset advances by
        # raw record count (2), not deduplicated count (1).
        ma = mail('dup-a@example.org', 'A <a@example.org>',
                  'Fri, 04 Dec 2026 09:00:00 +0000', 'Dup A', 'body')
        mb = mail('dup-b@example.org', 'B <b@example.org>',
                  'Fri, 04 Dec 2026 10:00:00 +0000', 'Dup B', 'body')
        k0 = bulk_key('2026-11-05', 0)
        k2 = bulk_key('2026-11-05', 2)
        self.fetch.pages[k0] = mbox(ma, ma)
        self.fetch.headers[k0] = {'X-Result-Truncated': 'true'}
        self.fetch.pages[k2] = mbox(ma, mb)
        self.fetch.headers[k2] = {'X-Result-Truncated': 'false'}
        self.assertIsNone(self.src.sync()['error'])
        self.assertEqual(self.paths()[:2], [
            '/m/pgsql-bugs/?q=after:2026-11-05&x=m&o=0',
            '/m/pgsql-bugs/?q=after:2026-11-05&x=m&o=2'])
        self.assertEqual(len(self.app.topics()), 2)

        # Empty trailing page with X-Result-Truncated: true fails without
        # advancing cursor, covered_from, or synced_at.
        tmp_et = tempfile.TemporaryDirectory()
        try:
            fet = FakeFetcher()
            fet.pages[bulk_key('2026-11-05', 0)] = mbox(THREAD[0])
            fet.headers[bulk_key('2026-11-05', 0)] = {
                'X-Result-Truncated': 'true'}
            fet.pages[bulk_key('2026-11-05', 1)] = gzip.compress(b'')
            fet.headers[bulk_key('2026-11-05', 1)] = {
                'X-Result-Truncated': 'true'}
            set_src = MailSource(tmp_et.name, fetcher=fet,
                                 now=lambda: self.now[0], archive='pg.ddx.io')
            st = set_src.sync()
            self.assertIn('empty while still truncated', st['error'])
            self.assertIsNone(set_src.idx['cursor'])
            self.assertIsNone(set_src.idx['covered_from'])
            self.assertIsNone(set_src.idx['synced_at'])
        finally:
            tmp_et.cleanup()

        # JSON fallback hitting MAX_BULK_PAGES while has_more=True fails
        tmp_j = tempfile.TemporaryDirectory()
        try:
            fj = FakeFetcher()
            fj.pages[bulk_key('2026-11-05', 0)] = b'<html>no bulk</html>'
            for i in range(MAX_BULK_PAGES):
                fj.pages[search_key('2026-11-05', i)] = search_json([
                    ('j-%d@example.org' % i, ts(2026, 12, 4, 9, 0, 0),
                     'J %d' % i, 'A <a@example.org>')], has_more=True)
            sj = MailSource(tmp_j.name, fetcher=fj, now=lambda: self.now[0],
                            archive='pg.ddx.io')
            st = sj.sync()
            self.assertIn('remained truncated', st['error'])
            self.assertIsNone(sj.idx['cursor'])
            self.assertIsNone(sj.idx['covered_from'])
        finally:
            tmp_j.cleanup()

        # Empty FIRST JSON page with has_more=True must not commit coverage
        tmp_je = tempfile.TemporaryDirectory()
        try:
            fje = FakeFetcher()
            fje.pages[bulk_key('2026-11-05', 0)] = b'<html>no bulk</html>'
            fje.pages[search_key('2026-11-05', 0)] = search_json(
                [], has_more=True)
            sje = MailSource(tmp_je.name, fetcher=fje, now=lambda: self.now[0],
                             archive='pg.ddx.io')
            st = sje.sync()
            self.assertIn('ended empty', st['error'])
            self.assertIsNone(sje.idx['cursor'])
            self.assertIsNone(sje.idx['covered_from'])
            self.assertIsNone(sje.idx['synced_at'])
        finally:
            tmp_je.cleanup()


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
        self.assertTrue(self.app.cf.wait_idle(5.0))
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
            self.assertTrue(self.app.cf.wait_idle(5.0))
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
        # mail sync completes cleanly; CF outage is reported independently
        self.assertIsNone(st['error'])
        self.assertEqual((st['synced_at'], st['threads']), (NOW, 2))
        self.assertEqual(len(self.app.topics()), 2)
        self.assertTrue(self.app.cf.wait_idle(5.0))
        self.assertIn('could not reach', self.app.cf.status()['error'])
        # an entry that cannot be read for another reason is not an error
        self.fetch.get = real_get
        del self.fetch.pages[DDX + '/api/v2/related?ref=' + REPORT]
        self.now[0] = NOW + 60
        self.fetch.pages[search_key('2026-12-04')] = search_json([])
        self.assertIsNone(self.src.sync()['error'])
        self.assertTrue(self.app.cf.wait_idle(5.0))
        self.assertIsNone(self.app.cf.status()['error'])

    def test_mail_sync_returns_while_cf_blocked_and_dedups_jobs(self):
        cf_entered = threading.Event()
        cf_release = threading.Event()
        related_calls = []
        call_lock = threading.Lock()
        real_get = self.fetch.get

        def gated(path, limit=None, host=None):
            if path.startswith('/api/v2/related'):
                with call_lock:
                    related_calls.append(path)
                cf_entered.set()
                cf_release.wait(5.0)
            return real_get(path, limit, host)

        self.fetch.get = gated
        t_start = threading.Event()
        res = []

        def do_sync():
            res.append(self.src.sync())
            t_start.set()

        th = threading.Thread(target=do_sync)
        th.start()
        try:
            self.assertTrue(t_start.wait(5.0))
            self.assertIsNone(res[0]['error'])
            self.assertEqual(res[0]['state'], 'idle')
            self.assertTrue(cf_entered.wait(5.0))
            cf_st = self.app.cf.status()
            self.assertEqual((cf_st['state'], cf_st['mode']),
                             ('syncing', 'lookup'))
            # Foreground lookup for the exact same root waits on in-flight
            # request instead of issuing a second HTTP call.
            fg_waiting = threading.Event()
            fg_done = threading.Event()
            fg_errs = []
            with self.app.cf._lock:
                inflight_ev = self.app.cf._inflight[REPORT]['event']
            orig_wait = inflight_ev.wait

            def spy_wait(timeout=None):
                fg_waiting.set()
                return orig_wait(timeout)

            inflight_ev.wait = spy_wait

            def run_fg():
                try:
                    self.app.cf_lookup('bug-19999')
                except BaseException as e:
                    fg_errs.append(e)
                finally:
                    fg_done.set()

            fg_th = threading.Thread(target=run_fg, daemon=True)
            fg_th.start()
            self.assertTrue(fg_waiting.wait(5.0))
            self.assertFalse(fg_done.is_set())
            self.assertEqual(len(related_calls), 1)
            # Manual request_sync queued during lookup is NOT lost
            self.fetch.pages['https://commitfest.postgresql.org/open/'] = \
                '<html><title>Commitfest PG20-4</title><table>' \
                '<tr><td><a href="/patch/1/">A</a></td><td>1</td>' \
                '<td>Needs review</td></tr></table></html>'
            self.fetch.pages['https://commitfest.postgresql.org/patch/1/'] = \
                '<html><title>A</title></html>'
            self.app.cf.request_sync(limit=1)
        finally:
            cf_release.set()
            th.join(5.0)
        self.assertTrue(self.app.cf.wait_idle(5.0))
        self.assertTrue(fg_done.wait(5.0))
        self.assertEqual(fg_errs, [])
        self.assertEqual(len(related_calls), 1)
        self.assertIn('https://commitfest.postgresql.org/open/',
                      self.fetch.calls)
        self.assertEqual(self.app.cf.status()['state'], 'idle')
        self.assertEqual(self.app.cf.status()['indexed'], 1)

    def test_request_lookup_merges_duplicate_roots_and_updates_cf_rev(self):
        cf_entered = threading.Event()
        cf_release = threading.Event()
        calls = []
        lock = threading.Lock()
        real_get = self.fetch.get
        r1, r2 = 'r1@example.org', 'r2@example.org'
        self.fetch.pages[DDX + '/api/v2/related?ref=' + r1] = json.dumps(
            {'related': {'commitfest': [
                {'title': 'Item One (Needs review)',
                 'relations': ['commitfest-link'],
                 'url': 'https://commitfest.postgresql.org/55/101/'}]}})
        self.fetch.pages[DDX + '/api/v2/related?ref=' + r2] = json.dumps(
            {'related': {'commitfest': [
                {'title': 'Item Two (Needs review)',
                 'relations': ['commitfest-link'],
                 'url': 'https://commitfest.postgresql.org/55/102/'}]}})

        def gated(path, limit=None, host=None):
            if path.startswith('/api/v2/related'):
                with lock:
                    calls.append(path)
                if path.endswith(r1):
                    cf_entered.set()
                    cf_release.wait(5.0)
            return real_get(path, limit, host)

        self.fetch.get = gated
        # Submit r1 to occupy worker, then submit r2 twice (different lists)
        # with older/newer last_ts and different linked CF ids.
        self.app.cf.request_lookup([('t1', r1, 'S1', [1], NOW)])
        self.assertTrue(cf_entered.wait(5.0))
        self.app.cf.request_lookup([('t2-old', r2, 'Old', [10], NOW - 10)])
        self.app.cf.request_lookup([('t2-new', r2, 'New', [20], NOW + 10)])
        with self.app.cf._job_lock:
            merged = self.app.cf._pending_lookup[r2]
        self.assertEqual(merged, ('t2-new', r2, 'New', [10, 20], NOW + 10))
        rev_before = self.app.cf.rev()
        cf_release.set()
        self.assertTrue(self.app.cf.wait_idle(5.0))
        self.assertEqual(sorted(calls), [
            '/api/v2/related?ref=' + r1,
            '/api/v2/related?ref=' + r2,
        ])
        self.assertGreater(self.app.cf.rev(), rev_before)
        # by_msgid cache invalidated so lookup immediately sees r1 & r2
        self.assertEqual([e['id'] for e in self.app.cf.lookup([r1])], [101])
        self.assertEqual([e['id'] for e in self.app.cf.lookup([r2])], [102])

    def test_cf_progress_does_not_bump_rev_and_status_change_updates_cf_rev(self):
        rev0 = self.app.cf.rev()
        self.app.cf._set_progress(state='syncing', mode='lookup', done=1,
                                  total=5, matched_threads=1)
        self.assertEqual(self.app.cf.rev(), rev0)
        # status() exposes mode and matched_threads
        st = self.app.cf.status()
        self.assertEqual((st['mode'], st['matched_threads']), ('lookup', 1))
        self.app.cf._set(state='idle', mode='', done=0, total=0,
                         matched_threads=0)
        self.assertEqual(self.app.cf.rev(), rev0 + 1)

        # HTTP /api/rev exposes independent cf_rev when CF status changes
        # while entry id stays the same.
        self.fetch.pages[DDX + '/api/v2/related?ref=' + REPORT] = json.dumps(
            {'related': {'commitfest': [
                {'title': 'Fix the crash (Needs review)',
                 'relations': ['commitfest-link'],
                 'url': 'https://commitfest.postgresql.org/55/5924/'}]}})
        self.src.sync()
        self.assertTrue(self.app.cf.wait_idle(5.0))
        srv = Server(self.app, '127.0.0.1', 0)
        base = 'http://127.0.0.1:%d' % srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def get_rev():
                with urllib.request.urlopen(base + '/api/rev',
                                            timeout=5) as resp:
                    return json.loads(resp.read().decode())

            r1 = get_rev()
            self.assertIn('cf_rev', r1)
            self.now[0] = NOW + 90000
            self.fetch.pages[DDX + '/api/v2/related?ref=' + REPORT] = \
                json.dumps({'related': {'commitfest': [
                    {'title': 'Fix the crash (Ready for Committer)',
                     'relations': ['commitfest-link'],
                     'url': 'https://commitfest.postgresql.org/55/5924/'}]}})
            self.app.cf_lookup('bug-19999')
            r2 = get_rev()
            self.assertGreater(r2['cf_rev'], r1['cf_rev'])
            self.assertEqual(self.app.topic('bug-19999')['cf'][0]['status'],
                             'Ready for Committer')
        finally:
            srv.shutdown()
            srv.server_close()

    def test_offline_cf_request_lookup_is_noop(self):
        off = App(self.source(offline=True))
        self.fetch.calls[:] = []
        off.cf.request_lookup([('bug-19999', REPORT, 's', [], NOW)])
        self.assertTrue(off.cf.wait_idle(5.0))
        self.assertEqual(self.fetch.calls, [])

    def test_cf_worker_recovers_after_save_error_and_keeps_errors_separate(self):
        # 1. OSError during _save() must not permanently wedge the CF worker.
        real_save = self.app.cf._save
        failed_once = [False]

        def flaky_save():
            if not failed_once[0]:
                failed_once[0] = True
                raise OSError('disk full')
            return real_save()

        self.app.cf._save = flaky_save
        try:
            with self.assertLogs('pgthreads', level='ERROR'):
                self.app.cf.request_lookup([
                    ('bug-19999', REPORT, 'Bug', [], NOW)])
                self.assertTrue(self.app.cf.wait_idle(5.0))
            st = self.app.cf.status()
            self.assertEqual(st['state'], 'idle')
            self.assertIn('disk full', st['error'])
        finally:
            self.app.cf._save = real_save

        # Next queued job runs normally and clears the lookup error
        self.now[0] = NOW + 8 * 86400
        self.app.cf.request_lookup([('bug-19999', REPORT, 'Bug', [], NOW)])
        self.assertTrue(self.app.cf.wait_idle(5.0))
        self.assertIsNone(self.app.cf.status()['error'])

        # 2. Failed index error is NOT erased by an unrelated lookup success
        self.fetch.pages['https://commitfest.postgresql.org/open/'] = \
            '<html>broken layout</html>'
        self.app.cf.request_sync(limit=1)
        self.assertTrue(self.app.cf.wait_idle(5.0))
        self.assertIn('layout may have changed', self.app.cf.status()['error'])

        r_ok = 'ok-root@example.org'
        self.fetch.pages[DDX + '/api/v2/related?ref=' + r_ok] = \
            '{"related": {"commitfest": []}}'
        self.app.cf.request_lookup([('other', r_ok, 'OK', [], NOW)])
        self.assertTrue(self.app.cf.wait_idle(5.0))
        self.assertIn('layout may have changed', self.app.cf.status()['error'])

        # Retrying index cleanly clears the index error
        self.fetch.pages['https://commitfest.postgresql.org/open/'] = \
            '<html><title>Commitfest PG20-4</title><table>' \
            '<tr><td><a href="/patch/1/">A</a></td><td>1</td>' \
            '<td>Needs review</td></tr></table></html>'
        self.fetch.pages['https://commitfest.postgresql.org/patch/1/'] = \
            '<html><title>A</title></html>'
        self.app.cf.request_sync(limit=1)
        self.assertTrue(self.app.cf.wait_idle(5.0))
        self.assertIsNone(self.app.cf.status()['error'])

    def test_cf_index_sync_preserves_concurrent_lookup_association(self):
        self.fetch.pages['https://commitfest.postgresql.org/open/'] = \
            '<html><title>Commitfest PG20-4</title><table>' \
            '<tr><td><a href="/patch/5924/">Fix</a></td><td>5924</td>' \
            '<td>Needs review</td></tr></table></html>'
        self.fetch.pages[DDX + '/api/v2/related?ref=new@x'] = json.dumps(
            {'related': {'commitfest': [
                {'title': 'Fix (Needs review)',
                 'relations': ['commitfest-link'],
                 'url': 'https://commitfest.postgresql.org/55/5924/'}]}})
        patch_url = 'https://commitfest.postgresql.org/patch/5924/'
        entered = threading.Event()
        release = threading.Event()
        real_get = self.fetch.get

        def gated(path, limit=None, host=None):
            full = 'https://%s%s' % (host, path) if host else path
            if full == patch_url:
                entered.set()
                release.wait(5.0)
                return (b'<html><title>Fix</title><a href="https://'
                        b'www.postgresql.org/message-id/flat/old%40x">t</a>'
                        b'</html>')
            return real_get(path, limit, host)

        self.fetch.get = gated
        t = threading.Thread(target=lambda: self.app.cf.sync())
        t.start()
        try:
            self.assertTrue(entered.wait(5.0))
            self.app.cf.ask('new@x', save=False, by_title=False)
        finally:
            release.set()
            t.join(5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual([e['id'] for e in self.app.cf.lookup(['new@x'])],
                         [5924])
        self.assertEqual([e['id'] for e in self.app.cf.lookup(['old@x'])],
                         [5924])

    def test_cf_worker_handoff_token_prevents_stale_finally_cleanup(self):
        # Worker A retires with token=1, then Worker B starts with token=2
        # before Worker A exits _run_jobs; A calling finally must not touch B.
        cf = self.app.cf
        with cf._job_lock:
            cf._next_worker_id = 2
            cf._worker_token = 2
            cf._worker_running = True
            cf._idle_event.clear()
            cf._pending_lookup.clear()
            cf._pending_index = False
        # Simulate stale Worker A (token=1) exiting right after releasing lock
        cf._run_jobs(1)
        with cf._job_lock:
            self.assertTrue(cf._worker_running)
            self.assertEqual(cf._worker_token, 2)
        self.assertFalse(cf.wait_idle(0))
        # Reset cleanly for tearDown
        with cf._job_lock:
            cf._worker_token = None
            cf._worker_running = False
            cf._idle_event.set()

    def test_cf_foreground_before_todo_snapshot_does_not_skip_patch_page(self):
        self.fetch.pages['https://commitfest.postgresql.org/open/'] = \
            '<html><title>Commitfest PG20-4</title><table>' \
            '<tr><td><a href="/patch/5924/">Fix</a></td><td>5924</td>' \
            '<td>Needs review</td></tr></table></html>'
        self.fetch.pages[DDX + '/api/v2/related?ref=new@x'] = json.dumps(
            {'related': {'commitfest': [
                {'title': 'Fix (Needs review)',
                 'relations': ['commitfest-link'],
                 'url': 'https://commitfest.postgresql.org/55/5924/'}]}})
        self.fetch.pages['https://commitfest.postgresql.org/patch/5924/'] = (
            '<html><title>Fix</title><a href="https://'
            'www.postgresql.org/message-id/flat/old%40x">t</a></html>')
        real_get = self.fetch.get

        def intercept_inprogress(path, limit=None, host=None):
            if host == 'commitfest.postgresql.org' and path == '/inprogress/':
                # Foreground lookup runs after /open/ discovered 5924 but
                # before _sync() snapshots its todo list.
                self.app.cf.ask('new@x', save=False, by_title=False)
            return real_get(path, limit, host)

        self.fetch.get = intercept_inprogress
        self.app.cf.sync()
        self.assertIn('https://commitfest.postgresql.org/patch/5924/',
                      self.fetch.calls)
        self.assertEqual([e['id'] for e in self.app.cf.lookup(['new@x'])],
                         [5924])
        self.assertEqual([e['id'] for e in self.app.cf.lookup(['old@x'])],
                         [5924])

    def test_cf_lookup_yields_while_mail_sync_is_in_threads_phase(self):
        in_threads = [True]
        checked = threading.Event()
        calls = []
        real_get = self.fetch.get

        def spy(path, limit=None, host=None):
            if path.startswith('/api/v2/related'):
                calls.append(path)
            return real_get(path, limit, host)

        self.fetch.get = spy
        orig_yc = self.app.cf._yield_check

        def yc():
            if in_threads[0]:
                checked.set()
            return in_threads[0]

        self.app.cf._yield_check = yc
        try:
            self.app.cf.request_lookup([('bug-19999', REPORT, 's', [], NOW)])
            self.assertTrue(checked.wait(5.0))
            threading.Event().wait(0.08)
            self.assertEqual(calls, [])
            in_threads[0] = False
            self.assertTrue(self.app.cf.wait_idle(5.0))
            self.assertEqual(calls, ['/api/v2/related?ref=' + REPORT])
        finally:
            self.app.cf._yield_check = orig_yc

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

    def test_background_skips_title_search_and_foreground_fills_it_in(self):
        self.fetch.pages[self.key] = '{"related": {"commitfest": []}}'
        row = self.src.idx['threads']['bug-19999']
        row['subject'] = 'BUG #19999: It crashes badly on standby'
        th = self.src._thread('bug-19999')
        th['subject'] = row['subject']
        search = (DDX + '/api/v2/commitfest/search?cf=current&limit=20&q=' +
                  quote('it crashes badly on standby'))
        self.fetch.pages[search] = json.dumps({'results': [
            {'cf_id': 7798, 'title': 'It crashes badly on standby',
             'status': 'Needs review', 'cf_name': 'PG20-4'}]})

        with self.assertLogs('pgthreads', level='INFO') as cm:
            self.app.cf.request_lookup([
                ('bug-19999', REPORT, row['subject'], [], NOW)])
            self.assertTrue(self.app.cf.wait_idle(5.0))
        self.assertTrue(any('cf lookup:' in line and 'related=1(hits=0)' in line
                            and 'title=0(hits=0)' in line for line in cm.output))
        # Background queried only /related, not title search
        self.assertEqual(self.paths(),
                         ['/api/v2/related?ref=' + REPORT])
        self.assertIn(REPORT, self.app.cf.idx['asked'])
        self.assertNotIn(REPORT, self.app.cf.idx['title_asked'])
        # cf_asked stays False so opening the thread triggers title lookup
        self.assertTrue(self.app.cf.asked(REPORT))
        self.assertFalse(self.app.cf.asked(REPORT, row['subject']))
        self.assertFalse(self.app.topic('bug-19999')['cf_asked'])

        # Foreground calls ONLY title search (reuses fresh /related answer)
        self.fetch.calls[:] = []
        got = self.app.cf_lookup('bug-19999')
        self.assertEqual([(e['id'], e['via']) for e in got],
                         [(7798, 'title')])
        self.assertEqual(self.paths(), [
            '/api/v2/commitfest/search?cf=current&limit=20&q=' +
            quote('it crashes badly on standby')])
        self.assertIn(REPORT, self.app.cf.idx['title_asked'])
        self.assertTrue(self.app.topic('bug-19999')['cf_asked'])
        # Opening again the same day makes zero requests
        self.fetch.calls[:] = []
        self.app.cf_lookup('bug-19999')
        self.assertEqual(self.fetch.calls, [])

        # Tomorrow, when /related confirms the link, via promotes to 'index'
        self.now[0] = NOW + 90000
        self.fetch.pages[self.key] = json.dumps({'related': {'commitfest': [
            {'title': 'It crashes badly on standby (Ready for Committer)',
             'relations': ['commitfest-link'],
             'url': 'https://commitfest.postgresql.org/63/7798/'}]}})
        got = self.app.cf_lookup('bug-19999')
        self.assertEqual([(e['id'], e['status'], e['via']) for e in got],
                         [(7798, 'Ready for Committer', 'index')])

    def test_short_subject_and_hit_do_not_require_title_lookup(self):
        # short subject (< 12 chars) is considered completely asked
        self.fetch.pages[DDX + '/api/v2/related?ref=' + OTHER] = \
            '{"related": {"commitfest": []}}'
        other = next(t['name'] for t in self.app.topics()
                     if t['name'] != 'bug-19999')
        self.src.idx['threads'][other]['subject'] = 'tiny bug'
        self.src._thread(other)['subject'] = 'tiny bug'
        self.app.cf.ask(OTHER, 'tiny bug', (), by_title=False)
        self.assertTrue(self.app.topic(other)['cf_asked'])
        # /related hit is also completely asked
        self.app.cf.ask(REPORT, 'It crashes badly on standby everywhere', (),
                        by_title=False)
        self.assertTrue(self.app.topic('bug-19999')['cf_asked'])

    def test_concurrent_bg_related_then_fg_title_does_not_repeat_related(self):
        subject = 'BUG #19999: It crashes badly on standby'
        self.fetch.pages[self.key] = '{"related": {"commitfest": []}}'
        search = (DDX + '/api/v2/commitfest/search?cf=current&limit=20&q=' +
                  quote('it crashes badly on standby'))
        self.fetch.pages[search] = json.dumps({'results': [
            {'cf_id': 7798, 'title': 'It crashes badly on standby',
             'status': 'Needs review', 'cf_name': 'PG20-4'}]})
        entered = threading.Event()
        release = threading.Event()
        real_get = self.fetch.get

        def gated(path, limit=None, host=None):
            if path.startswith('/api/v2/related'):
                entered.set()
                release.wait(5.0)
            return real_get(path, limit, host)

        self.fetch.get = gated
        fg_waiting = threading.Event()
        bg = threading.Thread(
            target=lambda: self.app.cf.ask(
                REPORT, subject, (), save=False, by_title=False))
        fg_out, fg_errs = [], []

        def run_fg():
            try:
                fg_out.append(self.app.cf.ask(
                    REPORT, subject, (), save=True, by_title=True))
            except BaseException as e:
                fg_errs.append(e)

        fg = threading.Thread(target=run_fg)
        bg.start()
        try:
            self.assertTrue(entered.wait(5.0))
            with self.app.cf._lock:
                inflight_ev = self.app.cf._inflight[REPORT]['event']
            orig_wait = inflight_ev.wait

            def spy_wait(timeout=None):
                fg_waiting.set()
                return orig_wait(timeout)

            inflight_ev.wait = spy_wait
            fg.start()
            self.assertTrue(fg_waiting.wait(5.0))
        finally:
            release.set()
            bg.join(5.0)
            fg.join(5.0)
        self.assertFalse(bg.is_alive())
        self.assertFalse(fg.is_alive())
        self.assertEqual(fg_errs, [])
        self.assertEqual(self.paths(), [
            '/api/v2/related?ref=' + REPORT,
            '/api/v2/commitfest/search?cf=current&limit=20&q=' +
            quote('it crashes badly on standby')])
        self.assertEqual(fg_out, [True])
        self.assertEqual([e['id'] for e in self.app.cf.lookup([REPORT])],
                         [7798])

    def test_malformed_title_search_does_not_cache_and_save_true_persists(self):
        subject = 'BUG #19999: It crashes badly on standby'
        self.src.idx['threads']['bug-19999']['subject'] = subject
        self.src._thread('bug-19999')['subject'] = subject
        self.fetch.pages[self.key] = json.dumps({'related': {'commitfest': []}})
        search = (DDX + '/api/v2/commitfest/search?cf=current&limit=20&q=' +
                  quote('it crashes badly on standby'))
        self.fetch.pages[search] = '<html>error</html>'
        self.app.cf.ask(REPORT, subject, (), by_title=True)
        self.assertIn(REPORT, self.app.cf.idx['asked'])
        self.assertNotIn(REPORT, self.app.cf.idx['title_asked'])
        self.assertFalse(self.app.topic('bug-19999')['cf_asked'])

        # Retrying immediately hits only title search, NOT /related
        self.fetch.calls[:] = []
        self.fetch.pages[search] = json.dumps({'results': [
            {'cf_id': 7798, 'title': 'It crashes badly on standby',
             'status': 'Needs review', 'cf_name': 'PG20-4'}]})
        self.assertTrue(self.app.cf.ask(REPORT, subject, (), by_title=True))
        self.assertEqual(self.paths(), [
            '/api/v2/commitfest/search?cf=current&limit=20&q=' +
            quote('it crashes badly on standby')])
        self.assertIn(REPORT, self.app.cf.idx['title_asked'])

        # save=True after save=False fast path persists dirty index to disk
        tmp2 = tempfile.TemporaryDirectory()
        try:
            s2 = MailSource(tmp2.name, fetcher=self.fetch,
                            now=lambda: self.now[0], archive='pg.ddx.io')
            a2 = App(s2)
            a2.cf.ask(REPORT, 'short', (), save=False, by_title=False)
            self.assertFalse(os.path.exists(a2.cf.path))
            a2.cf.ask(REPORT, 'short', (), save=True, by_title=False)
            self.assertTrue(os.path.exists(a2.cf.path))
            with open(a2.cf.path, encoding='utf-8') as f:
                saved = json.load(f)
            self.assertIn(REPORT, saved['asked'])
        finally:
            tmp2.cleanup()

        # Malformed title rows (missing title or non-str status) do not poison
        # the index or record title_asked; title-only failure still persists
        # prior dirty related state when save=True.
        tmp3 = tempfile.TemporaryDirectory()
        try:
            f3 = FakeFetcher()
            f3.pages[self.key] = json.dumps({'related': {'commitfest': []}})
            f3.pages[search] = json.dumps({'results': [{'cf_id': 42}]})
            s3 = MailSource(tmp3.name, fetcher=f3, now=lambda: self.now[0],
                            archive='pg.ddx.io')
            a3 = App(s3)
            a3.cf.ask(REPORT, subject, (), save=False, by_title=False)
            self.assertFalse(os.path.exists(a3.cf.path))
            a3.cf.ask(REPORT, subject, (), save=True, by_title=True)
            self.assertNotIn(REPORT, a3.cf.idx['title_asked'])
            self.assertTrue(os.path.exists(a3.cf.path))
            f3.pages[search] = json.dumps({'results': [{
                'cf_id': 42, 'title': 'It crashes badly on standby',
                'status': 3, 'cf_name': 'PG20-4'}]})
            a3.cf.ask(REPORT, subject, (), save=True, by_title=True)
            self.assertNotIn(REPORT, a3.cf.idx['title_asked'])
            self.assertNotIn('42', a3.cf.idx['entries'])
            f3.pages[search] = json.dumps({'results': [{
                'cf_id': 42.9, 'title': 'It crashes badly on standby',
                'status': 'Committed', 'cf_name': 'PG20-4'}]})
            a3.cf.ask(REPORT, subject, (), save=True, by_title=True)
            self.assertNotIn(REPORT, a3.cf.idx['title_asked'])
            self.assertNotIn('42', a3.cf.idx['entries'])
        finally:
            tmp3.cleanup()

    def test_sync_logs_phase_timings_and_legacy_index_without_title_asked(self):
        # Legacy v=2 index without title_asked loads cleanly
        path = os.path.join(self.tmp.name, 'commitfest', 'index.json')
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            json.dump({'v': 2, 'entries': {}, 'asked': {REPORT: NOW},
                       'synced_at': NOW}, f)
        app = App(self.source())
        self.assertEqual(app.cf.idx['title_asked'], {})
        self.assertTrue(app.cf.asked(REPORT))

        # MailSource.sync emits compact timing/request log
        tmp2 = tempfile.TemporaryDirectory()
        try:
            s2 = MailSource(tmp2.name, fetcher=self.fetch,
                            now=lambda: self.now[0], archive='pg.ddx.io')
            with self.assertLogs('pgthreads', level='INFO') as cm:
                self.assertIsNone(s2.sync()['error'])
            self.assertTrue(any('sync pgsql-bugs:' in line and 'list=' in line
                                and 'threads=' in line and 'patches=' in line
                                for line in cm.output))
        finally:
            tmp2.cleanup()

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

            # remote archive search endpoint deduplicates by thread and links
            # cached topics when already present locally
            self.fetch.down = False
            self.fetch.pages[
                '%s/api/v2/mail/search?q=crash&list=pgsql-bugs&sort=latest'
                '&limit=30&offset=0' % DDX
            ] = json.dumps({
                'total': 3,
                'has_more': False,
                'results': [
                    {'message_id': 'old-123@example.org',
                     'date': '2024-01-01T00:00:00Z',
                     'subject': 'BUG #12345: old crash',
                     'from': 'Bob <bob@example.org>',
                     'thread_id': 1},
                    {'message_id': REPORT, 'date': '2026-12-01T00:00:00Z',
                     'subject': 'BUG #19999: it crashes',
                     'from': 'Ada Example <ada@example.org>',
                     'thread_id': 2},
                    {'message_id': FIX, 'date': '2026-12-02T00:00:00Z',
                     'subject': 'Re: BUG #19999: it crashes',
                     'from': 'Tom Example <tom@example.org>',
                     'thread_id': 2},
                ],
            })
            code, sr = req('/api/search?q=crash&list=pgsql-bugs&limit=10')
            self.assertEqual(code, 200)
            self.assertEqual(len(sr['results']), 2)
            # Sorted newest first regardless of upstream order
            self.assertEqual(sr['results'][0]['topic'], 'bug-19999')
            self.assertEqual(sr['results'][0]['hits'], 2)
            self.assertIsNone(sr['results'][1]['topic'])
            self.assertEqual(sr['results'][1]['title'], 'BUG #12345')
            self.assertEqual(sr['results'][1]['ref'], 'old-123@example.org')
            self.assertGreater(sr['results'][0]['mtime'],
                               sr['results'][1]['mtime'])
            self.assertEqual(req('/api/search?q=')[1]['results'], [])
            self.assertEqual(req('/api/search?q=crash&limit=bad')[0], 400)

            # /api/feed supports remote patch filter, pagination, and You
            # (combining locally reviewed threads with remote from: search)
            self.fetch.pages[
                '%s/api/v2/mail/search?q=filetype%%3Apatch&list=pgsql-bugs'
                '&sort=latest&limit=30&offset=0' % DDX
            ] = json.dumps({
                'total': 2,
                'has_more': True,
                'results': [
                    {'message_id': FIX, 'date': '2026-12-02T00:00:00Z',
                     'subject': 'Re: BUG #19999: it crashes',
                     'from': 'Tom Example <tom@example.org>',
                     'thread_id': 2},
                    {'message_id': 'patch-old@example.org',
                     'date': '2025-06-01T00:00:00Z',
                     'subject': 'BUG #15000: old patch',
                     'from': 'Dev <dev@example.org>',
                     'thread_id': 99},
                ],
            })
            code, fd = req('/api/feed?list=pgsql-bugs&patch=1&limit=10')
            self.assertEqual(code, 200)
            self.assertTrue(fd['has_more'])
            self.assertEqual(fd['next_offset'], 2)
            self.assertEqual([x['name'] for x in fd['items']],
                             ['bug-19999', 'archive:patch-old@example.org'])
            self.assertTrue(fd['items'][1]['has_patches'])

            # Leaving a review comment makes a thread appear in You / mine
            self.app.set_me('reviewer@example.org')
            self.app.post_comment('bug-19999', 'Looks good to me.', None)
            self.fetch.pages[
                '%s/api/v2/mail/search?q=from%%3Areviewer%%40example.org'
                '&list=pgsql-bugs&sort=latest&limit=45&offset=0' % DDX
            ] = json.dumps({
                'total': 1,
                'has_more': False,
                'results': [
                    {'message_id': 'mine-old@example.org',
                     'date': '2025-01-01T00:00:00Z',
                     'subject': 'BUG #14000: my old report',
                     'from': 'Reviewer <reviewer@example.org>',
                     'thread_id': 77},
                ],
            })
            code, you_fd = req('/api/feed?mine=1&limit=10')
            self.assertEqual(code, 200)
            names = [x['name'] for x in you_fd['items']]
            self.assertIn('bug-19999', names)
            self.assertIn('archive:mine-old@example.org', names)
            rev_code, rev_data = req('/api/rev')
            self.assertEqual(rev_code, 200)
            self.assertIn('tab_counts', rev_data)
            self.assertIn('pgsql-bugs', rev_data['tab_counts'])
            self.assertIn('you', rev_data['tab_counts'])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()
