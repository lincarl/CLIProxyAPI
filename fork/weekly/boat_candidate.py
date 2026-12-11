#!/usr/bin/env python3
"""Run the weekly candidate builder in one private clone of a pinned Boat snapshot."""

import argparse
import contextlib
import datetime
import functools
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
import time
import uuid

HERE = Path(__file__).resolve().parent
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


class Interrupted(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise Failure(reason)


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for key, validator in PIN_TYPES.items():
        parser.add_argument("--" + key.replace("_", "-"), required=True, type=validator)
    parser.add_argument("--output", required=True, type=builder.private_empty_dir)
    parser.add_argument("--snapshot-id", required=True, type=uuid.UUID)
    args = parser.parse_args(argv)
    if args.tag == args.patch_base_tag and args.upstream_commit != args.patch_base_commit:
        parser.error("the same tag cannot pin two different commits")
    return args


def remaining(deadline):
    seconds = deadline - time.monotonic()
    require(seconds > 0, "Boat operation timed out")
    return seconds


def timeout(signum, frame):
    raise Failure("Boat operation timed out")


def interrupt(signum, frame):
    raise Interrupted("Boat build interrupted")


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
                require(proc.wait() == 0, f"Boat {args[0]} failed")
                if not events and args[0] != "delete":
                    response = json.loads(raw)
                    require(isinstance(response, dict) and response.get("ok") is not False,
                            f"invalid Boat {args[0]} response")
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
            yield
        finally:
            self.deadline = time.monotonic() + 45
            signal.alarm(45)
            original_failure = sys.exc_info()[0] is not None
            try:
                if self.box is None:
                    rows = self.call("list", "--all", "--label", "run=" + self.run_id, seconds=15)["sandboxes"]
                    matches = [r for r in rows if r.get("name") == self.name
                               and r.get("labels", {}).get("run") == self.run_id
                               and r["labels"].get("project") == "cliproxyapi"]
                    require(len(matches) == 1, "cannot uniquely identify Boat clone")
                    box = matches[0]["id"]
                    require(isinstance(box, str) and SANDBOX_ID.fullmatch(box), "invalid Boat clone ID")
                    self.box = box
                self.call("delete", self.box, "--yes")
            except Exception:
                print(f"Boat cleanup unconfirmed for {self.name} ({self.box or 'ID unknown'}), TTL 3600s",
                      file=sys.stderr)
                if not original_failure:
                    raise Failure("Boat cleanup unconfirmed") from None

    def build(self, pins, hashes):
        command = shlex.join(["env", "PATH=/usr/bin:/bin", "find", TOOLS, "-type", "f", "-name", "build_candidate.py",
                              "-printf", "builder\\n", "-execdir", "sha256sum", "--", *hashes, ";"])
        check = self.call("exec", self.box, "--timeout", "30", "--", command)
        expected = "builder\n" + "".join(f"{digest}  {name}\n" for name, digest in hashes.items())
        require(type(check.get("exitCode")) is int and check["exitCode"] == 0 and check["stdout"] == expected,
                "remote builder files differ from the trusted copies")
        args = [s for k, v in pins.items() for s in ("--" + k.replace("_", "-"), v)]
        launch = shlex.join(["timeout", "--kill-after=15", "2700", f"{TOOLS}/run-weekly-builder",
                             *args, "--output", REMOTE])
        command = f"umask 077 && mkdir -p -m 700 {REMOTE} && exec {launch}"
        start = self.call("exec", self.box, "--detach", "--", command)
        pid = start["pid"]
        process = start.get("processId", pid)
        require(type(pid) is int and pid > 0 and type(process) is int and process > 0, "invalid Boat process ID")
        end = min(self.deadline, time.monotonic() + 2760)
        while True:
            status = self.call("exec", self.box, "--status", str(process), seconds=min(45, remaining(end)))
            require(type(status.get("pid")) is int and status["pid"] == pid
                    and status.get("processId", process) == process,
                    "Boat returned status for a different process")
            if status["running"] is False:
                require(status["status"] == "exited" and status.get("finishedAt") and type(status["exitCode"]) is int,
                        "Boat did not confirm the process exit")
                return status["exitCode"]
            require(status["running"] is True and status["status"] == "running", "Boat lost the builder process")
            time.sleep(min(10, remaining(end)))

    def get(self, name, dest, limit, *, digest=None, size=None):
        dest.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        available = shutil.disk_usage(dest.parent).free - FREE_RESERVE
        limit = min(limit, available)
        require(limit > 0 and (size is None or 0 < size <= limit), f"insufficient space or size limit for {name}")
        if size is not None:
            limit = size
        part = dest.with_name("." + dest.name + ".part")
        try:
            # RLIMIT_FSIZE also applies to the CLI's own local state files.
            file_limit = min(available, max(limit, 1 << 20))
            soft_limit, _ = resource.getrlimit(resource.RLIMIT_FSIZE)
            if soft_limit != resource.RLIM_INFINITY:
                file_limit = min(file_limit, soft_limit)
            try:
                response = self.call("files", "get", self.box, f"{REMOTE}/{name}", str(part),
                                     file_limit=file_limit, seconds=300)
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
        finally:
            part.unlink(missing_ok=True)


def sha256(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value), "invalid SHA-256 in receipt")
    return value


def collect_go_tests(boat, out, lane, commit, evidence):
    first, repeat, flakes = evidence["exit"], evidence["repeat"], evidence["known_flakes"]
    attempts = [("go-test", evidence)]
    require(type(first) is int, f"invalid {lane} Go test exit")
    if first == 0:
        require(repeat is None and flakes == [], f"unexpected {lane} Go test repeat after a passing first run")
    else:
        allowed = {f["test"] for f in builder.KNOWN_FLAKES if lane in f["lanes"]
                   and commit in f.get("commits", (commit,))}
        require(first == 1 and isinstance(flakes, list) and flakes and all(name in allowed for name in flakes)
                and isinstance(repeat, dict) and type(repeat.get("exit")) is int and repeat["exit"] == 0,
                f"receipt lacks a passing approved repeat for {lane}")
        attempts.append(("go-test-retry", repeat))
    probes = evidence["network"]
    require(isinstance(probes, list) and len(probes) == len(attempts)
            and all(probe["isolated"] is True and probe["network"] == builder.TEST_NETWORK for probe in probes),
            f"receipt lacks an isolated {lane} Go test probe for each attempt")
    for label, attempt in attempts:
        name = f"{lane}/{label}.exit"
        boat.get(name, out / name, builder.READ_LIMITS["exit"])
        require((out / name).read_bytes().strip() == str(attempt["exit"]).encode("ascii"),
                f"{name} disagrees with receipt")
        name = f"{lane}/{label}.log"
        boat.get(name, out / name, builder.READ_LIMITS["go-test.log"], digest=sha256(attempt["log_sha256"]))


def candidate(boat, out, pins, hashes):
    path = out / "boat-receipt.json"
    boat.get("receipt.json", path, JSON_LIMIT)
    receipt = json.loads(path.read_bytes())
    require(receipt["build"]["builder_files"] == hashes, "receipt identifies a different builder")
    commit = receipt["candidate"]["commit"]
    require(isinstance(commit, str) and builder.SHA_RE.fullmatch(commit), "invalid candidate commit")
    archive = f"cliproxyapi-{pins['tag']}-soonest-reset-{commit[:12]}.tar.gz"
    record = receipt["archive"]
    require(record["file"] == archive and type(record["size"]) is int and 0 < record["size"] <= ARCHIVE_LIMIT,
            "unexpected candidate archive name or size")
    for lane, tested_commit in (("stock", pins["upstream_commit"]), ("patched", commit)):
        collect_go_tests(boat, out, lane, tested_commit, receipt["lanes"][lane]["go_test"])
    name = "patched/checked/tested/CLIProxyAPI"
    boat.get(name, out / name, builder.READ_LIMITS["binary"], digest=sha256(receipt["binary"]["sha256"]))
    boat.get(archive, out / archive, ARCHIVE_LIMIT, digest=sha256(record["sha256"]), size=record["size"])


def diagnostics(boat, out, stage):
    lanes = {"stock": ("stock",), "replay": ("stock",),
             "patched": ("stock", "patched"), "package": ("stock", "patched")}
    files = {"go-test.exit": builder.READ_LIMITS["exit"], "go-test.log": builder.READ_LIMITS["go-test.log"],
             "go-test-netcheck.json": JSON_LIMIT, "checked/contract/contract.json": JSON_LIMIT}
    for lane in lanes.get(stage, ()):
        for file, limit in files.items():
            name = f"{lane}/{file}"
            try:
                boat.get(name, out / name, limit)
            except (Failure, OSError, ValueError):
                print(f"Boat diagnostic unavailable: {name}", file=sys.stderr)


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
        hashes = {name: builder.sha256_file(HERE / name) for name in builder.BUILDER_FILES}
        with boat.clone(args.snapshot_id):
            code = boat.build(pins, hashes)
            remote_result = out / "boat-result.json"
            boat.get("result.json", remote_result, JSON_LIMIT)
            result = json.loads(remote_result.read_bytes())
            status = result["status"]
            require(result["inputs"] == pins and status in builder.EXIT_CODES and type(result["exit_code"]) is int
                    and result["exit_code"] == code == builder.EXIT_CODES[status],
                    "builder result disagrees with pins or process exit")
            if status == "candidate":
                candidate(boat, out, pins, hashes)
            else:
                diagnostics(boat, out, result["stage"])
        if status == "candidate":
            (out / "boat-receipt.json").replace(out / "receipt.json")
        remote_result.replace(out / "result.json")
        print(status)
        return code
    except (Failure, Interrupted, OSError, subprocess.SubprocessError, ValueError, KeyError,
            TypeError, AttributeError, RecursionError) as err:
        signal.alarm(0)
        reason = (str(err) if isinstance(err, (Failure, Interrupted))
                  else f"invalid Boat response or local I/O ({type(err).__name__})")
        print(reason, file=sys.stderr)
        result = dict(status="error", exit_code=1, stage="boat", reason=reason, details={}, inputs=pins,
                      finished=datetime.datetime.now(datetime.timezone.utc).isoformat())
        part = out / ".result.part"
        try:
            part.write_text(json.dumps(result) + "\n")
            part.replace(out / "result.json")
        except OSError:
            print("Cannot save result.json in the output directory", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
