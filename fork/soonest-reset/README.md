# Soonest-reset routing patch

This folder belongs to the lincarl fork only. It holds the tools to keep the
`routing.strategy: soonest-reset` patch on top of official CLIProxyAPI releases
and to tell when an official release no longer needs it.

## Patch series

The series sits on an official stable tag, oldest commit first. It was first
cut on v8.1.0 and replayed onto v8.1.20.

1. `feat(routing): add soonest-reset credential routing strategy`. The net diff
   of upstream PR [#7206](https://github.com/router-for-me/CLIProxyAPI/pull/7206)
   at head `0457a2a4632c53f19611d402bb2b9b02b7aa6db0`, authored by OmarAlex24.
   The commit message lists the six PR commits and the conflict resolutions on
   v8.1.0 and v8.1.20.
2. `fix(routing): keep the case-insensitive round-robin rotation key`. A
   compatibility fix for v8.1.0, kept apart from the import.
3. `chore(fork): add soonest-reset contract check and replay procedure`. This
   folder.
4. `fix(routing): keep token counts from spending soonest-reset discovery`.
5. `fix(routing): keep a Claude weekly reset through a Retry-After-only answer`.
6. `chore(fork): cover token counts and Retry-After-only 429s in the contract`.
7. `fix(routing): retain the Claude weekly reset where answers are observed`.
8. `chore(fork): cover a sticky Retry-After-only 429 in the contract`.
9. `fix(routing): keep a newer Claude quota snapshot when an older stream ends`.
10. `fix(routing): rank a Claude credential that changed account as a new one`.
11. `fix(routing): keep a fresh Claude weekly rejection over a passed retained reset`.
12. `fix(routing): let a used-up Claude top tier yield to a usable lower tier`.
13. `fix(routing): keep the v8 session-affinity release away from soonest-reset probes`.
14. `chore(fork): require one upstream attempt per steady-state request in the contract`.
15. `docs(fork): document the v8.1.20 review fixes and remaining limits`.
16. `chore(fork): gate the used-up top tier in the contract and identify checks`.
17. `fix(routing): attribute Claude answers to the attempt's account and harden the gate`.
18. `fix(routing): treat another account's Claude answer as stale and tighten the gate`.

Commits 2, 4, 5, 7, 9 to 13, 17 and 18 are fork fixes on top of the import.
Commits 4, 5 and 7 fix routing blockers that reviews of real Claude traffic
found. Commit 7 replaces the selector cache that commit 5 added. Commits 9 to 13
fix defects that two independent reviews of the v8.1.20 replay reproduced, and
commits 17 and 18 fix defects that two narrower reviews of the later changes
found. Commit 4 needed a conflict resolution on v8.1.20, which its message
records.

PR #7206 was closed without being merged; its head is unchanged. A newer head is
a candidate for review, not an automatic source. Re-pin it only after reviewing
the new diff, and keep the import commit equal to the PR diff.

## Behavior

- The strategy is opt-in. Set `routing.strategy: soonest-reset` in
  `config.yaml`, through hot reload, or with `PATCH /v8/management/config` or
  `PUT /v8/management/config/routing/strategy`. The deprecated
  `/v0/management/routing/strategy` endpoint still rejects the value. Aliases
  are `soonestreset`, `reset-first` and `resetfirst`.
- The manager first narrows the candidates as for every strategy, which keeps
  model eligibility, cooldowns, retries and failover. Inside the highest
  available priority tier the selector picks the credential whose weekly window
  (`anthropic-ratelimit-unified-7d-reset`) resets soonest.
- The 5-hour reset does not affect the order. A used-up 5-hour or weekly
  window, with status `rejected` or utilization of 1 or more, sorts the
  credential last until that window resets. A 429 still puts the credential in
  cooldown, and the request fails over to the next soonest credential.
- When Claude reports every credential of the top tier used up, the highest
  lower tier with a usable credential takes new requests instead, so that a
  request with `max-retry-credentials: 1` does not spend its only attempt on a
  429. A tier with one usable credential keeps its priority. When every tier is
  used up, the top tier is still tried, as before. Codex and other providers
  never make a tier yield.
- With session affinity, existing bindings stay on their credential. Only new
  sessions follow the ranking. Changing `routing.strategy` by hot reload builds
  a new session-affinity selector, so existing bindings are lost and the next
  request of each session picks again. Stock v8.1.20 does the same on every
  strategy switch, for example from `round-robin` to `fill-first` with the same
  affinity settings. Keeping the bindings would need a change to the shared
  session-affinity code, so the patch leaves it.
- The v8 session-affinity release (`DELETE /v8/management/routing/session-affinity`)
  only releases bindings. With affinity disabled it reports `"active": false`
  and leaves soonest-reset untouched.
- Session affinity forwards a credential's removal (`InvalidateAuth`) to a
  custom fallback selector that implements it, as PR #7206 does. soonest-reset
  does not implement it; it drops probe records in `ForgetAuthUpTo`, and its
  exported `ForgetAuth` does the same for callers of earlier versions.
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
  answer does not renew it, and an older one never replaces a newer one.
  soonest-reset ranks by it while the stored headers carry no valid weekly
  reset, which includes a malformed one. It ends a used-up window that the
  stored headers report only if it was still ahead when they were observed, so
  a fresh weekly rejection without a reset is not cancelled by an older reset
  that had already passed.
- Claude headers are stamped with the time they arrived, not the time the
  request finished, and older headers never replace newer ones. A long stream
  therefore cannot bring back the reset it saw at its start.
- Every Claude snapshot and probe records the account it came from (account
  UUID or email). When the credential belongs to another account, its stored
  headers and retained reset are ignored and it gets one probe like a new
  credential. An answer counts for the account its attempt was made for. An
  answer for the account the credential belonged to before an account change is
  treated like one for a superseded credential version: the Manager records
  nothing from it, neither headers, cooldown nor verification. A retry after a
  401 refresh counts for the account of the refreshed credential, and an
  operator verification that the previous account answered fails with
  `credential_superseded`. A credential-wide failure keeps the account of the
  headers it keeps.
- When an update adds an account detail to a credential, such as the account
  UUID, and nothing in it contradicts the account a snapshot came from, the
  snapshot and the retained reset learn it at once. The probe record learns it
  at the credential's next fresh selection. A later replacement that keeps the
  email is then still recognized.
- When a known weekly reset passes, the credential is probed once more for that
  rollover. Rollovers less than half a window apart (3.5 days for Claude) count
  as one.
- A credential still unknown after its probe ranks after every credential with
  a known reset and before used-up ones. Equal ranks take turns.
- The probe record holds at most 4096 credentials and evicts nothing. Past the
  cap, new credentials are not probed and rank as unknown. Removing a
  credential, also through a config reload, drops its record, so it is probed
  again when it returns. Disabling it or changing its weight does not. A
  credential ID that moves to another provider is probed again. A hot
  reload that builds a new selector, such as a change of the session-affinity
  settings, starts with an empty record.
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

Exit code 0 means every check passed, 1 means a check failed and 2 means a
harness or setup error. Exit 2 covers a missing binary, a proxy that exits, a
timeout, a SIGINT, SIGTERM or SIGHUP to the harness, and a failed prerequisite.
In each case the harness stops the proxy and writes the report, with a
`harness_error` field and the checks that ran before the error. Exit 1 therefore
always means a check was evaluated and failed. A request counts as served by one
account only when it made exactly one upstream attempt, so an extra attempt
fails the steady state checks. Every upstream call made during the request
counts, of either kind. A call of the other kind, such as a token count during a
message request, is listed as `count:<account>` or `message:<account>` and
fails the check. An attempt the fake upstream rejects for an unknown credential
counts too, recorded as `unrecognized-credential` without the credential value.
Failover checks compare the exact attempts.

An answer counts as complete only when it parses. A message must be a JSON
`message` with a stop reason. In a stream every event must parse, none may be an
`error`, a `message_delta` must give a stop reason, and the last event must be
`message_stop`. A token count must return an integer `input_tokens`. A cooldown
reading from v8 management must be a list; a listing without one, such as
`null` in Home mode, is a harness error and never counts as no cooldown.

Each check in the report has a stable `id`, the run name and a short name, such
as `plain.earliest-weekly-reset`. Its `check` text is the name earlier reports
used. `stock_expected` says whether a release without the patch is expected to
`pass` or `fail` it, and `stock_failure_reason` says why for each expected
failure. A stock failure of a check whose `stock_expected` is `pass` means a
broken build or harness, not missing support. A check whose prerequisite check
failed is not evaluated: it is not passed, its `detail` starts with
`not evaluated:`, `harness_error` names it, and the run exits 2. The report keeps
the same fields as before. Today only `used-up-tier.lower-tier-takes-request` has
a prerequisite, `used-up-tier.top-tier-used-up-not-cooling`.

The binary runs with a minimal environment, a `HOME` inside the work folder, no
`.env`, and `SSL_CERT_FILE` pointing at a throwaway test CA. All outbound traffic
goes to a local CONNECT proxy, which serves `api.anthropic.com` from the fake and
refuses every other host. Claude OAuth credentials always connect to
`api.anthropic.com`, so the fake intercepts TLS with that CA. No real credential,
account or model request is involved. The report lists the refused outbound
attempts, such as version checks.

The checks, in six runs of the binary:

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
- With a used-up top tier and one allowed attempt (`request-retry: 0`,
  `max-retry-credentials: 1`). Discovery answers are successful but report a
  used-up window, the 5-hour one for a and c and the weekly one for b, so
  nothing cools down. The check `used-up-tier.top-tier-used-up-not-cooling`
  confirms that through v8 management. From then on a, b and c answer 429.
  The check `used-up-tier.lower-tier-takes-request` requires that the next two
  requests, streaming and not, each make exactly one upstream attempt, to z in
  the lower tier, and succeed. A tier yields only when every account in it is
  used up, so passing needs both kinds of used-up window recognized.

Expected stock failures, each with `stock_expected: fail`:

| Check ID | Why a release without the patch fails it |
|---|---|
| `plain.earliest-weekly-reset` | soonest-reset is routed like round-robin |
| `plain.blocked-account-skipped` | soonest-reset is routed like round-robin |
| `plain.reload-back-to-soonest-reset` | soonest-reset is routed like round-robin |
| `affinity.earliest-weekly-reset` | soonest-reset is routed like round-robin |
| `count-tokens.discovery-kept` | soonest-reset is routed like round-robin |
| `sparse-429.earliest-weekly-reset` | soonest-reset is routed like round-robin |
| `sparse-429.last-known-reset` | soonest-reset is routed like round-robin |
| `sticky-sparse-429.sticky-failover` | soonest-reset is routed like round-robin |
| `sticky-sparse-429.fresh-sessions-prefer-c` | soonest-reset is routed like round-robin |
| `sticky-sparse-429.fresh-sessions-follow-resets` | soonest-reset is routed like round-robin |
| `used-up-tier.lower-tier-takes-request` | the selector gets only the top tier, so the one allowed attempt goes to a used-up account and returns its 429 |

Results with the 21 checks, as the contract of commit 18 evaluates them:

| Build | Passed | Failed |
|---|---|---|
| Stock v8.1.20 | 10 of 21 | the 11 expected stock failures; the used-up tier gave attempts `[a]`, `[b]` and two 429s |
| Patch at commit 8 (`1683ba4b4`) | 20 of 21 | `used-up-tier.lower-tier-takes-request`, with attempts `[b]`, `[c]` and two 429s |
| Patch at commit 17 (`f59709988`) | 21 of 21 | none; attempts `[z]`, `[z]` |
| Patch at commit 18 | 21 of 21 | none; attempts `[z]`, `[z]` |

Before commit 16 the contract had 19 checks. Stock v8.1.0 and v8.1.20 passed 9
of them, because they treat `soonest-reset` as round-robin. On v8.1.0, without
commit 7 the patch passed 17 (the two sticky checks failed), and without commits
4, 5 and 7 it passed 13 of the first 15. Weekly rollover and the probe bounds
need a controllable clock, so unit tests cover them. The contract covers commit
12 through the used-up tier run. Commits 9, 10, 11, 13, 17 and 18 are covered by
their Go regression tests in `sdk/cliproxy/auth`, not by the contract.

## Weekly replay

`replay.sh` replays the series onto a new official tag. It never pushes,
publishes, builds images or deploys. Use a Go toolchain at least as new as the
tag's `go.mod` requires.

```sh
GOPATH="$HOME/dev-tools/gopath" fork/soonest-reset/replay.sh \
  --onto v8.1.21 \
  --series v8.1.20..feat/soonest-reset-routing-v8.1.20 \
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
5. It runs the contract on the patched build. Exit 5 means a failed check and
   exit 6 a harness error or failed prerequisite. On the stock build too, a
   contract exit 2 stops the replay with exit 6 and is never read as missing
   support.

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
- The retained weekly reset, the account check, the header arrival time and the
  tier rule cover Claude only. Codex snapshots can lose their windows the same
  way, and Codex runs the stock image.
- An account change is recognized by the account UUID or email in the
  credential. A credential that carries neither cannot be told apart. Cooldowns
  that the previous account earned stay on the credential ID, as for every
  strategy.
- Reset timestamps are not checked against the window length. A malformed far
  future reset would rank a credential behind every credential with a sooner
  reset until it reports another one. Each upstream controls its own rank, so a
  relay behind a Claude API key with a custom `base_url` that reports a near
  reset attracts the new sessions of its tier.
- The Manager calls the selector with the provider `mixed` and no model, so
  equally ranked credentials take turns in one rotation shared by every model,
  and Codex websocket clients lose their preference for websocket-capable
  credentials.
- Codex live calls and the Codex alpha search pick a credential without
  recording the answer, so after a restart they can spend a Codex credential's
  probe. Claude is not affected.
- The contract covers the behavior of commits 1 to 8 and 12. A stock release
  that passes it could still lack the fixes of commits 9, 10, 11, 13, 17 and 18,
  so check those before retiring the patch.
- The account an attempt was made for is recorded for messages, streams, the
  retry after a 401 refresh and operator verification. Token counts do not
  record it, so a token count answered across an account change still updates
  the new account's cooldown and counters, as in stock releases. Token counts
  record no quota headers, so the ranking is not affected.
- The harness cannot stop the proxy when it is itself killed with SIGKILL.
- `replay.sh` matches the upstream remote by the end of its URL and checks the
  release on GitHub by tag name. It does not compare the tag's commit with
  GitHub.

## Known issues outside the patch

- `TestAIStudioExecutorClaudeMalformedFunctionCallCancelAfterErrorRecordsConductorFailure`
  in `internal/runtime/executor` is flaky upstream. It failed 6 of 30 runs on
  stock v8.1.0, and 26 of 90 on stock v8.1.20 against 28 of 90 on the patched
  build in alternating runs. A full `go test ./...` can fail on it, so rerun
  before treating a replay as broken.
- `TestClaudeCacheControlDocChecksDoNotMaterializeLargeMessagesArray` in the same
  package fails when its 20 ms time limit is exceeded. On stock v8.1.20 it
  failed 11 of 100 runs on an idle machine and 61 of 100 under CPU load.
- `TestInPlaceByteWritesAreReviewed` in `internal/util` scans every Go file
  under the checkout, including `dev-temp/`. A worktree left in `dev-temp/` makes
  it fail, so `replay.sh` removes its worktrees when it succeeds.
