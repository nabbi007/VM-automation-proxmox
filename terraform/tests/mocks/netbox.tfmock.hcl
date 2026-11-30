# Fake NetBox answers shared by all test files.

# The prefix the VM's IP is taken from.
mock_data "netbox_prefix" {
  defaults = {
    id     = 7
    prefix = "10.99.99.0/24"
  }
}

mock_data "netbox_cluster" {
  defaults = {
    id   = 3
    name = "proxmox-test"
  }
}

mock_resource "netbox_virtual_machine" {
  defaults = {
    id = 501
  }
}

mock_resource "netbox_virtual_machine_interface" {
  defaults = {
    id = 601
  }
}

# Stands in for POST /api/ipam/prefixes/7/available-ips/.
mock_resource "netbox_available_ip_address" {
  defaults = {
    id         = 701
    ip_address = "10.99.99.42/24"
  }
}
