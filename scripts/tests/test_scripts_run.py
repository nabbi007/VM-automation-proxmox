"""Every program in scripts/ starts, the way the workflows and people run it.

  python3 scripts/<name>.py --help

must exit with 0, print the usage text and nothing on stderr. This catches what
the other tests cannot: they import the scripts and call main() directly, so a
script that only fails when started as a file (a missing "if __name__" block,
an import that needs the tests' sys.path) would pass them all.

Nothing is contacted: --help exits before any request.

Run from the repo root:  python3 -m unittest discover -s scripts/tests -v
"""

import os
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
# slack_alert.py has no command line: the other scripts import it.
LIBRARIES = {"slack_alert.py"}
PROGRAMS = sorted(p for p in SCRIPTS.glob("*.py") if p.name not in LIBRARIES)


class ScriptsRun(unittest.TestCase):
    def test_every_script_prints_its_help(self):
        self.assertGreaterEqual(len(PROGRAMS), 10)
        # No tokens and no PYTHONPATH: a script must find its own imports.
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT")}
        for path in PROGRAMS:
            with self.subTest(script=path.name):
                result = subprocess.run(
                    [sys.executable, str(path), "--help"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env=env,
                    cwd=SCRIPTS.parent,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.startswith(f"usage: {path.name} "), result.stdout[:200])
                self.assertEqual(result.stderr, "")

    def test_a_wrong_option_is_a_usage_error_not_a_crash(self):
        for path in PROGRAMS:
            with self.subTest(script=path.name):
                result = subprocess.run(
                    [sys.executable, str(path), "--no-such-option"], capture_output=True, text=True, timeout=60
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage: ", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_libraries_have_no_command_line(self):
        for name in LIBRARIES:
            self.assertNotIn("__main__", (SCRIPTS / name).read_text(encoding="utf-8"), name)


if __name__ == "__main__":
    unittest.main()
