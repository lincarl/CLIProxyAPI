# Weekly soonest-reset candidate builder

`build_candidate.py` turns one official stable CLIProxyAPI release and one
reviewed soonest-reset patch branch into a tested linux/amd64 image archive
and a JSON receipt. It never pushes, publishes, deploys or changes a Git
remote. A separate weekly controller decides which release to build, and an
independent step verifies the candidate before any release or deployment.

[RUNBOOK.md](RUNBOOK.md) is the operator runbook: the weekly status, the
commands, troubleshooting, and the helpers for promoting a verified build by
hand and syncing the recovery Compose file.

## Requirements

The build host that runs `build_candidate.py` needs Python 3 (the tests ran
on 3.12 and 3.14), Git, GNU tar and Docker Engine 28.0 or later on
`linux/amd64`, with the Buildx plugin
installed as a system CLI plugin (for example the `docker-buildx-plugin`
package). The user running the builder must be able to use the daemon at
`unix:///var/run/docker.sock`. For Boat builds, the sandbox runs Docker and
builds the Go binary. The controller can run the adapter without local
Docker or a Go toolchain.

The builder gives Docker a fixed environment: that local socket, an empty
client configuration and no proxy variables. Registry logins, proxies,
contexts and Buildx builders from the caller's setup never apply. It builds
with Buildx's `default` builder, which is the daemon's own BuildKit. Docker Hub
is pulled anonymously.

Downloads (GitHub, Docker Hub, the Debian mirrors and the Go module proxy) run
on the daemon's normal networks. gofmt, the build and the contract run with no
network at all. `go test` runs only on the test network described next. The
builder uses no Git credentials, no user Git configuration and no Git hooks.

### Test network

The upstream WebRTC tests need a network interface other than loopback, so
`go test` cannot run with no network. It runs in a container attached only to
a Docker network named `cliproxyapi-weekly-tests`. Create it once on the
build host. For Boat builds, run this command inside the template before
saving the snapshot.

```sh
docker network create --driver bridge --internal \
  --opt com.docker.network.bridge.gateway_mode_ipv4=isolated \
  cliproxyapi-weekly-tests
```

`--internal` gives the network no route out. The `isolated` gateway mode
(Docker Engine 28.0 and later) leaves the host without an address on it, so
containers on it cannot reach services on the host either. Attach nothing else
to this network, and do not enable IPv6 on it.

The builder refuses to run `go test` unless `docker network inspect` shows
this network as an internal bridge network with the isolated IPv4 gateway mode
and no containers attached. Each `go test` run happens in a new container on
the network, in which `lane.sh` first runs `netcheck.py` and starts `go test`
only when that check passes. The check's report goes to
`<lane>/go-test-netcheck.json` and the tests' output to `<lane>/go-test.log`.
When the check fails, `lane.sh` exits 97 and no test code runs. The check must
find an IPv4 network on a non-loopback interface
and no route through a gateway, no IPv6 address, no DNS answer for a public
name, no TCP connection to public addresses and no other host in the neighbor
table. It also connects to the first address of the network that is not the
container's own, where a gateway would sit, and fails when anything there
accepts or refuses the connection. With the isolated gateway mode Docker gives
the only container the network's first address, so the check reads the
container's own address and skips it. A file under `/proc` that it cannot read
or parse, or an interface whose address it cannot read, also fails the check.
The IPv6 files may be missing only when the kernel refuses IPv6 sockets. When
any of this fails, the run stops with `error` and runs no tests.

Only one builder run at a time uses the test network. A run holds the lock
file `~/.cache/cliproxyapi-weekly/test-network.lock`, in the home folder of the
user running the builder, from start to end. A second run started meanwhile
stops right away with `error` and touches nothing.

## Usage

```sh
mkdir -m 700 /path/to/new-output
python3 -I fork/weekly/build_candidate.py \
  --tag v8.1.21 --upstream-commit <40-hex commit of official v8.1.21> \
  --patch-base-tag v8.1.20 --patch-base-commit <40-hex commit of official v8.1.20> \
  --patch-ref refs/heads/<reviewed patch branch on the fork> \
  --patch-tip <40-hex commit that branch must point to> \
  --output /path/to/new-output
```

The output folder must exist, be empty, belong to the user running the builder,
have mode 0700 and be reached without symlinks. Tags must be
`vMAJOR.MINOR.PATCH`, commits full lowercase SHAs and the patch ref a
`refs/heads/` branch. When `--tag` and `--patch-base-tag` name the same tag,
`--upstream-commit` and `--patch-base-commit` must be the same commit. The
official and fork repository URLs are fixed in the script.

### Build on Boat

The private controller launcher can select `boat_candidate.py` for the
Sunday build. Pass the same six pins and private `--output` folder shown
above, plus `--snapshot-id <approved UUID>` and
`--launcher-sha256 <approved lowercase SHA-256>`. Supply a trusted `PATH` with
the Boat CLI and a private `HOME` where that CLI already has its key.
Keep `cfg.builder` pointing at `build_candidate.py` for manual recovery.
Select the Boat launcher through `cfg.boat_builder` when enabled.

The adapter checks that the personal account's named snapshot
`cliproxyapi-builder-base` resolves to the approved UUID before and after
creating one private, default-size clone. The approved snapshot supplies
`/home/user/cliproxyapi-builder/run-weekly-builder`, Docker and the isolated
test network described above. Keep `build_candidate.py` and its four
supporting files beside the launcher. Before execution, the controller
checks those five files against its copies and the launcher against the
separately approved digest. Boat accepts the saved name for cloning,
rejects the UUID as a clone source, and omits the source UUID from clone
information. These checks rely on Boat and the account owner controlling
the template throughout creation. They cannot attest to an immutable clone
source. Each Boat command disables CLI updates
and uses the production API in personal scope. The clone receives no account
environment or hosted ports. Commands and downloads use the Boat API.

The remote builder writes to `/home/user/cliproxyapi-build-check`. It keeps
its public-source downloads and its normal container network checks. The
adapter gives the builder 2,700 seconds and checks the detached process's
exit against the pins, status and exit code in `result.json`. A stock hold
returns 10. Each lane must pass its first full Go test run or the one full
repeat the builder allows for a [known upstream flake](#known-upstream-flakes).
The builder checks the source blobs and classifies the first log. For a
repeat, the adapter checks that the receipt names approved failures for
that lane and commit, records exit 1 followed by exit 0, and shows an
isolated test network for each attempt. It verifies every log hash and exit
file, the patched binary hash, and the archive name, size and digest. It
copies the archive as opaque bytes. The controller then applies its existing
receipt, image and promotion checks. Manual recovery with
`promote_candidate.py` requires both lanes to pass on their first run.

The adapter checks the receipt's upstream and patch pins before fetching
candidate artifacts. The local output contains `result.json`, `receipt.json`,
the digest-verified patch commits in `candidate.bundle`, the archive, both
lanes' `go-test.log` and `go-test.exit`, and
`patched/checked/tested/CLIProxyAPI`. A lane that repeated also keeps
`go-test-retry.log` and `go-test-retry.exit`. Each download uses its own
private temporary directory for the file and any partials the CLI creates.
Limits are 16 MiB per JSON file, 128 MiB for the bundle, 1 GiB per Go log,
512 MiB for the binary and 2 GiB for the archive. The adapter reserves 256 MiB of free disk
space and allows at most five minutes per download within its 55-minute
work budget. It reserves another 45 seconds for cleanup.

On a builder hold or failure, the adapter preserves the builder's result.
After a completed build, a failure in the builder or in local validation
also collects available Git, Docker, gofmt, build, contract and Go test
logs, including repeat logs. The adapter spends up to 60 seconds collecting
diagnostics and retains up to 1 GiB of additional log files.
`boat-command.log` holds up to 8 KiB per command output
stream when available. Exit 124 identifies a timeout and 137 a killed
builder. A transient process-status read can be retried once per build.
On an adapter failure it exits 1 and records the reason at stage `boat`.
Downloaded originals may remain as `boat-result.json` and
`boat-receipt.json` for diagnosis. It publishes the final candidate result
only after the required downloads and verification succeed and the clone
disappears from the run's sandbox list. It never retries creation or launch
or falls back to a controller build.

Cleanup uses the validated ID from the creation event. If the event was
lost, the adapter looks up the unique run label and checks the exact name
and project label before requesting deletion by ID. After requesting
deletion it checks the exact ID against all sandbox states for that run
label. Its absence completes cleanup while Boat handles storage erasure.
An unconfirmed cleanup
prints the run name and any known ID. The one-hour clone lifetime and
disabled snapshots bound a run whose controller is killed.

## What it does

It stops at the first failure.

1. Checks that `--tag` and `--patch-base-tag` on the official repository point
   to the given commits, that the fork branch points to `--patch-tip`, and that
   the fetched objects match. The tag must not be older than the patch base.
2. Checks that the patch series from the base commit to the tip is linear,
   holds 1 to 50 commits and does not start with a commit the new tag already
   contains. It refuses a `.gitattributes` file anywhere in the base, the tag,
   any patch commit or the replayed candidate, because Git would apply it when
   it exports the source and when it replays the patch. Git runs without
   system, global or user attributes and configuration.
3. Reads `fork/soonest-reset/contract.py` from the patch tip. Both lanes run
   this same file.
4. Checks that the upstream `Dockerfile` at the tag still has the content that
   `runtime.Dockerfile` was compared with.
5. Stock lane. Builds the official tag in a Docker build (`lane.Dockerfile`)
   from a fresh `git archive`. Dependencies download first. Then, with no
   network, gofmt and the build run as an unprivileged user, a root step
   copies the binary and the contract into a folder that only root can
   change and records their hashes, the contract runs as a second
   unprivileged user against those copies, and a last root step hashes them
   again. The build exports only these results. The builder then loads the
   source stage (`tests`) as a temporary image and runs `go test -json ./...`
   in a new container from it on the test network, without capabilities, as
   the unprivileged user and with no mounts, and removes the image
   afterwards. The tests never share a filesystem with the checked binary or
   the contract results. A test failure gets one full repeat of the suite
   only under the rule in "Known upstream flakes". If stock passes the full
   contract, the builder stops with `stock-passes`.
6. Replays the patch commits onto the tag with `git cherry-pick -x`. A
   conflict stops the run and names the commit and the conflicting paths.
7. Patched lane. The same build for the replayed commit. It must keep gofmt as
   clean as stock, build, pass `go test -json ./...` under the same repeat
   rule and pass every contract check, and the contract must run the same
   checks as on stock.
8. Packages the exact binary that the patched lane tested into
   `runtime.Dockerfile` (Debian bookworm with CA certificates and tzdata,
   `/CLIProxyAPI/CLIProxyAPI`, `/CLIProxyAPI/config.example.yaml`, as in the
   upstream image), loads it under a new unique local tag and saves it with
   `docker save`. It then checks the whole archive: `index.json`, the image
   manifest, the config and every layer must match their digests and each
   other, `manifest.json` must name the same tag, config and layers in the
   same order, the inspected image ID must be the config or index digest, the
   config must be linux/amd64 and start `./CLIProxyAPI` in `/CLIProxyAPI`, and
   the filesystem that results from applying the layers in order, with their
   deletions, must hold the tested binary and config file as regular files.
   It reads the OCI layout that `docker save` writes from Docker 25 on, with
   the classic or the containerd image store, and refuses anything else.

In both lanes the builder stops with `error` unless the exported binary, the
hashes recorded before the contract ran and the hashes after it all agree, and
the sealed contract is the one read from the patch tip. Before packaging it
hashes the exact bytes it packages again and stops if they no longer match the
sealed hash.

The builder reads the contract, the upstream `Dockerfile` and the packaged
`config.example.yaml` straight from Git and refuses them when they are not
regular files, such as a symlink. It reads lane results only as regular files
of bounded size and never follows a symlink or opens a FIFO in them.

The binary is built with the upstream Dockerfile's flags. `main.Version` is the
tag, `main.Commit` the full candidate commit and `main.BuildDate` the
candidate's committer date. Base images are resolved to digests once per run
and the receipt records them.

## Statuses

`result.json` is always written once the arguments are valid. Invalid
arguments exit 2 and write nothing.

| Exit | Status | Meaning |
| --- | --- | --- |
| 0 | `candidate` | Candidate built, tested and packaged. See `receipt.json`. |
| 10 | `stock-passes` | Stock passes the full contract. The patch is no longer needed and no patched image was built. |
| 3 | `refused` | An input did not match: a tag or branch points elsewhere, the series is not linear on the base, the contract, the Dockerfile or the config example is missing or not a regular file, a tree holds `.gitattributes`, or upstream packaging changed. |
| 4 | `replay-conflict` | A patch commit does not apply. `details` names the commit, its position and the paths. Resolve by hand and review a new patch branch. |
| 5 | `stock-failed` | The stock lane failed or its contract result cannot show missing support. Nothing was replayed. |
| 6 | `patched-failed` | The patched lane failed gofmt, the build, the tests or the contract. Nothing was packaged. |
| 1 | `error` | A tool, network, Docker or archive check failed. `stage` says where. |

### How a stock contract failure is read

The contract exits 1 when any check fails, which on its own does not show why.
Each check in its report carries a stable ID and the outcome the contract
expects from a release without the patch (`stock_expected`, with a reason for
each expected failure). The builder reads the stock result as "the patch is
still needed" only when all of these hold:

- the contract exits 1 and its report has exactly the fields of this format,
  with distinct check IDs and names;
- the report names the binary the lane built and agrees with the exit code;
- it lists no unexpected upstream requests;
- it contains the ranking checks `plain.earliest-weekly-reset` and
  `affinity.earliest-weekly-reset`, both expected to fail without the patch;
- every failed check is one the contract expects to fail without the patch.

Anything else is `stock-failed`, including a contract exit other than 0 or 1
(2 is a harness error), a failing `go test` and a failing build. A check that
the contract expects to fail but that passes on stock does not stop the run.
The receipt lists it under `contract.stock.unexpected_passes`. A stock build
that passes every check stops with `stock-passes`, so a person decides whether
the official image is enough. Refused outbound connections, such as version
checks, are expected and allowed.

The patched lane must pass every check, and the contract must report the same
check IDs, names and expected outcomes as on stock.

## Output

- `result.json` with the status, stage, reason and details.
- `receipt.json` (candidate only) with the tag and upstream commit, the patch
  branch, tip and ordered commits, the candidate commit, tree and the commit
  each replayed commit came from, contract hash and results, base image
  digests, hashes of the builder files, binary hash and version metadata,
  image ID, config digest and local tag, the manifest and index digests, the
  ordered layers with their digests and diff IDs, the checked files with
  their hashes and modes, the archive name, size and SHA-256, and per lane
  (`lanes`) the exit codes and log hashes of each step, the exported, sealed
  and after-contract hashes, the contract report hash, the test network
  check, the known flakes that earned a repeat and the repeat's exit code and
  log hash. The archive and the receipt get their names only after every
  check passed, so a failed run leaves neither. If the receipt cannot get its
  name after the archive did, the builder deletes that archive again and keeps
  the logs. A run that fails after loading the image removes its unique tag
  again.
- `cliproxyapi-<tag>-soonest-reset-<commit>.tar.gz` (candidate only), a
  gzipped `docker save` archive. Load it with `docker load -i`.
- `candidate.bundle` (candidate only) contains the candidate's patch commits
  for review. It excludes Git objects reachable from the pinned upstream commit.
- `stock/` and `patched/` for each lane. `checked/` is what the Docker build
  exported: `build/` (gofmt and build logs and exit codes), `tested/` (the
  binary and contract the contract ran, with `sealed.sha256`), `evidence/`
  (`after.sha256`) and `contract/` (log, exit code and `contract.json`).
  Next to it are `go-test.log` with the `go test -json` events (about 120 MB
  for v8.1.20), `go-test.exit` and `go-test-netcheck.json`, and after a
  repeat `go-test-retry.log`, `go-test-retry.exit` and
  `go-test-retry-netcheck.json`. The first run's log stays as it was.
- `logs/` with the Git, Docker and build logs.

The image keeps its unique local tag
`cliproxyapi-soonest-reset-candidate:<tag>-<commit>-<time>-<random>` so that it
survives image garbage collection. The builder never prunes Docker. It
removes only what it created in the same run, which is the temporary test
image of each lane, its own test containers and the candidate tag of a run
that failed after loading the image. Remove old candidates by tag when they
are no longer needed.

## Reproducing the candidate commit

Each replayed commit keeps its author. The committer is
`CLIProxyAPI weekly builder <weekly-builder@example.invalid>` with the
committer date of the official tag's commit, so the same inputs always give
the same candidate commit. To check a receipt, cherry-pick the receipt's patch
commits with `-x` onto the tag with those committer settings, with Git hooks,
commit signing and user configuration turned off, and compare the commit and
tree.

## Differences from the official image

- The official image workflow refreshes the model catalogs from the `main`
  branch of the models repository before building. The candidate uses the
  catalogs embedded at the tag, because a moving branch is not a pinned input.
  The running proxy still updates its model catalog unless `--local-model` is
  set.
- `main.Commit` is the full candidate commit and `main.BuildDate` its
  committer date, where the official workflow stamps the short tag commit and
  the build time. Both show in the startup log and in the management API's
  `X-CPA-COMMIT` and `X-CPA-BUILD-DATE` headers.
- The candidate is linux/amd64 only.
- `runtime.Dockerfile` adds OCI title, version and revision labels.
- The upstream `Dockerfile` guard does not cover
  `.github/workflows/docker-image.yml`, so a workflow change alone does not
  stop the builder.

## Known upstream flakes

`KNOWN_FLAKES` in `build_candidate.py` lists upstream tests that failed
intermittently on unchanged official v8.1.20, each with the exact failure line
it showed. When a lane's `go test` exits 1 and every failed test is one of
them, the builder runs `go test -json ./...` once more in full in a new
container from the same test image, after checking the test network again.
The lane passes only if that repeat passes. The binary and contract result
stay those of the first run, and the first run's log is kept.

An entry applies only in the lanes it lists and only while the files it lists
still have the Git blobs it was reproduced with. A change to the test or to
the code it exercises turns the entry off until someone reproduces the flake
again on the new code. An entry that lists commits applies only at those
commits.

There is no repeat unless the `go test -json` log is complete and consistent.
Every event must be a Go test event, every test that started and every
package must have exactly one result, and a package must fail exactly when
one of its tests fails. A test that crashed, called `os.Exit`, panicked or hit
the timeout has no result, so any of these blocks the repeat, in any test. The
failed entry may print only Go status lines (`=== RUN`, `--- FAIL`), its exact
failure line once and the server request log lines the entry lists. Its parent
test may print only status lines, and its package only `FAIL` lines and the
entry's server log lines. Any other failed test, extra line, build failure or
exit code other than 1 means no repeat. A failing repeat gets no further
repeat. Tests are never skipped.

| Package | Test | Lanes | Failure | Repeats on v8.1.20 |
| --- | --- | --- | --- | --- |
| `internal/api` | `TestServerWebsocketTunnel_EndToEndAndTenantIsolation` | stock, patched | `server_tunnel_test.go:158: unexpected initial server_list: {"type":"server_list","servers":[]}` | 16 of 300 and 4 of 200 failed |
| `internal/runtime/executor` | `TestAIStudioExecutorClaudeMalformedFunctionCallCancelAfterErrorRecordsConductorFailure/stream_end` | stock, at v8.1.20 (`8aaf875c8dddf577d47f57b01206bdffa255ddbb`) only | `aistudio_executor_test.go:804: timed out waiting for conductor result` | 12 of 100 and 9 of 100 failed |

The tunnel test dials two servers and then a client, and expects the
client's first snapshot to list `srv-a1`. The hub registers a peer only after
the websocket upgrade has answered (`internal/wstunnel/handler.go`), so the
client can connect before the server is registered. Its real failures also
carry the proxy's request log lines for the five `/v1/tunnel` connections the
test makes, so the entry allows exactly those five lines. The AIStudio test
waits at most 3 seconds for the conductor result
(`assertMalformedFunctionCallConductorResultUncooled`), which a loaded machine
can miss. It gets no repeat in the patched lane, because the patch changes how
the conductor records the result that the test waits for, and none on later
releases, because its listed files are tests and a change to the conductor
code would not turn it off.

Add a test to the list only after reproducing it on an unchanged official
release, with its exact line, any log lines its failures carry and the blobs
of the files it depends on. `testdata/` holds captured `go test -json` output
for the two real failures and for crashes next to them.

## Known causes of failure

- A missing or changed test network, or a Docker update that gives the test
  container an IPv6 address or a route out, stops the run before any test
  runs. Fix the network rather than the check.
- An upstream flake outside the list above gives `stock-failed` or
  `patched-failed`. One seen once, but not reproduced in 50 repeats, is
  `TestClaudeCacheControlDocChecksDoNotMaterializeLargeMessagesArray`, which
  asserts a 20 ms wall-clock limit. Rerun the builder with a new output folder.
- When upstream changes its `Dockerfile`, the builder refuses until
  `runtime.Dockerfile` is reviewed against it and `UPSTREAM_DOCKERFILE_SHA256`
  is updated.
- The builder reads only the contract report format with check IDs and
  expected stock outcomes, which `fork/soonest-reset/contract.py` writes from
  routing branch commit `572ced825` on. A patch tip with an older contract
  gives `stock-failed`. The report has no version field, so the builder
  checks its exact set of fields instead.

## Tests

```sh
python3 -I -B fork/weekly/test_build_candidate.py
python3 -I -B fork/weekly/test_boat_candidate.py
python3 -I -B fork/weekly/test_promote_candidate.py
python3 -I -B fork/weekly/test_sync_recovery_compose.py
```

The tests build small Git repositories, reach them over `file://` by replacing
the URL constants inside the test process, and replace Docker with a fake
command. The real Docker path is not covered by them. The promotion helper's
tests run the builder the same way to get a real output folder, and use a
small fake in place of the private updater. The recovery Compose tests use
temporary files and a fake `docker`.
The Boat tests execute the adapter with a fake CLI and private fixture
directories. They exercise lifecycle, process status and artifact transfers
without a Boat account.
