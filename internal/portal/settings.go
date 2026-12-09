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

type Secret string

func (Secret) String() string               { return mask }
func (Secret) GoString() string             { return mask }
func (Secret) MarshalText() ([]byte, error) { return []byte(mask), nil }

func (Secret) Format(state fmt.State, _ rune) { _, _ = io.WriteString(state, mask) }

func (s Secret) Reveal() string { return string(s) }

type Settings struct {
	NetBoxURL   Secret
	NetBoxToken Secret
	GitHubToken Secret
	Repo        string
	ServerURL   string
	APIURL      string
}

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

func (s Settings) NetBoxReady() bool {
	return s.NetBoxURL != "" && s.NetBoxToken != ""
}

func (s Settings) RepoOK() bool {
	return github.ValidRepo(s.Repo)
}

func (s Settings) GitHubReady() bool {
	return s.GitHubToken != "" && s.RepoOK()
}

func (s Settings) IssueURL(number int) string {
	if number <= 0 || !s.RepoOK() {
		return ""
	}
	return s.ServerURL + "/" + s.Repo + "/issues/" + strconv.Itoa(number)
}

func (s Settings) secrets() []string {
	netbox := s.NetBoxURL.Reveal()
	values := map[string]bool{
		strings.TrimRight(netbox, "/"): true,
		s.NetBoxToken.Reveal():         true,
		s.GitHubToken.Reveal():         true,
	}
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

var (
	ansiRE   = regexp.MustCompile(`\x1b\[[0-9;]*[A-Za-z]`)
	patterns = []struct {
		re   *regexp.Regexp
		with string
	}{
		{regexp.MustCompile(`(?s)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----`), mask},
		{regexp.MustCompile(`[\w.-]+@[\w.-]+![\w.-]+=[\w-]{8,}`), mask},
		{regexp.MustCompile(`(?i)(authorization\s*[:=]\s*"?)(?:token|bearer|basic)\s+[^\s"]+`), "${1}" + mask},
		{regexp.MustCompile(`\bnbt_[\w.-]{8,}`), mask},
		{regexp.MustCompile(`\b[0-9a-fA-F]{40}\b`), mask},
		{regexp.MustCompile(`\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,})`), mask},
		{regexp.MustCompile(`\b(?:AKIA|ASIA)[0-9A-Z]{16}\b`), mask},
		{regexp.MustCompile(`(?i)\b([\w-]*(?:password|passwd|secret|token|api_key)[\w-]*\s*[=:]\s*)"[^"\n]+"`), `${1}"` + mask + `"`},
	}
)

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
