# Bad requests must be stopped at plan time, before anything is built.
# These are the "invalid YAML" and "production VM" edge cases from the proposal.

mock_provider "proxmox" {}

mock_provider "netbox" {
  source = "./tests/mocks"
}

variables {
  proxmox_endpoint  = "https://pve.example.test:8006/"
  proxmox_api_token = "terraform@pve!ci=00000000-0000-0000-0000-000000000000"
  netbox_url        = "https://netbox.example.test"
  netbox_api_token  = "fake-netbox-token"

  vm_name    = "test-valid-name"
  requester  = "dev@wacren.org"
  purpose    = "Validation tests"
  ticket     = "SUPPORT-1234"
  created_at = "2026-11-20"

  netbox_prefix       = "10.99.99.0/24"
  proxmox_node        = "pve01"
  template_vm_id      = 9000
  ssh_public_keys     = ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyOnly noc-ops"]
  netbox_cluster_name = "proxmox-test"
}

run "valid_request_plans" {
  command = plan
}

run "rejects_production_name" {
  command = plan
  variables {
    vm_name = "prod-db01"
  }
  expect_failures = [var.vm_name]
}

run "rejects_bare_name" {
  command = plan
  variables {
    vm_name = "kafka"
  }
  expect_failures = [var.vm_name]
}

run "rejects_uppercase_name" {
  command = plan
  variables {
    vm_name = "dev-Kafka"
  }
  expect_failures = [var.vm_name]
}

run "rejects_name_ending_in_hyphen" {
  command = plan
  variables {
    vm_name = "dev-kafka-"
  }
  expect_failures = [var.vm_name]
}

run "rejects_name_longer_than_63" {
  command = plan
  variables {
    vm_name = "dev-${join("", [for i in range(60) : "a"])}"
  }
  expect_failures = [var.vm_name]
}

run "rejects_ttl_out_of_range" {
  command = plan
  variables {
    ttl_days = 0
  }
  expect_failures = [var.ttl_days]
}

run "rejects_ttl_too_long" {
  command = plan
  variables {
    ttl_days = 365
  }
  expect_failures = [var.ttl_days]
}

run "rejects_impossible_date" {
  command = plan
  variables {
    created_at = "2026-02-30"
  }
  expect_failures = [var.created_at]
}

run "rejects_wrong_date_format" {
  command = plan
  variables {
    created_at = "20/11/2026"
  }
  expect_failures = [var.created_at]
}

run "rejects_bad_prefix" {
  command = plan
  variables {
    netbox_prefix = "10.99.99.0"
  }
  expect_failures = [var.netbox_prefix]
}

run "rejects_gateway_outside_prefix" {
  command = plan
  variables {
    gateway = "10.0.0.1"
  }
  expect_failures = [var.gateway]
}

run "rejects_gateway_not_an_ip" {
  command = plan
  variables {
    gateway = "gw.example.org"
  }
  expect_failures = [var.gateway]
}

run "rejects_vlan_out_of_range" {
  command = plan
  variables {
    vlan_id = 4095
  }
  expect_failures = [var.vlan_id]
}

run "rejects_bad_dns_server" {
  command = plan
  variables {
    dns_servers = ["dns.google"]
  }
  expect_failures = [var.dns_servers]
}

run "rejects_missing_ssh_key" {
  command = plan
  variables {
    ssh_public_keys = []
  }
  expect_failures = [var.ssh_public_keys]
}

run "rejects_private_key_or_garbage" {
  command = plan
  variables {
    ssh_public_keys = ["-----BEGIN OPENSSH PRIVATE KEY-----"]
  }
  expect_failures = [var.ssh_public_keys]
}

run "rejects_malformed_proxmox_token" {
  command = plan
  variables {
    proxmox_api_token = "just-a-secret"
  }
  expect_failures = [var.proxmox_api_token]
}

run "rejects_empty_netbox_token" {
  command = plan
  variables {
    netbox_api_token = "  "
  }
  expect_failures = [var.netbox_api_token]
}

run "rejects_endpoint_without_scheme" {
  command = plan
  variables {
    proxmox_endpoint = "pve.example.test:8006"
    netbox_url       = "netbox.example.test"
  }
  expect_failures = [var.proxmox_endpoint, var.netbox_url]
}

run "rejects_bad_requester" {
  command = plan
  variables {
    requester = "bob"
  }
  expect_failures = [var.requester]
}

run "rejects_bad_ticket" {
  command = plan
  variables {
    ticket = "support 1234"
  }
  expect_failures = [var.ticket]
}

run "rejects_oversized_vm" {
  command = plan
  variables {
    cpu_cores = 64
    memory_mb = 256
    disk_gb   = 2
  }
  expect_failures = [var.cpu_cores, var.memory_mb, var.disk_gb]
}

run "rejects_bad_template_id" {
  command = plan
  variables {
    template_vm_id = 42
  }
  expect_failures = [var.template_vm_id]
}

run "rejects_bad_disk_interface" {
  command = plan
  variables {
    disk_interface = "nvme0"
  }
  expect_failures = [var.disk_interface]
}
