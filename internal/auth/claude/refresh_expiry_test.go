package claude

import (
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/MoeForge/moego/ojson"
	"github.com/router-for-me/CLIProxyAPI/v8/internal/config"
	coreauth "github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/auth"
)

func TestClaudeRefreshExpiryFromTokenResponse(t *testing.T) {
	for _, tc := range []struct{ name, raw, want string }{
		{"number", `86401`, "2000-01-02T00:00:01Z"},
		{"string", `"172800"`, "2000-01-03T00:00:00Z"},
		{"zero-padded string", `"00000000001"`, "2000-01-01T00:00:01Z"},
		{"over one year", `31622401`, "2001-01-01T00:00:01Z"},
		{"largest duration", `"9223372036"`, "2292-04-10T23:47:16Z"},
		{"duration overflow", `9223372037`, ""},
		{"integer overflow", `18446744073709551616`, ""},
		{"absent", "", ""},
		{"zero", `0`, ""},
		{"null", `null`, ""},
		{"negative", `-1`, ""},
		{"fractional", `1.5`, ""},
		{"object", `{"secret":"fixture"}`, ""},
		{"malformed string", `"bad"`, ""},
		{"too many digits", `"` + strings.Repeat("9", 1000) + `"`, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				time.Sleep(123456789 * time.Nanosecond)
				wantDeadline := strings.Replace(tc.want, "Z", ".123456789Z", 1)
				body := `{"access_token":"access-fixture","refresh_token":"rotated-fixture","expires_in":7200`
				if tc.raw != "" {
					body += `,"refresh_token_expires_in":` + tc.raw
				}
				body += `}`
				var requests []string
				auth := &ClaudeAuth{httpClient: &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
					requests = append(requests, r.Method+" "+r.URL.String())
					switch r.URL.String() {
					case TokenURL:
						return jsonResponse(r, body), nil
					case ProfileURL:
						return jsonResponse(r, `{"account":{"uuid":"fixture"}}`), nil
					case RolesURL:
						return jsonResponse(r, `{}`), nil
					}
					t.Fatalf("unexpected OAuth request %s", r.URL)
					return nil, nil
				})}}
				bundle, err := auth.ExchangeCodeForTokens(t.Context(), "fixture-code", "fixture-state", &PKCECodes{CodeVerifier: "fixture-verifier"})
				if err != nil {
					t.Fatal(err)
				}
				storage := auth.CreateTokenStorage(bundle)
				file := filepath.Join(t.TempDir(), "claude.json")
				if err := storage.SaveTokenToFile(file); err != nil {
					t.Fatal(err)
				}
				data, err := os.ReadFile(file)
				if err != nil {
					t.Fatal(err)
				}
				field := ojson.GetBytes(data, "refresh_token_expires_at")
				if field.Exists() != (wantDeadline != "") || field.String() != wantDeadline {
					t.Errorf("saved deadline = %q, want %q", field.String(), wantDeadline)
				}
				if ojson.GetBytes(data, "refresh_token").String() != "rotated-fixture" {
					t.Fatal("rotated refresh token was lost")
				}
				td, err := auth.RefreshTokens(t.Context(), "previous-fixture")
				if err != nil {
					t.Fatal(err)
				}
				if td.RefreshTokenExpiresAt != wantDeadline {
					t.Errorf("refresh deadline = %q, want %q", td.RefreshTokenExpiresAt, wantDeadline)
				}
				cfg := &config.Config{AuthDir: filepath.Dir(file)}
				entry := &coreauth.Auth{ID: "claude.json", Provider: "claude", Metadata: map[string]any{"refresh_token": "previous-fixture"}}
				const previousDeadline = "2002-03-04T05:06:07Z"
				ApplyRefreshedExpiry(cfg, entry, "previous-fixture", &ClaudeTokenData{RefreshToken: "previous-fixture", RefreshTokenExpiresAt: previousDeadline})
				if got := KnownRefreshExpiry(cfg.AuthDir, entry); got != previousDeadline {
					t.Fatalf("previous provider deadline = %q", got)
				}
				ApplyRefreshedExpiry(cfg, entry, "previous-fixture", td)
				entry.Metadata["refresh_token"] = td.RefreshToken
				expected := wantDeadline
				if tc.raw == "" {
					expected = previousDeadline
				}
				if got := KnownRefreshExpiry(cfg.AuthDir, entry); got != expected {
					t.Errorf("deadline after rotation = %q, want %q", got, expected)
				}
				if got := strings.Join(requests, "\n"); got != strings.Join([]string{"POST " + TokenURL, "GET " + ProfileURL, "GET " + RolesURL, "POST " + RefreshTokenURL, "GET " + ProfileURL}, "\n") {
					t.Errorf("unexpected OAuth requests: %s", got)
				}
			})
		})
	}
}
