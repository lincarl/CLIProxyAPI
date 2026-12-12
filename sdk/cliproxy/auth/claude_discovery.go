package auth

import (
	"cmp"
	"context"
	"math"
	"strings"
	"sync"
	"time"
)

type claudeDiscoveryKey struct{}

type claudeDiscoveryRequest struct {
	discovery   *claudeDiscovery
	modelScoped bool
}

type claudeDiscovery struct {
	mu    sync.Mutex
	spent map[claudeDiscoveryPool]claudeDiscoveryRecord
}

type claudeDiscoveryPool struct {
	id, model string
}

type claudeDiscoveryRecord struct {
	epoch, owner    uint64
	reset, rollover time.Time
}

func reserveClaudeDiscovery(ctx context.Context, a *Auth, model string, choice routingResetChoice) bool {
	if ctx == nil || !choice.at.IsZero() || !strings.EqualFold(a.Provider, "claude") {
		return false
	}
	request, ok := ctx.Value(claudeDiscoveryKey{}).(claudeDiscoveryRequest)
	if !ok {
		return false
	}
	pool := claudeDiscoveryPool{id: a.ID}
	if request.modelScoped {
		pool.model = canonicalModelLookupKey(model)
	}
	discovery := request.discovery
	discovery.mu.Lock()
	defer discovery.mu.Unlock()
	prev, exists := discovery.spent[pool]
	if exists {
		version := cmp.Or(
			cmp.Compare(a.RegistrationEpoch, prev.epoch),
			cmp.Compare(a.quotaOwnerVersion, prev.owner),
			a.Quota.routingResetAt.Compare(prev.reset),
		)
		// Treat corrections within half a week as the same rollover.
		if version < 0 || version == 0 && !choice.rollover.After(prev.rollover.Add(84*time.Hour)) {
			return false
		}
	} else if len(discovery.spent) >= 4096 {
		return false
	}
	if discovery.spent == nil {
		discovery.spent = make(map[claudeDiscoveryPool]claudeDiscoveryRecord)
	}
	discovery.spent[pool] = claudeDiscoveryRecord{a.RegistrationEpoch, a.quotaOwnerVersion, a.Quota.routingResetAt, choice.rollover}
	return true
}

func (s *EarliestResetSelector) ForgetAuthUpTo(id string, epoch, generation uint64) {
	if generation != math.MaxUint64 {
		return
	}
	s.claude.mu.Lock()
	defer s.claude.mu.Unlock()
	for pool, record := range s.claude.spent {
		if pool.id == id && record.epoch <= epoch {
			delete(s.claude.spent, pool)
		}
	}
}
