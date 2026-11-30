# Tests the whole build with mocked providers. No Proxmox or NetBox is
# contacted and no credentials are needed: the values below are fake.
#
# Run with:  terraform init -backend=false && terraform test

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

run "netbox_allocates_ip_and_records_vm" {
  command = apply

  assert {
    condition     = netbox_available_ip_address.this.prefix_id == 7
    error_message = "The IP must be allocated from the prefix found in NetBox."
  }

  assert {
    condition     = netbox_available_ip_address.this.status == "active"
    error_message = "The allocated IP must be marked active."
  }

  assert {
    condition     = netbox_available_ip_address.this.virtual_machine_interface_id == netbox_virtual_machine_interface.this.id
    error_message = "The IP must be assigned to the VM's NetBox interface."
  }

  assert {
    condition     = netbox_available_ip_address.this.dns_name == "dev-kafka-test"
    error_message = "The IP's DNS name must be the VM name."
  }

  assert {
    condition     = netbox_virtual_machine_interface.this.virtual_machine_id == netbox_virtual_machine.this.id
    error_message = "The interface must belong to the NetBox VM."
  }

  assert {
    condition     = netbox_primary_ip.this.virtual_machine_id == 501 && netbox_primary_ip.this.ip_address_id == 701
    error_message = "The allocated IP must be set as the VM's primary IPv4."
  }

  assert {
    condition     = netbox_virtual_machine.this.cluster_id == 3
    error_message = "The NetBox VM must be placed in the looked-up cluster."
  }

  assert {
    condition = (
      netbox_virtual_machine.this.vcpus == 2 &&
      netbox_virtual_machine.this.memory_mb == 4096 &&
      netbox_virtual_machine.this.disk_size_mb == 40960
    )
    error_message = "NetBox must record the requested CPU, RAM and disk."
  }

  assert {
    condition = netbox_virtual_machine.this.custom_fields == tomap({
      requester  = "dev@wacren.org"
      purpose    = "Kafka upgrade test"
      ticket     = "SUPPORT-1234"
      created_at = "2026-11-20"
      expires_at = "2026-12-20"
      managed_by = "terraform"
    })
    error_message = "NetBox custom fields must hold owner, purpose, ticket and the TTL dates."
  }
}

run "proxmox_clones_template" {
  command = apply

  assert {
    condition     = proxmox_virtual_environment_vm.this.clone[0].vm_id == 9000
    error_message = "The VM must be cloned from the template."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.clone[0].full == false
    error_message = "Default must be a linked clone."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.clone[0].datastore_id == null
    error_message = "A linked clone must not ask for a different datastore."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.name == "dev-kafka-test" && proxmox_virtual_environment_vm.this.node_name == "pve01"
    error_message = "Name and node must come from the request."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.cpu[0].cores == 2 && proxmox_virtual_environment_vm.this.memory[0].dedicated == 4096
    error_message = "CPU and RAM must match the request."
  }

  assert {
    condition = (
      proxmox_virtual_environment_vm.this.disk[0].interface == "scsi0" &&
      proxmox_virtual_environment_vm.this.disk[0].size == 40 &&
      proxmox_virtual_environment_vm.this.disk[0].datastore_id == "local-lvm"
    )
    error_message = "The template's boot disk must be resized to the requested size."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.network_device[0].vlan_id == 99 && proxmox_virtual_environment_vm.this.network_device[0].bridge == "vmbr0"
    error_message = "The NIC must be on the requested VLAN."
  }

  assert {
    condition     = contains(proxmox_virtual_environment_vm.this.tags, "expires-2026-12-20") && contains(proxmox_virtual_environment_vm.this.tags, "terraform")
    error_message = "Proxmox tags must show the VM is Terraform-managed and when it expires."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.started && proxmox_virtual_environment_vm.this.stop_on_destroy
    error_message = "The VM must start after clone and be stopped hard on destroy."
  }
}

run "cloud_init_gets_netbox_ip" {
  command = apply

  assert {
    condition     = proxmox_virtual_environment_vm.this.initialization[0].ip_config[0].ipv4[0].address == netbox_available_ip_address.this.ip_address
    error_message = "cloud-init must use exactly the IP NetBox allocated."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.initialization[0].ip_config[0].ipv4[0].address == "10.99.99.42/24"
    error_message = "cloud-init IP must be in CIDR form."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.initialization[0].ip_config[0].ipv4[0].gateway == "10.99.99.1"
    error_message = "Gateway must default to the first host of the prefix."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.initialization[0].dns[0].servers == tolist(["10.0.0.53", "8.8.8.8"])
    error_message = "cloud-init must set the requested DNS servers."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.initialization[0].user_account[0].username == "ubuntu"
    error_message = "cloud-init user must default to ubuntu."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.initialization[0].user_account[0].keys == tolist(["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyOnly noc-ops"])
    error_message = "cloud-init must install the ops SSH key."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.initialization[0].user_account[0].password == null
    error_message = "No password login: SSH keys only."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.initialization[0].datastore_id == "local-lvm"
    error_message = "The cloud-init drive must default to the VM's datastore."
  }
}

run "outputs_for_pr_comment" {
  command = apply

  assert {
    condition     = output.ip_address == "10.99.99.42"
    error_message = "ip_address output must not include the prefix length."
  }

  assert {
    condition     = output.ip_cidr == "10.99.99.42/24"
    error_message = "ip_cidr output must be in CIDR form."
  }

  assert {
    condition     = output.ssh_command == "ssh ubuntu@10.99.99.42"
    error_message = "ssh_command must be ready to paste."
  }

  assert {
    condition     = output.expires_at == "2026-12-20"
    error_message = "expires_at must be created_at + ttl_days."
  }

  assert {
    condition     = output.netbox_vm_id == 501 && output.netbox_ip_id == 701
    error_message = "NetBox IDs must be exported for the cleanup job."
  }
}

run "full_clone_on_other_storage" {
  command = apply

  variables {
    full_clone             = true
    datastore_id           = "ceph-vm"
    cloudinit_datastore_id = "local-lvm"
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.clone[0].full && proxmox_virtual_environment_vm.this.clone[0].datastore_id == "ceph-vm"
    error_message = "A full clone must go to the requested datastore."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.initialization[0].datastore_id == "local-lvm"
    error_message = "cloudinit_datastore_id must override the cloud-init drive storage."
  }
}

run "custom_gateway_domain_and_untagged" {
  command = apply

  variables {
    gateway    = "10.99.99.254"
    dns_domain = "test.wacren.net"
    vlan_id    = null
    ci_user    = "noc"
    ttl_days   = 7
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.initialization[0].ip_config[0].ipv4[0].gateway == "10.99.99.254"
    error_message = "An explicit gateway must win over the default."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.initialization[0].dns[0].domain == "test.wacren.net"
    error_message = "cloud-init must set the search domain."
  }

  assert {
    condition     = netbox_available_ip_address.this.dns_name == "dev-kafka-test.test.wacren.net"
    error_message = "NetBox DNS name must be the FQDN when a domain is set."
  }

  assert {
    condition     = proxmox_virtual_environment_vm.this.network_device[0].vlan_id == null
    error_message = "vlan_id = null must give an untagged NIC."
  }

  assert {
    condition     = output.ssh_command == "ssh noc@10.99.99.42"
    error_message = "ssh_command must use ci_user."
  }

  assert {
    condition     = output.expires_at == "2026-11-27"
    error_message = "expires_at must follow ttl_days."
  }
}
