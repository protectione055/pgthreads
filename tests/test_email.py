"""Drafting a reply from picked comments, and knowing what was already sent.

Run with: python3 -m unittest discover -s tests
"""

import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import (BUG_FORM, NEW_BUG, PATCH_V1, PATCH_V2,   # noqa: E402
                     MailBase, flat, thread_html)
from pgthreads import tools                                 # noqa: E402
from pgthreads.app import MAIL_SET, mail_text, sender_addr  # noqa: E402
from pgthreads.patch import COMMIT_MSG, Error               # noqa: E402
from pgthreads.server import Server                         # noqa: E402
from pgthreads.store import StoreError                      # noqa: E402

BUG = 'bug-19999'
ME = 'Shihao Zhong'
V1_MAIL = 'v1-mail@example.org'
V2_MAIL = 'v2-mail@example.org'


def stamp(offset):
    """An archive date string that many seconds from now (UTC)."""
    return time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(time.time() +
                                                           offset))


class EmailBase(MailBase):
    """BUG #19999: a report, then Tom posts v1 and v2 of a patch."""

    def setUp(self):
        MailBase.setUp(self)
        self.src.sync()
        self.fetch.pages['/message-id/attachment/300001/v1-0001-fix.patch'] \
            = PATCH_V1
        self.fetch.pages['/message-id/attachment/300002/v2-0001-fix.patch'] \
            = PATCH_V2
        self.mails = [
            (NEW_BUG, 'PG Bug reporting form <noreply(at)postgresql(dot)org>',
             '2026-12-04 09:15:00', BUG_FORM, []),
            (V1_MAIL, 'Tom Example <tom(at)example(dot)org>',
             '2026-12-04 10:00:00', 'Here is a fix.',
             [(300001, 'v1-0001-fix.patch')]),
            (V2_MAIL, 'Tom Example <tom(at)example(dot)org>',
             '2026-12-04 11:00:00', 'v2 attached.',
             [(300002, 'v2-0001-fix.patch')]),
        ]
        self.publish()
        # I post from this address; the list knows me as ME
        self.app.set_me('z@example.org')
        self.app.store.set_settings({'list_name': ME})

    def publish(self):
        self.fetch.pages[flat(NEW_BUG)] = thread_html(
            'BUG #19999: it crashes', self.mails)
        self.src.refresh(BUG)

    def mail_arrives(self, body, sender='shihao zhong <z(at)example(dot)org>',
                     offset=3600):
        """A new mail shows up in the archive and the thread is refreshed."""
        self.mails.append(('new-%d@example.org' % len(self.mails), sender,
                           stamp(offset), body, []))
        self.publish()
        self.app.activity(BUG)          # what the page does after a refresh
        return len(self.mails)

    def say(self, body, **where):
        t = self.app.post_comment(BUG, body, ME, **where)
        return t['comments'][0]['id']

    def comment(self, cid):
        return next(c for t in self.app.store.threads(BUG)
                    for c in t['comments'] if c['id'] == cid)

    def unsent(self, set_id=None):
        return {r['body']: r for r in self.app.email(BUG, set_id)['unsent']}


class PickTest(EmailBase):
    def test_what_is_picked_by_default(self):
        general = self.say('general remark')
        self.say('line 14 remark', file='src/foo.c', line=14)
        out = self.app.post_review(
            BUG, None, {'name': 'bot', 'model': 'm1'}, 'Looks fine overall.',
            [{'file': 'src/foo.c', 'line': 13, 'body': 'agent inline'}],
            force_kind='agent')
        self.say('old remark', set_id='v1', file='src/foo.c', line=13)
        done = self.app.post_comment(BUG, 'resolved remark', ME,
                                     file='src/new.c', line=1)
        self.app.resolve(done['id'], True, ME)
        self.app.reply(out['thread_ids'][0], 'I agree with the agent.', ME)

        e = self.app.email(BUG)
        self.assertEqual((e['set'], e['local'], e['draft'], e['sent']),
                         ('v2', False, None, []))
        self.assertEqual(e['reply'], {
            'n': 3, 'name': 'Tom Example', 'date': '2026-12-04 11:00:00',
            'msgid': V2_MAIL, 'subject': 'Re: BUG #19999: it crashes',
            'url': 'https://www.postgresql.org/message-id/'
                   'v2-mail%40example.org'})
        # in the order a reply takes them up: remarks on the whole set, the
        # patch from top to bottom, then other versions
        self.assertEqual([r['body'] for r in e['unsent']], [
            'general remark', 'Looks fine overall.', 'agent inline',
            'I agree with the agent.', 'line 14 remark', 'resolved remark',
            'old remark'])
        self.assertEqual({r['body']: (r['checked'], r['why'])
                          for r in e['unsent']}, {
            'general remark': (True, None),
            'line 14 remark': (True, None),
            'I agree with the agent.': (True, None),
            'Looks fine overall.': (False, 'agent comment'),
            'agent inline': (False, 'agent comment'),
            'resolved remark': (False, 'resolved'),
            'old remark': (False, 'on v1, now v2')})
        rows = {r['body']: r for r in e['unsent']}
        self.assertEqual((rows['line 14 remark']['where'],
                          rows['line 14 remark']['snippet']),
                         ('src/foo.c:14', '\tfor (i = j; i < n; i++)'))
        self.assertEqual(rows['general remark']['comment_id'], general)
        self.assertEqual(rows['general remark']['where'], 'general')

        # seen from v1, the roles of the two versions swap
        v1 = self.unsent('v1')
        self.assertEqual((v1['old remark']['checked'],
                          v1['line 14 remark']['why']),
                         (True, 'on v2, now v1'))
        self.assertEqual(self.app.email(BUG, 'v1')['reply']['msgid'], V1_MAIL)

    def test_a_local_patch_answers_the_last_mail(self):
        self.app.submit_patch(BUG, 'v3-0001-alt.patch', PATCH_V1, 'bot')
        e = self.app.email(BUG)
        self.assertEqual((e['set'], e['local'], e['reply']['n']),
                         ('local-1', True, 3))
        with self.assertRaises(Error):
            self.app.email(BUG, 'v9')
        with self.assertRaises(Error):
            self.app.email('bug-1')

    def test_older_comments_on_mails_are_offered_unpicked(self):
        self.app.store.add_thread(
            BUG, {'set_id': MAIL_SET, 'file': 'mail/02-tom-example.txt',
                  'line': 6, 'line_text': 'Here is a fix.'},
            'Which branch?', {'name': ME, 'kind': 'human', 'model': None})
        row = self.unsent()['Which branch?']
        self.assertEqual((row['checked'], row['why'], row['where']),
                         (False, 'comment on a mail', 'mail #2'))
        d = self.app.email_draft(BUG, None, [row['comment_id']])
        self.assertIn('About mail #2:\n\n> Here is a fix.\n\nWhich branch?',
                      d['body'])


class DraftTest(EmailBase):
    def test_the_text(self):
        a = self.say('Thanks for the patch.')
        c = self.say('This reads past the end\nwhen n is 0.',
                     file='src/foo.c', line=14)
        b = self.say('Why not size_t?', file='src/foo.c', line=11)
        d = self.app.email_draft(BUG, 'v2', [c, a, b])
        self.assertEqual(d['body'], '\n'.join([
            'Hi,',
            '',
            'Thanks for the patch.',
            '',
            '> +++ b/src/foo.c',
            '> @@ -10,8 +10,10 @@ foo(int n)',
            '>  \tint\t\ti;',
            '> +\tint\t\tj = 0;',
            '',
            'Why not size_t?',
            '',
            '>',
            '> -\tfor (i = 0; i < n - 1; i++)',
            '> +\t/* visit every entry */',
            '> +\tfor (i = j; i < n; i++)',
            '',
            'This reads past the end',
            'when n is 0.',
            '',
            'Thanks,',
            'Shihao Zhong',
            '']))
        self.assertEqual((d['subject'], d['reply_to'], d['reply_n'],
                          d['status'], d['comment_ids'], d['set_id']),
                         ('Re: BUG #19999: it crashes', V2_MAIL, 3, 'open',
                          sorted([a, b, c]), 'v2'))
        self.assertEqual(d['reply_url'], 'https://www.postgresql.org/'
                         'message-id/v2-mail%40example.org')
        self.assertEqual(self.app.email(BUG)['draft']['id'], d['id'])
        self.assertEqual(self.comment(a)['draft_id'], d['id'])
        self.assertIsNone(self.comment(a)['sent_at'])

    def test_neighbouring_lines_are_quoted_once(self):
        ids = [self.say('Second remark.', file='src/foo.c', line=14),
               self.say('First remark.', file='src/foo.c', line=13)]
        body = self.app.email_draft(BUG, 'v2', ids)['body']
        self.assertIn('> +\t/* visit every entry */\n\nFirst remark.\n\n'
                      '> +\tfor (i = j; i < n; i++)\n\nSecond remark.', body)
        for once in ('visit every entry', '+++ b/src/foo.c', '@@ -10,8'):
            self.assertEqual(body.count(once), 1, once)

    def test_other_places(self):
        ids = [
            self.say('Say which branches.', file=COMMIT_MSG, line=3),
            self.say('Message is fine.', file=COMMIT_MSG),
            self.say('Needs a test.', file='src/new.c'),
            self.say('Removed line.', file='src/foo.c', side='old', line=12),
            self.say('Was this in v1 on purpose?', set_id='v1',
                     file='src/foo.c', line=13),
            self.say('v1 as a whole was simpler.', set_id='v1'),
        ]
        reply = self.app.reply(
            self.app.store.threads(BUG)[2]['id'], 'Agent adds a point.',
            {'name': 'bot', 'kind': 'agent'})['comments'][1]['id']
        body = self.app.email_draft(BUG, 'v2', ids + [reply])['body']
        self.assertIn('About the commit message:\n\nMessage is fine.', body)
        self.assertIn('> Fix the off-by-one in foo()\n>\n'
                      '> The loop stopped one entry early.\n\n'
                      'Say which branches.', body)
        self.assertIn('> +++ b/src/new.c\n\nNeeds a test.\n\n'
                      'Agent adds a point.', body)
        self.assertIn('> -\tfor (i = 0; i < n - 1; i++)\n\nRemoved line.',
                      body)
        # the other version comes last, under its own heading, and quotes
        # its own text
        tail = body[body.index('About v1:'):]
        self.assertEqual(tail, '\n'.join([
            'About v1:', '', 'v1 as a whole was simpler.', '',
            '> +++ b/src/foo.c',
            '> @@ -10,8 +10,9 @@ foo(int n)',
            '>',
            '> -\tfor (i = 0; i < n - 1; i++)',
            '> +\t/* visit every entry */',
            '> +\tfor (i = 0; i < n; i++)',
            '', 'Was this in v1 on purpose?', '', 'Thanks,', ME, '']))
        self.assertLess(body.index('Removed line.'), body.index('About v1:'))
        self.assertLess(body.index('Say which branches.'),
                        body.index('> +++ b/src/foo.c'))

    def test_what_cannot_be_drafted(self):
        a = self.say('one comment that is here')
        for bad in ([], None, 'all', [True], [a, 'x'], [a, 9999]):
            with self.assertRaises(Error):
                self.app.email_draft(BUG, None, bad)
        with self.assertRaises(Error):
            self.app.email_draft(BUG, 'v9', [a])
        self.assertEqual(self.app.store.drafts(BUG, ('open', 'sent',
                                                     'discarded',
                                                     'replaced')), [])
        self.assertIsNone(self.app.email(BUG)['draft'])

    def test_one_open_draft_per_bug(self):
        a = self.say('first comment of two')
        b = self.say('second comment of two')
        d1 = self.app.email_draft(BUG, None, [a])
        d2 = self.app.email_draft(BUG, None, [a, b])
        self.assertEqual(self.app.store.draft(d1['id'])['status'],
                         'replaced')
        self.assertEqual(self.app.email(BUG)['draft']['id'], d2['id'])
        self.assertEqual(self.comment(a)['draft_id'], d2['id'])
        d = self.app.email_discard(d2['id'])
        self.assertEqual(d['status'], 'discarded')
        self.assertIsNone(self.app.email(BUG)['draft'])
        self.assertIsNone(self.comment(a)['draft_id'])
        self.assertTrue(self.unsent()['first comment of two']['checked'])
        with self.assertRaises(StoreError):
            self.app.email_discard(9999)


class SentTest(EmailBase):
    def three(self):
        a = self.say('Thanks for the patch, it fixes the crash for me.')
        b = self.say('This reads past the end of the array\nwhen n is 0.',
                     file='src/foo.c', line=14)
        c = self.say('Please use size_t for the counter here.',
                     file='src/foo.c', line=11)
        return a, b, c

    def test_only_what_is_in_the_mail_counts_as_sent(self):
        a, b, c = self.three()
        d = self.app.email_draft(BUG, None, [a, b, c])
        self.assertEqual(self.app.detect_sent(BUG), 0)
        # the mail client wrapped the lines and the third comment was
        # rewritten before sending
        n = self.mail_arrives(
            'Hi,\n\nThanks for the patch, it fixes the\ncrash for me.\n\n'
            '> +\tfor (i = j; i < n; i++)\n\n'
            'This reads past the end of the\narray when n is 0.\n\n'
            'Could the counter be a size_t?\n\nThanks,\nShihao')
        self.assertEqual(n, 4)
        for cid in (a, b):
            row = self.comment(cid)
            self.assertEqual((row['sent_n'], row['sent_mail']),
                             (4, 'new-3@example.org'))
            self.assertIsNotNone(row['sent_at'])
        self.assertIsNone(self.comment(c)['sent_at'])
        self.assertEqual(self.app.store.draft(d['id'])['status'], 'sent')

        e = self.app.email(BUG)
        self.assertIsNone(e['draft'])
        self.assertEqual([r['comment_id'] for r in e['unsent']], [c])
        self.assertTrue(e['unsent'][0]['checked'])
        self.assertIsNone(e['unsent'][0]['draft_id'])
        self.assertEqual(sorted((r['comment_id'], r['sent_n'])
                                for r in e['sent']), [(a, 4), (b, 4)])
        # the next draft cannot take what already went out
        with self.assertRaises(Error) as cm:
            self.app.email_draft(BUG, None, [a, c])
        self.assertIn('not an unsent comment', str(cm.exception))
        body = self.app.email_draft(BUG, None, [c])['body']
        self.assertIn('Please use size_t', body)
        self.assertNotIn('Thanks for the patch', body)

    def test_a_reply_written_after_sending_is_new(self):
        a, b, c = self.three()
        self.app.email_draft(BUG, None, [a, b, c])
        self.mail_arrives('Thanks for the patch, it fixes the crash for me.'
                          '\n\nThis reads past the end of the array when n '
                          'is 0.\n\nPlease use size_t for the counter here.')
        self.assertEqual(self.app.email(BUG)['unsent'], [])
        tid = next(t['id'] for t in self.app.store.threads(BUG)
                   if t['comments'][0]['id'] == b)
        self.app.reply(tid, 'Also happens with n = 1, I checked.', ME)
        rows = self.app.email(BUG)['unsent']
        self.assertEqual([(r['body'], r['checked']) for r in rows],
                         [('Also happens with n = 1, I checked.', True)])
        body = self.app.email_draft(BUG, None, [rows[0]['comment_id']])['body']
        self.assertIn('> +\tfor (i = j; i < n; i++)\n\n'
                      'Also happens with n = 1, I checked.', body)
        self.assertNotIn('This reads past the end', body)

    def test_what_does_not_count_as_sent(self):
        a, b, c = self.three()
        short = self.say('+1')
        never = self.say('A comment I keep for myself for now.')
        text = ('Thanks for the patch, it fixes the crash for me.\n\n'
                'This reads past the end of the array when n is 0.\n\n'
                'Please use size_t for the counter here.\n\n+1\n\n'
                'A comment I keep for myself for now.')
        # a mail of mine from before the draft: I cannot have sent the draft
        self.mail_arrives(text, offset=-7200)
        d = self.app.email_draft(BUG, None, [a, b, c, short])
        self.app.activity(BUG)
        # somebody else quoting the same words
        self.mail_arrives(text, sender='Tom Example <tom(at)example(dot)org>')
        # a mail of mine that says something else
        self.mail_arrives('I will look at this next week.')
        for cid in (a, b, c, short, never):
            self.assertIsNone(self.comment(cid)['sent_at'], cid)
        self.assertEqual(self.app.store.draft(d['id'])['status'], 'open')
        self.assertEqual(self.comment(a)['draft_id'], d['id'])

        # now my mail with the draft arrives
        self.mail_arrives(text)
        for cid in (a, b, c):
            self.assertEqual(self.comment(cid)['sent_n'], 7)
        # two characters could be anything, and "never" was not in a draft
        self.assertIsNone(self.comment(short)['sent_at'])
        self.assertIsNone(self.comment(never)['sent_at'])
        self.assertEqual(sorted(self.unsent()),
                         ['+1', 'A comment I keep for myself for now.'])

    def test_a_discarded_draft_is_not_watched(self):
        a, b, c = self.three()
        d = self.app.email_draft(BUG, None, [a])
        self.app.email_discard(d['id'])
        self.mail_arrives('Thanks for the patch, it fixes the crash for me.')
        self.assertIsNone(self.comment(a)['sent_at'])

    def test_a_replaced_draft_is_still_watched(self):
        # I sent the first draft, then made a second before syncing
        a, b, c = self.three()
        self.app.email_draft(BUG, None, [a])
        d2 = self.app.email_draft(BUG, None, [b])
        self.mail_arrives('Thanks for the patch, it fixes the crash for me.')
        self.assertEqual(self.comment(a)['sent_n'], 4)
        self.assertIsNone(self.comment(b)['sent_at'])
        self.assertEqual(self.app.store.draft(d2['id'])['status'], 'open')

    def test_names_and_addresses_as_the_archive_shows_them(self):
        a = self.say('Please CC bob.smith@example.org on the next version.')
        self.app.email_draft(BUG, None, [a])
        self.mail_arrives(
            '> Please CC bob(dot)smith(at)example(dot)org on the\n'
            '> next version.', sender='"Zhong, S." <Z(at)Example(dot)org>')
        self.assertEqual(self.comment(a)['sent_n'], 4)
        self.assertEqual(mail_text('> a(at)b(dot)c  and\n>> more\n'),
                         'a@b.c and more')

    def test_with_an_address_only_that_address_is_me(self):
        a, b, c = self.three()
        self.app.set_me('Z@Example.org')
        self.app.email_draft(BUG, None, [a, b, c])
        text = ('Thanks for the patch, it fixes the crash for me.\n\n'
                'This reads past the end of the array when n is 0.\n\n'
                'Please use size_t for the counter here.')
        # same name, another address: a namesake, not me
        self.mail_arrives(text,
                          sender='Shihao Zhong <other(at)example(dot)org>')
        for cid in (a, b, c):
            self.assertIsNone(self.comment(cid)['sent_at'])
        # my address under another display name is me
        self.mail_arrives(text, sender='"Zhong, S." <z(at)example(dot)org>')
        for cid in (a, b, c):
            self.assertEqual(self.comment(cid)['sent_n'], 5)

    def test_any_of_my_addresses(self):
        a, b, c = self.three()
        self.app.set_me('z@example.org, work@corp.example.com')
        self.app.email_draft(BUG, None, [a])
        self.mail_arrives('Thanks for the patch, it fixes the crash for me.',
                          sender='work(at)corp(dot)example(dot)com')
        self.assertEqual(self.comment(a)['sent_n'], 4)

    def test_without_an_address_nothing_is_marked(self):
        # a name alone does not say whose mail it is
        a, b, c = self.three()
        self.app.set_me('')
        self.app.store.set_settings({'list_name': ME})
        self.app.email_draft(BUG, None, [a])
        self.mail_arrives('Thanks for the patch, it fixes the crash for me.',
                          sender='Shihao Zhong <z(at)example(dot)org>')
        self.assertIsNone(self.comment(a)['sent_at'])
        # the address arrives later: the open draft is looked at again
        self.app.set_me('z@example.org')
        self.app.activity(BUG)
        self.assertEqual(self.comment(a)['sent_n'], 4)

    def test_who_i_am(self):
        self.app.set_me('')
        self.assertEqual(self.app.me(), {'email': '', 'name': ''})
        # no account, no user name: the address, and the name the list
        # shows for it
        self.assertEqual(self.app.set_me('  Tom@Example.org '),
                         {'email': 'tom@example.org', 'name': 'Tom Example'})
        self.assertEqual(self.app.set_me('c@d.org ;A@b.org'),
                         {'email': 'a@b.org, c@d.org', 'name': ''})
        self.assertEqual(self.app.set_me(None), {'email': '', 'name': ''})
        for bad in ('not an address', 'a@b', 'a(at)b(dot)org',
                    'a@b.org, nope', 5,
                    ', '.join('u%d@b.org' % k for k in range(6))):
            with self.assertRaises(Error):
                self.app.set_me(bad)
        self.assertEqual(self.app.me(), {'email': '', 'name': ''})
        self.assertEqual([sender_addr(x) for x in (
            'A B <a(dot)b(at)c(dot)org>', 'hi(at)joel(dot)id',
            '"X, Y" <X(at)Y(dot)Z>', 'PG Bug reporting form', '', None)],
            ['a.b@c.org', 'hi@joel.id', 'x@y.z', '', '', ''])

    def test_my_name_comes_from_the_list(self):
        self.app.set_me('new@example.org')
        # a user name saved by an earlier version is not used for anything
        self.app.store.set_settings({'name': 'root'})
        self.assertEqual(self.app.me()['name'], '')
        a = self.say('A first comment, long enough to be matched.')
        # unknown to the list so far: comments are by "you", the draft has
        # no name under it
        t = self.app.post_comment(BUG, 'no author given', None)
        self.assertEqual((t['comments'][0]['author'],
                          t['comments'][0]['author_kind']), ('you', 'human'))
        self.assertTrue(self.app.email_draft(BUG, None, [a])['body']
                        .endswith('\n\nThanks,\n'))
        self.mail_arrives('Hello all.',
                          sender='New Person <new(at)example(dot)org>')
        self.assertEqual(self.app.me()['name'], 'New Person')
        t = self.app.post_comment(BUG, 'no author given', '')
        self.assertEqual(t['comments'][0]['author'], 'New Person')
        self.assertTrue(self.app.email_draft(BUG, None, [a])['body']
                        .endswith('\n\nThanks,\nNew Person\n'))
        # an agent still has to say who it is
        with self.assertRaises(StoreError):
            self.app.post_comment(BUG, 'x', None, force_kind='agent')

    def test_by_hand(self):
        a, b, c = self.three()
        d = self.app.email_draft(BUG, None, [a, b])
        out = self.app.email_mark(draft_id=d['id'])
        self.assertEqual(out['status'], 'sent')
        for cid in (a, b):
            row = self.comment(cid)
            self.assertIsNotNone(row['sent_at'])
            self.assertIsNone(row['sent_n'])        # no mail to point at
        self.assertEqual(sorted(self.unsent()),
                         ['Please use size_t for the counter here.'])
        # one comment, both ways
        self.app.email_mark(comment_ids=[c])
        self.assertEqual(self.app.email(BUG)['unsent'], [])
        self.app.email_mark(comment_ids=[a, c], sent=False)
        self.assertEqual(len(self.app.email(BUG)['unsent']), 2)
        self.assertIsNotNone(self.comment(b)['sent_at'])
        for bad in (dict(), dict(comment_ids=[]), dict(comment_ids='1'),
                    dict(comment_ids=[True]),
                    dict(draft_id=d['id'], sent=False)):
            with self.assertRaises(Error):
                self.app.email_mark(**bad)
        with self.assertRaises(StoreError):
            self.app.email_mark(draft_id=9999)

    def test_a_mail_seen_first_keeps_its_place(self):
        a, b, c = self.three()
        self.app.email_draft(BUG, None, [a])
        self.mail_arrives('Thanks for the patch, it fixes the crash for me.')
        self.mail_arrives('As I said: Thanks for the patch, it fixes the '
                          'crash for me.')
        self.assertEqual(self.comment(a)['sent_n'], 4)


class AgentAndHttpTest(EmailBase):
    def call(self, name, ok=True, **args):
        r = tools.handle(self.app, {
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': name, 'arguments': args}})['result']
        self.assertEqual(r['isError'], not ok, r['content'][0]['text'])
        return r['content'][0]['text']

    def test_agent_reads_the_draft_and_changes_nothing(self):
        text = self.call('get_email_draft', ok=False, topic='19999')
        self.assertIn('no open mail draft', text)
        a = self.say('Thanks for the patch, it fixes the crash for me.')
        d = self.app.email_draft(BUG, None, [a])
        rev = self.app.rev()
        text = self.call('get_email_draft', topic='19999')
        self.assertIn('Subject: Re: BUG #19999: it crashes\n'
                      'In-Reply-To: <v2-mail@example.org>\n\nHi,\n\n'
                      'Thanks for the patch, it fixes the crash for me.',
                      text)
        self.assertEqual(self.app.rev(), rev)
        self.assertIsNone(self.comment(a)['sent_at'])
        self.assertEqual(self.app.store.draft(d['id'])['status'], 'open')
        rows = json.loads(self.call('get_topic', topic=BUG))[
            'comment_threads']
        self.assertFalse(rows[0]['comments'][0]['sent_to_list'])
        self.app.email_mark(draft_id=d['id'])
        rows = json.loads(self.call('get_topic', topic=BUG))[
            'comment_threads']
        self.assertTrue(rows[0]['comments'][0]['sent_to_list'])

    def test_http(self):
        a = self.say('Thanks for the patch, it fixes the crash for me.')
        srv = Server(self.app, '127.0.0.1', 0)
        base = 'http://127.0.0.1:%d' % srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def req(path, body=None):
            data = json.dumps(body).encode() if body is not None else None
            r = urllib.request.Request(base + path, data=data, headers={
                'Content-Type': 'application/json'} if data else {})
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode())

        try:
            code, e = req('/api/email?topic=' + BUG)
            self.assertEqual((code, e['set'], len(e['unsent'])),
                             (200, 'v2', 1))
            code, out = req('/api/email/draft', {
                'topic': BUG, 'comment_ids': [], 'author': ME})
            self.assertEqual(code, 400)
            code, d = req('/api/email/draft', {
                'topic': BUG, 'comment_ids': [a], 'author': ME})
            self.assertEqual((code, d['status']), (200, 'open'))
            code, out = req('/api/email/mark', {'draft_id': d['id']})
            self.assertEqual((code, out['status']), (200, 'sent'))
            code, act = req('/api/activity?topic=' + BUG)
            self.assertIsNotNone(act['threads'][0]['comments'][0]['sent_at'])
            code, out = req('/api/email/mark', {'comment_ids': [a],
                                                'sent': False})
            self.assertEqual(code, 200)
            code, d = req('/api/email/draft', {
                'topic': BUG, 'comment_ids': [a], 'author': ME})
            code, out = req('/api/email/discard', {'draft_id': d['id']})
            self.assertEqual((code, out['status']), (200, 'discarded'))
            self.assertEqual(req('/api/email/discard', {})[0], 400)
            code, me = req('/api/me', {'email': 'Tom@Example.org'})
            self.assertEqual((code, me), (200, {'name': 'Tom Example',
                                                'email': 'tom@example.org'}))
            self.assertEqual(req('/api/config')[1]['me'], me)
            self.assertEqual(req('/api/me', {'email': 'nope'})[0], 400)
            self.assertEqual(req('/api/config')[1]['me'], me)
            self.assertEqual(req('/api/email?topic=nope')[0], 404)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()
