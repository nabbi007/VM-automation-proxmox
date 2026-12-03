// Package portal is the VM portal: every Terraform-managed VM in NetBox, in
// one table.
//
// A small internal web page for people who want to see the VMs without
// opening NetBox. It shows, for every VM with managed_by = terraform: name,
// owner, IP, CPU, RAM, disk, VLAN, created and expiry dates, days left and a
// link to the VM's request issue. Rows are green with more than 7 days left,
// yellow with 7 or fewer, red when expired. One page per VM shows all its
// details.
//
// The portal only reads NetBox, and never changes or deletes a VM. On an
// expired VM, "Request delete" opens a GitHub issue with the label vm-delete
// that asks NOC to remove it (docs/RUNBOOK.md, section 9). It opens at most
// one open request per VM.
package portal

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/subtle"
	"embed"
	"encoding/base64"
	"errors"
	"fmt"
	"html/template"
	"net"
	"net/http"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/nabbi007/VM-automation-proxmox/internal/github"
	"github.com/nabbi007/VM-automation-proxmox/internal/netbox"
)

//go:embed templates/*.html static/portal.css
var files embed.FS

// One label for every delete request. The body starts with the marker and the
// NetBox ID of the VM, so an open request for a VM can be found again.
const (
	deleteLabel  = "vm-delete"
	deleteMarker = "<!-- vm-delete vm="
)

var (
	deleteLabelSpec = github.Label{
		Name:        deleteLabel,
		Color:       "b60205",
		Description: "An expired VM that should be removed. Opened by the VM portal; nothing is deleted by it.",
	}
	deleteMarkerRE = regexp.MustCompile(`^<!-- vm-delete vm=([0-9]+) -->`)
	vmIDRE         = regexp.MustCompile(`^[0-9]+$`)
)

// maxForm is the largest form the portal reads. Its own form is one token.
const maxForm = 16 * 1024

const contentSecurityPolicy = "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"

// UTCToday is today's date in UTC. The expiry jobs run in UTC, so the portal
// counts the days the same way.
func UTCToday() time.Time {
	return dateOf(time.Now())
}

// Options is what a Server is made from.
type Options struct {
	Settings Settings
	VLANs    []VLAN           // from LoadVLANs
	Today    func() time.Time // default UTCToday
	// Hosts are the names, besides 127.0.0.1 and localhost, that the portal
	// answers to: the address it listens on.
	Hosts         []string
	NetBoxTimeout time.Duration // default netbox.DefaultTimeout
	GitHubTimeout time.Duration // default github.DefaultTimeout
}

// Server is the portal. Its Handler serves the pages.
type Server struct {
	settings  Settings
	vlans     []VLAN
	today     func() time.Time
	hosts     map[string]bool
	formToken string
	netbox    *netbox.Client
	github    *github.Client // nil if "Request delete" is off
	pages     map[string]*template.Template
	css       []byte
	handler   http.Handler
	// One "Request delete" at a time: two clicks at once must not both find
	// "no open request" and then both open one.
	deleting sync.Mutex
}

// problem is an answer that is not a page: NetBox or GitHub could not be read
// or written (what is set), or the request was wrong. The text is safe to show.
type problem struct {
	status  int
	what    string
	message string
}

// New makes a portal. Every portal has its own form token.
func New(options Options) (*Server, error) {
	s := &Server{
		settings: options.Settings,
		vlans:    options.VLANs,
		today:    options.Today,
		// Only answer to the names this machine is reached by. A web page
		// elsewhere cannot then read the portal through a DNS name that
		// points to 127.0.0.1.
		hosts: map[string]bool{"127.0.0.1": true, "localhost": true},
		pages: map[string]*template.Template{},
	}
	if s.today == nil {
		s.today = UTCToday
	}
	for _, host := range options.Hosts {
		// 0.0.0.0 is an address to listen on, not a name to answer to.
		if host != "" && host != "0.0.0.0" {
			s.hosts[strings.ToLower(host)] = true
		}
	}
	// Proves that "Request delete" was clicked on this portal's own page: a
	// page on another site can send a form to 127.0.0.1, but cannot read
	// this token.
	random := make([]byte, 32)
	if _, err := rand.Read(random); err != nil {
		return nil, fmt.Errorf("no random form token: %w", err)
	}
	s.formToken = base64.RawURLEncoding.EncodeToString(random)

	s.netbox = netbox.New(s.settings.NetBoxURL.Reveal(), s.settings.NetBoxToken.Reveal(), options.NetBoxTimeout)
	if s.settings.GitHubReady() {
		client, err := github.New(s.settings.APIURL, s.settings.Repo, s.settings.GitHubToken.Reveal(), options.GitHubTimeout)
		if err != nil {
			return nil, err
		}
		s.github = client
	}

	helpers := template.FuncMap{
		"form_token":   func() string { return s.formToken },
		"github_ready": s.settings.GitHubReady,
		"issue_url":    s.settings.IssueURL,
		"gib":          gib,
		"num":          num,
		"days_text":    daysText,
		"warn_days":    func() int { return WarnDays },
		"same_owner":   strings.EqualFold,
	}
	for _, page := range []string{"index.html", "vm.html", "error.html"} {
		parsed, err := template.New("base.html").Funcs(helpers).ParseFS(
			files, "templates/base.html", "templates/_delete.html", "templates/"+page)
		if err != nil {
			return nil, err
		}
		s.pages[page] = parsed
	}
	css, err := files.ReadFile("static/portal.css")
	if err != nil {
		return nil, err
	}
	s.css = css

	mux := http.NewServeMux()
	mux.HandleFunc("/{$}", s.index)
	mux.HandleFunc("/vm/{id}", s.vmPage)
	mux.HandleFunc("/vm/{id}/request-delete", s.requestDelete)
	mux.HandleFunc("/static/portal.css", s.stylesheet)
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) { s.fail(w, notFound()) })
	s.handler = s.guard(mux)
	return s, nil
}

// Handler serves the portal.
func (s *Server) Handler() http.Handler { return s.handler }

// guard sets the security headers on every answer, and refuses a request
// that was not sent to one of this machine's names.
func (s *Server) guard(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		header := w.Header()
		header.Set("Content-Security-Policy", contentSecurityPolicy)
		header.Set("X-Content-Type-Options", "nosniff")
		header.Set("X-Frame-Options", "DENY")
		header.Set("Referrer-Policy", "no-referrer")
		header.Set("Cache-Control", "no-store")
		host := r.Host
		if name, _, err := net.SplitHostPort(host); err == nil {
			host = name
		}
		if !s.hosts[strings.ToLower(host)] {
			header.Set("Content-Type", "text/plain; charset=utf-8")
			w.WriteHeader(http.StatusBadRequest)
			fmt.Fprint(w, "This address is not allowed. Open the portal as http://127.0.0.1:<port>/.\n")
			return
		}
		next.ServeHTTP(w, r)
	})
}

///////////////////////////////////////////////////////////////////////////////
// NetBox and GitHub
///////////////////////////////////////////////////////////////////////////////

func (s *Server) netboxProblem(err error) *problem {
	return &problem{status: http.StatusBadGateway, what: "NetBox", message: s.settings.redact(err.Error())}
}

func (s *Server) githubProblem(err error) *problem {
	return &problem{status: http.StatusBadGateway, what: "GitHub", message: s.settings.redact(err.Error())}
}

// readRows reads the VMs from NetBox, soonest expiry first.
func (s *Server) readRows(ctx context.Context, today time.Time) ([]Row, *problem) {
	if !s.settings.NetBoxReady() {
		return nil, &problem{status: http.StatusServiceUnavailable, what: "NetBox", message: "NETBOX_URL and NETBOX_TOKEN must be set"}
	}
	vms, err := s.netbox.ManagedVMs(ctx)
	if err != nil {
		return nil, s.netboxProblem(err)
	}
	rows := make([]Row, 0, len(vms))
	for _, vm := range vms {
		rows = append(rows, makeRow(vm, today, s.vlans))
	}
	sortRows(rows)
	return rows, nil
}

func (s *Server) findRow(ctx context.Context, id int, today time.Time) (Row, *problem) {
	rows, failed := s.readRows(ctx, today)
	if failed != nil {
		return Row{}, failed
	}
	for _, row := range rows {
		if row.ID == id {
			return row, nil
		}
	}
	return Row{}, &problem{status: http.StatusNotFound, message: fmt.Sprintf("No Terraform-managed VM with NetBox ID %d.", id)}
}

// deleteRequest is the open delete request of a VM, as the pages show it.
type deleteRequest struct {
	Number int
	URL    string
}

// openDeleteRequests returns NetBox VM ID -> its open delete request issue.
// The oldest one if there are several.
func (s *Server) openDeleteRequests(ctx context.Context) (map[int]deleteRequest, *problem) {
	issues, err := s.github.OpenIssues(ctx, deleteLabel, deleteMarker)
	if err != nil {
		return nil, s.githubProblem(err)
	}
	found := map[int]deleteRequest{}
	for _, issue := range issues {
		match := deleteMarkerRE.FindStringSubmatch(issue.Body)
		if match == nil {
			continue
		}
		id, err := strconv.Atoi(match[1])
		if err != nil {
			continue
		}
		if _, ok := found[id]; !ok {
			found[id] = s.asDeleteRequest(issue)
		}
	}
	return found, nil
}

func (s *Server) asDeleteRequest(issue github.Issue) deleteRequest {
	address := issue.HTMLURL
	if address == "" {
		address = s.settings.IssueURL(issue.Number)
	}
	return deleteRequest{Number: issue.Number, URL: address}
}

// deleteRequestsOrWarning: the pages still work when GitHub does not.
func (s *Server) deleteRequestsOrWarning(ctx context.Context) (map[int]deleteRequest, string) {
	if s.github == nil {
		return nil, ""
	}
	requests, failed := s.openDeleteRequests(ctx)
	if failed != nil {
		return nil, "GitHub could not be read, so open delete requests are not shown: " + failed.message
	}
	return requests, ""
}

func deleteRequestBody(row Row, today time.Time) string {
	requestIssue := dash
	if row.IssueNumber != 0 {
		requestIssue = "#" + strconv.Itoa(row.IssueNumber)
	}
	days := 0
	if row.DaysLeft != nil {
		days = -*row.DaysLeft
	}
	return strings.Join([]string{
		fmt.Sprintf("<!-- vm-delete vm=%d -->", row.ID),
		"## Delete request: " + cell(row.Name),
		"",
		fmt.Sprintf("The VM expired on **%s**, %d day%s ago (today is %s), and is still in NetBox. Please remove it.",
			row.ExpiresAt, days, plural(days), today.Format("2006-01-02")),
		"",
		"| | |",
		"|---|---|",
		"| VM | " + cell(row.Name) + " |",
		"| NetBox ID | " + cell(strconv.Itoa(row.ID)) + " |",
		"| Owner | " + cell(row.Owner) + " |",
		"| IP | " + cell(row.IP) + " |",
		"| Expired | " + cell(row.ExpiresAt) + " |",
		"| Request issue | " + requestIssue + " |",
		"",
		"**Nothing has been deleted.** This issue only asks for the removal. NOC removes the VM with " +
			"`terraform destroy` in the VM's own state, as described in `docs/RUNBOOK.md`, section 9. " +
			"If the VM must stay, the owner extends it instead (section 8), and this issue is closed.",
		"",
		"Opened from the VM portal.",
	}, "\n")
}

// openDeleteRequest returns the delete request issue of the VM, and whether
// it was opened now. It opens at most one per VM.
func (s *Server) openDeleteRequest(ctx context.Context, row Row, today time.Time) (deleteRequest, bool, *problem) {
	s.deleting.Lock()
	defer s.deleting.Unlock()
	requests, failed := s.openDeleteRequests(ctx)
	if failed != nil {
		return deleteRequest{}, false, failed
	}
	if existing, ok := requests[row.ID]; ok {
		return existing, false, nil
	}
	name := []rune(strings.Join(strings.Fields(row.Name), " "))
	if len(name) > 100 {
		name = name[:100]
	}
	if err := s.github.EnsureLabel(ctx, deleteLabelSpec); err != nil {
		return deleteRequest{}, false, s.githubProblem(err)
	}
	issue, err := s.github.CreateIssue(ctx, "Delete expired VM "+string(name), deleteRequestBody(row, today), deleteLabel)
	if err != nil {
		return deleteRequest{}, false, s.githubProblem(err)
	}
	return s.asDeleteRequest(issue), true, nil
}

///////////////////////////////////////////////////////////////////////////////
// The pages
///////////////////////////////////////////////////////////////////////////////

// rowView is a row with what its "Request delete" cell shows.
type rowView struct {
	Row
	DeleteRequest *deleteRequest
}

func view(row Row, requests map[int]deleteRequest) rowView {
	v := rowView{Row: row}
	if request, ok := requests[row.ID]; ok {
		v.DeleteRequest = &request
	}
	return v
}

func (s *Server) index(w http.ResponseWriter, r *http.Request) {
	if !allowed(r, http.MethodGet, http.MethodHead) {
		s.fail(w, methodNotAllowed(w, http.MethodGet, http.MethodHead))
		return
	}
	today := dateOf(s.today())
	rows, failed := s.readRows(r.Context(), today)
	if failed != nil {
		s.fail(w, failed)
		return
	}
	query := r.URL.Query()
	owner := strings.TrimSpace(query.Get("owner"))
	expiredOnly := query.Get("expired") == "1"

	counts := map[string]int{stateOK: 0, stateSoon: 0, stateExpired: 0, stateUnknown: 0}
	seen := map[string]bool{}
	owners := []string{}
	shown := []Row{}
	anyExpired := false
	for _, row := range rows {
		counts[row.State]++
		if row.Owner != "" && !seen[row.Owner] {
			seen[row.Owner] = true
			owners = append(owners, row.Owner)
		}
		if (owner == "" || strings.EqualFold(row.Owner, owner)) && (!expiredOnly || row.Expired()) {
			shown = append(shown, row)
			anyExpired = anyExpired || row.Expired()
		}
	}
	sort.Slice(owners, func(i, j int) bool {
		a, b := strings.ToLower(owners[i]), strings.ToLower(owners[j])
		if a != b {
			return a < b
		}
		return owners[i] < owners[j]
	})
	var requests map[int]deleteRequest
	warning := ""
	if anyExpired {
		requests, warning = s.deleteRequestsOrWarning(r.Context())
	}
	views := make([]rowView, 0, len(shown))
	for _, row := range shown {
		views = append(views, view(row, requests))
	}
	s.render(w, http.StatusOK, "index.html", map[string]any{
		"Rows":        views,
		"Total":       len(rows),
		"Counts":      counts,
		"Owners":      owners,
		"Owner":       owner,
		"ExpiredOnly": expiredOnly,
		"Warning":     warning,
		"Today":       today.Format("2006-01-02"),
	})
}

// vmID is the NetBox ID in the address, or false if it is not a number.
func vmID(r *http.Request) (int, bool) {
	raw := r.PathValue("id")
	if !vmIDRE.MatchString(raw) {
		return 0, false
	}
	id, err := strconv.Atoi(raw)
	return id, err == nil
}

func (s *Server) vmPage(w http.ResponseWriter, r *http.Request) {
	id, ok := vmID(r)
	if !ok {
		s.fail(w, notFound())
		return
	}
	if !allowed(r, http.MethodGet, http.MethodHead) {
		s.fail(w, methodNotAllowed(w, http.MethodGet, http.MethodHead))
		return
	}
	today := dateOf(s.today())
	row, failed := s.findRow(r.Context(), id, today)
	if failed != nil {
		s.fail(w, failed)
		return
	}
	var requests map[int]deleteRequest
	warning := ""
	if row.Expired() {
		requests, warning = s.deleteRequestsOrWarning(r.Context())
	}
	shown := view(row, requests)
	// The banner is only shown for the request that is really open: it
	// cannot be faked with the address.
	query := r.URL.Query()
	requested, err := strconv.Atoi(query.Get("requested"))
	opened := err == nil && requested > 0 && shown.DeleteRequest != nil && shown.DeleteRequest.Number == requested
	s.render(w, http.StatusOK, "vm.html", map[string]any{
		"Row":     shown,
		"Opened":  opened,
		"New":     query.Get("new") == "1",
		"Warning": warning,
	})
}

func (s *Server) requestDelete(w http.ResponseWriter, r *http.Request) {
	id, ok := vmID(r)
	if !ok {
		s.fail(w, notFound())
		return
	}
	if !allowed(r, http.MethodPost) {
		s.fail(w, methodNotAllowed(w, http.MethodPost))
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, maxForm)
	if err := r.ParseForm(); err != nil {
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			s.fail(w, &problem{status: http.StatusRequestEntityTooLarge, message: "The data value transmitted exceeds the capacity limit."})
			return
		}
	}
	if subtle.ConstantTimeCompare([]byte(r.PostForm.Get("token")), []byte(s.formToken)) != 1 {
		s.fail(w, &problem{status: http.StatusBadRequest, message: "The form is out of date. Open the page again and click the button there."})
		return
	}
	if s.github == nil {
		s.fail(w, &problem{status: http.StatusServiceUnavailable, what: "GitHub", message: "GITHUB_TOKEN and GITHUB_REPOSITORY must be set to request a delete"})
		return
	}
	today := dateOf(s.today())
	row, failed := s.findRow(r.Context(), id, today)
	if failed != nil {
		s.fail(w, failed)
		return
	}
	if !row.Expired() {
		s.fail(w, &problem{status: http.StatusConflict, message: row.Name + " has not expired, so no delete request was opened."})
		return
	}
	request, opened, failed := s.openDeleteRequest(r.Context(), row, today)
	if failed != nil {
		s.fail(w, failed)
		return
	}
	isNew := 0
	if opened {
		isNew = 1
	}
	w.Header().Set("Location", fmt.Sprintf("/vm/%d?requested=%d&new=%d", id, request.Number, isNew))
	w.WriteHeader(http.StatusSeeOther)
}

func (s *Server) stylesheet(w http.ResponseWriter, r *http.Request) {
	if !allowed(r, http.MethodGet, http.MethodHead) {
		s.fail(w, methodNotAllowed(w, http.MethodGet, http.MethodHead))
		return
	}
	w.Header().Set("Content-Type", "text/css; charset=utf-8")
	_, _ = w.Write(s.css)
}

func allowed(r *http.Request, methods ...string) bool {
	for _, method := range methods {
		if r.Method == method {
			return true
		}
	}
	return false
}

func notFound() *problem {
	return &problem{
		status:  http.StatusNotFound,
		message: "The requested URL was not found on the server. If you entered the URL manually please check your spelling and try again.",
	}
}

func methodNotAllowed(w http.ResponseWriter, methods ...string) *problem {
	w.Header().Set("Allow", strings.Join(methods, ", "))
	return &problem{status: http.StatusMethodNotAllowed, message: "The method is not allowed for the requested URL."}
}

// fail answers with the error page.
func (s *Server) fail(w http.ResponseWriter, p *problem) {
	s.render(w, p.status, "error.html", map[string]any{"What": p.what, "Message": p.message})
}

// render writes a page. The page is made in full first, so a page that
// cannot be made is never sent half.
func (s *Server) render(w http.ResponseWriter, status int, page string, data any) {
	var out bytes.Buffer
	if err := s.pages[page].Execute(&out, data); err != nil {
		// The reason is not shown or logged: it could hold a value from NetBox.
		http.Error(w, "The page could not be made.", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.WriteHeader(status)
	_, _ = w.Write(out.Bytes())
}
