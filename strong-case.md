# VM Self-Service Automation at WACREN

**Author:** Illiasu Abubakar, NOC
**Date:** 2026-11-20
**Status:** Proposal for senior approval

---

## 1. Why we need this

Today, giving a developer a VM is a hand job. Every step is manual:

| Step | Who | Time |
|---|---|---|
| Find a free IP | NOC | 10 min |
| Add VM to NetBox | NOC | 10 min |
| Clone a running VM in Proxmox | NOC | 15 min |
| Change IP, gateway, hostname inside the VM | NOC | 15 min |
| Email the developer the details | NOC | 5 min |
| Clean up when done | Usually skipped | 0 min |

**One VM is about one hour of NOC time.** Old test VMs stay for months. IPs quietly leak out of the pool. There is no record of who asked, why, or when it should go.

If we do nothing, the mess grows every week.

---

## 2. What we propose

A small self-service system:

1. A developer fills a short form.
2. The senior reviews and approves.
3. The system builds the VM. It writes down who owns it and when it should die.
4. A small daily job cleans up VMs whose time is up.

Nothing is built unless the senior approves. Nothing is deleted unless the policy says so. Every step is written in Git, so the history is kept forever.

**Target: one VM in under 5 minutes, zero IP conflicts, zero ghost VMs.**

---

## 3. Architecture

### 3.1 The parts

| Part | Role | Open source | Already in use |
|---|---|---|---|
| Request form | A simple web form or a Git PR template. Collects name, size, VLAN, TTL, purpose, ticket. | Yes | No |
| Git repo (GitLab) | Stores every request as a small YAML file. The senior approves by merging. | Yes | Likely yes |
| CI pipeline (GitLab CI) | Runs `terraform plan` on open PRs and `terraform apply` on merge. | Yes | Likely yes |
| Terraform | Declares the VM as code. Talks to NetBox and Proxmox. | Yes | No |
| NetBox | Picks the next free IP. Records the VM, the owner and the TTL. | Yes | Yes |
| Proxmox API | Clones a prepared template, sets CPU, RAM, disk and VLAN. | Yes | Yes |
| cloud-init | Runs at first boot. Sets the IP, gateway, DNS, hostname and SSH key inside the VM. | Yes | Partly |
| Zabbix | Monitors the new VM. | Yes | Yes |
| Cleanup cron | Daily Python script. Reads NetBox. Warns owners. Destroys expired VMs. | Yes | No |

Only Terraform, the form and the cleanup cron are new. Everything else is tools we already run.

### 3.2 The high-level picture

See `C:\Users\Illiasu Abubakar\.kiro\crew\workspace\vm-automation\workflow.drawio`.

Open it in [draw.io desktop](https://www.drawio.com/) or the VS Code extension "Draw.io Integration" by Henning Dieterichs. It shows the whole flow, the five decision points, and every error path.

### 3.3 How a VM request flows, in plain words

1. Developer opens the form. Types the name (`dev-kafka-test`), size (`2 CPU, 4 GB RAM, 40 GB disk`), VLAN (`test-10.99.99.0/24`), TTL (`30 days`), purpose (`Kafka upgrade test`) and ticket (`SUPPORT-1234`).
2. The form commits a small YAML file into the Git repo and opens a Pull Request.
3. The CI pipeline runs on the PR. It checks that the YAML is valid. Then it runs `terraform plan`, which **does not change anything** but shows exactly what Terraform would do. The IP that NetBox would pick is printed in the plan output.
4. The senior opens the PR, reads the plan comment, and merges it if they approve. If not, they close it with a reason.
5. On merge, the pipeline runs `terraform apply`. This is the only moment anything is really created.
6. Terraform asks NetBox for the next free IP in the chosen prefix. NetBox gives one IP and marks it used, in the same API call.
7. Terraform tells Proxmox to clone the template VM with the right CPU, RAM, disk and VLAN tag.
8. The cloned VM boots. cloud-init reads the config Terraform injected and sets the IP, gateway, DNS, hostname and the SSH public key inside the VM.
9. The pipeline pings the VM and tries SSH. If both work, it registers the VM in Zabbix and posts a comment on the PR: `hostname, IP, ssh ubuntu@10.99.99.42`.
10. The VM lives. NetBox knows its `expires_at` date.
11. Three days before expiry, the daily cron emails the developer and the senior.
12. On expiry day, if no extension PR has been merged, the cron calls `terraform destroy` for that VM. Proxmox removes the VM. NetBox marks the IP free again. Zabbix stops monitoring it.

---

## 4. How each hard part actually works

These are the parts you will be asked about. Short, clear answers.

### 4.1 How we find a free IP

NetBox already has an API endpoint for this. For a prefix (for example `10.99.99.0/24`), NetBox exposes:

```
GET /api/ipam/prefixes/{id}/available-ips/
```

This returns one or more free IPs that are not yet assigned in NetBox. If we `POST` to the same endpoint, NetBox **atomically** allocates the next free IP and returns it. Two requests in the same second get two different IPs. No race condition.

In Terraform we use the `e-breuninger/netbox` provider's data source `netbox_available_ip_address`, which calls that endpoint under the hood. We never hand-pick IPs. NetBox is the only one deciding.

### 4.2 How the VM gets its IP, gateway and SSH key

Proxmox supports a thing called a **cloud-init drive**. A VM template built from an Ubuntu cloud image reads this drive on first boot and runs the instructions on it.

Terraform passes four things to Proxmox:

- `ipconfig0 = "ip=10.99.99.42/24,gw=10.99.99.1"`
- `nameserver = "8.8.8.8"`
- `sshkeys = "<the operator's public key>"`
- `ciuser = "ubuntu"`

Proxmox builds the small cloud-init drive and attaches it. When the VM boots, cloud-init reads the drive and applies all four. The VM comes up with the right network config. No one logs in to set it.

### 4.3 How we clone fast, without drifting VMs

We stop cloning running VMs. We build **one template VM**, called `tpl-ubuntu-2404`, from the official Ubuntu cloud image. We never run it. We only clone from it.

Proxmox supports **linked clones**: the clone shares the template's disk until it writes to it. A new VM takes seconds, not minutes, and barely uses disk until it is used.

Once a month we rebuild the template from the latest Ubuntu image, so clones get the latest security patches.

### 4.4 How we stop two requests taking the same IP

Three locks:

1. NetBox's allocate endpoint is atomic. It cannot hand the same IP twice.
2. Terraform state is locked during `apply` (we use S3 or the GitLab-managed backend with locking). Two pipelines cannot modify the same state at once.
3. Each VM is in its own Terraform workspace or its own state file, so a failed apply does not block other VMs.

### 4.5 How we track resources

Every VM gets these custom fields in NetBox:

| Field | Example | Set by |
|---|---|---|
| `requester` | `dev@wacren.org` | From the YAML |
| `purpose` | `Kafka upgrade test` | From the YAML |
| `ticket` | `SUPPORT-1234` | From the YAML |
| `created_at` | `2026-11-20` | By Terraform |
| `expires_at` | `2026-12-20` | By Terraform (`created_at + TTL`) |
| `managed_by` | `terraform` | By Terraform |

In NetBox we save a filter: **Test VMs expiring in 7 days**. The senior can see it on one dashboard page.

The real truth of what exists lives in three places and they must agree:
- **Git**: what was approved.
- **Terraform state**: what should exist.
- **Proxmox + NetBox**: what actually exists.

A nightly job runs `terraform plan` on every project and reports drift (someone deleted or changed a VM by hand). Drift is an alert, not a silent problem.

### 4.6 How we delete them after testing (cleanup)

A Python script runs daily on a small Linux VM:

1. Query NetBox for VMs where `managed_by = terraform` and `expires_at <= today + 3 days`.
2. For each, email the owner and the senior: "VM `dev-kafka-test` expires on 2026-12-20. Open an extension PR if you still need it."
3. The next day, re-check. Any VM where `expires_at < today` and no extension PR is merged gets destroyed by calling `terraform destroy -target=...` in its project.
4. `terraform destroy` removes the VM from Proxmox, removes the NetBox record, and the NetBox API releases the IP.
5. The script logs each action to a JSON file and posts a daily summary to the NOC channel.

An owner can extend by opening a tiny PR that changes one line (`ttl_days: 30` → `ttl_days: 60`). The senior still merges it. There is no hidden path.

### 4.7 How we keep the credentials safe

Four tokens are needed and they are kept apart:

| Token | Scope | Lives in |
|---|---|---|
| Proxmox API token for `terraform@pve` | Role `TerraformVMBuilder` with only `VM.Allocate`, `VM.Clone`, `VM.Config.*`, `Datastore.AllocateSpace` on the test pool. | GitLab CI secret `PROXMOX_TOKEN` |
| NetBox API token | Write on the chosen prefix and VM model only. | GitLab CI secret `NETBOX_TOKEN` |
| SSH key for new VMs | A dedicated ops key, not a personal one. | GitLab CI secret, public key injected by cloud-init |
| Senior's Git account | The only account with merge rights on the `vm-requests` repo. | Git itself, protected branch |

No secret ever touches a VM. No secret is in the repo. Rotating a secret is one click in the CI settings.

---

## 5. Edge cases and how we handle them

The diagram shows these with red boxes. The short version:

| Edge case | What happens |
|---|---|
| Invalid YAML (missing field, bad VLAN) | CI validation fails, PR comment shows the error, nothing is built. |
| Senior rejects the PR | PR is closed, the requester is notified, nothing is built. |
| No free IP in the prefix | Pipeline fails, NOC gets an alert, we extend the subnet or clean old VMs. |
| Proxmox template missing or clone fails | Pipeline fails, NetBox releases the IP, NOC is alerted. |
| VM boots but SSH fails | VM is quarantined for 24 hours for debug, then destroyed. Requester is told. |
| Someone deletes a VM by hand in Proxmox | Next drift check sees the mismatch, NetBox entry is cleaned, Git is updated. |
| Two PRs want the same name | Second CI validation fails (name uniqueness check). |
| Senior is on leave | A second approver is listed in `CODEOWNERS`, so the pipeline keeps moving. |
| Terraform state gets corrupted | State is backed up every apply. Rollback takes one command. |
| Request for production VM | Blocked by a schema rule: only `test-*` or `dev-*` prefixes allowed. Prod VMs stay manual for now. |

---

## 6. Rollout plan (safe, staged)

| Phase | Duration | What | Who tests |
|---|---|---|---|
| 1 | Week 1 | Build the template, the test VLAN, the NetBox prefix, the Terraform project. Private testing. | Me alone |
| 2 | Week 2 | One pilot developer. Test VLAN only. Short TTLs. | Me + one developer |
| 3 | Week 3 | Open to the team. Senior is the only merger. | Full team |
| 4 | Week 4 | Turn on the cleanup cron. Add drift detection. | NOC |
| Later | After month 1 | Review usage. If stable, consider dev VLAN. Production stays manual. | Senior decides |

At every phase, we can turn it off by removing CI access. Nothing is one-way.

---

## 7. The strong case, one page

| Dimension | Today | With this |
|---|---|---|
| Time per VM | ~60 min | ~5 min |
| Risk of IP conflict | Possible | Impossible (NetBox atomic) |
| Record of owner | Often missing | Always present (NetBox fields) |
| Cleanup | Skipped | Automatic, with warning |
| Approval trail | Email or chat | Git PR, kept forever |
| Rollback | Hand work | One command |
| Cost of tools | 0 | 0 (all open source) |
| New skills needed | None added | Terraform (one of us) |
| Lock-in | None | None (open source, plain text config) |
| NOC time saved per month | 0 | Maybe 10 to 20 hours, depending on volume |

**Risk if we do nothing:** more ghost VMs, more IP leaks, more hours lost to manual work.

**Risk if we do this:** small. Senior keeps the approval gate. Test VLAN is isolated. Production is not touched.

---

## 8. What I need from the senior

- Approval to start Phase 1.
- One Proxmox node or pool reserved for test.
- One new VLAN and one `/24` prefix in NetBox for test VMs.
- A Proxmox user `terraform@pve` with the limited role above.
- Agreement that they are the sole merger on the `vm-requests` repo for the first month.

That is it. No money. No new servers. No production change.

---

## 9. What I will deliver per phase

- **End of week 1:** The template VM and a working Terraform project that builds and destroys one test VM on demand. Short demo for the senior.
- **End of week 2:** One pilot VM built by a real developer via PR, and destroyed cleanly on TTL.
- **End of week 3:** Team access. First week's usage report.
- **End of week 4:** Cleanup cron live. Monthly report format agreed.

---

## 10. Things that are out of scope on purpose

- Production VMs. They stay hand-built for now.
- Non-Linux VMs. We start with Ubuntu only.
- Fancy web UI. A PR template is enough for phase 1. We can add a web form later.
- Billing / chargeback. Not needed at WACREN today.
- Kubernetes. Different shape of problem, different tool.

Keeping scope small is how this ships.

---

**End of proposal.**
