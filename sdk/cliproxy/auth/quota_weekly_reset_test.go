package auth

import (
	"net/http"
	"strconv"
	"testing"
	"time"
)

var weeklyResetTestNow = time.Date(2026, 11, 22, 12, 0, 0, 0, time.UTC)

func weeklyResetTestHeaders(reset time.Time) http.Header {
	return http.Header{
		"Anthropic-Ratelimit-Unified-Status":    {"allowed"},
		"Anthropic-Ratelimit-Unified-7d-Status": {"allowed"},
		"Anthropic-Ratelimit-Unified-7d-Reset":  {strconv.FormatInt(reset.Unix(), 10)},
	}
}

// observeAnswer accepts an upstream answer the way MarkResult does.
func observeAnswer(q *QuotaState, provider string, headers http.Header, at time.Time) {
	if q.ObserveResponseHeadersForProvider(provider, headers, at) {
		q.retainClaudeWeeklyReset(provider, claudeAccountIdentity{email: "a@example.invalid"})
	}
}

func TestQuotaObservationRetainsClaudeWeeklyResetByObservationTime(t *testing.T) {
	t.Parallel()

	sparse := http.Header{"Retry-After": {"60"}}
	firstReset := weeklyResetTestNow.Add(24 * time.Hour)
	secondReset := weeklyResetTestNow.Add(30 * time.Hour)

	// older: a weekly reset at t0, then a sparse answer at t0+2m that replaces the snapshot.
	var older QuotaState
	observeAnswer(&older, "claude", weeklyResetTestHeaders(firstReset), weeklyResetTestNow)
	observeAnswer(&older, "claude", sparse, weeklyResetTestNow.Add(2*time.Minute))
	if older.Signals[claudeWeeklyResetSignal] != "" || older.weeklyReset.value != strconv.FormatInt(firstReset.Unix(), 10) || !older.weeklyReset.observedAt.Equal(weeklyResetTestNow) {
		t.Fatalf("after a sparse answer: signals=%v retained=%+v, want the t0 reset kept with its t0 age", older.Signals, older.weeklyReset)
	}

	// newer: a later weekly reset observed at t0+1m, before older's sparse answer.
	var newer QuotaState
	observeAnswer(&newer, "claude", weeklyResetTestHeaders(secondReset), weeklyResetTestNow.Add(time.Minute))

	want := strconv.FormatInt(secondReset.Unix(), 10)
	for name, merged := range map[string]QuotaState{
		"older into newer": mergeQuotaObservation(newer, older),
		"newer into older": mergeQuotaObservation(older, newer),
	} {
		if merged.weeklyReset.value != want {
			t.Fatalf("%s: retained reset = %q, want %q (the newest weekly reset, not the newest snapshot's age)", name, merged.weeklyReset.value, want)
		}
		if !merged.ObservedAt.Equal(weeklyResetTestNow.Add(2 * time.Minute)) {
			t.Fatalf("%s: snapshot observed at %v, want the newest snapshot (t0+2m)", name, merged.ObservedAt)
		}
	}

	var codex QuotaState
	observeAnswer(&codex, "codex", http.Header{"X-Codex-Secondary-Reset-At": {strconv.FormatInt(firstReset.Unix(), 10)}}, weeklyResetTestNow)
	if codex.weeklyReset != (retainedWeeklyReset{}) {
		t.Fatalf("codex answer retained %+v, want nothing", codex.weeklyReset)
	}
}

func TestSoonestResetSelector_PassedRetainedResetGetsOneRolloverProbe(t *testing.T) {
	t.Parallel()

	selector := &SoonestResetSelector{}
	a := &Auth{ID: "a", Provider: "claude"}
	observeAnswer(&a.Quota, "claude", weeklyResetTestHeaders(weeklyResetTestNow.Add(48*time.Hour)), weeklyResetTestNow)
	b := &Auth{ID: "b", Provider: "claude"}
	if picked := selector.pick("claude:", []*Auth{a, b}, weeklyResetTestNow).ID; picked != "b" {
		t.Fatalf("first pick = %q, want b's probe", picked)
	}

	// b's probe reported a reset ten minutes out, then a sparse 429 replaced the snapshot.
	observeAnswer(&b.Quota, "claude", weeklyResetTestHeaders(weeklyResetTestNow.Add(10*time.Minute)), weeklyResetTestNow.Add(time.Second))
	observeAnswer(&b.Quota, "claude", http.Header{"Retry-After": {"60"}}, weeklyResetTestNow.Add(2*time.Second))
	if picked := selector.pick("claude:", []*Auth{a, b}, weeklyResetTestNow.Add(time.Minute)).ID; picked != "b" {
		t.Fatalf("before b's retained reset passes, pick = %q, want b (it resets first)", picked)
	}

	// The retained reset passes: b's window rolled over, so it gets one probe and then ranks
	// as unknown behind a until it reports its new reset.
	later := weeklyResetTestNow.Add(time.Hour)
	got := []string{selector.pick("claude:", []*Auth{a, b}, later).ID, selector.pick("claude:", []*Auth{a, b}, later).ID}
	if got[0] != "b" || got[1] != "a" {
		t.Fatalf("after b's retained reset passed, picks = %v, want [b a]", got)
	}
}
