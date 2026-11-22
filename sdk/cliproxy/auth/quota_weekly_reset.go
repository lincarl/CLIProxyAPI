package auth

import (
	"strings"
	"time"
)

const claudeWeeklyResetSignal = "Anthropic-Ratelimit-Unified-7d-Reset"

// claudeAccountIdentity is the account a Claude credential belonged to when it was observed.
type claudeAccountIdentity struct {
	accountUUID string
	email       string
}

func claudeAccountIdentityOf(auth *Auth) claudeAccountIdentity {
	accountUUID := authMetadataString(auth, "account_uuid")
	if accountUUID == "" {
		accountUUID = authMetadataString(auth, "accountUuid")
	}
	return claudeAccountIdentity{accountUUID: accountUUID, email: strings.ToLower(authMetadataString(auth, "email"))}
}

// conflicts reports a different account. A field missing on either side cannot tell,
// because account details may be filled in after the first answer.
func (id claudeAccountIdentity) conflicts(other claudeAccountIdentity) bool {
	return (id.accountUUID != "" && other.accountUUID != "" && id.accountUUID != other.accountUUID) ||
		(id.email != "" && other.email != "" && id.email != other.email)
}

// retainedWeeklyReset is the weekly reset an accepted Claude observation reported, with the
// time of that observation and the account it came from.
type retainedWeeklyReset struct {
	value      string
	observedAt time.Time
	identity   claudeAccountIdentity
}

// retainClaudeWeeklyReset records the weekly reset of the snapshot just accepted. An answer
// without a parseable weekly reset leaves the retained one, and its age, unchanged.
func (q *QuotaState) retainClaudeWeeklyReset(provider string, identity claudeAccountIdentity) {
	if q == nil || !strings.EqualFold(strings.TrimSpace(provider), "claude") || q.ObservedAt.Before(q.weeklyReset.observedAt) {
		return
	}
	raw := quotaSignalValue(q.Signals, claudeWeeklyResetSignal)
	if raw == "" {
		return
	}
	if _, ok := parseQuotaResetTime(raw); !ok {
		return
	}
	q.weeklyReset = retainedWeeklyReset{value: raw, observedAt: q.ObservedAt, identity: identity}
}
