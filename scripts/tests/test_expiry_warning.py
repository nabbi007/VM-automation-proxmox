"""Tests for expiry_warning.py and its steps in the vm-expiry workflow.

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
import expiry_warning as script
from fakes import GH_TOKEN, NB_TOKEN, FakeGitHub, FakeNetBox, ServerCase, nb_vm

try:
    import yaml

    HAVE_YAML = True
except ImportError:  # pragma: no cover
    HAVE_YAML = False

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "vm-expiry.yml"
TODAY = "2026-12-01"


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = script.main(list(args))
    return code, out.getvalue(), err.getvalue()


class Find(unittest.TestCase):
    def test_window_is_today_to_seven_days_inclusive(self):
        today = dt.date(2026, 12, 1)
        vms = [
            nb_vm(1, "dev-yesterday", "2026-11-30"),
            nb_vm(2, "dev-today", "2026-12-01"),
            nb_vm(3, "dev-seven", "2026-12-08"),
            nb_vm(4, "dev-eight", "2026-12-09"),
            nb_vm(5, "dev-three", "2026-12-04T00:00:00Z"),
            nb_vm(6, "dev-bad", "soon"),
            nb_vm(7, "hand-built", "2026-12-02", managed_by=None),
        ]
        rows, invalid = script.find_expiring(vms, today, 7)
        self.assertEqual(
            [(r["name"], r["days_left"]) for r in rows], [("dev-today", 0), ("dev-three", 3), ("dev-seven", 7)]
        )
        self.assertEqual(rows[0]["ticket"], "GH-2")
        self.assertEqual([v["name"] for v in invalid], ["dev-bad"])

    def test_ticket_to_issue_number(self):
        self.assertEqual(script.issue_number("GH-42"), 42)
        for bad in (None, "", "SUPPORT-42", "GH-0", "GH-42x", "gh-42", "GH-42\n", 42):
            self.assertIsNone(script.issue_number(bad), bad)


class FindFromNetBox(ServerCase):
    def test_reads_netbox_and_prints_json(self):
        FakeNetBox.vms = [nb_vm(1, "dev-a", "2026-12-05"), nb_vm(2, "dev-b", "2027-01-30")]
        code, out, err = run("find", "--today", TODAY)
        self.assertEqual(code, script.EXIT_OK, err)
        report = json.loads(out)
        self.assertEqual(report["today"], TODAY)
        self.assertEqual(
            report["expiring"],
            [{"id": 1, "name": "dev-a", "expires_at": "2026-12-05", "days_left": 4, "ticket": "GH-1"}],
        )
        self.assertTrue(all(r["method"] == "GET" for r in FakeNetBox.requests))
        self.assertTrue(all(r["auth"] == f"Token {NB_TOKEN}" for r in FakeNetBox.requests))

    def test_days_option(self):
        FakeNetBox.vms = [nb_vm(1, "dev-a", "2026-12-05")]
        self.assertEqual(json.loads(run("find", "--today", TODAY, "--days", "3")[1])["expiring"], [])

    def test_invalid_expiry_date_is_warned_about_and_left_out(self):
        FakeNetBox.vms = [nb_vm(1, "dev-a", "2026-12-05"), nb_vm(2, "dev-bad", "soon")]
        code, out, err = run("find", "--today", TODAY)
        self.assertEqual(code, script.EXIT_OK)
        self.assertEqual([r["name"] for r in json.loads(out)["expiring"]], ["dev-a"])
        self.assertEqual(err.strip(), "warning: VM 'dev-bad' (id 2) has an invalid expires_at")

    def test_negative_days_is_refused_before_netbox_is_read(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stop:
            script.main(["find", "--days", "-1"])
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("--days must be 0 or more", err.getvalue())
        self.assertEqual(FakeNetBox.requests, [])

    def test_netbox_error(self):
        FakeNetBox.fail_with = 403
        code, out, err = run("find", "--today", TODAY)
        self.assertEqual((code, out), (script.EXIT_ERROR, ""))
        self.assertIn("HTTP 403", err)

    def test_missing_netbox_settings(self):
        with mock.patch.dict(os.environ, {"NETBOX_TOKEN": ""}):
            code, _, err = run("find")
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("NETBOX_URL and NETBOX_TOKEN", err)


class Post(ServerCase):
    def post(self, *rows):
        path = self.tmp / "expiring.json"
        path.write_text(json.dumps({"today": TODAY, "days": 7, "expiring": list(rows)}))
        return run("post", str(path))

    @staticmethod
    def row(id_=42, name="dev-kafka-test", expires_at="2026-12-08", days_left=7, ticket=None):
        return {
            "id": id_,
            "name": name,
            "expires_at": expires_at,
            "days_left": days_left,
            "ticket": ticket or f"GH-{id_}",
        }

    def test_mentions_the_owner_and_says_how_many_days(self):
        FakeGitHub.add_issue(42, author="alice")
        code, out, err = self.post(self.row())
        self.assertEqual(code, script.EXIT_OK, err)
        self.assertEqual(out.strip(), "warned dev-kafka-test on #42: 7 day(s) left")
        [body] = FakeGitHub.comments(42)
        self.assertTrue(body.startswith(script.marker(42, "2026-12-08")))
        self.assertIn("@alice, the VM `dev-kafka-test` expires in **7 days**, on **2026-12-08** (7 days left).", body)
        self.assertIn("`/extend 30`", body)
        self.assertIn("`extend-approved`", body)
        self.assertTrue(all(r["auth"] == f"Bearer {GH_TOKEN}" for r in FakeGitHub.requests))

    def test_one_day_and_today(self):
        FakeGitHub.add_issue(1)
        FakeGitHub.add_issue(2)
        self.post(self.row(1, "dev-a", "2026-12-02", 1), self.row(2, "dev-b", TODAY, 0))
        self.assertIn("expires in **1 day**, on **2026-12-02** (1 day left)", FakeGitHub.comments(1)[0])
        self.assertIn("expires **today**, on **2026-12-01** (0 days left)", FakeGitHub.comments(2)[0])

    def test_never_twice_for_the_same_vm_and_date(self):
        FakeGitHub.add_issue(42)
        self.post(self.row())
        FakeGitHub.requests.clear()
        # The next days, and a rerun on the same day: the date is the same.
        for days_left in (7, 6, 1):
            code, out, _ = self.post(self.row(days_left=days_left))
            self.assertEqual(code, script.EXIT_OK)
            self.assertEqual(out.strip(), "dev-kafka-test: already warned on #42 for 2026-12-08")
        self.assertEqual(FakeGitHub.writes(), [])
        self.assertEqual(len(FakeGitHub.comments(42)), 1)

    def test_a_new_date_gets_a_new_warning(self):
        FakeGitHub.add_issue(42)
        self.post(self.row())
        self.post(self.row(expires_at="2026-12-07", days_left=6))
        self.assertEqual(len(FakeGitHub.bot_comments(42)), 2)

    def test_two_vms_on_one_issue_are_warned_separately(self):
        FakeGitHub.add_issue(42)
        self.post(self.row(42), self.row(43, "dev-other", ticket="GH-42"))
        self.assertEqual(len(FakeGitHub.comments(42)), 2)

    def test_marker_pasted_by_a_person_does_not_count(self):
        FakeGitHub.add_issue(42)
        FakeGitHub.add_comment(42, script.marker(42, "2026-12-08"), login="alice")
        self.post(self.row())
        self.assertEqual(len(FakeGitHub.bot_comments(42)), 1)

    def test_finds_the_old_warning_on_a_later_page(self):
        FakeGitHub.page_size = 2
        FakeGitHub.add_issue(42)
        self.post(self.row())
        for i in range(5):
            FakeGitHub.add_comment(42, f"chat {i}")
        _, out, _ = self.post(self.row())
        self.assertIn("already warned", out)
        self.assertEqual(len(FakeGitHub.bot_comments(42)), 1)

    def test_skips_vms_without_a_request_issue(self):
        FakeGitHub.add_issue(5, labels=("bug",))
        FakeGitHub.add_issue(6, pr=True)
        code, out, _ = self.post(
            self.row(1, "dev-a", ticket="SUPPORT-1234"), self.row(5, "dev-b"), self.row(6, "dev-c")
        )
        self.assertEqual(code, script.EXIT_OK)
        self.assertEqual(
            out.splitlines(),
            [
                "skipped dev-a: ticket 'SUPPORT-1234' is not GH-<issue number>",
                "skipped dev-b: #5 is not a vm-request issue",
                "skipped dev-c: #6 is not a vm-request issue",
            ],
        )
        self.assertEqual(FakeGitHub.writes(), [])

    def test_vm_name_cannot_inject_markdown_or_mentions(self):
        FakeGitHub.add_issue(42, author="alice")
        self.post(self.row(name="x` @senior <b>"))
        body = FakeGitHub.comments(42)[0]
        self.assertIn("the VM `x' @senior <b>` expires", body)
        self.assertEqual(body.count("@"), 2)  # @alice, and the one inside the code span

    def test_odd_login_is_not_mentioned(self):
        self.assertTrue(script.render_warning(self.row(), "evil login").split("\n")[1].startswith("Owner, "))

    def test_one_error_does_not_stop_the_others(self):
        FakeGitHub.add_issue(2)
        code, out, err = self.post(self.row(1, "dev-a"), self.row(2, "dev-b"))  # issue 1 does not exist
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("error: dev-a:", err)
        self.assertIn("HTTP 404", err)
        self.assertIn("warned dev-b on #2", out)

    def test_nothing_expiring(self):
        code, out, _ = self.post()
        self.assertEqual((code, out.strip()), (script.EXIT_OK, "No VM expires within 7 days."))
        self.assertEqual(FakeGitHub.requests, [])

    def test_bad_report_posts_nothing(self):
        FakeGitHub.add_issue(42)
        for bad in (
            "{x",
            "[]",
            json.dumps({"expiring": "no"}),
            json.dumps({"expiring": [{"name": "dev-a", "id": 1, "expires_at": "x", "days_left": 1}]}),
        ):
            with self.subTest(bad=bad):
                path = self.tmp / "bad.json"
                path.write_text(bad)
                code, _, err = run("post", str(path))
                self.assertEqual(code, script.EXIT_ERROR)
                self.assertIn("error:", err)
        self.assertEqual(FakeGitHub.requests, [])

    def test_missing_github_settings(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": ""}):
            code, _, err = self.post()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("GITHUB_TOKEN and GITHUB_REPOSITORY", err)


class EndToEnd(ServerCase):
    """fake NetBox -> find -> post -> fake GitHub, run on several days."""

    def day(self, today):
        code, out, err = run("find", "--today", today)
        self.assertEqual(code, script.EXIT_OK, err)
        path = self.tmp / "expiring.json"
        path.write_text(out)
        code, out, err = run("post", str(path))
        self.assertEqual(code, script.EXIT_OK, err)
        return out

    def test_warns_once_per_vm_and_date(self):
        FakeNetBox.vms = [nb_vm(42, "dev-kafka-test", "2026-12-10"), nb_vm(43, "dev-later", "2027-02-01")]
        FakeGitHub.add_issue(42, author="alice")
        FakeGitHub.add_issue(43, author="bob")
        self.assertEqual(self.day("2026-12-01").strip(), "No VM expires within 7 days.")
        self.assertIn("warned dev-kafka-test on #42: 7 day(s) left", self.day("2026-12-03"))
        self.assertIn("already warned", self.day("2026-12-03"))  # rerun
        self.assertIn("already warned", self.day("2026-12-09"))
        self.assertEqual(len(FakeGitHub.comments(42)), 1)
        self.assertIn("@alice", FakeGitHub.comments(42)[0])
        self.assertEqual(FakeGitHub.comments(43), [])
        self.assertEqual(FakeNetBox.writes(), [])


@unittest.skipIf(not HAVE_YAML, "PyYAML not installed")
class Workflow(unittest.TestCase):
    # Set in setUpClass.
    wf: dict[str | bool, Any]  # PyYAML reads the key "on" as True
    steps: dict[str, dict[str, Any]]

    @classmethod
    def setUpClass(cls):
        cls.wf = yaml.safe_load(WORKFLOW.read_text())
        cls.steps = {s.get("name"): s for s in cls.wf["jobs"]["report"]["steps"]}

    def test_find_gets_only_netbox_and_post_only_github(self):
        find = self.steps["Find VMs that expire within 7 days"]
        self.assertIn("scripts/expiry_warning.py find --days 7 > out/expiring.json", find["run"])
        self.assertEqual(
            find["env"], {"NETBOX_URL": "${{ secrets.NETBOX_URL }}", "NETBOX_TOKEN": "${{ secrets.NETBOX_TOKEN }}"}
        )
        post = self.steps["Warn the owners on their request issues"]
        self.assertIn("scripts/expiry_warning.py post out/expiring.json", post["run"])
        self.assertIn("set -o pipefail", post["run"])
        self.assertEqual(post["env"], {"GITHUB_TOKEN": "${{ github.token }}"})

    def test_runs_after_the_report_in_the_same_daily_job(self):
        names = list(self.steps)
        self.assertLess(
            names.index("Open, update or close the report issue"), names.index("Find VMs that expire within 7 days")
        )
        self.assertLess(
            names.index("Find VMs that expire within 7 days"), names.index("Warn the owners on their request issues")
        )


if __name__ == "__main__":
    unittest.main()
