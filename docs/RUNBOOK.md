# VM runbook

How a test or dev VM is requested, approved, built, kept, extended and removed with this repository, and what to do when something fails.

`scripts/tests/test_runbook.py` checks that every workflow file, script, script option, secret and variable named here exists in the repository. If you rename one of them, update this file in the same change.

## Who does what

| Role | Does |
|---|---|
| **Developer** | Asks for a VM with the issue form. Owns the VM until it is removed. |
| **Senior** | Approves a request by adding the `approved` label, an extension by adding the `extend-approved` label, and a resize by adding the `resize-approved` label. Must be listed in the `VM_APPROVERS` variable. |
| **NOC** | Runs `terraform apply` to build or resize an approved VM, and `terraform destroy` to remove an expired one. Looks after the secrets, the state store and failures. |

## The life of a VM

| Step | Who | How | Automatic? |
|---|---|---|---|
| 1. Ask | Developer | Issue form **VM request** | — |
| 2. Approve | Senior | Add the `approved` label | — |
| 3. Check | `vm-request` workflow | Checks the request, writes `terraform.tfvars`, comments on the issue | Yes |
| 4. Build | NOC | `terraform apply` with that `terraform.tfvars` | **No**, by hand |
| 5. Watch | `vm-expiry` workflow | Every day at 06:00 UTC: one issue that lists the expired VMs, and a warning on the request issue of every VM that expires within 7 days | Yes |
| 6a. Extend | Developer + senior | Comment `/extend 30`, add the `extend-approved` label. The `vm-extend` workflow changes `expires_at` in NetBox | Yes, after the label |
| 6b. Remove | NOC | `terraform destroy`. Anyone can ask for it with **Request delete** in the VM portal ([section 14](#14-the-vm-portal)) | **No**, by hand |
| Every Monday: Drift check | `drift-check` workflow | Compares NetBox and Proxmox, keeps one issue that lists the differences | Yes. Fixing them is **by hand** |
| Any time: Resize | Developer + senior + NOC | Issue form **VM resize**, add the `resize-approved` label. The `vm-resize` workflow checks it and comments the plan. NOC runs `terraform apply` | Check yes, apply **by hand** |

No workflow ever creates, changes or deletes a VM in Proxmox. Only a person who runs `terraform apply` or `terraform destroy` does. The one thing a workflow changes is the `expires_at` date of a VM in NetBox, by the `vm-extend` workflow after a senior approved it.

Commands below start in the repository root, unless they start with `cd terraform`. They need `bash`, `python3` (3.10 or newer), the GitHub CLI `gh`, and Terraform 1.10 or newer (CI uses 1.17).

---

## 1. Ask for a VM (developer)

1. In GitHub, go to **Issues → New issue → VM request**. The form is `.github/ISSUE_TEMPLATE/vm-request.yml`. It adds the `vm-request` label by itself.
2. Fill in every field:

   | Field | Rule |
   |---|---|
   | VM name | Starts with `dev-` or `test-`. Lowercase letters, digits and hyphens, at most 63 characters, no hyphen at the end. Example: `dev-kafka-test` |
   | CPU cores | Whole number, 1 to 16 |
   | RAM (GiB) | Whole number, 1 to 64 |
   | Disk (GiB) | Whole number, 8 to 500 |
   | VLAN | Pick one from the list |
   | Owner email | The person who owns the VM |
   | Reason | Why you need it, at most 200 characters |
   | Expiry date | `YYYY-MM-DD`. After the day of **approval** and at most 90 days after it |

3. Submit the issue and tell a senior. The issue number becomes the ticket of the VM, for example issue 42 becomes `GH-42`.

The 90 days count from the day the senior approves, not from the day you open the issue. If the approval comes late, an expiry date near the limit can become too far away, and the check then asks you to pick an earlier date.

## 2. Approve a request (senior)

Before you approve, check that the size is reasonable, the VLAN is right and the expiry date is not longer than needed.

Approve by adding the label `approved` in the issue's sidebar, or:

```sh
gh issue edit 42 --add-label approved
```

The approval counts only if:

- your GitHub login is in the repository variable `VM_APPROVERS`, and
- you did not open the issue yourself.

Otherwise the workflow removes the label again and says why in a comment.

## 3. What happens after the `approved` label

Adding the label starts the `vm-request` workflow (`.github/workflows/vm-request.yml`). Nothing else starts it: opening, editing or commenting on the issue doesn't. It only runs for issues that also have the `vm-request` label.

The workflow:

1. checks who added the label (see above);
2. reads the request from the issue (`scripts/vm_request.py from-issue`) and checks every field (`scripts/vm_request.py check`);
3. writes `terraform.tfvars` for the VM and checks it against all of Terraform's own rules, with mock providers. Nothing is contacted;
4. uploads `request.json` and `terraform.tfvars` as the artifact `vm-request-<issue number>`;
5. comments the result on the issue.

| The comment says | Meaning | What to do |
|---|---|---|
| The **approved** label was removed: ... is not in VM_APPROVERS | The approver is not a senior | A senior from `VM_APPROVERS` approves |
| ... cannot be approved by the person who opened it | Self-approval | Another senior approves |
| ... VM_APPROVERS is not set, so nobody can approve yet | Setup is missing | NOC sets `VM_APPROVERS` (see [Secrets and variables](#repository-secrets-and-variables)) |
| The request is **not valid** | A field breaks a rule. Every problem is listed. The label is removed | The developer edits the issue, then a senior adds `approved` again |
| The request passed the checks, but **Terraform rejected the generated tfvars** | The script and Terraform disagree. This is a bug, not the developer's fault | NOC: see [A failed plan](#a-failed-plan) |
| The request is valid and the `terraform.tfvars` is ready | Done. The comment shows the tfvars, the artifact name, a link to the run and the **state key** of the VM | NOC builds the VM (next section) |

The generated `terraform.tfvars` holds no secrets. The workflow builds nothing.

## 4. Build the VM (NOC)

### 4.1 Get the request files

The approval comment links the workflow run, for example `https://github.com/OWNER/REPO/actions/runs/123456789`. The last number is the run ID.

```sh
ISSUE=42
RUN_ID=123456789
DIR="$HOME/vm-requests/$ISSUE"
gh run download "$RUN_ID" -n "vm-request-$ISSUE" -D "$DIR"
ls "$DIR"   # request.json  terraform.tfvars
```

Keep these files outside the repository. GitHub deletes artifacts after the repository's retention period (90 days by default). [Section 9](#9-remove-an-expired-vm-terraform-destroy) shows how to rebuild them if they are gone.

### 4.2 Set the credentials

Use your own write tokens here. Never use the read-only tokens stored as repository secrets.
`read -rs` reads a value without showing it and without putting it in your shell history.

```sh
read -rsp 'State store access key: ' AWS_ACCESS_KEY_ID; echo; export AWS_ACCESS_KEY_ID
read -rsp 'State store secret key: ' AWS_SECRET_ACCESS_KEY; echo; export AWS_SECRET_ACCESS_KEY

export TF_VAR_proxmox_endpoint='https://pve01.example.org:8006/'
read -rsp 'Proxmox API token: ' TF_VAR_proxmox_api_token; echo; export TF_VAR_proxmox_api_token
export TF_VAR_netbox_url='https://netbox.example.org'
read -rsp 'NetBox API token: ' TF_VAR_netbox_api_token; echo; export TF_VAR_netbox_api_token
export TF_VAR_ssh_public_keys='["ssh-ed25519 AAAA... noc-ops"]'
```

### 4.3 Check the setup

Before the first real build on a machine, and again after anything changed (a new token, template, storage or node), run the setup check. It needs the credentials from 4.2 and the VM's `terraform.tfvars` from 4.1:

```sh
export NETBOX_URL="$TF_VAR_netbox_url"
export NETBOX_TOKEN="$TF_VAR_netbox_api_token"
python3 scripts/check_setup.py --var-file "$DIR/terraform.tfvars"
```

**It changes nothing.** It runs `terraform version` and sends only read requests to NetBox and Proxmox. It never runs `terraform init`. Tokens are never shown.

It prints one line per check, `OK` or `FAIL`. Each `FAIL` line ends with `Fix:` and what to do. Build only when the last line says `All 13 checks passed. Nothing was changed.` (14 with a separate cloud-init storage) and the exit code is 0.

```text
OK    terraform          Terraform 1.17.2 is installed (needs >= 1.10.0).
OK    netbox-api         NetBox 4.1.3 answers at https://netbox.example.org.
FAIL  template           VM 9000 (tpl-ubuntu-2404) is a normal VM, not a template. Fix: Convert it to a template in Proxmox, ...
```

| Check | Passes when |
|---|---|
| `terraform` | Terraform is installed and matches `required_version` in `terraform/versions.tf` |
| `netbox-url`, `netbox-token` | `NETBOX_URL` and `NETBOX_TOKEN` are set, and match `TF_VAR_netbox_url` and `TF_VAR_netbox_api_token` if those are set |
| `netbox-api` | NetBox answers at `NETBOX_URL` |
| `netbox-vms`, `netbox-prefixes` | The token can read virtual machines and prefixes, and the VM's prefix (`netbox_prefix`) is in NetBox |
| `var-file` | The var file can be read and sets `proxmox_node` and `template_vm_id`, and `terraform/terraform.tfvars` does not exist |
| `proxmox-endpoint`, `proxmox-token` | The endpoint is set, and the token looks like `USER@REALM!TOKENID=SECRET` |
| `proxmox-api` | Proxmox answers and accepts the token |
| `proxmox-node` | `proxmox_node` is in the cluster and online |
| `template` | `template_vm_id` exists, is a template, and is on `proxmox_node` |
| `storage` | `datastore_id` exists on `proxmox_node`, is active and can hold disk images. `cloudinit-storage` checks the same for `cloudinit_datastore_id`, if it names another storage |

A check that needs an earlier one, for example `template` after `proxmox-api`, says "Not checked" when the earlier one failed. Fix the first `FAIL` and run it again.

Values are read the way Terraform reads them: the var file first, then `TF_VAR_<name>`, then the default in `terraform/variables.tf`. The node, template and storage in every var file come from `scripts/vm_request_config.json` (`placement`), so fix them there. Then the request has to be approved again, so the `vm-request` workflow writes a new var file.

It does **not** check the state store (`backend.hcl`, `AWS_ACCESS_KEY_ID`), the SSH keys, the network bridge, or that a linked clone uses the template's own storage. `terraform init` and `terraform plan` report those.

### 4.4 Connect to the VM's state

Run `terraform init` with the backend file and the VM's own state key, as in [section 6](#6-terraform-init-with-backendhcl-and-the-per-vm-state-key):

```sh
cd terraform
test ! -e terraform.tfvars || echo "STOP: move terraform/terraform.tfvars away first"
terraform init -reconfigure \
  -backend-config=backend.hcl \
  -backend-config="key=$(python3 ../scripts/vm_request.py state-key "$DIR/request.json")"
```

Why no `terraform/terraform.tfvars`: Terraform always loads that file as well as the one you pass with `-var-file`. Values left over in it from another VM, such as `gateway`, would quietly be added to this VM.

### 4.5 Plan and apply

```sh
terraform apply -var-file="$DIR/terraform.tfvars"
```

Terraform shows the plan first and waits for `yes`. For a new VM, expect `Plan: 5 to add, 0 to change, 0 to destroy.` Read the plan as described in [section 5](#5-read-a-terraform-plan). Type `yes` only if it matches the request.

### 4.6 Hand it over

```sh
terraform output -raw ssh_command
terraform output -raw expires_at
gh issue comment "$ISSUE" --body "Built. Log in with: $(terraform output -raw ssh_command). Expires: $(terraform output -raw expires_at)."
```

Leave the request issue open while the VM exists. It is the VM's record.

## 5. Read a Terraform plan

### On a pull request: the `terraform-plan` comment

Every pull request runs the `terraform-plan` workflow (`.github/workflows/terraform-plan.yml`). It keeps **one** comment on the PR and updates it on every push. It does not add a new comment each time.

This plan is for **reviewing changes to the Terraform code**. It always plans the example request `scripts/examples/vm-request.example.json`, not a real VM request.

How to read the comment:

| Part | Meaning |
|---|---|
| `### Terraform plan: ✅ Plan: 5 to add, 0 to change, 0 to destroy` | The plan worked. For the example request, 5 to add is normal: the NetBox VM record, its interface, the IP, the primary IP link and the Proxmox VM |
| `### Terraform plan: ❌ failed (exit code N)` | The plan failed. The output is shown open below. The PR check fails too |
| `### Terraform plan: ❌ did not run` | An earlier step failed. Open the workflow run |
| **Mock plan.** | The Proxmox and NetBox secrets are not all set, or the PR comes from a fork. The plan ran against fake providers. IDs and IP are fake. The comment names the missing secrets. This never fails the PR |
| **Real plan** | All secrets are set. The plan asked the real Proxmox and NetBox, with empty state, so every resource shows as new. Nothing was changed |
| `Commit abc1234` | The commit the plan is for. If it is not your latest push, the new run is still going |
| **Show plan** | The full plan. Secrets appear as `***` |

On a PR from a fork there is no comment, only the job summary of the run.

### Reading the plan itself

| Symbol | Meaning |
|---|---|
| `+` | will be created |
| `~` | will be changed in place |
| `-/+` or `+/-` | will be **destroyed and created again** (replaced) |
| `-` | will be destroyed |
| `(known after apply)` | Known only after apply. The IP address is always shown like this, because NetBox hands it out only when the VM is created |

Stop and ask before you apply if a plan for an **existing** VM shows `-/+`, `-` or `destroy` for `proxmox_virtual_environment_vm.this`. That would rebuild or delete the VM.

## 6. `terraform init` with `backend.hcl` and the per-VM state key

The state of every VM is kept in a shared S3-compatible store (for example MinIO), under its own key:

```
vm-requests/<vm name>/terraform.tfstate
```

So two VMs never share a state file, and locking works per VM.

**Once per machine:** copy the example and fill in the bucket and the endpoint. Don't put credentials or a `key` in it; `backend.hcl` is git-ignored.

```sh
cd terraform
cp backend.hcl.example backend.hcl
```

**Every time you work on a VM:**

```sh
cd terraform
terraform init -reconfigure \
  -backend-config=backend.hcl \
  -backend-config="key=$(python3 ../scripts/vm_request.py state-key --name dev-kafka-test)"
```

- Always get the key from `scripts/vm_request.py state-key`. Never type it by hand. It also reads a request file: `python3 ../scripts/vm_request.py state-key "$DIR/request.json"`. It refuses names that break the naming rule, so a key can't point at another VM.
- Use `-reconfigure` every time. Without it, switching to another VM stops with "Backend configuration changed".
- **Never answer that message with `-migrate-state`.** That would copy the last VM's state into the new VM's key.
- To see that you are on the right VM: `terraform state list` must show `proxmox_virtual_environment_vm.this` and the other resources of that VM. For a VM that hasn't been built yet, the list is empty.
- `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` must be set (section 4.2).

Checks that need no state, for example on your laptop or in CI: `terraform init -backend=false`.
More details, including a local-state trial, are in `terraform/README.md`.

## 7. The daily expiry issue

The `vm-expiry` workflow (`.github/workflows/vm-expiry.yml`) runs every day at 06:00 UTC. To run it now, use **Actions → vm-expiry → Run workflow**, or:

```sh
gh workflow run vm-expiry.yml
```

It runs `scripts/netbox_expired_vms.py --json`, which lists the VMs in NetBox with `managed_by = terraform` whose `expires_at` date has passed. This is **dry-run only**: nothing is changed in NetBox or Proxmox. A VM is listed from the day after its expiry date.

`scripts/vm_expiry_issue.py` then keeps **one** issue with the label `vm-expiry`, titled for example "Expired VMs: 2 VMs past expiry". The issue has a table with each VM's name, owner, expiry date, days overdue and NetBox ID.

| Expired VMs? | Report issue open? | What happens |
|---|---|---|
| yes | no | A new issue is opened |
| yes | yes | The same issue is updated with today's list |
| no | yes | A comment is added and the issue is closed |
| no | no | Nothing |

There is never more than one open report. If someone reopens an old one, the oldest is kept and the others are closed as duplicates. Don't close the report by hand: the next run would open a new one while VMs are still expired.

For each VM in the list, the owner either extends it ([section 8](#8-extend-a-vm)) or NOC removes it ([section 9](#9-remove-an-expired-vm-terraform-destroy)).

With the optional `SLACK_WEBHOOK_URL` secret, the same run also posts to Slack when the list of expired VMs changes, and once "all clear" when it becomes empty ([section 12](#12-slack-alerts-optional)).

### 7.1 The warning before a VM expires

In the same daily run, after the report issue, the workflow warns the owner of every VM that expires **within the next 7 days** (from today to today + 7, both included):

1. `scripts/expiry_warning.py find --days 7` reads NetBox, with the same read-only token, and writes the list to a file.
2. `scripts/expiry_warning.py post` comments on each VM's **request issue**. It only gets the GitHub token.

The request issue is found from the VM's `ticket` custom field in NetBox: `GH-42` is issue 42. The comment mentions the person who opened that issue, so they get a notification, and says how many days are left, for example:

> @alice, the VM `dev-kafka-test` expires in **7 days**, on **2026-12-08** (7 days left).
> To keep it longer, comment `/extend <days>` on this issue, for example `/extend 30`, and ask a senior to add the label `extend-approved`. ...

The same warning is **never posted twice**. Each warning holds a hidden marker with the NetBox VM ID and the expiry date. If the workflow already posted that marker on the issue, nothing is posted, also on a rerun or the next days. So each VM gets one warning per expiry date. After an extension, the new date gets its own warning when it comes near.

The run's summary lists what was done for each VM. Lines that start with `skipped` need NOC:

| Line | Meaning | What to do |
|---|---|---|
| `skipped dev-x: ticket 'SUPPORT-1234' is not GH-<issue number>` | The VM was not built from a request issue | Tell the owner by hand |
| `skipped dev-x: #42 is not a vm-request issue` | The ticket points at an issue without the `vm-request` label, or at a pull request | Check the `ticket` field in NetBox |
| `error: dev-x: ... HTTP 404` | The issue does not exist (any more). The other VMs are still warned, and the run fails | Check the `ticket` field in NetBox |

Run it by hand, for example to see which VMs would be warned:

```sh
export NETBOX_URL='https://netbox.example.org'
read -rsp 'NetBox token (read): ' NETBOX_TOKEN; echo; export NETBOX_TOKEN
python3 scripts/expiry_warning.py find --days 7 > expiring.json   # reads NetBox only
```

Optional: NOC can mark expired VMs as `decommissioning` in NetBox before removing them. This needs a NetBox token with write access, so run it on your own machine, never in a workflow:

```sh
export NETBOX_URL='https://netbox.example.org'
read -rsp 'NetBox token (write): ' NETBOX_TOKEN; echo; export NETBOX_TOKEN
python3 scripts/netbox_expired_vms.py             # dry-run: shows what would change
python3 scripts/netbox_expired_vms.py --execute   # sets the status; deletes nothing
```

## 8. Extend a VM

1. **Developer (the owner):** comment on the VM's request issue:
   ```text
   /extend 30
   ```
   The number is how many days are **added to the current expiry date**. Only a comment by the person who opened the issue counts. If there are several, the newest counts.
2. **Senior:** check that the extension is needed, then add the label `extend-approved`:
   ```sh
   gh issue edit 42 --add-label extend-approved
   ```

Adding the label starts the `vm-extend` workflow (`.github/workflows/vm-extend.yml`). The comment alone does not. The workflow runs `scripts/vm_extend.py`, which:

1. checks that the person who added the label is in `VM_APPROVERS` and is not the owner;
2. reads the owner's newest `/extend <days>` comment. Comments written or edited after the label was added are not used, because the senior did not see them;
3. finds the one VM in NetBox with `managed_by = terraform` and `ticket = GH-<issue number>`;
4. computes the new date, the current `expires_at` + the days, and checks that it is after today and **at most 90 days from today** (UTC);
5. only then changes `expires_at` of that VM in NetBox. Nothing else is changed in NetBox, and Proxmox is not touched.

It always comments the result on the issue and removes the `extend-approved` label, so the next extension needs a new approval. Each `/extend` comment can be used only once.

| The comment says | Meaning | What to do |
|---|---|---|
| Extended `dev-x`: `expires_at` is now **...** | Done. The next daily run drops the VM from the expiry issue | Nothing |
| **refused**: ... is not in VM_APPROVERS | The label was added by someone who is not a senior | A senior adds the label |
| **refused**: ... cannot be approved by the owner of the VM | Self-approval | Another senior adds the label |
| **refused**: ... N days from today. At most 90 days from today are allowed (latest ...) | The new date is too far away | The owner comments a smaller `/extend`, then a senior adds the label again |
| **refused**: ... which is not after today | The VM stays expired even with the extension | The owner comments a larger `/extend` |
| **refused**: no `/extend <days>` comment by the owner ... | No command, or it was written by someone else, or after the label | The owner comments `/extend <days>`, then a senior adds the label again |
| **refused**: `/extend ...` is not valid | Not a whole number of days from 1 to 90 | As above |
| **refused**: ... was edited after the label was added | The command changed after the approval | A senior reads it and adds the label again |
| **refused**: that `/extend` comment was already used | The label was added again without a new command | The owner comments a new `/extend <days>` first |
| **refused**: NetBox has 0 (or 2) Terraform-managed VMs with ticket `GH-42` | The VM is not in NetBox, not managed by Terraform, or two VMs share the ticket | NOC checks NetBox |
| **refused**: the repository secrets NETBOX_URL and NETBOX_WRITE_TOKEN are not both set | Setup is missing | NOC sets them (see [Secrets and variables](#repository-secrets-and-variables)) |
| The extension **failed**: NetBox could not be read or changed | NetBox outage or a token without write access. The run fails. Nothing was changed | When NetBox works again, a senior adds the label again |

**Terraform does not know about the new date.** The extension changes NetBox only. So afterwards:

- The Proxmox tag `expires-<date>` and the `Expires:` line in the VM's description still show the old date. The new date is the one in NetBox.
- The VM's `terraform.tfvars` still has the old `ttl_days`. A `terraform apply` with it would set `expires_at` in NetBox **back to the old date**. Never run `terraform apply` with the old file after an extension. `terraform destroy` with it is fine.
- To change the size later, use a resize ([section 10](#10-resize-a-vm)). It reads `expires_at` from NetBox, so it keeps the extension.

If NOC had marked the VM `decommissioning` ([section 7](#7-the-daily-expiry-issue)), the extension does not change the status back. Set it to `active` in NetBox by hand.

Never change the **VM name** in a request. Another name is another state key, and Terraform would build a second VM.

## 9. Remove an expired VM (`terraform destroy`)

### 9.1 Find the VM and its request

- The VM name is in the expiry issue, or in a `vm-delete` issue opened from the VM portal ([section 14](#14-the-vm-portal)). Close that issue when the VM is gone.
- The request issue number: NetBox shows the ticket of the VM (custom field `ticket`, for example `GH-42` = issue 42). Or search:
  ```sh
  gh issue list --label vm-request --state all --search "dev-kafka-test in:body"
  ```

### 9.2 Get the VM's `terraform.tfvars`

Destroy needs the same variables as apply.

**If the artifact still exists**, download it from the last successful `vm-request` run for that issue, as in [section 4.1](#41-get-the-request-files).

**If the artifact is gone**, rebuild the files from the issue. Pass the VM's original `created_at` date as `--today`. Without it, `check` refuses the request because its expiry date has passed. The date is in the `created_at` line of the approval comment, and in the `created_at` custom field in NetBox.

```sh
ISSUE=42
DIR="$HOME/vm-requests/$ISSUE"
mkdir -p "$DIR"
gh issue view "$ISSUE" --json number,body > "$DIR/issue.json"
python3 -c 'import json,sys; json.dump({"issue": json.load(open(sys.argv[1]))}, open(sys.argv[2], "w"))' \
  "$DIR/issue.json" "$DIR/event.json"
python3 scripts/vm_request.py from-issue "$DIR/event.json" -o "$DIR/request.json"
python3 scripts/vm_request.py check "$DIR/request.json" --today 2026-11-30 -o "$DIR/terraform.tfvars"
```

This gives the same file the workflow made on that day, if the issue was not edited since.

### 9.3 Destroy

Set the credentials as in [section 4.2](#42-set-the-credentials). Then:

```sh
VM=dev-kafka-test
cd terraform
test ! -e terraform.tfvars || echo "STOP: move terraform/terraform.tfvars away first"
grep '^vm_name' "$DIR/terraform.tfvars"      # must be "$VM"
terraform init -reconfigure \
  -backend-config=backend.hcl \
  -backend-config="key=$(python3 ../scripts/vm_request.py state-key --name "$VM")"
terraform state list                          # must list proxmox_virtual_environment_vm.this
terraform destroy -var-file="$DIR/terraform.tfvars"
```

The plan must show `Plan: 0 to add, 0 to change, 5 to destroy.` and only this VM's resources. Type `yes` only then.

**Stop instead if:**

- `vm_name` in the file differs from the VM name in the expiry issue: the issue was edited after approval;
- `terraform state list` is empty: wrong key, or the VM was not built with Terraform.

### 9.4 After the destroy

- The VM is gone from Proxmox. Its NetBox record and IP are deleted, so the IP is free again.
- Close the request issue:
  ```sh
  gh issue close "$ISSUE" --comment "VM removed with terraform destroy."
  ```
- The next daily `vm-expiry` run drops the VM from the report, and closes the report if no VM is left. Run it now with `gh workflow run vm-expiry.yml` if you don't want to wait.

The state file stays in the bucket, empty. A new request with the same name later uses it again. That is fine.

## 10. Resize a VM

### 10.1 Ask (developer)

1. In GitHub, go to **Issues → New issue → VM resize**. The form is `.github/ISSUE_TEMPLATE/vm-resize.yml`. It adds the `vm-resize` label by itself.
2. Fill in the VM name and the **new** size, also for the values that stay the same:

   | Field | Rule |
   |---|---|
   | VM name | The existing VM, for example `dev-kafka-test` |
   | New CPU cores | Whole number, 1 to 16 (same limits as a new request) |
   | New RAM (GiB) | Whole number, 1 to 64 |
   | New disk (GiB) | Whole number, 8 to 500, and **not smaller than the disk is now**. Proxmox can grow a disk, never shrink it |
   | Reason | Why, at most 200 characters |

3. Ask a senior to approve. CPU and RAM may also go down; only the disk can't.

### 10.2 Approve (senior)

```sh
gh issue edit 57 --add-label resize-approved
```

The same rules as for a request: your login must be in `VM_APPROVERS`, and you can't approve a resize issue you opened yourself.

### 10.3 What the `vm-resize` workflow does

Adding the label starts the `vm-resize` workflow (`.github/workflows/vm-resize.yml`). Opening, editing or commenting on the issue doesn't. It runs `scripts/vm_resize.py`, which:

1. checks who added the label;
2. checks the new sizes against the limits of `scripts/vm_request.py`;
3. looks up the VM in NetBox with the **read-only** `NETBOX_TOKEN`. It must exist and have `managed_by = terraform`. It must not have expired;
4. refuses a smaller disk, and a request that changes nothing;
5. writes the VM's new `terraform.tfvars`. Only the size comes from the resize issue. Everything else comes from the VM's NetBox record: owner, purpose, ticket, `created_at`, `expires_at` (so an extension is kept), and the VLAN, found from the VM's primary IP. The node, template and storage come from `scripts/vm_request_config.json`, as for a new request.

If all is well, Terraform checks the file with mock providers, the file is uploaded as the artifact `vm-resize-<issue number>`, and `scripts/pr_plan_comment.py` posts **one** plan comment on the resize issue. It shows the old and new size, the state key and the plan. If the label is added again, the same comment is updated.

**The plan in the comment shows every resource as new (`+`, `5 to add`).** The workflow has no access to the VM's Terraform state, so it can only show that Terraform accepts the new values, and what they are. The real plan is the one NOC runs (10.4).

| The comment says | Meaning | What to do |
|---|---|---|
| The resize was **refused**: @... is not in VM_APPROVERS | The approver is not a senior | A senior adds `resize-approved` |
| **refused**: a resize cannot be approved by the person who asked for it | Self-approval | Another senior adds the label |
| **refused**: the disk cannot shrink: ... | The new disk is smaller than the disk in NetBox | Edit the issue to that size or more, then a senior adds the label again |
| **refused**: the new size is not valid: ... | Out of the limits, not a whole number, or missing. Every problem is listed | Edit the issue, then a senior adds the label again |
| **refused**: ... nothing to change | The new size is the size the VM has now | Nothing to do, or edit the issue |
| **refused**: there is no VM named ... in NetBox | Wrong name, or the VM was removed | Fix the name |
| **refused**: ... is not managed by Terraform | A hand-built VM. This workflow can't resize it | Resize it by hand in Proxmox and NetBox |
| **refused**: the VM expires on ..., which is not after today | Expired, or expires today | Extend it first ([section 8](#8-extend-a-vm)), then a senior adds the label again |
| **refused**: the VM's NetBox record has values Terraform would not accept, no primary IPv4 address, no disk size, or two VMs with the name | NetBox is not as Terraform left it | NOC fixes NetBox |
| The resize **failed**: NetBox could not be read | NetBox outage. The run fails | When NetBox is back, a senior adds the label again |
| **Terraform plan: ❌ failed** | The script and Terraform disagree. A bug, not the developer's fault. No artifact is uploaded | NOC: see [A failed plan](#a-failed-plan) |
| **Terraform plan: ✅** with the size table | Ready | NOC applies it (10.4) |

On a refusal the `resize-approved` label is removed. After a good plan it stays.

### 10.4 Apply the resize (NOC)

Set the credentials as in [section 4.2](#42-set-the-credentials). The run ID is the last number of the **workflow run** link in the plan comment.

```sh
ISSUE=57                 # the resize issue
RUN_ID=123456789
VM=dev-kafka-test
DIR="$HOME/vm-resizes/$ISSUE"
gh run download "$RUN_ID" -n "vm-resize-$ISSUE" -D "$DIR"
grep -E '^(vm_name|cpu_cores|memory_mb|disk_gb) ' "$DIR/terraform.tfvars"   # must match the comment
cd terraform
test ! -e terraform.tfvars || echo "STOP: move terraform/terraform.tfvars away first"
terraform init -reconfigure \
  -backend-config=backend.hcl \
  -backend-config="key=$(python3 ../scripts/vm_request.py state-key --name "$VM")"
terraform state list                          # must list proxmox_virtual_environment_vm.this
terraform plan -var-file="$DIR/terraform.tfvars"
```

This plan runs against the VM's own state, so it shows what really changes. Go on only if:

- it says `0 to add` and `0 to destroy`;
- the changes are in place (`~`), on `proxmox_virtual_environment_vm.this` (cores, memory, disk size) and `netbox_virtual_machine.this` (vcpus, memory, disk);
- nothing else changes. A change of `created_at` or `ttl_days` is fine only if the plan comment has a **Note** about it.

If it shows `-/+` or a destroy, **stop**: something else differs from the state, for example a template or storage changed in `scripts/vm_request_config.json` since the VM was built. Ask before you go on (see [section 5](#reading-the-plan-itself)).

A CPU or RAM change may restart the VM. Tell the owner the time first. Then:

```sh
terraform apply -var-file="$DIR/terraform.tfvars"
gh issue close "$ISSUE" --comment "Resized: terraform apply done."
```

A bigger disk only grows the disk device. The partition and file system inside the VM may still have the old size: with cloud images, cloud-init usually grows them on the next boot; otherwise the owner runs `growpart` and `resize2fs`.

**From now on, this resize's `terraform.tfvars` is the VM's file.** Keep it with the request files ([section 4.1](#41-get-the-request-files)) and use it for `terraform destroy`. A `terraform apply` with the VM's old file would shrink the CPU and RAM back, and fail on the disk.

## 11. The weekly drift check

The `drift-check` workflow (`.github/workflows/drift-check.yml`) runs every Monday at 07:00 UTC. To run it now, use **Actions → drift-check → Run workflow**, or:

```sh
gh workflow run drift-check.yml
```

It runs `scripts/drift_check.py check`, which compares NetBox and Proxmox for every VM that Terraform manages. It **only reads**: it sends GET requests, with the read-only `NETBOX_TOKEN` and `PROXMOX_API_TOKEN`, and changes nothing. VMs are matched by name. The VMs it looks at are the ones with `managed_by = terraform` in NetBox, and the ones with the `terraform` tag in Proxmox. Templates and containers are left out.

For a VM on both sides it compares:

| Value | NetBox | Proxmox |
|---|---|---|
| CPU | `vcpus` | cores × sockets |
| RAM | `memory` (MiB) | `memory` (MiB) |
| Disk size | `disk` (MiB) | the size of the boot disk, for example `scsi0` |
| IP | the primary IPv4 address, with the prefix length | the cloud-init address (`ipconfig0`), with the prefix length |

`scripts/drift_check.py issue` then keeps **one** issue with the label `vm-drift`, titled for example "VM drift: 2 problems between NetBox and Proxmox", in the same way as the expiry issue ([section 7](#7-the-daily-expiry-issue)). It is opened when drift is found, updated every week, and closed with a comment when there is none. If the check fails (NetBox or Proxmox can't be read), the issue is not changed or closed.

### 11.1 What each problem means

Each problem is one line in the run's summary and one row in the issue.

| Line | Usual cause | What to do (NOC) |
|---|---|---|
| `dev-x: in NetBox (id 7) but not in Proxmox` | The VM was deleted in Proxmox by hand, or a `terraform apply` stopped halfway | If the VM is not wanted, run `terraform destroy` with its files ([section 9](#9-remove-an-expired-vm-terraform-destroy)): it frees the IP and deletes the NetBox record. If it is wanted, `terraform apply` with its `terraform.tfvars` builds it again |
| `dev-x: in Proxmox (vmid 105 on pve01) with the terraform tag but not in NetBox` | The NetBox record was deleted by hand, or the VM was cloned or built outside this repository with the tag | Check `terraform state list` for the VM's state key ([section 6](#6-terraform-init-with-backendhcl-and-the-per-vm-state-key)). If the state has it, `terraform apply` with its files creates the NetBox record again. If not, find out who built it; remove the `terraform` tag if it is not Terraform's |
| `dev-x: cpu differs: NetBox 2, Proxmox 4` (also `ram`, `disk`) | Someone changed the size in Proxmox or NetBox by hand | To keep the new size, ask for it with a resize ([section 10](#10-resize-a-vm)). Otherwise `terraform plan` with the VM's latest `terraform.tfvars` shows the change back, and `terraform apply` makes it. A disk that grew in Proxmox can't shrink back: then a resize to the new size is the only fix |
| `dev-x: ip differs: NetBox 10.99.99.42/24, Proxmox 10.99.99.50/24` | The IP was changed by hand on one side | `terraform apply` with the VM's latest `terraform.tfvars` sets the cloud-init IP back to the NetBox one. The VM picks it up on its next boot. Check first that nothing else uses the other address |
| `dev-x: ip prefix length differs for 10.99.99.42: NetBox /32, Proxmox /24` | Same address, other prefix length. Usually the IP was edited by hand in NetBox, or the cloud-init IP in Proxmox. The VM may still work, but its netmask no longer matches NetBox | Check which one is right: it is the prefix length of `netbox_prefix` in the VM's `terraform.tfvars` (for VLAN 99, `/24`). If NetBox is wrong, fix the IP's prefix length in NetBox. If Proxmox is wrong, `terraform apply` with the VM's latest `terraform.tfvars` |
| `dev-x: in Proxmox (vmid 101) without the terraform tag, but managed by Terraform in NetBox` | The tag was removed by hand in Proxmox. The check reads the tags from the VM's own config, so it also finds this right after the change, when the cluster list may still show the old tags | `terraform apply` with the VM's latest `terraform.tfvars` puts it back. Until then, the VM is not counted as Terraform's on the Proxmox side, so only this line shows it |
| `dev-x: 2 VMs with this name in Proxmox (...)` | Two VMs share the name, so the check can't tell which one is Terraform's | Rename or remove the one that is not in the VM's Terraform state |

"Latest `terraform.tfvars`" means the one from the last resize ([section 10.4](#104-apply-the-resize-noc)), or else from the request. In every case run `terraform plan` first and read it as in [section 5](#reading-the-plan-itself): it must not replace or destroy the VM.

After fixing, run the workflow again to see the issue close: `gh workflow run drift-check.yml`.

With the optional `SLACK_WEBHOOK_URL` secret, the run also posts to Slack when the list of problems changes, and once "all clear" when it becomes empty ([section 12](#12-slack-alerts-optional)).

### 11.2 Run it by hand

From a NOC machine that can reach both. It needs the same four values as the workflow, read-only tokens are enough:

```sh
export NETBOX_URL='https://netbox.example.org'
read -rsp 'NetBox token (read): ' NETBOX_TOKEN; echo; export NETBOX_TOKEN
export PROXMOX_ENDPOINT='https://pve01.example.org:8006/'
read -rsp 'Proxmox API token (PVEAuditor): ' PROXMOX_API_TOKEN; echo; export PROXMOX_API_TOKEN
python3 scripts/drift_check.py check
```

It prints one line per problem and exits with 0 for no drift, 2 for drift, and 1 for an error. With a self-signed lab certificate on Proxmox, add `--insecure`. The workflow never uses it. Only the path of a failed request is shown in an error, never the Proxmox address or a token.

## 12. Slack alerts (optional)

The `vm-expiry` and `drift-check` workflows can also post to a Slack channel. This is off until the repository secret `SLACK_WEBHOOK_URL` is set. Without it, nothing is sent, nothing about Slack appears in the run, and the workflows work as before.

### 12.1 Turn it on

1. In Slack, create an incoming webhook for the channel (**Apps → Incoming Webhooks**, or a Slack app with *Incoming Webhooks* turned on). It looks like `https://hooks.slack.com/services/T.../B.../...`.
2. Store it as a repository secret. `gh` asks for the value, so it stays out of your shell history:
   ```sh
   gh secret set SLACK_WEBHOOK_URL
   ```
3. Run both workflows once, to check: `gh workflow run vm-expiry.yml` and `gh workflow run drift-check.yml`.

Treat the webhook URL like a password: anyone who has it can post to the channel. The scripts never print it. An error says only "the Slack webhook", the HTTP status and Slack's short error code, such as `no_service`. GitHub also hides secret values in the log.

### 12.2 When a message is sent

A message is sent only when the **list of problems changes**, never every day or every week for the same list:

| The list of problems... | Message |
|---|---|
| was empty and now has problems | ⚠️ with the number of problems, the list (at most 10 lines) and a link to the report issue |
| changed: problems were added or resolved | ⚠️ with "N new, M resolved since the last alert", the new problems, and the link |
| is the same as at the last alert (also in a different order) | none |
| became empty | ✅ one short "all clear", with the link to the issue, which is then closed |
| stays empty | none |

For the expiry report, the problems are the expired VMs, each with its expiry date. The days overdue grow every day but don't count as a change. When a VM is extended or removed, it leaves the list. For the drift report, the problems are the lines of section 11.1, so a value that changes again (for example RAM 8 GiB, then 16 GiB) counts as a new problem.

### 12.3 Where the last state is kept

In the report issue itself, so no other storage is needed. The open `vm-expiry` or `vm-drift` issue ends with a hidden line such as `<!-- slack-alerted: 3f9a0c1d2e4b,8b1e07a95c3d -->`: a short hash of each problem in the last message that Slack accepted.

- **No report issue open:** the last state was "all clear".
- **Report issue open without that line:** nothing was alerted yet, for example because the secret was set only now. The next run sends the current list once.
- **Don't edit or remove that line by hand.** Removing it makes the next run send the list again. Closing the report by hand makes the next run treat the problems as new.

### 12.4 When Slack fails

The report issue is always updated first. Then:

- **A ⚠️ message that fails** leaves the hidden line as it was. The run fails with `error: Slack alert not sent: the Slack webhook answered HTTP 404 no_service. It is sent again on the next run.` The next run sends it again: the next day for `vm-expiry`, the next Monday for `drift-check`, or now with `gh workflow run`.
- **An "all clear" that fails** is not sent again: the issue is closed anyway, so it shows the true state. The run fails with the same kind of error.

| Error | Fix |
|---|---|
| `HTTP 404 no_service` or `HTTP 403 invalid_token` | The webhook was removed or the Slack app was turned off. Create a new webhook and run `gh secret set SLACK_WEBHOOK_URL` again |
| `HTTP 404 channel_not_found` or `channel_is_archived` | The channel is gone. Create a webhook for another channel |
| `could not be reached` | Slack is down or blocked from the runner. Wait for the next run |
| `the Slack webhook URL is not an http(s) URL` | The secret holds something else. Set it again |

## 13. Run every check (`make check`)

Before you push a change to this repository, run this from the repository root:

```sh
make check
```

It needs no servers and no credentials: Terraform uses mock providers and the script and portal tests use fakes. It stops at the first step that fails.

| Step | What it runs |
|---|---|
| 1 | `terraform fmt -check` on `terraform/` |
| 2 | `terraform init -backend=false` (no state store is used, and the lock file is not changed) |
| 3 | `terraform validate` |
| 4 | `terraform test`, then again for the tfvars that `scripts/vm_request.py check` writes from the example request |
| 5 | All Python script tests in `scripts/tests`, except the end-to-end test |
| 6 | The end-to-end test, `scripts/tests/test_end_to_end.py` (see below) |
| 7 | `go vet ./...`: likely mistakes in the Go code of the VM portal ([section 14](#14-the-vm-portal)) |
| 8 | `gofmt -l` on the Go code in `cmd/` and `internal/`. It lists the files that are not formatted, and fails if there is one |
| 9 | `go test ./...`: the VM portal's tests, with a fake NetBox and a fake GitHub (`internal/testfakes`) |
| 10 | `actionlint` on every workflow in `.github/workflows` |
| 11 | `shellcheck` on the shell code inside the workflows (`scripts/workflow_shellcheck.py` takes it out of each `run:` step) |
| 12 | `ruff check` (lint) and `ruff format --check` (formatting) on all Python in `scripts/`, the tests included |
| 13 | `mypy` (type checks) on all Python in `scripts/`, the tests included |
| 14 | Test coverage of the scripts: every script test again, under `coverage`. Prints a report per file and fails below the minimum (see below) |
| 15 | `gitleaks` on the working tree and the full git history, with the rules of `.gitleaks.toml` (`scripts/secret_scan.py`, [section 15](#15-secret-scanning-gitleaks)) |

**The end-to-end test** walks one VM through its whole life with the fakes in `scripts/tests/fakes.py`: the request issue, the `approved` label and the workflow's approver check, the tfvars, a Terraform plan with the mock providers, the VM in the fake NetBox and Proxmox (built from the plan, as `terraform apply` would), the warning 7 days before expiry, `/extend 30` and `extend-approved`, a resize, a drift check with no drift, and the expiry: the daily issue lists the VM and Slack gets exactly one alert. Each step has its own fixed date, so the result never depends on today. Run it alone with `make e2e`. It needs an initialised `terraform/`; `make check` runs `terraform init` first.

**What you need:** `make`, Terraform 1.10 or newer (CI uses 1.17), Python 3.10 or newer, and PyYAML (`pip install -r scripts/requirements.txt`).

**Go, `actionlint`, `shellcheck`, `ruff`, `mypy`, `coverage` and `gitleaks` are optional.** If one is not installed, its step prints how to install it and is skipped. Without Go, steps 7 to 9 (the VM portal) are skipped. The last lines of the output say what was skipped. To install them:

```sh
sudo apt-get install shellcheck      # Debian, Ubuntu. macOS: brew install shellcheck
brew install actionlint              # or: go install github.com/rhysd/actionlint/cmd/actionlint@latest
pip install -r scripts/requirements-dev.txt   # ruff, mypy, the PyYAML type stubs and coverage, at the pinned versions
brew install gitleaks                # or download a release: https://github.com/gitleaks/gitleaks/releases
```

Go: install it from `https://go.dev/doc/install`. Any Go from 1.21 on works: the version the portal needs is pinned in `go.mod`, and an older Go downloads that version by itself the first time.

**Go code (the VM portal):** `cmd/portal` and `internal/` use only the Go standard library, so `go.mod` has no `require` line and there is no `go.sum`. `make check` runs the Go commands with `CGO_ENABLED=0`: the portal has no C code, so no C compiler is needed. To fix the formatting: `gofmt -w cmd internal`. To see how much of the Go code the tests run: `go test -cover ./...` (it is not part of the Python coverage number below).

**Python code quality:** ruff and mypy check every `.py` file in `scripts/`, the tests included. Their settings are in `pyproject.toml` at the repository root, and their versions are pinned in `scripts/requirements-dev.txt`. Use the pinned versions: another version can report other problems. No rule is turned off for the whole code. If a line really must be left as it is, ignore only that one line, with only the one code and a short reason, for example `# noqa: E501 - a URL that can't be split` or `# type: ignore[assignment]  # <why>`. ruff reports a `# noqa` comment that no longer hides anything (`RUF100`), and mypy reports such a `# type: ignore` (`warn_unused_ignores`).

**Test coverage:** `make coverage` runs every script test, the end-to-end test included, under `coverage` and shows how much of the scripts the tests run. Only `scripts/*.py` count, not the tests, and both lines and branches count: an `if` whose other side no test runs is not fully covered. The settings are in `pyproject.toml`, the version in `scripts/requirements-dev.txt` (it needs Python 3.11 or newer).

- **The report** has one line per script. `Missing` lists what no test ran: `104` is line 104, `104->106` is the jump from line 104 to line 106 (one side of an `if`).
- **The HTML report** is written to `htmlcov/` (git-ignored). Open `htmlcov/index.html` and click a script: lines that no test ran are red.
- **The minimum** is `fail_under` in `pyproject.toml`, now 99. The total was 99.86 % when it was set. Below the minimum, `make coverage` and `make check` fail.
- **When you add code**, add the tests for it in the same pull request, most of all for the error paths: NetBox or Proxmox down, a rejected token, a GitHub error, an input file that is missing or broken. A test must check a result (an exit code, a message, what was sent or not sent), not only run the code.
- **Never lower the minimum** to make a pull request pass, and do not mark lines with `# pragma: no cover`: the test `test_workflow_shellcheck.py` fails on both. When the total reaches 100, set the minimum to 100.

**One step alone:** `make tf-fmt`, `make tf-validate`, `make tf-test`, `make tf-test-request`, `make py-test`, `make e2e`, `make go-vet`, `make go-fmt`, `make go-test`, `make actionlint`, `make shellcheck`, `make ruff`, `make mypy`, `make coverage` or `make secrets`.

**In CI:** the `make-check` job of the `terraform` workflow runs `make check` on every pull request. There Go and all six tools are installed (Go at the version in `go.mod`; ruff, mypy and coverage from `scripts/requirements-dev.txt`; gitleaks as a pinned release that is checked by its sha256), and the job fails if one is missing, so nothing is skipped. The `gitleaks` job of the same workflow scans the full git history on every pull request and every push to `main` ([section 15](#15-secret-scanning-gitleaks)). The `portal` job of the same workflow runs `go vet`, `gofmt -l` and `go test ./...` alone, also on a push to `main` that changes the Go code. The job uploads the HTML coverage report as the artifact `coverage-html` (on the run's page, under **Artifacts**), also when the coverage step failed: download it and open `index.html`.

**Workflow security rules:** step 5 includes `scripts/tests/test_workflow_security.py`. It fails if a workflow uses an action that is not pinned to a full commit SHA (with the version in a comment, like `# v4.4.0`), has no top-level `permissions:` (it must be only `contents: read`; a job that needs more sets its own), has a job without `permissions:` or `timeout-minutes:`, uses `pull_request_target`, or puts a `${{ github.event... }}` value straight into a `run:` script instead of passing it through `env:`. Dependabot (`.github/dependabot.yml`) opens a pull request once a week when a pinned action, a Python package in `scripts/requirements.txt` or `scripts/requirements-dev.txt`, or a Go module in `go.mod` has a new version (the portal uses no Go module today, only the standard library); for an action it changes the SHA and the version comment together. ruff, mypy, the type stubs and coverage come in one pull request. A new ruff or mypy can find new problems: fix them in that pull request.

| If this fails | Do this |
|---|---|
| `terraform fmt -check` | Run `terraform -chdir=terraform fmt -recursive` and commit the result |
| `terraform init` | The providers could not be downloaded, or the lock file does not match. Check the network, then `terraform/.terraform.lock.hcl` |
| A Python test | Run that file alone, for example `python3 -m unittest scripts/tests/test_runbook.py -v` |
| The end-to-end test | The failing line names the step. The plans it read are not kept: rerun it with `python3 -m unittest scripts/tests/test_end_to_end.py -v` |
| `actionlint` | The message gives the workflow file, line and column |
| `shellcheck` | The message gives the workflow file, job and step. Line numbers count from the first line of that step's `run:` text. Each code (`SC2086`) is explained at `https://www.shellcheck.net/wiki/` |
| `ruff check` | The message gives the file, line and rule code (`F401`). Many are fixed by `ruff check --fix scripts`; each code is explained by `ruff rule F401` |
| `ruff format --check` | Run `ruff format scripts` and commit the result. It changes only the layout, never what the code does |
| `mypy` | The message gives the file, line and error code (`[arg-type]`). Fix the code or its type hints; a value that can be `None` usually needs a check first |
| `go vet` | The message gives the Go file and line. Fix the code |
| `gofmt -l` | It printed the files that are not formatted. Run `gofmt -w cmd internal` and commit the result. It changes only the layout |
| `go test` | The output names the failing test (`--- FAIL: TestName`), with the file and line. Run it alone: `go test ./internal/portal -run TestName -v` |
| Coverage: a test fails | The same tests as step 5 and 6. Run the failing file alone, as for a Python test |
| `gitleaks` (`SECRETS FOUND`) | [Section 15.3](#153-if-gitleaks-finds-something). If it is a real secret: rotate it first |
| Coverage: `total of ... is less than fail-under` | New code has no test. The `Missing` column names the lines; `htmlcov/index.html` shows them in red. Add tests for them. Do not lower `fail_under` |

## 14. The VM portal

A small web page that shows every Terraform-managed VM in NetBox in one table, for people who do not want to open NetBox. It runs on your own machine. It only reads NetBox, and it never creates, changes or deletes a VM.

The portal is a Go program: `cmd/portal/main.go`, with the code in `internal/netbox` (reads the VMs), `internal/github` (finds and opens issues) and `internal/portal` (the pages, with the HTML templates and the CSS). It uses only the Go standard library, so there is nothing to install besides Go itself.

### 14.1 Start it

```sh
go version                                                 # once: Go must be installed (https://go.dev/doc/install)
export NETBOX_URL='https://netbox.example.org'
export NETBOX_TOKEN='...'                                  # read-only is enough
export GITHUB_REPOSITORY='owner/repo'                      # this repository: for the issue links
export GITHUB_TOKEN="$(gh auth token)"                     # optional: for "Request delete"
make portal                                                # or: go run ./cmd/portal
```

Then open `http://127.0.0.1:8080/`. Ctrl+C stops it. Another port: `make portal PORTAL_ARGS="--port 9000"`. All options: `go run ./cmd/portal --help`.

Start it in the repository root: it reads the VLANs and their NetBox prefixes from `scripts/vm_request_config.json`. From another directory, or for a program built with `go build -o portal ./cmd/portal`, give the path with `--config`. The templates and the CSS are inside the program.

| Variable | Needed | Used for |
|---|---|---|
| `NETBOX_URL`, `NETBOX_TOKEN` | Yes | Reading the VMs. A read-only token is enough: the portal never writes to NetBox |
| `GITHUB_REPOSITORY` | For the issue links and **Request delete** | `owner/repo` of this repository |
| `GITHUB_TOKEN` | For **Request delete** | A token that may open issues and create labels in the repository (`issues: write`). Without it the portal works, and the button says **Request delete is off** |
| `GITHUB_SERVER_URL`, `GITHUB_API_URL` | No | GitHub Enterprise only. Default `https://github.com` and `https://api.github.com` |

The tokens and the NetBox address are never shown and never logged: not on a page, not in an error, not in the terminal. An error shows `***` in their place. The portal writes no request log. `GITHUB_REPOSITORY` is not a secret: it is part of every issue link on the pages.

NetBox gets 15 seconds to answer and GitHub 30; after that the page shows `timed out`. Both tokens are only ever sent to the address that is set: a "next page" link that points to another host is not followed.

### 14.2 What it shows

One row per VM with `managed_by = terraform`, soonest expiry first: name, owner, IP, CPU, RAM, disk, VLAN, created date, expiry date, days left, and a link to the request issue. Click a name for the VM's page with all its details, NetBox custom fields included.

| Row | Means |
|---|---|
| Green | More than 7 days left |
| Yellow | 7 days or fewer (the owner gets the warning comment in this window, [section 7.1](#71-the-warning-before-a-vm-expires)) |
| Red | Expired. A VM that expires today is not expired yet, as in the daily expiry issue |
| Grey | `expires_at` in NetBox is empty or not a date. Fix it in NetBox |

The **Days left** column says the same in words. Filters: **Owner** (the `requester` in NetBox) and **Expired only**. The page reads NetBox again on every load, so it is always current.

### 14.3 Request delete

On an expired VM, in the table and on its page, **Request delete** opens a GitHub issue with the label `vm-delete`. The issue names the VM, its NetBox ID, owner, IP, expiry date and request issue, and asks NOC to remove it.

- **It deletes nothing.** NOC removes the VM as in [section 9](#9-remove-an-expired-vm-terraform-destroy), then closes the issue. If the VM must stay, the owner extends it ([section 8](#8-extend-a-vm)) and the issue is closed.
- **One request per VM.** While a `vm-delete` issue for the VM is open, the button is replaced by a link to it, and a second click opens nothing new.
- Only an expired VM can get a request. The issue is opened by the owner of `GITHUB_TOKEN`.

### 14.4 Safety

- It listens on `127.0.0.1` only, so only your machine can open it. It has **no login**. With `--host 0.0.0.0` anyone who can reach the port sees every VM and can open delete requests: it prints a warning then. Do not do that without a login in front of it.
- It answers only to `127.0.0.1`, `localhost` and the `--host` name. A web page elsewhere cannot read it through a DNS name that points to `127.0.0.1`. An IPv6 `--host` is refused.
- **Request delete** works only from the portal's own page (each start makes a new hidden form token), so a page on another site cannot press it for you. There is no JavaScript.
- It is one Go program with Go's own web server (`net/http`), without TLS and without a login. It has no debug pages. That is fine for one person on one machine, not for a shared server.

| If you see | Do this |
|---|---|
| `error: NETBOX_URL and NETBOX_TOKEN must be set` | Export both, then start it again |
| `error: config scripts/vm_request_config.json: ... no such file or directory` | Start it in the repository root, or give the file with `--config` |
| **NetBox could not be read or written: ... connection refused** or `timed out` | NetBox is down or not reachable from your machine (VPN?). See [A NetBox outage](#a-netbox-outage) |
| **NetBox could not be read or written: ... HTTP 403** | The token is wrong, expired, or may not read VMs |
| **GitHub could not be read or written: ... HTTP 403** or `401` | `GITHUB_TOKEN` may not open issues in `GITHUB_REPOSITORY`. Nothing was opened |
| **This address is not allowed** | Open it as `http://127.0.0.1:8080/` or `http://localhost:8080/` |

## 15. Secret scanning (gitleaks)

Tokens must never be in git: not the Proxmox token, not a NetBox token, not the Slack webhook URL. [gitleaks](https://github.com/gitleaks/gitleaks) looks for them in three places, each time with the rules of `.gitleaks.toml`:

| Where | When | What it scans |
|---|---|---|
| The pre-commit hook (`.pre-commit-config.yaml`) | Before every `git commit` on your machine, once you installed it | What is staged for the commit. A secret that is stopped here never gets into the history |
| `make secrets`, the last step of `make check` | When you run it | The working tree (tracked files, and new files that git does not ignore) and the full git history |
| The `gitleaks` job of the `terraform` workflow | Every pull request and every push to `main` | The full git history, every branch and tag. Any finding fails the job |

A found secret is never printed: the output names the rule, the file, the line and the commit.

### 15.1 Set it up

```sh
brew install gitleaks        # or download a release: https://github.com/gitleaks/gitleaks/releases
pip install pre-commit       # or: brew install pre-commit
pre-commit install           # once per clone: adds the git hook
make secrets                 # the working tree and the full history, now
```

`pre-commit` builds its own gitleaks (it needs Go for that), at the same version as CI. `make secrets` uses the `gitleaks` on your `PATH`; without one it prints how to install it and is skipped. It needs gitleaks 8.25 or newer.

Files that git ignores are not scanned by `make secrets`: `terraform/terraform.tfvars` and `terraform/backend.hcl` hold your real settings on purpose, and git never commits them.

### 15.2 What it looks for

All of gitleaks' own rules (GitHub tokens, AWS keys, private keys and many more), and four rules for the systems this repository talks to:

| Rule | Finds | Example of the shape (not a real value) |
|---|---|---|
| `proxmox-api-token` | A Proxmox API token | `user@realm!tokenid=<UUID>` |
| `netbox-v1-token` | A NetBox v1 token: 40 hex characters that come after the word `netbox` or `token` on the same line | `NETBOX_TOKEN=<40 hex characters>` |
| `netbox-v2-token` | A NetBox v2 token (NetBox 4.5 and newer) | `nbt_<key>.<secret>` |
| `slack-incoming-webhook` | A Slack webhook URL, or its path alone | `https://hooks.slack.com/services/T.../B.../...` |

A git commit SHA is 40 hex characters too, and every action in the workflows is pinned to one. That is why the NetBox v1 rule wants the word `netbox` or `token` before the value. A v1 token on a line of its own is not found by this rule: do not rely on the scan alone.

The made-up tokens of the example files and the tests are in the allowlists of `.gitleaks.toml`. Each allowlist names one file by its full path and the exact values in it. The same value in another file is reported, and so is any other value in that file. `scripts/tests/test_secret_scan.py` checks this with the real gitleaks.

### 15.3 If gitleaks finds something

First decide what it is. The output names the file and the line; open it.

**A made-up value** (a placeholder in an example, a token of a test):

1. Best: change it so that it does not look like a token, or build it when the test runs, as `scripts/tests/test_secret_scan.py` does.
2. If it must look real (an example that shows the format): add it to `.gitleaks.toml`, as its own `[[allowlists]]` table with `targetRules`, `condition = "AND"`, the full path of the one file, and the full value. Say in the pull request why it is not a secret. Never allowlist a folder or a pattern: the test fails on both.

**A real secret.** Do these in this order. Do not start with the history.

1. **Rotate it first.** A secret that was pushed is known: to everyone with access to the repository, to every clone and fork, and to the CI logs. Removing it from git later does not make it secret again. So make the old value useless, now:

   | Secret | How to rotate it |
   |---|---|
   | Proxmox API token | Proxmox: **Datacenter → Permissions → API Tokens**. Remove the token, then add a new one for the same user with the same privileges |
   | NetBox token | NetBox: **Admin → API Tokens**. Delete the token, then create a new one for the same user |
   | Slack webhook URL | Slack: the app's **Incoming Webhooks** page. Remove the webhook, then add a new one for the same channel |
   | GitHub token | GitHub: **Settings → Developer settings**. Revoke it, then create a new one. GitHub revokes its own token formats by itself when it sees them in a public repository, but do not wait for that |
   | Anything else (SSH private key, state store keys) | Replace it where it was created, and remove the old one there |

2. **Put the new value where the old one was used**, never into a file that git tracks: `gh secret set NAME` for the workflows (see [Repository secrets and variables](#repository-secrets-and-variables)), and your own `terraform/terraform.tfvars`. Then check that everything works again: [section 4.3](#43-check-the-setup).
3. **Look for misuse** between the day the secret got into git and the rotation: the NetBox change log, the Proxmox task log, the Slack channel. Tell the team what was exposed and for how long.
4. **Only then remove it from git.**
   - **It was never pushed** (the pre-commit hook or `make secrets` found it on your machine): take it out of the file. If it is in a local commit, undo that commit with `git reset --soft HEAD~1` and commit again without it. Run `make secrets` again. If the commit never left your machine, the secret was not exposed, and step 1 is not needed. If you are not sure, rotate.
   - **It was pushed**: the history must be rewritten, on every branch and tag that holds it. Agree on a time with the team first, because everyone must clone again afterwards.

     ```sh
     pip install git-filter-repo                      # or: brew install git-filter-repo
     git clone https://github.com/OWNER/REPO.git rewrite && cd rewrite
     # replacements.txt, outside the clone: one line per secret, "the-old-secret==>REMOVED"
     git filter-repo --replace-text ../replacements.txt
     make secrets                                     # must find nothing in the history now
     git remote add origin https://github.com/OWNER/REPO.git
     git push --force --all && git push --force --tags
     ```

     If `main` is protected, a repository admin must allow the force push for that moment. Afterwards: delete `replacements.txt`; everyone deletes their old clone and clones again (an old clone that is pushed brings the secret back); open pull requests are rebased onto the new history. GitHub keeps the old commits reachable by their SHA for some time, and forks keep them too: ask GitHub Support to remove the cached commits, and ask the owners of forks to delete them. This is why step 1 comes first: you can never be sure that every copy is gone.
5. **Check:** the `gitleaks` job passes on `main`, and `make secrets` finds nothing in a fresh clone.

Never make the finding go away without removing the secret: no allowlist entry for a real value, no `.gitleaksignore` file, no `gitleaks:allow` comment, no `git commit --no-verify`.

### 15.4 Update gitleaks

The version is in two places, and `scripts/tests/test_secret_scan.py` checks that they are the same:

- `.github/workflows/terraform.yml`: `GITLEAKS_VERSION`, and `GITLEAKS_SHA256` from the `linux_x64` line of `gitleaks_<version>_checksums.txt` of the new release.
- `.pre-commit-config.yaml`: `rev` is the commit of the version's tag, with the version in the comment. `pre-commit autoupdate --freeze` writes both.

A new version can have new rules that report a made-up value of the tests. Run `make secrets`, then see [section 15.3](#153-if-gitleaks-finds-something).

| If you see | Do this |
|---|---|
| `gitleaks: SKIPPED, gitleaks is not installed` | Install it ([section 15.1](#151-set-it-up)). CI still scans every pull request |
| `gitleaks: SECRETS FOUND in ...` | [Section 15.3](#153-if-gitleaks-finds-something) |
| `error: this is a shallow clone, so the git history is not complete` | `git fetch --unshallow`, then run it again |
| `error: gitleaks dir stopped with exit code 1`, with `Failed to load config` above it | `.gitleaks.toml` is not valid, or your gitleaks is older than 8.25. Fix the file or update gitleaks |
| The `Install gitleaks` step in CI fails at `sha256sum` | The downloaded release file is not the one that was pinned. Do not change the sha256 to make it pass: compare it with the release's checksums file first |
| The pre-commit hook stops a commit | It found a secret in what you staged. Take it out and commit again. It never left your machine |

---

## When something fails

### A failed plan

**On a pull request** (`terraform-plan` comment shows ❌):

1. Open the comment's **Show output**. The Terraform error is at the end.
2. `Error: Invalid value for variable`, `Unsupported argument` or similar: a mistake in the PR. Fix it and push. The same comment is updated.
3. `Failed to determine Netbox version`, `connection refused`, `timeout`: NetBox or Proxmox could not be reached. See [NetBox outage](#a-netbox-outage).
4. To run it again without a new push:
   ```sh
   gh run rerun RUN_ID --failed
   ```

**On a request issue** ("Terraform rejected the generated tfvars"): the request passed `scripts/vm_request.py check`, but Terraform's own rules refused it, so the two disagree. Open the run linked in the comment and see which variable failed. Fix the rule in `scripts/vm_request.py` or `terraform/variables.tf` so they match again. Then a senior removes `approved` and adds it again. In this case the label stays on the issue, and the workflow runs only when it is added.

**On your machine during `apply` or `destroy`:**

- **The error comes before anything changed** (the plan was not shown, or you answered no): fix it and run again.
- **The apply stopped halfway:** Terraform keeps in state what it already created, for example the NetBox IP. Run the same `terraform apply` again: it continues and reuses the same IP. If the VM is not wanted any more, run `terraform destroy` with the same files, so the IP goes back to the pool.
- **The destroy stopped halfway:** run the same `terraform destroy` again.

### A stuck lock

Terraform stops with `Error acquiring the state lock` and shows `Lock Info` with an `ID`, `Who` and `Created`.

1. Check whether someone is really working on this VM. Ask the person in `Who`, and look for a running workflow.
2. If they are: wait. Work on other VMs is not blocked.
3. If nobody is (for example a laptop went to sleep, or a run was killed), connect to the same VM's state as in [section 6](#6-terraform-init-with-backendhcl-and-the-per-vm-state-key) and remove the lock with the `ID` from the message:
   ```sh
   cd terraform
   terraform force-unlock LOCK_ID
   ```
4. Then run `terraform plan -var-file="$DIR/terraform.tfvars"` first, to see what the killed run left behind.

Don't delete the `<key>.tflock` file in the bucket by hand while anyone could still be running.

### A NetBox outage

| Where | What you see | What to do |
|---|---|---|
| `vm-expiry` workflow | The run fails at **List expired VMs (dry-run)** with `netbox_expired_vms.py failed with exit code 1` | Nothing breaks: the expiry issue is not changed or closed. When NetBox is back, run `gh workflow run vm-expiry.yml`, or wait for the next day |
| `terraform-plan` workflow, real plan | ❌ with `Failed to determine Netbox version` | Rerun the PR's run when NetBox is back (`gh run rerun RUN_ID --failed`) |
| `vm-expiry` workflow, warnings | The run fails at **Find VMs that expire within 7 days**. No warning is posted | Rerun when NetBox is back. Warnings already posted are not posted again |
| `vm-extend` workflow | The comment says the extension **failed**. Nothing was changed. The label is removed | When NetBox is back, a senior adds `extend-approved` again |
| `vm-resize` workflow | The comment says the resize **failed**. Nothing was planned or changed. The label is removed | When NetBox is back, a senior adds `resize-approved` again |
| `drift-check` workflow | The run fails at **Compare NetBox and Proxmox** with `drift_check.py check failed with exit code 1`. The same for a Proxmox outage | Nothing breaks: the drift issue is not changed or closed. Run `gh workflow run drift-check.yml` when both are back |
| `vm-request` workflow | Not affected. It doesn't talk to NetBox | — |
| `terraform apply` / `destroy` | Fails at the start with the same NetBox error. Nothing was changed | Wait until NetBox is back, then run it again. Don't build VMs by hand meanwhile: NetBox would not know their IPs |

### Missing secrets or variables

| Missing | Effect | Fails? |
|---|---|---|
| `NETBOX_URL` or `NETBOX_TOKEN` | `vm-expiry` skips. The run shows the notice "vm-expiry skipped" and names the missing secrets. No issue is changed | No |
| `NETBOX_URL` or `NETBOX_TOKEN` | `vm-resize` refuses every resize and says so on the issue | The workflow run is marked failed. Nothing is changed |
| Any of `NETBOX_URL`, `NETBOX_TOKEN`, `PROXMOX_ENDPOINT`, `PROXMOX_API_TOKEN` | `drift-check` skips. The run shows the notice "drift-check skipped" and names the missing secrets. The drift issue is not changed | No |
| Any of `PROXMOX_ENDPOINT`, `PROXMOX_API_TOKEN`, `NETBOX_URL`, `NETBOX_TOKEN`, `SSH_PUBLIC_KEYS` | `terraform-plan` runs a **mock plan**. The comment names the missing secrets | No |
| `VM_APPROVERS` | `vm-request` removes every `approved` label and comments that nobody can approve yet. `vm-extend` and `vm-resize` refuse the same way | The workflow run is marked failed. Nothing is built or changed |
| `NETBOX_URL` or `NETBOX_WRITE_TOKEN` | `vm-extend` refuses every extension and says so on the issue | The workflow run is marked failed. Nothing is changed |
| `SLACK_WEBHOOK_URL` | `vm-expiry` and `drift-check` send no Slack messages and say nothing about Slack. Everything else works as before | No |

To fix it, set the secret or variable as in the next section. Then run the workflow again: `gh workflow run vm-expiry.yml` for the expiry check, `gh workflow run drift-check.yml` for the drift check, a new push or `gh run rerun RUN_ID` for a PR plan, or remove and add `approved` again for a request.

### Other problems

| Problem | Fix |
|---|---|
| `Backend configuration changed` during `terraform init` | You forgot `-reconfigure`. Run the init again with it. Never use `-migrate-state` |
| The artifact `vm-request-<n>` is gone | Rebuild the files from the issue ([section 9.2](#92-get-the-vms-terraformtfvars)) |
| The `approved` label disappeared | Read the newest comment on the issue. It says why |
| A developer edited an approved issue | The edit is not approved. Remove `approved` and add it again, so the request is checked again |

---

## Repository secrets and variables

Set them under **Settings → Secrets and variables → Actions**. Or use `gh`: it asks for a secret's value, so the value never appears on the command line or in your shell history.

```sh
gh secret set NETBOX_TOKEN
gh variable set VM_APPROVERS --body "senior-login-1,senior-login-2"
```

| Name | Kind | Used by | What it is for | Example (not a real value) |
|---|---|---|---|---|
| `VM_APPROVERS` | Variable | `vm-request`, `vm-extend` | Comma-separated GitHub logins of the seniors who may approve requests and extensions | `senior-login-1,senior-login-2` |
| `NETBOX_URL` | Secret | `vm-expiry`, `vm-extend`, `vm-resize`, `drift-check`, `terraform-plan` | NetBox address | `https://netbox.example.org` |
| `NETBOX_WRITE_TOKEN` | Secret | `vm-extend` | NetBox token that may **change virtual machines**, to set `expires_at`. Store it in the `vm-extend` environment (see the notes) | `<NetBox token with change permission on virtual machines>` |
| `NETBOX_TOKEN` | Secret | `vm-expiry`, `vm-resize`, `drift-check`, `terraform-plan` | NetBox API token. **Read-only** is enough for all of them and is safer | `<read-only NetBox token>` |
| `PROXMOX_ENDPOINT` | Secret | `drift-check`, `terraform-plan` | Proxmox API address, for the drift check and the real plan | `https://pve01.example.org:8006/` |
| `PROXMOX_API_TOKEN` | Secret | `drift-check`, `terraform-plan` | Proxmox API token for the drift check and the real plan. Use a token with only the `PVEAuditor` role | `terraform-plan@pve!ci=<secret>` |
| `SSH_PUBLIC_KEYS` | Secret | `terraform-plan` | The ops public key(s) as a JSON list, for the real plan | `["ssh-ed25519 AAAA... noc-ops"]` |
| `SLACK_WEBHOOK_URL` | Secret | `vm-expiry`, `drift-check` | Optional. A Slack incoming webhook for the alerts in [section 12](#12-slack-alerts-optional). Only the issue steps get it | `https://hooks.slack.com/services/<team>/<channel>/<secret>` |

Notes:

- The four Proxmox and NetBox secrets for `terraform-plan` are optional. Without all of them, PRs get a mock plan. Anyone who can push a branch can change the Terraform code in a PR and could send these tokens to their own server, so they **must be read-only** and must never be the tokens used for `apply`. A real plan also needs a self-hosted runner that can reach Proxmox and NetBox.
- `drift-check` uses the same read-only `PROXMOX_ENDPOINT` and `PROXMOX_API_TOKEN`. Setting them also turns on the real plan for PRs, so the warning above applies. The drift check also needs a runner that can reach Proxmox and NetBox: GitHub-hosted runners (`ubuntu-latest`, used today) can't reach internal servers.
- `NETBOX_WRITE_TOKEN` is the only write token any workflow gets. Give it a NetBox user whose only permission is *change* on *Virtualization > Virtual machine*. Store it as a secret of the environment `vm-extend` (**Settings → Environments → vm-extend**, deployment branches: `main` only), not as a repository secret: then a workflow changed in a pull request cannot read it. `gh secret set NETBOX_WRITE_TOKEN --env vm-extend` does that. The `vm-extend` workflow uses `NETBOX_URL` from the repository secrets as well.
- `GITHUB_TOKEN` is created by GitHub for every run. You don't set it.
- No workflow needs the state store keys or a write token. Those stay on the NOC machine:

| On the NOC machine (not repository secrets) | For |
|---|---|
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | State store (MinIO) access key |
| `TF_VAR_proxmox_endpoint`, `TF_VAR_proxmox_api_token` | Proxmox, with a token that can build VMs |
| `TF_VAR_netbox_url`, `TF_VAR_netbox_api_token` | NetBox, with a token that can write |
| `TF_VAR_ssh_public_keys` | The ops public key(s), as a JSON list |
| `terraform/backend.hcl` | Bucket and endpoint of the state store (copied from `terraform/backend.hcl.example`) |

### Labels

| Label | Created by | Meaning |
|---|---|---|
| `vm-request` | You, once (`gh label create vm-request`) | Added by the issue form. Only these issues are checked |
| `approved` | You, once (`gh label create approved`) | A senior approved the request. Adding it starts the `vm-request` workflow |
| `vm-expiry` | The `vm-expiry` workflow, on its first report | The one daily expiry report |
| `extend-approved` | You, once (`gh label create extend-approved`) | A senior approved the owner's `/extend` comment. Adding it starts the `vm-extend` workflow, which removes it again |
| `vm-resize` | You, once (`gh label create vm-resize`) | Added by the **VM resize** issue form. Only these issues are resized |
| `resize-approved` | You, once (`gh label create resize-approved`) | A senior approved the resize. Adding it starts the `vm-resize` workflow |
| `vm-drift` | The `drift-check` workflow, on its first report | The one weekly drift report |
| `vm-delete` | The VM portal, on its first delete request | Someone asks NOC to remove an expired VM ([section 14](#14-the-vm-portal)). Nothing reacts to it automatically |

## All workflows

| File | Name | Runs on | Does |
|---|---|---|---|
| `.github/workflows/vm-request.yml` | `vm-request` | The `approved` label added to a `vm-request` issue | Checks the approver and the request, writes `terraform.tfvars`, comments on the issue |
| `.github/workflows/vm-expiry.yml` | `vm-expiry` | Every day 06:00 UTC, or by hand | Lists expired VMs (dry-run), keeps one `vm-expiry` issue, warns owners 7 days before expiry, optional Slack alert when the list changes |
| `.github/workflows/vm-extend.yml` | `vm-extend` | The `extend-approved` label added to a `vm-request` issue | Checks the approver and the owner's `/extend` comment, sets the new `expires_at` in NetBox |
| `.github/workflows/drift-check.yml` | `drift-check` | Every Monday 07:00 UTC, or by hand | Compares NetBox and Proxmox (read-only), keeps one `vm-drift` issue, optional Slack alert when the list changes |
| `.github/workflows/vm-resize.yml` | `vm-resize` | The `resize-approved` label added to a `vm-resize` issue | Checks the approver, the VM in NetBox and the new size, writes `terraform.tfvars`, comments the plan on the issue |
| `.github/workflows/terraform-plan.yml` | `terraform-plan` | Every pull request | Plans the example request, keeps one plan comment on the PR |
| `.github/workflows/terraform.yml` | `terraform` | Every pull request and every push to `main` | `terraform fmt`, `validate`, `test`, all script tests, the VM portal's Go checks, and the secret scan of the full git history ([section 15](#15-secret-scanning-gitleaks)). On pull requests also `make check` ([section 13](#13-run-every-check-make-check)) |

## Known limits

- **Building and removing are manual.** No workflow runs `terraform apply` or `terraform destroy`.
- **The PR plan comment plans the example request**, not a VM request. It shows the effect of code changes, not of one VM.
- **Artifacts expire** after the repository's retention period, often before a 90-day VM expires. Keep a copy of the request files ([section 4.1](#41-get-the-request-files)) or rebuild them ([section 9.2](#92-get-the-vms-terraformtfvars)).
- **An extension changes only NetBox.** Terraform's files and the Proxmox tag keep the old date, and a `terraform apply` with the old `terraform.tfvars` would undo the extension ([section 8](#8-extend-a-vm)).
- **The warning goes to the person who opened the request issue**, not to the owner email in the request. If someone else opened it for the owner, they get the warning and must pass it on.
- **Slack alerts follow the report issue.** Closing a report by hand, or removing its hidden `slack-alerted` line, makes the next run alert the same problems again. A failed "all clear" is not sent again ([section 12.4](#124-when-slack-fails)).
- **Slack alerts are per workflow run.** A problem that appears and is fixed between two runs is never reported. For drift that is up to a week.
- **The drift check compares NetBox with Proxmox, not with Terraform's state.** A change made the same way on both sides by hand is not found. Neither is drift in things it doesn't compare, such as the node, the storage or the network bridge.
- **An extension changes `expires_at` only in NetBox** ([section 8](#8-extend-a-vm)), so the Proxmox tag `expires-<date>` keeps the old date. The drift check doesn't compare dates, so this is not reported.
- **The resize plan comment has no state**, so it shows every resource as new. Only NOC's `terraform plan` against the VM's state shows the real change ([section 10.4](#104-apply-the-resize-noc)).
- **After a resize, only the resize's `terraform.tfvars` is right.** The original request's artifact still has the old size. Re-approving the original request (`approved`) would also write the old size.
- **Anyone who can open an issue can ask to resize any Terraform VM.** The workflow doesn't check that the person who asked owns it. The senior checks that before approving, and NOC checks the owner shown in the plan comment before applying.
- **One warning per VM and expiry date.** If it is missed, there is no reminder: the next notice is the expiry issue.
- **The `approved` label stays on the issue after the request is edited.** The label does not mean the current text was approved. The approved version is the one in the artifact of the last successful run.
