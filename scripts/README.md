# Scripts

| Script | What it does |
|---|---|
| `vm_request.py` | Checks a VM request (JSON or YAML) and writes the `terraform.tfvars` for it |
| `netbox_expired_vms.py` | Lists NetBox VMs whose `expires_at` is in the past (cleanup, dry-run by default) |
| `vm_expiry_issue.py` | Keeps one GitHub issue that lists the expired VMs (used by the daily `vm-expiry` workflow) |
| `check_setup.py` | Read-only check, before the first real build, that Terraform, NetBox, Proxmox, the template and the storage are ready (`docs/RUNBOOK.md`, section 4.3) |
| `pr_plan_comment.py` | Posts the Terraform plan as one PR comment, with secrets removed (used by the `terraform-plan` workflow) |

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
- `test_check_setup.py`: a fake NetBox, a fake Proxmox (also over HTTPS with a self-signed certificate, if `openssl` is installed) and a stub `terraform`. Good and bad cases for every check, values read in Terraform's order, only read requests sent, and no token printed even when a server echoes it back.
- `test_runbook.py`: checks `docs/RUNBOOK.md` against the repository. It fails if the runbook names a workflow file, script, workflow name, script subcommand or option, repository path or section link that does not exist, or leaves out a workflow file, secret or variable that the workflows use.
- `test_pr_plan_comment.py`: a fake GitHub API. It covers the comment text (mock, real, failed, did not run, fork, code fence that PR text can't close, cutting long plans), redaction (secret values and token shapes, checked in the comment, the job summary, stdout, stderr and everything sent to GitHub), create / update / unchanged / duplicates / other people's comments / pagination / forks / errors, and the workflow's own shell steps run with a stub `terraform` (mock vs real mode, secrets exported only in real mode, the raw plan never printed).

No GitHub, NetBox, Proxmox or credentials are needed.
CI runs them in the `scripts` job of `.github/workflows/terraform.yml`.
The `check` job there also turns `examples/vm-request.example.json` into tfvars and runs the `tests/request` Terraform check on it.
