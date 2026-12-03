#!/usr/bin/env python3
"""Compare NetBox and Proxmox for the VMs that Terraform manages.

Two commands, so the NetBox and Proxmox tokens and the GitHub token are never
needed in the same step:

  check [--json FILE] [--insecure]
      Read NetBox and Proxmox and print one line per problem:

      - a VM in NetBox (managed_by = terraform) that is not in Proxmox;
      - a VM in Proxmox with the "terraform" tag that is not in NetBox;
      - a VM in both whose CPU, RAM, disk size or IP address differs;
      - a VM in both whose IP address is the same but whose prefix length
        differs (for example /24 in Proxmox, /32 in NetBox);
      - a VM managed by Terraform in NetBox whose Proxmox VM has lost the
        "terraform" tag (read from the VM's own config, not the cluster list);
      - a name used by more than one VM, so the two sides can't be matched.

      VMs are matched by name, the way Terraform names them on both sides.
      Only reads: GET requests, nothing is ever changed. With --json the
      report is also written to FILE, for the "issue" command.
      Needs NETBOX_URL, NETBOX_TOKEN, PROXMOX_ENDPOINT, PROXMOX_API_TOKEN.

  issue REPORT
      Keep one GitHub issue (label "vm-drift") that lists the problems in the
      report: open it, update it, or close it when there are none.
      Needs GITHUB_TOKEN and GITHUB_REPOSITORY. Never talks to NetBox or Proxmox.
      With SLACK_WEBHOOK_URL set, also send a Slack message when the list of
      problems changed since the last alert, and one "all clear" when it
      becomes empty (see slack_alert.py). Without it, nothing is sent and
      nothing is printed about Slack.

What is compared (the values Terraform sets on both sides):

  CPU   NetBox vcpus             Proxmox cores x sockets
  RAM   NetBox memory (MiB)      Proxmox memory (MiB)
  disk  NetBox disk (MiB)        Proxmox boot disk size
  IP    NetBox primary IPv4      Proxmox cloud-init ipconfig0 (address/prefix)

The Proxmox token needs only VM.Audit (the PVEAuditor role) and the NetBox
token only read access.

Exit codes: check: 0 = no drift, 1 = error (nothing is reported), 2 = drift
found. issue: 0 = done, 1 = error. Only the standard library is used.
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import os
import re
import sys
import urllib.parse
from pathlib import Path

import netbox_expired_vms as nbx
import slack_alert
from check_setup import Unreachable, http_get
from vm_expiry_issue import GitHub, GitHubError, ReportKind, SlackFailed, cell, sync_and_alert
from vm_resize import whole

TAG = "terraform"
KIND = ReportKind(
    "vm-drift", "<!-- drift-check-report -->", "fbca04", "Weekly report of differences between NetBox and Proxmox"
)
DISK_KEYS = re.compile(r"^(scsi|virtio|sata|ide)[0-9]+$")
FIELDS = ("cpu", "ram", "disk", "ip")
# The order of the rows in the issue. "ip_prefix" is reported instead of "ip"
# when only the prefix length differs.
ROW_ORDER = (*FIELDS, "ip_prefix")
FIELD_LABELS = {"cpu": "CPU", "ram": "RAM", "disk": "Disk size", "ip": "IP address", "ip_prefix": "IP prefix length"}

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DRIFT = 2


class ProxmoxError(Exception):
    pass


class ReportError(Exception):
    pass


###############################################################################
# Proxmox (GET only)
###############################################################################


class Proxmox:
    def __init__(self, endpoint: str, token: str, insecure: bool = False, timeout: float = 30.0):
        self.base = endpoint.rstrip("/")
        if self.base.endswith("/api2/json"):
            self.base = self.base[: -len("/api2/json")]
        self.token = token
        self.insecure = insecure
        self.timeout = timeout

    def get(self, path: str):
        # Only the path goes into error messages: the host is a secret in CI.
        try:
            resp = http_get(
                f"{self.base}/api2/json{path}",
                {"Authorization": f"PVEAPIToken={self.token}"},
                self.timeout,
                insecure=self.insecure,
            )
        except Unreachable as e:
            raise ProxmoxError(f"GET {path.split('?')[0]} -> {e}") from e
        data = resp.json()
        if resp.status != 200 or not isinstance(data, dict) or "data" not in data:
            raise ProxmoxError(f"GET {path.split('?')[0]} -> HTTP {resp.status} {resp.detail()}")
        return data["data"]

    def vms(self) -> list[dict]:
        """Every QEMU VM in the cluster, without templates."""
        data = self.get("/cluster/resources?type=vm")
        if not isinstance(data, list):
            raise ProxmoxError("GET /cluster/resources -> not a list")
        return [r for r in data if r.get("type") == "qemu" and not r.get("template")]

    def config(self, node: str, vmid: int) -> dict:
        path = f"/nodes/{urllib.parse.quote(str(node), safe='')}/qemu/{int(vmid)}/config"
        data = self.get(path)
        if not isinstance(data, dict):
            raise ProxmoxError(f"GET {path} -> not an object")
        return data


def tags(value) -> set[str]:
    """Proxmox tags: "expires-2026-12-30;terraform" (also "," or " " separated)."""
    return {t.strip().lower() for t in re.split(r"[;, ]+", str(value or "")) if t.strip()}


###############################################################################
# The values on each side
###############################################################################


def size_mib(text: str) -> float | None:
    """A Proxmox size such as 40G, 512M, 1T or 1048576 (bytes) in MiB."""
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?)\s*", str(text or ""), re.I)
    if not match:
        return None
    factor = {"": 1 / 1024 / 1024, "K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}[match.group(2).upper()]
    return float(match.group(1)) * factor


def boot_disk(config: dict) -> str | None:
    """The config key of the boot disk, e.g. scsi0. CD-ROMs and the cloud-init drive don't count."""

    def is_disk(key):
        value = str(config.get(key) or "")
        return bool(DISK_KEYS.match(key)) and value and "media=cdrom" not in value and "cloudinit" not in value

    order = re.search(r"order=([^,]+)", str(config.get("boot") or ""))
    candidates = order.group(1).split(";") if order else []
    candidates += [str(config.get("bootdisk") or "")]
    candidates += sorted(k for k in config if DISK_KEYS.match(k))
    return next((k for k in candidates if k and is_disk(k)), None)


def proxmox_values(config: dict) -> dict:
    cores = whole(config.get("cores", 1))
    sockets = whole(config.get("sockets", 1))
    memory = re.search(r"(?:^|current=)([0-9]+)", str(config.get("memory", 512)))
    disk_key = boot_disk(config)
    size = re.search(r"(?:^|,)size=([^,]+)", str(config.get(disk_key) or "")) if disk_key else None
    ip = re.search(r"(?:^|,)ip=([^,]+)", str(config.get("ipconfig0") or ""))
    return {
        "cpu": cores * sockets if cores is not None and sockets is not None else None,
        "ram": int(memory.group(1)) if memory else None,
        "disk": size_mib(size.group(1)) if size else None,
        "ip": ip.group(1) if ip else None,
    }


def netbox_values(vm: dict) -> dict:
    primary = vm.get("primary_ip4") or vm.get("primary_ip") or {}
    disk = whole(vm.get("disk"))
    return {
        "cpu": whole(vm.get("vcpus")),
        "ram": whole(vm.get("memory")),
        "disk": float(disk) if disk is not None else None,
        "ip": primary.get("address") if isinstance(primary, dict) else None,
    }


def same(field: str, a, b) -> bool:
    if field == "ip" and a is not None and b is not None:
        try:
            return ipaddress.ip_interface(a) == ipaddress.ip_interface(b)
        except ValueError:
            return a == b
    return a == b


def prefix_only(a, b) -> bool:
    """True if a and b are the same address with a different prefix length."""
    try:
        x, y = ipaddress.ip_interface(a), ipaddress.ip_interface(b)
    except (TypeError, ValueError):
        return False
    return x.ip == y.ip and x.network.prefixlen != y.network.prefixlen


def show(field: str, value) -> str:
    if value is None:
        return "none"
    if field in ("ram", "disk"):
        if float(value) % 1024 == 0:
            return f"{float(value) / 1024:g} GiB"
        return f"{float(value):g} MiB"
    return str(value)


###############################################################################
# The comparison
###############################################################################


def problem(vm: str, kind: str, message: str, **extra) -> dict:
    return {"vm": vm, "kind": kind, "message": f"{vm}: {message}", **extra}


def compare(netbox_vms: list[dict], proxmox_vms: list[dict], config_of) -> list[dict]:
    """All problems, sorted by VM name. config_of(pve_vm) returns the VM's Proxmox config."""
    nb_by_name: dict[str, list[dict]] = {}
    for vm in netbox_vms:
        # Double check: never compare a VM the server filter should have excluded.
        if (vm.get("custom_fields") or {}).get("managed_by") == TAG:
            nb_by_name.setdefault(str(vm.get("name")), []).append(vm)
    pve_by_name: dict[str, list[dict]] = {}
    for vm in proxmox_vms:
        pve_by_name.setdefault(str(vm.get("name")), []).append(vm)

    found: list[dict] = []
    for name in sorted(
        set(nb_by_name) | {n for n, vms in pve_by_name.items() if any(TAG in tags(v.get("tags")) for v in vms)}
    ):
        nb, pve = nb_by_name.get(name, []), pve_by_name.get(name, [])
        if len(nb) > 1:
            listed = ", ".join(str(v.get("id")) for v in nb)
            found.append(
                problem(
                    name,
                    "duplicate",
                    f"{len(nb)} Terraform-managed VMs with this name in NetBox (id {listed}), "
                    "so they can't be compared",
                )
            )
            continue
        if len(pve) > 1:
            listed = ", ".join(f"{v.get('vmid')} on {v.get('node')}" for v in pve)
            found.append(
                problem(
                    name,
                    "duplicate",
                    f"{len(pve)} VMs with this name in Proxmox (vmid {listed}), so they can't be compared",
                )
            )
            continue
        if nb and not pve:
            found.append(
                problem(
                    name,
                    "missing_in_proxmox",
                    f"in NetBox (id {nb[0].get('id')}) but not in Proxmox",
                    netbox_id=nb[0].get("id"),
                )
            )
            continue
        if pve and not nb:
            found.append(
                problem(
                    name,
                    "missing_in_netbox",
                    f"in Proxmox (vmid {pve[0].get('vmid')} on {pve[0].get('node')}) with the "
                    f"{TAG} tag but not in NetBox",
                    vmid=pve[0].get("vmid"),
                    node=pve[0].get("node"),
                )
            )
            continue
        nb_vm, pve_vm = nb[0], pve[0]
        ids = {"netbox_id": nb_vm.get("id"), "vmid": pve_vm.get("vmid"), "node": pve_vm.get("node")}
        config = config_of(pve_vm)
        # The VM's own config, not the cluster list: Proxmox drops the "tags"
        # key from the config when the last tag is removed, and the cluster
        # list is a cache that can lag behind.
        if TAG not in tags(config.get("tags")):
            found.append(
                problem(
                    name,
                    "tag",
                    f"in Proxmox (vmid {pve_vm.get('vmid')}) without the {TAG} tag, but managed by Terraform in NetBox",
                    **ids,
                )
            )
        nb_values, pve_values = netbox_values(nb_vm), proxmox_values(config)
        for field in FIELDS:
            a, b = nb_values[field], pve_values[field]
            if same(field, a, b):
                continue
            if field == "ip" and prefix_only(a, b):
                x, y = ipaddress.ip_interface(a), ipaddress.ip_interface(b)
                found.append(
                    problem(
                        name,
                        "differs",
                        f"ip prefix length differs for {x.ip}: "
                        f"NetBox /{x.network.prefixlen}, Proxmox /{y.network.prefixlen}",
                        field="ip_prefix",
                        netbox=f"/{x.network.prefixlen}",
                        proxmox=f"/{y.network.prefixlen}",
                        address=str(x.ip),
                        **ids,
                    )
                )
                continue
            a, b = show(field, a), show(field, b)
            found.append(
                problem(
                    name,
                    "differs",
                    f"{field} differs: NetBox {a}, Proxmox {b}",
                    field=field,
                    netbox=a,
                    proxmox=b,
                    **ids,
                )
            )
    return found


def cmd_check(args: argparse.Namespace) -> int:
    env = {n: os.environ.get(n, "") for n in ("NETBOX_URL", "NETBOX_TOKEN", "PROXMOX_ENDPOINT", "PROXMOX_API_TOKEN")}
    missing = [n for n, v in env.items() if not v]
    if missing:
        print(f"error: {', '.join(missing)} must be set", file=sys.stderr)
        return EXIT_ERROR
    nb = nbx.NetBox(env["NETBOX_URL"], env["NETBOX_TOKEN"])
    pve = Proxmox(env["PROXMOX_ENDPOINT"], env["PROXMOX_API_TOKEN"], insecure=args.insecure)
    try:
        netbox_vms, proxmox_vms = nb.managed_vms(), pve.vms()
        problems = compare(netbox_vms, proxmox_vms, lambda v: pve.config(v["node"], v["vmid"]))
    except (nbx.NetBoxError, ProxmoxError) as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR

    today = args.today or dt.datetime.now(dt.timezone.utc).date()
    report = {
        "today": today.isoformat(),
        "netbox_vms": len(netbox_vms),
        "proxmox_vms": len(proxmox_vms),
        "problems": problems,
    }
    if args.json:
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for p in problems:
        print(p["message"])
    print(
        f"{len(problems)} problem(s). Compared {len(netbox_vms)} Terraform-managed VM(s) in NetBox with "
        f"{len(proxmox_vms)} VM(s) in Proxmox. Nothing was changed.",
        file=sys.stderr,
    )
    return EXIT_DRIFT if problems else EXIT_OK


###############################################################################
# The report issue
###############################################################################


def load_report(path: Path) -> dict:
    """A malformed report is an error, never "no drift"."""
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ReportError(f"{path}: {e}") from e
    if not isinstance(report, dict) or not isinstance(report.get("problems"), list):
        raise ReportError(f"{path}: not a drift_check.py check --json report")
    try:
        dt.date.fromisoformat(report.get("today", ""))
    except (TypeError, ValueError) as e:
        raise ReportError(f"{path}: 'today' must be a YYYY-MM-DD date") from e
    for p in report["problems"]:
        if not isinstance(p, dict) or not p.get("vm") or not p.get("kind") or not p.get("message"):
            raise ReportError(f"{path}: every problem needs a vm, a kind and a message")
    return report


WHAT = {
    "missing_in_proxmox": "In NetBox, not in Proxmox",
    "missing_in_netbox": "In Proxmox, not in NetBox",
    "tag": "Terraform tag missing in Proxmox",
    "duplicate": "Name used twice",
}


def render_title(report: dict) -> str:
    n = len(report["problems"])
    return f"VM drift: {n} problem{'s' if n != 1 else ''} between NetBox and Proxmox"


def render_body(report: dict, run_url: str | None = None) -> str:
    lines = [
        KIND.marker,
        f"NetBox and Proxmox disagree about these Terraform-managed VMs, as of **{report['today']}** "
        f"({report.get('netbox_vms', '?')} VMs in NetBox, {report.get('proxmox_vms', '?')} in Proxmox).",
        "",
        "| VM | Problem | NetBox | Proxmox |",
        "|---|---|---|---|",
    ]
    for p in sorted(
        report["problems"],
        key=lambda p: (str(p["vm"]), ROW_ORDER.index(p["field"]) if p.get("field") in ROW_ORDER else -1),
    ):
        if p["kind"] == "differs":
            what = f"{FIELD_LABELS.get(p.get('field'), p.get('field'))} differs"
            a, b = cell(p.get("netbox")), cell(p.get("proxmox"))
        else:
            what = WHAT.get(p["kind"], p["kind"])
            a = cell(f"id {p['netbox_id']}") if p.get("netbox_id") is not None else "—"
            b = cell(f"vmid {p['vmid']} on {p.get('node')}") if p.get("vmid") is not None else "—"
            if p["kind"] == "duplicate":
                a, b = cell(p["message"].split(": ", 1)[-1]), "—"
        lines.append(f"| {cell(p['vm'])} | {what} | {a} | {b} |")
    lines += [
        "",
        "What to do for each kind of problem is in `docs/RUNBOOK.md`, section 11. Usually the fix is "
        "`terraform apply` with the VM's own `terraform.tfvars`, which puts Proxmox and NetBox back to what "
        "Terraform has in its state.",
        "",
        "This issue is updated every Monday by the `drift-check` workflow and closed when there is no drift. "
        "The check only reads: nothing was changed in NetBox or Proxmox.",
    ]
    if run_url:
        lines += ["", f"Last run: {run_url}"]
    return "\n".join(lines) + "\n"


def render_close_comment(report: dict) -> str:
    return (
        f"No drift between NetBox and Proxmox as of **{report['today']}**. Closing this report. "
        "A new one opens when drift is found."
    )


def cmd_issue(args: argparse.Namespace) -> int:
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("error: GITHUB_TOKEN and GITHUB_REPOSITORY must be set", file=sys.stderr)
        return EXIT_ERROR
    run_url = None
    if os.environ.get("GITHUB_SERVER_URL") and os.environ.get("GITHUB_RUN_ID"):
        run_url = f"{os.environ['GITHUB_SERVER_URL']}/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    try:
        report = load_report(args.report)
        gh = GitHub(os.environ.get("GITHUB_API_URL") or "https://api.github.com", repo, token)
        has_drift = bool(report["problems"])
        lines = sorted({str(p["message"]) for p in report["problems"]})
        for action in sync_and_alert(
            gh,
            KIND,
            title=render_title(report),
            body=render_body(report, run_url) if has_drift else None,
            close_comment=render_close_comment(report),
            nothing="no drift and no open report: nothing to do",
            items=[(slack_alert.item_id(line), line) for line in lines],
            what="VM drift",
            today=report["today"],
            slack_url=os.environ.get("SLACK_WEBHOOK_URL") or None,
        ):
            print(action)
    except SlackFailed as e:
        for action in e.actions:
            print(action)
        print(f"error: Slack alert not sent: {e}. It is sent again on the next run.", file=sys.stderr)
        return EXIT_ERROR
    except (ReportError, GitHubError) as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


###############################################################################
# CLI
###############################################################################


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("check", help="compare NetBox and Proxmox (reads only), one line per problem")
    c.add_argument("--json", type=Path, default=None, help="also write the report to this file")
    c.add_argument(
        "--insecure",
        action="store_true",
        help="don't verify Proxmox's TLS certificate (self-signed lab certificates only)",
    )
    c.add_argument(
        "--today",
        type=dt.date.fromisoformat,
        default=None,
        help="override today's date (YYYY-MM-DD) in the report, for testing",
    )
    i = sub.add_parser("issue", help="open, update or close the drift report issue (writes to GitHub)")
    i.add_argument("report", type=Path, help="the file written by check --json")
    args = p.parse_args(argv)
    return cmd_check(args) if args.command == "check" else cmd_issue(args)


if __name__ == "__main__":
    sys.exit(main())
