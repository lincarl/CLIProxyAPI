package claude

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"github.com/router-for-me/CLIProxyAPI/v8/internal/config"
	"github.com/router-for-me/CLIProxyAPI/v8/internal/misc"
	coreauth "github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/auth"
)

const RefreshExpiryField = "refresh_token_expires_at"

// Credential JSON can be imported verbatim. Keep the provider observation outside
// that JSON and bind it to the credential ID, refresh token and exact UTC deadline.
func expiryRecordPath(dir, id string) string {
	if dir == "" || id == "" {
		return ""
	}
	if runtime.GOOS == "windows" {
		id = strings.ToLower(id)
	}
	digest := sha256.Sum256([]byte(id))
	return filepath.Join(dir, ".claude-refresh-expiry", hex.EncodeToString(digest[:]))
}

func expiryDigest(token, deadline string) [sha256.Size]byte {
	return sha256.Sum256([]byte(deadline + "\x00" + token))
}

func ForgetRefreshExpiry(dir, id string) error {
	if path := expiryRecordPath(dir, id); path != "" {
		if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
	}
	return nil
}

func recordRefreshExpiry(dir, id, token, deadline string) {
	path := expiryRecordPath(dir, id)
	if path == "" || token == "" || deadline == "" {
		return
	}
	digest := expiryDigest(token, deadline)
	// Observation storage is best effort. A missing or mismatched record hides
	// the warning without preventing login or token rotation.
	_ = misc.WriteFileAtomic(path, digest[:], 0600)
}

func (ts *ClaudeTokenStorage) RecordLoginRefreshExpiry(dir, id string) {
	if ts == nil {
		return
	}
	if ts.RefreshTokenExpiresAt == "" {
		_ = ForgetRefreshExpiry(dir, id)
		return
	}
	recordRefreshExpiry(dir, id, ts.RefreshToken, ts.RefreshTokenExpiresAt)
}

func KnownRefreshExpiry(dir string, auth *coreauth.Auth) string {
	deadline := ReadMetadataString(&auth.Metadata, RefreshExpiryField)
	token := ReadMetadataString(&auth.Metadata, "refresh_token")
	if token == "" {
		token = ReadMetadataString(&auth.Metadata, "refreshToken")
	}
	if ts, ok := auth.Storage.(*ClaudeTokenStorage); ok && ts != nil && token == "" {
		token = ts.RefreshToken
	}
	return verifiedRefreshExpiry(dir, auth.ID, token, deadline)
}

func verifiedRefreshExpiry(dir, id, token, deadline string) string {
	if token == "" || len(deadline) == 0 || len(deadline) > len(time.RFC3339Nano) {
		return ""
	}
	expiry, err := time.Parse(time.RFC3339Nano, deadline)
	if err != nil || expiry.IsZero() || expiry.UTC().Format(time.RFC3339Nano) != deadline {
		return ""
	}
	path := expiryRecordPath(dir, id)
	if path == "" {
		return ""
	}
	digest := expiryDigest(token, deadline)
	proof, err := os.ReadFile(path)
	if err != nil || !bytes.Equal(proof, digest[:]) {
		return ""
	}
	return deadline
}

func SetRefreshExpiry(auth *coreauth.Auth, deadline string) {
	SyncMetadataString(&auth.Metadata, RefreshExpiryField, deadline)
	if ts, ok := auth.Storage.(*ClaudeTokenStorage); ok && ts != nil {
		updated := *ts
		updated.RefreshTokenExpiresAt = deadline
		updated.Metadata = auth.Metadata
		auth.Storage = &updated
	}
}

func ApplyRefreshedExpiry(cfg *config.Config, auth *coreauth.Auth, previousToken string, data *ClaudeTokenData) {
	dir := ""
	if cfg != nil {
		dir = cfg.AuthDir
	}
	deadline := data.RefreshTokenExpiresAt
	if deadline == "" {
		deadline = verifiedRefreshExpiry(dir, auth.ID, previousToken, ReadMetadataString(&auth.Metadata, RefreshExpiryField))
	}
	token := data.RefreshToken
	if strings.TrimSpace(token) == "" {
		token = previousToken
	}
	if deadline != "" {
		recordRefreshExpiry(dir, auth.ID, token, deadline)
	}
	SetRefreshExpiry(auth, deadline)
}

func HasSetupTokenMetadata(auth *coreauth.Auth) bool {
	if skip, _ := auth.Metadata["skip_account_profile"].(bool); skip {
		return true
	}
	if isSetup, _ := auth.Metadata["is_setup_token"].(bool); isSetup {
		return true
	}
	if isSetup, _ := auth.Metadata["setup_token"].(bool); isSetup {
		return true
	}
	if kind := strings.ToLower(auth.Attributes["auth_kind"]); kind == "setup_token" || kind == "setup-token" {
		return true
	}
	scopes := strings.ToLower(ReadMetadataString(&auth.Metadata, "scopes"))
	if scopes == "" {
		scopes = strings.ToLower(ReadMetadataString(&auth.Metadata, "scope"))
	}
	if scopes != "" && !strings.Contains(scopes, "user:profile") && !strings.Contains(scopes, "user:office") {
		return true
	}
	return false
}
