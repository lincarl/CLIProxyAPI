#!/usr/bin/env python3
"""Promote a successful build_candidate.py output through the installed weekly updater.

Without --apply it only reads. It checks the output folder against the current
official release and the approved patch pins with the updater's own parser, and
checks the installed builder files, both full go test runs and the tested and
packaged binary against the receipt.

With --apply it runs the updater's --claude-only run once in this process, with
copies of the checked result, receipt and archive in place of a new build, after
checking the receipt and archive against SHA-256 values recorded apart. The
updater keeps its lock, checks, health checks, rollback and messages. The
builder never runs, and the output folder is never changed.

Run it with the updater's own interpreter:
  <updater python> -I -B promote_candidate.py --adapter-dir DIR --output DIR

Exit codes: 0 checked, or the updater took the candidate and returned 0. 1 the
updater reported a failure or did not take the candidate. 2 invalid arguments.
3 refused before the updater ran.
"""

import argparse
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import stat
import sys
from pathlib import Path

PIN_KEYS = ("patch_ref", "patch_tip", "patch_base_tag", "patch_base_commit")
BUILDER_FILES = ("build_candidate.py", "lane.sh", "lane.Dockerfile", "runtime.Dockerfile", "netcheck.py")
LANE_API = ("load_config", "latest_official_release", "verify_patch_pins", "read_build_output", "build_candidate")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


class Refused(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def sha256_hex(value):
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise argparse.ArgumentTypeError(f"{value!r} is not 64 lowercase hex digits")
    return value


def protected(path, option):
    """Refuse unless only root and this user can change path. A folder that no one else can
    enter shields the folders below it, so they may be group writable. A sticky folder only
    protects the entries of others, so it is allowed above path but not as path."""
    require(os.path.isabs(path) and os.path.realpath(path) == path, f"{option} {path} is not reached without symlinks")
    shielded, current = False, "/"
    for part in [""] + path.strip("/").split("/"):
        current = os.path.join(current, part)
        info = os.lstat(current)
        sticky = info.st_mode & stat.S_ISVTX and current != path
        require(info.st_uid in (0, os.getuid()), f"{current} belongs to another user")
        require(shielded or not info.st_mode & 0o022 or sticky, f"{current} can be changed by others")
        shielded = shielded or not info.st_mode & 0o077
    require(stat.S_ISDIR(info.st_mode), f"{option} {path} is not a folder")
    return info


def open_regular(root, name):
    fds = [os.open(root, DIR_FLAGS)]
    try:
        *folders, base = name.split("/")
        for part in folders:
            fds.append(os.open(part, DIR_FLAGS, dir_fd=fds[-1]))
        fd = os.open(base, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fds[-1])
    except OSError as err:
        raise Refused(f"{name} is not a regular file reached without symlinks ({err.strerror})")
    finally:
        for folder in fds:
            os.close(folder)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Refused(f"{name} is not a regular file")
    return os.fdopen(fd, "rb")


def read(root, name, limit=16 << 20):
    with open_regular(root, name) as handle:
        data = handle.read(limit + 1)
    require(len(data) <= limit, f"{name} is larger than {limit} bytes")
    return data


def digest(root, name, sink=None):
    sha = hashlib.sha256()
    with open_regular(root, name) as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            sha.update(block)
            if sink:
                sink.write(block)
    return sha.hexdigest()


def field(value, *keys):
    for key in keys:
        require(isinstance(value, dict) and key in value, f"receipt.json has no {'.'.join(keys)}")
        value = value[key]
    return value


class SourceOnlyLoader(importlib.machinery.SourceFileLoader):
    def get_code(self, fullname):
        source = read(os.path.dirname(self.path), os.path.basename(self.path))
        return compile(source, self.path, "exec", dont_inherit=True)


def load_source(folder, name):
    """Import folder/name.py from its source bytes under name, never from bytecode, and register it in
    sys.modules so that the updater's own `import cliproxyapi_claude_lane` finds it."""
    path = os.path.join(folder, name + ".py")
    loader = SourceOnlyLoader(name, path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_file_location(name, path, loader=loader))
    sys.modules[name] = module
    loader.exec_module(module)
    return module


def verify(args):
    require(sys.flags.isolated, "run this with python3 -I, so that no environment variable or user folder changes imports")
    output = args.output
    info = protected(output, "--output")
    require(info.st_uid == os.getuid() and not info.st_mode & 0o077, f"{output} must be private to this user")
    result, receipt_bytes = read(output, "result.json"), read(output, "receipt.json")
    require(args.receipt_sha256 in (None, hashlib.sha256(receipt_bytes).hexdigest()),
            "receipt.json does not have the SHA-256 given with --receipt-sha256")
    protected(args.adapter_dir, "--adapter-dir")
    for name in ("cliproxyapi_claude_lane.py", "truenas_weekly_apps.py"):
        info = os.lstat(os.path.join(args.adapter_dir, name))
        require(stat.S_ISREG(info.st_mode) and info.st_uid in (0, os.getuid()) and not info.st_mode & 0o022,
                f"{name} in --adapter-dir is not a regular file that only its owner can change")
    try:
        lane = load_source(args.adapter_dir, "cliproxyapi_claude_lane")
        updater = load_source(args.adapter_dir, "truenas_weekly_apps")
    except Exception as err:
        raise Refused(f"the updater modules cannot be imported: {type(err).__name__}: {err}")
    missing = [name for name in LANE_API if not callable(getattr(lane, name, None))]
    missing += [name for name in ("main",) if not callable(getattr(updater, name, None))]
    missing += [name for name in ("CLAUDE_LANE_CONFIG",) if not hasattr(updater, name)]
    require(not missing, f"the updater modules lack {', '.join(missing)}")

    try:
        cfg = lane.load_config(updater.CLAUDE_LANE_CONFIG)
        tag, commit = lane.latest_official_release()
        lane.verify_patch_pins(cfg)
        expected = {"tag": tag, "upstream_commit": commit, **{key: cfg[key] for key in PIN_KEYS}}
        production = lane.read_build_output(Path(output), expected, 0)
    except RuntimeError as err:
        raise Refused(f"the updater refused: {err}")
    require(production.get("status") == "candidate", "the updater does not read a candidate from --output")

    receipt = json.loads(receipt_bytes)
    builder = Path(cfg["builder"]).resolve(strict=True)
    require(builder.name == "build_candidate.py", "the configured builder does not resolve to build_candidate.py")
    installed = {name: digest(builder.parent, name) for name in BUILDER_FILES}
    require(field(receipt, "build", "builder_files") == installed, "the installed builder files differ from the receipt's")
    for lane_name in ("stock", "patched"):
        go_test = field(receipt, "lanes", lane_name, "go_test")
        require(field(go_test, "exit") == 0,
                f"the {lane_name} go test run did not pass on its first full run. A repeat cannot be checked again "
                "without the Git history, so rebuild into a new output folder")
        require(read(output, f"{lane_name}/go-test.exit").strip() == b"0"
                and digest(output, f"{lane_name}/go-test.log") == field(go_test, "log_sha256"),
                f"{lane_name}/go-test.log or go-test.exit is not what the receipt records")
    binary = field(receipt, "binary", "sha256")
    patched = field(receipt, "lanes", "patched")
    require(binary == field(patched, "sealed", "CLIProxyAPI") == field(patched, "after_contract", "CLIProxyAPI")
            == field(receipt, "image", "files", "CLIProxyAPI/CLIProxyAPI", "sha256")
            == digest(output, "patched/checked/tested/CLIProxyAPI"),
            "the tested binary, the packaged binary and the receipt disagree")
    archive = field(receipt, "archive", "file")
    require(production.get("archive_sha256") == field(receipt, "archive", "sha256")
            and args.archive_sha256 in (None, production.get("archive_sha256"))
            and Path(production["archive"]).name == archive,
            "the archive does not match the receipt, the updater's parser or --archive-sha256")
    summary = {"status": "verified", "tag": tag, "upstream_commit": commit, "patch_ref": cfg["patch_ref"],
               "patch_tip": cfg["patch_tip"], "candidate_commit": field(receipt, "candidate", "commit"),
               "image_tag": production["image_tag"], "runtime_id": production["runtime_id"], "archive": archive,
               "archive_sha256": production["archive_sha256"]}
    return lane, updater, cfg, expected, production, {"result.json": result, "receipt.json": receipt_bytes}, summary


def promote(args, lane, updater, cfg, expected, production, files):
    calls = []

    def replace(cfg_now, expected_now, run_dir):
        calls.append(run_dir)
        try:
            staging = os.path.realpath(cfg["staging_dir"])
            require(len(calls) == 1 and expected_now == expected and all(cfg_now[k] == cfg[k] for k in PIN_KEYS),
                    "the updater resolved another release or other patch pins than the check")
            require(os.path.dirname(os.path.realpath(run_dir)) == staging, "the run folder is not in staging_dir")
            out = Path(run_dir) / "output"
            out.mkdir(mode=0o700)
            for name, data in files.items():
                with os.fdopen(os.open(out / name, NEW_FILE, 0o600), "wb") as handle:
                    handle.write(data)
            archive = Path(production["archive"]).name
            with os.fdopen(os.open(out / archive, NEW_FILE, 0o600), "wb") as copy:
                copied = digest(args.output, archive, copy)
            require(copied == args.archive_sha256, "the archive copy does not have the SHA-256 given with --archive-sha256")
            with os.fdopen(os.open(Path(run_dir) / "builder.log", NEW_FILE, 0o600), "w") as log:
                log.write(f"promote_candidate.py copied {args.output} (archive sha256 {copied}) instead of building\n")
            returned = lane.read_build_output(out, expected, 0)
            require(all(returned.get(k) == production[k] for k in ("status", "image_tag", "runtime_id", "archive_sha256")),
                    "the updater's parser reads another candidate from the copies")
            return returned
        except Exception as err:
            raise RuntimeError(f"promote_candidate.py did not hand over the candidate: {err}") from None

    saved = sys.argv, lane.build_candidate
    lane.build_candidate = replace
    sys.argv = [os.path.join(args.adapter_dir, "truenas_weekly_apps.py"), "--claude-only"]
    try:
        code = updater.main()
    finally:
        sys.argv, lane.build_candidate = saved
    if not calls:
        print("the updater finished without taking the candidate", file=sys.stderr)
    return 0 if code == 0 and calls else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument("--adapter-dir", required=True,
                        help="installed updater folder with cliproxyapi_claude_lane.py and truenas_weekly_apps.py")
    parser.add_argument("--output", required=True, help="output folder of a successful build_candidate.py run")
    parser.add_argument("--archive-sha256", type=sha256_hex,
                        help="archive SHA-256 recorded apart from the output folder; required with --apply")
    parser.add_argument("--receipt-sha256", type=sha256_hex,
                        help="receipt.json SHA-256 recorded apart from the output folder; required with --apply")
    parser.add_argument("--apply", action="store_true", help="promote the checked candidate with the updater")
    args = parser.parse_args(argv)
    if args.apply and (args.archive_sha256 is None or args.receipt_sha256 is None):
        parser.error("--apply requires --archive-sha256 and --receipt-sha256")
    try:
        lane, updater, cfg, expected, production, files, summary = verify(args)
    except (Refused, OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        print(f"refused: {type(err).__name__ + ': ' if not isinstance(err, Refused) else ''}{err}", file=sys.stderr)
        return 3
    print(json.dumps(summary))
    sys.stdout.flush()
    return promote(args, lane, updater, cfg, expected, production, files) if args.apply else 0


if __name__ == "__main__":
    sys.exit(main())
