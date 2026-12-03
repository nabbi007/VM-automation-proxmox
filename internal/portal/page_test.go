package portal

import (
	"html"
	"strconv"
	"strings"
)

// page is the parts of a portal page the tests look at: table rows, the
// details list, forms and links.
type page struct {
	rows     []*pageRow
	details  map[string]string
	forms    []*pageForm
	options  []string
	selected []string
	checked  []string
	ids      map[string]string
	headers  []string // the <th> cells

	th      *strings.Builder
	row     *pageRow
	cell    *strings.Builder
	dt      *strings.Builder
	dd      *strings.Builder
	lastDT  string
	id      string
	idText  *strings.Builder
	problem string
}

type pageRow struct {
	vm      int
	class   string
	cells   []string
	links   []string
	buttons []string
}

type pageForm struct {
	method string
	action string
	inputs map[string]string
}

// clean makes one space of every run of white space, and none at the ends.
func clean(text string) string {
	return strings.Join(strings.Fields(text), " ")
}

// parsePage reads the HTML of a portal page. It knows the HTML that
// html/template writes from the portal's own templates, not all of HTML.
func parsePage(text string) *page {
	p := &page{details: map[string]string{}, ids: map[string]string{}}
	for text != "" {
		if text[0] != '<' {
			end := strings.IndexByte(text, '<')
			if end < 0 {
				end = len(text)
			}
			p.data(html.UnescapeString(text[:end]))
			text = text[end:]
			continue
		}
		if strings.HasPrefix(text, "<!--") {
			end := strings.Index(text, "-->")
			if end < 0 {
				p.problem = "a comment does not end"
				return p
			}
			text = text[end+3:]
			continue
		}
		end := tagEnd(text)
		if end < 0 {
			p.problem = "a tag does not end"
			return p
		}
		tag := text[1:end]
		text = text[end+1:]
		switch {
		case strings.HasPrefix(tag, "!"): // <!doctype html>
		case strings.HasPrefix(tag, "/"):
			p.endTag(strings.ToLower(strings.TrimSpace(tag[1:])))
		default:
			name, attrs := parseTag(tag)
			p.startTag(name, attrs)
		}
	}
	return p
}

// tagEnd is where the ">" of the tag at the start of text is. A ">" inside
// a quoted attribute value does not count.
func tagEnd(text string) int {
	quote := byte(0)
	for i := 1; i < len(text); i++ {
		switch c := text[i]; {
		case quote != 0:
			if c == quote {
				quote = 0
			}
		case c == '"' || c == '\'':
			quote = c
		case c == '>':
			return i
		}
	}
	return -1
}

// parseTag reads `name attr="value" attr` into the name and the attributes.
// An attribute without a value is there with the value "".
func parseTag(tag string) (string, map[string]string) {
	attrs := map[string]string{}
	tag = strings.TrimSuffix(strings.TrimSpace(tag), "/")
	end := strings.IndexAny(tag, " \t\r\n")
	if end < 0 {
		return strings.ToLower(tag), attrs
	}
	name, rest := strings.ToLower(tag[:end]), tag[end:]
	for {
		rest = strings.TrimLeft(rest, " \t\r\n")
		if rest == "" {
			return name, attrs
		}
		end := strings.IndexAny(rest, "= \t\r\n")
		if end < 0 {
			attrs[strings.ToLower(rest)] = ""
			return name, attrs
		}
		attr := strings.ToLower(rest[:end])
		rest = rest[end:]
		if !strings.HasPrefix(rest, "=") {
			attrs[attr] = ""
			continue
		}
		rest = rest[1:]
		value := ""
		if rest != "" && (rest[0] == '"' || rest[0] == '\'') {
			closing := strings.IndexByte(rest[1:], rest[0])
			if closing < 0 {
				closing = len(rest) - 1
			}
			value, rest = rest[1:1+closing], rest[min(closing+2, len(rest)):]
		} else {
			closing := strings.IndexAny(rest, " \t\r\n")
			if closing < 0 {
				closing = len(rest)
			}
			value, rest = rest[:closing], rest[closing:]
		}
		attrs[attr] = html.UnescapeString(value)
	}
}

func (p *page) startTag(tag string, a map[string]string) {
	_, isRow := a["data-vm"]
	switch {
	case tag == "tr" && isRow:
		vm, _ := strconv.Atoi(a["data-vm"])
		p.row = &pageRow{vm: vm, class: a["class"]}
	case tag == "td" && p.row != nil:
		p.cell = &strings.Builder{}
	case tag == "a" && p.row != nil:
		p.row.links = append(p.row.links, a["href"])
	case tag == "button" && p.row != nil:
		p.row.buttons = append(p.row.buttons, a["class"])
	case tag == "th":
		p.th = &strings.Builder{}
	case tag == "dt":
		p.dt = &strings.Builder{}
	case tag == "dd":
		p.dd = &strings.Builder{}
	case tag == "form":
		p.forms = append(p.forms, &pageForm{method: a["method"], action: a["action"], inputs: map[string]string{}})
	case tag == "input" && len(p.forms) > 0:
		p.forms[len(p.forms)-1].inputs[a["name"]] = a["value"]
		if _, ok := a["checked"]; ok {
			p.checked = append(p.checked, a["name"])
		}
	case tag == "option":
		if _, ok := a["selected"]; ok {
			p.selected = append(p.selected, a["value"])
		}
		p.options = append(p.options, a["value"])
	}
	if id, ok := a["id"]; ok && p.idText == nil {
		p.id, p.idText = id, &strings.Builder{}
	}
}

func (p *page) endTag(tag string) {
	switch {
	case tag == "td" && p.row != nil && p.cell != nil:
		p.row.cells = append(p.row.cells, clean(p.cell.String()))
		p.cell = nil
	case tag == "tr" && p.row != nil:
		p.rows = append(p.rows, p.row)
		p.row = nil
	case tag == "th" && p.th != nil:
		p.headers = append(p.headers, clean(p.th.String()))
		p.th = nil
	case tag == "dt" && p.dt != nil:
		p.lastDT = clean(p.dt.String())
		p.dt = nil
	case tag == "dd" && p.dd != nil:
		p.details[p.lastDT] = clean(p.dd.String())
		p.dd = nil
	}
	if p.idText != nil && (tag == "p" || tag == "table" || tag == "dl" || tag == "td") {
		if _, ok := p.ids[p.id]; !ok {
			p.ids[p.id] = clean(p.idText.String())
		}
		p.idText = nil
	}
}

func (p *page) data(text string) {
	for _, part := range []*strings.Builder{p.cell, p.th, p.dt, p.dd, p.idText} {
		if part != nil {
			part.WriteString(text)
		}
	}
}

// vms returns the NetBox IDs of the rows, in the order of the table.
func (p *page) vms() []int {
	ids := []int{}
	for _, row := range p.rows {
		ids = append(ids, row.vm)
	}
	return ids
}

// find returns the row of a VM, or nil.
func (p *page) find(vm int) *pageRow {
	for _, row := range p.rows {
		if row.vm == vm {
			return row
		}
	}
	return nil
}

var columns = []string{"VM", "Owner", "IP", "CPU", "RAM", "Disk", "VLAN", "Created", "Expires", "Days left", "Request", "Action"}

// byColumn returns the cells of a row by the name of their column.
func (r *pageRow) byColumn() map[string]string {
	cells := map[string]string{}
	if len(r.cells) != len(columns) {
		return map[string]string{"": "the row has " + strconv.Itoa(len(r.cells)) + " cells"}
	}
	for i, name := range columns {
		cells[name] = r.cells[i]
	}
	return cells
}
