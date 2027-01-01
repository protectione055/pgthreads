"""The operations behind both the HTTP API and the MCP tools."""

import os
import re
import threading
from urllib.parse import quote

from .commitfest import CommitFest
from .local import LocalPatches
from .mail import MailManager
from .maillist import _EMAIL, FetchError, Lists, MailSource, sender_addr
from .outlook import OutlookClient, reply_headers as _reply_headers
from .patch import (COMMIT_MSG, Error, NotFound, compare_patchsets, fits,
                    full_file, message_file, parse_patch, patched,
                    read_text, split_lines)
from .source import Source
from .store import MARKS, Store, StoreError, check_body, norm_author

# Earlier versions let you comment on a line of a mail; such threads are kept
# and still shown, under this set id.
MAIL_SET = '@files'
# A comment shorter than this is never matched against a mail by itself: two
# or three words turn up anywhere.
MIN_MATCH = 12
QUOTE_CONTEXT = 3


def _ranges(nums):
    """[1,2,3,7,8] -> '1-3, 7-8'"""
    out, start, prev = [], None, None
    for x in sorted(set(nums)):
        if start is None:
            start = prev = x
        elif x == prev + 1:
            prev = x
        else:
            out.append((start, prev))
            start = prev = x
    if start is not None:
        out.append((start, prev))
    return ', '.join('%d' % a if a == b else '%d-%d' % (a, b)
                     for a, b in out[:40]) + (' ...' if len(out) > 40 else '')


def mail_text(text):
    """Text reduced to what survives a mail client and the list archive:
    quote marks, line breaks and runs of blanks are gone."""
    lines = [re.sub(r'^[\s>]+', '', l) for l in text.split('\n')]
    s = ' '.join(' '.join(lines).split())
    return s.replace('(at)', '@').replace('(dot)', '.')


def resolve_db_path(data_dir, db_path=None):
    """Resolve the SQLite DB path, preserving legacy pgfix.db if present."""
    if db_path:
        return db_path
    db_path = os.path.join(data_dir, 'pgthreads.db')
    old = os.path.join(data_dir, 'pgfix.db')
    if os.path.isfile(old) and not os.path.isfile(db_path):
        return old          # the tool's first name
    return db_path


class App:
    """source: a Lists, or one MailSource."""

    def __init__(self, source, db_path=None, repo=None):
        if isinstance(source, MailSource):
            source = Lists([source])
        self.src = source
        self.source = Source(source.data_dir, source.fetcher, source.offline,
                             repo, now=source.now)
        db_path = resolve_db_path(source.data_dir, db_path)
        self.store = Store(db_path)
        self.outlook = OutlookClient(source.data_dir, self.store)
        self.mail = MailManager(source.data_dir, self.store)
        self.local = LocalPatches(os.path.join(source.data_dir, 'local'),
                                  owner_key_fn=self.store.owner_key)
        self.cf = CommitFest(source.data_dir, source.fetcher, source.offline,
                             now=source.now,
                             yield_check=self._mail_fetching_threads)
        for s in source.sources:
            s.cf_hook = self._cf_phase
        self._cache = {}
        self._lock = threading.Lock()

    # ---------------------------------------------------------- auth & users

    def as_user(self, user_id):
        return self.store.as_user(user_id)

    def user_count(self):
        return self.store.user_count()

    def register_user(self, username, password, only_if_empty=False):
        user = self.store.register_user(username, password,
                                        only_if_empty=only_if_empty)
        token = self.store.create_session(user['id'])
        return {'user': {'id': user['id'], 'username': user['username']},
                'token': token}

    def login_user(self, username, password):
        user = self.store.authenticate_user(username, password)
        token = self.store.create_session(
            user['id'], expected_pw_hash=user['password_hash'])
        return {'user': {'id': user['id'], 'username': user['username']},
                'token': token}

    def logout_session(self, token):
        self.store.delete_session(token)

    def logout_all_sessions(self, user_id):
        self.store.delete_user_sessions(user_id)

    def change_password(self, user_id, current_password, new_password):
        user = self.store.change_user_password(
            user_id, current_password, new_password)
        token = self.store.create_session(
            user['id'], expected_pw_hash=user['password_hash'])
        return {'user': {'id': user['id'], 'username': user['username']},
                'token': token}

    def session_user(self, token):
        return self.store.get_session_user(token)

    # ---------------------------------------------------------- the user

    def _emails(self):
        return set(filter(None, re.split(r'[\s,]+',
                                         self.store.setting('email') or '')))

    def _add_my_email(self, addr):
        em = (addr or '').strip().lower()
        if em and _EMAIL.match(em):
            emails = self._emails()
            if em not in emails:
                emails.add(em)
                self.set_me(', '.join(sorted(emails)))

    def _name_on_list(self, emails):
        """How the list shows whoever writes from these addresses."""
        for topic in self.src.topics_with(emails)[:3]:
            try:
                mails = self.src.detail(topic)['messages']
            except Error:
                continue
            for m in reversed(mails):
                if sender_addr(m['from']) in emails and \
                        not sender_addr(m['name']):
                    return m['name']
        return ''

    def me(self):
        """Who uses this install.  There is no account: only the address(es)
        they post to the list from, which tell their own mails and threads
        apart.  The name is the one the list shows for that address, never
        something typed in (an earlier version stored a "name" setting,
        which is ignored)."""
        emails = self._emails()
        name = self.store.setting('list_name') or ''
        if emails and not name:
            name = self._name_on_list(emails)
            if name:
                self.store.set_settings({'list_name': name})
        ordered = sorted(emails)
        return {'email': ', '.join(ordered), 'name': name}

    def set_me(self, email):
        if email is None:
            email = ''
        if isinstance(email, list):
            email = ', '.join(str(x) for x in email if x)
        if not isinstance(email, str):
            raise Error('email must be text')
        emails = sorted({e for e in re.split(r'[\s,;]+',
                                             email.strip().lower()) if e})
        bad = [e for e in emails if not _EMAIL.match(e)]
        if bad:
            raise Error('not a mail address: %s' % ', '.join(bad))
        if len(emails) > 5:
            raise Error('at most five addresses')
        self.store.set_settings({
            'email': ', '.join(emails),
            'list_name': self._name_on_list(set(emails)) if emails else ''})
        return self.me()

    def _who(self, author, force_kind=None):
        """The author of a comment.  The person at the keyboard needs no
        name; agents say who they are."""
        if author in (None, '') and force_kind != 'agent':
            return {'name': self.me()['name'] or 'you', 'kind': 'human',
                    'model': None}
        return norm_author(author, force_kind)

    # ------------------------------------------------------------ reading

    def rev(self):
        """Changes whenever comments or the cached mail change."""
        return '%d.%d' % (self.store.rev(), self.src.rev() + self.cf.rev())

    def _cf_topics(self):
        """{topic: {entry id}} for the threads the CommitFest index knows."""
        out = {}
        for msgid, ids in self.cf.by_msgid().items():
            topic = self.src.topic_of_msgid(msgid)
            if topic:
                out.setdefault(topic, set()).update(ids)
        return out

    def _all_committed(self, entry_ids):
        """Do the CommitFest entries that track a thread all say Committed?
        Then the thread is done, and leaves the list by itself."""
        entries = [self.cf.idx['entries'].get(str(i), {}) for i in entry_ids]
        return bool(entries) and all(
            (e.get('status') or '').strip().lower() == 'committed'
            for e in entries)

    def _mark_of(self, stored, entry_ids):
        """(mark, by itself?) of a thread: what the user said, or
        'committed' when its CommitFest entries say so and the user has not
        put it back."""
        if stored in MARKS:
            return stored, False
        if stored is None and self._all_committed(entry_ids):
            return 'committed', True
        return None, False

    def topics(self, query=None, list_name=None, pending=False, mine=False,
               include_old=False):
        """The threads of one list, or of all lists with each thread once.
        With mine, only the ones the user wrote in or reviewed."""
        counts = self.store.open_counts()
        local = self.local.topics()
        reviewed = self.store.reviewed_topics() | local
        emails = self._emails()
        indexed = self._cf_topics()
        marks = {k: v['mark'] for k, v in self.store.marks().items()}
        seen = self.store.seen()
        q = (query or '').lower().strip()
        out = []
        for t in self.src.list_topics(list_name, pending,
                                      include_old=include_old or mine):
            hay = ' '.join([t['name'], t['title'], t['subject'],
                            t.get('reporter') or ''])
            if q and q not in hay.lower():
                continue
            if t['name'] in local:
                t['has_patches'] = True
            t['open_threads'] = counts.get(t['name'], 0)
            # 'ignored' or 'committed': this thread is set aside, by the
            # user or because its CommitFest entry is Committed
            t['mark'], t['mark_auto'] = self._mark_of(
                marks.get(t['name']), indexed.get(t['name'], ()))
            t['mine'] = (bool(emails.intersection(t.pop('addrs'))) or
                         t['name'] in reviewed)
            # mail since the user last looked or wrote: from others, then,
            # as their own last mail is not after itself
            by = t.pop('by')
            since = self._new_since(by, emails, seen.get(t['name']))
            t['new'] = 0 if since is None else sum(
                1 for ts, _a in by if ts > since)
            t['cf'] = sorted(set(t['cf']) | indexed.get(t['name'], set()))
            if mine and not t['mine']:
                continue
            out.append(t)
        out.sort(key=lambda t: -t['mtime'])
        return out

    def tab_counts(self):
        """Number of threads with new mail per list tab and for the You tab."""
        counts = {}
        for name in self.src.names:
            rows = self.topics(list_name=name, pending=False, include_old=True)
            counts[name] = sum(1 for t in rows if not t['mark'] and t['new'])
        if self._emails():
            mine_rows = self.topics(pending=False, mine=True)
            counts['you'] = sum(
                1 for t in mine_rows if not t['mark'] and t['new'])
        else:
            counts['you'] = 0
        return counts

    @staticmethod
    def _new_since(by, emails, seen):
        """The time after which mail in a thread is new to the user: the
        later of the newest mail they looked at and the last one they
        wrote.  None when they did neither: then nothing is new, the
        thread is merely one they have not opened."""
        marks = [ts for ts, a in by if a in emails]
        if seen is not None:
            marks.append(seen)
        return max(marks) if marks else None

    def set_seen(self, topic, ts=None):
        """The user looked at a thread: its mail up to ts (default: all
        that is here) is no longer new.  A note on this machine."""
        last = self.src.last_ts(topic)
        if ts is None:
            ts = last
        elif isinstance(ts, bool) or not isinstance(ts, (int, float)):
            raise Error('ts must be a number: the time of the newest mail '
                        'that was shown')
        return {'topic': topic,
                'seen': self.store.set_seen(topic, min(ts, last))}

    def sets(self, topic):
        """Patch sets from the list, then the ones submitted to pgthreads."""
        return self.src.patch_sets(topic) + self.local.sets(topic)

    def topic(self, name):
        self.src.check_topic(name)
        out = self.src.detail(name)
        sets = self.sets(name)
        emails = self._emails()
        for m in out['messages']:
            m['mine'] = sender_addr(m['from']) in emails
        seen = self.store.seen().get(name)
        since = self._new_since([(m['ts'], sender_addr(m['from']))
                                 for m in out['messages']], emails, seen)
        for m in out['messages']:
            m['new'] = since is not None and m['ts'] > since
        out['seen'] = seen
        out.update(name=name, sets=sets,
                   default_set=self.src.default_set(sets),
                   cf=self.cf.lookup([m['msgid'] for m in out['messages']],
                                     out.pop('cf_ids')),
                   cf_asked=self.src.archive != 'pg.ddx.io' or
                   self.cf.asked(out['messages'][0]['msgid'], out['subject']))
        out['mark'], out['mark_auto'] = self._mark_of(
            self.store.marks().get(name, {}).get('mark'),
            [e['id'] for e in out['cf'] if e['via'] != 'mail'])
        return out

    def set_mark(self, topic, mark):
        """Set a thread aside as 'ignored' or 'committed', so that it
        leaves the list, or put it back with None.  This is a note on this
        machine; it says nothing to the list."""
        self.src.check_topic(topic)
        # putting back a thread whose entry is Committed has to be
        # remembered, or it would leave the list again right away
        self.store.set_mark(topic, mark, keep=mark is None and
                            self._all_committed(self._cf_topics().get(topic,
                                                                      ())))
        return {'topic': topic, 'mark': mark}

    def _mail_fetching_threads(self):
        return any(st.get('state') == 'syncing' and
                   st.get('phase') == 'threads'
                   for st in self.src.status().values())

    def _cf_phase(self, src, threads):
        """Queue CommitFest lookups for threads with a patch so mail sync
        finishes immediately without waiting on CommitFest requests."""
        self.cf.request_lookup(threads)

    def cf_lookup(self, topic):
        """Find the CommitFest entries of a thread by asking pg.ddx.io, at
        most once a day per thread.  Returns the entries."""
        d = self.src.detail(topic)
        if self.src.archive == 'pg.ddx.io':
            self.cf.ask(d['messages'][0]['msgid'], d['subject'],
                        d['cf_ids'], by_title=True)
        return self.topic(topic)['cf']

    def activity(self, topic):
        self.src.check_topic(topic)
        self.detect_sent(topic)
        return {'threads': self.store.threads(topic), 'rev': self.rev()}

    def _parsed(self, path):
        st = os.stat(path)
        key = (st.st_mtime_ns, st.st_size)
        with self._lock:
            hit = self._cache.get(path)
        if hit and hit[0] == key:
            return hit[1]
        parsed = parse_patch(read_text(path))
        with self._lock:
            if len(self._cache) > 300:
                self._cache.clear()
            self._cache[path] = (key, parsed)
        return parsed

    def patchset(self, topic, set_id=None):
        self.src.check_topic(topic)
        sets = self.sets(topic)
        if not sets:
            raise NotFound('%s has no patches' % topic)
        if not set_id:
            set_id = self.src.default_set(sets)
        s = next((x for x in sets if x['id'] == set_id), None)
        if s is None:
            raise NotFound('no patch set %r in %s; it has: %s' % (
                set_id, topic, ', '.join(x['id'] for x in sets)))
        patches = []
        for rel in s['files']:
            try:
                if s.get('origin') == 'local':
                    path = self.local.path(topic, s['id'], rel)
                else:
                    path = self.src.patch_file(topic, rel)
                parsed = self._parsed(path)
            except (Error, OSError) as e:
                patches.append({'name': os.path.basename(rel), 'rel': rel,
                                'meta': {'from': '', 'date': '',
                                         'subject': ''},
                                'files': [], 'error': str(e)})
                continue
            files = []
            if parsed['message']:
                files.append(message_file(parsed['message']))
            files.extend(parsed['files'])
            patches.append({'name': os.path.basename(rel), 'rel': rel,
                            'meta': parsed['meta'], 'files': files})
        return {'topic': topic, 'set': s, 'patches': patches}

    def compare(self, topic, a, b):
        pa, pb = self.patchset(topic, a), self.patchset(topic, b)
        out = compare_patchsets(pa['patches'], pb['patches'])
        out.update(topic=topic, a=pa['set']['id'], b=pb['set']['id'])
        return out

    # ------------------------------------------- the code around a patch

    @staticmethod
    def _text_lines(data, path):
        if b'\0' in data[:8192]:
            raise Error('%s is a binary file' % path)
        return split_lines(data.decode('utf-8', errors='replace'))

    def source_for(self, topic, set_id, file, patch=None):
        """A file of a patch set in full: the lines the diff shows, in
        their place among the rest of the file.

        'exact' says that the file is the very version the patch names;
        otherwise it is master's and the hunks were only found to fit.
        Without 'lines' the hunks do not fit master any more, and 'plain'
        is the file as it is there.
        """
        ps = self.patchset(topic, set_id)
        k, f = next(((k, x) for k, p in enumerate(ps['patches'])
                     for x in p['files']
                     if x['path'] == file and x['path'] != COMMIT_MSG and
                     (not patch or p['name'] == patch)), (0, None))
        if f is None:
            raise NotFound('no file %r in patch set %s' % (
                file, ps['set']['id']))
        if f['binary']:
            raise Error('%s is a binary file' % file)
        if f['old_path'] is None:       # a new file: the patch has all of it
            return {'path': file, 'ref': '', 'exact': True, 'which': 'new',
                    'lines': full_file(f, [], 'old')}
        path = f['old_path']
        # a later patch of a series was made on top of the earlier ones:
        # that version of the file is in no tree, so it is built here
        built = self._after_earlier(ps['patches'][:k], path)
        if built and fits(f, built[0], 'old'):
            return {'path': path, 'ref': built[1], 'exact': built[2],
                    'which': 'old', 'lines': full_file(f, built[0], 'old')}
        data, which, ref = self.source.for_patch(path, f['old_blob'],
                                                 f['new_blob'])
        lines = self._text_lines(data, path)
        exact = which is not None and fits(f, lines, which)
        if not exact:
            which = next((w for w in ('old', 'new') if fits(f, lines, w)),
                         None)
        out = {'path': path, 'ref': ref, 'exact': exact, 'which': which}
        if which is None:
            out['plain'] = lines
        else:
            out['lines'] = full_file(f, lines, which)
        return out

    def _after_earlier(self, earlier, path):
        """A file as the earlier patches of a series leave it: (lines, ref,
        exact), or None when they do not touch it or do not fit."""
        chain = [x for p in earlier for x in p['files']
                 if x['new_path'] == path and x['path'] != COMMIT_MSG and
                 not x['binary']]
        if not chain:
            return None
        first = chain[0]
        if first['old_path'] is None:
            lines, ref, exact = [], '', True
        else:
            data, which, ref = self.source.for_patch(
                first['old_path'], first['old_blob'], first['new_blob'])
            lines = self._text_lines(data, first['old_path'])
            exact = which is not None
            if which is None:
                which = next((w for w in ('old', 'new')
                              if fits(first, lines, w)), None)
            if which is None or not fits(first, lines, which):
                return None
            if which == 'new':      # the tree has the first one already
                chain = chain[1:]
        for x in chain:
            if not fits(x, lines, 'old'):
                return None
            lines = patched(x, lines)
        return lines, ref, exact

    def source_file(self, path, ref=None):
        """Any file of the PostgreSQL tree, at a branch, tag or commit."""
        data = self.source.at(path, ref)
        return {'path': path, 'ref': ref or 'master',
                'lines': self._text_lines(data, path)}

    def symbol(self, name, all_callers=False):
        """A function, macro or type by name: where master defines it, what
        calls it and what it calls.

        The answer comes with at most eight callers and says in
        'callers_more' when that may not be all.  all_callers reads the
        whole list at once, for an agent; the page asks for it with
        callers() after it has shown the rest.
        """
        out = self.source.symbol(name)
        if not (all_callers and out['callers_more']):
            return out
        try:
            full = self.source.callers(out['name'])
        except FetchError as e:
            return dict(out, callers_note='These are the first %d callers. '
                        'The whole list could not be read: %s'
                        % (len(out['callers']), e))
        out = dict(out, callers=full['callers'], callers_more=False)
        if full['more']:
            out['callers_note'] = ('pg.ddx.io lists at most %d callers. '
                                   'There may be more.' % len(full['callers']))
        return out

    def callers(self, name):
        """Everything that calls a name, when symbol() stopped at eight."""
        return self.source.callers(name)

    def source_text(self, path, ref=None, start=None, end=None):
        """Lines of a file with their numbers, for agents."""
        lines = self.source_file(path, ref)['lines']
        for v in (start, end):
            if v is not None and (isinstance(v, bool) or
                                  not isinstance(v, int) or v < 1):
                raise Error('start and end are line numbers, from 1')
        start = start or 1
        end = min(end or start + 399, start + 799, len(lines))
        if start > len(lines):
            raise Error('%s has only %d lines' % (path, len(lines)))
        width = len(str(end))
        return '\n'.join(
            ['# %s at %s, lines %d-%d of %d' % (
                path, ref or 'master', start, end, len(lines))] +
            ['%*d| %s' % (width, k, lines[k - 1])
             for k in range(start, end + 1)])

    # ---------------------------------------------------------- anchoring

    @staticmethod
    def _index(ps):
        idx = {}
        for p in ps['patches']:
            for f in p['files']:
                for hk in f['hunks']:
                    for t, o, n, s in hk['lines']:
                        if t in (' ', '+') and n is not None:
                            idx[(p['name'], f['path'], 'new', n)] = s
                        if t in (' ', '-') and o is not None:
                            idx[(p['name'], f['path'], 'old', o)] = s
        return idx

    @staticmethod
    def _anchor(ps, idx, c):
        """Check where a comment points and return the stored anchor."""
        set_id = ps['set']['id']
        file = c.get('file') or ''
        line = c.get('line')
        side = str(c.get('side') or 'new').lower()
        side = {'right': 'new', 'left': 'old'}.get(side, side)
        if side not in ('new', 'old'):
            raise Error("side must be 'new' or 'old'")
        if line is not None and (isinstance(line, bool) or
                                 not isinstance(line, int) or line < 1):
            raise Error('line must be a positive integer')
        if not isinstance(file, str):
            raise Error('file must be a string')
        if not file:
            if line is not None:
                raise Error('a line comment needs a file')
            return {'set_id': set_id, 'patch': '', 'file': '', 'side': 'new',
                    'line': None, 'line_text': None}
        names = [p['name'] for p in ps['patches']]
        patch = c.get('patch') or ''
        if patch and patch not in names:
            raise Error('no patch %r in set %s; it has: %s' % (
                patch, set_id, ', '.join(names)))
        cands = [p['name'] for p in ps['patches']
                 if (not patch or p['name'] == patch) and
                 any(f['path'] == file for f in p['files'])]
        if not cands:
            paths = sorted({f['path'] for p in ps['patches']
                            if not patch or p['name'] == patch
                            for f in p['files']})
            raise Error('file %r is not in %s; files are: %s' % (
                file, patch or 'patch set ' + set_id, ', '.join(paths)))
        if line is None:
            return {'set_id': set_id, 'patch': cands[0], 'file': file,
                    'side': side, 'line': None, 'line_text': None}
        hits = [p for p in cands if (p, file, side, line) in idx]
        if not hits:
            ok = _ranges(k[3] for k in idx
                         if k[0] in cands and k[1] == file and k[2] == side)
            raise Error(
                'line %d on the %s side of %s is not part of the diff; '
                'lines you can comment on there: %s' % (
                    line, side, file, ok or 'none'))
        if len(hits) > 1:
            raise Error(
                'more than one patch has line %d of %s; pass patch= one of: '
                '%s' % (line, file, ', '.join(hits)))
        return {'set_id': set_id, 'patch': hits[0], 'file': file,
                'side': side, 'line': line,
                'line_text': idx[(hits[0], file, side, line)]}

    # ------------------------------------------------------------ writing

    def post_comment(self, topic, body, author, set_id=None, patch=None,
                     file=None, side=None, line=None, force_kind=None):
        """One comment on a patch set: on a line, a file, or the whole set."""
        author = self._who(author, force_kind)
        check_body(body)
        ps = self.patchset(topic, set_id)
        anchor = self._anchor(ps, self._index(ps), {
            'patch': patch, 'file': file, 'side': side, 'line': line})
        return self.store.add_thread(topic, anchor, body, author)

    def reply(self, thread_id, body, author=None, force_kind=None):
        return self.store.add_comment(thread_id, body,
                                      self._who(author, force_kind))

    def resolve(self, thread_id, resolved, author=None, force_kind=None):
        return self.store.set_resolved(thread_id, bool(resolved),
                                       self._who(author, force_kind))

    def post_review(self, topic, set_id, author, summary='', comments=None,
                    force_kind=None):
        """A summary and any number of inline comments, all or nothing."""
        author = self._who(author, force_kind)
        ps = self.patchset(topic, set_id)
        idx = self._index(ps)
        if comments is not None and not isinstance(comments, list):
            raise Error('comments must be a list')
        if summary is not None and not isinstance(summary, str):
            raise Error('summary must be text')
        summary = (summary or '').strip()
        items, errors = [], []
        if summary:
            items.append((self._anchor(ps, idx, {}),
                          check_body(summary, 'summary')))
        for k, c in enumerate(comments or []):
            if not isinstance(c, dict):
                raise Error('comment %d must be an object' % (k + 1))
            try:
                items.append((self._anchor(ps, idx, c),
                              check_body(c.get('body'), 'comment body')))
            except (Error, StoreError) as e:
                errors.append('comment %d: %s' % (k + 1, e))
        if errors:
            raise Error('nothing was posted. ' + ' | '.join(errors))
        if not items:
            raise Error('a review needs a summary or comments')
        ids = self.store.add_threads(topic, items, author)
        return {'set': ps['set']['id'],
                'summary_thread_id': ids[0] if summary else None,
                'thread_ids': ids[1:] if summary else ids}

    def submit_patch(self, topic, filename, patch, author, note='',
                     set_id=None, force_kind=None):
        """Keep a patch for a topic in pgthreads.  It is sent nowhere."""
        self.src.check_topic(topic)
        author = self._who(author, force_kind)
        sid = self.local.submit(topic, filename, patch, author, note, set_id)
        self.store.touch()
        return {'topic': topic, 'set': sid, 'file': filename,
                'local_only': True}

    def open_ref(self, ref, list_name=None, pin=True):
        """Fetch one thread by bug number, Message-ID or archive link."""
        return {'topic': self.src.open_ref(ref, list_name, bool(pin))}

    def search_archive(self, query, list_name=None, limit=40, offset=0):
        """Search the remote archive for threads matching query."""
        return self.src.search(query, list_name, limit, offset)

    def feed(self, list_name=None, query='', patch=False, mine=False,
             offset=0, limit=40):
        """On-demand paginated thread feed backed by pg.ddx.io and enriched
        with local cache metadata (reviews, comments, patches, marks, new)."""
        query = (query or '').strip() if isinstance(query, str) else ''
        offset = max(0, int(offset or 0))
        limit = max(1, min(int(limit or 40), 100))
        emails = self._emails()
        if mine and not emails:
            # You tab requires an email to be set.
            if not list_name:
                return {'items': [], 'has_more': False, 'next_offset': 0}
        local_all = self.topics(list_name=list_name, pending=False,
                                mine=False, include_old=True)
        local_by_name = {t['name']: t for t in local_all}
        parts = []
        if query:
            parts.append(query)
        if patch:
            parts.append('filetype:patch')
        if mine and emails:
            if len(emails) == 1:
                parts.append('from:' + next(iter(emails)))
            else:
                parts.append('(' + ' OR '.join(
                    'from:' + e for e in sorted(emails)) + ')')
        remote_q = ' '.join(parts) if parts else 'after:1996-01-01'

        items = []
        seen_names = set()
        seen_bugs = set()
        has_more = False
        next_offset = offset

        # On the first page of a "mine" / You view, include locally reviewed
        # threads (comments, drafts, local patches) even if the user never
        # sent a mail to the list for them.
        if offset == 0 and mine:
            q_low = query.lower()
            for t in local_all:
                if not t['mine'] or t['mark']:
                    continue
                if patch and not t['has_patches']:
                    continue
                if q_low:
                    hay = ' '.join([t['name'], t['title'], t['subject'],
                                    t.get('reporter') or '']).lower()
                    if q_low not in hay:
                        continue
                seen_names.add(t['name'])
                if t.get('bug'):
                    seen_bugs.add(t['bug'])
                items.append(t)

        # Fetch remote page when online on pg.ddx.io (and when mine has an
        # email or mine is False).
        cf_batch = []
        if not self.src.offline and self.src.archive == 'pg.ddx.io' and (
                not mine or emails):
            res = self.src.search(remote_q, list_name=list_name,
                                  limit=limit, offset=offset)
            has_more = bool(res.get('has_more'))
            next_offset = int(res.get('next_offset', offset))
            for r in res['results']:
                topic = r.get('topic')
                root = r.get('root') or r['ref']
                local_row = local_by_name.get(topic) if topic else None
                if local_row is not None:
                    if local_row['mark']:
                        continue
                    if local_row['name'] in seen_names:
                        continue
                    seen_names.add(local_row['name'])
                    if local_row.get('bug'):
                        seen_bugs.add(local_row['bug'])
                    items.append(local_row)
                    cf_batch.append((local_row['name'], root,
                                     local_row['subject'],
                                     local_row.get('cf') or [],
                                     local_row['mtime']))
                    continue
                bm = re.match(r'^BUG #(\d+)$', r.get('title') or '')
                bug_num = int(bm.group(1)) if bm else None
                if bug_num and bug_num in seen_bugs:
                    continue
                name = 'archive:' + r['ref']
                if name in seen_names:
                    continue
                seen_names.add(name)
                if bug_num:
                    seen_bugs.add(bug_num)
                cf_ids = [e['id'] for e in self.cf.lookup(
                    [x for x in (r['ref'], root) if x])]
                items.append({
                    'name': name,
                    'remote': True,
                    'pending': True,
                    'ref': r['ref'],
                    'title': r.get('title') or '',
                    'subject': r.get('subject') or r['ref'],
                    'status': '',
                    'mtime': r.get('mtime') or 0,
                    'has_patches': bool(patch),
                    'bug': bug_num,
                    'reporter': r.get('author') or '',
                    'replies': None,
                    'last_author': r.get('author') or 'unknown',
                    'list': r.get('list') or list_name or '',
                    'cf': cf_ids,
                    'open_threads': 0,
                    'mark': None,
                    'mark_auto': False,
                    'mine': bool(mine),
                    'new': 0,
                })
                cf_batch.append((name, root, r.get('subject') or '',
                                 cf_ids, r.get('mtime') or 0))
            if cf_batch:
                self.cf.request_lookup(cf_batch)
        elif offset == 0 and not mine:
            # Offline or postgresql.org fallback
            q_low = query.lower()
            for t in local_all:
                if t['mark']:
                    continue
                if patch and not t['has_patches']:
                    continue
                if q_low:
                    hay = ' '.join([t['name'], t['title'], t['subject'],
                                    t.get('reporter') or '']).lower()
                    if q_low not in hay:
                        continue
                items.append(t)

        if mine:
            items.sort(key=lambda t: (0 if t.get('new') else 1, -t['mtime']))
        else:
            items.sort(key=lambda t: -t['mtime'])
        return {
            'items': items,
            'has_more': has_more,
            'next_offset': next_offset,
        }

    # ---------------------------------------------------- text for agents

    @staticmethod
    def _render_file(f, out):
        if f['path'] == COMMIT_MSG:
            out.append('### %s' % COMMIT_MSG)
        else:
            extra = ''
            if f['status'] == 'renamed':
                extra = ', from %s' % f['old_path']
            out.append('### %s  (%s%s, +%d -%d)' % (
                f['path'], f['status'], extra, f['additions'],
                f['deletions']))
        if f['binary']:
            out.append('(binary file, no text diff)')
        for hk in f['hunks']:
            if hk['header']:
                out.append(hk['header'])
            for t, o, n, s in hk['lines']:
                if t == '\\':
                    out.append('%13s\\ %s' % ('', s))
                    continue
                out.append('%5s %5s %s| %s' % (
                    o if o is not None else '', n if n is not None else '',
                    t, s))
        out.append('')

    def patch_text(self, topic, set_id=None, patch=None):
        ps = self.patchset(topic, set_id)
        s = ps['set']
        names = [p['name'] for p in ps['patches']]
        if patch and patch not in names:
            raise NotFound('no patch %r in set %s; it has: %s' % (
                patch, s['id'], ', '.join(names)))
        if s.get('origin') == 'local':
            origin = 'Submitted to pgthreads only, not posted to the list.'
            if s.get('note'):
                origin += ' Note: ' + s['note']
        else:
            origin = ('Posted to the list by %s on %s (mail %s of the '
                      'thread).' % (s.get('author'), s.get('date'),
                                    s.get('msg')))
        out = [
            '# Patch set %s of %s' % (s['id'], topic), origin, '',
            'Each diff line shows: old line number, new line number, marker,'
            ' text.',
            "To comment on a '+' or context line, use side=\"new\" and the "
            'new line number.',
            "To comment on a '-' line, use side=\"old\" and the old line "
            'number.',
            'Pass file= exactly as in the "###" heading.  %s is the commit '
            'message, side="new".' % COMMIT_MSG,
            '',
        ]
        for k, p in enumerate(ps['patches']):
            if patch and p['name'] != patch:
                continue
            out.append('## Patch %d/%d: %s' % (k + 1, len(names), p['name']))
            if p['meta'].get('from'):
                out.append('From: %s' % p['meta']['from'])
            if p.get('error'):
                out.append('(could not be read: %s)' % p['error'])
            out.append('')
            for f in p['files']:
                self._render_file(f, out)
        return '\n'.join(out)

    # ------------------------------------------------- mail: what was sent

    def detect_sent(self, topic):
        """Mark comments as sent when the list shows them in a mail of the
        person who drafted them.  Reads the cache only.

        A comment counts when it was part of a draft, a mail from the user's
        address arrived after that draft was made, and the text of the
        comment is in that mail.  A comment that was reworded stays unsent:
        better to show it once more than to drop one that never went out.
        Without an address nothing is marked: a name is not enough to tell
        whose mail it is.
        """
        emails = self._emails()
        drafts = self.store.drafts(topic, ('open', 'replaced')) if emails \
            else None
        if not drafts:
            return 0
        bodies = {c['id']: c['body']
                  for t in self.store.threads(topic) for c in t['comments']
                  if c['sent_at'] is None}
        if not any(cid in bodies for d in drafts for cid in d['comment_ids']):
            return 0
        mails = self.src.detail(topic)['messages']
        normed, found = {}, 0
        for d in drafts:
            mine = [m for m in mails if m['ts'] > d['created_at'] - 120 and
                    sender_addr(m['from']) in emails]
            hit = False
            for cid in d['comment_ids']:
                needle = mail_text(bodies.get(cid) or '')
                if len(needle) < MIN_MATCH:
                    continue
                for m in mine:
                    if m['n'] not in normed:
                        normed[m['n']] = mail_text(m['body'])
                    if needle in normed[m['n']]:
                        self.store.mark_sent([cid], m['n'], m['msgid'],
                                             m['ts'])
                        del bodies[cid]
                        hit = True
                        found += 1
                        break
            if hit and d['status'] == 'open':
                self.store.close_draft(d['id'], 'sent')
        return found

    # ----------------------------------------------- mail: making a draft

    @staticmethod
    def _locate(ps, t):
        """Where thread t sits in a patch set: (patch, file, hunk, line)
        indexes and the file, or None when the file is not there."""
        for pi, p in enumerate(ps['patches']):
            if t['patch'] and p['name'] != t['patch']:
                continue
            for fi, f in enumerate(p['files']):
                if f['path'] != t['file']:
                    continue
                if t['line'] is None:
                    return pi, fi, -1, -1, f
                for hi, hk in enumerate(f['hunks']):
                    for li, (ty, o, n, _s) in enumerate(hk['lines']):
                        if t['side'] == 'old':
                            ok = ty in (' ', '-') and o == t['line']
                        else:
                            ok = ty in (' ', '+') and n == t['line']
                        if ok:
                            return pi, fi, hi, li, f
                return pi, fi, 10 ** 6, 0, f
        return None

    def _email_items(self, topic, target):
        """Every comment thread of the topic, in the order a reply would
        take them up: general remarks, the target patch set from top to
        bottom, other patch sets, comments on mails."""
        cache = {}

        def ps_of(set_id):
            if set_id not in cache:
                try:
                    cache[set_id] = self.patchset(topic, set_id)
                except Error:
                    cache[set_id] = None
            return cache[set_id]

        items = []
        for t in self.store.threads(topic):
            it = {'thread': t, 'ps': None, 'loc': None}
            if t['set_id'] == MAIL_SET:
                m = re.match(r'^mail/(\d+)-', t['file'])
                n = int(m.group(1)) if m else 0
                it.update(group=3, key=('', (n, t['line'] or 0, t['id'])),
                          where='mail #%d' % n)
            elif not t['file'] and t['set_id'] in ('', target):
                it.update(group=0, key=('', (t['id'],)), where='general')
            else:
                own = t['set_id'] == target
                ps = ps_of(t['set_id'])
                loc = self._locate(ps, t) if ps and t['file'] else None
                name = 'commit message' if t['file'] == COMMIT_MSG \
                    else t['file']
                # a remark on a whole set comes before its line comments
                at = loc[:4] if loc else (
                    (-1,) if not t['file'] else (10 ** 6,))
                it.update(
                    group=1 if own else 2, ps=ps, loc=loc,
                    key=('' if own else t['set_id'], at + (t['id'],)),
                    where=(name + (':%d' % t['line'] if t['line'] else '')
                           if t['file'] else 'general'))
            items.append(it)
        items.sort(key=lambda it: (it['group'],) + it['key'])
        return items

    def _reply_target(self, topic, s):
        """The mail a review of patch set s answers."""
        d = self.src.detail(topic)
        mails = d['messages']
        n = s.get('msg') if s.get('origin') == 'list' else len(mails)
        m = mails[n - 1]
        subject = ' '.join((m['subject'] or d['subject']).split())
        subject = 'Re: ' + re.sub(r'^(?:re\s*:\s*)+', '', subject,
                                  flags=re.I)
        return {'n': n, 'name': m['name'], 'date': m['date'],
                'msgid': m['msgid'], 'url': m['url'], 'subject': subject}

    def email(self, topic, set_id=None):
        """What a reply about patch set set_id could say: the comments not
        sent yet, each with whether it is picked by default and why not."""
        ps = self.patchset(topic, set_id)
        target = ps['set']['id']
        self.detect_sent(topic)
        unsent, sent = [], []
        for it in self._email_items(topic, target):
            t = it['thread']
            for c in t['comments']:
                row = {'comment_id': c['id'], 'thread_id': t['id'],
                       'author': c['author'],
                       'author_kind': c['author_kind'], 'model': c['model'],
                       'body': c['body'], 'created_at': c['created_at'],
                       'set_id': t['set_id'], 'where': it['where'],
                       'snippet': t['line_text']}
                if c['sent_at'] is not None:
                    row.update(sent_at=c['sent_at'], sent_n=c['sent_n'])
                    sent.append(row)
                    continue
                if c['author_kind'] != 'human':
                    why = 'agent comment'
                elif t['resolved']:
                    why = 'resolved'
                elif it['group'] == 2:
                    why = 'on %s, now %s' % (t['set_id'], target)
                elif it['group'] == 3:
                    why = 'comment on a mail'
                else:
                    why = None
                row.update(checked=why is None, why=why,
                           draft_id=c['draft_id'])
                unsent.append(row)
        drafts = self.store.drafts(topic)
        return {'topic': topic, 'set': target, 'me': self.me(),
                'local': ps['set'].get('origin') == 'local',
                'reply': self._reply_target(topic, ps['set']),
                'draft': self._draft_view(drafts[-1]) if drafts else None,
                'unsent': unsent, 'sent': sent}

    class _Quoter:
        """Quotes diff lines for a reply, never the same line twice."""

        def __init__(self, ps):
            self.ps = ps
            self.file = None        # (patch, file) quoted last
            self.hunk = None
            self.upto = -1

        def lines(self, it):
            t, loc = it['thread'], it['loc']
            if not t['file']:
                return []
            if loc is None:         # the patch has no such file any more
                self.file = None
                return ['> ' + (t['line_text'] or t['file'])]
            pi, fi, hi, li, f = loc
            msg = f['path'] == COMMIT_MSG
            out = []
            if self.file != (pi, fi):
                self.file, self.hunk, self.upto = (pi, fi), None, -1
                if not msg:
                    out.append('> +++ b/%s' % f['path'] if f['new_path']
                               else '> --- a/%s' % f['path'])
            if li < 0 or hi >= len(f['hunks']):
                if hi >= len(f['hunks']) and t['line_text'] is not None:
                    out.append('> ' + t['line_text'])
                return out
            hk = f['hunks'][hi]
            if self.hunk != hi:
                self.hunk, self.upto = hi, -1
                if hk['header']:
                    out.append('> ' + hk['header'])
            first = max(li - QUOTE_CONTEXT, self.upto + 1)
            for ty, _o, _n, s in hk['lines'][first:li + 1]:
                if ty == '\\':
                    continue
                out.append(('> ' + (s if msg else ty + s)).rstrip())
            self.upto = max(self.upto, li)
            return out

    def _draft_blocks(self, items, chosen):
        """Format picked comments with diff/mail context quotes as blocks."""
        blocks, quoters, heading = [], {}, None
        for it in items:
            t = it['thread']
            said = [c['body'].strip() for c in t['comments']
                    if c['id'] in chosen]
            if not said:
                continue
            block = []
            if it['group'] == 2 and heading != ('set', t['set_id']):
                heading = ('set', t['set_id'])
                block.append('About %s:' % t['set_id'])
                block.append('')
            if it['group'] == 3:
                if heading != ('mail', it['where']):
                    heading = ('mail', it['where'])
                    block.append('About %s:' % it['where'])
                    block.append('')
                if t['line_text']:
                    block.append('> ' + t['line_text'])
            elif it['group'] in (1, 2) and t['file']:
                if it['ps'] is None:
                    quote = ['> ' + (t['line_text'] or t['file'])]
                else:
                    q = quoters.setdefault(t['set_id'],
                                           self._Quoter(it['ps']))
                    quote = q.lines(it)
                if t['file'] == COMMIT_MSG and t['line'] is None:
                    quote = ['About the commit message:']
                block.extend(quote)
            if block and block[-1] != '':
                block.append('')
            block.append('\n\n'.join(said))
            blocks.append('\n'.join(block))
        return blocks

    def _draft_text(self, items, chosen, name, target):
        """The reply as plain text.  chosen: ids of the comments to use."""
        blocks = self._draft_blocks(items, chosen)
        return 'Hi,\n\n%s\n\nThanks,\n%s' % (
            '\n\n'.join(blocks), name + '\n' if name else '')

    @staticmethod
    def _draft_view(d):
        out = {k: d[k] for k in ('id', 'topic', 'set_id', 'author',
                                 'subject', 'reply_to', 'reply_n', 'body',
                                 'status', 'created_at', 'comment_ids')}
        out['reply_url'] = ('https://www.postgresql.org/message-id/' +
                            quote(d['reply_to'], safe=''))
        return out

    def email_draft(self, topic, set_id, comment_ids):
        """Write the reply from the picked comments and remember which ones
        it holds.  Nothing is sent: the text is for the user's mail client."""
        name = self.me()['name']
        if (not isinstance(comment_ids, list) or not comment_ids or
                any(isinstance(x, bool) or not isinstance(x, int)
                    for x in comment_ids)):
            raise Error('comment_ids must be a list of comment numbers; '
                        'pick at least one comment')
        ps = self.patchset(topic, set_id)
        target = ps['set']['id']
        self.detect_sent(topic)
        items = self._email_items(topic, target)
        unsent = {c['id'] for it in items for c in it['thread']['comments']
                  if c['sent_at'] is None}
        bad = sorted(set(comment_ids) - unsent)
        if bad:
            raise Error('not an unsent comment of %s: %s' % (
                topic, ', '.join('%d' % x for x in bad)))
        reply = self._reply_target(topic, ps['set'])
        body = self._draft_text(items, set(comment_ids), name, target)
        d = self.store.add_draft(topic, target, name, reply['subject'],
                                 reply['msgid'], reply['n'], body,
                                 sorted(set(comment_ids)))
        return self._draft_view(d)

    def email_mark(self, draft_id=None, comment_ids=None, sent=True):
        """The user says what went out, or did not."""
        if draft_id is not None:
            d = self.store.draft(draft_id)
            if not sent:
                raise Error('to take a draft back, discard it')
            self.store.mark_sent(d['comment_ids'])
            return self._draft_view(self.store.close_draft(d['id'], 'sent'))
        if (not isinstance(comment_ids, list) or not comment_ids or
                any(isinstance(x, bool) or not isinstance(x, int)
                    for x in comment_ids)):
            raise Error('give draft_id, or comment_ids as a list of numbers')
        if sent:
            self.store.mark_sent(comment_ids)
        else:
            self.store.unmark_sent(comment_ids)
        return {'comment_ids': comment_ids, 'sent': bool(sent)}

    def email_discard(self, draft_id):
        return self._draft_view(self.store.close_draft(draft_id, 'discarded'))

    def email_snippet(self, topic, set_id, comment_ids):
        """Format picked patch comments as plain-text blocks for insertion
        into the bottom thread reply composer (without saving a legacy draft)."""
        if (not isinstance(comment_ids, list) or not comment_ids or
                any(isinstance(x, bool) or not isinstance(x, int)
                    for x in comment_ids)):
            raise Error('comment_ids must be a list of comment numbers; '
                        'pick at least one comment')
        ps = self.patchset(topic, set_id)
        target = ps['set']['id']
        self.detect_sent(topic)
        items = self._email_items(topic, target)
        unsent = {c['id'] for it in items for c in it['thread']['comments']
                  if c['sent_at'] is None}
        bad = sorted(set(comment_ids) - unsent)
        if bad:
            raise Error('not an unsent comment of %s: %s' % (
                topic, ', '.join('%d' % x for x in bad)))
        blocks = self._draft_blocks(items, set(comment_ids))
        reply = self._reply_target(topic, ps['set'])
        return {
            'topic': topic,
            'set': target,
            'comment_ids': sorted(set(comment_ids)),
            'reply_n': reply['n'],
            'text': '\n\n'.join(blocks),
        }

    # ----------------------------------------------- Mail providers & send

    def mail_status(self):
        return self.mail.status()

    def mail_config(self, provider, client_id=None, client_secret=None):
        return self.mail.set_config(provider, client_id=client_id,
                                    client_secret=client_secret)

    def mail_login_url(self, provider, redirect_uri):
        return self.mail.start_auth(provider, redirect_uri)

    def mail_finish(self, provider, code=None, state=None, error=None,
                    error_description=None):
        st = self.mail.finish_auth(provider, code=code, state=state,
                                   error=error,
                                   error_description=error_description)
        return {'mail': st, 'me': self.me()}

    def mail_connect_smtp(self, email_addr, app_password, name=''):
        st = self.mail.connect_gmail_smtp(email_addr, app_password,
                                          display_name=name)
        return {'mail': st, 'me': self.me()}

    def mail_logout(self):
        return self.mail.logout()

    def mail_send(self, topic, to, cc, subject, body,
                  in_reply_to=None, references=None, comment_ids=None,
                  attachments=None):
        """Send a plain-text reply via the user's active mail provider and
        mark any included patch comments as sent."""
        if topic:
            self.src.check_topic(topic)
        cids = []
        if comment_ids:
            if (not isinstance(comment_ids, list) or
                    any(isinstance(x, bool) or not isinstance(x, int)
                        for x in comment_ids)):
                raise Error('comment_ids must be a list of integers')
            cids = sorted(set(comment_ids))
        res = self.mail.send_mail(
            to_addrs=to,
            cc_addrs=cc,
            subject=subject,
            body=body,
            in_reply_to=in_reply_to,
            references=references,
            from_name=self.me().get('name') or None,
            attachments=attachments,
        )
        if cids:
            self.store.mark_sent(cids)
        res['marked_comments'] = cids
        return res

    # ----------------------------------------------- Outlook legacy aliases

    def outlook_status(self):
        return self.outlook.status()

    def outlook_config(self, client_id):
        return self.outlook.set_client_id(client_id)

    def outlook_login_url(self, redirect_uri):
        return self.outlook.start_auth(redirect_uri)

    def outlook_finish(self, code=None, state=None, error=None,
                       error_description=None):
        st = self.outlook.finish_auth(code=code, state=state, error=error,
                                      error_description=error_description)
        self._add_my_email(st.get('email'))
        return {'outlook': st, 'me': self.me()}

    def outlook_logout(self):
        return self.outlook.logout()

    def reply_headers(self, topic, mail_n=None):
        """Compute default Reply-All headers for replying to mail_n of topic."""
        self.src.check_topic(topic)
        d = self.src.detail(topic)
        mails = d['messages']
        if not mails:
            raise Error('thread has no messages')
        if mail_n is None or mail_n == '':
            idx = len(mails) - 1
        else:
            try:
                idx = int(mail_n) - 1
            except (TypeError, ValueError):
                raise Error('mail must be an integer')
            if not 0 <= idx < len(mails):
                raise Error('mail #%d not found in thread' % (idx + 1))
        m = mails[idx]
        my_addrs = set(self._emails())
        for addr in (self.mail.status().get('email'),
                     self.outlook.status().get('email')):
            addr = (addr or '').strip().lower()
            if addr:
                my_addrs.add(addr)
        hdrs = _reply_headers(m, lists=d.get('lists') or (), my_emails=my_addrs)
        hdrs.update(reply_n=m['n'], reply_name=m['name'], reply_url=m['url'])
        return hdrs

    def outlook_send(self, topic, to, cc, subject, body,
                     in_reply_to=None, references=None, comment_ids=None,
                     attachments=None):
        """Send a plain-text reply via the signed-in personal Outlook account
        and mark any included patch comments as sent."""
        if topic:
            self.src.check_topic(topic)
        cids = []
        if comment_ids:
            if (not isinstance(comment_ids, list) or
                    any(isinstance(x, bool) or not isinstance(x, int)
                        for x in comment_ids)):
                raise Error('comment_ids must be a list of integers')
            cids = sorted(set(comment_ids))
        res = self.outlook.send_mail(
            to_addrs=to,
            cc_addrs=cc,
            subject=subject,
            body=body,
            in_reply_to=in_reply_to,
            references=references,
            from_name=self.me().get('name') or None,
            attachments=attachments,
        )
        if cids:
            self.store.mark_sent(cids)
        res['marked_comments'] = cids
        return res

    def email_text(self, topic):
        """The open draft of a topic as text, for an agent to polish."""
        self.src.check_topic(topic)
        drafts = self.store.drafts(topic)
        if not drafts:
            raise NotFound(
                'there is no open mail draft for %s. The user makes one with '
                '"Generate email" on the Patches tab.' % topic)
        d = drafts[-1]
        return ('Mail draft #%d for %s, a reply to mail %s of the thread. '
                'pgthreads does not send it; the user will.\n'
                'Subject: %s\nIn-Reply-To: <%s>\n\n%s' % (
                    d['id'], topic, d['reply_n'], d['subject'],
                    d['reply_to'], d['body']))
