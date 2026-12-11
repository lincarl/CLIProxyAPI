package management

import (
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/MoeForge/moego/json"
	"github.com/gin-gonic/gin"
	"github.com/router-for-me/CLIProxyAPI/v8/internal/auth/claude"
	"github.com/router-for-me/CLIProxyAPI/v8/internal/config"
	"github.com/router-for-me/CLIProxyAPI/v8/internal/watcher/synthesizer"
	sdkauth "github.com/router-for-me/CLIProxyAPI/v8/sdk/auth"
	coreauth "github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/auth"
)

const fixtureDeadline = "2030-01-02T01:04:05.123456789Z"

func TestPatchClaudeRefreshExpiryOnReplacement(t *testing.T) {
	for _, tc := range []struct {
		name, edit, want string
		status           int
	}{
		{"alias with caller deadline", `"refreshToken":"new","refresh_token_expires_at":"2031-02-03T02:05:06Z"`, "", 200},
		{"legacy alias without typed canonical", `"refreshToken":"new","refresh_token_expires_at":"2031-02-03T02:05:06Z"`, "", 200},
		{"replacement reclassified as Claude", `"type":"claude","refreshToken":"new","refresh_token_expires_at":"2031-02-03T02:05:06Z"`, "", 200},
		{"canonical with caller deadline", `"refresh_token":"new","refresh_token_expires_at":"2031-02-03T02:05:06Z"`, "", 200},
		{"same token", `"refresh_token":"old"`, "", 200},
		{"deadline only", `"refresh_token_expires_at":"2031-02-03T02:05:06Z"`, fixtureDeadline, 400},
		{"nested deadline only", `"refresh_token_expires_at.value":42`, fixtureDeadline, 400},
		{"access only", `"access_token":"edited"`, fixtureDeadline, 200},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			store := sdkauth.NewFileTokenStore()
			store.SetBaseDir(dir)
			manager := coreauth.NewManager(store, nil, nil)
			const name = "claude.json"
			record := &coreauth.Auth{ID: name, FileName: name, Provider: "claude",
				Attributes: map[string]string{"path": filepath.Join(dir, name)},
				Storage:    &claude.ClaudeTokenStorage{RefreshToken: "old", RefreshTokenExpiresAt: fixtureDeadline},
				Metadata:   map[string]any{"email": "fixture@example.invalid", "refresh_token_expires_at": fixtureDeadline},
			}
			if tc.name == "replacement reclassified as Claude" {
				record.Provider = "xai"
				record.Storage = nil
				record.Metadata["type"] = "xai"
			}
			if tc.name == "legacy alias without typed canonical" {
				record.Storage = nil
				record.Metadata["type"] = "claude"
				record.Metadata["refreshToken"] = "old"
			}
			registerAuthForLookupTest(t, manager, record)
			h := NewHandlerWithoutConfigFilePath(&config.Config{AuthDir: dir}, manager)
			for attempt := 1; attempt <= 2; attempt++ {
				rec := httptest.NewRecorder()
				c, _ := gin.CreateTestContext(rec)
				c.Set(ConfigV8ContextKey, true)
				c.Request = httptest.NewRequest(http.MethodPatch, "/v8/management/credentials/fields", strings.NewReader(`{"name":"claude.json",`+tc.edit+`}`))
				h.PatchAuthFileFields(c)
				if rec.Code != tc.status {
					t.Errorf("attempt %d status %d, want %d", attempt, rec.Code, tc.status)
				}
				current, _ := manager.GetByID(name)
				ts, _ := current.Storage.(*claude.ClaudeTokenStorage)
				value, known := current.Metadata["refresh_token_expires_at"]
				if known != (tc.want != "") || known && value != tc.want || ts != nil && ts.RefreshTokenExpiresAt != tc.want {
					t.Errorf("attempt %d retained incorrect runtime or typed deadline", attempt)
				}
				restarted := coreauth.NewManager(store, nil, nil)
				if err := restarted.Load(t.Context()); err != nil {
					t.Fatal(err)
				}
				saved, ok := restarted.GetByID(name)
				if !ok {
					t.Fatal("missing saved credential")
				}
				value, present := saved.Metadata["refresh_token_expires_at"]
				if present != (tc.want != "") || present && value != tc.want {
					t.Errorf("attempt %d saved deadline = %v, want %q", attempt, value, tc.want)
				}
				if tc.name == "alias with caller deadline" && (saved.Metadata["refreshToken"] != "new" || saved.Metadata["refresh_token"] != "old") {
					t.Fatal("alias or stored canonical token changed")
				}
			}
		})
	}
}

func TestCredentialListClaudeRefreshExpiryAfterLoad(t *testing.T) {
	dir := t.TempDir()
	cfg := &config.Config{AuthDir: dir}
	store := sdkauth.NewFileTokenStore()
	store.SetBaseDir(dir)
	h := NewHandlerWithoutConfigFilePath(cfg, coreauth.NewManager(store, nil, nil))
	h.tokenStore = store
	const name = "claude.json"
	storage := &claude.ClaudeTokenStorage{RefreshToken: "private-fixture-marker", AccessToken: "access-fixture", RefreshTokenExpiresAt: fixtureDeadline}
	record := &coreauth.Auth{ID: name, FileName: name, Provider: "claude", Storage: storage, Metadata: map[string]any{"refresh_token_expires_at": fixtureDeadline}}
	path, err := h.saveTokenRecord(t.Context(), record)
	if err != nil {
		t.Fatal(err)
	}
	original, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	check := func(label string, manager *coreauth.Manager, want string) {
		t.Helper()
		handler := NewHandlerWithoutConfigFilePath(cfg, manager)
		for _, route := range []string{"/v8/management/credentials", "/v8/management/credentials?page=1&page_size=1", "/v0/management/auth-files"} {
			rec := httptest.NewRecorder()
			c, _ := gin.CreateTestContext(rec)
			v8 := strings.HasPrefix(route, "/v8/")
			c.Set(ConfigV8ContextKey, v8)
			c.Request = httptest.NewRequest(http.MethodGet, route, nil)
			handler.ListAuthFiles(c)
			var resp struct {
				Files []map[string]any `json:"files"`
			}
			if rec.Code != 200 || json.Unmarshal(rec.Body.Bytes(), &resp) != nil || len(resp.Files) != 1 || resp.Files[0]["name"] != name {
				t.Fatalf("%s %s missing credential", label, route)
			}
			deadline, present := resp.Files[0]["refresh_token_expires_at"]
			if present != (v8 && want != "") || present && deadline != want || strings.Contains(rec.Body.String(), "private-fixture-marker") {
				t.Errorf("%s %s unexpected deadline %v or secret in list", label, route, deadline)
			}
		}
	}
	restarted := coreauth.NewManager(store, nil, nil)
	if err := restarted.Load(t.Context()); err != nil {
		t.Fatal(err)
	}
	check("restart", restarted, fixtureDeadline)
	check("disk fallback", nil, "")
	var file map[string]any
	if err := json.Unmarshal(original, &file); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, key string
		value     any
		want      string
	}{
		{"original", "", "", fixtureDeadline},
		{"edited date", "refresh_token_expires_at", "2031-01-02T01:04:05Z", ""},
		{"replaced token", "refresh_token", "replacement", ""},
		{"disabled", "disabled", true, ""},
		{"api key behind runtime oauth kind", "auth_kind", "apikey", ""},
		{"setup token", "is_setup_token", true, ""},
		{"other provider", "type", "xai", ""},
		{"runtime only", "", "", ""},
	} {
		metadata := make(map[string]any)
		for k, v := range file {
			metadata[k] = v
		}
		if tc.key != "" {
			metadata[tc.key] = tc.value
		}
		data, err := json.Marshal(metadata)
		if err != nil {
			t.Fatal(err)
		}
		records, err := synthesizer.SynthesizeAuthFile(&synthesizer.SynthesisContext{AuthDir: dir, Config: cfg}, path, data)
		if err != nil || len(records) != 1 {
			t.Fatalf("synthesizing %s: %v", tc.name, err)
		}
		if tc.name == "runtime only" {
			records[0].Attributes["runtime_only"] = "true"
		}
		watched := coreauth.NewManager(nil, nil, nil)
		registerAuthForLookupTest(t, watched, records[0])
		check("watch "+tc.name, watched, tc.want)
	}
	if err := h.writeAuthFileV8(t.Context(), name, original); err != nil {
		t.Fatal(err)
	}
	check("import identical bytes", h.authManager, "")
	if err := restarted.Load(t.Context()); err != nil {
		t.Fatal(err)
	}
	check("restart after import", restarted, "")
}
