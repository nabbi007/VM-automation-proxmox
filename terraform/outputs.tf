output "vm_name" {
  description = "Hostname of the VM."
  value       = proxmox_virtual_environment_vm.this.name
}

output "proxmox_vm_id" {
  description = "Proxmox VM ID."
  value       = proxmox_virtual_environment_vm.this.vm_id
}

output "ip_address" {
  description = "IPv4 address NetBox allocated to the VM."
  value       = local.ip_address
}

output "ip_cidr" {
  description = "IPv4 address with prefix length, as written into cloud-init."
  value       = local.ip_cidr
}

output "gateway" {
  description = "Gateway written into cloud-init."
  value       = local.gateway
}

output "netbox_vm_id" {
  description = "NetBox virtual machine object ID."
  value       = netbox_virtual_machine.this.id
}

output "netbox_ip_id" {
  description = "NetBox IP address object ID."
  value       = netbox_available_ip_address.this.id
}

output "expires_at" {
  description = "Date the cleanup job may destroy this VM (YYYY-MM-DD)."
  value       = local.expires_at
}

output "ssh_command" {
  description = "Command to log in to the new VM. The CI pipeline posts this on the PR."
  value       = "ssh ${var.ci_user}@${local.ip_address}"
}
