package management

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/router-for-me/CLIProxyAPI/v8/internal/logging"
	coreauth "github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/auth"
)

func TestClaudeUploadReplacesQuotaOwner(t *testing.T) {
	for _, key := range []string{"account_uuid", "accountUuid"} {
		t.Run(key, func(t *testing.T) {
			h := newExpiryFileHandler(t, t.TempDir())
			m := h.authManager
			m.SetSelector(&coreauth.EarliestResetSelector{})
			const name = "claude.json"
			upload := func(id string) *coreauth.Auth {
				t.Helper()
				rec := httptest.NewRecorder()
				c, _ := gin.CreateTestContext(rec)
				c.Set(ConfigV8ContextKey, true)
				c.Request = httptest.NewRequest(http.MethodPost, "/v8/management/credentials?name="+name, strings.NewReader(
					`{"type":"claude","email":"same@example.invalid","access_token":"access-`+id+`","`+key+`":"`+id+`"}`))
				h.UploadAuthFileV8(c)
				a, ok := m.GetByID(name)
				if rec.Code != http.StatusOK || !ok || a.Metadata[key] != id {
					t.Fatalf("upload %s failed, HTTP %d", id, rec.Code)
				}
				return a
			}
			first := upload("first")
			ctx := logging.WithResponseHeadersHolder(t.Context())
			logging.SetResponseHeaders(ctx, http.Header{"Anthropic-Ratelimit-Unified-5h-Status": {"rejected"}})
			m.MarkResult(ctx, coreauth.Result{AuthID: name, Provider: "claude", Model: "claude-weekly", Success: true, RegistrationEpoch: first.RegistrationEpoch, CredentialVersion: first.CredentialVersion})
			if m.IsAuthAvailableForModel(upload("first"), "claude-weekly", time.Now()) {
				t.Fatal("same owner lost the five-hour rejection")
			}
			if !m.IsAuthAvailableForModel(upload("second"), "claude-weekly", time.Now()) {
				t.Fatal("replacement inherited the previous account's five-hour rejection")
			}
		})
	}
}
