SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c

PYTHON ?= python3
TF := terraform -chdir=terraform
INSTALL_ACTIONLINT := https://github.com/rhysd/actionlint/blob/main/docs/install.md
INSTALL_DEV := pip install -r scripts/requirements-dev.txt
INSTALL_GO := https://go.dev/doc/install
HAVE_GO := command -v go >/dev/null 2>&1
GO := CGO_ENABLED=0 go
GO_DIRS := cmd internal
PORTAL_ARGS ?=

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

tf-init:
	@echo "==> terraform init -backend=false"
	$(TF) init -input=false -backend=false -lockfile=readonly

tf-validate: tf-init
	@echo "==> terraform validate"
	$(TF) validate

tf-test: tf-init
	@echo "==> terraform test"
	$(TF) test

tf-test-request: tf-init
	@echo "==> terraform test (tfvars generated from the example request)"
	@mkdir -p .make
	$(PYTHON) scripts/vm_request.py check scripts/examples/vm-request.example.json --today 2026-11-30 -o .make/request.tfvars
	$(TF) test -test-directory=tests/request -var-file=../.make/request.tfvars

py-test:
	@echo "==> Python script tests"
	VM_E2E=skip $(PYTHON) -m unittest discover -s scripts/tests

e2e: tf-init
	@echo "==> End-to-end test: one VM from request to expiry"
	VM_E2E=require $(PYTHON) -m unittest scripts/tests/test_end_to_end.py -v

actionlint:
	@if command -v actionlint >/dev/null 2>&1; then \
		echo "==> actionlint .github/workflows"; \
		actionlint -shellcheck= -pyflakes= .github/workflows/*.yml; \
	else \
		echo "==> actionlint: SKIPPED, actionlint is not installed."; \
		echo "    Install it: 'brew install actionlint', or 'go install github.com/rhysd/actionlint/cmd/actionlint@latest',"; \
		echo "    or download a release: $(INSTALL_ACTIONLINT)"; \
	fi

shellcheck:
	@echo "==> shellcheck on the shell code in .github/workflows"
	@$(PYTHON) scripts/workflow_shellcheck.py .github/workflows

go-vet:
	@if $(HAVE_GO); then \
		echo "==> go vet ./..."; \
		$(GO) vet ./...; \
	else \
		echo "==> go vet: SKIPPED, Go is not installed."; \
		echo "    Install it: $(INSTALL_GO)"; \
	fi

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

go-test:
	@if $(HAVE_GO); then \
		echo "==> go test ./... (the VM portal)"; \
		$(GO) test ./...; \
	else \
		echo "==> go test: SKIPPED, Go is not installed."; \
		echo "    Install it: $(INSTALL_GO)"; \
	fi

portal:
	$(GO) run ./cmd/portal $(PORTAL_ARGS)

ruff:
	@if command -v ruff >/dev/null 2>&1; then \
		echo "==> ruff check and ruff format --check on scripts/"; \
		ruff check scripts; \
		ruff format --check --diff scripts; \
	else \
		echo "==> ruff: SKIPPED, ruff is not installed."; \
		echo "    Install it: '$(INSTALL_DEV)'"; \
	fi

mypy:
	@if command -v mypy >/dev/null 2>&1; then \
		echo "==> mypy on scripts/"; \
		mypy; \
	else \
		echo "==> mypy: SKIPPED, mypy is not installed."; \
		echo "    Install it: '$(INSTALL_DEV)'"; \
	fi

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

secrets:
	@echo "==> gitleaks on the working tree and the full git history"
	@$(PYTHON) scripts/secret_scan.py
