package github_test

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/nabbi007/VM-automation-proxmox/internal/github"
	"github.com/nabbi007/VM-automation-proxmox/internal/testfakes"
)

const (
	label  = "vm-delete"
	marker = "<!-- vm-delete vm="
)

func client(t *testing.T, gh *testfakes.GitHub) *github.Client {
	t.Helper()
	c, err := github.New(gh.URL+"/", testfakes.RepoName, testfakes.GHToken, 0)
	if err != nil {
		t.Fatal(err)
	}
	return c
}

func numbers(issues []github.Issue) string {
	found := []int{}
	for _, issue := range issues {
		found = append(found, issue.Number)
	}
	return fmt.Sprint(found)
}

func failure(t *testing.T, err error) *github.Error {
	t.Helper()
	var failed *github.Error
	if !errors.As(err, &failed) {
		t.Fatalf("got %v, want a *github.Error", err)
	}
	return failed
}

func TestRepositoryMustLookLikeOwnerRepo(t *testing.T) {
	for _, repo := range []string{"", "noc", "not a repo", "noc/vm/automation", "noc/vm automation", "../x", "noc/"} {
		if _, err := github.New("https://api.github.com", repo, "token", 0); err == nil {
			t.Fatalf("%q was accepted", repo)
		}
		if github.ValidRepo(repo) {
			t.Fatalf("%q is valid", repo)
		}
	}
	if !github.ValidRepo("noc/vm-automation") || !github.ValidRepo("My.Org_1/repo.name") {
		t.Fatal("a good repository was refused")
	}
}

func TestOpenIssuesFindsOpenIssuesWithTheLabelAndTheMarker(t *testing.T) {
	gh := testfakes.NewGitHub(t)
	gh.AddIssue(5, marker+"7 -->\nsecond", label)
	gh.AddIssue(2, marker+"7 -->\nfirst", label)
	gh.AddIssue(3, marker+"9 -->", label).State = "closed"
	gh.AddIssue(4, marker+"9 -->", "vm-request") // another label
	gh.AddIssue(6, "please delete my VM", label) // typed by a person
	gh.AddIssue(7, "", label)                    // no body: null
	gh.AddIssue(8, marker+"9 -->", label).PullRequest = true
	issues, err := client(t, gh).OpenIssues(context.Background(), label, marker)
	if err != nil {
		t.Fatal(err)
	}
	if got := numbers(issues); got != "[2 5]" { // oldest first
		t.Fatalf("got %s", got)
	}
	if issues[0].Body != marker+"7 -->\nfirst" {
		t.Fatalf("got %q", issues[0].Body)
	}
	if len(gh.Requests) != 1 || len(gh.Writes()) != 0 {
		t.Fatalf("%d requests, %d writes", len(gh.Requests), len(gh.Writes()))
	}
	request := gh.Requests[0]
	if request.Path != "/repos/noc/vm-automation/issues" || !strings.Contains(request.Query, "labels=vm-delete") || !strings.Contains(request.Query, "state=open") {
		t.Fatalf("got %s?%s", request.Path, request.Query)
	}
	if request.Auth != "Bearer "+testfakes.GHToken {
		t.Fatalf("got %q", request.Auth)
	}
}

func TestOpenIssuesReadsEveryPage(t *testing.T) {
	gh := testfakes.NewGitHub(t)
	gh.PageSize = 2
	for number := 1; number <= 5; number++ {
		gh.AddIssue(number, fmt.Sprintf("%s%d -->", marker, number), label)
	}
	issues, err := client(t, gh).OpenIssues(context.Background(), label, marker)
	if err != nil {
		t.Fatal(err)
	}
	if got := numbers(issues); got != "[1 2 3 4 5]" {
		t.Fatalf("got %s", got)
	}
	if len(gh.Requests) != 3 {
		t.Fatalf("%d requests, want 3", len(gh.Requests))
	}
}

func TestTheTokenIsOnlySentToTheGitHubThatWasSet(t *testing.T) {
	var elsewhere []string
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		elsewhere = append(elsewhere, r.Header.Get("Authorization"))
		fmt.Fprint(w, "[]")
	}))
	defer other.Close()
	gh := testfakes.NewGitHub(t)
	gh.PageSize = 1
	gh.NextBase = other.URL
	gh.AddIssue(1, marker+"1 -->", label)
	gh.AddIssue(2, marker+"2 -->", label)
	_, err := client(t, gh).OpenIssues(context.Background(), label, marker)
	if failed := failure(t, err); !strings.Contains(failed.Detail, "another host") {
		t.Fatalf("got %v", err)
	}
	if len(elsewhere) != 0 {
		t.Fatalf("the other host got %d requests: %q", len(elsewhere), elsewhere)
	}
}

func TestPagesThatDoNotEndAreAnError(t *testing.T) {
	requests := 0
	loop := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests++
		w.Header().Set("Link", fmt.Sprintf(`<http://%s%s>; rel="next"`, r.Host, r.URL.RequestURI()))
		fmt.Fprint(w, "[]")
	}))
	defer loop.Close()
	c, err := github.New(loop.URL, testfakes.RepoName, testfakes.GHToken, 0)
	if err != nil {
		t.Fatal(err)
	}
	_, err = c.OpenIssues(context.Background(), label, marker)
	if failed := failure(t, err); !strings.Contains(failed.Detail, "do not end") {
		t.Fatalf("got %v", err)
	}
	if requests > 200 {
		t.Fatalf("%d requests", requests)
	}
}

func TestEnsureLabelCreatesTheLabelOnce(t *testing.T) {
	gh := testfakes.NewGitHub(t)
	c := client(t, gh)
	spec := github.Label{Name: label, Color: "b60205", Description: "An expired VM"}
	for i := 0; i < 2; i++ {
		if err := c.EnsureLabel(context.Background(), spec); err != nil {
			t.Fatal(err)
		}
	}
	writes := gh.Writes()
	if len(writes) != 1 || writes[0].Path != "/repos/noc/vm-automation/labels" {
		t.Fatalf("got %v", writes)
	}
	body := writes[0].Body
	if body["name"] != label || body["color"] != "b60205" || body["description"] != "An expired VM" {
		t.Fatalf("got %v", body)
	}
	// Any other error than "not there" is an error, and creates nothing.
	gh.RepoLabels = map[string]bool{}
	gh.FailOn = &testfakes.Failure{Method: "GET", Path: "/labels/", Status: 500}
	if failed := failure(t, c.EnsureLabel(context.Background(), spec)); failed.Status != 500 {
		t.Fatalf("got %#v", failed)
	}
	if len(gh.Writes()) != 1 {
		t.Fatal("a label was created after an error")
	}
}

func TestCreateIssue(t *testing.T) {
	gh := testfakes.NewGitHub(t)
	gh.AddIssue(41, "", "vm-request")
	issue, err := client(t, gh).CreateIssue(context.Background(), "Delete expired VM dev-web", marker+"9 -->\ntext", label)
	if err != nil {
		t.Fatal(err)
	}
	if issue.Number != 42 || issue.Title != "Delete expired VM dev-web" {
		t.Fatalf("got %#v", issue)
	}
	stored := gh.Issues[42]
	if stored.Body != marker+"9 -->\ntext" || fmt.Sprint(stored.Labels) != "[vm-delete]" || stored.State != "open" {
		t.Fatalf("got %#v", stored)
	}
	writes := gh.Writes()
	if len(writes) != 1 || writes[0].Method != http.MethodPost || writes[0].Path != "/repos/noc/vm-automation/issues" {
		t.Fatalf("got %v", writes)
	}
}

func TestErrorsKeepTheStatusAndNeverTheToken(t *testing.T) {
	gh := testfakes.NewGitHub(t)
	gh.FailOn = &testfakes.Failure{Method: "POST", Path: "/issues", Status: 403}
	_, err := client(t, gh).CreateIssue(context.Background(), "title", "body", label)
	failed := failure(t, err)
	if failed.Status != 403 || !strings.Contains(err.Error(), "POST "+gh.URL+"/repos/noc/vm-automation/issues -> HTTP 403: ") {
		t.Fatalf("got %v", err)
	}
	if strings.Contains(err.Error(), testfakes.GHToken) {
		t.Fatal("the token is in the error")
	}
	if len(gh.Issues) != 0 {
		t.Fatal("an issue was opened")
	}
}

func TestGitHubDownAndTimeout(t *testing.T) {
	down, err := github.New(testfakes.ClosedPortURL(t), testfakes.RepoName, testfakes.GHToken, 0)
	if err != nil {
		t.Fatal(err)
	}
	_, err = down.OpenIssues(context.Background(), label, marker)
	if failed := failure(t, err); failed.Status != 0 || failed.Detail != "connection refused" {
		t.Fatalf("got %#v", failed)
	}

	gh := testfakes.NewGitHub(t)
	gh.Delay = 2 * time.Second
	slow, err := github.New(gh.URL, testfakes.RepoName, testfakes.GHToken, 50*time.Millisecond)
	if err != nil {
		t.Fatal(err)
	}
	started := time.Now()
	_, err = slow.CreateIssue(context.Background(), "title", "body", label)
	if failed := failure(t, err); failed.Detail != "timed out" {
		t.Fatalf("got %#v", failed)
	}
	if took := time.Since(started); took > time.Second {
		t.Fatalf("gave up after %s", took)
	}
	if github.DefaultTimeout <= 0 || github.DefaultTimeout > time.Minute {
		t.Fatalf("default timeout %s", github.DefaultTimeout)
	}
}

func TestAnswersThatAreNotGitHub(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			fmt.Fprint(w, `{"message": "ok"}`) // no issue number
			return
		}
		fmt.Fprint(w, "<html>login</html>")
	}))
	defer server.Close()
	c, err := github.New(server.URL, testfakes.RepoName, testfakes.GHToken, 0)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := c.OpenIssues(context.Background(), label, marker); err == nil {
		t.Fatal("no error for an answer that is not JSON")
	}
	if _, err := c.CreateIssue(context.Background(), "title", "body", label); err == nil {
		t.Fatal("no error for an answer without an issue number")
	}
}
