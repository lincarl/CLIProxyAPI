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

// soonestResetPriorityTier narrows candidates to the highest priority tier that holds a
// credential Claude has not reported used up. Such a credential would answer with a 429, and
// with max-retry-credentials 1 that answer would be the request's only attempt. When every
// tier is used up, the highest one stays. Codex and other providers never make a tier yield.
func soonestResetPriorityTier(auths []*Auth, now time.Time) []*Auth {
	best, found := 0, false
	for _, candidate := range auths {
		if candidate == nil || (isClaudeProvider(candidate.Provider) && soonestResetWindows(candidate, now).exhausted) {
			continue
		}
		if priority := authPriority(candidate); !found || priority > best {
			best, found = priority, true
		}
	}
	if !found {
		return highestPriorityAuths(auths)
	}
	tier := make([]*Auth, 0, len(auths))
	for _, candidate := range auths {
		if candidate != nil && authPriority(candidate) == best {
			tier = append(tier, candidate)
		}
	}
	return tier
}

// fallbackPriorityTier narrows the candidates of a selection without a usable binding to the
// highest available priority tier. soonest-reset gets every tier and chooses its own.
func (s *SessionAffinitySelector) fallbackPriorityTier(available []*Auth) []*Auth {
	if _, soonestReset := s.fallback.(*SoonestResetSelector); soonestReset {
		return available
	}
	return highestPriorityAuths(available)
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
