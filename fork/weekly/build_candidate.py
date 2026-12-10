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
import signal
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

# The contract report format this builder reads: the one with stable check IDs and the
# outcome the contract expects from a release without the patch.
CONTRACT_REPORT_KEYS = {"binary", "exit_code", "harness_error", "checks", "refused_outbound", "unexpected_upstream"}
CONTRACT_CHECK_KEYS = {"id", "check", "passed", "detail", "stock_expected", "stock_failure_reason"}
CONTRACT_CHECK_ID_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*(?:\.[a-z0-9]+(?:-[a-z0-9]+)*)+")
# The ranking checks that make soonest-reset what it is. A contract without them, or that
# expects a release without the patch to pass them, cannot show that the patch is needed.
CORE_CHECK_IDS = ("plain.earliest-weekly-reset", "affinity.earliest-weekly-reset")
# Where lane.sh puts the binary that the contract runs; the report must name it.
TESTED_BINARY = "/tmp/out/CLIProxyAPI"

GO_MODULE = "github.com/router-for-me/CLIProxyAPI/v8"


def tunnel_request_log(level, status, query):
    return re.compile(rf'time="[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}T[0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}}(?:Z|[+-][0-9]{{2}}:[0-9]{{2}})" '
                      rf'level={level} msg="{status} \|\s+[0-9.]+(?:ns|µs|ms|s) \|\s+127\.0\.0\.1 \| GET\s+'
                      rf'\\"/v1/tunnel\?{re.escape(query)}\\"" request_id=[0-9a-f-]+')


# Upstream tests reproduced as intermittent on unchanged official v8.1.20. When every failure
# of a go test run is one of these, the suite runs once more in full; README.md gives the
# evidence. An entry applies only in the listed lanes and only while the listed files keep
# the blobs it was reproduced with. A failing entry may print only Go status lines, its exact
# line and, in its own output or its package's, the listed server log lines.
KNOWN_FLAKES = (
    {"package": GO_MODULE + "/internal/api", "test": "TestServerWebsocketTunnel_EndToEndAndTenantIsolation",
     "line": 'server_tunnel_test.go:158: unexpected initial server_list: {"type":"server_list","servers":[]}',
     "logs": (tunnel_request_log("warning", 400, "role=server&uuid=srv-missing-type&name=ServerMissingType"),
              tunnel_request_log("info", 200, "name=Server+A1&role=server&type=cpa-desktop&uuid=srv-a1"),
              tunnel_request_log("info", 200, "name=Server+B1&role=server&type=cpa-cloud&uuid=srv-b1"),
              tunnel_request_log("info", 200, "name=Client+A1&role=client&uuid=cli-a1"),
              tunnel_request_log("info", 200, "name=Server+A2&role=server&type=build-runner&uuid=srv-a2")),
     "lanes": ("stock", "patched"),
     "sources": {"internal/api/server_tunnel_test.go": "91c25164c6786f8298ea76be1e7865bbad3d4138",
                 "internal/wstunnel/handler.go": "e74129591cdc1869fe226448e4cf67403b7fd420"}},
    # Stock only: the patch changes how the conductor records results, which is what this
    # test waits for, so a patched failure here may be a regression and gets no repeat.
    {"package": GO_MODULE + "/internal/runtime/executor",
     "test": "TestAIStudioExecutorClaudeMalformedFunctionCallCancelAfterErrorRecordsConductorFailure/stream_end",
     "line": "aistudio_executor_test.go:804: timed out waiting for conductor result",
     "logs": (),
     "lanes": ("stock",),
     "sources": {"internal/runtime/executor/aistudio_executor_test.go": "5334a6e2b0d922698033eceb723e26f5f0b4631b",
                 "internal/runtime/executor/gemini_executor_test.go": "421864fbb6f0273931f22372052a9ea7c203b995"}},
)
GO_ACTIONS = {"start", "run", "pause", "cont", "pass", "fail", "skip", "output", "bench"}
GO_RESULTS = {"pass", "fail", "skip"}
GO_STATUS_RE = re.compile(r"\s*(?:=== (?:RUN|PAUSE|CONT|NAME) +(\S+)|--- (?:PASS|FAIL|SKIP): (\S+) \([0-9.]+s\))")
GO_PACKAGE_FAIL_RE = re.compile(r"FAIL(?:\t(\S+)\t[0-9.]+s)?")

EXIT_CODES = {"candidate": 0, "error": 1, "refused": 3, "replay-conflict": 4,
              "stock-failed": 5, "patched-failed": 6, "stock-passes": 10}
TIMEOUTS = {"git": 120, "fetch": 900, "lane": 3 * 3600, "image": 1800, "docker": 300, "save": 1800}
# Upper bounds for files the lanes export, so a hostile or broken lane cannot exhaust memory.
READ_LIMITS = {"exit": 64, "log": 64 << 20, "go-test.log": 1 << 30, "contract.json": 16 << 20, "binary": 512 << 20}
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
HERE = os.path.dirname(os.path.abspath(__file__))
BUILDER_FILES = ("build_candidate.py", "lane.sh", "lane.Dockerfile", "runtime.Dockerfile")
TAG_RE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
SHA_RE = re.compile(r"[0-9a-f]{40}")
PATCH_REF_RE = re.compile(r"refs/heads/[A-Za-z0-9._/-]+")
PATH_RE = re.compile(r"/[A-Za-z0-9._/+-]*")
UNPRINTABLE_RE = re.compile(r"[^\t\n\x20-\x7e]")


class Stop(Exception):
    def __init__(self, status, reason, **details):
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.details = details


def isolated_git_env(home):
    return {"PATH": SAFE_PATH, "HOME": home, "XDG_CONFIG_HOME": home, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C", "TZ": "UTC"}


def clip(text, limit=300):
    """Tool output made safe to show: printable ASCII only, at most limit characters."""
    text = UNPRINTABLE_RE.sub("?", text)
    return text if len(text) <= limit else text[:limit] + f"... ({len(text) - limit} more characters)"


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
    if not stat.S_ISDIR(info.st_mode) or os.path.realpath(path) != path:
        raise argparse.ArgumentTypeError(f"{path} is not a directory reached without symlinks")
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise argparse.ArgumentTypeError(f"{path} must be owned by this user with mode 0700")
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
    args = parser.parse_args(argv)
    if args.tag == args.patch_base_tag and args.upstream_commit != args.patch_base_commit:
        parser.error(f"--upstream-commit and --patch-base-commit pin {args.tag} to two different commits")
    return args


def version(tag):
    return tuple(int(part) for part in TAG_RE.fullmatch(tag).groups())


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def read_regular(root, name, limit):
    """Return the bytes of the regular file root/name, or None when it does not exist.

    Raises Stop when a path component is a symlink or the file is a FIFO, device or other
    non-regular file, or when it is larger than limit bytes. Opening never blocks."""
    shown = os.path.join(os.path.basename(root), name)
    fds = []
    try:
        try:
            fds.append(os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC))
            parts = name.split("/")
            for part in parts[:-1]:
                fds.append(os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fds[-1]))
            fds.append(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fds[-1]))
        except FileNotFoundError:
            return None
        except OSError as err:
            raise Stop("error", f"{shown} is not a regular file reached without symlinks ({err.strerror})")
        info = os.fstat(fds[-1])
        if not stat.S_ISREG(info.st_mode):
            raise Stop("error", f"{shown} is not a regular file")
        if info.st_size > limit:
            raise Stop("error", f"{shown} is larger than {limit} bytes")
        chunks, size = [], 0
        while size <= limit:
            chunk = os.read(fds[-1], min(1 << 20, limit + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        if size > limit:
            raise Stop("error", f"{shown} grew past {limit} bytes while being read")
        return b"".join(chunks)
    finally:
        for fd in reversed(fds):
            os.close(fd)


def tail(path, lines=25):
    try:
        data = read_regular(os.path.dirname(path), os.path.basename(path), READ_LIMITS["log"]) or b""
    except Stop:
        return ""
    return clip("\n".join(data[-8192:].decode("utf-8", "replace").splitlines()[-lines:]), 2000)


def describe(code):
    if code is None:
        return "did not run"
    return {124: "timed out", 137: "was killed (timeout or out of memory)"}.get(code, f"exited {code}")


def read_lane(path):
    def text(name, limit):
        data = read_regular(path, name, limit)
        return None if data is None else data.decode("utf-8", "replace")

    def code(name):
        value = (text(name + ".exit", READ_LIMITS["exit"]) or "").strip()
        return int(value) if re.fullmatch(r"[0-9]{1,3}", value) else None

    return {"path": path, "gofmt": code("gofmt"), "build": code("build"), "go_test": code("go-test"),
            "go_test_log": text("go-test.log", READ_LIMITS["go-test.log"]) or "", "go_test_retry": None,
            "contract": code("contract"), "report": text("contract.json", READ_LIMITS["contract.json"]),
            "unformatted": sorted({line.strip() for line in (text("gofmt.log", READ_LIMITS["log"]) or "").splitlines()
                                   if line.strip()})}


def go_status(line, test):
    match = GO_STATUS_RE.fullmatch(line)
    return bool(match) and test in match.groups()


def go_package_fail(line, package):
    match = GO_PACKAGE_FAIL_RE.fullmatch(line)
    return bool(match) and match.group(1) in (None, package)


def known_flakes_only(log_text, code, lane, sources):
    """Return (flaky test names, None) when a `go test -json` log shows a complete run in which
    every failure is a KNOWN_FLAKES failure that applies to this lane and to the source blobs in
    sources ({path: blob}), else (None, reason)."""
    if code != 1:
        return None, f"go test {describe(code)}"
    flakes = {(f["package"], f["test"]): f for f in KNOWN_FLAKES
              if lane in f["lanes"] and all(sources.get(p) == blob for p, blob in f["sources"].items())}
    tests, packages, outputs = {}, {}, {}
    for number, line in enumerate(log_text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if (not isinstance(event, dict) or event.get("Action") not in GO_ACTIONS or not isinstance(event.get("Package"), str)
                or not isinstance(event.get("Test", ""), str) or not isinstance(event.get("Output", ""), str)):
            return None, f"line {number} of the go test log is not a test event: {clip(repr(line), 200)}"
        key = (event["Package"], event.get("Test"))
        if event["Action"] == "output":
            outputs.setdefault(key, []).append(event["Output"])
        elif key[1] is None:
            packages.setdefault(key[0], []).append(event["Action"])
        else:
            tests.setdefault(key, []).append(event["Action"])

    for (package, test), actions in sorted(tests.items()):
        if actions.count("run") != 1 or actions[0] != "run" or actions[-1] not in GO_RESULTS \
                or sum(a in GO_RESULTS for a in actions) != 1:
            return None, f"{test} in {package} has no single result; go test stopped while it ran or its events are inconsistent"
    for package, actions in sorted(packages.items()):
        if actions[0] != "start" or actions[-1] not in GO_RESULTS or sum(a in GO_RESULTS for a in actions) != 1:
            return None, f"package {package} has no single result"
    for package, test in sorted(set(tests) | set(outputs), key=lambda key: (key[0], key[1] or "")):
        if package not in packages or (test is not None and (package, test) not in tests):
            return None, f"go test reported {test or 'output'} in {package} outside a started test or package"
    failed = {key for key, actions in tests.items() if actions[-1] == "fail"}
    for package, actions in sorted(packages.items()):
        if (actions[-1] == "fail") != any(p == package for p, _ in failed):
            return None, f"package {package} {'failed outside any test' if actions[-1] == 'fail' else 'passed with a failed test'}"
    if not failed:
        return None, "go test failed without a failed test"

    known = {key for key in failed if key in flakes}
    parents = {(p, t) for p, t in failed - known if any(kp == p and kt.startswith(t + "/") for kp, kt in known)}
    unknown = sorted(f"{p} {t}" for p, t in failed - known - parents)
    if unknown:
        more = f" and {len(unknown) - 10} more" if len(unknown) > 10 else ""
        return None, f"failed tests without a known flake for the {lane} lane: {clip(repr(unknown[:10]))}{more}"

    def unexpected(lines, allowed):
        return [line for line in (raw.rstrip("\n") for raw in lines) if line.strip() and not allowed(line)]

    for key in sorted(known):
        flake, lines = flakes[key], outputs.get(key, [])
        extra = unexpected(lines, lambda line: go_status(line, key[1]) or line.strip() == flake["line"]
                           or any(log.fullmatch(line) for log in flake["logs"]))
        if extra or sum(line.strip() == flake["line"] for line in lines) != 1:
            return None, f"{key[1]} failed with output other than its known failure: {clip(repr(extra[:3]))}"
    for key in sorted(parents):
        extra = unexpected(outputs.get(key, []), lambda line: go_status(line, key[1]))
        if extra:
            return None, f"{key[1]} failed with its own output: {clip(repr(extra[:3]))}"
    for package in sorted({p for p, _ in failed}):
        logs = [log for key in known if key[0] == package for log in flakes[key]["logs"]]
        extra = unexpected(outputs.get((package, None), []),
                           lambda line: go_package_fail(line, package) or any(log.fullmatch(line) for log in logs))
        if extra:
            return None, f"package {package} printed output outside its tests: {clip(repr(extra[:3]))}"
    return sorted(t for _, t in known), None


def go_test_problem(lane):
    if lane["go_test"] == 0:
        return None
    flakes, reason = known_flakes_only(lane["go_test_log"], lane["go_test"], lane["name"], lane["flake_sources"])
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
    """Return the contract's checks in order after validating the report against the lane."""
    if lane["contract"] is None:
        raise ValueError("the contract did not run")
    try:
        report = json.loads(lane["report"] or "")
    except ValueError:
        raise ValueError("contract.json is missing or not JSON")
    if not isinstance(report, dict) or set(report) != CONTRACT_REPORT_KEYS:
        keys = sorted(report) if isinstance(report, dict) else type(report).__name__
        raise ValueError(f"contract.json has fields {clip(repr(keys))}, not the report format with check IDs")
    if report["binary"] != TESTED_BINARY:
        raise ValueError(f"contract.json reports on {clip(repr(report['binary']))}, not the lane's binary {TESTED_BINARY}")
    if report["exit_code"] != lane["contract"] or report["exit_code"] not in (0, 1, 2):
        raise ValueError(f"contract.json says exit {clip(repr(report['exit_code']))} but the contract exited {lane['contract']}")
    if (report["harness_error"] is None) != (report["exit_code"] != 2):
        raise ValueError("contract.json reports a harness error only with exit 2")
    for key in ("refused_outbound", "unexpected_upstream"):
        if not isinstance(report[key], list) or not all(isinstance(item, str) for item in report[key]):
            raise ValueError(f"contract.json has no {key} list")
    if report["unexpected_upstream"]:
        raise ValueError(f"the binary sent requests the fake upstream does not serve: {clip(repr(report['unexpected_upstream']))}")
    checks = report["checks"]
    if not isinstance(checks, list) or not checks:
        raise ValueError("contract.json has no checks")
    for check in checks:
        if not (isinstance(check, dict) and set(check) == CONTRACT_CHECK_KEYS
                and isinstance(check["id"], str) and CONTRACT_CHECK_ID_RE.fullmatch(check["id"])
                and isinstance(check["check"], str) and check["check"] and isinstance(check["passed"], bool)
                and isinstance(check["detail"], str) and check["stock_expected"] in ("pass", "fail")
                and (isinstance(check["stock_failure_reason"], str) and check["stock_failure_reason"]
                     if check["stock_expected"] == "fail" else check["stock_failure_reason"] is None)):
            raise ValueError(f"contract.json has a malformed check: {clip(repr(check))}")
    for field in ("id", "check"):
        if len({check[field] for check in checks}) != len(checks):
            raise ValueError(f"contract.json repeats a check {field}")
    expected = {check["id"]: check["stock_expected"] for check in checks}
    core = [check_id for check_id in CORE_CHECK_IDS if expected.get(check_id) != "fail"]
    if core:
        raise ValueError(f"contract.json lacks the soonest-reset ranking checks {core} expected to fail without the patch")
    if report["exit_code"] != 2 and (report["exit_code"] == 0) != all(check["passed"] for check in checks):
        raise ValueError("the contract exit code disagrees with its check results")
    return checks


def summary(checks, stock=False):
    failed = [check for check in checks if not check["passed"]]
    result = {"passed": len(checks) - len(failed), "total": len(checks), "failed": [check["check"] for check in failed],
              "failed_ids": [check["id"] for check in failed]}
    if stock:
        result["unexpected_passes"] = [check["id"] for check in checks if check["passed"] and check["stock_expected"] == "fail"]
    return result


def contract_policy(check):
    return check["id"], check["check"], check["stock_expected"]


def classify_stock(lane):
    problems = lane_problems(lane)
    if problems:
        raise Stop("stock-failed", f"stock lane failed: {'; '.join(problems)}; see {lane['path']}")
    if lane["contract"] not in (0, 1):
        raise Stop("stock-failed", f"stock contract {describe(lane['contract'])}; only exit 0 or 1 is a contract result")
    try:
        checks = contract_checks(lane)
    except ValueError as err:
        raise Stop("stock-failed", f"stock contract {describe(lane['contract'])} without a usable result: {err}")
    if lane["contract"] == 0:
        return "passes", checks
    unexplained = [check["id"] for check in checks if not check["passed"] and check["stock_expected"] != "fail"]
    if unexplained:
        raise Stop("stock-failed", "stock fails checks that the contract expects a release without the patch to pass, "
                   f"so its result does not show missing support: {unexplained}", contract=summary(checks))
    return "needs-patch", checks


def check_patched(lane, stock_lane, stock_checks):
    problems = lane_problems(lane)
    new = sorted(set(lane["unformatted"]) - set(stock_lane["unformatted"]))
    if new:
        problems.append(f"gofmt reports files the stock release does not: {new}")
    if problems:
        raise Stop("patched-failed", f"patched lane failed: {'; '.join(problems)}; see {lane['path']}", unformatted=new)
    try:
        checks = contract_checks(lane)
    except ValueError as err:
        raise Stop("patched-failed", f"patched contract {describe(lane['contract'])} without a usable result: {err}")
    if lane["contract"] != 0:
        raise Stop("patched-failed", f"patched build fails the contract: {summary(checks)['failed_ids']}", contract=summary(checks))
    if [contract_policy(c) for c in checks] != [contract_policy(c) for c in stock_checks]:
        raise Stop("patched-failed", "the contract ran different checks on the stock and patched builds")
    return checks


def check_binary(root, name, commit):
    """Return the bytes of the lane's binary after checking that it is an x86-64 ELF stamped with commit."""
    data = read_regular(root, name, READ_LIMITS["binary"])
    if data is None:
        raise Stop("error", f"{root}/{name} is missing")
    if data[:5] != b"\x7fELF\x02" or data[18:20] != b"\x3e\x00":
        raise Stop("error", f"{root}/{name} is not a 64-bit x86-64 ELF binary")
    if commit.encode() not in data:
        raise Stop("error", f"{root}/{name} does not carry the commit stamp {commit}")
    return data


OCI_INDEX_TYPES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
OCI_MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")
OCI_CONFIG_TYPES = ("application/vnd.oci.image.config.v1+json", "application/vnd.docker.container.image.v1+json")
OCI_LAYER_TYPES = {"application/vnd.oci.image.layer.v1.tar": False, "application/vnd.docker.image.rootfs.diff.tar": False,
                   "application/vnd.oci.image.layer.v1.tar+gzip": True, "application/vnd.docker.image.rootfs.diff.tar.gzip": True}
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
IMAGE_DIR = "CLIProxyAPI"


def apply_layer(state, layer):
    """Apply one image layer, a tar stream, to state ({path: (kind, sha256, mode)}) for the paths
    under IMAGE_DIR, with OCI whiteouts: the layer's deletions apply to the layers below it."""
    removed, entries = [], []
    for member in layer:
        name = os.path.normpath(member.name).lstrip("/")
        if name == ".." or name.startswith("../"):
            raise ValueError(f"layer entry {clip(repr(member.name))} leaves the image root")
        parent, base = os.path.split(name)
        if base == ".wh..wh..opq":
            removed.append(parent + "/" if parent and parent != "." else "")
        elif base.startswith(".wh."):
            removed.append(os.path.join(parent, base[4:]))
        elif name == IMAGE_DIR or name.startswith(IMAGE_DIR + "/"):
            kind = "dir" if member.isdir() else "file" if member.isfile() else "other"
            digest = hashlib.sha256(layer.extractfile(member).read()).hexdigest() if kind == "file" else None
            entries.append((name, (kind, digest, member.mode)))
    # A removed path that ends in "/" or is empty marks an opaque folder, which keeps itself but not its contents.
    for gone in removed:
        prefix = gone if gone == "" or gone.endswith("/") else gone + "/"
        for path in [p for p in state if p == gone or p.startswith(prefix)]:
            del state[path]
    for name, entry in entries:
        if entry[0] != "dir":
            for path in [p for p in state if p.startswith(name + "/")]:
                del state[path]
        state[name] = entry


def verify_archive(path, image_id, local_tag, expected):
    """Check that the `docker save` archive at path holds one linux/amd64 image tagged local_tag,
    whose ID is image_id, whose index, manifest, config and ordered layers agree with each other
    and with their digests, and whose final filesystem holds the expected files
    ({path: (sha256, executable)}). Return what was checked, for the receipt."""
    def fail(reason):
        raise Stop("error", f"image archive {os.path.basename(path)} {reason}")

    with tarfile.open(path, mode="r:") as archive:
        members = {}
        for member in archive.getmembers():
            name = os.path.normpath(member.name)
            if name.startswith(("/", "..")) or name in members:
                fail(f"has an unsafe or repeated entry {clip(repr(member.name))}")
            if member.isfile():
                members[name] = member
            elif not member.isdir():
                fail(f"has {clip(repr(member.name))}, which is neither a file nor a folder")

        def read(name, limit=4 << 20):
            member = members.get(name)
            if member is None or member.size > limit:
                fail(f"lacks {name} or it is too large")
            return archive.extractfile(member).read()

        def parse(name, data):
            try:
                return json.loads(data)
            except ValueError:
                fail(f"has {name} that is not JSON")

        def blob(descriptor, types):
            if not isinstance(descriptor, dict) or descriptor.get("mediaType") not in types \
                    or not DIGEST_RE.fullmatch(str(descriptor.get("digest"))) or not isinstance(descriptor.get("size"), int):
                fail(f"has an unsupported descriptor {clip(repr(descriptor))}")
            name = "blobs/sha256/" + descriptor["digest"][7:]
            member = members.get(name)
            if member is None or member.size != descriptor["size"]:
                fail(f"lacks {name} or its size differs from its descriptor")
            digest = hashlib.sha256()
            with archive.extractfile(member) as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(chunk)
            if "sha256:" + digest.hexdigest() != descriptor["digest"]:
                fail(f"has {name} whose content does not match its digest")
            return member

        if parse("oci-layout", read("oci-layout")) != {"imageLayoutVersion": "1.0.0"}:
            fail("is not an OCI image layout version 1.0.0")
        index = parse("index.json", read("index.json"))
        if not isinstance(index, dict) or index.get("schemaVersion") != 2 or not isinstance(index.get("manifests"), list) \
                or len(index["manifests"]) != 1:
            fail("must list exactly one image in index.json")
        top = index["manifests"][0]
        annotations = (top.get("annotations") if isinstance(top, dict) else None) or {}
        if annotations.get("io.containerd.image.name", f"docker.io/library/{local_tag}") != f"docker.io/library/{local_tag}" \
                or annotations.get("org.opencontainers.image.ref.name", local_tag.rsplit(":", 1)[1]) != local_tag.rsplit(":", 1)[1]:
            fail(f"names another image than {local_tag} in index.json")
        manifest_descriptor, index_digest = top, None
        if isinstance(top, dict) and top.get("mediaType") in OCI_INDEX_TYPES:
            index_digest = top["digest"] if DIGEST_RE.fullmatch(str(top.get("digest"))) else None
            nested = parse("the image index", archive.extractfile(blob(top, OCI_INDEX_TYPES)).read())
            entries = nested.get("manifests") if isinstance(nested, dict) else None
            if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict) \
                    or (entries[0].get("platform") or {}).get("os") != "linux" \
                    or (entries[0].get("platform") or {}).get("architecture") != "amd64":
                fail("holds an image index that is not exactly one linux/amd64 image")
            manifest_descriptor = entries[0]
        manifest = parse("the image manifest", archive.extractfile(blob(manifest_descriptor, OCI_MANIFEST_TYPES)).read())
        if not isinstance(manifest, dict) or not isinstance(manifest.get("layers"), list) or not manifest["layers"]:
            fail("has an image manifest without layers")
        config_descriptor = manifest.get("config")
        config = parse("the image config", archive.extractfile(blob(config_descriptor, OCI_CONFIG_TYPES)).read())
        config_digest = config_descriptor["digest"]
        if image_id not in (config_digest, top.get("digest")):
            fail(f"does not hold image {image_id}")
        layers = manifest["layers"]
        legacy = parse("manifest.json", read("manifest.json"))
        if not isinstance(legacy, list) or len(legacy) != 1 or not isinstance(legacy[0], dict) \
                or legacy[0].get("RepoTags") != [local_tag] or legacy[0].get("Config") != "blobs/sha256/" + config_digest[7:] \
                or legacy[0].get("Layers") != ["blobs/sha256/" + str(layer.get("digest"))[7:] for layer in layers
                                               if isinstance(layer, dict)]:
            fail("has a manifest.json that does not name the same tag, config and layers as index.json")
        if not isinstance(config, dict) or (config.get("os"), config.get("architecture")) != ("linux", "amd64"):
            fail(f"holds a {clip(repr(config.get('os') if isinstance(config, dict) else None))} image, not linux/amd64")
        run = config.get("config") or {}
        if run.get("Cmd") != ["./CLIProxyAPI"] or run.get("Entrypoint") not in (None, []) or run.get("WorkingDir") != "/CLIProxyAPI":
            fail("does not start ./CLIProxyAPI in /CLIProxyAPI")
        diff_ids = (config.get("rootfs") or {}).get("diff_ids")
        if (config.get("rootfs") or {}).get("type") != "layers" or not isinstance(diff_ids, list) or len(diff_ids) != len(layers):
            fail("has a config whose layers differ from its manifest")

        state, checked = {}, []
        for descriptor, diff_id in zip(layers, diff_ids):
            member = blob(descriptor, OCI_LAYER_TYPES)
            compressed = OCI_LAYER_TYPES[descriptor["mediaType"]]
            digest = hashlib.sha256()
            with archive.extractfile(member) as raw:
                stream = gzip.GzipFile(fileobj=raw) if compressed else raw
                for chunk in iter(lambda: stream.read(1 << 20), b""):
                    digest.update(chunk)
            if "sha256:" + digest.hexdigest() != diff_id:
                fail(f"has layer {descriptor['digest']} whose content differs from the config's {clip(repr(diff_id))}")
            with archive.extractfile(member) as raw:
                stream = gzip.GzipFile(fileobj=raw) if compressed else raw
                try:
                    with tarfile.open(fileobj=stream, mode="r|") as layer:
                        apply_layer(state, layer)
                except (tarfile.TarError, ValueError) as err:
                    fail(f"has layer {descriptor['digest']} that cannot be read: {clip(str(err))}")
            checked.append({"digest": descriptor["digest"], "diff_id": diff_id, "media_type": descriptor["mediaType"],
                            "size": descriptor["size"]})

    files = {}
    if state.get(IMAGE_DIR, ("missing",))[0] != "dir":
        fail(f"does not hold /{IMAGE_DIR} as a folder")
    for name, (sha, executable) in expected.items():
        kind, digest, mode = state.get(name, ("missing", None, 0))
        if kind != "file" or digest != sha or executable != bool(mode & 0o111):
            fail(f"does not hold the tested /{name}: found a {kind} with sha256 {digest} and mode {mode:o}")
        files[name] = {"sha256": digest, "mode": f"{mode:04o}"}
    return {"config_digest": config_digest, "manifest_digest": manifest_descriptor["digest"], "index_digest": index_digest,
            "layers": checked, "files": files}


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

    def must(self, proc, log, what, status="error", raw=False):
        if proc.returncode != 0:
            raise Stop(status, f"{what} {describe(proc.returncode)}: {tail(os.path.join(self.logs, log), 8)}")
        if raw:
            return proc.stdout
        return proc.stdout.decode("utf-8", "replace").strip() if proc.stdout is not None else ""

    def git(self, *args, timeout=TIMEOUTS["git"], extra_env=None, check=True):
        config = ["core.hooksPath=/dev/null", "credential.helper=", "protocol.allow=never", "core.autocrlf=false",
                  "core.attributesFile=/dev/null", "core.fsmonitor=false", "rerere.enabled=false", "gc.auto=0",
                  "maintenance.auto=false",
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
        # parse_args refuses one tag with two pins, so this keeps every pin.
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
        contained = self.git("merge-base", "--is-ancestor", commits[0], a.upstream_commit, check=False).returncode
        if contained not in (0, 1):
            raise Stop("error", f"git merge-base {describe(contained)}: {tail(os.path.join(self.logs, 'git.log'), 4)}")
        if contained == 0:
            raise Stop("refused", f"the patch series starts with {commits[0]}, which official {a.tag} already "
                       f"contains, so the series does not start at {a.patch_base_tag}")
        self.commits = [{"commit": c, "subject": self.git("log", "-1", "--format=%s", c)} for c in commits]
        for commit, label in [(a.patch_base_commit, f"official {a.patch_base_tag}"), (a.upstream_commit, f"official {a.tag}")] \
                + [(c, f"patch commit {c}") for c in commits]:
            self.refuse_attributes(commit, label)

        self.contract = os.path.join(self.scratch, "contract.py")
        with open(self.contract, "wb") as handle:
            handle.write(self.regular_blob(a.patch_tip, CONTRACT_PATH, ("100644", "100755")))
        dockerfile = hashlib.sha256(self.regular_blob(a.upstream_commit, "Dockerfile")).hexdigest()
        if dockerfile != UPSTREAM_DOCKERFILE_SHA256:
            raise Stop("refused", f"the upstream Dockerfile at {a.tag} changed (sha256 {dockerfile}); review "
                       "fork/weekly/runtime.Dockerfile against it and update UPSTREAM_DOCKERFILE_SHA256")

        self.stage = "stock"
        self.go_image = self.resolve(GO_IMAGE)
        self.runtime_image = self.resolve(RUNTIME_IMAGE)
        stock = self.lane("stock", a.upstream_commit)
        verdict, stock_checks = classify_stock(stock)
        if verdict == "passes":
            return "stock-passes", (f"stock {a.tag} passes all {len(stock_checks)} contract checks; "
                                    "the patch is no longer needed and no patched image was built"), {"contract": summary(stock_checks)}

        self.stage = "replay"
        candidate, replayed = self.replay()
        self.refuse_attributes(candidate, f"the replayed candidate {candidate}")
        config_example = self.regular_blob(candidate, "config.example.yaml")
        self.stage = "patched"
        patched = self.lane("patched", candidate)
        patched_checks = check_patched(patched, stock, stock_checks)
        binary = check_binary(patched["path"], "CLIProxyAPI", candidate)

        self.stage = "package"
        receipt = self.package(candidate, replayed, binary, config_example, stock_checks, patched_checks)
        return "candidate", f"candidate {candidate} for {a.tag} is image {receipt['image']['id']}", {"receipt": "receipt.json"}

    def regular_blob(self, commit, path, modes=("100644",)):
        """Return the content of path at commit, which must be a regular file with one of modes,
        so that a symlink in the tree never stands in for the file."""
        entry = self.git("ls-tree", "-z", commit, "--", path).rstrip("\0")
        meta, _, name = entry.partition("\t")
        fields = meta.split(" ")
        if name != path or len(fields) != 3:
            raise Stop("refused", f"{path} is missing at {commit}")
        mode, kind, blob = fields
        if kind != "blob" or mode not in modes:
            what = "a symlink" if mode == "120000" else f"mode {mode} {kind}"
            raise Stop("refused", f"{path} at {commit} is {what}, not a regular file")
        proc = self.git("cat-file", "blob", blob, check=False)
        return self.must(proc, "git.log", f"reading {path} at {commit}", raw=True)

    def blob_id(self, commit, path):
        proc = self.git("rev-parse", "--verify", "--quiet", f"{commit}:{path}", check=False)
        return proc.stdout.decode().strip() if proc.returncode == 0 else None

    def refuse_attributes(self, commit, label):
        # Git applies .gitattributes during git archive (export-ignore, export-subst, eol)
        # and cherry-pick (merge drivers), which would make the built tree differ from the
        # recorded one or turn a conflict into a success.
        names = self.git("ls-tree", "-r", "-z", "--name-only", commit).split("\0")
        found = sorted(n for n in names if n.rsplit("/", 1)[-1] == ".gitattributes")
        if found:
            raise Stop("refused", f"{label} contains {', '.join(found)}; the builder does not support .gitattributes")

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
        self.must(self.run(["tar", "-x", "-f", archive, "-C", os.path.join(context, "src")], "git.log", TIMEOUTS["git"],
                           env={"PATH": SAFE_PATH, "LC_ALL": "C"}), "git.log", "unpacking the source")
        os.remove(archive)
        for tool, source in (("lane.sh", os.path.join(HERE, "lane.sh")), ("contract.py", self.contract)):
            shutil.copyfile(source, os.path.join(context, tool))
            # COPY keeps this mode, and the lane's unprivileged users must read the root-owned copies.
            os.chmod(os.path.join(context, tool), 0o644)
        dest = os.path.join(self.out, name)
        self.lane_build(context, "result", dest, commit, f"{name}-lane.log")
        lane = read_lane(dest)
        lane["name"] = name
        lane["flake_sources"] = {path: self.blob_id(commit, path) for f in KNOWN_FLAKES for path in f["sources"]}
        flakes = known_flakes_only(lane["go_test_log"], lane["go_test"], name, lane["flake_sources"])[0] \
            if lane["go_test"] else None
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

    def package(self, candidate, replayed, binary, config_example, stock_checks, patched_checks):
        a = self.args
        print("== package the tested binary", flush=True)
        context = os.path.join(self.scratch, "runtime")
        os.makedirs(context)
        files = {"CLIProxyAPI/CLIProxyAPI": (binary, 0o755), "CLIProxyAPI/config.example.yaml": (config_example, 0o644)}
        expected = {}
        for name, (data, mode) in files.items():
            target = os.path.join(context, os.path.basename(name))
            with open(target, "xb") as handle:
                handle.write(data)
            os.chmod(target, mode)
            expected[name] = (hashlib.sha256(data).hexdigest(), bool(mode & 0o111))
            if sha256_file(target) != expected[name][0]:
                raise Stop("error", f"writing {target} changed its contents")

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
        try:
            return self.verify_and_record(candidate, replayed, local_tag, expected, stock_checks, patched_checks)
        except BaseException:
            # Leave no candidate-tagged image behind that the archive and receipt do not vouch for.
            try:
                self.docker("image", "rm", local_tag)
            except Stop:
                pass
            raise

    def verify_and_record(self, candidate, replayed, local_tag, expected, stock_checks, patched_checks):
        a = self.args
        inspect = self.must(self.docker("image", "inspect", local_tag, capture=True), "docker.log", "docker image inspect")
        try:
            info = json.loads(inspect)[0]
        except (ValueError, IndexError, KeyError):
            raise Stop("error", f"docker image inspect returned no image for {local_tag}")
        image_id = info.get("Id", "")
        if not DIGEST_RE.fullmatch(image_id):
            raise Stop("error", f"docker image inspect returned no image ID for {local_tag}")
        if (info.get("Os"), info.get("Architecture")) != ("linux", "amd64"):
            raise Stop("error", f"{local_tag} is {clip(str(info.get('Os')))}/{clip(str(info.get('Architecture')))}, not linux/amd64")

        saved = os.path.join(self.scratch, "image.tar")
        self.must(self.docker("save", "-o", saved, local_tag, timeout=TIMEOUTS["save"]), "docker.log", "docker save")
        image = verify_archive(saved, image_id, local_tag, expected)
        name = f"cliproxyapi-{a.tag}-soonest-reset-{candidate[:12]}.tar.gz"
        # The archive and receipt get their final names only once everything is checked, so
        # a failed run leaves nothing that looks deployable.
        partial = os.path.join(self.scratch, name)
        with open(saved, "rb") as source, open(partial, "xb") as raw, \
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
                         "stock": summary(stock_checks, stock=True), "patched": summary(patched_checks)},
            "build": {"platform": PLATFORM, "go_image": self.go_image, "runtime_image": self.runtime_image,
                      "builder_files": {f: sha256_file(os.path.join(HERE, f)) for f in BUILDER_FILES}},
            "binary": {"sha256": expected["CLIProxyAPI/CLIProxyAPI"][0], "version": a.tag, "commit": candidate,
                       "build_date": self.build_date(candidate)},
            "config_example_sha256": expected["CLIProxyAPI/config.example.yaml"][0],
            "image": {"id": image_id, "config_digest": image["config_digest"], "local_tag": local_tag,
                      "os": "linux", "architecture": "amd64", "manifest_digest": image["manifest_digest"],
                      "index_digest": image["index_digest"], "layers": image["layers"], "files": image["files"]},
            "archive": {"file": name, "sha256": sha256_file(partial), "size": os.path.getsize(partial)},
            "created": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        receipt_partial = os.path.join(self.scratch, "receipt.json")
        with open(receipt_partial, "x") as handle:
            json.dump(receipt, handle, indent=2)
        for source, target in ((partial, os.path.join(self.out, name)), (receipt_partial, os.path.join(self.out, "receipt.json"))):
            if os.path.lexists(target):
                raise Stop("error", f"{target} already exists")
            os.rename(source, target)
        return receipt


class Interrupted(Exception):
    pass


def interrupt(signum, frame):
    raise Interrupted(f"interrupted by {signal.Signals(signum).name}")


def main(argv=None):
    try:
        args = parse_args(argv)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else 2
    builder = Builder(args)
    details = {}
    previous = {signum: signal.signal(signum, interrupt) for signum in (signal.SIGTERM, signal.SIGHUP)}
    try:
        os.makedirs(builder.logs)
        status, reason, details = builder.build()
    except Stop as stop:
        status, reason, details = stop.status, stop.reason, stop.details
    except (Exception, KeyboardInterrupt) as err:
        status, reason = "error", f"unexpected {type(err).__name__}: {clip(str(err))}; see traceback.txt"
        with open(os.path.join(args.output, "traceback.txt"), "w") as handle:
            traceback.print_exc(file=handle)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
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
