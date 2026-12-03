module github.com/nabbi007/VM-automation-proxmox

// The Go version of the VM portal (cmd/portal). CI installs exactly this
// version (go-version-file in .github/workflows/terraform.yml). Only the
// standard library is used, so there is no "require" and no go.sum.
go 1.26.8
