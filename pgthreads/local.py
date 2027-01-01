"""Patches that were submitted to pgthreads itself, not posted to the list.

Kept under <data dir>/local/<topic>/<n>/, one directory per patch set.
"""

import json
import os
import re
import time
from urllib.parse import quote, unquote

from .patch import (MAX_TEXT_BYTES, PATCH_EXT, Error, NotFound, check_hunks,
                    parse_patch)

_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._+-]{0,150}$')
_VER = re.compile(r'^v(\d+)-')
MAX_NOTE = 4000


def check_patch(filename, text):
    """Raise Error unless this is a patch pgthreads can show."""
    if not isinstance(filename, str) or not _NAME.match(filename):
        raise Error(
            'filename must be a plain file name made of letters, digits and '
            '._+- , for example v1-0001-Fix-foo.patch')
    if not filename.lower().endswith(PATCH_EXT):
        raise Error('filename must end in .patch or .diff')
    if not isinstance(text, str) or not text.strip():
        raise Error('patch must not be empty')
    if '\0' in text:
        raise Error('patch must be text')
    if len(text.encode('utf-8')) > MAX_TEXT_BYTES:
        raise Error('patch is larger than %d bytes' % MAX_TEXT_BYTES)
    parsed = parse_patch(text)
    if not any(f['hunks'] or f['binary'] or f['status'] != 'modified'
               for f in parsed['files']):
        raise Error(
            'this is not a patch: no file diff was found. Send the output of '
            'git format-patch or a unified diff.')
    problem = check_hunks(parsed)
    if problem:
        raise Error(problem)
    return parsed


class LocalPatches:
    def __init__(self, root, owner_key_fn=None):
        self.root = root
        self._owner_key_fn = owner_key_fn or (lambda: '0')

    def _base(self):
        key = str(self._owner_key_fn() or '0')
        if key == '0':
            return self.root
        return os.path.join(self.root, '_users', key)

    def _topic_dirname(self, topic):
        name = quote(topic, safe='')
        if name[:1] == '.':
            name = '%2E' + name[1:]
        return name

    def _tdir(self, topic):
        return os.path.join(self._base(), self._topic_dirname(topic))

    def topics(self):
        try:
            return {unquote(x) for x in os.listdir(self._base())
                    if x[:1] != '.' and x != '_users'}
        except OSError:
            return set()

    def sets(self, topic):
        tdir = self._tdir(topic)
        try:
            nums = sorted(int(x) for x in os.listdir(tdir) if x.isdigit())
        except OSError:
            return []
        out = []
        for n in nums:
            try:
                with open(os.path.join(tdir, str(n), 'meta.json'),
                          encoding='utf-8') as f:
                    meta = json.load(f)
            except (OSError, ValueError):
                continue        # half-written or damaged, skip it
            files = [x for x in meta.get('files', [])
                     if os.path.isfile(os.path.join(tdir, str(n), x))]
            if not files:
                continue
            vm = _VER.match(files[0])
            out.append({
                'id': 'local-%d' % n, 'depth': 0, 'files': files,
                'version': int(vm.group(1)) if vm else None,
                'mtime': meta.get('updated') or meta.get('created') or 0,
                'origin': 'local', 'author': meta.get('author', ''),
                'author_kind': meta.get('kind', 'human'),
                'model': meta.get('model'), 'note': meta.get('note', ''),
                'label': 'local #%d · %s' % (n, meta.get('author', ''))})
        return out

    def path(self, topic, set_id, name):
        m = re.match(r'^local-(\d+)$', set_id or '')
        if not m or not isinstance(name, str) or not _NAME.match(name):
            raise NotFound('no such local patch: %r' % (name,))
        p = os.path.join(self._tdir(topic), m.group(1), name)
        if not os.path.isfile(p):
            raise NotFound('no such local patch: %r' % (name,))
        return p

    def submit(self, topic, filename, text, author, note='', set_id=None):
        """Store one patch.  Returns the id of the set it is now in."""
        check_patch(filename, text)
        note = (note or '').strip()
        if len(note) > MAX_NOTE:
            raise Error('note is longer than %d characters'
                                 % MAX_NOTE)
        tdir = self._tdir(topic)
        now = time.time()
        if set_id:
            m = re.match(r'^local-(\d+)$', set_id)
            sdir = os.path.join(tdir, m.group(1)) if m else ''
            mpath = os.path.join(sdir, 'meta.json')
            if not m or not os.path.isfile(mpath):
                have = ', '.join(s['id'] for s in self.sets(topic)) or 'none'
                raise Error(
                    'set %r is not a local patch set of this topic; local '
                    'sets are: %s. Leave set out to start a new one.' % (
                        set_id, have))
            with open(mpath, encoding='utf-8') as f:
                meta = json.load(f)
            if filename in meta['files']:
                raise Error('%s already has a file named %s' % (
                    set_id, filename))
            meta['updated'] = now
        else:
            os.makedirs(tdir, exist_ok=True)
            nums = [int(x) for x in os.listdir(tdir) if x.isdigit()]
            # Avoid colliding with legacy shared local-N IDs referenced by
            # pre-isolation comments or drafts.
            legacy_tdir = os.path.join(self.root, self._topic_dirname(topic))
            if legacy_tdir != tdir and os.path.isdir(legacy_tdir):
                nums.extend(int(x) for x in os.listdir(legacy_tdir)
                            if x.isdigit())
            n = 1 + max(nums or [0])
            while True:
                sdir = os.path.join(tdir, str(n))
                try:
                    os.mkdir(sdir)
                    break
                except FileExistsError:
                    n += 1
            set_id = 'local-%d' % n
            mpath = os.path.join(sdir, 'meta.json')
            meta = {'author': author['name'], 'kind': author['kind'],
                    'model': author['model'], 'note': note, 'created': now,
                    'files': []}
        with open(os.path.join(sdir, filename), 'w', encoding='utf-8',
                  newline='') as f:
            f.write(text)
        meta['files'] = sorted(meta['files'] + [filename])
        tmp = mpath + '.tmp.%d' % os.getpid()
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(meta, f, ensure_ascii=False)
        os.replace(tmp, mpath)
        return set_id
