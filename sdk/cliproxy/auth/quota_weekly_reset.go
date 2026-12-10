package auth

import (
	"context"
	"net/http"
	"strings"
	"time"

	internallogging "github.com/router-for-me/CLIProxyAPI/v8/internal/logging"
)

const claudeWeeklyResetSignal = "Anthropic-Ratelimit-Unified-7d-Reset"

func isClaudeProvider(provider string) bool {
	return strings.EqualFold(strings.TrimSpace(provider), "claude")
}

// claudeQuotaHeadersObservedAt returns when a Claude answer's headers arrived. A stream
// records its result when it ends, long after its headers, and newer answers may have been
// observed in between. Other providers keep the time of the result.
func claudeQuotaHeadersObservedAt(ctx context.Context, provider string, resultAt time.Time) time.Time {
	if !isClaudeProvider(provider) {
		return resultAt
	}
	if at := internallogging.GetResponseHeadersObservedAt(ctx); !at.IsZero() && at.Before(resultAt) {
		return at
	}
	return resultAt
}

// observeAnswerHeaders is ObserveResponseHeadersForProvider, except that a Claude answer
// whose headers arrived before the stored snapshot's leaves the snapshot in place.
func (q *QuotaState) observeAnswerHeaders(provider string, headers http.Header, observedAt time.Time) bool {
	if q == nil || (isClaudeProvider(provider) && observedAt.Before(q.ObservedAt)) {
		return false
	}
	return q.ObserveResponseHeadersForProvider(provider, headers, observedAt)
}

type claudeAttemptAccountKey struct{}

// withClaudeAttemptAccount records in a Claude attempt's context the account its credential
// belonged to when the attempt was made.
func withClaudeAttemptAccount(ctx context.Context, auth *Auth) context.Context {
	if ctx == nil || auth == nil || !isClaudeProvider(auth.Provider) {
		return ctx
	}
	return context.WithValue(ctx, claudeAttemptAccountKey{}, claudeAccountIdentityOf(auth))
}

// claudeAnswerFromAnotherAccount reports whether a Claude answer comes from an attempt made for
// another account than auth now belongs to, such as a stream that outlived an account change.
// Like an answer for a superseded credential version, it says nothing about auth.
func claudeAnswerFromAnotherAccount(ctx context.Context, provider string, auth *Auth) bool {
	if ctx == nil || !isClaudeProvider(provider) {
		return false
	}
	attempt, ok := ctx.Value(claudeAttemptAccountKey{}).(claudeAccountIdentity)
	return ok && attempt.conflicts(claudeAccountIdentityOf(auth))
}

// completeClaudeIdentity adds to the account a Claude snapshot and its retained weekly reset
// came from the fields the credential now has, such as an account UUID learned after the answer,
// so that a later replacement that keeps the email does not inherit them. An identity of another
// account, or one with no field to match, is left as it is.
func (q *QuotaState) completeClaudeIdentity(provider string, current claudeAccountIdentity) {
	if q == nil || !isClaudeProvider(provider) {
		return
	}
	for _, identity := range []*claudeAccountIdentity{&q.observedIdentity, &q.weeklyReset.identity} {
		if *identity != (claudeAccountIdentity{}) && !identity.conflicts(current) {
			*identity = identity.completedWith(current)
		}
	}
}

// completedWith fills the fields id lacks from other, which must be the same account.
func (id claudeAccountIdentity) completedWith(other claudeAccountIdentity) claudeAccountIdentity {
	if id.accountUUID == "" {
		id.accountUUID = other.accountUUID
	}
	if id.email == "" {
		id.email = other.email
	}
	return id
}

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

// recordClaudeObservation records the account the Claude snapshot just accepted came from,
// and its weekly reset. An answer without a parseable weekly reset leaves the retained one,
// and its age, unchanged.
func (q *QuotaState) recordClaudeObservation(provider string, identity claudeAccountIdentity) {
	if q == nil || !isClaudeProvider(provider) {
		return
	}
	q.observedIdentity = identity
	if q.ObservedAt.Before(q.weeklyReset.observedAt) {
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
