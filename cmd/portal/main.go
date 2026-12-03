// Command portal is the VM portal: every Terraform-managed VM in NetBox, in
// one table (see internal/portal).
//
// Configuration comes from the environment. The values are never shown or
// logged:
//
//	NETBOX_URL         e.g. https://netbox.example.org
//	NETBOX_TOKEN       NetBox API token; read-only is enough
//	GITHUB_TOKEN       optional: token with issues: write on the repository,
//	                   for "Request delete". Without it the button is off.
//	GITHUB_REPOSITORY  owner/repo of this repository, for the issue links and
//	                   "Request delete"
//	GITHUB_SERVER_URL  default https://github.com
//	GITHUB_API_URL     default https://api.github.com
//
//	go run ./cmd/portal [--host 127.0.0.1] [--port 8080] [--config FILE]
//
// It listens on 127.0.0.1 by default, so only this machine can open it. It
// has no login: do not make it reachable from other machines without one in
// front.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/nabbi007/VM-automation-proxmox/internal/portal"
)

const (
	defaultHost = "127.0.0.1"
	defaultPort = 8080

	exitOK    = 0
	exitError = 1
	exitUsage = 2
)

const usage = `usage: portal [--host HOST] [--port PORT] [--config FILE]

The VM portal: every Terraform-managed VM in NetBox, in one table.

options:
  -h, --help     show this help and exit
  --host HOST    address to listen on (default 127.0.0.1: this machine only)
  --port PORT    port to listen on (default 8080)
  --config FILE  site settings with the VLANs (default scripts/vm_request_config.json)

environment:
  NETBOX_URL, NETBOX_TOKEN         needed: where the VMs are read
  GITHUB_REPOSITORY, GITHUB_TOKEN  for the issue links and "Request delete"
`

// serveFunc listens on the address and serves the portal until it is stopped.
type serveFunc func(address string, handler http.Handler) error

func main() {
	os.Exit(run(os.Args[1:], os.Getenv, os.Stdout, os.Stderr, serve))
}

func run(args []string, getenv func(string) string, stdout, stderr io.Writer, serve serveFunc) int {
	flags := flag.NewFlagSet("portal", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	host := flags.String("host", defaultHost, "")
	port := flags.Int("port", defaultPort, "")
	config := flags.String("config", portal.DefaultConfig, "")
	if err := flags.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			fmt.Fprint(stdout, usage)
			return exitOK
		}
		fmt.Fprintf(stderr, "%serror: %v\n", usage, err)
		return exitUsage
	}
	if flags.NArg() > 0 {
		fmt.Fprintf(stderr, "%serror: unexpected argument %q\n", usage, flags.Arg(0))
		return exitUsage
	}
	if *port < 1 || *port > 65535 {
		fmt.Fprintf(stderr, "%serror: --port must be between 1 and 65535\n", usage)
		return exitUsage
	}
	if strings.Contains(*host, ":") {
		// The portal answers only to the names it knows, and those are IPv4
		// addresses and host names.
		fmt.Fprintln(stderr, "error: --host must be an IPv4 address or a host name, for example 127.0.0.1")
		return exitError
	}
	settings := portal.SettingsFromEnv(getenv)
	if !settings.NetBoxReady() {
		fmt.Fprintln(stderr, "error: NETBOX_URL and NETBOX_TOKEN must be set")
		return exitError
	}
	vlans, err := portal.LoadVLANs(*config)
	if err != nil {
		fmt.Fprintf(stderr, "error: %v\n", err)
		return exitError
	}
	server, err := portal.New(portal.Options{Settings: settings, VLANs: vlans, Hosts: []string{*host}})
	if err != nil {
		fmt.Fprintf(stderr, "error: %v\n", err)
		return exitError
	}
	if !settings.GitHubReady() {
		fmt.Fprintln(stdout, "note: GITHUB_TOKEN and GITHUB_REPOSITORY are not both set, so 'Request delete' is off.")
	}
	if *host != "127.0.0.1" && *host != "localhost" {
		fmt.Fprintf(stderr, "warning: listening on %s, not only on this machine. The portal has no login: "+
			"anyone who can reach it sees every VM and can open delete requests.\n", *host)
	}
	fmt.Fprintf(stdout, "VM portal: http://%s:%d/  (Ctrl+C to stop)\n", *host, *port)
	if err := serve(net.JoinHostPort(*host, strconv.Itoa(*port)), server.Handler()); err != nil {
		fmt.Fprintf(stderr, "error: %v\n", err)
		return exitError
	}
	return exitOK
}

// serve runs the portal until Ctrl+C. Requests are not logged: an address
// can hold an owner's name.
func serve(address string, handler http.Handler) error {
	listener, err := net.Listen("tcp", address)
	if err != nil {
		return err
	}
	server := &http.Server{
		Handler:           handler,
		ReadHeaderTimeout: 10 * time.Second,
		ReadTimeout:       30 * time.Second,
		// Longer than the NetBox and GitHub timeouts of one page together.
		WriteTimeout:   3 * time.Minute,
		IdleTimeout:    2 * time.Minute,
		MaxHeaderBytes: 64 * 1024,
	}
	stop, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	failed := make(chan error, 1)
	go func() { failed <- server.Serve(listener) }()
	select {
	case err := <-failed:
		return err
	case <-stop.Done():
	}
	wait, done := context.WithTimeout(context.Background(), 5*time.Second)
	defer done()
	if err := server.Shutdown(wait); err != nil {
		return server.Close()
	}
	return nil
}
