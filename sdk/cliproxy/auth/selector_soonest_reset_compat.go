package auth

import (
	"context"
	"maps"
	"time"
)

type quotaObservationSkippedKey struct{}

// withQuotaObservationSkipped marks a selection whose result is recorded with
// SkipQuotaObservation, so soonest-reset ranks it as usual but spends no probe on it.
func withQuotaObservationSkipped(ctx context.Context) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	return context.WithValue(ctx, quotaObservationSkippedKey{}, true)
}

func quotaObservationSkipped(ctx context.Context) bool {
	if ctx == nil {
		return false
	}
	skipped, _ := ctx.Value(quotaObservationSkippedKey{}).(bool)
	return skipped
}

// soonestResetWindows reads candidate's quota snapshot for soonest-reset. A Claude snapshot
// that another account answered is not used at all. A Claude snapshot without a valid weekly
// reset, such as a 429 carrying only Retry-After, is ranked by the weekly reset retained from
// the last answer that reported one, unless that answer came from another account. A
// retained reset that has passed is a rollover like any other. It ends a used-up window the
// snapshot reports only if that window was still open when the snapshot was observed:
// otherwise the window rolled over before the answer, and the answer's own exhaustion stands.
func soonestResetWindows(candidate *Auth, now time.Time) quotaWindows {
	quota := &candidate.Quota
	fresh := observedQuotaWindows(candidate.Provider, quota.Signals, quota.ObservedAt, now)
	if !isClaudeProvider(candidate.Provider) {
		return fresh
	}
	identity := claudeAccountIdentityOf(candidate)
	if quota.observedIdentity.conflicts(identity) {
		return quotaWindows{}
	}
	retained := quota.weeklyReset
	if retained.value == "" || len(quota.Signals) == 0 || quota.ObservedAt.IsZero() || retained.identity.conflicts(identity) {
		return fresh
	}
	if _, ok := parseQuotaResetTime(quotaSignalValue(quota.Signals, claudeWeeklyResetSignal)); ok {
		return fresh
	}
	merged := maps.Clone(quota.Signals)
	merged[claudeWeeklyResetSignal] = retained.value
	windows := observedQuotaWindows(candidate.Provider, merged, quota.ObservedAt, now)
	if reset, ok := parseQuotaResetTime(retained.value); !ok || !reset.After(quota.ObservedAt) {
		windows.exhausted = fresh.exhausted
	}
	return windows
}
