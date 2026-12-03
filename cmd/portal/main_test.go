package main

// Tests for the command line of the VM portal. The portal is never really
// started here, except in TestStartsAsAProgram, which runs this test binary
// as the portal with --help and without settings. No real NetBox, GitHub or
// credentials are used.

import (
	"bytes"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/nabbi007/VM-automation-proxmox/internal/testfakes"
)

const runAsPortal = "VM_PORTAL_TEST_RUN_MAIN"

// repoRoot is the repository root: "make portal" starts the portal there,
// and the default --config is a path from there.
var repoRoot string

// TestMain lets the test binary be started as the portal itself.
func TestMain(m *testing.M) {
	if os.Getenv(runAsPortal) == "1" {
		main()
		return
	}
	here, err := os.Getwd()
	if err != nil {
		panic(err)
	}
	repoRoot = filepath.Dir(filepath.Dir(here))
	os.Exit(m.Run())
}

const netboxURL = "https://netbox.example.test"

type started struct {
	address string
	handler http.Handler
}

type result struct {
	code    int
	started []started
	out     string
	err     string
}

// runMain runs the portal from the repository root, as "make portal" does,
// with a fake environment. Pairs of name and value change the environment.
func runMain(t *testing.T, args []string, env ...string) result {
	t.Helper()
	t.Chdir(repoRoot)
	environ := map[string]string{
		"NETBOX_URL":        netboxURL,
		"NETBOX_TOKEN":      testfakes.NBToken,
		"GITHUB_TOKEN":      testfakes.GHToken,
		"GITHUB_REPOSITORY": testfakes.RepoName,
	}
	for i := 0; i+1 < len(env); i += 2 {
		environ[env[i]] = env[i+1]
	}
	var out, err bytes.Buffer
	var got result
	got.code = run(args, func(name string) string { return environ[name] }, &out, &err,
		func(address string, handler http.Handler) error {
			got.started = append(got.started, started{address, handler})
			return nil
		})
	got.out, got.err = out.String(), err.String()
	for _, secret := range []string{testfakes.NBToken, testfakes.GHToken, netboxURL, "netbox.example.test"} {
		if strings.Contains(got.out+got.err, secret) {
			t.Fatalf("the secret %q is shown in:\n%s%s", secret, got.out, got.err)
		}
	}
	return got
}

func contains(t *testing.T, text, want string) {
	t.Helper()
	if !strings.Contains(text, want) {
		t.Fatalf("%q is not in:\n%s", want, text)
	}
}

func TestListensOnThisMachineOnlyByDefault(t *testing.T) {
	got := runMain(t, nil)
	if got.code != exitOK || len(got.started) != 1 || got.started[0].address != "127.0.0.1:8080" {
		t.Fatalf("got %+v", got)
	}
	contains(t, got.out, "VM portal: http://127.0.0.1:8080/")
	if got.err != "" {
		t.Fatalf("stderr: %s", got.err)
	}
	// What was started is the portal, and it answers to this machine's name only.
	request := httptest.NewRequest(http.MethodGet, "/static/portal.css", nil)
	request.Host = "127.0.0.1:8080"
	response := httptest.NewRecorder()
	got.started[0].handler.ServeHTTP(response, request)
	if response.Code != 200 {
		t.Fatalf("status %d", response.Code)
	}
	request.Host = "evil.example"
	response = httptest.NewRecorder()
	got.started[0].handler.ServeHTTP(response, request)
	if response.Code != 400 {
		t.Fatalf("status %d", response.Code)
	}
}

func TestOtherAddressAndPortWarnAboutTheMissingLogin(t *testing.T) {
	got := runMain(t, []string{"--host", "0.0.0.0", "--port", "9000"})
	if got.code != exitOK || len(got.started) != 1 || got.started[0].address != "0.0.0.0:9000" {
		t.Fatalf("got %+v", got)
	}
	contains(t, got.err, "The portal has no login")
	// A name of this machine is no reason to warn.
	if got := runMain(t, []string{"--host=localhost"}); got.err != "" || got.started[0].address != "localhost:8080" {
		t.Fatalf("got %+v", got)
	}
}

func TestIPv6AddressIsRefusedWithAReason(t *testing.T) {
	for _, host := range []string{"::1", "::"} {
		got := runMain(t, []string{"--host", host})
		if got.code != exitError || len(got.started) != 0 {
			t.Fatalf("got %+v", got)
		}
		contains(t, got.err, "--host must be an IPv4 address or a host name")
	}
}

// The Python portal checked that FLASK_DEBUG could not turn Flask's debugger
// on. Here: nothing in the environment makes the portal serve debug pages.
func TestDebugSettingsInTheEnvironmentDoNotAddDebugPages(t *testing.T) {
	got := runMain(t, nil, "FLASK_DEBUG", "1", "DEBUG", "1", "GODEBUG", "http2debug=2")
	if len(got.started) != 1 {
		t.Fatalf("got %+v", got)
	}
	for _, path := range []string{"/debug/pprof/", "/debug/vars"} {
		request := httptest.NewRequest(http.MethodGet, path, nil)
		request.Host = "127.0.0.1:8080"
		response := httptest.NewRecorder()
		got.started[0].handler.ServeHTTP(response, request)
		if response.Code != 404 {
			t.Fatalf("%s: status %d", path, response.Code)
		}
	}
}

func TestNetBoxSettingsAreNeeded(t *testing.T) {
	for _, name := range []string{"NETBOX_URL", "NETBOX_TOKEN"} {
		got := runMain(t, nil, name, "")
		if got.code != exitError || len(got.started) != 0 {
			t.Fatalf("%s: got %+v", name, got)
		}
		contains(t, got.err, "NETBOX_URL and NETBOX_TOKEN must be set")
	}
}

func TestWithoutGitHubTokenItStartsAndSaysTheButtonIsOff(t *testing.T) {
	got := runMain(t, nil, "GITHUB_TOKEN", "")
	if got.code != exitOK || len(got.started) != 1 {
		t.Fatalf("got %+v", got)
	}
	contains(t, got.out, "'Request delete' is off")
}

func TestBadVLANConfigStopsIt(t *testing.T) {
	bad := filepath.Join(t.TempDir(), "vm_request_config.json")
	if err := os.WriteFile(bad, []byte(`{"vlans": {"99": {}}}`), 0o600); err != nil {
		t.Fatal(err)
	}
	for _, config := range []string{bad, filepath.Join(t.TempDir(), "missing.json")} {
		got := runMain(t, []string{"--config", config})
		if got.code != exitError || len(got.started) != 0 {
			t.Fatalf("got %+v", got)
		}
		contains(t, got.err, "error: config ")
	}
}

func TestAPortThatCannotBeOpenedIsAnError(t *testing.T) {
	t.Chdir(repoRoot)
	environ := map[string]string{"NETBOX_URL": netboxURL, "NETBOX_TOKEN": testfakes.NBToken}
	var out, err bytes.Buffer
	code := run(nil, func(name string) string { return environ[name] }, &out, &err,
		func(string, http.Handler) error {
			return errors.New("listen tcp 127.0.0.1:8080: bind: address already in use")
		})
	if code != exitError {
		t.Fatalf("exit code %d", code)
	}
	contains(t, err.String(), "error: listen tcp 127.0.0.1:8080: bind: address already in use")
}

func TestWrongOptions(t *testing.T) {
	for _, args := range [][]string{{"--nope"}, {"--port", "many"}, {"--port", "0"}, {"--port", "70000"}, {"extra"}} {
		got := runMain(t, args)
		if got.code != exitUsage || len(got.started) != 0 {
			t.Fatalf("%v: got %+v", args, got)
		}
		contains(t, got.err, "usage: portal ")
		contains(t, got.err, "error: ")
		if got.out != "" {
			t.Fatalf("%v: stdout: %s", args, got.out)
		}
	}
}

func TestHelp(t *testing.T) {
	for _, flag := range []string{"--help", "-h", "-help"} {
		// No settings are needed for the help.
		got := runMain(t, []string{flag}, "NETBOX_URL", "", "NETBOX_TOKEN", "")
		if got.code != exitOK || len(got.started) != 0 || got.err != "" {
			t.Fatalf("got %+v", got)
		}
		contains(t, got.out, "--host HOST")
		contains(t, got.out, "default 127.0.0.1")
	}
}

func TestStartsAsAProgram(t *testing.T) {
	// The way people start it: as a program of its own. No tokens are needed for --help.
	portal := func(args ...string) (int, string, string) {
		command := exec.Command(os.Args[0], args...)
		// GOCOVERDIR: under "go test -cover" the program writes its coverage there, not a warning.
		command.Env = []string{runAsPortal + "=1", "PATH=" + os.Getenv("PATH"), "GOCOVERDIR=" + t.TempDir()}
		var out, err bytes.Buffer
		command.Stdout, command.Stderr = &out, &err
		code := 0
		if failed := command.Run(); failed != nil {
			var exit *exec.ExitError
			if !errors.As(failed, &exit) {
				t.Fatal(failed)
			}
			code = exit.ExitCode()
		}
		return code, out.String(), err.String()
	}
	code, out, err := portal("--help")
	if code != exitOK || !strings.HasPrefix(out, "usage: portal ") || err != "" {
		t.Fatalf("exit %d\nstdout: %s\nstderr: %s", code, out, err)
	}
	code, out, err = portal()
	if code != exitError || out != "" || err != "error: NETBOX_URL and NETBOX_TOKEN must be set\n" {
		t.Fatalf("exit %d\nstdout: %s\nstderr: %s", code, out, err)
	}
}

// The real server, on a real port of this machine, with a fake NetBox:
// start it, read the table, and stop it with Ctrl+C.
func TestServesUntilCtrlC(t *testing.T) {
	t.Chdir(repoRoot)
	nb := testfakes.NewNetBox(t)
	nb.VMs = []map[string]any{testfakes.VM(7, "dev-kafka-test", "2026-11-28")}
	port := strings.TrimPrefix(testfakes.ClosedPortURL(t), "http://127.0.0.1:")
	environ := map[string]string{"NETBOX_URL": nb.URL, "NETBOX_TOKEN": testfakes.NBToken}
	var out, err bytes.Buffer
	exit := make(chan int, 1)
	go func() {
		exit <- run([]string{"--port", port}, func(name string) string { return environ[name] }, &out, &err, serve)
	}()

	address := "http://127.0.0.1:" + port + "/"
	var response *http.Response
	for try := 0; ; try++ {
		var failed error
		if response, failed = http.Get(address); failed == nil {
			break
		}
		select {
		case code := <-exit:
			t.Fatalf("the portal stopped with exit code %d: %s", code, err.String())
		case <-time.After(50 * time.Millisecond):
		}
		if try > 100 {
			t.Fatal(failed)
		}
	}
	body, _ := io.ReadAll(response.Body)
	response.Body.Close()
	if response.StatusCode != 200 {
		t.Fatalf("status %d", response.StatusCode)
	}
	contains(t, string(body), `<a href="/vm/7">dev-kafka-test</a>`)
	// The port is taken now: a second portal says so and stops.
	if failed := serve("127.0.0.1:"+port, http.NotFoundHandler()); failed == nil {
		t.Fatal("a second portal started on the same port")
	}

	if failed := syscall.Kill(os.Getpid(), syscall.SIGINT); failed != nil {
		t.Fatal(failed)
	}
	select {
	case code := <-exit:
		if code != exitOK {
			t.Fatalf("exit code %d: %s", code, err.String())
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the portal did not stop")
	}
	contains(t, out.String(), "VM portal: http://127.0.0.1:"+port+"/")
	for _, secret := range []string{testfakes.NBToken, nb.URL} {
		if strings.Contains(out.String()+err.String(), secret) {
			t.Fatalf("the secret %q was printed", secret)
		}
	}
}
