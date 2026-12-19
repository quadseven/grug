import unittest
import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
import shepherd

class TestShepherdCheckStatus(unittest.TestCase):
    def test_a_startup_failure_is_failed(self):
        self.assertEqual(shepherd._normalize_check_status("startup_failure"), "failed")

    def test_a_stale_conclusion_is_failed(self):
        self.assertEqual(shepherd._normalize_check_status("stale"), "failed")

    def test_a_completed_run_with_startup_failure_is_not_pending(self):
        checks = shepherd.parse_ci_checks([{"name": "build", "status": "completed", "conclusion": "startup_failure"}], now=0)
        self.assertEqual(checks[0].status, "failed")

    def test_known_conclusions_keep_their_meaning(self):
        self.assertEqual(shepherd._normalize_check_status("success"), "passed")
        self.assertEqual(shepherd._normalize_check_status("neutral"), "passed")
        self.assertEqual(shepherd._normalize_check_status("skipped"), "passed")
        self.assertEqual(shepherd._normalize_check_status("failure"), "failed")
        self.assertEqual(shepherd._normalize_check_status("cancelled"), "failed")
        self.assertEqual(shepherd._normalize_check_status("timed_out"), "failed")
        self.assertEqual(shepherd._normalize_check_status(""), "pending")
        self.assertEqual(shepherd._normalize_check_status(None), "pending")
        self.assertEqual(shepherd._normalize_check_status("queued"), "pending")
