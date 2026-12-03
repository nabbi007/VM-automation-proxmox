"""Tests for vm_expiry_issue.py and the vm-expiry workflow.

A fake GitHub API and a fake NetBox API run on 127.0.0.1 in threads. No real
GitHub, NetBox or credentials are used.

Run from the repo root:  python3 -m unittest discover -s scripts/tests -v
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import netbox_expired_vms
import vm_expiry_issue as script
from fakes import closed_port_url, host_port, server_url
from test_netbox_expired_vms import FakeNetBox, vm

try:
    import yaml

    HAVE_YAML = True
except ImportError:  # pragma: no cover
    HAVE_YAML = False

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "vm-expiry.yml"
GH_TOKEN = "ghs_fakeTokenForTestsOnly"
NB_TOKEN = "0123456789abcdef0123456789abcdef01234567"


def report(*rows, today="2026-12-21"):
    return {"mode": "dry-run", "today": today, "expired": list(rows), "changed": [], "failed": []}


def row(name, expires_at, owner="dev@wacren.org", overdue=1, id_=1):
    return {
        "id": id_,
        "name": name,
        "expires_at": expires_at,
        "days_overdue": overdue,
        "requester": owner,
        "status": "active",
    }


###############################################################################
# Fake GitHub
###############################################################################


class FakeGitHub(BaseHTTPRequestHandler):
    """Enough of the GitHub REST API: labels, issues (list, create, edit), comments."""

    issues: dict = {}
    labels: set = set()
    comments: list = []
    requests: list = []
    fail_on: tuple | None = None  # (method, path fragment, status)
    page_size = 100

    @classmethod
    def reset(cls):
        cls.issues, cls.labels, cls.comments, cls.requests = {}, set(), [], []
        cls.fail_on, cls.page_size = None, 100

    @classmethod
    def add_issue(cls, number, body, labels=(script.LABEL,), state="open", title="t", pr=False):
        issue = {
            "number": number,
            "title": title,
            "body": body,
            "state": state,
            "labels": [{"name": n} for n in labels],
        }
        if pr:
            issue["pull_request"] = {"url": "x"}
        cls.issues[number] = issue
        return issue

    @classmethod
    def writes(cls):
        return [r for r in cls.requests if r["method"] != "GET"]

    def log_message(self, *args):
        pass

    def _send(self, code, payload=None, headers=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        cls = type(self)
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length)) if length else None
        url = urllib.parse.urlsplit(self.path)
        cls.requests.append(
            {
                "method": self.command,
                "path": url.path,
                "query": url.query,
                "auth": self.headers.get("Authorization"),
                "body": body,
            }
        )
        data = body if isinstance(body, dict) else {}  # the JSON object sent by POST and PATCH
        if cls.fail_on and self.command == cls.fail_on[0] and cls.fail_on[1] in url.path:
            return self._send(cls.fail_on[2], {"message": "fake failure"})

        prefix = "/repos/noc/vm-automation"
        if not url.path.startswith(prefix):
            return self._send(404, {"message": "Not Found"})
        path = url.path[len(prefix) :]
        query = urllib.parse.parse_qs(url.query)

        if path.startswith("/labels/") and self.command == "GET":
            name = urllib.parse.unquote(path[len("/labels/") :])
            return self._send(200, {"name": name}) if name in cls.labels else self._send(404, {"message": "Not Found"})
        if path == "/labels" and self.command == "POST":
            cls.labels.add(data["name"])
            return self._send(201, body)

        if path == "/issues" and self.command == "GET":
            wanted = set(query.get("labels", [""])[0].split(",")) - {""}
            state = query.get("state", ["open"])[0]
            found = [
                i
                for _, i in sorted(cls.issues.items())
                if (state == "all" or i["state"] == state) and wanted <= {lb["name"] for lb in i["labels"]}
            ]
            page = int(query.get("page", ["1"])[0])
            size = cls.page_size
            headers = {}
            if page * size < len(found):
                nxt = dict(query, page=[str(page + 1)])
                host, port = host_port(self.server)
                headers["Link"] = (
                    f'<http://{host}:{port}{url.path}?{urllib.parse.urlencode(nxt, doseq=True)}>; rel="next"'
                )
            return self._send(200, found[(page - 1) * size : page * size], headers)
        if path == "/issues" and self.command == "POST":
            number = max(cls.issues, default=0) + 1
            for name in data.get("labels", []):
                cls.labels.add(name)
            issue = cls.add_issue(number, data["body"], labels=data.get("labels", []), title=data["title"])
            return self._send(201, issue)

        parts = path.strip("/").split("/")
        if len(parts) >= 2 and parts[0] == "issues" and int(parts[1]) in cls.issues:
            issue = cls.issues[int(parts[1])]
            if len(parts) == 2 and self.command == "PATCH":
                issue.update(data)
                return self._send(200, issue)
            if parts[2:] == ["comments"] and self.command == "POST":
                cls.comments.append((issue["number"], data["body"]))
                return self._send(201, {"id": len(cls.comments)})
        return self._send(404, {"message": "Not Found"})

    do_GET = do_POST = do_PATCH = _handle


class ServerCase(unittest.TestCase):
    # Set in setUpClass.
    servers: list[ThreadingHTTPServer]
    gh_url: str
    nb_url: str

    @classmethod
    def setUpClass(cls):
        cls.servers = []
        for handler in (FakeGitHub, FakeNetBox):
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cls.servers.append(server)
        cls.gh_url = server_url(cls.servers[0])
        cls.nb_url = server_url(cls.servers[1])

    @classmethod
    def tearDownClass(cls):
        for server in cls.servers:
            server.shutdown()
            server.server_close()

    def setUp(self):
        FakeGitHub.reset()
        FakeNetBox.pages, FakeNetBox.requests, FakeNetBox.fail_with = [], [], None
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = mock.patch.dict(
            os.environ,
            {
                "GITHUB_TOKEN": GH_TOKEN,
                "GITHUB_REPOSITORY": "noc/vm-automation",
                "GITHUB_API_URL": self.gh_url,
                "GITHUB_SERVER_URL": "https://github.example.test",
                "GITHUB_RUN_ID": "777",
                "NETBOX_URL": self.nb_url,
                "NETBOX_TOKEN": NB_TOKEN,
                "SLACK_WEBHOOK_URL": "",  # never the developer's real webhook
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def sync(self, rep):
        path = self.tmp / "expired.json"
        path.write_text(json.dumps(rep))
        return self.run_issue_script(path)

    def run_issue_script(self, path):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main([str(path)])
        return code, out.getvalue(), err.getvalue()

    def open_reports(self):
        return [i for i in FakeGitHub.issues.values() if i["state"] == "open" and i["body"].startswith(script.MARKER)]


###############################################################################
# Issue text
###############################################################################


class IssueText(unittest.TestCase):
    def test_title_counts_vms(self):
        self.assertEqual(script.render_title(report(row("dev-a", "2026-12-20"))), "Expired VMs: 1 VM past expiry")
        self.assertEqual(
            script.render_title(report(row("dev-a", "2026-12-20"), row("dev-b", "2026-12-01"))),
            "Expired VMs: 2 VMs past expiry",
        )

    def test_body_lists_name_owner_and_expiry(self):
        body = script.render_body(report(row("dev-kafka-test", "2026-12-20", "dev@wacren.org", 1, 501)))
        self.assertTrue(body.startswith(script.MARKER + "\n"))
        self.assertIn("as of **2026-12-21**", body)
        self.assertIn("| VM | Owner | Expired on | Days overdue | NetBox ID |", body)
        self.assertIn("| `dev-kafka-test` | `dev@wacren.org` | `2026-12-20` | 1 | `501` |", body)
        self.assertIn("dry-run", body)

    def test_rows_sorted_by_expiry_then_name(self):
        body = script.render_body(
            report(row("dev-c", "2026-12-20"), row("dev-b", "2026-11-01"), row("dev-a", "2026-12-20"))
        )
        order = [n for n in ("dev-b", "dev-a", "dev-c")]
        positions = [body.index(f"`{n}`") for n in order]
        self.assertEqual(positions, sorted(positions))

    def test_missing_owner_shows_a_dash(self):
        body = script.render_body(report(row("dev-a", "2026-12-20", owner=None)))
        self.assertIn("| `dev-a` | — | `2026-12-20` |", body)

    def test_values_cannot_inject_markdown_or_mentions(self):
        body = script.render_body(report(row("dev-a", "2026-12-20", owner="@senior | x `y` <img src=z>\n**bold**")))
        line = next(x for x in body.splitlines() if x.startswith("| `dev-a`"))
        # One code span: no backticks inside, the pipe is escaped, no line break.
        self.assertIn("`@senior \\| x 'y' <img src=z> **bold**`", line)
        self.assertEqual(line.count("`") % 2, 0)
        cells = [c for c in line.replace("\\|", "").split("|")[1:-1]]
        self.assertEqual(len(cells), 5)

    def test_run_link(self):
        self.assertIn(
            "Last run: https://x/runs/1", script.render_body(report(row("dev-a", "2026-12-20")), "https://x/runs/1")
        )
        self.assertNotIn("Last run", script.render_body(report(row("dev-a", "2026-12-20"))))

    def test_close_comment(self):
        self.assertIn("as of **2026-12-21**", script.render_close_comment(report()))


###############################################################################
# Open, update, close
###############################################################################


class OpenUpdateClose(ServerCase):
    def test_opens_one_issue_with_label(self):
        code, out, err = self.sync(report(row("dev-a", "2026-12-20")))
        self.assertEqual(code, script.EXIT_OK, err)
        self.assertEqual(out.strip(), "opened #1")
        issue = FakeGitHub.issues[1]
        self.assertEqual(issue["title"], "Expired VMs: 1 VM past expiry")
        self.assertEqual([lb["name"] for lb in issue["labels"]], [script.LABEL])
        self.assertIn("`dev-a`", issue["body"])
        self.assertIn("Last run: https://github.example.test/noc/vm-automation/actions/runs/777", issue["body"])
        self.assertIn(script.LABEL, FakeGitHub.labels)
        self.assertTrue(all(r["auth"] == f"Bearer {GH_TOKEN}" for r in FakeGitHub.requests))

    def test_existing_label_is_not_created_again(self):
        FakeGitHub.labels.add(script.LABEL)
        self.sync(report(row("dev-a", "2026-12-20")))
        self.assertNotIn(
            ("POST", "/repos/noc/vm-automation/labels"), [(r["method"], r["path"]) for r in FakeGitHub.requests]
        )

    def test_updates_the_open_issue_instead_of_opening_another(self):
        self.sync(report(row("dev-a", "2026-12-20")))
        code, out, _ = self.sync(report(row("dev-a", "2026-12-20"), row("dev-b", "2026-12-19", overdue=2)))
        self.assertEqual((code, out.strip()), (script.EXIT_OK, "updated #1"))
        self.assertEqual(len(FakeGitHub.issues), 1)
        self.assertEqual(FakeGitHub.issues[1]["title"], "Expired VMs: 2 VMs past expiry")
        self.assertIn("`dev-b`", FakeGitHub.issues[1]["body"])

    def test_unchanged_report_writes_nothing(self):
        rep = report(row("dev-a", "2026-12-20"))
        self.sync(rep)
        FakeGitHub.requests.clear()
        code, out, _ = self.sync(rep)
        self.assertEqual((code, out.strip()), (script.EXIT_OK, "#1 already up to date"))
        self.assertEqual(FakeGitHub.writes(), [])

    def test_closes_when_nothing_is_expired(self):
        self.sync(report(row("dev-a", "2026-12-20")))
        code, out, _ = self.sync(report(today="2026-12-22"))
        self.assertEqual((code, out.strip()), (script.EXIT_OK, "closed #1"))
        self.assertEqual(FakeGitHub.issues[1]["state"], "closed")
        self.assertEqual(FakeGitHub.issues[1]["state_reason"], "completed")
        self.assertEqual(len(FakeGitHub.comments), 1)
        self.assertIn("2026-12-22", FakeGitHub.comments[0][1])

    def test_nothing_expired_and_no_issue_does_nothing(self):
        code, out, _ = self.sync(report())
        self.assertEqual(code, script.EXIT_OK)
        self.assertIn("nothing to do", out)
        self.assertEqual(FakeGitHub.writes(), [])

    def test_opens_a_new_issue_after_the_old_one_was_closed(self):
        self.sync(report(row("dev-a", "2026-12-20")))
        self.sync(report())
        code, out, _ = self.sync(report(row("dev-b", "2026-12-25"), today="2026-12-26"))
        self.assertEqual(out.strip(), "opened #2")
        self.assertEqual([i["number"] for i in self.open_reports()], [2])

    def test_duplicates_are_closed_and_the_oldest_kept(self):
        for n in (4, 9, 12):
            FakeGitHub.add_issue(n, script.MARKER + "\nold")
        code, out, _ = self.sync(report(row("dev-a", "2026-12-20")))
        self.assertEqual(code, script.EXIT_OK)
        self.assertEqual(out.split("\n")[:3], ["updated #4", "closed duplicate #9", "closed duplicate #12"])
        self.assertEqual([i["number"] for i in self.open_reports()], [4])
        self.assertEqual(FakeGitHub.issues[9]["state_reason"], "not_planned")

    def test_other_issues_and_pull_requests_are_never_touched(self):
        FakeGitHub.add_issue(1, "someone else's issue with the label")  # no marker
        FakeGitHub.add_issue(2, script.MARKER + "\nPR body", pr=True)  # a pull request
        FakeGitHub.add_issue(3, script.MARKER + "\nno label", labels=("bug",))  # label removed
        self.sync(report(row("dev-a", "2026-12-20")))
        self.sync(report())
        for n in (1, 2, 3):
            self.assertEqual(FakeGitHub.issues[n]["state"], "open")
        touched = {r["path"] for r in FakeGitHub.writes()}
        self.assertFalse(any(p.endswith(f"/issues/{n}") or f"/issues/{n}/" in p for n in (1, 2, 3) for p in touched))

    def test_follows_pagination(self):
        FakeGitHub.page_size = 2
        for n in range(1, 6):
            FakeGitHub.add_issue(n, "not a report")
        FakeGitHub.add_issue(6, script.MARKER + "\nold")
        code, out, _ = self.sync(report(row("dev-a", "2026-12-20")))
        self.assertEqual((code, out.strip()), (script.EXIT_OK, "updated #6"))

    def test_github_error_exits_one(self):
        FakeGitHub.fail_on = ("POST", "/issues", 403)
        code, _, err = self.sync(report(row("dev-a", "2026-12-20")))
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("HTTP 403", err)

    def test_github_down_exits_one(self):
        with mock.patch.dict(os.environ, {"GITHUB_API_URL": closed_port_url()}):
            code, out, err = self.sync(report(row("dev-a", "2026-12-20")))
        self.assertEqual((code, out), (script.EXIT_ERROR, ""))
        self.assertIn("error: GET http://127.0.0.1:", err)
        self.assertIn("Connection refused", err)
        self.assertNotIn(GH_TOKEN, err)

    def test_repository_name_that_is_not_owner_slash_repo(self):
        for repo in ("vm-automation", "noc/vm/extra", "noc/vm automation"):
            with self.subTest(repo=repo), mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": repo}):
                code, _, err = self.sync(report(row("dev-a", "2026-12-20")))
                self.assertEqual(code, script.EXIT_ERROR)
                self.assertIn("must look like owner/repo", err)
        # Nothing was sent: a bad name never becomes part of a URL.
        self.assertEqual(FakeGitHub.requests, [])

    def test_label_check_that_fails_opens_no_issue(self):
        # Only "404, no such label" means "create it". Any other answer stops the run.
        FakeGitHub.fail_on = ("GET", "/labels/", 500)
        code, out, err = self.sync(report(row("dev-a", "2026-12-20")))
        self.assertEqual((code, out), (script.EXIT_ERROR, ""))
        self.assertIn("HTTP 500", err)
        self.assertEqual(FakeGitHub.writes(), [])
        self.assertEqual(FakeGitHub.issues, {})

    def test_report_that_is_not_utf8_closes_nothing(self):
        FakeGitHub.add_issue(1, script.MARKER + "\nold")
        path = self.tmp / "bad.json"
        path.write_bytes(b'{"today": "2026-12-21", "expired": [], "note": "caf\xe9"}')
        code, out, err = self.run_issue_script(path)
        self.assertEqual((code, out), (script.EXIT_ERROR, ""))
        self.assertIn("error: ", err)
        self.assertIn("bad.json", err)
        self.assertEqual(FakeGitHub.requests, [])
        self.assertEqual(FakeGitHub.issues[1]["state"], "open")

    def test_issue_link_for_slack(self):
        gh = script.GitHub("https://api.github.example.test", "noc/vm-automation", GH_TOKEN)
        # GitHub's own link is used when the API gives one.
        url = "https://github.example.test/noc/vm-automation/issues/5"
        self.assertEqual(script.issue_url(gh, {"number": 5, "html_url": url}), url)
        # Otherwise it is built from the server and the repository.
        self.assertEqual(script.issue_url(gh, {"number": 6}), "https://github.example.test/noc/vm-automation/issues/6")
        with mock.patch.dict(os.environ, {"GITHUB_SERVER_URL": ""}):
            self.assertEqual(script.issue_url(gh, {"number": 6}), "https://github.com/noc/vm-automation/issues/6")

    def test_bad_report_closes_nothing(self):
        FakeGitHub.add_issue(1, script.MARKER + "\nold")
        for bad in (
            "{not json",
            json.dumps({"expired": "none"}),
            json.dumps({"today": "x", "expired": []}),
            json.dumps({"today": "2026-12-21", "expired": [{"name": "dev-a"}]}),
            "[]",
        ):
            with self.subTest(bad=bad):
                path = self.tmp / "bad.json"
                path.write_text(bad)
                code, _, err = self.run_issue_script(path)
                self.assertEqual(code, script.EXIT_ERROR)
                self.assertIn("error:", err)
        self.assertEqual(FakeGitHub.writes(), [])
        self.assertEqual(FakeGitHub.issues[1]["state"], "open")

    def test_missing_github_settings(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": ""}):
            code, _, err = self.sync(report())
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("GITHUB_TOKEN and GITHUB_REPOSITORY", err)


###############################################################################
# End to end: fake NetBox -> netbox_expired_vms.py --json -> fake GitHub
###############################################################################


class EndToEnd(ServerCase):
    def netbox_report(self, today):
        path = self.tmp / "expired.json"
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = netbox_expired_vms.main(["--json", "--today", today])
        path.write_text(out.getvalue())
        return code, path

    def test_open_update_close_from_netbox(self):
        FakeNetBox.pages = [[vm(1, "test-old", "2026-11-01"), vm(4, "test-future", "2027-01-15")]]
        code, path = self.netbox_report("2026-12-21")
        self.assertEqual(code, netbox_expired_vms.EXIT_EXPIRED_FOUND)
        self.assertEqual(self.run_issue_script(path)[1].strip(), "opened #1")
        body = FakeGitHub.issues[1]["body"]
        self.assertIn("| `test-old` | `alice` | `2026-11-01` | 50 | `1` |", body)
        self.assertNotIn("test-future", body)

        FakeNetBox.pages = [[vm(1, "test-old", "2026-11-01"), vm(2, "test-new", "2026-12-20")]]
        _, path = self.netbox_report("2026-12-21")
        self.assertEqual(self.run_issue_script(path)[1].strip(), "updated #1")
        self.assertIn("`test-new`", FakeGitHub.issues[1]["body"])

        FakeNetBox.pages = [[vm(4, "test-future", "2027-01-15")]]
        code, path = self.netbox_report("2026-12-21")
        self.assertEqual(code, netbox_expired_vms.EXIT_OK)
        self.assertEqual(self.run_issue_script(path)[1].strip(), "closed #1")
        self.assertEqual(self.open_reports(), [])

    def test_netbox_is_only_read(self):
        FakeNetBox.pages = [[vm(1, "test-old", "2026-11-01")]]
        _, path = self.netbox_report("2026-12-21")
        self.run_issue_script(path)
        self.assertTrue(FakeNetBox.requests)
        self.assertTrue(all(r["method"] == "GET" for r in FakeNetBox.requests))


###############################################################################
# The workflow file
###############################################################################


@unittest.skipIf(not HAVE_YAML, "PyYAML not installed")
class Workflow(unittest.TestCase):
    # Set in setUpClass.
    wf: dict[str | bool, Any]  # PyYAML reads the key "on" as True
    triggers: Any  # the value of "on:": a mapping, a list or a string
    steps: list[dict[str, Any]]

    @classmethod
    def setUpClass(cls):
        cls.wf = yaml.safe_load(WORKFLOW.read_text())
        # PyYAML reads the "on" key as True.
        cls.triggers = cls.wf.get("on", cls.wf.get(True))
        cls.steps = cls.wf["jobs"]["report"]["steps"]

    def step(self, name):
        return next(s for s in self.steps if s.get("name") == name)

    def test_daily_at_six_utc_and_by_hand(self):
        self.assertEqual(self.triggers["schedule"], [{"cron": "0 6 * * *"}])
        self.assertIn("workflow_dispatch", self.triggers)

    def test_netbox_runs_in_dry_run(self):
        run = self.step("List expired VMs (dry-run)")["run"]
        self.assertIn("scripts/netbox_expired_vms.py --json", run)
        for s in self.steps:
            self.assertNotIn("--execute", s.get("run", ""), s.get("name"))

    def test_secrets_are_scoped_to_the_steps_that_need_them(self):
        netbox_step = self.step("List expired VMs (dry-run)")
        self.assertEqual(
            netbox_step["env"],
            {"NETBOX_URL": "${{ secrets.NETBOX_URL }}", "NETBOX_TOKEN": "${{ secrets.NETBOX_TOKEN }}"},
        )
        issue_step = self.step("Open, update or close the report issue")
        self.assertEqual(
            issue_step["env"],
            {"GITHUB_TOKEN": "${{ github.token }}", "SLACK_WEBHOOK_URL": "${{ secrets.SLACK_WEBHOOK_URL }}"},
        )
        self.assertNotIn("env", self.wf["jobs"]["report"])

    def test_every_step_after_the_check_is_skipped_without_secrets(self):
        for s in self.steps[1:]:
            self.assertEqual(s.get("if"), "steps.config.outputs.skip == 'false'", s)

    def test_one_run_at_a_time(self):
        self.assertEqual(self.wf["concurrency"], {"group": "vm-expiry", "cancel-in-progress": False})
        self.assertEqual(self.wf["jobs"]["report"]["permissions"], {"contents": "read", "issues": "write"})


if __name__ == "__main__":
    unittest.main()
