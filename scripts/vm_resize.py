#!/usr/bin/env python3
"""Check a VM resize request and write the new terraform.tfvars for the VM.

Run by the vm-resize workflow when the label ``resize-approved`` is added to a
``vm-resize`` issue (form .github/ISSUE_TEMPLATE/vm-resize.yml). The argument
is the event file ($GITHUB_EVENT_PATH).

1. The person who added the label must be in VM_APPROVERS and must not be the
   person who opened the resize issue.
2. The issue gives the VM name, the new CPU, RAM and disk, and a reason. The
   sizes must be within the same limits as a new request (vm_request.py).
3. The VM must exist in NetBox and have managed_by = terraform.
4. The disk must not shrink: Proxmox can grow a disk, never shrink it. A
   request that changes nothing is refused too.
5. Everything else in the tfvars comes from the VM's NetBox record, the same
   record Terraform wrote: owner, purpose, ticket, created_at and expires_at
   (so an extension made with vm_extend.py is kept), and the VLAN, found from
   the VM's primary IP. The VM must not have expired.

On success it writes the tfvars (-o) and a short markdown text for the plan
comment (--about), and changes nothing. If the request is refused, it
comments why on the issue and removes the ``resize-approved`` label.

Configuration from the environment:

    GITHUB_TOKEN, GITHUB_REPOSITORY, GITHUB_API_URL (optional)
    NETBOX_URL, NETBOX_TOKEN  a read-only NetBox token is enough
    VM_APPROVERS              the seniors

Exit codes: 0 = tfvars written, 1 = error, 2 = refused (the comment says why).
Only the standard library is used.
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import os
import sys
import urllib.parse
from pathlib import Path

import netbox_expired_vms as nbx
import vm_request as req
from expiry_warning import Issues
from vm_expiry_issue import GitHubError, cell
from vm_extend import Refused, check_approver

REQUEST_LABEL = "vm-resize"
APPROVED_LABEL = "resize-approved"

# Issue form heading -> field. A test checks these against .github/ISSUE_TEMPLATE/vm-resize.yml.
RESIZE_FIELDS = {
    "VM name": "name",
    "New CPU cores": "cpu",
    "New RAM (GiB)": "ram_gb",
    "New disk (GiB)": "disk_gb",
    "Reason": "reason",
}
SIZE_FIELDS = {"cpu": "CPU cores", "ram_gb": "RAM (GiB)", "disk_gb": "Disk (GiB)"}

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REFUSED = 2


###############################################################################
# NetBox
###############################################################################


class NetBox(nbx.NetBox):
    def vms_by_name(self, name: str) -> list[dict]:
        query = urllib.parse.urlencode({"name": name, "limit": 100})
        url: str | None = f"{self.base}{nbx.VM_PATH}?{query}"
        vms: list[dict] = []
        while url:
            page = self._request("GET", url)
            vms.extend(page.get("results", []))
            url = page.get("next")
        return [v for v in vms if v.get("name") == name]


def find_vm(nb: NetBox, name: str) -> dict:
    vms = nb.vms_by_name(name)
    if not vms:
        raise Refused(f"there is no VM named {cell(name)} in NetBox")
    managed = [v for v in vms if (v.get("custom_fields") or {}).get("managed_by") == "terraform"]
    if not managed:
        raise Refused(
            f"the VM {cell(name)} is not managed by Terraform (NetBox custom field "
            "`managed_by` is not `terraform`), so it cannot be resized with this workflow"
        )
    if len(managed) > 1:
        raise Refused(f"NetBox has {len(managed)} Terraform-managed VMs named {cell(name)}. NOC must check NetBox")
    return managed[0]


def whole(value) -> int | None:
    """A NetBox number (vcpus can be "2.00" or 2.0) as an int, or None."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() and number >= 0 else None


def vlan_of(vm: dict, config: dict) -> int:
    """The VLAN whose prefix holds the VM's primary IPv4 address."""
    address = ((vm.get("primary_ip4") or vm.get("primary_ip") or {}) or {}).get("address")
    no_address = "the VM has no primary IPv4 address in NetBox, so its VLAN is not known. NOC must check NetBox"
    if address is None:
        raise Refused(no_address)
    try:
        ip = ipaddress.ip_interface(address).ip
    except ValueError:
        raise Refused(no_address) from None
    for vlan, info in sorted(config["vlans"].items()):
        if ip in ipaddress.ip_network(info["netbox_prefix"], strict=False):
            return vlan
    raise Refused(f"the VM's IP {ip} is in none of the VLANs in scripts/vm_request_config.json")


###############################################################################
# The checks
###############################################################################


def parse_request(body: str) -> dict:
    try:
        return req.parse_issue_body(body, RESIZE_FIELDS)
    except req.UsageError as e:
        raise Refused(str(e).replace("issue body: ", "the issue ")) from None


def check_sizes(raw: dict) -> tuple[dict, str]:
    """The new sizes and the reason, with the limits of vm_request.py. All problems at once."""
    errors, sizes = [], {}
    for field, (low, high) in req.LIMITS.items():
        label = SIZE_FIELDS[field]
        value = raw.get(field)
        number = req._whole_number(value) if value not in (None, "") else None
        if value in (None, ""):
            errors.append(f"{label}: missing")
        elif number is None:
            errors.append(f"{label}: {cell(value)} must be a whole number")
        elif not low <= number <= high:
            errors.append(f"{label}: {number} must be from {low} to {high}")
        else:
            sizes[field] = number
    reason = " ".join(str(raw.get("reason") or "").split())
    if not reason:
        errors.append("Reason: missing")
    elif len(reason) > req.MAX_REASON:
        errors.append(f"Reason: {len(reason)} characters, at most {req.MAX_REASON} allowed")
    if errors:
        raise Refused("the new size is not valid:\n" + "\n".join(f"- {e}" for e in errors))
    return sizes, reason


def current_sizes(vm: dict) -> dict:
    """The size in NetBox, in the request's units. RAM and disk are MiB in NetBox 4."""
    cpu, memory, disk = whole(vm.get("vcpus")), whole(vm.get("memory")), whole(vm.get("disk"))
    if disk is None:
        raise Refused("NetBox has no disk size for the VM, so a shrink cannot be ruled out. NOC must check NetBox")
    return {"cpu": cpu, "ram_mb": memory, "disk_mb": disk}


def check_change(new: dict, now: dict) -> None:
    new_disk_mb = new["disk_gb"] * 1024
    if new_disk_mb < now["disk_mb"]:
        raise Refused(
            f"the disk cannot shrink: {new['disk_gb']} GiB is smaller than the "
            f"{now['disk_mb'] / 1024:g} GiB it has now. Proxmox can only grow a disk. "
            f"Ask for {now['disk_mb'] / 1024:g} GiB or more"
        )
    if (new["cpu"], new["ram_gb"] * 1024, new_disk_mb) == (now["cpu"], now["ram_mb"], now["disk_mb"]):
        raise Refused("the new size is the same as the size the VM has now, so there is nothing to change")


def build_tfvars(vm: dict, sizes: dict, config: dict, today: dt.date) -> tuple[dict, list[str]]:
    """The tfvars values for the resized VM, and notes for the comment."""
    cf = vm.get("custom_fields") or {}
    expires = nbx.parse_date(cf.get("expires_at"))
    if expires is None:
        raise Refused("the VM has no valid `expires_at` in NetBox. NOC must fix it")
    if expires <= today:
        raise Refused(
            f"the VM expires on {expires}, which is not after today ({today}). "
            "Extend it first (`/extend <days>` on its request issue), then ask again"
        )
    raw = {
        "name": vm.get("name"),
        **sizes,
        "vlan": vlan_of(vm, config),
        "owner": cf.get("requester"),
        "reason": cf.get("purpose"),
        "expires_at": expires.isoformat(),
        "ticket": cf.get("ticket"),
    }
    clean, errors = req.check_request(raw, config, today)
    if errors:
        raise Refused(
            "the VM's NetBox record has values Terraform would not accept:\n"
            + "\n".join(f"- {cell(e)}" for e in errors)
            + "\n\nNOC must fix NetBox"
        )
    # Keep created_at, so NetBox keeps it too, if expires_at is still within
    # Terraform's 90 days of it. After an extension it may not be: then the
    # 90 days start today, like a new approval.
    notes = []
    created = nbx.parse_date(cf.get("created_at"))
    base = created if created is not None and 1 <= (expires - created).days <= req.MAX_TTL_DAYS else today
    if base != created:
        notes.append(
            f"`created_at` changes from {created or 'nothing'} to {today}, because `expires_at` "
            f"({expires}) is more than {req.MAX_TTL_DAYS} days after it. `expires_at` stays the same."
        )
    return req.tfvars_values(clean, config, base), notes


###############################################################################
# The comment text
###############################################################################


def render_about(
    vm: dict, now: dict, sizes: dict, reason: str, values: dict, notes: list[str], number: int, sender: str
) -> str:
    def gib(mb):
        return "—" if mb is None else f"{mb / 1024:g}"

    rows = [
        ("CPU cores", "—" if now["cpu"] is None else now["cpu"], sizes["cpu"]),
        ("RAM (GiB)", gib(now["ram_mb"]), sizes["ram_gb"]),
        ("Disk (GiB)", gib(now["disk_mb"]), sizes["disk_gb"]),
    ]
    lines = [
        f"**Resize of {cell(values['vm_name'])}**, approved by @{sender}. "
        f"NetBox VM ID {cell(vm.get('id'))}, ticket {cell(values['ticket'])}, owner {cell(values['requester'])}.",
        "",
        "| | Now (NetBox) | New |",
        "|---|---:|---:|",
        *[f"| {label} | {old} | {new}{' ✏️' if str(old) != str(new) else ''} |" for label, old, new in rows],
        "",
        f"Reason: {cell(reason)}",
        "",
        f"The new `terraform.tfvars` is the artifact `vm-resize-{number}` of the workflow run. "
        f"State key: `{req.state_key(values['vm_name'])}`. Nothing has been changed yet: "
        "NOC applies it as in `docs/RUNBOOK.md`, section 10.",
    ]
    for note in notes:
        lines += ["", f"Note: {note}"]
    return "\n".join(lines) + "\n"


def render_refusal(reason: str) -> str:
    reason = reason.strip()
    if "\n" not in reason and not reason.endswith("."):
        reason += "."
    return (
        f"The resize was **refused**: {reason}\n\n"
        "Nothing was planned or changed. Fix the issue if needed, then a senior adds the "
        f"`{APPROVED_LABEL}` label again.\n"
    )


###############################################################################
# The run
###############################################################################


def resize(event: dict, nb: NetBox | None, approvers: str | None, config: dict, today: dt.date) -> tuple[dict, str]:
    """Return (tfvars values, about text), or raise Refused."""
    issue = event["issue"]
    labels = {lb.get("name") for lb in issue.get("labels") or []}
    if REQUEST_LABEL not in labels or "pull_request" in issue:
        raise Refused(f"this is not a `{REQUEST_LABEL}` issue")
    sender = event["sender"]["login"]
    check_approver(
        sender, issue["user"]["login"], approvers, "a resize cannot be approved by the person who asked for it"
    )
    raw = parse_request(issue.get("body") or "")
    name = raw.get("name")
    if not isinstance(name, str) or not req.NAME_RE.fullmatch(name.strip()):
        raise Refused(f"VM name: {cell(name)} is not a valid VM name")
    name = name.strip()
    sizes, reason = check_sizes(raw)
    if nb is None:
        raise Refused(
            "the repository secrets NETBOX_URL and NETBOX_TOKEN are not both set, "
            "so the VM cannot be looked up in NetBox yet"
        )
    vm = find_vm(nb, name)
    now = current_sizes(vm)
    check_change(sizes, now)
    values, notes = build_tfvars(vm, sizes, config, today)
    return values, render_about(vm, now, sizes, reason, values, notes, int(issue["number"]), sender)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("event", type=Path, help="the GitHub issues event ($GITHUB_EVENT_PATH)")
    p.add_argument("-o", "--output", type=Path, required=True, help="where to write terraform.tfvars")
    p.add_argument("--about", type=Path, required=True, help="where to write the markdown for the plan comment")
    p.add_argument("--config", type=Path, default=req.DEFAULT_CONFIG)
    p.add_argument(
        "--today", type=dt.date.fromisoformat, default=None, help="override today's date (YYYY-MM-DD), for testing"
    )
    args = p.parse_args(argv)

    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("error: GITHUB_TOKEN and GITHUB_REPOSITORY must be set", file=sys.stderr)
        return EXIT_ERROR
    try:
        event = json.loads(args.event.read_text(encoding="utf-8"))
        number = int(event["issue"]["number"])
        event["issue"]["user"]["login"], event["sender"]["login"]  # both must exist
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"error: {args.event}: not a GitHub issues event: {e}", file=sys.stderr)
        return EXIT_ERROR
    if (event.get("label") or {}).get("name") != APPROVED_LABEL:
        print(f"error: the label is not {APPROVED_LABEL!r}", file=sys.stderr)
        return EXIT_ERROR
    try:
        config = req.load_config(args.config)
    except req.UsageError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR

    url, nb_token = os.environ.get("NETBOX_URL"), os.environ.get("NETBOX_TOKEN")
    nb = NetBox(url, nb_token) if url and nb_token else None
    today = args.today or dt.datetime.now(dt.timezone.utc).date()
    try:
        gh = Issues(os.environ.get("GITHUB_API_URL") or "https://api.github.com", repo, token)
        try:
            values, about = resize(event, nb, os.environ.get("VM_APPROVERS"), config, today)
        except Refused as e:
            body = render_refusal(str(e))
            gh.comment(number, body)
            gh.remove_label(number, APPROVED_LABEL)
            print(body)
            return EXIT_REFUSED
        except nbx.NetBoxError as e:
            print(f"error: {e}", file=sys.stderr)
            gh.comment(
                number,
                "The resize **failed**: NetBox could not be read. Nothing was planned or "
                f"changed. When NetBox works again, a senior adds the `{APPROVED_LABEL}` label again.\n",
            )
            gh.remove_label(number, APPROVED_LABEL)
            return EXIT_ERROR
    except GitHubError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR

    args.output.write_text(
        req.render_tfvars(values, f"issue #{number} and NetBox", "scripts/vm_resize.py"), encoding="utf-8"
    )
    args.about.write_text(about, encoding="utf-8")
    print(
        f"Resize of {values['vm_name']} is valid: {values['cpu_cores']} CPU, "
        f"{values['memory_mb'] // 1024} GiB RAM, {values['disk_gb']} GiB disk."
    )
    print(f"State key: {req.state_key(values['vm_name'])}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
