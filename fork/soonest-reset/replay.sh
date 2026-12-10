#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: replay.sh --onto <tag> --series <base>..<branch> --go <path-to-go> [--branch <name>] [--quick]

Replays the soonest-reset patch series onto an official upstream stable tag in
fresh worktrees under dev-temp/replay/ and checks the result. It never pushes,
publishes, builds images or deploys.

Steps, stopping at the first failure:
  1. Verify that <tag> is a stable, published release of
     router-for-me/CLIProxyAPI and that the local tag matches the upstream remote.
  2. Build the stock binary at <tag> and run contract.py on it. If the stock
     release passes, the patch is no longer needed and the replay stops.
  3. Cherry-pick the commits in <base>..<branch>, oldest first, onto <tag> on a
     new local branch. Stop on the first conflict.
  4. Check gofmt, build, and run go test ./... (only the changed packages with --quick).
  5. Build the patched binary and run contract.py on it.

Options:
  --onto <tag>        official stable tag, for example v8.1.1
  --series <range>    patch commits as <old-base-tag>..<patched-branch>
  --go <path>         Go toolchain binary; GOTOOLCHAIN=local is enforced
  --branch <name>     new local branch (default feat/soonest-reset-routing-<tag>)
  --remote <name>     remote for router-for-me/CLIProxyAPI (default upstream)
  --quick             test only the packages the series changes

Exit codes:
  0   patched candidate built, tested and passing the contract
  10  stock release already passes the contract: retire the patch
  2   usage, tag or release verification error
  3   cherry-pick conflict
  4   gofmt, build or test failure
  5   patched build fails the contract
  6   contract harness error or failed prerequisite (contract exit 2); not a feature result
EOF
}

onto=""
series=""
go_bin=""
branch=""
remote="upstream"
quick=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --onto) onto="${2:-}"; shift 2 ;;
    --series) series="${2:-}"; shift 2 ;;
    --go) go_bin="${2:-}"; shift 2 ;;
    --branch) branch="${2:-}"; shift 2 ;;
    --remote) remote="${2:-}"; shift 2 ;;
    --quick) quick=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

fail() {
  local code="$1"
  shift
  echo "STOP: $*" >&2
  exit "$code"
}

[[ -n "$onto" && -n "$series" && -n "$go_bin" ]] || { usage >&2; exit 2; }
[[ "$onto" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail 2 "$onto is not a stable vMAJOR.MINOR.PATCH tag"
[[ "$series" == *..* && "$series" != *...* ]] || fail 2 "--series must be a <base>..<branch> range"
[[ -x "$go_bin" ]] || fail 2 "Go toolchain $go_bin is not executable"
gofmt_bin="$(dirname "$go_bin")/gofmt"
[[ -x "$gofmt_bin" ]] || fail 2 "gofmt not found next to $go_bin"
command -v python3 >/dev/null || fail 2 "python3 is required for contract.py"
command -v openssl >/dev/null || fail 2 "openssl is required for contract.py"
branch="${branch:-feat/soonest-reset-routing-$onto}"
export GOTOOLCHAIN=local

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
contract="$script_dir/contract.py"
repo="$(git -C "$script_dir" rev-parse --show-toplevel)"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
out="$repo/dev-temp/replay/$onto-$stamp"
mkdir -p "$out"
if ! git -C "$repo" check-ignore -q "dev-temp/replay"; then
  printf '*\n' > "$repo/dev-temp/.gitignore"
fi
log="$out/replay.log"
exec > >(tee -a "$log") 2>&1
echo "replay of $series onto $onto, output in $out"

remote_url="$(git -C "$repo" remote get-url "$remote")" || fail 2 "remote $remote does not exist"
[[ "$remote_url" =~ github\.com[:/]router-for-me/CLIProxyAPI(\.git)?$ ]] || fail 2 "remote $remote is $remote_url, not router-for-me/CLIProxyAPI"

echo "== 1. verify $onto"
remote_refs="$(git -C "$repo" ls-remote "$remote" "refs/tags/$onto" "refs/tags/$onto^{}")"
remote_sha="$(awk -v ref="refs/tags/$onto^{}" '$2 == ref {print $1}' <<<"$remote_refs")"
[[ -n "$remote_sha" ]] || remote_sha="$(awk -v ref="refs/tags/$onto" '$2 == ref {print $1}' <<<"$remote_refs")"
[[ -n "$remote_sha" ]] || fail 2 "tag $onto does not exist on $remote"
git -C "$repo" fetch --no-tags "$remote" "refs/tags/$onto:refs/tags/$onto" || fail 2 "fetching $onto failed or the local tag differs from $remote"
local_sha="$(git -C "$repo" rev-parse "$onto^{commit}")"
[[ "$local_sha" == "$remote_sha" ]] || fail 2 "local $onto is $local_sha but $remote has $remote_sha"
if command -v gh >/dev/null; then
  release="$(gh release view "$onto" --repo router-for-me/CLIProxyAPI --json isDraft,isPrerelease --jq '"\(.isDraft) \(.isPrerelease)"')" || fail 2 "no GitHub release for $onto"
  [[ "$release" == "false false" ]] || fail 2 "GitHub release $onto is a draft or prerelease ($release)"
  echo "release $onto is published and stable"
else
  fail 2 "gh is required to confirm that $onto is a published stable release"
fi
echo "$onto is $local_sha on $remote"

base="${series%%..*}"
tip="${series##*..}"
git -C "$repo" rev-parse --verify --quiet "$base^{commit}" >/dev/null || fail 2 "series base $base does not exist"
git -C "$repo" rev-parse --verify --quiet "$tip^{commit}" >/dev/null || fail 2 "series tip $tip does not exist"
[[ -z "$(git -C "$repo" rev-list --merges "$series")" ]] || fail 2 "series $series contains merge commits"
mapfile -t commits < <(git -C "$repo" rev-list --reverse "$series")
[[ ${#commits[@]} -gt 0 ]] || fail 2 "series $series is empty"
echo "series of ${#commits[@]} commits:"
git -C "$repo" log --reverse --format='  %H %an: %s' "$series"
if git -C "$repo" rev-parse --verify --quiet "refs/heads/$branch" >/dev/null; then
  fail 2 "branch $branch already exists"
fi

run_contract() {
  local binary="$1" name="$2" code=0
  python3 -I "$contract" --binary "$binary" --workdir "$out/contract-$name" --report "$out/contract-$name.json" || code=$?
  return "$code"
}

echo "== 2. stock $onto against the contract"
git -C "$repo" worktree add --detach "$out/stock" "$onto" >/dev/null
(cd "$out/stock" && "$go_bin" build -o "$out/stock-cli-proxy-api" ./cmd/server) || fail 4 "stock build of $onto failed"
git -C "$repo" worktree remove --force "$out/stock"
stock_code=0
run_contract "$out/stock-cli-proxy-api" stock || stock_code=$?
case "$stock_code" in
  0) echo "RETIRE: stock $onto passes the soonest-reset contract, so the patch is no longer needed. Nothing was replayed."; exit 10 ;;
  1) echo "stock $onto fails the contract, so the patch is still needed" ;;
  *) fail 6 "contract harness error or failed prerequisite on stock $onto (exit $stock_code), so it shows neither support nor its absence; see $out" ;;
esac

echo "== 3. cherry-pick onto $onto as $branch"
git -C "$repo" worktree add -b "$branch" "$out/patched" "$onto" >/dev/null
for commit in "${commits[@]}"; do
  if ! git -C "$out/patched" cherry-pick "$commit" >/dev/null 2>&1; then
    echo "conflicting files:"
    git -C "$out/patched" diff --name-only --diff-filter=U | sed 's/^/  /' || true
    git -C "$out/patched" cherry-pick --abort || true
    fail 3 "cherry-pick of $(git -C "$repo" log -1 --format='%h %s' "$commit") conflicts on $onto; $branch holds the commits before it"
  fi
  echo "  picked $(git -C "$out/patched" log -1 --format='%h %an: %s')"
done

echo "== 4. gofmt, build and tests"
cd "$out/patched"
mapfile -t changed_go < <(git diff --name-only --diff-filter=AM "$onto" HEAD -- '*.go')
if [[ ${#changed_go[@]} -gt 0 ]]; then
  unformatted="$("$gofmt_bin" -l "${changed_go[@]}")"
  [[ -z "$unformatted" ]] || fail 4 "gofmt reports unformatted files: $unformatted"
fi
"$go_bin" build -o "$out/patched-cli-proxy-api" ./cmd/server || fail 4 "patched build failed"
if [[ "$quick" -eq 1 ]]; then
  mapfile -t packages < <(printf '%s\n' "${changed_go[@]}" | xargs -r -n1 dirname | sort -u | sed 's|^|./|')
  echo "go test -count=1 ${packages[*]}"
  "$go_bin" test -count=1 "${packages[@]}" > "$out/go-test.txt" 2>&1 || { tail -40 "$out/go-test.txt"; fail 4 "tests failed, see $out/go-test.txt"; }
else
  echo "go test -count=1 ./..."
  "$go_bin" test -count=1 ./... > "$out/go-test.txt" 2>&1 || { grep -E '^(FAIL|---|panic)' "$out/go-test.txt" | head -40; fail 4 "tests failed, see $out/go-test.txt"; }
fi
echo "tests passed"

echo "== 5. patched $branch against the contract"
patched_code=0
run_contract "$out/patched-cli-proxy-api" patched || patched_code=$?
case "$patched_code" in
  0) ;;
  1) fail 5 "patched build fails the contract, see $out/contract-patched.json" ;;
  *) fail 6 "contract harness error or failed prerequisite on the patched build (exit $patched_code); see $out" ;;
esac

echo "== candidate ready, nothing was pushed or published"
echo "branch:   $branch"
echo "base:     $onto $local_sha"
echo "commits:"
git log --reverse --format='  %H %an: %s' "$onto..HEAD"
echo "binary:   $out/patched-cli-proxy-api"
cd "$repo"
# Go sources left under dev-temp/ fail TestInPlaceByteWritesAreReviewed when the parent checkout runs go test ./...
git worktree remove "$out/patched"
echo "The patched worktree was removed; the branch keeps the result. Review $branch before any push."
