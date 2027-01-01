"""Comments, mail drafts, users and sessions in one SQLite file.

Safe for several writers.  All user-owned records (threads/comments, drafts,
settings, marks, seen) are isolated by user_id, scoped via Store.as_user().
"""

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v INTEGER NOT NULL);
INSERT OR IGNORE INTO meta(k, v) VALUES('rev', 0);
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
CREATE TABLE IF NOT EXISTS threads(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 0,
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
    user_id INTEGER NOT NULL DEFAULT 0,
    topic TEXT NOT NULL, set_id TEXT NOT NULL,
    author TEXT NOT NULL, subject TEXT NOT NULL, reply_to TEXT NOT NULL,
    reply_n INTEGER, body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL, closed_at REAL);
CREATE TABLE IF NOT EXISTS draft_comments(
    draft_id INTEGER NOT NULL REFERENCES drafts(id),
    comment_id INTEGER NOT NULL REFERENCES comments(id),
    PRIMARY KEY(draft_id, comment_id));
CREATE TABLE IF NOT EXISTS user_settings(
    user_id INTEGER NOT NULL DEFAULT 0,
    k TEXT NOT NULL,
    v TEXT NOT NULL,
    PRIMARY KEY(user_id, k));
CREATE TABLE IF NOT EXISTS user_marks(
    user_id INTEGER NOT NULL DEFAULT 0,
    topic TEXT NOT NULL,
    mark TEXT NOT NULL,
    at REAL NOT NULL,
    PRIMARY KEY(user_id, topic));
CREATE TABLE IF NOT EXISTS user_seen(
    user_id INTEGER NOT NULL DEFAULT 0,
    topic TEXT NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY(user_id, topic));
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
SESSION_TTL = 30 * 86400
MIN_PASSWORD_LEN = 10
_USERNAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{1,31}$')
_DUMMY_HASH = None
_DUMMY_LOCK = threading.Lock()


def _dummy_hash():
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        with _DUMMY_LOCK:
            if _DUMMY_HASH is None:
                _DUMMY_HASH = hash_password('pgthreads-dummy-password')
    return _DUMMY_HASH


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


def hash_password(password):
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode('utf-8'), salt=salt,
                        n=16384, r=8, p=1, dklen=32)
    return 'scrypt$%s$%s' % (salt.hex(), dk.hex())


def verify_password(password, stored):
    try:
        alg, salt_hex, dk_hex = stored.split('$', 2)
        if alg != 'scrypt':
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
        actual = hashlib.scrypt(password.encode('utf-8'), salt=salt,
                                n=16384, r=8, p=1, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def _hash_token(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


class Store:
    def __init__(self, path):
        self.path = path
        self._tls = threading.local()
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        c = sqlite3.connect(path, timeout=15)
        try:
            c.execute('PRAGMA journal_mode=WAL')
            c.executescript(SCHEMA)
            self._migrate(c)
            self._adopt_reviews(c)
            row = c.execute(
                "SELECT v FROM meta WHERE k = 'db_id'").fetchone()
            if row is None:
                db_id = secrets.randbits(48)
                c.execute(
                    "INSERT INTO meta(k, v) VALUES('db_id', ?)", [db_id])
            else:
                db_id = row[0]
            self.db_id = '%012x' % db_id
            c.commit()
        finally:
            c.close()
        self._restrict_permissions()

    def _restrict_permissions(self):
        for suffix in ('', '-wal', '-shm'):
            p = self.path + suffix
            if os.path.exists(p):
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass

    @staticmethod
    def _migrate(c):
        have = {r[1] for r in c.execute('PRAGMA table_info(comments)')}
        for name, kind in COMMENT_COLUMNS:
            if name not in have:
                try:
                    c.execute('ALTER TABLE comments ADD COLUMN %s %s'
                              % (name, kind))
                except sqlite3.OperationalError:
                    pass        # another process added it just now

        for tbl in ('threads', 'drafts'):
            cols = {r[1] for r in c.execute('PRAGMA table_info(%s)' % tbl)}
            if 'user_id' not in cols:
                try:
                    c.execute('ALTER TABLE %s ADD COLUMN user_id INTEGER '
                              'NOT NULL DEFAULT 0' % tbl)
                except sqlite3.OperationalError:
                    pass

        c.execute('CREATE INDEX IF NOT EXISTS threads_user_topic '
                  'ON threads(user_id, topic)')
        c.execute('CREATE INDEX IF NOT EXISTS drafts_user_topic '
                  'ON drafts(user_id, topic)')

        if not c.execute("SELECT 1 FROM meta WHERE k = 'multiuser_v1'"
                         ).fetchone():
            tables = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            if 'settings' in tables:
                c.execute(
                    'INSERT OR IGNORE INTO user_settings(user_id, k, v) '
                    'SELECT 0, k, v FROM settings')
            if 'marks' in tables:
                c.execute(
                    'INSERT OR IGNORE INTO user_marks(user_id, topic, mark, at) '
                    'SELECT 0, topic, mark, at FROM marks')
            if 'seen' in tables:
                c.execute(
                    'INSERT OR IGNORE INTO user_seen(user_id, topic, ts) '
                    'SELECT 0, topic, ts FROM seen')
            c.execute("INSERT OR IGNORE INTO meta(k, v) "
                      "VALUES('multiuser_v1', 1)")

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
                'INSERT INTO threads(user_id, topic, set_id, created_at, '
                'updated_at) VALUES(0,?,?,?,?)', [r[0], r[1], r[7], r[7]])
            c.execute(
                'INSERT INTO comments(thread_id, author, author_kind, model, '
                'body, created_at) VALUES(?,?,?,?,?,?)',
                [cur.lastrowid, r[2], r[3], r[4], body, r[7]])
        c.execute("INSERT OR IGNORE INTO meta(k, v) "
                  "VALUES('reviews_adopted', 1)")

    def current_user_id(self):
        return getattr(self._tls, 'user_id', 0)

    def owner_key(self, uid=None):
        """Stable per-user namespace scoped to this database."""
        uid = self.current_user_id() if uid is None else int(uid)
        if uid == 0:
            return '0'
        return '%s_%d' % (self.db_id, uid)

    @contextmanager
    def as_user(self, user_id):
        prev = getattr(self._tls, 'user_id', 0)
        self._tls.user_id = int(user_id) if user_id is not None else 0
        try:
            yield
        finally:
            self._tls.user_id = prev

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

    # ---- users & sessions

    def user_count(self):
        with self._read() as c:
            return c.execute('SELECT count(*) FROM users').fetchone()[0]

    def list_users(self):
        with self._read() as c:
            return [dict(r) for r in c.execute(
                'SELECT id, username, created_at FROM users ORDER BY id')]

    def set_user_password(self, username, password):
        if not isinstance(username, str) or not isinstance(password, str):
            raise StoreError('username and password must be text')
        uname = username.strip()
        if len(password) < MIN_PASSWORD_LEN:
            raise StoreError(
                'password must be at least %d characters' % MIN_PASSWORD_LEN)
        if len(password) > 256:
            raise StoreError('password is too long')
        pw_hash = hash_password(password)
        with self._write(bump=False) as c:
            row = c.execute(
                'SELECT id, username FROM users WHERE username = ?',
                [uname]).fetchone()
            if not row:
                raise StoreError('no such user: %r' % uname)
            c.execute('UPDATE users SET password_hash = ? WHERE id = ?',
                      [pw_hash, row['id']])
            c.execute('DELETE FROM sessions WHERE user_id = ?', [row['id']])
        return {'id': row['id'], 'username': row['username']}

    def change_user_password(self, user_id, current_password, new_password):
        if (not isinstance(current_password, str) or
                not isinstance(new_password, str)):
            raise StoreError('current_password and new_password must be text')
        if len(new_password) < MIN_PASSWORD_LEN:
            raise StoreError(
                'password must be at least %d characters' % MIN_PASSWORD_LEN)
        if len(new_password) > 256:
            raise StoreError('password is too long')
        with self._read() as c:
            row = c.execute(
                'SELECT id, username, password_hash FROM users WHERE id = ?',
                [int(user_id)]).fetchone()
        if not row or not verify_password(current_password,
                                          row['password_hash']):
            err = StoreError('Current password is incorrect')
            err.status = 401
            raise err
        new_hash = hash_password(new_password)
        with self._write(bump=False) as c:
            cur = c.execute(
                'UPDATE users SET password_hash = ? '
                'WHERE id = ? AND password_hash = ?',
                [new_hash, row['id'], row['password_hash']])
            if cur.rowcount == 0:
                err = StoreError('Current password is incorrect')
                err.status = 401
                raise err
            c.execute('DELETE FROM sessions WHERE user_id = ?', [row['id']])
        return {'id': row['id'], 'username': row['username'],
                'password_hash': new_hash}

    def delete_user_sessions(self, user_id):
        with self._write(bump=False) as c:
            c.execute('DELETE FROM sessions WHERE user_id = ?', [int(user_id)])

    def register_user(self, username, password, only_if_empty=False):
        if not isinstance(username, str) or not isinstance(password, str):
            raise StoreError('username and password must be text')
        uname = username.strip()
        if not _USERNAME_RE.match(uname):
            raise StoreError(
                'username must be 2-32 characters (letters, digits, _, ., -)')
        if len(password) < MIN_PASSWORD_LEN:
            raise StoreError(
                'password must be at least %d characters' % MIN_PASSWORD_LEN)
        if len(password) > 256:
            raise StoreError('password is too long')
        pw_hash = hash_password(password)
        now = time.time()
        with self._write(bump=False) as c:
            if only_if_empty and c.execute(
                    'SELECT 1 FROM users LIMIT 1').fetchone():
                err = StoreError('registration is disabled')
                err.status = 403
                raise err
            existing = c.execute(
                'SELECT 1 FROM users WHERE username = ?', [uname]).fetchone()
            if existing:
                raise StoreError('username %r is already taken' % uname)
            cur = c.execute(
                'INSERT INTO users(username, password_hash, created_at) '
                'VALUES(?, ?, ?)', [uname, pw_hash, now])
            uid = cur.lastrowid
        return {'id': uid, 'username': uname, 'created_at': now}

    def authenticate_user(self, username, password):
        if not isinstance(username, str) or not isinstance(password, str):
            raise StoreError('Invalid username or password')
        uname = username.strip()
        if not uname or not password:
            raise StoreError('Invalid username or password')
        with self._read() as c:
            row = c.execute(
                'SELECT id, username, password_hash, created_at FROM users '
                'WHERE username = ?', [uname]).fetchone()
        if not row:
            verify_password(password, _dummy_hash())
            err = StoreError('Invalid username or password')
            err.status = 401
            raise err
        if not verify_password(password, row['password_hash']):
            err = StoreError('Invalid username or password')
            err.status = 401
            raise err
        return {'id': row['id'], 'username': row['username'],
                'created_at': row['created_at'],
                'password_hash': row['password_hash']}

    def create_session(self, user_id, ttl=SESSION_TTL, expected_pw_hash=None):
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._write(bump=False) as c:
            if expected_pw_hash is not None:
                row = c.execute(
                    'SELECT password_hash FROM users WHERE id = ?',
                    [int(user_id)]).fetchone()
                if not row or not hmac.compare_digest(
                        row['password_hash'].encode('utf-8'),
                        expected_pw_hash.encode('utf-8')):
                    err = StoreError('Invalid username or password')
                    err.status = 401
                    raise err
            c.execute('DELETE FROM sessions WHERE expires_at <= ?', [now])
            c.execute(
                'INSERT INTO sessions(token_hash, user_id, created_at, '
                'expires_at) VALUES(?, ?, ?, ?)',
                [_hash_token(token), int(user_id), now, now + ttl])
        return token

    def get_session_user(self, token):
        if not token or not isinstance(token, str):
            return None
        now = time.time()
        with self._read() as c:
            row = c.execute(
                'SELECT u.id, u.username FROM sessions s '
                'JOIN users u ON u.id = s.user_id '
                'WHERE s.token_hash = ? AND s.expires_at > ?',
                [_hash_token(token), now]).fetchone()
        if not row:
            return None
        return {'id': row['id'], 'username': row['username']}

    def delete_session(self, token):
        if not token or not isinstance(token, str):
            return
        with self._write(bump=False) as c:
            c.execute('DELETE FROM sessions WHERE token_hash = ?',
                      [_hash_token(token)])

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
        uid = self.current_user_id()
        where, args = 'user_id = ? AND topic = ?', [uid, topic]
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
        uid = self.current_user_id()
        with self._read() as c:
            rows = self._thread_rows(c, 'user_id = ? AND id = ?',
                                     [uid, thread_id])
        if not rows:
            raise StoreError('no such thread: %r' % (thread_id,))
        return rows[0]

    def setting(self, key):
        uid = self.current_user_id()
        with self._read() as c:
            row = c.execute(
                'SELECT v FROM user_settings WHERE user_id = ? AND k = ?',
                [uid, key]).fetchone()
        return row[0] if row else None

    def set_settings(self, pairs):
        uid = self.current_user_id()
        with self._write() as c:
            for k, v in pairs.items():
                c.execute(
                    'INSERT OR REPLACE INTO user_settings(user_id, k, v) '
                    'VALUES(?, ?, ?)', [uid, k, v])

    def marks(self):
        """{topic: {'mark', 'at'}} for the threads the user set aside."""
        uid = self.current_user_id()
        with self._read() as c:
            return {r[0]: {'mark': r[1], 'at': r[2]} for r in c.execute(
                'SELECT topic, mark, at FROM user_marks WHERE user_id = ?',
                [uid])}

    def set_mark(self, topic, mark, keep=False):
        """mark: one of MARKS, or None to put the thread back.  With keep,
        putting it back is remembered ('keep'), for a thread that would
        otherwise be set aside again by itself."""
        uid = self.current_user_id()
        if mark is None and keep:
            mark = 'keep'
        elif mark is not None and mark not in MARKS:
            raise StoreError('mark must be one of: %s, or null to clear it'
                             % ', '.join(MARKS))
        with self._write() as c:
            if mark is None:
                c.execute(
                    'DELETE FROM user_marks WHERE user_id = ? AND topic = ?',
                    [uid, topic])
            else:
                c.execute(
                    'INSERT OR REPLACE INTO user_marks(user_id, topic, mark, '
                    'at) VALUES(?, ?, ?, ?)', [uid, topic, mark, time.time()])

    def seen(self):
        """{topic: the time of the newest mail the user has looked at}."""
        uid = self.current_user_id()
        with self._read() as c:
            return {r[0]: r[1] for r in c.execute(
                'SELECT topic, ts FROM user_seen WHERE user_id = ?', [uid])}

    def set_seen(self, topic, ts):
        """Only ever forward.  The page that asked already knows, so this
        does not count as a change others have to pick up."""
        uid = self.current_user_id()
        with self._write(bump=False) as c:
            row = c.execute(
                'SELECT ts FROM user_seen WHERE user_id = ? AND topic = ?',
                [uid, topic]).fetchone()
            if row is None or row[0] < ts:
                c.execute(
                    'INSERT OR REPLACE INTO user_seen(user_id, topic, ts) '
                    'VALUES(?, ?, ?)', [uid, topic, ts])
                return ts
            return row[0]

    def open_counts(self):
        uid = self.current_user_id()
        with self._read() as c:
            return {r[0]: r[1] for r in c.execute(
                'SELECT topic, count(*) FROM threads '
                'WHERE user_id = ? AND resolved = 0 GROUP BY topic', [uid])}

    def reviewed_topics(self):
        """Topics where comments or email drafts exist locally for this user."""
        uid = self.current_user_id()
        with self._read() as c:
            rows = c.execute(
                'SELECT DISTINCT topic FROM threads WHERE user_id = ? '
                'UNION SELECT DISTINCT topic FROM drafts WHERE user_id = ?',
                [uid, uid]).fetchall()
            return {r[0] for r in rows}

    # ---- comments

    @staticmethod
    def _insert_thread(c, uid, topic, anchor, body, author, now):
        cur = c.execute(
            'INSERT INTO threads(user_id, topic, set_id, patch, file, side, '
            'line, line_text, created_at, updated_at) '
            'VALUES(?,?,?,?,?,?,?,?,?,?)',
            [uid, topic, anchor.get('set_id') or '', anchor.get('patch') or '',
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
        uid = self.current_user_id()
        items = [(a, check_body(b, 'comment body')) for a, b in items]
        now = time.time()
        with self._write() as c:
            return [self._insert_thread(c, uid, topic, a, b, author, now)
                    for a, b in items]

    def add_comment(self, thread_id, body, author):
        uid = self.current_user_id()
        body = check_body(body)
        now = time.time()
        with self._write() as c:
            if not c.execute(
                    'SELECT 1 FROM threads WHERE user_id = ? AND id = ?',
                    [uid, thread_id]).fetchone():
                raise StoreError('no such thread: %r' % (thread_id,))
            c.execute(
                'INSERT INTO comments(thread_id, author, author_kind, model, '
                'body, created_at) VALUES(?,?,?,?,?,?)',
                [thread_id, author['name'], author['kind'], author['model'],
                 body, now])
            c.execute('UPDATE threads SET updated_at = ? '
                      'WHERE user_id = ? AND id = ?',
                      [now, uid, thread_id])
        return self.thread(thread_id)

    def set_resolved(self, thread_id, resolved, author):
        uid = self.current_user_id()
        with self._write() as c:
            cur = c.execute(
                'UPDATE threads SET resolved = ?, resolved_by = ?, '
                'updated_at = ? WHERE user_id = ? AND id = ?',
                [1 if resolved else 0, author['name'] if resolved else None,
                 time.time(), uid, thread_id])
            if cur.rowcount == 0:
                raise StoreError('no such thread: %r' % (thread_id,))
        return self.thread(thread_id)

    # ---- sent marks and drafts

    def mark_sent(self, comment_ids, n=None, msgid=None, when=None):
        """Record that these comments went out; ones already sent keep the
        mail they were first seen in."""
        uid = self.current_user_id()
        with self._write() as c:
            for cid in comment_ids:
                c.execute(
                    'UPDATE comments SET sent_at = ?, sent_n = ?, '
                    'sent_mail = ? WHERE id = ? AND sent_at IS NULL '
                    'AND thread_id IN (SELECT id FROM threads WHERE user_id = ?)',
                    [when or time.time(), n, msgid, cid, uid])

    def unmark_sent(self, comment_ids):
        uid = self.current_user_id()
        with self._write() as c:
            for cid in comment_ids:
                c.execute(
                    'UPDATE comments SET sent_at = NULL, sent_n = NULL, '
                    'sent_mail = NULL WHERE id = ? '
                    'AND thread_id IN (SELECT id FROM threads WHERE user_id = ?)',
                    [cid, uid])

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
        uid = self.current_user_id()
        marks = ','.join('?' * len(states))
        with self._read() as c:
            return self._draft_rows(
                c, 'user_id = ? AND topic = ? AND status IN (%s)' % marks,
                [uid, topic] + list(states))

    def draft(self, draft_id):
        uid = self.current_user_id()
        with self._read() as c:
            rows = self._draft_rows(c, 'user_id = ? AND id = ?',
                                    [uid, draft_id])
        if not rows:
            raise StoreError('no such draft: %r' % (draft_id,))
        return rows[0]

    def add_draft(self, topic, set_id, author, subject, reply_to, reply_n,
                  body, comment_ids):
        """Keep a draft and what it contains.  One open draft per topic: an
        older open one becomes 'replaced'."""
        uid = self.current_user_id()
        now = time.time()
        with self._write() as c:
            c.execute("UPDATE drafts SET status = 'replaced', closed_at = ? "
                      "WHERE user_id = ? AND topic = ? AND status = 'open'",
                      [now, uid, topic])
            cur = c.execute(
                'INSERT INTO drafts(user_id, topic, set_id, author, subject, '
                'reply_to, reply_n, body, created_at) '
                'VALUES(?,?,?,?,?,?,?,?,?)',
                [uid, topic, set_id, author, subject, reply_to, reply_n, body,
                 now])
            did = cur.lastrowid
            c.executemany('INSERT INTO draft_comments(draft_id, comment_id) '
                          'VALUES(?,?)', [(did, cid) for cid in comment_ids])
        return self.draft(did)

    def close_draft(self, draft_id, status):
        uid = self.current_user_id()
        if status not in ('sent', 'discarded'):
            raise StoreError('a draft is closed as sent or discarded')
        with self._write() as c:
            cur = c.execute(
                "UPDATE drafts SET status = ?, closed_at = ? "
                "WHERE user_id = ? AND id = ? "
                "AND status IN ('open', 'replaced')",
                [status, time.time(), uid, draft_id])
            if cur.rowcount == 0 and not c.execute(
                    'SELECT 1 FROM drafts WHERE user_id = ? AND id = ?',
                    [uid, draft_id]).fetchone():
                raise StoreError('no such draft: %r' % (draft_id,))
        return self.draft(draft_id)
