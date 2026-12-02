"""Optional Slack alerts for the report issues (vm-expiry and vm-drift).

Used by vm_expiry_issue.py and drift_check.py. Not run on its own.

An alert is sent only when the list of problems changes, and one short
"all clear" when the list becomes empty. The last list that was alerted is
kept in the open report issue itself, as a hidden marker with a short hash of
each problem:

    <!-- slack-alerted: 3f9a0c1d2e4b,8b1e... -->

So no other storage is needed:

- no open report issue           -> the last state was "all clear"
- open issue, no marker          -> nothing was alerted yet (alert the list once)
- open issue with a marker       -> the problems in the last alert

The marker is moved only after Slack accepted the message, so a failed alert
is sent again on the next run.

The webhook URL is a secret. It is never printed: errors name only "the Slack
webhook", the HTTP status and Slack's short error code.

Only the standard library is used.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.request

MARKER_RE = re.compile(r"\n?<!-- slack-alerted: ([0-9a-f,]*) -->\n?")
MAX_LINES = 10
MAX_LINE = 150


class SlackError(Exception):
    """The message was not sent. The text never contains the webhook URL."""


def item_id(text: str) -> str:
    """A short, stable id for one problem."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def read_alerted(body: str | None) -> list[str] | None:
    """The ids in the marker, or None if the body has no marker."""
    match = MARKER_RE.search(body or "")
    if not match:
        return None
    return [i for i in match.group(1).split(",") if i]


def with_alerted(body: str, ids: list[str] | None) -> str:
    """The body with the marker set to ids (or removed, for None)."""
    body = MARKER_RE.sub("\n", body).rstrip("\n") + "\n"
    if ids is None:
        return body
    return f"{body}<!-- slack-alerted: {','.join(sorted(set(ids)))} -->\n"


def escape(text: str) -> str:
    """Slack mrkdwn: & < > are the only control characters. Escaping them stops
    links and mentions such as <!channel> in values from NetBox or Proxmox."""
    text = " ".join(str(text).split())
    if len(text) > MAX_LINE:
        text = text[: MAX_LINE - 1] + "…"
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def link(url: str | None, label: str) -> str:
    if not url or not re.fullmatch(r"https?://[^\s<>|]+", url):
        return escape(label)
    return f"<{url}|{escape(label)}>"


def change_message(what: str, lines: list[str], new: list[str], resolved: int, first: bool,
                   issue_url: str | None, issue_label: str) -> str:
    n = len(lines)
    head = f":warning: *{escape(what)}*: {n} problem{'s' if n != 1 else ''}"
    if not first:
        head += f" ({len(new)} new, {resolved} resolved since the last alert)"
    head += f". {link(issue_url, issue_label)}"
    shown = new if not first else lines
    out = [head]
    out += [f"• {escape(line)}" for line in shown[:MAX_LINES]]
    if len(shown) > MAX_LINES:
        out.append(f"…and {len(shown) - MAX_LINES} more in the issue.")
    return "\n".join(out)


def all_clear_message(what: str, today: str, issue_url: str | None, issue_label: str) -> str:
    return (f":white_check_mark: *{escape(what)}*: all clear as of {escape(today)}. "
            f"No problems are left. {link(issue_url, issue_label)}")


def post(url: str, text: str, timeout: float = 15.0) -> None:
    """Send one message to a Slack incoming webhook."""
    if not re.fullmatch(r"https?://\S+", url or ""):
        raise SlackError("the Slack webhook URL is not an http(s) URL")
    data = json.dumps({"text": text}).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read(1000)
    except urllib.error.HTTPError as e:
        # Slack answers with a short code such as "no_service" or "invalid_token".
        code = e.read(200).decode(errors="replace").strip()
        code = code if re.fullmatch(r"[a-z_]{1,50}", code) else ""
        raise SlackError(f"the Slack webhook answered HTTP {e.code}{' ' + code if code else ''}") from None
    except urllib.error.URLError as e:
        # The reason can name the host; only its type is shown.
        raise SlackError(f"the Slack webhook could not be reached ({type(e.reason).__name__})") from None
    except (OSError, ValueError) as e:
        raise SlackError(f"the Slack webhook could not be reached ({type(e).__name__})") from None
