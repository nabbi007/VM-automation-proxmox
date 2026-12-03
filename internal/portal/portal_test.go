package portal

// Tests for the VM portal with a fake NetBox and a fake GitHub
// (internal/testfakes). The fakes run on 127.0.0.1. The portal itself is
// called through its http.Handler, so no port is opened for it. No real
// NetBox, GitHub or credentials are used.
//
// Run from the repo root:  go test ./...

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"reflect"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nabbi007/VM-automation-proxmox/internal/testfakes"
)

const githubServer = "https://github.example.test"

var today = time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)

///////////////////////////////////////////////////////////////////////////////
// Test base
///////////////////////////////////////////////////////////////////////////////

type portalCase struct {
	t   *testing.T
	nb  *testfakes.NetBox
	gh  *testfakes.GitHub
	env map[string]string
	srv *Server
}

func newCase(t *testing.T) *portalCase {
	t.Helper()
	c := &portalCase{t: t, nb: testfakes.NewNetBox(t), gh: testfakes.NewGitHub(t)}
	// 3 days past expiry: red, with a "Request delete" button.
	kafka := testfakes.VM(7, "dev-kafka-test", "2026-11-28")
	testfakes.CF(kafka)["ticket"] = "GH-42"
	testfakes.CF(kafka)["created_at"] = "2026-10-29"
	// 4 days left: yellow.
	db := testfakes.VM(8, "test-db", "2026-12-05")
	db["vcpus"], db["memory"], db["disk"] = 4.0, 8192, 81920
	db["primary_ip4"].(map[string]any)["address"] = "10.99.99.43/24"
	// 60 days left: green.
	web := testfakes.VM(9, "dev-web", "2027-01-30")
	web["memory"] = 6144
	testfakes.CF(web)["requester"] = "Bob@Example.org"
	// Built by hand: never shown.
	hand := testfakes.VM(10, "hand-built", "2020-01-01")
	testfakes.CF(hand)["managed_by"] = nil
	c.nb.VMs = []map[string]any{kafka, db, web, hand}
	c.env = map[string]string{
		"GITHUB_TOKEN":      testfakes.GHToken,
		"GITHUB_REPOSITORY": testfakes.RepoName,
		"GITHUB_API_URL":    c.gh.URL,
		"GITHUB_SERVER_URL": githubServer,
		"NETBOX_URL":        c.nb.URL,
		"NETBOX_TOKEN":      testfakes.NBToken,
	}
	c.srv = c.server()
	return c
}

// server makes a new portal: a new process. Pairs of name and value change
// its environment.
func (c *portalCase) server(env ...string) *Server {
	c.t.Helper()
	return c.serverWith(Options{}, env...)
}

func (c *portalCase) serverWith(options Options, env ...string) *Server {
	c.t.Helper()
	environ := map[string]string{}
	for name, value := range c.env {
		environ[name] = value
	}
	for i := 0; i+1 < len(env); i += 2 {
		environ[env[i]] = env[i+1]
	}
	vlans, err := LoadVLANs("../../" + DefaultConfig)
	if err != nil {
		c.t.Fatal(err)
	}
	options.Settings = SettingsFromEnv(func(name string) string { return environ[name] })
	options.VLANs = vlans
	options.Today = func() time.Time { return today }
	srv, err := New(options)
	if err != nil {
		c.t.Fatal(err)
	}
	return srv
}

func (c *portalCase) assertNoSecret(text string) {
	c.t.Helper()
	for _, secret := range []string{testfakes.NBToken, testfakes.GHToken, c.nb.URL, strings.SplitN(c.nb.URL, "//", 2)[1]} {
		if strings.Contains(text, secret) {
			c.t.Fatalf("the secret %q is shown in:\n%s", secret, text)
		}
	}
}

// send calls the portal as a browser on this machine would.
func send(srv *Server, method, path string, form url.Values, host string) *httptest.ResponseRecorder {
	var request *http.Request
	if form != nil {
		request = httptest.NewRequest(method, path, strings.NewReader(form.Encode()))
		request.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	} else {
		request = httptest.NewRequest(method, path, nil)
	}
	if host == "" {
		host = "127.0.0.1:8080"
	}
	request.Host = host
	response := httptest.NewRecorder()
	srv.Handler().ServeHTTP(response, request)
	return response
}

// get reads a page of c.srv. Every page is checked for secrets.
func (c *portalCase) get(path string, status int) (*page, string) {
	c.t.Helper()
	return c.getFrom(c.srv, path, status)
}

func (c *portalCase) getFrom(srv *Server, path string, status int) (*page, string) {
	c.t.Helper()
	response := send(srv, http.MethodGet, path, nil, "")
	text := response.Body.String()
	if response.Code != status {
		c.t.Fatalf("GET %s: status %d, want %d\n%.2000s", path, response.Code, status, text)
	}
	c.assertNoSecret(text)
	parsed := parsePage(text)
	if parsed.problem != "" {
		c.t.Fatalf("GET %s: %s\n%.2000s", path, parsed.problem, text)
	}
	return parsed, text
}

// postDelete clicks "Request delete" of a VM on c.srv, with the token that
// the portal puts into its own forms.
func (c *portalCase) postDelete(vm int, status int) (*httptest.ResponseRecorder, string) {
	c.t.Helper()
	return c.postDeleteTo(c.srv, vm, c.srv.formToken, status)
}

func (c *portalCase) postDeleteTo(srv *Server, vm int, token string, status int) (*httptest.ResponseRecorder, string) {
	c.t.Helper()
	path := fmt.Sprintf("/vm/%d/request-delete", vm)
	response := send(srv, http.MethodPost, path, url.Values{"token": {token}}, "")
	text := response.Body.String()
	if response.Code != status {
		c.t.Fatalf("POST %s: status %d, want %d\n%.2000s", path, response.Code, status, text)
	}
	c.assertNoSecret(text)
	return response, text
}

func (c *portalCase) deleteIssues() []*testfakes.Issue {
	return c.gh.WithLabel("vm-delete")
}

func equal[T any](t *testing.T, got, want T) {
	t.Helper()
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got  %#v\nwant %#v", got, want)
	}
}

func contains(t *testing.T, text, want string) {
	t.Helper()
	if !strings.Contains(text, want) {
		t.Fatalf("%q is not in:\n%s", want, text)
	}
}

func notContains(t *testing.T, text, unwanted string) {
	t.Helper()
	if strings.Contains(text, unwanted) {
		t.Fatalf("%q is in:\n%s", unwanted, text)
	}
}

///////////////////////////////////////////////////////////////////////////////
// The table
///////////////////////////////////////////////////////////////////////////////

func TestTableOneRowPerTerraformManagedVMWithEveryColumn(t *testing.T) {
	c := newCase(t)
	page, _ := c.get("/", 200)
	equal(t, page.headers, columns)
	equal(t, page.vms(), []int{7, 8, 9}) // soonest expiry first; hand-built left out
	equal(t, page.find(8).byColumn(), map[string]string{
		"VM":        "test-db",
		"Owner":     "alice@example.org",
		"IP":        "10.99.99.43/24",
		"CPU":       "4",
		"RAM":       "8 GiB",
		"Disk":      "80 GiB",
		"VLAN":      "99",
		"Created":   "2026-11-01",
		"Expires":   "2026-12-05",
		"Days left": "4",
		"Request":   "#8",
		"Action":    "",
	})
	equal(t, page.find(9).byColumn()["RAM"], "6 GiB")
	equal(t, page.find(7).byColumn()["Created"], "2026-10-29")
	equal(t, page.find(7).byColumn()["Days left"], "expired 3 days ago")
	equal(t, page.ids["summary"], "3 VMs as of 2026-12-01: 1 expired, 1 expire within 7 days.")
}

func TestTableLinksToTheVMPageAndItsRequestIssue(t *testing.T) {
	c := newCase(t)
	page, _ := c.get("/", 200)
	equal(t, page.find(7).links[:2], []string{"/vm/7", githubServer + "/noc/vm-automation/issues/42"})
	equal(t, page.find(9).links, []string{"/vm/9", githubServer + "/noc/vm-automation/issues/9"})
}

func TestTableNetBoxIsOnlyReadAndOnlyTerraformVMsAreAskedFor(t *testing.T) {
	c := newCase(t)
	c.get("/", 200)
	c.get("/vm/7", 200)
	equal(t, len(c.nb.Writes()), 0)
	equal(t, len(c.nb.Requests), 2)
	for _, request := range c.nb.Requests {
		equal(t, request.Method, http.MethodGet)
		contains(t, request.Path, "cf_managed_by=terraform")
		equal(t, request.Auth, "Token "+testfakes.NBToken)
	}
}

func TestTableEveryPageOfNetBoxIsRead(t *testing.T) {
	c := newCase(t)
	c.nb.PageSize = 1
	page, _ := c.get("/", 200)
	equal(t, len(page.rows), 3)
}

func TestTableMissingOrOddValuesAreShownAsUnknown(t *testing.T) {
	c := newCase(t)
	odd := testfakes.VM(11, "dev-odd", "someday")
	testfakes.CF(odd)["ticket"] = "SUPPORT-1"
	testfakes.CF(odd)["requester"] = ""
	odd["primary_ip4"], odd["vcpus"], odd["memory"], odd["disk"] = nil, nil, nil, nil
	outside := testfakes.VM(12, "dev-outside", "2027-02-01")
	outside["primary_ip4"].(map[string]any)["address"] = "192.168.5.5/24"
	c.nb.VMs = append(c.nb.VMs, odd, outside)
	page, _ := c.get("/", 200)
	equal(t, page.rows[len(page.rows)-1].vm, 11) // no valid date: last
	equal(t, page.find(11).class, "row-unknown")
	equal(t, page.find(11).byColumn(), map[string]string{
		"VM":        "dev-odd",
		"Owner":     "—",
		"IP":        "—",
		"CPU":       "—",
		"RAM":       "—",
		"Disk":      "—",
		"VLAN":      "—",
		"Created":   "2026-11-01",
		"Expires":   "someday",
		"Days left": "unknown",
		"Request":   "—", // not a GH-<number> ticket: no link
		"Action":    "",
	})
	equal(t, page.find(12).byColumn()["VLAN"], "—") // an IP in no configured VLAN
}

func TestTableValuesFromNetBoxCannotAddHTML(t *testing.T) {
	c := newCase(t)
	evil := testfakes.VM(11, `<script>alert("x")</script>`, "2026-11-01")
	testfakes.CF(evil)["requester"] = "<img src=x onerror=alert(1)>"
	c.nb.VMs = append(c.nb.VMs, evil)
	for _, path := range []string{"/", "/vm/11", "/?owner=%3Cimg+src%3Dx+onerror%3Dalert(1)%3E"} {
		_, text := c.get(path, 200)
		notContains(t, text, "<script>alert")
		notContains(t, text, "<img src=x")
		contains(t, text, "&lt;script&gt;")
	}
}

func TestTableNoVMs(t *testing.T) {
	c := newCase(t)
	c.nb.VMs = nil
	page, _ := c.get("/", 200)
	equal(t, len(page.rows), 0)
	equal(t, page.ids["empty"], "No VM matches the filter.")
	equal(t, page.ids["summary"], "0 VMs as of 2026-12-01: 0 expired, 0 expire within 7 days.")
}

func TestColoursGreenYellowRedAtTheEdges(t *testing.T) {
	// The same edges as the expiry jobs: a VM that expires today is not expired yet.
	cases := []struct{ expires, class, days string }{
		{"2026-12-09", "row-ok", "8"},
		{"2026-12-08", "row-soon", "7"},
		{"2026-12-02", "row-soon", "1"},
		{"2026-12-01", "row-soon", "0 (last day)"},
		{"2026-11-30", "row-expired", "expired 1 day ago"},
		{"2026-01-01", "row-expired", "expired 334 days ago"},
		{"2026-12-01T00:00:00Z", "row-soon", "0 (last day)"},
		{"", "row-unknown", "unknown"},
	}
	c := newCase(t)
	c.nb.VMs = nil
	for i, tc := range cases {
		c.nb.VMs = append(c.nb.VMs, testfakes.VM(i+1, fmt.Sprintf("dev-%d", i+1), tc.expires))
	}
	page, _ := c.get("/", 200)
	for i, tc := range cases {
		t.Run(tc.expires, func(t *testing.T) {
			row := page.find(i + 1)
			equal(t, []string{row.class, row.byColumn()["Days left"]}, []string{tc.class, tc.days})
		})
	}
}

func TestColoursAreExplainedAndDefined(t *testing.T) {
	c := newCase(t)
	_, text := c.get("/", 200)
	for _, words := range []string{"more than 7 days left", "7 days or fewer", "expired", "no valid expiry date"} {
		contains(t, text, words)
	}
	response := send(c.srv, http.MethodGet, "/static/portal.css", nil, "")
	equal(t, response.Code, 200)
	contains(t, response.Header().Get("Content-Type"), "text/css")
	css := response.Body.String()
	for _, colour := range [][2]string{{"row-ok", "#dff0d8"}, {"row-soon", "#fcf3cf"}, {"row-expired", "#f8d7da"}} {
		contains(t, css, fmt.Sprintf("tr.%s { background: %s; }", colour[0], colour[1]))
	}
}

func TestFiltersOwner(t *testing.T) {
	c := newCase(t)
	page, text := c.get("/?owner=alice%40example.org", 200)
	equal(t, page.vms(), []int{7, 8})
	equal(t, page.selected, []string{"alice@example.org"})
	contains(t, text, "Showing 2 of 3.")
}

func TestFiltersOwnerIgnoresCaseAndSpaces(t *testing.T) {
	c := newCase(t)
	page, _ := c.get("/?owner=+bob%40example.ORG+", 200)
	equal(t, page.vms(), []int{9})
	equal(t, page.selected, []string{"Bob@Example.org"})
}

func TestFiltersOwnerChoicesAreTheOwnersInNetBox(t *testing.T) {
	c := newCase(t)
	page, _ := c.get("/", 200)
	equal(t, page.options, []string{"", "alice@example.org", "Bob@Example.org"})
	equal(t, len(page.selected), 0)
}

func TestFiltersUnknownOwnerShowsNothing(t *testing.T) {
	c := newCase(t)
	page, _ := c.get("/?owner=mallory%40example.org", 200)
	equal(t, len(page.rows), 0)
	equal(t, page.ids["empty"], "No VM matches the filter.")
}

func TestFiltersExpiredOnly(t *testing.T) {
	c := newCase(t)
	page, _ := c.get("/?expired=1", 200)
	equal(t, page.vms(), []int{7})
	equal(t, page.checked, []string{"expired"})
	// Anything but "1" is the same as no filter.
	page, _ = c.get("/?expired=yes", 200)
	equal(t, len(page.rows), 3)
	equal(t, len(page.checked), 0)
}

func TestFiltersBoth(t *testing.T) {
	c := newCase(t)
	page, _ := c.get("/?owner=alice%40example.org&expired=1", 200)
	equal(t, page.vms(), []int{7})
	page, _ = c.get("/?owner=Bob%40Example.org&expired=1", 200)
	equal(t, len(page.rows), 0)
}

func TestFiltersFormUsesGetAndALinkClearsIt(t *testing.T) {
	c := newCase(t)
	page, text := c.get("/?expired=1", 200)
	equal(t, page.forms[0].method, "get")
	contains(t, text, `<a href="/">Show all</a>`)
	_, text = c.get("/", 200)
	notContains(t, text, "Show all")
}

///////////////////////////////////////////////////////////////////////////////
// The page of one VM
///////////////////////////////////////////////////////////////////////////////

func TestVMPageAllDetails(t *testing.T) {
	c := newCase(t)
	page, _ := c.get("/vm/8", 200)
	equal(t, page.details, map[string]string{
		"NetBox ID":     "8",
		"Status":        "active",
		"Owner":         "alice@example.org",
		"IP":            "10.99.99.43/24",
		"VLAN":          "99",
		"CPU":           "4",
		"RAM":           "8 GiB",
		"Disk":          "80 GiB",
		"Created":       "2026-11-01",
		"Expires":       "2026-12-05",
		"Days left":     "4",
		"Request issue": "#8",
		// The other NetBox custom fields, as they are.
		"managed_by": "terraform",
		"purpose":    "Kafka upgrade test",
	})
	equal(t, page.ids["state"], "Expires within 7 days: 4 left.")
}

func TestVMPageStateLineForEachColour(t *testing.T) {
	c := newCase(t)
	c.nb.VMs = append(c.nb.VMs, testfakes.VM(11, "dev-odd", "x"))
	for path, want := range map[string]string{
		"/vm/9":  "60 days left.",
		"/vm/7":  "Expired: expired 3 days ago.",
		"/vm/11": "No valid expiry date in NetBox.",
	} {
		page, _ := c.get(path, 200)
		equal(t, page.ids["state"], want)
	}
}

func TestVMPageTicketThatIsNotAnIssueIsShownAsText(t *testing.T) {
	c := newCase(t)
	testfakes.CF(c.nb.ByID(9))["ticket"] = "SUPPORT-1234"
	page, _ := c.get("/vm/9", 200)
	equal(t, page.details["Request issue"], "SUPPORT-1234")
}

func TestVMPageUnknownOrHandBuiltVMIsNotFound(t *testing.T) {
	c := newCase(t)
	for _, vm := range []int{99, 10} {
		page, _ := c.get(fmt.Sprintf("/vm/%d", vm), 404)
		equal(t, page.ids["error"], fmt.Sprintf("No Terraform-managed VM with NetBox ID %d.", vm))
	}
	c.get("/vm/abc", 404)
}

func TestVMPageDeleteButtonOnlyOnExpiredVMs(t *testing.T) {
	c := newCase(t)
	expired, _ := c.get("/vm/7", 200)
	equal(t, len(expired.forms), 1)
	equal(t, expired.forms[0].action, "/vm/7/request-delete")
	equal(t, expired.forms[0].inputs, map[string]string{"token": c.srv.formToken})
	equal(t, expired.forms[0].method, "post")
	for _, vm := range []int{8, 9} {
		page, text := c.get(fmt.Sprintf("/vm/%d", vm), 200)
		equal(t, len(page.forms), 0)
		notContains(t, text, "Request delete")
	}
}

///////////////////////////////////////////////////////////////////////////////
// Request delete
///////////////////////////////////////////////////////////////////////////////

func TestRequestDeleteOpensOneLabelledIssueAndDeletesNothing(t *testing.T) {
	c := newCase(t)
	c.gh.AddIssue(42, "", "vm-request")
	response, _ := c.postDelete(7, 303)
	equal(t, response.Header().Get("Location"), "/vm/7?requested=43&new=1")
	issues := c.deleteIssues()
	equal(t, len(issues), 1)
	issue := issues[0]
	equal(t, issue.Number, 43)
	equal(t, issue.Title, "Delete expired VM dev-kafka-test")
	equal(t, issue.Labels, []string{"vm-delete"})
	body := issue.Body
	if !strings.HasPrefix(body, "<!-- vm-delete vm=7 -->\n") {
		t.Fatalf("the body does not start with the marker:\n%s", body)
	}
	for _, text := range []string{
		"## Delete request: `dev-kafka-test`",
		"The VM expired on **2026-11-28**, 3 days ago (today is 2026-12-01)",
		"| NetBox ID | `7` |",
		"| Owner | `alice@example.org` |",
		"| IP | `10.99.99.42/24` |",
		"| Request issue | #42 |",
		"**Nothing has been deleted.**",
		"section 9",
	} {
		contains(t, body, text)
	}
	notContains(t, body, "@alice") // nobody is pinged
	c.assertNoSecret(body)
	// The label is created once, with a description.
	equal(t, c.gh.RepoLabels["vm-delete"], true)
	var label *testfakes.Request
	for i, request := range c.gh.Requests {
		if strings.HasSuffix(request.Path, "/labels") && request.Method == http.MethodPost {
			label = &c.gh.Requests[i]
			break
		}
	}
	if label == nil {
		t.Fatal("the label was not created")
	}
	equal(t, label.Body["color"], any("b60205"))
	contains(t, label.Body["description"].(string), "nothing is deleted")
	// Only reads from NetBox. On GitHub only the label and the new issue: nothing closed, edited or deleted.
	equal(t, len(c.nb.Writes()), 0)
	writes := [][2]string{}
	for _, request := range c.gh.Writes() {
		writes = append(writes, [2]string{request.Method, request.Path})
	}
	equal(t, writes, [][2]string{
		{"POST", "/repos/noc/vm-automation/labels"},
		{"POST", "/repos/noc/vm-automation/issues"},
	})
	for _, request := range c.gh.Requests {
		equal(t, request.Auth, "Bearer "+testfakes.GHToken)
	}
	equal(t, c.gh.Issues[42].State, "open")
}

func TestRequestDeleteTheVMPageThenShowsTheRequest(t *testing.T) {
	c := newCase(t)
	response, _ := c.postDelete(7, 303)
	page, _ := c.get(response.Header().Get("Location"), 200)
	equal(t, page.ids["opened"], "Delete request opened: #1. Nothing has been deleted: NOC removes the VM.")
	equal(t, len(page.forms), 0) // no second button
	_, text := c.get("/vm/7", 200)
	contains(t, text, `<a href="`+githubServer+`/noc/vm-automation/issues/1">Delete requested: #1</a>`)
	// The table shows the request instead of the button.
	page, _ = c.get("/", 200)
	row := page.find(7)
	equal(t, len(row.buttons), 0)
	equal(t, row.byColumn()["Action"], "Delete requested: #1")
}

func TestRequestDeleteASecondClickOpensNoSecondIssue(t *testing.T) {
	c := newCase(t)
	c.postDelete(7, 303)
	response, _ := c.postDelete(7, 303)
	equal(t, response.Header().Get("Location"), "/vm/7?requested=1&new=0")
	equal(t, len(c.deleteIssues()), 1)
	page, _ := c.get(response.Header().Get("Location"), 200)
	if !strings.HasPrefix(page.ids["opened"], "A delete request was already open: #1.") {
		t.Fatalf("got %q", page.ids["opened"])
	}
}

func TestRequestDeleteManyClicksAtOnceOpenOneIssue(t *testing.T) {
	c := newCase(t)
	var clicks sync.WaitGroup
	for i := 0; i < 8; i++ {
		clicks.Add(1)
		go func() {
			defer clicks.Done()
			send(c.srv, http.MethodPost, "/vm/7/request-delete", url.Values{"token": {c.srv.formToken}}, "")
		}()
	}
	clicks.Wait()
	equal(t, len(c.deleteIssues()), 1)
}

func TestRequestDeleteRequestsAreKeptApartPerVM(t *testing.T) {
	c := newCase(t)
	c.nb.VMs = append(c.nb.VMs, testfakes.VM(70, "dev-seventy", "2026-11-01"))
	c.postDelete(70, 303)
	c.postDelete(7, 303) // vm=7 must not match the request of vm=70
	first := []string{}
	for _, issue := range c.deleteIssues() {
		first = append(first, strings.SplitN(issue.Body, "\n", 2)[0])
	}
	equal(t, first, []string{"<!-- vm-delete vm=70 -->", "<!-- vm-delete vm=7 -->"})
}

func TestRequestDeleteClosedRequestDoesNotCount(t *testing.T) {
	c := newCase(t)
	c.postDelete(7, 303)
	c.gh.Issues[1].State = "closed" // for example the VM was extended instead
	c.postDelete(7, 303)
	numbers := []int{}
	for _, issue := range c.deleteIssues() {
		numbers = append(numbers, issue.Number)
	}
	equal(t, numbers, []int{1, 2})
}

func TestRequestDeleteIssuesThatOnlyLookLikeRequests(t *testing.T) {
	// An issue with the label whose marker is broken (typed by a person) blocks nothing,
	// and of two real requests for one VM the oldest is shown.
	c := newCase(t)
	c.gh.AddIssue(1, "<!-- vm-delete vm=seven -->\nplease remove", "vm-delete")
	c.gh.AddIssue(2, "<!-- vm-delete vm=7 -->\nfirst", "vm-delete")
	c.gh.AddIssue(3, "<!-- vm-delete vm=7 -->\nsecond", "vm-delete")
	c.nb.VMs = append(c.nb.VMs, testfakes.VM(11, "dev-old", "2026-10-01"))
	page, _ := c.get("/", 200)
	equal(t, page.find(7).byColumn()["Action"], "Delete requested: #2")
	equal(t, page.find(11).buttons, []string{"delete"})
	response, _ := c.postDelete(7, 303)
	equal(t, response.Header().Get("Location"), "/vm/7?requested=2&new=0")
	equal(t, len(c.gh.Issues), 3) // nothing new
}

func TestRequestDeleteLinksToTheAddressGitHubGivesForTheIssue(t *testing.T) {
	c := newCase(t)
	issue := c.gh.AddIssue(5, "<!-- vm-delete vm=7 -->\n", "vm-delete")
	issue.HTMLURL = "https://github.example.test/noc/vm-automation/issues/5#from-github"
	_, text := c.get("/vm/7", 200)
	contains(t, text, `<a href="https://github.example.test/noc/vm-automation/issues/5#from-github">Delete requested: #5</a>`)
	// An address that is not a web address is never made into a link.
	issue.HTMLURL = "javascript:alert(1)"
	_, text = c.get("/vm/7", 200)
	notContains(t, text, "javascript:")
}

func TestRequestDeleteABannerCannotBeFakedWithTheAddress(t *testing.T) {
	c := newCase(t)
	page, _ := c.get("/vm/7?requested=999&new=1", 200)
	if _, ok := page.ids["opened"]; ok {
		t.Fatal("the banner is shown")
	}
}

func TestRequestDeleteVMThatHasNotExpiredIsRefused(t *testing.T) {
	c := newCase(t)
	for _, vm := range []int{8, 9} {
		_, text := c.postDelete(vm, 409)
		contains(t, text, "has not expired, so no delete request was opened")
	}
	equal(t, len(c.gh.Writes()), 0)
}

func TestRequestDeleteUnknownVM(t *testing.T) {
	c := newCase(t)
	c.postDelete(99, 404)
	c.postDelete(10, 404) // built by hand: the portal does not know it
	equal(t, len(c.gh.Writes()), 0)
}

func TestRequestDeleteFormFromAnotherPageIsRefused(t *testing.T) {
	c := newCase(t)
	// What a page on another site would send: no token, or a guessed one.
	for _, token := range []string{"", "guess"} {
		_, text := c.postDeleteTo(c.srv, 7, token, 400)
		contains(t, text, "The form is out of date")
	}
	// No form at all, and a token in the address instead of the form.
	equal(t, send(c.srv, http.MethodPost, "/vm/7/request-delete", nil, "").Code, 400)
	equal(t, send(c.srv, http.MethodPost, "/vm/7/request-delete?token="+c.srv.formToken, nil, "").Code, 400)
	// A new portal process has a new token: an old page cannot be replayed.
	c.postDeleteTo(c.server(), 7, c.srv.formToken, 400)
	equal(t, len(c.gh.Requests), 0)
	equal(t, len(c.nb.Requests), 0) // refused before anything is read
}

func TestRequestDeleteFormThatIsTooLargeIsRefused(t *testing.T) {
	c := newCase(t)
	form := url.Values{"token": {c.srv.formToken}, "padding": {strings.Repeat("x", maxForm)}}
	response := send(c.srv, http.MethodPost, "/vm/7/request-delete", form, "")
	equal(t, response.Code, http.StatusRequestEntityTooLarge)
	equal(t, len(c.gh.Requests), 0)
}

func TestRequestDeleteOnlyPost(t *testing.T) {
	c := newCase(t)
	c.get("/vm/7/request-delete", 405)
	equal(t, send(c.srv, http.MethodGet, "/vm/7/request-delete", nil, "").Header().Get("Allow"), "POST")
	equal(t, len(c.gh.Requests), 0)
}

func TestRequestDeleteWithoutGitHubTokenTheButtonIsOff(t *testing.T) {
	c := newCase(t)
	for _, env := range [][2]string{{"GITHUB_TOKEN", ""}, {"GITHUB_REPOSITORY", ""}, {"GITHUB_REPOSITORY", "not a repo"}} {
		t.Run(env[0]+"="+env[1], func(t *testing.T) {
			srv := c.server(env[0], env[1])
			page, text := c.getFrom(srv, "/vm/7", 200)
			equal(t, len(page.forms), 0)
			contains(t, text, "Request delete is off")
			page, _ = c.getFrom(srv, "/", 200)
			equal(t, page.find(7).byColumn()["Action"], "Request delete is off")
			response := send(srv, http.MethodPost, "/vm/7/request-delete", url.Values{"token": {"x"}}, "")
			equal(t, response.Code, 400)
		})
	}
	equal(t, len(c.gh.Requests), 0)
}

func TestRequestDeleteWithoutGitHubTokenThePostSaysWhy(t *testing.T) {
	// The page has no button then; this is a form sent with the right token anyway.
	c := newCase(t)
	srv := c.server("GITHUB_TOKEN", "")
	_, text := c.postDeleteTo(srv, 7, srv.formToken, 503)
	contains(t, text, "GITHUB_TOKEN and GITHUB_REPOSITORY must be set to request a delete")
	equal(t, len(c.gh.Requests), 0)
}

func TestRequestDeleteGitHubErrorOpensNothingAndShowsNoToken(t *testing.T) {
	c := newCase(t)
	c.gh.FailOn = &testfakes.Failure{Method: "POST", Path: "/issues", Status: 403}
	_, text := c.postDelete(7, 502)
	page := parsePage(text)
	contains(t, page.ids["error"], "GitHub could not be read or written: POST")
	contains(t, page.ids["error"], "HTTP 403")
	equal(t, len(c.deleteIssues()), 0)
}

func TestRequestDeleteGitHubDown(t *testing.T) {
	c := newCase(t)
	srv := c.server("GITHUB_API_URL", testfakes.ClosedPortURL(t))
	// The pages still work, with a warning instead of the open requests.
	page, _ := c.getFrom(srv, "/", 200)
	equal(t, len(page.rows), 3)
	if page.ids["summary"] == "" {
		t.Fatal("no summary")
	}
	_, text := c.getFrom(srv, "/vm/7", 200)
	contains(t, text, "GitHub could not be read, so open delete requests are not shown")
	contains(t, text, "connection refused")
	// The button then fails without opening anything.
	_, text = c.postDeleteTo(srv, 7, srv.formToken, 502)
	contains(t, text, "GitHub could not be read or written")
}

func TestRequestDeleteNetBoxDownWhileRequesting(t *testing.T) {
	c := newCase(t)
	c.nb.FailWith = 503
	_, text := c.postDelete(7, 502)
	contains(t, text, "HTTP 503")
	equal(t, len(c.gh.Requests), 0)
}

///////////////////////////////////////////////////////////////////////////////
// NetBox errors and secrets
///////////////////////////////////////////////////////////////////////////////

func TestErrorsNetBoxDown(t *testing.T) {
	c := newCase(t)
	srv := c.server("NETBOX_URL", testfakes.ClosedPortURL(t))
	for _, path := range []string{"/", "/vm/7"} {
		page, text := c.getFrom(srv, path, 502)
		if !strings.HasPrefix(page.ids["error"], "NetBox could not be read or written: GET ***") {
			t.Fatalf("got %q", page.ids["error"])
		}
		contains(t, text, "connection refused")
		contains(t, text, "Nothing was changed.")
		notContains(t, text, "127.0.0.1") // the NetBox address is a secret too
	}
}

func TestErrorsNetBoxTooSlow(t *testing.T) {
	c := newCase(t)
	c.nb.Delay = 2 * time.Second
	srv := c.serverWith(Options{NetBoxTimeout: 50 * time.Millisecond})
	page, text := c.getFrom(srv, "/", 502)
	contains(t, page.ids["error"], "timed out")
	notContains(t, text, "127.0.0.1")
}

func TestErrorsNetBoxRejectsTheToken(t *testing.T) {
	c := newCase(t)
	c.nb.FailWith = 403
	page, _ := c.get("/", 502)
	contains(t, page.ids["error"], "HTTP 403")
}

func TestErrorsTextThatHoldsTheURLOrTokenIsRedacted(t *testing.T) {
	// Some NetBox setups (and proxies in front of them) echo the request back in the error.
	c := newCase(t)
	c.nb.FailWith = 401
	c.nb.FailBody = fmt.Sprintf("Invalid token %s for %s/", testfakes.NBToken, c.nb.URL)
	page, _ := c.get("/", 502)
	equal(t, page.ids["error"],
		"NetBox could not be read or written: GET ***/api/virtualization/virtual-machines/?cf_managed_by=terraform&limit=100"+
			" -> HTTP 401: Invalid token *** for ***/")
}

func TestErrorsNetBoxNotSet(t *testing.T) {
	c := newCase(t)
	srv := c.server("NETBOX_TOKEN", "")
	page, _ := c.getFrom(srv, "/", 503)
	equal(t, page.ids["error"], "NetBox could not be read or written: NETBOX_URL and NETBOX_TOKEN must be set")
	equal(t, len(c.nb.Requests), 0)
}

///////////////////////////////////////////////////////////////////////////////
// Safe defaults
///////////////////////////////////////////////////////////////////////////////

func TestSafetyOnlyAnswersToThisMachinesNames(t *testing.T) {
	c := newCase(t)
	for _, host := range []string{"localhost", "127.0.0.1:8080", "localhost:8080", "LocalHost:8080"} {
		equal(t, send(c.srv, http.MethodGet, "/", nil, host).Code, 200)
	}
	// A DNS name that an attacker points at 127.0.0.1 is refused.
	c.nb.Requests, c.gh.Requests = nil, nil
	for _, host := range []string{"evil.example", "evil.example:8080", "127.0.0.1.evil.example", "[::1]:8080"} {
		response := send(c.srv, http.MethodGet, "/", nil, host)
		equal(t, response.Code, 400)
		contains(t, response.Header().Get("Content-Type"), "text/plain")
		contains(t, response.Body.String(), "This address is not allowed")
		// "Request delete" is refused the same way.
		form := url.Values{"token": {c.srv.formToken}}
		equal(t, send(c.srv, http.MethodPost, "/vm/7/request-delete", form, host).Code, 400)
	}
	equal(t, len(c.nb.Requests), 0) // refused before NetBox is read
	equal(t, len(c.gh.Requests), 0)
}

func TestSafetyAChosenHostNameIsAllowed(t *testing.T) {
	c := newCase(t)
	srv := c.serverWith(Options{Hosts: []string{"vm-portal.lan", "10.0.0.5"}})
	equal(t, send(srv, http.MethodGet, "/", nil, "vm-portal.lan:8080").Code, 200)
	equal(t, send(srv, http.MethodGet, "/", nil, "10.0.0.5:8080").Code, 200)
	equal(t, send(srv, http.MethodGet, "/", nil, "other.lan").Code, 400)
	// 0.0.0.0 is an address to listen on, not a name to answer to.
	wildcard := c.serverWith(Options{Hosts: []string{"0.0.0.0"}})
	equal(t, send(wildcard, http.MethodGet, "/", nil, "0.0.0.0").Code, 400)
}

func TestSafetySecurityHeaders(t *testing.T) {
	c := newCase(t)
	paths := []string{"/", "/vm/7", "/vm/99", "/static/portal.css", "/nothing-here"}
	for _, path := range paths {
		header := send(c.srv, http.MethodGet, path, nil, "").Header()
		contains(t, header.Get("Content-Security-Policy"), "frame-ancestors 'none'")
		contains(t, header.Get("Content-Security-Policy"), "form-action 'self'")
		equal(t, header.Get("X-Frame-Options"), "DENY")
		equal(t, header.Get("X-Content-Type-Options"), "nosniff")
		equal(t, header.Get("Cache-Control"), "no-store")
	}
}

func TestSafetyNoJavaScript(t *testing.T) {
	c := newCase(t)
	handler := regexp.MustCompile(`\son[a-z]+=`)
	for _, path := range []string{"/", "/vm/7", "/vm/99"} {
		text := send(c.srv, http.MethodGet, path, nil, "").Body.String()
		notContains(t, text, "<script")
		if handler.MatchString(text) {
			t.Fatalf("%s has an event handler:\n%s", path, text)
		}
	}
}

// The Python portal checked that Flask's debugger was off. net/http has no
// debugger; its debug pages (net/http/pprof, expvar) must not be served.
func TestSafetyNoDebugPages(t *testing.T) {
	c := newCase(t)
	for _, path := range []string{"/debug/pprof/", "/debug/pprof/heap", "/debug/vars", "/console"} {
		page, _ := c.get(path, 404)
		contains(t, page.ids["error"], "was not found")
	}
}

func TestSafetyUnknownPagesAndMethods(t *testing.T) {
	c := newCase(t)
	for _, path := range []string{"/vm/", "/vm/7/", "/vm/-7", "/vm/7/nothing", "/static/", "/static/other.css", "/index.html"} {
		c.get(path, 404)
	}
	for _, path := range []string{"/", "/vm/7", "/static/portal.css"} {
		equal(t, send(c.srv, http.MethodPost, path, url.Values{"token": {c.srv.formToken}}, "").Code, 405)
		equal(t, send(c.srv, http.MethodDelete, path, nil, "").Code, 405)
	}
	equal(t, len(c.nb.Writes()), 0)
	equal(t, len(c.gh.Requests), 0)
}

func TestTodayIsTheUTCDate(t *testing.T) {
	// The expiry jobs run in UTC, so the portal counts the days the same way.
	before := time.Now().UTC().Format("2006-01-02")
	got := UTCToday()
	after := time.Now().UTC().Format("2006-01-02")
	if day := got.Format("2006-01-02"); day != before && day != after {
		t.Fatalf("got %s, want %s", day, before)
	}
	equal(t, got.Location(), time.UTC)
	equal(t, got.Hour()+got.Minute()+got.Second()+got.Nanosecond(), 0)
}
