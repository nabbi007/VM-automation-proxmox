// Package netbox reads the Terraform-managed VMs from NetBox.
//
// It only reads: there is no call here that changes anything in NetBox.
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

// VMPath is the NetBox API path of the virtual machines.
const VMPath = "/api/virtualization/virtual-machines/"

// DefaultTimeout is the longest one request to NetBox may take.
const DefaultTimeout = 15 * time.Second

const (
	pageSize    = 100
	maxPages    = 1000     // 100 000 VMs: more than that is a loop, not a list
	maxBody     = 64 << 20 // one page of JSON
	errorDetail = 500      // bytes of an error answer that are kept
)

// VM is one virtual machine as NetBox returns it. Numbers are json.Number.
type VM map[string]any

// CustomFields returns the VM's custom fields, or nil.
func (vm VM) CustomFields() map[string]any {
	cf, _ := vm["custom_fields"].(map[string]any)
	return cf
}

// ID returns the NetBox ID of the VM.
func (vm VM) ID() (int, bool) {
	number, ok := vm["id"].(json.Number)
	if !ok {
		return 0, false
	}
	id, err := number.Int64()
	return int(id), err == nil
}

// Managed says whether the VM has managed_by = terraform.
func (vm VM) Managed() bool {
	return vm.CustomFields()["managed_by"] == "terraform"
}

// Error is a request to NetBox that failed. Its text holds the NetBox
// address, and can hold whatever NetBox answered: redact it before showing it.
type Error struct {
	Method string
	URL    string
	Status int    // 0 if there was no HTTP answer
	Detail string // the start of the answer, or why there was none
}

func (e *Error) Error() string {
	if e.Status != 0 {
		return fmt.Sprintf("%s %s -> HTTP %d: %s", e.Method, e.URL, e.Status, e.Detail)
	}
	return fmt.Sprintf("%s %s -> %s", e.Method, e.URL, e.Detail)
}

// Client reads from one NetBox.
type Client struct {
	base  string
	token string
	http  *http.Client
}

// New returns a client for the NetBox at baseURL. Every request is given up
// after timeout; 0 means DefaultTimeout.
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

// ManagedVMs returns every VM with managed_by = terraform, from all pages.
//
// NetBox is asked for those VMs only, and the answer is checked again here:
// a VM without managed_by = terraform is never returned.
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
			// Only the query of "next" is used, on the address this client was
			// given. The token is then never sent to another host, whatever
			// NetBox (or a proxy in front of it) puts into "next".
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
	// NetBox 4.5+ v2 tokens ("nbt_...") use Bearer; older tokens use Token.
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

// reason is why a request got no answer, without the address in it:
// "connection refused", "timed out".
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
