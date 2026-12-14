# Claude weekly reset routing

Use `routing.strategy: earliest-reset` or keep `routing.strategy: soonest-reset`.
Both names select the same strategy on startup and reload. Switching between
these two spellings keeps the selector and its session bindings. The default
remains `round-robin`.

## How requests move

The proxy keeps a healthy sticky session on its account. For an unbound
generation it first checks model support, pins, cooldowns, quota availability
and priority. Inside the highest usable tier, it gives each Claude account
missing a weekly deadline one ordinary generation, in ID order. A valid future
deadline skips discovery even if it came from an earlier session, a supplied
snapshot or an older response.

Once those turns are spent, the earliest future
`anthropic-ratelimit-unified-7d-reset` wins. Equal ranks rotate. An account
whose turn yielded no weekly header ranks behind known deadlines. If no
deadlines are known, eligible accounts rotate. A five-hour reset never decides
the order. Both five-hour and weekly exhaustion can make an account unavailable.
A usable lower tier takes over when needed. The SDK's session affinity selector
also checks quota before reusing a binding or selecting a priority tier when
called directly. If all tiers are exhausted, the proxy refuses the request
without trying a rejected account.

Discovery uses the request already being routed. It sends no status request,
background inference or duplicate generation. A token count and a selection
without generation spend no turn. A 429 can still cause normal failover within
the configured retry limits. For example, with weekly resets in 72, 24 and 48
hours for A, B and C, the following are the actual upstream attempts.

| Starting state | Attempts for successive new requests |
|---|---|
| All three deadlines known | B, B |
| Only C missing | C, B, B |
| No deadlines known | A, B, C, B |
| All known, B returns a 429 with only Retry-After | B then C on the same request, C while B cools, B after cooldown if still earliest |

The built-in Claude executor learns from replies. Explicitly configured quota
providers keep #8948's existing refresh behavior. Home mode delegates selection
to Home. This patch adds no quota calls or storage.

## Lifetime and scope

- The proxy keeps the most recently received valid weekly deadline for ranking
  until it passes or a newer valid deadline replaces it. A missing, malformed
  or already expired date at receipt leaves that order intact. A late stream
  cannot replace a newer deadline with its earlier headers. The 45-minute
  freshness limit still applies to usage and exhaustion. Sparse replies keep
  supplied five-hour and weekly evidence at its original age. The retained
  deadline alone cannot clear a newer rejection. A rejection still counts
  when the reset in the same reply has already passed. When an SDK executor
  returns quota headers for only one window, the other window keeps its
  original age.
- The selector reserves the turn at selection time, even if the request fails.
  Concurrent generations share that reservation. After the reported weekly
  boundary passes, one more turn can learn the next deadline. This also
  applies to a plugin deadline that was valid when received. Corrections no
  more than 84 hours after the last probed boundary count as the same rollover.
  Without a reported weekly boundary there is no timer to retry discovery.
- By default a model switch reuses the credential's deadline and discovery
  record. With `claude.model-level-cooling: true`, #8948 keeps separate
  observations by resolved upstream model. Each such pool can need its own
  discovery turn. Returning to a known pool reuses its order. A credential-wide
  observation can still cover multiple models. Plugin model restrictions apply.
- Restarting loses in-memory observations and reservations. Removal and
  re-registration, account replacement and a manual quota reset can also
  require discovery again. Both `account_uuid` and `accountUuid` identify the
  Claude account. Re-registering a cloned credential for another account
  drops inherited routing observations and keeps newly supplied evidence.
  If tokens rotate during a generation, a matching account identity or
  unchanged renewal grant lets routing use timestamped headers
  from that request. They cannot change credential health or start a cooldown.
  A manual reset or successful operator verification also blocks these late
  observations in the affected pool. Rebuilding the selector clears its
  reservations, but an available weekly deadline still skips discovery.
- #8948 retains at most 64 native scopes per credential. A discarded scope can
  lose its deadline. The selector holds 4,096 credential and pool reservations
  in total. At capacity, new unknowns get no discovery preference and existing
  entries stay put. Removing a credential frees its entries. Ordinary traffic
  can still supply a missing deadline.

## Maintain the series

1. Start from the official v8.1.25 commit
   `4481f79016da72643d06e06989b570cef92de95e`. The first patch adapts the net
   diff of [#8948](https://github.com/router-for-me/CLIProxyAPI/pull/8948) by
   @notdenied, from `0fa60fe5f5609d701509c6392d1f415603d7025f` to
   `8b7615a25f8ed12727f2a6614f51a5f1d3df1fc5`, to the shared SDK's quota
   reset, result handling and provider selection. Keep the import separate from
   local fixes. Exclude dev merges and the old #7206 scheduler.
2. Keep the Claude changes and the compatibility name together. The original
   [contract](contract.py) comes unchanged from
   `5dccd4b19d7bcf46c6c6c1516a2c1ae1d6853fb0`. Preserve its path, mode and
   all 21 checks. The old fork's fallback to an exhausted account is deliberately
   absent.
3. Keep the original order of all ten patches from
   `60c4f9a7395c20c140d244740a766158137efbae..63c697e63bf352d6d0bf5da581141001c43d8e47`.
   Apply the follow-up fixes for Claude quota handling and SDK affinity last.
   [The checker](../claude-login-alert/README.md) warns only for a provider-confirmed
   Claude sign-in deadline in the next 72 hours. Its signed credential metadata
   and delivery state are independent of routing.
4. For a newer release, test the stock build and the pinned import separately
   before carrying local changes forward. Compare the import's stable patch ID
   with the pinned range. Check for upstream changes to model scope, account
   identity, the two selection paths and header timestamps. Retire a local
   behavior only when the release passes its focused tests and the binary gate.

## Verify locally

Use Go 1.26.10, Python 3.11 or later and OpenSSL. Run from the checkout root
with the intended Go binary on PATH. Use a fresh work directory for each
contract run. Keep extracted source trees outside the checkout during the
full suite because repository checks scan Go source recursively.

```sh
mkdir -p dev-temp
git diff --exit-code 5dccd4b19 -- fork/soonest-reset/contract.py
git diff --check v8.1.25..HEAD
git diff --name-only --diff-filter=ACMR -z v8.1.25..HEAD -- '*.go' | xargs -0 gofmt -l
go test -count=1 -run 'Claude|EarliestReset|RoutingQuota|SoonestReset' ./sdk/cliproxy/auth ./sdk/cliproxy
go test -race -count=1 -run 'Claude(WeeklyRanking|Discovery|KnownWeekly|FiveHour)|EarliestReset|RoutingQuota|SoonestReset' ./sdk/cliproxy/auth ./sdk/cliproxy
python3 -B -m unittest discover -s fork/claude-login-alert
go test ./...
go build -o dev-temp/cli-proxy-api ./cmd/server
python3 -I fork/soonest-reset/contract.py --binary dev-temp/cli-proxy-api --workdir dev-temp/contract --report dev-temp/contract.json
```

The formatting check should print nothing. Require all 17 checker tests and
all 21 contract checks. The contract starts disposable local processes with
synthetic credentials and a fake Anthropic endpoint. Exit 1 means a failed
assertion. Exit 2 means setup failed or a check could not run. Neither passes.

The original contract exercises the compatibility name. To check the canonical
name too, change only the two strategy inputs in a disposable copy. Keep all
assertions, identifiers and expected attempts identical.

```sh
sed 's/config_path, "soonest-reset"/config_path, "earliest-reset"/;s/auth_dir, "soonest-reset"/auth_dir, "earliest-reset"/' fork/soonest-reset/contract.py > dev-temp/earliest.py
python3 -I dev-temp/earliest.py --binary dev-temp/cli-proxy-api --workdir dev-temp/earliest --report dev-temp/earliest.json
```

The contract starts cold. Use `TestClaudeKnownWeeklyOrderAndSparseFailover`
to check the 429 path with all three accounts already known. The unmodified
import passes that control even though cold discovery keeps picking A.
`TestClaudeWeeklyRankingOutlivesUsage` uses explicit receipts at 44 minutes,
46 minutes and six hours to catch the separate change in ranking at 45 minutes.
`TestClaudeDiscoveryOnlyMissingWeeklyResets` checks the attempt sequences above
and switches models with shared and separate pools.
