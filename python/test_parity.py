"""Python / Node.js parity: both adapters must produce the SAME transcript on the shared vectors.

Runs ``node ../node/lifecycle-runner.mjs`` and compares its JSON with the Python runner's. Skipped
(loudly) only when ``node`` is not installed; the Python and Node suites each still run the vectors.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from lifecycle_runner import run_all

NODE_RUNNER = Path(__file__).resolve().parents[1] / "node" / "lifecycle-runner.mjs"


@unittest.skipIf(shutil.which("node") is None, "node is not installed: parity NOT checked")
class ParityTests(unittest.TestCase):
    def test_python_and_node_produce_identical_transcripts(self) -> None:
        completed = subprocess.run(  # noqa: S603 - fixed interpreter and script, no shell
            ["node", str(NODE_RUNNER)],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        node = json.loads(completed.stdout)
        python = json.loads(json.dumps(run_all()))
        self.assertEqual([s["name"] for s in node], [s["name"] for s in python])
        for left, right in zip(node, python, strict=True):
            self.assertEqual(left, right, left["name"])


if __name__ == "__main__":
    unittest.main()
