package portal

import (
	"fmt"
	"io"
	"net/url"
	"regexp"
	"sort"
	"strconv"
	"strings"

	"github.com/nabbi007/VM-automation-proxmox/internal/github"
)

const mask = "***"

// Secret is a value that must never be shown or logged. Printing it with fmt,
// log, log/slog or encoding/json gives "***". Only Reveal returns the value.
type Secret string

func (Secret) String() string               { return mask }
func (Secret) GoString() string             { return mask }
func (Secret) MarshalText() ([]byte, error) { return []byte(mask), nil }

// Format is used by fmt for every verb, also the ones that are wrong for a
// string ("%d"), where fmt would otherwise print the value itself.
func (Secret) Format(state fmt.State, _ rune) { _, _ = io.WriteString(state, mask) }

// Reveal returns the secret value itself, for the request that needs it.
func (s Secret) Reveal() string { return string(s) }

// Settings is the configuration of the portal, from the environment.
type Settings struct {
	NetBoxURL   Secret // NETBOX_URL
	NetBoxToken Secret // NETBOX_TOKEN
	GitHubToken Secret // GITHUB_TOKEN
	Repo        string // GITHUB_REPOSITORY: owner/repo
	ServerURL   string // GITHUB_SERVER_URL, default https://github.com
	APIURL      string // GITHUB_API_URL, default https://api.github.com
}

// SettingsFromEnv reads the settings with getenv, for example os.Getenv.
func SettingsFromEnv(getenv func(string) string) Settings {
	get := func(name, fallback string) string {
		if value := strings.TrimSpace(getenv(name)); value != "" {
			return value
		}
		return fallback
	}
	return Settings{
		NetBoxURL:   Secret(get("NETBOX_URL", "")),
		NetBoxToken: Secret(get("NETBOX_TOKEN", "")),
		GitHubToken: Secret(get("GITHUB_TOKEN", "")),
		Repo:        get("GITHUB_REPOSITORY", ""),
		ServerURL:   strings.TrimRight(get("GITHUB_SERVER_URL", "https://github.com"), "/"),
		APIURL:      get("GITHUB_API_URL", "https://api.github.com"),
	}
}

// NetBoxReady says whether NETBOX_URL and NETBOX_TOKEN are both set.
func (s Settings) NetBoxReady() bool {
	return s.NetBoxURL != "" && s.NetBoxToken != ""
}

// RepoOK says whether GITHUB_REPOSITORY looks like owner/repo.
func (s Settings) RepoOK() bool {
	return github.ValidRepo(s.Repo)
}

// GitHubReady says whether "Request delete" can open issues.
func (s Settings) GitHubReady() bool {
	return s.GitHubToken != "" && s.RepoOK()
}

// IssueURL is the web address of an issue in the repository, or "".
func (s Settings) IssueURL(number int) string {
	if number <= 0 || !s.RepoOK() {
		return ""
	}
	return s.ServerURL + "/" + s.Repo + "/issues/" + strconv.Itoa(number)
}

// secrets returns the values that must never be shown, longest first: the
// tokens, and the NetBox address with its host name.
func (s Settings) secrets() []string {
	netbox := s.NetBoxURL.Reveal()
	// The address without its last "/" also covers the address with it.
	values := map[string]bool{
		strings.TrimRight(netbox, "/"): true,
		s.NetBoxToken.Reveal():         true,
		s.GitHubToken.Reveal():         true,
	}
	// An error can name the host alone: "lookup netbox.example.org: no such host".
	if parsed, err := url.Parse(netbox); err == nil && len(parsed.Hostname()) >= 4 {
		values[parsed.Host] = true
		values[parsed.Hostname()] = true
	}
	delete(values, "")
	found := make([]string, 0, len(values))
	for value := range values {
		found = append(found, value)
	}
	sort.Slice(found, func(i, j int) bool {
		if len(found[i]) != len(found[j]) {
			return len(found[i]) > len(found[j])
		}
		return found[i] < found[j]
	})
	return found
}

// Token shapes that are removed even when they are not one of the settings.
// The same list as scripts/pr_plan_comment.py.
var (
	ansiRE   = regexp.MustCompile(`\x1b\[[0-9;]*[A-Za-z]`)
	patterns = []struct {
		re   *regexp.Regexp
		with string
	}{
		{regexp.MustCompile(`(?s)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----`), mask},
		// Proxmox API token: USER@REALM!TOKENID=SECRET
		{regexp.MustCompile(`[\w.-]+@[\w.-]+![\w.-]+=[\w-]{8,}`), mask},
		{regexp.MustCompile(`(?i)(authorization\s*[:=]\s*"?)(?:token|bearer|basic)\s+[^\s"]+`), "${1}" + mask},
		// NetBox v2 tokens and 40-hex v1 tokens
		{regexp.MustCompile(`\bnbt_[\w.-]{8,}`), mask},
		{regexp.MustCompile(`\b[0-9a-fA-F]{40}\b`), mask},
		{regexp.MustCompile(`\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,})`), mask},
		{regexp.MustCompile(`\b(?:AKIA|ASIA)[0-9A-Z]{16}\b`), mask},
		{regexp.MustCompile(`(?i)\b([\w-]*(?:password|passwd|secret|token|api_key)[\w-]*\s*[=:]\s*)"[^"\n]+"`), `${1}"` + mask + `"`},
	}
)

// redact removes the secrets, and anything shaped like a token, from text.
func (s Settings) redact(text string) string {
	text = ansiRE.ReplaceAllString(text, "")
	for _, secret := range s.secrets() {
		text = strings.ReplaceAll(text, secret, mask)
	}
	for _, pattern := range patterns {
		text = pattern.re.ReplaceAllString(text, pattern.with)
	}
	return text
}
