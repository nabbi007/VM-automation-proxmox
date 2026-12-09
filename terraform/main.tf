locals {
  prefix_length = split("/", var.netbox_prefix)[1]
  gateway       = coalesce(var.gateway, cidrhost(var.netbox_prefix, 1))

  expires_at = formatdate("YYYY-MM-DD", timeadd("${var.created_at}T00:00:00Z", "${var.ttl_days * 24}h"))

  fqdn = var.dns_domain == null ? var.vm_name : "${var.vm_name}.${var.dns_domain}"

  ip_cidr    = netbox_available_ip_address.this.ip_address
  ip_address = split("/", local.ip_cidr)[0]

  custom_fields = {
    requester  = var.requester
    purpose    = var.purpose
    ticket     = var.ticket
    created_at = var.created_at
    expires_at = local.expires_at
    managed_by = "terraform"
  }

  description = join("\n", [
    "Managed by Terraform. Do not edit by hand.",
    "Requester: ${var.requester}",
    "Purpose: ${var.purpose}",
    "Ticket: ${var.ticket}",
    "Created: ${var.created_at}",
    "Expires: ${local.expires_at}",
  ])
}

data "netbox_prefix" "vm" {
  prefix = var.netbox_prefix
}

data "netbox_cluster" "proxmox" {
  name = var.netbox_cluster_name
}

resource "netbox_virtual_machine" "this" {
  name          = var.vm_name
  cluster_id    = data.netbox_cluster.proxmox.id
  status        = "active"
  vcpus         = var.cpu_cores
  memory_mb     = var.memory_mb
  disk_size_mb  = var.disk_gb * 1024
  description   = "${var.purpose} (${var.ticket})"
  comments      = local.description
  custom_fields = var.netbox_set_custom_fields ? local.custom_fields : null
}

resource "netbox_virtual_machine_interface" "this" {
  name               = var.netbox_interface_name
  virtual_machine_id = netbox_virtual_machine.this.id
}

resource "netbox_available_ip_address" "this" {
  prefix_id                    = data.netbox_prefix.vm.id
  status                       = "active"
  dns_name                     = local.fqdn
  description                  = "${var.vm_name} (${var.ticket})"
  virtual_machine_interface_id = netbox_virtual_machine_interface.this.id
}

resource "netbox_primary_ip" "this" {
  virtual_machine_id = netbox_virtual_machine.this.id
  ip_address_id      = netbox_available_ip_address.this.id
}

resource "proxmox_virtual_environment_vm" "this" {
  name        = var.vm_name
  node_name   = var.proxmox_node
  description = local.description
  pool_id     = var.proxmox_pool
  tags        = ["terraform", "expires-${local.expires_at}"]

  clone {
    vm_id        = var.template_vm_id
    full         = var.full_clone
    datastore_id = var.full_clone ? var.datastore_id : null
  }

  cpu {
    cores = var.cpu_cores
    type  = var.cpu_type
  }

  memory {
    dedicated = var.memory_mb
  }

  disk {
    interface    = var.disk_interface
    datastore_id = var.datastore_id
    size         = var.disk_gb
  }

  network_device {
    bridge  = var.network_bridge
    model   = "virtio"
    vlan_id = var.vlan_id
  }

  operating_system {
    type = "l26"
  }

  agent {
    enabled = var.qemu_agent_enabled
  }

  initialization {
    datastore_id = coalesce(var.cloudinit_datastore_id, var.datastore_id)

    ip_config {
      ipv4 {
        address = local.ip_cidr
        gateway = local.gateway
      }
    }

    dns {
      servers = var.dns_servers
      domain  = var.dns_domain
    }

    user_account {
      username = var.ci_user
      keys     = [for k in var.ssh_public_keys : trimspace(k)]
    }
  }

  started         = true
  stop_on_destroy = true

  lifecycle {
    precondition {
      condition     = try(split("/", local.ip_cidr)[1] == local.prefix_length, false)
      error_message = "NetBox returned an IP whose prefix length does not match netbox_prefix. cloud-init needs CIDR form such as 10.99.99.42/24. Check the prefix in NetBox."
    }
    precondition {
      condition     = local.ip_address != local.gateway
      error_message = "NetBox allocated the gateway address. Reserve the gateway IP in NetBox so it is never handed out."
    }
  }
}
