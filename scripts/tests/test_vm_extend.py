"""Tests for vm_extend.py and the vm-extend workflow.

A fake NetBox and a fake GitHub run on 127.0.0.1 (tests/fakes.py). No real
NetBox, GitHub or credentials are used.

Run from the repo root:  python3 -m unittest discover -s scripts/tests -v
"""

import contextlib
import datetime as dt
import io
import json
import os
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import vm_extend as script
from fakes import NB_TOKEN, NOW, FakeGitHub, FakeNetBox, ServerCase, nb_vm

try:
    import yaml

    HAVE_YAML = True
except ImportError:  # pragma: no cover
    HAVE_YAML = False

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "vm-extend.yml"
TODAY = "2026-12-01"  # latest allowed date: 2027-03-01


class Extend(ServerCase):
    def setUp(self):
        super().setUp()
        FakeGitHub.add_issue(42, author="alice", labels=("vm-request", "extend-approved"))
        FakeNetBox.vms = [
            nb_vm(7, "dev-kafka-test", "2026-12-08", ticket="GH-42"),
            nb_vm(8, "dev-other", "2026-12-08", ticket="GH-43"),
        ]

    def event(self, sender="senior-a", label="extend-approved", updated_at=NOW):
        issue = dict(FakeGitHub.issues[42], updated_at=updated_at)
        issue.pop("_comments")
        return {"action": "labeled", "label": {"name": label}, "issue": issue, "sender": {"login": sender}}

    def run_extend(self, event=None, today=TODAY):
        path = self.tmp / "event.json"
        path.write_text(json.dumps(event or self.event()))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main([str(path), "--today", today])
        return code, out.getvalue(), err.getvalue()

    def expires_at(self, id_=7):
        return FakeNetBox.by_id(id_)["custom_fields"]["expires_at"]

    def assertRefused(self, reason, **kwargs):
        before = self.expires_at()
        code, _, err = self.run_extend(**kwargs)
        self.assertEqual(code, script.EXIT_REFUSED, err)
        last = FakeGitHub.bot_comments(42)[-1]
        self.assertTrue(last.startswith("The extension was **refused**: "), last)
        self.assertIn(reason, last)
        self.assertIn("Nothing was changed.", last)
        self.assertEqual(FakeNetBox.writes(), [])
        self.assertEqual(self.expires_at(), before)
        self.assertNotIn("extend-approved", FakeGitHub.labels(42))
        return last

    # --- extended -----------------------------------------------------------

    def test_extends_expires_at_in_netbox(self):
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        code, out, err = self.run_extend()
        self.assertEqual(code, script.EXIT_OK, err)
        self.assertEqual(self.expires_at(), "2027-01-07")
        [patch] = FakeNetBox.writes()
        self.assertEqual(patch["path"], "/api/virtualization/virtual-machines/7/")
        self.assertEqual(patch["body"], {"custom_fields": {"expires_at": "2027-01-07"}})
        self.assertEqual(patch["auth"], f"Token {NB_TOKEN}")
        cf = FakeNetBox.by_id(7)["custom_fields"]
        self.assertEqual((cf["ticket"], cf["managed_by"], cf["created_at"]), ("GH-42", "terraform", "2026-11-01"))
        self.assertEqual(self.expires_at(8), "2026-12-08")  # the other VM is untouched
        [comment] = FakeGitHub.bot_comments(42)
        self.assertIn(
            "Extended `dev-kafka-test`: `expires_at` is now **2027-01-07** "
            "(was 2026-12-08, +30 days), approved by @senior-a.",
            comment,
        )
        self.assertIn("Extended", out)
        self.assertNotIn("extend-approved", FakeGitHub.labels(42))
        self.assertIn("vm-request", FakeGitHub.labels(42))

    def test_exactly_ninety_days_from_today_is_allowed(self):
        FakeNetBox.by_id(7)["custom_fields"]["expires_at"] = "2027-02-01"
        FakeGitHub.add_comment(42, "/extend 28", login="alice")
        self.assertEqual(self.run_extend()[0], script.EXIT_OK)
        self.assertEqual(self.expires_at(), "2027-03-01")

    def test_approver_names_are_not_case_sensitive(self):
        FakeGitHub.add_comment(42, "/extend 10", login="alice")
        self.assertEqual(self.run_extend(self.event(sender="senior-b"))[0], script.EXIT_OK)

    def test_newest_command_wins_and_text_around_it_is_fine(self):
        FakeGitHub.add_comment(42, "/extend 90", login="alice", created_at="2026-11-29T10:00:00Z")
        FakeGitHub.add_comment(
            42, "Thanks!\n/extend 14\nfor the load test", login="Alice", created_at="2026-11-30T10:00:00Z"
        )
        self.assertEqual(self.run_extend()[0], script.EXIT_OK)
        self.assertEqual(self.expires_at(), "2026-12-22")

    def test_extends_an_expired_vm_if_the_new_date_is_in_the_future(self):
        FakeNetBox.by_id(7)["custom_fields"]["expires_at"] = "2026-11-25"
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        self.assertEqual(self.run_extend()[0], script.EXIT_OK)
        self.assertEqual(self.expires_at(), "2026-12-25")

    # --- refused ------------------------------------------------------------

    def test_refused_more_than_ninety_days_from_today(self):
        FakeNetBox.by_id(7)["custom_fields"]["expires_at"] = "2027-02-15"
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        self.assertRefused(
            "2027-02-15 + 30 days is 2027-03-17, 106 days from today. "
            "At most 90 days from today are allowed (latest 2027-03-01)"
        )

    def test_refused_when_the_new_date_is_still_past(self):
        FakeNetBox.by_id(7)["custom_fields"]["expires_at"] = "2026-11-01"
        FakeGitHub.add_comment(42, "/extend 10", login="alice")
        self.assertRefused("2026-11-01 + 10 days is 2026-11-11, which is not after today (2026-12-01)")

    def test_refused_approver_not_a_senior(self):
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        self.assertRefused("@mallory is not in VM_APPROVERS", event=self.event(sender="mallory"))

    def test_refused_owner_approves_own_extension(self):
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        with mock.patch.dict(os.environ, {"VM_APPROVERS": "alice,senior-a"}):
            self.assertRefused("cannot be approved by the owner", event=self.event(sender="Alice"))

    def test_refused_without_approvers(self):
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        with mock.patch.dict(os.environ, {"VM_APPROVERS": " , "}):
            self.assertRefused("VM_APPROVERS is not set")

    def test_refused_without_a_command(self):
        FakeGitHub.add_comment(42, "please extend it", login="alice")
        self.assertRefused("no `/extend <days>` comment by the owner @alice was found")

    def test_command_by_someone_else_is_ignored(self):
        FakeGitHub.add_comment(42, "/extend 30", login="senior-a")
        FakeGitHub.add_comment(42, "/extend 30", login="github-actions[bot]", type_="Bot")
        self.assertRefused("no `/extend <days>` comment by the owner")

    def test_refused_bad_number_of_days(self):
        for text, shown in (
            ("/extend", "`/extend`"),
            ("/extend abc", "`/extend abc`"),
            ("/extend 0", "`/extend 0`"),
            ("/extend 91", "`/extend 91`"),
            ("/extend -5", "`/extend -5`"),
            ("/extend 30 days", "`/extend 30 days`"),
            ("/extend 1`0", "`/extend 1'0`"),
        ):
            with self.subTest(text=text):
                FakeGitHub.issues[42]["labels"].append({"name": "extend-approved"})
                FakeGitHub.add_comment(42, text, login="alice")
                self.assertRefused(f"{shown} is not valid. Use a whole number of days from 1 to 90")

    def test_comment_written_after_the_approval_is_not_used(self):
        FakeGitHub.add_comment(42, "/extend 10", login="alice", created_at="2026-11-30T10:00:00Z")
        FakeGitHub.add_comment(42, "/extend 90", login="alice", created_at="2026-12-01T06:00:05Z")
        self.assertEqual(self.run_extend()[0], script.EXIT_OK)
        self.assertEqual(self.expires_at(), "2026-12-18")

    def test_refused_comment_edited_after_the_approval(self):
        FakeGitHub.add_comment(
            42, "/extend 80", login="alice", created_at="2026-11-30T10:00:00Z", updated_at="2026-12-01T06:00:05Z"
        )
        self.assertRefused("was edited after the label was added")

    def test_refused_command_used_twice(self):
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        self.assertEqual(self.run_extend()[0], script.EXIT_OK)
        FakeNetBox.requests.clear()
        FakeGitHub.issues[42]["labels"].append({"name": "extend-approved"})
        code, _, _ = self.run_extend()
        self.assertEqual(code, script.EXIT_REFUSED)
        self.assertIn("already used", FakeGitHub.bot_comments(42)[-1])
        self.assertEqual(FakeNetBox.writes(), [])
        self.assertEqual(self.expires_at(), "2027-01-07")

    def test_refused_when_netbox_has_no_vm_or_two(self):
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        FakeNetBox.vms[0]["custom_fields"]["ticket"] = "GH-420"
        code, _, _ = self.run_extend()
        self.assertEqual(code, script.EXIT_REFUSED)
        self.assertIn("NetBox has 0 Terraform-managed VMs with ticket `GH-42`", FakeGitHub.bot_comments(42)[-1])
        FakeNetBox.vms = [
            nb_vm(7, "dev-a", "2026-12-08", ticket="GH-42"),
            nb_vm(9, "dev-b", "2026-12-08", ticket="GH-42"),
        ]
        FakeGitHub.issues[42]["labels"].append({"name": "extend-approved"})
        self.run_extend()
        self.assertIn("NetBox has 2 Terraform-managed VMs", FakeGitHub.bot_comments(42)[-1])
        self.assertEqual(FakeNetBox.writes(), [])

    def test_hand_built_vm_is_never_changed(self):
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        FakeNetBox.vms[0]["custom_fields"]["managed_by"] = None
        self.assertRefused("NetBox has 0 Terraform-managed VMs")

    def test_refused_invalid_expires_at(self):
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        FakeNetBox.by_id(7)["custom_fields"]["expires_at"] = None
        code, _, _ = self.run_extend()
        self.assertEqual(code, script.EXIT_REFUSED)
        self.assertIn("has no valid `expires_at`", FakeGitHub.bot_comments(42)[-1])

    def test_refused_without_netbox_secrets(self):
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        with mock.patch.dict(os.environ, {"NETBOX_TOKEN": ""}):
            self.assertRefused("NETBOX_URL and NETBOX_WRITE_TOKEN are not both set")
        self.assertEqual(FakeNetBox.requests, [])

    def test_refused_on_an_issue_that_is_not_a_request(self):
        FakeGitHub.issues[42]["labels"] = [{"name": "bug"}, {"name": "extend-approved"}]
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        self.assertRefused("this is not a `vm-request` issue")

    # --- errors and other labels --------------------------------------------

    def test_netbox_outage_changes_nothing(self):
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        FakeNetBox.fail_with = 503
        code, _, err = self.run_extend()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("HTTP 503", err)
        self.assertIn("The extension **failed**", FakeGitHub.bot_comments(42)[-1])
        self.assertNotIn(NB_TOKEN, FakeGitHub.bot_comments(42)[-1])
        self.assertNotIn("extend-approved", FakeGitHub.labels(42))
        self.assertEqual(self.expires_at(), "2026-12-08")

    def test_github_error(self):
        FakeGitHub.fail_on = ("GET", "/comments", 500)
        code, _, err = self.run_extend()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("HTTP 500", err)
        self.assertEqual(FakeNetBox.requests, [])

    def test_missing_github_settings(self):
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        for name in ("GITHUB_TOKEN", "GITHUB_REPOSITORY"):
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: ""}):
                code, _, err = self.run_extend()
                self.assertEqual(code, script.EXIT_ERROR)
                self.assertIn("GITHUB_TOKEN and GITHUB_REPOSITORY must be set", err)
        self.assertEqual(FakeGitHub.requests + FakeNetBox.requests, [])
        self.assertEqual(self.expires_at(), "2026-12-08")

    def test_label_that_cannot_be_removed_is_an_error(self):
        # The date was changed and the comment posted. If the label then stays, the run must not look fine:
        # the label still says "approved" for the next /extend.
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        FakeGitHub.fail_on = ("DELETE", "/labels/", 500)
        code, _, err = self.run_extend()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("error: DELETE", err)
        self.assertIn("HTTP 500", err)
        self.assertIn("extend-approved", FakeGitHub.labels(42))

    def test_label_already_removed_by_a_person_is_fine(self):
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        FakeGitHub.fail_on = ("DELETE", "/labels/", 404)
        code, out, err = self.run_extend()
        self.assertEqual(code, script.EXIT_OK, err)
        self.assertEqual(self.expires_at(), "2027-01-07")

    def test_other_label_does_nothing(self):
        FakeGitHub.add_comment(42, "/extend 30", login="alice")
        code, out, _ = self.run_extend(self.event(label="approved"))
        self.assertEqual(code, script.EXIT_OK)
        self.assertIn("nothing to do", out)
        self.assertEqual(FakeGitHub.requests, [])
        self.assertEqual(FakeNetBox.requests, [])

    def test_bad_event_file(self):
        path = self.tmp / "event.json"
        for bad in ("{x", json.dumps({"issue": {}}), json.dumps({"issue": {"number": 1, "user": {}}})):
            path.write_text(bad)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = script.main([str(path)])
            self.assertEqual(code, script.EXIT_ERROR)
            self.assertIn("not a GitHub issues event", err.getvalue())
        self.assertEqual(FakeGitHub.requests, [])


class NewDate(unittest.TestCase):
    def test_times_from_github(self):
        self.assertEqual(
            script.parse_time("2026-12-01T06:00:00Z"), dt.datetime(2026, 12, 1, 6, 0, tzinfo=dt.timezone.utc)
        )
        # No time, or text that is not a time, is "unknown", never an error.
        for bad in (None, 1764568800, "", "yesterday", "2026-13-01T00:00:00Z"):
            self.assertIsNone(script.parse_time(bad), bad)

    def test_limits(self):
        today = dt.date(2026, 12, 1)
        self.assertEqual(script.new_date(dt.date(2026, 12, 8), 30, today), dt.date(2027, 1, 7))
        self.assertEqual(script.new_date(dt.date(2026, 11, 30), 2, today), dt.date(2026, 12, 2))
        self.assertEqual(script.new_date(dt.date(2027, 2, 28), 1, today), dt.date(2027, 3, 1))
        with self.assertRaises(script.Refused):
            script.new_date(dt.date(2026, 11, 30), 1, today)  # lands on today: not after today
        with self.assertRaises(script.Refused):
            script.new_date(dt.date(2027, 3, 1), 1, today)


@unittest.skipIf(not HAVE_YAML, "PyYAML not installed")
class Workflow(unittest.TestCase):
    # Set in setUpClass.
    wf: dict[str | bool, Any]  # PyYAML reads the key "on" as True
    job: dict[str, Any]

    @classmethod
    def setUpClass(cls):
        cls.wf = yaml.safe_load(WORKFLOW.read_text())
        cls.job = cls.wf["jobs"]["extend"]

    def test_runs_only_when_extend_approved_is_added_to_a_request(self):
        self.assertEqual(self.wf.get("on", self.wf.get(True)), {"issues": {"types": ["labeled"]}})
        self.assertEqual(
            self.job["if"],
            "github.event.label.name == 'extend-approved' && contains(github.event.issue.labels.*.name, 'vm-request')",
        )

    def test_uses_the_write_token_and_the_approvers(self):
        [step] = [s for s in self.job["steps"] if "run" in s]
        self.assertEqual(
            step["env"],
            {
                "GITHUB_TOKEN": "${{ github.token }}",
                "VM_APPROVERS": "${{ vars.VM_APPROVERS }}",
                "NETBOX_URL": "${{ secrets.NETBOX_URL }}",
                "NETBOX_TOKEN": "${{ secrets.NETBOX_WRITE_TOKEN }}",
            },
        )
        self.assertIn('scripts/vm_extend.py "$GITHUB_EVENT_PATH"', step["run"])
        self.assertNotIn("${{", step["run"])  # nothing from the event is pasted into the shell
        self.assertIn("pipefail", step["shell"])

    def test_permissions_and_concurrency(self):
        self.assertEqual(self.wf["permissions"], {"contents": "read"})
        self.assertEqual(self.job["permissions"], {"contents": "read", "issues": "write"})
        self.assertFalse(self.wf["concurrency"]["cancel-in-progress"])
        self.assertEqual(self.job["environment"], "vm-extend")


if __name__ == "__main__":
    unittest.main()
