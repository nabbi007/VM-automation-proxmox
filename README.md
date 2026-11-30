# VM Automation Proposal

Files in this folder:

- `docs/RUNBOOK.md` — **For the team using this repo.** The whole life of a VM: request, approval, build, daily expiry check, extension and removal, what to do when something fails, and every secret and variable the workflows need.
- `strong-case.md` — The full proposal to show your senior. Problem, architecture, how each hard part works, edge cases, rollout plan, what you need from them.
- `workflow.drawio` — The flowchart (happy path + every edge case). Open in draw.io desktop or the "Draw.io Integration" VS Code extension.
- `scripts/` — `vm_request.py` checks a VM request (from the GitHub issue form, or a JSON/YAML file) and writes its `terraform.tfvars`. `netbox_expired_vms.py` lists VMs past their `expires_at` date in NetBox (dry-run by default). `vm_expiry_issue.py` keeps one GitHub issue listing them. `check_setup.py` checks, without changing anything, that a machine is ready for the first real build. See `scripts/README.md`.
- `.github/` — The VM request issue form, the `vm-request` workflow (runs when a senior adds the `approved` label) the daily `vm-expiry` workflow (06:00 UTC, dry-run, one issue listing the expired VMs), the `terraform-plan` workflow (one PR comment with the plan; a mock plan when the Proxmox/NetBox secrets are not set) and the CI workflow (`terraform fmt`/`validate`/`test` and the script tests).
- `terraform/` — The Terraform project (Phase 1). It takes the next free IP from NetBox, clones the template in Proxmox and sets the network with cloud-init. Run `terraform init -backend=false && terraform test` inside it. The tests use mock providers, so they need no servers and no credentials. State is shared in an S3-compatible store with locking, one state file per VM. See `terraform/README.md`.

## How to open the diagram

**Option A — draw.io desktop (easiest):**
1. Install [draw.io desktop](https://github.com/jgraph/drawio-desktop/releases).
2. Double-click `workflow.drawio`.

**Option B — VS Code:**
1. Install the extension "Draw.io Integration" by Henning Dieterichs.
2. Open this folder in VS Code. Click the `.drawio` file. It opens in the editor.

**Option C — Web, no install:**
1. Go to [app.diagrams.net](https://app.diagrams.net/).
2. "Open Existing Diagram" → upload `workflow.drawio`.

## How to export for the proposal

In draw.io: `File → Export As → PNG` (or PDF). Put the PNG next to `strong-case.md` and reference it from the document before sending to the senior.

## Reading order for the senior

1. Section 1 (Why).
2. Section 2 (What we propose).
3. The exported PNG of the diagram.
4. Section 7 (The strong case table).
5. Section 8 (What I need from the senior).

Sections 3 to 6 are there to answer deep questions if they are asked.
