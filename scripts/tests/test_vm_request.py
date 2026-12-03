"""Tests for vm_request.py with good and bad VM requests.

No NetBox, Proxmox or credentials are needed. Run from the repo root:
    python3 -m unittest discover -s scripts/tests -v

The YAML tests need PyYAML (scripts/requirements.txt); CI installs it.
"""

import contextlib
import datetime as dt
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import vm_request as script

try:
    import yaml

    HAVE_YAML = True
except ImportError:  # pragma: no cover
    HAVE_YAML = False

REPO = Path(__file__).resolve().parents[2]
TEMPLATE = REPO / ".github" / "ISSUE_TEMPLATE" / "vm-request.yml"
EXAMPLES = REPO / "scripts" / "examples"
TODAY = dt.date(2026, 11, 30)
CONFIG = script.load_config(script.DEFAULT_CONFIG)

GOOD = {
    "name": "dev-kafka-test",
    "cpu": 2,
    "ram_gb": 4,
    "disk_gb": 40,
    "vlan": 99,
    "owner": "dev@wacren.org",
    "reason": "Kafka upgrade test",
    "expires_at": "2026-12-30",
    "ticket": "SUPPORT-1234",
}


def with_(**changes):
    request = dict(GOOD)
    for key, value in changes.items():
        if value is ...:
            request.pop(key)
        else:
            request[key] = value
    return request


def check(request, ticket=None):
    return script.check_request(request, CONFIG, TODAY, ticket=ticket)


class GoodRequests(unittest.TestCase):
    def test_good_request_has_no_errors(self):
        clean, errors = check(GOOD)
        self.assertEqual(errors, [])
        self.assertEqual(clean["expires_at"], dt.date(2026, 12, 30))

    def test_tfvars_values(self):
        clean, _ = check(GOOD)
        values = script.tfvars_values(clean, CONFIG, TODAY)
        self.assertEqual(values["vm_name"], "dev-kafka-test")
        self.assertEqual(values["cpu_cores"], 2)
        self.assertEqual(values["memory_mb"], 4096)  # GiB -> MiB
        self.assertEqual(values["disk_gb"], 40)
        self.assertEqual(values["requester"], "dev@wacren.org")
        self.assertEqual(values["purpose"], "Kafka upgrade test")
        self.assertEqual(values["ticket"], "SUPPORT-1234")
        self.assertEqual(values["created_at"], "2026-11-30")
        self.assertEqual(values["ttl_days"], 30)  # created_at + 30 = expires_at
        self.assertEqual(values["netbox_prefix"], "10.99.99.0/24")
        self.assertEqual(values["vlan_id"], 99)
        self.assertEqual(values["proxmox_node"], "pve01")

    def test_tfvars_has_no_secrets(self):
        clean, _ = check(GOOD)
        values = script.tfvars_values(clean, CONFIG, TODAY)
        for secret in ("proxmox_api_token", "netbox_api_token", "proxmox_endpoint", "netbox_url", "ssh_public_keys"):
            self.assertNotIn(secret, values)

    def test_limits_are_inclusive(self):
        for request in (
            with_(cpu=1, ram_gb=1, disk_gb=8, expires_at="2026-12-01"),  # lowest, 1 day
            with_(cpu=16, ram_gb=64, disk_gb=500, expires_at="2027-02-28"),  # highest, 90 days
        ):
            with self.subTest(request=request):
                self.assertEqual(check(request)[1], [])

    def test_ninety_days_exactly(self):
        clean, errors = check(with_(expires_at=str(TODAY + dt.timedelta(days=90))))
        self.assertEqual(errors, [])
        self.assertEqual(script.tfvars_values(clean, CONFIG, TODAY)["ttl_days"], 90)

    def test_numbers_as_strings_are_accepted(self):
        # Issue forms deliver every value as text.
        self.assertEqual(check(with_(cpu="2", ram_gb=" 4 ", disk_gb="40", vlan="99"))[1], [])

    def test_ticket_from_command_line_overrides(self):
        clean, errors = check(with_(ticket=...), ticket="GH-12")
        self.assertEqual(errors, [])
        self.assertEqual(clean["ticket"], "GH-12")

    def test_multiline_reason_becomes_one_line(self):
        clean, errors = check(with_(reason="Kafka\n  upgrade\r\n test "))
        self.assertEqual(errors, [])
        self.assertEqual(clean["reason"], "Kafka upgrade test")


class BadRequests(unittest.TestCase):
    def assertRejected(self, request, field, fragment=None, ticket=None):
        clean, errors = check(request, ticket=ticket)
        matching = [e for e in errors if e.startswith(f"{field}:")]
        self.assertTrue(matching, f"expected an error for {field}, got {errors}")
        if fragment:
            self.assertIn(fragment, matching[0])
        self.assertNotIn(field, clean)

    def test_bad_names(self):
        for name in ("prod-db", "kafka", "Dev-Kafka", "dev-", "dev-a_b", "dev-a b", "dev-" + "a" * 60, "", 123, None):
            with self.subTest(name=name):
                self.assertRejected(with_(name=name), "name")

    def test_sizes_out_of_range(self):
        cases = [("cpu", 0), ("cpu", 17), ("ram_gb", 0), ("ram_gb", 65), ("disk_gb", 7), ("disk_gb", 501), ("cpu", -1)]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                self.assertRejected(with_(**{field: value}), field, "must be from")

    def test_sizes_not_whole_numbers(self):
        for value in (2.5, 2.0, "two", "2 cores", True, [2]):
            with self.subTest(value=value):
                self.assertRejected(with_(cpu=value), "cpu", "whole number")

    def test_vlan_not_allowed(self):
        self.assertRejected(with_(vlan=100), "vlan", "allowed VLANs: 99")
        self.assertRejected(with_(vlan="test"), "vlan")

    def test_bad_owner(self):
        for owner in ("dev", "dev@wacren", "a b@x.org", 5):
            with self.subTest(owner=owner):
                self.assertRejected(with_(owner=owner), "owner")

    def test_bad_reason(self):
        self.assertRejected(with_(reason="x" * 201), "reason", "at most 200")
        self.assertRejected(with_(reason="   \n "), "reason", "missing")
        self.assertRejected(with_(reason="a\x00b"), "reason", "control")
        self.assertRejected(with_(reason=["a"]), "reason")

    def test_expiry_in_past_or_today(self):
        self.assertRejected(with_(expires_at="2026-11-29"), "expires_at", "after today")
        self.assertRejected(with_(expires_at="2026-11-30"), "expires_at", "after today")

    def test_expiry_more_than_ninety_days(self):
        self.assertRejected(with_(expires_at="2027-03-01"), "expires_at", "91 days away")

    def test_expiry_bad_format(self):
        for value in ("2026-02-30", "30/12/2026", "2026-12-30T00:00:00", "soon", 20261230):
            with self.subTest(value=value):
                self.assertRejected(with_(expires_at=value), "expires_at", "YYYY-MM-DD")

    def test_bad_or_missing_ticket(self):
        self.assertRejected(with_(ticket="support-1"), "ticket")
        self.assertRejected(with_(ticket=...), "ticket", "missing")

    def test_missing_fields_are_all_reported(self):
        _, errors = check({"ticket": "GH-1"})
        for field in script.REQUIRED:
            self.assertIn(f"{field}: missing", errors)

    def test_unknown_field(self):
        _, errors = check(with_(rma_gb=4))
        self.assertIn("unknown field(s): rma_gb", errors)

    def test_not_a_mapping(self):
        raw: object
        for raw in (None, [], "name: x"):
            with self.subTest(raw=raw):
                self.assertEqual(check(raw)[1], ["the request must be a mapping of field: value"])

    def test_many_errors_at_once(self):
        _, errors = check(with_(name="prod-x", cpu=99, expires_at="2020-01-01"))
        self.assertEqual({e.split(":")[0] for e in errors}, {"name", "cpu", "expires_at"})


class TfvarsEncoding(unittest.TestCase):
    def test_template_sequences_and_quotes_are_escaped(self):
        text = 'Say "hi" \\ ${var.netbox_api_token} %{ if true }x%{ endif } café'
        encoded = script.hcl_value(text)
        self.assertEqual(
            encoded,
            '"Say \\"hi\\" \\\\ $${var.netbox_api_token} %%{ if true }x%%{ endif } café"',
        )
        # After HCL's own unescaping ($${ -> ${, %%{ -> %{) the JSON part gives the text back.
        self.assertEqual(json.loads(encoded.replace("$${", "${").replace("%%{", "%{")), text)

    def test_other_types(self):
        self.assertEqual(script.hcl_value(True), "true")
        self.assertEqual(script.hcl_value(9000), "9000")
        self.assertEqual(script.hcl_value(["8.8.8.8", "1.1.1.1"]), '["8.8.8.8", "1.1.1.1"]')
        with self.assertRaises(TypeError):
            script.hcl_value(1.5)

    def test_config_must_not_override_request_fields(self):
        clean, _ = check(GOOD)
        config = {"vlans": CONFIG["vlans"], "placement": {"vm_name": "prod-db"}}
        with self.assertRaises(script.UsageError):
            script.tfvars_values(clean, config, TODAY)


class CommandLine(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main(list(map(str, args)))
        return code, out.getvalue(), err.getvalue()

    def write(self, name, request):
        path = self.tmp / name
        path.write_text(json.dumps(request) if name.endswith(".json") else request)
        return path

    def test_good_json_writes_tfvars(self):
        out = self.tmp / "terraform.tfvars"
        code, _, err = self.run_main("check", self.write("r.json", GOOD), "-o", out, "--today", TODAY)
        self.assertEqual(code, script.EXIT_OK, err)
        text = out.read_text()
        self.assertRegex(text, r'(?m)^vm_name\s+= "dev-kafka-test"$')
        self.assertRegex(text, r"(?m)^memory_mb\s+= 4096$")
        self.assertRegex(text, r"(?m)^ttl_days\s+= 30$")
        self.assertRegex(text, r'(?m)^created_at\s+= "2026-11-30"$')
        self.assertNotRegex(text, r"(?m)^(proxmox_api_token|netbox_api_token)\b")
        self.assertIn("is valid", err)

    def test_bad_request_writes_nothing(self):
        out = self.tmp / "terraform.tfvars"
        code, _, err = self.run_main("check", self.write("r.json", with_(cpu=64, vlan=1)), "-o", out, "--today", TODAY)
        self.assertEqual(code, script.EXIT_INVALID)
        self.assertFalse(out.exists())
        self.assertIn("cpu: 64 must be from 1 to 16", err)
        self.assertIn("vlan: 1 is not allowed", err)

    def test_invalid_json_is_usage_error(self):
        path = self.tmp / "r.json"
        path.write_text("{not json")
        code, _, err = self.run_main("check", path)
        self.assertEqual(code, script.EXIT_USAGE)
        self.assertIn("not valid JSON", err)

    def test_request_file_that_cannot_be_read_is_usage_error(self):
        not_utf8 = self.tmp / "latin1.json"
        not_utf8.write_bytes(b'{"name": "caf\xe9"}')
        not_utf8_yaml = self.tmp / "latin1.yaml"
        not_utf8_yaml.write_bytes(b"name: caf\xe9\n")
        out = self.tmp / "terraform.tfvars"
        for path in (self.tmp / "missing.json", self.tmp / "missing.yaml", not_utf8, not_utf8_yaml):
            for command in (("check", path, "-o", out), ("state-key", path)):
                with self.subTest(path=path.name, command=command[0]):
                    code, stdout, err = self.run_main(*command)
                    self.assertEqual((code, stdout), (script.EXIT_USAGE, ""))
                    self.assertTrue(err.startswith(f"error: {path}: "), err)
        self.assertFalse(out.exists())

    @unittest.skipIf(not HAVE_YAML, "PyYAML not installed")
    def test_invalid_yaml_is_usage_error(self):
        code, _, err = self.run_main("check", self.write("r.yaml", "name: [unclosed\ncpu: 2\n"))
        self.assertEqual(code, script.EXIT_USAGE)
        self.assertIn("r.yaml: not valid YAML", err)

    def test_yaml_without_pyyaml_says_how_to_install_it(self):
        path = self.write("r.yaml", "name: dev-a\n")
        with mock.patch.dict(sys.modules, {"yaml": None}):  # "import yaml" then fails, as when it is not installed
            code, _, err = self.run_main("check", path)
        self.assertEqual(code, script.EXIT_USAGE)
        self.assertIn("YAML input needs PyYAML: pip install -r scripts/requirements.txt", err)

    def test_bad_config_file_is_usage_error(self):
        good_vlan = {"netbox_prefix": "10.99.99.0/24"}
        cases = {
            "{not json": "config",
            json.dumps({"placement": {}}): "'vlans'",
            json.dumps({"vlans": {"5000": good_vlan}}): "bad VLAN entry 5000",
            json.dumps({"vlans": {"0": good_vlan}}): "bad VLAN entry 0",
            json.dumps({"vlans": {"test": good_vlan}}): "invalid literal",
            json.dumps({"vlans": {"99": {"netbox_prefix": 99}}}): "bad VLAN entry 99",
            json.dumps({"vlans": {"99": "10.99.99.0/24"}}): "config",
            json.dumps({"vlans": {"99": good_vlan}, "placement": ["pve01"]}): "placement must be an object",
            json.dumps(["vlans"]): "config",
        }
        request = self.write("r.json", GOOD)
        out = self.tmp / "terraform.tfvars"
        for number, (text, expected) in enumerate(cases.items()):
            with self.subTest(config=text):
                config = self.write(f"config-{number}.txt", text)
                code, _, err = self.run_main("check", request, "--config", config, "-o", out, "--today", TODAY)
                self.assertEqual(code, script.EXIT_USAGE)
                self.assertTrue(err.startswith(f"error: config {config}: "), err)
                self.assertIn(expected, err)
        code, _, err = self.run_main("check", request, "--config", self.tmp / "missing.json", "-o", out)
        self.assertEqual(code, script.EXIT_USAGE)
        self.assertIn("No such file", err)
        # A broken config never gives a tfvars file.
        self.assertFalse(out.exists())

    def test_expiry_with_a_time_of_day_is_refused(self):
        # YAML reads "2026-12-30 10:00:00" as a date with a time. Only whole days are allowed.
        errors = check(with_(expires_at=dt.datetime(2026, 12, 30, 10, 0)))[1]
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].startswith("expires_at: "), errors)
        self.assertIn("YYYY-MM-DD", errors[0])

    def test_unknown_extension(self):
        code, _, err = self.run_main("check", self.write("r.txt", "x"))
        self.assertEqual(code, script.EXIT_USAGE)
        self.assertIn(".json, .yaml or .yml", err)

    @unittest.skipIf(not HAVE_YAML, "PyYAML not installed")
    def test_good_yaml_with_unquoted_date(self):
        # YAML turns an unquoted date into a date object; that must work too.
        text = "\n".join(f"{k}: {v}" for k, v in GOOD.items())
        code, out, err = self.run_main("check", self.write("r.yaml", text), "--today", TODAY)
        self.assertEqual(code, script.EXIT_OK, err)
        self.assertRegex(out, r"(?m)^ttl_days\s+= 30$")

    @unittest.skipIf(not HAVE_YAML, "PyYAML not installed")
    def test_bad_yaml_values(self):
        text = (
            "name: prod-db\ncpu: 2\nram_gb: 128\ndisk_gb: 40\nvlan: 99\nowner: x@y.org\n"
            "reason: test\nexpires_at: 2027-06-01\nticket: GH-1\n"
        )
        code, _, err = self.run_main("check", self.write("r.yml", text), "--today", TODAY)
        self.assertEqual(code, script.EXIT_INVALID)
        for field in ("name:", "ram_gb:", "expires_at:"):
            self.assertIn(field, err)

    @unittest.skipIf(not HAVE_YAML, "PyYAML not installed")
    def test_examples_are_valid(self):
        for path in sorted(EXAMPLES.glob("vm-request.example.*")):
            with self.subTest(path=path.name):
                code, _, err = self.run_main("check", path, "--today", TODAY)
                self.assertEqual(code, script.EXIT_OK, err)


class StateKey(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main(list(map(str, args)))
        return code, out.getvalue(), err.getvalue()

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text)
        return path

    def test_key_is_built_from_the_name(self):
        self.assertEqual(script.state_key("dev-kafka-test"), "vm-requests/dev-kafka-test/terraform.tfstate")

    def test_two_requests_never_share_a_key(self):
        names = ["dev-a", "dev-a-b", "dev-ab", "test-a", "dev-a1", "dev-a-1", "test-dev-a"]
        keys = {script.state_key(n) for n in names}
        self.assertEqual(len(keys), len(names))
        # No key is a prefix of another, so one VM's lock file
        # (<key>.tflock) can never be another VM's state.
        for a in keys:
            for b in keys - {a}:
                self.assertFalse(b.startswith(a))

    def test_same_name_gives_same_key(self):
        # An extension of the same VM must find the same state again.
        later = with_(expires_at="2027-01-15", cpu=4)
        self.assertEqual(script.state_key(GOOD["name"]), script.state_key(later["name"]))

    def test_names_that_could_escape_the_prefix_are_rejected(self):
        for name in (
            "../other",
            "dev-a/../dev-b",
            "dev-a/x",
            "dev-a\nx",
            "prod-db",
            "Dev-A",
            "dev-",
            "",
            "dev-a.tfstate",
            " dev-a",
            "dev-" + "a" * 60,
            None,
            5,
            ["dev-a"],
        ):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    script.state_key(name)

    def test_cli_from_json_request(self):
        code, out, err = self.run_main("state-key", self.write("r.json", json.dumps(GOOD)))
        self.assertEqual((code, out, err), (script.EXIT_OK, "vm-requests/dev-kafka-test/terraform.tfstate\n", ""))

    @unittest.skipIf(not HAVE_YAML, "PyYAML not installed")
    def test_cli_from_yaml_request(self):
        code, out, _ = self.run_main("state-key", EXAMPLES / "vm-request.example.yaml")
        self.assertEqual((code, out), (script.EXIT_OK, "vm-requests/dev-kafka-test/terraform.tfstate\n"))

    def test_cli_from_name(self):
        code, out, _ = self.run_main("state-key", "--name", "test-db-1")
        self.assertEqual((code, out), (script.EXIT_OK, "vm-requests/test-db-1/terraform.tfstate\n"))

    def test_cli_works_for_an_expired_request(self):
        # The key is needed to destroy a VM after its expiry date has passed.
        path = self.write("r.json", json.dumps(with_(expires_at="2020-01-01")))
        code, out, _ = self.run_main("state-key", path)
        self.assertEqual((code, out), (script.EXIT_OK, "vm-requests/dev-kafka-test/terraform.tfstate\n"))

    def test_cli_bad_name_prints_no_key(self):
        for args in (
            ("--name", "../../etc"),
            ("--name", "prod-db"),
            (self.write("bad.json", json.dumps(with_(name="dev-a/../dev-b"))),),
            (self.write("none.json", json.dumps(with_(name=...))),),
        ):
            with self.subTest(args=args):
                code, out, err = self.run_main("state-key", *args)
                self.assertEqual((code, out), (script.EXIT_INVALID, ""))
                self.assertIn("name:", err)

    def test_cli_request_not_a_mapping(self):
        code, out, _ = self.run_main("state-key", self.write("r.json", "[]"))
        self.assertEqual((code, out), (script.EXIT_USAGE, ""))

    def test_cli_needs_exactly_one_source(self):
        for args in ((), (self.write("r.json", json.dumps(GOOD)), "--name", "dev-a")):
            with self.subTest(args=args):
                with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                    script.main(["state-key", *map(str, args)])

    def test_check_reports_the_state_key(self):
        code, _, err = self.run_main("check", self.write("r.json", json.dumps(GOOD)), "--today", TODAY)
        self.assertEqual(code, script.EXIT_OK)
        self.assertIn("State key: vm-requests/dev-kafka-test/terraform.tfstate", err)

    def test_backend_example_has_no_key_and_no_secrets(self):
        """The example must not fix a key (each VM passes its own) or hold credentials."""
        text = (REPO / "terraform" / "backend.hcl.example").read_text()
        settings = [
            line.split("=")[0].strip()
            for line in text.splitlines()
            if "=" in line and not line.lstrip().startswith("#")
        ]
        self.assertIn("bucket", settings)
        for forbidden in ("key", "access_key", "secret_key", "token"):
            self.assertNotIn(forbidden, settings)


ISSUE_BODY = """### VM name

dev-kafka-test

### CPU cores

2

### RAM (GiB)

4

### Disk (GiB)

40

### VLAN

99 - test (10.99.99.0/24)

### Owner email

dev@wacren.org

### Reason

Kafka upgrade test.
### Not a field: stays in the reason

### Expiry date

2026-12-30"""


def vlan_number(option: str) -> int:
    """The VLAN number an issue form option starts with."""
    match = re.match(r"[0-9]+", option)
    if not match:
        raise AssertionError(f"option {option!r} does not start with a VLAN number")
    return int(match.group())


class IssueForm(unittest.TestCase):
    def test_parse_issue_body(self):
        request = script.parse_issue_body(ISSUE_BODY)
        self.assertEqual(
            request,
            {
                "name": "dev-kafka-test",
                "cpu": "2",
                "ram_gb": "4",
                "disk_gb": "40",
                "vlan": "99",
                "owner": "dev@wacren.org",
                "reason": "Kafka upgrade test.\n### Not a field: stays in the reason",
                "expires_at": "2026-12-30",
            },
        )
        clean, errors = check(request, ticket="GH-5")
        self.assertEqual(errors, [])
        self.assertEqual(clean["cpu"], 2)

    def test_empty_field_is_missing(self):
        body = ISSUE_BODY.replace("### Disk (GiB)\n\n40", "### Disk (GiB)\n\n_No response_")
        request = script.parse_issue_body(body)
        self.assertNotIn("disk_gb", request)
        self.assertIn("disk_gb: missing", check(request, ticket="GH-5")[1])

    def test_field_repeated_inside_another_is_rejected(self):
        # Someone types "### CPU cores" into the reason to override the CPU field.
        body = ISSUE_BODY.replace("Kafka upgrade test.", "Kafka\n\n### CPU cores\n\n16")
        with self.assertRaises(script.UsageError):
            script.parse_issue_body(body)

    def test_windows_line_endings(self):
        request = script.parse_issue_body(ISSUE_BODY.replace("\n", "\r\n"))
        self.assertEqual(request["name"], "dev-kafka-test")

    def test_from_issue_event_sets_ticket(self):
        event = {"action": "labeled", "label": {"name": "approved"}, "issue": {"number": 42, "body": ISSUE_BODY}}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "event.json"
        path.write_text(json.dumps(event))
        out = path.with_name("request.json")
        self.assertEqual(script.main(["from-issue", str(path), "-o", str(out)]), script.EXIT_OK)
        request = json.loads(out.read_text())
        self.assertEqual(request["ticket"], "GH-42")
        self.assertEqual(check(request)[1], [])

    def test_event_without_issue(self):
        with self.assertRaises(script.UsageError):
            script.request_from_event({"pull_request": {}})

    def test_event_file_that_is_not_an_issues_event(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = Path(tmp.name) / "request.json"
        cases = {
            "missing": None,
            "not-json": b"{not json",
            "not-utf8": b'{"issue": {"number": 42, "body": "caf\xe9"}}',
            "a-list": b"[1, 2]",
            "a-string": b'"labeled"',
            "no-issue": b'{"action": "labeled"}',
            "no-number": json.dumps({"issue": {"body": ISSUE_BODY}}).encode(),
            "bad-number": json.dumps({"issue": {"number": "x", "body": ISSUE_BODY}}).encode(),
        }
        for name, content in cases.items():
            with self.subTest(event=name):
                path = Path(tmp.name) / f"{name}.json"
                if content is not None:
                    path.write_bytes(content)
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = script.main(["from-issue", str(path), "-o", str(out)])
                # A usage error with one line of text, never a traceback: the workflow posts this text on the issue.
                self.assertEqual(code, script.EXIT_USAGE)
                self.assertTrue(err.getvalue().startswith("error: "), err.getvalue())
                self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertFalse(out.exists())

    @unittest.skipIf(not HAVE_YAML, "PyYAML not installed")
    def test_template_matches_script(self):
        """The form's labels, VLAN options and required flags match the script and config."""
        form = yaml.safe_load(TEMPLATE.read_text())
        self.assertIn("vm-request", form["labels"])
        fields = [f for f in form["body"] if f["type"] != "markdown"]
        labels = {f["attributes"]["label"]: f["id"] for f in fields}
        self.assertEqual(labels, {label: key for label, key in script.ISSUE_FIELDS.items()})
        self.assertEqual(set(labels.values()), set(script.REQUIRED))
        self.assertTrue(all(f["validations"]["required"] for f in fields))

        vlan_field = next(f for f in fields if f["id"] == "vlan")
        option_ids = {vlan_number(o) for o in vlan_field["attributes"]["options"]}
        self.assertEqual(option_ids, set(CONFIG["vlans"]))
        for option in vlan_field["attributes"]["options"]:
            vlan = vlan_number(option)
            self.assertIn(CONFIG["vlans"][vlan]["netbox_prefix"], option)


if __name__ == "__main__":
    unittest.main()
