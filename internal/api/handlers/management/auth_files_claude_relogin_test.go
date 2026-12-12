package management

import (
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/MoeForge/moego/json"
)

func TestClaudeReloginAfterSetupToken(t *testing.T) {
	deadline := time.Now().UTC().Add(48 * time.Hour).Format(time.RFC3339)
	for key, value := range map[string]any{
		"skip_account_profile": true,
		"is_setup_token":       true,
		"setup_token":          true,
		"auth_kind":            "setup-token",
		"scope":                "user:inference",
		"scopes":               "user:inference",
	} {
		t.Run(key, func(t *testing.T) {
			dir := t.TempDir()
			data, err := json.Marshal(map[string]any{
				"type": "claude", "email": "fixture@example.invalid", "access_token": "old-setup",
				"note": "team", "prefix": "shared", key: value,
			})
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(dir, "claude.json"), data, 0600); err != nil {
				t.Fatal(err)
			}
			h := newExpiryFileHandler(t, dir)
			saveExpiryLogin(t, h, "new-oauth", deadline)
			checkListedExpiry(t, h, deadline)
			reloaded := newExpiryFileHandler(t, dir)
			checkListedExpiry(t, reloaded, deadline)
			a, ok := reloaded.authManager.GetByID("claude.json")
			if !ok || a.Metadata["note"] != "team" || a.Metadata["prefix"] != "shared" {
				t.Error("re-login lost operator settings")
			}
		})
	}
}
