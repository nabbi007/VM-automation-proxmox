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
import workflow_shellcheck as script

try:
    import yaml

    HAVE_YAML = True
except ImportError:  # pragma: no cover
    HAVE_YAML = False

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

    @unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
    def test_run_steps(self):
        steps = list(script.run_steps(yaml.safe_load(WORKFLOW)))
        self.assertEqual(
            [(job, label, kind) for job, label, kind, _ in steps],
            [("one", "Uses the workflow default", "sh"), ("one", "Own shell", "bash"), ("two", "step 1", "bash")],
        )
        self.assertNotIn("${{", steps[1][3])

    @unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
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
        with (
            mock.patch.object(script.shutil, "which", return_value=shellcheck),
            mock.patch.dict("os.environ", {"STUB_LOG": str(self.log)}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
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

    @unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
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
        self.assertNotIn("${{", log)  # expressions never reach shellcheck
        self.assertNotIn("print(", log)  # the python step is not checked

    @unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
    def test_clean_workflows_pass(self):
        (self.workflows / "demo.yml").write_text(WORKFLOW.replace("echo BAD", "echo good"), encoding="utf-8")
        code, out, _ = self.run_script(self.stub())
        self.assertEqual(code, 0)
        self.assertIn("3 steps in 1 workflow files, no problems", out)

    @unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
    def test_files_and_jobs_that_are_not_mappings_are_skipped(self):
        (self.workflows / "demo.yml").write_text(WORKFLOW.replace("echo BAD", "echo good"), encoding="utf-8")
        (self.workflows / "list.yml").write_text("- not\n- a workflow\n", encoding="utf-8")
        (self.workflows / "odd.yaml").write_text(
            "jobs:\n  broken: just text\n  fine:\n    steps:\n      - run: echo BAD\n", encoding="utf-8"
        )
        code, out, _ = self.run_script(self.stub())
        # The odd files do not stop the run, and the one real step in them is still checked.
        self.assertEqual(code, 1)
        self.assertIn("odd.yaml: job 'fine', step 'step 1':", out)
        self.assertIn("problems in 1 of 4 steps in 3 workflow files", out)

    def test_without_pyyaml_says_how_to_install_it(self):
        (self.workflows / "demo.yml").write_text(WORKFLOW, encoding="utf-8")
        with mock.patch.dict(sys.modules, {"yaml": None}):  # "import yaml" then fails, as when it is not installed
            code, out, err = self.run_script(self.stub())
        self.assertEqual((code, out), (2, ""))
        self.assertIn("PyYAML is needed to read the workflows: pip install -r scripts/requirements.txt", err)
        self.assertFalse(self.log.exists())  # shellcheck was never started

    @unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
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
        for needed in (
            "fmt -check",
            "init -input=false -backend=false",
            ") validate",
            ") test\n",
            "-test-directory=tests/request",
            "unittest discover -s scripts/tests",
            "actionlint -shellcheck= -pyflakes= .github/workflows/*.yml",
            "scripts/workflow_shellcheck.py .github/workflows",
            "VM_E2E=require $(PYTHON) -m unittest scripts/tests/test_end_to_end.py",
            "ruff check scripts;",
            "ruff format --check --diff scripts;",
            "mypy;",
            "VM_E2E=require $(PYTHON) -m coverage run -m unittest discover -s scripts/tests;",
            "$(PYTHON) -m coverage html -q --fail-under=0;",
            "$(PYTHON) -m coverage report;",
            # The VM portal, in Go.
            "$(GO) vet ./...;",
            'unformatted="$$(gofmt -l $(GO_DIRS))";',
            "$(GO) test ./...;",
            "$(GO) run ./cmd/portal $(PORTAL_ARGS)",
            # The secret scan.
            "$(PYTHON) scripts/secret_scan.py",
        ):
            self.assertIn(needed, text)
        self.assertIn("\nGO_DIRS := cmd internal\n", text)
        # The Python portal is gone: nothing may still start or test it.
        self.assertNotIn("portal/app.py", text)
        self.assertNotIn("portal/tests", text)
        check = next(line for line in text.splitlines() if line.startswith("check:"))
        self.assertEqual(
            check.split(":")[1].split(),
            [
                "tf-fmt",
                "tf-init",
                "tf-validate",
                "tf-test",
                "tf-test-request",
                "py-test",
                "e2e",
                "go-vet",
                "go-fmt",
                "go-test",
                "actionlint",
                "shellcheck",
                "ruff",
                "mypy",
                "coverage",
                "secrets",
            ],
        )
        # Recipes must start with a tab, or make stops with "missing separator".
        self.assertNotRegex(text, r"(?m)^ +\S")

    @unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
    def test_ci_runs_make_check_on_every_pull_request(self):
        workflow = yaml.safe_load((WORKFLOWS / "terraform.yml").read_text(encoding="utf-8"))
        triggers = workflow[True]  # YAML reads the key "on" as true
        self.assertIn("pull_request", triggers)
        self.assertFalse(triggers["pull_request"])  # no "paths": every pull request
        job = workflow["jobs"]["make-check"]
        self.assertEqual(job["if"], "github.event_name == 'pull_request'")
        runs = [step.get("run", "") for step in job["steps"]]
        self.assertIn("make check", runs)
        # CI must not skip: every optional tool is checked before "make check".
        before = "\n".join(runs[: runs.index("make check")])
        for version in (
            "go version",
            "actionlint -version",
            "gitleaks version",
            "shellcheck --version",
            "ruff --version",
            "mypy --version",
            "python -m coverage --version",
        ):
            self.assertIn(version, before)
        self.assertIn("-r scripts/requirements-dev.txt", before)
        self.assertNotIn("secrets.", str(job))
        # Go for the VM portal is installed before "make check", at the version in go.mod.
        names = [step.get("run") or step.get("uses", "") for step in job["steps"]]
        setup_go = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/setup-go@"))
        self.assertLess(job["steps"].index(setup_go), names.index("make check"))
        self.assertEqual(setup_go["with"]["go-version-file"], "go.mod")

    @unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
    def test_ci_checks_the_go_portal_on_every_push_too(self):
        workflow = yaml.safe_load((WORKFLOWS / "terraform.yml").read_text(encoding="utf-8"))
        job = workflow["jobs"]["portal"]
        self.assertNotIn("if", job)
        runs = "\n".join(step.get("run", "") for step in job["steps"])
        for command in ("go vet ./...", "gofmt -l cmd internal", "go test ./..."):
            self.assertIn(command, runs)
        setup_go = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/setup-go@"))
        self.assertEqual(setup_go["with"]["go-version-file"], "go.mod")
        # Every push to main starts the workflow, so a change to the Go code does too.
        self.assertEqual(workflow[True]["push"], {"branches": ["main"]})  # YAML reads the key "on" as true
        self.assertNotIn("secrets.", str(job))

    def test_the_go_version_is_pinned(self):
        text = (REPO / "go.mod").read_text(encoding="utf-8")
        # A full version, like "go 1.26.8": CI installs exactly this one.
        self.assertRegex(text, r"(?m)^go \d+\.\d+\.\d+$")
        # Only the standard library: no modules to download, and none to trust.
        self.assertNotIn("require", re.sub(r"(?m)^\s*//.*$", "", text))
        self.assertFalse((REPO / "go.sum").exists())

    @unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
    def test_ci_uploads_the_coverage_report_even_when_make_check_failed(self):
        workflow = yaml.safe_load((WORKFLOWS / "terraform.yml").read_text(encoding="utf-8"))
        steps = workflow["jobs"]["make-check"]["steps"]
        names = [step.get("name") or step.get("run") for step in steps]
        upload = steps[names.index("Upload the coverage report")]
        self.assertGreater(names.index("Upload the coverage report"), names.index("make check"))
        self.assertTrue(upload["uses"].startswith("actions/upload-artifact@"))
        self.assertEqual(upload["if"], "${{ !cancelled() }}")
        self.assertEqual(upload["with"]["name"], "coverage-html")
        # The same directory that pyproject.toml tells coverage to write, and git ignores it.
        self.assertEqual(upload["with"]["path"], "htmlcov")
        self.assertIn("\n[tool.coverage.html]", (REPO / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn('\ndirectory = "htmlcov"\n', (REPO / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn("\nhtmlcov/\n", (REPO / ".gitignore").read_text(encoding="utf-8"))

    def test_coverage_measures_only_the_scripts_and_has_a_minimum(self):
        config = (REPO / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('\nsource = ["scripts"]\n', config)
        self.assertIn('\nomit = ["scripts/tests/*"]\n', config)
        self.assertIn("\nbranch = true\n", config)
        minimum = re.search(r"(?m)^fail_under = (\d+)$", config)
        self.assertIsNotNone(minimum)
        assert minimum is not None
        self.assertGreaterEqual(int(minimum.group(1)), 99)
        # Nothing is left out of the count: no excluded lines or files beyond the tests.
        self.assertNotRegex(config, r"exclude_lines|exclude_also|partial_branches")
        scripts = "".join(p.read_text(encoding="utf-8") for p in sorted((REPO / "scripts").glob("*.py")))
        self.assertNotIn("pragma: no cover", scripts)

    def test_ruff_and_mypy_check_all_of_scripts_with_pinned_versions(self):
        # Read as text: tomllib needs Python 3.11, and the scripts support 3.10.
        config = (REPO / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('\nfiles = ["scripts"]\n', config)
        # Nothing is left out: no excluded files and no rules or errors turned off.
        self.assertNotRegex(config, r"(?m)^\s*(extend-)?(exclude|ignore)\s*=|per-file-ignores|ignore_errors")
        pins = {}
        for line in (REPO / "scripts" / "requirements-dev.txt").read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#"):
                # "name==version", with or without "; python_version ..." after it.
                name, _, version = line.partition(";")[0].strip().partition("==")
                pins[name] = version
        self.assertEqual(sorted(pins), ["coverage", "mypy", "ruff", "types-PyYAML"])
        for name, version in pins.items():
            self.assertRegex(version, r"^\d+(\.\d+)+$", name)


if __name__ == "__main__":
    unittest.main()
