#!/usr/bin/env python3
"""List NetBox VMs whose ``expires_at`` custom field is in the past.

This is the first step of the cleanup job in ``strong-case.md`` section 4.6.

By default the script runs in **dry-run** mode: it only reads NetBox and
prints the expired VMs. Nothing is changed.

With ``--execute`` it also sets the status of each expired VM to
``decommissioning`` in NetBox. That is a marker, not a delete: the VM stays in
Proxmox and NetBox, and the IP stays assigned. The actual removal is still
``terraform destroy`` in the VM's own project, so state stays correct.

Only VMs with ``managed_by = terraform`` are considered, so hand-built VMs are
never touched. A VM that expires today is not expired yet; it is expired from
the next day on.

Configuration comes from the environment:

    NETBOX_URL    e.g. https://netbox.example.org
    NETBOX_TOKEN  NetBox API token (read is enough for dry-run)

Exit codes: 0 = no expired VMs, 1 = error, 2 = expired VMs were found.
Only the standard library is used, so the cron host needs no pip install.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

VM_PATH = "/api/virtualization/virtual-machines/"
DECOMMISSION_STATUS = "decommissioning"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_EXPIRED_FOUND = 2


class NetBoxError(Exception):
    pass


class NetBox:
    def __init__(self, url: str, token: str, timeout: float = 30.0):
        self.base = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, url: str, body: dict | None = None) -> dict:
        # NetBox 4.5+ v2 tokens ("nbt_...") use Bearer; older tokens use Token.
        scheme = "Bearer" if self.token.startswith("nbt_") else "Token"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"{scheme} {self.token}")
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            raise NetBoxError(f"{method} {url} -> HTTP {e.code}: {detail}") from e
        except urllib.error.URLError as e:
            raise NetBoxError(f"{method} {url} -> {e.reason}") from e

    def managed_vms(self) -> list[dict]:
        """All VMs with managed_by=terraform, following pagination."""
        query = urllib.parse.urlencode({"cf_managed_by": "terraform", "limit": 100})
        url: str | None = f"{self.base}{VM_PATH}?{query}"
        vms: list[dict] = []
        while url:
            page = self._request("GET", url)
            vms.extend(page.get("results", []))
            url = page.get("next")
        return vms

    def set_status(self, vm_id: int, status: str) -> dict:
        return self._request("PATCH", f"{self.base}{VM_PATH}{vm_id}/", {"status": status})


def parse_date(value) -> dt.date | None:
    """Accept 'YYYY-MM-DD' (what Terraform writes) or a full ISO datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    try:
        return dt.date.fromisoformat(value[:10])
    except ValueError:
        return None


def find_expired(vms: list[dict], today: dt.date) -> tuple[list[dict], list[dict]]:
    """Split VMs into (expired, unparseable). VMs not yet expired are dropped.

    Client-side filtering on purpose: it works the same whether expires_at is a
    date or a text custom field, and lets us report VMs with a bad value.
    """
    expired, invalid = [], []
    for vm in vms:
        cf = vm.get("custom_fields") or {}
        # Double check: never act on a VM the server filter should have excluded.
        if cf.get("managed_by") != "terraform":
            continue
        expires = parse_date(cf.get("expires_at"))
        if expires is None:
            invalid.append(vm)
        elif expires < today:
            expired.append({**vm, "_expires": expires})
    expired.sort(key=lambda v: (v["_expires"], v.get("name", "")))
    return expired, invalid


def status_value(vm: dict) -> str:
    status = vm.get("status")
    if isinstance(status, dict):
        return status.get("value", "")
    return status or ""


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--execute",
        action="store_true",
        help=f"set expired VMs to status '{DECOMMISSION_STATUS}' (default: dry-run, change nothing)",
    )
    p.add_argument(
        "--today",
        type=dt.date.fromisoformat,
        default=None,
        help="override today's date (YYYY-MM-DD), for testing",
    )
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    url = os.environ.get("NETBOX_URL")
    token = os.environ.get("NETBOX_TOKEN")
    if not url or not token:
        print("error: NETBOX_URL and NETBOX_TOKEN must be set", file=sys.stderr)
        return EXIT_ERROR

    today = args.today or dt.date.today()
    nb = NetBox(url, token)
    try:
        expired, invalid = find_expired(nb.managed_vms(), today)
    except NetBoxError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR

    for vm in invalid:
        print(
            f"warning: VM {vm.get('name')!r} (id {vm.get('id')}) has an invalid "
            f"expires_at: {(vm.get('custom_fields') or {}).get('expires_at')!r}",
            file=sys.stderr,
        )

    mode = "execute" if args.execute else "dry-run"
    changed, failed = [], []
    if args.execute:
        for vm in expired:
            if status_value(vm) == DECOMMISSION_STATUS:
                continue
            try:
                nb.set_status(vm["id"], DECOMMISSION_STATUS)
                changed.append(vm["id"])
            except NetBoxError as e:
                print(f"error: {e}", file=sys.stderr)
                failed.append(vm["id"])

    rows = [
        {
            "id": vm.get("id"),
            "name": vm.get("name"),
            "expires_at": vm["_expires"].isoformat(),
            "days_overdue": (today - vm["_expires"]).days,
            "requester": (vm.get("custom_fields") or {}).get("requester"),
            "status": DECOMMISSION_STATUS if vm.get("id") in changed else status_value(vm),
        }
        for vm in expired
    ]

    if args.json:
        print(
            json.dumps(
                {"mode": mode, "today": today.isoformat(), "expired": rows, "changed": changed, "failed": failed},
                indent=2,
            )
        )
    else:
        print(f"[{mode}] {len(rows)} expired VM(s) as of {today.isoformat()}")
        for r in rows:
            action = ""
            if args.execute:
                action = (
                    " -> FAILED"
                    if r["id"] in failed
                    else (f" -> {DECOMMISSION_STATUS}" if r["id"] in changed else " (already marked)")
                )
            elif r["status"] != DECOMMISSION_STATUS:
                action = f" (would set {DECOMMISSION_STATUS})"
            print(
                f"  {r['name']}  id={r['id']}  expires_at={r['expires_at']}  "
                f"overdue={r['days_overdue']}d  requester={r['requester']}  "
                f"status={r['status']}{action}"
            )
        if not args.execute and rows:
            print("Dry-run: nothing was changed. Use --execute to mark them.")

    if failed:
        return EXIT_ERROR
    return EXIT_EXPIRED_FOUND if rows else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
