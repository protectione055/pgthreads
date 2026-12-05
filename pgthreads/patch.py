"""Patch parsing.  Standard library only.

Reads git format-patch files and plain unified diffs into a structure the UI
and the agents share, and compares the patch text of two versions.
"""

import re
from collections import OrderedDict
from difflib import SequenceMatcher
from email.header import decode_header, make_header

PATCH_EXT = ('.patch', '.diff')
MAX_TEXT_BYTES = 2 * 1024 * 1024
COMMIT_MSG = '/COMMIT_MSG'


class Error(Exception):
    """Something the caller got wrong; the message is shown to them."""
    status = 400


class NotFound(Error):
    status = 404


def read_text(path):
    with open(path, 'rb') as f:
        data = f.read(MAX_TEXT_BYTES + 1)
    if len(data) > MAX_TEXT_BYTES:
        raise Error('file is too large to show (over %d bytes)'
                    % MAX_TEXT_BYTES)
    if b'\0' in data[:8192]:
        raise Error('binary file')
    return data.decode('utf-8', errors='replace')


def check_hunks(parsed):
    """Return a problem with the hunks of a parsed patch, or None.

    parse_patch is forgiving so that damaged mail attachments still show.
    This is the strict check for patches that are submitted to pgthreads.
    """
    for f in parsed['files']:
        for hk in f['hunks']:
            m = _HUNK.match(hk['header'])
            want_old = int(m.group(2)) if m.group(2) is not None else 1
            want_new = int(m.group(4)) if m.group(4) is not None else 1
            old = sum(1 for l in hk['lines'] if l[0] in (' ', '-'))
            new = sum(1 for l in hk['lines'] if l[0] in (' ', '+'))
            if (old, new) != (want_old, want_new):
                return ('%s: hunk "%s" should have %d old and %d new lines '
                        'but has %d and %d; the patch is cut off or damaged'
                        % (f['path'], hk['header'][:60], want_old, want_new,
                           old, new))
    return None


def split_lines(text):
    lines = text.replace('\r\n', '\n').split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    return lines


# ---------------------------------------------------------------- patches

_HUNK = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$')
_VERSION = re.compile(r'^v(\d+)-')


def _decode(value):
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _strip_path(raw, prefix):
    p = raw.split('\t')[0].strip()
    if p == '/dev/null':
        return None
    if p.startswith(prefix):
        p = p[len(prefix):]
    return p


def _parse_head(head):
    """Split the part before the first diff into headers and message."""
    meta = {'from': '', 'date': '', 'subject': ''}
    body = head
    is_mail = bool(head) and (head[0].startswith('From ') or any(
        l.startswith('Subject:') for l in head[:8]))
    if is_mail:
        i = 1 if head[0].startswith('From ') else 0
        hdr, key = {}, None
        while i < len(head) and head[i] != '':
            l = head[i]
            if l[:1] in (' ', '\t') and key:
                hdr[key] += ' ' + l.strip()
            else:
                m = re.match(r'^([A-Za-z][A-Za-z0-9-]*):\s*(.*)$', l)
                if not m:
                    break
                key = m.group(1).lower()
                hdr[key] = m.group(2)
            i += 1
        body = head[i + 1:]
        subject = _decode(hdr.get('subject', ''))
        subject = re.sub(r'^\[PATCH[^\]]*\]\s*', '', subject)
        meta = {'from': _decode(hdr.get('from', '')),
                'date': hdr.get('date', ''), 'subject': subject}
    for i, l in enumerate(body):
        if l == '---':          # diffstat follows
            body = body[:i]
            break
    while body and body[-1].strip() == '':
        body = body[:-1]
    while body and body[0].strip() == '':
        body = body[1:]
    message = list(body)
    if meta['subject']:
        message = [meta['subject']] + ([''] + message if message else [])
    return meta, message


def _new_file():
    return {'old_path': None, 'new_path': None, 'status': 'modified',
            'binary': False, 'hunks': [], 'additions': 0, 'deletions': 0,
            'old_blob': '', 'new_blob': '', '_minus': False}


def parse_patch(text):
    """Parse a git format-patch file or a plain unified diff.

    Returns {'meta', 'message': [lines], 'files': [...]}.  Each hunk line is
    [type, old_no, new_no, text] with type one of ' ', '+', '-', '\\'.
    """
    lines = text.replace('\r\n', '\n').split('\n')
    n = len(lines)

    def starts_file(i):
        l = lines[i]
        return l.startswith('diff --git ') or (
            l.startswith('--- ') and i + 1 < n and
            lines[i + 1].startswith('+++ '))

    start = n
    for i in range(n):
        if starts_file(i):
            start = i
            break
    meta, message = _parse_head(lines[:start])

    files, cur, i = [], None, start
    while i < n:
        l = lines[i]
        if l.startswith('diff --git '):
            cur = _new_file()
            m = re.match(r'^diff --git a/(.+) b/(.+)$', l)
            if m:
                cur['old_path'], cur['new_path'] = m.group(1), m.group(2)
            files.append(cur)
            i += 1
            continue
        if l.startswith('--- ') and i + 1 < n and lines[i + 1].startswith('+++ '):
            if cur is None or cur['hunks'] or cur['_minus']:
                cur = _new_file()
                files.append(cur)
            cur['_minus'] = True
            old = _strip_path(l[4:], 'a/')
            new = _strip_path(lines[i + 1][4:], 'b/')
            if old is None:
                cur['status'] = 'added'
            if new is None:
                cur['status'] = 'deleted'
            cur['old_path'] = old
            cur['new_path'] = new
            i += 2
            continue
        if cur is not None:
            m = _HUNK.match(l)
            if m:
                i = _parse_hunk(lines, i, m, cur)
                continue
            if not cur['hunks']:
                if l.startswith('new file mode'):
                    cur['status'] = 'added'
                elif l.startswith('deleted file mode'):
                    cur['status'] = 'deleted'
                elif l.startswith('rename from '):
                    cur['old_path'] = l[len('rename from '):]
                    cur['status'] = 'renamed'
                elif l.startswith('rename to '):
                    cur['new_path'] = l[len('rename to '):]
                elif l.startswith('index '):
                    # the git blobs before and after: they say which
                    # version of the file the patch was made against
                    m = re.match(r'^index ([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})',
                                 l)
                    if m:
                        cur['old_blob'], cur['new_blob'] = [
                            '' if set(x) == {'0'} else x for x in m.groups()]
                elif l.startswith('Binary files ') or l == 'GIT binary patch':
                    cur['binary'] = True
        i += 1

    for f in files:
        del f['_minus']
        if f['status'] == 'added':
            f['old_path'] = None
        elif f['status'] == 'deleted':
            f['new_path'] = None
        f['path'] = f['new_path'] or f['old_path'] or '(unknown)'
    return {'meta': meta, 'message': message, 'files': files}


def _parse_hunk(lines, i, m, cur):
    old_no, new_no = int(m.group(1)), int(m.group(3))
    old_left = int(m.group(2)) if m.group(2) is not None else 1
    new_left = int(m.group(4)) if m.group(4) is not None else 1
    hunk = {'header': lines[i], 'section': m.group(5), 'lines': []}
    i += 1
    n = len(lines)
    while i < n and (old_left > 0 or new_left > 0):
        l = lines[i]
        c = l[:1]
        if c == '\\':
            hunk['lines'].append(['\\', None, None, l[1:].strip()])
        elif c == '+':
            hunk['lines'].append(['+', None, new_no, l[1:]])
            new_no += 1
            new_left -= 1
            cur['additions'] += 1
        elif c == '-':
            hunk['lines'].append(['-', old_no, None, l[1:]])
            old_no += 1
            old_left -= 1
            cur['deletions'] += 1
        elif c == ' ' or c == '':
            # some mailers strip the lone space of an empty context line
            hunk['lines'].append([' ', old_no, new_no, l[1:]])
            old_no += 1
            new_no += 1
            old_left -= 1
            new_left -= 1
        else:
            break               # truncated or damaged hunk
        i += 1
    if i < n and lines[i].startswith('\\'):
        hunk['lines'].append(['\\', None, None, lines[i][1:].strip()])
        i += 1
    cur['hunks'].append(hunk)
    return i


def _counts(hk):
    m = _HUNK.match(hk['header'])
    return (int(m.group(1)), int(m.group(2)) if m.group(2) is not None else 1,
            int(m.group(3)), int(m.group(4)) if m.group(4) is not None else 1)


def fits(f, lines, have):
    """Do the hunks of a patched file sit in these lines where their
    headers say?  have: 'old' when lines are the file before the patch,
    'new' when after."""
    keep = (' ', '-') if have == 'old' else (' ', '+')
    for hk in f['hunks']:
        o, oc, n, nc = _counts(hk)
        start, count = (o, oc) if have == 'old' else (n, nc)
        want = [l[3] for l in hk['lines'] if l[0] in keep]
        if count and lines[start - 1:start - 1 + len(want)] != want:
            return False
    return True


def full_file(f, lines, have):
    """The whole file with the hunks of the patch in their place.

    Returns rows [type, old_no, new_no, text, in_patch]: the lines of the
    hunks as they are (in_patch 1, each hunk led by a row of type '@' that
    carries its header) and the rest of the file around them (in_patch 0).
    """
    out, pos, old_no, new_no = [], 0, 1, 1
    for hk in f['hunks']:
        o, oc, n, nc = _counts(hk)
        start, count = (o, oc) if have == 'old' else (n, nc)
        # a hunk that takes no line from this side sits after line `start`
        first = start - 1 if count else start
        while pos < first and pos < len(lines):
            out.append([' ', old_no, new_no, lines[pos], 0])
            pos, old_no, new_no = pos + 1, old_no + 1, new_no + 1
        out.append(['@', None, None, hk['header'], 1])
        out.extend([t, a, b, s, 1] for t, a, b, s in hk['lines'])
        pos += count
        old_no = o + oc if oc else o + 1
        new_no = n + nc if nc else n + 1
    while pos < len(lines):
        out.append([' ', old_no, new_no, lines[pos], 0])
        pos, old_no, new_no = pos + 1, old_no + 1, new_no + 1
    return out


def patched(f, lines):
    """The lines of a file after a patch, given the lines before it."""
    return [r[3] for r in full_file(f, lines, 'old') if r[0] in (' ', '+')]


def message_file(message):
    """The commit message as a pseudo file, so it can take line comments."""
    return {'path': COMMIT_MSG, 'old_path': None, 'new_path': COMMIT_MSG,
            'status': 'message', 'binary': False, 'additions': 0,
            'deletions': 0,
            'hunks': [{'header': '', 'section': '', 'lines': [
                [' ', None, k + 1, s] for k, s in enumerate(message)]}]}


# ---------------------------------------------------------------- compare

def _flatten(patches):
    out = OrderedDict()
    for k, p in enumerate(patches):
        for f in p['files']:
            is_msg = f['path'] == COMMIT_MSG
            key = '%s (patch %d)' % (COMMIT_MSG, k + 1) if is_msg else f['path']
            lst = out.setdefault(key, [])
            for hk in f['hunks']:
                if not is_msg:
                    lst.append('@@ ' + hk['section'])
                for t, _o, _n, s in hk['lines']:
                    lst.append(s if is_msg else t + s)
    return out


def compare_patchsets(a, b):
    """Diff the patch text of two sets, file by file.

    This is a diff of diffs: every line keeps its own +/-/space marker from
    the patch, and the outer type says whether the line is only in A ('-'),
    only in B ('+') or in both (' ').
    """
    fa, fb = _flatten(a), _flatten(b)
    files, unchanged = [], 0
    for path in list(fa) + [p for p in fb if p not in fa]:
        la, lb = fa.get(path), fb.get(path)
        if la == lb:
            unchanged += 1
            continue
        f = {'path': path, 'old_path': path, 'new_path': path, 'binary': False,
             'hunks': [], 'additions': 0, 'deletions': 0}
        if la is None:
            f['status'] = 'only in new'
        elif lb is None:
            f['status'] = 'only in old'
        else:
            f['status'] = 'changed'
        la, lb = la or [], lb or []
        sm = SequenceMatcher(None, la, lb, autojunk=False)
        for group in sm.get_grouped_opcodes(3):
            hunk = {'header': '', 'section': '', 'lines': []}
            for tag, i1, i2, j1, j2 in group:
                if tag == 'equal':
                    for k in range(i2 - i1):
                        hunk['lines'].append([' ', i1 + k + 1, j1 + k + 1,
                                              la[i1 + k]])
                    continue
                for k in range(i1, i2):
                    hunk['lines'].append(['-', k + 1, None, la[k]])
                    f['deletions'] += 1
                for k in range(j1, j2):
                    hunk['lines'].append(['+', None, k + 1, lb[k]])
                    f['additions'] += 1
            f['hunks'].append(hunk)
        files.append(f)
    return {'files': files, 'unchanged': unchanged}
