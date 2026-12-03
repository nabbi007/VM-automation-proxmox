"""Security rules for the GitHub workflows in .github/workflows.

The test fails if a workflow:

- uses an action (or a reusable workflow) that is not pinned to a full commit
  SHA, or has no version comment next to the SHA ("uses: a/b@<sha> # v1.2.3"),
- has no top-level "permissions:", or one that is not exactly "contents: read",
- has a job without its own "permissions:" or without "timeout-minutes:",
- gives a job "write-all", or a permission as an expression,
- is started by "pull_request_target",
- puts a "${{ github.event... }}" value (or "${{ github.head_ref }}") straight
  into a "run:" script. Such values must go through "env:".

It also checks .github/dependabot.yml, and that the rules really catch a bad
workflow. Nothing is contacted.

Run from the repo root:  python3 -m unittest discover -s scripts/tests -v
"""

import re
import unittest
from pathlib import Path

try:
    import yaml

    HAVE_YAML = True
except ImportError:  # pragma: no cover
    HAVE_YAML = False

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github" / "workflows"
DEPENDABOT = REPO / ".github" / "dependabot.yml"

SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# A "uses:" line with a full SHA and the version in a comment.
PINNED_LINE = re.compile(r"uses:\s*[\w.-]+/[\w./-]+@[0-9a-f]{40}\s+#\s*v\d+(\.\d+)*\s*$")
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.S)
# Text that the person who opens an issue or a pull request controls.
UNTRUSTED = re.compile(r"\bgithub\s*\.\s*(event|head_ref)\b|\bgithub\s*\[")


def workflow_files(directory: Path = WORKFLOWS) -> list[Path]:
    return sorted(p for p in directory.iterdir() if p.suffix in (".yml", ".yaml"))


def triggers(workflow: dict) -> set[str]:
    """The event names under "on:". YAML reads the key "on" as true."""
    on = workflow.get(True, workflow.get("on"))
    if isinstance(on, str):
        return {on}
    return {str(name) for name in on or []}


def is_local(uses: str) -> bool:
    return uses.startswith("./")


def is_pinned(uses: str) -> bool:
    """True for "owner/repo[/path]@<40 hex>" and "docker://image@sha256:<64 hex>"."""
    name, _, ref = uses.partition("@")
    if uses.startswith("docker://"):
        return bool(DIGEST.fullmatch(ref))
    return "/" in name and bool(SHA.fullmatch(ref))


def all_uses(workflow: dict):
    """(place, value) for every "uses:" of a job (reusable workflow) or a step."""
    for job_id, job in (workflow.get("jobs") or {}).items():
        if "uses" in job:
            yield f"job '{job_id}'", str(job["uses"])
        for number, step in enumerate(job.get("steps") or [], start=1):
            if "uses" in step:
                yield f"job '{job_id}', step {number}", str(step["uses"])


def problems(text: str) -> list[str]:
    """Every broken rule in one workflow file, as one line of text each."""
    workflow = yaml.safe_load(text)
    found = []

    for place, uses in all_uses(workflow):
        if not is_local(uses) and not is_pinned(uses):
            found.append(f"{place}: '{uses}' is not pinned to a full commit SHA")
    for number, line in enumerate(text.splitlines(), start=1):
        code = line.split("#", 1)[0]
        value = code.partition("uses:")[2].strip().strip("'\"")
        if not re.match(r"\s*(- )?uses:", code) or is_local(value) or value.startswith("docker://"):
            continue
        if is_pinned(value) and not PINNED_LINE.search(line):
            found.append(f"line {number}: no version comment after the SHA (like '# v1.2.3')")

    if "permissions" not in workflow:
        found.append("no top-level permissions")
    elif workflow["permissions"] != {"contents": "read"}:
        found.append("top-level permissions must be exactly 'contents: read'; a job that needs more sets its own")

    if "pull_request_target" in triggers(workflow):
        found.append("uses pull_request_target")

    for job_id, job in (workflow.get("jobs") or {}).items():
        if "uses" not in job and "timeout-minutes" not in job:
            found.append(f"job '{job_id}': no timeout-minutes")
        if "permissions" not in job:
            found.append(f"job '{job_id}': no permissions")
        elif not isinstance(job["permissions"], dict):
            if job["permissions"] != "read-all":
                found.append(f"job '{job_id}': permissions '{job['permissions']}' gives every scope")
        else:
            for scope, level in job["permissions"].items():
                if level not in ("read", "write", "none"):
                    found.append(f"job '{job_id}': permission '{scope}: {level}' is not read, write or none")
        for number, step in enumerate(job.get("steps") or [], start=1):
            for expression in EXPRESSION.findall(str(step.get("run", ""))):
                if UNTRUSTED.search(expression):
                    label = step.get("name") or f"step {number}"
                    found.append(
                        f"job '{job_id}', step '{label}': '${{{{{expression}}}}}' is put straight "
                        "into the run: script; pass it through env: instead"
                    )
    return found


GOOD = """\
name: demo
on:
  pull_request:
permissions:
  contents: read
jobs:
  one:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    permissions:
      contents: read
      issues: write
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0
      - uses: ./.github/actions/local
      - uses: docker://alpine@sha256:%s
      - name: Say the title
        env:
          TITLE: ${{ github.event.pull_request.title }}
        run: |
          echo "$TITLE on ${{ runner.os }}"
""" % ("a" * 64)


@unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
class Rules(unittest.TestCase):
    """The rules catch a bad workflow. Each case changes one thing in GOOD."""

    def bad(self, old: str, new: str, expected: str):
        self.assertIn(old, GOOD)
        found = problems(GOOD.replace(old, new))
        self.assertEqual(len(found), 1, found)
        self.assertIn(expected, found[0])

    def test_the_good_workflow_passes(self):
        self.assertEqual(problems(GOOD), [])

    def test_action_not_pinned_to_a_sha(self):
        pinned = "actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0"
        for ref in (
            "actions/checkout@v4",
            "actions/checkout@v4.4.0",
            "actions/checkout@main",
            "actions/checkout@11d5960",
            "actions/checkout",
            "'actions/checkout@v4'",
            "actions/checkout@11D5960A326750D5838078E36CF38B85AF677262 # v4.4.0",
        ):
            with self.subTest(ref=ref):
                self.bad(pinned, ref, "not pinned to a full commit SHA")
        self.bad("docker://alpine@sha256:" + "a" * 64, "docker://alpine:3.20", "not pinned")

    def test_reusable_workflow_not_pinned(self):
        text = GOOD + "  two:\n    permissions:\n      contents: read\n    uses: org/repo/.github/workflows/w.yml@v1\n"
        self.assertEqual(
            problems(text), ["job 'two': 'org/repo/.github/workflows/w.yml@v1' is not pinned to a full commit SHA"]
        )

    def test_sha_without_a_version_comment(self):
        for comment in ("", " # checkout", " # 4.4.0"):
            with self.subTest(comment=comment):
                self.bad("85af677262 # v4.4.0", "85af677262" + comment, "no version comment")

    def test_no_or_wide_top_level_permissions(self):
        self.bad("permissions:\n  contents: read\njobs:", "jobs:", "no top-level permissions")
        for wide in (
            "permissions: write-all",
            "permissions: read-all",
            "permissions: {}",
            "permissions:\n  contents: write",
            "permissions:\n  contents: read\n  issues: write",
        ):
            with self.subTest(wide=wide):
                self.bad("permissions:\n  contents: read\njobs:", wide + "\njobs:", "must be exactly 'contents: read'")

    def test_job_permissions(self):
        block = "    permissions:\n      contents: read\n      issues: write\n"
        self.bad(block, "", "job 'one': no permissions")
        self.bad(block, "    permissions: write-all\n", "gives every scope")
        self.bad(block, "    permissions:\n      contents: ${{ vars.LEVEL }}\n", "not read, write or none")

    def test_no_timeout(self):
        self.bad("    timeout-minutes: 5\n", "", "job 'one': no timeout-minutes")

    def test_pull_request_target(self):
        for trigger in (
            "on:\n  pull_request_target:",
            "on: pull_request_target",
            "on: [push, pull_request_target]",
            "on:\n  pull_request_target:\n    types: [opened]",
        ):
            with self.subTest(trigger=trigger):
                self.bad("on:\n  pull_request:", trigger, "pull_request_target")

    def test_event_value_in_a_run_script(self):
        for expression in (
            "${{ github.event.pull_request.title }}",
            "${{github.event.issue.body}}",
            "${{ github.head_ref }}",
            "${{ format('{0}', github.event.comment.body) }}",
            "${{ github['event'].issue.title }}",
            "${{ toJSON(github.event) }}",
            "${{ github.event.pull_request.head.ref\n            }}",
        ):
            with self.subTest(expression=expression):
                self.bad('echo "$TITLE on', f'echo "{expression} on', "straight into the run: script")

    def test_event_value_in_env_or_if_is_allowed(self):
        text = GOOD.replace(
            "      - name: Say the title\n",
            "      - name: Say the title\n        if: github.event.action == 'opened'\n",
        )
        self.assertEqual(problems(text), [])


@unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
class RealWorkflows(unittest.TestCase):
    def test_every_workflow_follows_the_rules(self):
        files = workflow_files()
        self.assertTrue(files)
        found = [f"{path.name}: {problem}" for path in files for problem in problems(path.read_text(encoding="utf-8"))]
        self.assertEqual(found, [], "\n" + "\n".join(found))

    def test_one_action_has_one_sha_everywhere(self):
        """Two SHAs for the same action would mean one workflow was left behind."""
        pins: dict[str, set[str]] = {}
        for path in workflow_files():
            for _, uses in all_uses(yaml.safe_load(path.read_text(encoding="utf-8"))):
                name, _, ref = uses.partition("@")
                pins.setdefault(name, set()).add(ref)
        self.assertTrue(pins)
        self.assertEqual({name: refs for name, refs in pins.items() if len(refs) > 1}, {})

    def test_downloaded_script_is_fetched_by_commit_sha(self):
        """The actionlint download script: a tag in the URL could be moved."""
        for path in workflow_files():
            workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
            for job_id, job in workflow["jobs"].items():
                for step in job.get("steps") or []:
                    for ref in re.findall(
                        r"raw\.githubusercontent\.com/[^/\s]+/[^/\s]+/([^/\s]+)/", step.get("run", "")
                    ):
                        value = (job.get("env") or {}).get(ref.strip("${}"), ref)
                        self.assertRegex(str(value), r"^[0-9a-f]{40}$", f"{path.name}, job '{job_id}'")


@unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
class Dependabot(unittest.TestCase):
    def test_weekly_updates_for_actions_and_python_packages(self):
        config = yaml.safe_load(DEPENDABOT.read_text(encoding="utf-8"))
        self.assertEqual(config["version"], 2)
        updates = sorted((entry["package-ecosystem"], entry["directory"]) for entry in config["updates"])
        # The actions; the Go modules of the VM portal; the scripts' packages and tools.
        self.assertEqual(updates, [("github-actions", "/"), ("gomod", "/"), ("pip", "/scripts")])
        self.assertTrue((REPO / "scripts" / "requirements.txt").is_file())
        self.assertTrue((REPO / "go.mod").is_file())
        for entry in config["updates"]:
            self.assertEqual(entry["schedule"]["interval"], "weekly")

    def test_dev_tools_are_updated_together(self):
        """Dependabot's pip updates read every requirements*.txt in /scripts, requirements-dev.txt too."""
        config = yaml.safe_load(DEPENDABOT.read_text(encoding="utf-8"))
        pip = next(entry for entry in config["updates"] if entry["directory"] == "/scripts")
        self.assertTrue((REPO / "scripts" / "requirements-dev.txt").is_file())
        self.assertEqual(pip["groups"]["dev-tools"]["patterns"], ["ruff", "mypy", "types-*", "coverage"])


if __name__ == "__main__":
    unittest.main()
