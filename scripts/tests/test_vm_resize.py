"""Tests for vm_resize.py, the vm-resize issue form and the vm-resize workflow.

A fake NetBox and a fake GitHub run on 127.0.0.1 (tests/fakes.py). No real
NetBox, GitHub or credentials are used. If Terraform is installed and
terraform/ is initialised, the generated tfvars is also checked by Terraform
itself with the mock providers.

Run from the repo root:  python3 -m unittest discover -s scripts/tests -v
"""

import contextlib
import datetime as dt
import io
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import pr_plan_comment
import vm_request
import vm_resize as script
from fakes import GH_TOKEN, NB_TOKEN, FakeGitHub, FakeNetBox, ServerCase, nb_vm

try:
    import yaml

    HAVE_YAML = True
except ImportError:  # pragma: no cover
    HAVE_YAML = False

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "vm-resize.yml"
TEMPLATE = REPO / ".github" / "ISSUE_TEMPLATE" / "vm-resize.yml"
TODAY = "2026-12-01"
CONFIG = vm_request.load_config(vm_request.DEFAULT_CONFIG)


def issue_body(name="dev-kafka-test", cpu="4", ram="8", disk="80", reason="The load test needs more memory"):
    fields = [
        ("VM name", name),
        ("New CPU cores", cpu),
        ("New RAM (GiB)", ram),
        ("New disk (GiB)", disk),
        ("Reason", reason),
    ]
    return "\n\n".join(f"### {label}\n\n{value if value is not None else '_No response_'}" for label, value in fields)


def tfvars_dict(text):
    """key = value lines of a generated tfvars, values parsed as JSON."""
    return {
        k.strip(): json.loads(v)
        for k, v in (line.split("=", 1) for line in text.splitlines() if line and not line.startswith("#"))
    }


###############################################################################
# Parts
###############################################################################


class Parts(unittest.TestCase):
    def test_limits_are_the_same_as_for_a_request(self):
        for field, (low, high) in vm_request.LIMITS.items():
            good = {"cpu": 2, "ram_gb": 4, "disk_gb": 40, "reason": "x"}
            for value in (low, high):
                sizes, _ = script.check_sizes({**good, field: str(value)})
                self.assertEqual(sizes[field], value)
            for value in (low - 1, high + 1):
                with self.assertRaisesRegex(
                    script.Refused, re.escape(f"{script.SIZE_FIELDS[field]}: {value} must be from {low} to {high}")
                ):
                    script.check_sizes({**good, field: str(value)})

    def test_all_size_problems_at_once(self):
        with self.assertRaises(script.Refused) as ctx:
            script.check_sizes({"cpu": "lots", "ram_gb": "0", "reason": " "})
        text = str(ctx.exception)
        for part in (
            "CPU cores: `lots` must be a whole number",
            "RAM (GiB): 0 must be from 1 to 64",
            "Disk (GiB): missing",
            "Reason: missing",
        ):
            self.assertIn(part, text)

    def test_reason_too_long(self):
        with self.assertRaisesRegex(script.Refused, "201 characters, at most 200"):
            script.check_sizes({"cpu": 1, "ram_gb": 1, "disk_gb": 8, "reason": "x" * 201})

    def test_disk_can_grow_or_stay_but_not_shrink(self):
        now = {"cpu": 2, "ram_mb": 4096, "disk_mb": 40960}
        script.check_change({"cpu": 2, "ram_gb": 4, "disk_gb": 41}, now)
        script.check_change({"cpu": 4, "ram_gb": 4, "disk_gb": 40}, now)
        script.check_change({"cpu": 1, "ram_gb": 2, "disk_gb": 40}, now)  # CPU and RAM may go down
        with self.assertRaisesRegex(script.Refused, "the disk cannot shrink: 39 GiB is smaller than the 40 GiB"):
            script.check_change({"cpu": 4, "ram_gb": 8, "disk_gb": 39}, now)
        with self.assertRaisesRegex(script.Refused, "nothing to change"):
            script.check_change({"cpu": 2, "ram_gb": 4, "disk_gb": 40}, now)

    def test_numbers_from_netbox(self):
        self.assertEqual(
            [script.whole(v) for v in (2, 2.0, "2.00", None, "x", 2.5, -1)], [2, 2, 2, None, None, None, None]
        )

    def test_vlan_from_the_primary_ip(self):
        self.assertEqual(script.vlan_of(nb_vm(1, "dev-a", "2027-01-01"), CONFIG), 99)
        with self.assertRaisesRegex(script.Refused, "in none of the VLANs"):
            script.vlan_of(nb_vm(1, "dev-a", "2027-01-01", ip="10.1.2.3/24"), CONFIG)
        with self.assertRaisesRegex(script.Refused, "no primary IPv4 address"):
            script.vlan_of(nb_vm(1, "dev-a", "2027-01-01", ip=None), CONFIG)

    def test_created_at_is_kept_when_it_fits(self):
        today = dt.date(2026, 12, 1)
        values, notes = script.build_tfvars(
            nb_vm(1, "dev-a", "2026-12-20", ticket="GH-1", created_at="2026-11-20"),
            {"cpu": 4, "ram_gb": 8, "disk_gb": 80},
            CONFIG,
            today,
        )
        self.assertEqual((values["created_at"], values["ttl_days"]), ("2026-11-20", 30))
        self.assertEqual(notes, [])

    def test_created_at_moves_after_a_long_extension(self):
        today = dt.date(2026, 12, 1)
        values, notes = script.build_tfvars(
            nb_vm(1, "dev-a", "2027-02-15", ticket="GH-1", created_at="2026-11-01"),
            {"cpu": 4, "ram_gb": 8, "disk_gb": 80},
            CONFIG,
            today,
        )
        self.assertEqual((values["created_at"], values["ttl_days"]), ("2026-12-01", 76))
        self.assertIn("`created_at` changes from 2026-11-01 to 2026-12-01", notes[0])

    def test_form_matches_the_script(self):
        if not HAVE_YAML:
            self.skipTest("PyYAML not installed")
        form = yaml.safe_load(TEMPLATE.read_text())
        self.assertEqual(form["labels"], [script.REQUEST_LABEL])
        fields = {f["attributes"]["label"]: f["id"] for f in form["body"] if f["type"] != "markdown"}
        self.assertEqual(fields, script.RESIZE_FIELDS)
        self.assertTrue(all(f["validations"]["required"] for f in form["body"] if f["type"] != "markdown"))


###############################################################################
# The run against fake NetBox and fake GitHub
###############################################################################


class ResizeCase(ServerCase):
    """Fake issue #57 asking to resize dev-kafka-test, and the VM in NetBox. No tests here."""

    def setUp(self):
        super().setUp()
        FakeGitHub.add_issue(57, author="alice", labels=("vm-resize", "resize-approved"))
        FakeGitHub.issues[57]["body"] = issue_body()
        FakeNetBox.vms = [
            nb_vm(7, "dev-kafka-test", "2026-12-20", ticket="GH-42", created_at="2026-11-20"),
            nb_vm(8, "dev-other", "2026-12-20", ticket="GH-43"),
        ]

    def event(self, sender="senior-a", body=None, labels=None):
        issue = {k: v for k, v in FakeGitHub.issues[57].items() if k != "_comments"}
        if body is not None:
            issue["body"] = body
        if labels is not None:
            issue["labels"] = [{"name": n} for n in labels]
        return {"action": "labeled", "label": {"name": "resize-approved"}, "issue": issue, "sender": {"login": sender}}

    def run_resize(self, event=None, today=TODAY):
        path = self.tmp / "event.json"
        path.write_text(json.dumps(event or self.event()))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main(
                [
                    str(path),
                    "-o",
                    str(self.tmp / "terraform.tfvars"),
                    "--about",
                    str(self.tmp / "about.md"),
                    "--today",
                    today,
                ]
            )
        return code, out.getvalue(), err.getvalue()

    def assertRefused(self, reason, **kwargs):
        code, _, err = self.run_resize(**kwargs)
        self.assertEqual(code, script.EXIT_REFUSED, err)
        [comment] = FakeGitHub.bot_comments(57)
        self.assertTrue(comment.startswith("The resize was **refused**: "), comment)
        self.assertIn(reason, comment)
        self.assertIn("Nothing was planned or changed.", comment)
        self.assertNotIn("resize-approved", FakeGitHub.labels(57))
        self.assertFalse((self.tmp / "terraform.tfvars").exists())
        self.assertFalse((self.tmp / "about.md").exists())
        self.assertEqual(FakeNetBox.writes(), [])
        return comment


class Resize(ResizeCase):
    # --- accepted -------------------------------------------------------------

    def test_writes_the_new_tfvars_from_netbox_and_the_issue(self):
        code, out, err = self.run_resize()
        self.assertEqual(code, script.EXIT_OK, err)
        self.assertIn("Resize of dev-kafka-test is valid: 4 CPU, 8 GiB RAM, 80 GiB disk.", out)
        self.assertIn("State key: vm-requests/dev-kafka-test/terraform.tfstate", out)
        text = (self.tmp / "terraform.tfvars").read_text()
        self.assertTrue(text.startswith("# Generated by scripts/vm_resize.py from issue #57 and NetBox."))
        values = tfvars_dict(text)
        self.assertEqual(
            {k: values[k] for k in ("vm_name", "cpu_cores", "memory_mb", "disk_gb")},
            {"vm_name": "dev-kafka-test", "cpu_cores": 4, "memory_mb": 8192, "disk_gb": 80},
        )
        # From NetBox, not from the resize issue: the ticket stays the original request's.
        self.assertEqual(
            {
                k: values[k]
                for k in ("requester", "purpose", "ticket", "created_at", "ttl_days", "netbox_prefix", "vlan_id")
            },
            {
                "requester": "alice@example.org",
                "purpose": "Kafka upgrade test",
                "ticket": "GH-42",
                "created_at": "2026-11-20",
                "ttl_days": 30,
                "netbox_prefix": "10.99.99.0/24",
                "vlan_id": 99,
            },
        )
        for key, value in CONFIG["placement"].items():
            self.assertEqual(values[key], value)
        # The script itself posts nothing on success: the plan comment comes next.
        self.assertEqual(FakeGitHub.writes(), [])
        self.assertIn("resize-approved", FakeGitHub.labels(57))
        self.assertTrue(FakeNetBox.requests)
        self.assertTrue(all(r["method"] == "GET" and r["auth"] == f"Token {NB_TOKEN}" for r in FakeNetBox.requests))

    def test_same_tfvars_as_a_new_request_with_the_new_size(self):
        """Same keys and values as vm_request.py would write, so Terraform finds the same VM."""
        self.run_resize()
        resized = tfvars_dict((self.tmp / "terraform.tfvars").read_text())
        clean, errors = vm_request.check_request(
            {
                "name": "dev-kafka-test",
                "cpu": 4,
                "ram_gb": 8,
                "disk_gb": 80,
                "vlan": 99,
                "owner": "alice@example.org",
                "reason": "Kafka upgrade test",
                "expires_at": "2026-12-20",
                "ticket": "GH-42",
            },
            CONFIG,
            dt.date(2026, 11, 20),
        )
        self.assertEqual(errors, [])
        self.assertEqual(resized, vm_request.tfvars_values(clean, CONFIG, dt.date(2026, 11, 20)))

    def test_about_text_for_the_plan_comment(self):
        FakeGitHub.issues[57]["body"] = issue_body(reason="needs @senior-b `more` <b>RAM</b>")
        self.run_resize()
        about = (self.tmp / "about.md").read_text()
        self.assertIn(
            "**Resize of `dev-kafka-test`**, approved by @senior-a. NetBox VM ID `7`, "
            "ticket `GH-42`, owner `alice@example.org`.",
            about,
        )
        self.assertIn("| CPU cores | 2 | 4 ✏️ |", about)
        self.assertIn("| RAM (GiB) | 4 | 8 ✏️ |", about)
        self.assertIn("| Disk (GiB) | 40 | 80 ✏️ |", about)
        self.assertIn("Reason: `needs @senior-b 'more' <b>RAM</b>`", about)  # one code span: no ping, no HTML
        self.assertIn("artifact `vm-resize-57`", about)
        self.assertIn("State key: `vm-requests/dev-kafka-test/terraform.tfstate`", about)

    def test_unchanged_values_are_not_marked(self):
        FakeGitHub.issues[57]["body"] = issue_body(cpu="2", ram="4", disk="60")
        self.assertEqual(self.run_resize()[0], script.EXIT_OK)
        about = (self.tmp / "about.md").read_text()
        self.assertIn("| CPU cores | 2 | 2 |", about)
        self.assertIn("| Disk (GiB) | 40 | 60 ✏️ |", about)

    def test_keeps_an_extended_expiry_date(self):
        # Extended with /extend to 97 days after created_at: more than Terraform's 90.
        FakeNetBox.by_id(7)["custom_fields"]["expires_at"] = "2027-02-25"
        self.assertEqual(self.run_resize()[0], script.EXIT_OK)
        values = tfvars_dict((self.tmp / "terraform.tfvars").read_text())
        self.assertEqual((values["created_at"], values["ttl_days"]), (TODAY, 86))
        self.assertEqual(
            dt.date.fromisoformat(values["created_at"]) + dt.timedelta(days=values["ttl_days"]), dt.date(2027, 2, 25)
        )
        self.assertIn("Note: `created_at` changes", (self.tmp / "about.md").read_text())

    # --- refused --------------------------------------------------------------

    def test_refused_disk_shrink(self):
        FakeGitHub.issues[57]["body"] = issue_body(disk="30")
        self.assertRefused(
            "the disk cannot shrink: 30 GiB is smaller than the 40 GiB it has now. "
            "Proxmox can only grow a disk. Ask for 40 GiB or more."
        )

    def test_refused_non_senior(self):
        self.assertRefused("@mallory is not in VM_APPROVERS", event=self.event(sender="mallory"))
        self.assertEqual(FakeNetBox.requests, [])

    def test_refused_self_approval(self):
        with mock.patch.dict(os.environ, {"VM_APPROVERS": "alice,senior-a"}):
            self.assertRefused(
                "a resize cannot be approved by the person who asked for it", event=self.event(sender="Alice")
            )

    def test_refused_without_approvers(self):
        with mock.patch.dict(os.environ, {"VM_APPROVERS": ""}):
            self.assertRefused("VM_APPROVERS is not set")

    def test_refused_vm_not_in_netbox(self):
        FakeGitHub.issues[57]["body"] = issue_body(name="dev-nope")
        self.assertRefused("there is no VM named `dev-nope` in NetBox")

    def test_refused_vm_not_managed_by_terraform(self):
        FakeNetBox.by_id(7)["custom_fields"]["managed_by"] = None
        self.assertRefused("the VM `dev-kafka-test` is not managed by Terraform")

    def test_refused_two_vms_with_the_name(self):
        FakeNetBox.vms.append(nb_vm(9, "dev-kafka-test", "2026-12-20", ticket="GH-44"))
        self.assertRefused("NetBox has 2 Terraform-managed VMs named `dev-kafka-test`")

    def test_refused_bad_name(self):
        for name in ("prod-db", "dev-a/../dev-b", "dev-A"):
            with self.subTest(name=name):
                FakeGitHub.reset()
                FakeGitHub.add_issue(57, author="alice", labels=("vm-resize", "resize-approved"))
                FakeNetBox.requests.clear()
                self.assertRefused("is not a valid VM name", event=self.event(body=issue_body(name=name)))
                self.assertEqual(FakeNetBox.requests, [])

    def test_refused_sizes_out_of_limits(self):
        FakeGitHub.issues[57]["body"] = issue_body(cpu="17", ram="65", disk="501")
        comment = self.assertRefused("the new size is not valid:")
        for line in (
            "- CPU cores: 17 must be from 1 to 16",
            "- RAM (GiB): 65 must be from 1 to 64",
            "- Disk (GiB): 501 must be from 8 to 500",
        ):
            self.assertIn(line, comment)

    def test_refused_missing_field(self):
        FakeGitHub.issues[57]["body"] = issue_body(ram=None)
        self.assertRefused("- RAM (GiB): missing")

    def test_refused_field_typed_twice(self):
        FakeGitHub.issues[57]["body"] = issue_body(reason="x\n\n### New disk (GiB)\n\n10")
        self.assertRefused("appears more than once")

    def test_refused_nothing_to_change(self):
        FakeGitHub.issues[57]["body"] = issue_body(cpu="2", ram="4", disk="40")
        self.assertRefused("nothing to change")

    def test_refused_expired_vm(self):
        FakeNetBox.by_id(7)["custom_fields"]["expires_at"] = "2026-11-30"
        self.assertRefused("the VM expires on 2026-11-30, which is not after today (2026-12-01). Extend it first")

    def test_refused_bad_netbox_record(self):
        FakeNetBox.by_id(7)["custom_fields"]["requester"] = "not an email"
        comment = self.assertRefused("the VM's NetBox record has values Terraform would not accept")
        self.assertIn("NOC must fix NetBox", comment)

    def test_refused_unknown_disk_size(self):
        FakeNetBox.by_id(7)["disk"] = None
        self.assertRefused("NetBox has no disk size for the VM")

    def test_refused_without_netbox_secrets(self):
        with mock.patch.dict(os.environ, {"NETBOX_URL": ""}):
            self.assertRefused("NETBOX_URL and NETBOX_TOKEN are not both set")

    def test_refused_on_an_issue_that_is_not_a_resize(self):
        self.assertRefused("this is not a `vm-resize` issue", event=self.event(labels=("vm-request",)))

    # --- errors -----------------------------------------------------------------

    def test_refused_primary_ip_that_is_not_an_address(self):
        FakeNetBox.by_id(7)["primary_ip4"]["address"] = "dhcp"
        comment = self.assertRefused("the VM has no primary IPv4 address in NetBox, so its VLAN is not known")
        self.assertIn("NOC must check NetBox", comment)
        self.assertFalse((self.tmp / "terraform.tfvars").exists())

    def test_refused_expiry_date_that_cannot_be_read(self):
        FakeNetBox.by_id(7)["custom_fields"]["expires_at"] = "next month"
        self.assertRefused("the VM has no valid `expires_at` in NetBox. NOC must fix it")
        self.assertFalse((self.tmp / "terraform.tfvars").exists())

    def test_missing_github_settings(self):
        for name in ("GITHUB_TOKEN", "GITHUB_REPOSITORY"):
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: ""}):
                code, _, err = self.run_resize()
                self.assertEqual(code, script.EXIT_ERROR)
                self.assertIn("GITHUB_TOKEN and GITHUB_REPOSITORY must be set", err)
        self.assertEqual(FakeGitHub.requests + FakeNetBox.requests, [])

    def test_bad_config_file_stops_before_anything_is_read(self):
        event = self.tmp / "event.json"
        event.write_text(json.dumps(self.event()))
        config = self.tmp / "config.json"
        config.write_text(json.dumps({"vlans": {"99": {"netbox_prefix": None}}}))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main(
                [
                    str(event),
                    "-o",
                    str(self.tmp / "terraform.tfvars"),
                    "--about",
                    str(self.tmp / "about.md"),
                    "--config",
                    str(config),
                ]
            )
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn(f"error: config {config}: bad VLAN entry 99", err.getvalue())
        self.assertEqual(FakeGitHub.requests + FakeNetBox.requests, [])
        self.assertFalse((self.tmp / "terraform.tfvars").exists())

    def test_netbox_outage(self):
        FakeNetBox.fail_with = 503
        code, _, err = self.run_resize()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("HTTP 503", err)
        [comment] = FakeGitHub.bot_comments(57)
        self.assertIn("The resize **failed**: NetBox could not be read", comment)
        self.assertNotIn(NB_TOKEN, comment)
        self.assertNotIn("resize-approved", FakeGitHub.labels(57))
        self.assertFalse((self.tmp / "terraform.tfvars").exists())

    def test_github_error(self):
        FakeGitHub.fail_on = ("POST", "/comments", 500)
        code, _, err = self.run_resize(event=self.event(sender="mallory"))
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("HTTP 500", err)

    def test_wrong_label_or_bad_event(self):
        event = self.event()
        event["label"]["name"] = "approved"
        code, _, err = self.run_resize(event=event)
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("the label is not 'resize-approved'", err)
        code, _, err = self.run_resize(event={"issue": {"number": 57}})
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("not a GitHub issues event", err)
        self.assertEqual(FakeGitHub.requests, [])
        self.assertEqual(FakeNetBox.requests, [])


###############################################################################
# End to end: vm_resize.py -> (plan) -> pr_plan_comment.py on the issue
###############################################################################

MOCK_PLAN = """tests/request/generated_tfvars.tftest.hcl... in progress
  run "generated_tfvars_plan"... pass

Terraform will perform the following actions:

  # netbox_virtual_machine.this will be created
  + resource "netbox_virtual_machine" "this" {
      + memory_mb = 8192
      + vcpus     = 4
    }

Plan: 5 to add, 0 to change, 0 to destroy.
tests/request/generated_tfvars.tftest.hcl... tearing down
tests/request/generated_tfvars.tftest.hcl... pass

Success! 1 passed, 0 failed.
"""


class EndToEnd(ResizeCase):
    def post_plan(self, plan=MOCK_PLAN, exit_code="0"):
        (self.tmp / "plan.txt").write_text(plan)
        env = {
            "GITHUB_TOKEN": GH_TOKEN,
            "GITHUB_REPOSITORY": "noc/vm-automation",
            "GITHUB_API_URL": self.gh_url,
            "PR_NUMBER": "57",
            "GITHUB_SERVER_URL": "https://github.example.test",
            "GITHUB_RUN_ID": "99",
        }
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pr_plan_comment.main(
                [
                    "--mode",
                    "mock",
                    "--plan",
                    str(self.tmp / "plan.txt"),
                    "--exit-code",
                    exit_code,
                    "--about-file",
                    str(self.tmp / "about.md"),
                ],
                env,
            )
        self.assertEqual(code, pr_plan_comment.EXIT_OK, err.getvalue())
        return out.getvalue()

    def test_plan_comment_on_the_resize_issue(self):
        self.assertEqual(self.run_resize()[0], script.EXIT_OK)
        self.assertIn("created comment", self.post_plan())
        [comment] = FakeGitHub.bot_comments(57)
        self.assertTrue(comment.startswith(pr_plan_comment.MARKER))
        self.assertIn("### Terraform plan: ✅ Plan: 5 to add, 0 to change, 0 to destroy", comment)
        self.assertIn("**Resize of `dev-kafka-test`**", comment)
        self.assertIn("| RAM (GiB) | 4 | 8 ✏️ |", comment)
        self.assertIn("without the VM's Terraform state", comment)
        self.assertIn("must show only changes in place (`~`)", comment)
        self.assertNotIn("example request", comment)
        self.assertIn("+ vcpus     = 4", comment)
        self.assertNotIn("tftest.hcl...", comment)
        self.assertIn("[workflow run](https://github.example.test/noc/vm-automation/actions/runs/99)", comment)

    def test_approving_again_updates_the_same_comment(self):
        self.run_resize()
        self.post_plan()
        FakeGitHub.issues[57]["body"] = issue_body(disk="100")
        self.run_resize()
        self.assertIn("updated comment", self.post_plan())
        [comment] = FakeGitHub.bot_comments(57)
        self.assertIn("| Disk (GiB) | 40 | 100 ✏️ |", comment)

    def test_failed_plan_is_shown_open(self):
        self.run_resize()
        self.post_plan("Error: Invalid value for variable\n", exit_code="1")
        comment = FakeGitHub.bot_comments(57)[0]
        self.assertIn("### Terraform plan: ❌ failed (exit code 1)", comment)
        self.assertIn("<details open>", comment)
        self.assertIn("**Resize of `dev-kafka-test`**", comment)


@unittest.skipIf(
    shutil.which("terraform") is None or not (REPO / "terraform" / ".terraform" / "providers").is_dir(),
    "needs terraform and an initialised terraform/ (terraform init -backend=false)",
)
class TerraformAcceptsTheTfvars(ResizeCase):
    def test_generated_tfvars_pass_terraform(self):
        self.assertEqual(self.run_resize()[0], script.EXIT_OK)
        result = subprocess.run(
            [
                "terraform",
                "test",
                "-no-color",
                "-test-directory=tests/request",
                f"-var-file={self.tmp / 'terraform.tfvars'}",
            ],
            cwd=REPO / "terraform",
            capture_output=True,
            text=True,
            timeout=300,
            env={**os.environ, "TF_IN_AUTOMATION": "1"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("1 passed, 0 failed", result.stdout)


###############################################################################
# The workflow file
###############################################################################


@unittest.skipIf(not HAVE_YAML, "PyYAML not installed")
class Workflow(unittest.TestCase):
    # Set in setUpClass.
    wf: dict[str | bool, Any]  # PyYAML reads the key "on" as True
    job: dict[str, Any]
    steps: dict[str, dict[str, Any]]

    @classmethod
    def setUpClass(cls):
        cls.wf = yaml.safe_load(WORKFLOW.read_text())
        cls.job = cls.wf["jobs"]["check"]
        cls.steps = {s.get("name") or s.get("uses"): s for s in cls.job["steps"]}

    def test_runs_only_when_resize_approved_is_added_to_a_resize_issue(self):
        self.assertEqual(self.wf.get("on", self.wf.get(True)), {"issues": {"types": ["labeled"]}})
        self.assertEqual(
            self.job["if"],
            "github.event.label.name == 'resize-approved' && contains(github.event.issue.labels.*.name, 'vm-resize')",
        )

    def test_permissions(self):
        self.assertEqual(self.wf["permissions"], {"contents": "read"})
        self.assertEqual(self.job["permissions"], {"contents": "read", "issues": "write"})

    def test_check_step_gets_the_read_only_netbox_token_and_the_approvers(self):
        step = self.steps["Check the resize request"]
        self.assertEqual(
            step["env"],
            {
                "GITHUB_TOKEN": "${{ github.token }}",
                "VM_APPROVERS": "${{ vars.VM_APPROVERS }}",
                "NETBOX_URL": "${{ secrets.NETBOX_URL }}",
                "NETBOX_TOKEN": "${{ secrets.NETBOX_TOKEN }}",
            },
        )
        self.assertIn(
            'scripts/vm_resize.py "$GITHUB_EVENT_PATH" -o out/terraform.tfvars --about out/about.md', step["run"]
        )

    def test_no_secrets_outside_the_check_step(self):
        for name, step in self.steps.items():
            if name != "Check the resize request":
                self.assertNotIn("secrets.", json.dumps(step), name)
        self.assertNotIn("secrets.", json.dumps(self.job.get("env", {})))

    def test_plan_uses_mock_providers_and_the_plan_comment_script(self):
        plan = self.steps["Plan with Terraform (mock providers)"]["run"]
        self.assertIn("-backend=false", plan)
        self.assertIn("-test-directory=tests/request", plan)
        post = self.steps["Post the plan comment"]
        self.assertEqual(post["if"], "always() && steps.request.outcome == 'success'")
        self.assertEqual(post["env"]["PR_NUMBER"], "${{ github.event.issue.number }}")
        self.assertIn("scripts/pr_plan_comment.py --mode mock", post["run"])
        self.assertIn("--about-file out/about.md", post["run"])

    def test_nothing_from_the_issue_is_pasted_into_a_shell(self):
        for name, step in self.steps.items():
            self.assertNotRegex(step.get("run", ""), r"\$\{\{\s*github\.event", name)

    def test_artifact_only_after_a_good_plan(self):
        upload = self.steps["Upload the tfvars"]
        self.assertEqual(upload["if"], "steps.plan.outputs.exit_code == '0'")
        self.assertEqual(upload["with"]["name"], "vm-resize-${{ github.event.issue.number }}")


if __name__ == "__main__":
    unittest.main()
