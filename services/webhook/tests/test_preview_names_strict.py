from __future__ import annotations

import unittest
from preview_names import pr_of_namespace, reap_targets

class TestPreviewNamesStrict(unittest.TestCase):
    def test_a_name_with_a_trailing_newline_or_a_non_ascii_digit_is_not_a_preview(self):
        self.assertIsNone(pr_of_namespace("grug-pr-5\n"))
        self.assertIsNone(pr_of_namespace("grug-pr-٥"))

    def test_reap_targets_leaves_a_lookalike_namespace_alone(self):
        self.assertEqual(reap_targets([{"namespace": "grug-pr-5\n", "age_hours": 1}], set()), [])

    def test_plain_preview_namespaces_keep_their_reading(self):
        self.assertEqual(pr_of_namespace("grug-pr-12"), 12)
        self.assertIsNone(pr_of_namespace("grug-pr-12a"))
        self.assertIsNone(pr_of_namespace("grug-pr-"))
        self.assertIsNone(pr_of_namespace("grug-pr-x"))
        self.assertIsNone(pr_of_namespace("grug"))
        self.assertIsNone(pr_of_namespace("kube-system"))
