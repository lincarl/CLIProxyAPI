package auth

import (
	"context"
	"fmt"
	"net/http"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/router-for-me/CLIProxyAPI/v8/internal/config"
	"github.com/router-for-me/CLIProxyAPI/v8/internal/logging"
	"github.com/router-for-me/CLIProxyAPI/v8/internal/registry"
	"github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/executor"
)

const claudeWeekHeader = "Anthropic-Ratelimit-Unified-7d-Reset"

func claudeResetAuth(id string, at, reset time.Time) *Auth {
	a := &Auth{ID: id, Provider: "claude", Status: StatusActive}
	if !reset.IsZero() {
		a.Quota.ObserveResponseHeadersForProvider("claude", http.Header{claudeWeekHeader: {reset.Format(time.RFC3339Nano)}}, at)
	}
	return a
}

func claudeResetManager(t *testing.T, affinity bool, accounts ...*Auth) *Manager {
	t.Helper()
	var selector Selector = &EarliestResetSelector{}
	if affinity {
		sticky := NewSessionAffinitySelector(selector)
		t.Cleanup(sticky.Stop)
		selector = sticky
	}
	m := NewManager(nil, selector, nil)
	m.SetRetryConfig(0, 0, 1)
	m.RegisterExecutor(&mockCustomErrorExecutor{
		identifier: "claude",
		executeFn: func(_ context.Context, a *Auth, _ executor.Request, _ executor.Options) (executor.Response, error) {
			return executor.Response{Payload: []byte(a.ID)}, nil
		},
		countFn: func(_ context.Context, a *Auth, _ executor.Request, _ executor.Options) (executor.Response, error) {
			return executor.Response{Payload: []byte(a.ID)}, nil
		},
	})
	for _, a := range accounts {
		registry.GetGlobalRegistry().RegisterClient(a.ID, "claude", []*registry.ModelInfo{{ID: "claude-weekly"}, {ID: "claude-other"}})
		t.Cleanup(func() { registry.GetGlobalRegistry().UnregisterClient(a.ID) })
		if _, err := m.Register(context.Background(), a); err != nil {
			t.Fatal(err)
		}
	}
	return m
}

func recordClaudeHeaders(m *Manager, id string, at time.Time, h http.Header) {
	ctx := logging.WithResponseHeadersHolder(context.Background())
	logging.SetResponseHeadersAt(ctx, h, at)
	m.MarkResult(ctx, Result{AuthID: id, Provider: "claude", Model: "claude-weekly", Success: true})
}

func serveClaude(t *testing.T, m *Manager) string {
	t.Helper()
	resp, err := m.Execute(context.Background(), []string{"claude"}, executor.Request{Model: "claude-weekly"}, executor.Options{})
	if err != nil {
		t.Errorf("generate: %v", err)
	}
	return string(resp.Payload)
}

func TestClaudeWeeklyRankingOutlivesUsage(t *testing.T) {
	for _, age := range []time.Duration{44 * time.Minute, 46 * time.Minute, 6 * time.Hour} {
		t.Run(age.String(), func(t *testing.T) {
			now := time.Now().Truncate(time.Second)
			m := claudeResetManager(t, false, claudeResetAuth("a", now, now.Add(48*time.Hour)), claudeResetAuth("b", now, time.Time{}), claudeResetAuth("c", now, now.Add(72*time.Hour)))
			at := now.Add(-age)
			recordClaudeHeaders(m, "b", at, http.Header{claudeWeekHeader: {now.Add(24 * time.Hour).Format(time.RFC3339)}, "Anthropic-Ratelimit-Unified-7d-Utilization": {"0.5"}})
			if got := []string{serveClaude(t, m), serveClaude(t, m)}; !slices.Equal(got, []string{"b", "b"}) {
				t.Errorf("before partial response at age %s got %v, want b twice", age, got)
			}
			recordClaudeHeaders(m, "b", now.Add(-time.Minute), http.Header{claudeWeekHeader: {"invalid"}, "Anthropic-Ratelimit-Unified-7d-Status": {"allowed"}})
			recordClaudeHeaders(m, "b", at.Add(-time.Minute), http.Header{claudeWeekHeader: {now.Add(72 * time.Hour).Format(time.RFC3339)}})
			if got := serveClaude(t, m); got != "b" {
				t.Errorf("after partial and out-of-order responses got %s, want b", got)
			}
			recordClaudeHeaders(m, "b", now, http.Header{"Anthropic-Ratelimit-Unified-7d-Status": {"rejected"}})
			if got := serveClaude(t, m); got != "a" {
				t.Errorf("newer rejection ignored, got %s", got)
			}
		})
	}
}

func TestClaudeFiveHourResetDoesNotBreakWeeklyTie(t *testing.T) {
	now := time.Now()
	a, b := claudeResetAuth("a", now, time.Time{}), claudeResetAuth("b", now, time.Time{})
	a.Quota.ObserveResponseHeadersForProvider("claude", http.Header{"Anthropic-Ratelimit-Unified-5h-Reset": {now.Add(time.Hour).Format(time.RFC3339)}}, now)
	m := claudeResetManager(t, false, a, b)
	for _, want := range []string{"a", "b", "a", "b"} {
		if got := serveClaude(t, m); got != want {
			t.Fatalf("got %s, want %s", got, want)
		}
	}
}

func TestClaudeDiscoverySpendsOneGenerationPerAccount(t *testing.T) {
	for _, affinity := range []bool{false, true} {
		t.Run(fmt.Sprint(affinity), func(t *testing.T) {
			now := time.Now()
			m := claudeResetManager(t, affinity, claudeResetAuth("a", now, now.Add(time.Hour)), claudeResetAuth("b", now, time.Time{}), claudeResetAuth("c", now, time.Time{}))
			if _, err := m.SelectAuth(context.Background(), "claude", "claude-weekly", executor.Options{}); err != nil {
				t.Fatal(err)
			}
			if _, err := m.ExecuteCount(context.Background(), []string{"claude"}, executor.Request{Model: "claude-weekly"}, executor.Options{}); err != nil {
				t.Fatal(err)
			}
			var wg sync.WaitGroup
			got := make([]string, 4)
			for i := range got {
				wg.Go(func() { got[i] = serveClaude(t, m) })
			}
			wg.Wait()
			slices.Sort(got)
			if !slices.Equal(got, []string{"a", "a", "b", "c"}) {
				t.Fatalf("concurrent generations served by %v", got)
			}
			if got := serveClaude(t, m); got != "a" {
				t.Fatalf("rediscovered sparse account %s", got)
			}
		})
	}
}

func TestClaudeDiscoveryOnlyMissingWeeklyResets(t *testing.T) {
	for _, tc := range []struct {
		name        string
		known, want []string
		scoped      bool
	}{
		{"known", []string{"a", "b", "c"}, []string{"b", "b"}, false},
		{"mixed", []string{"a", "b"}, []string{"c", "b", "b"}, false},
		{"empty", nil, []string{"a", "b", "c", "b"}, false},
		{"separate model pools", nil, []string{"a", "b", "c", "b"}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			now := time.Now().Truncate(time.Second)
			m := claudeResetManager(t, false, claudeResetAuth("a", now, time.Time{}), claudeResetAuth("b", now, time.Time{}), claudeResetAuth("c", now, time.Time{}))
			cfg := &config.Config{}
			cfg.Claude.ModelLevelCooling = tc.scoped
			m.SetConfig(cfg)
			deadline := func(id, model string) http.Header {
				delay := map[string]time.Duration{"a": 72 * time.Hour, "b": 24 * time.Hour, "c": 48 * time.Hour}[id]
				if tc.scoped && model == "claude-other" && id == "c" {
					delay = 12 * time.Hour
				}
				return http.Header{claudeWeekHeader: {now.Add(delay).Format(time.RFC3339)}}
			}
			for _, id := range tc.known {
				recordClaudeHeaders(m, id, now.Add(-6*time.Hour), deadline(id, "claude-weekly"))
				recordClaudeHeaders(m, id, now.Add(-time.Minute), http.Header{"Anthropic-Ratelimit-Unified-5h-Status": {"allowed"}})
			}
			var attempts []string
			m.RegisterExecutor(&mockCustomErrorExecutor{identifier: "claude", executeFn: func(ctx context.Context, a *Auth, req executor.Request, _ executor.Options) (executor.Response, error) {
				attempts = append(attempts, a.ID)
				if !slices.Contains(tc.known, a.ID) {
					logging.SetResponseHeaders(ctx, deadline(a.ID, req.Model))
				}
				return executor.Response{Payload: []byte(a.ID)}, nil
			}})
			check := func(model string, want ...string) {
				t.Helper()
				attempts = nil
				for _, id := range want {
					resp, err := m.Execute(context.Background(), []string{"claude"}, executor.Request{Model: model}, executor.Options{})
					if err != nil || string(resp.Payload) != id {
						t.Fatalf("%s got %q, %v, attempts %v, want %v", model, resp.Payload, err, attempts, want)
					}
				}
				if !slices.Equal(attempts, want) {
					t.Fatalf("%s attempts %v, want %v", model, attempts, want)
				}
			}
			check("claude-weekly", tc.want...)
			if tc.scoped {
				check("claude-other", "a", "b", "c", "c")
			} else {
				check("claude-other", "b", "b")
			}
			check("claude-weekly", "b")
		})
	}
}

func TestClaudeDiscoveryRearmsAfterRollover(t *testing.T) {
	now := time.Now().Truncate(time.Second)
	m := claudeResetManager(t, false, claudeResetAuth("a", now, now.Add(24*time.Hour)), claudeResetAuth("b", now, time.Time{}))
	for i, offset := range []time.Duration{-8 * 24 * time.Hour, -7 * 24 * time.Hour, -time.Hour} {
		recordClaudeHeaders(m, "b", now.Add(offset-time.Hour), http.Header{claudeWeekHeader: {now.Add(offset).Format(time.RFC3339)}})
		want := "b"
		if i == 1 {
			want = "a"
		}
		if got := serveClaude(t, m); got != want {
			t.Errorf("rollover %d got %s, want %s", i, got, want)
		}
		if got := serveClaude(t, m); got != "a" {
			t.Errorf("repeated rollover %d got %s, want a", i, got)
		}
	}
}

func TestClaudeDiscoveryCapacityAndRemoval(t *testing.T) {
	now := time.Now()
	s := &EarliestResetSelector{}
	ctx := context.WithValue(context.Background(), claudeDiscoveryKey{}, claudeDiscoveryRequest{discovery: &s.claude})
	known := claudeResetAuth("a", now, now.Add(time.Hour))
	check := func(id, want string) {
		t.Helper()
		unknown := claudeResetAuth(id, now, time.Time{})
		got, err := s.Pick(ctx, "claude", "", executor.Options{}, []*Auth{known, unknown})
		if err != nil || got == nil {
			t.Fatalf("discovery for %s failed: %v", id, err)
		}
		if got.ID != want {
			t.Fatalf("discovery for %s got %s, want %s", id, got.ID, want)
		}
	}
	for i := range 4096 {
		id := fmt.Sprintf("b%d", i)
		check(id, id)
	}
	check("overflow", "a")
	check("b0", "a")
	s.ForgetAuthUpTo("b0", 1, ^uint64(0))
	check("overflow", "overflow")
}

func TestClaudeDiscoveryRespectsReplacementAndManualReset(t *testing.T) {
	now := time.Now()
	b := claudeResetAuth("b", now, time.Time{})
	b.Metadata = map[string]any{"account_uuid": "first"}
	m := claudeResetManager(t, false, claudeResetAuth("a", now, now.Add(24*time.Hour)), b)
	for _, step := range []string{"initial", "replacement", "manual"} {
		old, _ := m.GetByID("b")
		ctx := withDispatchedRoutingQuotaModel(logging.WithResponseHeadersHolder(context.Background()), old, "claude-weekly")
		logging.SetResponseHeadersAt(ctx, http.Header{claudeWeekHeader: {now.Add(time.Hour).Format(time.RFC3339)}}, time.Now())
		switch step {
		case "replacement":
			old.Metadata["account_uuid"] = "second"
			if _, err := m.Update(context.Background(), old); err != nil {
				t.Fatal(err)
			}
		case "manual":
			if _, _, err := m.ResetQuota(context.Background(), "b"); err != nil {
				t.Fatal(err)
			}
		}
		if step != "initial" {
			m.MarkResult(ctx, Result{AuthID: "b", Provider: "claude", Model: "claude-weekly", Success: true})
		}
		if got := []string{serveClaude(t, m), serveClaude(t, m)}; !slices.Equal(got, []string{"b", "a"}) {
			t.Errorf("%s served by %v, want b once then a", step, got)
		}
	}
}

func TestClaudeKnownWeeklyOrderAndSparseFailover(t *testing.T) {
	withQuotaCooldownEnabled(t)
	for _, affinity := range []bool{false, true} {
		t.Run(fmt.Sprint(affinity), func(t *testing.T) {
			now := time.Now().Truncate(time.Second)
			m := claudeResetManager(t, affinity, claudeResetAuth("a", now, time.Time{}), claudeResetAuth("b", now, time.Time{}), claudeResetAuth("c", now, time.Time{}))
			m.SetRetryConfig(0, 0, 2)
			for id, hours := range map[string]int{"a": 72, "b": 24, "c": 48} {
				recordClaudeHeaders(m, id, now.Add(-time.Minute), http.Header{claudeWeekHeader: {now.Add(time.Duration(hours) * time.Hour).Format(time.RFC3339)}, "Anthropic-Ratelimit-Unified-5h-Reset": {now.Add(time.Duration(96-hours) * time.Minute).Format(time.RFC3339)}})
			}
			var calls []string
			limited := false
			m.RegisterExecutor(&mockCustomErrorExecutor{identifier: "claude", executeFn: func(ctx context.Context, a *Auth, _ executor.Request, _ executor.Options) (executor.Response, error) {
				calls = append(calls, a.ID)
				if limited && a.ID == "b" {
					logging.SetResponseHeaders(ctx, http.Header{"Retry-After": {"60"}})
					retry := time.Minute
					return executor.Response{}, customStatusError{code: 429, msg: "rate limited", retryAfter: &retry}
				}
				return executor.Response{Payload: []byte(a.ID)}, nil
			}})
			send := func(session, want string, attempts ...string) {
				t.Helper()
				calls = nil
				resp, err := m.Execute(context.Background(), []string{"claude"}, executor.Request{Model: "claude-weekly"}, executor.Options{Headers: http.Header{"X-Session-Id": {session}}})
				if err != nil || string(resp.Payload) != want || !slices.Equal(calls, attempts) {
					t.Fatalf("got %q, %v via %v, want %s via %v", resp.Payload, err, calls, want, attempts)
				}
			}
			send("first", "b", "b")
			send("second", "b", "b")
			limited = true
			send("first", "c", "b", "c")
			send("third", "c", "c")
			b, _ := m.GetByID("b")
			after := now.Add(5 * time.Minute)
			if m.IsAuthAvailableForModel(b, "claude-weekly", time.Now()) || !m.IsAuthAvailableForModel(b, "claude-weekly", after) {
				t.Fatal("expected temporary cooldown on b")
			}
			if got := routingResetForSelection(context.Background(), b, after, "claude-weekly"); !got.at.Equal(now.Add(24 * time.Hour)) {
				t.Fatalf("b reset after cooldown = %v", got.at)
			}
			for _, id := range []string{"a", "c"} {
				recordClaudeHeaders(m, id, time.Now(), http.Header{"Anthropic-Ratelimit-Unified-5h-Status": {"rejected"}})
			}
			calls = nil
			_, err := m.Execute(context.Background(), []string{"claude"}, executor.Request{Model: "claude-weekly"}, executor.Options{})
			if !isAuthUnavailableError(err) || len(calls) != 0 {
				t.Fatalf("expected refusal without attempts when all blocked, got %v via %v", err, calls)
			}
		})
	}
}

func TestClaudeDiscoveryKeepsSuppliedDeadlines(t *testing.T) {
	for _, source := range []string{"registered", "plugin"} {
		t.Run(source, func(t *testing.T) {
			now := time.Now().Truncate(time.Second)
			old := now.Add(-46 * time.Minute)
			a := claudeResetAuth("a", now, now.Add(24*time.Hour))
			b := claudeResetAuth("b", old, now.Add(48*time.Hour))
			if source == "plugin" {
				b = genericRoutingAuth("b", "claude", 48*time.Hour)
				b.Quota.Routing.ObservedAt = old
				b.Quota.Routing.Windows[0].Models = []string{"claude-weekly"}
			}
			m := claudeResetManager(t, false, a, b)
			recordClaudeHeaders(m, "b", now.Add(-time.Minute), http.Header{"Anthropic-Ratelimit-Unified-5h-Status": {"allowed"}})
			if got := serveClaude(t, m); got != "a" {
				t.Fatalf("sent discovery to %s despite a known later deadline", got)
			}
			recordClaudeHeaders(m, "b", now, http.Header{claudeWeekHeader: {now.Add(time.Hour).Format(time.RFC3339)}})
			if got := serveClaude(t, m); got != "b" {
				t.Fatalf("ignored corrected weekly deadline, picked %s", got)
			}
		})
	}
}
