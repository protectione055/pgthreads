"""CommitFest entries for mail threads.

A mail in a thread may link to its entry: that costs nothing.  Beyond that,
pg.ddx.io answers "which entries track this thread" for one Message-ID, and
pgthreads asks it when a thread is opened.  With postgresql.org as the source
there is no such question to ask (the CommitFest site searches by Message-ID
only for people who are logged in), so an index is built from its public
pages instead, when the user asks for it.  Either way the answers end up in
the same index, kept under <data dir>/commitfest/.
"""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import logging
import os
import re
import threading
import time
from html.parser import HTMLParser
from urllib.parse import quote, unquote

from .maillist import CF_HOST, DDX_BG_INFLIGHT, DDX_HOST, FetchError, _bg_fetch
from .patch import Error

log = logging.getLogger('pgthreads')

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

    def __init__(self, data_dir, fetcher, offline=False, now=time.time,
                 yield_check=None):
        self.dir = os.path.join(data_dir, 'commitfest')
        self.path = os.path.join(self.dir, 'index.json')
        self.fetcher = fetcher
        self.offline = offline
        self._now = now
        self._yield_check = yield_check
        self._lock = threading.RLock()
        self._job_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._pending_lookup = {}
        self._pending_index = False
        self._pending_index_limit = None
        self._worker_running = False
        self._worker_token = None
        self._next_worker_id = 0
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._inflight = {}
        self._rev = 0
        self._dirty_gen = 0
        self._saved_gen = 0
        self._errors = {'index': None, 'lookup': None}
        self._st = {'state': 'idle', 'mode': '', 'done': 0, 'total': 0,
                    'matched_threads': 0, 'error': None}
        self.idx = {'entries': {}, 'synced_at': None, 'asked': {},
                    'title_asked': {}}
        self._by_msgid = None
        try:
            with open(self.path, encoding='utf-8') as f:
                self.idx.update(json.load(f))
        except (OSError, ValueError):
            pass
        if not isinstance(self.idx.get('asked'), dict):
            self.idx['asked'] = {}
        if not isinstance(self.idx.get('title_asked'), dict):
            self.idx['title_asked'] = {}
        if self.idx.get('v') != 2:
            # an earlier version tied every "related" entry to the thread
            # it asked about: forget those answers and ask again
            asked = set(self.idx.get('asked') or ())
            for e in self.idx['entries'].values():
                if e.get('threads'):
                    e['threads'] = [m for m in e['threads'] if m not in asked]
                e.pop('by_title', None)
            self.idx['asked'] = {}
            self.idx['title_asked'] = {}
            self.idx['v'] = 2

    def _save(self):
        os.makedirs(self.dir, exist_ok=True)
        tmp = '%s.tmp.%d.%d' % (self.path, os.getpid(),
                                threading.get_ident())
        with self._lock:
            gen = self._dirty_gen
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.idx, f, ensure_ascii=False)
            os.replace(tmp, self.path)
            self._saved_gen = max(self._saved_gen, gen)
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
                                  if self._is_entry_indexed(e)),
                      offline=self.offline)
        return st

    @staticmethod
    def _is_entry_indexed(entry):
        if 'indexed' in entry:
            return bool(entry['indexed'])
        return entry.get('threads') is not None

    def _set(self, **kw):
        with self._lock:
            self._st.update(kw)
            self._rev += 1

    def _set_progress(self, **kw):
        with self._lock:
            self._st.update(kw)

    def wait_idle(self, timeout=5.0):
        """Wait until queued CommitFest background work has finished."""
        return self._idle_event.wait(timeout)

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

    def _needs_title_lookup(self, msgid, subject):
        """Whether this thread still needs a title search on pg.ddx.io."""
        if not subject or len(self._title_key(subject)) < 12:
            return False
        with self._lock:
            known = any(msgid in (e.get('threads') or [])
                        for e in self.idx['entries'].values())
            if known:
                return False
            return self._now() - self.idx['title_asked'].get(msgid, 0) >= \
                ASK_AGAIN

    def asked(self, msgid, subject=None):
        """Whether the thread was asked about within the last day.  When
        subject is given, also requires that no title lookup is still due."""
        with self._lock:
            if self._now() - self.idx['asked'].get(msgid, 0) >= ASK_AGAIN:
                return False
            if subject is None:
                return True
            return not self._needs_title_lookup(msgid, subject)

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

    def _combined_error_locked(self):
        return self._errors['index'] or self._errors['lookup']

    def _set_job_error(self, kind, err, bump=True):
        with self._lock:
            self._errors[kind] = err
            self._st['error'] = self._combined_error_locked()
            if bump:
                self._rev += 1

    def _ask_by_title(self, msgid, subject, linked):
        """pg.ddx.io has not yet tied a new entry to its thread: look for
        an entry in the current CommitFest with the thread's subject.  The
        same answer names the entries that a mail only linked to.  Returns
        (ok, title_matched, mail_metadata_updated)."""
        want = self._title_key(subject)
        if len(want) < 12:
            return True, False, False
        raw = self.fetcher.get('/api/v2/commitfest/search?cf=current&limit=20'
                               '&q=' + quote(want), host=DDX_HOST)
        try:
            body = json.loads(raw.decode('utf-8'))
            if not isinstance(body, dict):
                raise TypeError('body is not an object')
            rows = body['results']
            if not isinstance(rows, list):
                raise TypeError('results is not a list')
            hits = []
            for r in rows:
                if not isinstance(r, dict):
                    raise TypeError('result row is not an object')
                cf_id = r['cf_id']
                if isinstance(cf_id, bool):
                    raise TypeError('cf_id is bool')
                if isinstance(cf_id, int):
                    pass
                elif isinstance(cf_id, str) and cf_id.isdigit():
                    cf_id = int(cf_id)
                else:
                    raise TypeError('cf_id must be an integer')
                if cf_id <= 0:
                    raise ValueError('cf_id must be positive')
                title = r.get('title')
                if not isinstance(title, str):
                    raise TypeError('title must be text')
                status = r.get('status', '')
                if status is not None and not isinstance(status, str):
                    raise TypeError('status must be text')
                cf_name = r.get('cf_name', '')
                if cf_name is not None and not isinstance(cf_name, str):
                    raise TypeError('cf_name must be text')
                hits.append((cf_id, title, status or '', cf_name or ''))
        except (ValueError, KeyError, TypeError, AttributeError):
            return False, False, False  # malformed; retry later
        title_hit = False
        mail_meta = False
        with self._lock:
            for entry_id, title, status, cf_name in hits:
                same = self._same(subject, title)
                if not same and entry_id not in linked:
                    continue
                cur = self.idx['entries'].setdefault(str(entry_id), {
                    'id': entry_id, 'threads': [], 'indexed': False})
                cur.setdefault('indexed', cur.get('threads') is not None)
                cur.update(name=title, status=status, cf=cf_name)
                self._dirty_gen += 1
                if same and msgid not in (cur.get('threads') or []):
                    cur['threads'] = (cur.get('threads') or []) + [msgid]
                    cur.setdefault('by_title', []).append(msgid)
                    self._by_msgid = None
                    title_hit = True
                elif not same and entry_id in linked:
                    mail_meta = True
        return True, title_hit, mail_meta

    def ask(self, msgid, subject='', linked=(), save=True, by_title=True,
            stats=None, stats_lock=None):
        """Ask which entries track the thread of this mail and remember the
        answer.  Background callers pass by_title=False to query only
        /api/v2/related; foreground opens pass by_title=True to fill in
        title matches on demand without re-requesting /api/v2/related.
        Concurrent callers for the same Message-ID share one in-flight
        request.  Returns whether a request was made."""
        if self.offline:
            return False

        def bump(key):
            if stats is None:
                return
            if stats_lock is not None:
                with stats_lock:
                    stats[key] = stats.get(key, 0) + 1
            else:
                stats[key] = stats.get(key, 0) + 1

        while True:
            need_save = False
            with self._lock:
                related_fresh = (
                    self._now() - self.idx['asked'].get(msgid, 0) < ASK_AGAIN)
                title_due = by_title and self._needs_title_lookup(msgid,
                                                                  subject)
                if related_fresh and not title_due:
                    need_save = save and self._saved_gen < self._dirty_gen
                    break
                call = self._inflight.get(msgid)
                if call is None:
                    call = {'event': threading.Event(), 'ok': False,
                            'err': None}
                    self._inflight[msgid] = call
                    do_related = not related_fresh
                    do_title = title_due
                    need_save = None
                    break
            call['event'].wait()
            if call['err'] is not None:
                raise call['err']
            if call['ok']:
                if by_title:
                    with self._lock:
                        still_title = self._needs_title_lookup(msgid, subject)
                        still_rel = (
                            self._now() - self.idx['asked'].get(msgid, 0) >=
                            ASK_AGAIN)
                    if still_title or still_rel:
                        continue
                if save:
                    with self._lock:
                        dirty = self._saved_gen < self._dirty_gen
                    if dirty:
                        self._save()
            return False
        if need_save is not None:
            if need_save:
                self._save()
            return False
        did_any = False
        try:
            if do_related:
                bump('related_reqs')
                raw = self.fetcher.get(
                    '/api/v2/related?ref=' + quote(msgid, safe='@'),
                    host=DDX_HOST)
                try:
                    rows = json.loads(raw.decode('utf-8'))['related'][
                        'commitfest']
                    # the answer also lists entries that are merely about the
                    # same thing; only the ones marked as tracking this thread
                    # count
                    found = [(_ENTRY_URL.search(r.get('url') or ''),
                              r.get('title') or '') for r in rows
                             if 'commitfest-link' in (
                                 r.get('relations') or ())]
                except (ValueError, KeyError, TypeError, AttributeError):
                    raise FetchError(
                        '%s did not answer about the CommitFest the way '
                        'pgthreads expects; its API may have changed'
                        % DDX_HOST)
                with self._lock:
                    for m, title in found:
                        if not m:
                            continue
                        entry_id = int(m.group(1) or m.group(3))
                        cur = self.idx['entries'].setdefault(str(entry_id), {
                            'id': entry_id, 'threads': [], 'indexed': False})
                        cur.setdefault('indexed',
                                       cur.get('threads') is not None)
                        # the title comes as "Name (Status)"
                        t = re.match(r'^(.*\S)\s*\(([^()]*)\)$',
                                     title.strip())
                        cur.update(name=t.group(1) if t else title.strip(),
                                   status=t.group(2) if t else '')
                        if m.group(2):
                            cur['cf'] = 'CommitFest ' + m.group(2)
                        if msgid not in (cur.get('threads') or []):
                            cur['threads'] = (
                                cur.get('threads') or []) + [msgid]
                            self._by_msgid = None
                        if cur.get('by_title') and msgid in cur['by_title']:
                            cur['by_title'] = [x for x in cur['by_title']
                                               if x != msgid]
                            if not cur['by_title']:
                                cur.pop('by_title', None)
                    known = any(msgid in (e.get('threads') or [])
                                for e in self.idx['entries'].values())
                    self.idx['asked'][msgid] = self._now()
                    self._dirty_gen += 1
                if known:
                    bump('related_hits')
                did_any = True
            else:
                with self._lock:
                    known = any(msgid in (e.get('threads') or [])
                                for e in self.idx['entries'].values())
            if not known and by_title and (
                    do_title or self._needs_title_lookup(msgid, subject)):
                bump('title_reqs')
                ok, title_hit, mail_meta = self._ask_by_title(
                    msgid, subject, set(linked))
                if title_hit:
                    bump('title_hits')
                if mail_meta:
                    bump('mail_meta_hits')
                if ok:
                    with self._lock:
                        self.idx['title_asked'][msgid] = self._now()
                        self._dirty_gen += 1
                    did_any = True
            if save:
                with self._lock:
                    need_save = self._saved_gen < self._dirty_gen
                if need_save:
                    self._save()
            call['ok'] = True
            return did_any
        except BaseException as e:
            if save:
                with self._lock:
                    need_save = self._saved_gen < self._dirty_gen
                if need_save:
                    try:
                        self._save()
                    except Exception:
                        log.exception('cf save failed after partial ask error')
            call['err'] = e
            raise
        finally:
            with self._lock:
                self._inflight.pop(msgid, None)
            call['event'].set()

    # ---- background lookup & index queue

    def _is_due(self, item, now):
        at = self.idx['asked'].get(item[1], 0)
        return not at or now - at > 7 * ASK_AGAIN or (
            now - at > ASK_AGAIN and item[4] > at)

    def _lookup_batch(self, threads):
        now = self._now()
        with self._lock:
            todo = [t for t in threads if self._is_due(t, now)]
        if not todo:
            return None, False
        self._set_progress(state='syncing', mode='lookup', done=0,
                           total=len(todo), matched_threads=0)
        started = time.monotonic()
        stats = {'related_reqs': 0, 'related_hits': 0, 'title_reqs': 0,
                 'title_hits': 0, 'mail_meta_hits': 0, 'errors': 0}
        stats_lock = threading.Lock()
        dirty = 0
        done = 0
        matched = 0
        transient_err = None
        stop = threading.Event()
        it = iter(todo)
        exhausted = False
        in_flight = {}

        def worker(item):
            if stop.is_set():
                return False, False
            _topic, root, subject, linked, _last = item
            with _bg_fetch(self.fetcher):
                asked = self.ask(root, subject, linked, save=False,
                                 by_title=False, stats=stats,
                                 stats_lock=stats_lock)
            hit = bool(self.by_msgid().get(root))
            return asked, hit

        try:
            with ThreadPoolExecutor(max_workers=DDX_BG_INFLIGHT,
                                    thread_name_prefix='pgthreads-cf') as pool:
                while in_flight or (not exhausted and not stop.is_set()):
                    while (not exhausted and not stop.is_set() and
                           len(in_flight) < DDX_BG_INFLIGHT):
                        if self._yield_check and self._yield_check():
                            break
                        try:
                            item = next(it)
                        except StopIteration:
                            exhausted = True
                            break
                        in_flight[pool.submit(worker, item)] = item
                    if not in_flight:
                        if exhausted or stop.is_set():
                            break
                        stop.wait(0.05)
                        continue
                    timeout = 0.05 if (not exhausted and not stop.is_set() and
                                       self._yield_check and
                                       self._yield_check()) else None
                    ready, _pending = wait(in_flight, timeout=timeout,
                                           return_when=FIRST_COMPLETED)
                    for fut in ready:
                        in_flight.pop(fut)
                        try:
                            asked, hit = fut.result()
                            if asked:
                                dirty += 1
                            if hit:
                                matched += 1
                        except Error as e:
                            with stats_lock:
                                stats['errors'] += 1
                            if getattr(e, 'transient', False):
                                if transient_err is None:
                                    transient_err = e
                                stop.set()
                        if dirty >= 10:
                            self._save()
                            dirty = 0
                        done += 1
                        self._set_progress(done=done, matched_threads=matched)
        finally:
            if dirty:
                self._save()
            log.info(
                'cf lookup: due=%d related=%d(hits=%d) title=%d(hits=%d) '
                'mail_meta=%d matched=%d errors=%d elapsed=%.2fs',
                len(todo), stats['related_reqs'], stats['related_hits'],
                stats['title_reqs'], stats['title_hits'],
                stats['mail_meta_hits'], matched, stats['errors'],
                time.monotonic() - started)
        return (str(transient_err) if transient_err is not None else None), True

    def _run_index_job(self, limit):
        with self._sync_lock:
            self._set_progress(state='syncing', mode='index', done=0,
                               total=0)
            try:
                self._sync(limit)
                return None
            except FetchError as e:
                return str(e)
            except Exception as e:  # keep the worker thread alive
                return 'internal error: %r' % (e,)

    def _run_jobs(self, token):
        try:
            while True:
                with self._job_lock:
                    if self._worker_token != token:
                        return
                    if self._pending_index:
                        job = ('index', self._pending_index_limit)
                        self._pending_index = False
                        self._pending_index_limit = None
                    elif self._pending_lookup:
                        job = ('lookup', list(self._pending_lookup.values()))
                        self._pending_lookup.clear()
                    else:
                        self._worker_token = None
                        self._worker_running = False
                        with self._lock:
                            self._st.update(
                                state='idle', mode='', done=0, total=0,
                                error=self._combined_error_locked())
                            self._rev += 1
                        self._idle_event.set()
                        return
                if job[0] == 'index':
                    try:
                        err = self._run_index_job(job[1])
                    except Exception as e:
                        log.exception('cf index job failed')
                        err = 'internal error: %r' % (e,)
                    self._set_job_error('index', err, bump=True)
                else:
                    try:
                        err, ran = self._lookup_batch(job[1])
                    except Exception as e:
                        log.exception('cf lookup job failed')
                        err, ran = 'internal error: %r' % (e,), True
                    if ran:
                        self._set_job_error('lookup', err, bump=True)
        finally:
            with self._job_lock:
                if self._worker_token == token:
                    self._worker_token = None
                    self._worker_running = False
                    with self._lock:
                        self._st.update(
                            state='idle', mode='', done=0, total=0,
                            error=self._combined_error_locked() or
                            'internal error: CommitFest worker exited')
                        self._rev += 1
                    self._idle_event.set()

    def _ensure_worker_locked(self, mode):
        if not self._worker_running:
            self._next_worker_id += 1
            token = self._next_worker_id
            self._worker_token = token
            self._worker_running = True
            self._idle_event.clear()
            if mode == 'index':
                self._set_progress(state='syncing', mode='index', done=0,
                                   total=0)
            else:
                self._set_progress(state='syncing', mode='lookup', done=0,
                                   total=len(self._pending_lookup),
                                   matched_threads=0)
            try:
                threading.Thread(target=self._run_jobs, args=(token,),
                                 name='pgthreads-cf', daemon=True).start()
            except BaseException:
                if self._worker_token == token:
                    self._worker_token = None
                    self._worker_running = False
                    self._set_progress(state='idle', mode='', done=0, total=0)
                    self._idle_event.set()
                raise

    def request_lookup(self, threads):
        """Queue DDX CommitFest lookups in the shared background worker.
        Merges duplicate roots across lists, keeping the newest last_ts and
        union of linked CF ids."""
        if self.offline or not threads:
            return self.status()
        with self._job_lock:
            for item in threads:
                topic, root, subject, linked, last_ts = item
                if not root:
                    continue
                prev = self._pending_lookup.get(root)
                if prev is not None:
                    merged_linked = sorted(set(prev[3]) | set(linked or ()))
                    if last_ts >= prev[4]:
                        self._pending_lookup[root] = (
                            topic, root, subject, merged_linked, last_ts)
                    else:
                        self._pending_lookup[root] = (
                            prev[0], root, prev[2], merged_linked, prev[4])
                else:
                    self._pending_lookup[root] = (
                        topic, root, subject, sorted(set(linked or ())),
                        last_ts)
            if self._pending_lookup:
                self._ensure_worker_locked('lookup')
        return self.status()

    # ---- building the index

    def _sync(self, limit):
        self._set_progress(state='syncing', mode='index', done=0, total=0)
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
                        'id': e['id'], 'threads': None, 'indexed': False})
                    cur.setdefault('indexed',
                                   cur.get('threads') is not None)
                    cur.update(name=e['name'], status=e['status'],
                               cf=parsed['title'])
                    self._dirty_gen += 1
            listed += len(parsed['entries'])
        self._save()
        with self._lock:
            todo = sorted((e['id'] for e in entries.values()
                           if not self._is_entry_indexed(e)), reverse=True)
        if limit is not None:
            todo = todo[:limit]
        self._set_progress(total=len(todo))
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
                cur = entries.setdefault(str(entry_id), {'id': entry_id})
                prev = cur.get('threads') or []
                cur['threads'] = list(dict.fromkeys(list(prev) + list(threads)))
                cur['indexed'] = True
                if cur.get('by_title') and threads:
                    authoritative = set(threads)
                    cur['by_title'] = [x for x in cur['by_title']
                                       if x not in authoritative]
                    if not cur['by_title']:
                        cur.pop('by_title', None)
                self._by_msgid = None
                self._dirty_gen += 1
            if n % 10 == 9:
                self._save()
            self._set_progress(done=n + 1)
        with self._lock:
            self.idx['synced_at'] = self._now()
            self._dirty_gen += 1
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
            with self._lock:
                self._errors['index'] = None
                self._st.update(state='idle', mode='', done=0, total=0,
                                error=self._combined_error_locked())
                self._rev += 1
        except FetchError as e:
            with self._lock:
                self._errors['index'] = str(e)
                self._st.update(state='idle', mode='', done=0, total=0,
                                error=self._combined_error_locked())
                self._rev += 1
        except Exception as e:      # keep the caller's thread alive
            with self._lock:
                self._errors['index'] = 'internal error: %r' % (e,)
                self._st.update(state='idle', mode='', done=0, total=0,
                                error=self._combined_error_locked())
                self._rev += 1
        finally:
            self._sync_lock.release()
        return self.status()

    def request_sync(self, limit=None):
        """Start sync() in the shared background worker.  Returns the status
        right away."""
        if self.offline:
            raise Error('pgthreads was started with --offline')
        if limit is not None and (isinstance(limit, bool) or
                                  not isinstance(limit, int) or limit < 0):
            raise Error('limit must be a number')
        with self._job_lock:
            if not self._pending_index:
                self._pending_index = True
                self._pending_index_limit = limit
            elif limit is None or self._pending_index_limit is None:
                self._pending_index_limit = None
            else:
                self._pending_index_limit = max(
                    self._pending_index_limit, limit)
            self._ensure_worker_locked('index')
        return self.status()
