# VM runbook

How a test or dev VM is requested, approved, built, kept, extended and removed with this repository, and what to do when something fails.

`scripts/tests/test_runbook.py` checks that every workflow file, script, script option, secret and variable named here exists in the repository. If you rename one of them, update this file in the same change.

## Who does what

| Role | Does |
|---|---|
| **Developer** | Asks for a VM with the issue form. Owns the VM until it is removed. |
| **Senior** | Approves a request by adding the `approved` label. Must be listed in the `VM_APPROVERS` variable. |
| **NOC** | Runs `terraform apply` to build an approved VM, and `terraform destroy` to remove an expired one. Looks after the secrets, the state store and failures. |

## The life of a VM

| Step | Who | How | Automatic? |
|---|---|---|---|
| 1. Ask | Developer | Issue form **VM request** | — |
| 2. Approve | Senior | Add the `approved` label | — |
| 3. Check | `vm-request` workflow | Checks the request, writes `terraform.tfvars`, comments on the issue | Yes |
| 4. Build | NOC | `terraform apply` with that `terraform.tfvars` | **No**, by hand |
| 5. Watch | `vm-expiry` workflow | Every day at 06:00 UTC, one issue that lists the expired VMs | Yes |
| 6a. Extend | Developer + senior + NOC | Edit the expiry date, approve again, `terraform apply` | Partly |
| 6b. Remove | NOC | `terraform destroy` | **No**, by hand |

No workflow ever creates, changes or deletes a VM. Only a person who runs `terraform apply` or `terraform destroy` does.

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

Optional: NOC can mark expired VMs as `decommissioning` in NetBox before removing them. This needs a NetBox token with write access, so run it on your own machine, never in a workflow:

```sh
export NETBOX_URL='https://netbox.example.org'
read -rsp 'NetBox token (write): ' NETBOX_TOKEN; echo; export NETBOX_TOKEN
python3 scripts/netbox_expired_vms.py             # dry-run: shows what would change
python3 scripts/netbox_expired_vms.py --execute   # sets the status; deletes nothing
```

## 8. Extend a VM

1. **Developer:** edit the request issue and change **Expiry date** to the new date. It must be at most 90 days after the day of the new approval.
2. **Senior:** remove the `approved` label and add it again. The `vm-request` workflow checks the request again and comments the new `terraform.tfvars`.
   ```sh
   gh issue edit 42 --remove-label approved
   gh issue edit 42 --add-label approved
   ```
3. **NOC:** download the new artifact from the new run and apply it, exactly as in [section 4](#4-build-the-vm-noc). The VM name is the same, so the state key is the same, and Terraform finds the existing VM.
   The plan must show only changes in place (`~`): `0 to add` and `0 to destroy`. If it shows a replacement or a destroy, stop (see [section 5](#reading-the-plan-itself)).

After the apply, the new date is in NetBox. The next daily run drops the VM from the expiry issue.

Never change the **VM name** in an extension. Another name is another state key, and Terraform would build a second VM.

## 9. Remove an expired VM (`terraform destroy`)

### 9.1 Find the VM and its request

- The VM name is in the expiry issue.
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
| `vm-request` workflow | Not affected. It doesn't talk to NetBox | — |
| `terraform apply` / `destroy` | Fails at the start with the same NetBox error. Nothing was changed | Wait until NetBox is back, then run it again. Don't build VMs by hand meanwhile: NetBox would not know their IPs |

### Missing secrets or variables

| Missing | Effect | Fails? |
|---|---|---|
| `NETBOX_URL` or `NETBOX_TOKEN` | `vm-expiry` skips. The run shows the notice "vm-expiry skipped" and names the missing secrets. No issue is changed | No |
| Any of `PROXMOX_ENDPOINT`, `PROXMOX_API_TOKEN`, `NETBOX_URL`, `NETBOX_TOKEN`, `SSH_PUBLIC_KEYS` | `terraform-plan` runs a **mock plan**. The comment names the missing secrets | No |
| `VM_APPROVERS` | `vm-request` removes every `approved` label and comments that nobody can approve yet | The workflow run is marked failed. Nothing is built or changed |

To fix it, set the secret or variable as in the next section. Then run the workflow again: `gh workflow run vm-expiry.yml` for the expiry check, a new push or `gh run rerun RUN_ID` for a PR plan, or remove and add `approved` again for a request.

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
| `VM_APPROVERS` | Variable | `vm-request` | Comma-separated GitHub logins of the seniors who may approve | `senior-login-1,senior-login-2` |
| `NETBOX_URL` | Secret | `vm-expiry`, `terraform-plan` | NetBox address | `https://netbox.example.org` |
| `NETBOX_TOKEN` | Secret | `vm-expiry`, `terraform-plan` | NetBox API token. **Read-only** is enough for both and is safer | `<read-only NetBox token>` |
| `PROXMOX_ENDPOINT` | Secret | `terraform-plan` | Proxmox API address, for the real plan | `https://pve01.example.org:8006/` |
| `PROXMOX_API_TOKEN` | Secret | `terraform-plan` | Proxmox API token for the real plan. Use a token with only the `PVEAuditor` role | `terraform-plan@pve!ci=<secret>` |
| `SSH_PUBLIC_KEYS` | Secret | `terraform-plan` | The ops public key(s) as a JSON list, for the real plan | `["ssh-ed25519 AAAA... noc-ops"]` |

Notes:

- The four Proxmox and NetBox secrets for `terraform-plan` are optional. Without all of them, PRs get a mock plan. Anyone who can push a branch can change the Terraform code in a PR and could send these tokens to their own server, so they **must be read-only** and must never be the tokens used for `apply`. A real plan also needs a self-hosted runner that can reach Proxmox and NetBox.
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

## All workflows

| File | Name | Runs on | Does |
|---|---|---|---|
| `.github/workflows/vm-request.yml` | `vm-request` | The `approved` label added to a `vm-request` issue | Checks the approver and the request, writes `terraform.tfvars`, comments on the issue |
| `.github/workflows/vm-expiry.yml` | `vm-expiry` | Every day 06:00 UTC, or by hand | Lists expired VMs (dry-run), keeps one `vm-expiry` issue |
| `.github/workflows/terraform-plan.yml` | `terraform-plan` | Every pull request | Plans the example request, keeps one plan comment on the PR |
| `.github/workflows/terraform.yml` | `terraform` | Pushes to `main` and PRs that change Terraform, scripts or workflows | `terraform fmt`, `validate`, `test`, and all script tests |

## Known limits

- **Building and removing are manual.** No workflow runs `terraform apply` or `terraform destroy`.
- **The PR plan comment plans the example request**, not a VM request. It shows the effect of code changes, not of one VM.
- **Artifacts expire** after the repository's retention period, often before a 90-day VM expires. Keep a copy of the request files ([section 4.1](#41-get-the-request-files)) or rebuild them ([section 9.2](#92-get-the-vms-terraformtfvars)).
- **An extension changes `created_at`** in NetBox to the date of the new approval, because the check sets `created_at` to the day it runs.
- **The `approved` label stays on the issue after the request is edited.** The label does not mean the current text was approved. The approved version is the one in the artifact of the last successful run.
