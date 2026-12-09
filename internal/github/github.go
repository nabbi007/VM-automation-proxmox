package github

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"sort"
	"strings"
	"time"
)

const DefaultTimeout = 30 * time.Second

const (
	maxPages    = 100
	maxBody     = 64 << 20
	errorDetail = 300
)

var (
	repoRE = regexp.MustCompile(`^[\w.-]+/[\w.-]+$`)
	nextRE = regexp.MustCompile(`<([^>]+)>;\s*rel="next"`)
)

func ValidRepo(repo string) bool {
	if !repoRE.MatchString(repo) {
		return false
	}
	owner, name, _ := strings.Cut(repo, "/")
	return strings.Trim(owner, ".") != "" && strings.Trim(name, ".") != ""
}

type Issue struct {
	Number      int             `json:"number"`
	Title       string          `json:"title"`
	Body        string          `json:"body"`
	HTMLURL     string          `json:"html_url"`
	PullRequest json.RawMessage `json:"pull_request"`
}

type Label struct {
	Name        string `json:"name"`
	Color       string `json:"color"`
	Description string `json:"description"`
}

type Error struct {
	Method string
	URL    string
	Status int
	Detail string
}

func (e *Error) Error() string {
	if e.Status != 0 {
		return fmt.Sprintf("%s %s -> HTTP %d: %s", e.Method, e.URL, e.Status, e.Detail)
	}
	return fmt.Sprintf("%s %s -> %s", e.Method, e.URL, e.Detail)
}

type Client struct {
	base  string
	token string
	http  *http.Client
}

func New(apiURL, repo, token string, timeout time.Duration) (*Client, error) {
	if !ValidRepo(repo) {
		return nil, errors.New("GITHUB_REPOSITORY must look like owner/repo")
	}
	if timeout <= 0 {
		timeout = DefaultTimeout
	}
	return &Client{
		base:  strings.TrimRight(apiURL, "/") + "/repos/" + repo,
		token: token,
		http:  &http.Client{Timeout: timeout},
	}, nil
}

func (c *Client) OpenIssues(ctx context.Context, label, marker string) ([]Issue, error) {
	query := url.Values{
		"labels":    {label},
		"state":     {"open"},
		"per_page":  {"100"},
		"sort":      {"created"},
		"direction": {"asc"},
	}
	address := c.base + "/issues?" + query.Encode()
	found := []Issue{}
	for pages := 0; address != ""; pages++ {
		if pages >= maxPages {
			return nil, &Error{Method: http.MethodGet, URL: address, Detail: "the pages of GitHub do not end"}
		}
		var page []Issue
		link, err := c.do(ctx, http.MethodGet, address, nil, &page)
		if err != nil {
			return nil, err
		}
		for _, issue := range page {
			if issue.PullRequest == nil && strings.HasPrefix(issue.Body, marker) {
				found = append(found, issue)
			}
		}
		next := ""
		if match := nextRE.FindStringSubmatch(link); match != nil {
			next = match[1]
			if !sameHost(next, c.base) {
				return nil, &Error{Method: http.MethodGet, URL: address, Detail: "GitHub answered with a next page on another host"}
			}
		}
		address = next
	}
	sort.SliceStable(found, func(i, j int) bool { return found[i].Number < found[j].Number })
	return found, nil
}

func (c *Client) EnsureLabel(ctx context.Context, label Label) error {
	_, err := c.do(ctx, http.MethodGet, c.base+"/labels/"+url.PathEscape(label.Name), nil, nil)
	var failed *Error
	if err == nil || !errors.As(err, &failed) || failed.Status != http.StatusNotFound {
		return err
	}
	_, err = c.do(ctx, http.MethodPost, c.base+"/labels", label, nil)
	return err
}

func (c *Client) CreateIssue(ctx context.Context, title, body string, labels ...string) (Issue, error) {
	var issue Issue
	send := map[string]any{"title": title, "body": body, "labels": labels}
	if _, err := c.do(ctx, http.MethodPost, c.base+"/issues", send, &issue); err != nil {
		return Issue{}, err
	}
	if issue.Number <= 0 {
		return Issue{}, &Error{Method: http.MethodPost, URL: c.base + "/issues", Detail: "GitHub answered without an issue number"}
	}
	return issue, nil
}

func (c *Client) do(ctx context.Context, method, address string, send, into any) (string, error) {
	fail := func(status int, detail string) error {
		return &Error{Method: method, URL: address, Status: status, Detail: detail}
	}
	var body io.Reader
	if send != nil {
		data, err := json.Marshal(send)
		if err != nil {
			return "", fail(0, "the request cannot be written as JSON")
		}
		body = bytes.NewReader(data)
	}
	req, err := http.NewRequestWithContext(ctx, method, address, body)
	if err != nil {
		return "", fail(0, "not a valid address")
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Accept", "application/vnd.github+json")
	req.Header.Set("X-GitHub-Api-Version", "2022-11-28")
	if send != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return "", fail(0, reason(err))
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		detail, _ := io.ReadAll(io.LimitReader(resp.Body, errorDetail))
		return "", fail(resp.StatusCode, strings.ToValidUTF8(string(detail), "�"))
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxBody))
	if err != nil {
		return "", fail(0, reason(err))
	}
	if into != nil {
		if err := json.Unmarshal(raw, into); err != nil {
			return "", fail(0, "the answer is not the JSON that GitHub sends")
		}
	}
	return resp.Header.Get("Link"), nil
}

func sameHost(a, b string) bool {
	one, err1 := url.Parse(a)
	two, err2 := url.Parse(b)
	return err1 == nil && err2 == nil && one.Scheme == two.Scheme && one.Host == two.Host
}

func timedOut(err error) bool {
	var timeout interface{ Timeout() bool }
	return errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &timeout) && timeout.Timeout())
}

func reason(err error) string {
	if timedOut(err) {
		return "timed out"
	}
	var wrapped *url.Error
	if errors.As(err, &wrapped) {
		err = wrapped.Err
	}
	for inner := errors.Unwrap(err); inner != nil; inner = errors.Unwrap(err) {
		err = inner
	}
	return err.Error()
}
