# VM Automation Proposal

Files in this folder:

- `strong-case.md` — The full proposal to show your senior. Problem, architecture, how each hard part works, edge cases, rollout plan, what you need from them.
- `workflow.drawio` — The flowchart (happy path + every edge case). Open in draw.io desktop or the "Draw.io Integration" VS Code extension.
- `terraform/` — The Terraform project (Phase 1). It takes the next free IP from NetBox, clones the template in Proxmox and sets the network with cloud-init. Run `terraform init && terraform test` inside it. The tests use mock providers, so they need no servers and no credentials. See `terraform/README.md`.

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
