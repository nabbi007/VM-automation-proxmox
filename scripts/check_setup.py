#!/usr/bin/env python3
"""Check that this machine is ready for the first real VM build.

Read-only. It runs "terraform version" and sends only GET requests to NetBox
and Proxmox. Nothing is created or changed, and "terraform init" is not run.

One line per check, OK or FAIL, and for a FAIL what to fix:

  terraform          Terraform is installed and matches required_version in terraform/versions.tf
  netbox-url         NETBOX_URL is set (and is the same as Terraform's netbox_url, if that is set)
  netbox-token       NETBOX_TOKEN is set (and is the same as Terraform's netbox_api_token, if set)
  netbox-api         NetBox answers at NETBOX_URL
  netbox-vms         the token can read virtual machines
  netbox-prefixes    the token can read prefixes, and netbox_prefix is in NetBox
  var-file           the VM's terraform.tfvars can be read and sets proxmox_node and template_vm_id
  proxmox-endpoint   the Proxmox endpoint is set
  proxmox-token      the Proxmox API token is set and looks like USER@REALM!TOKENID=SECRET
  proxmox-api        the Proxmox endpoint answers and accepts the token
  proxmox-node       proxmox_node is in the cluster and online
  template           template_vm_id exists, is a template, and is on proxmox_node
  storage            datastore_id exists on proxmox_node, is active and can hold disk images
  cloudinit-storage  the same for cloudinit_datastore_id, only if it names another storage

Terraform values are read the way Terraform reads them: the --var-file first,
then TF_VAR_<name>, then the default in terraform/variables.tf.

Tokens are never printed: every line is passed through the same redaction as
the PR plan comment, with the token values added to it.

Exit codes: 0 = every check passed, 1 = at least one FAIL, 2 = bad usage.
Only the standard library is used.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pr_plan_comment import redact, secret_values

REPO = Path(__file__).resolve().parent.parent
TERRAFORM_DIR = REPO / "terraform"
DEFAULT_VAR_FILE = TERRAFORM_DIR / "terraform.tfvars"
PLACEMENT = "scripts/vm_request_config.json (placement)"

EXIT_OK = 0
EXIT_FAIL = 1

MAX_BODY = 2_000_000
PROXMOX_TOKEN_RE = re.compile(r"^([^@\s]+@[^!\s]+)!([^=\s]+)=\S+$")  # as in terraform/variables.tf


###############################################################################
# Terraform values
###############################################################################

_NO_VALUE = object()


def _strip_comment(line: str) -> str:
    """Remove a # or // comment that is not inside a string."""
    out, in_string, escaped = [], False, False
    for i, char in enumerate(line):
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == "#" or line.startswith("//", i):
            break
        else:
            in_string = char == '"'
            out.append(char)
    return "".join(out).strip()


def parse_value(text: str):
    """One HCL literal on one line: string, number, bool, null or a one-line list."""
    text = text.strip()
    if text in ("true", "false"):
        return text == "true"
    if text == "null":
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    if text[:1] in ('"', "["):
        try:
            value = json.loads(text)
        except ValueError:
            return _NO_VALUE  # for example a list that goes on over several lines
        if isinstance(value, str):
            value = value.replace("$${", "${").replace("%%{", "%{")
        return value
    return _NO_VALUE


def parse_tfvars(text: str) -> dict:
    """The simple 'name = value' lines of a .tfvars file. Other lines are skipped."""
    values = {}
    for raw in text.splitlines():
        match = re.match(r"^([A-Za-z_][\w-]*)\s*=\s*(.+)$", _strip_comment(raw))
        if match:
            value = parse_value(match.group(2))
            if value is not _NO_VALUE:
                values[match.group(1)] = value
    return values


def variable_defaults(path: Path) -> dict:
    """Scalar defaults of the variables in variables.tf."""
    defaults = {}
    text = path.read_text(encoding="utf-8")
    for block in re.finditer(r'(?ms)^variable\s+"(\w+)"\s*\{(.*?)^\}', text):
        match = re.search(r"(?m)^\s*default\s*=\s*(.+?)\s*$", block.group(2))
        if match:
            value = parse_value(_strip_comment(match.group(1)))
            if value is not _NO_VALUE:
                defaults[block.group(1)] = value
    return defaults


def _env_value(text: str):
    if text in ("true", "false"):
        return text == "true"
    if re.fullmatch(r"\d+", text):
        return int(text)
    return text


class Settings:
    """Terraform's value of a variable, and where it came from."""

    def __init__(self, file_values: dict, file_label: str, environ, defaults: dict):
        self.file_values, self.file_label = file_values, file_label
        self.environ, self.defaults = environ, defaults

    def get(self, name: str):
        if name in self.file_values and self.file_values[name] is not None:
            return self.file_values[name], self.file_label
        env = self.environ.get(f"TF_VAR_{name}")
        if env not in (None, ""):
            return _env_value(env), f"TF_VAR_{name}"
        if self.defaults.get(name) is not None:
            return self.defaults[name], "the default"
        return None, None

    def value(self, name: str):
        return self.get(name)[0]


###############################################################################
# Terraform version
###############################################################################


def _version_tuple(text: str) -> tuple[int, int, int]:
    match = re.match(r"\d+(?:\.\d+){0,2}", text)
    if not match:
        raise ValueError(f"cannot read the version {text!r}")
    parts = [int(p) for p in match.group(0).split(".")] + [0, 0]
    return parts[0], parts[1], parts[2]


def satisfies(version: str, constraints: str) -> bool:
    """Whether a version matches a Terraform version constraint such as '>= 1.10.0'."""
    have = _version_tuple(version)
    for constraint in constraints.split(","):
        match = re.fullmatch(r"\s*(>=|<=|!=|~>|>|<|=)?\s*v?(\d+(?:\.\d+){0,2})\s*", constraint)
        if not match:
            raise ValueError(f"cannot read the version constraint {constraint!r}")
        op, want_text = match.group(1) or "=", match.group(2)
        want = _version_tuple(want_text)
        if op == "~>":
            # ~> 1.10 means >= 1.10, < 2.0. ~> 1.10.2 means >= 1.10.2, < 1.11.0.
            keep = max(want_text.count("."), 1)
            upper = list(want[:keep])
            upper[-1] += 1
            ok = want <= have < tuple(upper + [0] * (3 - len(upper)))
        else:
            ok = {
                ">=": have >= want,
                "<=": have <= want,
                ">": have > want,
                "<": have < want,
                "=": have == want,
                "!=": have != want,
            }[op]
        if not ok:
            return False
    return True


def required_terraform_version() -> str:
    text = (TERRAFORM_DIR / "versions.tf").read_text(encoding="utf-8")
    match = re.search(r'required_version\s*=\s*"([^"]+)"', text)
    if not match:
        raise ValueError("terraform/versions.tf has no required_version")
    return match.group(1)


###############################################################################
# HTTP (GET only)
###############################################################################


class Unreachable(Exception):
    def __init__(self, message: str, tls: bool = False):
        super().__init__(message)
        self.tls = tls


@dataclass
class Response:
    status: int
    reason: str
    body: bytes

    def json(self):
        try:
            return json.loads(self.body)
        except ValueError:
            return None

    def detail(self) -> str:
        """The error text of a NetBox or Proxmox error answer."""
        data = self.json()
        if isinstance(data, dict):
            for key in ("detail", "message", "errors"):
                if data.get(key):
                    return " ".join(str(data[key]).split())
        return self.reason or ""


def _describe(reason, timeout: float) -> Unreachable:
    if isinstance(reason, ssl.SSLCertVerificationError):
        return Unreachable(f"its TLS certificate is not trusted ({reason.verify_message})", tls=True)
    if isinstance(reason, ssl.SSLError):
        return Unreachable(f"TLS error ({reason.reason or reason})", tls=True)
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return Unreachable(f"no answer within {timeout:g} seconds")
    if isinstance(reason, socket.gaierror):
        return Unreachable("the host name cannot be resolved")
    if isinstance(reason, ConnectionRefusedError):
        return Unreachable("the connection was refused")
    return Unreachable(str(reason) or type(reason).__name__)


def http_get(url: str, headers: dict, timeout: float, insecure: bool = False) -> Response:
    context = None
    if url.lower().startswith("https://"):
        context = ssl._create_unverified_context() if insecure else ssl.create_default_context()
    request = urllib.request.Request(
        url, method="GET", headers={"Accept": "application/json", "User-Agent": "vm-automation-check-setup", **headers}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as resp:
            return Response(resp.status, resp.reason or "", resp.read(MAX_BODY))
    except urllib.error.HTTPError as e:
        return Response(e.code, e.reason or "", e.read(MAX_BODY) if e.fp else b"")
    except urllib.error.URLError as e:
        raise _describe(e.reason, timeout) from e
    except TimeoutError as e:
        raise _describe(e, timeout) from e
    except (OSError, http.client.HTTPException) as e:
        raise Unreachable(str(e) or type(e).__name__) from e


###############################################################################
# Checks
###############################################################################


def _show(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(REPO))
    except ValueError:
        return str(path)


@dataclass
class Result:
    name: str
    ok: bool
    message: str
    fix: str = ""
    blocked: bool = False  # not checked, because a check it needs failed


class Checker:
    def __init__(self, environ, var_file: Path, timeout: float):
        self.environ, self.var_file, self.timeout = environ, var_file, timeout
        self.results: list[Result] = []
        self.failed: set[str] = set()
        self.var_file_error: str | None = None
        file_values: dict = {}
        try:
            file_values = parse_tfvars(var_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.var_file_error = "missing"
        except OSError as e:
            self.var_file_error = f"cannot be read ({e.strerror or e})"
        except UnicodeDecodeError as e:
            self.var_file_error = f"cannot be read ({e})"
        self.tf = Settings(file_values, str(var_file), environ, variable_defaults(TERRAFORM_DIR / "variables.tf"))

    # -- recording -----------------------------------------------------------

    def ok(self, name: str, message: str) -> None:
        self.results.append(Result(name, True, message))

    def fail(self, name: str, message: str, fix: str, blocked: bool = False) -> None:
        self.results.append(Result(name, False, message, fix, blocked))
        self.failed.add(name)

    def blocked_by(self, name: str, *needed: str) -> bool:
        """Record 'not checked' if a check it needs failed. Returns True if blocked."""
        failed = [n for n in needed if n in self.failed]
        if failed:
            self.fail(name, f"Not checked, because '{failed[0]}' failed.", f"see '{failed[0]}' above.", blocked=True)
        return bool(failed)

    # -- Terraform -----------------------------------------------------------

    def check_terraform(self) -> None:
        required = required_terraform_version()
        exe = shutil.which("terraform", path=self.environ.get("PATH", os.defpath))
        if not exe:
            self.fail(
                "terraform",
                "Terraform is not installed (no 'terraform' on PATH).",
                f"Install Terraform {required}: https://developer.hashicorp.com/terraform/install",
            )
            return
        env = {**self.environ, "CHECKPOINT_DISABLE": "1"}  # no update check over the network
        try:
            out = subprocess.run([exe, "version", "-json"], capture_output=True, text=True, timeout=60, env=env)
            output = out.stdout
        except (OSError, subprocess.TimeoutExpired) as e:
            self.fail("terraform", f"'terraform version' did not run ({e}).", f"Reinstall Terraform {required}.")
            return
        try:
            version = json.loads(output).get("terraform_version")
        except (ValueError, AttributeError):
            match = re.search(r"Terraform v(\d+\.\d+\.\d+)", output)
            version = match.group(1) if match else None
        if not version:
            self.fail(
                "terraform", "Cannot read the version from 'terraform version'.", f"Reinstall Terraform {required}."
            )
        elif satisfies(version, required):
            self.ok("terraform", f"Terraform {version} is installed (needs {required}).")
        else:
            self.fail(
                "terraform",
                f"Terraform {version} is installed, but terraform/versions.tf needs {required}.",
                f"Install Terraform {required}: https://developer.hashicorp.com/terraform/install",
            )

    # -- NetBox --------------------------------------------------------------

    def netbox_get(self, path: str) -> Response:
        token = self.environ["NETBOX_TOKEN"]
        scheme = "Bearer" if token.startswith("nbt_") else "Token"  # NetBox 4.5+ v2 tokens use Bearer
        return http_get(
            self.netbox_url + path,
            {"Authorization": f"{scheme} {token}"},
            self.timeout,
            insecure=bool(self.tf.value("netbox_insecure")),
        )

    def check_netbox_env(self) -> None:
        url = (self.environ.get("NETBOX_URL") or "").strip()
        tf_url, tf_url_source = self.tf.get("netbox_url")
        if not url:
            self.fail(
                "netbox-url",
                "NETBOX_URL is not set.",
                "export NETBOX_URL='https://netbox.example.org' (the same address as TF_VAR_netbox_url).",
            )
        elif not re.match(r"https?://[^/\s]", url):
            self.fail(
                "netbox-url",
                f"NETBOX_URL ({url}) does not start with https:// or http://.",
                "export NETBOX_URL='https://netbox.example.org'",
            )
        elif tf_url and str(tf_url).rstrip("/") != url.rstrip("/"):
            self.fail(
                "netbox-url",
                f"NETBOX_URL ({url}) differs from netbox_url in {tf_url_source} ({tf_url}), which Terraform uses.",
                "Set both to the same NetBox address.",
            )
        else:
            self.ok("netbox-url", f"NETBOX_URL is set ({url}).")
        self.netbox_url = url.rstrip("/")

        token = self.environ.get("NETBOX_TOKEN") or ""
        tf_token, tf_token_source = self.tf.get("netbox_api_token")
        if not token.strip():
            self.fail(
                "netbox-token",
                "NETBOX_TOKEN is not set.",
                "read -rsp 'NetBox token: ' NETBOX_TOKEN; echo; export NETBOX_TOKEN",
            )
        elif tf_token and str(tf_token) != token:
            self.fail(
                "netbox-token",
                f"NETBOX_TOKEN differs from netbox_api_token in {tf_token_source}, which Terraform uses.",
                'Use the same token for both: export NETBOX_TOKEN="$TF_VAR_netbox_api_token"',
            )
        else:
            self.ok("netbox-token", "NETBOX_TOKEN is set (not shown).")

    def check_netbox_api(self) -> None:
        if self.blocked_by("netbox-api", "netbox-url", "netbox-token"):
            return
        try:
            resp = self.netbox_get("/api/status/")
        except Unreachable as e:
            fix = (
                "Install the CA certificate of NetBox on this machine, or set netbox_insecure = true "
                "for a self-signed lab certificate."
                if e.tls
                else "Check NETBOX_URL, the VPN or firewall, and that NetBox is running."
            )
            self.fail("netbox-api", f"NetBox does not answer at {self.netbox_url}: {e}.", fix)
            return
        data = resp.json()
        if resp.status == 200 and isinstance(data, dict) and "netbox-version" in data:
            self.ok("netbox-api", f"NetBox {data['netbox-version']} answers at {self.netbox_url}.")
        elif resp.status in (401, 403) and isinstance(data, dict):
            # LOGIN_REQUIRED NetBox hides its status from a bad token. The next
            # checks say what is wrong with the token.
            self.ok("netbox-api", f"NetBox answers at {self.netbox_url}.")
        elif resp.status >= 500:
            self.fail(
                "netbox-api",
                f"NetBox answered HTTP {resp.status} {resp.reason}: it is down or starting.",
                "Check that NetBox is running, then run this again.",
            )
        else:
            self.fail(
                "netbox-api",
                f"{self.netbox_url} answers, but not like the NetBox API (HTTP {resp.status} for /api/status/).",
                "Set NETBOX_URL to the NetBox base address, for example https://netbox.example.org, without /api.",
            )

    def netbox_read(self, name: str, path: str, what: str, permission: str):
        """GET a NetBox list. Returns the answer, or None after recording a FAIL."""
        if self.blocked_by(name, "netbox-api"):
            return None
        try:
            resp = self.netbox_get(path)
        except Unreachable as e:
            self.fail(name, f"NetBox stopped answering: {e}.", "Check NetBox, then run this again.")
            return None
        data = resp.json()
        if resp.status == 200 and isinstance(data, dict) and isinstance(data.get("results"), list):
            return data
        detail = resp.detail()
        if resp.status == 401 or (
            resp.status == 403
            and re.search(
                r"invalid token|expired|credentials were not provided|not allowed from|disabled", detail, re.I
            )
        ):
            self.fail(
                name,
                f"NetBox rejected the token ({detail}).",
                "Check NETBOX_TOKEN: it may be wrong, expired, disabled, or limited to other IP addresses.",
            )
        elif resp.status == 403:
            self.fail(
                name,
                f"The token cannot read {what} ({detail}).",
                f"Give the token's user the view permission on {permission} (NetBox Admin > Permissions). "
                "Read-only is enough.",
            )
        else:
            self.fail(
                name,
                f"Reading {what} failed: HTTP {resp.status} {detail}.",
                "Check that NetBox works, then run this again.",
            )
        return None

    def check_netbox_vms(self) -> None:
        data = self.netbox_read(
            "netbox-vms",
            "/api/virtualization/virtual-machines/?limit=1",
            "virtual machines",
            "Virtualization > Virtual machine",
        )
        if data is not None:
            self.ok("netbox-vms", f"The token can read virtual machines ({data.get('count', '?')} in NetBox).")

    def check_netbox_prefixes(self) -> None:
        prefix = self.tf.value("netbox_prefix")
        query = {"prefix": prefix, "limit": 1} if prefix else {"limit": 1}
        data = self.netbox_read(
            "netbox-prefixes", "/api/ipam/prefixes/?" + urllib.parse.urlencode(query), "prefixes", "IPAM > Prefix"
        )
        if data is None:
            return
        if not prefix:
            self.ok(
                "netbox-prefixes", "The token can read prefixes. netbox_prefix is not set, so no prefix was looked up."
            )
        elif data.get("count", len(data["results"])) == 0:
            self.fail(
                "netbox-prefixes",
                f"The token can read prefixes, but {prefix} (netbox_prefix) is not in NetBox.",
                f"Create {prefix} in NetBox (IPAM > Prefixes), or fix the VLAN's prefix in "
                "scripts/vm_request_config.json. If it exists, check the token's permission constraints.",
            )
        else:
            self.ok("netbox-prefixes", f"The token can read prefixes, and {prefix} is in NetBox.")

    # -- var file ------------------------------------------------------------

    def check_var_file(self) -> None:
        name = "var-file"
        if self.var_file_error == "missing":
            self.fail(
                name,
                f"{self.var_file} does not exist.",
                "Pass --var-file with the VM's terraform.tfvars from its vm-request artifact "
                "(docs/RUNBOOK.md, section 4.1).",
            )
            return
        if self.var_file_error:
            self.fail(name, f"{self.var_file} {self.var_file_error}.", "Check the path and its permissions.")
            return
        missing = [v for v in ("proxmox_node", "template_vm_id") if self.tf.value(v) in (None, "")]
        if missing:
            self.fail(
                name,
                f"{', '.join(missing)} is not set in {self.var_file} or TF_VAR_{missing[0]}.",
                f"Use the terraform.tfvars that scripts/vm_request.py wrote; it takes these from {PLACEMENT}.",
            )
            return
        if self.var_file.resolve() != DEFAULT_VAR_FILE.resolve() and DEFAULT_VAR_FILE.exists():
            shown = _show(DEFAULT_VAR_FILE)
            self.fail(
                name,
                f"{shown} exists too, and Terraform always loads it as well as the --var-file.",
                f"Move {shown} out of the terraform directory.",
            )
            return
        vm = self.tf.value("vm_name") or "?"
        self.ok(
            name,
            f"{self.var_file} is readable (VM {vm}, node {self.tf.value('proxmox_node')}, "
            f"template {self.tf.value('template_vm_id')}, storage {self.tf.value('datastore_id')}).",
        )

    # -- Proxmox -------------------------------------------------------------

    def proxmox_get(self, path: str) -> Response:
        return http_get(
            f"{self.proxmox_url}/api2/json{path}",
            {"Authorization": f"PVEAPIToken={self.tf.value('proxmox_api_token')}"},
            self.timeout,
            insecure=bool(self.tf.value("proxmox_insecure")),
        )

    def proxmox_list(self, name: str, path: str):
        """GET a Proxmox list. Returns the 'data' list, or None after recording a FAIL."""
        try:
            resp = self.proxmox_get(path)
        except Unreachable as e:
            self.fail(name, f"Proxmox stopped answering: {e}.", "Check Proxmox, then run this again.")
            return None
        data = resp.json()
        if resp.status == 200 and isinstance(data, dict) and isinstance(data.get("data"), list):
            return data["data"]
        self.fail(
            name,
            f"Proxmox answered HTTP {resp.status} {resp.detail()} for {path.split('?')[0]}.",
            "Check the token's permissions on Proxmox (Datacenter > Permissions).",
        )
        return None

    def check_proxmox_settings(self) -> None:
        url, source = self.tf.get("proxmox_endpoint")
        url = str(url or "").strip()
        if not url:
            self.fail(
                "proxmox-endpoint",
                "The Proxmox endpoint is not set (proxmox_endpoint).",
                "export TF_VAR_proxmox_endpoint='https://pve01.example.org:8006/'",
            )
        elif not re.match(r"https?://[^/\s]", url):
            self.fail(
                "proxmox-endpoint",
                f"The Proxmox endpoint ({url}, from {source}) does not start with https://.",
                "export TF_VAR_proxmox_endpoint='https://pve01.example.org:8006/'",
            )
        else:
            self.ok("proxmox-endpoint", f"The Proxmox endpoint is {url} (from {source}).")
        self.proxmox_url = url.rstrip("/")

        token, source = self.tf.get("proxmox_api_token")
        match = PROXMOX_TOKEN_RE.match(str(token or ""))
        if not token:
            self.fail(
                "proxmox-token",
                "The Proxmox API token is not set (proxmox_api_token).",
                "read -rsp 'Proxmox API token: ' TF_VAR_proxmox_api_token; echo; export TF_VAR_proxmox_api_token",
            )
        elif not match:
            self.fail(
                "proxmox-token",
                f"The Proxmox API token (from {source}) is not in the form USER@REALM!TOKENID=SECRET.",
                "Set TF_VAR_proxmox_api_token to the full token, for example terraform@pve!ci=<secret>.",
            )
        else:
            self.ok(
                "proxmox-token",
                f"The Proxmox API token is set (from {source}; user {match.group(1)}, "
                f"token ID {match.group(2)}; secret not shown).",
            )

    def check_proxmox_api(self) -> None:
        if self.blocked_by("proxmox-api", "proxmox-endpoint", "proxmox-token"):
            return
        try:
            resp = self.proxmox_get("/version")
        except Unreachable as e:
            fix = (
                "Install the CA certificate of Proxmox on this machine, or set proxmox_insecure = true "
                "for a self-signed lab certificate."
                if e.tls
                else "Check the endpoint (host and port, usually 8006), the VPN or firewall, "
                "and that Proxmox is running."
            )
            self.fail("proxmox-api", f"Proxmox does not answer at {self.proxmox_url}: {e}.", fix)
            return
        data = resp.json()
        if resp.status == 200 and isinstance(data, dict) and isinstance(data.get("data"), dict):
            version = data["data"].get("version", "?")
            self.ok("proxmox-api", f"Proxmox VE {version} answers at {self.proxmox_url} and accepts the token.")
        elif resp.status == 401:
            self.fail(
                "proxmox-api",
                f"Proxmox answers at {self.proxmox_url}, but rejected the API token "
                f"({resp.detail() or 'authentication failure'}).",
                "Check TF_VAR_proxmox_api_token: the token may be wrong, expired or deleted "
                "(Datacenter > Permissions > API Tokens).",
            )
        else:
            self.fail(
                "proxmox-api",
                f"{self.proxmox_url} answers, but not like the Proxmox API "
                f"(HTTP {resp.status} for /api2/json/version).",
                "Set the endpoint to the Proxmox address, for example https://pve01.example.org:8006/, "
                "without /api2/json.",
            )

    def check_proxmox_node(self) -> None:
        if self.blocked_by("proxmox-node", "var-file", "proxmox-api"):
            return
        node = str(self.tf.value("proxmox_node"))
        nodes = self.proxmox_list("proxmox-node", "/nodes")
        if nodes is None:
            return
        found = next((n for n in nodes if n.get("node") == node), None)
        names = ", ".join(sorted(str(n.get("node")) for n in nodes)) or "none visible"
        if found is None:
            self.fail(
                "proxmox-node",
                f"Node {node} (proxmox_node) is not in this Proxmox cluster (nodes: {names}).",
                f"Fix proxmox_node in {PLACEMENT} and let the request be approved again.",
            )
        elif found.get("status", "online") != "online":
            self.fail(
                "proxmox-node",
                f"Node {node} is {found.get('status')}.",
                "Bring the node online, or choose another node in " + PLACEMENT + ".",
            )
        else:
            self.ok("proxmox-node", f"Node {node} is online.")

    def check_template(self) -> None:
        if self.blocked_by("template", "proxmox-node"):
            return
        node = str(self.tf.value("proxmox_node"))
        try:
            vmid = int(self.tf.value("template_vm_id"))
        except (TypeError, ValueError):
            self.fail(
                "template",
                f"template_vm_id ({self.tf.value('template_vm_id')}) is not a number.",
                f"Fix template_vm_id in {PLACEMENT}.",
            )
            return
        resources = self.proxmox_list("template", "/cluster/resources?type=vm")
        if resources is None:
            return
        found = next((r for r in resources if str(r.get("vmid")) == str(vmid)), None)
        if found is None:
            self.fail(
                "template",
                f"VM ID {vmid} (template_vm_id) does not exist on Proxmox, or the token cannot see it.",
                f"Fix template_vm_id in {PLACEMENT}, or build the template (terraform/README.md, "
                f"'What must exist before the first apply'). If it exists, give the token VM.Audit on /vms/{vmid}.",
            )
            return
        label = f"{vmid} ({found.get('name', '?')})"
        if found.get("type", "qemu") != "qemu":
            self.fail(
                "template",
                f"{label} is a {found.get('type')} container, not a VM template.",
                f"Fix template_vm_id in {PLACEMENT}.",
            )
        elif not found.get("template"):
            self.fail(
                "template",
                f"VM {label} is a normal VM, not a template.",
                f"Convert it to a template in Proxmox, or fix template_vm_id in {PLACEMENT}.",
            )
        elif found.get("node") != node:
            self.fail(
                "template",
                f"Template {label} is on node {found.get('node')}, but proxmox_node is {node}. "
                "The clone is made on the template's node.",
                f"Set proxmox_node to {found.get('node')} in {PLACEMENT}, or move the template.",
            )
        else:
            self.ok("template", f"Template {label} is on node {node}.")

    def check_storage(self, name: str, variable: str) -> None:
        if self.blocked_by(name, "proxmox-node"):
            return
        node, storage = str(self.tf.value("proxmox_node")), str(self.tf.value(variable))
        storages = self.proxmox_list(name, f"/nodes/{urllib.parse.quote(node)}/storage")
        if storages is None:
            return
        found = next((s for s in storages if s.get("storage") == storage), None)
        names = ", ".join(sorted(str(s.get("storage")) for s in storages)) or "none visible"
        if found is None:
            self.fail(
                name,
                f"Storage {storage} ({variable}) does not exist on node {node}, or the token cannot "
                f"see it (storages: {names}).",
                f"Fix {variable} in {PLACEMENT}. If it exists, give the token Datastore.Audit on /storage/{storage}.",
            )
            return
        content = [c.strip() for c in str(found.get("content", "")).split(",") if c.strip()]
        if not found.get("active", 1) or found.get("enabled", 1) in (0, "0"):
            self.fail(
                name,
                f"Storage {storage} on node {node} is not active.",
                "Enable or mount it in Proxmox (Datacenter > Storage).",
            )
        elif "images" not in content:
            self.fail(
                name,
                f"Storage {storage} cannot hold VM disks (content: {', '.join(content) or 'none'}).",
                f"Add the 'Disk image' content type to {storage}, or pick another storage for {variable}.",
            )
        else:
            self.ok(name, f"Storage {storage} ({variable}) is on node {node}, active, and holds disk images.")

    # -- all -----------------------------------------------------------------

    def run(self) -> list[Result]:
        self.check_terraform()
        self.check_netbox_env()
        self.check_netbox_api()
        self.check_netbox_vms()
        self.check_netbox_prefixes()
        self.check_var_file()
        self.check_proxmox_settings()
        self.check_proxmox_api()
        self.check_proxmox_node()
        self.check_template()
        self.check_storage("storage", "datastore_id")
        cloudinit = self.tf.value("cloudinit_datastore_id")
        if cloudinit and cloudinit != self.tf.value("datastore_id"):
            self.check_storage("cloudinit-storage", "cloudinit_datastore_id")
        return self.results


###############################################################################
# CLI
###############################################################################


def format_result(result: Result) -> str:
    line = f"{'OK' if result.ok else 'FAIL':<5} {result.name:<18} {result.message}"
    return line if result.ok else f"{line} Fix: {result.fix}"


def main(argv: list[str] | None = None, environ=None) -> int:
    environ = os.environ if environ is None else environ
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--var-file",
        type=Path,
        default=DEFAULT_VAR_FILE,
        help="the VM's terraform.tfvars (default: terraform/terraform.tfvars)",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="seconds to wait for each answer from NetBox or Proxmox (default: 10)",
    )
    args = p.parse_args(argv)

    secrets = secret_values(
        {
            "REDACT_NETBOX_TOKEN": environ.get("NETBOX_TOKEN", ""),
            "REDACT_TF_NETBOX": environ.get("TF_VAR_netbox_api_token", ""),
            "REDACT_TF_PROXMOX": environ.get("TF_VAR_proxmox_api_token", ""),
        }
    )
    checker = Checker(environ, args.var_file, args.timeout)
    # Tokens written into the var file itself are redacted too.
    for name in ("netbox_api_token", "proxmox_api_token"):
        value = checker.tf.file_values.get(name)
        if value:
            secrets = sorted(set(secrets) | set(secret_values({"REDACT_X": str(value)})), key=len, reverse=True)

    results = checker.run()
    for result in results:
        print(redact(format_result(result), secrets))
    failed = sum(not r.ok for r in results)
    blocked = sum(r.blocked for r in results)
    if failed:
        note = f" ({blocked} of them not checked, because an earlier check failed)" if blocked else ""
        print(f"\n{failed} of {len(results)} checks failed{note}. Fix them before the first build.")
        return EXIT_FAIL
    print(f"\nAll {len(results)} checks passed. Nothing was changed.")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
