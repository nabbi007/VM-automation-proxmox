# VM Automation Proposal

Files in this folder:

- `docs/RUNBOOK.md` — **For the team using this repo.** The whole life of a VM: request, approval, build, daily expiry check, extension and removal, what to do when something fails, and every secret and variable the workflows need.
- `strong-case.md` — The full proposal to show your senior. Problem, architecture, how each hard part works, edge cases, rollout plan, what you need from them.
- `workflow.drawio` — The flowchart (happy path + every edge case). Open in draw.io desktop or the "Draw.io Integration" VS Code extension.
- `scripts/` — `vm_request.py` checks a VM request (from the GitHub issue form, or a JSON/YAML file) and writes its `terraform.tfvars`. `netbox_expired_vms.py` lists VMs past their `expires_at` date in NetBox (dry-run by default). `vm_expiry_issue.py` keeps one GitHub issue listing them. `check_setup.py` checks, without changing anything, that a machine is ready for the first real build. See `scripts/README.md`.
- `.github/` — The VM request issue form, the `vm-request` workflow (runs when a senior adds the `approved` label) the daily `vm-expiry` workflow (06:00 UTC, dry-run, one issue listing the expired VMs), the `terraform-plan` workflow (one PR comment with the plan; a mock plan when the Proxmox/NetBox secrets are not set) and the CI workflow (`terraform fmt`/`validate`/`test`, the script tests, and `make check` on every pull request).
- `terraform/` — The Terraform project (Phase 1). It takes the next free IP from NetBox, clones the template in Proxmox and sets the network with cloud-init. Run `terraform init -backend=false && terraform test` inside it. The tests use mock providers, so they need no servers and no credentials. State is shared in an S3-compatible store with locking, one state file per VM. See `terraform/README.md`.

## Run every check

One command, from the repository root:

```sh
make check
```

It runs, in this order, and stops at the first failure:

1. `terraform fmt -check`
2. `terraform init -backend=false`
3. `terraform validate`
4. `terraform test`, then the same for the tfvars generated from the example request
5. All Python script tests (`scripts/tests`)
6. The end-to-end test: one VM from request to expiry, with fakes only (`scripts/tests/test_end_to_end.py`)
7. `go vet ./...` on the VM portal's Go code
8. `gofmt -l` on the Go code: it fails if a file is not formatted
9. `go test ./...`: the VM portal's tests, with a fake NetBox and a fake GitHub
10. `actionlint` on every workflow in `.github/workflows`
11. `shellcheck` on the shell code inside the workflows
12. `ruff check` and `ruff format --check` on all Python in `scripts/`, the tests included
13. `mypy` type checks on all Python in `scripts/`, the tests included
14. Test coverage of the scripts: all their tests again under `coverage.py`, a report per file with the lines no test ran, and a failure if the total is below 99 %
15. `gitleaks` on the working tree and the full git history: no token may be in git

You need `make`, Terraform 1.10 or newer (CI uses 1.17), Python 3.10 or newer and PyYAML (`pip install -r scripts/requirements.txt`). Go (for the VM portal; the version is pinned in `go.mod`), `actionlint`, `shellcheck`, `ruff`, `mypy`, `coverage` and `gitleaks` are optional: if one is not installed, its step prints how to install it and is skipped, and the last lines of the output name what was skipped. No servers and no credentials are needed.

ruff, mypy and coverage are pinned in `scripts/requirements-dev.txt`, and their settings are in `pyproject.toml`:

```sh
pip install -r scripts/requirements.txt -r scripts/requirements-dev.txt
ruff check --fix scripts && ruff format scripts   # fix lint and formatting
make coverage                                     # coverage alone; then open htmlcov/index.html
```

Coverage counts only `scripts/*.py`, not their tests, and counts both lines and branches. The pinned coverage version needs Python 3.11 or newer. The Go portal is not part of that number: `go test -cover ./...` shows its coverage.

CI runs `make check` on every pull request (the `make-check` job in `.github/workflows/terraform.yml`), with Go and all six tools installed, and uploads the HTML coverage report as the artifact `coverage-html`. The `portal` job of the same workflow runs `go vet`, `gofmt -l` and `go test ./...` alone, also on a push to `main`. See `docs/RUNBOOK.md`, section 13.

## Secret scanning

No token may be in git. [gitleaks](https://github.com/gitleaks/gitleaks) checks that, with its own rules plus the rules in `.gitleaks.toml` for a Proxmox API token, a NetBox token (v1 and v2) and a Slack webhook URL:

```sh
make secrets                 # the working tree and the full git history
pre-commit install           # once per clone: scans what you stage, before every commit
```

CI scans the full git history on every pull request and every push to `main` (the `gitleaks` job in `.github/workflows/terraform.yml`) with a pinned gitleaks release, and fails on any finding. The made-up tokens of the example files and the tests are allowlisted in `.gitleaks.toml`, each by its exact path and exact value.

**If a real secret is found: rotate it first, then remove it from the history.** The steps are in `docs/RUNBOOK.md`, section 15.

## VM portal

The VM portal is a small web page that lists every Terraform-managed VM in NetBox, coloured by how many days it has left, with a page per VM and a **Request delete** button on expired VMs that opens a `vm-delete` issue (it deletes nothing). Start it with `make portal` and open `http://127.0.0.1:8080/`. It needs `NETBOX_URL` and `NETBOX_TOKEN`, and `GITHUB_TOKEN` and `GITHUB_REPOSITORY` for the button. See `docs/RUNBOOK.md`, section 14.

It is written in Go, with only the Go standard library (`net/http`, `html/template`, `encoding/json`): there is nothing to `pip install` and no Go module to download. You need Go; the version is pinned in `go.mod`, and an older Go downloads that version by itself.

| Path | What is there |
|---|---|
| `go.mod` | The Go module, at the repository root, with the pinned Go version |
| `cmd/portal/main.go` | The program: options, the environment, the web server |
| `internal/netbox` | Reads the VMs with `managed_by = terraform` from NetBox, page by page, with a timeout |
| `internal/github` | Finds the open `vm-delete` issues and opens a new one |
| `internal/portal` | The pages (HTTP handlers), with the HTML templates and the CSS in `internal/portal/templates` and `internal/portal/static` |
| `internal/testfakes` | The fake NetBox and fake GitHub that the Go tests use |

`go build -o portal ./cmd/portal` makes one program file with the templates and the CSS inside it. Start it in the repository root, or give it `--config` with the path of `scripts/vm_request_config.json` (the VLANs are read from that file).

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
