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
2. `current` means nothing to do. A week in which the official release, the
   commit its tag points to and the approved patch tip are all unchanged ends
   as `current`. The run then syncs fork `main`, builds nothing, sends no
   message and checks the running image ID and health.
3. `updated`, from a Sunday run or a manual one, leaves the recovery Compose
   file naming the old image. Sync it, as described in "After a promotion,
   sync the recovery Compose file".
4. `held` gives a reason. `STOPPED` means the app was stopped and left alone.
   A release that passes the contract without the patch also gives `held`.
   See "When stock passes".
5. `failed` gives the error. When a build ran, open the newest run folder in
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
| `patches/claude-v8.1.25` | Eleven commits for Claude routing, quota and the 72-hour sign-in reminder on official v8.1.25. | Review the linear series and approve its base, ref and tip together before use. |
| `patches/soonest-reset` | Archived routing-only series on v8.1.20 | Historical reference. Keep its commits available for comparison. |
| `ops/weekly-builder` | The tooling in `fork/weekly/`: builder, operator helpers, this runbook | A person, through review. None of it goes into an image. |

The Claude series keeps the routing contract at `fork/soonest-reset/contract.py`.
That path and the `soonest-reset` archive names do not select a branch. The
approved ref and tip do. Only the private deployment record establishes what
is live. See [Hourly Claude sign-in reminders](claude-alert/README.md) for
the separate checker, sender and timer installation.

## Schedule

- On Sunday, a separate run updates only the Claude app (`--claude-only`).
  It syncs fork `main` and reads the official latest release. It builds and
  promotes a candidate for a newer release or a newly approved patch tip, and
  reports. When the deployed tag now points to another commit, it refuses and
  builds nothing.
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
git ls-remote https://github.com/router-for-me/CLIProxyAPI.git 'refs/tags/v8.1.25' 'refs/tags/v8.1.25^{}'
git ls-remote https://github.com/lincarl/CLIProxyAPI.git refs/heads/patches/claude-v8.1.25
```

The `^{}` line, when present, is the commit an annotated tag points to. The
branch must exist and point to the approved tip. If it moved, review and
approve the new tip before building.

The reviewed series starts at v8.1.25 (`4481f79016da72643d06e06989b570cef92de95e`)
and ends at `4d22317e0c17fb205a1ebccbf614c0c88e2e3746`. The reference replay
uses v8.1.27 (`466d4c96b57575601b078317a09e5ee12a142f54`).

### One-off catalog correction for v8.1.23

Only for `v8.1.23` at `60c4f9a7395c20c140d244740a766158137efbae`,
the embedded catalog lists `audio` for `gpt-5.5` even though the release's
own test requires exactly `text` and `image`. The one-off builder follows
[the one-value correction](https://github.com/dzhng/CLIProxyAPI/commit/660839d38a48529186c3343519281bd58883f1ef).
It removes `audio` only from that model's `input_modalities` in
`internal/registry/models/codex_client_models.json`. All other entries
remain unchanged.

The builder checks and edits the extracted source separately for the stock
control and the replayed series, before Docker reads either tree. It refuses
links and unexpected bytes. Both lanes use the corrected catalog. The tag,
candidate Git tree and bundle stay unchanged, so the bundle alone cannot
reproduce the built bytes. The correction skips no application tests and
changes no expected results.
Both lanes retain the full `go test -json -count=1 ./...`, network checks,
repeat rules and routing contract. The usual hold and failure rules apply.

From a private checkout with both the release and the original tooling commit
`536af13ed5eac6386b7b77410eff6cbd3ae1ba61` available locally, run the
offline checks and create a fresh directory. Keep `dev-temp/` ignored.

```sh
git show 60c4f9a7395c20c140d244740a766158137efbae:internal/registry/models/codex_client_models.json | sha256sum
python3 -I -B fork/weekly/catalog_8123/test_catalog.py
python3 -I -B fork/weekly/catalog_8123/materialize.py
```

The last command prints the private directory containing the adapter and five
builder files. Review [the patch](catalog_8123/catalog.patch). From the
printed directory, check the hashes and both command lines without starting
a build.

```sh
sha256sum boat_candidate.py build_candidate.py lane.sh lane.Dockerfile runtime.Dockerfile netcheck.py
python3 -I -B boat_candidate.py --help
python3 -I -B build_candidate.py --help
```

The [materializer](catalog_8123/materialize.py) checks `ADAPTER_SHA256` and
`BUILDER_SHA256` before setting both commands to mode `0700`. Compare the
builder hash with `REVIEWED_BUILDER` in the adapter. The four supporting
files must match the original tooling commit. For this staging run only, give
the normal controller launcher the generated pair together in that directory.
Use the six approved pins, private output, snapshot UUID and launcher digest
from [Build on Boat](README.md#build-on-boat). The base of
`patches/claude-v8.1.23` equals the release above.

Before upload, the adapter checks all six original files and the exact
`SHA256SUMS` bytes on the disposable private clone. It rejects links and
unexpected permissions. After staging the reviewed builder, it rechecks the
originals and generates the manifest from trusted pins. Only the builder
entry changes. The adapter verifies the installed files and runs
`sha256sum --check SHA256SUMS` before invoking the unchanged launcher.
The snapshot stays untouched. There is no local fallback.

| File | Expected SHA-256 |
| --- | --- |
| Original `build_candidate.py` | `6307ee09b898422f4cf3e48d9ca019df85118c421cfbbd317b3ea53b4224f205` |
| Reviewed `build_candidate.py` | `dd7e38897789d0f152bc93b575c402c361571f7dcc2aa43b0522071ae8c55784` |
| Unchanged `run-weekly-builder` | `d93ac81035547b15a442a72047d6ede712070eed6112909ade5a44f7947169e9` |
| Original `SHA256SUMS` | `bbe852c0044f685bf60ea102c438e773554157a2ab786c54289dd10a3bcfffb1` |
| One-off `SHA256SUMS` | `4741b8e85305556951803face76e3ec405f8dfaa97a8bcdc5638acbd8b4213bf` |

For a candidate, verify `build.builder_files` against the generated directory.
Both `lanes.stock.source_correction` and `lanes.patched.source_correction`
must identify the file, model and removed input above and these SHA-256 values.
The adapter checks both records before accepting the bundle.

| Field | Required digest |
| --- | --- |
| `before_sha256` | `ba257446383f27e44a5060a14ca4f10cb1164013db0015d037bbfc7a1b0dfb72` |
| `after_sha256` | `57047b58522a8df383653dd003718a040dd6fba9361e5ddf3dac97d018e3cc12` |

Keep the receipt, archive hashes and exact reviewed tools for independent
verification. This step only stages a candidate.

### Promote the v8.1.23 one-off

`promote_candidate.py` reads the installed updater's `CLAUDE_LANE_CONFIG`
path and has no command-line override. Make a protected copy of the normal
config for this run only. Set the approved `patch_ref`, `patch_tip`,
`patch_base_tag` and `patch_base_commit`. Select the one-off Boat launcher
for the generated adapter and point `builder` at its matching generated
`build_candidate.py`. The helper checks that file and its four supporting
files against `build.builder_files` in the receipt. Preserve the normal
maintenance lock, staging, live receipt and deployment record paths.

Use the system instance of systemd to start a transient service as the
operator with their usual group, home and executable search path. This preserves
root ownership (UID 0) on parent directories. The helper correctly refuses
paths where an unprivileged user namespace maps root to UID 65534.
`BindReadOnlyPaths` mounts the protected one-run config over the normal
path read-only for this service and its children. The scheduler continues
to see the original config.

**Verify first.** Replace the quoted placeholders with the operator settings,
protected absolute paths and both digests recorded independently after the
build. Use the installed updater modules.

```sh
sudo systemd-run --wait --collect --pipe \
  -p 'User=<operator>' -p 'Group=<group>' -p UMask=0077 \
  --setenv='HOME=<absolute-home>' \
  --setenv='PATH=<operator-bin>:/usr/local/bin:/usr/bin:/bin' \
  -p 'BindReadOnlyPaths=<one-off-config>:<normal-config-path>' \
  '<updater-python>' -I -B '<promote-script>' \
  --adapter-dir '<installed-updater-scripts>' --output '<candidate-output>' \
  --archive-sha256 '<recorded-archive-sha256>' \
  --receipt-sha256 '<recorded-receipt-sha256>'
```

**Apply only after verification and approval.** Confirm the candidate identity
and reuse the same values. The updater takes its own maintenance lock.
Keep all [manual promotion checks](#promoting-a-verified-build-by-hand).
Stop if the mount or any check fails. Never edit controller sources, bypass
ownership or digest checks or replace the scheduler's config with the copy.

```sh
sudo systemd-run --wait --collect --pipe \
  -p 'User=<operator>' -p 'Group=<group>' -p UMask=0077 \
  --setenv='HOME=<absolute-home>' \
  --setenv='PATH=<operator-bin>:/usr/local/bin:/usr/bin:/bin' \
  -p 'BindReadOnlyPaths=<one-off-config>:<normal-config-path>' \
  '<updater-python>' -I -B '<promote-script>' \
  --adapter-dir '<installed-updater-scripts>' --output '<candidate-output>' \
  --archive-sha256 '<recorded-archive-sha256>' \
  --receipt-sha256 '<recorded-receipt-sha256>' --apply
```

Only after a successful deployment, verify the live receipt and deployment
record, then update **only the four approved patch pins** above in the normal
config. Leave the regular builder, adapter, snapshot and schedule unchanged.

### Installing the weekly tools

Use the [weekly selection](README.md#weekly-go-tests) for Codex, Claude and
their shared paths. Ignore unrelated provider-only findings unless the user
requests them. The 21 routing checks and separate reminder checks still apply.

Install the reviewed `boat_candidate.py` and its five matching files together
on the controller. Keep the approved snapshot, launcher digest and schedule
unchanged. Retain the previous controller set for rollback. Never edit or
replace the saved template for this update.

For each fresh private clone, the adapter accepts exactly the original set
from `14fafbe76bfe8178f91c13e4a28894f9212df1b2` or the current set, including
the pinned launcher and matching `SHA256SUMS`. It checks ownership, modes,
links and hashes. The current set needs no upload. For the original set,
only `build_candidate.py` and `lane.sh` go into a new private staging
directory. The adapter generates the manifest from reviewed pins, rechecks
the originals and renames each file into place, with the manifest last.
It verifies the installed set and runs `sha256sum --check SHA256SUMS`
before the unchanged launcher repeats that check.

Mixed, incomplete or unexpected files stop the build. Discard the clone
and investigate. Never resume a partial swap or derive pins from the clone.
When changing the weekly selection, review the new file hashes and update
`UPDATES` in the adapter together with the scripts. Keep `ORIGINAL` fixed.

### The next official release

Use the ordinary `fork/weekly/boat_candidate.py` and `build_candidate.py`
with the approved snapshot and unmodified release catalog. Leave
`catalog_8123/` out of the scheduled path. Never extend its pins to cover a
new tag. Confirm the new official commit and approved Claude ref, base and
tip. Test stock, replay the reviewed series and check the reminder separately.
If the catalog still fails, stop and investigate the new release.

### Run the builder by hand

Historical routing-only example for the original tooling. The current
selection requires the Claude series, including its sign-in tests. Official v8.1.20 is a lightweight tag on
`8aaf875c8dddf577d47f57b01206bdffa255ddbb`. Check the archived ref before
reproducing this build.

```sh
git ls-remote https://github.com/lincarl/CLIProxyAPI.git refs/heads/patches/soonest-reset
mkdir -m 700 <new empty output folder>
python3 -I fork/weekly/build_candidate.py \
  --tag v8.1.20 --upstream-commit 8aaf875c8dddf577d47f57b01206bdffa255ddbb \
  --patch-base-tag v8.1.20 --patch-base-commit 8aaf875c8dddf577d47f57b01206bdffa255ddbb \
  --patch-ref refs/heads/patches/soonest-reset \
  --patch-tip 5dccd4b19d7bcf46c6c6c1516a2c1ae1d6853fb0 \
  --output <new empty output folder>
```

For a real run, take the patch tip from the approved config, not from the
branch. Run the builder from a checkout of `ops/weekly-builder` whose five
builder files equal the installed ones, or run the installed builder. Write
every scratch and output path as an absolute, normalized path (no `..`, no
trailing `/`, no symlinks) inside a folder that only root and the operator
account can change.

Anchor the build right after it succeeds. Record the SHA-256 of the archive
and of `receipt.json` somewhere outside the output folder, such as your
private notes:

```sh
sha256sum <new empty output folder>/cliproxyapi-*.tar.gz <new empty output folder>/receipt.json
```

The promotion helper asks for both values, so a later change to the output
folder cannot pass as the trusted build.

For Boat builds, use the same release and patch pins with the approved
snapshot UUID and launcher SHA-256. The controller's build log records the unique clone name
and its ID as soon as Boat reports it. If the result has stage `boat`,
check its reason and that log. The adapter's input, output and cleanup
rules are in [Build on Boat](README.md#build-on-boat).

### Tests

The adapter tests read the two original files from the pinned operations
commit above using local Git. The scheduled adapter needs no Git checkout.

```sh
python3 -I -B fork/weekly/test_build_candidate.py
python3 -I -B fork/weekly/test_boat_candidate.py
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
| `<lane>/go-test.log`, `<lane>/go-test.exit`, `<lane>/go-test-netcheck.json` | The selected `go test -json` run, its exit code and the network check |

`<lane>` is `stock` or `patched`. The updater writes the builder's console
output to `builder.log` next to `output/`.

Tell the lanes apart before acting.

- `stock-failed` from gofmt, the build or go test precedes patch replay.
  The ordinary control uses the official release alone. The v8.1.23 one-off
  also applies the catalog correction above.
  `stock-failed` from the contract is different. The stock lane runs the
  contract read from the patch tip, so a contract result that cannot show
  missing support can come from the contract on the patch branch.
- `patched-failed` with a failing contract check is about the patch. Compare
  the failed check IDs with the stock report.
- `patched-failed` with failing go tests can be either. Check whether the same
  tests fail in the stock lane of the same run, and on the official release.
- `replay-conflict` names the commit and paths. Rebase the patch branch onto
  the new tag, review it, and approve the new base tag, base commit and tip
  together.
- The updater refuses when the deployed official tag now points to another
  commit. A retargeted tag is never rebuilt automatically. Find out upstream
  what happened before approving anything.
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

Investigate any failed or incomplete selected run. Check names against
the release and patch sources if required tests are missing. Never accept
a retry, skip a selected test or loosen network isolation.

## Promoting a verified build by hand

For the [v8.1.23 one-off](#promote-the-v8123-one-off), use the transient
service commands above for verification and application. Otherwise use this
only when a run failed for a reason outside the candidate and a separate
builder run on the same inputs succeeded. `promote_candidate.py`
checks that output and then runs the normal `--claude-only` update with that
build in place of a new one.

```sh
<updater python> -I -B fork/weekly/promote_candidate.py \
  --adapter-dir <installed updater scripts folder> \
  --output <successful builder output folder>
```

Run it with `-I`, which it requires, so that no environment variable or user
folder changes what it imports. It loads exactly the two updater modules,
`cliproxyapi_claude_lane.py` and `truenas_weekly_apps.py`, from their source
bytes and never from bytecode, so a stale `.pyc` next to them is never used.
It does not put the updater folder on the import path, so any other module in
that folder cannot be imported, and an updater that imports one is refused.
Third-party packages come from the updater's interpreter. Without `--apply`
it only reads. It refuses unless all of these hold:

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
- the configured builder resolves to a file named `build_candidate.py`, and
  the receipt's five builder file hashes equal the files in its folder;
- both lanes' selected Go tests exited 0, and both logs have the
  recorded hash;
- the tested binary on disk, its sealed hashes and the packaged binary in the
  receipt are the same.

The builder already checked at packaging time that the archive holds the
tested binary, and the archive's digest binds those bytes, so the helper does
not open the archive again.

To promote, pass the two SHA-256 values you recorded after the build. The
helper checks `receipt.json` against its value before it uses it.

```sh
<updater python> -I -B fork/weekly/promote_candidate.py \
  --adapter-dir <installed updater scripts folder> \
  --output <successful builder output folder> \
  --archive-sha256 <recorded archive SHA-256> \
  --receipt-sha256 <recorded receipt SHA-256> --apply
```

Options must be written in full. `--app` is an error, not `--apply`.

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
on the host as root with the host's Python 3 and needs PyYAML there. Without
PyYAML it refuses and changes nothing:

```sh
python3 -I -B <reviewed copy of sync_recovery_compose.py> \
  --compose <recovery Compose file> --container <app container name> \
  --old <image value the file holds now> --new <new image ID>
```

Without `--apply` it only reads. It requires that the container runs and
that its image ID is exactly `--new`, and that the file is a regular file
reached without symlinks and not hard linked. It reads the file with PyYAML's
safe loader and refuses repeated keys, anchors, aliases, merge keys (`<<`) and
a top-level `include`. The file must have exactly one service, with no `build`
or `extends` and with an `image` written as a plain or
quoted string equal to `--old`. Text that only looks like an image line, such
as one inside an environment value or a block scalar, is never changed. After
the edit it reads the result again and requires that only the service image
changed. `--apply` also needs `--backup <new file path>`, which must not exist
yet and must be on the same filesystem as the Compose file. Copying the ACL to
a dataset with another ACL type would fail. Pass `--backup` to the check as
well, so the check tests it too. The helper writes the backup first. It sets
the original's owner, extended attributes and mode on the new file before
writing any content, and removes a backup that it could not complete. It then
writes the new file next to the original the same way, checks that the
original has not changed meanwhile, and renames the new file over it. The file then has a new
inode, so do not bind-mount the single file anywhere. It never starts or
stops containers, calls the middleware, or touches any other file, ACL or
auth data.

| Exit | Meaning |
| --- | --- |
| 0 | `would-update` (check), `updated`, or `already-synced`, which writes nothing |
| 2 | Invalid arguments |
| 3 | Refused. The Compose file is unchanged. A complete backup stays, an incomplete one is removed |
| 4 | The file was replaced, but writing, reading it back or a later step failed. The backup holds the original |

Run the apply step while holding the shared maintenance lock that the
updater runs take, so that no Saturday or Sunday run overlaps it. Take it on
the controller around the command that runs the helper on the host:

```sh
flock --nonblock --conflict-exit-code 75 <shared maintenance lock> \
  <approved transport command that runs the helper on the host>
```

With `--conflict-exit-code 75`, exit 75 means another run holds the lock and
nothing ran. It cannot be confused with the helper's own exit codes. Try again
after that run, and never remove the lock file.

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

`stock-passes` means the control passed the routing contract before patch
replay. The updater holds the current image. Even repeated passes say nothing
about the 72-hour reminder. Before retiring routing changes, separately verify
that the replacement reports provider-confirmed sign-in deadlines and that
the checker still delivers and suppresses repeats. Keep the reminder changes
until an equivalent replacement has been verified and approved. Review the
remaining series and the build policy before any switch to stock.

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

Nothing for `current`. Otherwise:

- [ ] `failed` with a builder status. Follow "Troubleshooting".
- [ ] `failed` before or after the build, such as a held lock, the middleware,
      health or the host import. Read the updater's result. A rollback that
      succeeded needs only the cause. An unknown middleware outcome needs a
      reconcile.
- [ ] `updated`, from any run. Sync the recovery Compose file.
- [ ] `replay-conflict`. Rebase and review the patch, then approve the new
      base tag, base commit and tip.
- [ ] The deployed tag was retargeted. Investigate upstream. Nothing rebuilds
      it automatically.
- [ ] The patch branch moved. Review and approve the new tip, or move it back.
- [ ] An upstream `Dockerfile` change. Review `runtime.Dockerfile`.
- [ ] `held` because stock passes. Review routing and the reminder separately.
- [ ] A change to `fork/weekly/`. Review it and install only the approved
      tools for that job. Keep release-specific copies out of scheduled runs.
