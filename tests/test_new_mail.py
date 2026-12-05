"""Which threads have mail that is new to the user: mail from others that
came after they last looked at the thread or wrote in it."""

import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_ddx as d                                        # noqa: E402
import test_lists as two                                    # noqa: E402
from pgthreads import tools                                 # noqa: E402
from pgthreads.app import App                               # noqa: E402
from pgthreads.maillist import FetchError                   # noqa: E402
from pgthreads.patch import Error, NotFound                 # noqa: E402
from pgthreads.server import Server                         # noqa: E402

BUG = 'bug-19999'
SUBJECT = 'Re: BUG #19999: it crashes'
ADA = 'Ada Example <ada@example.org>'
BO = 'Bo Example <bo@example.org>'
TOM = 'Tom Example <tom@example.org>'
T0 = d.ts(2026, 12, 5, 12, 0, 0)        # later than every mail of setUp
LAST = d.ts(2026, 12, 4, 11, 0, 0)      # Tom's second mail, the newest one


class NewMailBase(d.DdxBase):
    def setUp(self):
        d.DdxBase.setUp(self)
        self.src.sync()
        self.listed, self.extra = [], []

    def arrives(self, sender, minutes, subject=SUBJECT, read=True):
        """A reply to the bug thread reaches the list and is synced."""
        when = T0 + minutes * 60
        msgid = 'reply-%d@example.org' % minutes
        self.listed.append((msgid, when, subject, sender))
        self.extra.append(d.mail(
            msgid, sender, time.strftime('%a, %d %b %Y %H:%M:%S +0000',
                                         time.gmtime(when)),
            subject, 'Some words.', d.REPORT))
        pages = self.fetch.pages
        for known in [d.REPORT, d.FIX, d.FIX2] + [x[0] for x in self.listed]:
            pages[d.thread_key(known)] = d.mbox(*(d.THREAD + self.extra))
        pages[d.search_key('2026-12-04')] = d.search_json(self.listed)
        self.now[0] += 600
        if read:
            self.assertIsNone(self.src.sync()['error'])
        return when

    def new(self, name=BUG):
        return {t['name']: t for t in self.app.topics(pending=True)}[
            name]['new']

    def flags(self):
        return [m['new'] for m in self.app.topic(BUG)['messages']]


class NewMailTest(NewMailBase):
    def test_a_thread_never_opened_has_nothing_new(self):
        self.assertEqual([t['new'] for t in self.app.topics()], [0, 0])
        self.arrives(ADA, 5)
        self.assertEqual(self.new(), 0)
        self.assertEqual(self.flags(), [False] * 4)
        self.assertIsNone(self.app.topic(BUG)['seen'])

    def test_new_since_i_looked(self):
        self.assertEqual(self.app.set_seen(BUG), {'topic': BUG, 'seen': LAST})
        self.assertEqual(self.new(), 0)
        self.arrives(ADA, 5)
        self.arrives(BO, 6)
        self.assertEqual(self.new(), 2)
        self.assertEqual(self.flags(), [False, False, False, True, True])
        self.assertEqual(self.app.topic(BUG)['seen'], LAST)
        # reading it is no change that others have to pick up
        rev = self.app.store.rev()
        self.app.set_seen(BUG)
        self.assertEqual(self.app.store.rev(), rev)
        self.assertEqual(self.new(), 0)
        self.assertEqual(self.flags(), [False] * 5)
        # the other thread was not looked at
        other = [t for t in self.app.topics() if t['name'] != BUG][0]
        self.assertEqual(other['new'], 0)

    def test_new_since_i_wrote(self):
        self.app.set_me('tom@example.org')
        # my own mail is the newest
        self.assertEqual(self.new(), 0)
        self.arrives(ADA, 5)
        self.arrives(BO, 6)
        self.assertEqual(self.new(), 2)
        self.assertEqual(self.flags(), [False, False, False, True, True])
        # answering settles it, and my own mail is never new to me
        self.arrives(TOM, 10)
        self.assertEqual(self.new(), 0)
        self.assertEqual(self.flags(), [False] * 6)
        self.arrives(ADA, 20)
        self.assertEqual(self.new(), 1)
        # what I looked at after I wrote counts too
        self.app.set_seen(BUG)
        self.arrives(TOM, 30)
        self.arrives(BO, 40)
        self.assertEqual(self.new(), 1)
        # with another address the thread is not mine
        self.app.set_me('hana@example.org')
        self.assertEqual(self.new(), 2)     # Tom's and Bo's, after I looked

    def test_seen_goes_as_far_as_the_page_showed(self):
        first = self.arrives(ADA, 5)
        last = self.arrives(BO, 6)
        # the page had loaded the thread before Bo's mail came in
        self.assertEqual(self.app.set_seen(BUG, first)['seen'], first)
        self.assertEqual(self.new(), 1)
        self.assertEqual(self.flags(), [False, False, False, False, True])
        # never back
        self.assertEqual(self.app.set_seen(BUG, LAST)['seen'], first)
        self.assertEqual(self.new(), 1)
        # and never ahead of the mail that is there
        self.assertEqual(self.app.set_seen(BUG, last + 86400)['seen'], last)
        self.assertEqual(self.new(), 0)
        self.arrives(ADA, 7)
        self.assertEqual(self.new(), 1)
        for bad in ('1', True, [1], {}):
            with self.assertRaises(Error):
                self.app.set_seen(BUG, bad)
        with self.assertRaises(NotFound):
            self.app.set_seen('bug-1')

    def test_a_thread_that_was_not_read_yet(self):
        self.app.set_me('tom@example.org')
        real_get = self.fetch.get

        def get(path, limit=None, host=None):
            if path.endswith('/t.mbox.gz'):
                raise FetchError('could not reach pg.ddx.io: reset', True)
            return real_get(path, limit, host)

        self.fetch.get = get
        self.listed = [
            ('plan-1@example.org', T0 + 60, 'Plan for bar', TOM),
            ('plan-2@example.org', T0 + 120, 'Re: Plan for bar', ADA),
            ('plan-3@example.org', T0 + 180, 'Re: Plan for bar', TOM),
            ('plan-4@example.org', T0 + 240, 'Re: Plan for bar', BO),
            ('plan-5@example.org', T0 + 300, 'Re: Plan for bar', ADA),
            ('else-1@example.org', T0 + 400, 'Something else', ADA)]
        self.fetch.pages[d.search_key('2026-12-04')] = d.search_json(
            self.listed)
        self.now[0] += 600
        self.src.sync()
        rows = {t['subject']: t for t in self.app.topics(pending=True)
                if t.get('pending')}
        self.assertEqual({k: (t['mine'], t['new']) for k, t in rows.items()},
                         {'Plan for bar': (True, 2),
                          'Something else': (False, 0)})

    def ask(self, **args):
        r = tools.handle(self.app, {
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'list_topics', 'arguments': args}})['result']
        if r['isError']:
            return r['content'][0]['text']
        return {t['name']: t.get('new_mail') for t in
                json.loads(r['content'][0]['text'])['topics']}

    def test_an_agent_can_ask_for_them(self):
        other = [t['name'] for t in self.app.topics() if t['name'] != BUG][0]
        self.app.set_me('tom@example.org')
        self.app.set_seen(other, d.ts(2026, 12, 5, 7, 0, 0))
        # Bo's thread: looked at before his mail, never written in
        self.assertEqual(self.ask(), {BUG: None, other: 1})
        self.assertEqual(self.ask(only='new'), {other: 1})
        self.assertEqual(self.ask(only='mine'), {BUG: None})
        self.assertEqual(self.ask(only='mine_new'), {})
        self.arrives(ADA, 5)
        self.arrives(BO, 6)
        self.assertEqual(self.ask(only='new'), {BUG: 2, other: 1})
        self.assertEqual(self.ask(only='mine_new'), {BUG: 2})
        # set aside means out of every list but its own
        self.app.set_mark(BUG, 'ignored')
        self.assertEqual(self.ask(only='mine_new'), {})
        self.assertEqual(self.ask(only='set_aside'), {BUG: 2})
        self.assertIn('only must be one of', self.ask(only='mine-new'))

    def test_a_cache_written_before_this_was_known(self):
        self.app.set_seen(BUG, d.ts(2026, 12, 4, 10, 0, 0))
        self.assertEqual(self.new(), 1)
        for row in self.src.idx['threads'].values():
            del row['by']
        self.src._save_index()
        again = App(self.source())
        self.assertEqual([t['new'] for t in again.topics()
                          if t['name'] == BUG], [1])

    def test_http(self):
        self.app.set_seen(BUG)
        when = self.arrives(ADA, 5)
        srv = Server(self.app, '127.0.0.1', 0)
        base = 'http://127.0.0.1:%d' % srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def req(path, body=None):
            data = None if body is None else json.dumps(body).encode()
            r = urllib.request.Request(base + path, data=data, headers={
                'Content-Type': 'application/json'})
            try:
                with urllib.request.urlopen(r, timeout=10) as f:
                    return f.status, json.loads(f.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode())

        try:
            rows = req('/api/topics?list=pgsql-bugs')[1]
            self.assertEqual({t['name']: t['new'] for t in rows}[BUG], 1)
            self.assertNotIn('by', rows[0])
            out = req('/api/topic?name=' + BUG)[1]
            self.assertEqual((out['seen'], [m['new'] for m in out['messages']]),
                             (LAST, [False, False, False, True]))
            self.assertEqual(req('/api/seen', {'topic': BUG, 'ts': when}),
                             (200, {'topic': BUG, 'seen': when}))
            rows = req('/api/topics?list=pgsql-bugs')[1]
            self.assertEqual({t['name']: t['new'] for t in rows}[BUG], 0)
            self.assertEqual(req('/api/seen', {'topic': 'bug-1'})[0], 404)
            self.assertEqual(req('/api/seen', {'topic': BUG, 'ts': 'x'})[0],
                             400)
            self.assertEqual(req('/api/seen', {})[0], 400)
        finally:
            srv.shutdown()
            srv.server_close()


class YouTest(two.TwoLists):
    """The third tab: the threads the user wrote in, on every list."""

    def setUp(self):
        two.TwoLists.setUp(self)
        self.bugs.sync()
        self.hackers.sync()

    def mine(self, **kw):
        return sorted((t['name'], t['list']) for t in
                      self.app.topics(mine=True, **kw))

    def test_my_threads_on_every_list(self):
        # nobody yet
        self.assertEqual(self.mine(), [])
        self.app.set_me('Bo@Example.org, hana@example.org')
        both = sorted([(two.name_of(two.PLAIN), 'pgsql-bugs'),
                       (two.name_of(two.H1), 'pgsql-hackers')])
        self.assertEqual(self.mine(), both)
        self.assertEqual(self.mine(list_name='pgsql-hackers'),
                         [b for b in both if b[1] == 'pgsql-hackers'])
        self.assertGreater(len(self.app.topics()), len(both))
        # what is new in them is what the tab alerts about
        self.assertEqual([t['new'] for t in self.app.topics(mine=True)],
                         [0, 0])

    def test_http(self):
        self.app.set_me('hana@example.org')
        srv = Server(self.app, '127.0.0.1', 0)
        base = 'http://127.0.0.1:%d' % srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def names(query):
            with urllib.request.urlopen(base + '/api/topics' + query,
                                        timeout=10) as f:
                return sorted(t['name'] for t in json.loads(f.read()))

        try:
            self.assertEqual(names('?mine=1'), [two.name_of(two.H1)])
            self.assertEqual(names('?mine=1&list=pgsql-bugs'), [])
            self.assertGreater(len(names('?mine=0')), 1)
            self.assertEqual(names(''), names('?mine=0'))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()
