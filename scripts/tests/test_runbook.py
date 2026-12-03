"""Check docs/RUNBOOK.md against the real repository.

Fails if the runbook names a workflow file, script, workflow name, script
subcommand or option, secret, variable, repository path or section link that
does not exist, or if it leaves out a workflow file, secret or variable that
the workflows use.

Run from the repo root:  python3 -m unittest discover -s scripts/tests -v
"""

import functools
import re
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RUNBOOK = REPO / "docs" / "RUNBOOK.md"
WORKFLOWS = REPO / ".github" / "workflows"
SCRIPTS = REPO / "scripts"


def script_path(name: str) -> Path:
    """Where a script named in the runbook lives: scripts/ or its tests."""
    for base in (SCRIPTS, SCRIPTS / "tests"):
        if (base / name).is_file():
            return base / name
    return SCRIPTS / name


# Files the runbook tells people to create. They are git-ignored, so they are
# not in the repository.
CREATED_BY_USER = {"terraform/backend.hcl", "terraform/terraform.tfvars"}

# The heading of the section that lists the secrets and variables.
SECRETS_HEADING = "## Repository secrets and variables"


###############################################################################
# What the repository has
###############################################################################


@functools.cache
def workflow_files() -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(WORKFLOWS.glob("*.y*ml"))}


@functools.cache
def workflow_names() -> set[str]:
    names = set()
    for text in workflow_files().values():
        match = re.search(r"^name:\s*(\S+)\s*$", text, re.M)
        if match:
            names.add(match.group(1).strip("\"'"))
    return names


@functools.cache
def used_secrets_and_vars() -> dict[str, str]:
    """{name: "Secret" | "Variable"} for everything the workflows read."""
    used = {}
    for text in workflow_files().values():
        for kind, name in re.findall(r"\b(secrets|vars)\.([A-Z][A-Z0-9_]*)", text):
            if name != "GITHUB_TOKEN":
                used[name] = "Secret" if kind == "secrets" else "Variable"
    return used


@functools.cache
def script_help(script: str, subcommand: str | None = None) -> str:
    args = [sys.executable, str(script_path(script))] + ([subcommand] if subcommand else []) + ["--help"]
    result = subprocess.run(args, cwd=REPO, capture_output=True, text=True, timeout=60)
    return result.stdout + result.stderr


def subcommands(script: str) -> list[str]:
    match = re.search(r"\{([\w,-]+)\}", script_help(script))
    return match.group(1).split(",") if match else []


def github_slug(heading: str) -> str:
    """The anchor GitHub makes for a heading."""
    text = re.sub(r"[`*_]", "", heading.strip().lower())
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


###############################################################################
# The checker
###############################################################################


def problems(text: str) -> list[str]:
    found: list[str] = []
    found += check_workflow_files(text)
    found += check_scripts(text)
    found += check_workflow_names(text)
    found += check_script_commands(text)
    found += check_secrets_table(text)
    found += check_repo_paths(text)
    found += check_links(text)
    return found


def check_workflow_files(text: str) -> list[str]:
    out = []
    for token in sorted(set(re.findall(r"[\w./-]*\.ya?ml\b", text))):
        path = token.lstrip("./") if token.startswith("../") else token
        if "/" in path:
            if not (REPO / path).is_file():
                out.append(f"file does not exist: {token}")
        elif path.startswith(".") and (REPO / path).is_file():
            pass  # a settings file in the repository root, like .pre-commit-config.yaml
        elif path not in workflow_files():
            out.append(f"workflow file does not exist: .github/workflows/{token}")
    return out


def check_scripts(text: str) -> list[str]:
    out = []
    for token in sorted(set(re.findall(r"[\w./-]*\b[\w-]+\.py\b", text))):
        folder = next((f for f in ("scripts/", "portal/") if f in token), None)
        if folder:
            path = REPO / token[token.index(folder) :]
            if not path.is_file():
                out.append(f"script does not exist: {token}")
        elif not script_path(token).is_file():
            out.append(f"script does not exist: {token}")
    return out


def check_workflow_names(text: str) -> list[str]:
    named = set(re.findall(r"`([\w-]+)` workflows?\b", text))
    named |= set(re.findall(r"Actions → ([\w-]+) →", text))
    # Second column of the "All workflows" table.
    named |= set(re.findall(r"^\| `\.github/workflows/[\w.-]+` \| `([\w-]+)` \|", text, re.M))
    return [f"no workflow is named {name!r}" for name in sorted(named - workflow_names())]


def script_uses(text: str) -> list[tuple[str, list[str], bool, str]]:
    """(script, arguments, is_a_command, shown) for every use of a script with arguments.

    Two forms are read:
    - a command: "python3 path/x.py ARGS". It must give a subcommand if the script has them;
    - inline code: "`path/x.py ARGS`" in a sentence. Its subcommand and options are checked
      too, but it may leave the subcommand out ("`vm_request.py`").
    Arguments stop at ")", "`" and shell separators, so prose after a command is not read.
    """
    uses = []
    for m in re.finditer(r"python3\s+\S*?([\w-]+\.py)((?:[ \t]+[^\s)`|;&#]+)*)", text):
        uses.append((m.group(1), [t.strip("\"'") for t in m.group(2).split()], True, m.group(0).strip()))
    for m in re.finditer(r"`(?!python3)[^`\s]*?([\w-]+\.py)((?: [^\s`]+)+)`", text):
        uses.append((m.group(1), [t.strip("\"'") for t in m.group(2).split()], False, m.group(0)))
    return uses


def check_script_commands(text: str) -> list[str]:
    """Every use of a script names a real subcommand and real options."""
    out = []
    for script, tokens, is_command, shown in script_uses(text):
        if not script_path(script).is_file():
            continue  # reported by check_scripts
        subs = subcommands(script)
        sub = None
        words = [t for t in tokens if not t.startswith("-")]
        if subs and (is_command or words):
            if not words or words[0] not in subs:
                out.append(f"{script}: unknown subcommand in {shown!r} (has: {', '.join(subs)})")
                continue
            sub = words[0]
        help_text = script_help(script, sub)
        for token in tokens:
            if token.startswith("-") and token not in ("-", "--"):
                flag = token.split("=", 1)[0]
                if not re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", help_text):
                    out.append(f"{script}{' ' + sub if sub else ''}: unknown option {flag}")
    return sorted(set(out))


def secrets_table(text: str) -> dict[str, str] | None:
    """{name: kind} from the table under SECRETS_HEADING, or None if there is none."""
    start = text.find(SECRETS_HEADING + "\n")
    if start < 0:
        return None
    section = text[start + len(SECRETS_HEADING) :]
    end = re.search(r"^## ", section, re.M)
    section = section[: end.start()] if end else section
    rows = re.findall(r"^\| `([A-Z][A-Z0-9_]*)` \| (Secret|Variable) \|", section, re.M)
    return dict(rows)


def check_secrets_table(text: str) -> list[str]:
    table = secrets_table(text)
    if table is None:
        return [f"no section {SECRETS_HEADING!r}"]
    used = used_secrets_and_vars()
    out = [
        f"{kind.lower()} {name} is used by a workflow but not listed"
        for name, kind in sorted(used.items())
        if name not in table
    ]
    out += [f"{name} is listed but no workflow uses it" for name in sorted(set(table) - set(used))]
    out += [
        f"{name} is listed as a {table[name]}, but the workflows read it as a {used[name]}"
        for name in sorted(set(table) & set(used))
        if table[name] != used[name]
    ]
    return out


def check_repo_paths(text: str) -> list[str]:
    out = []
    # portal/ was the Python portal: a path into it is always reported. The Go portal is cmd/ and internal/.
    folders = r"terraform|scripts|portal|cmd|internal|\.github|docs"
    for token in sorted(set(re.findall(rf"`((?:\.\./)?(?:{folders})/[^`\s]+)`", text))):
        path = token[3:] if token.startswith("../") else token
        if "<" in path or "*" in path or path in CREATED_BY_USER:
            continue
        if not (REPO / path).exists():
            out.append(f"path does not exist: {token}")
    return out


def check_links(text: str) -> list[str]:
    out = []
    anchors = {github_slug(h) for h in re.findall(r"^#{1,6} (.+)$", text, re.M)}
    for target in re.findall(r"\]\(([^)\s]+)\)", text):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        if target.startswith("#"):
            if target[1:] not in anchors:
                out.append(f"link to a missing section: {target}")
        elif not (RUNBOOK.parent / target.split("#")[0]).resolve().exists():
            out.append(f"link to a missing file: {target}")
    return out


###############################################################################
# Tests
###############################################################################


class Runbook(unittest.TestCase):
    # Set in setUpClass.
    text: str

    @classmethod
    def setUpClass(cls):
        cls.text = RUNBOOK.read_text(encoding="utf-8")

    def test_runbook_matches_the_repository(self):
        self.assertEqual(problems(self.text), [])

    def test_every_workflow_file_is_described(self):
        for name in workflow_files():
            self.assertIn(f".github/workflows/{name}", self.text)

    def test_every_secret_and_variable_is_listed(self):
        self.assertTrue(used_secrets_and_vars())  # the scan itself works
        self.assertEqual(secrets_table(self.text), used_secrets_and_vars())

    def test_covers_the_whole_vm_life(self):
        for heading in (
            "Ask for a VM",
            "Approve a request",
            "What happens after the `approved` label",
            "Build the VM",
            "Read a Terraform plan",
            "`terraform init` with `backend.hcl`",
            "The daily expiry issue",
            "Extend a VM",
            "Remove an expired VM",
            "When something fails",
            "A failed plan",
            "A stuck lock",
            "A NetBox outage",
            "Missing secrets or variables",
            SECRETS_HEADING.lstrip("# "),
        ):
            self.assertRegex(self.text, rf"(?m)^#+ (?:\d+(?:\.\d+)?\. )?{re.escape(heading)}")

    def test_no_real_looking_secrets(self):
        for pattern in (
            r"\bnbt_[\w.]{8,}",
            r"\b[0-9a-f]{40}\b",
            r"![\w.-]+=[0-9a-f-]{20,}",
            r"\bgh[pousr]_\w{20,}",
            r"\bAKIA[0-9A-Z]{16}\b",
            r"AAAAC3Nza\w{20,}",
            r"PRIVATE KEY",
        ):
            self.assertNotRegex(self.text, pattern)

    def test_every_script_use_is_read(self):
        # Guards the checker: if its patterns stop matching, the subcommands
        # and options would no longer be checked at all.
        uses = script_uses(self.text)
        commands = [u for u in uses if u[2]]
        self.assertEqual(len(commands), len(re.findall(r"python3\s+\S*?[\w-]+\.py", self.text)))
        self.assertGreaterEqual(len(commands), 8)
        self.assertIn(("vm_request.py", ["from-issue"], False, "`scripts/vm_request.py from-issue`"), uses)


class Checker(unittest.TestCase):
    """The checker must catch each kind of mistake."""

    TABLE = f"{SECRETS_HEADING}\n\n| Name | Kind |\n|---|---|\n" + "".join(
        f"| `{n}` | {k} |\n" for n, k in sorted(used_secrets_and_vars().items())
    )

    def assertFinds(self, text, expected):
        found = problems(text + "\n\n" + self.TABLE)
        self.assertTrue(any(expected in p for p in found), f"{expected!r} not in {found}")

    def test_clean_text_has_no_problems(self):
        self.assertEqual(problems("Run `gh workflow run vm-expiry.yml`.\n\n" + self.TABLE), [])

    def test_missing_workflow_file(self):
        self.assertFinds(
            "See `.github/workflows/vm-delete.yml`.", "file does not exist: .github/workflows/vm-delete.yml"
        )
        self.assertFinds(
            "gh workflow run vm-cleanup.yml", "workflow file does not exist: .github/workflows/vm-cleanup.yml"
        )
        # A settings file in the repository root is not a workflow, but it must be there.
        self.assertEqual(problems("See `.pre-commit-config.yaml`.\n\n" + self.TABLE), [])
        self.assertFinds("See `.nope.yaml`.", "workflow file does not exist: .github/workflows/.nope.yaml")

    def test_missing_script(self):
        self.assertFinds("python3 scripts/vm_destroy.py --name x", "script does not exist: scripts/vm_destroy.py")
        self.assertFinds("Then `cleanup.py` runs.", "script does not exist: cleanup.py")
        self.assertFinds("python3 ../scripts/nope.py", "script does not exist: ../scripts/nope.py")
        self.assertFinds("python3 portal/nope.py", "script does not exist: portal/nope.py")
        self.assertFinds("See `portal/templates/nope.html`.", "path does not exist: portal/templates/nope.html")
        # The Python portal is gone, so its files are reported too. The Go portal's files are there.
        self.assertFinds("python3 portal/app.py", "script does not exist: portal/app.py")
        self.assertFinds("See `internal/portal/nope.html`.", "path does not exist: internal/portal/nope.html")
        self.assertFinds("See `cmd/portal/nope.go`.", "path does not exist: cmd/portal/nope.go")
        self.assertEqual(problems("`cmd/portal/main.go` and `internal/portal/templates/vm.html`\n\n" + self.TABLE), [])

    def test_missing_workflow_name(self):
        self.assertFinds("The `vm-destroy` workflow removes it.", "no workflow is named 'vm-destroy'")
        self.assertFinds("Actions → vm-cleanup → Run workflow", "no workflow is named 'vm-cleanup'")

    def test_wrong_subcommand_or_option(self):
        self.assertFinds("python3 scripts/vm_request.py chek r.json", "vm_request.py: unknown subcommand")
        self.assertFinds(
            "python3 scripts/vm_request.py state-key --vm dev-a", "vm_request.py state-key: unknown option --vm"
        )
        self.assertFinds(
            "python3 scripts/netbox_expired_vms.py --apply", "netbox_expired_vms.py: unknown option --apply"
        )
        self.assertFinds('key=$(python3 ../scripts/vm_request.py state-key --nam "$VM")"', "unknown option --nam")
        # Inline code in a sentence is checked too, and stops at the backtick.
        self.assertFinds(
            "It runs (`scripts/vm_request.py from_issue`) first.",
            "unknown subcommand in '`scripts/vm_request.py from_issue`'",
        )
        self.assertFinds(
            "It runs `scripts/netbox_expired_vms.py --jsn`.", "netbox_expired_vms.py: unknown option --jsn"
        )
        self.assertEqual(
            problems("`vm_request.py` and `scripts/vm_request.py check` exist --nope.\n\n" + self.TABLE), []
        )

    def test_secrets_table(self):
        used = used_secrets_and_vars()
        name = sorted(used)[0]
        without_one = self.TABLE.replace(f"| `{name}` |", "| `REMOVED_NAME` |")
        found = problems(without_one)
        self.assertIn(f"{used[name].lower()} {name} is used by a workflow but not listed", found)
        self.assertIn("REMOVED_NAME is listed but no workflow uses it", found)
        wrong_kind = self.TABLE.replace("| `VM_APPROVERS` | Variable |", "| `VM_APPROVERS` | Secret |")
        self.assertIn(
            "VM_APPROVERS is listed as a Secret, but the workflows read it as a Variable", problems(wrong_kind)
        )
        self.assertIn(f"no section {SECRETS_HEADING!r}", problems("no table here"))

    def test_missing_path_and_links(self):
        self.assertFinds("Edit `terraform/backend.tf`.", "path does not exist: terraform/backend.tf")
        self.assertFinds("See [setup](#no-such-section).", "link to a missing section: #no-such-section")
        self.assertFinds("See [the guide](../GUIDE.md).", "link to a missing file: ../GUIDE.md")
        self.assertEqual(problems("Copy to `terraform/backend.hcl`.\n\n" + self.TABLE), [])

    def test_github_slug(self):
        self.assertEqual(
            github_slug("6. `terraform init` with `backend.hcl` and the per-VM state key"),
            "6-terraform-init-with-backendhcl-and-the-per-vm-state-key",
        )
        self.assertEqual(github_slug("9.2 Get the VM's `terraform.tfvars`"), "92-get-the-vms-terraformtfvars")


if __name__ == "__main__":
    unittest.main()
