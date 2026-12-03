"""Tests for pr_plan_comment.py and the terraform-plan workflow.

A fake GitHub API runs on 127.0.0.1 in a thread. The workflow's shell steps
run with a stub "terraform". No real GitHub, Proxmox, NetBox or credentials.

Run from the repo root:  python3 -m unittest discover -s scripts/tests -v
"""

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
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
sys.path.insert(0, str(Path(__file__).resolve().parent))  # fakes.py
import pr_plan_comment as script
from fakes import closed_port_url, host_port, server_url

try:
    import yaml

    HAVE_YAML = True
except ImportError:  # pragma: no cover
    HAVE_YAML = False

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "terraform-plan.yml"
BOT = "github-actions[bot]"
GH_TOKEN = "ghs_fakeTokenForTestsOnly0123456789"
SHA = "0123abcd" + "e" * 32

# Fake secrets, shaped like the real ones.
SECRETS = {
    "REDACT_PROXMOX_ENDPOINT": "https://pve-secret.internal.example:8006/",
    "REDACT_PROXMOX_API_TOKEN": "terraform@pve!ci=11111111-2222-3333-4444-555555555555",
    "REDACT_NETBOX_URL": "https://netbox-secret.internal.example",
    "REDACT_NETBOX_TOKEN": "nbt_FAKEKEY.FAKESECRETVALUE1234567890",
    "REDACT_SSH_PUBLIC_KEYS": '["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTestOnly noc-ops"]',
}
# Every piece that must never be shown.
LEAKS = [
    "pve-secret.internal.example",
    "11111111-2222-3333-4444-555555555555",
    "netbox-secret.internal.example",
    "FAKESECRETVALUE1234567890",
    "nbt_FAKEKEY",
    "AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTestOnly",
    GH_TOKEN,
]

MOCK_PLAN = """tests/request/generated_tfvars.tftest.hcl... in progress
  run "generated_tfvars_plan"... pass

Terraform will perform the following actions:

  # netbox_virtual_machine.this will be created
  + resource "netbox_virtual_machine" "this" {
      + name = "dev-kafka-test"
    }

Plan: 5 to add, 0 to change, 0 to destroy.

tests/request/generated_tfvars.tftest.hcl... tearing down
tests/request/generated_tfvars.tftest.hcl... pass

Success! 1 passed, 0 failed.
"""

# What a real run prints when NetBox cannot be reached (shape taken from a real
# terraform plan), with every secret in it.
REAL_FAILED_PLAN = """
Error: Failed to determine Netbox version

  with provider["registry.terraform.io/e-breuninger/netbox"],
  on providers.tf line 7, in provider "netbox":

The provider could not get a valid JSON response from a GET request to
`https://netbox-secret.internal.example/api/status/`.

Original error: Get "https://netbox-secret.internal.example/api/status/": dial tcp
debug: Authorization: Token nbt_FAKEKEY.FAKESECRETVALUE1234567890
proxmox: terraform@pve!ci=11111111-2222-3333-4444-555555555555 at https://pve-secret.internal.example:8006/
keys = ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTestOnly noc-ops"]
"""


def render(**changes):
    args: dict[str, Any] = dict(
        mode="mock",
        plan=MOCK_PLAN,
        exit_code=0,
        missing=["PROXMOX_ENDPOINT", "NETBOX_TOKEN"],
        sha=SHA,
        run_url="https://github.example.test/noc/vm/actions/runs/9",
    )
    args.update(changes)
    return script.render_comment(**args)


###############################################################################
# Comment text
###############################################################################


class CommentText(unittest.TestCase):
    def test_success_without_a_plan_line(self):
        # Terraform output with neither "Plan: ..." nor "No changes.": still a success, with a plain heading.
        body = render(mode="real", missing=[], plan="Terraform has compared your real infrastructure.\n")
        self.assertIn("### Terraform plan: ✅ succeeded\n", body)
        self.assertIn("Terraform has compared your real infrastructure.", body)

    def test_mock_success(self):
        body = render()
        self.assertTrue(body.startswith(script.MARKER + "\n"))
        self.assertIn("### Terraform plan: ✅ Plan: 5 to add, 0 to change, 0 to destroy\n", body)
        self.assertIn("**Mock plan.**", body)
        self.assertIn("Nothing was contacted", body)
        self.assertIn("Missing repository secrets: `PROXMOX_ENDPOINT`, `NETBOX_TOKEN`.", body)
        self.assertIn("Commit `0123abc` · [workflow run](https://github.example.test/noc/vm/actions/runs/9)", body)
        self.assertIn("<details>\n<summary>Show plan", body)
        # terraform test progress lines are dropped from a passing mock plan.
        self.assertNotIn("tftest.hcl...", body)
        self.assertNotIn("Success! 1 passed", body)
        self.assertIn('+ name = "dev-kafka-test"', body)

    def test_mock_on_a_fork_says_why(self):
        body = render(fork=True, missing=list(script.SECRET_NAMES))
        self.assertIn("Pull requests from forks never get repository secrets.", body)
        self.assertNotIn("Missing repository secrets", body)

    def test_real_plan(self):
        body = render(
            mode="real", missing=[], plan="Terraform will perform...\nPlan: 5 to add, 0 to change, 0 to destroy.\n"
        )
        self.assertIn("**Real plan** against Proxmox and NetBox", body)
        self.assertIn("empty state", body)
        self.assertNotIn("Mock plan", body)
        self.assertNotIn("Missing repository secrets", body)

    def test_no_changes(self):
        body = render(mode="real", missing=[], plan="No changes. Your infrastructure matches the configuration.\n")
        self.assertIn("### Terraform plan: ✅ No changes\n", body)

    def test_summary_with_imports(self):
        self.assertEqual(
            script.plan_summary("x\nPlan: 1 to import, 2 to add, 0 to change, 0 to destroy.\n"),
            "Plan: 1 to import, 2 to add, 0 to change, 0 to destroy",
        )

    def test_failure_shows_the_whole_output_open(self):
        body = render(exit_code=1, plan=MOCK_PLAN.replace("pass", "fail"))
        self.assertIn("### Terraform plan: ❌ failed (exit code 1)", body)
        self.assertIn("The plan did not finish", body)
        self.assertIn("<details open>\n<summary>Show output", body)
        self.assertIn("tftest.hcl... fail", body)  # nothing dropped on failure

    def test_did_not_run(self):
        body = render(exit_code=None, plan=None)
        self.assertIn("### Terraform plan: ❌ did not run", body)
        self.assertIn("See the workflow run", body)
        self.assertNotIn("<details", body)

    def test_plan_cannot_close_the_code_block(self):
        plan = "x\n````\n## injected heading\n```\n@someone\nPlan: 1 to add, 0 to change, 0 to destroy.\n"
        body = render(mode="real", missing=[], plan=plan)
        fence = "`````"  # longer than the longest backtick run (4)
        self.assertIn(f"{fence}text\n{plan.strip(chr(10))}\n{fence}\n", body)

    def test_long_plan_is_cut_to_fit_a_comment(self):
        plan = (
            "".join(f"  + line {i:06d} {'x' * 60}\n" for i in range(5000))
            + "Plan: 1 to add, 0 to change, 0 to destroy.\n"
        )
        body = render(mode="real", missing=[], plan=plan)
        self.assertLess(len(body), 65536)
        self.assertIn("was too long for a comment and was cut", body)
        self.assertIn("✅ Plan: 1 to add", body)  # summary still read from the full plan
        self.assertTrue(body.rstrip().endswith("job summary of the workflow run."))
        self.assertEqual(body.count("```"), 2)  # the code block is closed
        self.assertNotIn("was cut", render(mode="real", missing=[], plan=plan, limit=10**7))


###############################################################################
# Redaction
###############################################################################


class Redaction(unittest.TestCase):
    def test_values_and_their_parts(self):
        values = script.secret_values(SECRETS)
        for piece in (
            "pve-secret.internal.example",
            "https://pve-secret.internal.example:8006",
            "11111111-2222-3333-4444-555555555555",
            "netbox-secret.internal.example",
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTestOnly noc-ops",
        ):
            self.assertIn(piece, values)
        self.assertEqual(values, sorted(values, key=len, reverse=True))

    def test_only_redact_variables_count(self):
        self.assertEqual(script.secret_values({"PATH": "/usr/bin", "REDACT_EMPTY": "", "REDACT_SPACE": "  "}), [])

    def test_real_failure_output_leaks_nothing(self):
        text = script.redact(REAL_FAILED_PLAN, script.secret_values(SECRETS))
        for leak in LEAKS:
            self.assertNotIn(leak, text)
        self.assertIn("Error: Failed to determine Netbox version", text)  # the useful part stays
        self.assertIn("`***/api/status/`", text)

    def test_known_token_shapes_without_redact_values(self):
        cases = {
            "token terraform@pve!ci=aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee end": "token *** end",
            "Authorization: Bearer abc.def-123": "Authorization: ***",
            "x nbt_ABCDEFGH.ijklmnopqrstu y": "x *** y",
            "v1 0123456789abcdef0123456789abcdef01234567 z": "v1 *** z",
            "gh ghp_" + "A" * 36: "gh ***",
            "aws AKIAABCDEFGHIJKLMNOP": "aws ***",
            '+ password = "hunter22"': '+ password = "***"',
            "+ api_token = (sensitive value)": "+ api_token = (sensitive value)",
            "a\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3Bl\nbnNz\n-----END OPENSSH PRIVATE KEY-----\nb": "a\n***\nb",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(script.redact(raw, []), expected)

    def test_colour_codes_are_removed(self):
        self.assertEqual(script.redact("\x1b[1m\x1b[32mPlan:\x1b[0m ok", []), "Plan: ok")

    def test_short_values_do_not_mangle_the_text(self):
        values = script.secret_values({"REDACT_A": "ab", "REDACT_B": "https://x.io"})
        self.assertNotIn("ab", values)
        self.assertIn("https://x.io", values)
        self.assertEqual(script.redact("table about", values), "table about")


###############################################################################
# Fake GitHub
###############################################################################


class FakeGitHub(BaseHTTPRequestHandler):
    comments: dict = {}
    requests: list = []
    next_id = 1000
    page_size = 100
    fail_on: tuple | None = None

    @classmethod
    def reset(cls):
        cls.comments, cls.requests, cls.next_id, cls.page_size, cls.fail_on = {}, [], 1000, 100, None

    @classmethod
    def add(cls, body, login=BOT, pr=7):
        cls.next_id += 1
        cls.comments[cls.next_id] = {"id": cls.next_id, "pr": pr, "body": body, "user": {"login": login}}
        return cls.next_id

    @classmethod
    def writes(cls):
        return [r for r in cls.requests if r["method"] != "GET"]

    @classmethod
    def on_pr(cls, pr=7):
        return [c for _, c in sorted(cls.comments.items()) if c["pr"] == pr]

    def log_message(self, *args):
        pass

    def _send(self, code, payload=None, headers=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(code)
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
            {"method": self.command, "path": url.path, "body": body, "auth": self.headers.get("Authorization")}
        )
        if cls.fail_on and cls.fail_on[0] == self.command:
            return self._send(cls.fail_on[1], {"message": "Resource not accessible by integration"})
        data = body if isinstance(body, dict) else {}  # the JSON object sent by POST and PATCH
        if body and len(body.get("body", "")) > 65536:
            return self._send(422, {"message": "body is too long (maximum is 65536 characters)"})

        prefix = "/repos/noc/vm-automation/issues/"
        if not url.path.startswith(prefix):
            return self._send(404, {"message": "Not Found"})
        parts = url.path[len(prefix) :].split("/")

        if len(parts) == 2 and parts[1] == "comments" and parts[0].isdigit():
            pr = int(parts[0])
            if self.command == "GET":
                found = cls.on_pr(pr)
                page = int(urllib.parse.parse_qs(url.query).get("page", ["1"])[0])
                size = cls.page_size
                headers = {}
                if page * size < len(found):
                    host, port = host_port(self.server)
                    headers["Link"] = (
                        f"<http://{host}:{port}{url.path}?per_page={size}&page={page + 1}>; "
                        'rel="next", <http://x/last>; rel="last"'
                    )
                return self._send(200, found[(page - 1) * size : page * size], headers)
            if self.command == "POST":
                new_id = cls.add(data["body"], pr=pr)
                return self._send(201, cls.comments[new_id])
        if len(parts) == 2 and parts[0] == "comments" and int(parts[1]) in cls.comments:
            comment = cls.comments[int(parts[1])]
            if comment["user"]["login"] != BOT:
                return self._send(403, {"message": "cannot edit another user's comment"})
            if self.command == "PATCH":
                comment["body"] = data["body"]
                return self._send(200, comment)
            if self.command == "DELETE":
                del cls.comments[comment["id"]]
                return self._send(204)
        return self._send(404, {"message": "Not Found"})

    do_GET = do_POST = do_PATCH = do_DELETE = _handle


class ServerCase(unittest.TestCase):
    # Set in setUpClass.
    server: ThreadingHTTPServer
    url: str

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = server_url(cls.server)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeGitHub.reset()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.summary = self.tmp / "summary.md"
        self.env = {
            "GITHUB_TOKEN": GH_TOKEN,
            "GITHUB_REPOSITORY": "noc/vm-automation",
            "GITHUB_API_URL": self.url,
            "GITHUB_SERVER_URL": "https://github.example.test",
            "GITHUB_RUN_ID": "42",
            "PR_NUMBER": "7",
            "HEAD_SHA": SHA,
            "READ_ONLY_TOKEN": "false",
            "GITHUB_STEP_SUMMARY": str(self.summary),
        }

    def run_main(self, plan=MOCK_PLAN, mode="mock", exit_code="0", missing="PROXMOX_ENDPOINT", env=None):
        path = self.tmp / "plan.txt"
        if plan is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(plan)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main(
                ["--mode", mode, "--plan", str(path), "--exit-code", exit_code, "--missing", missing],
                {**self.env, **(env or {})},
            )
        return code, out.getvalue(), err.getvalue()

    def plan_comments(self):
        return [c for c in FakeGitHub.on_pr() if c["body"].startswith(script.MARKER)]


###############################################################################
# Create or update
###############################################################################


class CreateOrUpdate(ServerCase):
    def test_first_push_creates_one_comment(self):
        code, out, err = self.run_main()
        self.assertEqual(code, script.EXIT_OK, err)
        self.assertRegex(out.strip(), r"^created comment \d+$")
        [comment] = self.plan_comments()
        self.assertIn("✅ Plan: 5 to add", comment["body"])
        self.assertTrue(all(r["auth"] == f"Bearer {GH_TOKEN}" for r in FakeGitHub.requests))

    def test_new_pushes_update_the_same_comment(self):
        self.run_main()
        [first] = self.plan_comments()
        for n, sha in enumerate(("1" * 40, "2" * 40), start=6):
            code, out, _ = self.run_main(plan=MOCK_PLAN.replace("5 to add", f"{n} to add"), env={"HEAD_SHA": sha})
            self.assertEqual((code, out.strip()), (script.EXIT_OK, f"updated comment {first['id']}"))
        [comment] = self.plan_comments()
        self.assertEqual(comment["id"], first["id"])
        self.assertIn("7 to add", comment["body"])
        self.assertIn("Commit `2222222`", comment["body"])
        self.assertEqual(len(FakeGitHub.on_pr()), 1)

    def test_same_text_sends_nothing(self):
        self.run_main()
        FakeGitHub.requests.clear()
        code, out, _ = self.run_main()
        self.assertEqual(code, script.EXIT_OK)
        self.assertIn("already up to date", out)
        self.assertEqual(FakeGitHub.writes(), [])

    def test_duplicates_are_deleted_and_the_oldest_kept(self):
        ids = [FakeGitHub.add(script.MARKER + f"\nold {i}") for i in range(3)]
        code, out, _ = self.run_main()
        self.assertEqual(code, script.EXIT_OK)
        self.assertEqual(
            out.strip().splitlines(),
            [f"updated comment {ids[0]}", f"deleted duplicate comment {ids[1]}", f"deleted duplicate comment {ids[2]}"],
        )
        self.assertEqual([c["id"] for c in self.plan_comments()], [ids[0]])

    def test_other_comments_are_never_touched(self):
        human = FakeGitHub.add(script.MARKER + "\nI copied the marker", login="someone")
        bot_other = FakeGitHub.add("A different bot comment", login=BOT)
        other_pr = FakeGitHub.add(script.MARKER + "\nplan of PR 8", pr=8)
        code, out, _ = self.run_main()
        self.assertEqual(code, script.EXIT_OK)
        self.assertRegex(out.strip(), r"^created comment \d+$")
        touched = {r["path"].rsplit("/", 1)[-1] for r in FakeGitHub.writes() if r["method"] != "POST"}
        self.assertFalse(touched & {str(human), str(bot_other), str(other_pr)})
        self.assertEqual(FakeGitHub.comments[human]["body"], script.MARKER + "\nI copied the marker")

    def test_follows_pagination(self):
        FakeGitHub.page_size = 2
        for i in range(5):
            FakeGitHub.add(f"review comment {i}", login="reviewer")
        ours = FakeGitHub.add(script.MARKER + "\nold")
        code, out, _ = self.run_main()
        self.assertEqual((code, out.strip()), (script.EXIT_OK, f"updated comment {ours}"))

    def test_failed_plan_is_still_posted_and_the_script_exits_zero(self):
        code, _, _ = self.run_main(plan="Error: Unsupported argument\n", exit_code="1")
        self.assertEqual(code, script.EXIT_OK)  # the workflow fails the job, after the comment
        [comment] = self.plan_comments()
        self.assertIn("❌ failed (exit code 1)", comment["body"])

    def test_plan_that_did_not_run(self):
        code, _, _ = self.run_main(plan=None, exit_code="")
        self.assertEqual(code, script.EXIT_OK)
        self.assertIn("❌ did not run", self.plan_comments()[0]["body"])

    def test_fork_posts_nothing_and_does_not_fail(self):
        code, out, _ = self.run_main(env={"READ_ONLY_TOKEN": "true"}, missing=" ".join(script.SECRET_NAMES))
        self.assertEqual(code, script.EXIT_OK)
        self.assertIn("::notice title=Plan comment skipped::", out)
        self.assertEqual(FakeGitHub.requests, [])
        self.assertIn("Pull requests from forks never get repository secrets", self.summary.read_text())

    def test_job_summary_has_the_comment_without_the_marker(self):
        self.run_main()
        text = self.summary.read_text()
        self.assertNotIn(script.MARKER, text)
        self.assertTrue(text.startswith("### Terraform plan: ✅"))

    def test_github_error_exits_one_without_the_token(self):
        FakeGitHub.fail_on = ("POST", 403)
        code, out, err = self.run_main()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("HTTP 403", err)
        self.assertNotIn(GH_TOKEN, out + err)

    def test_github_down_exits_one_without_the_token_or_the_address(self):
        url = closed_port_url()
        code, out, err = self.run_main(env={"GITHUB_API_URL": url})
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("error: GET /repos/noc/vm-automation/issues/7/comments -> ", err)
        self.assertIn("Connection refused", err)
        self.assertNotIn(GH_TOKEN, out + err)
        self.assertNotIn(url, out + err)  # only the path is shown
        # The plan is still in the job summary, so the run shows it.
        self.assertIn("Terraform plan", self.summary.read_text())

    def test_repository_name_that_is_not_owner_slash_repo(self):
        code, _, err = self.run_main(env={"GITHUB_REPOSITORY": "noc/vm-automation/../other"})
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("must look like owner/repo", err)
        self.assertEqual(FakeGitHub.requests, [])

    def test_about_file_that_cannot_be_read_posts_nothing(self):
        plan = self.tmp / "plan.txt"
        plan.write_text(MOCK_PLAN)
        not_utf8 = self.tmp / "about.md"
        not_utf8.write_bytes(b"Resize of caf\xe9\n")
        for about in (self.tmp / "missing.md", self.tmp, not_utf8):
            with self.subTest(about=about.name):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = script.main(
                        ["--mode", "mock", "--plan", str(plan), "--exit-code", "0", "--about-file", str(about)],
                        self.env,
                    )
                self.assertEqual(code, script.EXIT_ERROR)
                self.assertIn("error: --about-file: ", err.getvalue())
        self.assertEqual(FakeGitHub.requests, [])
        self.assertFalse(self.summary.exists())

    def test_missing_settings(self):
        for env in ({"GITHUB_TOKEN": ""}, {"PR_NUMBER": ""}, {"PR_NUMBER": "7; rm"}):
            with self.subTest(env=env):
                code, _, err = self.run_main(env=env)
                self.assertEqual(code, script.EXIT_ERROR)
                self.assertIn("must be set", err)

    def test_unknown_secret_name_in_missing(self):
        code, _, err = self.run_main(missing="PROXMOX_ENDPOINT $(whoami)")
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("unknown secret name", err)


###############################################################################
# No secret anywhere: comment, summary, stdout, stderr
###############################################################################


class NoSecretsShown(ServerCase):
    def assertClean(self, *texts):
        for text in texts:
            for leak in LEAKS:
                self.assertNotIn(leak, text)

    def test_real_failed_plan(self):
        code, out, err = self.run_main(plan=REAL_FAILED_PLAN, mode="real", exit_code="1", missing="", env=SECRETS)
        self.assertEqual(code, script.EXIT_OK)
        [comment] = self.plan_comments()
        # Everything sent to GitHub, except the Authorization header (that is the GitHub token).
        sent = json.dumps([r["body"] for r in FakeGitHub.requests])
        self.assertClean(comment["body"], self.summary.read_text(), out, err, sent)
        self.assertIn("Failed to determine Netbox version", comment["body"])

    def test_real_plan_with_the_ssh_key(self):
        plan = (
            "  + user_account {\n      + keys = [\n"
            '          + "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTestOnly noc-ops",\n'
            "        ]\n    }\nPlan: 5 to add, 0 to change, 0 to destroy.\n"
        )
        self.run_main(plan=plan, mode="real", missing="", env=SECRETS)
        [comment] = self.plan_comments()
        self.assertClean(comment["body"], self.summary.read_text())
        self.assertIn('+ "***",', comment["body"])

    def test_error_messages_are_redacted(self):
        # An error that quotes a secret (for example a proxy page echoing the
        # request) must not show it in the log.
        leaky = script.GitHubError(
            "HTTP 502 from https://netbox-secret.internal.example: token nbt_FAKEKEY.FAKESECRETVALUE1234567890 rejected"
        )
        with mock.patch.object(script.GitHub, "comments", side_effect=leaky):
            code, out, err = self.run_main(plan=REAL_FAILED_PLAN, mode="real", exit_code="1", missing="", env=SECRETS)
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("error: HTTP 502 from ***", err)
        self.assertClean(out, err)


###############################################################################
# The workflow file and its shell steps
###############################################################################


@unittest.skipIf(not HAVE_YAML, "PyYAML not installed")
class Workflow(unittest.TestCase):
    # Set in setUpClass.
    text: str
    wf: dict[str | bool, Any]  # PyYAML reads the key "on" as True
    triggers: Any  # the value of "on:": a mapping, a list or a string
    job: dict[str, Any]
    steps: dict[str, dict[str, Any]]

    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text()
        cls.wf = yaml.safe_load(cls.text)
        cls.triggers = cls.wf.get("on", cls.wf.get(True))  # PyYAML reads "on" as True
        cls.job = cls.wf["jobs"]["plan"]
        cls.steps = {s.get("name") or s.get("uses"): s for s in cls.job["steps"]}

    def test_runs_on_every_pull_request(self):
        # Only pull_request: pull_request_target would run PR code with write access and secrets.
        self.assertEqual(self.triggers, {"pull_request": None})

    def test_permissions(self):
        self.assertEqual(self.wf["permissions"], {"contents": "read"})
        self.assertEqual(self.job["permissions"], {"contents": "read", "pull-requests": "write"})
        self.assertEqual(self.wf["concurrency"]["group"], "terraform-plan-${{ github.event.pull_request.number }}")

    def test_secrets_only_in_step_env(self):
        allowed = {"Choose real or mock plan", "terraform plan", "Post the plan comment"}
        for name, step in self.steps.items():
            for key, value in (step.get("env") or {}).items():
                if "secrets." in str(value):
                    self.assertIn(name, allowed, key)
            self.assertNotIn("secrets.", step.get("run", ""), name)  # never inside a script
        self.assertNotIn("secrets.", json.dumps(self.job.get("env", {})))

    def test_raw_plan_is_never_printed(self):
        for name, step in self.steps.items():
            run = step.get("run", "")
            for bad in ("cat ", "tee ", "head ", "tail ", "set -x"):
                self.assertNotIn(bad, run, name)

    def test_comment_step_always_runs_and_failure_comes_after_it(self):
        names = list(self.steps)
        self.assertEqual(self.steps["Post the plan comment"]["if"], "always() && steps.mode.outcome == 'success'")
        self.assertLess(names.index("Post the plan comment"), names.index("Fail if the plan failed"))
        self.assertEqual(self.steps["Fail if the plan failed"]["if"], "steps.plan.outputs.exit_code != '0'")


@unittest.skipIf(not HAVE_YAML or shutil.which("bash") is None, "needs PyYAML and bash")
class WorkflowShell(unittest.TestCase):
    """Run the workflow's own shell steps, with a stub terraform."""

    # Set in setUpClass.
    mode_script: str
    plan_script: str

    @classmethod
    def setUpClass(cls):
        steps = {s.get("name"): s for s in yaml.safe_load(WORKFLOW.read_text())["jobs"]["plan"]["steps"]}
        cls.mode_script = steps["Choose real or mock plan"]["run"]
        cls.plan_script = steps["terraform plan"]["run"]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        # A copy of the scripts and an empty terraform directory, so a real-mode
        # run cannot write into the repository.
        shutil.copytree(
            REPO / "scripts", self.tmp / "work" / "scripts", ignore=shutil.ignore_patterns("__pycache__", "tests")
        )
        (self.tmp / "work" / "terraform").mkdir()
        (self.tmp / "runner").mkdir()
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "terraform"
        stub.write_text(
            "#!/bin/sh\n"
            'echo "terraform $*" >> "$STUB_LOG"\n'
            "env | sed -n 's/^\\(TF_VAR_[a-z_]*\\)=.*/  \\1/p' | sort >> \"$STUB_LOG\"\n"
            'case "$1" in plan|test) echo "Plan: 5 to add, 0 to change, 0 to destroy."; '
            'echo "url in error: $TF_VAR_netbox_url";; esac\n'
            'exit "${STUB_EXIT:-0}"\n'
        )
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        self.base_env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.tmp),
            "STUB_LOG": str(self.tmp / "stub.log"),
            "RUNNER_TEMP": str(self.tmp / "runner"),
            "GITHUB_OUTPUT": str(self.tmp / "output"),
            "GITHUB_STEP_SUMMARY": str(self.tmp / "summary"),
        }

    def bash(self, script_text, env, cwd):
        return subprocess.run(
            ["bash", "-e", "-c", script_text],
            env={**self.base_env, **env},
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def outputs(self):
        path = Path(self.base_env["GITHUB_OUTPUT"])
        lines = path.read_text().splitlines() if path.exists() else []
        path.unlink(missing_ok=True)
        return dict(line.split("=", 1) for line in lines)

    def all_secrets(self, prefix=""):
        return {prefix + k[len("REDACT_") :]: v for k, v in SECRETS.items()}

    def test_mode_check(self):
        every = self.all_secrets()
        cases = [
            ({}, "mock", " ".join(script.SECRET_NAMES)),
            ({**every, "SSH_PUBLIC_KEYS": ""}, "mock", "SSH_PUBLIC_KEYS"),
            (
                {"NETBOX_URL": every["NETBOX_URL"], "NETBOX_TOKEN": every["NETBOX_TOKEN"]},
                "mock",
                "PROXMOX_ENDPOINT PROXMOX_API_TOKEN SSH_PUBLIC_KEYS",
            ),
            (every, "real", ""),
        ]
        for env, mode, missing in cases:
            with self.subTest(set=sorted(k for k, v in env.items() if v)):
                result = self.bash(self.mode_script, env, self.tmp)
                self.assertEqual(result.returncode, 0, result.stderr)  # never fails
                self.assertEqual(self.outputs(), {"mode": mode, "missing": missing})
                for leak in LEAKS:
                    self.assertNotIn(leak, result.stdout + result.stderr)

    def run_plan(self, mode, secrets, stub_exit="0"):
        Path(self.base_env["STUB_LOG"]).write_text("")
        result = self.bash(
            self.plan_script, {"MODE": mode, "STUB_EXIT": stub_exit, **secrets}, self.tmp / "work" / "terraform"
        )
        return result, Path(self.base_env["STUB_LOG"]).read_text(), self.outputs()

    def test_mock_mode_uses_terraform_test_and_no_secrets(self):
        result, log, out = self.run_plan("mock", self.all_secrets("S_"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(out, {"exit_code": "0"})
        self.assertIn("terraform init -no-color -backend=false -lockfile=readonly", log)
        self.assertIn("terraform test -no-color -verbose -test-directory=tests/request", log)
        self.assertNotIn("TF_VAR_", log)  # secrets are not exported in mock mode
        self.assertFalse((self.tmp / "work" / "terraform" / "ci_backend_override.tf").exists())
        self.assertIn("Plan: 5 to add", (self.tmp / "runner" / "plan" / "plan.txt").read_text())

    def test_real_mode_exports_secrets_and_uses_local_state(self):
        result, log, out = self.run_plan("real", self.all_secrets("S_"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(out, {"exit_code": "0"})
        self.assertIn("terraform init -no-color -lockfile=readonly", log)
        self.assertIn("terraform plan -no-color -lock=false -var-file=", log)
        for var in ("proxmox_endpoint", "proxmox_api_token", "netbox_url", "netbox_api_token", "ssh_public_keys"):
            self.assertIn(f"  TF_VAR_{var}", log)
        override = (self.tmp / "work" / "terraform" / "ci_backend_override.tf").read_text()
        self.assertIn('backend "local" {}', override)
        # The stub printed the NetBox URL into the plan; the step log must not show it.
        self.assertIn("netbox-secret.internal.example", (self.tmp / "runner" / "plan" / "plan.txt").read_text())
        for leak in LEAKS:
            self.assertNotIn(leak, result.stdout + result.stderr)

    def test_failed_plan_is_recorded_but_the_step_passes(self):
        result, _, out = self.run_plan("mock", {}, stub_exit="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(out, {"exit_code": "1"})

    def test_generated_tfvars_has_no_secrets(self):
        self.run_plan("real", self.all_secrets("S_"))
        tfvars = (self.tmp / "runner" / "plan" / "request.tfvars").read_text()
        self.assertIn('vm_name             = "dev-kafka-test"', tfvars)
        for leak in LEAKS:
            self.assertNotIn(leak, tfvars)


if __name__ == "__main__":
    unittest.main()
