"""Fake GitHub, NetBox, Proxmox and Slack HTTP servers for the script tests.

Used by the tests of expiry_warning.py, vm_extend.py, vm_resize.py and
drift_check.py. All run on 127.0.0.1 in threads and keep their data in memory.
No real GitHub, NetBox, Proxmox or credentials are used.
"""

from __future__ import annotations

import json
import os
import socketserver
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import netbox_expired_vms

REPO_NAME = "noc/vm-automation"
GH_TOKEN = "ghs_fakeTokenForTestsOnly"
NB_TOKEN = "0123456789abcdef0123456789abcdef01234567"
PVE_TOKEN = "drift@pve!ci=00000000-0000-0000-0000-000000000000"
# The secret part of a Slack webhook URL is its path.
SLACK_PATH = "/services/T00000000/B00000000/fakeSlackSecretForTestsOnly"
BOT = {"login": "github-actions[bot]", "type": "Bot"}
NOW = "2026-12-01T06:00:00Z"


def host_port(server: socketserver.BaseServer) -> tuple[str, int]:
    """The host and port a test server listens on. They all listen on 127.0.0.1 over TCP."""
    address = server.server_address
    if not (isinstance(address, tuple) and isinstance(address[0], str)):
        raise TypeError(f"not a TCP address: {address!r}")
    return address[0], address[1]


def server_url(server: socketserver.BaseServer, path: str = "") -> str:
    host, port = host_port(server)
    return f"http://{host}:{port}{path}"


def closed_port_url(path: str = "") -> str:
    """An http URL nothing listens on: a server that is down."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    url = server_url(server, path)
    server.server_close()
    return url


def hang_up(handler: BaseHTTPRequestHandler) -> None:
    """Close the connection without an answer, like a server that dies while it handles the request."""
    handler.close_connection = True


class _Handler(BaseHTTPRequestHandler):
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

    def _body(self):
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length)) if length else None


###############################################################################
# GitHub
###############################################################################


class FakeGitHub(_Handler):
    """Issues with labels and comments.

    Get, list (by label and state, paginated), open and edit issues; list and
    add comments; remove a label from an issue; get and create repository labels.
    """

    issues: dict = {}
    repo_labels: set = set()
    requests: list = []
    fail_on: tuple | None = None  # (method, path fragment, status)
    page_size = 100
    next_comment_id = 1000

    @classmethod
    def reset(cls):
        cls.issues, cls.requests, cls.fail_on, cls.page_size, cls.next_comment_id = {}, [], None, 100, 1000
        cls.repo_labels = set()

    @classmethod
    def add_issue(
        cls,
        number,
        author="alice",
        labels=("vm-request",),
        pr=False,
        updated_at=NOW,
        body=None,
        title=None,
        state="open",
    ):
        issue = {
            "number": number,
            "title": title or f"VM request {number}",
            "state": state,
            "body": body,
            "user": {"login": author, "type": "User"},
            "updated_at": updated_at,
            "labels": [{"name": n} for n in labels],
            "_comments": [],
        }
        if pr:
            issue["pull_request"] = {"url": "x"}
        cls.issues[number] = issue
        return issue

    @classmethod
    def add_comment(cls, number, body, login="alice", type_="User", created_at="2026-11-30T12:00:00Z", updated_at=None):
        cls.next_comment_id += 1
        comment = {
            "id": cls.next_comment_id,
            "body": body,
            "user": {"login": login, "type": type_},
            "created_at": created_at,
            "updated_at": updated_at or created_at,
        }
        cls.issues[number]["_comments"].append(comment)
        return comment

    @classmethod
    def comments(cls, number):
        return [c["body"] for c in cls.issues[number]["_comments"]]

    @classmethod
    def bot_comments(cls, number):
        return [c["body"] for c in cls.issues[number]["_comments"] if c["user"]["type"] == "Bot"]

    @classmethod
    def labels(cls, number):
        return [lb["name"] for lb in cls.issues[number]["labels"]]

    @classmethod
    def writes(cls):
        return [r for r in cls.requests if r["method"] != "GET"]

    @classmethod
    def open_issues(cls, label):
        return [
            i
            for _, i in sorted(cls.issues.items())
            if i["state"] == "open" and label in {lb["name"] for lb in i["labels"]}
        ]

    @staticmethod
    def public(issue):
        return {k: v for k, v in issue.items() if k != "_comments"}

    def _repo(self, url, body):
        """/labels and /issues (list, open). Returns True if it answered the request."""
        cls = type(self)
        path = url.path[len(f"/repos/{REPO_NAME}") :]
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if path.startswith("/labels/") and self.command == "GET":
            name = urllib.parse.unquote(path[len("/labels/") :])
            if name in cls.repo_labels:
                self._send(200, {"name": name})
            else:
                self._send(404, {"message": "Not Found"})
            return True
        if path == "/labels" and self.command == "POST":
            cls.repo_labels.add(body["name"])
            self._send(201, body)
            return True
        if path == "/issues" and self.command == "GET":
            wanted = set(query.get("labels", "").split(",")) - {""}
            state = query.get("state", "open")
            found = [
                self.public(i)
                for _, i in sorted(cls.issues.items())
                if (state == "all" or i["state"] == state) and wanted <= {lb["name"] for lb in i["labels"]}
            ]
            page, size, headers = int(query.get("page", "1")), cls.page_size, {}
            if page * size < len(found):
                host, port = host_port(self.server)
                nxt = urllib.parse.urlencode(dict(query, page=page + 1))
                headers["Link"] = f'<http://{host}:{port}{url.path}?{nxt}>; rel="next"'
            self._send(200, found[(page - 1) * size : page * size], headers)
            return True
        if path == "/issues" and self.command == "POST":
            cls.repo_labels.update(body.get("labels", []))
            issue = cls.add_issue(
                max(cls.issues, default=0) + 1,
                author=BOT["login"],
                labels=body.get("labels", []),
                body=body["body"],
                title=body["title"],
            )
            issue["user"] = dict(BOT)
            self._send(201, self.public(issue))
            return True
        return False

    def _handle(self):
        cls = type(self)
        body = self._body()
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
        if cls.fail_on and self.command == cls.fail_on[0] and cls.fail_on[1] in url.path:
            return self._send(cls.fail_on[2], {"message": "fake failure"})
        if not url.path.startswith(f"/repos/{REPO_NAME}/"):
            return self._send(404, {"message": "Not Found"})
        if self._repo(url, body):
            return None
        prefix = f"/repos/{REPO_NAME}/issues/"
        if not url.path.startswith(prefix):
            return self._send(404, {"message": "Not Found"})
        parts = url.path[len(prefix) :].strip("/").split("/")
        if parts[0] == "comments" and len(parts) == 2 and self.command in ("PATCH", "DELETE"):
            for issue in cls.issues.values():
                for comment in issue["_comments"]:
                    if str(comment["id"]) == parts[1]:
                        if self.command == "DELETE":
                            issue["_comments"].remove(comment)
                            return self._send(204)
                        comment["body"] = body["body"]
                        return self._send(200, comment)
            return self._send(404, {"message": "Not Found"})
        if not parts[0].isdigit() or int(parts[0]) not in cls.issues:
            return self._send(404, {"message": "Not Found"})
        issue = cls.issues[int(parts[0])]
        rest = parts[1:]

        if rest == [] and self.command == "GET":
            return self._send(200, self.public(issue))
        if rest == [] and self.command == "PATCH":
            issue.update(body)
            return self._send(200, self.public(issue))
        if rest == ["comments"] and self.command == "GET":
            page = int(urllib.parse.parse_qs(url.query).get("page", ["1"])[0])
            size, found = cls.page_size, issue["_comments"]
            headers = {}
            if page * size < len(found):
                host, port = host_port(self.server)
                headers["Link"] = f'<http://{host}:{port}{url.path}?per_page={size}&page={page + 1}>; rel="next"'
            return self._send(200, found[(page - 1) * size : page * size], headers)
        if rest == ["comments"] and self.command == "POST":
            comment = cls.add_comment(
                issue["number"], body["body"], login=BOT["login"], type_=BOT["type"], created_at=NOW
            )
            return self._send(201, comment)
        if len(rest) == 2 and rest[0] == "labels" and self.command == "DELETE":
            name = urllib.parse.unquote(rest[1])
            if name not in cls.labels(issue["number"]):
                return self._send(404, {"message": "Label does not exist"})
            issue["labels"] = [lb for lb in issue["labels"] if lb["name"] != name]
            return self._send(200, issue["labels"])
        return self._send(404, {"message": "Not Found"})

    do_GET = do_POST = do_DELETE = do_PATCH = _handle


###############################################################################
# NetBox
###############################################################################


def nb_vm(
    id_,
    name,
    expires_at,
    ticket=None,
    managed_by="terraform",
    vcpus=2.0,
    memory=4096,
    disk=40960,
    ip="10.99.99.42/24",
    purpose="Kafka upgrade test",
    created_at="2026-11-01",
):
    """A VM as NetBox 4 returns it. memory and disk are in MiB."""
    return {
        "id": id_,
        "name": name,
        "status": {"value": "active"},
        "vcpus": vcpus,
        "memory": memory,
        "disk": disk,
        "primary_ip4": {"id": 100 + id_, "address": ip} if ip else None,
        "custom_fields": {
            "requester": "alice@example.org",
            "managed_by": managed_by,
            "expires_at": expires_at,
            "ticket": ticket if ticket else f"GH-{id_}",
            "created_at": created_at,
            "purpose": purpose,
        },
    }


class FakeNetBox(_Handler):
    """Virtual machines: paginated GET with cf_* filters, PATCH that merges custom_fields."""

    vms: list = []
    requests: list = []
    fail_with: int | None = None
    page_size = 100

    @classmethod
    def reset(cls):
        cls.vms, cls.requests, cls.fail_with, cls.page_size = [], [], None, 100

    @classmethod
    def by_id(cls, id_):
        return next(v for v in cls.vms if v["id"] == id_)

    @classmethod
    def writes(cls):
        return [r for r in cls.requests if r["method"] != "GET"]

    def do_GET(self):
        cls = type(self)
        cls.requests.append({"method": "GET", "path": self.path, "auth": self.headers.get("Authorization")})
        if cls.fail_with:
            return self._send(cls.fail_with, {"detail": "fake failure"})
        url = urllib.parse.urlsplit(self.path)
        if url.path != netbox_expired_vms.VM_PATH:
            return self._send(404, {"detail": "Not found."})
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        found = [
            v
            for v in cls.vms
            if all(str(v["custom_fields"].get(k[3:])) == val for k, val in query.items() if k.startswith("cf_"))
            and ("name" not in query or v["name"] == query["name"])
        ]
        page = int(query.get("page", "1"))
        size = cls.page_size
        nxt = None
        if page * size < len(found):
            host, port = host_port(self.server)
            nxt = f"http://{host}:{port}{url.path}?{urllib.parse.urlencode(dict(query, page=page + 1))}"
        self._send(
            200, {"count": len(found), "next": nxt, "previous": None, "results": found[(page - 1) * size : page * size]}
        )

    def do_PATCH(self):
        cls = type(self)
        body = self._body()
        cls.requests.append(
            {"method": "PATCH", "path": self.path, "body": body, "auth": self.headers.get("Authorization")}
        )
        if cls.fail_with:
            return self._send(cls.fail_with, {"detail": "fake failure"})
        vm_id = int(self.path.rstrip("/").split("/")[-1])
        vm = cls.by_id(vm_id)
        vm["custom_fields"].update(body.get("custom_fields", {}))  # NetBox merges custom fields
        self._send(200, vm)


###############################################################################
# Proxmox
###############################################################################


def pve_vm(
    vmid,
    name,
    cores=2,
    memory=4096,
    disk="40G",
    ip="10.99.99.42/24",
    node="pve01",
    tags="expires-2026-12-30;terraform",
    sockets=None,
    disk_key="scsi0",
    template=0,
):
    """(cluster resource, VM config) as Proxmox VE 8 returns them, for a VM Terraform built."""
    resource = {
        "id": f"qemu/{vmid}",
        "vmid": vmid,
        "name": name,
        "node": node,
        "type": "qemu",
        "template": template,
        "status": "running",
        "maxcpu": cores * (sockets or 1),
        "maxmem": memory * 1024 * 1024,
    }
    config = {
        "name": name,
        "cores": cores,
        "memory": str(memory),
        "boot": f"order={disk_key};net0",
        "ide2": f"local-lvm:vm-{vmid}-cloudinit,media=cdrom",
        "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr0",
        "agent": "1",
        "ostype": "l26",
    }
    if disk is not None:
        config[disk_key] = f"local-lvm:vm-{vmid}-disk-0,iothread=1,size={disk}"
    if ip is not None:
        config["ipconfig0"] = f"ip={ip},gw=10.99.99.1"
    if sockets is not None:
        config["sockets"] = sockets
    if tags is not None:
        resource["tags"] = config["tags"] = tags
    return resource, config


class FakeProxmox(_Handler):
    """GET /api2/json/cluster/resources?type=vm and /nodes/<node>/qemu/<vmid>/config. Anything else is 501."""

    vms: dict = {}  # vmid -> (resource, config)
    others: list = []  # extra cluster resources, e.g. containers
    requests: list = []
    fail_with: int | None = None
    fail_config: int | None = None
    answers: dict = {}  # path ending -> the "data" to answer with, whatever its shape

    @classmethod
    def reset(cls):
        cls.vms, cls.others, cls.requests, cls.fail_with, cls.fail_config = {}, [], [], None, None
        cls.answers = {}

    @classmethod
    def add(cls, *args, **kwargs):
        resource, config = pve_vm(*args, **kwargs)
        cls.vms[resource["vmid"]] = (resource, config)
        return config

    @classmethod
    def writes(cls):
        return [r for r in cls.requests if r["method"] != "GET"]

    def _handle(self):
        cls = type(self)
        url = urllib.parse.urlsplit(self.path)
        cls.requests.append(
            {"method": self.command, "path": url.path, "query": url.query, "auth": self.headers.get("Authorization")}
        )
        if self.headers.get("Authorization") != f"PVEAPIToken={PVE_TOKEN}":
            return self._send(401, {"data": None})
        if cls.fail_with:
            return self._send(cls.fail_with, {"data": None, "message": "fake failure"})
        path = url.path.removeprefix("/api2/json")
        for ending, data in cls.answers.items():
            if path.endswith(ending):
                return self._send(200, {"data": data})
        if (
            self.command == "GET"
            and path == "/cluster/resources"
            and urllib.parse.parse_qs(url.query).get("type") == ["vm"]
        ):
            return self._send(200, {"data": [r for r, _ in cls.vms.values()] + cls.others})
        parts = path.strip("/").split("/")
        if (
            self.command == "GET"
            and len(parts) == 5
            and parts[0] == "nodes"
            and parts[2] == "qemu"
            and parts[4] == "config"
        ):
            if cls.fail_config:
                return self._send(cls.fail_config, {"data": None, "message": "fake config failure"})
            found = cls.vms.get(int(parts[3]))
            if not found or found[0]["node"] != parts[1]:
                return self._send(
                    500, {"data": None, "message": f"Configuration file for VM {parts[3]} does not exist"}
                )
            return self._send(200, {"data": found[1]})
        return self._send(501, {"data": None, "message": f"Method '{self.command} {path}' not implemented"})

    do_GET = do_POST = do_PUT = do_DELETE = _handle


###############################################################################
# Slack
###############################################################################


class FakeSlack(_Handler):
    """A Slack incoming webhook: POST {"text": ...} to SLACK_PATH answers "ok"."""

    messages: list = []
    requests: list = []
    fail_with: tuple | None = None  # (status, body), e.g. (404, "no_service")
    hangs_up = False  # close the connection without an answer

    @classmethod
    def reset(cls):
        cls.messages, cls.requests, cls.fail_with, cls.hangs_up = [], [], None, False

    def do_POST(self):
        cls = type(self)
        body = self._body()
        cls.requests.append(
            {"method": "POST", "path": self.path, "body": body, "content_type": self.headers.get("Content-Type")}
        )
        if self.path != SLACK_PATH:
            return self._send_text(404, "no_service")
        if cls.hangs_up:
            return hang_up(self)
        if cls.fail_with:
            return self._send_text(*cls.fail_with)
        cls.messages.append(body["text"])
        return self._send_text(200, "ok")

    def _send_text(self, status, text):
        data = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_PUT = do_PATCH = do_DELETE = lambda self: self._send_text(405, "invalid_method")


###############################################################################
# Test base
###############################################################################


class ServerCase(unittest.TestCase):
    # Set in setUpClass.
    servers: list[ThreadingHTTPServer]
    gh_url: str
    nb_url: str
    pve_url: str
    slack_url: str

    @classmethod
    def setUpClass(cls):
        cls.servers = []
        for handler in (FakeGitHub, FakeNetBox, FakeProxmox, FakeSlack):
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cls.servers.append(server)
        cls.gh_url = server_url(cls.servers[0])
        cls.nb_url = server_url(cls.servers[1])
        cls.pve_url = server_url(cls.servers[2], "/")
        cls.slack_url = server_url(cls.servers[3], SLACK_PATH)

    @classmethod
    def tearDownClass(cls):
        for server in cls.servers:
            server.shutdown()
            server.server_close()

    def setUp(self):
        FakeGitHub.reset()
        FakeNetBox.reset()
        FakeProxmox.reset()
        FakeSlack.reset()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = mock.patch.dict(
            os.environ,
            {
                "GITHUB_TOKEN": GH_TOKEN,
                "GITHUB_REPOSITORY": REPO_NAME,
                "GITHUB_API_URL": self.gh_url,
                "NETBOX_URL": self.nb_url,
                "NETBOX_TOKEN": NB_TOKEN,
                "VM_APPROVERS": "senior-a, Senior-B",
                "PROXMOX_ENDPOINT": self.pve_url,
                "PROXMOX_API_TOKEN": PVE_TOKEN,
                # Never the developer's real webhook. Tests that want Slack set it to self.slack_url.
                "SLACK_WEBHOOK_URL": "",
            },
        )
        env.start()
        self.addCleanup(env.stop)
