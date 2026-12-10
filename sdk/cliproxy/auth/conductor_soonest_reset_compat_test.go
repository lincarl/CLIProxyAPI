package auth

import (
	"context"
	"net/http"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	internallogging "github.com/router-for-me/CLIProxyAPI/v8/internal/logging"
	"github.com/router-for-me/CLIProxyAPI/v8/internal/registry"
	cliproxyexecutor "github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/executor"
)

type soonestResetSparseLimitError struct{ retryAfter time.Duration }

func (soonestResetSparseLimitError) Error() string                { return "rate limited" }
func (soonestResetSparseLimitError) StatusCode() int              { return http.StatusTooManyRequests }
func (e soonestResetSparseLimitError) RetryAfter() *time.Duration { return &e.retryAfter }

func soonestResetWeeklyHeaders(weeklyReset time.Time) http.Header {
	return http.Header{
		"Anthropic-Ratelimit-Unified-Status":    {"allowed"},
		"Anthropic-Ratelimit-Unified-5h-Status": {"allowed"},
		"Anthropic-Ratelimit-Unified-7d-Status": {"allowed"},
		"Anthropic-Ratelimit-Unified-7d-Reset":  {strconv.FormatInt(weeklyReset.Unix(), 10)},
	}
}

// soonestResetFixture is a soonest-reset Manager with Claude credentials a, b and c behind
// a fake upstream. Every answer, token counts included, reports the credential's weekly
// reset; a credential set to sparse answers 429 with only Retry-After, and one set to quiet
// answers without quota headers.
type soonestResetFixture struct {
	manager *Manager
	prefix  string
	model   string

	mu       sync.Mutex
	weekly   map[string]time.Time
	sparse   map[string]bool
	quiet    map[string]bool
	attempts []string
}

func newSoonestResetFixture(t *testing.T, name string, sessionAffinity bool) *soonestResetFixture {
	t.Helper()
	now := time.Now()
	var selector Selector = &SoonestResetSelector{}
	if sessionAffinity {
		affinity := NewSessionAffinitySelector(selector)
		t.Cleanup(affinity.Stop)
		selector = affinity
	}
	f := &soonestResetFixture{
		manager: NewManager(nil, selector, nil),
		prefix:  "soonest-reset-compat-" + name + "-",
		model:   "claude-soonest-reset-compat-" + name,
		weekly: map[string]time.Time{
			"a": now.Add(72 * time.Hour),
			"b": now.Add(24 * time.Hour),
			"c": now.Add(48 * time.Hour),
		},
		sparse: map[string]bool{},
		quiet:  map[string]bool{},
	}
	f.manager.SetRetryConfig(0, 0, 0)
	answer := func(ctx context.Context, auth *Auth) (string, error) {
		f.mu.Lock()
		defer f.mu.Unlock()
		account := strings.TrimPrefix(auth.ID, f.prefix)
		if f.sparse[account] {
			internallogging.SetResponseHeaders(ctx, http.Header{"Retry-After": {"3600"}})
			return "", soonestResetSparseLimitError{retryAfter: time.Hour}
		}
		if f.quiet[account] {
			return account, nil
		}
		internallogging.SetResponseHeaders(ctx, soonestResetWeeklyHeaders(f.weekly[account]))
		return account, nil
	}
	f.manager.RegisterExecutor(&mockCustomErrorExecutor{
		identifier: "claude",
		executeFn: func(ctx context.Context, auth *Auth, _ cliproxyexecutor.Request, _ cliproxyexecutor.Options) (cliproxyexecutor.Response, error) {
			f.mu.Lock()
			f.attempts = append(f.attempts, strings.TrimPrefix(auth.ID, f.prefix))
			f.mu.Unlock()
			account, err := answer(ctx, auth)
			return cliproxyexecutor.Response{Payload: []byte(account)}, err
		},
		countFn: func(ctx context.Context, auth *Auth, _ cliproxyexecutor.Request, _ cliproxyexecutor.Options) (cliproxyexecutor.Response, error) {
			_, err := answer(ctx, auth)
			return cliproxyexecutor.Response{Payload: []byte(`{"input_tokens":1}`)}, err
		},
	})
	for _, account := range []string{"a", "b", "c"} {
		id := f.prefix + account
		registry.GetGlobalRegistry().RegisterClient(id, "claude", []*registry.ModelInfo{{ID: f.model}})
		t.Cleanup(func() { registry.GetGlobalRegistry().UnregisterClient(id) })
		auth := &Auth{ID: id, Provider: "claude", Status: StatusActive, Metadata: map[string]any{"email": account + "@example.invalid"}}
		if _, errRegister := f.manager.Register(context.Background(), auth); errRegister != nil {
			t.Fatalf("Register(%s) error = %v", id, errRegister)
		}
	}
	return f
}

func (f *soonestResetFixture) set(account string, sparse bool, weeklyIn time.Duration) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.sparse[account] = sparse
	if weeklyIn != 0 {
		f.weekly[account] = time.Now().Add(weeklyIn)
	}
}

// execute sends one message and returns every upstream attempt it made.
func (f *soonestResetFixture) execute(t *testing.T) []string {
	t.Helper()
	return f.executeIn(t, "")
}

// executeIn sends one message in session (none when empty) and returns every upstream
// attempt it made.
func (f *soonestResetFixture) executeIn(t *testing.T, session string) []string {
	t.Helper()
	f.mu.Lock()
	before := len(f.attempts)
	f.mu.Unlock()
	opts := cliproxyexecutor.Options{Metadata: map[string]any{}}
	if session != "" {
		opts.Headers = http.Header{"X-Session-Id": {session}}
	}
	_, errExecute := f.manager.Execute(context.Background(), []string{"claude"}, cliproxyexecutor.Request{Model: f.model}, opts)
	if errExecute != nil {
		t.Fatalf("Execute() error = %v", errExecute)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.attempts[before:]...)
}

// served sends n messages that each reach one account and returns those accounts.
func (f *soonestResetFixture) served(t *testing.T, n int) []string {
	t.Helper()
	var accounts []string
	for i := 0; i < n; i++ {
		accounts = append(accounts, f.servedIn(t, ""))
	}
	return accounts
}

// servedIn sends one message in session that must reach one account and returns it.
func (f *soonestResetFixture) servedIn(t *testing.T, session string) string {
	t.Helper()
	attempts := f.executeIn(t, session)
	if len(attempts) != 1 {
		t.Fatalf("message in session %q made upstream attempts %v, want exactly one", session, attempts)
	}
	return attempts[0]
}

func TestManagerSoonestResetTokenCountsDoNotSpendDiscovery(t *testing.T) {
	f := newSoonestResetFixture(t, "count", false)
	for i := 0; i < 3; i++ {
		if _, errCount := f.manager.ExecuteCount(context.Background(), []string{"claude"}, cliproxyexecutor.Request{Model: f.model}, cliproxyexecutor.Options{Metadata: map[string]any{}}); errCount != nil {
			t.Fatalf("ExecuteCount() error = %v", errCount)
		}
	}

	got := f.served(t, 6)
	discovery := slices.Sorted(slices.Values(got[:3]))
	if !slices.Equal(discovery, []string{"a", "b", "c"}) || !slices.Equal(got[3:], []string{"b", "b", "b"}) {
		t.Fatalf("messages after token counts served %v, want a, b and c discovered first, then b (earliest weekly reset)", got)
	}
}

func TestManagerSoonestResetRediscoversAfterSparseRateLimit(t *testing.T) {
	withQuotaCooldownEnabled(t)
	f := newSoonestResetFixture(t, "sparse", false)
	if got := f.served(t, 4); !slices.Equal(got, []string{"a", "b", "c", "b"}) {
		t.Fatalf("discovery then steady state served %v, want [a b c b]", got)
	}

	f.mu.Lock()
	f.sparse["b"] = true
	f.mu.Unlock()
	if got := f.execute(t); !slices.Equal(got, []string{"b", "c"}) {
		t.Fatalf("sparse 429 on b made upstream attempts %v, want [b c]", got)
	}
	idB := f.prefix + "b"
	observed, _ := f.manager.GetByID(idB)
	if observed == nil || observed.Quota.Signals["Retry-After"] == "" || observed.Quota.Signals["Anthropic-Ratelimit-Unified-7d-Reset"] != "" {
		t.Fatalf("b's snapshot after the sparse 429 = %#v, want only Retry-After", observed)
	}
	if IsAuthAvailableForModel(observed, f.model, time.Now()) {
		t.Fatal("b is not cooling down after the sparse 429")
	}

	// b answers normally again with a later weekly reset. ResetQuota clears only the
	// cooldown and keeps the sparse snapshot, which is the state the cooldown leaves when it
	// runs out, without waiting an hour.
	f.mu.Lock()
	f.sparse["b"] = false
	f.weekly["b"] = time.Now().Add(60 * time.Hour)
	f.mu.Unlock()
	if _, _, errReset := f.manager.ResetQuota(context.Background(), idB); errReset != nil {
		t.Fatalf("ResetQuota(b) error = %v", errReset)
	}
	if got := f.served(t, 2); !slices.Equal(got, []string{"b", "c"}) {
		t.Fatalf("after b's cooldown served %v, want [b c]: b is tried by its last known reset, then ranks by the new one", got)
	}
}

func TestManagerSoonestResetStickySparseRateLimitKeepsEarliestReset(t *testing.T) {
	withQuotaCooldownEnabled(t)
	f := newSoonestResetFixture(t, "sticky", true)
	f.set("c", false, 12*time.Hour)
	discovery := []string{f.servedIn(t, "discover-a"), f.servedIn(t, "discover-b"), f.servedIn(t, "discover-c")}
	if !slices.Equal(discovery, []string{"a", "b", "c"}) {
		t.Fatalf("discovery served %v, want [a b c]", discovery)
	}

	// c reported the earliest reset only in answer to its probe. Its next request is sticky,
	// so no fresh selection ranks it before the sparse 429.
	f.set("c", true, 0)
	if got := f.executeIn(t, "discover-c"); !slices.Equal(got, []string{"c", "b"}) {
		t.Fatalf("sticky request with a sparse 429 made upstream attempts %v, want [c b]", got)
	}
	idC := f.prefix + "c"
	if observed, _ := f.manager.GetByID(idC); observed == nil || observed.Quota.Signals["Anthropic-Ratelimit-Unified-7d-Reset"] != "" || IsAuthAvailableForModel(observed, f.model, time.Now()) {
		t.Fatalf("c after the sparse 429 = %#v, want a Retry-After-only snapshot and a cooldown", observed)
	}

	f.set("c", false, 0)
	if _, _, errReset := f.manager.ResetQuota(context.Background(), idC); errReset != nil {
		t.Fatalf("ResetQuota(c) error = %v", errReset)
	}
	if got := []string{f.servedIn(t, "fresh-1"), f.servedIn(t, "fresh-2")}; !slices.Equal(got, []string{"c", "c"}) {
		t.Fatalf("fresh sessions after c's cooldown served %v, want [c c] (c still resets first)", got)
	}

	f.set("c", false, 60*time.Hour)
	if got := []string{f.servedIn(t, "fresh-3"), f.servedIn(t, "fresh-4"), f.servedIn(t, "fresh-5")}; !slices.Equal(got, []string{"c", "b", "b"}) {
		t.Fatalf("fresh sessions after c reports a later reset served %v, want [c b b]", got)
	}
}

func TestManagerSoonestResetForgetsWeeklyResetOfAnotherAccount(t *testing.T) {
	withQuotaCooldownEnabled(t)
	f := newSoonestResetFixture(t, "identity", false)
	if got := f.served(t, 4); !slices.Equal(got, []string{"a", "b", "c", "b"}) {
		t.Fatalf("discovery then steady state served %v, want [a b c b]", got)
	}
	f.set("b", true, 0)
	if got := f.execute(t); !slices.Equal(got, []string{"b", "c"}) {
		t.Fatalf("sparse 429 on b made upstream attempts %v, want [b c]", got)
	}
	idB := f.prefix + "b"
	f.set("b", false, 0)
	if _, _, errReset := f.manager.ResetQuota(context.Background(), idB); errReset != nil {
		t.Fatalf("ResetQuota(b) error = %v", errReset)
	}

	// The credential now belongs to another account, whose weekly window resets in 60h.
	f.set("b", false, 60*time.Hour)
	f.switchAccount(t, "b")
	if got := f.served(t, 2); !slices.Equal(got, []string{"b", "c"}) {
		t.Fatalf("after b changed account served %v, want [b c]: the new account gets one probe, then ranks by its own 60h reset", got)
	}
}

func TestManagerSoonestResetNewAccountDoesNotInheritSnapshot(t *testing.T) {
	f := newSoonestResetFixture(t, "identity-snapshot", false)
	if got := f.served(t, 4); !slices.Equal(got, []string{"a", "b", "c", "b"}) {
		t.Fatalf("discovery then steady state served %v, want [a b c b]", got)
	}

	// b's complete snapshot (24h, the earliest) came from its first account. The new account
	// answers without quota headers, so nothing replaces that snapshot.
	f.mu.Lock()
	f.quiet["b"] = true
	f.mu.Unlock()
	f.switchAccount(t, "b")
	if got := f.served(t, 3); !slices.Equal(got, []string{"b", "c", "c"}) {
		t.Fatalf("after b changed account served %v, want [b c c]: one probe of the new account, then c (48h) and not b by the old account's 24h reset", got)
	}
}

// switchAccount makes the credential of account belong to another account under the same ID.
func (f *soonestResetFixture) switchAccount(t *testing.T, account string) {
	t.Helper()
	relogged, _ := f.manager.GetByID(f.prefix + account)
	relogged.Metadata["email"] = "another-" + account + "@example.invalid"
	if _, errUpdate := f.manager.Update(context.Background(), relogged); errUpdate != nil {
		t.Fatalf("Update(%s) error = %v", account, errUpdate)
	}
}

func TestManagerSoonestResetOlderStreamKeepsNewerQuota(t *testing.T) {
	ctx := context.Background()
	prefix := "soonest-reset-stream-order-"
	model := "claude-soonest-reset-stream-order"
	manager := NewManager(nil, &SoonestResetSelector{}, nil)
	manager.SetRetryConfig(0, 0, 0)

	now := time.Now()
	var mu sync.Mutex
	weekly := map[string]time.Time{"a": now.Add(72 * time.Hour), "b": now.Add(24 * time.Hour), "c": now.Add(48 * time.Hour)}
	answer := func(ctx context.Context, auth *Auth) string {
		account := strings.TrimPrefix(auth.ID, prefix)
		mu.Lock()
		defer mu.Unlock()
		internallogging.SetResponseHeaders(ctx, soonestResetWeeklyHeaders(weekly[account]))
		return account
	}
	streamAnswered := make(chan time.Time, 1)
	finishStream := make(chan struct{})
	manager.RegisterExecutor(&continuityTestExecutor{
		provider: "claude",
		execFn: func(ctx context.Context, auth *Auth, _ cliproxyexecutor.Request, _ cliproxyexecutor.Options) (cliproxyexecutor.Response, error) {
			return cliproxyexecutor.Response{Payload: []byte(answer(ctx, auth))}, nil
		},
		streamFn: func(ctx context.Context, auth *Auth, _ cliproxyexecutor.Request, _ cliproxyexecutor.Options) (*cliproxyexecutor.StreamResult, error) {
			account := answer(ctx, auth)
			streamAnswered <- time.Now()
			chunks := make(chan cliproxyexecutor.StreamChunk, 1)
			chunks <- cliproxyexecutor.StreamChunk{Payload: []byte(account)}
			go func() {
				<-finishStream
				close(chunks)
			}()
			return &cliproxyexecutor.StreamResult{Chunks: chunks}, nil
		},
	})
	for _, account := range []string{"a", "b", "c"} {
		id := prefix + account
		registry.GetGlobalRegistry().RegisterClient(id, "claude", []*registry.ModelInfo{{ID: model}})
		t.Cleanup(func() { registry.GetGlobalRegistry().UnregisterClient(id) })
		if _, errRegister := manager.Register(ctx, &Auth{ID: id, Provider: "claude", Status: StatusActive}); errRegister != nil {
			t.Fatalf("Register(%s) error = %v", id, errRegister)
		}
	}
	served := func() string {
		t.Helper()
		response, errExecute := manager.Execute(ctx, []string{"claude"}, cliproxyexecutor.Request{Model: model}, cliproxyexecutor.Options{Metadata: map[string]any{}})
		if errExecute != nil {
			t.Fatalf("Execute() error = %v", errExecute)
		}
		return string(response.Payload)
	}
	if got := []string{served(), served(), served(), served()}; !slices.Equal(got, []string{"a", "b", "c", "b"}) {
		t.Fatalf("discovery then steady state served %v, want [a b c b]", got)
	}

	// A stream to b reads b's 24h reset and stays open.
	stream, errStream := manager.ExecuteStream(ctx, []string{"claude"}, cliproxyexecutor.Request{Model: model}, cliproxyexecutor.Options{Metadata: map[string]any{}})
	if errStream != nil {
		t.Fatalf("ExecuteStream() error = %v", errStream)
	}
	drained := make(chan struct{})
	go func() {
		for range stream.Chunks {
		}
		close(drained)
	}()
	streamHeadersAt := <-streamAnswered
	for !time.Now().After(streamHeadersAt) {
		runtime.Gosched()
	}

	// While the stream is open, b reports a later reset than c.
	mu.Lock()
	weekly["b"] = now.Add(60 * time.Hour)
	mu.Unlock()
	if got := []string{served(), served()}; !slices.Equal(got, []string{"b", "c"}) {
		t.Fatalf("while the stream is open served %v, want [b c]: b reports 60h, so c (48h) resets first", got)
	}

	close(finishStream)
	<-drained
	if got := served(); got != "c" {
		t.Fatalf("after the older stream ended served %q, want c: the stream's earlier 24h headers replaced b's newer 60h reset", got)
	}
}

func TestManagerSoonestResetUsedUpTopTierYieldsToLowerTier(t *testing.T) {
	withQuotaCooldownEnabled(t)
	now := time.Now()
	snapshot := func(weeklyIn time.Duration, fiveHourStatus string) map[string]string {
		return map[string]string{
			"Anthropic-Ratelimit-Unified-Status":    fiveHourStatus,
			"Anthropic-Ratelimit-Unified-5h-Status": fiveHourStatus,
			"Anthropic-Ratelimit-Unified-5h-Reset":  strconv.FormatInt(now.Add(time.Hour).Unix(), 10),
			"Anthropic-Ratelimit-Unified-7d-Status": "allowed",
			"Anthropic-Ratelimit-Unified-7d-Reset":  strconv.FormatInt(now.Add(weeklyIn).Unix(), 10),
		}
	}
	tests := []struct {
		name      string
		high, low map[string]string
		want      []string
		wantErr   bool
	}{
		{name: "a used-up top tier yields to a usable lower tier", high: snapshot(24*time.Hour, "rejected"), low: snapshot(48*time.Hour, "allowed"), want: []string{"low"}},
		{name: "a usable top tier keeps priority over an earlier lower-tier reset", high: snapshot(96*time.Hour, "allowed"), low: snapshot(time.Hour, "allowed"), want: []string{"high"}},
		{name: "when every tier is used up the top tier is still tried", high: snapshot(24*time.Hour, "rejected"), low: snapshot(time.Hour, "rejected"), want: []string{"high"}, wantErr: true},
	}
	for _, mode := range []string{"plain", "session-affinity", "session-affinity-without-session"} {
		for i, tt := range tests {
			t.Run(mode+"/"+tt.name, func(t *testing.T) {
				ctx := context.Background()
				prefix := "soonest-reset-tier-" + mode + "-" + strconv.Itoa(i) + "-"
				model := "claude-soonest-reset-tier-" + mode + "-" + strconv.Itoa(i)
				var selector Selector = &SoonestResetSelector{}
				if mode != "plain" {
					affinity := NewSessionAffinitySelector(selector)
					t.Cleanup(affinity.Stop)
					selector = affinity
				}
				manager := NewManager(nil, selector, nil)
				manager.SetRetryConfig(0, 0, 1)

				snapshots := map[string]map[string]string{"high": tt.high, "low": tt.low}
				var mu sync.Mutex
				var attempts []string
				manager.RegisterExecutor(&mockCustomErrorExecutor{
					identifier: "claude",
					executeFn: func(ctx context.Context, auth *Auth, _ cliproxyexecutor.Request, _ cliproxyexecutor.Options) (cliproxyexecutor.Response, error) {
						tier := strings.TrimPrefix(auth.ID, prefix)
						mu.Lock()
						attempts = append(attempts, tier)
						mu.Unlock()
						headers := http.Header{}
						for name, value := range snapshots[tier] {
							headers.Set(name, value)
						}
						internallogging.SetResponseHeaders(ctx, headers)
						if snapshots[tier]["Anthropic-Ratelimit-Unified-5h-Status"] == "rejected" {
							return cliproxyexecutor.Response{}, soonestResetSparseLimitError{retryAfter: time.Hour}
						}
						return cliproxyexecutor.Response{Payload: []byte(tier)}, nil
					},
				})
				for tier, priority := range map[string]string{"high": "10", "low": "0"} {
					id := prefix + tier
					registry.GetGlobalRegistry().RegisterClient(id, "claude", []*registry.ModelInfo{{ID: model}})
					t.Cleanup(func() { registry.GetGlobalRegistry().UnregisterClient(id) })
					auth := &Auth{ID: id, Provider: "claude", Status: StatusActive, Attributes: map[string]string{"priority": priority},
						Quota: QuotaState{ObservedAt: now.Add(-time.Minute), Signals: snapshots[tier]}}
					if _, errRegister := manager.Register(ctx, auth); errRegister != nil {
						t.Fatalf("Register(%s) error = %v", id, errRegister)
					}
				}

				opts := cliproxyexecutor.Options{Metadata: map[string]any{}}
				if mode == "session-affinity" {
					opts.Headers = http.Header{"X-Session-Id": {"new-session"}}
				}
				response, errExecute := manager.Execute(ctx, []string{"claude"}, cliproxyexecutor.Request{Model: model}, opts)
				if !slices.Equal(attempts, tt.want) {
					t.Fatalf("upstream attempts = %v, want %v (max-retry-credentials 1)", attempts, tt.want)
				}
				if tt.wantErr {
					if errExecute == nil {
						t.Fatalf("Execute() = %q, want the top tier's 429", response.Payload)
					}
					return
				}
				if errExecute != nil || string(response.Payload) != tt.want[0] {
					t.Fatalf("Execute() = %q, %v; want %s", response.Payload, errExecute, tt.want[0])
				}
			})
		}
	}
}

func TestManagerSoonestResetAffinityReleaseWithoutAffinity(t *testing.T) {
	f := newSoonestResetFixture(t, "release", false)
	f.mu.Lock()
	f.quiet["a"] = true
	f.mu.Unlock()
	if got := f.served(t, 4); !slices.Equal(got, []string{"a", "b", "c", "b"}) {
		t.Fatalf("discovery then steady state served %v, want [a b c b]", got)
	}

	// The v8 session-affinity release for a's bindings, with session affinity disabled.
	if result := f.manager.InvalidateAuthSessionAffinity(f.prefix + "a"); result.Active || result.Removed != 0 {
		t.Fatalf("release without session affinity = %+v, want inactive with nothing removed", result)
	}
	if got := f.served(t, 2); !slices.Equal(got, []string{"b", "b"}) {
		t.Fatalf("after the release served %v, want [b b]: a's spent probe must stay spent", got)
	}
}
