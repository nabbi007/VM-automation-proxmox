// Package testfakes has a fake NetBox and a fake GitHub for the Go tests.
//
// Both are net/http/httptest servers on 127.0.0.1 that keep their data in
// memory, like the fakes of the Python script tests (scripts/tests/fakes.py).
// No real NetBox, GitHub or credentials are used.
package testfakes

import (
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// The repository and the tokens of the fakes. The tokens are made up.
const (
	RepoName = "noc/vm-automation"
	GHToken  = "ghs_fakeTokenForTestsOnly"
	NBToken  = "0123456789abcdef0123456789abcdef01234567"
	Now      = "2026-12-01T06:00:00Z"
)

const vmPath = "/api/virtualization/virtual-machines/"

// Request is one request that a fake got.
type Request struct {
	Method string
	Path   string // NetBox: with the query. GitHub: without.
	Query  string
	Auth   string
	Body   map[string]any
}

// ClosedPortURL is an http URL nothing listens on: a server that is down.
func ClosedPortURL(t testing.TB) string {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	address := listener.Addr().String()
	if err := listener.Close(); err != nil {
		t.Fatal(err)
	}
	return "http://" + address
}

func send(w http.ResponseWriter, status int, payload any, headers map[string]string) {
	w.Header().Set("Content-Type", "application/json")
	for name, value := range headers {
		w.Header().Set(name, value)
	}
	w.WriteHeader(status)
	if payload != nil {
		_ = json.NewEncoder(w).Encode(payload)
	}
}

func readBody(r *http.Request) map[string]any {
	data, _ := io.ReadAll(r.Body)
	var body map[string]any
	_ = json.Unmarshal(data, &body)
	return body
}

func writes(requests []Request) []Request {
	found := []Request{}
	for _, request := range requests {
		if request.Method != http.MethodGet {
			found = append(found, request)
		}
	}
	return found
}

///////////////////////////////////////////////////////////////////////////////
// NetBox
///////////////////////////////////////////////////////////////////////////////

// VM is a VM as NetBox 4 returns it: 2 CPUs, 4 GiB RAM, 40 GiB disk (memory
// and disk are in MiB), IP 10.99.99.42/24, ticket GH-<id>, managed by
// Terraform. Tests change what they need.
func VM(id int, name, expiresAt string) map[string]any {
	return map[string]any{
		"id":          id,
		"name":        name,
		"status":      map[string]any{"value": "active"},
		"vcpus":       2.0,
		"memory":      4096,
		"disk":        40960,
		"primary_ip4": map[string]any{"id": 100 + id, "address": "10.99.99.42/24"},
		"custom_fields": map[string]any{
			"requester":  "alice@example.org",
			"managed_by": "terraform",
			"expires_at": expiresAt,
			"ticket":     fmt.Sprintf("GH-%d", id),
			"created_at": "2026-11-01",
			"purpose":    "Kafka upgrade test",
		},
	}
}

// CF returns the custom fields of a VM made by VM.
func CF(vm map[string]any) map[string]any {
	return vm["custom_fields"].(map[string]any)
}

// NetBox is a fake NetBox: the virtual machines, as a paginated GET with
// cf_* filters. Anything but GET is recorded and refused.
type NetBox struct {
	URL      string
	VMs      []map[string]any
	Requests []Request
	FailWith int    // answer every request with this status
	FailBody string // and with this text instead of {"detail": "fake failure"}
	PageSize int
	// NoFilter makes it answer with every VM, whatever was asked for.
	NoFilter bool
	// NextBase replaces the scheme and host in "next", like a NetBox behind
	// a proxy that does not know its own address.
	NextBase string
	Delay    time.Duration // wait this long before every answer

	mu sync.Mutex
}

// NewNetBox starts a fake NetBox. It stops when the test ends.
func NewNetBox(t testing.TB) *NetBox {
	fake := &NetBox{PageSize: 100}
	server := httptest.NewServer(http.HandlerFunc(fake.serve))
	t.Cleanup(server.Close)
	fake.URL = server.URL
	return fake
}

// ByID returns the VM with the ID.
func (f *NetBox) ByID(id int) map[string]any {
	for _, vm := range f.VMs {
		if vm["id"] == id {
			return vm
		}
	}
	panic(fmt.Sprintf("the fake NetBox has no VM %d", id))
}

// Writes returns the requests that were not a GET.
func (f *NetBox) Writes() []Request { return writes(f.Requests) }

func (f *NetBox) serve(w http.ResponseWriter, r *http.Request) {
	if f.Delay > 0 {
		select {
		case <-time.After(f.Delay):
		case <-r.Context().Done():
			return
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.Requests = append(f.Requests, Request{
		Method: r.Method, Path: r.URL.RequestURI(), Query: r.URL.RawQuery, Auth: r.Header.Get("Authorization"),
	})
	if r.Method != http.MethodGet {
		send(w, http.StatusMethodNotAllowed, map[string]any{"detail": "the fake NetBox is read-only"}, nil)
		return
	}
	if f.FailWith != 0 {
		if f.FailBody != "" {
			w.WriteHeader(f.FailWith)
			_, _ = io.WriteString(w, f.FailBody)
			return
		}
		send(w, f.FailWith, map[string]any{"detail": "fake failure"}, nil)
		return
	}
	if r.URL.Path != vmPath {
		send(w, http.StatusNotFound, map[string]any{"detail": "Not found."}, nil)
		return
	}
	query := r.URL.Query()
	found := []map[string]any{}
	for _, vm := range f.VMs {
		matches := true
		for key, values := range query {
			if !f.NoFilter && strings.HasPrefix(key, "cf_") && fmt.Sprint(CF(vm)[key[3:]]) != values[0] {
				matches = false
			}
		}
		if matches {
			found = append(found, vm)
		}
	}
	page := 1
	if n, err := strconv.Atoi(query.Get("page")); err == nil {
		page = n
	}
	var next any
	if page*f.PageSize < len(found) {
		query.Set("page", strconv.Itoa(page+1))
		base := "http://" + r.Host
		if f.NextBase != "" {
			base = f.NextBase
		}
		next = base + r.URL.Path + "?" + query.Encode()
	}
	first, last := min((page-1)*f.PageSize, len(found)), min(page*f.PageSize, len(found))
	send(w, http.StatusOK, map[string]any{
		"count": len(found), "next": next, "previous": nil, "results": found[first:last],
	}, nil)
}

///////////////////////////////////////////////////////////////////////////////
// GitHub
///////////////////////////////////////////////////////////////////////////////

// Issue is an issue in the fake GitHub.
type Issue struct {
	Number      int
	Title       string
	State       string
	Body        string
	Labels      []string
	HTMLURL     string // left out of the answer when empty
	PullRequest bool
}

func (i *Issue) public() map[string]any {
	labels := []map[string]any{}
	for _, name := range i.Labels {
		labels = append(labels, map[string]any{"name": name})
	}
	out := map[string]any{
		"number": i.Number, "title": i.Title, "state": i.State, "body": i.Body,
		"updated_at": Now, "labels": labels,
	}
	if i.Body == "" {
		out["body"] = nil
	}
	if i.HTMLURL != "" {
		out["html_url"] = i.HTMLURL
	}
	if i.PullRequest {
		out["pull_request"] = map[string]any{"url": "x"}
	}
	return out
}

// HasLabel says whether the issue has the label.
func (i *Issue) HasLabel(name string) bool {
	for _, label := range i.Labels {
		if label == name {
			return true
		}
	}
	return false
}

// GitHub is a fake GitHub with one repository, RepoName: list (by label and
// state, paginated) and open issues; get and create repository labels.
type GitHub struct {
	URL        string
	Issues     map[int]*Issue
	RepoLabels map[string]bool
	Requests   []Request
	// FailOn answers a request with Status if its method is Method and its
	// path holds Path.
	FailOn   *Failure
	PageSize int
	// NextBase replaces the scheme and host in the Link header.
	NextBase string
	Delay    time.Duration

	mu sync.Mutex
}

// Failure is when the fake GitHub fails: see GitHub.FailOn.
type Failure struct {
	Method string
	Path   string
	Status int
}

// NewGitHub starts a fake GitHub. It stops when the test ends.
func NewGitHub(t testing.TB) *GitHub {
	fake := &GitHub{Issues: map[int]*Issue{}, RepoLabels: map[string]bool{}, PageSize: 100}
	server := httptest.NewServer(http.HandlerFunc(fake.serve))
	t.Cleanup(server.Close)
	fake.URL = server.URL
	return fake
}

// AddIssue puts an open issue into the repository.
func (f *GitHub) AddIssue(number int, body string, labels ...string) *Issue {
	issue := &Issue{
		Number: number, Title: fmt.Sprintf("VM request %d", number), State: "open", Body: body, Labels: labels,
	}
	f.Issues[number] = issue
	return issue
}

// Writes returns the requests that were not a GET.
func (f *GitHub) Writes() []Request { return writes(f.Requests) }

// WithLabel returns the issues with the label, open or closed, by number.
func (f *GitHub) WithLabel(label string) []*Issue {
	found := []*Issue{}
	for _, number := range f.numbers() {
		if f.Issues[number].HasLabel(label) {
			found = append(found, f.Issues[number])
		}
	}
	return found
}

func (f *GitHub) numbers() []int {
	numbers := make([]int, 0, len(f.Issues))
	for number := range f.Issues {
		numbers = append(numbers, number)
	}
	sort.Ints(numbers)
	return numbers
}

func (f *GitHub) serve(w http.ResponseWriter, r *http.Request) {
	body := readBody(r)
	if f.Delay > 0 {
		select {
		case <-time.After(f.Delay):
		case <-r.Context().Done():
			return
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.Requests = append(f.Requests, Request{
		Method: r.Method, Path: r.URL.Path, Query: r.URL.RawQuery, Auth: r.Header.Get("Authorization"), Body: body,
	})
	notFound := func() { send(w, http.StatusNotFound, map[string]any{"message": "Not Found"}, nil) }
	if f.FailOn != nil && r.Method == f.FailOn.Method && strings.Contains(r.URL.Path, f.FailOn.Path) {
		send(w, f.FailOn.Status, map[string]any{"message": "fake failure"}, nil)
		return
	}
	prefix := "/repos/" + RepoName
	if !strings.HasPrefix(r.URL.Path, prefix+"/") {
		notFound()
		return
	}
	path := strings.TrimPrefix(r.URL.Path, prefix)
	query := r.URL.Query()
	switch {
	case strings.HasPrefix(path, "/labels/") && r.Method == http.MethodGet:
		name, _ := url.PathUnescape(strings.TrimPrefix(r.URL.EscapedPath(), prefix+"/labels/"))
		if !f.RepoLabels[name] {
			notFound()
			return
		}
		send(w, http.StatusOK, map[string]any{"name": name}, nil)
	case path == "/labels" && r.Method == http.MethodPost:
		name, _ := body["name"].(string)
		f.RepoLabels[name] = true
		send(w, http.StatusCreated, body, nil)
	case path == "/issues" && r.Method == http.MethodGet:
		state := query.Get("state")
		if state == "" {
			state = "open"
		}
		found := []map[string]any{}
		for _, number := range f.numbers() {
			issue := f.Issues[number]
			wanted := true
			for _, label := range strings.Split(query.Get("labels"), ",") {
				wanted = wanted && (label == "" || issue.HasLabel(label))
			}
			if wanted && (state == "all" || issue.State == state) {
				found = append(found, issue.public())
			}
		}
		page := 1
		if n, err := strconv.Atoi(query.Get("page")); err == nil {
			page = n
		}
		headers := map[string]string{}
		if page*f.PageSize < len(found) {
			query.Set("page", strconv.Itoa(page+1))
			base := "http://" + r.Host
			if f.NextBase != "" {
				base = f.NextBase
			}
			headers["Link"] = fmt.Sprintf(`<%s%s?%s>; rel="next"`, base, r.URL.Path, query.Encode())
		}
		first, last := min((page-1)*f.PageSize, len(found)), min(page*f.PageSize, len(found))
		send(w, http.StatusOK, found[first:last], headers)
	case path == "/issues" && r.Method == http.MethodPost:
		issue := &Issue{State: "open"}
		issue.Title, _ = body["title"].(string)
		issue.Body, _ = body["body"].(string)
		labels, _ := body["labels"].([]any)
		for _, label := range labels {
			name, _ := label.(string)
			issue.Labels = append(issue.Labels, name)
			f.RepoLabels[name] = true
		}
		for number := range f.Issues {
			issue.Number = max(issue.Number, number)
		}
		issue.Number++
		f.Issues[issue.Number] = issue
		send(w, http.StatusCreated, issue.public(), nil)
	default:
		notFound()
	}
}
