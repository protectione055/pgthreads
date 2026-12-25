"""Comments and mail drafts in one SQLite file.  Safe for several writers."""

import os
import sqlite3
import time
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v INTEGER NOT NULL);
INSERT OR IGNORE INTO meta(k, v) VALUES('rev', 0);
CREATE TABLE IF NOT EXISTS threads(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT NOT NULL, set_id TEXT NOT NULL DEFAULT '',
    patch TEXT NOT NULL DEFAULT '', file TEXT NOT NULL DEFAULT '',
    side TEXT NOT NULL DEFAULT 'new', line INTEGER, line_text TEXT,
    resolved INTEGER NOT NULL DEFAULT 0, resolved_by TEXT,
    created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS comments(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER NOT NULL REFERENCES threads(id),
    review_id INTEGER,
    author TEXT NOT NULL, author_kind TEXT NOT NULL, model TEXT,
    body TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS drafts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT NOT NULL, set_id TEXT NOT NULL,
    author TEXT NOT NULL, subject TEXT NOT NULL, reply_to TEXT NOT NULL,
    reply_n INTEGER, body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL, closed_at REAL);
CREATE TABLE IF NOT EXISTS draft_comments(
    draft_id INTEGER NOT NULL REFERENCES drafts(id),
    comment_id INTEGER NOT NULL REFERENCES comments(id),
    PRIMARY KEY(draft_id, comment_id));
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS marks(
    topic TEXT PRIMARY KEY, mark TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS seen(topic TEXT PRIMARY KEY, ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS threads_topic ON threads(topic);
CREATE INDEX IF NOT EXISTS comments_thread ON comments(thread_id);
CREATE INDEX IF NOT EXISTS drafts_topic ON drafts(topic);
"""

# "sent" lives on the comment: when, in which mail of the thread (number and
# Message-ID), both NULL when the user marked it by hand.
COMMENT_COLUMNS = (('sent_at', 'REAL'), ('sent_n', 'INTEGER'),
                   ('sent_mail', 'TEXT'))

# open: made, not seen on the list yet.  sent: its comments went out.
# discarded: the user will not send it.  replaced: a newer draft took over,
# but the user may have sent this one all the same.
DRAFT_STATES = ('open', 'sent', 'discarded', 'replaced')
# What the user can say about a thread to get it out of the list.
MARKS = ('ignored', 'committed')
MAX_BODY = 64 * 1024


class StoreError(Exception):
    status = 400


def norm_author(a, force_kind=None):
    """Accepts a name or {'name', 'kind', 'model'}."""
    if isinstance(a, str):
        a = {'name': a}
    if not isinstance(a, dict):
        raise StoreError('author is required')
    name = str(a.get('name') or '').strip()
    if not name:
        raise StoreError('author name is required')
    kind = force_kind or a.get('kind') or 'human'
    if kind not in ('human', 'agent'):
        raise StoreError("author kind must be 'human' or 'agent'")
    model = str(a.get('model') or '').strip()[:80] or None
    return {'name': name[:80], 'kind': kind, 'model': model}


def check_body(body, what='body'):
    if not isinstance(body, str) or not body.strip():
        raise StoreError('%s must not be empty' % what)
    if len(body.encode('utf-8')) > MAX_BODY:
        raise StoreError('%s is too long' % what)
    return body.strip()


class Store:
    def __init__(self, path):
        self.path = path
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        c = sqlite3.connect(path, timeout=15)
        try:
            c.execute('PRAGMA journal_mode=WAL')
            c.executescript(SCHEMA)
            have = {r[1] for r in c.execute('PRAGMA table_info(comments)')}
            for name, kind in COMMENT_COLUMNS:
                if name not in have:
                    try:
                        c.execute('ALTER TABLE comments ADD COLUMN %s %s'
                                  % (name, kind))
                    except sqlite3.OperationalError:
                        pass        # another process added it just now
            self._adopt_reviews(c)
            c.commit()
        finally:
            c.close()

    @staticmethod
    def _adopt_reviews(c):
        """Earlier versions kept a verdict and a summary per review in their
        own table.  Turn each summary into an ordinary comment, once."""
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                         "AND name = 'reviews'").fetchone():
            return
        if c.execute("SELECT 1 FROM meta WHERE k = 'reviews_adopted'"
                     ).fetchone():
            return
        said = {'approve': '**Approved.** ',
                'request_changes': '**Changes requested.** '}
        for r in c.execute('SELECT topic, set_id, author, author_kind, model, '
                           'verdict, summary, created_at FROM reviews '
                           'ORDER BY id').fetchall():
            body = (said.get(r[5], '') + (r[6] or '')).strip()
            if not body:
                continue
            cur = c.execute(
                'INSERT INTO threads(topic, set_id, created_at, updated_at) '
                'VALUES(?,?,?,?)', [r[0], r[1], r[7], r[7]])
            c.execute(
                'INSERT INTO comments(thread_id, author, author_kind, model, '
                'body, created_at) VALUES(?,?,?,?,?,?)',
                [cur.lastrowid, r[2], r[3], r[4], body, r[7]])
        c.execute("INSERT OR IGNORE INTO meta(k, v) "
                  "VALUES('reviews_adopted', 1)")

    def _connect(self):
        c = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        c.row_factory = sqlite3.Row
        return c

    @contextmanager
    def _write(self, bump=True):
        c = self._connect()
        try:
            c.execute('BEGIN IMMEDIATE')
            try:
                yield c
                if bump:
                    c.execute("UPDATE meta SET v = v + 1 WHERE k = 'rev'")
                c.execute('COMMIT')
            except BaseException:
                c.execute('ROLLBACK')
                raise
        finally:
            c.close()

    @contextmanager
    def _read(self):
        c = self._connect()
        try:
            yield c
        finally:
            c.close()

    # ---- reads

    def rev(self):
        with self._read() as c:
            return c.execute("SELECT v FROM meta WHERE k='rev'").fetchone()[0]

    @staticmethod
    def _thread_rows(c, where, args):
        threads = [dict(r) for r in c.execute(
            'SELECT * FROM threads WHERE %s ORDER BY id' % where, args)]
        by_id = {}
        for t in threads:
            t['resolved'] = bool(t['resolved'])
            t['comments'] = []
            by_id[t['id']] = t
        if threads:
            for r in c.execute(
                    'SELECT c.*, (SELECT max(d.id) FROM drafts d '
                    'JOIN draft_comments dc ON dc.draft_id = d.id '
                    "WHERE dc.comment_id = c.id AND d.status = 'open') "
                    'AS draft_id FROM comments c WHERE c.thread_id IN '
                    '(SELECT id FROM threads WHERE %s) ORDER BY c.id'
                    % where, args):
                by_id[r['thread_id']]['comments'].append(dict(r))
        return threads

    def threads(self, topic, set_id=None, state=None):
        where, args = 'topic = ?', [topic]
        if set_id is not None:
            where += ' AND set_id = ?'
            args.append(set_id)
        if state == 'open':
            where += ' AND resolved = 0'
        elif state == 'resolved':
            where += ' AND resolved = 1'
        with self._read() as c:
            return self._thread_rows(c, where, args)

    def thread(self, thread_id):
        with self._read() as c:
            rows = self._thread_rows(c, 'id = ?', [thread_id])
        if not rows:
            raise StoreError('no such thread: %r' % (thread_id,))
        return rows[0]

    def setting(self, key):
        with self._read() as c:
            row = c.execute('SELECT v FROM settings WHERE k = ?',
                            [key]).fetchone()
        return row[0] if row else None

    def set_settings(self, pairs):
        with self._write() as c:
            for k, v in pairs.items():
                c.execute('INSERT OR REPLACE INTO settings(k, v) VALUES(?, ?)',
                          [k, v])

    def marks(self):
        """{topic: {'mark', 'at'}} for the threads the user set aside."""
        with self._read() as c:
            return {r[0]: {'mark': r[1], 'at': r[2]} for r in c.execute(
                'SELECT topic, mark, at FROM marks')}

    def set_mark(self, topic, mark, keep=False):
        """mark: one of MARKS, or None to put the thread back.  With keep,
        putting it back is remembered ('keep'), for a thread that would
        otherwise be set aside again by itself."""
        if mark is None and keep:
            mark = 'keep'
        elif mark is not None and mark not in MARKS:
            raise StoreError('mark must be one of: %s, or null to clear it'
                             % ', '.join(MARKS))
        with self._write() as c:
            if mark is None:
                c.execute('DELETE FROM marks WHERE topic = ?', [topic])
            else:
                c.execute('INSERT OR REPLACE INTO marks(topic, mark, at) '
                          'VALUES(?, ?, ?)', [topic, mark, time.time()])

    def seen(self):
        """{topic: the time of the newest mail the user has looked at}."""
        with self._read() as c:
            return {r[0]: r[1] for r in c.execute(
                'SELECT topic, ts FROM seen')}

    def set_seen(self, topic, ts):
        """Only ever forward.  The page that asked already knows, so this
        does not count as a change others have to pick up."""
        with self._write(bump=False) as c:
            row = c.execute('SELECT ts FROM seen WHERE topic = ?',
                            [topic]).fetchone()
            if row is None or row[0] < ts:
                c.execute('INSERT OR REPLACE INTO seen(topic, ts) '
                          'VALUES(?, ?)', [topic, ts])
                return ts
            return row[0]

    def open_counts(self):
        with self._read() as c:
            return {r[0]: r[1] for r in c.execute(
                'SELECT topic, count(*) FROM threads WHERE resolved = 0 '
                'GROUP BY topic')}

    def reviewed_topics(self):
        """Topics where comments or email drafts exist locally."""
        with self._read() as c:
            rows = c.execute(
                'SELECT DISTINCT topic FROM threads '
                'UNION SELECT DISTINCT topic FROM drafts').fetchall()
            return {r[0] for r in rows}

    # ---- comments

    @staticmethod
    def _insert_thread(c, topic, anchor, body, author, now):
        cur = c.execute(
            'INSERT INTO threads(topic, set_id, patch, file, side, line, '
            'line_text, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)',
            [topic, anchor.get('set_id') or '', anchor.get('patch') or '',
             anchor.get('file') or '', anchor.get('side') or 'new',
             anchor.get('line'), anchor.get('line_text'), now, now])
        tid = cur.lastrowid
        c.execute(
            'INSERT INTO comments(thread_id, author, author_kind, model, '
            'body, created_at) VALUES(?,?,?,?,?,?)',
            [tid, author['name'], author['kind'], author['model'], body, now])
        return tid

    def touch(self):
        """Bump rev for a change that is stored outside this database."""
        with self._write():
            pass

    def add_thread(self, topic, anchor, body, author):
        return self.thread(self.add_threads(topic, [(anchor, body)],
                                            author)[0])

    def add_threads(self, topic, items, author):
        """items: [(anchor, body)], anchors already checked.  All or none."""
        items = [(a, check_body(b, 'comment body')) for a, b in items]
        now = time.time()
        with self._write() as c:
            return [self._insert_thread(c, topic, a, b, author, now)
                    for a, b in items]

    def add_comment(self, thread_id, body, author):
        body = check_body(body)
        now = time.time()
        with self._write() as c:
            if not c.execute('SELECT 1 FROM threads WHERE id = ?',
                             [thread_id]).fetchone():
                raise StoreError('no such thread: %r' % (thread_id,))
            c.execute(
                'INSERT INTO comments(thread_id, author, author_kind, model, '
                'body, created_at) VALUES(?,?,?,?,?,?)',
                [thread_id, author['name'], author['kind'], author['model'],
                 body, now])
            c.execute('UPDATE threads SET updated_at = ? WHERE id = ?',
                      [now, thread_id])
        return self.thread(thread_id)

    def set_resolved(self, thread_id, resolved, author):
        with self._write() as c:
            cur = c.execute(
                'UPDATE threads SET resolved = ?, resolved_by = ?, '
                'updated_at = ? WHERE id = ?',
                [1 if resolved else 0, author['name'] if resolved else None,
                 time.time(), thread_id])
            if cur.rowcount == 0:
                raise StoreError('no such thread: %r' % (thread_id,))
        return self.thread(thread_id)

    # ---- sent marks and drafts

    def mark_sent(self, comment_ids, n=None, msgid=None, when=None):
        """Record that these comments went out; ones already sent keep the
        mail they were first seen in."""
        with self._write() as c:
            for cid in comment_ids:
                c.execute(
                    'UPDATE comments SET sent_at = ?, sent_n = ?, '
                    'sent_mail = ? WHERE id = ? AND sent_at IS NULL',
                    [when or time.time(), n, msgid, cid])

    def unmark_sent(self, comment_ids):
        with self._write() as c:
            for cid in comment_ids:
                c.execute('UPDATE comments SET sent_at = NULL, sent_n = NULL, '
                          'sent_mail = NULL WHERE id = ?', [cid])

    @staticmethod
    def _draft_rows(c, where, args):
        out = [dict(r) for r in c.execute(
            'SELECT * FROM drafts WHERE %s ORDER BY id' % where, args)]
        for d in out:
            d['comment_ids'] = [r[0] for r in c.execute(
                'SELECT comment_id FROM draft_comments WHERE draft_id = ? '
                'ORDER BY comment_id', [d['id']])]
        return out

    def drafts(self, topic, states=('open',)):
        marks = ','.join('?' * len(states))
        with self._read() as c:
            return self._draft_rows(c, 'topic = ? AND status IN (%s)' % marks,
                                    [topic] + list(states))

    def draft(self, draft_id):
        with self._read() as c:
            rows = self._draft_rows(c, 'id = ?', [draft_id])
        if not rows:
            raise StoreError('no such draft: %r' % (draft_id,))
        return rows[0]

    def add_draft(self, topic, set_id, author, subject, reply_to, reply_n,
                  body, comment_ids):
        """Keep a draft and what it contains.  One open draft per topic: an
        older open one becomes 'replaced'."""
        now = time.time()
        with self._write() as c:
            c.execute("UPDATE drafts SET status = 'replaced', closed_at = ? "
                      "WHERE topic = ? AND status = 'open'", [now, topic])
            cur = c.execute(
                'INSERT INTO drafts(topic, set_id, author, subject, reply_to, '
                'reply_n, body, created_at) VALUES(?,?,?,?,?,?,?,?)',
                [topic, set_id, author, subject, reply_to, reply_n, body,
                 now])
            did = cur.lastrowid
            c.executemany('INSERT INTO draft_comments(draft_id, comment_id) '
                          'VALUES(?,?)', [(did, cid) for cid in comment_ids])
        return self.draft(did)

    def close_draft(self, draft_id, status):
        if status not in ('sent', 'discarded'):
            raise StoreError('a draft is closed as sent or discarded')
        with self._write() as c:
            cur = c.execute(
                "UPDATE drafts SET status = ?, closed_at = ? WHERE id = ? "
                "AND status IN ('open', 'replaced')",
                [status, time.time(), draft_id])
            if cur.rowcount == 0 and not c.execute(
                    'SELECT 1 FROM drafts WHERE id = ?',
                    [draft_id]).fetchone():
                raise StoreError('no such draft: %r' % (draft_id,))
        return self.draft(draft_id)
