package auth

import "context"

type quotaObservationSkippedKey struct{}

// withQuotaObservationSkipped marks a selection whose result is recorded with
// SkipQuotaObservation, so soonest-reset ranks it as usual but spends no probe on it.
func withQuotaObservationSkipped(ctx context.Context) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	return context.WithValue(ctx, quotaObservationSkippedKey{}, true)
}

func quotaObservationSkipped(ctx context.Context) bool {
	if ctx == nil {
		return false
	}
	skipped, _ := ctx.Value(quotaObservationSkippedKey{}).(bool)
	return skipped
}
