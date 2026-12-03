"""Tests for netbox_expired_vms.py against a fake NetBox HTTP server.

The fake server runs on 127.0.0.1 in a thread and answers like the NetBox
virtual-machines API (paginated GET, PATCH by id). No real NetBox is needed.

Run from the repo root:  python3 -m unittest discover -s scripts/tests -v
"""

import contextlib
import io
import json
import os
import sys
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # fakes.py
import netbox_expired_vms as script
from fakes import closed_port_url, host_port

TOKEN = "0123456789abcdef0123456789abcdef01234567"
TODAY = "2026-12-21"


def vm(id_, name, expires_at, managed_by="terraform", status="active"):
    return {
        "id": id_,
        "name": name,
        "status": {"value": status, "label": status.title()},
        "custom_fields": {
            "requester": "alice",
            "managed_by": managed_by,
            "expires_at": expires_at,
        },
    }


# Page 1 and page 2 of the fake response, as NetBox returns them.
PAGE_1 = [
    vm(1, "test-old", "2026-11-01"),  # expired 50 days ago
    vm(2, "test-yesterday", "2026-12-20"),  # expired yesterday
    vm(3, "test-today", TODAY),  # expires today: not yet
    vm(4, "test-future", "2027-01-15"),  # not expired
]
PAGE_2 = [
    vm(5, "test-marked", "2026-12-01", status="decommissioning"),  # expired, already marked
    vm(6, "test-badday", "not-a-date"),  # invalid value
    vm(7, "test-nodate", None),  # field empty
    vm(8, "hand-built", "2020-01-01", managed_by=None),  # not ours, must be ignored
]


class FakeNetBox(BaseHTTPRequestHandler):
    # Set per test by the test case.
    pages: list = []
    requests: list = []
    fail_with: int | None = None
    refuse_patch: set = set()  # ids of the VMs NetBox refuses to change

    def log_message(self, *args):  # keep test output clean
        pass

    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _record(self, body=None):
        type(self).requests.append(
            {
                "method": self.command,
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": body,
            }
        )

    def do_GET(self):
        self._record()
        if type(self).fail_with:
            return self._send(type(self).fail_with, {"detail": "Invalid token"})
        url = urllib.parse.urlsplit(self.path)
        if url.path != script.VM_PATH:
            return self._send(404, {"detail": "Not found."})
        query = urllib.parse.parse_qs(url.query)
        page = int(query.get("page", ["1"])[0])
        pages = type(self).pages
        nxt = None
        if page < len(pages):
            host, port = host_port(self.server)
            nxt = f"http://{host}:{port}{script.VM_PATH}?cf_managed_by=terraform&page={page + 1}"
        results = pages[page - 1] if pages else []
        self._send(200, {"count": sum(map(len, pages)), "next": nxt, "previous": None, "results": results})

    def do_PATCH(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length))
        self._record(body)
        vm_id = int(self.path.rstrip("/").split("/")[-1])
        if vm_id in type(self).refuse_patch:
            return self._send(403, {"detail": "You do not have permission to perform this action."})
        self._send(200, {"id": vm_id, "status": {"value": body["status"]}})


class ExpiredVMsTest(unittest.TestCase):
    # Set in setUpClass.
    server: ThreadingHTTPServer
    thread: threading.Thread
    url: str

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeNetBox)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        host, port = host_port(cls.server)
        cls.url = f"http://{host}:{port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeNetBox.pages = [PAGE_1, PAGE_2]
        FakeNetBox.requests = []
        FakeNetBox.fail_with = None
        FakeNetBox.refuse_patch = set()
        self.env = mock.patch.dict(os.environ, {"NETBOX_URL": self.url + "/", "NETBOX_TOKEN": TOKEN})
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_script(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main(["--today", TODAY, *args])
        return code, out.getvalue(), err.getvalue()

    def run_json(self, *args):
        code, out, err = self.run_script("--json", *args)
        return code, json.loads(out), err

    def patches(self):
        return [r for r in FakeNetBox.requests if r["method"] == "PATCH"]

    # --- dry-run (default) -------------------------------------------------

    def test_dry_run_lists_only_past_expiry(self):
        code, result, _ = self.run_json()
        self.assertEqual(code, script.EXIT_EXPIRED_FOUND)
        self.assertEqual(result["mode"], "dry-run")
        names = [r["name"] for r in result["expired"]]
        # Sorted by expiry date; today/future/hand-built are excluded.
        self.assertEqual(names, ["test-old", "test-marked", "test-yesterday"])
        overdue = {r["name"]: r["days_overdue"] for r in result["expired"]}
        self.assertEqual(overdue, {"test-old": 50, "test-marked": 20, "test-yesterday": 1})

    def test_dry_run_is_default_and_changes_nothing(self):
        code, out, _ = self.run_script()
        self.assertEqual(code, script.EXIT_EXPIRED_FOUND)
        self.assertIn("[dry-run] 3 expired VM(s) as of 2026-12-21", out)
        self.assertIn("Dry-run: nothing was changed", out)
        self.assertEqual(self.patches(), [])
        self.assertTrue(all(r["method"] == "GET" for r in FakeNetBox.requests))

    def test_follows_pagination_and_filters_on_server(self):
        self.run_script()
        gets = [r for r in FakeNetBox.requests if r["method"] == "GET"]
        self.assertEqual(len(gets), 2)
        first = urllib.parse.parse_qs(urllib.parse.urlsplit(gets[0]["path"]).query)
        self.assertEqual(first["cf_managed_by"], ["terraform"])
        # Trailing slash on NETBOX_URL must not produce "//api".
        self.assertTrue(gets[0]["path"].startswith(script.VM_PATH))

    def test_sends_token_header(self):
        self.run_script()
        self.assertEqual(FakeNetBox.requests[0]["auth"], f"Token {TOKEN}")

    def test_invalid_expires_at_is_warned_not_listed(self):
        _, result, err = self.run_json()
        self.assertIn("test-badday", err)
        self.assertIn("test-nodate", err)
        self.assertNotIn("test-badday", [r["name"] for r in result["expired"]])

    def test_no_expired_vms_exits_zero(self):
        FakeNetBox.pages = [[vm(4, "test-future", "2027-01-15")]]
        code, out, _ = self.run_script()
        self.assertEqual(code, script.EXIT_OK)
        self.assertIn("0 expired VM(s)", out)

    def test_datetime_value_is_accepted(self):
        FakeNetBox.pages = [[vm(9, "test-dt", "2026-12-20T10:00:00Z")]]
        _, result, _ = self.run_json()
        self.assertEqual([r["name"] for r in result["expired"]], ["test-dt"])

    # --- execute -----------------------------------------------------------

    def test_execute_marks_only_unmarked_expired_vms(self):
        code, result, _ = self.run_json("--execute")
        self.assertEqual(code, script.EXIT_EXPIRED_FOUND)
        patched = {r["path"]: r["body"] for r in self.patches()}
        self.assertEqual(
            patched,
            {
                f"{script.VM_PATH}1/": {"status": "decommissioning"},
                f"{script.VM_PATH}2/": {"status": "decommissioning"},
            },
        )
        self.assertEqual(sorted(result["changed"]), [1, 2])
        self.assertTrue(all(r["status"] == "decommissioning" for r in result["expired"]))

    # --- errors ------------------------------------------------------------

    def test_http_error_exits_one(self):
        FakeNetBox.fail_with = 403
        code, _, err = self.run_script()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("HTTP 403", err)

    def test_missing_config_exits_one(self):
        with mock.patch.dict(os.environ, {"NETBOX_URL": ""}):
            code, _, err = self.run_script()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("NETBOX_URL and NETBOX_TOKEN", err)

    def test_netbox_down_exits_one_and_lists_nothing(self):
        with mock.patch.dict(os.environ, {"NETBOX_URL": closed_port_url()}):
            code, out, err = self.run_script()
        self.assertEqual((code, out), (script.EXIT_ERROR, ""))
        self.assertIn("error: GET http://127.0.0.1:", err)
        self.assertIn("Connection refused", err)
        self.assertNotIn(TOKEN, err)

    def test_execute_netbox_down_changes_nothing(self):
        with mock.patch.dict(os.environ, {"NETBOX_URL": closed_port_url()}):
            code, out, _ = self.run_script("--execute")
        self.assertEqual((code, out), (script.EXIT_ERROR, ""))
        self.assertEqual(FakeNetBox.requests, [])

    # --- execute, when NetBox refuses a change ------------------------------

    def test_execute_reports_the_vm_netbox_refused_and_goes_on(self):
        FakeNetBox.refuse_patch = {1}
        code, result, err = self.run_json("--execute")
        # One failed change is an error, even though the other VM was marked.
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertEqual((result["changed"], result["failed"]), ([2], [1]))
        status = {r["name"]: r["status"] for r in result["expired"]}
        self.assertEqual(
            status, {"test-old": "active", "test-yesterday": "decommissioning", "test-marked": "decommissioning"}
        )
        self.assertIn(f"error: PATCH {self.url}{script.VM_PATH}1/ -> HTTP 403", err)
        # The VM after the refused one was still tried.
        self.assertEqual([r["path"] for r in self.patches()], [f"{script.VM_PATH}1/", f"{script.VM_PATH}2/"])

    def test_execute_text_output_names_what_happened_to_each_vm(self):
        FakeNetBox.refuse_patch = {2}
        code, out, _ = self.run_script("--execute")
        self.assertEqual(code, script.EXIT_ERROR)
        lines = {line.split()[0]: line for line in out.splitlines()[1:]}
        self.assertTrue(lines["test-old"].endswith("status=decommissioning -> decommissioning"), lines["test-old"])
        self.assertTrue(lines["test-yesterday"].endswith("status=active -> FAILED"), lines["test-yesterday"])
        self.assertTrue(lines["test-marked"].endswith("status=decommissioning (already marked)"), lines["test-marked"])
        self.assertIn("[execute] 3 expired VM(s)", out)
        self.assertNotIn("Dry-run", out)

    def test_status_as_plain_text_or_missing(self):
        # Older NetBox versions and exports give the status as text, not as {"value": ...}.
        marked = vm(1, "test-old", "2026-11-01")
        marked["status"] = "decommissioning"
        no_status = vm(2, "test-yesterday", "2026-12-20")
        no_status["status"] = None
        FakeNetBox.pages = [[marked, no_status]]
        code, result, _ = self.run_json("--execute")
        self.assertEqual(code, script.EXIT_EXPIRED_FOUND)
        self.assertEqual(result["changed"], [2])  # the VM already marked as text is not changed again
        self.assertEqual([r["path"] for r in self.patches()], [f"{script.VM_PATH}2/"])


if __name__ == "__main__":
    unittest.main()
