package claude

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/router-for-me/CLIProxyAPI/v8/internal/config"
	"github.com/router-for-me/CLIProxyAPI/v8/internal/misc"
	coreauth "github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/auth"
	log "github.com/sirupsen/logrus"
)

const RefreshExpiryField = "refresh_token_expires_at"
const RefreshExpiryProofField = "claude_refresh_expiry_proof"

var warnExpiryKeyCreation = sync.OnceFunc(func() {
	log.Warn("Could not create the Claude sign-in deadline signing key. Sign-in reminders need a verified deadline.")
})

// The installation key is never replaced. A discarded or failed credential save
// therefore cannot invalidate another login's proof.
func expiryKey(dir string, create bool) []byte {
	if dir == "" {
		return nil
	}
	path := filepath.Join(dir, ".claude-refresh-expiry", "signing-key")
	key, err := os.ReadFile(path)
	if create && errors.Is(err, os.ErrNotExist) {
		key = make([]byte, sha256.Size)
		rand.Read(key)
		staged := filepath.Join(filepath.Dir(path), ".key-"+rand.Text())
		if errWrite := misc.WriteFileAtomic(staged, key, 0600); errWrite != nil {
			warnExpiryKeyCreation()
			return nil
		}
		defer func() {
			if errRemove := os.Remove(staged); errRemove != nil && !errors.Is(errRemove, os.ErrNotExist) {
				log.Warn("failed to remove staged Claude expiry signing key")
			}
		}()
		if errLink := os.Link(staged, path); errLink == nil {
			return key
		} else if !errors.Is(errLink, os.ErrExist) {
			warnExpiryKeyCreation()
			return nil
		}
		key, err = os.ReadFile(path)
	}
	if err != nil || len(key) != sha256.Size {
		return nil
	}
	return key
}

func refreshExpiryProof(key []byte, id, token, deadline string) string {
	if len(key) == 0 || id == "" || token == "" || deadline == "" {
		return ""
	}
	if runtime.GOOS == "windows" {
		id = strings.ToLower(id)
	}
	mac := hmac.New(sha256.New, key)
	mac.Write([]byte(id + "\x00" + deadline + "\x00" + token))
	return hex.EncodeToString(mac.Sum(nil))
}

func (ts *ClaudeTokenStorage) PrepareLoginRefreshExpiry(dir string, auth *coreauth.Auth) {
	if ts != nil {
		setObservedRefreshExpiry(dir, auth, ts.RefreshToken, ts.RefreshTokenExpiresAt)
	}
}

func expiryRefreshToken(auth *coreauth.Auth) string {
	claudeDevicePoolMu.Lock()
	defer claudeDevicePoolMu.Unlock()
	rawToken, present := auth.Metadata["refresh_token"]
	token, _ := rawToken.(string)
	if !present {
		if ts, ok := auth.Storage.(*ClaudeTokenStorage); ok && ts != nil {
			token = ts.RefreshToken
		}
	} else if token == "" {
		return ""
	}
	if raw, ok := auth.Metadata["refreshToken"]; ok {
		alias, ok := raw.(string)
		if !ok || (token != "" && alias != "" && alias != token) {
			return ""
		}
		if token == "" {
			return alias
		}
	}
	return token
}

func KnownRefreshExpiry(dir string, auth *coreauth.Auth) string {
	deadline := ReadMetadataString(&auth.Metadata, RefreshExpiryField)
	proof := ReadMetadataString(&auth.Metadata, RefreshExpiryProofField)
	if len(deadline) == 0 || len(deadline) > len(time.RFC3339Nano) || len(proof) != hex.EncodedLen(sha256.Size) {
		return ""
	}
	expiry, err := time.Parse(time.RFC3339Nano, deadline)
	if err != nil || expiry.IsZero() || expiry.UTC().Format(time.RFC3339Nano) != deadline {
		return ""
	}
	expected := refreshExpiryProof(expiryKey(dir, false), auth.ID, expiryRefreshToken(auth), deadline)
	if !hmac.Equal([]byte(expected), []byte(proof)) {
		return ""
	}
	return deadline
}

func setObservedRefreshExpiry(dir string, auth *coreauth.Auth, token, deadline string) {
	proof := ""
	if token != "" && deadline != "" {
		proof = refreshExpiryProof(expiryKey(dir, true), auth.ID, token, deadline)
	}
	if proof == "" {
		deadline = ""
	}
	SyncMetadataString(&auth.Metadata, RefreshExpiryProofField, proof)
	SyncMetadataString(&auth.Metadata, RefreshExpiryField, deadline)
	if ts, ok := auth.Storage.(*ClaudeTokenStorage); ok && ts != nil {
		updated := *ts
		updated.RefreshTokenExpiresAt = deadline
		updated.Metadata = auth.Metadata
		auth.Storage = &updated
	}
}

func ClearRefreshExpiry(auth *coreauth.Auth) {
	setObservedRefreshExpiry("", auth, "", "")
}

func ApplyRefreshedExpiry(cfg *config.Config, auth *coreauth.Auth, previousToken string, data *ClaudeTokenData) {
	dir := ""
	if cfg != nil {
		dir = cfg.AuthDir
	}
	deadline := data.RefreshTokenExpiresAt
	if deadline == "" && !data.refreshLifetimePresent {
		deadline = KnownRefreshExpiry(dir, auth)
	}
	token := data.RefreshToken
	if strings.TrimSpace(token) == "" {
		token = previousToken
	}
	setObservedRefreshExpiry(dir, auth, token, deadline)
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
