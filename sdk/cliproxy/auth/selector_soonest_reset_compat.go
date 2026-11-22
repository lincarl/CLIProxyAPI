package auth

import (
	"context"
	"maps"
	"strings"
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

const claudeWeeklyResetSignal = "Anthropic-Ratelimit-Unified-7d-Reset"

type rememberedWeeklyReset struct {
	value      string
	observedAt time.Time
}

// rankingSignalsLocked returns the quota signals to rank candidate by. Each upstream
// answer replaces the whole snapshot, so a Claude answer without a weekly reset, such as a
// 429 carrying only Retry-After, would erase a reset the credential already reported. The
// answer does not say the window changed, so such a snapshot keeps the weekly reset
// reported last; the next answer that carries one replaces it, and a remembered reset that
// passes is a rollover like any other. Must be called with s.mu held.
func (s *SoonestResetSelector) rankingSignalsLocked(candidate *Auth) map[string]string {
	signals := candidate.Quota.Signals
	if !strings.EqualFold(strings.TrimSpace(candidate.Provider), "claude") || len(signals) == 0 || candidate.Quota.ObservedAt.IsZero() {
		return signals
	}
	if raw := quotaSignalValue(signals, claudeWeeklyResetSignal); raw != "" {
		if _, ok := parseQuotaResetTime(raw); ok {
			s.rememberWeeklyResetLocked(candidate.ID, raw, candidate.Quota.ObservedAt)
		}
		return signals
	}
	remembered, ok := s.weekly[candidate.ID]
	if !ok {
		return signals
	}
	merged := maps.Clone(signals)
	merged[claudeWeeklyResetSignal] = remembered.value
	return merged
}

// rememberWeeklyResetLocked keeps the weekly reset of the newest observation. Like the
// probe record it is bounded and evicts nothing. Must be called with s.mu held.
func (s *SoonestResetSelector) rememberWeeklyResetLocked(authID, value string, observedAt time.Time) {
	existing, ok := s.weekly[authID]
	if ok && existing.observedAt.After(observedAt) {
		return
	}
	if !ok && len(s.weekly) >= maxSoonestResetProbeEntries {
		return
	}
	if s.weekly == nil {
		s.weekly = make(map[string]rememberedWeeklyReset)
	}
	s.weekly[authID] = rememberedWeeklyReset{value: value, observedAt: observedAt}
}
