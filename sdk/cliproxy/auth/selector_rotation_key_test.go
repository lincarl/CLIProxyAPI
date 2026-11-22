package auth

import (
	"context"
	"testing"

	cliproxyexecutor "github.com/router-for-me/CLIProxyAPI/v8/sdk/cliproxy/executor"
)

func TestRoundRobinSelectorPick_ModelSpellingsShareRotation(t *testing.T) {
	t.Parallel()

	selector := &RoundRobinSelector{}
	auths := []*Auth{{ID: "a"}, {ID: "b"}}

	var got []string
	for _, model := range []string{"claude-sonnet-4-5", "Claude-Sonnet-4-5", "CLAUDE-SONNET-4-5"} {
		picked, err := selector.Pick(context.Background(), "claude", model, cliproxyexecutor.Options{}, auths)
		if err != nil {
			t.Fatalf("Pick(%q) error = %v", model, err)
		}
		got = append(got, picked.ID)
	}
	if want := []string{"a", "b", "a"}; got[0] != want[0] || got[1] != want[1] || got[2] != want[2] {
		t.Fatalf("picks across model spellings = %v, want %v", got, want)
	}
}
