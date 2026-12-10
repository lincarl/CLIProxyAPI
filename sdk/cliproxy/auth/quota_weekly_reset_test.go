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
		q.recordClaudeObservation(provider, claudeAccountIdentity{email: "a@example.invalid"})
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

func TestSoonestResetSelector_NewAccountIsNotRankedUsedUp(t *testing.T) {
	t.Parallel()

	a := &Auth{ID: "a", Provider: "claude", Metadata: map[string]any{"email": "a@example.invalid"}}
	observeAnswer(&a.Quota, "claude", weeklyResetTestHeaders(weeklyResetTestNow.Add(48*time.Hour)), weeklyResetTestNow)

	// b's first account used up its weekly window, then the credential changed account.
	b := &Auth{ID: "b", Provider: "claude", Metadata: map[string]any{"email": "b-first@example.invalid"}}
	usedUp := weeklyResetTestHeaders(weeklyResetTestNow.Add(24 * time.Hour))
	usedUp.Set("Anthropic-Ratelimit-Unified-7d-Status", "rejected")
	if b.Quota.observeAnswerHeaders("claude", usedUp, weeklyResetTestNow) {
		b.Quota.recordClaudeObservation("claude", claudeAccountIdentityOf(b))
	}
	b.Metadata["email"] = "b-second@example.invalid"

	if picked := (&SoonestResetSelector{}).pick("claude:", []*Auth{a, b}, weeklyResetTestNow.Add(time.Minute)).ID; picked != "b" {
		t.Fatalf("pick = %q, want b: the new account is probed, not ranked used up by the first account's answer", picked)
	}
}

func TestQuotaObservationMergeKeepsTheNewerSnapshotsAccount(t *testing.T) {
	t.Parallel()

	var first, second QuotaState
	if first.observeAnswerHeaders("claude", weeklyResetTestHeaders(weeklyResetTestNow.Add(24*time.Hour)), weeklyResetTestNow) {
		first.recordClaudeObservation("claude", claudeAccountIdentity{email: "first@example.invalid"})
	}
	if second.observeAnswerHeaders("claude", weeklyResetTestHeaders(weeklyResetTestNow.Add(60*time.Hour)), weeklyResetTestNow.Add(time.Minute)) {
		second.recordClaudeObservation("claude", claudeAccountIdentity{email: "second@example.invalid"})
	}
	for name, merged := range map[string]QuotaState{
		"older into newer": mergeQuotaObservation(second, first),
		"newer into older": mergeQuotaObservation(first, second),
	} {
		if merged.observedIdentity.email != "second@example.invalid" {
			t.Fatalf("%s: snapshot account = %q, want second@example.invalid with the newer snapshot", name, merged.observedIdentity.email)
		}
	}
}

func TestSoonestResetSelector_RetainedResetAndFreshClaudeAnswers(t *testing.T) {
	t.Parallel()

	sparse := http.Header{"Retry-After": {"60"}}
	weeklyRejectedWithoutReset := http.Header{
		"Anthropic-Ratelimit-Unified-Status":    {"rejected"},
		"Anthropic-Ratelimit-Unified-7d-Status": {"rejected"},
	}
	malformedReset := weeklyResetTestHeaders(weeklyResetTestNow)
	malformedReset.Set("Anthropic-Ratelimit-Unified-7d-Reset", "unknown")

	tests := []struct {
		name string
		// b reports bReset at weeklyResetTestNow, then answers later with second.
		bReset   time.Duration
		second   http.Header
		secondAt time.Duration
		pickAt   time.Duration
		want     []string
	}{
		{
			name:     "a fresh weekly rejection is not ended by a retained reset that had already passed",
			bReset:   10 * time.Minute,
			second:   weeklyRejectedWithoutReset,
			secondAt: time.Hour,
			pickAt:   time.Hour + time.Minute,
			want:     []string{"a", "a"},
		},
		{
			name:     "a malformed weekly reset falls back to the retained one",
			bReset:   24 * time.Hour,
			second:   malformedReset,
			secondAt: time.Minute,
			pickAt:   2 * time.Minute,
			want:     []string{"b", "b"},
		},
		{
			name:     "a retained reset that passed before a sparse answer still gets its rollover probe",
			bReset:   10 * time.Minute,
			second:   sparse,
			secondAt: time.Hour,
			pickAt:   time.Hour + time.Minute,
			want:     []string{"b", "a"},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			a := &Auth{ID: "a", Provider: "claude"}
			observeAnswer(&a.Quota, "claude", weeklyResetTestHeaders(weeklyResetTestNow.Add(48*time.Hour)), weeklyResetTestNow)
			b := &Auth{ID: "b", Provider: "claude"}
			observeAnswer(&b.Quota, "claude", weeklyResetTestHeaders(weeklyResetTestNow.Add(tt.bReset)), weeklyResetTestNow)
			observeAnswer(&b.Quota, "claude", tt.second, weeklyResetTestNow.Add(tt.secondAt))

			selector := probedSoonestResetSelector([]*Auth{a, b})
			at := weeklyResetTestNow.Add(tt.pickAt)
			got := []string{selector.pick("claude:", []*Auth{a, b}, at).ID, selector.pick("claude:", []*Auth{a, b}, at).ID}
			if !equalStrings(got, tt.want) {
				t.Fatalf("picks = %v, want %v (a resets in 48h)", got, tt.want)
			}
		})
	}
}
