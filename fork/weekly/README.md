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

Weekly Go tests run in a container attached only to a Docker network
named `cliproxyapi-weekly-tests`. Create it once on the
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
supporting files beside the launcher. The adapter verifies the launcher
against the separately approved digest and accepts only two complete
[reviewed file sets](RUNBOOK.md#installing-the-weekly-tools). An original
clone receives only the updated builder and lane script. The adapter
checks the installed files and manifest before starting the launcher.
Boat accepts the saved name for cloning,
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
returns 10. The adapter requires one isolated, successful
[weekly Go run](#weekly-go-tests) per lane. It checks the exit files, log
hashes and test events, the patched binary hash and the archive name, size
and digest. It copies the archive as opaque bytes. The controller then
applies its existing receipt, image and promotion checks.

The adapter checks the receipt's upstream and patch pins before fetching
candidate artifacts. The local output contains `result.json`, `receipt.json`,
the digest-verified patch commits in `candidate.bundle`, the archive, both
lanes' `go-test.log` and `go-test.exit`, and
`patched/checked/tested/CLIProxyAPI`. Each download uses its own
private temporary directory for the file and any partials the CLI creates.
Limits are 16 MiB per JSON file, 128 MiB for the bundle, 1 GiB per Go log,
512 MiB for the binary and 2 GiB for the archive. The adapter reserves 256 MiB of free disk
space and allows at most five minutes per download within its 55-minute
work budget. It reserves another 45 seconds for cleanup.

On a builder hold or failure, the adapter preserves the builder's result.
After a completed build, a failure in the builder or in local validation
also collects available Git, Docker, gofmt, build, contract and Go test
logs. The adapter spends up to 60 seconds collecting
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
   source stage (`tests`) as a temporary image and runs the weekly Go tests
   in a new container from it on the test network, without capabilities, as
   the unprivileged user and with no mounts, and removes the image
   afterwards. The tests never share a filesystem with the checked binary or
   the contract results. If stock passes the full contract, the builder stops
   with `stock-passes`.
6. Replays the patch commits onto the tag with `git cherry-pick -x`. A
   conflict stops the run and names the commit and the conflicting paths.
7. Patched lane. The same build for the replayed commit. It must keep gofmt as
   clean as stock, build, pass the weekly Go tests with the patch additions
   and pass the same contract checks as stock.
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
  check and the Go log hash. For compatibility, `known_flakes` stays empty
  and `repeat` stays null. The archive and the receipt get their names only
  after every check passed, so a failed run leaves neither. If the receipt cannot get its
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
  Next to it are `go-test.log` with the original Go JSON events,
  `go-test.exit` and `go-test-netcheck.json`.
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

## Weekly Go tests

Both lanes build the full server. [The builder](build_candidate.py) reads
Go test declarations from each pinned tree. `REQUIRED_TESTS` names the
packages and required checks for both lanes. `PATCH_TESTS` adds requirements
after replay. New tests in the dedicated and shared packages run automatically.
In mixed packages listed in `SHARED_FILES`, the builder selects Codex, Claude,
Anthropic and SIWC tests by file or test name plus the listed shared files.
Coverage includes server startup, sign-in, Messages, Chat Completions,
Responses, streaming, quota, routing, session affinity and failover.

Keep Codex Live transport and Responses WebSockets. Exclude other providers,
the AIStudio relay, separate tunnel, Home-only and plugin-only cases, including
named subtests. Go matches slash-separated components, so the filters check
four levels of subtests. The log check rejects out-of-scope matches at any
depth. Keep standalone routing cases labeled `home=false`. `REQUIRED_CHILDREN`
requires the Claude failover and Codex WebSocket account checks even though
those cases use other providers as fixtures. `OTHER_CASES` excludes tables
with only unrelated children. The server exit helper runs only as a child.
The optional TLS capture needs an external proxy.
Review new packages, mixed files, subtest names and platform build tags when
updating these rules. Discovery assumes gofmt-style top-level `Test` functions
and the Linux builder. Go compiles whole test packages and runs `TestMain`.

Each package runs once in a group with matching `-run` and `-skip` filters.
The isolated container writes one `go test -json -count=1` log across groups.
Every selected test and package must run and pass. A nonzero exit, skip,
unexpected test, incomplete run or invalid event stops the build without
retry. The adapter verifies the recorded log hash and required checks.

Keep the 21 Claude routing checks and verify the
[reminder separately](claude-alert/README.md). Run `go test ./...` on
the desired source tree only when explicitly requested.

## Known causes of failure

- A missing or changed test network, or a Docker update that gives the test
  container an IPv6 address or a route out, stops the run before any test
  runs. Fix the network rather than the check.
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
