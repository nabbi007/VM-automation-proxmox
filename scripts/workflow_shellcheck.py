#!/usr/bin/env python3
"""Run shellcheck on the shell code inside the GitHub workflows.

Every "run:" step of every workflow file is passed to shellcheck, one step at
a time. A step's shell is its "shell:", else the job's or the workflow's
"defaults.run.shell", else bash (the default on GitHub's Linux runners).
Steps with another shell (python, pwsh, ...) are not checked.

If shellcheck is not installed, this prints how to install it and exits with
0, so "make check" goes on. Nothing is changed and nothing is contacted.

Exit code: 0 no problems (or skipped), 1 problems found, 2 could not run.

  python3 scripts/workflow_shellcheck.py [DIR]     # default: .github/workflows
"""

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

# The same checks that actionlint turns off for workflow steps. They are false
# alarms once "${{ }}" is replaced by a placeholder, or when a variable comes
# from "env:":
#   SC1091 sourced file not found     SC2194 constant in "case"
#   SC2050 constant expression        SC2154 variable not assigned in the script
#   SC2157 constant in "[ -n ]"       SC2043 loop over a constant
EXCLUDE = "SC1091,SC2194,SC2050,SC2154,SC2157,SC2043"

INSTALL_HELP = """shellcheck: SKIPPED, shellcheck is not installed.
    Install it: 'sudo apt-get install shellcheck' (Debian, Ubuntu), 'brew install shellcheck' (macOS),
    or download a release: https://github.com/koalaman/shellcheck#installing"""


def shell_of(*levels: dict) -> str:
    """The first shell set by a step, its job or the workflow. Default: bash."""
    step, *parents = levels
    if isinstance(step.get("shell"), str):
        return step["shell"]
    for parent in parents:
        run = (parent.get("defaults") or {}).get("run") or {}
        if isinstance(run.get("shell"), str):
            return run["shell"]
    return "bash"


def dialect(shell: str) -> str | None:
    """The shellcheck dialect for a "shell:" value, or None if it is not a shell we check."""
    words = shell.split()
    name = Path(words[0]).name if words else ""
    return name if name in ("bash", "sh") else None


def blank_expressions(script: str) -> str:
    """Replace each "${{ ... }}" with underscores of the same length, like actionlint.

    GitHub fills these in before the shell runs, so shellcheck must not read
    them as shell syntax. The length is kept so line and column numbers stay right.
    """
    return re.sub(r"\$\{\{.*?\}\}", lambda m: "_" * len(m.group(0)), script, flags=re.S)


def run_steps(workflow: dict):
    """(job id, step label, dialect, script) for every checked "run:" step."""
    for job_id, job in (workflow.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        for number, step in enumerate(job.get("steps") or [], start=1):
            if not isinstance(step, dict) or not isinstance(step.get("run"), str):
                continue
            kind = dialect(shell_of(step, job, workflow))
            if kind is None:
                continue
            label = step.get("name") or step.get("id") or f"step {number}"
            yield str(job_id), str(label), kind, blank_expressions(step["run"])


def check(script: str, kind: str, shellcheck: str) -> tuple[int, str]:
    result = subprocess.run(
        [shellcheck, "--norc", "--shell", kind, "--exclude", EXCLUDE, "--format", "gcc", "-"],
        input=script,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return result.returncode, (result.stdout + result.stderr).strip()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run shellcheck on the run: steps of the GitHub workflows.")
    parser.add_argument(
        "directory",
        nargs="?",
        default=".github/workflows",
        help="directory with the workflow files (default: .github/workflows)",
    )
    args = parser.parse_args(argv)

    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        print(INSTALL_HELP)
        return 0

    try:
        import yaml
    except ImportError:
        print("error: PyYAML is needed to read the workflows: pip install -r scripts/requirements.txt", file=sys.stderr)
        return 2

    files = sorted(p for p in Path(args.directory).glob("*.y*ml") if p.suffix in (".yml", ".yaml"))
    if not files:
        print(f"error: no workflow files in {args.directory}", file=sys.stderr)
        return 2

    steps = failed = 0
    for path in files:
        try:
            workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as err:
            print(f"error: {path} is not valid YAML: {err}", file=sys.stderr)
            return 2
        if not isinstance(workflow, dict):
            continue
        for job_id, label, kind, script in run_steps(workflow):
            steps += 1
            code, output = check(script, kind, shellcheck)
            if code != 0:
                failed += 1
                # Line numbers are lines of the step's script, starting at 1.
                print(f"{path}: job '{job_id}', step '{label}':")
                print("    " + output.replace("\n", "\n    "))
    if failed:
        print(f"shellcheck: problems in {failed} of {steps} steps in {len(files)} workflow files.")
        return 1
    print(f"shellcheck: {steps} steps in {len(files)} workflow files, no problems.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
