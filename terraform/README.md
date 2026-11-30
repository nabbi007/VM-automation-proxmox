# Terraform: one test VM on Proxmox, IP from NetBox

This is the Terraform project from `../strong-case.md`, sections 3.3 and 4.1 to 4.5.
One run builds **one VM**:

1. Look up the prefix (for example `10.99.99.0/24`) and the cluster in NetBox.
2. Create the VM record in NetBox with owner, purpose, ticket, `created_at`, `expires_at` and `managed_by`.
3. Take the **next free IP** from the prefix (`netbox_available_ip_address`, an atomic `POST .../available-ips/`), assign it to the VM's interface and make it the primary IP.
4. Clone the template in Proxmox (linked clone by default), set CPU, RAM, disk size and VLAN tag.
5. Hand the IP, gateway, DNS, user and SSH key to cloud-init. The VM configures itself on first boot.

`terraform destroy` removes the VM from Proxmox and deletes the NetBox IP and VM records, so the IP goes back to the pool.

## Files

| File | What it holds |
|---|---|
| `versions.tf` | Terraform and provider versions, plus a commented GitLab state backend |
| `providers.tf` | Provider setup. All credentials come from variables |
| `variables.tf` | Every input, with validation rules (only `dev-*`/`test-*` names, TTL 1 to 90 days, and so on) |
| `main.tf` | NetBox lookups and records, IP allocation, the Proxmox clone and cloud-init |
| `outputs.tf` | IP, `ssh` command, expiry date and IDs for the PR comment and the cleanup job |
| `terraform.tfvars.example` | Every variable with example values. Copy it to `terraform.tfvars` |
| `tests/` | `terraform test` files. They use `mock_provider`, so they need no servers and no credentials |

## Run the tests (no servers needed)

```sh
terraform init
terraform validate
terraform test
```

The tests replace both providers with mocks. NetBox "returns" the prefix `10.99.99.0/24` and the IP `10.99.99.42/24` (see `tests/mocks/netbox.tfmock.hcl`). They check:

- `vm.tftest.hcl`: the NetBox IP goes into cloud-init unchanged, the gateway defaults to `.1`, the template is cloned, the size and VLAN are right, the NetBox records and custom fields are right (`2026-11-20` + 30 days = `2026-12-20`), and the outputs are right.
- `edge_cases.tftest.hcl`: the build stops if NetBox returns the wrong netmask or hands out the gateway address. Also covers a TTL that crosses the year end and turning custom fields off.
- `validation.tftest.hcl`: bad requests fail at plan time, before anything is built (`prod-*` names, bad TTL or date, a gateway outside the prefix, a malformed token, a private key pasted instead of a public key, and so on).

## Run it for real

```sh
cp terraform.tfvars.example terraform.tfvars   # then edit; it is git-ignored
terraform init
terraform plan
terraform apply
```

In GitLab CI, do not use a tfvars file for secrets. Store them as masked, protected CI variables:

| CI variable | Meaning |
|---|---|
| `TF_VAR_proxmox_endpoint` | `https://pve01.example.org:8006/` |
| `TF_VAR_proxmox_api_token` | `terraform@pve!ci=<secret>` |
| `TF_VAR_netbox_url` | `https://netbox.example.org` |
| `TF_VAR_netbox_api_token` | NetBox token |
| `TF_VAR_ssh_public_keys` | `["ssh-ed25519 AAAA... noc-ops"]` |

The request fields (`vm_name`, `cpu_cores`, `ttl_days`, and so on) come from the developer's YAML file. Each VM must have **its own state** (see the backend comment in `versions.tf`). This project describes exactly one VM per state.

## What must exist before the first apply

**Proxmox**

- A cloud-init template (`tpl-ubuntu-2404`) built from the Ubuntu cloud image. It needs a cloud-init drive slot and its boot disk on `scsi0` (or set `disk_interface`). Set `template_vm_id` to its VM ID.
- An API token for `terraform@pve`. Besides the privileges in proposal section 4.7, the provider needs `VM.Audit`, `VM.PowerMgmt` (to start the clone and stop it on destroy), `VM.Config.Cloudinit`, `Datastore.Audit` and, on PVE 8 or later, `SDN.Use` on the bridge. The token also needs `VM.Clone` on the template itself (`/vms/<template id>`), not only on the test pool. If the token has privilege separation on, give these ACLs to the token, not only to the user.
- A linked clone must stay on the template's storage. Use `full_clone = true` to clone to another `datastore_id`.

**NetBox**

- The prefix, for example `10.99.99.0/24`.
- The gateway IP (`10.99.99.1`) already recorded in NetBox, so it is never handed out. The plan stops if it is.
- A cluster named like `netbox_cluster_name`. NetBox needs every VM to be in a cluster or a site.
- Custom fields on *Virtualization > Virtual machine*: `requester`, `purpose`, `ticket`, `created_at`, `expires_at`, `managed_by`. Use text type for all of them, or Date type for the two dates. Until they exist, set `netbox_set_custom_fields = false`. The same data is also written to the VM's comments.

## Things to know

- **The IP is not shown in `terraform plan`.** NetBox allocates the IP when the resource is created, so the plan shows `(known after apply)`. Proposal section 3.3 step 3 says the plan will show the IP. A plan can only show it by *peeking* at the free list without reserving anything, and another pipeline could take that IP before the apply runs. The real IP appears in the `apply` output (`ip_address`, `ssh_command`).
- **If the Proxmox clone fails, the IP stays reserved.** Terraform keeps the NetBox IP in state. Running `apply` again reuses the same IP, and `destroy` frees it. The pipeline should run `terraform destroy` when an apply fails, so the IP really goes back to the pool as the proposal says.
- **Changing the TTL** changes `expires_at` in NetBox and the `expires-YYYY-MM-DD` tag in Proxmox in place. Nothing is rebuilt.
- **`created_at` is an input**, not "today". If it were "today", every nightly drift check would show a change. Write it into the request YAML once, when the request is made.
- **QEMU guest agent** is off by default because Ubuntu cloud images do not ship it. If you install it in the template, set `qemu_agent_enabled = true`. Otherwise apply waits for the agent until it times out.
