"""Tests for drift_check.py and the drift-check workflow.

A fake NetBox, a fake Proxmox and a fake GitHub run on 127.0.0.1
(tests/fakes.py). No real NetBox, Proxmox, GitHub or credentials are used.

Run from the repo root:  python3 -m unittest discover -s scripts/tests -v
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import drift_check as script
import vm_expiry_issue
from fakes import (
    GH_TOKEN,
    NB_TOKEN,
    PVE_TOKEN,
    FakeGitHub,
    FakeNetBox,
    FakeProxmox,
    ServerCase,
    closed_port_url,
    nb_vm,
    pve_vm,
)

try:
    import yaml

    HAVE_YAML = True
except ImportError:  # pragma: no cover
    HAVE_YAML = False

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "drift-check.yml"
TODAY = "2026-12-07"


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = script.main(list(args))
    return code, out.getvalue(), err.getvalue()


###############################################################################
# Reading the values
###############################################################################


class Values(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(
            [script.size_mib(v) for v in ("40G", "512M", "1T", "40960K", "1073741824", "1.5G")],
            [40960, 512, 1048576, 40, 1024, 1536],
        )
        self.assertIsNone(script.size_mib("big"))

    def test_boot_disk(self):
        _, config = pve_vm(1, "dev-a")
        self.assertEqual(script.boot_disk(config), "scsi0")
        # The cloud-init drive and CD-ROMs never count, even first in the boot order.
        self.assertEqual(
            script.boot_disk(
                {
                    "boot": "order=ide2;virtio0",
                    "ide2": "local:iso/x.iso,media=cdrom",
                    "virtio0": "local-lvm:vm-1-disk-0,size=8G",
                }
            ),
            "virtio0",
        )
        self.assertEqual(
            script.boot_disk({"bootdisk": "sata0", "sata0": "local-lvm:d,size=8G", "scsi0": "local-lvm:e,size=9G"}),
            "sata0",
        )
        self.assertEqual(
            script.boot_disk({"scsi1": "local-lvm:d,size=8G", "ide0": "local-lvm:vm-1-cloudinit,media=cdrom"}), "scsi1"
        )
        self.assertIsNone(script.boot_disk({"ide2": "local-lvm:vm-1-cloudinit,media=cdrom"}))

    def test_proxmox_values(self):
        _, config = pve_vm(1, "dev-a", cores=2, sockets=2, memory=8192, disk="80G", ip="10.99.99.7/24")
        self.assertEqual(script.proxmox_values(config), {"cpu": 4, "ram": 8192, "disk": 81920, "ip": "10.99.99.7/24"})
        # Proxmox defaults: 1 core, 1 socket, 512 MiB. PVE 8 may write memory as "current=...".
        self.assertEqual(script.proxmox_values({}), {"cpu": 1, "ram": 512, "disk": None, "ip": None})
        self.assertEqual(script.proxmox_values({"memory": "current=2048"})["ram"], 2048)
        self.assertEqual(script.proxmox_values({"ipconfig0": "ip=dhcp"})["ip"], "dhcp")

    def test_netbox_values(self):
        self.assertEqual(
            script.netbox_values(nb_vm(1, "dev-a", "2026-12-30", vcpus="2.00")),
            {"cpu": 2, "ram": 4096, "disk": 40960, "ip": "10.99.99.42/24"},
        )
        self.assertEqual(script.netbox_values({"name": "x"}), {"cpu": None, "ram": None, "disk": None, "ip": None})

    def test_tags(self):
        self.assertEqual(script.tags("expires-2026-12-30;terraform"), {"expires-2026-12-30", "terraform"})
        self.assertEqual(script.tags("Terraform, other"), {"terraform", "other"})
        self.assertEqual(script.tags(None), set())

    def test_ip_compares_address_and_prefix(self):
        self.assertTrue(script.same("ip", "10.99.99.42/24", "10.99.99.42/24"))
        self.assertFalse(script.same("ip", "10.99.99.42/24", "10.99.99.42/25"))
        self.assertFalse(script.same("ip", "10.99.99.42/24", "dhcp"))
        self.assertFalse(script.same("ip", "10.99.99.42/24", None))
        self.assertTrue(script.same("disk", None, None))

    def test_compare_ignores_vms_netbox_should_have_filtered_out(self):
        hand_built = nb_vm(1, "dev-hand", "2026-12-30", managed_by=None)
        self.assertEqual(script.compare([hand_built], [], lambda v: {}), [])


###############################################################################
# check, against the fake NetBox and fake Proxmox
###############################################################################


class Check(ServerCase):
    def setUp(self):
        super().setUp()
        # Two VMs that agree on both sides: no drift.
        FakeNetBox.vms = [
            nb_vm(7, "dev-kafka-test", "2026-12-30"),
            nb_vm(8, "test-db", "2026-12-30", vcpus=4.0, memory=8192, disk=81920, ip="10.99.99.43/24"),
        ]
        FakeProxmox.add(101, "dev-kafka-test")
        FakeProxmox.add(102, "test-db", cores=4, memory=8192, disk="80G", ip="10.99.99.43/24", node="pve02")

    def check(self, *extra):
        path = self.tmp / "drift.json"
        code, out, err = run("check", "--json", str(path), "--today", TODAY, *extra)
        report = json.loads(path.read_text()) if path.exists() else None
        return code, out, err, report

    def assertDrift(self, *lines):
        code, out, err, report = self.check()
        self.assertEqual(code, script.EXIT_DRIFT, err)
        self.assertEqual(out.splitlines(), list(lines))
        self.assertEqual([p["message"] for p in report["problems"]], list(lines))
        self.assertIn(f"{len(lines)} problem(s).", err)
        return report

    # --- no drift ---------------------------------------------------------------

    def test_no_drift(self):
        code, out, err, report = self.check()
        self.assertEqual(code, script.EXIT_OK, err)
        self.assertEqual(out, "")
        self.assertIn(
            "0 problem(s). Compared 2 Terraform-managed VM(s) in NetBox with 2 VM(s) in Proxmox. Nothing was changed.",
            err,
        )
        self.assertEqual(report, {"today": TODAY, "netbox_vms": 2, "proxmox_vms": 2, "problems": []})

    def test_no_drift_with_other_vms_around(self):
        FakeNetBox.vms.append(nb_vm(9, "hand-built", "2026-12-30", managed_by=None))  # not ours
        FakeProxmox.add(103, "hand-built", tags="prod")  # not ours
        FakeProxmox.add(104, "test-untagged", tags=None)  # not ours
        FakeProxmox.add(9000, "tpl-ubuntu-2404", tags="terraform", template=1)  # a template
        FakeProxmox.others.append(
            {"vmid": 200, "name": "dev-ct", "type": "lxc", "node": "pve01", "tags": "terraform"}
        )  # a container
        self.assertEqual(self.check()[0], script.EXIT_OK)

    def test_no_drift_with_two_sockets_and_a_virtio_disk(self):
        FakeProxmox.add(101, "dev-kafka-test", cores=1, sockets=2, disk_key="virtio0", disk="40960M")
        self.assertEqual(self.check()[0], script.EXIT_OK)

    def test_only_reads(self):
        self.check()
        self.assertTrue(FakeNetBox.requests and FakeProxmox.requests)
        self.assertEqual(FakeNetBox.writes() + FakeProxmox.writes(), [])
        self.assertTrue(all(r["auth"] == f"Token {NB_TOKEN}" for r in FakeNetBox.requests))
        self.assertTrue(all(r["auth"] == f"PVEAPIToken={PVE_TOKEN}" for r in FakeProxmox.requests))
        self.assertEqual(
            sorted(r["path"] for r in FakeProxmox.requests),
            [
                "/api2/json/cluster/resources",
                "/api2/json/nodes/pve01/qemu/101/config",
                "/api2/json/nodes/pve02/qemu/102/config",
            ],
        )
        self.assertEqual(FakeGitHub.requests, [])

    # --- each kind of drift -------------------------------------------------------

    def test_in_netbox_but_not_in_proxmox(self):
        del FakeProxmox.vms[102]
        report = self.assertDrift("test-db: in NetBox (id 8) but not in Proxmox")
        self.assertEqual(report["problems"][0]["kind"], "missing_in_proxmox")
        self.assertEqual(report["problems"][0]["netbox_id"], 8)

    def test_in_proxmox_with_the_tag_but_not_in_netbox(self):
        FakeNetBox.vms.pop()
        report = self.assertDrift("test-db: in Proxmox (vmid 102 on pve02) with the terraform tag but not in NetBox")
        self.assertEqual(report["problems"][0]["kind"], "missing_in_netbox")

    def test_cpu_differs(self):
        FakeProxmox.add(101, "dev-kafka-test", cores=4)
        report = self.assertDrift("dev-kafka-test: cpu differs: NetBox 2, Proxmox 4")
        self.assertEqual(
            {k: report["problems"][0][k] for k in ("kind", "field", "netbox", "proxmox", "vmid")},
            {"kind": "differs", "field": "cpu", "netbox": "2", "proxmox": "4", "vmid": 101},
        )

    def test_ram_differs(self):
        FakeNetBox.by_id(7)["memory"] = 6000
        self.assertDrift("dev-kafka-test: ram differs: NetBox 6000 MiB, Proxmox 4 GiB")

    def test_disk_differs(self):
        FakeProxmox.add(101, "dev-kafka-test", disk="60G")
        self.assertDrift("dev-kafka-test: disk differs: NetBox 40 GiB, Proxmox 60 GiB")

    def test_ip_differs(self):
        FakeProxmox.add(101, "dev-kafka-test", ip="10.99.99.50/24")
        self.assertDrift("dev-kafka-test: ip differs: NetBox 10.99.99.42/24, Proxmox 10.99.99.50/24")

    def test_ip_prefix_differs_with_the_same_address(self):
        FakeNetBox.by_id(7)["primary_ip4"]["address"] = "10.99.99.42/32"
        report = self.assertDrift("dev-kafka-test: ip prefix length differs for 10.99.99.42: NetBox /32, Proxmox /24")
        self.assertEqual(
            {k: report["problems"][0][k] for k in ("field", "netbox", "proxmox", "address")},
            {"field": "ip_prefix", "netbox": "/32", "proxmox": "/24", "address": "10.99.99.42"},
        )

    def test_prefix_and_address_both_differ_is_one_ip_problem(self):
        FakeProxmox.add(101, "dev-kafka-test", ip="10.99.99.50/25")
        self.assertDrift("dev-kafka-test: ip differs: NetBox 10.99.99.42/24, Proxmox 10.99.99.50/25")

    def test_prefix_only(self):
        self.assertTrue(script.prefix_only("10.0.0.1/24", "10.0.0.1/32"))
        self.assertFalse(script.prefix_only("10.0.0.1/24", "10.0.0.1/24"))
        self.assertFalse(script.prefix_only("10.0.0.1/24", "10.0.0.2/32"))
        self.assertFalse(script.prefix_only("10.0.0.1/24", "dhcp"))
        self.assertFalse(script.prefix_only(None, "10.0.0.1/24"))

    def test_missing_values_are_drift(self):
        FakeNetBox.by_id(7)["primary_ip4"] = None
        FakeProxmox.add(102, "test-db", cores=4, memory=8192, disk=None, ip="10.99.99.43/24", node="pve02")
        self.assertDrift(
            "dev-kafka-test: ip differs: NetBox none, Proxmox 10.99.99.42/24",
            "test-db: disk differs: NetBox 80 GiB, Proxmox none",
        )

    def test_one_line_per_problem(self):
        FakeProxmox.add(101, "dev-kafka-test", cores=8, memory=16384, disk="100G", ip="10.99.99.99/24")
        self.assertDrift(
            "dev-kafka-test: cpu differs: NetBox 2, Proxmox 8",
            "dev-kafka-test: ram differs: NetBox 4 GiB, Proxmox 16 GiB",
            "dev-kafka-test: disk differs: NetBox 40 GiB, Proxmox 100 GiB",
            "dev-kafka-test: ip differs: NetBox 10.99.99.42/24, Proxmox 10.99.99.99/24",
        )

    def test_tag_removed_in_proxmox(self):
        FakeProxmox.add(101, "dev-kafka-test", tags="expires-2026-12-30")
        report = self.assertDrift(
            "dev-kafka-test: in Proxmox (vmid 101) without the terraform tag, but managed by Terraform in NetBox"
        )
        self.assertEqual(
            {k: report["problems"][0][k] for k in ("kind", "netbox_id", "vmid", "node")},
            {"kind": "tag", "netbox_id": 7, "vmid": 101, "node": "pve01"},
        )

    def test_all_tags_removed_in_proxmox(self):
        # Proxmox drops the "tags" key from the config when the last tag is removed.
        FakeProxmox.add(101, "dev-kafka-test", tags=None)
        self.assertDrift(
            "dev-kafka-test: in Proxmox (vmid 101) without the terraform tag, but managed by Terraform in NetBox"
        )

    def test_tag_is_read_from_the_config_not_the_cluster_list(self):
        # The cluster list is a cache: it may still show the tag after it was removed.
        FakeProxmox.add(101, "dev-kafka-test", tags=None)
        FakeProxmox.vms[101][0]["tags"] = "expires-2026-12-30;terraform"
        self.assertDrift(
            "dev-kafka-test: in Proxmox (vmid 101) without the terraform tag, but managed by Terraform in NetBox"
        )

    def test_tag_lost_and_size_changed_are_both_reported(self):
        FakeProxmox.add(101, "dev-kafka-test", tags="expires-2026-12-30", cores=4)
        self.assertDrift(
            "dev-kafka-test: in Proxmox (vmid 101) without the terraform tag, but managed by Terraform in NetBox",
            "dev-kafka-test: cpu differs: NetBox 2, Proxmox 4",
        )

    def test_untagged_vm_not_in_netbox_is_not_ours(self):
        FakeProxmox.add(110, "dev-someone-else", tags="expires-2026-12-30")
        self.assertEqual(self.check()[0], script.EXIT_OK)

    def test_name_used_twice_in_proxmox(self):
        FakeProxmox.add(105, "dev-kafka-test", node="pve02", tags=None)
        self.assertDrift(
            "dev-kafka-test: 2 VMs with this name in Proxmox (vmid 101 on pve01, 105 on pve02), "
            "so they can't be compared"
        )

    def test_several_vms_sorted_by_name(self):
        del FakeProxmox.vms[101]
        FakeProxmox.add(102, "test-db", cores=2, memory=8192, disk="80G", ip="10.99.99.43/24", node="pve02")
        FakeProxmox.add(110, "dev-a-stray")
        self.assertDrift(
            "dev-a-stray: in Proxmox (vmid 110 on pve01) with the terraform tag but not in NetBox",
            "dev-kafka-test: in NetBox (id 7) but not in Proxmox",
            "test-db: cpu differs: NetBox 4, Proxmox 2",
        )

    def test_follows_netbox_pagination(self):
        FakeNetBox.page_size = 1
        self.assertEqual(self.check()[0], script.EXIT_OK)

    # --- errors: nothing is reported --------------------------------------------

    def test_netbox_error(self):
        FakeNetBox.fail_with = 403
        code, out, err, report = self.check()
        self.assertEqual((code, out, report), (script.EXIT_ERROR, "", None))
        self.assertIn("HTTP 403", err)

    def test_proxmox_errors(self):
        for attr, status in (("fail_with", 401), ("fail_with", 500), ("fail_config", 403)):
            with self.subTest(attr=attr, status=status):
                FakeProxmox.reset()
                FakeProxmox.add(101, "dev-kafka-test")
                setattr(FakeProxmox, attr, status)
                code, out, err, report = self.check()
                self.assertEqual((code, out, report), (script.EXIT_ERROR, "", None))
                self.assertIn(f"HTTP {status}", err)
                # Only the path is shown: the Proxmox address is a secret in CI.
                self.assertNotIn(self.pve_url.rstrip("/").split("//")[1], err)

    def test_wrong_proxmox_token(self):
        with mock.patch.dict(os.environ, {"PROXMOX_API_TOKEN": "drift@pve!ci=wrong"}):
            code, _, err, _ = self.check()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("HTTP 401", err)
        self.assertNotIn("wrong", err)

    def test_proxmox_unreachable(self):
        with mock.patch.dict(os.environ, {"PROXMOX_ENDPOINT": closed_port_url("/")}):
            code, _, err, _ = self.check()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("error: GET /cluster/resources -> ", err)

    def test_endpoint_with_api_path(self):
        with mock.patch.dict(os.environ, {"PROXMOX_ENDPOINT": self.pve_url + "api2/json"}):
            self.assertEqual(self.check()[0], script.EXIT_OK)

    def test_missing_settings(self):
        with mock.patch.dict(os.environ, {"PROXMOX_ENDPOINT": "", "NETBOX_TOKEN": ""}):
            code, _, err, _ = self.check()
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("NETBOX_TOKEN, PROXMOX_ENDPOINT must be set", err)
        self.assertEqual(FakeNetBox.requests + FakeProxmox.requests, [])

    def test_name_used_twice_in_netbox(self):
        FakeNetBox.vms.append(nb_vm(9, "dev-kafka-test", "2026-12-30"))
        report = self.assertDrift(
            "dev-kafka-test: 2 Terraform-managed VMs with this name in NetBox (id 7, 9), so they can't be compared"
        )
        self.assertEqual(report["problems"][0]["kind"], "duplicate")
        # The VM is not compared at all: its Proxmox config is never read.
        self.assertFalse([r for r in FakeProxmox.requests if r["path"].endswith("/qemu/101/config")])

    def test_proxmox_answers_with_the_wrong_shape(self):
        # HTTP 200, but not the list or object the API documents (a proxy page, a half-started node).
        for answers, message in (
            ({"/cluster/resources": {"error": "starting"}}, "error: GET /cluster/resources -> not a list"),
            ({"/qemu/101/config": ["x"]}, "error: GET /nodes/pve01/qemu/101/config -> not an object"),
        ):
            with self.subTest(message=message):
                FakeProxmox.answers = answers
                code, out, err, report = self.check()
                # An error, never "no drift": nothing is printed and no report is written.
                self.assertEqual((code, out, report), (script.EXIT_ERROR, "", None))
                self.assertIn(message, err)

    def test_works_without_json(self):
        FakeProxmox.add(101, "dev-kafka-test", cores=4)
        code, out, _ = run("check")
        self.assertEqual((code, out), (script.EXIT_DRIFT, "dev-kafka-test: cpu differs: NetBox 2, Proxmox 4\n"))


###############################################################################
# issue, against the fake GitHub
###############################################################################


def problem(vm="dev-a", kind="differs", **extra):
    base = {"vm": vm, "kind": kind, "message": f"{vm}: something", "netbox_id": 7, "vmid": 101, "node": "pve01"}
    return {**base, **extra}


class Issue(ServerCase):
    def issue(self, *problems, today=TODAY):
        path = self.tmp / "drift.json"
        path.write_text(json.dumps({"today": today, "netbox_vms": 3, "proxmox_vms": 4, "problems": list(problems)}))
        return run("issue", str(path))

    def reports(self):
        return [i for i in FakeGitHub.open_issues("vm-drift") if (i["body"] or "").startswith(script.KIND.marker)]

    def test_name_used_twice_fills_one_cell(self):
        message = "dev-a: 2 VMs with this name in Proxmox (vmid 101 on pve01, 102 on pve02), so they can't be compared"
        code, _, err = self.issue(problem(kind="duplicate", message=message, netbox_id=None, vmid=None))
        self.assertEqual(code, script.EXIT_OK, err)
        self.assertIn(
            "| `dev-a` | Name used twice | `2 VMs with this name in Proxmox (vmid 101 on pve01, 102 on pve02), "
            "so they can't be compared` | — |",
            FakeGitHub.issues[1]["body"],
        )

    def test_links_to_the_workflow_run(self):
        env = {"GITHUB_SERVER_URL": "https://github.example.test", "GITHUB_RUN_ID": "77"}
        with mock.patch.dict(os.environ, env):
            self.issue(problem())
        self.assertIn(
            "\nLast run: https://github.example.test/noc/vm-automation/actions/runs/77", FakeGitHub.issues[1]["body"]
        )
        # Run by hand, outside a workflow: no link, and no broken one.
        FakeGitHub.reset()
        self.issue(problem())
        self.assertNotIn("Last run:", FakeGitHub.issues[1]["body"])

    def test_report_that_is_not_utf8_closes_nothing(self):
        self.issue(problem())
        path = self.tmp / "drift.json"
        path.write_bytes(b'{"today": "2026-12-14", "problems": [], "note": "caf\xe9"}')
        writes = len(FakeGitHub.writes())
        code, out, err = run("issue", str(path))
        self.assertEqual((code, out), (script.EXIT_ERROR, ""))
        self.assertIn("error: ", err)
        self.assertIn("drift.json", err)
        self.assertEqual(len(FakeGitHub.writes()), writes)
        self.assertEqual(FakeGitHub.issues[1]["state"], "open")

    def test_opens_one_issue_with_the_label(self):
        code, out, err = self.issue(
            problem(field="cpu", netbox="2", proxmox="4"), problem("dev-b", "missing_in_proxmox", vmid=None, node=None)
        )
        self.assertEqual((code, out.strip()), (script.EXIT_OK, "opened #1"), err)
        issue = FakeGitHub.issues[1]
        self.assertEqual(issue["title"], "VM drift: 2 problems between NetBox and Proxmox")
        self.assertEqual(FakeGitHub.labels(1), ["vm-drift"])
        self.assertIn("vm-drift", FakeGitHub.repo_labels)
        body = issue["body"]
        self.assertTrue(body.startswith(script.KIND.marker + "\n"))
        self.assertIn("as of **2026-12-07** (3 VMs in NetBox, 4 in Proxmox)", body)
        self.assertIn("| VM | Problem | NetBox | Proxmox |", body)
        self.assertIn("| `dev-a` | CPU differs | `2` | `4` |", body)
        self.assertIn("| `dev-b` | In NetBox, not in Proxmox | `id 7` | — |", body)
        self.assertIn("section 11", body)
        self.assertIn("nothing was changed in NetBox or Proxmox", body)
        self.assertTrue(all(r["auth"] == f"Bearer {GH_TOKEN}" for r in FakeGitHub.requests))

    def test_existing_label_is_not_created_again(self):
        FakeGitHub.repo_labels.add("vm-drift")
        self.issue(problem())
        self.assertNotIn("/repos/noc/vm-automation/labels", [r["path"] for r in FakeGitHub.writes()])

    def test_updates_the_open_issue_each_week(self):
        self.issue(problem())
        code, out, _ = self.issue(problem(), problem("dev-b", "tag"), today="2026-12-14")
        self.assertEqual((code, out.strip()), (script.EXIT_OK, "updated #1"))
        self.assertEqual(len(FakeGitHub.issues), 1)
        self.assertEqual(FakeGitHub.issues[1]["title"], "VM drift: 2 problems between NetBox and Proxmox")
        self.assertIn("as of **2026-12-14**", FakeGitHub.issues[1]["body"])
        self.assertIn("| `dev-b` | Terraform tag missing in Proxmox |", FakeGitHub.issues[1]["body"])

    def test_rerun_with_the_same_report_writes_nothing(self):
        self.issue(problem())
        FakeGitHub.requests.clear()
        code, out, _ = self.issue(problem())
        self.assertEqual((code, out.strip()), (script.EXIT_OK, "#1 already up to date"))
        self.assertEqual(FakeGitHub.writes(), [])

    def test_closes_when_there_is_no_drift(self):
        self.issue(problem())
        code, out, _ = self.issue(today="2026-12-14")
        self.assertEqual((code, out.strip()), (script.EXIT_OK, "closed #1"))
        self.assertEqual((FakeGitHub.issues[1]["state"], FakeGitHub.issues[1]["state_reason"]), ("closed", "completed"))
        self.assertIn("No drift between NetBox and Proxmox as of **2026-12-14**", FakeGitHub.bot_comments(1)[0])

    def test_no_drift_and_no_issue_does_nothing(self):
        code, out, _ = self.issue()
        self.assertEqual((code, out.strip()), (script.EXIT_OK, "no drift and no open report: nothing to do"))
        self.assertEqual(FakeGitHub.writes(), [])

    def test_duplicates_are_closed_and_the_oldest_kept(self):
        for n in (4, 9):
            FakeGitHub.add_issue(n, labels=("vm-drift",), body=script.KIND.marker + "\nold")
        code, out, _ = self.issue(problem())
        self.assertEqual(out.splitlines(), ["updated #4", "closed duplicate #9"])
        self.assertEqual([i["number"] for i in self.reports()], [4])

    def test_other_issues_are_never_touched(self):
        FakeGitHub.add_issue(1, labels=("vm-drift",), body="someone else's issue")  # no marker
        FakeGitHub.add_issue(2, labels=("vm-expiry",), body=vm_expiry_issue.MARKER + "\nexpired")  # expiry report
        FakeGitHub.add_issue(3, labels=("vm-drift",), body=script.KIND.marker, pr=True)  # a PR
        self.issue(problem())
        self.issue()
        for n in (1, 2, 3):
            self.assertEqual(FakeGitHub.issues[n]["state"], "open")
            self.assertEqual(FakeGitHub.comments(n), [])

    def test_prefix_row(self):
        self.issue(
            problem(field="ip_prefix", netbox="/32", proxmox="/24"), problem(field="ip", netbox="a", proxmox="b")
        )
        body = FakeGitHub.issues[1]["body"]
        self.assertIn("| `dev-a` | IP prefix length differs | `/32` | `/24` |", body)
        self.assertLess(body.index("IP address differs"), body.index("IP prefix length differs"))

    def test_values_cannot_inject_markdown_or_mentions(self):
        self.issue(problem("x` @senior | <b>", field="ip", netbox="@a|b", proxmox="`c`"))
        line = next(x for x in FakeGitHub.issues[1]["body"].splitlines() if x.startswith("| `x"))
        self.assertEqual(line, "| `x' @senior \\| <b>` | IP address differs | `@a\\|b` | `'c'` |")

    def test_bad_report_changes_nothing(self):
        FakeGitHub.add_issue(1, labels=("vm-drift",), body=script.KIND.marker + "\nold")
        for bad in (
            "{x",
            "[]",
            json.dumps({"today": TODAY}),
            json.dumps({"today": "x", "problems": []}),
            json.dumps({"today": TODAY, "problems": [{"vm": "dev-a"}]}),
        ):
            with self.subTest(bad=bad):
                path = self.tmp / "bad.json"
                path.write_text(bad)
                code, _, err = run("issue", str(path))
                self.assertEqual(code, script.EXIT_ERROR)
                self.assertIn("error:", err)
        self.assertEqual(FakeGitHub.writes(), [])
        self.assertEqual(FakeGitHub.issues[1]["state"], "open")

    def test_github_error(self):
        FakeGitHub.fail_on = ("POST", "/issues", 403)
        code, _, err = self.issue(problem())
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("HTTP 403", err)

    def test_missing_github_settings(self):
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": ""}):
            code, _, err = self.issue(problem())
        self.assertEqual(code, script.EXIT_ERROR)
        self.assertIn("GITHUB_TOKEN and GITHUB_REPOSITORY", err)


###############################################################################
# End to end, week after week
###############################################################################


class EndToEnd(ServerCase):
    def week(self, today):
        path = self.tmp / "drift.json"
        code, out, err = run("check", "--json", str(path), "--today", today)
        self.assertIn(code, (script.EXIT_OK, script.EXIT_DRIFT), err)
        code, actions, err = run("issue", str(path))
        self.assertEqual(code, script.EXIT_OK, err)
        return out, actions.strip()

    def test_open_update_close(self):
        FakeNetBox.vms = [nb_vm(7, "dev-kafka-test", "2026-12-30")]
        FakeProxmox.add(101, "dev-kafka-test", memory=8192)  # someone added RAM by hand
        out, action = self.week("2026-12-07")
        self.assertEqual(out, "dev-kafka-test: ram differs: NetBox 4 GiB, Proxmox 8 GiB\n")
        self.assertEqual(action, "opened #1")
        self.assertIn("| `dev-kafka-test` | RAM differs | `4 GiB` | `8 GiB` |", FakeGitHub.issues[1]["body"])

        FakeProxmox.add(110, "dev-stray")
        self.assertEqual(self.week("2026-12-14")[1], "updated #1")
        self.assertIn("dev-stray", FakeGitHub.issues[1]["body"])

        FakeProxmox.reset()
        FakeProxmox.add(101, "dev-kafka-test")  # terraform apply put it back
        self.assertEqual(self.week("2026-12-21"), ("", "closed #1"))
        self.assertEqual(FakeNetBox.writes() + FakeProxmox.writes(), [])


###############################################################################
# The workflow file
###############################################################################


@unittest.skipIf(not HAVE_YAML, "PyYAML not installed")
class Workflow(unittest.TestCase):
    # Set in setUpClass.
    wf: dict[str | bool, Any]  # PyYAML reads the key "on" as True
    triggers: Any  # the value of "on:": a mapping, a list or a string
    job: dict[str, Any]
    steps: list[dict[str, Any]]

    @classmethod
    def setUpClass(cls):
        cls.wf = yaml.safe_load(WORKFLOW.read_text())
        cls.triggers = cls.wf.get("on", cls.wf.get(True))
        cls.job = cls.wf["jobs"]["check"]
        cls.steps = cls.job["steps"]

    def step(self, name):
        return next(s for s in self.steps if s.get("name") == name)

    def test_every_monday_at_seven_utc_and_by_hand(self):
        self.assertEqual(self.triggers["schedule"], [{"cron": "0 7 * * 1"}])
        self.assertIn("workflow_dispatch", self.triggers)
        self.assertEqual(set(self.triggers), {"schedule", "workflow_dispatch"})

    def test_permissions_and_concurrency(self):
        self.assertEqual(self.wf["permissions"], {"contents": "read"})
        self.assertEqual(self.job["permissions"], {"contents": "read", "issues": "write"})
        self.assertEqual(self.wf["concurrency"], {"group": "drift-check", "cancel-in-progress": False})

    def test_secrets_are_scoped_to_the_steps_that_need_them(self):
        four = {
            "NETBOX_URL": "${{ secrets.NETBOX_URL }}",
            "NETBOX_TOKEN": "${{ secrets.NETBOX_TOKEN }}",
            "PROXMOX_ENDPOINT": "${{ secrets.PROXMOX_ENDPOINT }}",
            "PROXMOX_API_TOKEN": "${{ secrets.PROXMOX_API_TOKEN }}",
        }
        self.assertEqual(self.step("Check NetBox and Proxmox secrets")["env"], four)
        self.assertEqual(self.step("Compare NetBox and Proxmox")["env"], four)
        self.assertEqual(
            self.step("Open, update or close the drift issue")["env"],
            {"GITHUB_TOKEN": "${{ github.token }}", "SLACK_WEBHOOK_URL": "${{ secrets.SLACK_WEBHOOK_URL }}"},
        )
        self.assertNotIn("env", self.job)

    def test_check_is_read_only_and_drift_is_not_an_error(self):
        run_ = self.step("Compare NetBox and Proxmox")["run"]
        self.assertIn("scripts/drift_check.py check --json out/drift.json", run_)
        self.assertIn('[ "$code" -ne 0 ] && [ "$code" -ne 2 ]', run_)
        self.assertNotIn("--insecure", WORKFLOW.read_text())
        issue = self.step("Open, update or close the drift issue")["run"]
        self.assertIn("scripts/drift_check.py issue out/drift.json", issue)
        self.assertIn("set -o pipefail", issue)

    def test_every_step_after_the_check_is_skipped_without_secrets(self):
        for s in self.steps[1:]:
            self.assertEqual(s.get("if"), "steps.config.outputs.skip == 'false'", s)

    @unittest.skipIf(shutil.which("bash") is None, "needs bash")
    def test_skip_message_names_the_missing_secrets(self):
        script_text = self.step("Check NetBox and Proxmox secrets")["run"]
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            for env, skip in (
                ({"NETBOX_URL": "x", "NETBOX_TOKEN": "y"}, "true"),
                ({"NETBOX_URL": "x", "NETBOX_TOKEN": "y", "PROXMOX_ENDPOINT": "z", "PROXMOX_API_TOKEN": "w"}, "false"),
            ):
                files = {"GITHUB_OUTPUT": out_dir / "output", "GITHUB_STEP_SUMMARY": out_dir / "summary"}
                for f in files.values():
                    f.write_text("")
                result = subprocess.run(
                    ["bash", "-e", "-c", script_text],
                    capture_output=True,
                    text=True,
                    env={"PATH": os.environ["PATH"], **env, **{k: str(v) for k, v in files.items()}},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"skip={skip}", files["GITHUB_OUTPUT"].read_text())
                if skip == "true":
                    self.assertIn(
                        "::notice title=drift-check skipped::Skipped: the repository secret(s) "
                        "PROXMOX_ENDPOINT PROXMOX_API_TOKEN are not set",
                        result.stdout,
                    )
                    self.assertIn("the drift issue was not changed", files["GITHUB_STEP_SUMMARY"].read_text())
                else:
                    self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
