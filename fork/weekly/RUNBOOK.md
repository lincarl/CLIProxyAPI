# Weekly fork maintenance runbook

How to keep the fork's Claude image current with official CLIProxyAPI
releases. It covers the weekly result, the commands, troubleshooting and the
lessons from the first deployment. README.md describes the builder itself.

This branch is public. The updater that deploys images, its approved config,
host names, accounts, paths, results and logs are private and never belong
here. Placeholders in angle brackets stand for private values.

## Start with the status

1. Read the updater's Sunday result for the Claude app, or the message it
   sent. It is one of `current`, `updated`, `held` or `failed`.
2. `current` or `updated` means nothing to do. A week in which the official
   release, the commit its tag points to and the approved patch tip are all
   unchanged ends as `current`. The run then syncs fork `main`, builds
   nothing, sends no message and checks the running image ID and health.
3. `held` gives a reason. `STOPPED` means the app was stopped and left alone.
   A release that passes the contract without the patch also gives `held`.
   See "When stock passes".
4. `failed` gives the error. When a build ran, open the newest run folder in
   the updater's staging folder and read `output/result.json` (`status`,
   `stage`, `reason`), then follow "Troubleshooting".

A read-only check of what the next run would do, without building, syncing,
locking, writing or messaging:

```sh
<updater python> <updater scripts>/truenas_weekly_apps.py --claude-only --dry-run
```

It reports `current`, `available` with the candidate it would build, or the
gate that stops it.

## Branches

| Branch | Holds | Who changes it |
| --- | --- | --- |
| `main` | A mirror of official `main` | Only the Sunday run, by fast-forward. Never commit to it. |
| `patches/soonest-reset` | Only the routing patch series, with its contract and notes under `fork/soonest-reset/`, linear on an official stable tag | A person, through review. The updater builds only the approved tip commit. |
| `ops/weekly-builder` | The tooling in `fork/weekly/`: builder, operator helpers, this runbook | A person, through review. None of it goes into an image. |

## Schedule

- Sunday 05:30 Europe/Stockholm, a separate run updates only the Claude app
  (`--claude-only`). It syncs fork `main`, reads the official latest release,
  builds a candidate when the release, its commit or the approved patch tip
  changed, promotes it and reports.
- The Saturday maintenance run never changes the Claude app. It reports it as
  held. The Codex app runs the stock official image and updates in the
  Saturday run like the other apps.

## No fresh review of unchanged tooling

Each receipt records the SHA-256 of the five builder files
(`build.builder_files`). When they equal the installed files, the run used
the reviewed tooling, and a new release does not call for another review of
it. Review only what changed: a patch that no longer replays, an upstream
`Dockerfile` change, a contract result that differs from before, or a change
to the tooling itself.

## Commands

### Resolve the inputs independently

```sh
gh api repos/router-for-me/CLIProxyAPI/releases/latest --jq '.tag_name, .draft, .prerelease'
git ls-remote https://github.com/router-for-me/CLIProxyAPI.git 'refs/tags/<tag>' 'refs/tags/<tag>^{}'
git ls-remote https://github.com/lincarl/CLIProxyAPI.git refs/heads/patches/soonest-reset
```

The `^{}` line, when present, is the commit an annotated tag points to. The
branch must point to the approved tip. If it moved, approve the new tip
before building.

### Run the builder by hand

A reproducible example with public values from the time of writing. Official
v8.1.20 is a lightweight tag on `8aaf875c8dddf577d47f57b01206bdffa255ddbb`,
and the patch series sits on it.

```sh
mkdir -m 700 <new empty output folder>
python3 -I fork/weekly/build_candidate.py \
  --tag v8.1.20 --upstream-commit 8aaf875c8dddf577d47f57b01206bdffa255ddbb \
  --patch-base-tag v8.1.20 --patch-base-commit 8aaf875c8dddf577d47f57b01206bdffa255ddbb \
  --patch-ref refs/heads/patches/soonest-reset \
  --patch-tip 5dccd4b19d7bcf46c6c6c1516a2c1ae1d6853fb0 \
  --output <new empty output folder>
sha256sum <new empty output folder>/cliproxyapi-*.tar.gz
```

For a real run, take the patch tip from the approved config, not from the
branch. Run the builder from a checkout of `ops/weekly-builder` whose five
builder files equal the installed ones, or run the installed builder. Keep the
`sha256sum` line somewhere outside the output folder. The promotion helper
asks for it.

### Tests

```sh
python3 -I -B fork/weekly/test_build_candidate.py
python3 -I -B fork/weekly/test_promote_candidate.py
python3 -I -B fork/weekly/test_sync_recovery_compose.py
```

## Troubleshooting

Read the builder's own result before anything else. Every path below is
relative to the builder output folder.

| File | What it shows |
| --- | --- |
| `result.json` | Status, stage, reason and the six inputs |
| `receipt.json` | Candidate only. Pins, replay, contract summaries, lane evidence, image and archive hashes |
| `logs/git.log`, `logs/docker.log`, `logs/<lane>-checked.log`, `logs/<lane>-tests-image.log`, `logs/runtime-image.log` | Git, Docker and image build output |
| `<lane>/checked/build/gofmt.log`, `<lane>/checked/build/build.log` | gofmt and build |
| `<lane>/checked/contract/contract.json`, `<lane>/checked/contract/contract.log` | The contract report and its log |
| `<lane>/go-test.log`, `<lane>/go-test.exit`, `<lane>/go-test-netcheck.json` | The full `go test -json` run, its exit code and the network check |
| `<lane>/go-test-retry.*` | Only after a known-flake repeat |

`<lane>` is `stock` or `patched`. The updater writes the builder's console
output to `builder.log` next to `output/`.

Tell the lanes apart before acting.

- `stock-failed` is about the official release alone. Nothing was replayed,
  so the patch is not the cause. Look at the stock go test log or contract.
- `patched-failed` with a failing contract check is about the patch. Compare
  the failed check IDs with the stock report.
- `patched-failed` with failing go tests can be either. Check whether the same
  tests fail in the stock lane of the same run, and on the official release.
- `replay-conflict` names the commit and paths. Rebase the patch branch onto
  the new tag, review it and approve the new tip.
- `refused` names the input that did not match. A changed upstream
  `Dockerfile` needs a review of `runtime.Dockerfile`, as README.md says.
- `error` names the stage. A test network problem is fixed on the network,
  never by loosening the check.

Failed tests and their output, with `jq`:

```sh
jq -r 'select(.Action == "fail" and .Test) | "\(.Package) \(.Test)"' <output>/stock/go-test.log
jq -r 'select(.Action == "output" and .Test == "<test>") | .Output' <output>/stock/go-test.log
jq '.checks[] | select(.passed | not) | {id, stock_expected}' <output>/patched/checked/contract/contract.json
```

### Stock failures seen on unchanged v8.1.20

These failed in stock lanes on unchanged official v8.1.20, while other runs
of the same code passed. They are diagnostics only. They are not in `KNOWN_FLAKES`, so they
get no unattended repeat, and they must not be added to it on this evidence.

| Package | Test | Failure |
| --- | --- | --- |
| `internal/api/handlers/management` | `TestRequestCodexTokenCompletionKeepsConcurrentSessionPending` | `oauth_codex_concurrency_test.go:82`, timed out waiting for the codex session to complete |
| `internal/api/handlers/management` | `TestRequestCodexToken_PlanTypeSavedToAuthFile/missing_plan_type_defaults_to_free_in_auth_file` | `oauth_codex_concurrency_test.go:221`, the same timeout |
| `internal/wstunnel` | `TestHubLimits_BinaryPayloadAndTransportBoundaries` | `peer_review_test.go:463`, expected the protocol overflow error and read a `server_online` event |

The two OAuth tests fail when `waitForOAuthSessionDone` gives up after 3
seconds. Why the session did not complete in time is not established. The
tunnel failure is separate from them.

When one of these fails a run, start one new builder run into a new output
folder. If it fails the same way again, stop and investigate. Do not edit
the patch, loop retests, disable the test network isolation, skip tests or
extend the repeat list.

## Promoting a verified build by hand

Use this only when a run failed for a reason outside the candidate, and a
separate builder run on the same inputs succeeded. `promote_candidate.py`
checks that output and then runs the normal `--claude-only` update with that
build in place of a new one.

```sh
<updater python> -I -B fork/weekly/promote_candidate.py \
  --adapter-dir <installed updater scripts folder> \
  --output <successful builder output folder>
```

Without `--apply` it only reads. It refuses unless all of these hold:

- the output folder is reached without symlinks, belongs to the operator
  account and is closed to group and others, and every file it reads is a
  regular file reached without symlinks;
- only root and the operator account can change the adapter folder, the
  folders above it and the two updater modules. A group-writable adapter
  folder is accepted when a folder above it is closed to group and others,
  because no one else can reach it then;
- the installed production parser accepts the output for the official latest
  release, resolved again now, and the approved patch ref, base and tip. It
  checks the result and receipt pins and the archive's size, digest and image
  identity, and the fork branch must still point to the approved tip;
- the receipt's five builder file hashes equal the installed builder files;
- both lanes' first full `go test` run exited 0, and both logs have the
  recorded hash;
- the tested binary on disk, its sealed hashes and the packaged binary in the
  receipt are the same.

The builder already checked at packaging time that the archive holds the
tested binary, and the archive's digest binds those bytes, so the helper does
not open the archive again.

A build whose go tests passed only on the builder's known-flake repeat is
refused, because the repeat rule cannot be checked again without the Git
history. Build again into a new output folder instead.

To promote, pass the archive SHA-256 you recorded after the build:

```sh
<updater python> -I -B fork/weekly/promote_candidate.py \
  --adapter-dir <installed updater scripts folder> \
  --output <successful builder output folder> \
  --archive-sha256 <recorded archive SHA-256> --apply
```

It repeats every check, then runs the updater's own `main()` with
`--claude-only` in the same process. The updater takes the shared maintenance
lock, checks the app, its pool and its jobs, imports and promotes the image,
checks health, rolls back on failure and sends its message, as on a Sunday.
The only difference is the build step. Instead of running the builder, it
gets copies of `result.json`, `receipt.json` and the archive in its own run
folder. It checks the archive copy against the recorded hash and has the
parser read the copies again. The original output folder stays as it was.
There is no fallback to a fresh build.

Do not wrap the helper in `flock`. The updater takes the lock itself and
would refuse if the wrapper held it.

| Exit | Meaning |
| --- | --- |
| 0 | Check passed, or the updater took the candidate and succeeded |
| 1 | The updater ran and reported a failure or did not take the candidate. Read its result |
| 2 | Invalid arguments |
| 3 | Refused before the updater ran. Nothing changed |

## After a promotion, sync the recovery Compose file

The host keeps a standalone recovery Compose file for the app, which can start
it without the TrueNAS middleware. After a promotion it still names the old
image. `sync_recovery_compose.py` changes only that one image value. It runs
on the host as root:

```sh
python3 -I -B <reviewed copy of sync_recovery_compose.py> \
  --compose <recovery Compose file> --container <app container name> \
  --old <image value the file holds now> --new <new image ID>
```

Without `--apply` it only reads. It requires that the container runs and
that its image ID is exactly `--new`, that the file is a regular file reached
without symlinks and not hard linked, and that exactly one image line holds
`--old`. Any other difference is refused as drift. `--apply` also needs
`--backup <new file path>`, which must not exist yet. Pass it to the check as
well, so the check tests it too. Put the backup on the same dataset as the
Compose file, because copying the ACL to a dataset with another ACL type
fails. The helper writes the original there first, with the same owner, mode
and extended attributes. It then writes the new file next to the original with
the same owner, mode and extended attributes, checks that the original has not
changed meanwhile, and renames the new file over it. The file then has a new
inode, so do not bind-mount the single file anywhere. It never starts or
stops containers, calls the middleware, or touches any other file, ACL or
auth data.

| Exit | Meaning |
| --- | --- |
| 0 | `would-update` (check), `updated`, or `already-synced`, which writes nothing |
| 2 | Invalid arguments |
| 3 | Refused. The Compose file is unchanged, and a backup that was already written stays |
| 4 | The file was replaced but its final check failed. The backup holds the original |

Run the apply step while holding the shared maintenance lock that the
updater runs take, so that no Saturday or Sunday run overlaps it. Take it on
the controller around the command that runs the helper on the host:

```sh
flock --nonblock <shared maintenance lock> <approved transport command that runs the helper on the host>
```

`flock` exits 1 when a run holds the lock. Try again after that run, and
never remove the lock file.

The file sits on a dataset with NFSv4 ACLs, which live in an extended
attribute. Editors, `sed -i` and `cp` can replace or drop that ACL and the
root ownership, which is why the helper copies all extended attributes and
compares them byte for byte before and after the rename. Its tests use an
ordinary user attribute, and the helper has not run on the host yet. On the
first real apply, compare the ACL before and after with `nfs4xdr_getfacl`.

## How the image reaches the host

This path was exercised in the first deployment.

1. The builder writes the archive and receipt into a new private output
   folder. The updater's parser checks the inputs, the replay, the contract
   summaries, the local tag, the image IDs, and the archive hash, size and
   contents.
2. The updater copies the archive into a new private folder on the host over
   SSH with a known host key. As root, the host opens it without following
   links, copies it into a root-private temporary file while hashing, and
   passes only that copy to `docker load` on stdin, after the hash matched.
   An archive that fails the hash never reaches Docker.
3. The loaded image ID must equal the config digest from the archive, the
   platform must be `linux/amd64`, and the old image reference must still
   resolve to the old ID, so rollback works.
4. The Compose image becomes that raw image ID. The candidate's unique local
   tag stays for retention, and old images are never removed.

### Image IDs

The Docker image ID depends on the image store. The host uses the classic
store, which reports the image config digest. A build host with the
containerd store reports the digest of the top-level index or manifest. That
is why `image.id` and `image.config_digest` in a receipt can differ. The host,
its Compose config, the deployment record and the recovery Compose file all
use the config digest, `image.config_digest`. A manifest or index digest
there is wrong.

## TrueNAS middleware, health and rollback

- The app belongs to the TrueNAS middleware. Change it only through the
  middleware's app update with the full current Compose config, where only
  the image differs, and wait for that exact job. Never run `docker compose`
  against the middleware's project.
- After the job, the updater runs its health checks against the new image
  ID. They end with one real Claude request to `/v1/messages` through the
  canonical endpoint, which is not streamed. The updater does not test
  streaming. After the first rollout the operator tested a streamed request
  by hand and saw the SSE stream complete. A failed check rolls the Compose
  config back through the middleware and proves the old image ID and health
  again.
- A rollback never rewinds auth data or the dataset snapshot. Auth files
  change while the app runs, as tokens refresh, so a rewind would bring back
  stale tokens. The snapshot and the recovery backup stay for a person.
- When the middleware job's outcome is unknown, the updater stops without a
  rollback. Read the app state and reconcile by hand before the next run.

## Running code on the host

A long script passed inline as `sudo python3 -c "<source>"` hit a command
length ceiling on the host. Keep inline sources short. For anything longer,
copy the reviewed file over the approved transport, check its SHA-256 on the
host against the reviewed copy, and run it by path. Never put passwords,
tokens or connection details on a command line or in this branch.

## When stock passes

`stock-passes` means the official release passed the whole contract without
the patch. The updater holds the app on its current image. It never switches
to the stock image by itself, even when this repeats every week. Retiring the
fork needs a person to verify the official image for the Claude app, change
the private config, and then retire `patches/soonest-reset`.

## First deployment

The first run, a manual start of the Sunday service rather than its timer,
failed. Its result stays as recorded and is not rewritten. Separately, a manual builder run on the same inputs passed both
full go test suites, stock and patched, on their first run. That archived
candidate was promoted once, with the approach that `promote_candidate.py`
now automates. An archived candidate is not reused for a later release or
patch tip.

## Public and private

Public, on `ops/weekly-builder`:

- the builder, the helpers, their tests and fixtures, and this runbook;
- public tags, commits and repository URLs.

Private, never here:

- the updater and its adapter, the approved config and the deployment record;
- host names, accounts, paths and URLs of private services;
- credentials, tokens and message targets;
- builder outputs, results, receipts, logs and the recovery Compose file.

`result.json` reasons and logs can hold private paths. Do not paste them
into issues or pull requests.

## What needs attention

Nothing for `current` or `updated`. Otherwise:

- [ ] `failed` with a builder status. Follow "Troubleshooting".
- [ ] `failed` before or after the build, such as a held lock, the middleware,
      health or the host import. Read the updater's result. A rollback that
      succeeded needs only the cause. An unknown middleware outcome needs a
      reconcile.
- [ ] `replay-conflict`. Rebase and review the patch, then approve the new
      tip.
- [ ] The patch branch moved. Review and approve the new tip, or move it back.
- [ ] An upstream `Dockerfile` change. Review `runtime.Dockerfile`.
- [ ] `held` because stock passes. Decide on retiring the fork.
- [ ] A manual promotion. Sync the recovery Compose file afterwards.
- [ ] A change to `fork/weekly/`. Review it once, then install it.
