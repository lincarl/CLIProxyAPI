package auth

import (
	"context"
	"net/http"
	"testing"
	"testing/synctest"
	"time"

	"github.com/router-for-me/CLIProxyAPI/v8/internal/logging"
	"github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/executor"
)

func TestClaudeRenewalRespectsHeaderlessVerification(t *testing.T) {
	for _, tc := range []struct {
		name                                         string
		scoped, sameModel, headersBefore, newRequest bool
		wantSonnet, wantOpus                         bool
	}{
		{name: "shared early headers", headersBefore: true, wantSonnet: true, wantOpus: true},
		{name: "shared late headers", wantSonnet: true, wantOpus: true},
		{name: "same model", sameModel: true, wantSonnet: true, wantOpus: true},
		{name: "separate early headers", scoped: true, headersBefore: true, wantOpus: true},
		{name: "separate late headers", scoped: true, wantOpus: true},
		{name: "same scoped model", scoped: true, sameModel: true, wantSonnet: true, wantOpus: true},
		{name: "new shared request", newRequest: true},
		{name: "new scoped request", scoped: true, sameModel: true, newRequest: true, wantOpus: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				m, a, upstream, sonnet, opus, _ := nativeVerifyFixture(t, "claude", tc.scoped)
				a.Metadata = map[string]any{"account_uuid": "one", "access_token": "old", "refresh_token": "original"}
				if _, err := m.Update(t.Context(), a); err != nil {
					t.Fatal(err)
				}
				verify := func() {
					t.Helper()
					model := opus
					if tc.sameModel {
						model = sonnet
					}
					verified, err := m.VerifyInference(t.Context(), a.ID, model)
					if err != nil || verified == nil || !verified.InferenceVerified {
						t.Fatalf("verify %s: %v", model, err)
					}
					time.Sleep(time.Second)
				}
				if tc.newRequest {
					verify()
				}
				time.Sleep(time.Second)
				upstream.onExecute = func(ctx context.Context, selected *Auth, req executor.Request, _ executor.Options) (executor.Response, error) {
					if req.Model != sonnet {
						t.Fatalf("dispatched %s, want %s", req.Model, sonnet)
					}
					rejection := http.Header{"Anthropic-Ratelimit-Unified-5h-Status": {"rejected"}}
					if tc.headersBefore {
						logging.SetResponseHeaders(ctx, rejection)
					}
					rotated := selected.Clone()
					rotated.Metadata["access_token"], rotated.Metadata["refresh_token"] = "new", "rotated"
					current, err := m.UpdateRefreshedAuth(t.Context(), selected, rotated)
					if err != nil || current == nil || current.CredentialVersion <= selected.CredentialVersion {
						t.Fatalf("renewal failed: %v", err)
					}
					time.Sleep(time.Second)
					if !tc.newRequest {
						verify()
					}
					if !tc.headersBefore {
						logging.SetResponseHeaders(ctx, rejection)
					}
					return executor.Response{Payload: []byte("ok")}, nil
				}
				if _, err := m.Execute(t.Context(), []string{"claude"}, executor.Request{Model: sonnet}, executor.Options{}); err != nil {
					t.Fatal(err)
				}
				current, _ := m.GetByID(a.ID)
				gotSonnet := m.IsAuthAvailableForModel(current, sonnet, time.Now())
				gotOpus := m.IsAuthAvailableForModel(current, opus, time.Now())
				if gotSonnet != tc.wantSonnet || gotOpus != tc.wantOpus {
					t.Errorf("available Sonnet=%t Opus=%t, want Sonnet=%t Opus=%t", gotSonnet, gotOpus, tc.wantSonnet, tc.wantOpus)
				}
			})
		})
	}
}
