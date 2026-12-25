"""PostgreSQL mailing lists as a data source.

Reads a public archive, one request at a time, and keeps what it read in a
cache directory.  Nothing is ever sent to a list.

The archive is pg.ddx.io by default: a search answers "what is new on this
list" in one request, and a whole thread comes as one mbox of the original
mails, attachments included.  That site welcomes automated readers; its
robots.txt asks for two seconds between requests and for whole threads
rather than single mails, and this module keeps to both.  The archive pages
of www.postgresql.org can be read instead (`--source postgresql.org`).
"""

import base64
import calendar
import email
import email.policy
import email.utils
import gzip
import hashlib
import html as htmllib
import http.client
import inspect
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from html.parser import HTMLParser
import queue
import ssl
from urllib.parse import quote, unquote, urljoin, urlsplit

from . import __version__
from .patch import MAX_TEXT_BYTES, Error, NotFound, split_lines

HOST = 'www.postgresql.org'
log = logging.getLogger('pgthreads')
BASE = 'https://' + HOST
CF_HOST = 'commitfest.postgresql.org'
DDX_HOST = 'pg.ddx.io'
HOSTS = (HOST, CF_HOST, DDX_HOST)       # the only hosts ever contacted
# pg.ddx.io allows identified user-driven tools up to 4 req/s with up to 4 in
# flight on cheap paths (t.mbox.gz, format=json, /api/v2/, /mcp), and one at a
# time on heavy paths (bulk mbox downloads, gitweb).  Other hosts stay serial
# at 1 req/s.
DDX_GAP = 0.25
DDX_HEAVY_GAP = 1.0
DDX_MAX_INFLIGHT = 4
DDX_BG_INFLIGHT = 3
USER_AGENT = 'pgthreads/%s (+https://github.com/protectione055/pgthreads)' % (
    __version__,)
DDX, PGORG = 'pg.ddx.io', 'postgresql.org'
ARCHIVES = (DDX, PGORG)
BUGS = 'pgsql-bugs'
PATCH_SUFFIX = ('.patch', '.diff', '.patch.txt', '.diff.txt')
MAX_PAGE = 16 * 1024 * 1024
MAX_BULK = 64 * 1024 * 1024
MAX_BULK_PAGES = 50
CHUNK_SIZE = 64 * 1024
PROGRESS_INTERVAL = 0.25
PARSE_BATCH = 50
_CLEAR_LIST_PROGRESS = {'stage': '', 'page': 0, 'received_bytes': 0,
                        'total_bytes': None}
DAY = 86400

_ATT_HREF = re.compile(r'^/message-id/attachment/(\d+)/([^/?#]+)$')
_BUG = re.compile(r'\bBUG\s*#\s*(\d+)', re.I)
_VER = re.compile(r'^v(\d+)-')
_MONTHS = {m: k + 1 for k, m in enumerate(
    'jan feb mar apr may jun jul aug sep oct nov dec'.split())}


class FetchError(Error):
    """transient: the site could not be reached or asked us to back off, so
    trying the next page right away is pointless and says nothing about this
    one."""
    status = 502

    def __init__(self, message, transient=False):
        Error.__init__(self, message)
        self.transient = transient


# ------------------------------------------------------------------ fetch

def _is_heavy_ddx(path):
    """Paths on pg.ddx.io that its rate guide asks to fetch one at a time."""
    if path.startswith(('/gitweb/', '/c/')):
        return True
    parts = urlsplit(path)
    if 'x=m' in parts.query.split('&'):
        return True
    return parts.path.endswith('.mbox.gz') and \
        not parts.path.endswith('/t.mbox.gz')


@contextmanager
def _bg_fetch(fetcher):
    """Mark requests made in this thread as background sync so foreground
    user clicks keep a reserved concurrency slot."""
    local = getattr(fetcher, '_local', None)
    if local is None:
        yield
        return
    prev = getattr(local, 'bg', False)
    local.bg = True
    try:
        yield
    finally:
        local.bg = prev


def _content_length(headers):
    """Declared HTTP Content-Length in bytes, or None when absent, invalid,
    ambiguous, or superseded by Transfer-Encoding."""
    if not headers:
        return None
    te = headers.get('Transfer-Encoding') or headers.get('transfer-encoding')
    if te:
        return None
    if hasattr(headers, 'get_all'):
        vals = headers.get_all('Content-Length')
        if not vals:
            return None
        cleaned = [str(v).strip() for v in vals]
        if len(set(cleaned)) != 1:
            return None
        raw = cleaned[0]
    else:
        raw = headers.get('Content-Length')
        if raw is None:
            raw = headers.get('content-length')
    if raw is None:
        return None
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return val if val >= 0 else None


def _read_response(resp, limit, headers=None, on_progress=None,
                   clock=time.monotonic, path='', check_length=True):
    """Read up to limit + 1 bytes from resp, checking Content-Length
    truncation and optionally reporting chunked download progress."""
    total = _content_length(headers if headers is not None
                            else getattr(resp, 'headers', None))
    if on_progress is None:
        data = resp.read(limit + 1)
        if check_length and total is not None and len(data) <= limit and \
                len(data) < total:
            raise FetchError('incomplete response for %s: got %d of %d bytes'
                             % (path or 'request', len(data), total), True)
        return data
    on_progress(0, total)
    data = bytearray()
    read_fn = getattr(resp, 'read1', None) or resp.read
    emitted = 0
    last_emit = None
    while len(data) <= limit:
        size = min(CHUNK_SIZE, limit + 1 - len(data))
        chunk = read_fn(size)
        if not chunk:
            break
        data.extend(chunk)
        if len(data) > limit:
            break
        now = clock()
        if last_emit is None or now - last_emit >= PROGRESS_INTERVAL:
            on_progress(len(data), total)
            last_emit = now
            emitted = len(data)
    if check_length and total is not None and len(data) <= limit and \
            len(data) < total:
        raise FetchError('incomplete response for %s: got %d of %d bytes'
                         % (path or 'request', len(data), total), True)
    if len(data) <= limit and total is not None and len(data) == total and \
            getattr(resp, 'length', None) == 0 and \
            not getattr(resp, 'isclosed', lambda: True)():
        # Python's HTTPResponse.read1() leaves isclosed() False at length 0
        resp.read(0)
    if len(data) <= limit and emitted != len(data):
        on_progress(len(data), total)
    return bytes(data)


def _accepts_progress(fn):
    """Return True if fn accepts an on_progress keyword argument."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.name == 'on_progress' or p.kind == p.VAR_KEYWORD:
            return True
    return False


def _parse_http_proxy(url):
    """Parse an http:// proxy URL into (host, port, headers), or None."""
    if not url:
        return None
    if '://' not in url:
        url = 'http://' + url
    parts = urlsplit(url)
    if parts.scheme.lower() != 'http' or not parts.hostname:
        return None
    try:
        port = parts.port or 80
    except ValueError:
        return None
    headers = {}
    if parts.username is not None:
        creds = '%s:%s' % (unquote(parts.username),
                           unquote(parts.password or ''))
        token = base64.b64encode(creds.encode('utf-8')).decode('ascii')
        headers['Proxy-Authorization'] = 'Basic ' + token
    return parts.hostname, port, headers


def _is_retryable_net_error(err):
    """Return True for transient mid-stream or TLS EOF disconnects worth
    retrying on idempotent GET requests (common behind system proxies)."""
    cur = err
    seen = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (
            ssl.SSLEOFError,
            ssl.SSLZeroReturnError,
            ConnectionResetError,
            ConnectionAbortedError,
            BrokenPipeError,
            TimeoutError,
            http.client.RemoteDisconnected,
            http.client.BadStatusLine,
            http.client.IncompleteRead,
        )):
            return True
        if isinstance(cur, ssl.SSLError) and (
                'UNEXPECTED_EOF' in str(cur) or 'EOF' in str(cur)):
            return True
        nxt = getattr(cur, 'reason', None)
        if isinstance(nxt, BaseException):
            cur = nxt
        elif isinstance(cur, BaseException) and cur.__cause__ is not None:
            cur = cur.__cause__
        else:
            break
    return False


class Fetcher:
    """HTTPS client for the archives with connection reuse and per-host
    rate limits.  Cheap paths on pg.ddx.io run up to 4 concurrent requests
    at <= 4 req/s (with 1 slot reserved for foreground clicks); heavy paths
    and other hosts stay serial.  HTTP 429 pauses all requests to that host."""

    def __init__(self, min_interval=1.0, timeout=30, opener=None,
                 clock=time.monotonic, sleep=time.sleep):
        self.min_interval = max(1.0, float(min_interval))
        self.timeout = timeout
        self._open = opener
        self._clock = clock
        self._sleep = sleep
        self._rate_lock = threading.Lock()
        self._next_at = {}          # rate_key -> monotonic next allowed start
        self._backoff_until = {}    # host -> monotonic end of 429 backoff
        self._waiters = {}          # rate_key -> [(prio, seq), ...]
        self._seq = 0
        self._host_locks = {h: threading.Lock() for h in HOSTS}
        self._ddx_sem = threading.Semaphore(DDX_MAX_INFLIGHT)
        self._ddx_bg_sem = threading.Semaphore(DDX_BG_INFLIGHT)
        self._ddx_heavy_lock = threading.Lock()
        self._local = threading.local()
        self._pools = {h: queue.LifoQueue(maxsize=DDX_MAX_INFLIGHT)
                       for h in HOSTS}
        self._ssl_ctx = ssl.create_default_context()
        if hasattr(ssl, 'OP_IGNORE_UNEXPECTED_EOF'):
            self._ssl_ctx.options |= ssl.OP_IGNORE_UNEXPECTED_EOF
        self._proxy_opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=self._ssl_ctx))
        proxy_url = urllib.request.getproxies().get('https')
        self._use_proxy = bool(proxy_url)
        self._proxy_target = _parse_http_proxy(proxy_url)
        self.count = 0              # requests sent, for whoever measures

    def get(self, path, limit=MAX_PAGE, host=HOST):
        return self._send(path, limit, host)[0]

    def get_with_headers(self, path, limit=MAX_PAGE, host=HOST,
                         on_progress=None):
        return self._send(path, limit, host, on_progress=on_progress)

    def post(self, path, body, headers=None, limit=MAX_PAGE, host=DDX_HOST):
        """A question to the MCP server of pg.ddx.io, as JSON.  It only
        reads, like a GET, and waits its turn like one; nothing else is
        ever posted anywhere.  Returns the answer and its headers."""
        if host != DDX_HOST or path != '/mcp':
            raise FetchError('refusing to post to %r on %r' % (path, host))
        return self._send(path, limit, host,
                          json.dumps(body).encode('utf-8'),
                          dict(headers or {}, **{
                              'Content-Type': 'application/json',
                              'Accept': 'application/json'}))

    @contextmanager
    def _slot(self, host, heavy):
        if host == DDX_HOST and not heavy:
            bg = getattr(self._local, 'bg', False)
            if bg:
                self._ddx_bg_sem.acquire()
            try:
                self._ddx_sem.acquire()
                try:
                    yield
                finally:
                    self._ddx_sem.release()
            finally:
                if bg:
                    self._ddx_bg_sem.release()
        elif host == DDX_HOST:
            with self._ddx_heavy_lock:
                yield
        else:
            with self._host_locks[host]:
                yield

    def _request_keepalive(self, host, path, payload, req_headers, limit,
                           on_progress=None):
        """Send one request over a pooled HTTPS keep-alive connection,
        following up to 5 redirects within HOSTS."""
        method = 'POST' if payload is not None else 'GET'
        cur_host, cur_path = host, path
        for _redir in range(6):
            for fresh in (False, True):
                conn = None
                reused = False
                reported = False
                if not fresh:
                    try:
                        conn = self._pools[cur_host].get_nowait()
                        reused = True
                    except queue.Empty:
                        pass
                if conn is None:
                    if (self._use_proxy and self._proxy_target is not None
                            and not urllib.request.proxy_bypass(cur_host)):
                        phost, pport, pheaders = self._proxy_target
                        conn = http.client.HTTPSConnection(
                            phost, pport, timeout=self.timeout,
                            context=self._ssl_ctx)
                        conn.set_tunnel(cur_host, 443,
                                        headers=pheaders or None)
                    else:
                        conn = http.client.HTTPSConnection(
                            cur_host, timeout=self.timeout,
                            context=self._ssl_ctx)
                try:
                    conn.request(method, cur_path, body=payload,
                                 headers=req_headers)
                    resp = conn.getresponse()
                    status = resp.status
                    reason = resp.reason
                    got = resp.headers
                    cb = on_progress if status < 300 else None
                    if cb is not None:
                        reported = True
                    check_len = status < 300 and status not in (204, 304)
                    data = _read_response(
                        resp, limit, got, on_progress=cb, clock=self._clock,
                        path=cur_path, check_length=check_len)
                    if resp.will_close or not resp.isclosed():
                        conn.close()
                    else:
                        try:
                            self._pools[cur_host].put_nowait(conn)
                        except queue.Full:
                            conn.close()
                    break
                except (http.client.RemoteDisconnected,
                        http.client.BadStatusLine,
                        BrokenPipeError, ConnectionResetError,
                        ConnectionAbortedError, ssl.SSLEOFError,
                        ssl.SSLZeroReturnError):
                    conn.close()
                    if reused:
                        if reported and on_progress is not None:
                            on_progress(0, None)
                        continue    # stale keep-alive socket: retry once
                    raise
                except BaseException:
                    conn.close()
                    raise
            if status in (301, 302, 303, 307, 308):
                loc = got.get('Location')
                if not loc:
                    break
                target = urljoin('https://%s%s' % (cur_host, cur_path), loc)
                parts = urlsplit(target)
                if parts.scheme != 'https' or parts.hostname not in HOSTS:
                    raise FetchError('refusing redirect to %r' % (target,))
                cur_host = parts.hostname
                cur_path = parts.path + ('?' + parts.query if parts.query
                                         else '')
                if status == 303 or (status in (301, 302) and
                                     method == 'POST'):
                    method, payload = 'GET', None
                continue
            if status >= 400:
                raise urllib.error.HTTPError(
                    'https://%s%s' % (cur_host, cur_path),
                    status, reason, got, None)
            return data, got
        raise FetchError('too many redirects for %s' % path)

    def _send(self, path, limit, host, payload=None, headers=None,
              on_progress=None):
        if host not in HOSTS or not path.startswith('/') or \
                path.startswith('//'):
            raise FetchError('refusing to fetch %r from %r' % (path, host))
        req_headers = dict({
            'User-Agent': USER_AGENT,
            'Accept': 'text/html,*/*;q=0.5',
            'Accept-Encoding': 'gzip'}, **(headers or {}))
        heavy = host == DDX_HOST and _is_heavy_ddx(path)
        concurrent = host == DDX_HOST and not heavy
        if concurrent:
            gap = DDX_GAP if self.min_interval <= 1.0 else self.min_interval
            rate_key = (host, 'cheap')
        elif heavy:
            gap = max(self.min_interval, DDX_HEAVY_GAP)
            rate_key = (host, 'heavy')
        else:
            gap = max(self.min_interval, 1.0)
            rate_key = (host, 'serial')

        prio = 1 if getattr(self._local, 'bg', False) else 0
        with self._slot(host, heavy):
            for attempt in range(4):
                ticket = None
                try:
                    while True:
                        with self._rate_lock:
                            if concurrent and ticket is None:
                                self._seq += 1
                                ticket = (prio, self._seq)
                                self._waiters.setdefault(
                                    rate_key, []).append(ticket)
                            now = self._clock()
                            ready = max(self._next_at.get(rate_key, now),
                                        self._backoff_until.get(host, now))
                            if ready <= now:
                                if not concurrent or ticket == min(
                                        self._waiters[rate_key]):
                                    if concurrent:
                                        self._waiters[rate_key].remove(ticket)
                                        ticket = None
                                        # start-to-start spacing so up to 4 run
                                        # in flight
                                        self._next_at[rate_key] = now + gap
                                    self.count += 1
                                    break
                                wait = gap
                            else:
                                wait = ready - now
                        self._sleep(wait)
                finally:
                    if ticket is not None:
                        with self._rate_lock:
                            waiters = self._waiters.get(rate_key)
                            if waiters and ticket in waiters:
                                waiters.remove(ticket)
                try:
                    if self._open is not None or (
                            self._use_proxy and self._proxy_target is None):
                        opener = self._open or self._proxy_opener.open
                        req = urllib.request.Request(
                            'https://' + host + path, data=payload,
                            headers=req_headers)
                        with opener(req, timeout=self.timeout) as r:
                            got = getattr(r, 'headers', None) or {}
                            status = getattr(r, 'status', None)
                            if status is None and hasattr(r, 'getcode'):
                                status = r.getcode()
                            cb = on_progress if (
                                status is None or status < 300) else None
                            check_len = (status not in (204, 304) and
                                         (status is None or status < 300))
                            data = _read_response(
                                r, limit, got, on_progress=cb,
                                clock=self._clock, path=path,
                                check_length=check_len)
                    else:
                        data, got = self._request_keepalive(
                            host, path, payload, req_headers, limit,
                            on_progress=on_progress)
                    break
                except urllib.error.HTTPError as e:
                    if e.code == 429:
                        try:
                            told = float(e.headers.get('Retry-After'))
                        except (AttributeError, TypeError, ValueError):
                            told = 0.0
                        delay = min(max(told, 10.0 * (attempt + 1)), 120.0)
                        with self._rate_lock:
                            until = self._clock() + delay
                            if until > self._backoff_until.get(host, 0.0):
                                self._backoff_until[host] = until
                        if attempt < 3:
                            self._sleep(delay)
                            continue
                    raise FetchError('%s answered HTTP %d for %s' % (
                        host, e.code, path), e.code == 429 or e.code >= 500)
                except (urllib.error.URLError, OSError,
                        http.client.HTTPException) as e:
                    if payload is None and attempt < 3 and \
                            _is_retryable_net_error(e):
                        self._sleep(0.5 * (2 ** attempt))
                        continue
                    raise FetchError('could not reach %s: %s' % (
                        host, getattr(e, 'reason', None) or e), True)
                finally:
                    if not concurrent:
                        with self._rate_lock:
                            self._next_at[rate_key] = self._clock() + gap
        if len(data) > limit:
            raise FetchError('%s is larger than %d bytes' % (path, limit))
        enc = got.get('Content-Encoding') or got.get('content-encoding') or ''
        if 'gzip' in enc.lower() and data[:2] == b'\x1f\x8b':
            try:
                data = gzip.decompress(data)
            except (OSError, EOFError, ValueError):
                raise FetchError('%s came with broken gzip encoding' % path)
            if len(data) > limit:
                raise FetchError('%s is larger than %d bytes' % (path, limit))
        return data, got


# ------------------------------------------------------------------ parse

def _squash(s):
    return ' '.join(s.split())


def _parse_day(text):
    """'Nov. 25, 2026' -> (2026, 11, 25), or None."""
    m = re.match(r'^([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),\s+(\d{4})$',
                 text.strip())
    if not m or m.group(1).lower() not in _MONTHS:
        return None
    return int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2))


def _parse_stamp(text):
    """'2026-10-21 18:00:01' (UTC) -> epoch seconds, or None."""
    m = re.match(r'^(\d{4})-(\d\d)-(\d\d)[ T](\d\d):(\d\d)(?::(\d\d))?',
                 text.strip())
    if not m:
        return None
    g = [int(x or 0) for x in m.groups()]
    try:
        return calendar.timegm((g[0], g[1], g[2], g[3], g[4], g[5]))
    except (ValueError, OverflowError):
        return None


class _ListParser(HTMLParser):
    def __init__(self, list_name):
        HTMLParser.__init__(self)
        self.list_name = list_name
        self.messages, self.next = [], None
        self.day = None
        self.row = None
        self.cap = None             # [kind, text parts, extra]

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'h2':
            self.cap = ['h2', [], None]
        elif tag == 'tr':
            self.row = {'cells': []}
        elif tag == 'a':
            href = a.get('href') or ''
            if (self.row is not None and 'msgid' not in self.row and
                    href.startswith('/message-id/') and
                    href.count('/') == 2):
                self.row['msgid'] = unquote(href[len('/message-id/'):])
                self.cap = ['subject', [], None]
            elif self.row is None and href.startswith(
                    '/list/%s/since/' % self.list_name):
                self.cap = ['nav', [], href]
        elif tag == 'td' and self.row is not None:
            self.cap = ['td', [], None]

    def handle_data(self, data):
        if self.cap:
            self.cap[1].append(data)

    def handle_endtag(self, tag):
        cap = self.cap
        text = ''.join(cap[1]) if cap else ''
        if tag == 'h2' and cap and cap[0] == 'h2':
            self.day = _parse_day(text) or self.day
            self.cap = None
        elif tag == 'a' and cap and cap[0] == 'subject':
            self.row['subject'] = text
            self.cap = None
        elif tag == 'a' and cap and cap[0] == 'nav':
            if text.strip() == 'Next':
                self.next = cap[2]
            self.cap = None
        elif tag == 'td' and cap and cap[0] == 'td':
            self.row['cells'].append(_squash(text))
            self.cap = None
        elif tag == 'tr' and self.row is not None:
            row, self.row = self.row, None
            m = re.match(r'^(\d\d):(\d\d)$', row['cells'][1]) if (
                'msgid' in row and len(row['cells']) >= 2) else None
            if not m or not self.day:
                return
            subject = row.get('subject', '')
            attach = '\U0001F4CE' in subject
            self.messages.append({
                'msgid': row['msgid'],
                'subject': _squash(subject.replace('\U0001F4CE', '')),
                'author': row['cells'][0],
                'ts': calendar.timegm(self.day + (int(m.group(1)),
                                                  int(m.group(2)), 0)),
                'attach': attach})


def parse_list_page(html, list_name='pgsql-bugs'):
    """One page of /list/<name>/since/<stamp>/: one row per message.

    Returns {'messages': [{msgid, subject, author, ts, attach}], 'next': path}.
    """
    p = _ListParser(list_name)
    p.feed(html)
    p.close()
    return {'messages': p.messages, 'next': p.next}


class _ThreadParser(HTMLParser):
    def __init__(self):
        HTMLParser.__init__(self)
        self.subject = ''
        self.messages = []
        self.mode = None            # 'h1', 'head', 'body', 'att'
        self.hdr = None
        self.cell = None            # [tag, parts]
        self.key = None
        self.depth = 0
        self.body = None
        self.in_p = 0
        self.att = None

    @staticmethod
    def _cls(a):
        return (a.get('class') or '').split()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self.mode == 'body':
            if tag == 'div':
                self.depth += 1
            elif tag == 'br':
                self.body.append('\n')
            elif tag == 'p':
                self.in_p += 1
            return
        if tag == 'h1' and a.get('id') == 'flatMsgSubject':
            self.mode, self.cell = 'h1', ['h1', []]
        elif tag == 'table' and 'message-header' in self._cls(a):
            self.mode, self.hdr = 'head', {}
        elif tag == 'table' and 'message-attachments' in self._cls(a):
            self.mode = 'att'
        elif tag == 'div' and 'message-content' in self._cls(a):
            if self.messages:
                self.mode, self.depth, self.body, self.in_p = 'body', 1, [], 0
        elif self.mode == 'head' and tag in ('th', 'td'):
            self.cell = [tag, []]
        elif self.mode == 'att':
            if tag == 'tr':
                self.att = {'cells': []}
            elif tag == 'a' and self.att is not None:
                m = _ATT_HREF.match(a.get('href') or '')
                if m:
                    self.att.update(id=int(m.group(1)),
                                    name=unquote(m.group(2)),
                                    path=a['href'])
            elif tag == 'td' and self.att is not None:
                self.cell = ['td', []]

    def handle_data(self, data):
        if self.mode == 'body':
            if self.in_p or data.strip():
                self.body.append(data.replace('\r', ''))
        elif self.cell is not None:
            self.cell[1].append(data)

    def handle_endtag(self, tag):
        if self.mode == 'body':
            if tag == 'p':
                self.in_p = max(0, self.in_p - 1)
                self.body.append('\n\n')
            elif tag == 'div':
                self.depth -= 1
                if self.depth == 0:
                    text = re.sub(r'\n{3,}', '\n\n', ''.join(self.body))
                    self.messages[-1]['body'] = text.strip('\n')
                    self.mode = None
            return
        if self.mode == 'h1' and tag == 'h1':
            self.subject = _squash(''.join(self.cell[1]))
            self.mode = self.cell = None
        elif self.mode == 'head':
            if tag == 'th' and self.cell:
                self.key = _squash(''.join(self.cell[1])).rstrip(':').lower()
                self.cell = None
            elif tag == 'td' and self.cell:
                if self.key:
                    self.hdr.setdefault(self.key,
                                        _squash(''.join(self.cell[1])))
                self.cell = self.key = None
            elif tag == 'table':
                h = self.hdr
                if 'from' in h and h.get('message-id'):
                    self.messages.append({
                        'msgid': h['message-id'], 'from': h['from'],
                        'to': h.get('to', ''), 'cc': h.get('cc', ''),
                        'subject': h.get('subject', ''),
                        'date': h.get('date', ''),
                        'ts': _parse_stamp(h.get('date', '')) or 0,
                        'body': '', 'attachments': []})
                self.mode = self.hdr = None
        elif self.mode == 'att':
            if tag == 'td' and self.cell:
                self.att['cells'].append(_squash(''.join(self.cell[1])))
                self.cell = None
            elif tag == 'tr' and self.att is not None:
                att, self.att = self.att, None
                if 'id' in att and self.messages:
                    c = att.pop('cells') + ['', '']
                    att.update(ctype=c[0], size=c[1])
                    self.messages[-1]['attachments'].append(att)
            elif tag == 'table':
                self.mode = None


def parse_thread_page(html):
    """/message-id/flat/<id>: every message of a thread, oldest first.

    Returns {'subject', 'messages': [{msgid, from, to, cc, subject, date, ts,
    body, attachments: [{id, name, path, ctype, size}]}]}.
    """
    p = _ThreadParser()
    p.feed(html)
    p.close()
    return {'subject': p.subject or (p.messages[0]['subject']
                                     if p.messages else ''),
            'messages': p.messages}


# ------------------------------------------------------- parse: raw mail

def _first_id(value):
    """The first Message-ID in a header value, without the brackets."""
    m = re.search(r'<([^<>\s]+)>', value or '')
    return m.group(1) if m else (value or '').strip()


def _header(msg, name):
    try:
        return _squash(str(msg[name] or ''))
    except Exception:           # a header the parser cannot make sense of
        return ''


def _part_text(part):
    try:
        text = part.get_content()
    except (LookupError, UnicodeError, ValueError):
        text = None
    if not isinstance(text, str):
        text = (part.get_payload(decode=True) or b'').decode(
            'utf-8', errors='replace')
    return text.replace('\r\n', '\n').replace('\r', '\n')


def _html_to_text(text):
    text = re.sub(r'(?is)<(script|style)\b.*?</\1>', '', text)
    text = re.sub(r'(?i)<br\s*/?>|</(p|div|tr|li|h\d)>', '\n', text)
    return htmllib.unescape(re.sub(r'<[^>]+>', '', text))


def _human_size(n):
    return '%d bytes' % n if n < 1024 else '%.1f KB' % (n / 1024.0) \
        if n < 1024 * 1024 else '%.1f MB' % (n / 1048576.0)


def parse_mail(raw):
    """One mail as the archive stores it -> the fields pgthreads keeps, or
    None when it has no Message-ID.  Attachments carry their bytes in
    'data'."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    msgid = _first_id(_header(msg, 'Message-ID'))
    if not msgid:
        return None
    try:
        when = email.utils.parsedate_to_datetime(_header(msg, 'Date'))
        ts = int(when.timestamp()) if when.tzinfo else calendar.timegm(
            when.timetuple())
    except (TypeError, ValueError, OverflowError):
        ts = 0
    try:
        part = msg.get_body(preferencelist=('plain', 'html'))
    except Exception:
        part = None
    body = ''
    if part is not None:
        body = _part_text(part)
        if part.get_content_type() == 'text/html':
            body = _html_to_text(body)
    body = re.sub(r'\n{3,}', '\n\n', body).strip('\n')
    attachments = []
    try:
        parts = list(msg.iter_attachments())
    except Exception:
        parts = []
    for k, a in enumerate(parts):
        name = a.get_filename()
        if not name:
            continue
        data = a.get_payload(decode=True) or b''
        attachments.append({
            # there is no attachment number in a mail; make a stable one
            'id': int(hashlib.sha1(('%s\0%d\0%s' % (msgid, k, name)).encode(
                'utf-8')).hexdigest()[:12], 16),
            'name': _squash(name), 'path': '', 'of': msgid,
            'ctype': a.get_content_type(), 'size': _human_size(len(data)),
            'data': data})
    refs = re.findall(r'<([^<>\s]+)>', _header(msg, 'References'))
    return {'msgid': msgid, 'from': _header(msg, 'From'),
            'to': _header(msg, 'To'), 'cc': _header(msg, 'Cc'),
            'subject': _header(msg, 'Subject'),
            'date': time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(ts)),
            'ts': ts, 'body': body, 'attachments': attachments,
            'in_reply_to': _first_id(_header(msg, 'In-Reply-To')) or (
                refs[-1] if refs else ''),
            'refs': refs}


def parse_thread_mbox(raw, on_batch=None, stats=None):
    """A thread as one mbox (gzipped or not): every mail, oldest first.

    Returns {'subject', 'messages'} like parse_thread_page, each message
    also with 'in_reply_to'.  When on_batch is given, it is called with each
    batch of up to PARSE_BATCH unique valid messages (and the remainder) as
    they are parsed.  When stats is a dict, fills 'raw', 'valid', 'unique'.
    """
    if raw[:2] == b'\x1f\x8b':
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError, ValueError):
            raise FetchError('the thread came as a broken gzip file')
    raw_chunks = re.split(rb'(?m)^From [^\n]*\n', raw)[1:]
    seen, msgs, batch, valid = set(), [], [], 0
    for chunk in raw_chunks:
        # a body line that starts with "From " is stored as ">From "
        m = parse_mail(re.sub(rb'(?m)^>(>*From )', rb'\1', chunk))
        if m:
            valid += 1
            if m['msgid'] not in seen:
                seen.add(m['msgid'])
                msgs.append(m)
                if on_batch is not None:
                    batch.append(m)
                    if len(batch) >= PARSE_BATCH:
                        on_batch(batch)
                        batch = []
    if on_batch is not None and batch:
        on_batch(batch)
    if stats is not None:
        stats['raw'] = len(raw_chunks)
        stats['valid'] = valid
        stats['unique'] = len(msgs)
        stats['digest'] = hashlib.sha1(raw).digest()
    msgs.sort(key=lambda m: m['ts'])
    return {'subject': msgs[0]['subject'] if msgs else '', 'messages': msgs}


def sender_name(from_header):
    name = from_header.split('<')[0].strip().strip('"').strip()
    return name or from_header.strip('<> ') or 'unknown'


def slug(s):
    s = re.sub(r'[^0-9a-z]+', '-', s.lower()).strip('-')
    return s[:40] or 'x'


_EMAIL = re.compile(r'^[^\s@<>,;]+@[^\s@<>,;]+\.[^\s@<>,;]+$')
_CF_LINK = re.compile(r'(?<![\w.-])https?://commitfest\.postgresql\.org/'
                      r'(?:patch/(\d+)|\d+/(\d+))(?!\w)')


def sender_addr(from_header):
    """The address in a From line as the archive shows it:
    'A B <a(dot)b(at)c(dot)org>' -> 'a.b@c.org'.  '' when there is none."""
    m = re.search(r'<([^<>]+)>', from_header or '')
    addr = (m.group(1) if m else from_header or '').strip().lower()
    addr = addr.replace('(at)', '@').replace('(dot)', '.')
    return addr if _EMAIL.match(addr) else ''


def cf_links(text):
    """Numbers of the CommitFest entries a text links to."""
    return sorted({int(a or b) for a, b in _CF_LINK.findall(text or '')})


def is_patch_name(name):
    return name.lower().endswith(PATCH_SUFFIX)


def _safe_name(name):
    name = re.sub(r'[^A-Za-z0-9._+-]', '_', name.replace('\\', '/')
                  .rsplit('/', 1)[-1])
    return ('_' + name[1:]) if name[:1] in ('.', '') else name


# ----------------------------------------------------------------- source

class MailSource:
    """Data source: the threads of one list, cached under data_dir."""

    kind = 'list'

    def __init__(self, data_dir, list_name=BUGS, days=None,
                 fetcher=None, offline=False, now=time.time, archive=PGORG):
        if not re.match(r'^[a-z0-9-]+$', list_name):
            raise Error('bad list name: %r' % (list_name,))
        if archive not in ARCHIVES:
            raise Error('source must be one of: ' + ', '.join(ARCHIVES))
        self.archive = archive
        self.data_dir = os.path.realpath(os.path.expanduser(data_dir))
        self.list_name = list_name
        # pgsql-bugs is small enough to read a month of and to fetch every
        # patch for.  Busier lists start with a week, and their patches are
        # fetched when a thread is opened.
        self.step = 30 if list_name == BUGS else 7
        self.bulk_patches = list_name == BUGS
        self.shared = None          # a Lists, when several lists are open
        self.cf_hook = None         # called at the end of a sync, see _sync
        self.days = self.step
        self.offline = offline
        self.fetcher = fetcher or Fetcher()
        self._now = now
        self.dir = os.path.join(self.data_dir, 'lists', list_name)
        os.makedirs(os.path.join(self.dir, 'threads'), exist_ok=True)
        os.makedirs(os.path.join(self.dir, 'att'), exist_ok=True)
        self._lock = threading.RLock()
        self._sync_lock = threading.Lock()
        self._store_cond = threading.Condition(self._lock)
        self._active_msgids = set()
        self._active_topics = set()
        self._att_cond = threading.Condition()
        self._active_att_paths = set()
        self._thread_inflight = {}
        self._wake = threading.Event()
        self._rev = 0
        self._tcache = {}
        self._idx_mtime = None
        self._st = {'state': 'idle', 'phase': '', 'stage': '', 'page': 0,
                    'received_bytes': 0, 'total_bytes': None, 'done': 0,
                    'total': 0, 'error': None, 'error_at': None}
        self.idx = {'messages': {}, 'roots': {}, 'threads': {},
                    'cursor': None, 'covered_from': None, 'synced_at': None,
                    'days': None}
        self._load_index()
        self.days = self._check_days(days or self.idx.get('days') or
                                     self.step)
        self._backfill()

    def _backfill(self):
        """Summaries written by an earlier version lack some fields."""
        changed = False
        for topic, row in list(self.idx['threads'].items()):
            if 'addrs' in row and 'cf' in row and 'by' in row:
                continue
            try:
                th = self._thread(topic)
            except (Error, OSError, ValueError):
                continue
            row['cf'], row['addrs'] = self._cf_ids(th), self._addrs(th)
            row['by'] = self._by(th)
            changed = True
        if changed:
            self._save_index()

    @staticmethod
    def _cf_ids(th):
        return sorted({n for m in th['messages'] for n in cf_links(m['body'])})

    @staticmethod
    def _addrs(th):
        return sorted({a for a in (sender_addr(m['from'])
                                   for m in th['messages']) if a})

    @staticmethod
    def _by(th):
        """When each mail of a thread was written, and from which address:
        enough to tell what came after a given mail without reading it."""
        return sorted([m['ts'], sender_addr(m['from'])]
                      for m in th['messages'])

    @staticmethod
    def _check_days(days):
        if isinstance(days, bool) or not isinstance(days, int) or \
                days < 1 or days > 3660:
            raise Error('days must be a number between 1 and 3660')
        return days

    def set_days(self, days):
        """Change how far back the list goes.  The next sync fills it in."""
        days = self._check_days(days)
        with self._lock:
            self.days = self.idx['days'] = days
        self._save_index()

    # ---- index file

    def _index_path(self):
        return os.path.join(self.dir, 'index.json')

    @staticmethod
    def _write_json(path, obj):
        tmp = '%s.tmp.%d.%d' % (path, os.getpid(), threading.get_ident())
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, path)

    def _load_index(self):
        """Pick up an index that another pgthreads process wrote."""
        path = self._index_path()
        try:
            mtime = os.stat(path).st_mtime_ns
        except OSError:
            return
        with self._lock:
            if mtime == self._idx_mtime:
                return
            try:
                with open(path, encoding='utf-8') as f:
                    idx = json.load(f)
            except (OSError, ValueError):
                return
            for k, v in self.idx.items():
                idx.setdefault(k, v)
            self.idx = idx
            self._idx_mtime = mtime
            self._tcache.clear()
            self._rev += 1

    def _save_index(self):
        with self._lock:
            self._write_json(self._index_path(), self.idx)
            try:
                self._idx_mtime = os.stat(self._index_path()).st_mtime_ns
            except OSError:
                pass
            self._rev += 1

    def _fresh(self):
        if not self._sync_lock.locked():
            self._load_index()

    # ---- the data source interface

    def label(self):
        return '%s, last %d days' % (self.list_name, self.days)

    def rev(self):
        self._fresh()
        return self._rev

    def status(self):
        with self._lock:
            st = dict(self._st)
            st.update(synced_at=self.idx.get('synced_at'),
                      threads=len(self.idx['threads']), offline=self.offline,
                      list=self.list_name, days=self.days, step=self.step,
                      checked_at=self.idx.get('cursor'),
                      archive=self.archive)
        return st

    def resolve(self, topic):
        if isinstance(topic, str):
            m = re.match(r'^(?:bug\s*)?#?\s*(\d+)$', topic.strip(), re.I)
            if m and 'bug-' + m.group(1) in self.idx['threads']:
                return 'bug-' + m.group(1)
        return topic

    def check_topic(self, topic):
        self._fresh()
        if not isinstance(topic, str) or topic not in self.idx['threads']:
            raise NotFound(
                'no such topic: %r. Topics are named like "bug-19780"; '
                'use list_topics to see what is cached.' % (topic,))

    def _window_start(self):
        return self._now() - self.days * DAY

    def list_topics(self, include_old=False):
        self._fresh()
        start = self._window_start()
        out = []
        with self._lock:
            rows = list(self.idx['threads'].values())
        for t in rows:
            if not include_old and t['last_ts'] < start and not t.get('pinned'):
                continue
            out.append({
                'name': t['topic'],
                'title': 'BUG #%s' % t['bug'] if t['bug'] else '',
                'subject': t['subject'], 'status': '', 'mtime': t['last_ts'],
                'has_patches': t['n_sets'] > 0, 'bug': t['bug'],
                'reporter': t['reporter'], 'replies': t['n'] - 1,
                'last_author': t['last_author'], 'list': self.list_name,
                'cf': t.get('cf') or [], 'addrs': t.get('addrs') or [],
                'by': t.get('by') or []})
        return out

    def pending_topics(self):
        """Threads the list index showed but that were not read yet: one
        row per subject, from what the index says.  They fill the list
        within seconds of the first sync; reading a thread replaces its
        row with the real one."""
        self._fresh()
        start = self._window_start()

        def key(subject):
            return re.sub(r'^(?:(?:re|fwd?)\s*:\s*)+', '', _squash(subject),
                          flags=re.I)

        with self._lock:
            # a known thread with new mail keeps its row until it is re-read
            have = {key(t['subject']).lower()
                    for t in self.idx['threads'].values()}
            mails = [(m['ts'], msgid, m['s'], m.get('f') or '')
                     for msgid, m in self.idx['messages'].items()
                     if not m.get('topic') and m.get('s') is not None and
                     m['ts'] >= start and m.get('fail', 0) < 3]
        groups = {}
        for mail in sorted(mails):
            groups.setdefault(key(mail[2]).lower(), []).append(mail)
        out = []
        for k, group in groups.items():
            if k in have:
                continue
            first, last = group[0], group[-1]
            subject = key(first[2])
            bug = _BUG.search(subject) if self.list_name == BUGS else None
            # when the oldest mail seen is itself a reply, the thread began
            # before the window: who started it and how many answered is
            # not known until it is read
            began = not re.match(r'^\s*(?:re|fwd?)\s*:', first[2], re.I)
            out.append({
                'name': 'pending:' + last[1], 'pending': True, 'ref': last[1],
                'title': 'BUG #%s' % bug.group(1) if bug else '',
                'subject': subject, 'status': '', 'mtime': last[0],
                'has_patches': False,
                'bug': int(bug.group(1)) if bug else None,
                'reporter': sender_name(first[3]) if began else '',
                'replies': len(group) - 1 if began else None,
                'last_author': sender_name(last[3]), 'list': self.list_name,
                'cf': [], 'addrs': sorted({sender_addr(x[3]) for x in group}
                                          - {''}),
                'by': [[x[0], sender_addr(x[3])] for x in group]})
        return out

    def _thread(self, topic):
        self.check_topic(topic)
        path = os.path.join(self.dir, 'threads', topic + '.json')
        try:
            mtime = os.stat(path).st_mtime_ns
        except OSError:
            raise NotFound('thread %s is not in the cache' % topic)
        with self._lock:
            hit = self._tcache.get(topic)
            if hit and hit[0] == mtime:
                return hit[1]
        with open(path, encoding='utf-8') as f:
            th = json.load(f)
        with self._lock:
            if len(self._tcache) > 200:
                self._tcache.clear()
            self._tcache[topic] = (mtime, th)
        return th

    @staticmethod
    def _mail_path(k, m):
        return 'mail/%02d-%s.txt' % (k + 1, slug(sender_name(m['from'])))

    @staticmethod
    def _mail_lines(m):
        return ['From: ' + m['from'], 'Date: %s UTC' % m['date'],
                'Subject: ' + m['subject'], 'Message-ID: ' + m['msgid'],
                ''] + split_lines(m['body'])

    @staticmethod
    def _sets(th):
        """One patch set per message that carries patch attachments."""
        sets, seen = [], set()
        for k, m in enumerate(th['messages']):
            atts = [a for a in m['attachments'] if is_patch_name(a['name'])]
            if not atts:
                continue
            vers = set()
            for a in atts:
                vm = _VER.match(a['name'])
                vers.add(int(vm.group(1)) if vm else None)
            ver = vers.pop() if len(vers) == 1 else None
            who = sender_name(m['from'])
            day = m['date'][:10]
            if ver is not None:
                base = 'v%d' % ver
                if base in seen:
                    base = '%s-%s' % (base, slug(who))
            else:
                base = '%s-%s' % (slug(who), day)
            sid, n = base, 2
            while sid in seen:
                sid, n = '%s-%d' % (base, n), n + 1
            seen.add(sid)
            sets.append({
                'id': sid, 'version': ver, 'depth': 0, 'mtime': m['ts'],
                'files': ['%d/%s' % (a['id'], _safe_name(a['name']))
                          for a in atts],
                'origin': 'list', 'author': who, 'date': day, 'msg': k + 1,
                'label': '%s%s · %s' % ('v%d · ' % ver if ver is not None
                                        else '', who, day)})
        return sets

    def patch_sets(self, topic):
        return self._sets(self._thread(topic))

    @staticmethod
    def default_set(sets):
        return max(sets, key=lambda s: s['mtime'])['id'] if sets else None

    def detail(self, topic):
        th = self._thread(topic)
        sets = self._sets(th)
        by_msg = {s['msg']: s['id'] for s in sets}
        number = {m['msgid']: k + 1 for k, m in enumerate(th['messages'])}
        msgs = []
        for k, m in enumerate(th['messages']):
            url = '%s/message-id/%s' % (BASE, quote(m['msgid'], safe=''))
            msgs.append({
                # which mail of the thread this one answers, when known
                'reply_to': number.get(m.get('in_reply_to')),
                'n': k + 1, 'from': m['from'], 'name': sender_name(m['from']),
                'to': m.get('to', ''), 'cc': m.get('cc', ''),
                'date': m['date'], 'ts': m['ts'], 'subject': m['subject'],
                'msgid': m['msgid'], 'refs': list(m.get('refs') or ()),
                'body': m['body'],
                'file': self._mail_path(k, m),
                'url': url,
                'set': by_msg.get(k + 1),
                'attachments': [{'name': a['name'], 'size': a['size'],
                                 'url': BASE + a['path'] if a['path']
                                 else url,
                                 'patch': is_patch_name(a['name'])}
                                for a in m['attachments']]})
        return {
            'title': 'BUG #%s' % th['bug'] if th['bug'] else '',
            'subject': th['subject'], 'status': '', 'meta': [], 'notes': None,
            'bug': th['bug'], 'reporter': th['reporter'], 'messages': msgs,
            'cf_ids': self._cf_ids(th),
            'fetched_at': self.idx['threads'][topic].get('fetched_at'),
            'url': '%s/message-id/flat/%s' % (BASE, quote(th['root'],
                                                          safe=''))}

    def thread_text(self, topic, from_mail=1, limit=60000):
        """The thread as plain text, for agents, starting at mail from_mail."""
        th = self._thread(topic)
        total = len(th['messages'])
        if (isinstance(from_mail, bool) or not isinstance(from_mail, int) or
                not 1 <= from_mail <= total):
            raise Error('from_mail must be between 1 and %d' % total)
        out, size = [], 0
        for k, m in enumerate(th['messages']):
            if k + 1 < from_mail:
                continue
            part = ['--- mail %d of %d' % (k + 1, total)]
            part.extend(self._mail_lines(m))
            for a in m['attachments']:
                part.append('[attachment: %s, %s]' % (a['name'], a['size']))
            part.append('')
            text = '\n'.join(part)
            if out and size + len(text) > limit:
                out.append('[cut here; call get_topic again with from_mail=%d '
                           'for the rest]' % (k + 1))
                break
            out.append(text)
            size += len(text)
        return '\n'.join(out)

    def patch_file(self, topic, rel):
        m = re.match(r'^(\d+)/([A-Za-z0-9_][A-Za-z0-9._+-]*)$', rel or '')
        if not m:
            raise NotFound('no such patch file: %r' % (rel,))
        th = self._thread(topic)
        att = next((a for msg in th['messages'] for a in msg['attachments']
                    if a['id'] == int(m.group(1)) and
                    _safe_name(a['name']) == m.group(2)), None)
        if att is None:
            raise NotFound('no such patch file: %r' % (rel,))
        path = self._att_path(att)
        if not os.path.isfile(path):
            if self.offline:
                raise Error(
                    'this attachment is not in the cache and pgthreads was '
                    'started with --offline')
            self._fetch_attachment(att)
        return path

    # ---- sync

    def _att_path(self, att):
        return os.path.join(self.dir, 'att', str(att['id']),
                            _safe_name(att['name']))

    def _fetch_attachment(self, att):
        if not att['path']:
            # it came inside a mail from pg.ddx.io: read that thread again
            if self.archive != DDX:
                raise FetchError('this patch was read from pg.ddx.io; start '
                                 'pgthreads with that source to get it again')
            self._read_thread(att['of'])
            if not os.path.isfile(self._att_path(att)):
                raise FetchError('the attachment is not in its mail any more')
            return
        if not _ATT_HREF.match(att['path']):
            raise FetchError('unexpected attachment link: %r' % att['path'])
        data = self.fetcher.get(att['path'], MAX_TEXT_BYTES)
        self._write_att(self._att_path(att), data)

    def _set_status(self, **kw):
        with self._lock:
            self._st.update(kw)
            self._rev += 1

    def _set_progress(self, **kw):
        with self._lock:
            self._st.update(kw)

    def _topic_for(self, root, subject, publish=True):
        roots = self.idx['roots']
        if root in roots:
            return roots[root]
        # A thread that is on two lists is one topic, so that its comments
        # are in one place: take the name another list gave it.
        topic = self.shared.topic_of_root(root, self) if self.shared else None
        if topic is None:
            # Only pgsql-bugs names threads after bug numbers: elsewhere a
            # subject that mentions "BUG #N" is some other thread.
            m = _BUG.search(subject) if self.list_name == BUGS else None
            topic = 'bug-' + m.group(1) if m else None
            if not topic or topic in self.idx['threads'] or (
                    topic in roots.values()) or (
                    topic in self._active_topics) or (
                    self.shared and self.shared.has_topic(topic, self)):
                topic = 'm-' + hashlib.sha1(
                    root.encode('utf-8')).hexdigest()[:10]
        if publish:
            roots[root] = topic
        return topic

    def _missing(self, th):
        return [a for m in th['messages'] for a in m['attachments']
                if is_patch_name(a['name']) and
                not os.path.isfile(self._att_path(a))]

    def _fetch_patches(self, topic):
        """Fetch the patch attachments of a thread that are not cached."""
        th = self._thread(topic)
        error = None
        for a in self._missing(th):
            try:
                self._fetch_attachment(a)
            except FetchError as e:
                error = e       # the patch tab retries on demand
                if e.transient:
                    break
        with self._lock:
            row = self.idx['threads'][topic]
            row['att_missing'] = len(self._missing(th))
            if error and not error.transient:
                row['att_fail'] = row.get('att_fail', 0) + 1
        if error:
            raise error

    @contextmanager
    def _att_write_lock(self, path):
        key = os.path.normcase(os.path.abspath(path))
        with self._att_cond:
            while key in self._active_att_paths:
                self._att_cond.wait()
            self._active_att_paths.add(key)
        try:
            yield
        finally:
            with self._att_cond:
                self._active_att_paths.discard(key)
                self._att_cond.notify_all()

    def _write_att(self, path, data):
        if os.path.isfile(path):
            return
        with self._att_write_lock(path):
            if os.path.isfile(path):
                return
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = '%s.tmp.%d.%d' % (path, os.getpid(), threading.get_ident())
            try:
                with open(tmp, 'wb') as f:
                    f.write(data)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    def _save_patch_atts(self, msgs):
        """Write patch attachments from parsed mbox messages to disk and drop
        raw attachment bytes from memory."""
        for m in msgs:
            for a in m['attachments']:
                data = a.pop('data', None)
                if data and is_patch_name(a['name']) and \
                        len(data) <= MAX_TEXT_BYTES:
                    self._write_att(self._att_path(a), data)

    def _read_thread(self, msgid):
        """The whole thread msgid is in, from the archive.  From pg.ddx.io
        the patches come with it and are stored right away."""
        if self.archive != DDX:
            html = self.fetcher.get('/message-id/flat/' +
                                    quote(msgid, safe=''))
            parsed = parse_thread_page(html.decode('utf-8', errors='replace'))
            if not parsed['messages']:
                raise FetchError(
                    'no mail found on the thread page of %s; the archive '
                    'page layout may have changed' % msgid)
            return parsed
        raw = self.fetcher.get('/m/%s/%s/t.mbox.gz' % (
            self.list_name, quote(msgid, safe='@')), host=DDX_HOST)
        parsed = parse_thread_mbox(raw)
        if not parsed['messages']:
            raise FetchError('no mail found in the thread of %s on %s; its '
                             'format may have changed' % (msgid, DDX_HOST))
        self._save_patch_atts(parsed['messages'])
        return parsed

    def _canonical_topic(self, topics):
        """Pick one canonical topic when a snapshot bridges existing ones."""
        threads = self.idx['threads']
        return min(
            topics,
            key=lambda t: (0 if t.startswith('bug-') else 1,
                           threads.get(t, {}).get('first_ts', float('inf')),
                           t))

    @contextmanager
    def _reserve_store(self, mids, topic=None, first_msgid=None, subject=''):
        """Atomically choose and reserve topic ownership across overlapping
        Message-ID sets so concurrent stores cannot split a thread.  Existing
        topics are never deleted or repointed when bridged, keeping comments,
        marks, drafts, and local patches accessible."""
        mids = set(mids)
        with self._store_cond:
            while True:
                known = self.idx['messages']
                existing_topics = set()
                if topic is not None:
                    existing_topics.add(topic)
                else:
                    for mid in mids:
                        t = known.get(mid, {}).get('topic')
                        if t and t in self.idx['threads']:
                            existing_topics.add(t)
                if (self._active_msgids & mids) or (
                        self._active_topics & existing_topics):
                    self._store_cond.wait()
                    continue
                if topic is not None:
                    chosen = topic
                    peers = set()
                elif existing_topics:
                    chosen = self._canonical_topic(existing_topics)
                    peers = existing_topics - {chosen}
                else:
                    cand = self.idx['roots'].get(first_msgid)
                    if cand is not None and cand in self._active_topics:
                        self._store_cond.wait()
                        continue
                    chosen = self._topic_for(first_msgid, subject,
                                             publish=False)
                    if chosen in self._active_topics:
                        self._store_cond.wait()
                        continue
                    peers = set()
                reserved_topics = existing_topics | {chosen}
                self._active_msgids.update(mids)
                self._active_topics.update(reserved_topics)
                break
        try:
            yield chosen, peers
        finally:
            with self._store_cond:
                self._active_msgids.difference_update(mids)
                self._active_topics.difference_update(reserved_topics)
                self._store_cond.notify_all()

    def _write_reserved_thread(self, topic, peers, incoming,
                               fallback_subject='', extra_msgid=None):
        merged = None
        with self._lock:
            has_chosen = topic in self.idx['threads']
        if has_chosen:
            # Propagate read errors instead of overwriting cached history
            existing = self._thread(topic)
            merged = {m['msgid']: m for m in existing['messages']}
        for t in sorted(peers):
            with self._lock:
                has_peer = t in self.idx['threads']
            if not has_peer:
                continue
            peer_th = self._thread(t)
            if merged is None:
                merged = {}
            for m in peer_th['messages']:
                merged.setdefault(m['msgid'], m)
        if merged is not None:
            for m in incoming:
                merged[m['msgid']] = m
            msgs = sorted(merged.values(), key=lambda m: m['ts'])
        else:
            msgs = incoming
        first = msgs[0]
        subject = re.sub(
            r'^(?:(?:re|fwd?)\s*:\s*)+', '',
            _squash(first['subject']) or fallback_subject, flags=re.I)
        bug = _BUG.search(subject)
        reporter = sender_name(first['from'])
        if reporter.lower().startswith('pg bug reporting form'):
            m = re.search(r'^Logged by:\s*(.+)$', first['body'], re.M)
            if m:
                reporter = m.group(1).strip()
        th = {'topic': topic, 'root': first['msgid'],
              'subject': subject,
              'bug': int(bug.group(1)) if bug and topic.startswith('bug-')
              else None,
              'reporter': reporter, 'messages': msgs}
        self._write_json(os.path.join(self.dir, 'threads', topic + '.json'),
                         th)
        with self._lock:
            threads = self.idx['threads']
            pinned = threads.get(topic, {}).get('pinned', False)
            known = self.idx['messages']
            prev_root = self.idx['roots'].get(th['root'])
            if prev_root is None or prev_root not in threads:
                self.idx['roots'][th['root']] = topic
            for m in msgs:
                entry = known.setdefault(m['msgid'], {'ts': m['ts']})
                cur_t = entry.get('topic')
                if not cur_t or cur_t not in threads or cur_t == topic:
                    entry['topic'] = topic
                entry.pop('s', None)
                entry.pop('f', None)
            if extra_msgid:
                entry = known.setdefault(extra_msgid, {'ts': msgs[-1]['ts']})
                cur_t = entry.get('topic')
                if not cur_t or cur_t not in threads or cur_t == topic:
                    entry['topic'] = topic
                entry.pop('s', None)
                entry.pop('f', None)
            threads[topic] = {
                'topic': topic, 'root': th['root'], 'subject': th['subject'],
                'bug': th['bug'], 'reporter': reporter, 'n': len(msgs),
                'first_ts': first['ts'],
                'last_ts': max(m['ts'] for m in msgs),
                'last_author': sender_name(msgs[-1]['from']),
                'n_sets': len(self._sets(th)), 'fetched_at': self._now(),
                'att_missing': len(self._missing(th)), 'pinned': pinned,
                'cf': self._cf_ids(th), 'addrs': self._addrs(th),
                'by': self._by(th)}
            self._tcache.pop(topic, None)

    def _store_thread(self, msgs, fallback_subject='', extra_msgid=None,
                      topic=None, save=True, _reserved=None):
        """Persist a thread's messages and update the index.  Returns topic."""
        incoming = sorted(({k: v for k, v in m.items() if k != 'refs'}
                           for m in msgs), key=lambda m: m['ts'])
        first_in = incoming[0]
        subj_in = re.sub(
            r'^(?:(?:re|fwd?)\s*:\s*)+', '',
            _squash(first_in['subject']) or fallback_subject, flags=re.I)
        if _reserved is not None:
            chosen, absorbed = _reserved
            self._write_reserved_thread(chosen, absorbed, incoming,
                                        fallback_subject, extra_msgid)
        else:
            mids = {m['msgid'] for m in incoming}
            if extra_msgid:
                mids.add(extra_msgid)
            with self._reserve_store(mids, topic=topic,
                                     first_msgid=first_in['msgid'],
                                     subject=subj_in) as (chosen, absorbed):
                self._write_reserved_thread(chosen, absorbed, incoming,
                                            fallback_subject, extra_msgid)
        if save:
            self._save_index()
        return chosen

    def _fetch_thread(self, msgid, patches=True, save=True):
        """Fetch the thread that msgid is in and store it.  Returns topic."""
        with self._lock:
            inflight = self._thread_inflight.get(msgid)
            if inflight is None:
                inflight = {'event': threading.Event(), 'topic': None,
                            'err': None}
                self._thread_inflight[msgid] = inflight
                owner = True
            else:
                owner = False
        if owner:
            try:
                parsed = self._read_thread(msgid)
                topic = self._store_thread(parsed['messages'],
                                           parsed['subject'],
                                           extra_msgid=msgid, save=save)
                inflight['topic'] = topic
            except BaseException as e:
                inflight['err'] = e
                raise
            finally:
                with self._lock:
                    self._thread_inflight.pop(msgid, None)
                inflight['event'].set()
        else:
            inflight['event'].wait()
            if inflight['err'] is not None:
                raise inflight['err']
            topic = inflight['topic']
        if patches:
            self._fetch_patches(topic)
            if save:
                self._save_index()
        elif save and not owner:
            self._save_index()
        return topic

    def _seen(self, msgid, ts, subject, sender):
        """Note a mail the list index showed.  Until its thread is read,
        its subject and sender are kept, so that the list can show it."""
        m = self.idx['messages'].setdefault(msgid, {'ts': ts, 'topic': None})
        if not m.get('topic'):
            m.setdefault('s', subject)
            m.setdefault('f', sender)

    def _ingest_bulk_mbox(self, msgs):
        """Group bulk-fetched mails into threads: incrementally append new
        replies to cached threads, store complete new threads directly, and
        leave revived pre-window threads pending for full t.mbox.gz fetch."""
        by_id = {}
        for m in msgs:
            by_id.setdefault(m['msgid'], m)
        if not by_id:
            return

        def parents_of(m):
            out = [r for r in (m.get('refs') or ()) if r != m['msgid']]
            irt = m.get('in_reply_to')
            if irt and irt != m['msgid'] and irt not in out:
                out.append(irt)
            return out

        # Union-Find over messages present in this bulk batch
        uf = {mid: mid for mid in by_id}

        def find(x):
            while uf[x] != x:
                uf[x] = uf[uf[x]]
                x = uf[x]
            return x

        for mid, m in by_id.items():
            for p in parents_of(m):
                if p in uf:
                    rx, ry = find(mid), find(p)
                    if rx != ry:
                        uf[rx] = ry

        groups = {}
        for mid, m in by_id.items():
            groups.setdefault(find(mid), []).append(m)

        with self._lock:
            for m in by_id.values():
                self._seen(m['msgid'], m['ts'], m['subject'], m['from'])

        for comp in groups.values():
            # Does any mail or referenced parent belong to an already-cached
            # thread?
            with self._lock:
                known = self.idx['messages']
                topics = set()
                for m in comp:
                    t = known.get(m['msgid'], {}).get('topic')
                    if t and t in self.idx['threads']:
                        topics.add(t)
                    for p in parents_of(m):
                        t = known.get(p, {}).get('topic')
                        if t and t in self.idx['threads']:
                            topics.add(t)
            if len(topics) == 1:
                topic = next(iter(topics))
                comp_mids = {m['msgid'] for m in comp}
                conflict = False
                with self._reserve_store(comp_mids, topic=topic) as res:
                    with self._lock:
                        known = self.idx['messages']
                        conflict = any(
                            known.get(m['msgid'], {}).get('topic') not in (
                                None, '', topic)
                            and known.get(m['msgid'], {}).get('topic') in
                            self.idx['threads']
                            for m in comp)
                        new_msgs = [m for m in comp
                                    if not known.get(m['msgid'], {}).get(
                                        'topic')]
                    if not conflict:
                        if not new_msgs:
                            for m in comp:
                                for a in m['attachments']:
                                    a.pop('data', None)
                            continue
                        try:
                            existing = self._thread(topic)
                        except (Error, OSError, ValueError):
                            existing = None
                        if existing is not None:
                            available = {m['msgid']
                                         for m in existing['messages']}
                            available.update(m['msgid'] for m in comp)
                            missing_parent = any(
                                p not in available
                                for m in new_msgs
                                for p in parents_of(m))
                            if not missing_parent:
                                self._save_patch_atts(new_msgs)
                                merged = {m['msgid']: m
                                          for m in existing['messages']}
                                for m in new_msgs:
                                    merged.setdefault(m['msgid'], m)
                                self._store_thread(list(merged.values()),
                                                   existing.get('subject', ''),
                                                   topic=topic, save=False,
                                                   _reserved=res)
                                continue
                if conflict:
                    with self._lock:
                        known = self.idx['messages']
                        all_mapped = all(
                            known.get(m['msgid'], {}).get('topic') in
                            self.idx['threads']
                            for m in comp)
                    if all_mapped:
                        self._save_patch_atts(comp)
                        self._store_thread(comp, save=False)
                        continue
            if len(topics) > 1:
                with self._lock:
                    known = self.idx['messages']
                    all_mapped = all(
                        known.get(m['msgid'], {}).get('topic') in
                        self.idx['threads']
                        for m in comp)
                if all_mapped:
                    self._save_patch_atts(comp)
                    self._store_thread(comp, save=False)
                    continue
            if not topics:
                missing_parent = any(
                    p not in by_id for m in comp for p in parents_of(m))
                if not missing_parent:
                    self._save_patch_atts(comp)
                    self._store_thread(comp, save=False)
                    continue
            # Revived thread whose earlier history is not in cache: leave as
            # pending so Stage 2 fetches its full t.mbox.gz.
            for m in comp:
                for a in m['attachments']:
                    a.pop('data', None)

    def _walk_ddx_bulk(self, start):
        """Fetch recent mail since `start` as gzipped mbox pages (up to 1,000
        messages per request).  Returns True when the bulk endpoint answered,
        False to fall back to JSON search + per-thread t.mbox.gz."""
        day = time.strftime('%Y-%m-%d', time.gmtime(start))
        all_msgs, seen_ids, seen_pages, offset = [], set(), set(), 0
        truncated = False
        for page_idx in range(MAX_BULK_PAGES):
            page_no = page_idx + 1
            path = '/m/%s/?q=after:%s&x=m&o=%d' % (
                self.list_name, day, offset)
            self._set_progress(stage='waiting', page=page_no,
                               received_bytes=0, total_bytes=None)

            def on_download(received, total):
                self._set_progress(stage='downloading', page=page_no,
                                   received_bytes=received, total_bytes=total)

            try:
                get_wh = getattr(self.fetcher, 'get_with_headers', None)
                if get_wh is not None:
                    if _accepts_progress(get_wh):
                        raw, headers = get_wh(
                            path, MAX_BULK, host=DDX_HOST,
                            on_progress=on_download)
                    else:
                        raw, headers = get_wh(path, MAX_BULK, host=DDX_HOST)
                else:
                    raw = self.fetcher.get(path, MAX_BULK, host=DDX_HOST)
                    headers = {}
            except FetchError as e:
                if e.transient:
                    raise
                self._set_progress(**_CLEAR_LIST_PROGRESS)
                return False
            trunc = (headers.get('X-Result-Truncated') or
                     headers.get('x-result-truncated') or '').lower()
            truncated = trunc == 'true'
            self._set_progress(stage='parsing', page=page_no,
                               received_bytes=0, total_bytes=None,
                               done=len(seen_ids))
            parsed_new = [0]

            def on_batch(batch):
                with self._lock:
                    known = self.idx['messages']
                    changed = False
                    for m in batch:
                        if m['msgid'] not in seen_ids:
                            parsed_new[0] += 1
                        prev = known.get(m['msgid'])
                        if prev is None or (not prev.get('topic') and
                                            's' not in prev):
                            changed = True
                        self._seen(m['msgid'], m['ts'], m['subject'],
                                   m['from'])
                    self._st.update(stage='parsing',
                                    done=len(seen_ids) + parsed_new[0])
                    if changed:
                        self._rev += 1

            page_stats = {}
            parsed = parse_thread_mbox(raw, on_batch=on_batch,
                                       stats=page_stats)
            rows = parsed['messages']
            if not rows:
                if page_idx == 0:
                    self._set_progress(**_CLEAR_LIST_PROGRESS)
                    return False
                probe = raw
                if probe[:2] == b'\x1f\x8b':
                    probe = gzip.decompress(probe)
                if probe.strip():
                    self._set_progress(**_CLEAR_LIST_PROGRESS)
                    raise FetchError(
                        'bulk archive page %d returned no mails on %s'
                        % (page_no, self.list_name), True)
                if truncated:
                    self._set_progress(**_CLEAR_LIST_PROGRESS)
                    raise FetchError(
                        'bulk archive page %d was empty while still truncated '
                        'on %s' % (page_no, self.list_name), True)
                break
            digest = page_stats.get('digest') or hashlib.sha1(raw).digest()
            if page_idx > 0 and digest in seen_pages:
                self._set_progress(**_CLEAR_LIST_PROGRESS)
                raise FetchError(
                    'bulk archive pagination made no progress on %s'
                    % self.list_name, True)
            seen_pages.add(digest)
            consumed = page_stats.get('raw') or len(rows)
            seen_ids.update(m['msgid'] for m in rows)
            self._save_patch_atts(rows)
            all_msgs.extend(rows)
            self._set_progress(done=len(seen_ids))
            if not truncated:
                break
            offset += consumed
        if truncated:
            self._set_progress(**_CLEAR_LIST_PROGRESS)
            raise FetchError(
                'bulk archive scan for %s remained truncated after %d pages'
                % (self.list_name, MAX_BULK_PAGES), True)
        self._set_progress(stage='indexing', page=0, received_bytes=0,
                           total_bytes=None, done=len(seen_ids))
        self._ingest_bulk_mbox(all_msgs)
        self._set_progress(**_CLEAR_LIST_PROGRESS)
        return True

    def _walk_ddx(self, start):
        """What was sent to the list since `start`: bulk mbox when available,
        otherwise JSON search (a thousand mails to a page)."""
        if self._walk_ddx_bulk(start):
            return
        day = time.strftime('%Y-%m-%d', time.gmtime(start))
        found = offset = 0
        has_more = False
        seen_pages = set()
        for page_idx in range(MAX_BULK_PAGES):
            raw = self.fetcher.get(
                '/m/%s/?q=after:%s&format=json&limit=1000&o=%d' % (
                    self.list_name, day, offset), host=DDX_HOST)
            try:
                page = json.loads(raw.decode('utf-8'))
                if not isinstance(page, dict) or not isinstance(
                        page['results'], list):
                    raise TypeError('results is not a list')
                rows = [(r['message_id'], int(r['date_unix']),
                         r.get('subject') or '', r.get('from') or '')
                        for r in page['results']]
                cur_has_more = bool(page.get('has_more'))
            except (ValueError, KeyError, TypeError):
                raise FetchError('%s did not answer the search on %s the way '
                                 'pgthreads expects; its API may have '
                                 'changed' % (DDX_HOST, self.list_name))
            digest = hashlib.sha1(json.dumps(
                rows, sort_keys=True, separators=(',', ':')).encode(
                'utf-8')).digest()
            if page_idx > 0 and rows and digest in seen_pages:
                raise FetchError(
                    'search pagination made no progress on %s'
                    % self.list_name, True)
            if not rows:
                if cur_has_more or (page_idx > 0 and has_more):
                    raise FetchError(
                        'search pagination ended empty while more results '
                        'remained on %s' % self.list_name, True)
                has_more = False
                break
            seen_pages.add(digest)
            with self._lock:
                for msgid, ts, subject, sender in rows:
                    if isinstance(msgid, str) and msgid:
                        self._seen(msgid, ts, subject, sender)
            found += len(rows)
            self._set_status(done=found)
            has_more = cur_has_more
            if not has_more:
                break
            offset += len(rows)
        if has_more:
            raise FetchError(
                'search pagination for %s remained truncated after %d pages'
                % (self.list_name, MAX_BULK_PAGES), True)

    def _walk_list(self, start, stop):
        """Read the list index from start until it passes stop."""
        if self.archive == DDX:
            return self._walk_ddx(start)
        path = '/list/%s/since/%s/' % (
            self.list_name, time.strftime('%Y%m%d%H%M', time.gmtime(start)))
        nav = re.compile(r'^/list/%s/since/(\d{12})/?$' % self.list_name)
        stamp = int(nav.match(path).group(1))
        found = 0
        for _page in range(120):
            html = self.fetcher.get(path).decode('utf-8', errors='replace')
            page = parse_list_page(html, self.list_name)
            if 'thread-list' not in html and not page['messages'] \
                    and not page['next']:
                raise FetchError(
                    'the list page %s has no message table; the archive '
                    'page layout may have changed' % path)
            with self._lock:
                for m in page['messages']:
                    self._seen(m['msgid'], m['ts'], m['subject'],
                               m['author'])
            found += len(page['messages'])
            self._set_status(done=found)
            m = nav.match(page['next'] or '')
            if not m or int(m.group(1)) <= stamp:
                break
            stamp = int(m.group(1))
            if (_parse_stamp('%s-%s-%s %s:%s' % (
                    m.group(1)[:4], m.group(1)[4:6], m.group(1)[6:8],
                    m.group(1)[8:10], m.group(1)[10:12])) or 0) > stop:
                break
            path = page['next']

    def sync(self):
        """Read new mail from the archive.  Returns the status afterwards."""
        if self.offline:
            raise Error('pgthreads was started with --offline, so it '
                                 'only shows what is in the cache')
        if not self._sync_lock.acquire(False):
            return self.status()
        try:
            self._load_index()
            self._sync()
            self._set_status(state='idle', phase='', done=0, total=0,
                             error=None, error_at=None,
                             **_CLEAR_LIST_PROGRESS)
        except FetchError as e:
            self._set_status(state='idle', phase='', done=0, total=0,
                             error=str(e), error_at=self._now(),
                             **_CLEAR_LIST_PROGRESS)
        except Exception as e:      # keep the background thread alive
            log.exception('sync %s failed with unexpected error',
                          self.list_name)
            self._set_status(state='idle', phase='', done=0, total=0,
                             error='internal error: %r' % (e,),
                             error_at=self._now(), **_CLEAR_LIST_PROGRESS)
        finally:
            self._sync_lock.release()
        return self.status()

    @staticmethod
    def _subject_key(subject):
        return re.sub(r'^(?:(?:re|fwd?)\s*:\s*)+', '',
                      _squash(subject or ''), flags=re.I).lower()

    def _fetch_pending_ddx(self, pending):
        """Fetch pending threads from pg.ddx.io with up to DDX_BG_INFLIGHT
        concurrent workers.  Picks one newest mail per subject per wave so
        two workers do not fetch the same thread at once."""
        known = self.idx['messages']
        total = len(pending)
        done = [0]
        dirty = [0]
        last_err = [None]
        transient_err = [None]
        stop = threading.Event()
        attempted = set()
        completed = set()

        def worker(msgid):
            if stop.is_set():
                return False
            with self._lock:
                if known[msgid].get('topic'):
                    return True
            with _bg_fetch(self.fetcher):
                self._fetch_thread(msgid, patches=False, save=False)
            return True

        try:
            with ThreadPoolExecutor(max_workers=DDX_BG_INFLIGHT,
                                    thread_name_prefix='pgthreads-fetch') \
                    as pool:
                while not stop.is_set():
                    wave, seen_subj = [], set()
                    with self._lock:
                        for msgid in pending:
                            if msgid in attempted or known[msgid].get('topic'):
                                continue
                            sk = self._subject_key(known[msgid].get('s'))
                            if sk and sk in seen_subj:
                                continue
                            if sk:
                                seen_subj.add(sk)
                            attempted.add(msgid)
                            wave.append(msgid)
                    if not wave:
                        break
                    futs = {pool.submit(worker, m): m for m in wave}
                    for fut in as_completed(futs):
                        msgid = futs[fut]
                        try:
                            if fut.result():
                                completed.add(msgid)
                                dirty[0] += 1
                        except FetchError as e:
                            if e.transient:
                                if transient_err[0] is None:
                                    transient_err[0] = e
                                stop.set()
                            else:
                                last_err[0] = e
                                with self._lock:
                                    known[msgid]['fail'] = \
                                        known[msgid].get('fail', 0) + 1
                                completed.add(msgid)
                                dirty[0] += 1
                        if dirty[0] >= 10:
                            self._save_index()
                            dirty[0] = 0
                        with self._lock:
                            done[0] = sum(
                                1 for m in pending
                                if known[m].get('topic') or m in completed)
                        self._set_status(done=min(done[0], total))
        finally:
            if dirty[0]:
                self._save_index()
        if transient_err[0] is not None:
            raise transient_err[0]
        return last_err[0]

    def _sync(self):
        t0 = time.monotonic()
        c0 = getattr(self.fetcher, 'count', 0)
        t_list = t_threads = t_patches = 0.0
        c_list = c_threads = c_patches = 0
        n_pending = n_todo = 0
        now = self._now()
        window = now - self.days * DAY
        try:
            self._set_status(state='syncing', phase='list', done=0, total=0,
                             **_CLEAR_LIST_PROGRESS)
            covered, cursor = self.idx['covered_from'], self.idx['cursor']
            if covered is None or cursor is None:
                self._walk_list(window, now)
                covered = window
            else:
                if covered > window + 3600:
                    # the window grew: read only the older part that is missing
                    self._walk_list(window, covered)
                    covered = window
                self._walk_list(max(window, cursor - DAY), now)
            t1 = time.monotonic()
            c1 = getattr(self.fetcher, 'count', 0)
            t_list, c_list = t1 - t0, c1 - c0
            with self._lock:
                self.idx['cursor'] = now
                self.idx['covered_from'] = covered
                known = self.idx['messages']
                pending = sorted(
                    (k for k, m in known.items()
                     if m['ts'] >= window - DAY and not m.get('topic') and
                     m.get('fail', 0) < 3),
                    key=lambda k: -known[k]['ts'])
            n_pending = len(pending)
            self._save_index()
            self._set_status(phase='threads', done=0, total=len(pending),
                             **_CLEAR_LIST_PROGRESS)
            last = None
            if self.archive == DDX and pending:
                last = self._fetch_pending_ddx(pending)
            else:
                dirty = 0
                try:
                    for n, msgid in enumerate(pending):
                        if not known[msgid].get('topic'):
                            try:
                                self._fetch_thread(msgid, patches=False,
                                                   save=False)
                                dirty += 1
                            except FetchError as e:
                                if e.transient:
                                    raise   # network is down, try again next time
                                # the site said no to this one mail; after three
                                # such answers stop asking for it
                                last = e
                                with self._lock:
                                    known[msgid]['fail'] = \
                                        known[msgid].get('fail', 0) + 1
                                dirty += 1
                            if dirty >= 10:
                                self._save_index()
                                dirty = 0
                        self._set_status(done=n + 1)
                finally:
                    if dirty:
                        self._save_index()
            t2 = time.monotonic()
            c2 = getattr(self.fetcher, 'count', 0)
            t_threads, c_threads = t2 - t1, c2 - c1
            # The list is complete now.  Patches come second, newest thread
            # first; one that is opened before its turn is fetched right then.
            with self._lock:
                todo = sorted((t for t in self.idx['threads'].values()
                               if t.get('att_missing') and
                               t.get('att_fail', 0) < 3 and
                               t['last_ts'] >= window),
                              key=lambda t: -t['last_ts'])
                todo = [t['topic'] for t in todo] if self.bulk_patches else []
            n_todo = len(todo)
            self._set_status(phase='patches', done=0, total=len(todo),
                             **_CLEAR_LIST_PROGRESS)
            for n, topic in enumerate(todo):
                try:
                    self._fetch_patches(topic)
                except FetchError as e:
                    if e.transient:
                        raise
                    last = e
                self._set_status(done=n + 1)
            t3 = time.monotonic()
            c3 = getattr(self.fetcher, 'count', 0)
            t_patches, c_patches = t3 - t2, c3 - c2
            with self._lock:
                self.idx['synced_at'] = self._now()
                patched = sorted((t for t in self.idx['threads'].values()
                                  if t['n_sets'] and t['last_ts'] >= window),
                                 key=lambda t: -t['last_ts'])
                patched = [(t['topic'], t['root'], t['subject'],
                            t.get('cf') or [], t['last_ts']) for t in patched]
            self._save_index()
            # The list is up to date.  Last, and only for threads that carry a
            # patch: which CommitFest entry tracks each, so that the ones that
            # were committed can leave the list.
            if self.cf_hook and self.archive == DDX:
                self.cf_hook(self, patched)
            if last is not None:
                raise FetchError('some threads could not be read: %s' % last)
        finally:
            total_t = time.monotonic() - t0
            total_c = getattr(self.fetcher, 'count', 0) - c0
            log.info(
                'sync %s: list=%.2fs(%dreq) threads=%.2fs(%dreq,pending=%d) '
                'patches=%.2fs(%dreq,todo=%d) total=%.2fs(%dreq) cached=%d',
                self.list_name, t_list, c_list, t_threads, c_threads,
                n_pending, t_patches, c_patches, n_todo, total_t, total_c,
                len(self.idx['threads']))

    def _find_bug(self, number):
        """Message-ID of the report of BUG #number, from the archive search."""
        if self.archive == DDX:
            raw = self.fetcher.get('/m/%s/?q=intitle:%s&format=json&limit=200'
                                   % (self.list_name, number), host=DDX_HOST)
            try:
                rows = json.loads(raw.decode('utf-8'))['results']
                ids = [r['message_id'] for r in rows
                       if re.search(r'\bBUG\s*#\s*%s\b' % number,
                                    r.get('subject') or '', re.I)]
            except (ValueError, KeyError, TypeError):
                raise FetchError('%s did not answer the search the way '
                                 'pgthreads expects' % DDX_HOST)
            report = [x for x in ids if re.match(
                r'^%s-[0-9a-f]+@postgresql\.org$' % number, x)]
            if not ids:
                raise NotFound('BUG #%s was not found on %s. Try a link to '
                               'one of its mails instead.' % (number,
                                                              DDX_HOST))
            return (report or ids)[0]
        page = self.fetcher.get('/search/?m=1&q=%22BUG+%23' + number +
                                '%22&l=&d=-1&s=d')
        m = re.search(r'/message-id/(%s-[0-9a-f]+(?:%%40|@)postgresql\.org)'
                      % number, page.decode('utf-8', errors='replace'))
        if not m:
            raise NotFound('BUG #%s was not found by the archive search. Try '
                           'a link to one of its mails instead.' % number)
        return unquote(m.group(1))

    def find_ref(self, ref):
        """The topic a bug number, Message-ID or archive link points at, if
        that thread is in this list's cache.  None otherwise."""
        ref = ref.strip() if isinstance(ref, str) else ''
        url = re.search(r'/message-id/(?:flat/|raw/|mbox/)?([^/?#\s]+)', ref)
        num = re.match(r'^(?:bug\s*)?#?\s*(\d{3,7})$', ref, re.I)
        if num:
            topic = 'bug-' + num.group(1)
        else:
            msgid = unquote(url.group(1)) if url else ref.strip('<>')
            topic = self.idx['messages'].get(msgid, {}).get('topic')
        return topic if topic in self.idx['threads'] else None

    def pin(self, topic):
        """Keep a topic in the list whatever its age."""
        with self._lock:
            self.idx['threads'][topic]['pinned'] = True
        self._save_index()
        return topic

    def search(self, query, limit=40, offset=0):
        """Search the remote archive for threads matching query."""
        query = (query or '').strip() if isinstance(query, str) else ''
        if not query:
            return {'query': '', 'results': [], 'total': 0,
                    'has_more': False, 'next_offset': 0}
        if self.offline:
            raise Error('searching the archive needs network access, and '
                        'pgthreads was started with --offline')
        if self.archive != DDX:
            raise Error('archive search is only available with %s' % DDX)
        limit = max(1, min(int(limit or 40), 100))
        offset = max(0, int(offset or 0))
        fetch_limit = min(limit * 3, 200)
        raw = self.fetcher.get(
            '/api/v2/mail/search?q=%s&list=%s&sort=latest&limit=%d&offset=%d'
            % (quote(query, safe=''), quote(self.list_name, safe=''),
               fetch_limit, offset),
            host=DDX_HOST)
        try:
            page = json.loads(raw.decode('utf-8'))
            if not isinstance(page, dict) or not isinstance(
                    page.get('results'), list):
                raise TypeError('results is not a list')
        except (ValueError, KeyError, TypeError):
            raise FetchError('%s did not answer the search on %s the way '
                             'pgthreads expects' % (DDX_HOST, self.list_name))
        self._fresh()
        raw_results = page['results']
        with self._lock:
            known_msgs = self.idx['messages']
            known_threads = self.idx['threads']
            # Deduplicate mails belonging to the same thread, newest first.
            by_key = {}
            ordered = []
            for r in raw_results:
                msgid = r.get('message_id')
                if not isinstance(msgid, str) or not msgid:
                    continue
                root_id = r.get('thread_root_message_id') or ''
                subj_raw = _squash(
                    r.get('thread_root_subject') or r.get('subject') or '')
                subj_clean = re.sub(r'^(?:(?:re|fwd?)\s*:\s*)+', '',
                                    subj_raw, flags=re.I) or subj_raw
                ts_val = int(r.get('date_unix') or 0) or (
                    _parse_stamp(r.get('date') or '') or 0)
                author = sender_name(r.get('from') or '')
                topic = (known_msgs.get(msgid, {}).get('topic') or
                         (known_msgs.get(root_id, {}).get('topic')
                          if root_id else None))
                if topic not in known_threads:
                    topic = None
                bug = _BUG.search(subj_clean) if self.list_name == BUGS \
                    else None
                tid = r.get('thread_id')
                key = ('t:' + topic) if topic else (
                    'id:%s' % tid if tid is not None else (
                        's:' + subj_clean.lower() if subj_clean
                        else 'm:' + msgid))
                item = by_key.get(key)
                if item is None:
                    item = {
                        'topic': topic,
                        'ref': msgid,
                        'root': root_id or msgid,
                        'title': 'BUG #%s' % bug.group(1) if bug else '',
                        'subject': subj_clean,
                        'author': author,
                        'mtime': ts_val,
                        'list': self.list_name,
                        'hits': int(r.get('thread_matches') or 1),
                    }
                    by_key[key] = item
                    ordered.append(item)
                else:
                    item['hits'] = max(item['hits'] + 1,
                                       int(r.get('thread_matches') or 1))
                    if topic and not item['topic']:
                        item['topic'] = topic
                    if ts_val > item['mtime']:
                        item['mtime'] = ts_val
                        item['ref'] = msgid
                        if author:
                            item['author'] = author
        ordered.sort(key=lambda x: -x['mtime'])
        return {
            'query': query,
            'results': ordered[:limit],
            'total': int(page.get('total') or len(ordered)),
            'has_more': bool(page.get('has_more')) and bool(raw_results),
            'next_offset': offset + len(raw_results),
        }

    def sync_latest(self, page_size=50, preload=20):
        """Lightweight periodic sync for pg.ddx.io: fetch the latest page of
        threads and preload/refresh the newest `preload` threads without
        downloading a full 30-day bulk archive."""
        if self.offline or self.archive != DDX:
            return self.sync()
        if not self._sync_lock.acquire(False):
            return self.status()
        try:
            self._load_index()
            self._set_status(state='syncing', phase='list', done=0, total=0,
                             **_CLEAR_LIST_PROGRESS)
            res = self.search('after:1996-01-01', limit=page_size, offset=0)
            items = res['results']
            todo = []
            with self._lock:
                threads = self.idx['threads']
                for idx_i, it in enumerate(items):
                    topic = it['topic']
                    if topic and topic in threads:
                        # Refresh cached thread if newer mail arrived.
                        if it['mtime'] > threads[topic].get('last_ts', 0):
                            todo.append(it['ref'])
                    elif idx_i < preload:
                        todo.append(it['ref'])
            if todo:
                self._set_status(phase='threads', done=0, total=len(todo),
                                 **_CLEAR_LIST_PROGRESS)
                done = 0
                dirty = 0

                def worker(msgid):
                    with _bg_fetch(self.fetcher):
                        self._fetch_thread(msgid, patches=False, save=False)

                try:
                    with ThreadPoolExecutor(
                            max_workers=DDX_BG_INFLIGHT,
                            thread_name_prefix='pgthreads-preload') as pool:
                        futs = [pool.submit(worker, m) for m in todo]
                        for fut in as_completed(futs):
                            try:
                                fut.result()
                                dirty += 1
                            except FetchError as e:
                                if e.transient:
                                    log.warning('preload %s transient error: '
                                                '%s', self.list_name, e)
                            done += 1
                            if dirty >= 5:
                                self._save_index()
                                dirty = 0
                            self._set_status(done=done)
                finally:
                    if dirty:
                        self._save_index()
            now = self._now()
            with self._lock:
                self.idx['cursor'] = now
                self.idx['synced_at'] = now
                if self.idx['covered_from'] is None:
                    self.idx['covered_from'] = now - self.days * DAY
            self._save_index()
            self._set_status(state='idle', phase='', done=0, total=0,
                             error=None, error_at=None,
                             **_CLEAR_LIST_PROGRESS)
        except FetchError as e:
            self._set_status(state='idle', phase='', done=0, total=0,
                             error=str(e), error_at=self._now(),
                             **_CLEAR_LIST_PROGRESS)
        except Exception as e:
            log.exception('sync_latest %s failed', self.list_name)
            self._set_status(state='idle', phase='', done=0, total=0,
                             error='internal error: %r' % (e,),
                             error_at=self._now(), **_CLEAR_LIST_PROGRESS)
        finally:
            self._sync_lock.release()
        return self.status()

    def open_ref(self, ref, pin=True):
        """Get one thread by bug number, Message-ID or archive link and,
        with pin, keep it in the list whatever its age.  Returns the topic
        name."""
        ref = ref.strip() if isinstance(ref, str) else ''
        url = re.search(r'/message-id/(?:flat/|raw/|mbox/)?([^/?#\s]+)', ref)
        num = re.match(r'^(?:bug\s*)?#?\s*(\d{3,7})$', ref, re.I)
        topic = msgid = None
        if url:
            msgid = unquote(url.group(1))
        elif num:
            if self.list_name != BUGS:
                raise Error('bug numbers belong to pgsql-bugs; here, give a '
                            'Message-ID or a link to a mail')
            if 'bug-' + num.group(1) in self.idx['threads']:
                topic = 'bug-' + num.group(1)
        elif re.match(r'^<?[^\s<>@]+@[^\s<>@]+>?$', ref):
            msgid = ref.strip('<>')
        else:
            raise Error(
                'give a bug number such as 19780, a Message-ID, or a link to '
                'a mail on www.postgresql.org')
        if topic is None and msgid:
            topic = self.idx['messages'].get(msgid, {}).get('topic')
            if topic not in self.idx['threads']:
                topic = None
        if topic is None:
            if self.offline:
                raise Error('that thread is not in the cache and '
                                     'pgthreads was started with --offline')
            if not msgid:
                msgid = self._find_bug(num.group(1))
            topic = self._fetch_thread(msgid)
        return self.pin(topic) if pin else topic

    def refresh(self, topic):
        """Fetch one thread again, right now."""
        if self.offline:
            raise Error('pgthreads was started with --offline')
        self.check_topic(topic)
        self._fetch_thread(self.idx['threads'][topic]['root'])

    # ---- background

    def start(self, interval=0):
        """Run the sync thread.  With interval 0 it only syncs when
        request_sync() is called; otherwise also now and every `interval`
        seconds."""
        if self.offline:
            return

        def loop():
            while True:
                if interval > 0:
                    self.sync()
                    self._wake.wait(interval)
                else:
                    self._wake.wait()
                    self.sync()
                self._wake.clear()

        threading.Thread(target=loop, name='pgthreads-sync', daemon=True).start()

    def request_sync(self):
        if self.offline:
            raise Error('pgthreads was started with --offline, so it '
                                 'only shows what is in the cache')
        self._wake.set()
        return self.status()


# ------------------------------------------------------------------ lists

class Lists:
    """Several lists side by side.  A topic name means the same thread on
    every one of them, so a thread that was sent to two lists is one topic
    with one set of comments."""

    def __init__(self, sources):
        if not sources:
            raise Error('give at least one list')
        self.by_name = {}
        for s in sources:
            if s.list_name in self.by_name:
                raise Error('list %s was given twice' % s.list_name)
            self.by_name[s.list_name] = s
            s.shared = self
        self.sources = list(sources)
        self.names = [s.list_name for s in sources]
        self.data_dir = sources[0].data_dir
        self.fetcher = sources[0].fetcher
        self.offline = sources[0].offline
        self.archive = sources[0].archive
        self.now = sources[0]._now
        self.auto_sync = False
        self._wake = threading.Event()

    def get(self, name=None):
        if not name:
            return self.sources[0]
        if name not in self.by_name:
            raise NotFound('no such list: %r; lists are: %s' % (
                name, ', '.join(self.names)))
        return self.by_name[name]

    # ---- what a MailSource asks its peers

    def topic_of_root(self, root, asking):
        for s in self.sources:
            if s is not asking and root in s.idx['roots']:
                return s.idx['roots'][root]
        return None

    def has_topic(self, topic, asking):
        return any(topic in s.idx['threads']
                   for s in self.sources if s is not asking)

    # ---- topics

    def source_of(self, topic):
        """The list to read a topic from: the one that fetched it last."""
        best = None
        for s in self.sources:
            s._fresh()
            row = s.idx['threads'].get(topic) if isinstance(topic, str) \
                else None
            if row and (best is None or row.get('fetched_at', 0) >
                        best.idx['threads'][topic].get('fetched_at', 0)):
                best = s
        if best is None:
            self.sources[0].check_topic(topic)      # raises NotFound
        return best

    def lists_of(self, topic):
        return [s.list_name for s in self.sources
                if topic in s.idx['threads']]

    def topics_with(self, addrs):
        """Topics in which one of these addresses wrote, newest first."""
        rows = [t for s in self.sources for t in s.idx['threads'].values()
                if addrs.intersection(t.get('addrs') or ())]
        rows.sort(key=lambda t: -t['last_ts'])
        return [t['topic'] for t in rows]

    def topic_of_msgid(self, msgid):
        for s in self.sources:
            topic = s.idx['messages'].get(msgid, {}).get('topic')
            if topic and topic in s.idx['threads']:
                return topic
        return None

    def rev(self):
        return sum(s.rev() for s in self.sources)

    def status(self):
        return {s.list_name: s.status() for s in self.sources}

    def resolve(self, topic):
        for s in self.sources:
            found = s.resolve(topic)
            if found != topic:
                return found
        return topic

    def check_topic(self, topic):
        self.source_of(topic)

    def last_ts(self, topic):
        """When the newest mail of a thread was written."""
        self.check_topic(topic)
        return max(s.idx['threads'][topic]['last_ts'] for s in self.sources
                   if topic in s.idx['threads'])

    def search(self, query, list_name=None, limit=40, offset=0):
        if list_name:
            return self.get(list_name).search(query, limit, offset)
        limit = max(1, min(int(limit or 40), 100))
        offset = max(0, int(offset or 0))
        per = max(15, limit)
        combined = []
        total = 0
        has_more = False
        next_offset = offset
        seen = set()
        for s in self.sources:
            res = s.search(query, per, offset)
            total += res['total']
            has_more = has_more or res['has_more']
            next_offset = max(next_offset, res.get('next_offset', offset))
            for it in res['results']:
                key = it['topic'] or (it['list'] + ':' + it['ref'])
                if key in seen:
                    continue
                seen.add(key)
                combined.append(it)
        combined.sort(key=lambda x: -x['mtime'])
        return {
            'query': (query or '').strip(),
            'results': combined[:limit],
            'total': total,
            'has_more': has_more,
            'next_offset': next_offset,
        }

    def list_topics(self, name=None, pending=False, include_old=False):
        """Topics of one list, or of all of them with each thread once.
        With pending, also the threads that were seen but not read yet."""
        seen = {}
        for s in [self.get(name)] if name else self.sources:
            for t in s.list_topics(include_old=include_old) + (
                    s.pending_topics() if pending else []):
                if t['name'] not in seen or t['mtime'] > \
                        seen[t['name']]['mtime']:
                    seen[t['name']] = t
        return list(seen.values())

    default_set = staticmethod(MailSource.default_set)

    def detail(self, topic):
        out = self.source_of(topic).detail(topic)
        out['lists'] = self.lists_of(topic)
        return out

    def patch_sets(self, topic):
        return self.source_of(topic).patch_sets(topic)

    def patch_file(self, topic, rel):
        return self.source_of(topic).patch_file(topic, rel)

    def thread_text(self, topic, from_mail=1, limit=60000):
        return self.source_of(topic).thread_text(topic, from_mail, limit)

    # ---- reading the archive

    def refresh(self, topic):
        self.source_of(topic).refresh(topic)

    def open_ref(self, ref, name=None, pin=True):
        """A thread that some list has already is shown from there; a new
        one is fetched into the list that was asked."""
        asked = self.get(name)
        for s in [asked] + [x for x in self.sources if x is not asked]:
            topic = s.find_ref(ref)
            if topic:
                return s.pin(topic) if pin else topic
        return asked.open_ref(ref, pin)

    def request_sync(self, name=None):
        return self.get(name).request_sync()

    def set_days(self, days, name=None):
        self.get(name).set_days(days)

    def start(self, interval=0):
        self.auto_sync = bool(interval > 0 and not self.offline)
        if self.offline:
            return
        if interval <= 0:
            for s in self.sources:
                s.start(0)
            return
        # Keep on-demand sync threads ready (e.g. "Go further back"), while
        # one periodic loop syncs lists in priority order: hackers first,
        # then bugs, then any other lists.
        for s in self.sources:
            s.start(0)
        order = sorted(
            self.sources,
            key=lambda s: (0 if s.list_name == 'pgsql-hackers'
                           else 1 if s.list_name == BUGS else 2))

        def loop():
            while True:
                for s in order:
                    if s.archive == DDX:
                        s.sync_latest()
                    else:
                        s.sync()
                self._wake.wait(interval)
                self._wake.clear()

        threading.Thread(target=loop, name='pgthreads-auto-sync',
                         daemon=True).start()
