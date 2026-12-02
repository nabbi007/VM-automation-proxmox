"""Tests for workflow_shellcheck.py with a stub shellcheck.

The stub is a small shell script in a temp directory. No real shellcheck is
needed, and nothing is contacted.

Run from the repo root:  python3 -m unittest discover -s scripts/tests -v
"""

import contextlib
import io
import re
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import workflow_shellcheck as script  # noqa: E402

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github" / "workflows"

WORKFLOW = """\
name: demo
on: push
defaults:
  run:
    shell: sh
jobs:
  one:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Uses the workflow default
        run: echo one
      - name: Own shell
        shell: bash -o pipefail {0}
        run: |
          echo "${{ github.sha }}"
          echo BAD
      - name: Not a shell
        shell: python
        run: print("hello")
  two:
    runs-on: ubuntu-latest
    defaults:
      run:
        shell: bash
    steps:
      - run: echo two
"""

# Fails for a script that holds the word BAD, like shellcheck does for a problem.
STUB = """#!/bin/sh
script=$(cat)
printf '%s\\n---\\n%s\\n' "$*" "$script" >> "$STUB_LOG"
case "$script" in
  *BAD*) echo "-:2:1: warning: stub problem [SC0000]"; exit 1 ;;
esac
exit 0
"""


class Parts(unittest.TestCase):
    def test_shell_of_step_then_job_then_workflow_then_bash(self):
        job = {"defaults": {"run": {"shell": "sh"}}}
        workflow = {"defaults": {"run": {"shell": "pwsh"}}}
        self.assertEqual(script.shell_of({"shell": "python"}, job, workflow), "python")
        self.assertEqual(script.shell_of({}, job, workflow), "sh")
        self.assertEqual(script.shell_of({}, {}, workflow), "pwsh")
        self.assertEqual(script.shell_of({}, {}, {}), "bash")
        self.assertEqual(script.shell_of({}, {"defaults": None}, {"defaults": {"run": None}}), "bash")

    def test_dialect(self):
        self.assertEqual(script.dialect("bash"), "bash")
        self.assertEqual(script.dialect("bash -o pipefail {0}"), "bash")
        self.assertEqual(script.dialect("/bin/sh -e {0}"), "sh")
        for other in ("python", "pwsh", "cmd", "powershell", ""):
            self.assertIsNone(script.dialect(other))

    def test_expressions_become_placeholders_of_the_same_length(self):
        text = 'echo "${{ github.sha }}"\nx=${{ a\n || b }} $HOME ${VAR}'
        blank = script.blank_expressions(text)
        self.assertEqual(len(blank), len(text))
        self.assertNotIn("${{", blank)
        self.assertIn("$HOME ${VAR}", blank)
        self.assertEqual(blank.splitlines()[0], 'echo "' + "_" * 17 + '"')

    @unittest.skipIf(yaml is None, "PyYAML is not installed")
    def test_run_steps(self):
        steps = list(script.run_steps(yaml.safe_load(WORKFLOW)))
        self.assertEqual([(job, label, kind) for job, label, kind, _ in steps],
                         [("one", "Uses the workflow default", "sh"), ("one", "Own shell", "bash"),
                          ("two", "step 1", "bash")])
        self.assertNotIn("${{", steps[1][3])

    @unittest.skipIf(yaml is None, "PyYAML is not installed")
    def test_every_run_step_of_the_real_workflows_is_read(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            text = path.read_text(encoding="utf-8")
            found = list(script.run_steps(yaml.safe_load(text)))
            # Every step here uses bash, so every "run:" must be found.
            # "run: " with a value is a step; "run:" alone is under "defaults".
            self.assertEqual(len(found), len(re.findall(r"(?m)^ +(?:- )?run: ", text)), path.name)
            self.assertTrue(found, path.name)


class Run(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.workflows = self.tmp / "workflows"
        self.workflows.mkdir()
        self.log = self.tmp / "shellcheck.log"

    def stub(self) -> str:
        path = self.tmp / "shellcheck"
        path.write_text(STUB, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return str(path)

    def run_script(self, shellcheck):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(script.shutil, "which", return_value=shellcheck), \
                mock.patch.dict("os.environ", {"STUB_LOG": str(self.log)}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main([str(self.workflows)])
        return code, out.getvalue(), err.getvalue()

    def test_not_installed_prints_how_to_install_and_skips(self):
        (self.workflows / "demo.yml").write_text(WORKFLOW, encoding="utf-8")
        code, out, err = self.run_script(None)
        self.assertEqual(code, 0)
        self.assertIn("SKIPPED", out)
        self.assertIn("apt-get install shellcheck", out)
        self.assertIn("brew install shellcheck", out)
        self.assertEqual(err, "")

    @unittest.skipIf(yaml is None, "PyYAML is not installed")
    def test_problem_is_reported_with_file_job_and_step(self):
        (self.workflows / "demo.yml").write_text(WORKFLOW, encoding="utf-8")
        code, out, _ = self.run_script(self.stub())
        self.assertEqual(code, 1)
        self.assertIn("demo.yml: job 'one', step 'Own shell':", out)
        self.assertIn("stub problem [SC0000]", out)
        self.assertIn("problems in 1 of 3 steps in 1 workflow files", out)
        log = self.log.read_text(encoding="utf-8")
        self.assertIn(f"--shell sh --exclude {script.EXCLUDE}", log)
        self.assertIn(f"--shell bash --exclude {script.EXCLUDE}", log)
        self.assertNotIn("${{", log)       # expressions never reach shellcheck
        self.assertNotIn("print(", log)    # the python step is not checked

    @unittest.skipIf(yaml is None, "PyYAML is not installed")
    def test_clean_workflows_pass(self):
        (self.workflows / "demo.yml").write_text(WORKFLOW.replace("echo BAD", "echo good"), encoding="utf-8")
        code, out, _ = self.run_script(self.stub())
        self.assertEqual(code, 0)
        self.assertIn("3 steps in 1 workflow files, no problems", out)

    @unittest.skipIf(yaml is None, "PyYAML is not installed")
    def test_no_workflows_or_bad_yaml_is_an_error(self):
        code, _, err = self.run_script(self.stub())
        self.assertEqual(code, 2)
        self.assertIn("no workflow files", err)
        (self.workflows / "bad.yml").write_text("jobs: [unclosed", encoding="utf-8")
        code, _, err = self.run_script(self.stub())
        self.assertEqual(code, 2)
        self.assertIn("bad.yml is not valid YAML", err)


class MakeCheck(unittest.TestCase):
    """The Makefile and the CI job that runs it."""

    def test_makefile_runs_every_check(self):
        text = (REPO / "Makefile").read_text(encoding="utf-8")
        for needed in ("fmt -check", "init -input=false -backend=false", ") validate", ") test\n",
                       "-test-directory=tests/request", "unittest discover -s scripts/tests",
                       "actionlint -shellcheck= -pyflakes= .github/workflows/*.yml",
                       "scripts/workflow_shellcheck.py .github/workflows",
                       "VM_E2E=require $(PYTHON) -m unittest scripts/tests/test_end_to_end.py"):
            self.assertIn(needed, text)
        check = next(line for line in text.splitlines() if line.startswith("check:"))
        self.assertEqual(check.split(":")[1].split(),
                         ["tf-fmt", "tf-init", "tf-validate", "tf-test", "tf-test-request", "py-test",
                          "e2e", "actionlint", "shellcheck"])
        # Recipes must start with a tab, or make stops with "missing separator".
        self.assertNotRegex(text, r"(?m)^ +\S")

    @unittest.skipIf(yaml is None, "PyYAML is not installed")
    def test_ci_runs_make_check_on_every_pull_request(self):
        workflow = yaml.safe_load((WORKFLOWS / "terraform.yml").read_text(encoding="utf-8"))
        triggers = workflow[True]  # YAML reads the key "on" as true
        self.assertIn("pull_request", triggers)
        self.assertFalse(triggers["pull_request"])  # no "paths": every pull request
        job = workflow["jobs"]["make-check"]
        self.assertEqual(job["if"], "github.event_name == 'pull_request'")
        runs = [step.get("run", "") for step in job["steps"]]
        self.assertIn("make check", runs)
        # CI must not skip: both tools are checked before "make check".
        before = "\n".join(runs[:runs.index("make check")])
        self.assertIn("actionlint -version", before)
        self.assertIn("shellcheck --version", before)
        self.assertNotIn("secrets.", str(job))


if __name__ == "__main__":
    unittest.main()
