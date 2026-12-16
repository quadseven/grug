import unittest
import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
import lane_review_metrics

class TestLaneReviewRemovedLines(unittest.TestCase):
    def test_a_removed_line_is_numbered_from_its_hunk(self):
        file_obj = {"patch": "@@ -10,3 +10,2 @@\n a\n-b\n c", "deletions": 1}
        self.assertEqual(lane_review_metrics._removed_lines(file_obj), {11})

    def test_each_hunk_header_resets_the_old_line(self):
        file_obj = {"patch": "@@ -1,2 +1,1 @@\n-x\n y\n@@ -20,2 +19,3 @@\n p\n-q\n+r\n+s", "deletions": 2}
        self.assertEqual(lane_review_metrics._removed_lines(file_obj), {1, 21})

    def test_added_lines_and_no_newline_markers_move_no_old_line(self):
        added_only = {"patch": "@@ -5,2 +5,3 @@\n a\n+b\n c", "deletions": 0}
        self.assertEqual(lane_review_metrics._removed_lines(added_only), set())

        no_newline = {"patch": "@@ -3,1 +3,1 @@\n-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file", "deletions": 1}
        self.assertEqual(lane_review_metrics._removed_lines(no_newline), {3})

    def test_a_hunk_header_without_a_count_parses(self):
        file_obj = {"patch": "@@ -7 +7 @@\n-a\n+b", "deletions": 1}
        self.assertEqual(lane_review_metrics._removed_lines(file_obj), {7})

    def test_a_missing_patch_with_no_deletions_is_empty(self):
        file_obj = {"patch": None, "deletions": 0}
        self.assertEqual(lane_review_metrics._removed_lines(file_obj), set())

    def test_a_short_patch_raises(self):
        file_obj1 = {"patch": "@@ -1,1 +1,1 @@\n-a\n+b", "deletions": 2}
        with self.assertRaisesRegex(ValueError, "GitHub omitted part of a finding's file patch"):
            lane_review_metrics._removed_lines(file_obj1)

        file_obj2 = {"deletions": 3}
        with self.assertRaisesRegex(ValueError, "GitHub omitted part of a finding's file patch"):
            lane_review_metrics._removed_lines(file_obj2)
