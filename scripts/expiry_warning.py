#!/usr/bin/env python3
"""Warn VM owners on their request issue before the VM expires.

Two commands, so the NetBox token and the GitHub token are never needed in
the same step:

  find [--days 7] [--today YYYY-MM-DD]
      Read NetBox and print, as JSON, the VMs with managed_by = terraform whose
      expires_at is from today to today + DAYS (inclusive). A VM that expires
      today has 0 days left; it is listed as expired from tomorrow on, by
      netbox_expired_vms.py. Only reads NetBox. Needs NETBOX_URL, NETBOX_TOKEN.

  post REPORT
      For each VM in the output of "find", post one comment on the VM's
      request issue that mentions the owner and says how many days are left.
      Needs GITHUB_TOKEN, GITHUB_REPOSITORY (GITHUB_API_URL optional).

How the request issue and the owner are found: the VM's NetBox custom field
``ticket`` is ``GH-<issue number>`` (set by vm_request.py from-issue). The
owner is the GitHub user who opened that issue. An issue without the
``vm-request`` label, or a pull request, is never commented on.

Never twice: each warning carries a hidden marker with the NetBox VM ID and
the expires_at date. If a comment by a bot with that marker is already on the
issue, nothing is posted. So there is one warning per VM and expiry date; if
the VM is extended, the new date gets its own warning.

Exit codes: 0 = done, 1 = error (other VMs are still warned after an error).
Only the standard library is used.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

import netbox_expired_vms as nbx
from vm_expiry_issue import GitHub, GitHubError, cell

DEFAULT_DAYS = 7
REQUEST_LABEL = "vm-request"
EXTEND_LABEL = "extend-approved"
TICKET_RE = re.compile(r"^GH-([1-9][0-9]{0,9})$")
LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")

EXIT_OK = 0
EXIT_ERROR = 1


def marker(vm_id, expires_at: str) -> str:
    return f"<!-- vm-expiry-warning vm={vm_id} expires={expires_at} -->"


def issue_number(ticket) -> int | None:
    match = TICKET_RE.fullmatch(ticket) if isinstance(ticket, str) else None
    return int(match.group(1)) if match else None


###############################################################################
# find: NetBox -> JSON
###############################################################################


def find_expiring(vms: list[dict], today: dt.date, days: int) -> tuple[list[dict], list[dict]]:
    """(expiring rows, VMs with an unreadable expires_at). Sorted by date, then name."""
    last = today + dt.timedelta(days=days)
    rows, invalid = [], []
    for vm in vms:
        cf = vm.get("custom_fields") or {}
        if cf.get("managed_by") != "terraform":
            continue
        expires = nbx.parse_date(cf.get("expires_at"))
        if expires is None:
            invalid.append(vm)
        elif today <= expires <= last:
            rows.append(
                {
                    "id": vm.get("id"),
                    "name": vm.get("name"),
                    "expires_at": expires.isoformat(),
                    "days_left": (expires - today).days,
                    "ticket": cf.get("ticket"),
                }
            )
    rows.sort(key=lambda r: (r["expires_at"], str(r["name"])))
    return rows, invalid


def cmd_find(args: argparse.Namespace) -> int:
    url, token = os.environ.get("NETBOX_URL"), os.environ.get("NETBOX_TOKEN")
    if not url or not token:
        print("error: NETBOX_URL and NETBOX_TOKEN must be set", file=sys.stderr)
        return EXIT_ERROR
    today = args.today or dt.date.today()
    try:
        rows, invalid = find_expiring(nbx.NetBox(url, token).managed_vms(), today, args.days)
    except nbx.NetBoxError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR
    for vm in invalid:
        print(f"warning: VM {vm.get('name')!r} (id {vm.get('id')}) has an invalid expires_at", file=sys.stderr)
    print(json.dumps({"today": today.isoformat(), "days": args.days, "expiring": rows}, indent=2))
    return EXIT_OK


###############################################################################
# post: JSON -> GitHub comments
###############################################################################


class Issues(GitHub):
    """The GitHub calls both expiry_warning.py and vm_extend.py need."""

    def get_issue(self, number: int) -> dict:
        issue, _ = self._request("GET", f"{self.base}/issues/{number}")
        return issue

    def comments(self, number: int) -> list[dict]:
        url: str | None = f"{self.base}/issues/{number}/comments?per_page=100"
        found: list[dict] = []
        while url:
            page, link = self._request("GET", url)
            found.extend(page or [])
            match = re.search(r'<([^>]+)>;\s*rel="next"', link or "")
            url = match.group(1) if match else None
        return found

    def remove_label(self, number: int, label: str) -> None:
        try:
            self._request("DELETE", f"{self.base}/issues/{number}/labels/{label}")
        except GitHubError as e:
            if "HTTP 404" not in str(e):  # already gone
                raise


def bot_comment_with(comments: list[dict], text: str) -> bool:
    """True if a bot (the workflow) already wrote a comment containing text.

    Only bot comments count, so a person cannot hide a warning by pasting the marker.
    """
    return any((c.get("user") or {}).get("type") == "Bot" and text in (c.get("body") or "") for c in comments)


def render_warning(row: dict, login: str | None) -> str:
    n = row["days_left"]
    when = "**today**" if n == 0 else f"in **{n} day{'s' if n != 1 else ''}**"
    who = f"@{login}" if login and LOGIN_RE.fullmatch(login) else "Owner"
    return (
        "\n".join(
            [
                marker(row["id"], row["expires_at"]),
                f"{who}, the VM {cell(row['name'])} expires {when}, on **{row['expires_at']}** "
                f"({n} day{'s' if n != 1 else ''} left).",
                "",
                "To keep it longer, comment `/extend <days>` on this issue, for example `/extend 30`, "
                f"and ask a senior to add the label `{EXTEND_LABEL}`. The new date may be at most "
                "90 days from the day of approval. If you don't need the VM any more, do nothing: "
                "NOC removes it after it expires.",
            ]
        )
        + "\n"
    )


def load_report(path: Path) -> dict:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"{path}: {e}") from e
    if not isinstance(report, dict) or not isinstance(report.get("expiring"), list):
        raise ValueError(f"{path}: not an expiry_warning.py find report")
    for row in report["expiring"]:
        if (
            not isinstance(row, dict)
            or not row.get("name")
            or row.get("id") is None
            or not isinstance(row.get("days_left"), int)
            or nbx.parse_date(row.get("expires_at")) is None
        ):
            raise ValueError(f"{path}: every VM needs an id, a name, an expires_at and days_left")
    return report


def warn_one(gh: Issues, row: dict) -> str:
    """Post the warning for one VM. Returns what was done."""
    name = row["name"]
    number = issue_number(row.get("ticket"))
    if number is None:
        return f"skipped {name}: ticket {row.get('ticket')!r} is not GH-<issue number>"
    issue = gh.get_issue(number)
    labels = {lb.get("name") for lb in issue.get("labels") or []}
    if "pull_request" in issue or REQUEST_LABEL not in labels:
        return f"skipped {name}: #{number} is not a {REQUEST_LABEL} issue"
    if bot_comment_with(gh.comments(number), marker(row["id"], row["expires_at"])):
        return f"{name}: already warned on #{number} for {row['expires_at']}"
    gh.comment(number, render_warning(row, (issue.get("user") or {}).get("login")))
    return f"warned {name} on #{number}: {row['days_left']} day(s) left"


def cmd_post(args: argparse.Namespace) -> int:
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("error: GITHUB_TOKEN and GITHUB_REPOSITORY must be set", file=sys.stderr)
        return EXIT_ERROR
    try:
        report = load_report(args.report)
        gh = Issues(os.environ.get("GITHUB_API_URL") or "https://api.github.com", repo, token)
    except (ValueError, GitHubError) as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR
    if not report["expiring"]:
        print(f"No VM expires within {report.get('days', DEFAULT_DAYS)} days.")
    code = EXIT_OK
    for row in report["expiring"]:
        try:
            print(warn_one(gh, row))
        except GitHubError as e:
            print(f"error: {row['name']}: {e}", file=sys.stderr)
            code = EXIT_ERROR
    return code


###############################################################################
# CLI
###############################################################################


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    f = sub.add_parser("find", help="list VMs that expire soon (reads NetBox, prints JSON)")
    f.add_argument("--days", type=int, default=DEFAULT_DAYS, help=f"warn this many days ahead (default {DEFAULT_DAYS})")
    f.add_argument(
        "--today", type=dt.date.fromisoformat, default=None, help="override today's date (YYYY-MM-DD), for testing"
    )
    o = sub.add_parser("post", help="comment on the request issues (writes to GitHub)")
    o.add_argument("report", type=Path, help="output of expiry_warning.py find")
    args = p.parse_args(argv)
    if args.command == "find" and args.days < 0:
        p.error("--days must be 0 or more")
    return cmd_find(args) if args.command == "find" else cmd_post(args)


if __name__ == "__main__":
    sys.exit(main())
