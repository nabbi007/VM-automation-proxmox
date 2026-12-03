# Scripts

| Script | What it does |
|---|---|
| `vm_request.py` | Checks a VM request (JSON or YAML) and writes the `terraform.tfvars` for it |
| `netbox_expired_vms.py` | Lists NetBox VMs whose `expires_at` is in the past (cleanup, dry-run by default) |
| `vm_expiry_issue.py` | Keeps one GitHub issue that lists the expired VMs (used by the daily `vm-expiry` workflow) |
| `expiry_warning.py` | Warns the owner on the request issue when a VM expires within 7 days, once per VM and date (used by the daily `vm-expiry` workflow) |
| `slack_alert.py` | Optional Slack alerts for the expiry and drift reports: sent only when the list of problems changes, plus one "all clear" (used by `vm_expiry_issue.py` and `drift_check.py`) |
| `drift_check.py` | Compares NetBox and Proxmox for every Terraform-managed VM (read-only) and keeps one GitHub issue listing the drift (used by the weekly `drift-check` workflow) |
| `vm_resize.py` | Checks a resize request (issue form `vm-resize.yml`) against NetBox and the request limits, refuses a disk shrink, and writes the VM's new `terraform.tfvars` (used by the `vm-resize` workflow) |
| `vm_extend.py` | Sets a new `expires_at` in NetBox after the owner's `/extend <days>` comment and a senior's `extend-approved` label (used by the `vm-extend` workflow) |
| `check_setup.py` | Read-only check, before the first real build, that Terraform, NetBox, Proxmox, the template and the storage are ready (`docs/RUNBOOK.md`, section 4.3) |
| `pr_plan_comment.py` | Posts the Terraform plan as one PR or issue comment, with secrets removed (used by the `terraform-plan` and `vm-resize` workflows) |
| `workflow_shellcheck.py` | Runs `shellcheck` on the shell code of every `run:` step in `.github/workflows`. Prints how to install `shellcheck`, and skips, if it is not installed (used by `make check`) |
| `secret_scan.py` | Runs `gitleaks` with the rules of `.gitleaks.toml` on the working tree (tracked files, and new files that git does not ignore) and on the full git history. Prints how to install `gitleaks`, and skips, if it is not installed (used by `make secrets` and `make check`) |

## VM requests: `vm_request.py`

### The flow

1. A developer opens an issue with the **VM request** form (`.github/ISSUE_TEMPLATE/vm-request.yml`).
   The form adds the `vm-request` label.
2. A senior reviews the issue and adds the **`approved`** label.
3. That label, and nothing else, starts `.github/workflows/vm-request.yml`. The workflow:
   - checks that the person who added the label is in the repository variable `VM_APPROVERS` and did not open the issue. If not, it removes the label, comments, and stops;
   - turns the issue into `request.json` and checks every field;
   - writes `terraform.tfvars` and plans it with Terraform's own validations, using mock providers;
   - uploads `request.json` and `terraform.tfvars` as the artifact `vm-request-<issue number>` and comments the result and the VM's state key on the issue.
     If the request is invalid, it lists every problem and removes the `approved` label. After the developer fixes the issue, a senior adds the label again.

The workflow **builds nothing** and uses no credentials. Running `terraform apply` with the generated file is the next step and is not part of this workflow.

One-time setup in GitHub:

- Create the labels `vm-request` and `approved`.
- Set the repository variable `VM_APPROVERS` (Settings → Secrets and variables → Actions → Variables) to a comma-separated list of senior GitHub logins. While it is unset, nobody can approve.
- Only people with triage access or higher can add labels at all. `VM_APPROVERS` narrows that down to the seniors.

### The request

```yaml
name: dev-kafka-test      # dev-* or test-*, lowercase letters, digits, hyphens, max 63 characters
cpu: 2                    # 1 to 16
ram_gb: 4                 # GiB, 1 to 64
disk_gb: 40               # GiB, 8 to 500
vlan: 99                  # must be listed in vm_request_config.json
owner: dev@wacren.org     # email
reason: Kafka upgrade test  # at most 200 characters
expires_at: "2026-12-30"  # after today, at most 90 days from today
ticket: SUPPORT-1234      # optional if --ticket is given; issues use GH-<issue number>
```

```sh
python3 scripts/vm_request.py check request.yaml -o terraform/terraform.tfvars
python3 scripts/vm_request.py check request.json                # print the tfvars instead
python3 scripts/vm_request.py from-issue event.json -o request.json
python3 scripts/vm_request.py state-key request.yaml           # vm-requests/dev-kafka-test/terraform.tfstate
python3 scripts/vm_request.py state-key --name dev-kafka-test  # the same, from a name
```

`state-key` prints the Terraform state key of the VM. Every VM name has its own key, so two requests never share one state file.
Pass it to `terraform init` as shown in "Shared state with locking" in `terraform/README.md`.
It checks only the name, so it also works for a request whose expiry date has passed and that must be destroyed.
`check` prints the same key after a valid request.

The rules match `terraform/variables.tf`, so a request that passes here also passes Terraform.
`created_at` is the day of the check (UTC), and `ttl_days = expires_at - created_at`.
Unknown fields are errors, so a typo such as `rma_gb` is caught.
Every problem is reported at once, and nothing is written if there is any problem.
Exit codes: `0` valid, `1` invalid request, `3` bad usage or config.

`vm_request_config.json` lists the allowed VLANs with the NetBox prefix for each, and the Proxmox placement that is copied into every tfvars.
When you add a VLAN, add it to the dropdown in the issue form too. A test fails if the two differ.

The generated file holds **no secrets**. `proxmox_endpoint`, `proxmox_api_token`, `netbox_url`, `netbox_api_token` and `ssh_public_keys` come from `TF_VAR_*` CI secrets (see `terraform/README.md`).
Text from the request is escaped, so `${...}` or quotes in the reason can never become Terraform code.

To check a generated file against Terraform's validations without any servers:

```sh
cd terraform
terraform test -test-directory=tests/request -var-file=/path/to/terraform.tfvars
```

JSON needs only the standard library. YAML needs PyYAML: `pip install -r scripts/requirements.txt`.

## Cleanup: `netbox_expired_vms.py`

This is the first step of the cleanup job in `../strong-case.md` section 4.6.
It lists the NetBox VMs with `managed_by = terraform` whose `expires_at` custom field is **in the past**.
A VM that expires today is not listed until the next day.

```sh
export NETBOX_URL=https://netbox.example.org
export NETBOX_TOKEN=...                       # a read-only token is enough for dry-run

./netbox_expired_vms.py                       # dry-run (default): only lists, changes nothing
./netbox_expired_vms.py --json                # same, as JSON (for the daily NOC summary)
./netbox_expired_vms.py --execute             # also sets each expired VM's status to "decommissioning"
```

`--execute` only **marks** the VMs. It does not delete anything. The VM stays in Proxmox and NetBox and keeps its IP.
The real removal is still `terraform destroy` in the VM's own project, so the Terraform state stays correct.

Exit codes: `0` no expired VMs, `1` error, `2` expired VMs found. Cron can alert on `2`.
VMs with a missing or unreadable `expires_at` are reported on stderr and skipped.

Only the Python standard library is used (Python 3.10+).

### Daily report issue: `vm_expiry_issue.py` and the `vm-expiry` workflow

`.github/workflows/vm-expiry.yml` runs every day at 06:00 UTC. You can also start it by hand under **Actions → vm-expiry → Run workflow**.

1. It runs `netbox_expired_vms.py --json` in **dry-run**. Nothing is changed in NetBox or Proxmox.
2. `vm_expiry_issue.py` reads that report and keeps **one** GitHub issue, labelled `vm-expiry`, with a table of the expired VMs: name, owner, expiry date, days overdue and NetBox ID.

| Expired VMs? | Report issue open? | What happens |
|---|---|---|
| yes | no | A new issue is opened. The `vm-expiry` label is created if it is missing |
| yes | yes | The open issue is updated with today's list. Editing the body sends no notification |
| no | yes | A comment is added and the issue is closed |
| no | no | Nothing |

If more than one report issue is open (for example one was reopened by hand), the oldest is kept and the others are closed as duplicates.
Only issues with the `vm-expiry` label whose body starts with the hidden marker `<!-- vm-expiry-report -->` count as report issues. Other issues and pull requests are never touched.
Values from NetBox are shown as code, so an owner field such as `@someone` does not ping anyone or add markdown.

If NetBox can't be reached or the report is malformed, the run fails and the issue is left as it is. A failed check never closes the issue.

**Setup:** add the repository secrets `NETBOX_URL` and `NETBOX_TOKEN` (Settings → Secrets and variables → Actions → Secrets). A read-only NetBox token is enough.
Until both are set, the workflow skips with a notice ("the repository secret(s) ... are not set") and does not fail.
The NetBox token goes only to the NetBox step, and the GitHub token only to the issue step. Two runs never overlap, so they cannot open two issues.

To try it by hand with a saved report:

```sh
GITHUB_TOKEN=... GITHUB_REPOSITORY=owner/repo python3 scripts/vm_expiry_issue.py expired.json
```

### Warning before expiry: `expiry_warning.py`

The same daily `vm-expiry` run then warns owners, in two steps so each token goes only where it is needed:

1. `expiry_warning.py find --days 7` (NetBox token, read-only) writes the VMs whose `expires_at` is from today to today + 7 to `out/expiring.json`.
2. `expiry_warning.py post out/expiring.json` (GitHub token only) comments on each VM's request issue. The issue is the VM's NetBox `ticket` (`GH-42` = issue 42), and the comment mentions the person who opened it and says how many days are left.

Each warning has a hidden marker `<!-- vm-expiry-warning vm=<id> expires=<date> -->`. If a bot comment with that marker is already on the issue, nothing is posted. So there is one warning per VM and expiry date; an extended VM is warned again for its new date. Issues without the `vm-request` label and pull requests are never commented on.

### Extending a VM: `vm_extend.py` and the `vm-extend` workflow

1. The owner (the person who opened the request issue) comments `/extend 30`.
2. A senior from `VM_APPROVERS`, not the owner, adds the label `extend-approved`. That starts `.github/workflows/vm-extend.yml`.
3. `vm_extend.py` reads the owner's newest `/extend` comment written before the label, finds the one Terraform-managed NetBox VM with `ticket = GH-<issue>`, and checks that `expires_at + days` is after today and at most 90 days from today. Only then it sets `expires_at` in NetBox. Proxmox is not touched.
4. It comments the result (extended, or refused and why) and removes the label. Each `/extend` comment works once.

**Setup:** create the label `extend-approved`, and set `NETBOX_WRITE_TOKEN` (a NetBox token that may change virtual machines) as a secret of the environment `vm-extend`, limited to `main`. The extension changes only NetBox: don't `terraform apply` the VM's old `terraform.tfvars` afterwards (see `docs/RUNBOOK.md`, section 8).

### Resizing a VM: `vm_resize.py` and the `vm-resize` workflow

1. Someone opens an issue with the **VM resize** form (`.github/ISSUE_TEMPLATE/vm-resize.yml`, label `vm-resize`): VM name, new CPU, new RAM, new disk, reason.
2. A senior from `VM_APPROVERS`, not the person who opened it, adds `resize-approved`. That starts `.github/workflows/vm-resize.yml`.
3. `vm_resize.py` checks the approver and the sizes (the limits of `vm_request.py`), finds the VM in NetBox (it must have `managed_by = terraform` and must not have expired), refuses a smaller disk or no change, and writes the new `terraform.tfvars`. Only the size comes from the issue. Owner, purpose, ticket, `created_at`, `expires_at` and the VLAN (from the primary IP) come from NetBox, so an extension is kept. A refusal is commented on the issue and the label is removed.
4. The tfvars is planned with the mock providers and uploaded as the artifact `vm-resize-<issue>`. `pr_plan_comment.py --about-file` posts one plan comment on the issue, with the old and new size.

The workflow uses the read-only `NETBOX_TOKEN` and changes nothing. NOC applies the tfvars by hand (`docs/RUNBOOK.md`, section 10). **Setup:** create the labels `vm-resize` and `resize-approved`.

## Drift check: `drift_check.py` and the `drift-check` workflow

`.github/workflows/drift-check.yml` runs every Monday at 07:00 UTC, and by hand under **Actions → drift-check → Run workflow**.

1. `drift_check.py check --json out/drift.json` (NetBox and Proxmox tokens, both read-only) prints one line per problem and exits 2 if there is drift, 0 if not, 1 on an error:
   - a VM in NetBox with `managed_by = terraform` that is not in Proxmox;
   - a VM in Proxmox with the `terraform` tag that is not in NetBox;
   - a VM whose CPU (cores × sockets), RAM, boot disk size or IP (cloud-init `ipconfig0` against the NetBox primary IPv4) differs;
   - a VM whose IP address is the same but whose prefix length differs, as its own line (`ip prefix length differs for ...`);
   - a VM that is managed by Terraform in NetBox but has lost its `terraform` tag in Proxmox. The tags are read from the VM's own config, not from the cluster list, which is a cache;
   - a name used twice, so the two sides can't be matched.
2. `drift_check.py issue out/drift.json` (GitHub token only) keeps one issue labelled `vm-drift`, with the same open / update / close / duplicates logic as the expiry report (`sync_issue` in `vm_expiry_issue.py`).

Proxmox is read through `GET /cluster/resources?type=vm` and `GET /nodes/<node>/qemu/<vmid>/config`, so the token needs only `VM.Audit` (the `PVEAuditor` role). Errors show only the request path, never the Proxmox address.

**Setup:** the repository secrets `NETBOX_URL`, `NETBOX_TOKEN`, `PROXMOX_ENDPOINT` and `PROXMOX_API_TOKEN`. Until all four are set, the workflow skips with a notice ("drift-check skipped") that names the missing ones, and does not fail. The runner must reach both servers, so in practice a self-hosted runner.

## Slack alerts: `slack_alert.py`

Optional, for the `vm-expiry` and `drift-check` workflows. With the repository secret `SLACK_WEBHOOK_URL` set, `vm_expiry_issue.py` and `drift_check.py issue` post to Slack only when the list of problems changed since the last alert, and one "all clear" when it becomes empty. Without the secret they send nothing and print nothing about Slack.

The last alerted list is kept in the open report issue as a hidden line `<!-- slack-alerted: <hash>,<hash> -->`, one short hash per problem. No open issue means the last state was "all clear". The line is moved only after Slack accepted the message, so a failed alert is sent again on the next run. The issue is always updated first, and a Slack error fails the run after that. The webhook URL is never printed. Values from NetBox and Proxmox are escaped, so they can't add links or `<!channel>` mentions. Details: `docs/RUNBOOK.md`, section 12.

## Plan on every pull request: `pr_plan_comment.py` and the `terraform-plan` workflow

`.github/workflows/terraform-plan.yml` runs on every pull request. It plans the example request `examples/vm-request.example.json` and keeps **one** comment on the PR with the plan. Every new push updates that same comment.

| Secrets | What runs |
|---|---|
| All five set: `PROXMOX_ENDPOINT`, `PROXMOX_API_TOKEN`, `NETBOX_URL`, `NETBOX_TOKEN`, `SSH_PUBLIC_KEYS` | **Real plan** against Proxmox and NetBox, with empty local state (every resource shows as new). Nothing is changed |
| Any missing, and always on PRs from forks | **Mock plan**: `terraform test -verbose` with the mock providers from `terraform/tests`, which prints the plan. Nothing is contacted. The comment names the missing secrets |

Missing secrets never fail the PR. A plan that really fails (for example a Terraform error) does fail it. The comment is still posted first, so the PR shows why.
`SSH_PUBLIC_KEYS` is a JSON list, for example `["ssh-ed25519 AAAA... noc-ops"]`.

**One comment.** The comment is found by its author (`github-actions[bot]`) and a hidden marker (`<!-- terraform-plan-comment -->`).

| Comment on the PR? | What happens |
|---|---|
| no | One is created |
| yes | It is updated. Nothing is sent if the text is the same (a re-run) |
| more than one | The oldest is kept and the others are deleted |

Comments by anyone else are never edited, even if they contain the marker.

**No secrets in the comment or the log:**

- The plan step writes its output to a file and never prints it. A raw plan or error can hold a secret value. A real run that can't reach NetBox prints the NetBox URL, for example.
- Before anything is shown, the script replaces each secret's value with `***`. It also replaces each line of it, each item of the SSH key list, the secret part of the Proxmox token, and the host of each URL.
- Token shapes are removed even if they aren't listed: Proxmox, NetBox and GitHub tokens, AWS keys, private keys, `Authorization` headers, and `password = "..."`.
- Only the redacted text goes to the PR comment and the job summary. Secrets appear only in the `env:` of the three steps that need them, never inside a script.

**Forks** get a read-only token and no secrets, so they get a mock plan in the job summary and no comment. The job still passes.

**Before you add the real secrets:** anyone who can push a branch to this repository can change the Terraform code in a PR. For example, they could point the NetBox provider at their own server and receive the token. Use **read-only** tokens for this workflow: a NetBox token without write access, and a Proxmox token with only the `PVEAuditor` role. Never use the tokens that `terraform apply` uses. The real plan also needs a runner that can reach Proxmox and NetBox. GitHub-hosted runners can't reach internal servers, so this means a self-hosted runner.

## Tests

```sh
pip install -r scripts/requirements.txt             # PyYAML, for the YAML tests
python3 -m unittest discover -s scripts/tests -v    # from the repo root
```

- `test_vm_request.py`: good and bad requests (each field and limit, the 90-day rule, JSON and YAML), the tfvars output and escaping, issue form parsing, and a check that the issue form matches the script and the VLAN config, and the state key (one key per name, bad names refused).
- `test_netbox_expired_vms.py`: starts a fake NetBox HTTP server on `127.0.0.1` that returns paginated VM lists.
- `test_vm_expiry_issue.py`: a fake GitHub API and a fake NetBox. It covers the issue text (columns, sorting, escaping), opening, updating, leaving an unchanged issue alone, closing, duplicates, pagination, errors that must not close the issue, a full open → update → close run from NetBox data, and checks on the workflow file (schedule, dry-run, secrets).
- `test_expiry_warning.py`: a fake NetBox and a fake GitHub (`tests/fakes.py`). The 7-day window (today and day 7 included), the comment text and mention, never twice for the same VM and date (reruns, later days, a marker pasted by a person, a marker on a later page), a new warning for a new date, skipped tickets and issues, one failing VM not blocking the others, a full find → post run over several days, and the workflow steps and their tokens.
- `test_vm_extend.py`: the same fakes. A successful extension (only `expires_at` changes, the label is removed), the 90-day limit (exactly 90 allowed, more refused), and refusals: not a senior, the owner approving, no `VM_APPROVERS`, no or invalid `/extend`, commands by others, comments written or edited after the label, a command used twice, no or two VMs in NetBox, hand-built VMs, missing secrets. Also a NetBox outage and the workflow file.
- `test_vm_resize.py`: the same fakes. The limits (same as a request), a refused disk shrink, refused non-senior and self-approval, a VM that is missing or not managed by Terraform, expired, or has bad NetBox data, all size problems listed at once, a NetBox outage; the tfvars matches what `vm_request.py` writes for that VM and keeps an extended `expires_at`; the issue form matches the script; the plan comment on the issue (created, then updated); the workflow file. If `terraform` is installed and `terraform/` is initialised, Terraform checks the generated tfvars too.
- `test_drift_check.py`: a fake NetBox, a fake Proxmox and a fake GitHub (`tests/fakes.py`). No drift (also with hand-built VMs, untagged VMs, templates and containers around, two sockets, a virtio disk), each kind of drift on its own (missing in Proxmox, missing in NetBox, CPU, RAM, disk, IP address and prefix, lost tag, name used twice, missing values), one line per problem, only GET requests, NetBox and Proxmox errors that report nothing and show no address; the issue (open, update each week, unchanged, close, duplicates, other issues untouched, escaping, bad reports); a three-week end-to-end run; the workflow file, and its skip step run with `bash`.
- `test_slack_alert.py`: a fake Slack webhook with the fake GitHub, NetBox and Proxmox. New problems (one message), the same problems again (none, also in another order and on reruns), a changed list (only the new ones, with new and resolved counts), all clear (once, then nothing), no secret (nothing sent, nothing printed), the secret added later, failed alerts sent again next run, a failed all clear, an unreachable webhook and Slack error text never showing the URL, escaping, both reports, and a run from NetBox and Proxmox to Slack. The test base sets `SLACK_WEBHOOK_URL` to empty, so a real webhook in your shell is never used.
- `test_check_setup.py`: a fake NetBox, a fake Proxmox (also over HTTPS with a self-signed certificate, if `openssl` is installed) and a stub `terraform`. Good and bad cases for every check, values read in Terraform's order, only read requests sent, and no token printed even when a server echoes it back.
- `test_runbook.py`: checks `docs/RUNBOOK.md` against the repository. It fails if the runbook names a workflow file, script, workflow name, script subcommand or option, repository path or section link that does not exist, or leaves out a workflow file, secret or variable that the workflows use.
- `test_pr_plan_comment.py`: a fake GitHub API. It covers the comment text (mock, real, failed, did not run, fork, code fence that PR text can't close, cutting long plans), redaction (secret values and token shapes, checked in the comment, the job summary, stdout, stderr and everything sent to GitHub), create / update / unchanged / duplicates / other people's comments / pagination / forks / errors, and the workflow's own shell steps run with a stub `terraform` (mock vs real mode, secrets exported only in real mode, the raw plan never printed).
- `test_end_to_end.py`: one VM's whole life with the shared fakes (`tests/fakes.py`) and Terraform's mock providers, each step on its own fixed date: request issue, `approved` and the workflow's approver check, `vm_request.py`, `terraform test` (the VM is then put in the fake NetBox and Proxmox from the plan), the 7-day warning (once), `/extend 30` with `extend-approved`, a resize with its plan comment, a drift check with no drift, a new warning for the new date, and the expiry: the daily issue and exactly one Slack alert over two days. Needs `terraform` and an initialised `terraform/`, otherwise it is skipped (`make check` makes it fail instead).
- `test_workflow_shellcheck.py`: a stub `shellcheck`. Which shell a step uses (step, job, workflow, default bash), other shells left out, `${{ }}` replaced before the check, every `run:` step of the real workflows read, the skip when `shellcheck` is not installed, a reported problem, and that the `Makefile` and the `make-check` CI job run every check, ruff and mypy included. It also checks that `pyproject.toml` covers all of `scripts/` with no excluded files or turned-off rules, that the tools in `requirements-dev.txt` are pinned, that coverage counts only the scripts and has a minimum of at least 99 with no `# pragma: no cover` in the scripts, and that CI uploads the HTML coverage report.
- `test_workflow_security.py`: security rules for every file in `.github/workflows`. It fails if an action is not pinned to a full commit SHA with the version in a comment, if a workflow has no top-level `permissions:` or more than `contents: read` there, if a job has no `permissions:` or no `timeout-minutes:`, if a workflow uses `pull_request_target`, or if a `${{ github.event... }}` value is put straight into a `run:` script (it must go through `env:`). It also checks `.github/dependabot.yml` (weekly updates for the actions and for `requirements.txt`), and that each rule catches a bad workflow.

- `test_scripts_run.py`: starts every program in this directory as the workflows do (`python3 scripts/<name>.py --help`, and with a wrong option). Each must print its usage and never a traceback. The other tests call `main()` directly, so only this one sees a script that fails when started as a file.
- `test_secret_scan.py`: the secret scan. Checks that every allowlist in `.gitleaks.toml` is one exact path with exact values, runs `secret_scan.py` with a stub gitleaks, and, if gitleaks is installed, writes a made-up token of each kind into a temp file and checks that it is found, and that the made-up values of the example files and the test fakes are not reported. See `docs/RUNBOOK.md`, section 15.

No GitHub, NetBox, Proxmox or credentials are needed.
`make check` in the repository root runs these tests together with the Terraform checks, `actionlint`, `shellcheck`, `ruff` and `mypy` on all of `scripts/`, and the test coverage of the scripts (see the top-level `README.md`). For ruff, mypy and coverage: `pip install -r scripts/requirements-dev.txt`.

The VM portal is not in this directory: it is Go (`cmd/portal` and `internal/` in the repository root), with its own fake NetBox and fake GitHub in `internal/testfakes`. It reads the VLANs from `vm_request_config.json` here.

**Coverage:** `make coverage` runs all of these tests under `coverage.py`, prints for each script the lines that no test ran, writes an HTML report to `htmlcov/`, and fails if less than 99 % of the scripts' lines and branches are run (`fail_under` in `pyproject.toml`). The tests are not counted. See `docs/RUNBOOK.md`, section 13.
CI runs them in the `scripts` job of `.github/workflows/terraform.yml`.
The `check` job there also turns `examples/vm-request.example.json` into tfvars and runs the `tests/request` Terraform check on it.
