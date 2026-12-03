"""Tests for the optional Slack alerts of vm_expiry_issue.py and drift_check.py.

A fake Slack webhook, a fake GitHub, a fake NetBox and a fake Proxmox run on
127.0.0.1 (tests/fakes.py). No real Slack, GitHub, NetBox, Proxmox or
credentials are used.

Run from the repo root:  python3 -m unittest discover -s scripts/tests -v
"""

import contextlib
import io
import json
import os
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import drift_check
import slack_alert
import vm_expiry_issue
from fakes import SLACK_PATH, FakeGitHub, FakeNetBox, FakeProxmox, FakeSlack, ServerCase, closed_port_url, nb_vm


def run(main, *args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(args))
    return code, out.getvalue(), err.getvalue()


###############################################################################
# The marker and the messages
###############################################################################


class Parts(unittest.TestCase):
    def test_marker_round_trip(self):
        body = "<!-- vm-drift -->\ntext\n"
        self.assertIsNone(slack_alert.read_alerted(body))
        marked = slack_alert.with_alerted(body, ["bb", "aa", "aa"])
        self.assertEqual(marked, "<!-- vm-drift -->\ntext\n<!-- slack-alerted: aa,bb -->\n")
        self.assertEqual(slack_alert.read_alerted(marked), ["aa", "bb"])
        # Setting it again replaces it; None removes it.
        self.assertEqual(slack_alert.read_alerted(slack_alert.with_alerted(marked, ["cc"])), ["cc"])
        self.assertEqual(slack_alert.with_alerted(marked, None), body)
        self.assertEqual(slack_alert.read_alerted(slack_alert.with_alerted(body, [])), [])

    def test_item_id_is_short_and_stable(self):
        self.assertEqual(slack_alert.item_id("dev-a: cpu differs"), slack_alert.item_id("dev-a: cpu differs"))
        self.assertNotEqual(slack_alert.item_id("dev-a"), slack_alert.item_id("dev-b"))
        self.assertRegex(slack_alert.item_id("x"), r"^[0-9a-f]{12}$")

    def test_values_cannot_mention_or_link(self):
        text = slack_alert.change_message(
            "VM drift",
            ["<!channel> & <https://evil|click>"],
            [],
            0,
            True,
            "https://github.example.test/o/r/issues/4",
            "#4",
        )
        self.assertIn("&lt;!channel&gt; &amp; &lt;https://evil|click&gt;", text)
        self.assertNotIn("<!channel>", text)
        self.assertIn("<https://github.example.test/o/r/issues/4|#4>", text)

    def test_long_lists_are_cut(self):
        lines = [f"dev-{i}: in NetBox but not in Proxmox" for i in range(25)]
        text = slack_alert.change_message("VM drift", lines, lines, 0, True, None, "#1")
        self.assertEqual(text.count("\n• "), 10)
        self.assertIn("…and 15 more in the issue.", text)

    def test_long_values_are_cut_to_one_short_line(self):
        long = "dev-a: " + "x" * 500 + "\nsecond line"
        text = slack_alert.change_message("VM drift", [long], [long], 0, True, None, "#1")
        bullet = text.split("\n")[1]
        self.assertEqual(len(bullet), len("• ") + slack_alert.MAX_LINE)
        self.assertTrue(bullet.startswith("• dev-a: xxx") and bullet.endswith("x…"), bullet)
        self.assertEqual(len(text.split("\n")), 2)  # the line break in the value is gone

    def test_bad_webhook_url_is_refused_without_showing_it(self):
        with self.assertRaises(slack_alert.SlackError) as ctx:
            slack_alert.post("hooks.slack.com/services/SECRET", "x")
        self.assertNotIn("SECRET", str(ctx.exception))


###############################################################################
# The drift report
###############################################################################


def drift(*lines):
    return {
        "today": "2026-12-07",
        "netbox_vms": 2,
        "proxmox_vms": 2,
        "problems": [{"vm": line.split(":")[0], "kind": "differs", "message": line} for line in lines],
    }


class DriftAlerts(ServerCase):
    A = "dev-a: cpu differs: NetBox 2, Proxmox 4"
    B = "dev-b: in NetBox (id 8) but not in Proxmox"
    C = "dev-c: ip prefix length differs for 10.99.99.44: NetBox /32, Proxmox /24"

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(
            os.environ, {"SLACK_WEBHOOK_URL": self.slack_url, "GITHUB_SERVER_URL": "https://github.example.test"}
        )
        env.start()
        self.addCleanup(env.stop)

    def week(self, *lines, today="2026-12-07"):
        path = self.tmp / "drift.json"
        report = drift(*lines)
        report["today"] = today
        path.write_text(json.dumps(report))
        return run(drift_check.main, "issue", str(path))

    def issue(self):
        [issue] = FakeGitHub.open_issues("vm-drift") or [None]
        return issue

    def assertNoSecret(self, *texts):
        for text in texts:
            self.assertNotIn(SLACK_PATH, text)
            self.assertNotIn("fakeSlackSecret", text)
            self.assertNotIn(self.slack_url, text)

    # --- new problems -------------------------------------------------------------

    def test_new_problems_send_one_message(self):
        code, out, err = self.week(self.A, self.B)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), ["opened #1", "Slack: alert sent"])
        [message] = FakeSlack.messages
        self.assertTrue(
            message.startswith(
                ":warning: *VM drift*: 2 problems. <https://github.example.test/noc/vm-automation/issues/1|#1>"
            )
        )
        self.assertIn(f"• {self.A}", message)
        self.assertIn(f"• {self.B}", message)
        self.assertEqual(FakeSlack.requests[0]["content_type"], "application/json")
        # The issue remembers what was alerted.
        self.assertEqual(
            sorted(slack_alert.read_alerted(self.issue()["body"]) or []),
            sorted(slack_alert.item_id(x) for x in (self.A, self.B)),
        )
        self.assertNoSecret(out, err, self.issue()["body"])

    def test_same_problems_again_send_nothing(self):
        self.week(self.A, self.B)
        FakeGitHub.requests.clear()
        for today in ("2026-12-14", "2026-12-21"):
            code, out, err = self.week(self.B, self.A, today=today)  # other order, same list
            self.assertEqual(code, 0, err)
            self.assertNotIn("Slack", out)
        code, out, _ = self.week(self.A, self.B, today="2026-12-21")  # a rerun: nothing at all is written
        self.assertEqual(out.strip(), "#1 already up to date")
        self.assertEqual(len(FakeSlack.messages), 1)
        # The weekly date update keeps the marker.
        self.assertIsNotNone(slack_alert.read_alerted(self.issue()["body"]))
        self.assertIn("as of **2026-12-21**", self.issue()["body"])

    def test_a_changed_list_sends_only_what_is_new(self):
        self.week(self.A, self.B)
        code, out, _ = self.week(self.A, self.C, today="2026-12-14")
        self.assertEqual(out.splitlines(), ["updated #1", "Slack: alert sent"])
        message = FakeSlack.messages[1]
        self.assertTrue(
            message.startswith(":warning: *VM drift*: 2 problems (1 new, 1 resolved since the last alert).")
        )
        self.assertIn(f"• {self.C}", message)
        self.assertNotIn(self.A, message)
        self.assertEqual(
            sorted(slack_alert.read_alerted(self.issue()["body"]) or []),
            sorted(slack_alert.item_id(x) for x in (self.A, self.C)),
        )

    def test_a_problem_resolved_is_a_change(self):
        self.week(self.A, self.B)
        self.week(self.A, today="2026-12-14")
        self.assertEqual(len(FakeSlack.messages), 2)
        self.assertIn("1 problem (0 new, 1 resolved since the last alert)", FakeSlack.messages[1])

    # --- all clear --------------------------------------------------------------------

    def test_all_clear_once_when_the_list_becomes_empty(self):
        self.week(self.A)
        code, out, err = self.week(today="2026-12-14")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), ["closed #1", "Slack: all clear sent"])
        self.assertEqual(
            FakeSlack.messages[1],
            ":white_check_mark: *VM drift*: all clear as of 2026-12-14. No problems are left. "
            "<https://github.example.test/noc/vm-automation/issues/1|#1>",
        )
        self.assertEqual(FakeGitHub.issues[1]["state"], "closed")
        # The weeks after: no issue open, so the last state is "all clear". Nothing more is sent.
        for today in ("2026-12-21", "2026-12-28"):
            code, out, _ = self.week(today=today)
            self.assertEqual((code, out.strip()), (0, "no drift and no open report: nothing to do"))
        self.assertEqual(len(FakeSlack.messages), 2)

    def test_nothing_ever_wrong_sends_nothing(self):
        self.week()
        self.week(today="2026-12-14")
        self.assertEqual(FakeSlack.requests, [])

    def test_problems_after_an_all_clear_are_new_again(self):
        self.week(self.A)
        self.week(today="2026-12-14")
        self.week(self.A, today="2026-12-21")
        self.assertEqual(len(FakeSlack.messages), 3)
        self.assertTrue(FakeSlack.messages[2].startswith(":warning: *VM drift*: 1 problem. <"))
        self.assertIn("issues/2|#2>", FakeSlack.messages[2])

    # --- no secret ---------------------------------------------------------------------

    def test_no_secret_sends_nothing_and_says_nothing(self):
        with mock.patch.dict(os.environ, {"SLACK_WEBHOOK_URL": ""}):
            for lines, today in (((self.A,), "2026-12-07"), ((self.A, self.B), "2026-12-14"), ((), "2026-12-21")):
                code, out, err = self.week(*lines, today=today)
                self.assertEqual(code, 0, err)
                self.assertNotIn("Slack", out + err)
                self.assertNotIn("slack", (out + err).lower())
        self.assertEqual(FakeSlack.requests, [])
        self.assertNotIn("slack-alerted", FakeGitHub.issues[1]["body"])

    def test_secret_added_later_alerts_the_current_list_once(self):
        with mock.patch.dict(os.environ, {"SLACK_WEBHOOK_URL": ""}):
            self.week(self.A)
        self.week(self.A, today="2026-12-14")
        self.week(self.A, today="2026-12-21")
        self.assertEqual(len(FakeSlack.messages), 1)
        self.assertTrue(FakeSlack.messages[0].startswith(":warning: *VM drift*: 1 problem. "))

    def test_no_all_clear_if_nothing_was_ever_alerted(self):
        with mock.patch.dict(os.environ, {"SLACK_WEBHOOK_URL": ""}):
            self.week(self.A)
        self.week(today="2026-12-14")
        self.assertEqual(FakeSlack.requests, [])
        self.assertEqual(FakeGitHub.issues[1]["state"], "closed")

    # --- Slack failures -------------------------------------------------------------------

    def test_failed_alert_is_sent_again_next_run(self):
        FakeSlack.fail_with = (500, "service_unavailable")
        code, out, err = self.week(self.A)
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "opened #1")  # the issue is still up to date
        self.assertIn(
            "error: Slack alert not sent: the Slack webhook answered HTTP 500 service_unavailable. "
            "It is sent again on the next run.",
            err,
        )
        self.assertIsNone(slack_alert.read_alerted(self.issue()["body"]))
        self.assertNoSecret(out, err)
        FakeSlack.fail_with = None
        code, out, _ = self.week(self.A, today="2026-12-14")
        self.assertEqual((code, out.splitlines()), (0, ["updated #1", "Slack: alert sent"]))
        self.assertEqual(len(FakeSlack.messages), 1)

    def test_failed_change_keeps_the_last_alerted_list(self):
        self.week(self.A)
        FakeSlack.fail_with = (404, "no_service")
        self.assertEqual(self.week(self.A, self.B, today="2026-12-14")[0], 1)
        self.assertEqual(slack_alert.read_alerted(self.issue()["body"]), [slack_alert.item_id(self.A)])
        FakeSlack.fail_with = None
        self.week(self.A, self.B, today="2026-12-21")
        self.assertIn("(1 new, 0 resolved since the last alert)", FakeSlack.messages[-1])

    def test_failed_all_clear_still_closes_the_issue(self):
        self.week(self.A)
        FakeSlack.fail_with = (500, "")
        code, out, err = self.week(today="2026-12-14")
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "closed #1")
        self.assertIn("the Slack webhook answered HTTP 500.", err)
        self.assertEqual(FakeGitHub.issues[1]["state"], "closed")

    def test_unreachable_webhook_never_shows_the_url(self):
        url = closed_port_url(SLACK_PATH)
        port = urllib.parse.urlsplit(url).port
        with mock.patch.dict(os.environ, {"SLACK_WEBHOOK_URL": url}):
            code, out, err = self.week(self.A)
        self.assertEqual(code, 1)
        self.assertIn("the Slack webhook could not be reached (ConnectionRefusedError)", err)
        self.assertNotIn(url, out + err)
        self.assertNotIn(str(port), err)
        self.assertNoSecret(out, err)

    def test_slack_error_text_from_the_server_is_not_echoed(self):
        FakeSlack.fail_with = (400, f"bad request for {SLACK_PATH}")
        code, _, err = self.week(self.A)
        self.assertEqual(code, 1)
        self.assertIn("the Slack webhook answered HTTP 400.", err)
        self.assertNoSecret(err)

    def test_webhook_that_hangs_up_never_shows_the_url(self):
        FakeSlack.hangs_up = True
        code, out, err = self.week(self.A)
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "opened #1")  # the issue is still up to date
        self.assertIn("error: Slack alert not sent: the Slack webhook could not be reached (RemoteDisconnected)", err)
        self.assertNoSecret(out, err)
        # Sent on the next run, once Slack answers again.
        FakeSlack.hangs_up = False
        code, out, _ = self.week(self.A, today="2026-12-14")
        self.assertEqual((code, out.splitlines()), (0, ["updated #1", "Slack: alert sent"]))

    def test_github_error_sends_nothing(self):
        FakeGitHub.fail_on = ("POST", "/issues", 403)
        code, _, err = self.week(self.A)
        self.assertEqual(code, 1)
        self.assertIn("HTTP 403", err)
        self.assertEqual(FakeSlack.requests, [])


###############################################################################
# The expiry report, and a full drift run from NetBox and Proxmox
###############################################################################


class ExpiryAlerts(ServerCase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"SLACK_WEBHOOK_URL": self.slack_url})
        env.start()
        self.addCleanup(env.stop)

    def day(self, today, *rows):
        path = self.tmp / "expired.json"
        path.write_text(
            json.dumps(
                {
                    "mode": "dry-run",
                    "today": today,
                    "changed": [],
                    "failed": [],
                    "expired": [
                        {
                            "id": i,
                            "name": name,
                            "expires_at": exp,
                            "days_overdue": 1,
                            "requester": "x",
                            "status": "active",
                        }
                        for i, (name, exp) in enumerate(rows, 1)
                    ],
                }
            )
        )
        return run(vm_expiry_issue.main, str(path))

    def test_failed_alert_is_an_error_and_is_sent_again_next_day(self):
        FakeSlack.fail_with = (500, "service_unavailable")
        code, out, err = self.day("2026-12-21", ("dev-a", "2026-12-20"))
        self.assertEqual(code, vm_expiry_issue.EXIT_ERROR)
        self.assertEqual(out.strip(), "opened #1")  # the issue is still up to date
        self.assertIn(
            "error: Slack alert not sent: the Slack webhook answered HTTP 500 service_unavailable. "
            "It is sent again on the next run.",
            err,
        )
        self.assertNotIn(SLACK_PATH, out + err)
        self.assertIsNone(slack_alert.read_alerted(FakeGitHub.issues[1]["body"]))
        FakeSlack.fail_with = None
        code, out, _ = self.day("2026-12-22", ("dev-a", "2026-12-20"))
        self.assertEqual(code, vm_expiry_issue.EXIT_OK)
        self.assertEqual(out.splitlines()[-1], "Slack: alert sent")
        self.assertEqual(len(FakeSlack.messages), 1)

    def test_new_same_changed_and_all_clear(self):
        code, out, err = self.day("2026-12-21", ("dev-a", "2026-12-20"))
        self.assertEqual((code, out.splitlines()), (0, ["opened #1", "Slack: alert sent"]), err)
        self.assertEqual(
            FakeSlack.messages[0].split("\n"),
            [
                ":warning: *Expired VMs*: 1 problem. <https://github.com/noc/vm-automation/issues/1|#1>",
                "• dev-a expired on 2026-12-20",
            ],
        )

        # Every day the issue changes (days overdue), but the list does not: no message.
        for today in ("2026-12-22", "2026-12-23"):
            code, out, _ = self.day(today, ("dev-a", "2026-12-20"))
            self.assertEqual((code, out.strip()), (0, "updated #1"))
        self.assertEqual(len(FakeSlack.messages), 1)

        self.day("2026-12-24", ("dev-a", "2026-12-20"), ("dev-b", "2026-12-23"))
        self.assertIn("2 problems (1 new, 0 resolved since the last alert)", FakeSlack.messages[1])
        self.assertIn("• dev-b expired on 2026-12-23", FakeSlack.messages[1])

        code, out, _ = self.day("2026-12-25")
        self.assertEqual(out.splitlines(), ["closed #1", "Slack: all clear sent"])
        self.assertTrue(
            FakeSlack.messages[2].startswith(":white_check_mark: *Expired VMs*: all clear as of 2026-12-25.")
        )
        self.day("2026-12-26")
        self.assertEqual(len(FakeSlack.messages), 3)

    def test_extended_vm_leaves_the_list(self):
        self.day("2026-12-21", ("dev-a", "2026-12-20"), ("dev-b", "2026-12-19"))
        self.day("2026-12-22", ("dev-b", "2026-12-19"))  # dev-a was extended
        self.assertIn("1 problem (0 new, 1 resolved since the last alert)", FakeSlack.messages[1])

    def test_no_secret(self):
        with mock.patch.dict(os.environ, {"SLACK_WEBHOOK_URL": ""}):
            code, out, err = self.day("2026-12-21", ("dev-a", "2026-12-20"))
            self.day("2026-12-22")
        self.assertEqual((code, out.strip()), (0, "opened #1"))
        self.assertNotIn("slack", (out + err).lower())
        self.assertEqual(FakeSlack.requests, [])


class EndToEnd(ServerCase):
    def test_from_netbox_and_proxmox_to_slack(self):
        with mock.patch.dict(os.environ, {"SLACK_WEBHOOK_URL": self.slack_url}):
            FakeNetBox.vms = [nb_vm(7, "dev-kafka-test", "2026-12-30")]
            FakeProxmox.add(101, "dev-kafka-test", tags="expires-2026-12-30")
            for today, expected in (("2026-12-07", 1), ("2026-12-14", 1)):
                path = self.tmp / "drift.json"
                code, _, err = run(drift_check.main, "check", "--json", str(path), "--today", today)
                self.assertEqual(code, drift_check.EXIT_DRIFT, err)
                self.assertEqual(run(drift_check.main, "issue", str(path))[0], 0)
                self.assertEqual(len(FakeSlack.messages), expected)
            self.assertIn("without the terraform tag", FakeSlack.messages[0])

            FakeProxmox.add(101, "dev-kafka-test")  # terraform apply put the tag back
            path = self.tmp / "drift.json"
            self.assertEqual(run(drift_check.main, "check", "--json", str(path), "--today", "2026-12-21")[0], 0)
            self.assertEqual(run(drift_check.main, "issue", str(path))[0], 0)
            self.assertEqual(len(FakeSlack.messages), 2)
            self.assertIn("all clear", FakeSlack.messages[1])
        self.assertEqual(FakeNetBox.writes() + FakeProxmox.writes(), [])


if __name__ == "__main__":
    unittest.main()
