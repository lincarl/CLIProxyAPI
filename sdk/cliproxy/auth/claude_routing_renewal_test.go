package auth

import (
	"context"
	"net/http"
	"slices"
	"testing"
	"time"

	"github.com/router-for-me/CLIProxyAPI/v8/internal/config"
	"github.com/router-for-me/CLIProxyAPI/v8/internal/logging"
	"github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/executor"
)

func TestClaudeRenewalDuringGeneration(t *testing.T) {
	for _, transport := range []string{"normal", "stream"} {
		for _, change := range []string{"renew", "rejection", "replacement", "registration", "reset", "verify", "unknown owner"} {
			t.Run(transport+"/"+change, func(t *testing.T) {
				now := time.Now().Truncate(time.Second)
				b := claudeResetAuth("b", now, time.Time{})
				b.Metadata = map[string]any{"account_uuid": "first", "access_token": "old", "refresh_token": "original"}
				if change == "unknown owner" {
					delete(b.Metadata, "account_uuid")
				}
				m := claudeResetManager(t, false, claudeResetAuth("a", now, now.Add(24*time.Hour)), b)
				renew := func() {
					base, _ := m.GetByID("b")
					next := base.Clone()
					next.Metadata["access_token"], next.Metadata["refresh_token"] = "new", "rotated"
					if change == "replacement" {
						next.Metadata["account_uuid"] = "second"
					}
					var err error
					if change == "registration" {
						_, err = m.Register(t.Context(), next)
					} else {
						_, err = m.UpdateRefreshedAuth(t.Context(), base, next)
					}
					if err != nil {
						t.Fatal(err)
					}
					current, _ := m.GetByID("b")
					if current.CredentialVersion <= base.CredentialVersion {
						t.Fatal("renewal did not change credential version")
					}
					switch change {
					case "reset":
						if _, _, err := m.ResetQuota(t.Context(), "b"); err != nil {
							t.Fatal(err)
						}
					case "verify":
						m.MarkResult(t.Context(), Result{Provider: "claude", AuthID: "b", Model: "claude-weekly", Success: true, CompletedResponse: true, OperatorVerify: true, CredentialVersion: current.CredentialVersion, RegistrationEpoch: current.RegistrationEpoch})
					}
				}
				var attempts []string
				headers := http.Header{claudeWeekHeader: {now.Add(12 * time.Hour).Format(time.RFC3339)}}
				if change == "rejection" {
					headers.Set("Anthropic-Ratelimit-Unified-5h-Status", "rejected")
				}
				var streamCtx context.Context
				chunks := make(chan executor.StreamChunk, 1)
				m.RegisterExecutor(&claudeCancellationTestExecutor{
					executeFn: func(ctx context.Context, a *Auth) (executor.Response, error) {
						attempts = append(attempts, a.ID)
						if len(attempts) == 1 {
							renew()
							logging.SetResponseHeaders(ctx, headers)
						}
						return executor.Response{Payload: []byte(a.ID)}, nil
					},
					streamFn: func(ctx context.Context, a *Auth) (*executor.StreamResult, error) {
						attempts = append(attempts, a.ID)
						streamCtx = ctx
						logging.SetResponseHeaders(ctx, headers)
						chunks <- executor.StreamChunk{Payload: []byte(a.ID)}
						return &executor.StreamResult{Chunks: chunks}, nil
					},
				})
				if transport == "stream" {
					stream, err := m.ExecuteStream(t.Context(), []string{"claude"}, executor.Request{Model: "claude-weekly"}, executor.Options{Stream: true})
					if err != nil {
						t.Fatal(err)
					}
					first := <-stream.Chunks
					if string(first.Payload) != "b" || first.Err != nil {
						t.Fatal("expected first chunk from b")
					}
					renew()
					if change == "verify" || change == "reset" {
						logging.SetResponseHeaders(streamCtx, headers)
					}
					close(chunks)
					for chunk := range stream.Chunks {
						if chunk.Err != nil {
							t.Fatal(chunk.Err)
						}
					}
				} else if got := serveClaude(t, m); got != "b" {
					t.Fatalf("first discovery went to %s", got)
				}
				current, _ := m.GetByID("b")
				if current.Success != 0 && change != "verify" || current.Failed != 0 || current.InferenceVerified != (change == "verify") || current.Unavailable || current.Quota.Exceeded || current.LastError != nil || current.Metadata["access_token"] != "new" {
					t.Fatal("late result changed credential health or grant")
				}
				if m.IsAuthAvailableForModel(current, "claude-weekly", time.Now()) == (change == "rejection") {
					t.Errorf("unexpected availability after %s", change)
				}
				want := []string{"b", "a", "a"}
				switch change {
				case "renew":
					want = []string{"b", "b", "b"}
				case "replacement", "registration", "reset":
					want = []string{"b", "b", "a"}
				}
				serveClaude(t, m)
				serveClaude(t, m)
				if !slices.Equal(attempts, want) {
					t.Errorf("upstream attempts %v, want %v", attempts, want)
				}
			})
		}
	}
}

func TestClaudeRenewalKeepsScopedRejectionWithoutCooldown(t *testing.T) {
	now := time.Now()
	b := claudeResetAuth("b", now, time.Time{})
	b.Metadata = map[string]any{"access_token": "old", "refresh_token": "same-grant"}
	m := claudeResetManager(t, false, b)
	cfg := &config.Config{}
	cfg.Claude.ModelLevelCooling = true
	m.SetConfig(cfg)
	old, _ := m.GetByID("b")
	ctx := withDispatchedRoutingQuotaModel(logging.WithResponseHeadersHolder(t.Context()), old, "claude-weekly")
	at := now.Add(-40 * time.Minute)
	logging.SetResponseHeadersAt(ctx, http.Header{"Anthropic-Ratelimit-Unified-5h-Status": {"rejected"}}, at)
	updated := old.Clone()
	updated.Metadata["access_token"] = "new"
	if _, err := m.Update(t.Context(), updated); err != nil {
		t.Fatal(err)
	}
	retry := time.Hour
	m.MarkResult(ctx, Result{AuthID: "b", Provider: "claude", Model: "claude-weekly", Error: &Error{HTTPStatus: 429}, RetryAfter: &retry, AccessToken: "old", RefreshToken: "same-grant", CredentialVersion: old.CredentialVersion, RegistrationEpoch: old.RegistrationEpoch})
	current, _ := m.GetByID("b")
	if current.Failed != 0 || current.LastError != nil || !IsAuthAvailableForModel(current, "claude-weekly", now) {
		t.Fatal("stale 429 changed health or created a cooldown")
	}
	if m.IsAuthAvailableForModel(current, "claude-weekly", now) || !m.IsAuthAvailableForModel(current, "claude-other", now) {
		t.Error("only the original model should be unavailable")
	}
	if !m.IsAuthAvailableForModel(current, "claude-weekly", at.Add(46*time.Minute)) {
		t.Error("rejection outlived its original receipt")
	}
}

func TestClaudeStickyExpiredWeeklyReset(t *testing.T) {
	for _, reply := range []string{"missing", "expired", "expired with denial"} {
		t.Run(reply, func(t *testing.T) {
			now := time.Now().Truncate(time.Second)
			m := claudeResetManager(t, true, claudeResetAuth("a", now.Add(-time.Hour), now.Add(48*time.Hour)), claudeResetAuth("b", now.Add(-time.Hour), now.Add(24*time.Hour)))
			var attempts []string
			m.RegisterExecutor(&mockCustomErrorExecutor{identifier: "claude", executeFn: func(ctx context.Context, a *Auth, _ executor.Request, _ executor.Options) (executor.Response, error) {
				attempts = append(attempts, a.ID)
				if len(attempts) == 2 {
					h := http.Header{"Anthropic-Ratelimit-Unified-5h-Status": {"allowed"}}
					if reply != "missing" {
						h.Set(claudeWeekHeader, now.Add(-24*time.Hour).Format(time.RFC3339))
					}
					if reply == "expired with denial" {
						h.Set("Anthropic-Ratelimit-Unified-7d-Status", "rejected")
					}
					logging.SetResponseHeaders(ctx, h)
				}
				return executor.Response{Payload: []byte(a.ID)}, nil
			}})
			for i, session := range []string{"bound", "bound", "fresh"} {
				if i == 1 {
					recordClaudeHeaders(m, "a", now.Add(-time.Minute), http.Header{claudeWeekHeader: {now.Add(12 * time.Hour).Format(time.RFC3339)}})
				}
				if _, err := m.Execute(t.Context(), []string{"claude"}, executor.Request{Model: "claude-weekly"}, executor.Options{Headers: http.Header{"X-Session-Id": {session}}}); err != nil {
					t.Fatal(err)
				}
			}
			if !slices.Equal(attempts, []string{"b", "b", "a"}) {
				t.Errorf("upstream attempts %v, want b b a", attempts)
			}
			b, _ := m.GetByID("b")
			if m.IsAuthAvailableForModel(b, "claude-weekly", time.Now()) == (reply == "expired with denial") {
				t.Error("weekly status did not control eligibility")
			}
			if got := routingResetForSelection(t.Context(), b, now.Add(time.Hour), "claude-weekly"); !got.at.Equal(now.Add(24 * time.Hour)) {
				t.Errorf("retained weekly reset %v, want original deadline", got.at)
			}
		})
	}
}

func TestClaudeSuppliedRejectionKeepsOriginalAge(t *testing.T) {
	now := time.Now().Truncate(time.Second)
	at := now.Add(-40 * time.Minute)
	b := claudeResetAuth("b", now, time.Time{})
	b.Quota.ObserveResponseHeadersForProvider("claude", http.Header{
		claudeWeekHeader:                        {now.Add(time.Hour).Format(time.RFC3339)},
		"Anthropic-Ratelimit-Unified-5h-Status": {"rejected"},
		"Anthropic-Ratelimit-Unified-5h-Reset":  {now.Add(2 * time.Hour).Format(time.RFC3339)},
	}, at)
	m := claudeResetManager(t, false, claudeResetAuth("a", now, now.Add(24*time.Hour)), b)
	if got := serveClaude(t, m); got != "a" {
		t.Fatalf("before sparse response got %s, want a", got)
	}
	recordClaudeHeaders(m, "b", now.Add(-time.Minute), http.Header{"Anthropic-Ratelimit-Unified-7d-Status": {"allowed"}})
	recordClaudeHeaders(m, "b", at.Add(-time.Minute), http.Header{"Anthropic-Ratelimit-Unified-5h-Status": {"allowed"}})
	if got := serveClaude(t, m); got != "a" {
		t.Errorf("sparse response released b, got %s", got)
	}
	current, _ := m.GetByID("b")
	if m.IsAuthAvailableForModel(current, "claude-weekly", at.Add(44*time.Minute)) || !m.IsAuthAvailableForModel(current, "claude-weekly", at.Add(46*time.Minute)) {
		t.Error("five-hour rejection must age from its original receipt")
	}
	recordClaudeHeaders(m, "b", now, http.Header{"Anthropic-Ratelimit-Unified-5h-Status": {"allowed"}})
	if got := serveClaude(t, m); got != "b" {
		t.Errorf("fresh recovery did not restore b, got %s", got)
	}
}
