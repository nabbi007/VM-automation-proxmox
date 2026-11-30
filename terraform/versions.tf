terraform {
  # 1.9+ is needed for cross-variable validation rules.
  # mock_provider in the test files needs 1.7+.
  required_version = ">= 1.9.0"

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

  # State: one state file per VM (see README). Locally this falls back to a
  # local terraform.tfstate. In GitLab CI, use the GitLab-managed HTTP backend,
  # which gives locking. Uncomment and let CI pass the address with
  # -backend-config, for example:
  #
  #   terraform init \
  #     -backend-config="address=${CI_API_V4_URL}/projects/${CI_PROJECT_ID}/terraform/state/${VM_NAME}" \
  #     -backend-config="lock_address=${CI_API_V4_URL}/projects/${CI_PROJECT_ID}/terraform/state/${VM_NAME}/lock" \
  #     -backend-config="unlock_address=${CI_API_V4_URL}/projects/${CI_PROJECT_ID}/terraform/state/${VM_NAME}/lock" \
  #     -backend-config="username=gitlab-ci-token" \
  #     -backend-config="password=${CI_JOB_TOKEN}" \
  #     -backend-config="lock_method=POST" -backend-config="unlock_method=DELETE"
  #
  # backend "http" {}
}
