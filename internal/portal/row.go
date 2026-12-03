package portal

import (
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/nabbi007/VM-automation-proxmox/internal/netbox"
)

// WarnDays is the yellow window. The same number of days as the warning
// comment on the request issue (scripts/expiry_warning.py, DEFAULT_DAYS).
const WarnDays = 7

const dash = "—"

// The states of a VM, and the colour of its row.
const (
	stateOK      = "ok"      // green: more than WarnDays days left
	stateSoon    = "soon"    // yellow: WarnDays days or fewer
	stateExpired = "expired" // red
	stateUnknown = "unknown" // grey: no valid expiry date
)

// The ticket of a VM that was requested with an issue: GH-<issue number>.
var ticketRE = regexp.MustCompile(`^GH-([1-9][0-9]{0,9})$`)

// Row is one VM, as the portal shows it.
type Row struct {
	ID          int
	Name        string
	Owner       string // "" if not known
	IP          string
	CPU         *int
	RAMMB       *int
	DiskMB      *int
	VLAN        *int
	CreatedAt   string
	ExpiresAt   string
	DaysLeft    *int // nil without a valid expiry date
	State       string
	IssueNumber int    // 0 if the ticket is not GH-<number>
	Ticket      string // the ticket as NetBox has it
	Status      string
	Other       []Field // the other custom fields, by name
}

// Field is one NetBox custom field.
type Field struct {
	Name  string
	Value string
}

// Expired says whether the VM is past its expiry date.
func (r Row) Expired() bool { return r.State == stateExpired }

// stateOf: expired from the day after expires_at on, like the daily expiry job.
func stateOf(daysLeft *int) string {
	switch {
	case daysLeft == nil:
		return stateUnknown
	case *daysLeft < 0:
		return stateExpired
	case *daysLeft <= WarnDays:
		return stateSoon
	}
	return stateOK
}

// text is the value if it is a string with something in it, else "".
func text(value any) string {
	if s, ok := value.(string); ok && strings.TrimSpace(s) != "" {
		return s
	}
	return ""
}

// show is a NetBox value as text, as it is. Nothing and "" are a dash.
func show(value any) string {
	switch v := value.(type) {
	case nil:
		return dash
	case string:
		if v == "" {
			return dash
		}
		return v
	case json.Number:
		return v.String()
	case bool:
		if v {
			return "True"
		}
		return "False"
	}
	data, err := json.Marshal(value)
	if err != nil {
		return dash
	}
	return string(data)
}

// whole is a NetBox number (vcpus can be "2.00" or 2.0) as an int, or nil.
func whole(value any) *int {
	var raw string
	switch v := value.(type) {
	case json.Number:
		raw = v.String()
	case string:
		raw = strings.TrimSpace(v)
	default:
		return nil
	}
	number, err := strconv.ParseFloat(raw, 64)
	if err != nil || math.IsInf(number, 0) || math.IsNaN(number) || number < 0 || number > 1e15 || number != math.Trunc(number) {
		return nil
	}
	n := int(number)
	return &n
}

// parseDate accepts "YYYY-MM-DD" (what Terraform writes) or a full ISO
// datetime, like scripts/netbox_expired_vms.py. The date is at 00:00 UTC.
func parseDate(value any) (time.Time, bool) {
	s, ok := value.(string)
	if !ok {
		return time.Time{}, false
	}
	start := []rune(strings.TrimSpace(s))
	if len(start) > 10 {
		start = start[:10]
	}
	for _, layout := range []string{"2006-01-02", "20060102"} {
		if date, err := time.Parse(layout, string(start)); err == nil {
			return date, true
		}
	}
	return time.Time{}, false
}

// dateOf is the UTC date of t, at 00:00 UTC.
func dateOf(t time.Time) time.Time {
	year, month, day := t.UTC().Date()
	return time.Date(year, month, day, 0, 0, 0, 0, time.UTC)
}

// daysBetween counts the days from one date to another. Both are at 00:00 UTC.
func daysBetween(from, to time.Time) int {
	return int(to.Unix()/86400 - from.Unix()/86400)
}

func object(value any) map[string]any {
	m, _ := value.(map[string]any)
	return m
}

func makeRow(vm netbox.VM, today time.Time, vlans []VLAN) Row {
	id, _ := vm.ID()
	cf := vm.CustomFields()
	row := Row{
		ID:        id,
		Name:      "VM " + strconv.Itoa(id),
		Owner:     text(cf["requester"]),
		CPU:       whole(vm["vcpus"]),
		RAMMB:     whole(vm["memory"]),
		DiskMB:    whole(vm["disk"]),
		CreatedAt: text(cf["created_at"]),
		ExpiresAt: text(cf["expires_at"]),
		Ticket:    show(cf["ticket"]),
	}
	if name := show(vm["name"]); name != dash {
		row.Name = name
	}
	primary := object(vm["primary_ip4"])
	if primary == nil {
		primary = object(vm["primary_ip"])
	}
	row.IP = text(primary["address"])
	row.VLAN = vlanOf(row.IP, vlans)
	if expires, ok := parseDate(cf["expires_at"]); ok {
		days := daysBetween(today, expires)
		row.DaysLeft = &days
	}
	row.State = stateOf(row.DaysLeft)
	if ticket, ok := cf["ticket"].(string); ok {
		if match := ticketRE.FindStringSubmatch(ticket); match != nil {
			row.IssueNumber, _ = strconv.Atoi(match[1])
		}
	}
	if status := object(vm["status"]); status != nil {
		row.Status = text(status["value"])
	} else {
		row.Status = text(vm["status"])
	}
	for name, value := range cf {
		switch name {
		case "requester", "created_at", "expires_at", "ticket":
		default:
			row.Other = append(row.Other, Field{Name: name, Value: show(value)})
		}
	}
	sort.Slice(row.Other, func(i, j int) bool { return row.Other[i].Name < row.Other[j].Name })
	return row
}

// sortRows: soonest expiry first; VMs without a valid date last.
func sortRows(rows []Row) {
	sort.SliceStable(rows, func(i, j int) bool {
		a, b := rows[i], rows[j]
		if (a.DaysLeft == nil) != (b.DaysLeft == nil) {
			return b.DaysLeft == nil
		}
		if a.DaysLeft != nil && *a.DaysLeft != *b.DaysLeft {
			return *a.DaysLeft < *b.DaysLeft
		}
		return a.Name < b.Name
	})
}

// num is a number, or a dash if it is not known.
func num(n *int) string {
	if n == nil {
		return dash
	}
	return strconv.Itoa(*n)
}

// gib shows MiB as GiB. NetBox 4 keeps memory and disk in MiB.
func gib(mb *int) string {
	if mb == nil {
		return dash
	}
	return strconv.FormatFloat(float64(*mb)/1024, 'g', 6, 64) + " GiB"
}

func plural(n int) string {
	if n == 1 {
		return ""
	}
	return "s"
}

func daysText(row Row) string {
	switch {
	case row.DaysLeft == nil:
		return "unknown"
	case *row.DaysLeft < 0:
		n := -*row.DaysLeft
		return fmt.Sprintf("expired %d day%s ago", n, plural(n))
	case *row.DaysLeft == 0:
		return "0 (last day)"
	}
	return strconv.Itoa(*row.DaysLeft)
}

// cell is one markdown table cell, safe to show, like cell() in
// scripts/vm_expiry_issue.py. Values come from NetBox and could hold
// anything. A code span keeps markdown, HTML and @mentions from being
// rendered (so nobody is pinged). Backticks are removed so the span cannot
// be closed early, and "|" is escaped so the table cannot be split.
func cell(value string) string {
	if value == "" {
		return dash
	}
	value = strings.Join(strings.Fields(value), " ")
	value = strings.ReplaceAll(value, "`", "'")
	value = strings.ReplaceAll(value, "|", `\|`)
	return "`" + value + "`"
}
