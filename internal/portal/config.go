package portal

import (
	"encoding/json"
	"fmt"
	"net/netip"
	"os"
	"sort"
	"strconv"
)

// DefaultConfig is the site settings file that scripts/vm_request.py reads
// too. The portal takes the VLANs and their NetBox prefixes from it.
const DefaultConfig = "scripts/vm_request_config.json"

// VLAN is one VLAN a VM can be in, with the NetBox prefix of its addresses.
type VLAN struct {
	ID     int
	Prefix netip.Prefix
}

// LoadVLANs reads the VLANs from the site settings file, lowest ID first.
func LoadVLANs(path string) ([]VLAN, error) {
	fail := func(why any) ([]VLAN, error) {
		return nil, fmt.Errorf("config %s: %v", path, why)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return fail(err)
	}
	var config struct {
		VLANs map[string]struct {
			Prefix *string `json:"netbox_prefix"`
		} `json:"vlans"`
		Placement json.RawMessage `json:"placement"`
	}
	if err := json.Unmarshal(data, &config); err != nil {
		return fail(err)
	}
	if config.VLANs == nil {
		return fail("'vlans' is missing")
	}
	if len(config.Placement) > 0 && config.Placement[0] != '{' {
		return fail("placement must be an object")
	}
	vlans := make([]VLAN, 0, len(config.VLANs))
	for key, info := range config.VLANs {
		id, err := strconv.Atoi(key)
		if err != nil || id < 1 || id > 4094 || info.Prefix == nil {
			return fail("bad VLAN entry " + key)
		}
		prefix, err := netip.ParsePrefix(*info.Prefix)
		if err != nil {
			return fail("bad VLAN entry " + key + ": netbox_prefix is not a prefix like 10.0.0.0/24")
		}
		vlans = append(vlans, VLAN{ID: id, Prefix: prefix.Masked()})
	}
	sort.Slice(vlans, func(i, j int) bool { return vlans[i].ID < vlans[j].ID })
	return vlans, nil
}

// vlanOf is the VLAN whose prefix holds the address ("10.99.99.42/24"), or nil.
func vlanOf(address string, vlans []VLAN) *int {
	var ip netip.Addr
	if prefix, err := netip.ParsePrefix(address); err == nil {
		ip = prefix.Addr()
	} else if ip, err = netip.ParseAddr(address); err != nil {
		return nil
	}
	ip = ip.Unmap()
	for _, vlan := range vlans {
		if vlan.Prefix.Contains(ip) {
			id := vlan.ID
			return &id
		}
	}
	return nil
}
