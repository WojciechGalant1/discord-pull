"""Uruchamia testy integracyjne Workera (Node + node:sqlite) w ramach python unittest."""

from __future__ import annotations

import os
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "Wymagany Node.js")
class TestWorkerDedupSuite(unittest.TestCase):
    def test_worker_dedup_state_machine(self) -> None:
        script = os.path.join(os.path.dirname(__file__), "test_worker_dedup.mjs")
        proc = subprocess.run(
            ["node", script],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            self.fail(f"test_worker_dedup.mjs failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("ALL PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main()
