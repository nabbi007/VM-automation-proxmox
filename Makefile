# One command for every check in this repository:
#
#   make check
#
# No servers and no credentials are needed: Terraform uses mock providers and
# the script tests use fakes. actionlint and shellcheck are optional: if one is
# not installed, its step prints how to install it and is skipped.

SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c

PYTHON ?= python3
TF := terraform -chdir=terraform
INSTALL_ACTIONLINT := https://github.com/rhysd/actionlint/blob/main/docs/install.md

# Steps run one after the other: terraform init must finish before validate and test.
.NOTPARALLEL:

.PHONY: check tf-fmt tf-init tf-validate tf-test tf-test-request py-test e2e actionlint shellcheck

check: tf-fmt tf-init tf-validate tf-test tf-test-request py-test e2e actionlint shellcheck
	@echo
	@command -v actionlint >/dev/null 2>&1 || echo "make check: actionlint was SKIPPED (not installed)."
	@command -v shellcheck >/dev/null 2>&1 || echo "make check: shellcheck was SKIPPED (not installed)."
	@echo "make check: every check that ran passed."

tf-fmt:
	@echo "==> terraform fmt -check"
	$(TF) fmt -check -recursive -diff

# -backend=false: no state store and no backend credentials are used.
# -lockfile=readonly: a check must not change .terraform.lock.hcl.
tf-init:
	@echo "==> terraform init -backend=false"
	$(TF) init -input=false -backend=false -lockfile=readonly

tf-validate: tf-init
	@echo "==> terraform validate"
	$(TF) validate

tf-test: tf-init
	@echo "==> terraform test"
	$(TF) test

# The example request, turned into tfvars by vm_request.py, must pass every
# Terraform validation too. Fixed date, so the example stays valid.
# .make/ is git-ignored.
tf-test-request: tf-init
	@echo "==> terraform test (tfvars generated from the example request)"
	@mkdir -p .make
	$(PYTHON) scripts/vm_request.py check scripts/examples/vm-request.example.json --today 2026-11-30 -o .make/request.tfvars
	$(TF) test -test-directory=tests/request -var-file=../.make/request.tfvars

# The end-to-end test is left out here (VM_E2E=skip): the e2e step runs it.
py-test:
	@echo "==> Python script tests"
	VM_E2E=skip $(PYTHON) -m unittest discover -s scripts/tests

# One VM from request to expiry, with the fakes in scripts/tests/fakes.py and
# Terraform's mock providers. VM_E2E=require: it fails instead of skipping if
# terraform/ is not initialised.
e2e: tf-init
	@echo "==> End-to-end test: one VM from request to expiry"
	VM_E2E=require $(PYTHON) -m unittest scripts/tests/test_end_to_end.py -v

# The shell code in the workflows is checked by the shellcheck step below, so
# actionlint's own shellcheck and pyflakes calls are turned off here.
actionlint:
	@if command -v actionlint >/dev/null 2>&1; then \
		echo "==> actionlint .github/workflows"; \
		actionlint -shellcheck= -pyflakes= .github/workflows/*.yml; \
	else \
		echo "==> actionlint: SKIPPED, actionlint is not installed."; \
		echo "    Install it: 'brew install actionlint', or 'go install github.com/rhysd/actionlint/cmd/actionlint@latest',"; \
		echo "    or download a release: $(INSTALL_ACTIONLINT)"; \
	fi

# The script prints how to install shellcheck, and skips, if it is not installed.
shellcheck:
	@echo "==> shellcheck on the shell code in .github/workflows"
	@$(PYTHON) scripts/workflow_shellcheck.py .github/workflows
