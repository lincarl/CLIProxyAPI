package auth

import (
	"context"
	"net/http"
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
// reset; a credential set to sparse answers 429 with only Retry-After.
type soonestResetFixture struct {
	manager *Manager
	prefix  string
	model   string

	mu       sync.Mutex
	weekly   map[string]time.Time
	sparse   map[string]bool
	attempts []string
}

func newSoonestResetFixture(t *testing.T, name string) *soonestResetFixture {
	t.Helper()
	now := time.Now()
	f := &soonestResetFixture{
		manager: NewManager(nil, &SoonestResetSelector{}, nil),
		prefix:  "soonest-reset-compat-" + name + "-",
		model:   "claude-soonest-reset-compat-" + name,
		weekly: map[string]time.Time{
			"a": now.Add(72 * time.Hour),
			"b": now.Add(24 * time.Hour),
			"c": now.Add(48 * time.Hour),
		},
		sparse: map[string]bool{},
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
		if _, errRegister := f.manager.Register(context.Background(), &Auth{ID: id, Provider: "claude", Status: StatusActive}); errRegister != nil {
			t.Fatalf("Register(%s) error = %v", id, errRegister)
		}
	}
	return f
}

// execute sends one message and returns every upstream attempt it made.
func (f *soonestResetFixture) execute(t *testing.T) []string {
	t.Helper()
	f.mu.Lock()
	before := len(f.attempts)
	f.mu.Unlock()
	_, errExecute := f.manager.Execute(context.Background(), []string{"claude"}, cliproxyexecutor.Request{Model: f.model}, cliproxyexecutor.Options{Metadata: map[string]any{}})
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
		attempts := f.execute(t)
		if len(attempts) != 1 {
			t.Fatalf("message %d made upstream attempts %v, want exactly one", i, attempts)
		}
		accounts = append(accounts, attempts[0])
	}
	return accounts
}

func TestManagerSoonestResetTokenCountsDoNotSpendDiscovery(t *testing.T) {
	f := newSoonestResetFixture(t, "count")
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
	f := newSoonestResetFixture(t, "sparse")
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
