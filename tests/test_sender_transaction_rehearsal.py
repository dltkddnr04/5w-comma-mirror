import json
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "scripts/rehearse_webrtc_sender_transaction.py"


class SenderTransactionRehearsalTest(unittest.TestCase):
    def test_real_entry_point_runs_fake_root_transaction(self):
        result = subprocess.run(
            [sys.executable, str(ENTRY)], cwd=ROOT, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "offline-fake-root-only")
        self.assertEqual(report["static_compatibility"], "synthetic-only")
        for key in ("initial_install", "update", "interrupted_update_recovery", "explicit_rollback"):
            self.assertEqual(report[key], "pass")
        self.assertTrue(report["private_placeholder_preserved"])
        self.assertTrue(report["unrelated_files_preserved"])
        self.assertEqual(report["system_manager_invocations"], 0)
        self.assertFalse(report["release_eligible"])

    def test_entry_point_refuses_target_arguments(self):
        result = subprocess.run(
            [sys.executable, str(ENTRY), "--target", "/"], cwd=ROOT, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("unrecognized arguments", result.stderr)


if __name__ == "__main__":
    unittest.main()
