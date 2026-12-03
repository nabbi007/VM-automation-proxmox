#!/usr/bin/env python3
"""Check a VM request and turn it into a terraform.tfvars file.

Three commands:

  check REQUEST [-o terraform.tfvars]
      Read a request from a JSON or YAML file, check every field, and write a
      terraform.tfvars for the Terraform project in ../terraform. Nothing is
      written if any field is wrong; all problems are reported at once.

  from-issue EVENT_JSON [-o request.json]
      Turn a GitHub "issues" event (the file at $GITHUB_EVENT_PATH) for an issue
      opened with .github/ISSUE_TEMPLATE/vm-request.yml into a request JSON
      file. The values are not checked here; run "check" on the result.

A request has these fields:

  name        dev-* or test-*, lowercase letters, digits and hyphens
  cpu         vCPU cores, 1 to 16
  ram_gb      RAM in GiB, 1 to 64
  disk_gb     boot disk in GiB, 8 to 500
  vlan        a VLAN ID listed in vm_request_config.json
  owner       the owner's email address
  reason      why the VM is needed, at most 200 characters
  expires_at  YYYY-MM-DD, after today and at most 90 days from today
  ticket      optional here, e.g. SUPPORT-1234; --ticket sets or overrides it

  state-key (REQUEST | --name VM_NAME)
      Print the Terraform state key for a request, for example
      vm-requests/dev-kafka-test/terraform.tfstate. Every VM name has its own
      key, so two requests never share one state file. Use it with
      terraform init -backend-config="key=..." (see terraform/README.md).
      Only the name is checked, so it also works for a request that has
      expired and must be destroyed.

The generated file holds no secrets. The API tokens, endpoints and SSH keys
come from TF_VAR_* CI secrets, as described in terraform/README.md.

Exit codes: 0 = OK, 1 = the request is invalid, 3 = bad usage or config.
JSON needs only the standard library. YAML needs PyYAML (scripts/requirements.txt).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "vm_request_config.json"

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_USAGE = 3

# These mirror the validation rules in terraform/variables.tf, so a request
# that passes here also passes Terraform's own checks.
NAME_RE = re.compile(r"^(dev|test)-[a-z0-9]([a-z0-9-]{0,56}[a-z0-9])?$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TICKET_RE = re.compile(r"^[A-Z][A-Z0-9]*-[0-9]+$")
LIMITS = {
    "cpu": (1, 16),
    "ram_gb": (1, 64),  # Terraform allows 512..65536 MiB; whole GiB only here.
    "disk_gb": (8, 500),
}
MAX_TTL_DAYS = 90
MAX_REASON = 200

# Where each VM's Terraform state lives in the shared bucket.
STATE_KEY_PREFIX = "vm-requests"
STATE_KEY_FILE = "terraform.tfstate"

REQUIRED = ("name", "cpu", "ram_gb", "disk_gb", "vlan", "owner", "reason", "expires_at")
OPTIONAL = ("ticket",)

# Issue form heading -> request field. A test checks that these headings match
# the labels in .github/ISSUE_TEMPLATE/vm-request.yml.
ISSUE_FIELDS = {
    "VM name": "name",
    "CPU cores": "cpu",
    "RAM (GiB)": "ram_gb",
    "Disk (GiB)": "disk_gb",
    "VLAN": "vlan",
    "Owner email": "owner",
    "Reason": "reason",
    "Expiry date": "expires_at",
}
NO_RESPONSE = "_No response_"


class UsageError(Exception):
    pass


###############################################################################
# Loading
###############################################################################


def load_request(path: Path) -> object:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise UsageError(f"{path}: {e}") from e
    if path.suffix.lower() == ".json":
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise UsageError(f"{path}: not valid JSON: {e}") from e
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError as e:
            raise UsageError("YAML input needs PyYAML: pip install -r scripts/requirements.txt") from e
        try:
            return yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise UsageError(f"{path}: not valid YAML: {e}") from e
    raise UsageError(f"{path}: use a .json, .yaml or .yml file")


def load_config(path: Path) -> dict:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        vlans = {int(k): v for k, v in config["vlans"].items()}
        for vlan, info in vlans.items():
            if not 1 <= vlan <= 4094 or not isinstance(info.get("netbox_prefix"), str):
                raise ValueError(f"bad VLAN entry {vlan}")
        placement = config.get("placement", {})
        if not isinstance(placement, dict):
            raise ValueError("placement must be an object")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise UsageError(f"config {path}: {e}") from e
    return {"vlans": vlans, "placement": placement}


###############################################################################
# Checking
###############################################################################


def _whole_number(value) -> int | None:
    """An int, or a string of digits. Not a bool, not a float."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"\s*[0-9]+\s*", value):
        return int(value)
    return None


def _date(value) -> dt.date | None:
    # YAML turns an unquoted 2026-12-20 into a date object already.
    if isinstance(value, dt.datetime):
        return None
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value.strip()):
        try:
            return dt.date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _has_control_chars(s: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in s)


def check_request(raw: object, config: dict, today: dt.date, ticket: str | None = None) -> tuple[dict, list[str]]:
    """Return (clean values, errors). The values are only usable if errors is empty."""
    if not isinstance(raw, dict):
        return {}, ["the request must be a mapping of field: value"]

    errors: list[str] = []
    clean: dict = {}

    unknown = sorted(set(map(str, raw)) - set(REQUIRED) - set(OPTIONAL))
    if unknown:
        errors.append(f"unknown field(s): {', '.join(unknown)}")
    for field in REQUIRED:
        if raw.get(field) in (None, ""):
            errors.append(f"{field}: missing")

    name = raw.get("name")
    if name not in (None, ""):
        if isinstance(name, str) and NAME_RE.fullmatch(name):
            clean["name"] = name
        else:
            errors.append(
                f"name: {name!r} must start with dev- or test-, use only lowercase "
                "letters, digits and hyphens, not end with a hyphen, and be at most 63 characters"
            )

    for field, (low, high) in LIMITS.items():
        value = raw.get(field)
        if value in (None, ""):
            continue
        number = _whole_number(value)
        if number is None:
            errors.append(f"{field}: {value!r} must be a whole number")
        elif not low <= number <= high:
            errors.append(f"{field}: {number} must be from {low} to {high}")
        else:
            clean[field] = number

    vlan = raw.get("vlan")
    if vlan not in (None, ""):
        number = _whole_number(vlan)
        allowed = ", ".join(map(str, sorted(config["vlans"])))
        if number is None:
            errors.append(f"vlan: {vlan!r} must be a VLAN ID")
        elif number not in config["vlans"]:
            errors.append(f"vlan: {number} is not allowed; allowed VLANs: {allowed}")
        else:
            clean["vlan"] = number

    owner = raw.get("owner")
    if owner not in (None, ""):
        if isinstance(owner, str) and EMAIL_RE.fullmatch(owner.strip()):
            clean["owner"] = owner.strip()
        else:
            errors.append(f"owner: {owner!r} must be an email address")

    reason = raw.get("reason")
    if reason not in (None, ""):
        if not isinstance(reason, str):
            errors.append("reason: must be text")
        else:
            # Multi-line text from the issue form becomes one line.
            reason = " ".join(reason.split())
            if not reason:
                errors.append("reason: missing")
            elif len(reason) > MAX_REASON:
                errors.append(f"reason: {len(reason)} characters, at most {MAX_REASON} allowed")
            elif _has_control_chars(reason):
                errors.append("reason: must not contain control characters")
            else:
                clean["reason"] = reason

    expires = raw.get("expires_at")
    if expires not in (None, ""):
        date = _date(expires)
        latest = today + dt.timedelta(days=MAX_TTL_DAYS)
        if date is None:
            errors.append(f"expires_at: {expires!r} must be a real date in YYYY-MM-DD format")
        elif date <= today:
            errors.append(f"expires_at: {date} must be after today ({today})")
        elif date > latest:
            errors.append(
                f"expires_at: {date} is {(date - today).days} days away; "
                f"at most {MAX_TTL_DAYS} days allowed (latest {latest})"
            )
        else:
            clean["expires_at"] = date

    ticket = ticket if ticket is not None else raw.get("ticket")
    if ticket in (None, ""):
        errors.append("ticket: missing (put it in the request or pass --ticket)")
    elif isinstance(ticket, str) and TICKET_RE.fullmatch(ticket):
        clean["ticket"] = ticket
    else:
        errors.append(f"ticket: {ticket!r} must look like SUPPORT-1234")

    return clean, errors


###############################################################################
# Terraform state key
###############################################################################


def state_key(name: object) -> str:
    """The state key for a VM: vm-requests/<name>/terraform.tfstate.

    One key per VM name, so two VMs never share a state file. The name must
    pass the same rule as in a request. That keeps "/" and ".." out of the key,
    so a name can never point at another VM's state.
    """
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ValueError(
            f"name: {name!r} must start with dev- or test-, use only lowercase "
            "letters, digits and hyphens, not end with a hyphen, and be at most 63 characters"
        )
    return f"{STATE_KEY_PREFIX}/{name}/{STATE_KEY_FILE}"


###############################################################################
# Writing terraform.tfvars
###############################################################################


def hcl_value(value) -> str:
    """Encode a value as an HCL literal.

    Strings use JSON escaping (HCL accepts the same escapes) and the template
    sequences ${ and %{ are doubled, so text from a request is never evaluated.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        s = json.dumps(value, ensure_ascii=False)
        return s.replace("${", "$${").replace("%{", "%%{")
    if isinstance(value, list):
        return "[" + ", ".join(hcl_value(v) for v in value) + "]"
    raise TypeError(f"cannot write {type(value).__name__} to tfvars")


def tfvars_values(clean: dict, config: dict, today: dt.date) -> dict:
    vlan = clean["vlan"]
    values = {
        "vm_name": clean["name"],
        "cpu_cores": clean["cpu"],
        "memory_mb": clean["ram_gb"] * 1024,
        "disk_gb": clean["disk_gb"],
        "requester": clean["owner"],
        "purpose": clean["reason"],
        "ticket": clean["ticket"],
        # Terraform computes expires_at = created_at + ttl_days.
        "created_at": today.isoformat(),
        "ttl_days": (clean["expires_at"] - today).days,
        "netbox_prefix": config["vlans"][vlan]["netbox_prefix"],
        "vlan_id": vlan,
    }
    for key, value in config["placement"].items():
        if key in values:
            raise UsageError(f"config placement must not set request field {key!r}")
        values[key] = value
    return values


def render_tfvars(values: dict, source: str, generator: str = "scripts/vm_request.py") -> str:
    width = max(map(len, values))
    lines = [
        f"# Generated by {generator} from {source}. Do not edit by hand.",
        "# No secrets here: proxmox_endpoint, proxmox_api_token, netbox_url,",
        "# netbox_api_token and ssh_public_keys come from TF_VAR_* CI secrets.",
        "",
    ]
    lines += [f"{key.ljust(width)} = {hcl_value(value)}" for key, value in values.items()]
    return "\n".join(lines) + "\n"


###############################################################################
# GitHub issue form -> request
###############################################################################


def parse_issue_body(body: str, fields: dict[str, str] | None = None) -> dict:
    """Parse the markdown GitHub renders from an issue form.

    fields maps the form's headings to request fields (default: ISSUE_FIELDS).

    Each field is "### <label>" followed by its value. Only the known labels
    split the body, so a "### ..." line typed inside the reason stays in the
    reason. A known label that appears twice is an error: someone typed it into
    a field to override another field.
    """
    fields = ISSUE_FIELDS if fields is None else fields
    request: dict = {}
    current: str | None = None
    chunks: dict[str, list[str]] = {}
    for line in (body or "").replace("\r\n", "\n").split("\n"):
        heading = line[4:].strip() if line.startswith("### ") else None
        if heading in fields:
            current = fields[heading]
            if current in chunks:
                raise UsageError(f"issue body: the field {heading!r} appears more than once")
            chunks[current] = []
        elif current is not None:
            chunks[current].append(line)
    for field, lines in chunks.items():
        value = "\n".join(lines).strip()
        if value and value != NO_RESPONSE:
            request[field] = value
    if "vlan" in request:
        # Dropdown text is "99 - test (10.99.99.0/24)": keep the VLAN ID.
        match = re.match(r"\s*([0-9]+)\b", request["vlan"])
        if match:
            request["vlan"] = match.group(1)
    return request


def request_from_event(event: object) -> dict:
    issue = event.get("issue") if isinstance(event, dict) else None
    if not isinstance(issue, dict):
        raise UsageError("event has no issue; is this an 'issues' event?")
    try:
        number = int(issue["number"])
    except (KeyError, TypeError, ValueError) as e:
        raise UsageError("the issue in the event has no number") from e
    request = parse_issue_body(issue.get("body") or "")
    request["ticket"] = f"GH-{number}"
    return request


###############################################################################
# CLI
###############################################################################


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("check", help="check a request file and write terraform.tfvars")
    c.add_argument("request", type=Path, help="request file (.json, .yaml or .yml)")
    c.add_argument(
        "-o", "--output", type=Path, default=None, help="where to write the tfvars (default: print to stdout)"
    )
    c.add_argument("--ticket", default=None, help="ticket reference; overrides the request's")
    c.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    c.add_argument(
        "--today", type=dt.date.fromisoformat, default=None, help="override today's date (YYYY-MM-DD), for testing"
    )

    i = sub.add_parser("from-issue", help="turn a GitHub issues event into a request JSON file")
    i.add_argument("event", type=Path, help="event JSON, e.g. $GITHUB_EVENT_PATH")
    i.add_argument("-o", "--output", type=Path, default=None, help="where to write the request JSON (default: stdout)")

    k = sub.add_parser("state-key", help="print the Terraform state key for a request")
    source = k.add_mutually_exclusive_group(required=True)
    source.add_argument("request", type=Path, nargs="?", default=None, help="request file (.json, .yaml or .yml)")
    source.add_argument("--name", default=None, help="VM name, instead of a request file")
    return p.parse_args(argv)


def _write(path: Path | None, text: str) -> None:
    if path is None:
        sys.stdout.write(text)
    else:
        path.write_text(text, encoding="utf-8")


def cmd_check(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    raw = load_request(args.request)
    today = args.today or dt.datetime.now(dt.timezone.utc).date()
    clean, errors = check_request(raw, config, today, ticket=args.ticket)
    if errors:
        print(f"Request {args.request} is not valid:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return EXIT_INVALID
    text = render_tfvars(tfvars_values(clean, config, today), args.request.name)
    _write(args.output, text)
    print(
        f"Request {args.request} is valid: {clean['name']}, {clean['cpu']} CPU, "
        f"{clean['ram_gb']} GiB RAM, {clean['disk_gb']} GiB disk, VLAN {clean['vlan']}, "
        f"expires {clean['expires_at']}.",
        file=sys.stderr,
    )
    print(f"State key: {state_key(clean['name'])}", file=sys.stderr)
    return EXIT_OK


def cmd_state_key(args: argparse.Namespace) -> int:
    if args.name is not None:
        name = args.name
    else:
        raw = load_request(args.request)
        if not isinstance(raw, dict):
            raise UsageError(f"{args.request}: the request must be a mapping of field: value")
        name = raw.get("name")
    try:
        key = state_key(name)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_INVALID
    print(key)
    return EXIT_OK


def cmd_from_issue(args: argparse.Namespace) -> int:
    try:
        event = json.loads(args.event.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise UsageError(f"{args.event}: {e}") from e
    request = request_from_event(event)
    _write(args.output, json.dumps(request, indent=2, ensure_ascii=False) + "\n")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.command == "check":
            return cmd_check(args)
        if args.command == "state-key":
            return cmd_state_key(args)
        return cmd_from_issue(args)
    except UsageError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
