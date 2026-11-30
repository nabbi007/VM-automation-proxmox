###############################################################################
# Credentials and endpoints
#
# None of these have defaults. Set them in terraform.tfvars (local testing) or
# as TF_VAR_* environment variables (GitLab CI secrets). Never commit them.
###############################################################################

variable "proxmox_endpoint" {
  description = "Proxmox VE API URL, for example https://pve01.example.org:8006/"
  type        = string

  validation {
    condition     = can(regex("^https?://", var.proxmox_endpoint))
    error_message = "proxmox_endpoint must start with https:// (or http://)."
  }
}

variable "proxmox_api_token" {
  description = "Proxmox API token in the form USER@REALM!TOKENID=SECRET, for example terraform@pve!ci=xxxxxxxx-xxxx-..."
  type        = string
  sensitive   = true

  validation {
    condition     = can(regex("^[^@\\s]+@[^!\\s]+![^=\\s]+=\\S+$", var.proxmox_api_token))
    error_message = "proxmox_api_token must look like USER@REALM!TOKENID=SECRET."
  }
}

variable "proxmox_insecure" {
  description = "Skip TLS verification for the Proxmox API. Only for self-signed lab certificates."
  type        = bool
  default     = false
}

variable "netbox_url" {
  description = "NetBox base URL, for example https://netbox.example.org"
  type        = string

  validation {
    condition     = can(regex("^https?://", var.netbox_url))
    error_message = "netbox_url must start with https:// (or http://)."
  }
}

variable "netbox_api_token" {
  description = "NetBox API token with write access to IPAM IP addresses and virtualization objects."
  type        = string
  sensitive   = true

  validation {
    condition     = length(trimspace(var.netbox_api_token)) > 0
    error_message = "netbox_api_token must not be empty."
  }
}

variable "netbox_insecure" {
  description = "Skip TLS verification for NetBox. Only for self-signed lab certificates."
  type        = bool
  default     = false
}

###############################################################################
# The request (comes from the developer's YAML file)
###############################################################################

variable "vm_name" {
  description = "VM hostname. Only dev-* and test-* names are allowed; production VMs stay manual."
  type        = string

  validation {
    condition     = can(regex("^(dev|test)-[a-z0-9]([a-z0-9-]{0,56}[a-z0-9])?$", var.vm_name))
    error_message = "vm_name must start with dev- or test-, use only lowercase letters, digits and hyphens, not end with a hyphen, and be at most 63 characters."
  }
}

variable "cpu_cores" {
  description = "Number of vCPU cores."
  type        = number
  default     = 2

  validation {
    condition     = var.cpu_cores >= 1 && var.cpu_cores <= 16 && floor(var.cpu_cores) == var.cpu_cores
    error_message = "cpu_cores must be a whole number from 1 to 16."
  }
}

variable "memory_mb" {
  description = "RAM in MiB."
  type        = number
  default     = 4096

  validation {
    condition     = var.memory_mb >= 512 && var.memory_mb <= 65536 && floor(var.memory_mb) == var.memory_mb
    error_message = "memory_mb must be a whole number from 512 to 65536."
  }
}

variable "disk_gb" {
  description = "Size of the boot disk in GiB. Must be at least the size of the template disk (Proxmox can grow a disk, not shrink it)."
  type        = number
  default     = 40

  validation {
    condition     = var.disk_gb >= 8 && var.disk_gb <= 500 && floor(var.disk_gb) == var.disk_gb
    error_message = "disk_gb must be a whole number from 8 to 500."
  }
}

variable "requester" {
  description = "Email of the person who asked for the VM. Stored in NetBox."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.requester))
    error_message = "requester must be an email address."
  }
}

variable "purpose" {
  description = "Short reason for the VM, for example \"Kafka upgrade test\"."
  type        = string

  validation {
    condition     = length(trimspace(var.purpose)) > 0 && length(var.purpose) <= 200
    error_message = "purpose must be between 1 and 200 characters."
  }
}

variable "ticket" {
  description = "Support ticket reference, for example SUPPORT-1234."
  type        = string

  validation {
    condition     = can(regex("^[A-Z][A-Z0-9]*-[0-9]+$", var.ticket))
    error_message = "ticket must look like SUPPORT-1234."
  }
}

variable "created_at" {
  description = "Request date (YYYY-MM-DD). Set once in the request YAML so plans stay stable; expires_at is created_at + ttl_days."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{4}-[0-9]{2}-[0-9]{2}$", var.created_at)) && can(formatdate("YYYY", "${var.created_at}T00:00:00Z"))
    error_message = "created_at must be a real date in YYYY-MM-DD format."
  }
}

variable "ttl_days" {
  description = "How many days the VM may live. Extend it with a one-line PR."
  type        = number
  default     = 30

  validation {
    condition     = var.ttl_days >= 1 && var.ttl_days <= 90 && floor(var.ttl_days) == var.ttl_days
    error_message = "ttl_days must be a whole number from 1 to 90."
  }
}

###############################################################################
# Network
###############################################################################

variable "netbox_prefix" {
  description = "The NetBox prefix to allocate the VM's IP from, for example 10.99.99.0/24. It must already exist in NetBox."
  type        = string

  validation {
    condition     = can(cidrhost(var.netbox_prefix, 0)) && can(regex("^[0-9.]+/[0-9]+$", var.netbox_prefix))
    error_message = "netbox_prefix must be an IPv4 CIDR such as 10.99.99.0/24."
  }
}

variable "gateway" {
  description = "IPv4 gateway for the VM. Leave null to use the first host of netbox_prefix (for example 10.99.99.1)."
  type        = string
  default     = null

  validation {
    condition     = var.gateway == null || can(regex("^([0-9]{1,3}\\.){3}[0-9]{1,3}$", var.gateway)) && can(cidrhost("${coalesce(var.gateway, "0.0.0.0")}/32", 0))
    error_message = "gateway must be null or a plain IPv4 address such as 10.99.99.1."
  }

  validation {
    condition     = var.gateway == null || try(cidrhost("${var.gateway}/${split("/", var.netbox_prefix)[1]}", 0) == cidrhost(var.netbox_prefix, 0), false)
    error_message = "gateway must be inside netbox_prefix."
  }
}

variable "vlan_id" {
  description = "802.1Q VLAN tag for the VM's NIC. Null means untagged."
  type        = number
  default     = null

  validation {
    condition     = var.vlan_id == null || (try(var.vlan_id >= 1 && var.vlan_id <= 4094 && floor(var.vlan_id) == var.vlan_id, false))
    error_message = "vlan_id must be null or a whole number from 1 to 4094."
  }
}

variable "dns_servers" {
  description = "DNS servers written into the VM by cloud-init."
  type        = list(string)
  default     = ["8.8.8.8"]

  validation {
    condition     = length(var.dns_servers) > 0 && alltrue([for s in var.dns_servers : can(regex("^([0-9]{1,3}\\.){3}[0-9]{1,3}$", s))])
    error_message = "dns_servers must contain at least one IPv4 address."
  }
}

variable "dns_domain" {
  description = "Search domain for the VM, for example test.wacren.net. Optional."
  type        = string
  default     = null
}

###############################################################################
# Proxmox placement
###############################################################################

variable "proxmox_node" {
  description = "Proxmox node that holds the template and will run the new VM."
  type        = string
}

variable "template_vm_id" {
  description = "VM ID of the cloud-init template to clone (tpl-ubuntu-2404)."
  type        = number

  validation {
    condition     = var.template_vm_id >= 100 && floor(var.template_vm_id) == var.template_vm_id
    error_message = "template_vm_id must be a Proxmox VM ID (100 or more)."
  }
}

variable "full_clone" {
  description = "false = linked clone (seconds, shares the template disk). true = full independent copy."
  type        = bool
  default     = false
}

variable "datastore_id" {
  description = "Storage for the VM disk. For a linked clone this must be the template's storage."
  type        = string
  default     = "local-lvm"
}

variable "cloudinit_datastore_id" {
  description = "Storage for the small cloud-init drive. Null means use datastore_id."
  type        = string
  default     = null
}

variable "disk_interface" {
  description = "Disk interface of the template's boot disk (scsi0 for a standard Ubuntu cloud-image template)."
  type        = string
  default     = "scsi0"

  validation {
    condition     = can(regex("^(scsi|virtio|sata|ide)[0-9]+$", var.disk_interface))
    error_message = "disk_interface must look like scsi0, virtio0, sata0 or ide0."
  }
}

variable "network_bridge" {
  description = "Proxmox bridge for the VM NIC."
  type        = string
  default     = "vmbr0"
}

variable "cpu_type" {
  description = "QEMU CPU type. x86-64-v2-AES is safe for live migration across mixed hosts; use host for best speed on one node."
  type        = string
  default     = "x86-64-v2-AES"
}

variable "proxmox_pool" {
  description = "Proxmox resource pool to put the VM in (the test pool the API token is scoped to). Null for none."
  type        = string
  default     = null
}

variable "qemu_agent_enabled" {
  description = "Enable the QEMU guest agent. Only set true if the template has qemu-guest-agent installed, or apply will wait for it until it times out."
  type        = bool
  default     = false
}

###############################################################################
# cloud-init user
###############################################################################

variable "ci_user" {
  description = "Login user created by cloud-init."
  type        = string
  default     = "ubuntu"
}

variable "ssh_public_keys" {
  description = "SSH public keys allowed to log in as ci_user. Use the dedicated ops key, not a personal one."
  type        = list(string)

  validation {
    condition = length(var.ssh_public_keys) > 0 && alltrue([
      for k in var.ssh_public_keys : can(regex("^(ssh-(ed25519|rsa)|ecdsa-sha2-nistp(256|384|521)|sk-(ssh-ed25519|ecdsa-sha2-nistp256)@openssh\\.com) [A-Za-z0-9+/=]+", trimspace(k)))
    ])
    error_message = "ssh_public_keys must contain at least one OpenSSH public key (ssh-ed25519, ssh-rsa or ecdsa-...)."
  }
}

###############################################################################
# NetBox records
###############################################################################

variable "netbox_cluster_name" {
  description = "Name of the NetBox cluster that represents the Proxmox cluster. NetBox needs a VM to belong to a cluster or site."
  type        = string
}

variable "netbox_interface_name" {
  description = "Interface name recorded in NetBox. ens18 is what Ubuntu calls the first virtio NIC on Proxmox."
  type        = string
  default     = "ens18"
}

variable "netbox_set_custom_fields" {
  description = "Write requester, purpose, ticket, created_at, expires_at and managed_by as NetBox custom fields. The fields must exist in NetBox first; set false until they do."
  type        = bool
  default     = true
}
