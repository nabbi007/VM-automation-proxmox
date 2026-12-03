#!/usr/bin/env python3
"""Post the Terraform plan as one comment on a pull request.

Used by .github/workflows/terraform-plan.yml on pull requests, and by
.github/workflows/vm-resize.yml on resize issues (PR_NUMBER is then the issue
number, and --about-file says what was planned). It reads the plan output that
the workflow saved, removes every secret from it, and then:

- no plan comment on the PR yet -> create one
- a plan comment already there  -> update it (nothing is sent if the text is
                                   the same, for example on a re-run)
- more than one plan comment    -> keep the oldest, delete the others

So a PR always has exactly one plan comment. A plan comment is a comment by
COMMENT_AUTHOR (default github-actions[bot]) whose body starts with the hidden
marker below. Comments by anyone else are never edited or deleted.

Secrets never reach the comment, the job summary or the log:
- the values of all environment variables named REDACT_* are replaced with
  "***" (also their lines, JSON list items, the secret part of a Proxmox
  token, and the host of a URL);
- known token shapes (Proxmox, NetBox, GitHub, AWS keys, private keys,
  Authorization headers) are replaced too, even if nobody listed them;
- the raw plan is never printed. Only the redacted comment is written, to the
  PR and to the job summary.

On a pull request from a fork the token is read-only. Then no comment is
posted: the plan is only in the job summary, and the script exits 0.

Configuration comes from the environment:

    GITHUB_TOKEN, GITHUB_REPOSITORY, GITHUB_API_URL   set by GitHub Actions
    PR_NUMBER        pull request number, or issue number
    HEAD_SHA         commit the plan is for
    READ_ONLY_TOKEN  "true" for forks: do not try to comment
    COMMENT_AUTHOR   login of the bot that owns the comment
    GITHUB_SERVER_URL, GITHUB_RUN_ID   optional, to link the run
    GITHUB_STEP_SUMMARY                optional, the comment is also written here
    REDACT_*         secret values to remove from the plan

Exit codes: 0 = done (also when the plan failed: the workflow decides that),
1 = error. Only the standard library is used.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MARKER = "<!-- terraform-plan-comment -->"
DEFAULT_AUTHOR = "github-actions[bot]"
MASK = "***"

# GitHub refuses comment bodies over 65536 characters. Keep room for the text
# around the plan. The job summary allows 1 MiB.
COMMENT_LIMIT = 60_000
SUMMARY_LIMIT = 900_000

EXAMPLE_REQUEST = "scripts/examples/vm-request.example.json"
SECRET_NAMES = ("PROXMOX_ENDPOINT", "PROXMOX_API_TOKEN", "NETBOX_URL", "NETBOX_TOKEN", "SSH_PUBLIC_KEYS")

EXIT_OK = 0
EXIT_ERROR = 1


class GitHubError(Exception):
    pass


###############################################################################
# Redaction
###############################################################################

# Token shapes that are removed even if they were not passed in REDACT_*.
PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S), MASK),
    # Proxmox API token: USER@REALM!TOKENID=SECRET
    (re.compile(r"[\w.-]+@[\w.-]+![\w.-]+=[\w-]{8,}"), MASK),
    (re.compile(r"(?i)(authorization\s*[:=]\s*\"?)(?:token|bearer|basic)\s+[^\s\"]+"), r"\1" + MASK),
    # NetBox v2 tokens and 40-hex v1 tokens
    (re.compile(r"\bnbt_[\w.-]{8,}"), MASK),
    (re.compile(r"\b[0-9a-fA-F]{40}\b"), MASK),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,})"), MASK),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), MASK),
    # key = "value" for keys that sound secret. Terraform shows real sensitive
    # values as (sensitive value), so this only catches values that slipped through.
    (
        re.compile(r"(?i)\b([\w-]*(?:password|passwd|secret|token|api_key)[\w-]*\s*[=:]\s*)\"[^\"\n]+\""),
        r'\1"' + MASK + '"',
    ),
]
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def secret_values(environ) -> list[str]:
    """All strings to remove, longest first, from the REDACT_* variables."""
    found: set[str] = set()
    for name, value in environ.items():
        if not name.startswith("REDACT_") or not value or not value.strip():
            continue
        value = value.strip()
        parts = {value}
        parts.update(line.strip() for line in value.splitlines())
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            parts.update(str(item).strip() for item in parsed)
        for part in list(parts):
            if "!" in part and "=" in part:  # Proxmox token: also its secret part
                parts.add(part.rsplit("=", 1)[1])
            url = urllib.parse.urlsplit(part)
            if url.scheme in ("http", "https") and url.hostname:
                parts.update({url.hostname, f"{url.scheme}://{url.netloc}", part.rstrip("/")})
        # Very short pieces would only mangle the text; the full value is kept
        # unless it is shorter than 3 characters.
        found.update(p for p in parts if len(p) >= 4 or (p == value and len(p) >= 3))
    return sorted(found, key=len, reverse=True)


def redact(text: str, secrets: list[str]) -> str:
    text = ANSI.sub("", text)
    for secret in secrets:
        text = text.replace(secret, MASK)
    for pattern, replacement in PATTERNS:
        text = pattern.sub(replacement, text)
    return text


###############################################################################
# Comment text
###############################################################################


def plan_summary(plan: str) -> str | None:
    """The 'Plan: ...' line, or 'No changes', or None if there is neither."""
    match = re.search(r"^Plan: .+$", plan, re.M)
    if match:
        return match.group(0).strip().rstrip(".")
    if re.search(r"^No changes\.", plan, re.M):
        return "No changes"
    return None


def clean_mock_output(plan: str) -> str:
    """Drop the 'terraform test' progress lines around a passing mock plan."""
    keep = [
        line
        for line in plan.splitlines()
        if not re.match(r"^\S+\.tftest\.hcl\.\.\. ", line)
        and not re.match(r'^  run "[^"]+"\.\.\. ', line)
        and not re.match(r"^Success! \d+ passed, \d+ failed\.$", line)
    ]
    return "\n".join(keep).strip("\n")


def fence_for(text: str) -> str:
    """A code fence longer than any run of backticks in the text, so the text cannot close it."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    cut = text[:limit]
    cut = cut[: cut.rfind("\n")] if "\n" in cut else cut
    return cut, True


def render_comment(
    *,
    mode: str,
    plan: str | None,
    exit_code: int | None,
    missing: list[str],
    sha: str | None,
    run_url: str | None,
    fork: bool = False,
    limit: int = COMMENT_LIMIT,
    about: str | None = None,
) -> str:
    """The comment body. 'plan' must already be redacted."""
    if plan is not None:
        plan = plan.strip("\n")
    ok = exit_code == 0 and plan is not None
    summary = None
    if exit_code == 0 and plan is not None:
        if mode == "mock":
            plan = clean_mock_output(plan)
        summary = plan_summary(plan)

    if ok:
        heading = f"### Terraform plan: ✅ {summary or 'succeeded'}"
    elif exit_code is None:
        heading = "### Terraform plan: ❌ did not run"
    else:
        heading = f"### Terraform plan: ❌ failed (exit code {exit_code})"

    lines = [MARKER, heading, ""]
    if about is not None:
        # A plan for one VM (a resize), not for the example request.
        lines += [
            about.strip(),
            "",
            (
                "**Mock plan** against the mock providers from `terraform/tests`. Nothing was contacted. "
                "IDs and the IP address are fake."
                if mode == "mock"
                else "**Real plan** against Proxmox and NetBox. Nothing was changed."
            )
            + " The plan ran **without the VM's Terraform state**, so every resource shows as new (`+`). "
            "It shows that Terraform accepts the new values, and what they are. When NOC runs the plan "
            "against the VM's own state, it must show only changes in place (`~`): `0 to add` and `0 to destroy`.",
        ]
    elif mode == "mock":
        why = (
            "Pull requests from forks never get repository secrets."
            if fork
            else f"Missing repository secrets: {', '.join(f'`{n}`' for n in missing)}."
            if missing
            else ""
        )
        lines += [
            "**Mock plan.** No Proxmox or NetBox secrets are available, so this plan ran against the "
            "mock providers from `terraform/tests`. Nothing was contacted. IDs and the IP address are fake. "
            f"It shows what the Terraform code does with the example request `{EXAMPLE_REQUEST}`."
            + (f" {why}" if why else ""),
        ]
    else:
        lines += [
            "**Real plan** against Proxmox and NetBox, for the example request "
            f"`{EXAMPLE_REQUEST}`, with empty state, so every resource shows as new. "
            "Nothing was changed.",
        ]
    if not ok:
        lines += [
            "",
            "The plan did not finish. The output below shows why."
            if plan is not None
            else "The plan did not run. See the workflow run for the step that failed.",
        ]

    footer = []
    if sha:
        footer.append(f"Commit `{sha[:7]}`")
    if run_url:
        footer.append(f"[workflow run]({run_url})")
    if footer:
        lines += ["", " · ".join(footer)]

    if plan is not None:
        shown, cut = truncate(plan, limit)
        fence = fence_for(shown)
        count = plan.count("\n") + 1
        lines += [
            "",
            "<details open>" if not ok else "<details>",
            f"<summary>{'Show plan' if ok else 'Show output'} ({count} lines)</summary>",
            "",
            f"{fence}text",
            shown,
            fence,
            "",
            "</details>",
        ]
        if cut:
            lines += [
                "",
                "⚠️ The output was too long for a comment and was cut. "
                "The full redacted output is in the job summary of the workflow run.",
            ]
    return "\n".join(lines) + "\n"


###############################################################################
# GitHub
###############################################################################


class GitHub:
    def __init__(self, api_url: str, repo: str, token: str, timeout: float = 30.0):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo or ""):
            raise GitHubError(f"GITHUB_REPOSITORY {repo!r} must look like owner/repo")
        self.api = api_url.rstrip("/")
        self.base = f"{self.api}/repos/{repo}"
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
            raise GitHubError(f"{method} {urllib.parse.urlsplit(url).path} -> HTTP {e.code}: {detail}") from e
        except urllib.error.URLError as e:
            raise GitHubError(f"{method} {urllib.parse.urlsplit(url).path} -> {e.reason}") from e

    def comments(self, pr: int) -> list[dict]:
        url: str | None = f"{self.base}/issues/{pr}/comments?per_page=100"
        found: list[dict] = []
        while url:
            page, link = self._request("GET", url)
            found.extend(page or [])
            match = re.search(r'<([^>]+)>;\s*rel="next"', link or "")
            url = match.group(1) if match else None
        return found

    def create(self, pr: int, body: str) -> dict:
        comment, _ = self._request("POST", f"{self.base}/issues/{pr}/comments", {"body": body})
        return comment

    def update(self, comment_id: int, body: str) -> None:
        self._request("PATCH", f"{self.base}/issues/comments/{comment_id}", {"body": body})

    def delete(self, comment_id: int) -> None:
        self._request("DELETE", f"{self.base}/issues/comments/{comment_id}")


def sync(gh: GitHub, pr: int, body: str, author: str = DEFAULT_AUTHOR) -> list[str]:
    """Create or update the one plan comment. Returns what was done."""
    ours = sorted(
        (
            c
            for c in gh.comments(pr)
            if (c.get("user") or {}).get("login") == author and (c.get("body") or "").startswith(MARKER)
        ),
        key=lambda c: c["id"],
    )
    if not ours:
        comment = gh.create(pr, body)
        return [f"created comment {comment['id']}"]
    keep, extra = ours[0], ours[1:]
    actions = []
    if keep.get("body") != body:
        gh.update(keep["id"], body)
        actions.append(f"updated comment {keep['id']}")
    else:
        actions.append(f"comment {keep['id']} already up to date")
    for comment in extra:
        gh.delete(comment["id"])
        actions.append(f"deleted duplicate comment {comment['id']}")
    return actions


###############################################################################
# CLI
###############################################################################


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--mode", choices=("mock", "real"), required=True)
    p.add_argument("--plan", type=Path, required=True, help="saved plan output (may be missing)")
    p.add_argument("--exit-code", default="", help="exit code of the plan step; empty if it did not run")
    p.add_argument("--missing", default="", help="names of the missing secrets, separated by spaces or commas")
    p.add_argument(
        "--about-file",
        type=Path,
        default=None,
        help="markdown that says what was planned, instead of the example-request text",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None, environ=None) -> int:
    environ = os.environ if environ is None else environ
    args = parse_args(argv)
    secrets = secret_values(environ)

    def say(message: str, stream=sys.stdout) -> None:
        print(redact(message, secrets), file=stream)

    try:
        exit_code: int | None = int(args.exit_code)
    except ValueError:
        exit_code = None
    plan = None
    if args.plan.is_file():
        plan = redact(args.plan.read_text(encoding="utf-8", errors="replace"), secrets)
    missing = [n for n in re.split(r"[\s,]+", args.missing) if n]
    unknown = [n for n in missing if n not in SECRET_NAMES]
    if unknown:
        say(f"error: unknown secret name(s) in --missing: {', '.join(unknown)}", sys.stderr)
        return EXIT_ERROR
    fork = environ.get("READ_ONLY_TOKEN", "").lower() == "true"
    repo = environ.get("GITHUB_REPOSITORY", "")
    run_url = None
    if environ.get("GITHUB_SERVER_URL") and environ.get("GITHUB_RUN_ID") and repo:
        run_url = f"{environ['GITHUB_SERVER_URL']}/{repo}/actions/runs/{environ['GITHUB_RUN_ID']}"

    about = None
    if args.about_file is not None:
        try:
            about = redact(args.about_file.read_text(encoding="utf-8"), secrets)
        except (OSError, UnicodeDecodeError) as e:
            say(f"error: --about-file: {e}", sys.stderr)
            return EXIT_ERROR
    common = dict(
        mode=args.mode,
        plan=plan,
        exit_code=exit_code,
        missing=missing,
        sha=environ.get("HEAD_SHA"),
        run_url=run_url,
        fork=fork,
        about=about,
    )
    body = render_comment(**common)

    summary_path = environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(render_comment(**common, limit=SUMMARY_LIMIT).replace(MARKER + "\n", "", 1))

    if fork:
        say(
            "::notice title=Plan comment skipped::This pull request comes from a fork, so the token "
            "is read-only and no comment can be posted. The plan is in the job summary."
        )
        return EXIT_OK

    token = environ.get("GITHUB_TOKEN")
    pr = environ.get("PR_NUMBER", "")
    if not token or not repo or not pr.isdigit():
        say("error: GITHUB_TOKEN, GITHUB_REPOSITORY and PR_NUMBER must be set", sys.stderr)
        return EXIT_ERROR
    try:
        gh = GitHub(environ.get("GITHUB_API_URL") or "https://api.github.com", repo, token)
        for action in sync(gh, int(pr), body, environ.get("COMMENT_AUTHOR") or DEFAULT_AUTHOR):
            say(action)
    except GitHubError as e:
        say(f"error: {e}", sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
