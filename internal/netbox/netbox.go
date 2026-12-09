package netbox

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

const VMPath = "/api/virtualization/virtual-machines/"

const DefaultTimeout = 15 * time.Second

const (
	pageSize    = 100
	maxPages    = 1000
	maxBody     = 64 << 20
	errorDetail = 500
)

type VM map[string]any

func (vm VM) CustomFields() map[string]any {
	cf, _ := vm["custom_fields"].(map[string]any)
	return cf
}

func (vm VM) ID() (int, bool) {
	number, ok := vm["id"].(json.Number)
	if !ok {
		return 0, false
	}
	id, err := number.Int64()
	return int(id), err == nil
}

func (vm VM) Managed() bool {
	return vm.CustomFields()["managed_by"] == "terraform"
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

func New(baseURL, token string, timeout time.Duration) *Client {
	if timeout <= 0 {
		timeout = DefaultTimeout
	}
	return &Client{
		base:  strings.TrimRight(baseURL, "/"),
		token: token,
		http:  &http.Client{Timeout: timeout},
	}
}

func (c *Client) ManagedVMs(ctx context.Context) ([]VM, error) {
	query := url.Values{"cf_managed_by": {"terraform"}, "limit": {fmt.Sprint(pageSize)}}.Encode()
	seen := map[string]bool{}
	vms := []VM{}
	for query != "" {
		address := c.base + VMPath + "?" + query
		if seen[query] || len(seen) >= maxPages {
			return nil, &Error{Method: http.MethodGet, URL: address, Detail: "the pages of NetBox do not end"}
		}
		seen[query] = true
		var page struct {
			Results []VM    `json:"results"`
			Next    *string `json:"next"`
		}
		if err := c.get(ctx, address, &page); err != nil {
			return nil, err
		}
		for _, vm := range page.Results {
			if _, ok := vm.ID(); ok && vm.Managed() {
				vms = append(vms, vm)
			}
		}
		query = ""
		if page.Next != nil && *page.Next != "" {
			next, err := url.Parse(*page.Next)
			if err != nil || next.RawQuery == "" {
				return nil, &Error{Method: http.MethodGet, URL: address, Detail: "NetBox answered with a next page that cannot be read"}
			}
			query = next.RawQuery
		}
	}
	return vms, nil
}

func (c *Client) get(ctx context.Context, address string, into any) error {
	fail := func(status int, detail string) error {
		return &Error{Method: http.MethodGet, URL: address, Status: status, Detail: detail}
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, address, nil)
	if err != nil {
		return fail(0, "not a valid address")
	}
	scheme := "Token"
	if strings.HasPrefix(c.token, "nbt_") {
		scheme = "Bearer"
	}
	req.Header.Set("Authorization", scheme+" "+c.token)
	req.Header.Set("Accept", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return fail(0, reason(err))
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		detail, _ := io.ReadAll(io.LimitReader(resp.Body, errorDetail))
		return fail(resp.StatusCode, strings.ToValidUTF8(string(detail), "�"))
	}
	decoder := json.NewDecoder(io.LimitReader(resp.Body, maxBody))
	decoder.UseNumber()
	if err := decoder.Decode(into); err != nil {
		if timedOut(err) {
			return fail(0, "timed out")
		}
		return fail(0, "the answer is not the JSON that NetBox sends")
	}
	return nil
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
