"""The source around a patch: the right version of a file, found by its git
blob id, and the whole file with the hunks in place.

Run with: python3 -m unittest discover -s tests
"""

import difflib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import MailBase                                # noqa: E402
from pgthreads import __version__, tools                    # noqa: E402
from pgthreads.maillist import USER_AGENT, Fetcher, FetchError  # noqa: E402
from pgthreads.patch import (COMMIT_MSG, Error, NotFound,   # noqa: E402
                             fits, full_file, parse_patch, patched)
from pgthreads.server import Server                         # noqa: E402
from pgthreads.source import Source, blob_id, check_path    # noqa: E402

DDX = 'https://pg.ddx.io'
PATH = 'src/backend/x.c'
BUG = 'bug-19999'

OLD = ['line %d' % k for k in range(1, 41)]
NEW = list(OLD)
NEW[4] = 'line 5, changed'                  # a change near the top
NEW[20:20] = ['added a', 'added b']         # two lines after line 20
del NEW[36]                                 # old line 35 goes
OTHER = OLD[:10] + ['something else'] + OLD[10:]    # neither version


def text(lines):
    return ('\n'.join(lines) + '\n').encode()


def make_patch(old, new, context=2, path=PATH):
    body = list(difflib.unified_diff(old, new, 'a/' + path, 'b/' + path,
                                     n=context, lineterm=''))
    return '\n'.join(['diff --git a/%s b/%s' % (path, path),
                      'index %s..%s 100644' % (blob_id(text(old))[:11],
                                               blob_id(text(new))[:11])] +
                     body) + '\n'


PATCH = make_patch(OLD, NEW)


def at(ref, path=PATH):
    return '%s/gitweb/?p=postgres.git;a=blob_plain;f=%s;hb=%s' % (DDX, path,
                                                                 ref)


HISTORY = ('%s/api/v2/code/history/commits?paths=%s&range=master&limit=7'
           % (DDX, PATH))
SHAS = ['%040x' % k for k in (1, 2, 3)]


class BlobTest(unittest.TestCase):
    def test_blob_id_is_the_one_git_gives(self):
        self.assertEqual(blob_id(b'hello\n'),
                         'ce013625030ba8dba906f756967f9e9ca394464a')
        self.assertEqual(blob_id(b''),
                         'e69de29bb2d1d6434b8b29ae775ad8c2e48c5391')

    def test_a_patch_names_the_blobs(self):
        f = parse_patch(PATCH)['files'][0]
        self.assertEqual((f['old_blob'], f['new_blob']),
                         (blob_id(text(OLD))[:11], blob_id(text(NEW))[:11]))
        new = parse_patch('diff --git a/n.c b/n.c\nnew file mode 100644\n'
                          'index 0000000..3333333\n--- /dev/null\n+++ b/n.c\n'
                          '@@ -0,0 +1,2 @@\n+a\n+b\n')['files'][0]
        self.assertEqual((new['old_blob'], new['new_blob']), ('', '3333333'))
        plain = parse_patch('--- a/x.c\n+++ b/x.c\n@@ -1 +1 @@\n-a\n+b\n')
        self.assertEqual(plain['files'][0]['old_blob'], '')

    def test_paths_stay_inside_the_tree(self):
        for good in ('src/backend/x.c', 'README', 'doc/src/sgml/ref/a+b.sgml'):
            self.assertEqual(check_path(good), good)
        for bad in ('../etc/passwd', '/etc/passwd', 'src/../../x', 'a;b',
                    'a b', 'src//x.c', 'src/x.c?h=1', '', None, 'x' * 400,
                    'src/x.c;hb=evil'):
            with self.assertRaises(Error):
                check_path(bad)


class WholeFileTest(unittest.TestCase):
    def check(self, old, new, context):
        f = parse_patch(make_patch(old, new, context))['files'][0]
        from_old = full_file(f, old, 'old')
        self.assertEqual(from_old, full_file(f, new, 'new'))
        rows = [r for r in from_old if r[0] != '@']
        # every line of both versions, in order, under its own number
        self.assertEqual([(r[1], r[3]) for r in rows if r[0] in ' -'],
                         list(enumerate(old, 1)))
        self.assertEqual([(r[2], r[3]) for r in rows if r[0] in ' +'],
                         list(enumerate(new, 1)))
        # the rows of the patch are told from the rest
        in_patch = [r[:4] for r in from_old if r[4] and r[0] != '@']
        self.assertEqual(in_patch, [l for hk in f['hunks']
                                    for l in hk['lines']])
        self.assertEqual([r[3] for r in from_old if r[0] == '@'],
                         [hk['header'] for hk in f['hunks']])
        self.assertTrue(all(r[0] == ' ' for r in from_old if not r[4]))
        return f

    def test_hunks_in_their_place(self):
        f = self.check(OLD, NEW, 2)
        self.assertEqual(len(f['hunks']), 3)
        self.check(OLD, NEW, 0)         # hunks that only add, or only remove
        self.check(OLD, ['first'] + OLD, 0)
        self.check(OLD, OLD[1:], 0)
        self.check(OLD, OLD + ['last'], 3)
        self.check(['only'], ['only', 'more'], 0)

    def test_patched(self):
        for context in (0, 1, 3):
            f = parse_patch(make_patch(OLD, NEW, context))['files'][0]
            self.assertEqual(patched(f, OLD), NEW)
        f = parse_patch(make_patch([], ['a', 'b']))['files'][0]
        self.assertEqual(patched(f, []), ['a', 'b'])

    def test_fits(self):
        f = parse_patch(PATCH)['files'][0]
        self.assertTrue(fits(f, OLD, 'old'))
        self.assertTrue(fits(f, NEW, 'new'))
        self.assertFalse(fits(f, NEW, 'old'))
        self.assertFalse(fits(f, OLD, 'new'))
        self.assertFalse(fits(f, OTHER, 'old'))
        self.assertFalse(fits(f, OLD[:15], 'old'))


class Fake:
    """Serves pages by full URL and counts the requests."""

    def __init__(self):
        self.pages, self.calls, self.down = {}, [], False

    def get(self, path, limit=None, host=None):
        url = 'https://%s%s' % (host, path)
        self.calls.append(url)
        if self.down:
            raise FetchError('could not reach pg.ddx.io: no route', True)
        if url not in self.pages:
            raise FetchError('pg.ddx.io answered HTTP 404 for ' + path)
        data = self.pages[url]
        return data if isinstance(data, bytes) else data.encode()


class FindTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fetch = Fake()
        self.src = Source(self.tmp.name, self.fetch)
        self.old, self.new = blob_id(text(OLD))[:11], blob_id(text(NEW))[:11]
        self.fetch.pages[HISTORY] = json.dumps({'commits': [
            {'sha': s, 'subject': 'x'} for s in SHAS]})

    def tearDown(self):
        self.tmp.cleanup()

    def find(self):
        return self.src.for_patch(PATH, self.old, self.new)

    def test_master_is_still_what_the_patch_was_made_on(self):
        self.fetch.pages[at('master')] = text(OLD)
        self.assertEqual(self.find(), (text(OLD), 'old', 'master'))
        self.assertEqual(self.fetch.calls, [at('master')])

    def test_the_patch_is_in_master_already(self):
        self.fetch.pages[at('master')] = text(NEW)
        self.assertEqual(self.find(), (text(NEW), 'new', 'master'))
        self.assertEqual(len(self.fetch.calls), 1)

    def test_master_moved_on_and_an_older_commit_has_it(self):
        self.fetch.pages[at('master')] = text(OTHER)
        self.fetch.pages[at(SHAS[0])] = text(OTHER)
        self.fetch.pages[at(SHAS[1])] = text(OLD)
        self.assertEqual(self.find(), (text(OLD), 'old', SHAS[1]))
        self.assertEqual(self.fetch.calls, [at('master'), HISTORY,
                                            at(SHAS[0]), at(SHAS[1])])
        # kept under its blob id: the second time nothing is asked for
        self.fetch.calls[:] = []
        again = Source(self.tmp.name, self.fetch)
        self.assertEqual(again.for_patch(PATH, self.old, self.new)[:2],
                         (text(OLD), 'old'))
        self.assertEqual(self.fetch.calls, [])
        # also when the network is not there at all
        off = Source(self.tmp.name, self.fetch, offline=True)
        self.assertEqual(off.for_patch(PATH, self.old, self.new)[1], 'old')
        with self.assertRaises(Error):
            off.at('src/never/seen.c')
        self.assertEqual(self.fetch.calls, [])

    def test_no_version_has_the_blob(self):
        self.fetch.pages[at('master')] = text(OTHER)
        many = ['%040x' % k for k in range(10, 30)]
        self.fetch.pages[HISTORY] = json.dumps({'commits': [
            {'sha': s} for s in many]})
        for s in many:
            self.fetch.pages[at(s)] = text(OTHER + [s])
        self.assertEqual(self.find(), (text(OTHER), None, 'master'))
        # it does not walk the whole history for it
        self.assertEqual(len(self.fetch.calls), 2 + 6)

    def test_what_can_go_wrong(self):
        with self.assertRaises(NotFound):
            self.src.at('src/no/such.c')
        for bad in ('../x', 'a;rm', ''):
            with self.assertRaises(Error):
                self.src.at(bad)
        for bad in ('master;a=evil', '-x', '--output=/tmp/x', 'a b', 'x' * 65):
            with self.assertRaises(Error):
                self.src.at(PATH, bad)
        self.assertEqual(len(self.fetch.calls), 1)
        self.fetch.down = True
        with self.assertRaises(FetchError):
            self.find()
        # the history answering nonsense only means no older version
        self.fetch.down = False
        self.fetch.pages[at('master')] = text(OTHER)
        self.fetch.pages[HISTORY] = '<html>'
        self.src._refs.clear()
        self.assertEqual(self.find()[1:], (None, 'master'))

    def test_the_history_is_asked_for_once(self):
        self.fetch.pages[at('master')] = text(OTHER)
        self.find()
        self.find()
        self.assertEqual(self.fetch.calls.count(HISTORY), 1)

    @unittest.skipUnless(shutil.which('git'), 'needs git')
    def test_a_local_clone_answers_instead(self):
        repo = os.path.join(self.tmp.name, 'repo')
        os.makedirs(os.path.join(repo, os.path.dirname(PATH)))
        with open(os.path.join(repo, PATH), 'wb') as f:
            f.write(text(OLD))
        env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t',
                   GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t')
        for cmd in (['init', '-q'], ['add', '.'], ['commit', '-qm', 'x']):
            subprocess.run(['git', '-C', repo] + cmd, check=True, env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        src = Source(self.tmp.name, self.fetch, repo=repo)
        self.assertEqual(src.for_patch(PATH, self.old, self.new)[:2],
                         (text(OLD), 'old'))
        self.assertEqual(src.at(PATH, 'HEAD'), text(OLD))
        self.assertEqual(self.fetch.calls, [])
        with self.assertRaises(Error):
            Source(self.tmp.name, self.fetch, repo=repo + '-nope')


def sym_url(name):
    return '%s/api/v2/code/symbol?name=%s&repo=postgres' % (DDX, name)


def place(name, file, start, end, kind='function'):
    """A caller or callee the way pg.ddx.io writes one."""
    return {'name': name, 'qualified_name': name, 'kind': kind,
            'language': 'c', 'file': file, 'start_line': start,
            'end_line': end}


def placed(name, file, start, end, kind='function'):
    """The same one the way pgthreads hands it on."""
    return {'name': name, 'file': file, 'start_line': start,
            'end_line': end, 'kind': kind}


FROB = '''int
frob(Thing *t, int n)
{
	/* helper_in_comment() is not called, and nothing before it */
	char	   *s = "not_called_either(1)";

	Assert(n > 0);
	if (n > 3)
		return twice(n) + twice(1);
	qsort(t->v, n, sizeof(int), cmp_ints);
	// old_way(t);
	return other_file_fn (t) + frob(t, n - 1);
}
'''


def frob(**change):
    """What pg.ddx.io says about a function.  Its list of callees is by
    name: it has what a comment or a string mentions, and stops at eight."""
    d = dict(place('frob', PATH, 20, 32), repository='postgres',
             signature='int frob(Thing *t,\n\t\t\tint n)',
             doc_comment='/*\n * frob\t- does it\n *\n * Twice.\n */',
             body_content=FROB,
             callers=[place('use_frob', 'src/backend/y.c', 5, 9),
                      place('use_frob', 'src/backend/y.c', 5, 9),
                      place('frob', 'src/include/x.h', 3, 3, 'prototype')],
             callees=[place('twice', PATH, 3, 3, 'prototype'),
                      place('twice', PATH, 40, 44),
                      place('cmp_ints', PATH, 50, 55),
                      place('helper_in_comment', PATH, 60, 61),
                      place('before', 'src/backend/regex/r.c', 1, 2,
                            'prototype'),
                      place('not_called_either', PATH, 70, 71),
                      place('old_way', PATH, 80, 81),
                      place('other_file_fn', 'src/backend/z.c', 7, 7,
                            'prototype')])
    d.update(change)
    return json.dumps(d)


NO_SUCH = json.dumps({'query': 'nope', 'repository': 'postgres',
                      'results': [], 'total': 0})


class SymbolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fetch = Fake()
        self.now = [1000.0]
        self.src = Source(self.tmp.name, self.fetch,
                          now=lambda: self.now[0])
        self.fetch.pages[sym_url('frob')] = frob()
        self.fetch.pages[sym_url('nope')] = NO_SUCH

    def tearDown(self):
        self.tmp.cleanup()

    def test_where_it_is_what_calls_it_and_what_it_calls(self):
        self.assertEqual(self.src.symbol('frob'), {
            'name': 'frob', 'kind': 'function', 'file': PATH,
            'start_line': 20, 'end_line': 32, 'ref': 'master',
            'callers_more': False,
            'signature': 'int frob(Thing *t, int n)',
            'doc': 'frob\t- does it\n\nTwice.',
            # each caller once
            'callers': [placed('use_frob', 'src/backend/y.c', 5, 9),
                        placed('frob', 'src/include/x.h', 3, 3,
                               'prototype')],
            # what the code calls, in its order: not itself, not if or
            # sizeof, not what a comment or a string names.  The definition
            # rather than the prototype when the index has both; a bare
            # name when it has neither; last what is only passed on.
            'callees': [{'name': 'Assert'},
                        placed('twice', PATH, 40, 44),
                        {'name': 'qsort'},
                        placed('other_file_fn', 'src/backend/z.c', 7, 7,
                               'prototype'),
                        placed('cmp_ints', PATH, 50, 55)]})
        self.assertEqual(self.fetch.calls, [sym_url('frob')])

    def test_the_index_is_asked_once_in_ten_minutes(self):
        first = self.src.symbol('frob')
        self.now[0] += 599
        self.assertEqual(self.src.symbol('frob'), first)
        self.assertEqual(self.fetch.calls, [sym_url('frob')])
        self.now[0] += 2
        self.fetch.pages[sym_url('frob')] = frob(start_line=21)
        self.assertEqual(self.src.symbol('frob')['start_line'], 21)
        self.assertEqual(self.fetch.calls, [sym_url('frob')] * 2)
        # what is too old to be used is not kept either
        self.now[0] += 601
        with self.assertRaises(NotFound):
            self.src.symbol('nope')
        self.assertEqual(list(self.src._syms), ['nope'])

    def test_a_name_the_index_does_not_have(self):
        for _ in range(3):
            with self.assertRaises(NotFound) as cm:
                self.src.symbol('nope')
            self.assertIn('nothing named nope', str(cm.exception))
        # that is an answer too, and is not asked for again
        self.assertEqual(self.fetch.calls, [sym_url('nope')])
        # names that merely look like it are not it
        self.fetch.pages[sym_url('Assert')] = json.dumps({
            'query': 'Assert', 'total': 2, 'results': [
                place('assert', 'src/include/regex/regcustom.h', 59, 60,
                      'macro'),
                place('dump_assert', 'src/pl/plpgsql/src/pl_funcs.c', 1466,
                      1483)]})
        with self.assertRaises(NotFound):
            self.src.symbol('Assert')

    def test_only_a_c_name_is_asked_for(self):
        for bad in ('', None, 5, 'a b', 'a;b', 'a-b', '1abc', 'frob()',
                    '../x', 'x' * 81, 'näme', 'frob&repo=evil',
                    'frob\n', 'if', 'sizeof', ['frob']):
            with self.assertRaises(Error) as cm:
                self.src.symbol(bad)
            self.assertNotIsInstance(cm.exception, (NotFound, FetchError),
                                     bad)
        self.assertEqual(self.fetch.calls, [])
        self.fetch.pages[sym_url('_x9')] = frob(name='_x9')
        self.assertEqual(self.src.symbol('_x9')['name'], '_x9')

    def test_offline_it_says_so(self):
        src = Source(self.tmp.name, self.fetch, offline=True)
        with self.assertRaises(Error) as cm:
            src.symbol('frob')
        self.assertIn('--offline', str(cm.exception))
        self.assertNotIsInstance(cm.exception, NotFound)
        self.assertEqual(self.fetch.calls, [])

    def test_no_network_is_not_remembered(self):
        self.fetch.down = True
        with self.assertRaises(FetchError) as cm:
            self.src.symbol('frob')
        self.assertTrue(cm.exception.transient)
        self.fetch.down = False
        self.assertEqual(self.src.symbol('frob')['file'], PATH)
        self.assertEqual(len(self.fetch.calls), 2)

    def test_an_answer_that_cannot_be_read(self):
        for k, bad in enumerate((
                '<html>', '[]', '"frob"', '{"name": "frob"}',
                frob(file='../../etc/passwd'), frob(file='/etc/passwd'),
                frob(file=None), frob(start_line=0), frob(start_line='7'),
                frob(start_line=True), frob(name='fr ob'))):
            self.fetch.pages[sym_url('frob')] = bad
            with self.assertRaises(FetchError, msg=bad):
                self.src.symbol('frob')
            # and the next click asks again
            self.assertEqual(len(self.fetch.calls), k + 1)

    def test_odd_parts_of_an_answer_are_left_out(self):
        self.fetch.pages[sym_url('frob')] = frob(
            signature=7, doc_comment=7, end_line=3, kind='<b>',
            callers=[place('ok', 'src/a.c', 9, 4, 'Function<script>'),
                     place('no good', 'src/a.c', 1, 2),
                     place('abs', '/etc/passwd', 1, 2),
                     place('up', 'src/../../x.c', 1, 2),
                     place('line', 'src/a.c', -1, 2),
                     place('line', 'src/a.c', '1', 2),
                     'text', None, 7, {}],
            callees=7)
        out = self.src.symbol('frob')
        self.assertEqual((out['signature'], out['doc'], out['kind'],
                          out['start_line'], out['end_line']),
                         ('', '', '', 20, 20))
        self.assertEqual(out['callers'], [placed('ok', 'src/a.c', 9, 9, '')])
        self.assertEqual([w['name'] for w in out['callees']],
                         ['Assert', 'twice', 'qsort', 'other_file_fn'])
        self.assertEqual(self.src.symbol('frob')['callees'][1],
                         {'name': 'twice'})

    def test_without_the_code_the_list_of_the_index_has_to_do(self):
        for body in (None, '', 7):
            self.now[0] += 601
            self.fetch.pages[sym_url('frob')] = frob(body_content=body)
            self.assertEqual(
                [(w['name'], w['kind'])
                 for w in self.src.symbol('frob')['callees']],
                [('twice', 'function'), ('cmp_ints', 'function'),
                 ('helper_in_comment', 'function'), ('before', 'prototype'),
                 ('not_called_either', 'function'), ('old_way', 'function'),
                 ('other_file_fn', 'prototype')])

    def test_a_very_long_function(self):
        body = 'void frob(void)\n{\n%s}\n' % ''.join(
            '\tstep_%d();\n' % k for k in range(200))
        self.fetch.pages[sym_url('frob')] = frob(
            body_content=body, callees=[],
            signature='void frob(%s)' % ', '.join(['int a'] * 500),
            doc_comment='/* %s */' % ('word ' * 2000))
        out = self.src.symbol('frob')
        self.assertEqual(out['callees'],
                         [{'name': 'step_%d' % k} for k in range(80)])
        self.assertEqual((len(out['signature']), len(out['doc'])),
                         (600, 1200))


def many(n):
    return [place('caller_%d' % k, 'src/backend/c%d.c' % k, 10 + k, 20 + k)
            for k in range(n)]


def many_placed(n):
    return [placed('caller_%d' % k, 'src/backend/c%d.c' % k, 10 + k, 20 + k)
            for k in range(n)]


class FakeMcp:
    """The MCP server of pg.ddx.io as far as pgthreads uses it: initialize
    opens a session, and tools/call wants to be shown it."""

    def __init__(self):
        self.asked = []             # (method, session shown)
        self.bodies = []
        self.sessions = []          # the ones that are still good
        self.opened = 0
        self.callers = {}           # name -> what get_callers says
        self.down = False
        self.hello = None           # headers of the answer to initialize

    def post(self, path, body, headers=None, limit=None, host=None):
        assert (host, path) == ('pg.ddx.io', '/mcp'), (host, path)
        shown = (headers or {}).get('Mcp-Session-Id')
        self.asked.append((body['method'], shown))
        self.bodies.append(body)
        if self.down:
            raise FetchError('could not reach pg.ddx.io: no route', True)
        if body['method'] == 'initialize':
            self.opened += 1
            self.sessions.append('mcp-session-%d' % self.opened)
            told = {'Mcp-Session-Id': self.sessions[-1]}
            return b'{"jsonrpc": "2.0", "id": 1, "result": {}}', \
                told if self.hello is None else self.hello
        if shown not in self.sessions:
            raise FetchError('pg.ddx.io answered HTTP 404 for /mcp')
        said = self.callers[body['params']['arguments']['qualified_name']]
        if isinstance(said, bytes):
            return said, {}
        return json.dumps({'jsonrpc': '2.0', 'id': body['id'], 'result': {
            'content': [{'type': 'text', 'text': said if isinstance(
                said, str) else json.dumps(said)}],
            'isError': False}}).encode(), {}


def all_callers(rows, total=None):
    return {'callers': rows, 'symbol': 'frob',
            'total': len(rows) if total is None else total}


class CallersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fetch, self.mcp = Fake(), FakeMcp()
        self.fetch.post = self.mcp.post
        self.now = [1000.0]
        self.src = Source(self.tmp.name, self.fetch,
                          now=lambda: self.now[0])
        self.mcp.callers['frob'] = all_callers(many(12))
        self.mcp.callers['other'] = all_callers(many(2))

    def tearDown(self):
        self.tmp.cleanup()

    def test_eight_callers_may_not_be_all_of_them(self):
        for n, more in ((7, False), (8, True), (9, True)):
            self.now[0] += 601
            self.fetch.pages[sym_url('frob')] = frob(callers=many(n))
            out = self.src.symbol('frob')
            self.assertEqual((len(out['callers']), out['callers_more']),
                             (n, more))
        self.now[0] += 601
        self.fetch.pages[sym_url('frob')] = frob(callers=None)
        self.assertEqual(self.src.symbol('frob')['callers_more'], False)
        # looking a name up does not ask for the whole list by itself
        self.assertEqual(self.mcp.asked, [])

    def test_all_of_them_come_from_the_mcp_server(self):
        self.mcp.callers['frob'] = all_callers(
            many(12) + many(1) + [place('no good', 'src/a.c', 1, 2),
                                  place('abs', '/etc/passwd', 1, 2), 'x'])
        self.assertEqual(self.src.callers('frob'), {
            'name': 'frob', 'callers': many_placed(12), 'more': 0})
        self.assertEqual(self.mcp.asked, [('initialize', None),
                                          ('tools/call', 'mcp-session-1')])
        hello, call = self.mcp.bodies
        self.assertEqual(hello['params']['clientInfo'],
                         {'name': 'pgthreads', 'version': __version__})
        self.assertEqual((hello['jsonrpc'], hello['params']['capabilities']),
                         ('2.0', {}))
        self.assertEqual(call['params'], {
            'name': 'get_callers',
            'arguments': {'qualified_name': 'frob', 'repository': 'postgres',
                          'limit': 100}})
        self.assertEqual(self.fetch.calls, [])

    def test_one_session_and_one_question_in_ten_minutes(self):
        first = self.src.callers('frob')
        self.now[0] += 599
        self.assertEqual(self.src.callers('frob'), first)
        self.assertEqual(len(self.src.callers('other')['callers']), 2)
        self.assertEqual(self.mcp.asked, [('initialize', None),
                                          ('tools/call', 'mcp-session-1'),
                                          ('tools/call', 'mcp-session-1')])
        self.now[0] += 2
        self.mcp.callers['frob'] = all_callers(many(3))
        self.assertEqual(len(self.src.callers('frob')['callers']), 3)
        self.assertEqual(len(self.mcp.asked), 4)
        self.now[0] += 601
        self.src.callers('other')
        self.assertEqual(list(self.src._callers), ['other'])

    def test_a_hundred_may_not_be_all_of_them(self):
        # the server stops at a hundred and its total only counts those
        for n, more in ((99, False), (100, True), (101, True)):
            self.now[0] += 601
            self.mcp.callers['frob'] = all_callers(many(n))
            out = self.src.callers('frob')
            self.assertEqual((len(out['callers']), out['more']), (n, more))

    def test_a_session_that_ran_out_is_opened_again(self):
        self.src.callers('frob')
        self.mcp.sessions[:] = []
        self.assertEqual(len(self.src.callers('other')['callers']), 2)
        self.assertEqual(self.mcp.asked[2:], [
            ('tools/call', 'mcp-session-1'), ('initialize', None),
            ('tools/call', 'mcp-session-2')])
        # but only once: a server that takes no session is not asked on
        self.now[0] += 601
        real, self.mcp.sessions = self.mcp.sessions, []
        self.mcp.sessions = type('Never', (list,), {
            '__contains__': lambda s, x: False})()
        self.mcp.asked[:] = []
        with self.assertRaises(FetchError):
            self.src.callers('frob')
        self.assertEqual([m for m, _ in self.mcp.asked],
                         ['tools/call', 'initialize', 'tools/call'])

    def test_no_network_keeps_the_session(self):
        self.src.callers('frob')
        self.mcp.down = True
        with self.assertRaises(FetchError) as cm:
            self.src.callers('other')
        self.assertTrue(cm.exception.transient)
        self.mcp.down = False
        self.mcp.asked[:] = []
        self.src.callers('other')
        self.assertEqual(self.mcp.asked, [('tools/call', 'mcp-session-1')])

    def test_a_server_that_opens_no_session(self):
        for told in ({}, {'Mcp-Session-Id': ''}, {'Mcp-Session-Id': 7},
                     {'Mcp-Session-Id': 'a b'},
                     {'Mcp-Session-Id': 'ok\r\nX-Evil: 1'},
                     {'Mcp-Session-Id': 'x' * 201}):
            self.mcp.hello = told
            self.mcp.asked[:] = []
            with self.assertRaises(FetchError):
                self.src.callers('frob')
            self.assertEqual(self.mcp.asked, [('initialize', None)], told)

    def test_an_answer_that_cannot_be_read(self):
        text = json.dumps(all_callers(many(2)))

        def wrap(result):
            return json.dumps({'jsonrpc': '2.0', 'id': 2,
                               'result': result}).encode()

        for k, bad in enumerate((
                b'<html>', b'[]', b'{"jsonrpc": "2.0", "id": 2}',
                wrap({'content': [], 'isError': False}),
                wrap({'content': [{'type': 'text', 'text': text}],
                      'isError': True}),
                wrap({'content': 'text'}), wrap([]), 'no such symbol',
                [], 'null', {'callers': 'many'}, {'total': 3})):
            self.mcp.callers['frob'] = bad
            with self.assertRaises(FetchError, msg=bad):
                self.src.callers('frob')
            # and it is asked again the next time
            self.assertEqual(len(self.mcp.asked), k + 2)

    def test_only_a_c_name_and_only_online(self):
        for bad in ('', None, 'a b', 'frob()', 'frob\n', 'if', 'x' * 81):
            with self.assertRaises(Error) as cm:
                self.src.callers(bad)
            self.assertNotIsInstance(cm.exception, FetchError)
        src = Source(self.tmp.name, self.fetch, offline=True)
        with self.assertRaises(Error) as cm:
            src.callers('frob')
        self.assertIn('--offline', str(cm.exception))
        self.assertNotIsInstance(cm.exception, FetchError)
        self.assertEqual(self.mcp.asked, [])


class PostTest(unittest.TestCase):
    """The one thing pgthreads ever posts: a question to pg.ddx.io/mcp."""

    class Resp:
        headers = {'Mcp-Session-Id': 's9'}

        def read(self, n):
            return b'{"ok": 1}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def setUp(self):
        self.asked, self.slept, self.t = [], [], [0.0]

        def opener(req, timeout=None):
            self.asked.append(req)
            self.t[0] += 0.1
            return self.Resp()

        def sleep(s):
            self.slept.append(s)
            self.t[0] += s

        self.f = Fetcher(1, opener=opener, clock=lambda: self.t[0],
                         sleep=sleep)

    def test_a_json_question_paced_like_a_get(self):
        self.assertEqual(self.f.get('/api/v2/x', host='pg.ddx.io'),
                         b'{"ok": 1}')
        data, told = self.f.post('/mcp', {'method': 'ping', 'n': 1},
                                 {'Mcp-Session-Id': 's1'}, host='pg.ddx.io')
        self.assertEqual((data, told['Mcp-Session-Id']), (b'{"ok": 1}', 's9'))
        get, post = self.asked
        self.assertEqual((get.get_method(), get.data), ('GET', None))
        self.assertEqual((post.get_method(), post.full_url),
                         ('POST', 'https://pg.ddx.io/mcp'))
        self.assertEqual(json.loads(post.data.decode()),
                         {'method': 'ping', 'n': 1})
        self.assertEqual(
            {k.lower(): v for k, v in post.header_items()},
            {'content-type': 'application/json',
             'accept': 'application/json', 'accept-encoding': 'gzip',
             'mcp-session-id': 's1', 'user-agent': USER_AGENT})
        # 0.25s start-to-start on pg.ddx.io cheap paths (0.1s elapsed)
        self.assertEqual(len(self.slept), 1)
        self.assertAlmostEqual(self.slept[0], 0.15)

    def test_nothing_is_posted_anywhere_else(self):
        for host, path in (('www.postgresql.org', '/mcp'),
                           ('commitfest.postgresql.org', '/mcp'),
                           ('example.org', '/mcp'),
                           ('pg.ddx.io', '/mcp/x'), ('pg.ddx.io', '/'),
                           ('pg.ddx.io', '/api/v2/code/symbol'),
                           ('pg.ddx.io', '/m/pgsql-hackers/'),
                           ('pg.ddx.io', '//evil.example/mcp')):
            with self.assertRaises(FetchError):
                self.f.post(path, {'x': 1}, host=host)
        self.assertEqual(self.asked, [])


class InTheAppTest(MailBase):
    def setUp(self):
        MailBase.setUp(self)
        self.src.sync()
        self.fetch.calls[:] = []
        self.app.submit_patch(BUG, 'v1-0001-x.patch', PATCH, 'tom')
        self.fetch.pages[at('master')] = text(OLD)

    def test_a_file_of_a_patch_in_full(self):
        out = self.app.source_for(BUG, None, PATH)
        self.assertEqual((out['path'], out['ref'], out['exact'],
                          out['which']), (PATH, 'master', True, 'old'))
        f = parse_patch(PATCH)['files'][0]
        self.assertEqual(out['lines'], full_file(f, OLD, 'old'))
        self.assertEqual(self.fetch.calls, [at('master')])
        with self.assertRaises(NotFound):
            self.app.source_for(BUG, None, 'src/other.c')
        with self.assertRaises(NotFound):
            self.app.source_for(BUG, None, '/COMMIT_MSG')
        with self.assertRaises(NotFound):
            self.app.source_for('bug-1', None, PATH)

    def test_a_patch_without_blob_ids_still_finds_its_place(self):
        loose = '\n'.join(l for l in PATCH.split('\n')
                          if not l.startswith('index ')) + '\n'
        self.app.submit_patch(BUG, 'v2-0001-x.diff', loose, 'tom')
        out = self.app.source_for(BUG, 'local-2', PATH)
        self.assertEqual((out['exact'], out['which']), (False, 'old'))
        # there is no blob to look for, so no history is asked for
        self.assertFalse([c for c in self.fetch.calls if '/history/' in c])
        self.assertEqual(len(out['lines']), len(self.app.source_for(
            BUG, 'local-1', PATH)['lines']))
        # the tree has it already
        self.fetch.pages[at('master')] = text(NEW)
        self.app.source._refs.clear()
        self.assertEqual(self.app.source_for(BUG, 'local-2', PATH)['which'],
                         'new')
        # the file went another way: shown as it is, the hunks not placed
        self.fetch.pages[at('master')] = text(OTHER)
        self.app.source._refs.clear()
        out = self.app.source_for(BUG, 'local-2', PATH)
        self.assertEqual((out['which'], out['plain'], 'lines' in out),
                         (None, OTHER, False))

    def test_a_later_patch_of_a_series(self):
        # 0002 was made on top of 0001: no tree has the file it starts from
        new2 = list(NEW)
        new2[30] = NEW[30] + ', changed by the second patch'
        second = make_patch(NEW, new2)
        self.app.submit_patch(BUG, 'v1-0002-y.patch', second, 'tom',
                              set_id='local-1')
        f2 = parse_patch(second)['files'][0]
        out = self.app.source_for(BUG, 'local-1', PATH, 'v1-0002-y.patch')
        self.assertEqual((out['exact'], out['which'], out['ref']),
                         (True, 'old', 'master'))
        self.assertEqual(out['lines'], full_file(f2, NEW, 'old'))
        self.assertEqual(self.fetch.calls, [at('master')])
        # the first patch of the two is still found as before
        first = self.app.source_for(BUG, 'local-1', PATH, 'v1-0001-x.patch')
        self.assertEqual(first['lines'], full_file(
            parse_patch(PATCH)['files'][0], OLD, 'old'))
        # the tree took the first patch meanwhile
        self.fetch.pages[at('master')] = text(NEW)
        self.app.source._refs.clear()
        out = self.app.source_for(BUG, 'local-1', PATH, 'v1-0002-y.patch')
        self.assertEqual((out['exact'], out['which']), (True, 'old'))
        self.assertEqual(out['lines'], full_file(f2, NEW, 'old'))

    def test_the_third_patch_after_the_first_went_in(self):
        new2 = list(NEW)
        new2[30] = NEW[30] + ', changed by the second patch'
        new3 = new2[:12] + ['added by the third'] + new2[12:]
        third = make_patch(new2, new3)
        self.app.submit_patch(BUG, 'v1-0002-y.patch', make_patch(NEW, new2),
                              'tom', set_id='local-1')
        self.app.submit_patch(BUG, 'v1-0003-z.patch', third, 'tom',
                              set_id='local-1')
        self.fetch.pages[at('master')] = text(NEW)
        out = self.app.source_for(BUG, 'local-1', PATH, 'v1-0003-z.patch')
        self.assertEqual((out['exact'], out['which']), (True, 'old'))
        self.assertEqual(out['lines'], full_file(
            parse_patch(third)['files'][0], new2, 'old'))
        self.assertEqual(self.fetch.calls, [at('master')])

    def test_a_series_that_does_not_hold_together(self):
        # 0002 was not made on what 0001 leaves; 0003 only needs master
        stale = make_patch(OTHER, OTHER[:12] + ['x'] + OTHER[12:])
        top = list(OLD)
        top[1] = 'line 2, changed by the third'
        third = make_patch(OLD, top, context=1)
        self.app.submit_patch(BUG, 'v1-0002-y.patch', stale, 'tom',
                              set_id='local-1')
        self.app.submit_patch(BUG, 'v1-0003-z.patch', third, 'tom',
                              set_id='local-1')
        out = self.app.source_for(BUG, 'local-1', PATH, 'v1-0002-y.patch')
        self.assertEqual((out['exact'], out['which'], out['plain']),
                         (False, None, OLD))
        out = self.app.source_for(BUG, 'local-1', PATH, 'v1-0003-z.patch')
        self.assertEqual((out['exact'], out['which']), (True, 'old'))
        self.assertEqual(out['lines'], full_file(
            parse_patch(third)['files'][0], OLD, 'old'))

    def test_a_first_patch_that_only_claims_to_be_in_the_tree(self):
        claims = make_patch(OTHER, OTHER[:12] + ['x'] + OTHER[12:]).replace(
            '..%s' % blob_id(text(OTHER[:12] + ['x'] + OTHER[12:]))[:11],
            '..%s' % blob_id(text(OLD))[:11])
        loose = '\n'.join(l for l in PATCH.split('\n')
                          if not l.startswith('index ')) + '\n'
        self.app.submit_patch(BUG, 'v2-0001-a.patch', claims, 'tom')
        self.app.submit_patch(BUG, 'v2-0002-b.patch', loose, 'tom',
                              set_id='local-2')
        out = self.app.source_for(BUG, 'local-2', PATH, 'v2-0002-b.patch')
        self.assertEqual((out['exact'], out['which']), (False, 'old'))

    def test_a_series_on_a_tree_that_went_another_way(self):
        self.fetch.pages[at('master')] = text(OTHER)
        new2 = list(NEW)
        new2[30] = NEW[30] + ', changed by the second patch'
        self.app.submit_patch(BUG, 'v1-0002-y.patch', make_patch(NEW, new2),
                              'tom', set_id='local-1')
        # nothing fits, so nothing is made up
        out = self.app.source_for(BUG, 'local-1', PATH, 'v1-0002-y.patch')
        self.assertEqual((out['exact'], out['which'], out['plain']),
                         (False, None, OTHER))

    def test_a_file_the_series_adds_and_then_changes(self):
        def new_file(lines):
            return make_patch([], lines, path='src/new.c').replace(
                '--- a/src/new.c', '--- /dev/null').replace(
                'diff --git a/src/new.c b/src/new.c',
                'diff --git a/src/new.c b/src/new.c\nnew file mode 100644')
        self.app.submit_patch(BUG, 'v2-0001-add.patch', new_file(OLD), 'tom')
        second = make_patch(OLD, NEW, path='src/new.c')
        self.app.submit_patch(BUG, 'v2-0002-change.patch', second, 'tom',
                              set_id='local-2')
        self.fetch.calls[:] = []
        out = self.app.source_for(BUG, 'local-2', 'src/new.c',
                                  'v2-0002-change.patch')
        self.assertEqual(out['lines'], full_file(
            parse_patch(second)['files'][0], OLD, 'old'))
        self.assertTrue(out['exact'])
        self.assertEqual(self.fetch.calls, [])

    def test_an_index_line_that_lies(self):
        # edited by hand: the blob named is master's, the hunks are not
        lying = make_patch(OTHER, OTHER[:12] + ['x'] + OTHER[12:]).replace(
            'index %s' % blob_id(text(OTHER))[:11],
            'index %s' % blob_id(text(OLD))[:11])
        self.app.submit_patch(BUG, 'v2-0001-x.patch', lying, 'tom')
        self.assertEqual(self.app.patchset(BUG, 'local-2')['patches'][0][
            'files'][0]['old_blob'], blob_id(text(OLD))[:11])
        out = self.app.source_for(BUG, 'local-2', PATH)
        self.assertEqual((out['exact'], out['which'], out['plain']),
                         (False, None, OLD))

    def test_the_commit_message_is_no_file_of_the_tree(self):
        mail = ('From: Tom <tom@example.org>\nDate: Mon, 1 Dec 2026 10:00:00'
                ' +0000\nSubject: [PATCH v2] fix it\n\nWhy it is right.\n'
                '---\n src/backend/x.c | 2 +-\n\n' + PATCH)
        self.app.submit_patch(BUG, 'v2-0001-x.patch', mail, 'tom')
        files = self.app.patchset(BUG, 'local-2')['patches'][0]['files']
        self.assertEqual([f['path'] for f in files], [COMMIT_MSG, PATH])
        with self.assertRaises(NotFound):
            self.app.source_for(BUG, 'local-2', COMMIT_MSG)
        self.assertTrue(self.app.source_for(BUG, 'local-2', PATH)['exact'])

    def test_a_new_file_needs_no_request(self):
        new = make_patch([], ['a', 'b'], path='src/new.c').replace(
            '--- a/src/new.c', '--- /dev/null').replace(
            'diff --git a/src/new.c b/src/new.c',
            'diff --git a/src/new.c b/src/new.c\nnew file mode 100644')
        self.app.submit_patch(BUG, 'v3-0001-new.patch', new, 'tom')
        self.fetch.calls[:] = []
        out = self.app.source_for(BUG, 'local-2', 'src/new.c')
        self.assertEqual([r[3] for r in out['lines'] if r[0] == '+'],
                         ['a', 'b'])
        self.assertEqual(self.fetch.calls, [])

    def test_any_file_for_people_and_agents(self):
        self.fetch.pages[at('REL_18_STABLE', 'src/include/y.h')] = text(OLD)
        self.assertEqual(self.app.source_file('src/include/y.h',
                                              'REL_18_STABLE'),
                         {'path': 'src/include/y.h', 'ref': 'REL_18_STABLE',
                          'lines': OLD})
        self.fetch.pages[at('master', 'bin.dat')] = b'\0\1\2'
        with self.assertRaises(Error):
            self.app.source_file('bin.dat')

        def call(ok=True, **args):
            r = tools.handle(self.app, {
                'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': 'get_source',
                           'arguments': args}})['result']
            self.assertEqual(r['isError'], not ok, r['content'][0]['text'])
            return r['content'][0]['text']

        out = call(path=PATH, start=9, end=11)
        self.assertEqual(out, '# %s at master, lines 9-11 of 40\n'
                              ' 9| line 9\n10| line 10\n11| line 11' % PATH)
        self.assertTrue(call(path=PATH).endswith('40| line 40'))
        for bad in (dict(path='../x'), dict(path=PATH, start=0),
                    dict(path=PATH, start=99), dict(path=PATH, ref='a b'),
                    dict(path='src/nope.c'), dict()):
            call(ok=False, **bad)

    def test_http(self):
        srv = Server(self.app, '127.0.0.1', 0)
        base = 'http://127.0.0.1:%d' % srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def req(path):
            try:
                with urllib.request.urlopen(base + path, timeout=10) as r:
                    return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode())

        try:
            code, out = req('/api/source?topic=%s&file=%s' % (BUG, PATH))
            self.assertEqual((code, out['exact'], len(out['lines'])),
                             (200, True, 40 + 3 + 3))
            code, out = req('/api/source/file?path=' + PATH)
            self.assertEqual((code, out['lines'][:2]),
                             (200, ['line 1', 'line 2']))
            self.assertEqual(req('/api/source/file?path=../x')[0], 400)
            self.assertEqual(req('/api/source/file?path=src/nope.c')[0], 404)
            self.assertEqual(req('/api/source?topic=%s&file=nope.c'
                                 % BUG)[0], 404)
            self.assertEqual(req('/api/source?topic=%s' % BUG)[0], 400)

            self.fetch.pages[sym_url('frob')] = frob()
            self.fetch.pages[sym_url('nope')] = NO_SUCH
            code, out = req('/api/source/symbol?name=frob')
            self.assertEqual((code, out['file'], out['start_line'],
                              out['callers'][0]['name'],
                              out['callees'][1]['start_line']),
                             (200, PATH, 20, 'use_frob', 40))
            code, out = req('/api/source/symbol?name=nope')
            self.assertEqual(code, 404)
            self.assertIn('nothing named nope', out['error'])
            self.assertEqual(req('/api/source/symbol?name=a%20b')[0], 400)
            self.assertEqual(req('/api/source/symbol?name=a%2Fb')[0], 400)
            self.assertEqual(req('/api/source/symbol')[0], 400)
            self.fetch.down = True
            self.assertEqual(req('/api/source/symbol?name=other')[0], 502)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_a_name_for_agents(self):
        self.fetch.pages[sym_url('frob')] = frob()
        self.fetch.pages[sym_url('nope')] = NO_SUCH

        def call(ok=True, **args):
            r = tools.handle(self.app, {
                'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': 'get_symbol',
                           'arguments': args}})['result']
            self.assertEqual(r['isError'], not ok, r['content'][0]['text'])
            return r['content'][0]['text']

        self.assertEqual(json.loads(call(name='frob')),
                         self.app.symbol('frob'))
        self.assertIn('nothing named nope', call(ok=False, name='nope'))
        for bad in (dict(name='a b'), dict(name=''), dict()):
            self.assertIn('for example heap_insert', call(ok=False, **bad))
        self.assertEqual([c for c in self.fetch.calls if 'symbol' in c],
                         [sym_url('frob'), sym_url('nope')])

    def test_all_the_callers_for_people_and_agents(self):
        mcp = FakeMcp()
        self.fetch.post = mcp.post
        mcp.callers['frob'] = all_callers(many(12))
        mcp.callers['few'] = all_callers(many(3))
        self.fetch.pages[sym_url('frob')] = frob(callers=many(8))
        self.fetch.pages[sym_url('few')] = frob(name='few', callers=many(3))

        def tool(name):
            r = tools.handle(self.app, {
                'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': 'get_symbol',
                           'arguments': {'name': name}}})['result']
            self.assertFalse(r['isError'], r['content'][0]['text'])
            return json.loads(r['content'][0]['text'])

        # the page gets the answer at once, and is told there may be more
        out = self.app.symbol('frob')
        self.assertEqual((len(out['callers']), out['callers_more']),
                         (8, True))
        self.assertEqual(mcp.asked, [])
        # an agent gets all of them in one call
        out = tool('frob')
        self.assertEqual((out['callers'], out['callers_more']),
                         (many_placed(12), False))
        self.assertNotIn('callers_note', out)
        self.assertEqual(self.app.callers('frob')['callers'],
                         many_placed(12))
        # fewer than eight are all there are: nothing more is asked
        asked = len(mcp.asked)
        self.assertEqual(len(tool('few')['callers']), 3)
        self.assertEqual(len(mcp.asked), asked)
        # the list stops at a hundred, and says so
        self.now[0] += 601
        mcp.callers['frob'] = all_callers(many(100))
        out = tool('frob')
        self.assertEqual((len(out['callers']), out['callers_more']),
                         (100, False))
        self.assertIn('at most 100', out['callers_note'])
        # without the whole list, the first eight and a word about it
        self.now[0] += 601
        mcp.down = True
        out = tool('frob')
        self.assertEqual((out['callers'], out['callers_more']),
                         (many_placed(8), True))
        self.assertIn('first 8', out['callers_note'])
        mcp.down = False

        srv = Server(self.app, '127.0.0.1', 0)
        base = 'http://127.0.0.1:%d' % srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def req(path):
            try:
                with urllib.request.urlopen(base + path, timeout=10) as r:
                    return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode())

        try:
            code, out = req('/api/source/callers?name=frob')
            self.assertEqual((code, len(out['callers']), out['more']),
                             (200, 100, True))
            self.assertEqual(req('/api/source/callers?name=a%20b')[0], 400)
            self.assertEqual(req('/api/source/callers')[0], 400)
            mcp.callers['odd'] = b'<html>'
            self.assertEqual(req('/api/source/callers?name=odd')[0], 502)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()
