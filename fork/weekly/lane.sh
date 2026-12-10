#!/bin/sh
# Usage: lane.sh <source-dir> <output-dir> <contract.py> <step>...
# Steps: gofmt, build (needs VERSION, COMMIT and BUILD_DATE), contract, go-test.
# Each step writes its exit code to <output-dir>/<step>.exit and its output to
# <output-dir>/<step>.log; the builder on the host decides what they mean.
set -u
src=$1
out=$2
contract=$3
shift 3
mkdir -p "$out"
cd "$src" || exit 1

run() {
  name=$1
  limit=$2
  shift 2
  timeout --kill-after=30 "$limit" "$@" >"$out/$name.log" 2>&1
  echo $? >"$out/$name.exit"
}

for step in "$@"; do
  case $step in
    gofmt) run gofmt 600 gofmt -l . ;;
    # Same flags as the upstream Dockerfile, so the packaged binary matches an official build.
    build) run build 1800 env CGO_ENABLED=1 GOOS=linux go build -buildvcs=false \
      -ldflags="-s -w -X 'main.Version=$VERSION' -X 'main.Commit=$COMMIT' -X 'main.BuildDate=$BUILD_DATE'" \
      -o "$out/CLIProxyAPI" ./cmd/server/ ;;
    contract)
      if [ "$(cat "$out/build.exit")" = 0 ]; then
        run contract 1800 python3 -I "$contract" --binary "$out/CLIProxyAPI" \
          --workdir "$(mktemp -d)/run" --report "$out/contract.json"
      fi ;;
    go-test) run go-test 3600 go test -json -count=1 ./... ;;
    *) echo "unknown step $step" >&2; exit 2 ;;
  esac
done
