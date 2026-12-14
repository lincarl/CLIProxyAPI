#!/usr/bin/env python3
"""Run the weekly candidate builder in one private clone of a pinned Boat snapshot."""

import argparse
import contextlib
import datetime
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid

HERE = Path(__file__).resolve().parent
ORIGINAL = {
    "build_candidate.py": "6307ee09b898422f4cf3e48d9ca019df85118c421cfbbd317b3ea53b4224f205",
    "lane.sh": "2e48dd09d765bd1e1f1e4d2f0eabb39a7fb8cb1e70c5207e539a28ac15a4383f",
    "lane.Dockerfile": "a242e729ab184679cc2b7afe9be40fe6f0d49e50993f92e1e642ce78c1e831bd",
    "runtime.Dockerfile": "f47af87e2e7620af6a1b910d1e484d71ed03f896b91158295f77b65a1708c3a0",
    "netcheck.py": "e40f2efad879a46e0453b94fb13768c12724b4c94f9667b430e92e3b326d9d97",
}
UPDATES = {
    "build_candidate.py": "e578ff7f91f64125357946fedeb9a05a316650a8735d6c6fac67a21b7e82b870",
    "lane.sh": "b87b9b37e7897bcbaafa978dda02a21f8114fa8f4b110330b3d61f058a4ea0b9",
}
CURRENT = {**ORIGINAL, **UPDATES}


def reviewed_bytes(name):
    fd = os.open(HERE / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 1 << 20:
            data = source.read()
            if hashlib.sha256(data).hexdigest() == CURRENT[name]:
                return data
    raise ValueError(f"unreviewed local builder file {name}")


try:
    reviewed_bytes("build_candidate.py")
except (OSError, ValueError):
    sys.exit("expected the reviewed local builder beside the adapter")
sys.path.insert(0, str(HERE))
import build_candidate as builder

TEMPLATE = "cliproxyapi-builder-base"
TOOLS = "/home/user/cliproxyapi-builder"
REMOTE = "/home/user/cliproxyapi-build-check"
SANDBOX_ID = re.compile(r"bx_[23456789abcdefghjkmnpqrstuvwxyz]{8}")
PIN_TYPES = {"tag": builder.stable_tag, "upstream_commit": builder.full_sha,
             "patch_base_tag": builder.stable_tag, "patch_base_commit": builder.full_sha,
             "patch_ref": builder.patch_ref, "patch_tip": builder.full_sha}
JSON_LIMIT = 16 << 20
ARCHIVE_LIMIT = 2 << 30
FREE_RESERVE = 256 << 20


class Failure(Exception):
    pass


class TransportFailure(Failure):
    pass


class Interrupted(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise Failure(reason)


def note(message):
    with contextlib.suppress(OSError):
        os.write(2, (message + "\n").encode("utf-8", "replace"))


def launcher_pin(value):
    if not re.fullmatch(r"[a-f0-9]{64}", value):
        raise argparse.ArgumentTypeError("expected a lowercase SHA-256 digest")
    return value


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for key, validator in PIN_TYPES.items():
        parser.add_argument("--" + key.replace("_", "-"), required=True, type=validator)
    parser.add_argument("--output", required=True, type=builder.private_empty_dir)
    parser.add_argument("--snapshot-id", required=True, type=uuid.UUID)
    parser.add_argument("--launcher-sha256", required=True, type=launcher_pin)
    args = parser.parse_args(argv)
    if args.tag == args.patch_base_tag and args.upstream_commit != args.patch_base_commit:
        parser.error("the same tag cannot pin two different commits")
    return args


def remaining(deadline):
    seconds = deadline - time.monotonic()
    require(seconds > 0, "Boat operation timed out")
    return seconds


def timeout(signum, frame):
    raise TransportFailure("Boat operation timed out")


def interrupt(signum, frame):
    raise Interrupted("Boat build interrupted")


def checksums(hashes):
    return "".join(f"{digest}  {name}\n" for name, digest in hashes.items())


def file_check(name, mode):
    return (f'test -f {name} && test ! -L {name} && test -O {name} && '
            f'test "$(/usr/bin/stat -c %a:%h {name})" = {mode}:1')


def verify_manifest(expected):
    return (f"printf %s {shlex.quote(expected)} | /usr/bin/cmp - SHA256SUMS && "
            "/usr/bin/sha256sum --check SHA256SUMS")


class Boat:
    def __init__(self):
        self.deadline = time.monotonic() + 3300
        self.env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "LC_ALL": "C",
                    "BOAT_ORG": "personal", "BOAT_API_URL": "https://boat.dev"}
        self.run_id = uuid.uuid4().hex
        self.name = "cliproxyapi-weekly-" + self.run_id
        self.box = None
        self.ready = False

    def call(self, *args, seconds=45, events=None, file_limit=None):
        limit = min(remaining(self.deadline), seconds)
        set_limit = (functools.partial(resource.setrlimit, resource.RLIMIT_FSIZE, (file_limit, file_limit))
                     if file_limit is not None else None)
        with subprocess.Popen(["boat", "--no-update", "--json", *args], env=self.env, cwd=self.env["HOME"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              preexec_fn=set_limit) as proc:
            try:
                signal.setitimer(signal.ITIMER_REAL, limit)
                if events:
                    space = JSON_LIMIT
                    while line := proc.stdout.readline(space + 1):
                        space -= len(line)
                        require(space >= 0, "oversized Boat creation response")
                        events(json.loads(line))
                else:
                    raw = proc.stdout.read(JSON_LIMIT + 1)
                    require(len(raw) <= JSON_LIMIT, "oversized Boat response")
                code = proc.wait()
                status_read = args[0] == "exec" and "--status" in args
                if code and status_read and not raw.strip():
                    raise TransportFailure("Boat exec failed")
                if code and not status_read:
                    raise Failure(f"Boat {args[0]} failed")
                if not events and args[0] != "delete":
                    response = json.loads(raw)
                    require(isinstance(response, dict), f"invalid Boat {args[0]} response")
                    if code or response.get("ok") is False:
                        if status_read and (response.get("retryable") is True
                                            or response.get("status") in (408, 429, 500, 502, 503, 504)):
                            raise TransportFailure("Boat exec failed")
                        raise Failure(f"Boat {args[0]} failed")
                    return response
            finally:
                proc.kill()
                proc.wait()
                signal.setitimer(signal.ITIMER_REAL, max(0.001, self.deadline - time.monotonic()))

    def check_snapshot(self, snapshot):
        rows = self.call("snapshots")["named"]
        require([r["snapshotId"] for r in rows if r.get("name") == TEMPLATE] == [str(snapshot)],
                "named Boat snapshot differs from the approved snapshot")

    def creation_event(self, event):
        kind = event.get("event")
        if kind in ("created", "ready"):
            box = event.get("id")
            require(isinstance(box, str) and SANDBOX_ID.fullmatch(box), "invalid Boat creation ID")
            if self.box is None and kind == "created":
                self.box = box
                print(f"Boat created {self.name} ({box})", flush=True)
            require(box == self.box, "Boat creation events disagree on the clone ID")
            self.ready = kind == "ready"

    def run_sandboxes(self):
        rows = self.call("list", "--all", "--label", "run=" + self.run_id, seconds=15)["sandboxes"]
        require(isinstance(rows, list) and all(isinstance(r, dict) and isinstance(r.get("id"), str)
                and SANDBOX_ID.fullmatch(r["id"]) for r in rows), "invalid Boat sandbox list")
        return rows

    @contextlib.contextmanager
    def clone(self, snapshot):
        self.check_snapshot(snapshot)
        print(f"Creating Boat clone {self.name}", flush=True)
        try:
            self.call("new", "--from", TEMPLATE, "--no-env", "--no-snapshots", "--visibility", "private",
                      "--type", "default", "--ttl", "3600", "--label", "project=cliproxyapi",
                      "--label", "run=" + self.run_id, "--name", self.name, events=self.creation_event, seconds=180)
            require(self.ready, "Boat did not confirm the clone was ready")
            self.check_snapshot(snapshot)
            info = self.call("info", self.box)["sandbox"]
            require(info["id"] == self.box and info["name"] == self.name and info["labels"]["run"] == self.run_id
                    and info["access"] == "owner" and info["team"] is None
                    and info["snapshots"] is False and info["holdsCreatorLogins"] is False,
                    "expected a private disposable Boat clone for this run")
            yield
        finally:
            self.deadline = time.monotonic() + 45
            signal.alarm(45)
            original_failure = sys.exc_info()[0] is not None
            try:
                if self.box is None:
                    rows = self.run_sandboxes()
                    matches = [r for r in rows if r.get("name") == self.name
                               and r.get("labels", {}).get("run") == self.run_id
                               and r["labels"].get("project") == "cliproxyapi"]
                    require(len(matches) == 1, "cannot uniquely identify Boat clone")
                    box = matches[0]["id"]
                    require(isinstance(box, str) and SANDBOX_ID.fullmatch(box), "invalid Boat clone ID")
                    self.box = box
                # Boat can accept deletion before the CLI loses its response.
                with contextlib.suppress(Failure):
                    self.call("delete", self.box, "--yes", seconds=20)
                require(all(row["id"] != self.box for row in self.run_sandboxes()), "Boat clone still listed")
            except Exception:
                note(f"Boat cleanup unconfirmed for {self.name} ({self.box or 'ID unknown'}), TTL 3600s")
                if not original_failure:
                    raise Failure("Boat cleanup unconfirmed") from None

    def tools_command(self, *steps):
        result = self.call("exec", self.box, "--timeout", "30", "--", " && ".join(steps))
        require(type(result.get("exitCode")) is int and result["exitCode"] == 0
                and not result.get("stdoutTruncated"), "remote tool verification failed")
        return result["stdout"]

    def stage_tools(self, launcher):
        launcher_line = f"{launcher}  run-weekly-builder\n"
        original, current = checksums(ORIGINAL) + launcher_line, checksums(CURRENT) + launcher_line
        stage = ".weekly-stage"
        clean = f"test ! -e {stage} && test ! -L {stage}"
        modes = {**dict.fromkeys(CURRENT, "600"), "run-weekly-builder": "500", "SHA256SUMS": "644"}
        inspect = " && ".join([
            f"cd {TOOLS}", f'test "$(pwd -P)" = {TOOLS}',
            'test -O . && test "$(/usr/bin/stat -c %a .)" = 700',
            *(file_check(name, mode) for name, mode in modes.items()),
        ])
        actual = self.tools_command(inspect, clean, shlex.join(["/usr/bin/sha256sum", "--", *modes]))
        require(actual.startswith((checksums(ORIGINAL), checksums(CURRENT))),
                "remote builder files differ from the trusted copies")
        require(actual.startswith((original, current)), "remote launcher SHA-256 differs from the controller pin")
        expected = current if actual.startswith(current) else original
        require(actual == expected + hashlib.sha256(expected.encode()).hexdigest() + "  SHA256SUMS\n",
                "remote SHA256SUMS differs from the approved manifest")
        if expected == current:
            self.tools_command(inspect, clean, verify_manifest(current))
            return

        self.tools_command(inspect, verify_manifest(original), f"/usr/bin/mkdir -m 700 {stage}")
        with tempfile.TemporaryDirectory(prefix=".weekly-upload-") as directory:
            for name in UPDATES:
                path = Path(directory) / name
                size = path.write_bytes(reviewed_bytes(name))
                result = self.call("files", "put", self.box, str(path), f"{TOOLS}/{stage}/{name}")
                require(type(result.get("bytes")) is int and result["bytes"] == size, f"incomplete Boat upload of {name}")

        self.tools_command(
            inspect, f"test -d {stage} && test ! -L {stage} && test -O {stage}",
            f'test "$(/usr/bin/stat -c %a {stage})" = 700',
            f'test "$(/usr/bin/stat -c %d {stage})" = "$(/usr/bin/stat -c %d .)"',
            f'entries=$(/usr/bin/find {stage} -mindepth 1 -maxdepth 1 -printf x)', 'test "$entries" = xx',
            *(file_check(f"{stage}/{name}", "644") for name in UPDATES),
            *(f'test "$(/usr/bin/sha256sum {stage}/{name})" = "{digest}  {stage}/{name}"'
              for name, digest in UPDATES.items()),
            "set -C", "umask 077", f"printf %s {shlex.quote(current)} > {stage}/SHA256SUMS",
            *(f"/usr/bin/chmod 600 {stage}/{name}" for name in UPDATES),
            f"/usr/bin/chmod 644 {stage}/SHA256SUMS",
            file_check(f"{stage}/SHA256SUMS", "644"),
            f"printf %s {shlex.quote(current)} | /usr/bin/cmp - {stage}/SHA256SUMS",
            inspect, verify_manifest(original),
            *(f"/usr/bin/mv -T {stage}/{name} {name}" for name in (*UPDATES, "SHA256SUMS")),
            f"/usr/bin/rmdir {stage}", inspect, clean, verify_manifest(current),
        )
        print("Verified weekly builder and lane staged on disposable Boat clone", flush=True)

    def build(self, pins, launcher_sha256):
        self.stage_tools(launcher_sha256)
        args = [s for k, v in pins.items() for s in ("--" + k.replace("_", "-"), v)]
        launch = shlex.join(["timeout", "--kill-after=15", "2700", f"{TOOLS}/run-weekly-builder",
                             *args, "--output", REMOTE])
        command = f"umask 077 && mkdir -p -m 700 {REMOTE} && exec {launch}"
        start = self.call("exec", self.box, "--detach", "--", command)
        pid = start["pid"]
        process = start.get("processId", pid)
        require(type(pid) is int and pid > 0 and type(process) is int and process > 0, "invalid Boat process ID")
        end = min(self.deadline, time.monotonic() + 2760)
        retried = False
        while True:
            try:
                status = self.call("exec", self.box, "--status", str(process), seconds=min(45, remaining(end)))
            except TransportFailure:
                if retried:
                    raise
                retried = True
                time.sleep(min(1, remaining(end)))
                continue
            require(type(status.get("pid")) is int and status["pid"] == pid
                    and status.get("processId", process) == process,
                    "Boat returned status for a different process")
            if status["running"] is False:
                require(status["status"] == "exited" and status.get("finishedAt") and type(status["exitCode"]) is int,
                        "Boat did not confirm the process exit")
                return status
            require(status["running"] is True and status["status"] == "running", "Boat lost the builder process")
            time.sleep(min(10, remaining(end)))

    def get(self, name, dest, limit, *, digest=None, size=None, seconds=300):
        dest.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        available = shutil.disk_usage(dest.parent).free - FREE_RESERVE
        limit = min(limit, available)
        require(limit > 0 and (size is None or 0 < size <= limit), f"insufficient space or size limit for {name}")
        if size is not None:
            limit = size
        with tempfile.TemporaryDirectory(prefix=".boat-get-", dir=dest.parent) as folder:
            part = Path(folder) / "download"
            # RLIMIT_FSIZE also applies to the CLI's own local state files.
            file_limit = min(available, max(limit, 1 << 20))
            soft_limit, _ = resource.getrlimit(resource.RLIMIT_FSIZE)
            if soft_limit != resource.RLIM_INFINITY:
                file_limit = min(file_limit, soft_limit)
            try:
                response = self.call("files", "get", self.box, f"{REMOTE}/{name}", str(part),
                                     file_limit=file_limit, seconds=seconds)
            except Failure as err:
                raise Failure(f"Boat download failed for {name}: {err}") from None
            info = part.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and type(response.get("bytes")) is int
                    and info.st_size == response["bytes"] <= limit and (size is None or info.st_size == size),
                    f"incomplete Boat download of {name}")
            if digest is not None:
                require(builder.sha256_file(part) == digest, f"downloaded {name} differs from the receipt")
            part.chmod(0o600)
            part.replace(dest)


def sha256(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value), "invalid SHA-256 in receipt")
    return value


def collect_go_tests(boat, out, lane, evidence):
    require(type(evidence["exit"]) is int and evidence["exit"] == 0
            and evidence["repeat"] is None and evidence["known_flakes"] == [],
            f"receipt requires a passing first {lane} Go test run without repeats")
    probes = evidence["network"]
    require(isinstance(probes, list) and len(probes) == 1
            and probes[0]["isolated"] is True and probes[0]["network"] == builder.TEST_NETWORK,
            f"receipt lacks an isolated {lane} Go test probe")
    name = f"{lane}/go-test.exit"
    boat.get(name, out / name, builder.READ_LIMITS["exit"])
    require((out / name).read_bytes().strip() == b"0", f"{name} disagrees with receipt")
    name = f"{lane}/go-test.log"
    boat.get(name, out / name, builder.READ_LIMITS["go-test.log"], digest=sha256(evidence["log_sha256"]))
    problem = builder.go_log_problem(lane, (out / name).read_bytes())
    require(not problem, f"{lane}: {problem}")


def candidate(boat, out, pins, hashes):
    path = out / "boat-receipt.json"
    boat.get("receipt.json", path, JSON_LIMIT)
    receipt = json.loads(path.read_bytes())
    upstream, patch = receipt["upstream"], receipt["patch"]
    require(receipt["tag"] == upstream["tag"] == pins["tag"] and upstream["commit"] == pins["upstream_commit"]
            and upstream["repository"] == builder.OFFICIAL_URL and patch["repository"] == builder.FORK_URL
            and patch["ref"] == pins["patch_ref"] and patch["tip"] == pins["patch_tip"]
            and patch["base_tag"] == pins["patch_base_tag"] and patch["base_commit"] == pins["patch_base_commit"],
            "receipt upstream or patch pins disagree with the requested build")
    require(receipt["build"]["builder_files"] == hashes, "receipt identifies a different builder")
    commit = receipt["candidate"]["commit"]
    require(isinstance(commit, str) and builder.SHA_RE.fullmatch(commit), "invalid candidate commit")
    archive = f"cliproxyapi-{pins['tag']}-soonest-reset-{commit[:12]}.tar.gz"
    record = receipt["archive"]
    require(record["file"] == archive and type(record["size"]) is int and 0 < record["size"] <= ARCHIVE_LIMIT,
            "unexpected candidate archive name or size")
    require(receipt["candidate"]["bundle"] == "candidate.bundle", "unexpected candidate bundle name")
    boat.get("candidate.bundle", out / "candidate.bundle", 128 << 20, digest=sha256(receipt["candidate"]["bundle_sha256"]))
    for lane in ("stock", "patched"):
        collect_go_tests(boat, out, lane, receipt["lanes"][lane]["go_test"])
    name = "patched/checked/tested/CLIProxyAPI"
    boat.get(name, out / name, builder.READ_LIMITS["binary"], digest=sha256(receipt["binary"]["sha256"]))
    boat.get(archive, out / archive, ARCHIVE_LIMIT, digest=sha256(record["sha256"]), size=record["size"])


def diagnostics(boat, out, stage, command):
    end = min(boat.deadline, time.monotonic() + 60)
    tail = []
    for stream in ("stdout", "stderr"):
        data = command.get(stream)
        if isinstance(data, str) and data:
            tail.append(f"{stream}\n" + builder.clip(data[-8192:], 8192))
    if tail:
        (out / "boat-command.log").write_text("\n".join(tail) + "\n")
    lanes = {"verify": (), "stock": ("stock",), "replay": ("stock",)}.get(stage, ("stock", "patched"))
    files = ["logs/git.log", "logs/docker.log"]
    for lane in lanes:
        files.extend([f"{lane}/{name}" for name in ("checked/build/build.log", "checked/build/gofmt.log",
                      "checked/contract/contract.log", "checked/contract/contract.json", "go-test.exit",
                      "go-test-retry.exit", "go-test-netcheck.json", "go-test-retry-netcheck.json")])
        files.extend((f"logs/{lane}-checked.log", f"logs/{lane}-tests-image.log"))
    if stage == "package" or stage is None:
        files.append("logs/runtime-image.log")
    for lane in lanes:
        files.extend((f"{lane}/go-test.log", f"{lane}/go-test-retry.log"))
    budget = 1 << 30
    for name in files:
        if time.monotonic() >= end or budget <= 0:
            break
        dest = out / name
        if dest.exists():
            continue
        limit = builder.READ_LIMITS["go-test.log"] if name.endswith(("/go-test.log", "/go-test-retry.log")) else JSON_LIMIT
        try:
            boat.get(name, dest, min(limit, budget), seconds=min(15, remaining(end)))
            budget -= dest.stat().st_size
        except (Failure, OSError, ValueError, subprocess.SubprocessError):
            note(f"Boat diagnostic unavailable: {name}")


def build_output(boat, out, pins, hashes, command):
    code = command["exitCode"]
    stage = None
    status = None
    try:
        if code in (124, 137):
            with contextlib.suppress(Failure, OSError, ValueError, subprocess.SubprocessError):
                boat.get("result.json", out / "boat-result.json", JSON_LIMIT, seconds=10)
            raise Failure(f"remote builder exited {code}: {builder.describe(code)}")
        remote_result = out / "boat-result.json"
        boat.get("result.json", remote_result, JSON_LIMIT)
        result = json.loads(remote_result.read_bytes())
        require(result["inputs"] == pins and result["status"] in builder.EXIT_CODES and type(result["exit_code"]) is int
                and result["exit_code"] == code == builder.EXIT_CODES[result["status"]],
                "builder result disagrees with pins or process exit")
        stage = result["stage"]
        if result["status"] == "candidate":
            candidate(boat, out, pins, hashes)
        status = result["status"]
        return status
    finally:
        if status != "candidate" and sys.exc_info()[0] is not Interrupted:
            try:
                diagnostics(boat, out, stage, command)
            except Interrupted:
                if status is not None:
                    raise
            except (Failure, OSError, ValueError, TypeError, subprocess.SubprocessError):
                note("Could not finish saving Boat diagnostics")


def main(argv=None):
    args = parse_args(argv)
    os.umask(0o077)
    pins = {k: getattr(args, k) for k in PIN_TYPES}
    out = Path(args.output)
    signal.signal(signal.SIGALRM, timeout)
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, interrupt)
    try:
        boat = Boat()
        try:
            for name in builder.BUILDER_FILES:
                reviewed_bytes(name)
        except (OSError, ValueError):
            raise Failure("local builder files differ from the reviewed copies") from None
        with boat.clone(args.snapshot_id):
            command = boat.build(pins, args.launcher_sha256)
            status = build_output(boat, out, pins, CURRENT, command)
        if status == "candidate":
            (out / "boat-receipt.json").replace(out / "receipt.json")
        (out / "boat-result.json").replace(out / "result.json")
        print(status)
        return command["exitCode"]
    except (Failure, Interrupted, OSError, subprocess.SubprocessError, ValueError, KeyError,
            TypeError, AttributeError, RecursionError) as err:
        signal.alarm(0)
        reason = (str(err) if isinstance(err, (Failure, Interrupted))
                  else f"invalid Boat response or local I/O ({type(err).__name__})")
        result = dict(status="error", exit_code=1, stage="boat", reason=reason, details={}, inputs=pins,
                      finished=datetime.datetime.now(datetime.timezone.utc).isoformat())
        part = out / ".result.part"
        try:
            part.write_text(json.dumps(result) + "\n")
            part.replace(out / "result.json")
        except OSError:
            note("Cannot save result.json in the output directory")
        note(reason)
        return 1
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
