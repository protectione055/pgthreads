"""The PostgreSQL source around a patch: more of a file than the diff shows,
and files the patch does not touch.

Nothing has to be installed for this.  A patch names, for every file, the
git blob it was made against (the "index 1befe4f..f384cf2" line).  The file
is fetched from pg.ddx.io, by path, at master and then at the commits that
last changed it, until its blob id is the one the patch names: then it is
exactly the file the author had, and the line numbers of the patch fit.
Files are kept on disk under their blob id, which never changes its
meaning.  With `--repo` pointing at a local clone, git answers instead.

A name in the code can be looked up too: where it is defined on master,
what calls it and what it calls.  That is one request to pg.ddx.io's index
of the tree, made when somebody asks and remembered for ten minutes.  The
answer stops at eight callers; when there are that many, the whole list is
one more question, to the MCP server of pg.ddx.io.
"""

import hashlib
import json
import os
import re
import subprocess
import threading
import time
from urllib.parse import quote

from . import __version__
from .maillist import DDX_HOST, FetchError
from .patch import MAX_TEXT_BYTES, Error, NotFound

REPO = 'postgres.git'
TRIES = 6                       # commits to look at for the right version
_PATH = re.compile(r'^[A-Za-z0-9_+.-]+(?:/[A-Za-z0-9_+.-]+)*$')
_REF = re.compile(r'^[A-Za-z0-9_.-]{1,64}$')
_HASH = re.compile(r'^[0-9a-f]{7,40}$')

SYMBOL_KEEP = 600               # seconds an answer about a name is reused
MAX_SYMBOL_BYTES = 2 * 1024 * 1024
MAX_CALLEES = 80
INDEX_GIVES = 8                 # callers in the answer about a name
MAX_CALLERS = 100               # callers the MCP server lists at most
MCP_VERSION = '2025-06-18'
_SESSION = re.compile(r'^[A-Za-z0-9_.-]{1,200}\Z')
MAX_DOC = 1200
_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,79}\Z')   # $ lets "x\n" by
_KIND = re.compile(r'^[a-z_]{1,20}\Z')
# what looks like a call in C but is not one
_C_WORDS = frozenset(
    'if else for while do switch case default return sizeof goto break '
    'continue typedef struct union enum static extern const volatile inline '
    'register void char short int long float double signed unsigned bool '
    'defined _'.split())
_NOT_CODE = re.compile(r'/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\\n])*"|'
                       r"'(?:\\.|[^'\\\n])*'", re.S)
_CALL = re.compile(r'\b([A-Za-z_][A-Za-z0-9_]*)\s*\(')


def blob_id(data):
    """The git object id of a file with this content."""
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


def check_path(path):
    if (not isinstance(path, str) or not _PATH.match(path) or
            '..' in path.split('/') or len(path) > 300):
        raise Error('give a file path inside the source tree, for example '
                    'src/backend/access/gist/gist.c')
    return path


def check_ref(ref):
    ref = ref or 'master'
    if not isinstance(ref, str) or not _REF.match(ref) or ref.startswith('-'):
        raise Error('ref must be a branch such as master or REL_18_STABLE, '
                    'a tag, or a commit hash')
    return ref


def check_symbol(name):
    if not isinstance(name, str) or not _NAME.match(name) or \
            name in _C_WORDS:
        raise Error('give the name of a function, macro or type as C '
                    'writes it, for example heap_insert')
    return name


def _line(v):
    return isinstance(v, int) and not isinstance(v, bool) and v >= 1


def _where(x):
    """One symbol as the index gives it: a name and a place to open.  None
    when it is not that, so nothing odd becomes a link."""
    try:
        name, path = check_symbol(x['name']), check_path(x['file'])
    except (Error, KeyError, TypeError):
        return None
    start, end, kind = x.get('start_line'), x.get('end_line'), x.get('kind')
    if not _line(start):
        return None
    return {'name': name, 'file': path, 'start_line': start,
            'end_line': end if _line(end) and end >= start else start,
            'kind': kind if isinstance(kind, str) and _KIND.match(kind)
            else ''}


def _listed(items):
    """The callers or callees of the index, each once.  A prototype stays
    only when the index has no definition of that name."""
    rows = [w for w in (_where(x) for x in (
        items if isinstance(items, list) else [])) if w]
    defined = {w['name'] for w in rows if w['kind'] != 'prototype'}
    out, seen = [], set()
    for w in rows:
        key = (w['name'], w['file'])
        if key in seen or (w['kind'] == 'prototype' and
                           w['name'] in defined):
            continue
        seen.add(key)
        out.append(w)
    return out


def _calls(name, body, listed):
    """What a function calls, read from its own text.

    The index's list stops at eight and takes a word in a comment for a
    call, so it only says where the names found here are defined.  A name
    the index has no place for comes as a bare name, to be looked up.
    """
    if not body:
        return listed
    code = _NOT_CODE.sub(' ', body)
    names = []
    for m in _CALL.finditer(code):
        n = m.group(1)
        if n != name and n not in _C_WORDS and n not in names:
            names.append(n)
    for w in listed:            # handed on as a pointer: no "(" follows it
        if w['name'] != name and w['name'] not in names and \
                re.search(r'\b%s\b' % re.escape(w['name']), code):
            names.append(w['name'])
    out = []
    for n in names[:MAX_CALLEES]:
        out.extend([w for w in listed if w['name'] == n] or
                   [{'name': n}])
    return out


def _doc(text):
    """A comment above a definition, without its comment marks."""
    if not isinstance(text, str):
        return ''
    text = re.sub(r'^\s*/\*+|\*+/\s*$', '', text.strip())
    lines = [re.sub(r'^\s*(?:\*+|//+) ?', '', x).rstrip()
             for x in text.splitlines()]
    return '\n'.join(lines).strip()[:MAX_DOC]


class Source:
    def __init__(self, data_dir, fetcher, offline=False, repo=None,
                 now=time.time):
        self.dir = os.path.join(data_dir, 'source')
        self.fetcher = fetcher
        self.offline = offline
        self.repo = os.path.expanduser(repo) if repo else None
        if self.repo and not os.path.isdir(self.repo):
            raise Error('--repo is not a directory: %s' % repo)
        self._now = now
        self._lock = threading.Lock()
        self._refs = {}             # (path, ref) -> (blob id, when)
        self._hist = {}             # path -> (commits, when)
        self._syms = {}             # name -> (answer or None, when)
        self._callers = {}          # name -> (all its callers, when)
        self._session = None        # with pg.ddx.io's MCP server

    # ---- the cache: one file per blob

    def _blob_path(self, full_id):
        return os.path.join(self.dir, full_id[:2], full_id)

    def _keep(self, data):
        full_id = blob_id(data)
        path = self._blob_path(full_id)
        if not os.path.isfile(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = '%s.tmp.%d' % (path, os.getpid())
            with open(tmp, 'wb') as f:
                f.write(data)
            os.replace(tmp, path)
        return full_id

    def _cached(self, prefix):
        """A kept blob whose id starts with prefix, or None."""
        d = os.path.join(self.dir, prefix[:2])
        try:
            hits = [x for x in os.listdir(d) if x.startswith(prefix) and
                    len(x) == 40]
        except OSError:
            return None
        if len(hits) != 1:
            return None
        with open(os.path.join(d, hits[0]), 'rb') as f:
            return f.read()

    # ---- where files come from

    def _git(self, *args):
        try:
            out = subprocess.run(['git', '-C', self.repo] + list(args),
                                 stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        return out.stdout if out.returncode == 0 else None

    def at(self, path, ref='master'):
        """The bytes of a file at a branch, tag or commit."""
        path, ref = check_path(path), check_ref(ref)
        key = (path, ref)
        fixed = bool(re.match(r'^[0-9a-f]{40}$', ref))
        with self._lock:
            hit = self._refs.get(key)
        if hit and (fixed or self.offline or self._now() - hit[1] < 600):
            data = self._cached(hit[0])
            if data is not None:
                return data
        data = self._git('show', '%s:%s' % (ref, path)) if self.repo else None
        if data is None:
            if self.offline:
                raise Error('%s is not in the cache and pgthreads was '
                            'started with --offline' % path)
            try:
                data = self.fetcher.get(
                    '/gitweb/?p=%s;a=blob_plain;f=%s;hb=%s' % (
                        REPO, quote(path), quote(ref)),
                    MAX_TEXT_BYTES, host=DDX_HOST)
            except FetchError as e:
                if not e.transient and 'HTTP 404' in str(e):
                    raise NotFound('there is no %s at %s' % (path, ref))
                raise
        with self._lock:
            self._refs[key] = (self._keep(data), self._now())
        return data

    def history(self, path):
        """The commits that changed a file on master, newest first."""
        if self.offline:
            return []
        with self._lock:
            hit = self._hist.get(path)
        if hit and self._now() - hit[1] < 600:
            return hit[0]
        out = self._history(path)
        with self._lock:
            self._hist[path] = (out, self._now())
        return out

    def _history(self, path):
        try:
            raw = self.fetcher.get(
                '/api/v2/code/history/commits?paths=%s&range=master&limit=%d'
                % (quote(check_path(path)), TRIES + 1), host=DDX_HOST)
        except FetchError as e:
            if e.transient:
                raise
            return []           # no history to be had: master will do
        try:
            return [c['sha'] for c in json.loads(raw.decode('utf-8'))[
                'commits'] if re.match(r'^[0-9a-f]{40}$', c['sha'])]
        except (ValueError, KeyError, TypeError):
            return []

    def for_patch(self, path, old, new):
        """The file a patch was made against.

        old, new: the blob ids the patch names for before and after
        (abbreviated; new may be empty).  Returns (data, which, ref): which
        is 'old' when data is exactly the file before the patch, 'new' when
        it is the file after it (the patch is in the tree already), and None
        when neither version was found and data is merely master's.
        """
        for prefix, which in ((old, 'old'), (new, 'new')):
            if prefix and _HASH.match(prefix):
                data = self._cached(prefix)
                if data is None and self.repo:
                    data = self._git('cat-file', 'blob', prefix)
                    if data is not None:
                        self._keep(data)
                if data is not None:
                    return data, which, prefix

        def which_is(data):
            full_id = blob_id(data)
            if old and full_id.startswith(old):
                return 'old'
            if new and full_id.startswith(new):
                return 'new'
            return None

        master = self.at(path, 'master')
        if which_is(master):
            return master, which_is(master), 'master'
        if not (old or new):    # a plain diff names no version to look for
            return master, None, 'master'
        for sha in self.history(path)[:TRIES]:
            try:
                data = self.at(path, sha)
            except NotFound:
                continue
            if which_is(data):
                return data, which_is(data), sha
        return master, None, 'master'

    # ---- a name: where it is defined, what calls it, what it calls

    def symbol(self, name):
        """A function, macro or type of the tree as pg.ddx.io's index of
        master has it: file, lines, signature, callers and callees."""
        name = check_symbol(name)
        hit = self._recall(self._syms, name)
        if hit:
            out = hit[0]
        else:
            self._online(name)
            out = self._symbol(name)
            self._remember(self._syms, name, out)
        if out is None:
            raise NotFound(
                "pg.ddx.io's index of master has nothing named %s. It "
                'lacks some macros, and what a patch adds is not in it '
                'yet.' % name)
        return out

    def _symbol(self, name):
        """Ask pg.ddx.io.  None when its index has nothing of that name."""
        raw = self.fetcher.get(
            '/api/v2/code/symbol?name=%s&repo=postgres' % quote(name),
            MAX_SYMBOL_BYTES, host=DDX_HOST)
        try:
            d = json.loads(raw.decode('utf-8'))
        except ValueError:
            d = None
        unreadable = FetchError('pg.ddx.io gave an answer about %s that '
                                'pgthreads cannot read' % name)
        if not isinstance(d, dict):
            raise unreadable
        if 'file' not in d:
            # no such name: it answers with a search for similar ones
            if isinstance(d.get('results'), list):
                return None
            raise unreadable
        out = _where(d)
        if out is None:
            raise unreadable
        sig, body = d.get('signature'), d.get('body_content')
        listed = d.get('callers')
        out.update(
            ref='master',
            # the answer stops at eight: that many may not be all of them
            callers_more=isinstance(listed, list) and
            len(listed) >= INDEX_GIVES,
            signature=' '.join(sig.split())[:600] if isinstance(sig, str)
            else '',
            doc=_doc(d.get('doc_comment')),
            callers=_listed(listed),
            callees=_calls(out['name'], body if isinstance(body, str) else '',
                           _listed(d.get('callees'))))
        return out

    def _online(self, name):
        if self.offline:
            raise Error('looking up %s needs pg.ddx.io, and pgthreads '
                        'was started with --offline' % name)

    def _recall(self, kept, name):
        with self._lock:
            hit = kept.get(name)
        return hit if hit and self._now() - hit[1] < SYMBOL_KEEP else None

    def _remember(self, kept, name, out):
        now = self._now()
        with self._lock:
            for old in [k for k, v in kept.items()
                        if now - v[1] >= SYMBOL_KEEP]:
                del kept[old]
            kept[name] = (out, now)

    # ---- all the callers: the MCP server of pg.ddx.io has them

    def callers(self, name):
        """Everything the index has as a caller of a name, where the
        answer of symbol() stops at eight.  This list stops at a hundred
        and does not say how many there are: 'more' is set when it is
        that long."""
        name = check_symbol(name)
        hit = self._recall(self._callers, name)
        if hit:
            return hit[0]
        self._online(name)
        d = self._ask('get_callers', {'qualified_name': name,
                                      'repository': 'postgres',
                                      'limit': MAX_CALLERS})
        if not isinstance(d, dict) or not isinstance(d.get('callers'), list):
            raise FetchError('pg.ddx.io gave a list of callers of %s that '
                             'pgthreads cannot read' % name)
        out = {'name': name, 'callers': _listed(d['callers']),
               'more': len(d['callers']) >= MAX_CALLERS}
        self._remember(self._callers, name, out)
        return out

    def _ask(self, tool, args):
        """Call a tool of pg.ddx.io's MCP server; it only reads.  A session
        is opened on the first call and again when the server dropped it."""
        for first in (True, False):
            with self._lock:
                session = self._session
            if session is None:
                _, told = self.fetcher.post('/mcp', {
                    'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                    'params': {'protocolVersion': MCP_VERSION,
                               'capabilities': {},
                               'clientInfo': {'name': 'pgthreads',
                                              'version': __version__}}},
                    host=DDX_HOST)
                session = told.get('Mcp-Session-Id')
                if not isinstance(session, str) or \
                        not _SESSION.match(session):
                    raise FetchError('pg.ddx.io did not open an MCP session')
                with self._lock:
                    self._session = session
            try:
                raw, _ = self.fetcher.post('/mcp', {
                    'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                    'params': {'name': tool, 'arguments': args}},
                    {'Mcp-Session-Id': session}, MAX_SYMBOL_BYTES, DDX_HOST)
                break
            except FetchError as e:
                # HTTP 404 is how it says that the session ran out
                if e.transient or 'HTTP 404' not in str(e):
                    raise
                with self._lock:
                    if self._session == session:
                        self._session = None
                if not first:
                    raise
        try:
            result = json.loads(raw.decode('utf-8'))['result']
            if result.get('isError'):
                raise ValueError(tool)
            return json.loads(result['content'][0]['text'])
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            raise FetchError('pg.ddx.io gave an answer to %s that pgthreads '
                             'cannot read' % tool)
