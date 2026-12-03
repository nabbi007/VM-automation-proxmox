# One command for every check in this repository:
#
#   make check
#
# No servers and no credentials are needed: Terraform uses mock providers and
# the script and portal tests use fakes. Go (for the VM portal), actionlint,
# shellcheck, ruff, mypy, coverage and gitleaks are optional: if one is not
# installed, its step prints how to install it and is skipped.
#
# The secret scan alone (gitleaks, on the working tree and the git history):
#
#   make secrets
#
# The VM portal (Go, cmd/portal), on http://127.0.0.1:8080/ (needs NETBOX_URL
# and NETBOX_TOKEN):
#
#   make portal
#   make portal PORTAL_ARGS="--port 9000"

SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c

PYTHON ?= python3
TF := terraform -chdir=terraform
INSTALL_ACTIONLINT := https://github.com/rhysd/actionlint/blob/main/docs/install.md
INSTALL_DEV := pip install -r scripts/requirements-dev.txt
INSTALL_GO := https://go.dev/doc/install
HAVE_GO := command -v go >/dev/null 2>&1
# The portal is Go only, no C code: with CGO_ENABLED=0 it builds without a C
# compiler, and the program needs no system libraries.
GO := CGO_ENABLED=0 go
GO_DIRS := cmd internal
PORTAL_ARGS ?=

# Steps run one after the other: terraform init must finish before validate and test.
.NOTPARALLEL:

.PHONY: check tf-fmt tf-init tf-validate tf-test tf-test-request py-test e2e go-vet go-fmt go-test actionlint shellcheck ruff mypy coverage secrets portal

check: tf-fmt tf-init tf-validate tf-test tf-test-request py-test e2e go-vet go-fmt go-test actionlint shellcheck ruff mypy coverage secrets
	@echo
	@$(HAVE_GO) || echo "make check: go vet, gofmt and the portal tests were SKIPPED (Go is not installed)."
	@command -v actionlint >/dev/null 2>&1 || echo "make check: actionlint was SKIPPED (not installed)."
	@command -v shellcheck >/dev/null 2>&1 || echo "make check: shellcheck was SKIPPED (not installed)."
	@command -v ruff >/dev/null 2>&1 || echo "make check: ruff was SKIPPED (not installed)."
	@command -v mypy >/dev/null 2>&1 || echo "make check: mypy was SKIPPED (not installed)."
	@$(PYTHON) -m coverage --version >/dev/null 2>&1 || echo "make check: coverage was SKIPPED (not installed)."
	@command -v gitleaks >/dev/null 2>&1 || echo "make check: the secret scan was SKIPPED (gitleaks is not installed)."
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

# The VM portal is Go: cmd/portal and internal/. Its three checks are
# skipped, with where to get Go, if Go is not installed. The Go version is
# pinned in go.mod; an older Go downloads that version by itself.

# Likely mistakes in the Go code, the tests included.
go-vet:
	@if $(HAVE_GO); then \
		echo "==> go vet ./..."; \
		$(GO) vet ./...; \
	else \
		echo "==> go vet: SKIPPED, Go is not installed."; \
		echo "    Install it: $(INSTALL_GO)"; \
	fi

# Formatting of the Go code. gofmt -l lists the files that are not formatted;
# any such file fails the step. To fix: "gofmt -w cmd internal".
go-fmt:
	@if $(HAVE_GO); then \
		echo "==> gofmt -l $(GO_DIRS)"; \
		unformatted="$$(gofmt -l $(GO_DIRS))"; \
		if [ -n "$$unformatted" ]; then \
			echo "Not formatted. Run 'gofmt -w $(GO_DIRS)' and commit the result:"; \
			echo "$$unformatted"; \
			exit 1; \
		fi; \
	else \
		echo "==> gofmt: SKIPPED, Go is not installed."; \
		echo "    Install it: $(INSTALL_GO)"; \
	fi

# The VM portal's tests, with the fake NetBox and fake GitHub of
# internal/testfakes (net/http/httptest servers on 127.0.0.1).
go-test:
	@if $(HAVE_GO); then \
		echo "==> go test ./... (the VM portal)"; \
		$(GO) test ./...; \
	else \
		echo "==> go test: SKIPPED, Go is not installed."; \
		echo "    Install it: $(INSTALL_GO)"; \
	fi

# Start the VM portal (docs/RUNBOOK.md, section 14). It reads NETBOX_URL,
# NETBOX_TOKEN and, for "Request delete", GITHUB_TOKEN and GITHUB_REPOSITORY.
# Listens on 127.0.0.1:8080; Ctrl+C stops it. Not part of "make check".
portal:
	$(GO) run ./cmd/portal $(PORTAL_ARGS)

# Lint and formatting of all Python in scripts/, the tests included. The
# settings are in pyproject.toml, the version in scripts/requirements-dev.txt.
# To fix: "ruff check --fix scripts" and "ruff format scripts".
ruff:
	@if command -v ruff >/dev/null 2>&1; then \
		echo "==> ruff check and ruff format --check on scripts/"; \
		ruff check scripts; \
		ruff format --check --diff scripts; \
	else \
		echo "==> ruff: SKIPPED, ruff is not installed."; \
		echo "    Install it: '$(INSTALL_DEV)'"; \
	fi

# Type check of all Python in scripts/, the tests included. The files and
# settings are in pyproject.toml.
mypy:
	@if command -v mypy >/dev/null 2>&1; then \
		echo "==> mypy on scripts/"; \
		mypy; \
	else \
		echo "==> mypy: SKIPPED, mypy is not installed."; \
		echo "    Install it: '$(INSTALL_DEV)'"; \
	fi

# Test coverage of the scripts: how much of scripts/*.py the tests run. All
# script tests run under coverage.py, the end-to-end test included, so
# terraform/ must be initialised. Then a report per file with the lines that
# no test ran, and an HTML report in htmlcov/. Fails if the total is below
# fail_under in pyproject.toml. The HTML report is written first, so it is
# there to look at when the total is too low. The Go portal is not counted
# here: "go test -cover ./..." shows its coverage.
coverage: tf-init
	@if $(PYTHON) -m coverage --version >/dev/null 2>&1; then \
		echo "==> Test coverage of scripts/ (all script tests under coverage.py)"; \
		mkdir -p .make; \
		$(PYTHON) -m coverage erase; \
		VM_E2E=require $(PYTHON) -m coverage run -m unittest discover -s scripts/tests; \
		$(PYTHON) -m coverage combine -q; \
		$(PYTHON) -m coverage html -q --fail-under=0; \
		echo "HTML report: htmlcov/index.html"; \
		$(PYTHON) -m coverage report; \
	else \
		echo "==> coverage: SKIPPED, coverage.py is not installed for $(PYTHON)."; \
		echo "    Install it: '$(INSTALL_DEV)' (coverage needs Python 3.11 or newer)"; \
	fi

# Secret scan with gitleaks and the rules of .gitleaks.toml: the working tree
# (tracked files, and new files that git does not ignore) and the full git
# history. Found secrets are not printed. The script prints how to install
# gitleaks, and skips, if it is not installed. What to do with a finding:
# docs/RUNBOOK.md, section 15.
secrets:
	@echo "==> gitleaks on the working tree and the full git history"
	@$(PYTHON) scripts/secret_scan.py
