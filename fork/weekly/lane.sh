#!/bin/sh
# Usage: lane.sh <step>... (gofmt, build, seal, contract, verify) or lane.sh go-test <run> <skip> <packages> ...
# lane.Dockerfile runs gofmt and build as builder, seal and verify as root and contract as the
# contract user; build_candidate.py runs go-test in the go test container. Each other step
# writes <step>.log and <step>.exit; the builder on the host decides what they mean.
set -u
# /go/bin comes first in the Go image and anyone may write it, so it is left out.
PATH=/usr/local/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

run() {
  dir=$1
  name=$2
  limit=$3
  shift 3
  timeout --kill-after=30 "$limit" "$@" >"$dir/$name.log" 2>&1
  echo $? >"$dir/$name.exit"
}

built() {
  [ "$(cat /tmp/out/build.exit 2>/dev/null)" = 0 ]
}

for step in "$@"; do
  case $step in
    gofmt)
      mkdir -p /tmp/out
      cd /app && run /tmp/out gofmt 600 gofmt -l . ;;
    # Same flags as the upstream Dockerfile, so the packaged binary matches an official build.
    build)
      mkdir -p /tmp/out /tmp/bin
      cd /app && run /tmp/out build 1800 env CGO_ENABLED=1 GOOS=linux go build -buildvcs=false \
        -ldflags="-s -w -X 'main.Version=$VERSION' -X 'main.Commit=$COMMIT' -X 'main.BuildDate=$BUILD_DATE'" \
        -o /tmp/bin/CLIProxyAPI ./cmd/server/ ;;
    # The contract user can read and run the sealed copies but not change them or their hashes.
    seal)
      install -d -m 0755 /opt/tested /opt/evidence
      install -d -o contract -g contract -m 0700 /tmp/contract
      if built; then
        install -m 0555 /tmp/bin/CLIProxyAPI /opt/tested/CLIProxyAPI
        install -m 0444 /tools/contract.py /opt/tested/contract.py
        (cd /opt/tested && sha256sum CLIProxyAPI contract.py >sealed.sha256 && chmod 0444 sealed.sha256)
      fi ;;
    contract)
      if built; then
        run /tmp/contract contract 1800 python3 -I /opt/tested/contract.py --binary /opt/tested/CLIProxyAPI \
          --workdir "$(mktemp -d)/run" --report /tmp/contract/contract.json
      fi ;;
    verify)
      if built; then
        (cd /opt/tested && sha256sum CLIProxyAPI contract.py >/opt/evidence/after.sha256)
      fi ;;
    # Runs in the go test container. No test code runs unless the network check passes; the
    # check's report goes to stderr and the tests' output to stdout. build_candidate.py reads
    # exit 97 as NETCHECK_FAILED.
    go-test)
      python3 -I /tools/netcheck.py >&2 || exit 97
      shift
      [ "$#" -ge 3 ] && cd /app || exit 2
      set -f
      while [ "$#" -gt 0 ]; do
        [ "$#" -ge 3 ] && [ -n "$1" ] && [ -n "$2" ] && [ -n "$3" ] || exit 2
        timeout --kill-after=30 3600 go test -json -count=1 -run "$1" -skip "$2" $3 2>&1 || exit $?
        shift 3
      done
      exit 0 ;;
    *) echo "unknown step $step" >&2; exit 2 ;;
  esac
done
