"""MCP tools and a small JSON-RPC handler shared by stdio and HTTP."""

import json
import logging
import sys
import time

from . import __version__, sandbox
from .patch import Error
from .store import StoreError

_LOG = logging.getLogger('pgthreads.tools')

PROTOCOLS = ('2025-06-18', '2025-03-26', '2024-11-05')

_AUTHOR = {'type': 'string',
           'description': 'Who is posting, for example "claude (alice)". '
                          'Shown next to the comment.'}
_MODEL = {'type': 'string',
          'description': 'Model name of the agent, optional.'}
_TOPIC = {'type': 'string',
          'description': 'Topic name from list_topics, for example '
                         '"bug-19780". A bug number alone also works.'}
_SET = {'type': 'string',
        'description': 'Patch set id such as "v2" or "local-1". Leave out '
                       'for the newest one.'}
_COMMENT = {
    'type': 'object',
    'properties': {
        'file': {'type': 'string',
                 'description': 'Path as shown in get_patch, or '
                                '"/COMMIT_MSG".'},
        'line': {'type': 'integer',
                 'description': 'Line number on the chosen side. Leave out '
                                'to comment on the whole file.'},
        'side': {'type': 'string', 'enum': ['new', 'old'],
                 'description': '"new" for added and context lines '
                                '(default), "old" for removed lines.'},
        'patch': {'type': 'string',
                  'description': 'Patch file name. Only needed when two '
                                 'patches in the set touch the same line.'},
        'body': {'type': 'string', 'description': 'Markdown.'},
    },
    'required': ['file', 'body'],
}


def _tool(name, description, props, required=()):
    return {'name': name, 'description': description,
            'inputSchema': {'type': 'object', 'properties': props,
                            'required': list(required)}}


TOOLS = [
    _tool('list_topics',
          'List the mail threads that are in the cache, newest activity '
          'first: bug reports from pgsql-bugs and discussions from '
          'pgsql-hackers.',
          {'query': {'type': 'string',
                     'description': 'Substring of the bug number, subject '
                                    'or reporter.'},
           'list': {'type': 'string',
                    'description': 'Only this list, for example '
                                   '"pgsql-hackers". Leave out for all.'},
           'only': {'type': 'string',
                    'enum': ['unanswered', 'has_patches', 'mine', 'new',
                             'mine_new', 'set_aside'],
                    'description': 'Keep only threads nobody replied to, '
                                   'threads with a patch, threads the user '
                                   'wrote in, threads with mail that is new '
                                   'to the user (it came after they last '
                                   'opened the thread or wrote in it), '
                                   'threads the user wrote in that have '
                                   'such new mail, or the ones the user set '
                                   'aside as ignored or committed (those '
                                   'are left out otherwise).'},
           'limit': {'type': 'integer', 'description': 'Default 50.'}}),
    _tool('get_topic',
          'Read one thread: every mail, the patch sets posted in it, its '
          'CommitFest entry when it has one, and the comments people and '
          'agents left in pgthreads.',
          {'topic': _TOPIC,
           'from_mail': {'type': 'integer',
                         'description': 'Start the thread text at this '
                                        'mail. Use it when the text was '
                                        'cut.'}},
          ['topic']),
    _tool('get_patch',
          'Read a patch set as annotated text. Every line carries the line '
          'numbers you need for post_review.',
          {'topic': _TOPIC, 'set': _SET,
           'patch': {'type': 'string',
                     'description': 'Only this patch file of the set.'}},
          ['topic']),
    _tool('open_thread',
          'Fetch one thread from the mailing list archive that is not in '
          'list_topics, for example an old bug. Returns its topic name. '
          'Reads the archive once; posts nothing.',
          {'ref': {'type': 'string',
                   'description': 'A bug number such as "19780", a '
                                  'Message-ID, or a link to a mail on '
                                  'www.postgresql.org.'}},
          ['ref']),
    _tool('post_review',
          'Review a patch set: a summary and any number of inline comments, '
          'all at once. If one comment points at a line that is not in the '
          'diff, nothing is posted and the error says which lines are '
          'valid. Comments stay in pgthreads; the user decides which ones '
          'go into a mail to the list.',
          {'topic': _TOPIC, 'set': _SET, 'author': _AUTHOR, 'model': _MODEL,
           'summary': {'type': 'string',
                       'description': 'Your overall view, Markdown. Shown '
                                      'above the patch.'},
           'comments': {'type': 'array', 'items': _COMMENT}},
          ['topic', 'author']),
    _tool('reply', 'Reply in an existing comment thread (thread_id from '
                   'get_topic).',
          {'thread_id': {'type': 'integer'}, 'author': _AUTHOR,
           'model': _MODEL, 'body': {'type': 'string'}},
          ['thread_id', 'author', 'body']),
    _tool('submit_patch',
          'Submit a patch for a bug so that people and agents can review it '
          'in pgthreads. It is stored on this machine only and shown as a '
          'local patch set; nothing is sent to the mailing list. Returns '
          'the id of the patch set.',
          {'topic': _TOPIC, 'author': _AUTHOR, 'model': _MODEL,
           'filename': {'type': 'string',
                        'description': 'For example '
                                       '"v1-0001-Fix-foo.patch". Must end in '
                                       '.patch or .diff.'},
           'patch': {'type': 'string',
                     'description': 'Full text of the patch: git '
                                    'format-patch output or a unified diff.'},
           'note': {'type': 'string',
                    'description': 'What the patch does and how it was '
                                   'tested. Shown above the patch.'},
           'set': {'type': 'string',
                   'description': 'An existing local set such as "local-1" '
                                  'to add one more patch of a series to it. '
                                  'Leave out to start a new set.'}},
          ['topic', 'author', 'filename', 'patch']),
    _tool('get_source',
          'Read a file of the PostgreSQL source tree with line numbers, to '
          'see more than a patch shows: the rest of a function, a caller, a '
          'header. At most 800 lines a call.',
          {'path': {'type': 'string',
                    'description': 'For example '
                                   'src/backend/utils/adt/tsgistidx.c'},
           'ref': {'type': 'string',
                   'description': 'A branch such as REL_18_STABLE, a tag or '
                                  'a commit. Default master.'},
           'start': {'type': 'integer', 'description': 'First line, from 1.'},
           'end': {'type': 'integer',
                   'description': 'Last line. Default 400 lines.'}},
          ['path']),
    _tool('get_symbol',
          'Look up a function, macro or type of the PostgreSQL tree by '
          'name: the file and lines where master defines it, its signature, '
          'what calls it and what it calls. Read the code itself with '
          'get_source. The callers come from the index of pg.ddx.io, up '
          'to a hundred, and a comment that names the function counts as '
          'a caller. A callee without a file is one more name to look up.',
          {'name': {'type': 'string',
                    'description': 'As C writes it, for example '
                                   'heap_insert.'}},
          ['name']),
    _tool('get_email_draft',
          'Read the reply the user drafted in pgthreads from the comments '
          'they picked, for example to polish its wording. Read only: '
          'pgthreads never sends mail, and this does not change which '
          'comments count as sent.',
          {'topic': _TOPIC}, ['topic']),
]
TOOLS += sandbox.TOOLS          # sandbox_create, _status, _exec, _destroy


def _author(args):
    return {'name': args.get('author'), 'kind': 'agent',
            'model': args.get('model')}


def call_tool(app, name, a):
    """Run one tool.  Returns text, or an object to be sent as JSON."""
    if isinstance(a.get('topic'), str):
        a = dict(a, topic=app.src.resolve(a['topic']))
    if name in sandbox.TOOL_NAMES:
        return sandbox.call_tool(app, name, a)
    if name == 'list_topics':
        limit = a.get('limit') or 50
        rows = app.topics(a.get('query'), a.get('list'))
        only = a.get('only')
        # what the user set aside is not in their list, so not in this one
        rows = [t for t in rows if bool(t['mark']) == (only == 'set_aside')]
        if only == 'unanswered':
            rows = [t for t in rows if t['replies'] == 0]
        elif only == 'has_patches':
            rows = [t for t in rows if t['has_patches']]
        elif only == 'mine':
            rows = [t for t in rows if t['mine']]
        elif only == 'new':
            rows = [t for t in rows if t['new']]
        elif only == 'mine_new':
            rows = [t for t in rows if t['mine'] and t['new']]
        elif only not in (None, '', 'set_aside'):
            raise Error('only must be one of: unanswered, has_patches, '
                        'mine, new, mine_new, set_aside')
        keys = ('name', 'list', 'subject', 'reporter', 'replies',
                'has_patches', 'open_threads')

        def row(t):
            r = {k: t[k] for k in keys}
            r['last_activity'] = time.strftime('%Y-%m-%d %H:%M UTC',
                                               time.gmtime(t['mtime']))
            if t['cf']:
                r['commitfest'] = t['cf']
            if t['mark']:
                r['set_aside_as'] = t['mark']
            if t['new']:
                r['new_mail'] = t['new']
            return r

        out = {'total': len(rows), 'topics': [row(t) for t in rows[:limit]]}
        sts = app.src.status()
        busy = {name: {k: st[k] for k in ('state', 'done', 'total', 'error')}
                for name, st in sts.items()
                if st['error'] or st['state'] != 'idle'}
        if busy:
            out['sync'] = busy
        empty = [name for name, st in sts.items()
                 if not st['threads'] and st['state'] == 'idle' and
                 a.get('list') in (None, '', name)]
        waiting = len(app.src.list_topics(a.get('list'), pending=True)) - \
            len(app.src.list_topics(a.get('list')))
        if waiting:
            out['not_read_yet'] = (
                '%d more threads are known but not read yet. Sync is reading '
                'them, or call open_thread with a link to one.' % waiting)
        if empty:
            out['hint'] = ('Nothing is cached for %s. Open the pgthreads '
                           'page and click Sync there, or call open_thread '
                           'for one thread.' % ', '.join(empty))
        return out
    if name == 'get_topic':
        t = app.topic(a['topic'])
        act = app.activity(a['topic'])
        return {
            'name': t['name'], 'subject': t['subject'],
            'reporter': t['reporter'], 'archive': t['url'],
            'lists': t['lists'], 'mails': len(t['messages']),
            'commitfest': [{k: e[k] for k in ('id', 'name', 'status', 'url')
                            if e[k]} for e in t['cf']],
            'patch_sets': [{k: s[k] for k in ('id', 'label', 'origin',
                                              'files', 'note') if s.get(k)}
                           for s in t['sets']],
            'default_set': t['default_set'],
            'comment_threads': [{
                'thread_id': x['id'], 'set': x['set_id'], 'file': x['file'],
                'line': x['line'], 'resolved': x['resolved'],
                'comments': [{'author': c['author'],
                              'kind': c['author_kind'], 'body': c['body'],
                              'sent_to_list': c['sent_at'] is not None}
                             for c in x['comments']]}
                for x in act['threads']],
            'thread': app.src.thread_text(a['topic'], a.get('from_mail', 1)),
        }
    if name == 'get_patch':
        return app.patch_text(a['topic'], a.get('set'), a.get('patch'))
    if name == 'open_thread':
        return app.open_ref(a.get('ref'))
    if name == 'post_review':
        return app.post_review(a['topic'], a.get('set'), _author(a),
                               a.get('summary') or '', a.get('comments'),
                               force_kind='agent')
    if name == 'reply':
        t = app.reply(a['thread_id'], a.get('body'), _author(a),
                      force_kind='agent')
        return {'thread_id': t['id'], 'comments': len(t['comments'])}
    if name == 'submit_patch':
        return app.submit_patch(a['topic'], a.get('filename'), a.get('patch'),
                                _author(a), a.get('note') or '', a.get('set'),
                                force_kind='agent')
    if name == 'get_source':
        return app.source_text(a.get('path'), a.get('ref'), a.get('start'),
                               a.get('end'))
    if name == 'get_symbol':
        return app.symbol(a.get('name'), all_callers=True)
    if name == 'get_email_draft':
        return app.email_text(a['topic'])
    raise KeyError(name)


def _error(req_id, code, message):
    return {'jsonrpc': '2.0', 'id': req_id,
            'error': {'code': code, 'message': message}}


def handle(app, msg):
    """Handle one JSON-RPC message.  Returns a response, or None."""
    if not isinstance(msg, dict) or msg.get('jsonrpc') != '2.0':
        return _error(None, -32600, 'invalid request')
    method, req_id = msg.get('method'), msg.get('id')
    if 'id' not in msg:
        return None             # notification
    params = msg.get('params') or {}
    if method == 'initialize':
        want = params.get('protocolVersion')
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {
            'protocolVersion': want if want in PROTOCOLS else PROTOCOLS[0],
            'capabilities': {'tools': {}},
            'serverInfo': {'name': 'pgthreads', 'version': __version__},
            'instructions':
                'pgthreads shows the threads of the pgsql-bugs and '
                'pgsql-hackers mailing lists with their patches and keeps '
                'review comments on this machine. To review: get_topic, get_patch, then post_review '
                'once with a summary and all your inline comments. To '
                'propose a fix: submit_patch. To try a patch: '
                'sandbox_create, sandbox_status, then sandbox_exec runs '
                'psql or the tests in a container where it is applied and '
                'built. Nothing you post here is sent '
                'to the mailing list; the user picks what goes into a mail.',
        }}
    if method == 'ping':
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {}}
    if method == 'tools/list':
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': TOOLS}}
    if method == 'tools/call':
        name = params.get('name')
        args = params.get('arguments') or {}
        if name not in {t['name'] for t in TOOLS}:
            return _error(req_id, -32602, 'unknown tool: %r' % (name,))
        try:
            out = call_tool(app, name, args)
            text = out if isinstance(out, str) else json.dumps(
                out, ensure_ascii=False, indent=1)
            is_error = False
        except KeyError as e:
            text, is_error = 'missing argument: %s' % e, True
        except (Error, StoreError) as e:
            text, is_error = str(e), True
        except Exception:      # keep the server alive
            _LOG.exception('Unhandled MCP tool error in %s', name)
            text, is_error = 'internal server error', True
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {
            'content': [{'type': 'text', 'text': text}],
            'isError': is_error}}
    return _error(req_id, -32601, 'method not found: %r' % (method,))


def serve_stdio(app, stdin=None, stdout=None):
    """MCP over stdio: one JSON message per line."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = _error(None, -32700, 'parse error')
        else:
            if isinstance(msg, list):
                resp = [r for r in (handle(app, m) for m in msg) if r]
                resp = resp or None
            else:
                resp = handle(app, msg)
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + '\n')
            stdout.flush()
