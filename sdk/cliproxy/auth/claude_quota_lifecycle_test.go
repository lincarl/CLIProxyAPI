package auth

import (
	"context"
	"net/http"
	"slices"
	"testing"
	"testing/synctest"
	"time"

	"github.com/router-for-me/CLIProxyAPI/v8/internal/logging"
	"github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/executor"
)

func TestClaudeRenewalRejectsDespiteExpiredWeeklyDate(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		now := time.Now()
		b := claudeResetAuth("b", now, time.Time{})
		b.Metadata = map[string]any{"account_uuid": "one", "access_token": "old"}
		m := claudeResetManager(t, false, claudeResetAuth("a", now, now.Add(48*time.Hour)), b)
		recordClaudeHeaders(m, "b", now, http.Header{
			claudeWeekHeader:                        {now.Add(24 * time.Hour).Format(time.RFC3339)},
			"Anthropic-Ratelimit-Unified-7d-Status": {"allowed"},
		})
		first := true
		m.RegisterExecutor(&mockCustomErrorExecutor{identifier: "claude", executeFn: func(ctx context.Context, selected *Auth, _ executor.Request, _ executor.Options) (executor.Response, error) {
			if first {
				first = false
				rotated := selected.Clone()
				rotated.Metadata["access_token"] = "new"
				if _, err := m.UpdateRefreshedAuth(ctx, selected, rotated); err != nil {
					t.Fatal(err)
				}
				logging.SetResponseHeaders(ctx, http.Header{
					claudeWeekHeader:                        {now.Add(-time.Hour).Format(time.RFC3339)},
					"Anthropic-Ratelimit-Unified-7d-Status": {"rejected"},
				})
			}
			return executor.Response{Payload: []byte(selected.ID)}, nil
		}})
		time.Sleep(time.Minute)
		if got := []string{serveClaude(t, m), serveClaude(t, m)}; !slices.Equal(got, []string{"b", "a"}) {
			t.Errorf("during rejection got %v, want b then a", got)
		}
		time.Sleep(45 * time.Minute)
		if got := []string{serveClaude(t, m), serveClaude(t, m)}; !slices.Equal(got, []string{"b", "b"}) {
			t.Errorf("after rejection expired got %v, want b twice", got)
		}
	})
}

func TestClaudeDiscoveryAfterPluginRollover(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		now := time.Now()
		m := claudeResetManager(t, false, claudeResetAuth("a", now, now.Add(24*time.Hour)), claudeResetAuth("b", now, time.Time{}))
		if got := []string{serveClaude(t, m), serveClaude(t, m)}; !slices.Equal(got, []string{"b", "a"}) {
			t.Fatalf("initial discovery got %v, want b then a", got)
		}
		b, _ := m.GetByID("b")
		m.applyRoutingQuotaSnapshot(b, &RoutingQuotaSnapshot{Windows: []RoutingQuotaWindow{
			{PeriodSeconds: 604800, ResetAt: now.Add(-time.Hour)},
			{PeriodSeconds: 604800, ResetAt: now.Add(time.Hour), Models: []string{"claude-other"}},
		}}, now)
		if got := serveClaude(t, m); got != "a" {
			t.Fatalf("expired or unrelated deadline triggered discovery on %s", got)
		}
		time.Sleep(time.Minute)
		m.applyRoutingQuotaSnapshot(b, &RoutingQuotaSnapshot{Windows: []RoutingQuotaWindow{{
			PeriodSeconds: 604800, ResetAt: now.Add(2 * time.Hour), Models: []string{"claude-weekly"},
		}}}, time.Now())
		time.Sleep(59 * time.Minute)
		if got := serveClaude(t, m); got != "b" {
			t.Fatalf("before rollover got %s, want b", got)
		}
		time.Sleep(time.Hour)
		if got := []string{serveClaude(t, m), serveClaude(t, m)}; !slices.Equal(got, []string{"b", "a"}) {
			t.Errorf("after rollover got %v, want b then a", got)
		}
	})
}

func TestClaudeSparseQuotaPollKeepsRejectionAge(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		m := claudeResetManager(t, false, claudeResetAuth("a", time.Now(), time.Time{}))
		calls := 0
		m.RegisterExecutor(&routingQuotaTestExecutor{schedulerTestExecutor: schedulerTestExecutor{provider: "claude"}, fetch: func(context.Context, *Auth) (http.Header, error) {
			calls++
			if calls == 1 {
				return http.Header{"Anthropic-Ratelimit-Unified-5h-Status": {"rejected"}}, nil
			}
			return http.Header{claudeWeekHeader: {time.Now().Add(time.Hour).Format(time.RFC3339)}}, nil
		}})
		poller := newRoutingQuotaPoller()
		m.refreshRoutingQuotas(t.Context(), poller, time.Now())
		poller.workers.Wait()
		time.Sleep(15 * time.Minute)
		m.refreshRoutingQuotas(t.Context(), poller, time.Now())
		poller.workers.Wait()
		if calls != 2 {
			t.Fatalf("got %d quota polls, want 2", calls)
		}
		a, _ := m.GetByID("a")
		if m.IsAuthAvailableForModel(a, "claude-weekly", time.Now()) {
			t.Error("weekly-only poll cleared five-hour rejection")
		}
		if !m.IsAuthAvailableForModel(a, "claude-weekly", time.Now().Add(30*time.Minute)) {
			t.Error("weekly-only poll extended five-hour rejection")
		}
	})
}

func TestClaudeDirectAffinitySkipsExhaustedTier(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		now := time.Now()
		a := claudeResetAuth("a", now, now.Add(24*time.Hour))
		a.Attributes = map[string]string{"priority": "1"}
		b := claudeResetAuth("b", now, now.Add(time.Hour))
		sticky := NewSessionAffinitySelector(&EarliestResetSelector{})
		defer sticky.Stop()
		pick := func(session, want string) {
			t.Helper()
			opts := executor.Options{Headers: http.Header{"X-Session-Id": {session}}}
			got, err := sticky.Pick(t.Context(), "claude", "claude-weekly", opts, []*Auth{a, b})
			if err != nil {
				t.Errorf("session %q: %v", session, err)
			} else if got.ID != want {
				t.Errorf("session %q got %s, want %s", session, got.ID, want)
			}
		}
		pick("bound", "a")
		a.Quota.ObserveResponseHeadersForProvider("claude", http.Header{"Anthropic-Ratelimit-Unified-5h-Status": {"rejected"}}, now)
		pick("bound", "b")
		pick("new", "b")
		pick("", "b")
	})
}

func TestClaudeReregisterCloneReplacesQuotaOwner(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		now := time.Now()
		b := claudeResetAuth("b", now, time.Time{})
		b.Metadata = map[string]any{"account_uuid": "first", "access_token": "old"}
		m := claudeResetManager(t, false, claudeResetAuth("a", now, now.Add(24*time.Hour)), b)
		recordClaudeHeaders(m, "b", now, http.Header{
			claudeWeekHeader:                        {now.Add(time.Hour).Format(time.RFC3339)},
			"Anthropic-Ratelimit-Unified-5h-Status": {"rejected"},
		})
		time.Sleep(time.Minute)
		recordClaudeHeaders(m, "b", time.Now(), http.Header{"Retry-After": {"15"}})
		next, _ := m.GetByID("b")
		if m.IsAuthAvailableForModel(next, "claude-weekly", time.Now()) {
			t.Fatal("original account should still be rejected")
		}
		next.Metadata["account_uuid"], next.Metadata["access_token"] = "second", "new"
		if _, err := m.Register(t.Context(), next); err != nil {
			t.Fatal(err)
		}
		if got := []string{serveClaude(t, m), serveClaude(t, m)}; !slices.Equal(got, []string{"b", "a"}) {
			t.Errorf("replacement got %v, want one discovery on b then a", got)
		}
		time.Sleep(time.Minute)
		fresh, _ := m.GetByID("b")
		fresh.Metadata["account_uuid"], fresh.Metadata["access_token"] = "third", "current"
		fresh.Quota.ObserveResponseHeadersForProvider("claude", http.Header{
			claudeWeekHeader: {now.Add(48 * time.Hour).Format(time.RFC3339)},
		}, time.Now())
		if _, err := m.Register(t.Context(), fresh); err != nil {
			t.Fatal(err)
		}
		if got := serveClaude(t, m); got != "a" {
			t.Errorf("replacement with a supplied later deadline got %s, want a", got)
		}
	})
}
