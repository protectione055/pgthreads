"""Shared by the tests: saved pages, a fake archive, sample patches."""

import calendar
import html
import io
import os
import sys
import tempfile
import unittest
from urllib.parse import quote

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from pgthreads.app import App                               # noqa: E402
from pgthreads.maillist import (FetchError, MailSource,     # noqa: E402
                                _content_length)

PATCH_V1 = """From 1111111111111111111111111111111111111111 Mon Sep 17 00:00:00 2001
From: =?UTF-8?q?J=C3=BCrgen?= <j@example.org>
Date: Mon, 2 Nov 2026 10:00:00 -0500
Subject: [PATCH v1 1/1] Fix the off-by-one in
 foo()

The loop stopped one entry early.

Reported-by: Someone <s@example.org>
---
 src/foo.c | 5 +++--
 src/new.c | 2 ++
 2 files changed, 5 insertions(+), 2 deletions(-)
 create mode 100644 src/new.c

diff --git a/src/foo.c b/src/foo.c
index 1111111..2222222 100644
--- a/src/foo.c
+++ b/src/foo.c
@@ -10,8 +10,9 @@ foo(int n)
 	int		i;

-	for (i = 0; i < n - 1; i++)
+	/* visit every entry */
+	for (i = 0; i < n; i++)
 		bar(i);

--- not a file header, just a removed line
+-- and its replacement
 	return;
 }
diff --git a/src/new.c b/src/new.c
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/src/new.c
@@ -0,0 +1,2 @@
+int x;
+int y;
\\ No newline at end of file
--
2.43.0

"""

# v2 keeps the comment line, moves it down by adding a line above, and
# rewrites the loop line.
PATCH_V2 = PATCH_V1.replace('[PATCH v1 1/1]', '[PATCH v2 1/1]').replace(
    '@@ -10,8 +10,9 @@ foo(int n)\n \tint\t\ti;\n',
    '@@ -10,8 +10,10 @@ foo(int n)\n \tint\t\ti;\n+\tint\t\tj = 0;\n').replace(
    '+\tfor (i = 0; i < n; i++)', '+\tfor (i = j; i < n; i++)')



GOOD_DIFF = ('--- a/src/x.c\n+++ b/src/x.c\n@@ -1,2 +1,3 @@\n a\n+b\n c\n')

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures')
NOW = calendar.timegm((2026, 12, 5, 12, 0, 0))
ROOT_ID = '19780-93fb5c0e4ec2af18@postgresql.org'
V2_ID = 'CAGRkXqS9swKbFfPrAyAxHqTiQZTAZMf9whuXDCS8d+-y-xyk0A@mail.gmail.com'
LAST_ID = 'avO3zATY5fikJE5G@paquier.xyz'
TSGIST = 'src/backend/utils/adt/tsgistidx.c'


def fixture(name, mode='r'):
    kw = {} if 'b' in mode else {'encoding': 'utf-8'}
    with open(os.path.join(FIX, name), mode, **kw) as f:
        return f.read()


def list_html(rows, nxt=None):
    """A list page in the markup of the archive.  rows: (msgid, subject,
    author, 'Mon. D, YYYY', 'HH:MM')."""
    out = ['<h2>Quick Links</h2>']
    if nxt:
        out.append('<a href="%s" rel="nofollow">Next</a>' % nxt)
    day = None
    for msgid, subject, author, d, hm in rows:
        if d != day:
            if day:
                out.append('</tbody></table>')
            out.append('<h2>%s</h2><table class="table thread-list"><thead>'
                       '<tr><th scope="col">Thread</th><th scope="col">Author'
                       '</th><th scope="col">Time</th></tr></thead><tbody>'
                       % d)
            day = d
        out.append('<tr><th scope="row"><a href="/message-id/%s">%s</a></th>'
                   '<td>%s</td><td>%s</td></tr>' % (
                       quote(msgid, safe=''), html.escape(subject),
                       html.escape(author), hm))
    out.append('</tbody></table>' if day else
               '<table class="thread-list"></table>')
    return '\n'.join(out)


def thread_html(subject, msgs):
    """A whole-thread page.  msgs: (msgid, from, 'YYYY-MM-DD hh:mm:ss',
    body, [(att id, name)])."""
    out = ['<h1 id="flatMsgSubject" class="subject">%s</h1>'
           % html.escape(subject),
           '<table class="table-sm message-header"><tr><th scope="row">'
           'Lists:</th><td>pgsql-bugs</td></table>']
    for k, (msgid, frm, date, body, atts) in enumerate(msgs):
        out.append(
            '<table class="table-sm table-responsive message-header">'
            '<tr><th scope="row">From:</th><td>%s</td></tr>'
            '<tr><th scope="row">Subject:</th><td>%s%s</td></tr>'
            '<tr><th scope="row">Date:</th><td>%s</td></tr>'
            '<tr><th scope="row">Message-ID:</th><td><a href="/message-id/%s">'
            '%s</a></td></tr></table>' % (
                html.escape(frm), 'Re: ' if k else '', html.escape(subject),
                date, quote(msgid, safe=''), html.escape(msgid)))
        paras = ''.join('<p>%s</p>\n\n' % html.escape(p).replace('\n', '<br>')
                        for p in body.split('\n\n'))
        out.append('<div class="message-content">%s</div>' % paras)
        if atts:
            out.append('<table class="table message-attachments"><tbody>')
            for att_id, name in atts:
                out.append(
                    '<tr><th scope="row"><a href="/message-id/attachment/%d/'
                    '%s">%s</a></th><td>text/x-patch</td><td>1 KB</td></tr>'
                    % (att_id, name, name))
            out.append('</tbody></table>')
    return '\n'.join(out)


NEW_BUG = '19999-aaaa@postgresql.org'
PLAIN = 'plain-1@example.org'
BUG_FORM = ('The following bug has been logged on the website:\n\n'
            'Bug reference:      19999\nLogged by:          Ada Example\n'
            'Email address:      ada(at)example(dot)org\n\nIt crashes.')


class StreamResp:
    """io.BytesIO-backed response double supporting read() and optional read1()."""

    def __init__(self, body=b'ok', headers=None, status=200, chunk=None,
                 has_read1=True, on_read=None):
        self.buf = io.BytesIO(body)
        self.headers = headers or {}
        self.status = status
        self.chunk = chunk
        self.on_read = on_read
        self._has_read1 = has_read1
        if has_read1:
            self.read1 = self._read1

    def _next(self, n):
        if self.on_read is not None:
            self.on_read()
        size = min(n, self.chunk) if self.chunk is not None else n
        return self.buf.read(size)

    def read(self, n=-1):
        return self._next(n)

    def _read1(self, n=-1):
        return self._next(n)

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeFetcher:
    """Serves saved pages by path and counts what was asked for."""

    def __init__(self):
        self.pages = {}
        self.headers = {}
        self.calls = []
        self.down = False

    def get(self, path, limit=None, host=None):
        # pages of the mail archive are kept by path, others by full URL
        if host not in (None, 'www.postgresql.org'):
            path = 'https://%s%s' % (host, path)
        self.calls.append(path)
        if self.down:
            raise FetchError('could not reach www.postgresql.org: no route',
                             True)
        if path not in self.pages:
            raise FetchError('www.postgresql.org answered HTTP 404 for '
                             + path)
        data = self.pages[path]
        return data if isinstance(data, bytes) else data.encode('utf-8')

    def get_with_headers(self, path, limit=None, host=None, on_progress=None):
        full = 'https://%s%s' % (host, path) if host not in (
            None, 'www.postgresql.org') else path
        data = self.get(path, limit, host)
        headers = self.headers.get(full, {})
        if on_progress is not None:
            total = _content_length(headers)
            on_progress(0, total)
            if data:
                on_progress(len(data), total)
        return data, headers

    def flats(self):
        return [c for c in self.calls if c.startswith('/message-id/flat/')]


def flat(msgid):
    return '/message-id/flat/' + quote(msgid, safe='')


def standard_fetcher():
    f = FakeFetcher()
    rows = [
        (V2_ID, 'Re: BUG #19780: gtsvector_picksplit() reads uninitialized '
                'data when called with three entries \U0001F4CE',
         'shihao zhong', 'Nov. 8, 2026', '00:02'),
        (LAST_ID, 'Re: BUG #19780: gtsvector_picksplit() reads uninitialized '
                  'data when called with three entries',
         'Michael Paquier', 'Nov. 11, 2026', '00:33'),
        (NEW_BUG, 'BUG #19999: it crashes', 'PG Bug reporting form',
         'Dec. 4, 2026', '09:15'),
        (PLAIN, 'Odd behaviour of foo', 'Bo Example', 'Dec. 5, 2026',
         '08:00'),
    ]
    f.pages['/list/pgsql-bugs/since/202611051200/'] = list_html(rows)
    real = fixture('thread-bug19780.html')
    f.pages[flat(V2_ID)] = real
    f.pages[flat(LAST_ID)] = real
    f.pages[flat(ROOT_ID)] = real
    f.pages[flat(NEW_BUG)] = thread_html('BUG #19999: it crashes', [
        (NEW_BUG, 'PG Bug reporting form <noreply(at)postgresql(dot)org>',
         '2026-12-04 09:15:00', BUG_FORM, [])])
    f.pages[flat(PLAIN)] = thread_html('Odd behaviour of foo', [
        (PLAIN, 'Bo Example <bo(at)example(dot)org>', '2026-12-05 08:00:00',
         'Hello,\n\nfoo is odd.', [])])
    patch = fixture('att-208479-v2.patch', 'rb')
    f.pages['/message-id/attachment/208479/v2-0001-Fix-gtsvector_picksplit-'
            'with-only-two-entries.patch'] = patch
    f.pages['/message-id/attachment/208154/v1-0001-Fix-gtsvector_picksplit-'
            'with-only-two-entries.patch'] = patch.replace(
                b'Fill the cache for the last entry',
                b'Fill the cache of the last entry')
    return f


class MailBase(unittest.TestCase):
    days = 30

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fetch = standard_fetcher()
        self.now = [NOW]
        self.src = MailSource(self.tmp.name, days=self.days,
                              fetcher=self.fetch, now=lambda: self.now[0])
        self.app = App(self.src)

    def tearDown(self):
        self.tmp.cleanup()

    def topics(self):
        return {t['name']: t for t in self.app.topics()}
