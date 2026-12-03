"""One VM's whole life, from request to expiry, with fakes only.

Every step runs the real script (or the workflow's own shell step) the way
the workflow runs it, against the shared fake GitHub, NetBox, Proxmox and
Slack in fakes.py, and the next step starts from what the last one left
behind:

 1. alice opens a vm-request issue (#42) with the issue form;
 2. senior-a adds "approved": the vm-request workflow's approver check passes;
 3. vm_request.py from-issue and check write the request and the tfvars;
 4. terraform test plans the tfvars against the mock providers;
 5. "apply": the VM is put into the fake NetBox and fake Proxmox with the
    values from that plan (no real apply: there are no real servers);
 6. 7 days before expiry, expiry_warning.py warns alice once on #42;
 7. alice comments "/extend 30" and senior-b adds "extend-approved":
    vm_extend.py moves expires_at in NetBox;
 8. alice opens a vm-resize issue (#43) and senior-a adds "resize-approved":
    vm_resize.py writes the new tfvars, Terraform plans it, the plan is posted
    on #43, and the resize is "applied" to both fakes from that plan;
 9. the weekly drift check finds no drift and opens no issue;
10. 7 days before the new date, the owner gets a new warning;
11. the VM expires: netbox_expired_vms.py lists it, vm_expiry_issue.py opens
    the daily expiry issue, and Slack gets exactly one alert over two days.

Each step has its own fixed date, so the test never depends on today.
Nothing real is contacted and no credentials are used: the tokens are the
fake ones from fakes.py, and the Terraform providers are mocks.

Terraform must be installed and terraform/ initialised
(terraform -chdir=terraform init -backend=false). Without them the test is
skipped, unless VM_E2E=require (set by "make check"), which makes it fail.

Run from the repo root:  python3 -m unittest scripts/tests/test_end_to_end.py -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # fakes.py, when run alone
import drift_check
import expiry_warning
import netbox_expired_vms
import pr_plan_comment
import vm_expiry_issue
import vm_extend
import vm_request
import vm_resize
from fakes import (
    GH_TOKEN,
    NB_TOKEN,
    PVE_TOKEN,
    REPO_NAME,
    FakeGitHub,
    FakeNetBox,
    FakeProxmox,
    FakeSlack,
    ServerCase,
    nb_vm,
)

try:
    import yaml

    HAVE_YAML = True
except ImportError:  # pragma: no cover
    HAVE_YAML = False

REPO = Path(__file__).resolve().parents[2]
TERRAFORM = REPO / "terraform"
NETBOX_MOCK = TERRAFORM / "tests" / "mocks" / "netbox.tfmock.hcl"
VM_REQUEST_WORKFLOW = REPO / ".github" / "workflows" / "vm-request.yml"

# The fixed dates of the story.
OPENED = "2026-12-01"  # request opened and approved; expires 30 days later
FIRST_EXPIRY = "2026-12-31"
DAY_BEFORE_WARNING = "2026-12-23"
WARNING_DAY = "2026-12-24"  # 7 days before FIRST_EXPIRY; also the day of the extension
NEW_EXPIRY = "2027-01-30"  # FIRST_EXPIRY + 30 days
RESIZE_DAY = "2026-12-28"
DRIFT_DAY = "2027-01-04"  # a Monday, like the drift-check schedule
SECOND_WARNING_DAY = "2027-01-23"
LAST_DAY = NEW_EXPIRY  # a VM is expired from the day after expires_at
EXPIRED_DAY = "2027-01-31"
NEXT_DAY = "2027-02-01"

VM_NAME = "dev-kafka-test"
OWNER_EMAIL = "alice@example.org"
NETBOX_ID = 7
VMID = 120


def terraform_ready() -> bool:
    return shutil.which("terraform") is not None and (TERRAFORM / ".terraform" / "providers").is_dir()


def run(main, *args) -> tuple[int, str, str]:
    """Run a script's main() in this process. (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main([str(a) for a in args])
    return code, out.getvalue(), err.getvalue()


def request_issue_body() -> str:
    """The markdown GitHub writes for .github/ISSUE_TEMPLATE/vm-request.yml."""
    fields = {
        "VM name": VM_NAME,
        "CPU cores": "2",
        "RAM (GiB)": "4",
        "Disk (GiB)": "40",
        "VLAN": "99 - test (10.99.99.0/24)",
        "Owner email": OWNER_EMAIL,
        "Reason": "Kafka upgrade test",
        "Expiry date": FIRST_EXPIRY,
    }
    return "\n\n".join(f"### {label}\n\n{value}" for label, value in fields.items())


def resize_issue_body() -> str:
    """The markdown GitHub writes for .github/ISSUE_TEMPLATE/vm-resize.yml."""
    fields = {
        "VM name": VM_NAME,
        "New CPU cores": "4",
        "New RAM (GiB)": "8",
        "New disk (GiB)": "60",
        "Reason": "Kafka needs more memory for the load test",
    }
    return "\n\n".join(f"### {label}\n\n{value}" for label, value in fields.items())


def labeled_event(number: int, label: str, sender: str) -> dict:
    """The "issues: labeled" event, as GitHub writes it to $GITHUB_EVENT_PATH."""
    issue = FakeGitHub.public(FakeGitHub.issues[number])
    return {"action": "labeled", "label": {"name": label}, "issue": issue, "sender": {"login": sender}}


def mock_ip_address() -> str:
    """The address the mock NetBox hands out (netbox_available_ip_address in the mock file)."""
    block = NETBOX_MOCK.read_text(encoding="utf-8").split('mock_resource "netbox_available_ip_address"')[1]
    return search(r'ip_address\s*=\s*"([^"]+)"', block).group(1)


###############################################################################
# Reading the plan
###############################################################################


def search(pattern: str, text: str, flags: int = 0) -> re.Match[str]:
    match = re.search(pattern, text, flags)
    if not match:
        raise AssertionError(f"{pattern!r} not found in:\n{text}")
    return match


def resource_block(plan: str, address: str) -> str:
    """The text of one resource in the plan printed by terraform test -verbose."""
    # The resource ends at the first "}" at its own indent (4 spaces); nested blocks are indented deeper.
    match = re.search(rf"^  # {re.escape(address)} will be created\n(.*?)^    }}$", plan, re.M | re.S)
    if not match:
        raise AssertionError(f"{address} is not in the plan:\n{plan}")
    return match.group(1)


def attribute(block: str, name: str) -> str:
    """The planned value of an attribute: the text after "+ name =", first match."""
    match = re.search(rf"^\s*\+ {re.escape(name)}\s*=\s*(.+?)\s*$", block, re.M)
    if not match:
        raise AssertionError(f"no {name!r} in:\n{block}")
    return match.group(1)


def string(value: str) -> str:
    return json.loads(value)


def planned_vm(plan: str) -> dict:
    """What Terraform would create, read from the plan, in NetBox's and Proxmox's terms."""
    nb = resource_block(plan, "netbox_virtual_machine.this")
    pve = resource_block(plan, "proxmox_virtual_environment_vm.this")
    tags = search(r"^\s*\+ tags\s*=\s*\[(.*?)\]", pve, re.M | re.S).group(1)
    custom_fields = {
        key: string(attribute(nb, f'"{key}"'))
        for key in ("requester", "purpose", "ticket", "created_at", "expires_at", "managed_by")
    }
    return {
        "name": string(attribute(nb, "name")),
        "vcpus": int(attribute(nb, "vcpus")),
        "memory_mb": int(attribute(nb, "memory_mb")),
        "disk_size_mb": int(attribute(nb, "disk_size_mb")),
        "custom_fields": custom_fields,
        "pve_name": string(attribute(pve, "name")),
        "node": string(attribute(pve, "node_name")),
        "cores": int(attribute(pve, "cores")),
        "dedicated": int(attribute(pve, "dedicated")),
        "disk_gb": int(attribute(search(r"^ +\+ disk \{\n(.*?)^ +\}$", pve, re.M | re.S).group(1), "size")),
        "tags": sorted(string(t) for t in re.findall(r'"[^"]*"', tags)),
    }


###############################################################################
# The test
###############################################################################


class VmLife(ServerCase):
    def setUp(self):
        need = os.environ.get("VM_E2E", "")
        if need == "skip":
            self.skipTest("VM_E2E=skip: run alone by `make e2e`")
        if not terraform_ready():
            message = "needs terraform and an initialised terraform/ (terraform -chdir=terraform init -backend=false)"
            if need == "require":
                self.fail(f"VM_E2E=require: {message}")
            self.skipTest(message)
        super().setUp()
        os.environ["SLACK_WEBHOOK_URL"] = self.slack_url  # undone by ServerCase's env patch
        self.out = self.tmp / "out"
        self.out.mkdir()

    # Helpers ##################################################################

    def write_event(self, event: dict, name: str) -> Path:
        path = self.tmp / name
        path.write_text(json.dumps(event), encoding="utf-8")
        return path

    def terraform_plan(self, tfvars: Path, name: str) -> str:
        """terraform test with the mock providers, as the vm-request and vm-resize workflows run it."""
        result = subprocess.run(
            ["terraform", "test", "-no-color", "-verbose", "-test-directory=tests/request", f"-var-file={tfvars}"],
            cwd=TERRAFORM,
            capture_output=True,
            text=True,
            timeout=600,
            env={**os.environ, "TF_IN_AUTOMATION": "true", "TF_INPUT": "false"},
        )
        plan = result.stdout + result.stderr
        (self.out / name).write_text(plan, encoding="utf-8")
        self.assertEqual(result.returncode, 0, plan)
        self.assertIn("1 passed, 0 failed", plan)
        return plan

    def approval_step(self) -> str:
        """The shell of the vm-request workflow's "Check who approved" step."""
        workflow = yaml.safe_load(VM_REQUEST_WORKFLOW.read_text(encoding="utf-8"))
        return next(s["run"] for s in workflow["jobs"]["check"]["steps"] if s.get("name") == "Check who approved")

    def warnings(self, number: int) -> list[str]:
        return [c for c in FakeGitHub.bot_comments(number) if "vm-expiry-warning" in c]

    def daily_expiry_run(self, today: str) -> tuple[int, dict, str]:
        """The vm-expiry workflow's first two steps for one day."""
        code, out, err = run(netbox_expired_vms.main, "--json", "--today", today)
        report = self.out / f"expired-{today}.json"
        report.write_text(out, encoding="utf-8")
        _, issue_out, issue_err = run(vm_expiry_issue.main, report)
        self.assertNotIn("error", issue_err)
        return code, json.loads(out), issue_out

    def find_and_warn(self, today: str) -> dict:
        """The vm-expiry workflow's warning steps for one day."""
        code, out, err = run(expiry_warning.main, "find", "--days", "7", "--today", today)
        self.assertEqual(code, 0, err)
        report = self.out / f"expiring-{today}.json"
        report.write_text(out, encoding="utf-8")
        code, post_out, err = run(expiry_warning.main, "post", report)
        self.assertEqual(code, 0, err)
        return {"report": json.loads(out), "output": post_out}

    # The story ################################################################

    @unittest.skipIf(not HAVE_YAML, "PyYAML is not installed")
    def test_whole_life_of_a_vm(self):
        # 1. alice opens a request with the issue form.
        FakeGitHub.add_issue(
            42,
            author="alice",
            labels=("vm-request",),
            title=f"VM request: {VM_NAME}",
            body=request_issue_body(),
            updated_at=f"{OPENED}T09:00:00Z",
        )

        # 2. senior-a adds "approved". The workflow's own approver check runs
        #    with a stub gh, which must not be called when the approval is good.
        FakeGitHub.issues[42]["labels"].append({"name": "approved"})
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "gh"
        stub.write_text('#!/bin/sh\necho "gh $*" >> "$GH_LOG"\n', encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        step = subprocess.run(
            ["bash", "-e", "-c", self.approval_step()],
            capture_output=True,
            text=True,
            timeout=60,
            env={
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "GH_LOG": str(self.tmp / "gh.log"),
                "ISSUE": "42",
                "APPROVER": "senior-a",
                "AUTHOR": "alice",
                "APPROVERS": os.environ["VM_APPROVERS"],
            },
        )
        self.assertEqual(step.returncode, 0, step.stdout + step.stderr)
        self.assertIn("Approved by senior-a", step.stdout)
        self.assertFalse((self.tmp / "gh.log").exists(), "gh must not be called for a good approval")

        # 3. vm_request.py reads the issue and writes the tfvars.
        event = self.write_event(labeled_event(42, "approved", "senior-a"), "approved.json")
        code, _, err = run(vm_request.main, "from-issue", event, "-o", self.out / "request.json")
        self.assertEqual(code, 0, err)
        request = json.loads((self.out / "request.json").read_text())
        self.assertEqual((request["name"], request["vlan"], request["ticket"]), (VM_NAME, "99", "GH-42"))
        tfvars = self.out / "terraform.tfvars"
        code, _, err = run(vm_request.main, "check", self.out / "request.json", "-o", tfvars, "--today", OPENED)
        self.assertEqual(code, 0, err)
        self.assertIn(f"State key: vm-requests/{VM_NAME}/terraform.tfstate", err)
        text = tfvars.read_text()
        self.assertIn(f'created_at          = "{OPENED}"', text)
        self.assertIn("ttl_days            = 30", text)
        # No secret is set in the file: those come from TF_VAR_* secrets.
        self.assertNotRegex(
            text,
            r"(?m)^(proxmox_endpoint|proxmox_api_token|netbox_url|netbox_api_token"
            r"|ssh_public_keys)\s*=",
        )

        # 4. Terraform plans it against the mock providers.
        plan = planned_vm(self.terraform_plan(tfvars, "plan-request.txt"))
        self.assertEqual(
            plan["custom_fields"],
            {
                "requester": OWNER_EMAIL,
                "purpose": "Kafka upgrade test",
                "ticket": "GH-42",
                "created_at": OPENED,
                "expires_at": FIRST_EXPIRY,
                "managed_by": "terraform",
            },
        )
        self.assertEqual((plan["vcpus"], plan["memory_mb"], plan["disk_size_mb"]), (2, 4096, 40 * 1024))
        self.assertEqual((plan["pve_name"], plan["cores"], plan["dedicated"], plan["disk_gb"]), (VM_NAME, 2, 4096, 40))
        self.assertEqual(plan["tags"], [f"expires-{FIRST_EXPIRY}", "terraform"])

        # 5. "Apply": the VM shows up in NetBox and Proxmox as the plan says.
        ip = mock_ip_address()
        vm = nb_vm(
            NETBOX_ID,
            plan["name"],
            FIRST_EXPIRY,
            vcpus=float(plan["vcpus"]),
            memory=plan["memory_mb"],
            disk=plan["disk_size_mb"],
            ip=ip,
        )
        vm["custom_fields"] = dict(plan["custom_fields"])
        FakeNetBox.vms = [vm]
        FakeProxmox.add(
            VMID,
            plan["pve_name"],
            cores=plan["cores"],
            memory=plan["dedicated"],
            disk=f"{plan['disk_gb']}G",
            ip=ip,
            node=plan["node"],
            tags=";".join(plan["tags"]),
        )
        code, _, err = run(drift_check.main, "check", "--today", OPENED)
        self.assertEqual(code, drift_check.EXIT_OK, err)  # what was built matches on both sides

        # 6. No warning 8 days before; one warning 7 days before, never twice.
        self.assertEqual(self.find_and_warn(DAY_BEFORE_WARNING)["report"]["expiring"], [])
        self.assertEqual(self.warnings(42), [])
        day = self.find_and_warn(WARNING_DAY)
        self.assertEqual(
            [(r["name"], r["days_left"], r["ticket"]) for r in day["report"]["expiring"]], [(VM_NAME, 7, "GH-42")]
        )
        [warning] = self.warnings(42)
        self.assertIn(f"@alice, the VM `{VM_NAME}` expires in **7 days**, on **{FIRST_EXPIRY}**", warning)
        self.assertIn("`/extend 30`", warning)
        self.assertIn("already warned", self.find_and_warn(WARNING_DAY)["output"])  # a rerun
        self.assertEqual(len(self.warnings(42)), 1)

        # 7. alice asks for 30 more days and senior-b approves it.
        FakeGitHub.add_comment(42, "/extend 30", login="alice", created_at=f"{WARNING_DAY}T09:00:00Z")
        FakeGitHub.issues[42]["labels"].append({"name": "extend-approved"})
        FakeGitHub.issues[42]["updated_at"] = f"{WARNING_DAY}T10:00:00Z"  # when the label was added
        event = self.write_event(labeled_event(42, "extend-approved", "Senior-B"), "extend.json")
        nb_writes = len(FakeNetBox.writes())
        code, out, err = run(vm_extend.main, event, "--today", WARNING_DAY)
        self.assertEqual(code, vm_extend.EXIT_OK, out + err)
        self.assertEqual(FakeNetBox.by_id(NETBOX_ID)["custom_fields"]["expires_at"], NEW_EXPIRY)
        [patch] = FakeNetBox.writes()[nb_writes:]
        self.assertEqual(patch["body"], {"custom_fields": {"expires_at": NEW_EXPIRY}})  # nothing else changed
        self.assertIn(
            f"`expires_at` is now **{NEW_EXPIRY}** (was {FIRST_EXPIRY}, +30 days), approved by @Senior-B",
            FakeGitHub.bot_comments(42)[-1],
        )
        self.assertNotIn("extend-approved", FakeGitHub.labels(42))
        self.assertEqual(FakeProxmox.writes(), [])  # Proxmox is never changed by a script

        # 8. alice asks for a bigger VM; senior-a approves it.
        FakeGitHub.add_issue(
            43,
            author="alice",
            labels=("vm-resize", "resize-approved"),
            title=f"Resize {VM_NAME}",
            body=resize_issue_body(),
        )
        event = self.write_event(labeled_event(43, "resize-approved", "senior-a"), "resize.json")
        resized = self.out / "resize.tfvars"
        code, out, err = run(
            vm_resize.main, event, "-o", resized, "--about", self.out / "about.md", "--today", RESIZE_DAY
        )
        self.assertEqual(code, vm_resize.EXIT_OK, out + err)
        text = resized.read_text()
        # The owner, ticket and dates come from NetBox, so the extension is kept.
        for line in (
            "cpu_cores           = 4",
            "memory_mb           = 8192",
            "disk_gb             = 60",
            'ticket              = "GH-42"',
            f'created_at          = "{OPENED}"',
            "ttl_days            = 60",
        ):
            self.assertIn(line, text)
        plan_text = self.terraform_plan(resized, "plan-resize.txt")
        code, out, err = run(
            lambda argv: pr_plan_comment.main(
                argv,
                environ={
                    "GITHUB_TOKEN": GH_TOKEN,
                    "GITHUB_REPOSITORY": REPO_NAME,
                    "GITHUB_API_URL": self.gh_url,
                    "PR_NUMBER": "43",
                },
            ),
            "--mode",
            "mock",
            "--plan",
            self.out / "plan-resize.txt",
            "--exit-code",
            "0",
            "--about-file",
            self.out / "about.md",
        )
        self.assertEqual(code, 0, out + err)
        [plan_comment] = FakeGitHub.bot_comments(43)
        self.assertIn(f"**Resize of `{VM_NAME}`**, approved by @senior-a", plan_comment)
        self.assertIn("| RAM (GiB) | 4 | 8 ✏️ |", plan_comment)
        # "Apply" the resize: Terraform sets the new size and the same expires_at on both sides.
        plan = planned_vm(plan_text)
        self.assertEqual(plan["custom_fields"]["expires_at"], NEW_EXPIRY)
        self.assertEqual(plan["tags"], [f"expires-{NEW_EXPIRY}", "terraform"])
        vm.update(vcpus=float(plan["vcpus"]), memory=plan["memory_mb"], disk=plan["disk_size_mb"])
        vm["custom_fields"] = dict(plan["custom_fields"])
        FakeProxmox.add(
            VMID,
            plan["pve_name"],
            cores=plan["cores"],
            memory=plan["dedicated"],
            disk=f"{plan['disk_gb']}G",
            ip=ip,
            node=plan["node"],
            tags=";".join(plan["tags"]),
        )

        # 9. The weekly drift check finds nothing and opens no issue.
        drift = self.out / "drift.json"
        code, out, err = run(drift_check.main, "check", "--json", drift, "--today", DRIFT_DAY)
        self.assertEqual(code, drift_check.EXIT_OK, out + err)
        self.assertEqual(json.loads(drift.read_text())["problems"], [])
        code, out, err = run(drift_check.main, "issue", drift)
        self.assertEqual(code, 0, err)
        self.assertIn("no drift and no open report: nothing to do", out)
        self.assertEqual(FakeGitHub.open_issues("vm-drift"), [])

        # 10. The new date gets its own warning, 7 days before it.
        self.find_and_warn(SECOND_WARNING_DAY)
        self.assertEqual(len(self.warnings(42)), 2)
        self.assertIn(f"on **{NEW_EXPIRY}**", self.warnings(42)[-1])

        # 11. Not expired on its last day; expired the day after.
        code, report, out = self.daily_expiry_run(LAST_DAY)
        self.assertEqual((code, report["expired"]), (netbox_expired_vms.EXIT_OK, []))
        self.assertEqual(FakeGitHub.open_issues("vm-expiry"), [])
        code, report, out = self.daily_expiry_run(EXPIRED_DAY)
        self.assertEqual(code, netbox_expired_vms.EXIT_EXPIRED_FOUND)
        self.assertEqual(
            [(r["name"], r["expires_at"], r["days_overdue"]) for r in report["expired"]], [(VM_NAME, NEW_EXPIRY, 1)]
        )
        [issue] = FakeGitHub.open_issues("vm-expiry")
        self.assertIn(f"`{VM_NAME}`", issue["body"])
        self.assertIn(NEW_EXPIRY, issue["body"])
        self.assertEqual(len(FakeSlack.messages), 1)
        self.assertIn(f"{VM_NAME} expired on {NEW_EXPIRY}", FakeSlack.messages[0])
        # The next day: the issue is updated, but Slack is not told again.
        self.daily_expiry_run(NEXT_DAY)
        [issue] = FakeGitHub.open_issues("vm-expiry")
        self.assertIn(NEXT_DAY, issue["body"])
        self.assertEqual(len(FakeSlack.messages), 1)

        # Over the whole life: no script wrote to Proxmox, NetBox was changed
        # only by the extension, and every request carried only the fake tokens.
        self.assertEqual(FakeProxmox.writes(), [])
        self.assertEqual([w["method"] for w in FakeNetBox.writes()], ["PATCH"])
        self.assertTrue(all(r["auth"] == f"Token {NB_TOKEN}" for r in FakeNetBox.requests))
        self.assertTrue(all(r["auth"] == f"PVEAPIToken={PVE_TOKEN}" for r in FakeProxmox.requests))
        self.assertTrue(all(r["auth"] in (f"Bearer {GH_TOKEN}", f"token {GH_TOKEN}") for r in FakeGitHub.requests))


if __name__ == "__main__":
    unittest.main()
