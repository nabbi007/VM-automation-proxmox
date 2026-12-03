"""Tests for the secret scan: .gitleaks.toml, secret_scan.py, the CI job and the pre-commit hook.

Three kinds of tests:

- The files (.gitleaks.toml, the workflow, .pre-commit-config.yaml) are read
  and checked. These run everywhere.
- secret_scan.py is run with a stub gitleaks, a small shell script in a temp
  directory. These run everywhere too.
- The rules and allowlists are tried with the real gitleaks: a made-up token
  of each kind is written into a temp file and must be found, and the made-up
  values of the example files and the test fakes must not be reported. These
  are skipped if gitleaks is not installed, unless VM_GITLEAKS=require (set by
  the gitleaks job in CI), which makes them fail.

No token in this file is real, and none is written here as text: they are
made from a hash when the tests run. So this file needs no allowlist of its
own. Nothing is contacted.

Run from the repo root:  python3 -m unittest discover -s scripts/tests -v
"""

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import secret_scan as script

try:
    import yaml

    HAVE_YAML = True
except ImportError:  # pragma: no cover
    HAVE_YAML = False

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / ".gitleaks.toml"
WORKFLOW = REPO / ".github" / "workflows" / "terraform.yml"
PRE_COMMIT = REPO / ".pre-commit-config.yaml"

GITLEAKS = shutil.which("gitleaks")

# The rules that .gitleaks.toml adds to gitleaks' own.
OWN_RULES = ["proxmox-api-token", "netbox-v1-token", "netbox-v2-token", "slack-incoming-webhook"]
# Rules of gitleaks itself that report a made-up value of the tests.
DEFAULT_RULES = {"generic-api-key", "aws-access-token"}


###############################################################################
# Reading .gitleaks.toml
###############################################################################


def config_text() -> str:
    """The file without its comment lines."""
    lines = CONFIG.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def strings(block: str, key: str) -> list[str]:
    """The strings of ``key = [...]`` in one table. Read as text: tomllib needs Python 3.11."""
    match = re.search(rf"(?ms)^{key} = \[(.*?)\]$", block)
    if match is None:
        return []
    return [a or b for a, b in re.findall(r"'''(.*?)'''|\"(.*?)\"", match.group(1))]


def value(block: str, key: str) -> str | None:
    match = re.search(rf'(?m)^{key} = "(.*)"$', block)
    return match.group(1) if match else None


def allowlists() -> list[dict]:
    found = []
    for block in config_text().split("[[allowlists]]")[1:]:
        found.append(
            {
                "description": value(block, "description"),
                "condition": value(block, "condition"),
                "rules": strings(block, "targetRules"),
                "paths": strings(block, "paths"),
                "regexes": strings(block, "regexes"),
            }
        )
    return found


def literal(regex: str) -> str | None:
    """The one text that a regex like ``^a\\.b$`` matches, or None if it can match more than one."""
    if not (regex.startswith("^") and regex.endswith("$")):
        return None
    body = regex[1:-1]
    if re.search(r"[\\.]", body.replace("\\.", "")):  # a "." that is not escaped, or another escape
        return None
    text = body.replace("\\.", ".")
    return text if re.fullmatch(r"[A-Za-z0-9@!=/_.-]+", text) else None


def fake_tokens() -> dict[str, tuple[str, str]]:
    """{rule: (a line as it could be in a file, the secret in that line)}, one for each rule of .gitleaks.toml.

    Made from a hash here, so that no token is in this file as text.
    """
    digest = hashlib.sha256(b"VM automation: made-up tokens for test_secret_scan.py").hexdigest()
    uuid = "-".join((digest[:8], digest[8:12], digest[12:16], digest[16:20], digest[20:32]))
    proxmox = f"terraform@pve!ci={uuid}"
    netbox_v1 = digest[:40]
    netbox_v2 = "nbt_" + digest[40:52] + "." + digest[24:64].upper().replace("0", "x")
    slack = "https://hooks.slack.com/" + "/".join(
        ("services", "T" + digest[:9].upper(), "B" + digest[9:18].upper(), digest[18:42])
    )
    return {
        "proxmox-api-token": (f'proxmox_api_token = "{proxmox}"', proxmox),
        "netbox-v1-token": (f"NETBOX_TOKEN={netbox_v1}", netbox_v1),
        "netbox-v2-token": (f"export NB={netbox_v2}", netbox_v2),
        "slack-incoming-webhook": (f"SLACK_WEBHOOK_URL={slack}", slack),
    }


###############################################################################
# .gitleaks.toml
###############################################################################


class Config(unittest.TestCase):
    def test_it_extends_the_default_rules_and_adds_four(self):
        text = config_text()
        self.assertRegex(text, r"(?m)^\[extend\]\nuseDefault = true$")
        self.assertEqual(re.findall(r'(?m)^id = "([\w-]+)"$', text), OWN_RULES)
        # No rule of gitleaks itself is turned off.
        self.assertNotIn("disabledRules", text)

    def test_every_allowlist_is_one_exact_path_and_exact_values(self):
        lists = allowlists()
        self.assertGreaterEqual(len(lists), 3)
        for entry in lists:
            with self.subTest(allowlist=entry["description"]):
                self.assertTrue(entry["description"])
                # Both the path and the value must match, never one of them alone.
                self.assertEqual(entry["condition"], "AND")
                # Without targetRules gitleaks takes the allowlist as a global one and skips the whole file.
                self.assertTrue(entry["rules"])
                self.assertLessEqual(set(entry["rules"]), set(OWN_RULES) | DEFAULT_RULES)
                # One file, by its full path: not a folder and not a pattern.
                self.assertEqual(len(entry["paths"]), 1)
                path = literal(entry["paths"][0])
                self.assertIsNotNone(path, entry["paths"][0])
                assert path is not None
                self.assertTrue((REPO / path).is_file(), path)
                # Full values, each of them really in that file.
                self.assertTrue(entry["regexes"])
                text = (REPO / path).read_text(encoding="utf-8")
                for regex in entry["regexes"]:
                    secret = literal(regex)
                    self.assertIsNotNone(secret, regex)
                    assert secret is not None
                    self.assertIn(secret, text, f"{path} does not hold this value any more: remove it")

    def test_only_example_files_and_tests_are_allowlisted(self):
        for entry in allowlists():
            path = literal(entry["paths"][0]) or ""
            is_test = "/tests/" in path or path.endswith("_test.go") or path.startswith("internal/testfakes/")
            self.assertTrue(path.endswith(".example") or is_test, path)

    def test_there_is_no_other_kind_of_allowlist(self):
        text = config_text()
        # The old "[allowlist]" table and allowlists inside a rule have other rules: only the form above is used.
        self.assertNotRegex(text, r"(?m)^\[+(?:allowlist|rules\.allowlists?)\]+$")
        self.assertEqual(text.count("[[allowlists]]"), len(re.findall(r"(?m)^targetRules = \[", text)))
        self.assertEqual(text.count("[[allowlists]]"), len(re.findall(r'(?m)^condition = "AND"$', text)))
        # Nothing is left out by commit, by stop word or by a pattern on the whole line.
        self.assertNotRegex(text, r"(?m)^(?:commits|stopwords|regexTarget)\b")
        self.assertFalse((REPO / ".gitleaksignore").exists())

    def test_the_checker_of_this_test_knows_a_pattern_from_a_value(self):
        self.assertEqual(literal(r"^scripts/tests/fakes\.py$"), "scripts/tests/fakes.py")
        self.assertEqual(literal(r"^drift@pve!ci=0-0$"), "drift@pve!ci=0-0")
        folder, any_file, any_character = "scripts/tests/", r"^scripts/tests/.*$", r"^scripts/tests/fakes.py$"
        for broad in (folder, any_file, any_character, r"^[0-9a-f]{40}$", r"^\w+$"):
            self.assertIsNone(literal(broad), broad)

    def test_no_token_is_written_in_this_file(self):
        text = Path(__file__).read_text(encoding="utf-8")
        for rule, (_, secret) in fake_tokens().items():
            self.assertNotIn(secret, text, rule)


###############################################################################
# The pinned version: CI, pre-commit, Makefile
###############################################################################


class Pins(unittest.TestCase):
    def test_makefile_has_the_secrets_target(self):
        text = (REPO / "Makefile").read_text(encoding="utf-8")
        self.assertIn("\nsecrets:\n", text)
        self.assertIn("\t@$(PYTHON) scripts/secret_scan.py\n", text)
        check = next(line for line in text.splitlines() if line.startswith("check:"))
        self.assertIn("secrets", check.split(":")[1].split())
        self.assertIn("the secret scan was SKIPPED (gitleaks is not installed)", text)

    @unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
    def test_ci_scans_the_full_history_on_every_push_to_main_and_every_pull_request(self):
        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        triggers = workflow[True]  # YAML reads the key "on" as true
        # No "paths" and no "branches-ignore": a secret can be in any file.
        self.assertEqual(triggers["push"], {"branches": ["main"]})
        self.assertIn("pull_request", triggers)
        self.assertFalse(triggers["pull_request"])

        job = workflow["jobs"]["gitleaks"]
        self.assertNotIn("if", job)
        self.assertNotIn("needs", job)
        self.assertNotIn("continue-on-error", str(job))
        self.assertEqual(job["permissions"], {"contents": "read"})
        self.assertLessEqual(job["timeout-minutes"], 15)
        self.assertNotIn("secrets.", str(job))

        steps = job["steps"]
        checkout = steps[0]
        self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["fetch-depth"], 0)  # every commit, not only the last one
        runs = [step.get("run", "") for step in steps]
        scan = next(run for run in runs if run.startswith("gitleaks git "))
        self.assertIn("--config .gitleaks.toml", scan)
        self.assertIn("--redact", scan)  # a found secret must not be printed into the log
        # Any finding fails: the exit code is not changed, and no finding is left out.
        for option in ("--exit-code", "--baseline-path", "--log-opts", "--enable-rule", "|| true"):
            self.assertNotIn(option, scan)
        # The tests of the rules run with the real gitleaks, and may not be skipped.
        tests = next(step for step in steps if "test_secret_scan.py" in step.get("run", ""))
        self.assertEqual(tests["env"], {"VM_GITLEAKS": "require"})

    @unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
    def test_ci_installs_a_pinned_release_and_checks_its_sha256(self):
        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.assertRegex(workflow["env"]["GITLEAKS_VERSION"], r"^\d+\.\d+\.\d+$")
        self.assertRegex(workflow["env"]["GITLEAKS_SHA256"], r"^[0-9a-f]{64}$")
        for job_id in ("gitleaks", "make-check"):
            with self.subTest(job=job_id):
                steps = workflow["jobs"][job_id]["steps"]
                names = [step.get("name") for step in steps]
                install = steps[names.index("Install gitleaks")]["run"].splitlines()
                # The release file of that version, from the gitleaks repository: not "latest", not a script.
                self.assertIn(
                    'curl -sSfL "https://github.com/gitleaks/gitleaks/releases/download/'
                    'v${GITLEAKS_VERSION}/${archive}" -o "$RUNNER_TEMP/${archive}"',
                    install,
                )
                check = 'echo "${GITLEAKS_SHA256}  ${RUNNER_TEMP}/${archive}" | sha256sum --check --strict'
                self.assertIn(check, install)
                # Checked before it is unpacked or run.
                unpack = next(i for i, line in enumerate(install) if line.startswith("tar "))
                self.assertLess(install.index(check), unpack)
                self.assertNotIn("gitleaks/gitleaks-action", str(steps))
                # In "make check" nothing may be skipped, and "make secrets" needs the full history.
                self.assertEqual(steps[0]["with"]["fetch-depth"], 0)
        before = "\n".join(step.get("run", "") for step in workflow["jobs"]["make-check"]["steps"])
        self.assertIn("gitleaks version", before.split("make check")[0])

    @unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
    def test_pre_commit_runs_the_same_gitleaks_version(self):
        text = PRE_COMMIT.read_text(encoding="utf-8")
        config = yaml.safe_load(text)
        [repo] = [r for r in config["repos"] if r["repo"] == "https://github.com/gitleaks/gitleaks"]
        self.assertEqual([hook["id"] for hook in repo["hooks"]], ["gitleaks"])
        # Pinned to a commit, with the version in a comment, like the actions in the workflows.
        self.assertRegex(repo["rev"], r"^[0-9a-f]{40}$")
        pinned = re.search(r"(?m)^\s*rev: [0-9a-f]{40} # frozen: v(\d+\.\d+\.\d+)$", text)
        self.assertIsNotNone(pinned)
        assert pinned is not None
        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.assertEqual(pinned.group(1), workflow["env"]["GITLEAKS_VERSION"])


###############################################################################
# secret_scan.py with a stub gitleaks
###############################################################################

# Writes what it was asked and the files it sees, then answers as the test tells it to.
STUB = """#!/bin/sh
{
  printf 'ARGS %s\\n' "$*"
  if [ "$1" = dir ]; then find . -type f | sort; fi
  printf -- '---\\n'
} >> "$STUB_LOG"
[ -n "${STUB_QUIET:-}" ] || echo "stub: $1 scanned"
if [ "$1" = dir ]; then exit "${STUB_DIR_EXIT:-0}"; fi
exit "${STUB_GIT_EXIT:-0}"
"""


class GitCase(unittest.TestCase):
    """A git repository in a temp directory, with .gitleaks.toml and one commit."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        shutil.copyfile(CONFIG, self.repo / ".gitleaks.toml")
        self.write(".gitignore", "ignored.env\ncache/\n")
        self.write("docs/kept.txt", "hello\n")
        self.commit("first")

    def git(self, *args, cwd=None):
        command = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.test", "-c", "commit.gpgsign=false"]
        result = subprocess.run([*command, *args], cwd=cwd or self.repo, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main([str(self.repo), *args])
        return code, out.getvalue(), err.getvalue()


class WithStub(GitCase):
    def setUp(self):
        super().setUp()
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "gitleaks"
        stub.write_text(STUB, encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        self.log = self.tmp / "stub.log"
        self.env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "STUB_LOG": str(self.log)}

    def run_stub(self, **env):
        with mock.patch.dict(os.environ, {**self.env, **env}):
            return self.run_main()

    def calls(self) -> list[list[str]]:
        """The lines that each run of the stub wrote: its arguments, then the files it saw."""
        return [call.splitlines() for call in self.log.read_text(encoding="utf-8").split("---\n") if call]

    def test_no_secrets_scans_the_tree_and_then_the_history(self):
        code, out, err = self.run_stub()
        self.assertEqual((code, err), (script.EXIT_OK, ""))
        self.assertIn("gitleaks: 3 files and the full git history, no secrets found.", out)
        self.assertIn("    stub: dir scanned", out)
        tree, history = self.calls()
        common = "--no-banner --no-color --redact --verbose --exit-code 3"
        # The tree is a copy in a temp directory, with its own copy of the config.
        self.assertRegex(tree[0], rf"^ARGS dir \. --config \S+secret-scan-\S+{os.sep}\.gitleaks\.toml {common}$")
        self.assertEqual(history[0], f"ARGS git . --config {self.repo / '.gitleaks.toml'} {common}")
        self.assertEqual(tree[1:], ["./.gitignore", "./.gitleaks.toml", "./docs/kept.txt"])
        # The copy is removed again.
        copy = Path(tree[0].split()[4]).parent
        self.assertFalse(copy.exists())

    def test_the_tree_is_what_a_commit_could_hold(self):
        self.write("docs/gone.txt", "old\n")
        self.commit("second")
        (self.repo / "docs" / "gone.txt").unlink()  # tracked but deleted: not there
        self.write("new.txt", "not added yet\n")  # new, not ignored: scanned
        self.write("docs/kept.txt", "changed\n")  # changed, not committed: the file as it is now
        self.write("ignored.env", "TOKEN=real\n")  # ignored: not scanned
        self.write("cache/big.bin", "x\n")  # in an ignored folder: not scanned
        self.git("rm", "-q", "--cached", ".gitleaks.toml")  # no longer tracked, and not ignored: still scanned
        seen: dict[str, str] = {}

        def keep(binary, cwd, *args):
            if args[0] == "dir":
                seen.update({p.relative_to(cwd).as_posix(): p.read_text() for p in cwd.rglob("*") if p.is_file()})
            return False

        with mock.patch.object(script, "gitleaks", side_effect=keep):
            code, out, _ = self.run_stub()
        self.assertEqual(code, script.EXIT_OK)
        self.assertEqual(sorted(seen), [".gitignore", ".gitleaks.toml", "docs/kept.txt", "new.txt"])
        self.assertEqual(seen["docs/kept.txt"], "changed\n")
        self.assertIn("gitleaks: 4 files and", out)

    def test_a_link_is_not_followed(self):
        outside = self.tmp / "outside.env"
        outside.write_text("TOKEN=real\n", encoding="utf-8")
        try:
            (self.repo / "link.env").symlink_to(outside)
        except OSError:  # pragma: no cover
            self.skipTest("no symlinks here")
        self.assertIn("link.env", self.git("ls-files", "--others", "--exclude-standard"))
        self.assertEqual(script.committable_files(self.repo), [".gitignore", ".gitleaks.toml", "docs/kept.txt"])

    def test_secrets_in_the_tree_or_the_history_fail(self):
        for env, where in (
            ({"STUB_DIR_EXIT": "3"}, "the working tree"),
            ({"STUB_GIT_EXIT": "3"}, "the git history"),
            ({"STUB_DIR_EXIT": "3", "STUB_GIT_EXIT": "3"}, "the working tree and the git history"),
        ):
            with self.subTest(env=env):
                self.log.write_text("", encoding="utf-8")
                code, out, err = self.run_stub(**env)
                self.assertEqual((code, err), (script.EXIT_LEAKS, ""))
                self.assertIn(f"gitleaks: SECRETS FOUND in {where}.", out)
                self.assertIn("rotate it first, then remove it. See docs/RUNBOOK.md, section 15.", out)
                self.assertNotIn("no secrets found", out)
                # Both scans always run: a secret in the tree does not hide one in the history.
                self.assertEqual([call[0].split()[1] for call in self.calls()], ["dir", "git"])

    def test_a_gitleaks_that_stops_is_an_error_not_a_pass(self):
        # 1 is what gitleaks exits with for a broken config file.
        for env in ({"STUB_DIR_EXIT": "1"}, {"STUB_GIT_EXIT": "1"}, {"STUB_GIT_EXIT": "126", "STUB_QUIET": "1"}):
            with self.subTest(env=env):
                code, out, err = self.run_stub(**env)
                self.assertEqual(code, script.EXIT_ERROR)
                self.assertRegex(err, r"^error: gitleaks (dir|git) stopped with exit code (1|126)\n$")
                self.assertNotIn("no secrets found", out)

    def test_gitleaks_that_cannot_be_started(self):
        with self.assertRaisesRegex(script.ScanError, "^gitleaks dir: "):
            script.gitleaks(str(self.tmp / "no-such-gitleaks"), self.repo, "dir", ".")

    def test_not_installed_is_skipped_with_install_help(self):
        with mock.patch.object(script.shutil, "which", return_value=None):
            code, out, err = self.run_main()
        self.assertEqual((code, err), (script.EXIT_OK, ""))
        self.assertIn("gitleaks: SKIPPED, gitleaks is not installed.", out)
        self.assertIn("brew install gitleaks", out)
        self.assertIn("https://github.com/gitleaks/gitleaks/releases", out)
        self.assertFalse(self.log.exists())

    def test_without_the_config_file_nothing_is_scanned(self):
        (self.repo / ".gitleaks.toml").unlink()
        code, _, err = self.run_stub()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn(".gitleaks.toml does not exist", err)
        self.assertFalse(self.log.exists())

    def test_a_shallow_clone_is_an_error(self):
        self.write("docs/kept.txt", "second\n")
        self.commit("second")
        shallow = self.tmp / "shallow"
        self.git("clone", "-q", "--depth", "1", self.repo.as_uri(), str(shallow), cwd=self.tmp)
        self.repo = shallow
        code, out, err = self.run_stub()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("shallow clone, so the git history is not complete", err)
        self.assertIn("git fetch --unshallow", err)
        self.assertNotIn("no secrets found", out)
        self.assertEqual([call[0].split()[1] for call in self.calls()], ["dir"])  # the history was not scanned

    def test_a_directory_that_is_not_a_git_repository(self):
        shutil.rmtree(self.repo / ".git")
        code, _, err = self.run_stub()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("error: git ls-files: ", err)
        self.assertIn("not a git repository", err)

    def test_git_that_cannot_be_started(self):
        with mock.patch.object(script.subprocess, "run", side_effect=FileNotFoundError("no git here")):
            code, _, err = self.run_stub()
        self.assertEqual((code, err), (script.EXIT_ERROR, "error: git ls-files: no git here\n"))
        failed = subprocess.CompletedProcess([], 128, "", "")
        with mock.patch.object(script.subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(script.ScanError, "^git status: exit code 128$"):
                script.git(self.repo, "status")

    def test_the_default_is_this_repository(self):
        with (
            mock.patch.object(script, "scan_tree", return_value=(False, 1)) as tree,
            mock.patch.object(script, "scan_history", return_value=False) as history,
            mock.patch.dict(os.environ, self.env),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(script.main([]), script.EXIT_OK)
        binary = str(self.tmp / "bin" / "gitleaks")
        tree.assert_called_once_with(binary, REPO)
        history.assert_called_once_with(binary, REPO)


###############################################################################
# The rules and allowlists with the real gitleaks
###############################################################################


class RealGitleaks(GitCase):
    def setUp(self):
        if GITLEAKS is None:
            if os.environ.get("VM_GITLEAKS") == "require":
                self.fail("VM_GITLEAKS=require: gitleaks is not installed")
            self.skipTest("gitleaks is not installed")
        super().setUp()

    def findings(self, tree: Path) -> list[dict]:
        """What gitleaks finds in a directory, with the rules of the real .gitleaks.toml."""
        assert GITLEAKS is not None
        report = self.tmp / "report.json"
        command = [GITLEAKS, "dir", ".", "--config", str(CONFIG), "--no-banner", "--exit-code", "0"]
        result = subprocess.run(
            [*command, "--report-format", "json", "--report-path", str(report)],
            cwd=tree,
            capture_output=True,
            text=True,
            timeout=300,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(report.read_text(encoding="utf-8"))

    def tree(self, files: dict[str, str]) -> Path:
        tree = Path(tempfile.mkdtemp(dir=self.tmp))
        for name, text in files.items():
            path = tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return tree

    def found(self, files: dict[str, str]) -> set[tuple[str, str, str]]:
        """(file, rule, secret) for every finding in these files."""
        return {(f["File"], f["RuleID"], f["Secret"]) for f in self.findings(self.tree(files))}

    def test_a_token_of_each_kind_is_found(self):
        tokens = fake_tokens()
        self.assertEqual(sorted(tokens), sorted(OWN_RULES))
        found = self.found({f"{rule}.env": line + "\n" for rule, (line, _) in tokens.items()})
        for rule, (_, secret) in tokens.items():
            with self.subTest(rule=rule):
                self.assertIn((f"{rule}.env", rule, secret), found)

    def test_a_token_is_found_wherever_it_is_written(self):
        proxmox, netbox, netbox_v2, slack = (fake_tokens()[rule][1] for rule in OWN_RULES)
        files = {
            "main.tf": f'provider "proxmox" {{\n  api_token = "{proxmox}"\n}}\n',
            "notes.md": f"Use `{proxmox}` for the test cluster.\n",
            "ci.yml": f"env:\n  PROXMOX_API_TOKEN: {proxmox}\n",
            "netbox.tfvars": f'netbox_api_token = "{netbox}"\n',
            "curl.sh": f'curl -H "Authorization: Token {netbox}" https://netbox.example.org/api/\n',
            "settings.yaml": f"netbox:\n  url: https://netbox.example.org\n  api_token: {netbox}\n",
            "v2.sh": f'curl -H "Authorization: Bearer {netbox_v2}" https://netbox.example.org/api/\n',
            "v2.txt": f"{netbox_v2}\n",
            "alert.py": f'WEBHOOK = "{slack}"\n',
            "path.txt": "the path is " + slack.removeprefix("https://hooks.slack.com") + "\n",
        }
        found = {name for name, _, _ in self.found(files)}
        self.assertEqual(found, set(files))

    def test_the_default_rules_of_gitleaks_are_still_on(self):
        digest = hashlib.sha256(b"default rules").hexdigest()
        files = {
            "github.env": "GITHUB_TOKEN=" + "ghp_" + digest[:36] + "\n",
            "key.pem": "-----BEGIN " + "RSA PRIVATE KEY-----\n" + digest * 4 + "\n-----END RSA PRIVATE KEY-----\n",
        }
        rules = {name: rule for name, rule, _ in self.found(files)}
        self.assertEqual(rules, {"github.env": "github-pat", "key.pem": "private-key"})

    def test_a_commit_sha_is_not_taken_for_a_netbox_token(self):
        # Every action in the workflows is pinned to 40 hex characters.
        sha = fake_tokens()["netbox-v1-token"][1]
        files = {
            "workflow.yml": f"      - uses: actions/checkout@{sha} # v4.4.0\n    env:\n      ACTIONLINT_SHA: {sha}\n",
            "log.txt": f"commit {sha}\nMerge: {sha[:7]} {sha[7:14]}\n",
        }
        self.assertEqual(self.found(files), set())

    def test_the_made_up_values_of_the_examples_and_fakes_are_not_reported(self):
        lists = allowlists()
        paths = [literal(entry["paths"][0]) or "" for entry in lists]
        self.assertIn("terraform/terraform.tfvars.example", paths)
        self.assertIn("scripts/tests/fakes.py", paths)
        # Each allowlisted file as it is in the repository, at its own path.
        files = {path: (REPO / path).read_text(encoding="utf-8") for path in paths}
        self.assertEqual(self.found(files), set())

    def test_the_same_values_in_another_file_are_reported(self):
        for entry in allowlists():
            path = literal(entry["paths"][0]) or ""
            with self.subTest(path=path):
                text = (REPO / path).read_text(encoding="utf-8")
                # Beside it, in a folder of the same name elsewhere, and under a name that only starts the same.
                others = [f"{Path(path).parent}/copy-{Path(path).name}", f"elsewhere/{path}", f"{path}.bak"]
                found = self.found({other: text for other in others})
                secrets = {literal(regex) for regex in entry["regexes"]}
                for other in others:
                    self.assertEqual({secret for name, _, secret in found if name == other}, secrets, other)

    def test_another_value_in_an_allowlisted_file_is_reported(self):
        tokens = fake_tokens()
        for path in ("terraform/terraform.tfvars.example", "scripts/tests/fakes.py"):
            with self.subTest(path=path):
                text = (REPO / path).read_text(encoding="utf-8")
                added = "".join(f"{line}\n" for line, _ in tokens.values())
                found = {(rule, secret) for _, rule, secret in self.found({path: text + added})}
                # The new values, and still none of the allowlisted ones. (gitleaks' own Slack rule may report too.)
                own = {(rule, secret) for rule, secret in found if rule in OWN_RULES}
                self.assertEqual(own, {(rule, secret) for rule, (_, secret) in tokens.items()})
                self.assertLessEqual({secret for _, secret in found}, {secret for _, secret in tokens.values()})

    def test_this_repository_has_no_secrets(self):
        # The same as "make secrets": the working tree and the full git history.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = script.main([])
        self.assertEqual(code, script.EXIT_OK, out.getvalue())

    def test_the_script_finds_a_token_in_a_new_file_and_does_not_print_it(self):
        line, secret = fake_tokens()["proxmox-api-token"]
        self.write("terraform/prod.auto.tfvars", line + "\n")
        code, out, err = self.run_main()
        self.assertEqual((code, err), (script.EXIT_LEAKS, ""))
        self.assertIn("gitleaks: SECRETS FOUND in the working tree.", out)
        self.assertIn("RuleID:      proxmox-api-token", out)
        self.assertIn("File:        terraform/prod.auto.tfvars", out)
        self.assertNotIn(secret, out)
        self.assertNotIn(secret.split("=")[1], out)

    def test_the_script_leaves_out_files_that_git_ignores(self):
        # Like terraform/terraform.tfvars: the real settings of the person who runs it.
        self.write("ignored.env", fake_tokens()["netbox-v1-token"][0] + "\n")
        code, out, _ = self.run_main()
        self.assertEqual(code, script.EXIT_OK, out)

    def test_the_script_finds_a_token_that_was_committed_and_then_removed(self):
        line, secret = fake_tokens()["slack-incoming-webhook"]
        self.write("alerts.env", line + "\n")
        self.commit("add the alert settings")
        (self.repo / "alerts.env").unlink()
        self.commit("remove them again")
        # And one on a branch that is not checked out.
        self.git("checkout", "-q", "-b", "side")
        self.write("netbox.env", fake_tokens()["netbox-v2-token"][0] + "\n")
        self.commit("on a branch")
        self.git("checkout", "-q", "main")
        code, out, _ = self.run_main()
        self.assertEqual(code, script.EXIT_LEAKS)
        self.assertIn("gitleaks: SECRETS FOUND in the git history.", out)
        self.assertIn("File:        alerts.env", out)
        self.assertIn("File:        netbox.env", out)
        self.assertNotIn(secret, out)


if __name__ == "__main__":
    unittest.main()
