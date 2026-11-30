terraform {
  # 1.10+ is needed for S3 state locking with use_lockfile.
  # 1.9+ is needed for cross-variable validation rules.
  # mock_provider in the test files needs 1.7+.
  required_version = ">= 1.10.0"

  required_providers {
    proxmox = {
      source  = "bpg/proxmox"
      version = "~> 0.123"
    }
    netbox = {
      source  = "e-breuninger/netbox"
      version = "~> 6.0"
    }
  }

  # Shared state in an S3-compatible store (for example MinIO), with locking.
  #
  # The store's settings are not here. They are in backend.hcl (copy
  # backend.hcl.example; it is git-ignored), and every VM gets its own key:
  #
  #   terraform init -reconfigure \
  #     -backend-config=backend.hcl \
  #     -backend-config="key=$(python3 ../scripts/vm_request.py state-key --name dev-kafka-test)"
  #
  # CI checks and tests need no state: terraform init -backend=false.
  # See "Shared state" in README.md.
  backend "s3" {
    # Locking is set here, not in backend.hcl, so it cannot be left out.
    # Terraform writes <key>.tflock next to the state while it works, and a
    # second run on the same VM stops with a lock error. Needs Terraform 1.10+.
    use_lockfile = true
  }
}
