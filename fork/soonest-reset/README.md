# Soonest-reset routing patch

This folder belongs to the lincarl fork only. It holds the tools to keep the
`routing.strategy: soonest-reset` patch on top of official CLIProxyAPI releases
and to tell when an official release no longer needs it.

## Patch series

The series sits on an official stable tag, oldest commit first.

1. `feat(routing): add soonest-reset credential routing strategy`. The net diff
   of upstream PR [#7206](https://github.com/router-for-me/CLIProxyAPI/pull/7206)
   at head `0457a2a4632c53f19611d402bb2b9b02b7aa6db0`, authored by OmarAlex24.
   The commit message lists the six PR commits and the two conflict resolutions.
2. `fix(routing): keep the case-insensitive round-robin rotation key`. A
   compatibility fix for v8.1.0, kept apart from the import.
3. `chore(fork): add soonest-reset contract check and replay procedure`. This
   folder.
4. `fix(routing): keep token counts from spending soonest-reset discovery`.
5. `fix(routing): keep a Claude weekly reset through a Retry-After-only answer`.
6. `chore(fork): cover token counts and Retry-After-only 429s in the contract`.
7. `fix(routing): retain the Claude weekly reset where answers are observed`.
8. `chore(fork): cover a sticky Retry-After-only 429 in the contract`.

Commits 2, 4, 5 and 7 are fork fixes on top of the import. Commits 4, 5 and 7
fix routing blockers that reviews of real Claude traffic found. Commit 7
replaces the selector cache that commit 5 added.

A newer head of PR #7206 is a candidate for review, not an automatic source.
Re-pin it only after reviewing the new diff, and keep the import commit equal to
the PR diff.

## Behavior

- The strategy is opt-in. Set `routing.strategy: soonest-reset` in
  `config.yaml`, through hot reload, or with `PATCH /v8/management/config` or
  `PUT /v8/management/config/routing/strategy`. The deprecated
  `/v0/management/routing/strategy` endpoint still rejects the value. Aliases
  are `soonestreset`, `reset-first` and `resetfirst`.
- The manager first narrows the candidates as for every strategy, which keeps
  model eligibility, cooldowns, priority tiers, retries and failover. Inside the
  highest available priority tier the selector picks the credential whose
  weekly window (`anthropic-ratelimit-unified-7d-reset`) resets soonest.
- The 5-hour reset does not affect the order. A used-up 5-hour or weekly
  window, with status `rejected` or utilization of 1 or more, sorts the
  credential last until that window resets. A 429 still puts the credential in
  cooldown, and the request fails over to the next soonest credential.
- With session affinity, existing bindings stay on their credential. Only new
  sessions follow the ranking.
- The signals are the passive quota headers the proxy already stores from each
  upstream response. Nothing is polled, no token is fetched or refreshed for
  this, and no auth file or priority is written.
- `round-robin`, `weighted-round-robin` and `fill-first` behave as before.

### Unknown and stale signals

Quota snapshots live in memory, so after a restart every reset is unknown. The
selector then sends one ordinary client request (a probe) to each credential of
the top tier whose weekly reset is unknown, lowest ID first, and ranks it by the
headers that come back. Bounds:

- One probe per credential. A probe is spent when the pick is made, even if the
  request fails before it reaches upstream. Concurrent picks probe each
  credential once.
- Token counts (`/v1/messages/count_tokens`) are ranked like messages but never
  spend a probe, because the proxy does not record their headers.
- Each answer replaces the stored headers, so a Claude 429 with only
  `Retry-After` would erase a known weekly reset. The proxy therefore keeps the
  last valid weekly reset of each Claude credential separately, set wherever it
  accepts an answer's headers, for sticky and fresh requests alike. A sparse
  answer does not renew it, an older one never replaces a newer one, and it is
  ignored once the credential belongs to another account (a different account
  UUID or email). soonest-reset ranks by it only while the stored headers carry
  no weekly reset.
- When a known weekly reset passes, the credential is probed once more for that
  rollover. Rollovers less than half a window apart (3.5 days for Claude) count
  as one.
- A credential still unknown after its probe ranks after every credential with
  a known reset and before used-up ones. Equal ranks take turns.
- The probe record holds at most 4096 credentials and evicts nothing. Past the
  cap, new credentials are not probed and rank as unknown. Removing a credential
  drops its record.
- Cooldowns apply before ranking, so a probe never goes to a cooling credential.

### Scope taken from the PR

The PR ranks more than Claude OAuth accounts. Claude API-key credentials are
ranked by the same headers. Codex credentials are ranked by their primary and
secondary windows. Other providers carry no windows, so each credential gets one
probe and then they take turns, which matches round-robin on a stable pool.
Mixed-provider routes rank the pooled candidates. `weight` is ignored. In Home
mode, Home schedules credentials and the strategy does not apply.

## Contract check

`contract.py` runs a built binary against a local fake Anthropic upstream with
four synthetic Claude OAuth credentials and a disposable configuration. It needs
`python3` and `openssl`.

```sh
python3 -I fork/soonest-reset/contract.py \
  --binary ./cli-proxy-api \
  --workdir dev-temp/contract-run \
  --report dev-temp/contract-run.json
```

Exit code 0 means every check passed, 1 means a check failed and 2 means a setup
error.

The binary runs with a minimal environment, a `HOME` inside the work folder, no
`.env`, and `SSL_CERT_FILE` pointing at a throwaway test CA. All outbound traffic
goes to a local CONNECT proxy, which serves `api.anthropic.com` from the fake and
refuses every other host. Claude OAuth credentials always connect to
`api.anthropic.com`, so the fake intercepts TLS with that CA. No real credential,
account or model request is involved. The report lists the refused outbound
attempts, such as version checks.

The checks, in five runs of the binary:

- Without session affinity, with `soonest-reset` in the config file. Discovery
  reaches each top-tier credential once. New requests, streaming and not, go to
  the earliest weekly reset although another credential has the earliest 5-hour
  reset. A 429 on that credential fails over to the next soonest in the same
  request, and the blocked credential stays skipped. A switch to `round-robin`
  through v8 management rotates the available credentials, and a config file
  edit back to `soonest-reset` routes to the soonest available one again. The
  lower priority tier is never used.
- With session affinity. Discovery reaches each credential once, new sessions go
  to the earliest weekly reset, and a session bound during discovery stays on
  its credential.
- With token counts before messages. Three token counts after the start do not
  stop the following messages from discovering every credential and then going
  to the earliest weekly reset.
- With a Retry-After-only 429. The earliest-reset credential answers once with
  a 429 that carries only `Retry-After`. The request fails over, the credential
  cools down, and the harness waits until v8 management reports the cooldown
  over. The credential then gets the next request by its last known reset and,
  once it reports a later reset, hands the traffic on.
- With session affinity and a sticky Retry-After-only 429. c resets first and
  is discovered last. Its next request is sticky and gets a 429 with only
  `Retry-After`, which fails over in the same request. After the cooldown,
  fresh sessions go to c again, and once c reports a later reset they follow
  the real order.

Stock v8.1.0 passes 9 of the 19 checks, because it treats `soonest-reset` as
round-robin. The patched build passes all 19. Without commit 7 it passes 17:
the two sticky checks fail. Without commits 4, 5 and 7 it passed 13 of the
first 15. Weekly rollover and the probe bounds need a controllable clock, so
unit tests cover them.

## Weekly replay

`replay.sh` replays the series onto a new official tag. It never pushes,
publishes, builds images or deploys. Use a Go toolchain at least as new as the
tag's `go.mod` requires.

```sh
GOPATH="$HOME/dev-tools/gopath" fork/soonest-reset/replay.sh \
  --onto v8.1.1 \
  --series v8.1.0..feat/soonest-reset-routing \
  --go ~/dev-tools/go-1.26.10/go/bin/go
```

`GOPATH` is optional. It keeps the module cache with the other development
tools instead of in `~/go`.

It stops at the first failure:

1. It checks that the tag is a published, non-prerelease GitHub release of
   router-for-me/CLIProxyAPI and that the local tag matches the upstream remote.
2. It builds the stock release and runs the contract on it. Exit 10 means the
   stock release passes. Retire the patch and use the official release.
3. It cherry-picks the series onto the tag as `feat/soonest-reset-routing-<tag>`.
   Exit 3 means a conflict.
4. It checks gofmt, builds, and runs `go test ./...` (`--quick` tests only the
   changed packages). Exit 4 means a failure.
5. It runs the contract on the patched build. Exit 5 means a failure.

Exit 0 leaves a local branch ready for review and the binary under
`dev-temp/replay/<tag>-<time>/`. The next week, pass the new branch as the
series, for example `--series v8.1.1..feat/soonest-reset-routing-v8.1.1`.

On a conflict, resolve it by hand on a new branch from the tag. Keep the import
commit equal to the PR diff, put any compatibility change in its own commit, and
run the contract again.

## Retirement rule

The contract decides. When the stock build of an official stable release passes
every check, the patch is no longer needed, whatever the upstream design looks
like. Until then, keep replaying.

## Remaining limits of the patch

- A credential whose weekly reset was never learned, and whose one probe got
  no weekly reset back (a transport error, an error without quota headers, or
  a `Retry-After`-only 429), ranks as unknown until a restart or its removal.
  It still gets traffic when every known credential is cooling or used up.
- The retained weekly reset covers Claude only. Codex snapshots can lose their
  windows the same way.
- An account change is recognized by the account UUID or email in the
  credential. A credential that carries neither cannot be told apart.
- The probe record is kept per credential ID. A credential that changes account
  keeps its spent probe, so the new account ranks as unknown until a restart or
  its removal.
- Reset timestamps are not checked against the window length. A malformed far
  future reset would rank a credential behind every credential with a sooner
  reset until it reports another one.

## Known issues outside the patch

- `TestAIStudioExecutorClaudeMalformedFunctionCallCancelAfterErrorRecordsConductorFailure`
  in `internal/runtime/executor` is flaky upstream. It failed 6 of 30 runs on
  stock v8.1.0. A full `go test ./...` can fail on it, so rerun before treating
  a replay as broken.
- `TestInPlaceByteWritesAreReviewed` in `internal/util` scans every Go file
  under the checkout, including `dev-temp/`. A worktree left in `dev-temp/` makes
  it fail, so `replay.sh` removes its worktrees when it succeeds.
