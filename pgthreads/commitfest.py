"""CommitFest entries for mail threads.

A mail in a thread may link to its entry: that costs nothing.  Beyond that,
pg.ddx.io answers "which entries track this thread" for one Message-ID, and
pgthreads asks it when a thread is opened.  With postgresql.org as the source
there is no such question to ask (the CommitFest site searches by Message-ID
only for people who are logged in), so an index is built from its public
pages instead, when the user asks for it.  Either way the answers end up in
the same index, kept under <data dir>/commitfest/.
"""

import json
import os
import re
import threading
import time
from html.parser import HTMLParser
from urllib.parse import quote, unquote

from .maillist import CF_HOST, DDX_HOST, FetchError
from .patch import Error

CF_BASE = 'https://' + CF_HOST
LIST_PAGES = ('/open/', '/inprogress/')
_PATCH_HREF = re.compile(r'^/patch/(\d+)/?$')
_ENTRY_URL = re.compile(
    r'commitfest\.postgresql\.org/(?:patch/(\d+)|(\d+)/(\d+))')
ASK_AGAIN = 86400               # seconds before a thread is asked about again
_THREAD_HREF = re.compile(
    r'^https?://www\.postgresql\.org/message-id/flat/([^/?#]+)$')


def _squash(s):
    return ' '.join(s.split())


class _ListParser(HTMLParser):
    """The table of a CommitFest: patch link, id, status in the third cell."""

    def __init__(self):
        HTMLParser.__init__(self)
        self.title, self.entries = '', []
        self.row = None             # {'id', 'name', 'cells': [...]}
        self.cap = None             # [kind, parts]

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'title':
            self.cap = ['title', []]
        elif tag == 'tr':
            self.row = {'cells': []}
        elif tag == 'td' and self.row is not None:
            self.cap = ['td', []]
        elif tag == 'a' and self.row is not None and 'id' not in self.row:
            m = _PATCH_HREF.match(a.get('href') or '')
            if m and not self.row['cells']:     # the link in the first cell
                self.row['id'] = int(m.group(1))

    def handle_data(self, data):
        if self.cap:
            self.cap[1].append(data)

    def handle_endtag(self, tag):
        cap = self.cap
        if tag == 'title' and cap and cap[0] == 'title':
            self.title = _squash(''.join(cap[1]))
            self.cap = None
        elif tag == 'td' and cap and cap[0] == 'td':
            self.row['cells'].append(_squash(''.join(cap[1])))
            self.cap = None
        elif tag == 'tr' and self.row is not None:
            row, self.row = self.row, None
            if 'id' in row and len(row['cells']) >= 3 and row['cells'][0]:
                self.entries.append({'id': row['id'], 'name': row['cells'][0],
                                     'status': row['cells'][2]})


def parse_cf_list(html):
    """A CommitFest page: {'title', 'entries': [{id, name, status}]}."""
    p = _ListParser()
    p.feed(html)
    p.close()
    title = re.sub(r'^Commitfest\s+', '', p.title)
    return {'title': re.sub(r'\s*\(.*$', '', title), 'entries': p.entries}


class _PatchParser(HTMLParser):
    def __init__(self):
        HTMLParser.__init__(self)
        self.title, self.status, self.threads = '', '', []
        self.cap = None
        self.after_status = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ('title', 'th'):
            self.cap = [tag, []]
        elif tag == 'span' and self.after_status and not self.status and \
                'badge' in (a.get('class') or '').split():
            self.cap = ['status', []]
        elif tag == 'a':
            m = _THREAD_HREF.match(a.get('href') or '')
            if m:
                msgid = unquote(m.group(1))
                if msgid not in self.threads:
                    self.threads.append(msgid)

    def handle_data(self, data):
        if self.cap:
            self.cap[1].append(data)

    def handle_endtag(self, tag):
        cap = self.cap
        if not cap:
            return
        text = _squash(''.join(cap[1]))
        if tag == 'title' and cap[0] == 'title':
            self.title, self.cap = text, None
        elif tag == 'th' and cap[0] == 'th':
            self.after_status, self.cap = text == 'Status', None
        elif tag == 'span' and cap[0] == 'status':
            self.status, self.cap = text, None


def parse_cf_patch(html):
    """An entry's page: {'name', 'status', 'threads': [message-id]}."""
    p = _PatchParser()
    p.feed(html)
    p.close()
    return {'name': p.title, 'status': p.status, 'threads': p.threads}


class CommitFest:
    """The index of entries, kept under <data dir>/commitfest/."""

    def __init__(self, data_dir, fetcher, offline=False, now=time.time):
        self.dir = os.path.join(data_dir, 'commitfest')
        self.path = os.path.join(self.dir, 'index.json')
        self.fetcher = fetcher
        self.offline = offline
        self._now = now
        self._lock = threading.RLock()
        self._sync_lock = threading.Lock()
        self._rev = 0
        self._st = {'state': 'idle', 'done': 0, 'total': 0, 'error': None}
        self.idx = {'entries': {}, 'synced_at': None, 'asked': {}}
        self._by_msgid = None
        try:
            with open(self.path, encoding='utf-8') as f:
                self.idx.update(json.load(f))
        except (OSError, ValueError):
            pass
        if self.idx.get('v') != 2:
            # an earlier version tied every "related" entry to the thread
            # it asked about: forget those answers and ask again
            asked = set(self.idx.get('asked') or ())
            for e in self.idx['entries'].values():
                if e.get('threads'):
                    e['threads'] = [m for m in e['threads'] if m not in asked]
                e.pop('by_title', None)
            self.idx['asked'] = {}
            self.idx['v'] = 2

    def _save(self):
        os.makedirs(self.dir, exist_ok=True)
        tmp = '%s.tmp.%d' % (self.path, os.getpid())
        with self._lock:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.idx, f, ensure_ascii=False)
            os.replace(tmp, self.path)
            self._by_msgid = None
            self._rev += 1

    def rev(self):
        return self._rev

    def status(self):
        with self._lock:
            entries = self.idx['entries'].values()
            st = dict(self._st)
            st.update(synced_at=self.idx['synced_at'], entries=len(entries),
                      indexed=sum(1 for e in entries
                                  if e.get('threads') is not None),
                      offline=self.offline)
        return st

    def _set(self, **kw):
        with self._lock:
            self._st.update(kw)
            self._rev += 1

    # ---- lookup

    def by_msgid(self):
        """{message-id: [entry id]} for every thread an entry lists."""
        with self._lock:
            if self._by_msgid is None:
                out = {}
                for e in self.idx['entries'].values():
                    for msgid in e.get('threads') or []:
                        out.setdefault(msgid, []).append(e['id'])
                self._by_msgid = out
            return self._by_msgid

    def view(self, entry_id, via):
        e = self.idx['entries'].get(str(entry_id)) or {}
        return {'id': entry_id, 'name': e.get('name') or '',
                'status': e.get('status') or '', 'cf': e.get('cf') or '',
                'url': '%s/patch/%d/' % (CF_BASE, entry_id), 'via': via}

    def lookup(self, msgids, linked=()):
        """Entries of a thread: the ones whose page lists one of its mails,
        then the ones a mail links to."""
        index, out, seen = self.by_msgid(), [], set()
        for msgid in msgids:
            for entry_id in index.get(msgid, ()):
                if entry_id not in seen:
                    seen.add(entry_id)
                    by_title = msgid in (self.idx['entries'].get(
                        str(entry_id), {}).get('by_title') or ())
                    out.append(self.view(entry_id,
                                         'title' if by_title else 'index'))
        for entry_id in linked:
            if entry_id not in seen:
                seen.add(entry_id)
                out.append(self.view(entry_id, 'mail'))
        return out

    # ---- asking pg.ddx.io about one thread

    def asked(self, msgid):
        return self._now() - self.idx['asked'].get(msgid, 0) < ASK_AGAIN

    @staticmethod
    def _title_key(title):
        """A thread subject and an entry title that mean the same."""
        title = re.sub(r'^\s*(?:(?:re|fwd?)\s*:\s*)*(?:bug\s*#\s*\d+\s*:)?',
                       '', title or '', flags=re.I)
        return re.sub(r'[^0-9a-z]+', ' ', title.lower()).strip()

    @staticmethod
    def _bug_number(text):
        m = re.search(r'\bbug\s*#\s*(\d+)', text or '', re.I)
        return m.group(1) if m else None

    def _same(self, subject, title):
        """Is this entry about this thread, going by the words alone?  Two
        bug numbers decide it; otherwise the titles have to be the same."""
        a, b = self._bug_number(subject), self._bug_number(title)
        if a and b:
            return a == b
        return self._title_key(subject) == self._title_key(title)

    def _ask_by_title(self, msgid, subject, linked):
        """pg.ddx.io has not yet tied a new entry to its thread: look for
        an entry in the current CommitFest with the thread's subject.  The
        same answer names the entries that a mail only linked to."""
        want = self._title_key(subject)
        if len(want) < 12:
            return
        raw = self.fetcher.get('/api/v2/commitfest/search?cf=current&limit=20'
                               '&q=' + quote(want), host=DDX_HOST)
        try:
            rows = json.loads(raw.decode('utf-8'))['results']
            hits = [(int(r['cf_id']), r.get('title') or '',
                     r.get('status') or '', r.get('cf_name') or '')
                    for r in rows]
        except (ValueError, KeyError, TypeError, AttributeError):
            return                  # a nicety; the answer by Message-ID stands
        with self._lock:
            for entry_id, title, status, cf_name in hits:
                same = self._same(subject, title)
                if not same and entry_id not in linked:
                    continue
                cur = self.idx['entries'].setdefault(str(entry_id), {
                    'id': entry_id, 'threads': []})
                cur.update(name=title, status=status, cf=cf_name)
                if same and msgid not in (cur.get('threads') or []):
                    cur['threads'] = (cur.get('threads') or []) + [msgid]
                    cur.setdefault('by_title', []).append(msgid)

    def ask(self, msgid, subject='', linked=()):
        """Ask which entries track the thread of this mail and remember the
        answer.  One request, a second one by title when the first finds
        nothing; none when it was asked within the last day.  Returns
        whether a request was made."""
        if self.offline or self.asked(msgid):
            return False
        raw = self.fetcher.get('/api/v2/related?ref=' + quote(msgid, safe='@'),
                               host=DDX_HOST)
        try:
            rows = json.loads(raw.decode('utf-8'))['related']['commitfest']
            # the answer also lists entries that are merely about the same
            # thing; only the ones marked as tracking this thread count
            found = [(_ENTRY_URL.search(r.get('url') or ''),
                      r.get('title') or '') for r in rows
                     if 'commitfest-link' in (r.get('relations') or ())]
        except (ValueError, KeyError, TypeError, AttributeError):
            raise FetchError('%s did not answer about the CommitFest the way '
                             'pgthreads expects; its API may have changed'
                             % DDX_HOST)
        with self._lock:
            for m, title in found:
                if not m:
                    continue
                entry_id = int(m.group(1) or m.group(3))
                cur = self.idx['entries'].setdefault(str(entry_id), {
                    'id': entry_id, 'threads': []})
                # the title comes as "Name (Status)"
                t = re.match(r'^(.*\S)\s*\(([^()]*)\)$', title.strip())
                cur.update(name=t.group(1) if t else title.strip(),
                           status=t.group(2) if t else '')
                if m.group(2):
                    cur['cf'] = 'CommitFest ' + m.group(2)
                if msgid not in (cur.get('threads') or []):
                    cur['threads'] = (cur.get('threads') or []) + [msgid]
            known = any(msgid in (e.get('threads') or [])
                        for e in self.idx['entries'].values())
        if not known and subject:
            self._ask_by_title(msgid, subject, set(linked))
        with self._lock:
            self.idx['asked'][msgid] = self._now()
        self._save()
        return True

    # ---- building the index

    def _sync(self, limit):
        self._set(state='syncing', done=0, total=0, error=None)
        entries = self.idx['entries']
        listed = 0
        for k, page in enumerate(LIST_PAGES):
            try:
                html = self.fetcher.get(page, host=CF_HOST).decode(
                    'utf-8', errors='replace')
            except FetchError as e:
                if e.transient or k == 0:
                    raise
                continue            # no CommitFest is in progress right now
            parsed = parse_cf_list(html)
            if k == 0 and not parsed['entries']:
                raise FetchError('no entries found on %s%s; the page layout '
                                 'may have changed' % (CF_BASE, page))
            with self._lock:
                for e in parsed['entries']:
                    cur = entries.setdefault(str(e['id']), {
                        'id': e['id'], 'threads': None})
                    cur.update(name=e['name'], status=e['status'],
                               cf=parsed['title'])
            listed += len(parsed['entries'])
        self._save()
        todo = sorted((e['id'] for e in entries.values()
                       if e.get('threads') is None), reverse=True)
        if limit is not None:
            todo = todo[:limit]
        self._set(total=len(todo))
        for n, entry_id in enumerate(todo):
            try:
                html = self.fetcher.get('/patch/%d/' % entry_id,
                                        host=CF_HOST)
            except FetchError as e:
                if e.transient:
                    self._save()
                    raise
                threads = []        # the entry is gone; do not ask again
            else:
                threads = parse_cf_patch(html.decode(
                    'utf-8', errors='replace'))['threads']
            with self._lock:
                entries[str(entry_id)]['threads'] = threads
            if n % 10 == 9:
                self._save()
            self._set(done=n + 1)
        with self._lock:
            self.idx['synced_at'] = self._now()
        self._save()

    def sync(self, limit=None):
        """Read the entry list and the pages of entries not read before."""
        if self.offline:
            raise Error('pgthreads was started with --offline')
        if limit is not None and (isinstance(limit, bool) or
                                  not isinstance(limit, int) or limit < 0):
            raise Error('limit must be a number')
        if not self._sync_lock.acquire(False):
            return self.status()
        try:
            self._sync(limit)
            self._set(state='idle', done=0, total=0, error=None)
        except FetchError as e:
            self._set(state='idle', done=0, total=0, error=str(e))
        except Exception as e:      # keep the caller's thread alive
            self._set(state='idle', done=0, total=0,
                      error='internal error: %r' % (e,))
        finally:
            self._sync_lock.release()
        return self.status()

    def request_sync(self, limit=None):
        """Start sync() in the background.  Returns the status right away."""
        if self.offline:
            raise Error('pgthreads was started with --offline')
        if limit is not None and (isinstance(limit, bool) or
                                  not isinstance(limit, int) or limit < 0):
            raise Error('limit must be a number')
        if not self._sync_lock.locked():
            self._set(state='syncing', done=0, total=0, error=None)
            threading.Thread(target=self.sync, args=(limit,),
                             name='pgthreads-cf', daemon=True).start()
        return self.status()
