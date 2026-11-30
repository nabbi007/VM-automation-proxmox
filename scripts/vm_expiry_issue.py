#!/usr/bin/env python3
"""Keep one GitHub issue that lists the expired VMs.

Reads the JSON report of ``netbox_expired_vms.py --json`` and then:

- expired VMs, no report issue open  -> open one issue that lists them
- expired VMs, a report issue open   -> update that issue with today's list
                                        (skipped if the text is the same, e.g. a rerun)
- no expired VMs, a report issue open -> comment and close it
- no expired VMs, no report issue    -> do nothing

So there is never more than one open report issue. If several are open (for
example one was reopened by hand), the oldest is kept and the others are
closed as duplicates.

A report issue is an open issue with the label ``vm-expiry`` whose body starts
with the hidden marker below. The label is created if it does not exist.

This script only writes to GitHub. It never talks to NetBox, so it needs no
NetBox token, and it never changes a VM.

Configuration comes from the environment (all set by GitHub Actions):

    GITHUB_TOKEN       token with issues: write
    GITHUB_REPOSITORY  owner/repo
    GITHUB_API_URL     default https://api.github.com
    GITHUB_SERVER_URL, GITHUB_RUN_ID   optional, to link the run in the issue

Exit codes: 0 = done, 1 = error (nothing is closed after an error).
Only the standard library is used.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

LABEL = "vm-expiry"
LABEL_COLOR = "d93f0b"
LABEL_DESCRIPTION = "Daily report of VMs past their expires_at date"
MARKER = "<!-- vm-expiry-report -->"

EXIT_OK = 0
EXIT_ERROR = 1


class ReportError(Exception):
    pass


class GitHubError(Exception):
    pass


###############################################################################
# Report
###############################################################################

def load_report(path: Path) -> dict:
    """Read and check the report. A malformed report is an error, never "no VMs"."""
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ReportError(f"{path}: {e}") from e
    if not isinstance(report, dict) or not isinstance(report.get("expired"), list):
        raise ReportError(f"{path}: not a netbox_expired_vms.py --json report")
    try:
        dt.date.fromisoformat(report.get("today", ""))
    except (TypeError, ValueError) as e:
        raise ReportError(f"{path}: 'today' must be a YYYY-MM-DD date") from e
    for row in report["expired"]:
        if not isinstance(row, dict) or not row.get("name") or not row.get("expires_at"):
            raise ReportError(f"{path}: every expired VM needs a name and an expires_at")
    return report


###############################################################################
# Issue text
###############################################################################

def cell(value) -> str:
    """One table cell, safe to show.

    Values come from NetBox and could hold anything. A code span keeps
    markdown, HTML and @mentions from being rendered (so nobody is pinged).
    Backticks are removed so the span cannot be closed early, and "|" is
    escaped so the table cannot be split.
    """
    if value is None or value == "":
        return "—"
    text = " ".join(str(value).split()).replace("`", "'").replace("|", "\\|")
    return f"`{text}`"


def render_title(report: dict) -> str:
    n = len(report["expired"])
    return f"Expired VMs: {n} VM{'s' if n != 1 else ''} past expiry"


def render_body(report: dict, run_url: str | None = None) -> str:
    rows = sorted(report["expired"], key=lambda r: (str(r["expires_at"]), str(r["name"])))
    lines = [
        MARKER,
        f"These VMs are past their `expires_at` date in NetBox, as of **{report['today']}**.",
        "",
        "| VM | Owner | Expired on | Days overdue | NetBox ID |",
        "|---|---|---|---:|---:|",
    ]
    for r in rows:
        overdue = r.get("days_overdue")
        lines.append(
            f"| {cell(r['name'])} | {cell(r.get('requester'))} | {cell(r['expires_at'])} "
            f"| {overdue if isinstance(overdue, int) else '—'} | {cell(r.get('id'))} |"
        )
    lines += [
        "",
        "To keep a VM, edit the expiry date in its request issue and ask a senior to approve it "
        "again. To remove it, run `terraform destroy` with the VM's state key "
        "(`python3 scripts/vm_request.py state-key --name <vm>`). "
        "Both are described step by step in `docs/RUNBOOK.md`.",
        "",
        "This issue is updated every day by the `vm-expiry` workflow and closed when no VM is "
        "expired. The check runs in dry-run mode: nothing was changed in NetBox or Proxmox.",
    ]
    if run_url:
        lines += ["", f"Last run: {run_url}"]
    return "\n".join(lines) + "\n"


def render_close_comment(report: dict) -> str:
    return (f"No VMs are past their expiry date as of **{report['today']}**. "
            "Closing this report. A new one opens when a VM expires.")


###############################################################################
# GitHub
###############################################################################

class GitHub:
    def __init__(self, api_url: str, repo: str, token: str, timeout: float = 30.0):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo or ""):
            raise GitHubError(f"GITHUB_REPOSITORY {repo!r} must look like owner/repo")
        self.base = f"{api_url.rstrip('/')}/repos/{repo}"
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, url: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return (json.loads(raw) if raw else None), resp.headers.get("Link")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise GitHubError(f"{method} {url} -> HTTP {e.code}: {detail}") from e
        except urllib.error.URLError as e:
            raise GitHubError(f"{method} {url} -> {e.reason}") from e

    def ensure_label(self) -> None:
        try:
            self._request("GET", f"{self.base}/labels/{LABEL}")
        except GitHubError as e:
            if "HTTP 404" not in str(e):
                raise
            self._request("POST", f"{self.base}/labels",
                          {"name": LABEL, "color": LABEL_COLOR, "description": LABEL_DESCRIPTION})

    def open_reports(self) -> list[dict]:
        """Open report issues, oldest first. Pull requests and other issues are skipped."""
        query = urllib.parse.urlencode({"labels": LABEL, "state": "open", "per_page": 100,
                                        "sort": "created", "direction": "asc"})
        url: str | None = f"{self.base}/issues?{query}"
        found = []
        while url:
            page, link = self._request("GET", url)
            for issue in page or []:
                if "pull_request" not in issue and (issue.get("body") or "").startswith(MARKER):
                    found.append(issue)
            match = re.search(r'<([^>]+)>;\s*rel="next"', link or "")
            url = match.group(1) if match else None
        return sorted(found, key=lambda i: i["number"])

    def create_issue(self, title: str, body: str) -> dict:
        issue, _ = self._request("POST", f"{self.base}/issues",
                                 {"title": title, "body": body, "labels": [LABEL]})
        return issue

    def update_issue(self, number: int, **fields) -> dict:
        issue, _ = self._request("PATCH", f"{self.base}/issues/{number}", fields)
        return issue

    def comment(self, number: int, body: str) -> None:
        self._request("POST", f"{self.base}/issues/{number}/comments", {"body": body})


###############################################################################
# Sync
###############################################################################

def sync(gh: GitHub, report: dict, run_url: str | None = None) -> list[str]:
    """Bring the issues in line with the report. Returns what was done."""
    actions: list[str] = []
    issues = gh.open_reports()

    if not report["expired"]:
        for issue in issues:
            gh.comment(issue["number"], render_close_comment(report))
            gh.update_issue(issue["number"], state="closed", state_reason="completed")
            actions.append(f"closed #{issue['number']}")
        return actions or ["no expired VMs and no open report: nothing to do"]

    title, body = render_title(report), render_body(report, run_url)
    if not issues:
        gh.ensure_label()
        issue = gh.create_issue(title, body)
        return [f"opened #{issue['number']}"]

    keep, duplicates = issues[0], issues[1:]
    if keep.get("title") != title or keep.get("body") != body:
        gh.update_issue(keep["number"], title=title, body=body)
        actions.append(f"updated #{keep['number']}")
    else:
        actions.append(f"#{keep['number']} already up to date")
    for issue in duplicates:
        gh.comment(issue["number"], f"Duplicate of #{keep['number']}. Closing, so only one report stays open.")
        gh.update_issue(issue["number"], state="closed", state_reason="not_planned")
        actions.append(f"closed duplicate #{issue['number']}")
    return actions


###############################################################################
# CLI
###############################################################################

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("report", type=Path, help="output of netbox_expired_vms.py --json")
    args = p.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("error: GITHUB_TOKEN and GITHUB_REPOSITORY must be set", file=sys.stderr)
        return EXIT_ERROR
    run_url = None
    if os.environ.get("GITHUB_SERVER_URL") and os.environ.get("GITHUB_RUN_ID"):
        run_url = f"{os.environ['GITHUB_SERVER_URL']}/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}"

    try:
        report = load_report(args.report)
        gh = GitHub(os.environ.get("GITHUB_API_URL") or "https://api.github.com", repo, token)
        for action in sync(gh, report, run_url):
            print(action)
    except (ReportError, GitHubError) as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
