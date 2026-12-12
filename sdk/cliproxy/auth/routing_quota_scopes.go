package auth

import (
	"maps"
	"net/http"
	"time"
)

// Independent upstream observations must not share the canonical model-state
// cooldown key: exact public aliases can collapse to the same cooldown shard.
func (q *QuotaState) retainRoutingScope(provider string, headers http.Header, at time.Time, model, route string) bool {
	if !q.routingResetAt.IsZero() && !at.After(q.routingResetAt) {
		return false
	}
	// A caller can register a populated snapshot before the first managed response.
	// Save its deadline in the original scope before sparse headers replace it.
	const weekly = "Anthropic-Ratelimit-Unified-7d-Reset"
	saved := false
	if raw := q.Signals[weekly]; raw != "" && q.ObservedAt.After(q.routingResetAt) {
		key := canonicalModelLookupKey(q.observationModel)
		if q.ObservedAt.After(q.routingScopes[key].claudeWeekly.received) {
			saved = q.mergeRoutingScope(QuotaState{
				ObservedAt: q.ObservedAt, Signals: map[string]string{weekly: raw},
				observationModel: q.observationModel, observationRouteModel: q.observationRouteModel,
			})
		}
	}
	next := QuotaState{}
	if !next.ObserveResponseHeadersForProvider(provider, headers, at) || !hasRoutingWindowObservation(provider, next) {
		return saved
	}
	next.observationModel, next.observationRouteModel = model, route
	return q.mergeRoutingScope(next) || saved
}

func (q *QuotaState) mergeRoutingScope(next QuotaState) bool {
	key := canonicalModelLookupKey(next.observationModel)
	var changed bool
	next, changed = mergeClaudeRoutingObservation(q.routingScopes[key], next, q.routingResetAt)
	if !changed {
		return false
	}
	if q.routingScopes == nil {
		q.routingScopes = make(map[string]QuotaState)
	}
	q.routingScopes[key] = next
	trimRoutingObservations(q.routingScopes)
	return true
}

func trimRoutingObservations(scopes map[string]QuotaState) {
	for len(scopes) > 64 {
		oldest := ""
		for key, scope := range scopes {
			if oldest == "" || scope.ObservedAt.Before(scopes[oldest].ObservedAt) {
				oldest = key
			}
		}
		delete(scopes, oldest)
	}
}

func mergeRoutingScopes(target, source QuotaState) QuotaState {
	target.routingScopes = mergeRoutingObservations(target.routingScopes, source.routingScopes, func(_ string, current, incoming QuotaState) (QuotaState, bool) {
		return mergeClaudeRoutingObservation(current, incoming, target.routingResetAt)
	})
	return target
}

// Both retained stores merge into a new bounded map; source observations remain
// immutable. Adapters own window rules and reset barriers, not map bookkeeping.
func mergeRoutingObservations(target, source map[string]QuotaState, merge func(string, QuotaState, QuotaState) (QuotaState, bool)) map[string]QuotaState {
	var out map[string]QuotaState
	for _, observations := range []map[string]QuotaState{target, source} {
		for key, incoming := range observations {
			merged, changed := merge(key, out[key], incoming)
			if changed {
				if out == nil {
					out = make(map[string]QuotaState)
				}
				out[key] = merged
			}
		}
	}
	trimRoutingObservations(out)
	return out
}

func sameRoutingScopes(a, b QuotaState) bool {
	if len(a.routingScopes) != len(b.routingScopes) {
		return false
	}
	for key, scope := range a.routingScopes {
		other, ok := b.routingScopes[key]
		if !ok || scope.claudeWeekly != other.claudeWeekly || !scope.ObservedAt.Equal(other.ObservedAt) || scope.observationModel != other.observationModel || scope.observationRouteModel != other.observationRouteModel || !maps.Equal(scope.Signals, other.Signals) || !maps.EqualFunc(scope.poolObservedAt, other.poolObservedAt, time.Time.Equal) || !sameRoutingWindowHistory(scope, other) {
			return false
		}
	}
	return true
}

// Retry metadata is a raw response observation, not evidence that supersedes a
// recurring quota window. Keep routing data separately without extending its age.
func hasRoutingWindowObservation(provider string, quota QuotaState) bool {
	snapshot := passiveRoutingQuota(&Auth{Provider: provider, Quota: quota})
	return snapshot != nil && len(snapshot.Windows) > 0
}
