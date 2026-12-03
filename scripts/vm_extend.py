#!/usr/bin/env python3
"""Extend a VM: move its expires_at date in NetBox after a senior approved it.

Run by the vm-extend workflow when the label ``extend-approved`` is added to a
``vm-request`` issue. The only argument is the event file ($GITHUB_EVENT_PATH).

1. The person who added the label must be in VM_APPROVERS (comma-separated
   GitHub logins) and must not be the owner (the user who opened the issue).
2. The owner's newest comment with ``/extend <days>`` is the request, for
   example ``/extend 30``. Comments by anyone else are ignored. A comment
   written or edited after the label was added is not used: the senior
   approved what was there at that moment.
3. The VM is the one NetBox VM with managed_by = terraform and
   ticket = GH-<issue number>.
4. The new date is the current expires_at + days. It must be after today and
   at most 90 days from today (UTC).
5. Only then is the VM's expires_at custom field changed in NetBox. Nothing
   else is changed, and Proxmox is not touched.

Every run ends with one comment on the issue (done, or why it was refused)
and removes the ``extend-approved`` label, so the next extension needs a new
approval. Each /extend comment can be used once.

Configuration from the environment:

    GITHUB_TOKEN, GITHUB_REPOSITORY, GITHUB_API_URL (optional)
    NETBOX_URL, NETBOX_TOKEN  NetBox token that may change virtual machines
    VM_APPROVERS              the seniors

Exit codes: 0 = extended, 1 = error, 2 = refused (the comment says why).
Only the standard library is used.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.parse
from pathlib import Path

import netbox_expired_vms as nbx
from expiry_warning import EXTEND_LABEL, REQUEST_LABEL, Issues, bot_comment_with
from vm_expiry_issue import GitHubError, cell

MAX_DAYS_FROM_TODAY = 90
COMMAND_RE = re.compile(r"(?m)^[ \t]*/extend\b(.*)$")
DAYS_RE = re.compile(r"^[ \t]*([0-9]{1,4})[ \t]*$")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REFUSED = 2


class Refused(Exception):
    """The extension is not allowed. The message is shown on the issue."""


def done_marker(comment_id) -> str:
    return f"<!-- vm-extend done comment={comment_id} -->"


def parse_time(value) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


###############################################################################
# The checks
###############################################################################


def check_approver(
    sender: str,
    owner: str,
    approvers: str | None,
    self_approval: str = "an extension cannot be approved by the owner of the VM",
) -> None:
    """Refuse unless sender is in VM_APPROVERS and is not owner. Also used by vm_resize.py."""
    allowed = {a.strip().lower() for a in (approvers or "").split(",") if a.strip()}
    if not allowed:
        raise Refused("the repository variable VM_APPROVERS is not set, so nobody can approve yet")
    if sender.lower() not in allowed:
        raise Refused(f"@{sender} is not in VM_APPROVERS")
    if sender.lower() == owner.lower():
        raise Refused(self_approval)


def find_command(comments: list[dict], owner: str, approved_at: dt.datetime | None) -> tuple[dict, int]:
    """The owner's newest /extend comment and its number of days."""
    mine = [
        c
        for c in comments
        if ((c.get("user") or {}).get("login") or "").lower() == owner.lower()
        and COMMAND_RE.search(c.get("body") or "")
    ]
    if approved_at is not None:
        mine = [c for c in mine if (parse_time(c.get("created_at")) or approved_at) <= approved_at]
    if not mine:
        raise Refused(
            f"no `/extend <days>` comment by the owner @{owner} was found. "
            "The owner comments for example `/extend 30`, then a senior adds the label again"
        )
    comment = max(mine, key=lambda c: (c.get("created_at") or "", c.get("id") or 0))
    edited = parse_time(comment.get("updated_at"))
    if approved_at is not None and edited is not None and edited > approved_at:
        raise Refused(
            "the `/extend` comment was edited after the label was added. "
            "A senior must add the label again to approve the new text"
        )
    command = COMMAND_RE.search(comment["body"])
    assert command is not None  # find_command keeps only comments that match COMMAND_RE
    args = command.group(1)
    match = DAYS_RE.fullmatch(args)
    if not match or not 1 <= int(match.group(1)) <= MAX_DAYS_FROM_TODAY:
        # Shown in a code span: no backticks, one line, short.
        shown = " ".join(("/extend " + args).split()).replace("`", "'")[:40]
        raise Refused(
            f"`{shown}` is not valid. Use a whole number of days from 1 to "
            f"{MAX_DAYS_FROM_TODAY}, for example `/extend 30`"
        )
    return comment, int(match.group(1))


def new_date(current: dt.date, days: int, today: dt.date) -> dt.date:
    date = current + dt.timedelta(days=days)
    latest = today + dt.timedelta(days=MAX_DAYS_FROM_TODAY)
    if date <= today:
        raise Refused(f"{current} + {days} days is {date}, which is not after today ({today})")
    if date > latest:
        raise Refused(
            f"{current} + {days} days is {date}, {(date - today).days} days from today. "
            f"At most {MAX_DAYS_FROM_TODAY} days from today are allowed (latest {latest})"
        )
    return date


###############################################################################
# NetBox
###############################################################################


class NetBox(nbx.NetBox):
    def vms_by_ticket(self, ticket: str) -> list[dict]:
        query = urllib.parse.urlencode({"cf_managed_by": "terraform", "cf_ticket": ticket, "limit": 100})
        url: str | None = f"{self.base}{nbx.VM_PATH}?{query}"
        vms: list[dict] = []
        while url:
            page = self._request("GET", url)
            vms.extend(page.get("results", []))
            url = page.get("next")
        # Double check: never act on a VM the server filter should have excluded.
        return [
            v
            for v in vms
            if (v.get("custom_fields") or {}).get("ticket") == ticket
            and (v.get("custom_fields") or {}).get("managed_by") == "terraform"
        ]

    def set_expires_at(self, vm_id: int, date: dt.date) -> dict:
        # NetBox merges custom_fields on PATCH: the other fields are kept.
        return self._request(
            "PATCH", f"{self.base}{nbx.VM_PATH}{vm_id}/", {"custom_fields": {"expires_at": date.isoformat()}}
        )


def find_vm(nb: NetBox, ticket: str) -> dict:
    vms = nb.vms_by_ticket(ticket)
    if len(vms) != 1:
        raise Refused(
            f"NetBox has {len(vms)} Terraform-managed VMs with ticket `{ticket}`, "
            "so it is not clear which one to extend. NOC must check NetBox"
        )
    return vms[0]


###############################################################################
# The run
###############################################################################


def extend(event: dict, gh: Issues, nb: NetBox | None, approvers: str | None, today: dt.date) -> tuple[int, str]:
    """Do the checks and the update. Returns (exit code, comment for the issue)."""
    issue = event["issue"]
    number = int(issue["number"])
    owner = issue["user"]["login"]
    sender = event["sender"]["login"]
    try:
        labels = {lb.get("name") for lb in issue.get("labels") or []}
        if REQUEST_LABEL not in labels or "pull_request" in issue:
            raise Refused(f"this is not a `{REQUEST_LABEL}` issue")
        check_approver(sender, owner, approvers)
        comments = gh.comments(number)
        comment, days = find_command(comments, owner, parse_time(issue.get("updated_at")))
        if bot_comment_with(comments, done_marker(comment["id"])):
            raise Refused(
                "that `/extend` comment was already used for an extension. "
                "The owner posts a new `/extend <days>` comment first"
            )
        if nb is None:
            raise Refused(
                "the repository secrets NETBOX_URL and NETBOX_WRITE_TOKEN are not both set, "
                "so NetBox cannot be changed yet"
            )
        ticket = f"GH-{number}"
        vm = find_vm(nb, ticket)
        current = nbx.parse_date((vm.get("custom_fields") or {}).get("expires_at"))
        if current is None:
            raise Refused(f"the VM {cell(vm.get('name'))} has no valid `expires_at` in NetBox. NOC must fix it")
        date = new_date(current, days, today)
        nb.set_expires_at(vm["id"], date)
    except Refused as e:
        return EXIT_REFUSED, (f"The extension was **refused**: {e}. Nothing was changed.")
    except nbx.NetBoxError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR, (
            "The extension **failed**: NetBox could not be read or changed. "
            "Nothing was changed. When NetBox works again, a senior adds the label again."
        )
    return EXIT_OK, "\n".join(
        [
            done_marker(comment["id"]),
            f"Extended {cell(vm.get('name'))}: `expires_at` is now **{date}** "
            f"(was {current}, +{days} days), approved by @{sender}.",
            "",
            "Only NetBox was changed. The Proxmox tag still shows the old date, and the VM's "
            "`terraform.tfvars` still has the old `ttl_days`: do not run `terraform apply` with "
            "the old file (see docs/RUNBOOK.md, section 8).",
        ]
    ) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("event", type=Path, help="the GitHub issues event ($GITHUB_EVENT_PATH)")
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
    if (event.get("label") or {}).get("name") != EXTEND_LABEL:
        print(f"Label is not {EXTEND_LABEL!r}: nothing to do.")
        return EXIT_OK

    url, nb_token = os.environ.get("NETBOX_URL"), os.environ.get("NETBOX_TOKEN")
    nb = NetBox(url, nb_token) if url and nb_token else None
    today = args.today or dt.datetime.now(dt.timezone.utc).date()
    try:
        gh = Issues(os.environ.get("GITHUB_API_URL") or "https://api.github.com", repo, token)
        code, body = extend(event, gh, nb, os.environ.get("VM_APPROVERS"), today)
        gh.comment(number, body)
        gh.remove_label(number, EXTEND_LABEL)
    except GitHubError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR
    print(body)
    return code


if __name__ == "__main__":
    sys.exit(main())
