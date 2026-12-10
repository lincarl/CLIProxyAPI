package auth

import (
	"context"
	"maps"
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

// soonestResetRankingSignals returns the quota signals to rank candidate by. A Claude
// snapshot that another account answered is not used at all. A Claude snapshot that a later
// answer replaced without a weekly reset, such as a 429 carrying only Retry-After, is ranked
// by the weekly reset retained from the last answer that reported one, unless that answer
// came from another account. A retained reset that has passed is a rollover like any other.
func soonestResetRankingSignals(candidate *Auth) map[string]string {
	signals := candidate.Quota.Signals
	if !isClaudeProvider(candidate.Provider) {
		return signals
	}
	identity := claudeAccountIdentityOf(candidate)
	if candidate.Quota.observedIdentity.conflicts(identity) {
		return nil
	}
	retained := candidate.Quota.weeklyReset
	if retained.value == "" || len(signals) == 0 || candidate.Quota.ObservedAt.IsZero() ||
		quotaSignalValue(signals, claudeWeeklyResetSignal) != "" ||
		retained.identity.conflicts(identity) {
		return signals
	}
	merged := maps.Clone(signals)
	merged[claudeWeeklyResetSignal] = retained.value
	return merged
}
