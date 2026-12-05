"""Patch parsing.  Run with: python3 -m unittest discover -s tests"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import GOOD_DIFF, PATCH_V1, PATCH_V2           # noqa: E402
from pgthreads.patch import (check_hunks, compare_patchsets,  # noqa: E402
                             message_file, parse_patch)


class ParseTest(unittest.TestCase):
    def test_format_patch(self):
        p = parse_patch(PATCH_V1)
        self.assertEqual(p['meta']['subject'], 'Fix the off-by-one in foo()')
        self.assertEqual(p['meta']['from'], 'Jürgen <j@example.org>')
        self.assertEqual(p['message'][0], 'Fix the off-by-one in foo()')
        self.assertEqual(p['message'][-1], 'Reported-by: Someone <s@example.org>')
        self.assertNotIn(' src/foo.c | 5 +++--', p['message'])
        self.assertEqual([f['path'] for f in p['files']],
                         ['src/foo.c', 'src/new.c'])

    def test_line_numbers_and_counts(self):
        foo, new = parse_patch(PATCH_V1)['files']
        self.assertEqual((foo['additions'], foo['deletions']), (3, 2))
        lines = foo['hunks'][0]['lines']
        self.assertEqual(lines[0], [' ', 10, 10, '\tint\t\ti;'])
        self.assertEqual(lines[2], ['-', 12, None, '\tfor (i = 0; i < n - 1; i++)'])
        self.assertEqual(lines[4], ['+', None, 13, '\tfor (i = 0; i < n; i++)'])
        # a removed line that starts with "-- " must stay inside the hunk
        self.assertEqual(lines[7], ['-', 15, None, '-- not a file header, just a removed line'])
        self.assertEqual(lines[8], ['+', None, 16, '-- and its replacement'])
        self.assertEqual(lines[-1], [' ', 17, 18, '}'])

    def test_new_file_and_signature(self):
        new = parse_patch(PATCH_V1)['files'][1]
        self.assertEqual(new['status'], 'added')
        self.assertIsNone(new['old_path'])
        kinds = [l[0] for l in new['hunks'][0]['lines']]
        # the mail signature "-- " after the last hunk is not a removed line
        self.assertEqual(kinds, ['+', '+', '\\'])
        self.assertEqual(new['deletions'], 0)

    def test_plain_diff_rename_delete(self):
        p = parse_patch(
            '--- a/x.c\t2026-01-01\n+++ b/x.c\t2026-01-02\n@@ -1 +1 @@\n-a\n+b\n'
            'diff --git a/old.c b/new.c\nsimilarity index 90%\n'
            'rename from old.c\nrename to new.c\n'
            'diff --git a/gone.c b/gone.c\ndeleted file mode 100644\n'
            '--- a/gone.c\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-bye\n')
        self.assertEqual([(f['path'], f['status']) for f in p['files']],
                         [('x.c', 'modified'), ('new.c', 'renamed'),
                          ('gone.c', 'deleted')])
        self.assertEqual(p['files'][1]['old_path'], 'old.c')
        self.assertEqual(p['message'], [])


class CompareTest(unittest.TestCase):
    @staticmethod
    def as_set(text):
        p = parse_patch(text)
        return [{'files': [message_file(p['message'])] + p['files']}]

    def test_two_versions(self):
        c = compare_patchsets(self.as_set(PATCH_V1), self.as_set(PATCH_V2))
        self.assertEqual([f['path'] for f in c['files']], ['src/foo.c'])
        changed = [(l[0], l[3]) for l in c['files'][0]['hunks'][0]['lines']
                   if l[0] != ' ']
        self.assertEqual(changed, [
            ('+', '+\tint\t\tj = 0;'),
            ('-', '+\tfor (i = 0; i < n; i++)'),
            ('+', '+\tfor (i = j; i < n; i++)')])
        # same message and same new.c in both
        self.assertEqual(c['unchanged'], 2)
        same = compare_patchsets(self.as_set(PATCH_V1), self.as_set(PATCH_V1))
        self.assertEqual(same['files'], [])


class CheckHunksTest(unittest.TestCase):
    def test_whole_patches_pass(self):
        self.assertIsNone(check_hunks(parse_patch(PATCH_V1)))
        self.assertIsNone(check_hunks(parse_patch(GOOD_DIFF)))

    def test_a_cut_patch_is_named(self):
        cut = PATCH_V1[:PATCH_V1.index('+\tfor (i = 0; i < n; i++)')]
        self.assertIn('cut off or damaged', check_hunks(parse_patch(cut)))
        short = GOOD_DIFF.replace('@@ -1,2 +1,3 @@', '@@ -1,4 +1,5 @@')
        self.assertIn('should have 4 old and 5 new',
                      check_hunks(parse_patch(short)))


if __name__ == '__main__':
    unittest.main()
