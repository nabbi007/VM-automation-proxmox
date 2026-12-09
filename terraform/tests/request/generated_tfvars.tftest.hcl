mock_provider "proxmox" {}

mock_provider "netbox" {
  source = "./tests/mocks"
}

variables {
  proxmox_endpoint  = "https://pve.example.test:8006/"
  proxmox_api_token = "terraform@pve!ci=00000000-0000-0000-0000-000000000000"
  netbox_url        = "https://netbox.example.test"
  netbox_api_token  = "fake-netbox-token"
  ssh_public_keys   = ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyOnly noc-ops"]
}

run "generated_tfvars_plan" {
  command = plan

  assert {
    condition     = proxmox_virtual_environment_vm.this.name == var.vm_name
    error_message = "The planned VM must have the requested name."
  }

  assert {
    condition     = netbox_virtual_machine.this.vcpus == var.cpu_cores && netbox_virtual_machine.this.memory_mb == var.memory_mb
    error_message = "The NetBox record must have the requested size."
  }

  assert {
    condition     = output.expires_at == formatdate("YYYY-MM-DD", timeadd("${var.created_at}T00:00:00Z", "${var.ttl_days * 24}h"))
    error_message = "expires_at must be created_at + ttl_days."
  }
}
