package netbox_test

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/nabbi007/VM-automation-proxmox/internal/netbox"
	"github.com/nabbi007/VM-automation-proxmox/internal/testfakes"
)

func fake(t *testing.T, vms int) *testfakes.NetBox {
	nb := testfakes.NewNetBox(t)
	for id := 1; id <= vms; id++ {
		nb.VMs = append(nb.VMs, testfakes.VM(id, fmt.Sprintf("dev-%d", id), "2026-12-30"))
	}
	return nb
}

func ids(vms []netbox.VM) []int {
	found := []int{}
	for _, vm := range vms {
		id, _ := vm.ID()
		found = append(found, id)
	}
	return found
}

func failure(t *testing.T, err error) *netbox.Error {
	t.Helper()
	var failed *netbox.Error
	if !errors.As(err, &failed) {
		t.Fatalf("got %v, want a *netbox.Error", err)
	}
	return failed
}

func TestManagedVMsAsksForTerraformVMsOnly(t *testing.T) {
	nb := fake(t, 3)
	testfakes.CF(nb.ByID(2))["managed_by"] = nil
	vms, err := netbox.New(nb.URL+"/", testfakes.NBToken, 0).ManagedVMs(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if got := ids(vms); fmt.Sprint(got) != "[1 3]" {
		t.Fatalf("got %v", got)
	}
	if len(nb.Requests) != 1 {
		t.Fatalf("%d requests", len(nb.Requests))
	}
	request := nb.Requests[0]
	if request.Method != http.MethodGet || request.Path != netbox.VMPath+"?cf_managed_by=terraform&limit=100" {
		t.Fatalf("got %s %s", request.Method, request.Path)
	}
	if request.Auth != "Token "+testfakes.NBToken {
		t.Fatalf("got %q", request.Auth)
	}
	// Numbers stay as NetBox wrote them.
	if vms[0]["memory"].(fmt.Stringer).String() != "4096" || vms[0].CustomFields()["purpose"] != "Kafka upgrade test" {
		t.Fatalf("got %v", vms[0])
	}
}

func TestManagedVMsNeverReturnsAVMThatIsNotManagedByTerraform(t *testing.T) {
	// A NetBox that ignores the filter (a custom field that was renamed, a proxy that drops the query).
	nb := fake(t, 4)
	nb.NoFilter = true
	testfakes.CF(nb.ByID(2))["managed_by"] = nil
	testfakes.CF(nb.ByID(3))["managed_by"] = "ansible"
	delete(nb.ByID(4), "custom_fields")
	vms, err := netbox.New(nb.URL, testfakes.NBToken, 0).ManagedVMs(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if got := ids(vms); fmt.Sprint(got) != "[1]" {
		t.Fatalf("got %v", got)
	}
}

func TestManagedVMsReadsEveryPage(t *testing.T) {
	nb := fake(t, 7)
	nb.PageSize = 3
	vms, err := netbox.New(nb.URL, testfakes.NBToken, 0).ManagedVMs(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if got := ids(vms); fmt.Sprint(got) != "[1 2 3 4 5 6 7]" {
		t.Fatalf("got %v", got)
	}
	if len(nb.Requests) != 3 {
		t.Fatalf("%d requests, want 3", len(nb.Requests))
	}
	for _, request := range nb.Requests {
		if !strings.Contains(request.Path, "cf_managed_by=terraform") {
			t.Fatalf("page without the filter: %s", request.Path)
		}
	}
}

func TestTheTokenIsOnlySentToTheNetBoxThatWasSet(t *testing.T) {
	// A "next" that points to another host: a NetBox behind a proxy, or one that was taken over.
	var elsewhere []string
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		elsewhere = append(elsewhere, r.Header.Get("Authorization"))
		http.Error(w, "not NetBox", http.StatusTeapot)
	}))
	defer other.Close()
	nb := fake(t, 5)
	nb.PageSize = 2
	nb.NextBase = other.URL
	vms, err := netbox.New(nb.URL, testfakes.NBToken, 0).ManagedVMs(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if got := ids(vms); fmt.Sprint(got) != "[1 2 3 4 5]" {
		t.Fatalf("got %v", got)
	}
	if len(elsewhere) != 0 {
		t.Fatalf("the other host got %d requests: %q", len(elsewhere), elsewhere)
	}
}

func TestPagesThatDoNotEndAreAnError(t *testing.T) {
	loop := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintf(w, `{"results": [], "next": "http://%s%s"}`, r.Host, r.URL.RequestURI())
	}))
	defer loop.Close()
	_, err := netbox.New(loop.URL, testfakes.NBToken, 0).ManagedVMs(context.Background())
	if failed := failure(t, err); !strings.Contains(failed.Detail, "do not end") {
		t.Fatalf("got %v", err)
	}
}

func TestV2TokensUseBearer(t *testing.T) {
	nb := fake(t, 1)
	if _, err := netbox.New(nb.URL, "nbt_abc.def", 0).ManagedVMs(context.Background()); err != nil {
		t.Fatal(err)
	}
	if nb.Requests[0].Auth != "Bearer nbt_abc.def" {
		t.Fatalf("got %q", nb.Requests[0].Auth)
	}
}

func TestHTTPErrorKeepsTheStatusAndTheStartOfTheAnswer(t *testing.T) {
	nb := fake(t, 1)
	nb.FailWith = 403
	nb.FailBody = "no " + strings.Repeat("x", 2000)
	_, err := netbox.New(nb.URL, testfakes.NBToken, 0).ManagedVMs(context.Background())
	failed := failure(t, err)
	if failed.Status != 403 || len(failed.Detail) != 500 {
		t.Fatalf("status %d, %d bytes of detail", failed.Status, len(failed.Detail))
	}
	want := "GET " + nb.URL + netbox.VMPath + "?cf_managed_by=terraform&limit=100 -> HTTP 403: no xxx"
	if !strings.HasPrefix(err.Error(), want) {
		t.Fatalf("got %.200s", err.Error())
	}
	if strings.Contains(err.Error(), testfakes.NBToken) {
		t.Fatal("the token is in the error")
	}
}

func TestNetBoxDown(t *testing.T) {
	address := testfakes.ClosedPortURL(t)
	_, err := netbox.New(address, testfakes.NBToken, 0).ManagedVMs(context.Background())
	failed := failure(t, err)
	if failed.Status != 0 || failed.Detail != "connection refused" {
		t.Fatalf("got %#v", failed)
	}
}

func TestTimeout(t *testing.T) {
	nb := fake(t, 1)
	nb.Delay = 2 * time.Second
	started := time.Now()
	_, err := netbox.New(nb.URL, testfakes.NBToken, 50*time.Millisecond).ManagedVMs(context.Background())
	if failed := failure(t, err); failed.Detail != "timed out" {
		t.Fatalf("got %#v", failed)
	}
	if took := time.Since(started); took > time.Second {
		t.Fatalf("gave up after %s", took)
	}
	if netbox.DefaultTimeout <= 0 || netbox.DefaultTimeout > time.Minute {
		t.Fatalf("default timeout %s", netbox.DefaultTimeout)
	}
}

func TestARequestThatIsCancelledStops(t *testing.T) {
	nb := fake(t, 1)
	nb.Delay = 2 * time.Second
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	if _, err := netbox.New(nb.URL, testfakes.NBToken, 0).ManagedVMs(ctx); err == nil {
		t.Fatal("no error")
	}
}

func TestAnswersThatAreNotNetBox(t *testing.T) {
	for _, body := range []string{"<html>login</html>", `{"results": "many"}`, `{"results": [], "next": "://"}`, `{"results": [], "next": "http://x/y"}`} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			fmt.Fprint(w, body)
		}))
		_, err := netbox.New(server.URL, testfakes.NBToken, 0).ManagedVMs(context.Background())
		server.Close()
		if failed := failure(t, err); failed.Status != 0 {
			t.Fatalf("%s: got %#v", body, failed)
		}
	}
	// An address that is not one.
	for _, address := range []string{"netbox.example.test", "http://bad host"} {
		_, err := netbox.New(address, testfakes.NBToken, 0).ManagedVMs(context.Background())
		failure(t, err)
	}
}
