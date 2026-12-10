package auth

import (
	"context"
	"errors"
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
	// afterAnswer, when set for an account, runs once after its next answer and before the
	// Manager records that answer.
	afterAnswer map[string]func()
	// rejectedToken is an access token the upstream answers with 401.
	rejectedToken string
	// onRefresh, when set, changes the credential a refresh returns.
	onRefresh func(*Auth)
}

// soonestResetFixtureExecutor is the fixture's executor; its Refresh applies the fixture's
// onRefresh.
type soonestResetFixtureExecutor struct {
	*mockCustomErrorExecutor
	f *soonestResetFixture
}

func (e *soonestResetFixtureExecutor) Refresh(_ context.Context, auth *Auth) (*Auth, error) {
	e.f.mu.Lock()
	onRefresh := e.f.onRefresh
	e.f.mu.Unlock()
	if onRefresh != nil {
		onRefresh(auth)
	}
	return auth, nil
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
		sparse:      map[string]bool{},
		quiet:       map[string]bool{},
		afterAnswer: map[string]func(){},
	}
	f.manager.SetRetryConfig(0, 0, 0)
	answer := func(ctx context.Context, auth *Auth) (string, error) {
		f.mu.Lock()
		defer f.mu.Unlock()
		account := strings.TrimPrefix(auth.ID, f.prefix)
		if f.rejectedToken != "" && authAccessToken(auth) == f.rejectedToken {
			return "", &Error{HTTPStatus: http.StatusUnauthorized, Message: "Your authentication token has been invalidated. Please try signing in again."}
		}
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
	f.manager.RegisterExecutor(&soonestResetFixtureExecutor{f: f, mockCustomErrorExecutor: &mockCustomErrorExecutor{
		identifier: "claude",
		executeFn: func(ctx context.Context, auth *Auth, _ cliproxyexecutor.Request, _ cliproxyexecutor.Options) (cliproxyexecutor.Response, error) {
			attempted := strings.TrimPrefix(auth.ID, f.prefix)
			f.mu.Lock()
			f.attempts = append(f.attempts, attempted)
			f.mu.Unlock()
			account, err := answer(ctx, auth)
			f.mu.Lock()
			after := f.afterAnswer[attempted]
			delete(f.afterAnswer, attempted)
			f.mu.Unlock()
			if after != nil {
				after()
			}
			return cliproxyexecutor.Response{Payload: []byte(account)}, err
		},
		countFn: func(ctx context.Context, auth *Auth, _ cliproxyexecutor.Request, _ cliproxyexecutor.Options) (cliproxyexecutor.Response, error) {
			_, err := answer(ctx, auth)
			return cliproxyexecutor.Response{Payload: []byte(`{"input_tokens":1}`)}, err
		},
	}})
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
	f.updateAuth(t, account, func(auth *Auth) { auth.Metadata["email"] = "another-" + account + "@example.invalid" })
}

// updateAuth applies change to the credential of account through Manager.Update.
func (f *soonestResetFixture) updateAuth(t *testing.T, account string, change func(*Auth)) {
	t.Helper()
	updated, _ := f.manager.GetByID(f.prefix + account)
	change(updated)
	if _, errUpdate := f.manager.Update(context.Background(), updated); errUpdate != nil {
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

func TestManagerSoonestResetStreamOfPreviousAccountDoesNotRankNewAccount(t *testing.T) {
	ctx := context.Background()
	prefix := "soonest-reset-stream-account-"
	model := "claude-soonest-reset-stream-account"
	manager := NewManager(nil, &SoonestResetSelector{}, nil)
	manager.SetRetryConfig(0, 0, 0)

	now := time.Now()
	var mu sync.Mutex
	weekly := map[string]time.Time{"a": now.Add(72 * time.Hour), "b": now.Add(24 * time.Hour), "c": now.Add(48 * time.Hour)}
	quiet := map[string]bool{}
	answer := func(ctx context.Context, auth *Auth) string {
		account := strings.TrimPrefix(auth.ID, prefix)
		mu.Lock()
		defer mu.Unlock()
		if !quiet[account] {
			internallogging.SetResponseHeaders(ctx, soonestResetWeeklyHeaders(weekly[account]))
		}
		return account
	}
	streamAnswered := make(chan struct{}, 1)
	finishStream := make(chan struct{})
	manager.RegisterExecutor(&continuityTestExecutor{
		provider: "claude",
		execFn: func(ctx context.Context, auth *Auth, _ cliproxyexecutor.Request, _ cliproxyexecutor.Options) (cliproxyexecutor.Response, error) {
			return cliproxyexecutor.Response{Payload: []byte(answer(ctx, auth))}, nil
		},
		streamFn: func(ctx context.Context, auth *Auth, _ cliproxyexecutor.Request, _ cliproxyexecutor.Options) (*cliproxyexecutor.StreamResult, error) {
			account := answer(ctx, auth)
			streamAnswered <- struct{}{}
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
		auth := &Auth{ID: id, Provider: "claude", Status: StatusActive, Metadata: map[string]any{"email": account + "@example.invalid"}}
		if _, errRegister := manager.Register(ctx, auth); errRegister != nil {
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

	// A stream to b reads the first account's 24h reset. While it is open, the credential
	// changes account; the new account answers without quota headers.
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
	<-streamAnswered
	mu.Lock()
	quiet["b"] = true
	mu.Unlock()
	relogged, _ := manager.GetByID(prefix + "b")
	relogged.Metadata["email"] = "another-b@example.invalid"
	if _, errUpdate := manager.Update(ctx, relogged); errUpdate != nil {
		t.Fatalf("Update(b) error = %v", errUpdate)
	}
	close(finishStream)
	<-drained

	if got := []string{served(), served(), served()}; !slices.Equal(got, []string{"b", "c", "c"}) {
		t.Fatalf("after the stream of b's first account ended served %v, want [b c c]: one probe of the new account, then c (48h), not b by the first account's 24h reset", got)
	}
}

func TestManagerSoonestResetCredentialWideFailureKeepsSnapshotAccount(t *testing.T) {
	withQuotaCooldownEnabled(t)
	f := newSoonestResetFixture(t, "credential-wide", false)
	if got := f.served(t, 4); !slices.Equal(got, []string{"a", "b", "c", "b"}) {
		t.Fatalf("discovery then steady state served %v, want [a b c b]", got)
	}
	idB := f.prefix + "b"
	if observed, _ := f.manager.GetByID(idB); observed == nil || len(observed.ModelStates) == 0 {
		t.Fatalf("b has no model state, so a credential-wide failure would not take the model-independent path: %#v", observed)
	}

	// b changes account, then a model-independent, credential-wide failure without quota
	// headers is recorded.
	f.mu.Lock()
	f.quiet["b"] = true
	f.mu.Unlock()
	f.switchAccount(t, "b")
	f.manager.MarkResult(context.Background(), Result{
		AuthID: idB, Provider: "claude", CredentialScope: true,
		Error: &Error{HTTPStatus: http.StatusInternalServerError, Message: "credential failure"},
	})
	if _, _, errReset := f.manager.ResetQuota(context.Background(), idB); errReset != nil {
		t.Fatalf("ResetQuota(b) error = %v", errReset)
	}
	if got := f.served(t, 3); !slices.Equal(got, []string{"b", "c", "c"}) {
		t.Fatalf("after the failure served %v, want [b c c]: the first account's 24h reset must not rank the new account", got)
	}
}

func TestManagerSoonestResetAccountThatGainedUUIDIsReprobedWhenReplaced(t *testing.T) {
	f := newSoonestResetFixture(t, "identity-uuid", false)
	if got := f.served(t, 4); !slices.Equal(got, []string{"a", "b", "c", "b"}) {
		t.Fatalf("discovery then steady state served %v, want [a b c b]", got)
	}
	// b was probed knowing only its email. Its account UUID becomes known, and it serves again.
	f.updateAuth(t, "b", func(auth *Auth) { auth.Metadata["account_uuid"] = "b-first-account" })
	if got := f.servedIn(t, ""); got != "b" {
		t.Fatalf("after b gained its account UUID served %q, want b", got)
	}

	// Another account with the same email and a new UUID takes over and answers without
	// quota headers.
	f.mu.Lock()
	f.quiet["b"] = true
	f.mu.Unlock()
	f.updateAuth(t, "b", func(auth *Auth) { auth.Metadata["account_uuid"] = "b-second-account" })
	if got := f.served(t, 2); !slices.Equal(got, []string{"b", "c"}) {
		t.Fatalf("after b was replaced served %v, want [b c]: the new account gets one probe", got)
	}
}

func TestManagerSoonestResetWeightChangeKeepsSpentProbe(t *testing.T) {
	f := newSoonestResetFixture(t, "weight", false)
	f.mu.Lock()
	f.quiet["a"] = true
	f.mu.Unlock()
	if got := f.served(t, 4); !slices.Equal(got, []string{"a", "b", "c", "b"}) {
		t.Fatalf("discovery then steady state served %v, want [a b c b]", got)
	}

	// soonest-reset ignores weight, so a zero weight must not give a its probe back.
	f.updateAuth(t, "a", func(auth *Auth) {
		if auth.Attributes == nil {
			auth.Attributes = map[string]string{}
		}
		auth.Attributes[AttributeWeight] = "0"
	})
	if got := f.served(t, 2); !slices.Equal(got, []string{"b", "b"}) {
		t.Fatalf("after a's weight changed to zero served %v, want [b b]: a's probe stays spent", got)
	}
}

type invalidationRecordingSelector struct {
	mu          sync.Mutex
	invalidated []string
}

func (s *invalidationRecordingSelector) Pick(_ context.Context, _, _ string, _ cliproxyexecutor.Options, auths []*Auth) (*Auth, error) {
	return auths[0], nil
}

func (s *invalidationRecordingSelector) InvalidateAuth(authID string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.invalidated = append(s.invalidated, authID)
}

func TestSessionAffinityForwardsCredentialRemovalToCustomSelector(t *testing.T) {
	custom := &invalidationRecordingSelector{}
	affinity := NewSessionAffinitySelector(custom)
	t.Cleanup(affinity.Stop)
	manager := NewManager(nil, affinity, nil)
	ctx := context.Background()
	for _, id := range []string{"custom-selector-kept", "custom-selector-removed"} {
		if _, errRegister := manager.Register(ctx, &Auth{ID: id, Provider: "claude", Status: StatusActive}); errRegister != nil {
			t.Fatalf("Register(%s) error = %v", id, errRegister)
		}
	}

	manager.Remove(ctx, "custom-selector-removed")
	custom.mu.Lock()
	defer custom.mu.Unlock()
	if !slices.Equal(custom.invalidated, []string{"custom-selector-removed"}) {
		t.Fatalf("custom fallback selector got InvalidateAuth for %v, want [custom-selector-removed]", custom.invalidated)
	}
}

func TestManagerSoonestResetAnswerOfPreviousAccountDoesNotRankNewAccount(t *testing.T) {
	f := newSoonestResetFixture(t, "answer-account", false)
	if got := f.served(t, 4); !slices.Equal(got, []string{"a", "b", "c", "b"}) {
		t.Fatalf("discovery then steady state served %v, want [a b c b]", got)
	}

	// b's first account answers with its 24h reset, and the credential changes account before
	// the Manager records that answer. The new account answers without quota headers.
	f.mu.Lock()
	f.afterAnswer["b"] = func() {
		f.switchAccount(t, "b")
		f.mu.Lock()
		f.quiet["b"] = true
		f.mu.Unlock()
	}
	f.mu.Unlock()
	if got := f.servedIn(t, ""); got != "b" {
		t.Fatalf("served %q, want b", got)
	}
	if got := f.served(t, 3); !slices.Equal(got, []string{"b", "c", "c"}) {
		t.Fatalf("after the answer of b's first account served %v, want [b c c]: one probe of the new account, then c (48h)", got)
	}
}

func TestManagerSoonestResetRetryAfterRefreshRanksByNewAccount(t *testing.T) {
	f := newSoonestResetFixture(t, "refresh-account", false)
	f.updateAuth(t, "b", func(auth *Auth) {
		auth.Metadata["access_token"] = "b-first-token"
		auth.Metadata["refresh_token"] = "b-refresh-token"
	})
	if got := f.served(t, 4); !slices.Equal(got, []string{"a", "b", "c", "b"}) {
		t.Fatalf("discovery then steady state served %v, want [a b c b]", got)
	}

	// b's token is rejected, and the refresh hands the credential to another account, whose
	// weekly window resets in 60h. The retry with the new token succeeds.
	f.mu.Lock()
	f.rejectedToken = "b-first-token"
	f.weekly["b"] = time.Now().Add(60 * time.Hour)
	f.onRefresh = func(auth *Auth) {
		auth.Metadata["access_token"] = "b-second-token"
		auth.Metadata["email"] = "another-b@example.invalid"
	}
	f.mu.Unlock()
	if got := f.execute(t); !slices.Equal(got, []string{"b", "b"}) {
		t.Fatalf("401 then refresh made upstream attempts %v, want [b b]", got)
	}
	if got := f.served(t, 2); !slices.Equal(got, []string{"c", "c"}) {
		t.Fatalf("after the retry served %v, want [c c]: the retry's 60h reset ranks the new account after c (48h)", got)
	}
}

func TestManagerSoonestResetRateLimitOfPreviousAccountDoesNotCoolNewAccount(t *testing.T) {
	withQuotaCooldownEnabled(t)
	f := newSoonestResetFixture(t, "limit-account", false)
	if got := f.served(t, 4); !slices.Equal(got, []string{"a", "b", "c", "b"}) {
		t.Fatalf("discovery then steady state served %v, want [a b c b]", got)
	}

	// b's first account answers with a 429, and the credential changes account before the
	// Manager records that answer. The new account is not limited.
	f.set("b", true, 0)
	f.mu.Lock()
	f.afterAnswer["b"] = func() {
		f.switchAccount(t, "b")
		f.set("b", false, 0)
	}
	f.mu.Unlock()
	if got := f.execute(t); !slices.Equal(got, []string{"b", "c"}) {
		t.Fatalf("429 of b's first account made upstream attempts %v, want [b c]", got)
	}
	if observed, _ := f.manager.GetByID(f.prefix + "b"); observed == nil || !IsAuthAvailableForModel(observed, f.model, time.Now()) {
		t.Fatalf("b after its first account's 429 = %#v, want its new account available", observed)
	}
}

func TestVerifyInferenceAnsweredForPreviousClaudeAccountIsNotApplied(t *testing.T) {
	ctx := context.Background()
	id := "verify-claude-account-change"
	model := "claude-verify-account-change"
	manager := NewManager(nil, &RoundRobinSelector{}, nil)
	registry.GetGlobalRegistry().RegisterClient(id, "claude", []*registry.ModelInfo{{ID: model}})
	t.Cleanup(func() { registry.GetGlobalRegistry().UnregisterClient(id) })
	manager.RegisterExecutor(&continuityTestExecutor{
		provider: "claude",
		streamFn: func(ctx context.Context, _ *Auth, _ cliproxyexecutor.Request, _ cliproxyexecutor.Options) (*cliproxyexecutor.StreamResult, error) {
			// The first account answers, and the credential changes account before the
			// Manager records the answer.
			internallogging.SetResponseHeaders(ctx, soonestResetWeeklyHeaders(time.Now().Add(24*time.Hour)))
			relogged, _ := manager.GetByID(id)
			relogged.Metadata["email"] = "second@example.invalid"
			if _, errUpdate := manager.Update(ctx, relogged); errUpdate != nil {
				t.Errorf("Update() error = %v", errUpdate)
			}
			chunks := make(chan cliproxyexecutor.StreamChunk, 1)
			chunks <- cliproxyexecutor.StreamChunk{Payload: []byte("event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_1\",\"status\":\"completed\"}}\n\n")}
			close(chunks)
			return &cliproxyexecutor.StreamResult{Chunks: chunks}, nil
		},
	})
	auth := &Auth{ID: id, Provider: "claude", Status: StatusActive, Metadata: map[string]any{"email": "first@example.invalid"}}
	if _, errRegister := manager.Register(ctx, auth); errRegister != nil {
		t.Fatalf("Register() error = %v", errRegister)
	}

	verified, errVerify := manager.VerifyInference(ctx, id, model)
	var verifyErr *Error
	if !errors.As(errVerify, &verifyErr) || verifyErr.Code != "credential_superseded" {
		t.Fatalf("VerifyInference() error = %v, want credential_superseded", errVerify)
	}
	if verified == nil || verified.InferenceVerified || verified.Quota.Signals["Anthropic-Ratelimit-Unified-7d-Reset"] != "" {
		t.Fatalf("credential after the verification = %#v, want the second account neither verified nor carrying the first account's headers", verified)
	}
}

func TestManagerSoonestResetSnapshotKeepsUUIDLearnedWithoutNewHeaders(t *testing.T) {
	f := newSoonestResetFixture(t, "identity-uuid-quiet", false)
	if got := f.served(t, 4); !slices.Equal(got, []string{"a", "b", "c", "b"}) {
		t.Fatalf("discovery then steady state served %v, want [a b c b]", got)
	}
	// b's snapshot was taken knowing only its email. Its account UUID becomes known, and it
	// serves again without quota headers.
	f.mu.Lock()
	f.quiet["b"] = true
	f.mu.Unlock()
	f.updateAuth(t, "b", func(auth *Auth) { auth.Metadata["account_uuid"] = "b-first-account" })
	if got := f.servedIn(t, ""); got != "b" {
		t.Fatalf("after b gained its account UUID served %q, want b", got)
	}

	// Another account with the same email and a new UUID takes over.
	f.updateAuth(t, "b", func(auth *Auth) { auth.Metadata["account_uuid"] = "b-second-account" })
	if got := f.served(t, 2); !slices.Equal(got, []string{"b", "c"}) {
		t.Fatalf("after b was replaced served %v, want [b c]: one probe of the new account, then c (48h), not b by the first account's 24h reset", got)
	}
}
