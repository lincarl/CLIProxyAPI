package auth

import (
	"context"
	"strings"
	"time"

	"github.com/router-for-me/CLIProxyAPI/v8/internal/logging"
)

type routingQuotaDispatchKey struct{}
type routingQuotaDispatch struct {
	authID, model     string
	credentialVersion uint64
	claudeOwner       string
	started           time.Time
}

// Capture the selected upstream before execution. An alias-only reload can keep
// the credential version unchanged while moving its public route to another pool.
// This context value is internal accounting metadata; it never enters a payload.
func withDispatchedRoutingQuotaModel(ctx context.Context, auth *Auth, model string) context.Context {
	if auth == nil {
		return ctx
	}
	if ctx == nil {
		ctx = context.Background()
	}
	dispatch := routingQuotaDispatch{authID: auth.ID, model: model, credentialVersion: auth.CredentialVersion}
	if strings.EqualFold(auth.Provider, "claude") {
		dispatch.claudeOwner = claudeQuotaOwner(auth)
		dispatch.started = time.Now()
	}
	return context.WithValue(ctx, routingQuotaDispatchKey{}, dispatch)
}

func claudeQuotaOwner(auth *Auth) string {
	email, id := routingQuotaIdentity(auth)
	if id != "" {
		return "id:" + id
	}
	if email != "" {
		return "email:" + strings.ToLower(email)
	}
	return ""
}

// Renewal invalidates the execution result for health and cooldowns. Only
// timestamped quota headers from the same account can still inform routing.
func (m *Manager) retainRenewedClaudeQuota(ctx context.Context, result Result, auth *Auth, now time.Time) bool {
	if result.SkipQuotaObservation || result.OperatorVerify || !strings.EqualFold(result.Provider, "claude") || !strings.EqualFold(auth.Provider, "claude") ||
		result.RegistrationEpoch == 0 || result.RegistrationEpoch != auth.RegistrationEpoch ||
		result.CredentialVersion == 0 || result.CredentialVersion >= auth.CredentialVersion {
		return false
	}
	dispatch, ok := ctx.Value(routingQuotaDispatchKey{}).(routingQuotaDispatch)
	if !ok || dispatch.authID != auth.ID || dispatch.credentialVersion != result.CredentialVersion || !dispatch.started.After(auth.Quota.routingResetAt) {
		return false
	}
	if dispatch.claudeOwner == "" || dispatch.claudeOwner != claudeQuotaOwner(auth) {
		if result.RefreshToken == "" || result.RefreshToken != authRefreshToken(auth) {
			return false
		}
	}
	scope, route := "", ""
	if cfg := m.runtimeConfigSnapshot(); cfg != nil && cfg.Claude.ModelLevelCooling && !result.CredentialScope {
		scope, route = canonicalModelKey(dispatch.model), canonicalModelKey(result.RouteModel)
	}
	verified := nativeQuotaVerifiedAt(auth, claudeSharedVerifyKey+scope, dispatch.model)
	headers, receipts := logging.GetResponseHeaderObservations(ctx)
	at := quotaHeaderObservationTime("claude", headers, receipts, time.Time{})
	if !dispatch.started.After(verified) || !at.After(verified) || at.After(now) {
		return false
	}
	return auth.Quota.retainRoutingScope("claude", headers, at, scope, route)
}

func routingQuotaFromOldOwner(ctx context.Context, result Result, auth *Auth) bool {
	version := result.CredentialVersion
	if dispatched, ok := ctx.Value(routingQuotaDispatchKey{}).(routingQuotaDispatch); ok && dispatched.authID == auth.ID {
		version = dispatched.credentialVersion
	}
	return version > 0 && version < auth.quotaOwnerVersion
}
