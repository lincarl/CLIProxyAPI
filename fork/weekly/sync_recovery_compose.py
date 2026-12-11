#!/usr/bin/env python3
import argparse
import collections
import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import sys

LIMIT = 1 << 20
DOCKER_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
# Also read by name, since a filesystem need not list the xattrs that hold its ACLs.
ACL_XATTRS = ("system.nfs4_acl_xdr", "system.posix_acl_access")
CREATE = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
KEY = r"""(?:image|"image"|'image')[ \t]*:"""
VALUE = r"[A-Za-z0-9][A-Za-z0-9._:/@+-]*"
KEYS = re.compile(r"(?:^|[{,]|-[ \t])[ \t]*" + KEY)
IMAGE_LINE = re.compile(
    rf"""(?P<indent>[ \t]*){KEY}[ \t]*(?:(?P<q>["'])(?P<quoted>{VALUE})(?P=q),?|(?P<bare>{VALUE}))[ \t]*\r?\n?""")
BREAKS = re.compile("\r(?!\n)|[\v\f\x1c-\x1e\x85\u2028\u2029]")
Meta = collections.namedtuple("Meta", "data uid gid mode xattrs")


class Refused(Exception):
    pass


class AfterSwap(Exception):
    pass


def parse_args():
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Change the image of a standalone recovery Compose file from --old to --new, the image ID "
                    "that the running container reports. Changes nothing else, and only with --apply. Never "
                    "starts, stops or recreates containers.",
        epilog="Exit codes: 0 success, 2 invalid arguments, 3 refused with the Compose file unchanged, "
               "4 failed after replacing the Compose file (the backup holds the original).")
    parser.add_argument("--compose", required=True, metavar="FILE", help="absolute path of the recovery Compose file")
    parser.add_argument("--container", required=True, metavar="NAME", help="container that must be running --new")
    parser.add_argument("--old", required=True, metavar="VALUE", help="image value the file holds now")
    parser.add_argument("--new", required=True, metavar="sha256:HEX64", help="image ID of the running container")
    parser.add_argument("--backup", metavar="NEWFILE", help="absolute path that must not exist, for a copy of the file")
    parser.add_argument("--apply", action="store_true", help="write the change; without it only check")
    parser.add_argument("--docker", default="/usr/bin/docker", metavar="PATH", help="default: %(default)s")
    args = parser.parse_args()
    if not (args.old.isascii() and args.old.isprintable() and re.fullmatch(r"""[^\s"'#,]{1,255}""", args.old)):
        parser.error("--old must be 1 to 255 printable ASCII characters without whitespace, quotes, '#' or ','")
    if not re.fullmatch("sha256:[0-9a-f]{64}", args.new) or args.new == args.old:
        parser.error("--new must be sha256: and 64 lowercase hex digits, and differ from --old")
    if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", args.container):
        parser.error("--container must be a container name or ID")
    if not os.path.isabs(args.docker):
        parser.error("--docker must be an absolute path")
    if args.apply and not args.backup:
        parser.error("--apply requires --backup")
    return args


def check_container(docker, name, new):
    try:
        proc = subprocess.run([docker, "container", "inspect", "--format", "{{json .}}", name],
                              stdin=subprocess.DEVNULL, capture_output=True, env=DOCKER_ENV, timeout=60)
    except subprocess.TimeoutExpired:
        raise Refused("docker inspect timed out") from None
    if proc.returncode != 0:
        detail = " ".join(proc.stderr.decode(errors="replace").split())[:200]
        raise Refused(f"docker inspect exited with {proc.returncode}: {detail}")
    try:
        info = json.loads(proc.stdout)
        running, image = info["State"]["Running"], info["Image"]
    except (ValueError, TypeError, KeyError):
        raise Refused("docker inspect did not print one container as a JSON object") from None
    if running is not True:
        raise Refused(f"container {name} is not running")
    if image != new:
        raise Refused(f"container {name} runs another image than --new")


def open_folder(path, option):
    if not os.path.isabs(path) or os.path.realpath(path) != path:
        raise Refused(f"{option} {path} is not an absolute, normalized path free of symlinks")
    head, name = os.path.split(path)
    return os.open(head, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC), name


def xattrs(fd):
    names = set(os.listxattr(fd))
    for name in ACL_XATTRS:
        try:
            os.getxattr(fd, name)
        except OSError as err:
            if err.errno not in (errno.ENODATA, errno.EOPNOTSUPP):
                raise
        else:
            names.add(name)
    return {name: os.getxattr(fd, name) for name in names}


def describe(fd, label):
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise Refused(f"{label} is not a regular file with exactly one link")
    os.lseek(fd, 0, os.SEEK_SET)
    with open(fd, "rb", closefd=False) as handle:
        data = handle.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise Refused(f"{label} is larger than 1 MiB")
    identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    return identity, Meta(data, st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode), xattrs(fd))


def open_file(dfd, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
    try:
        return describe(fd, name)
    finally:
        os.close(fd)


def plan(data, old, new):
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("the file is not valid UTF-8") from None
    if "\0" in text:
        raise Refused("the file contains NUL bytes")
    if BREAKS.search(text):
        raise Refused("the file has line breaks other than LF and CRLF")
    lines = text.splitlines(keepends=True)
    keys = [index for index, line in enumerate(lines) for _ in KEYS.finditer(line)]
    if len(keys) != 1:
        raise Refused(f"found {len(keys)} image keys, expected 1")
    index = keys[0]
    line, number = lines[index], index + 1
    match = IMAGE_LINE.fullmatch(line)
    if not match:
        raise Refused(f"unexpected layout on image line {number}")
    following = next((rest for rest in lines[number:] if rest.strip()), "")
    if len(following) - len(following.lstrip(" \t")) > len(match["indent"]):
        raise Refused(f"the value on image line {number} continues on the next line")
    group = "quoted" if match["quoted"] else "bare"
    value = match[group]
    if value not in (old, new):
        raise Refused(f"image line {number} holds neither --old nor --new")
    option, other = ("--new", old) if value == new else ("--old", new)
    if text.count(value) != 1 or other in text:
        raise Refused(f"image line {number} holds {option}, but --old or --new also occurs outside the image line")
    if value == new:
        return number, None
    start, end = match.span(group)
    lines[index] = line[:start] + new + line[end:]
    return number, "".join(lines).encode()


def fill(fd, want, label):
    view = memoryview(want.data)
    while view:
        view = view[os.write(fd, view):]
    os.fchown(fd, want.uid, want.gid)
    for name in xattrs(fd).keys() - want.xattrs.keys():
        os.removexattr(fd, name)
    for name, value in want.xattrs.items():
        os.setxattr(fd, name, value)
    # Copying an ACL xattr can set the mode already, and chmod fails on ZFS with aclmode=restricted.
    if stat.S_IMODE(os.fstat(fd).st_mode) != want.mode:
        os.fchmod(fd, want.mode)
    os.fsync(fd)
    identity, got = describe(fd, label)
    if got != want:
        raise Refused(f"{label} does not match the intended bytes, owner, group, mode and extended attributes")
    return identity


def swap(dfd, name, identity, meta, new_data):
    tmp = f".{name}.{os.urandom(8).hex()}.tmp"
    fd = os.open(tmp, CREATE, 0o600, dir_fd=dfd)
    try:
        tmp_identity = fill(fd, meta._replace(data=new_data), "the temporary file")
        if open_file(dfd, name) != (identity, meta):
            raise Refused(f"{name} changed while the helper ran")
        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        os.unlink(tmp, dir_fd=dfd)
        raise
    finally:
        os.close(fd)
    return tmp_identity


def run(args):
    check_container(args.docker, args.container, args.new)
    dfd, name = open_folder(args.compose, "--compose")
    identity, meta = open_file(dfd, name)
    number, new_data = plan(meta.data, args.old, args.new)
    result = {"status": "already-synced", "line": number, "old": args.old, "new": args.new,
              "sha256_before": hashlib.sha256(meta.data).hexdigest(),
              "sha256_after": hashlib.sha256(new_data or meta.data).hexdigest()}
    if new_data is None:
        return result
    before, after = meta.data.split(b"\n"), new_data.split(b"\n")
    changed = [index for index, pair in enumerate(zip(before, after)) if pair[0] != pair[1]]
    if len(before) != len(after) or changed != [number - 1] or plan(new_data, args.old, args.new) != (number, None):
        raise Refused("the replacement would change more than the image value")
    result["status"] = "would-update"
    if args.backup:
        backup_dfd, backup_name = open_folder(args.backup, "--backup")
        if backup_name in os.listdir(backup_dfd):
            raise Refused(f"--backup {args.backup} already exists")
    if not args.apply:
        return result
    fd = os.open(backup_name, CREATE, 0o600, dir_fd=backup_dfd)
    try:
        fill(fd, meta, "the backup")
        os.fsync(backup_dfd)
        tmp_identity = swap(dfd, name, identity, meta, new_data)
    except (Refused, OSError) as err:
        raise Refused(f"{err} (the backup {args.backup} was kept)") from err
    finally:
        os.close(fd)
    try:
        os.fsync(dfd)
        new_identity, got = open_file(dfd, name)
        if new_identity[:2] != tmp_identity[:2] or got != meta._replace(data=new_data):
            raise Refused(f"{name} does not hold the intended bytes, owner, group, mode and extended attributes")
    except (Refused, OSError) as err:
        raise AfterSwap(str(err)) from err
    result.update(status="updated", backup=args.backup)
    return result


def main():
    args = parse_args()
    try:
        print(json.dumps(run(args)))
    except AfterSwap as err:
        print(f"failed after replacing the file, the backup holds the original: {err}", file=sys.stderr)
        return 4
    except (Refused, OSError) as err:
        print(f"refused: {err}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
