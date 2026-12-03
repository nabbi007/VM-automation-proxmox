#!/usr/bin/env python3
"""Scan this repository for secrets with gitleaks: the working tree and the full git history.

Two scans, both with the rules and allowlists of ``.gitleaks.toml``:

1. The working tree: every file that git tracks, and every new file that git
   does not ignore. That is what a commit could hold. Files that ``.gitignore``
   leaves out (``terraform/terraform.tfvars``, ``terraform/backend.hcl``,
   ``.terraform/``) hold your real settings on purpose and are not scanned.
2. The git history: every commit of every branch and tag in this clone.

Found secrets are not printed, only the rule, the file and the line. Nothing
is changed and nothing is contacted.

If gitleaks is not installed, this prints how to install it and exits with 0,
so "make check" goes on.

Exit code: 0 no secrets (or skipped), 1 secrets found, 2 could not run.

  python3 scripts/secret_scan.py [REPO]     # default: this repository
"""

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CONFIG = ".gitleaks.toml"

EXIT_OK = 0
EXIT_LEAKS = 1
EXIT_ERROR = 2

# What gitleaks is told to exit with when it finds something. It uses 1 for
# its own errors too (a broken config file), so 1 cannot tell the two apart.
GITLEAKS_FOUND = 3

INSTALL_HELP = """gitleaks: SKIPPED, gitleaks is not installed.
    Install it: 'brew install gitleaks' (macOS, Linux), or download a release:
    https://github.com/gitleaks/gitleaks/releases (CI uses the version in .github/workflows/terraform.yml)"""


class ScanError(Exception):
    pass


def git(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            errors="surrogateescape",
            timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ScanError(f"git {args[0]}: {e}") from e
    if result.returncode != 0:
        raise ScanError(f"git {args[0]}: {result.stderr.strip() or f'exit code {result.returncode}'}")
    return result.stdout


def committable_files(repo: Path) -> list[str]:
    """The files a commit could hold: tracked, or new and not ignored. Paths from the repository root."""
    listed = git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    names = sorted({name for name in listed.split("\0") if name})
    # A tracked file that was deleted is not there. A link is not a file of its own.
    return [name for name in names if (repo / name).is_file() and not (repo / name).is_symlink()]


def copy_files(repo: Path, names: list[str], target: Path) -> None:
    for name in names:
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo / name, destination)


def gitleaks(binary: str, cwd: Path, *args: str) -> bool:
    """Run one gitleaks scan in cwd and show what it prints. True if it found a secret."""
    command = [binary, *args, "--no-banner", "--no-color", "--redact", "--verbose", "--exit-code", str(GITLEAKS_FOUND)]
    try:
        result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, errors="replace", timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ScanError(f"gitleaks {args[0]}: {e}") from e
    output = (result.stdout + result.stderr).strip()
    if output:
        print("    " + output.replace("\n", "\n    "))
    if result.returncode not in (0, GITLEAKS_FOUND):
        raise ScanError(f"gitleaks {args[0]} stopped with exit code {result.returncode}")
    return result.returncode == GITLEAKS_FOUND


def scan_tree(binary: str, repo: Path) -> tuple[bool, int]:
    """(a secret was found, number of files scanned).

    gitleaks reads a whole directory and knows nothing of .gitignore, so the
    files are copied to an empty directory first, and that one is scanned.
    There each file has its path from the repository root, as in
    .gitleaks.toml. The copy is removed again.
    """
    names = committable_files(repo)
    with tempfile.TemporaryDirectory(prefix="secret-scan-") as tmp:
        copy = Path(tmp)
        copy_files(repo, names, copy)
        return gitleaks(binary, copy, "dir", ".", "--config", str(copy / CONFIG)), len(names)


def scan_history(binary: str, repo: Path) -> bool:
    if git(repo, "rev-parse", "--is-shallow-repository").strip() == "true":
        raise ScanError(
            "this is a shallow clone, so the git history is not complete. Get all of it with 'git fetch --unshallow'"
        )
    # gitleaks reads "git log -p --all": every commit of every branch and tag.
    return gitleaks(binary, repo, "git", ".", "--config", str(repo / CONFIG))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Scan the working tree and the full git history for secrets.")
    parser.add_argument("repo", nargs="?", default=str(REPO), help="the repository to scan (default: this one)")
    args = parser.parse_args(argv)

    binary = shutil.which("gitleaks")
    if binary is None:
        print(INSTALL_HELP)
        return EXIT_OK

    repo = Path(args.repo).resolve()
    try:
        if not (repo / CONFIG).is_file():
            raise ScanError(f"{repo / CONFIG} does not exist: the rules and allowlists are in that file")
        print("gitleaks: the working tree (tracked files, and new files that git does not ignore)")
        in_tree, files = scan_tree(binary, repo)
        print("gitleaks: the full git history")
        in_history = scan_history(binary, repo)
    except ScanError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR

    if in_tree or in_history:
        where = " and ".join(
            place for place, found in (("the working tree", in_tree), ("the git history", in_history)) if found
        )
        print(f"gitleaks: SECRETS FOUND in {where}. The lines above name the rule, the file and the line.")
        print("    A real secret: rotate it first, then remove it. See docs/RUNBOOK.md, section 15.")
        print("    A made-up value in an example or a test: add it to .gitleaks.toml, by exact path and value.")
        return EXIT_LEAKS
    print(f"gitleaks: {files} files and the full git history, no secrets found.")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
