# Plan-time checks and failure cases, with mocked providers.
# Kept apart from vm.tftest.hcl so every run here starts from empty state:
# these runs must see a fresh IP allocation, not one left by an earlier apply.

mock_provider "proxmox" {}

mock_provider "netbox" {
  source = "./tests/mocks"
}

variables {
  proxmox_endpoint  = "https://pve.example.test:8006/"
  proxmox_api_token = "terraform@pve!ci=00000000-0000-0000-0000-000000000000"
  netbox_url        = "https://netbox.example.test"
  netbox_api_token  = "fake-netbox-token"

  vm_name    = "dev-kafka-test"
  cpu_cores  = 2
  memory_mb  = 4096
  disk_gb    = 40
  requester  = "dev@wacren.org"
  purpose    = "Kafka upgrade test"
  ticket     = "SUPPORT-1234"
  created_at = "2026-11-20"
  ttl_days   = 30

  netbox_prefix = "10.99.99.0/24"
  vlan_id       = 99
  dns_servers   = ["10.0.0.53", "8.8.8.8"]

  proxmox_node   = "pve01"
  template_vm_id = 9000
  datastore_id   = "local-lvm"

  ssh_public_keys = ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyOnly noc-ops"]

  netbox_cluster_name = "proxmox-test"
}

# Failure cases first: they only plan, so they never leave an IP in state.

# NetBox returns a /32 instead of the prefix's /24, e.g. the prefix is set up
# wrong. cloud-init would then get a broken netmask, so the VM must not be built.
run "rejects_ip_with_wrong_mask" {
  command = plan

  override_resource {
    target          = netbox_available_ip_address.this
    override_during = plan
    values = {
      id         = 702
      ip_address = "10.99.99.42/32"
    }
  }

  expect_failures = [proxmox_virtual_environment_vm.this]
}

# The gateway was not reserved in NetBox and got handed out as a VM IP.
run "rejects_ip_equal_to_gateway" {
  command = plan

  override_resource {
    target          = netbox_available_ip_address.this
    override_during = plan
    values = {
      id         = 703
      ip_address = "10.99.99.1/24"
    }
  }

  expect_failures = [proxmox_virtual_environment_vm.this]
}

run "ttl_crosses_year_end" {
  command = plan

  variables {
    created_at = "2026-12-15"
    ttl_days   = 30
  }

  assert {
    condition     = output.expires_at == "2027-01-14"
    error_message = "expires_at must roll over into the next year correctly."
  }
}

run "custom_fields_can_be_turned_off" {
  command = apply

  variables {
    netbox_set_custom_fields = false
  }

  assert {
    condition     = !contains(keys(coalesce(netbox_virtual_machine.this.custom_fields, {})), "expires_at")
    error_message = "No custom fields must be sent when netbox_set_custom_fields is false."
  }

  assert {
    condition     = strcontains(netbox_virtual_machine.this.comments, "Expires: 2026-12-20")
    error_message = "Owner and expiry must still be visible in the NetBox comments."
  }
}
