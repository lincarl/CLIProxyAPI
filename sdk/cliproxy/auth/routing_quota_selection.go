package auth

import (
	"context"
	"strings"
	"time"
)

type routingQuotaSelectionViewsKey struct{}
type routingQuotaSelectionViewKey struct {
	auth  *Auth
	model string
}

type routingQuotaView struct {
	snapshot *RoutingQuotaSnapshot
	weekly   time.Time
}

// A fresh scope belongs to one pick over immutable scheduler observations.
// Reusing the caller's context across picks must not retain old quota views.
func withRoutingQuotaSelectionViews(ctx context.Context) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	return context.WithValue(ctx, routingQuotaSelectionViewsKey{}, make(map[routingQuotaSelectionViewKey]routingQuotaView))
}

func routingSnapshotForSelection(ctx context.Context, auth *Auth, now time.Time, model string) *RoutingQuotaSnapshot {
	return routingViewForSelection(ctx, auth, now, model).snapshot
}

func routingViewForSelection(ctx context.Context, auth *Auth, now time.Time, model string) routingQuotaView {
	if ctx != nil {
		if views, ok := ctx.Value(routingQuotaSelectionViewsKey{}).(map[routingQuotaSelectionViewKey]routingQuotaView); ok {
			key := routingQuotaSelectionViewKey{auth, model}
			if view, exists := views[key]; exists {
				// Age and reset eligibility can change while a pick is in progress.
				view.snapshot = routingSnapshotWindows(view.snapshot, now, routingQuotaMaxAge, model)
				return view
			}
			view := routingViewForAuth(auth, now, model)
			views[key] = view
			return view
		}
	}
	return routingViewForAuth(auth, now, model)
}

func routingResetForSelection(ctx context.Context, auth *Auth, now time.Time, model string) routingResetChoice {
	view := routingViewForSelection(ctx, auth, now, model)
	reset := routingResetForSnapshot(view.snapshot, now, model)
	if auth == nil || !strings.EqualFold(auth.Provider, "claude") || reset.rank == 1 {
		return reset
	}
	if view.weekly.After(now) {
		return routingResetChoice{at: view.weekly, rank: 1}
	}
	return routingResetChoice{rollover: view.weekly}
}
