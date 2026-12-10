#!/usr/bin/env python3
"""Build a soonest-reset candidate image for an official CLIProxyAPI release.

Checks the official tags and the fork's patch branch against the given commits,
tests the stock release and the replayed patch inside Docker build containers
with the contract pinned at the patch tip, and exports the tested binary as a
linux/amd64 image archive with a JSON receipt. It never pushes, publishes or
deploys. fork/weekly/README.md lists the statuses and exit codes.
"""

import argparse
import datetime
import gzip
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import traceback

OFFICIAL_URL = "https://github.com/router-for-me/CLIProxyAPI.git"
FORK_URL = "https://github.com/lincarl/CLIProxyAPI.git"
CONTRACT_PATH = "fork/soonest-reset/contract.py"
GO_IMAGE = "docker.io/library/golang:1.26-bookworm"
RUNTIME_IMAGE = "docker.io/library/debian:bookworm"
PLATFORM = "linux/amd64"
IMAGE_REPOSITORY = "cliproxyapi-soonest-reset-candidate"
COMMITTER_NAME = "CLIProxyAPI weekly builder"
COMMITTER_EMAIL = "weekly-builder@example.invalid"
MAX_PATCH_COMMITS = 50
# The upstream Dockerfile that runtime.Dockerfile was checked against (v8.1.20).
# When upstream changes its packaging, review runtime.Dockerfile before updating this.
UPSTREAM_DOCKERFILE_SHA256 = "4383961a3b97fe728e2226bf417686063569aa43f9d103f37871922561e40488"

# Stock releases route soonest-reset like round-robin, which passes these. A stock
# failure here means a broken build or harness, not missing soonest-reset support.
BASELINE_CHECKS = (
    "discovery reaches each top-tier account once",
    "v8 management switch to round-robin rotates the available accounts",
    "a lower priority tier is never used while the top tier is available",
    "with session affinity, discovery reaches each top-tier account once",
    "an existing session binding stays on its account",
    "with session affinity, a lower priority tier is never used",
)
SOONEST_CHECKS = (
    "new requests go to the earliest weekly reset, not the earliest 5-hour reset",
    "with session affinity, new sessions go to the earliest weekly reset",
)

GO_MODULE = "github.com/router-for-me/CLIProxyAPI/v8"
# Upstream tests reproduced as intermittent on an unchanged official release, with
# the failure each one shows then. When every failure of a go test run is one of
# these, the suite runs once more in full. README.md gives the evidence.
KNOWN_FLAKES = {
    (GO_MODULE + "/internal/api", "TestServerWebsocketTunnel_EndToEndAndTenantIsolation"):
        'unexpected initial server_list: {"type":"server_list","servers":[]}',
    (GO_MODULE + "/internal/runtime/executor",
     "TestAIStudioExecutorClaudeMalformedFunctionCallCancelAfterErrorRecordsConductorFailure/stream_end"):
        "timed out waiting for conductor result",
}
CRASH_MARKERS = ("DATA RACE", "test timed out", "[setup failed]", "[build failed]")

EXIT_CODES = {"candidate": 0, "error": 1, "refused": 3, "replay-conflict": 4,
              "stock-failed": 5, "patched-failed": 6, "stock-passes": 10}
TIMEOUTS = {"git": 120, "fetch": 900, "lane": 3 * 3600, "image": 1800, "docker": 300, "save": 1800}
HERE = os.path.dirname(os.path.abspath(__file__))
BUILDER_FILES = ("build_candidate.py", "lane.sh", "lane.Dockerfile", "runtime.Dockerfile")
TAG_RE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
SHA_RE = re.compile(r"[0-9a-f]{40}")
PATCH_REF_RE = re.compile(r"refs/heads/[A-Za-z0-9._/-]+")
PATH_RE = re.compile(r"/[A-Za-z0-9._/+-]*")


class Stop(Exception):
    def __init__(self, status, reason, **details):
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.details = details


def isolated_git_env(home):
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": home, "XDG_CONFIG_HOME": home,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C", "TZ": "UTC"}


def stable_tag(value):
    if not TAG_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a stable vMAJOR.MINOR.PATCH tag")
    return value


def full_sha(value):
    if not SHA_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a full lowercase 40-hex commit SHA")
    return value


def patch_ref(value):
    valid = PATCH_REF_RE.fullmatch(value) and subprocess.run(
        ["git", "check-ref-format", value], env=isolated_git_env(os.devnull),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=TIMEOUTS["git"]).returncode == 0
    if not valid:
        raise argparse.ArgumentTypeError(f"{value!r} is not a valid refs/heads/... branch ref")
    return value


def private_empty_dir(value):
    path = os.path.abspath(value)
    try:
        info = os.lstat(path)
    except OSError as err:
        raise argparse.ArgumentTypeError(f"{path} does not exist: {err.strerror}")
    if not PATH_RE.fullmatch(path):
        raise argparse.ArgumentTypeError(f"{path} must use only letters, digits and ._/+-")
    if not stat.S_ISDIR(info.st_mode):
        raise argparse.ArgumentTypeError(f"{path} is not a directory (symlinks are refused)")
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise argparse.ArgumentTypeError(f"{path} must be owned by this user with no group or other access (mode 0700)")
    if os.listdir(path):
        raise argparse.ArgumentTypeError(f"{path} is not empty")
    return path


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tag", required=True, type=stable_tag, help="official stable tag to build, vMAJOR.MINOR.PATCH")
    parser.add_argument("--upstream-commit", required=True, type=full_sha, help="commit the official tag must point to")
    parser.add_argument("--patch-base-tag", required=True, type=stable_tag, help="official tag the patch series sits on")
    parser.add_argument("--patch-base-commit", required=True, type=full_sha, help="commit the patch base tag must point to")
    parser.add_argument("--patch-ref", required=True, type=patch_ref, help="fork branch holding the reviewed patch series")
    parser.add_argument("--patch-tip", required=True, type=full_sha, help="commit the fork branch must point to")
    parser.add_argument("--output", required=True, type=private_empty_dir, help="existing, empty, mode 0700 directory for results")
    return parser.parse_args(argv)


def version(tag):
    return tuple(int(part) for part in TAG_RE.fullmatch(tag).groups())


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def tail(path, lines=25):
    try:
        with open(path, "rb") as handle:
            handle.seek(max(0, os.path.getsize(path) - 8192))
            return "\n".join(handle.read().decode("utf-8", "replace").splitlines()[-lines:])
    except OSError:
        return ""


def describe(code):
    if code is None:
        return "did not run"
    return {124: "timed out", 137: "was killed after timing out"}.get(code, f"exited {code}")


def read_lane(path):
    def text(name):
        try:
            with open(os.path.join(path, name), errors="replace") as handle:
                return handle.read()
        except OSError:
            return None

    def code(name):
        value = (text(name + ".exit") or "").strip()
        return int(value) if re.fullmatch(r"[0-9]+", value) else None

    return {"path": path, "gofmt": code("gofmt"), "build": code("build"), "go_test": code("go-test"),
            "go_test_log": text("go-test.log") or "", "go_test_retry": None,
            "contract": code("contract"), "report": text("contract.json"),
            "unformatted": sorted({line.strip() for line in (text("gofmt.log") or "").splitlines() if line.strip()})}


def known_flakes_only(log_text, code):
    """Return (flaky test names, None) when every failure in a `go test -json` log is a
    KNOWN_FLAKES failure, else (None, reason)."""
    if code != 1:
        return None, f"go test {describe(code)}"
    failed_tests, failed_packages, outputs = set(), set(), {}
    for line in log_text.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if not isinstance(event, dict):
            return None, f"go test printed a line that is not a test event: {line[:200]!r}"
        package, test, action = event.get("Package") or event.get("ImportPath"), event.get("Test"), event.get("Action")
        if action == "build-fail" or event.get("FailedBuild"):
            return None, f"{package} failed to build"
        if action == "output":
            outputs.setdefault((package, test), []).append(event.get("Output") or "")
        elif action == "fail" and test:
            failed_tests.add((package, test))
        elif action == "fail":
            failed_packages.add(package)
    if not failed_tests:
        return None, "go test failed without a failed test"
    known = {key for key in failed_tests if key in KNOWN_FLAKES}

    def own_output(key):
        return "".join(outputs.get(key, []))

    def status_lines_only(key):
        return all(line.startswith(("=== ", "--- ")) for line in own_output(key).splitlines() if line.strip())

    unknown = sorted(f"{p} {t}" for p, t in failed_tests - known
                     if not (status_lines_only((p, t)) and any(kp == p and kt.startswith(t + "/") for kp, kt in known)))
    if unknown:
        more = f" and {len(unknown) - 10} more" if len(unknown) > 10 else ""
        return None, f"failed tests {unknown[:10]}{more}"
    bare = sorted(failed_packages - {p for p, _ in failed_tests})
    if bare:
        return None, f"packages failed outside any test {bare}"
    for key in sorted(known):
        if KNOWN_FLAKES[key] not in own_output(key):
            return None, f"{key[1]} failed without its known flake failure"
    for text in [own_output(key) for key in known] + [own_output((p, None)) for p in failed_packages]:
        lines = [line.strip() for line in text.splitlines()]
        crash = [line for line in lines if line.startswith(("panic:", "fatal error:")) or any(m in line for m in CRASH_MARKERS)]
        if crash:
            return None, f"go test output shows a crash or setup failure: {crash[:3]}"
    return sorted(t for _, t in known), None


def go_test_problem(lane):
    if lane["go_test"] == 0:
        return None
    flakes, reason = known_flakes_only(lane["go_test_log"], lane["go_test"])
    if flakes is None:
        return f"go test ./... {describe(lane['go_test'])}: {reason}"
    if lane["go_test_retry"] != 0:
        return (f"go test ./... failed only with known upstream flakes {flakes}, "
                f"and its full repeat {describe(lane['go_test_retry'])}")
    return None


def lane_problems(lane):
    steps = (("gofmt -l .", "gofmt"), ("go build", "build"))
    problems = [f"{label} {describe(lane[key])}" for label, key in steps if lane[key] != 0]
    return problems + [p for p in [go_test_problem(lane)] if p]


def contract_checks(lane):
    if lane["contract"] is None:
        raise ValueError("the contract did not run")
    try:
        report = json.loads(lane["report"] or "")
    except ValueError:
        raise ValueError("contract.json is missing or not JSON")
    checks = report.get("checks") if isinstance(report, dict) else None
    if not isinstance(checks, list) or not checks or not all(
            isinstance(c, dict) and isinstance(c.get("check"), str) and isinstance(c.get("passed"), bool) for c in checks):
        raise ValueError("contract.json has no well-formed checks")
    if report.get("exit_code") != lane["contract"]:
        raise ValueError(f"contract.json says exit {report.get('exit_code')!r} but the contract exited {lane['contract']}")
    unexpected = report.get("unexpected_upstream")
    if not isinstance(unexpected, list):
        raise ValueError("contract.json has no unexpected_upstream list")
    if unexpected:
        raise ValueError(f"the binary sent requests the fake upstream does not serve: {unexpected}")
    results = {c["check"]: c["passed"] for c in checks}
    if len(results) != len(checks):
        raise ValueError("contract.json repeats a check name")
    missing = [name for name in BASELINE_CHECKS + SOONEST_CHECKS if name not in results]
    if missing:
        raise ValueError(f"contract.json lacks known checks {missing}")
    if (lane["contract"] == 0) != all(results.values()):
        raise ValueError("the contract exit code disagrees with its check results")
    return results


def summary(results):
    return {"passed": sum(results.values()), "total": len(results), "failed": [n for n, ok in results.items() if not ok]}


def classify_stock(lane):
    problems = lane_problems(lane)
    if problems:
        raise Stop("stock-failed", f"stock lane failed: {'; '.join(problems)}; see {lane['path']}")
    if lane["contract"] not in (0, 1):
        raise Stop("stock-failed", f"stock contract {describe(lane['contract'])}; only exit 0 or 1 is a contract result")
    try:
        results = contract_checks(lane)
    except ValueError as err:
        raise Stop("stock-failed", f"stock contract {describe(lane['contract'])} without a usable result: {err}")
    if lane["contract"] == 0:
        return "passes", results
    broken = [name for name in BASELINE_CHECKS if not results[name]]
    if broken:
        raise Stop("stock-failed", "stock fails checks that do not depend on soonest-reset, so its contract result "
                   f"does not show missing support: {broken}", contract=summary(results))
    if all(results[name] for name in SOONEST_CHECKS):
        raise Stop("stock-failed", "stock fails the contract but passes every known soonest-reset ranking check; "
                   "review whether upstream now supports soonest-reset", contract=summary(results))
    return "needs-patch", results


def check_patched(lane, stock_lane, stock_results):
    problems = lane_problems(lane)
    new = sorted(set(lane["unformatted"]) - set(stock_lane["unformatted"]))
    if new:
        problems.append(f"gofmt reports files the stock release does not: {new}")
    if problems:
        raise Stop("patched-failed", f"patched lane failed: {'; '.join(problems)}; see {lane['path']}", unformatted=new)
    try:
        results = contract_checks(lane)
    except ValueError as err:
        raise Stop("patched-failed", f"patched contract {describe(lane['contract'])} without a usable result: {err}")
    if lane["contract"] != 0:
        raise Stop("patched-failed", f"patched build fails the contract: {summary(results)['failed']}", contract=summary(results))
    if list(results) != list(stock_results):
        raise Stop("patched-failed", "the contract ran different checks on the stock and patched builds")
    return results


def check_binary(path, commit):
    with open(path, "rb") as handle:
        data = handle.read()
    if data[:5] != b"\x7fELF\x02" or data[18:20] != b"\x3e\x00":
        raise Stop("error", f"{path} is not a 64-bit x86-64 ELF binary")
    if commit.encode() not in data:
        raise Stop("error", f"{path} does not carry the commit stamp {commit}")


def verify_archive(path, image_id, local_tag, expected):
    def fail(reason):
        raise Stop("error", f"image archive {path} {reason}")

    with tarfile.open(path) as archive:
        def read(name):
            try:
                return archive.extractfile(archive.getmember(name)).read()
            except (KeyError, AttributeError):
                fail(f"lacks {name}")

        manifest = json.loads(read("manifest.json"))
        if not isinstance(manifest, list) or len(manifest) != 1:
            fail("must hold exactly one image")
        entry = manifest[0]
        if local_tag not in (entry.get("RepoTags") or []):
            fail(f"is not tagged {local_tag}")
        config_bytes = read(entry["Config"])
        config_digest = "sha256:" + hashlib.sha256(config_bytes).hexdigest()
        ids = {config_digest}
        if "index.json" in archive.getnames():
            ids.update(m.get("digest") for m in json.loads(read("index.json")).get("manifests", []))
        if image_id not in ids:
            fail(f"does not hold image {image_id}")
        config = json.loads(config_bytes)
        if (config.get("os"), config.get("architecture")) != ("linux", "amd64"):
            fail(f"holds a {config.get('os')}/{config.get('architecture')} image, not linux/amd64")
        found = {}
        for layer in entry.get("Layers", []):
            with tarfile.open(fileobj=archive.extractfile(archive.getmember(layer)), mode="r:*") as inner:
                for member in inner:
                    name = os.path.normpath(member.name).lstrip("/")
                    if name in expected:
                        found[name] = hashlib.sha256(inner.extractfile(member).read()).hexdigest() if member.isfile() else None
        if found != expected:
            fail(f"does not hold the tested files: expected {expected}, found {found}")
    return config_digest


class Builder:
    def __init__(self, args):
        self.args = args
        self.out = args.output
        self.scratch = os.path.join(self.out, "scratch")
        self.repo = os.path.join(self.scratch, "repo")
        self.logs = os.path.join(self.out, "logs")
        self.stage = "verify"
        self.schemes = sorted({url.split("://", 1)[0] for url in (OFFICIAL_URL, FORK_URL)})

    def run(self, cmd, log, timeout, capture=False, env=None, cwd=None):
        with open(os.path.join(self.logs, log), "ab") as handle:
            handle.write(("$ " + " ".join(cmd) + "\n").encode())
            handle.flush()
            try:
                proc = subprocess.run(cmd, cwd=cwd or self.scratch, env=env, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE if capture else handle, stderr=handle, timeout=timeout)
            except subprocess.TimeoutExpired:
                raise Stop("error", f"{' '.join(cmd[:3])} timed out after {timeout}s; see logs/{log}")
            except OSError as err:
                raise Stop("error", f"cannot run {cmd[0]}: {err}")
            if capture:
                handle.write(proc.stdout)
        return proc

    def must(self, proc, log, what, status="error"):
        if proc.returncode != 0:
            raise Stop(status, f"{what} {describe(proc.returncode)}: {tail(os.path.join(self.logs, log), 8)}")
        return proc.stdout.decode().strip() if proc.stdout is not None else ""

    def git(self, *args, timeout=TIMEOUTS["git"], extra_env=None, check=True):
        config = ["core.hooksPath=/dev/null", "credential.helper=", "protocol.allow=never", "core.autocrlf=false",
                  "core.fsmonitor=false", "rerere.enabled=false", "gc.auto=0", "maintenance.auto=false",
                  "commit.gpgSign=false", "advice.detachedHead=false", "fetch.fsckObjects=true"]
        config += [f"protocol.{scheme}.allow=always" for scheme in self.schemes]
        env = isolated_git_env(os.path.join(self.scratch, "home"))
        env.update(extra_env or {})
        cmd = ["git", *[item for pair in config for item in ("-c", pair)], *args]
        proc = self.run(cmd, "git.log", timeout, capture=True, env=env, cwd=self.repo)
        return self.must(proc, "git.log", "git " + args[0]) if check else proc

    def docker(self, *args, log="docker.log", timeout=TIMEOUTS["docker"], capture=False):
        return self.run(["docker", *args], log, timeout, capture=capture, env=dict(os.environ))

    def remote_refs(self, url, refs, timeout=TIMEOUTS["fetch"]):
        lines = self.git("ls-remote", url, *refs, timeout=timeout).splitlines()
        return {ref: sha for sha, ref in (line.split("\t", 1) for line in lines if "\t" in line)}

    def build(self):
        a = self.args
        os.makedirs(os.path.join(self.scratch, "home"))
        os.makedirs(self.repo)
        self.git("init", "--quiet", "--template=")
        if version(a.tag) < version(a.patch_base_tag):
            raise Stop("refused", f"{a.tag} is older than the patch base {a.patch_base_tag}")

        print("== verify official tags and the fork patch branch", flush=True)
        tags = {a.tag: a.upstream_commit, a.patch_base_tag: a.patch_base_commit}
        official = self.remote_refs(OFFICIAL_URL, [f"refs/tags/{t}{peel}" for t in tags for peel in ("", "^{}")])
        for tag, expected in tags.items():
            ref = f"refs/tags/{tag}"
            actual = official.get(ref + "^{}", official.get(ref))
            if actual is None:
                raise Stop("refused", f"the official repository has no tag {tag}")
            if actual != expected:
                raise Stop("refused", f"official {tag} points to {actual}, not {expected}")
        fork = self.remote_refs(FORK_URL, [a.patch_ref])
        if fork.get(a.patch_ref) is None:
            raise Stop("refused", f"the fork has no branch {a.patch_ref}")
        if fork[a.patch_ref] != a.patch_tip:
            raise Stop("refused", f"fork {a.patch_ref} points to {fork[a.patch_ref]}, not {a.patch_tip}")
        self.git("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", OFFICIAL_URL,
                 *[f"+refs/tags/{t}:refs/official/{t}" for t in tags], timeout=TIMEOUTS["fetch"])
        self.git("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", FORK_URL,
                 f"+{a.patch_ref}:refs/fork/patch", timeout=TIMEOUTS["fetch"])
        for ref, expected in [(f"refs/official/{t}", c) for t, c in tags.items()] + [("refs/fork/patch", a.patch_tip)]:
            fetched = self.git("rev-parse", "--verify", ref + "^{commit}")
            if fetched != expected:
                raise Stop("refused", f"{ref} changed while fetching: {fetched}, not {expected}")

        lines = self.git("rev-list", "--topo-order", "--reverse", "--parents",
                         f"{a.patch_base_commit}..{a.patch_tip}").splitlines()
        if not lines or len(lines) > MAX_PATCH_COMMITS:
            raise Stop("refused", f"the patch series {a.patch_base_tag}..{a.patch_ref} has {len(lines)} commits, "
                       f"expected 1 to {MAX_PATCH_COMMITS}")
        previous = a.patch_base_commit
        commits = []
        for line in lines:
            commit, *parents = line.split()
            if parents != [previous]:
                raise Stop("refused", f"{a.patch_ref} is not a linear series on {a.patch_base_tag}: "
                           f"{commit} has parents {parents}, expected [{previous}]")
            commits.append(commit)
            previous = commit
        if self.git("merge-base", "--is-ancestor", commits[0], a.upstream_commit, check=False).returncode == 0:
            raise Stop("refused", f"the patch series starts with {commits[0]}, which official {a.tag} already "
                       f"contains, so the series does not start at {a.patch_base_tag}")
        self.commits = [{"commit": c, "subject": self.git("log", "-1", "--format=%s", c)} for c in commits]

        self.contract = os.path.join(self.scratch, "contract.py")
        with open(self.contract, "wb") as handle:
            handle.write(self.git_blob(f"{a.patch_tip}:{CONTRACT_PATH}"))
        dockerfile = hashlib.sha256(self.git_blob(f"{a.upstream_commit}:Dockerfile")).hexdigest()
        if dockerfile != UPSTREAM_DOCKERFILE_SHA256:
            raise Stop("refused", f"the upstream Dockerfile at {a.tag} changed (sha256 {dockerfile}); review "
                       "fork/weekly/runtime.Dockerfile against it and update UPSTREAM_DOCKERFILE_SHA256")

        self.stage = "stock"
        self.go_image = self.resolve(GO_IMAGE)
        self.runtime_image = self.resolve(RUNTIME_IMAGE)
        stock = self.lane("stock", a.upstream_commit)
        verdict, stock_results = classify_stock(stock)
        if verdict == "passes":
            return "stock-passes", (f"stock {a.tag} passes all {len(stock_results)} contract checks; "
                                    "the patch is no longer needed and no patched image was built"), {"contract": summary(stock_results)}

        self.stage = "replay"
        candidate, replayed = self.replay()
        self.stage = "patched"
        patched = self.lane("patched", candidate)
        patched_results = check_patched(patched, stock, stock_results)
        binary = os.path.join(patched["path"], "CLIProxyAPI")
        check_binary(binary, candidate)

        self.stage = "package"
        receipt = self.package(candidate, replayed, binary, stock_results, patched_results)
        return "candidate", f"candidate {candidate} for {a.tag} is image {receipt['image']['id']}", {"receipt": "receipt.json"}

    def git_blob(self, spec):
        proc = self.run(["git", "cat-file", "blob", spec], "git.log", TIMEOUTS["git"], capture=True,
                        env=isolated_git_env(os.path.join(self.scratch, "home")), cwd=self.repo)
        if proc.returncode != 0:
            raise Stop("refused", f"cannot read {spec}: {tail(os.path.join(self.logs, 'git.log'), 3)}")
        return proc.stdout

    def resolve(self, ref):
        proc = self.docker("buildx", "imagetools", "inspect", "--format", "{{json .Manifest}}", ref, capture=True)
        try:
            digest = json.loads(self.must(proc, "docker.log", f"resolving {ref}")).get("digest", "")
        except (ValueError, AttributeError):
            digest = ""
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise Stop("error", f"cannot read the manifest digest of {ref}; see logs/docker.log")
        return f"{ref}@{digest}"

    def build_date(self, commit):
        return self.git("log", "-1", "--format=%cd", "--date=format-local:%Y-%m-%dT%H:%M:%SZ", commit)

    def lane(self, name, commit):
        print(f"== {name} lane: gofmt, build, go test and contract for {commit}", flush=True)
        context = os.path.join(self.scratch, name)
        os.makedirs(os.path.join(context, "src"))
        archive = context + ".tar"
        self.git("archive", "--format=tar", "-o", archive, commit)
        self.must(self.run(["tar", "-x", "-f", archive, "-C", os.path.join(context, "src")], "git.log", TIMEOUTS["git"]),
                  "git.log", "unpacking the source")
        os.remove(archive)
        shutil.copyfile(os.path.join(HERE, "lane.sh"), os.path.join(context, "lane.sh"))
        shutil.copyfile(self.contract, os.path.join(context, "contract.py"))
        dest = os.path.join(self.out, name)
        self.lane_build(context, "result", dest, commit, f"{name}-lane.log")
        lane = read_lane(dest)
        flakes = known_flakes_only(lane["go_test_log"], lane["go_test"])[0] if lane["go_test"] else None
        if flakes:
            print(f"== {name} lane: go test failed only with known upstream flakes {flakes}; "
                  "running the full suite once more", flush=True)
            retry = dest + "-retry"
            self.lane_build(context, "retest-result", retry, commit, f"{name}-retry.log")
            lane["go_test_retry"] = read_lane(retry)["go_test"]
        return lane

    def lane_build(self, context, target, dest, commit, log):
        proc = self.docker("buildx", "build", "--platform", PLATFORM, "--no-cache", "--provenance=false", "--sbom=false",
                           "--progress=plain", "--file", os.path.join(HERE, "lane.Dockerfile"), "--target", target,
                           "--build-arg", f"GO_IMAGE={self.go_image}", "--build-arg", f"VERSION={self.args.tag}",
                           "--build-arg", f"COMMIT={commit}", "--build-arg", f"BUILD_DATE={self.build_date(commit)}",
                           "--output", f"type=local,dest={dest}", context, log=log, timeout=TIMEOUTS["lane"])
        self.must(proc, log, f"the {os.path.basename(dest)} lane build")

    def replay(self):
        a = self.args
        print(f"== replay {len(self.commits)} commits onto {a.tag}", flush=True)
        self.git("checkout", "--quiet", "--detach", a.upstream_commit)
        env = {"GIT_COMMITTER_NAME": COMMITTER_NAME, "GIT_COMMITTER_EMAIL": COMMITTER_EMAIL,
               "GIT_COMMITTER_DATE": self.git("log", "-1", "--format=%cI", a.upstream_commit)}
        replayed = []
        for position, entry in enumerate(self.commits, 1):
            if self.git("cherry-pick", "-x", entry["commit"], extra_env=env, check=False).returncode != 0:
                output = tail(os.path.join(self.logs, "git.log"), 4)
                paths = sorted(p for p in self.git("diff", "--name-only", "--diff-filter=U", "-z").split("\0") if p)
                self.git("cherry-pick", "--abort", check=False)
                where = f"in {', '.join(paths)}" if paths else f"without conflicting paths (empty or failed): {output}"
                raise Stop("replay-conflict", f"commit {position} of {len(self.commits)}, {entry['commit']} "
                           f"({entry['subject']}), does not apply on {a.tag} {where}",
                           commit=entry["commit"], subject=entry["subject"], position=position, paths=paths,
                           applied=[r["source"] for r in replayed])
            replayed.append({"source": entry["commit"], "commit": self.git("rev-parse", "HEAD")})
        candidate = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/heads/candidate", candidate)
        return candidate, replayed

    def package(self, candidate, replayed, binary, stock_results, patched_results):
        a = self.args
        print("== package the tested binary", flush=True)
        context = os.path.join(self.scratch, "runtime")
        os.makedirs(context)
        files = {"CLIProxyAPI/CLIProxyAPI": binary,
                 "CLIProxyAPI/config.example.yaml": os.path.join(self.scratch, "patched", "src", "config.example.yaml")}
        expected = {}
        for name, source in files.items():
            target = os.path.join(context, os.path.basename(name))
            shutil.copyfile(source, target)
            expected[name] = sha256_file(source)
            if sha256_file(target) != expected[name]:
                raise Stop("error", f"copying {source} changed its contents")
        os.chmod(os.path.join(context, "CLIProxyAPI"), 0o755)

        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        local_tag = f"{IMAGE_REPOSITORY}:{a.tag}-{candidate[:12]}-{stamp}-{os.urandom(3).hex()}"
        if self.docker("image", "inspect", local_tag, capture=True).returncode == 0:
            raise Stop("error", f"local tag {local_tag} already exists; it is never overwritten")
        log = "runtime-image.log"
        proc = self.docker("buildx", "build", "--platform", PLATFORM, "--no-cache", "--provenance=false", "--sbom=false",
                           "--progress=plain", "--file", os.path.join(HERE, "runtime.Dockerfile"),
                           "--build-arg", f"RUNTIME_IMAGE={self.runtime_image}", "--build-arg", f"VERSION={a.tag}",
                           "--build-arg", f"REVISION={candidate}", "--tag", local_tag, "--load", context,
                           log=log, timeout=TIMEOUTS["image"])
        self.must(proc, log, "the runtime image build")
        inspect = self.must(self.docker("image", "inspect", local_tag, capture=True), "docker.log", "docker image inspect")
        info = json.loads(inspect)[0]
        image_id = info.get("Id", "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            raise Stop("error", f"docker image inspect returned no image ID for {local_tag}")
        if (info.get("Os"), info.get("Architecture")) != ("linux", "amd64"):
            raise Stop("error", f"{local_tag} is {info.get('Os')}/{info.get('Architecture')}, not linux/amd64")

        saved = os.path.join(self.scratch, "image.tar")
        self.must(self.docker("save", "-o", saved, local_tag, timeout=TIMEOUTS["save"]), "docker.log", "docker save")
        config_digest = verify_archive(saved, image_id, local_tag, expected)
        name = f"cliproxyapi-{a.tag}-soonest-reset-{candidate[:12]}.tar.gz"
        with open(saved, "rb") as source, open(os.path.join(self.out, name), "xb") as raw, \
                gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as packed:
            shutil.copyfileobj(source, packed, 1 << 20)
        os.remove(saved)

        bundle = os.path.join(self.out, "candidate.bundle")
        self.git("bundle", "create", bundle, "refs/heads/candidate", f"^{a.upstream_commit}")
        receipt = {
            "schema": 1,
            "status": "candidate",
            "tag": a.tag,
            "upstream": {"repository": OFFICIAL_URL, "tag": a.tag, "commit": a.upstream_commit},
            "patch": {"repository": FORK_URL, "ref": a.patch_ref, "tip": a.patch_tip, "base_tag": a.patch_base_tag,
                      "base_commit": a.patch_base_commit, "commits": self.commits},
            "candidate": {"commit": candidate, "tree": self.git("rev-parse", f"{candidate}^{{tree}}"),
                          "replayed": replayed, "committer": f"{COMMITTER_NAME} <{COMMITTER_EMAIL}>",
                          "bundle": os.path.basename(bundle), "bundle_sha256": sha256_file(bundle)},
            "contract": {"path": CONTRACT_PATH, "sha256": sha256_file(self.contract),
                         "stock": summary(stock_results), "patched": summary(patched_results)},
            "build": {"platform": PLATFORM, "go_image": self.go_image, "runtime_image": self.runtime_image,
                      "builder_files": {f: sha256_file(os.path.join(HERE, f)) for f in BUILDER_FILES}},
            "binary": {"sha256": expected["CLIProxyAPI/CLIProxyAPI"], "version": a.tag, "commit": candidate,
                       "build_date": self.build_date(candidate)},
            "config_example_sha256": expected["CLIProxyAPI/config.example.yaml"],
            "image": {"id": image_id, "config_digest": config_digest, "local_tag": local_tag,
                      "os": "linux", "architecture": "amd64"},
            "archive": {"file": name, "sha256": sha256_file(os.path.join(self.out, name)),
                        "size": os.path.getsize(os.path.join(self.out, name))},
            "created": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        with open(os.path.join(self.out, "receipt.json"), "x") as handle:
            json.dump(receipt, handle, indent=2)
        return receipt


def main(argv=None):
    try:
        args = parse_args(argv)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else 2
    builder = Builder(args)
    os.makedirs(builder.logs)
    details = {}
    try:
        status, reason, details = builder.build()
    except Stop as stop:
        status, reason, details = stop.status, stop.reason, stop.details
    except Exception as err:
        status, reason = "error", f"unexpected {type(err).__name__}: {err}; see logs/traceback.txt"
        with open(os.path.join(builder.logs, "traceback.txt"), "w") as handle:
            traceback.print_exc(file=handle)
    finally:
        shutil.rmtree(builder.scratch, ignore_errors=True)
    result = {"status": status, "exit_code": EXIT_CODES[status], "stage": builder.stage, "reason": reason,
              "details": details, "inputs": {k: v for k, v in vars(args).items() if k != "output"},
              "finished": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    with open(os.path.join(args.output, "result.json"), "w") as handle:
        json.dump(result, handle, indent=2)
    print(f"{status}: {reason}", file=sys.stdout if status in ("candidate", "stock-passes") else sys.stderr, flush=True)
    return EXIT_CODES[status]


if __name__ == "__main__":
    sys.exit(main())
