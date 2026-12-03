package portal

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nabbi007/VM-automation-proxmox/internal/netbox"
	"github.com/nabbi007/VM-automation-proxmox/internal/testfakes"
)

func testSettings() Settings {
	environ := map[string]string{
		"NETBOX_URL":        " https://netbox.example.test:8443/ ",
		"NETBOX_TOKEN":      testfakes.NBToken,
		"GITHUB_TOKEN":      testfakes.GHToken,
		"GITHUB_REPOSITORY": testfakes.RepoName,
		"GITHUB_SERVER_URL": "https://github.example.test/",
	}
	return SettingsFromEnv(func(name string) string { return environ[name] })
}

func TestSettingsFromTheEnvironment(t *testing.T) {
	settings := testSettings()
	equal(t, settings.NetBoxURL.Reveal(), "https://netbox.example.test:8443/")
	equal(t, settings.NetBoxToken.Reveal(), testfakes.NBToken)
	equal(t, settings.GitHubToken.Reveal(), testfakes.GHToken)
	equal(t, settings.ServerURL, "https://github.example.test")
	equal(t, settings.APIURL, "https://api.github.com")
	equal(t, settings.IssueURL(42), "https://github.example.test/noc/vm-automation/issues/42")
	equal(t, settings.IssueURL(0), "")
	equal(t, []bool{settings.NetBoxReady(), settings.RepoOK(), settings.GitHubReady()}, []bool{true, true, true})

	empty := SettingsFromEnv(func(string) string { return "  " })
	equal(t, empty.ServerURL, "https://github.com")
	equal(t, []bool{empty.NetBoxReady(), empty.RepoOK(), empty.GitHubReady()}, []bool{false, false, false})
	equal(t, empty.IssueURL(42), "")
	equal(t, len(empty.secrets()), 0)
}

// However the settings are printed or logged, the tokens and the NetBox
// address are not in the text.
func TestSettingsAreNeverPrintedOrLogged(t *testing.T) {
	settings := testSettings()
	var out bytes.Buffer
	for _, verb := range []string{"%v", "%+v", "%#v", "%s", "%q", "%x", "%X", "%d"} {
		fmt.Fprintf(&out, verb+"\n", settings)
		fmt.Fprintf(&out, verb+"\n", &settings)
		fmt.Fprintf(&out, verb+"\n", settings.NetBoxToken)
		fmt.Fprintf(&out, verb+"\n", []Secret{settings.GitHubToken, settings.NetBoxURL})
	}
	fmt.Fprintln(&out, settings, settings.GitHubToken)
	log.New(&out, "", 0).Printf("settings: %v %v", settings, settings.NetBoxURL)
	slog.New(slog.NewTextHandler(&out, nil)).Info("settings", "all", settings, "token", settings.NetBoxToken)
	slog.New(slog.NewJSONHandler(&out, nil)).Info("settings", "all", settings, "token", settings.GitHubToken)
	data, err := json.Marshal(settings)
	if err != nil {
		t.Fatal(err)
	}
	out.Write(data)

	text := out.String()
	contains(t, text, mask)
	contains(t, text, testfakes.RepoName) // not a secret: it is in every issue link
	hexToken := fmt.Sprintf("%x", testfakes.GHToken)
	for _, secret := range []string{testfakes.NBToken, testfakes.GHToken, "netbox.example.test", hexToken, strings.ToUpper(hexToken)} {
		notContains(t, text, secret)
	}
}

func TestRedact(t *testing.T) {
	settings := testSettings()
	address := "https://netbox.example.test:8443"
	for text, want := range map[string]string{
		"GET " + address + "/api/x/ -> HTTP 401: Invalid token " + testfakes.NBToken + " for " + address + "/": "GET ***/api/x/ -> HTTP 401: Invalid token *** for ***/",
		// An error can name the host without the rest of the address.
		"lookup netbox.example.test: no such host":              "lookup ***: no such host",
		"dial tcp netbox.example.test:8443: connection refused": "dial tcp ***: connection refused",
		"Bad credentials for " + testfakes.GHToken:              "Bad credentials for ***",
		"\x1b[31mred\x1b[0m":                                    "red",
		// Token shapes that are not one of the settings.
		"Authorization: Bearer abc.def-123":                                          "Authorization: ***",
		"token nbt_abcdefgh12345678 was refused":                                     "token *** was refused",
		"ffffffffffffffffffffffffffffffffffffffff":                                   "***",
		"ghp_abcdefghijklmnopqrstuvwxyz0123 and github_pat_abcdefghijklmnopqrstuv":   "*** and ***",
		"root@pam!ci=00000000-0000-0000-0000-000000000000":                           "***",
		"AKIAABCDEFGHIJKLMNOP":                                                       "***",
		`api_token = "hunter2hunter2"`:                                               `api_token = "***"`,
		"-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY----- after": "*** after",
		"dev-kafka-test expired on 2026-11-28":                                       "dev-kafka-test expired on 2026-11-28",
	} {
		equal(t, settings.redact(text), want)
	}
}

func intp(n int) *int { return &n }

func TestGib(t *testing.T) {
	for mb, want := range map[int]string{0: "0 GiB", 512: "0.5 GiB", 1024: "1 GiB", 1536: "1.5 GiB", 8000: "7.8125 GiB", 81920: "80 GiB", 1048576: "1024 GiB"} {
		equal(t, gib(intp(mb)), want)
	}
	equal(t, gib(nil), "—")
	equal(t, num(nil), "—")
	equal(t, num(intp(0)), "0")
}

func TestWholeNumbersFromNetBox(t *testing.T) {
	for _, tc := range []struct {
		value any
		want  *int
	}{
		{json.Number("2"), intp(2)},
		{json.Number("2.0"), intp(2)},
		{"2.00", intp(2)},
		{" 4 ", intp(4)},
		{json.Number("0"), intp(0)},
		{json.Number("2.5"), nil},
		{json.Number("-1"), nil},
		{json.Number("1e300"), nil},
		{"inf", nil},
		{"nan", nil},
		{"many", nil},
		{"", nil},
		{nil, nil},
		{true, nil},
		{map[string]any{}, nil},
	} {
		equal(t, whole(tc.value), tc.want)
	}
}

func TestDatesFromNetBox(t *testing.T) {
	day := time.Date(2026, 12, 1, 0, 0, 0, 0, time.UTC)
	for _, value := range []any{"2026-12-01", " 2026-12-01 ", "2026-12-01T23:59:59+02:00", "2026-12-01 anything", "20261201"} {
		got, ok := parseDate(value)
		equal(t, ok, true)
		equal(t, got, day)
	}
	for _, value := range []any{nil, "", "  ", "someday", "2026-13-01", "2026-02-30", "01.12.2026", "2026-12-1", 20261201, json.Number("20261201"), true} {
		if _, ok := parseDate(value); ok {
			t.Fatalf("%#v was read as a date", value)
		}
	}
	// Far dates count too: no overflow.
	far, _ := parseDate("9999-12-31")
	equal(t, daysBetween(day, far), 2912108)
	equal(t, daysBetween(far, day), -2912108)
	equal(t, dateOf(time.Date(2026, 12, 1, 23, 30, 0, 0, time.FixedZone("west", -5*3600))), day.AddDate(0, 0, 1))
}

func TestStateAndDaysText(t *testing.T) {
	for _, tc := range []struct {
		days        *int
		state, text string
	}{
		{nil, "unknown", "unknown"},
		{intp(-2), "expired", "expired 2 days ago"},
		{intp(-1), "expired", "expired 1 day ago"},
		{intp(0), "soon", "0 (last day)"},
		{intp(7), "soon", "7"},
		{intp(8), "ok", "8"},
	} {
		equal(t, stateOf(tc.days), tc.state)
		equal(t, daysText(Row{DaysLeft: tc.days}), tc.text)
	}
}

func TestMarkdownCell(t *testing.T) {
	for value, want := range map[string]string{
		"":                  "—",
		"dev-web":           "`dev-web`",
		"  two\n lines\t":   "`two lines`",
		"a | b":             "`a \\| b`",
		"`code` @alice <b>": "`'code' @alice <b>`",
	} {
		equal(t, cell(value), want)
	}
}

func decodeVM(t *testing.T, text string) netbox.VM {
	t.Helper()
	decoder := json.NewDecoder(strings.NewReader(text))
	decoder.UseNumber()
	var vm netbox.VM
	if err := decoder.Decode(&vm); err != nil {
		t.Fatal(err)
	}
	return vm
}

func TestRowFromOddNetBoxValues(t *testing.T) {
	vlans := []VLAN{}
	if loaded, err := LoadVLANs("../../" + DefaultConfig); err != nil {
		t.Fatal(err)
	} else {
		vlans = loaded
	}
	// NetBox 3 style: status as text, primary_ip instead of primary_ip4, vcpus as text.
	row := makeRow(decodeVM(t, `{
		"id": 5, "name": "", "status": "staged", "vcpus": "2.00", "memory": 1536, "disk": null,
		"primary_ip4": null, "primary_ip": {"address": "10.99.99.7"},
		"custom_fields": {"managed_by": "terraform", "expires_at": "2026-12-03", "ticket": 17,
			"flag": true, "count": 3, "tags": ["a", "b"], "empty": "", "nothing": null}}`), today, vlans)
	equal(t, row.Name, "VM 5")
	equal(t, row.Status, "staged")
	equal(t, row.CPU, intp(2))
	equal(t, gib(row.RAMMB), "1.5 GiB")
	equal(t, row.DiskMB, (*int)(nil))
	equal(t, row.IP, "10.99.99.7")
	equal(t, row.VLAN, intp(99))
	equal(t, row.DaysLeft, intp(2))
	equal(t, row.State, "soon")
	equal(t, row.IssueNumber, 0)
	equal(t, row.Ticket, "17")
	equal(t, row.Other, []Field{
		{"count", "3"}, {"empty", "—"}, {"flag", "True"}, {"managed_by", "terraform"}, {"nothing", "—"}, {"tags", `["a","b"]`},
	})
	// Nothing but an ID.
	bare := makeRow(decodeVM(t, `{"id": 6}`), today, vlans)
	equal(t, bare, Row{ID: 6, Name: "VM 6", State: "unknown", Ticket: "—"})
	// Tickets that only look like GH-<number>.
	for _, ticket := range []string{"GH-0", "GH-042", "gh-42", "GH-42 ", "XGH-42", "GH-12345678901"} {
		vm := decodeVM(t, `{"id": 7, "custom_fields": {"ticket": "`+ticket+`"}}`)
		equal(t, makeRow(vm, today, vlans).IssueNumber, 0)
	}
}

func TestVLANOfAnAddress(t *testing.T) {
	vlans, err := LoadVLANs("../../" + DefaultConfig)
	if err != nil {
		t.Fatal(err)
	}
	equal(t, len(vlans) > 0, true)
	for address, want := range map[string]*int{
		"10.99.99.42/24":     intp(99),
		"10.99.99.42":        intp(99),
		"::ffff:10.99.99.42": intp(99),
		"10.99.98.42/24":     nil,
		"192.168.5.5/24":     nil,
		"2001:db8::1/64":     nil,
		"":                   nil,
		"10.99.99.42/abc":    nil,
		"not an address":     nil,
	} {
		equal(t, vlanOf(address, vlans), want)
	}
}

func TestLoadVLANs(t *testing.T) {
	write := func(text string) string {
		path := filepath.Join(t.TempDir(), "config.json")
		if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
		return path
	}
	vlans, err := LoadVLANs(write(`{"vlans": {"200": {"netbox_prefix": "10.2.0.9/16"}, "30": {"netbox_prefix": "2001:db8::/48"}}, "placement": {}}`))
	if err != nil {
		t.Fatal(err)
	}
	equal(t, len(vlans), 2)
	equal(t, []int{vlans[0].ID, vlans[1].ID}, []int{30, 200}) // lowest first
	equal(t, vlans[1].Prefix.String(), "10.2.0.0/16")         // host bits are dropped
	equal(t, vlanOf("10.2.200.1/16", vlans), intp(200))
	equal(t, vlanOf("2001:db8::5", vlans), intp(30))

	for text, want := range map[string]string{
		`{"vlans": {"99": {"netbox_prefix": 7}}}`:                              "config ",
		`{"vlans": {"99": {}}}`:                                                "bad VLAN entry 99",
		`{"vlans": {"0": {"netbox_prefix": "10.0.0.0/24"}}}`:                   "bad VLAN entry 0",
		`{"vlans": {"4095": {"netbox_prefix": "10.0.0.0/24"}}}`:                "bad VLAN entry 4095",
		`{"vlans": {"test": {"netbox_prefix": "10.0.0.0/24"}}}`:                "bad VLAN entry test",
		`{"vlans": {"99": {"netbox_prefix": "10.0.0.0"}}}`:                     "bad VLAN entry 99: netbox_prefix is not a prefix",
		`{"vlans": {"99": {"netbox_prefix": "10.0.0.0/24"}}, "placement": []}`: "placement must be an object",
		`{"placement": {}}`:                                                    "'vlans' is missing",
		`{"vlans": [`:                                                          "config ",
	} {
		_, err := LoadVLANs(write(text))
		if err == nil {
			t.Fatalf("no error for %s", text)
		}
		contains(t, err.Error(), want)
		contains(t, err.Error(), "config ")
	}
	_, err = LoadVLANs(filepath.Join(t.TempDir(), "missing.json"))
	if err == nil {
		t.Fatal("no error for a missing file")
	}
	contains(t, err.Error(), "missing.json")
}
