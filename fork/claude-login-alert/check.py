import argparse
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import stat
import subprocess
import sys
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


MAX_BODY = 8 * 1024 * 1024
WINDOW = timedelta(hours=72)
DEADLINE_TOLERANCE = timedelta(seconds=1)
RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?P<fraction>\.[0-9]+)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


class CheckError(Exception):
    pass


def management_origin(value):
    if len(value) <= 300 and re.fullmatch(
        r"https://(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?/?", value
    ):
        try:
            if urlsplit(value).port != 0:
                return value.rstrip("/")
        except ValueError:
            pass
    raise CheckError("expected a plain HTTPS management origin")


def load_credentials(origin, key, ca_file):
    host = urlsplit(origin)
    try:
        context = ssl.create_default_context(cafile=ca_file)
        with closing(http.client.HTTPSConnection(host.hostname, host.port, context=context, timeout=30)) as conn:
            conn.request("GET", "/v8/management/credentials", headers={
                "Authorization": "Bearer " + key, "Accept": "application/json", "Cache-Control": "no-cache",
            })
            with conn.getresponse() as response:
                if response.status != 200:
                    raise CheckError(f"management GET returned HTTP {response.status}")
                if response.headers.get_content_type() != "application/json" or "Content-Range" in response.headers:
                    raise CheckError("invalid credential list")
                length = response.getheader("Content-Length")
                if length is not None and (not length.isdecimal() or int(length) > MAX_BODY):
                    raise CheckError("invalid credential list")
                raw = response.read(MAX_BODY + 1)
                if len(raw) > MAX_BODY or (length is not None and len(raw) != int(length)):
                    raise CheckError("invalid credential list")
                return raw
    except (OSError, ValueError, http.client.HTTPException):
        raise CheckError("management HTTPS request failed") from None


def utc_stamp(value, fraction=None):
    # UTC seconds plus a trimmed fraction sort chronologically even for Go's nanosecond timestamps.
    if fraction is None:
        fraction = f".{value.microsecond:06d}"
    whole = value.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)
    return whole.isoformat() + fraction.rstrip("0").rstrip(".")


def timestamp(value):
    match = RFC3339.fullmatch(value) if isinstance(value, str) else None
    if match:
        try:
            return utc_stamp(datetime.fromisoformat(value), match["fraction"] or "")
        except (ValueError, OverflowError):
            pass
    return None


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise CheckError("invalid credential list")
    return fields


def reject_constant(_):
    raise CheckError("invalid credential list")


def credentials(raw):
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields, parse_constant=reject_constant)
        if (not isinstance(payload, dict) or not isinstance(payload.get("files"), list)
                or payload.keys() & {"page", "page_size", "total", "has_more"}):
            raise CheckError("invalid credential list")
        if not timestamp(payload.get("observed_at")):
            raise CheckError("invalid credential list")
        result = {}
        for row in payload["files"]:
            if not isinstance(row, dict):
                raise CheckError("invalid credential list")
            disk_file = {"name", "size", "modtime", "cooldowns"} <= row.keys() and "source" not in row
            provider = row.get("provider", row.get("type"))
            if not isinstance(provider, str) or not provider.strip():
                if disk_file and "provider" not in row:
                    continue
                raise CheckError("invalid credential list")
            if provider.strip().casefold() != "claude":
                continue
            if (disk_file or "provider" not in row) and not {"runtime_only", "disabled"} <= row.keys():
                continue
            if not all(isinstance(row.get(k), bool) for k in ("runtime_only", "disabled")):
                raise CheckError("invalid credential list")
            if row["disabled"] or row["runtime_only"]:
                continue
            account_type = row.get("account_type", "oauth")
            if not isinstance(account_type, str) or not account_type:
                raise CheckError("invalid credential list")
            if account_type != "oauth":
                continue
            refresh_error = row.get("refresh_error")
            if refresh_error is not None and not isinstance(refresh_error, dict):
                raise CheckError("invalid credential list")
            markers = (row.get("status_message"), row.get("disabled_reason"), (refresh_error or {}).get("code"))
            if any(isinstance(v, str) and v.strip().casefold() == "account_on_hold" for v in markers):
                continue
            if "id" in row and not isinstance(row["id"], str):
                raise CheckError("invalid credential list")
            identity = row.get("id") or row.get("name")
            sign_in = row.get("requires_sign_in", False)
            if not isinstance(identity, str) or not identity.strip() or not isinstance(sign_in, bool):
                raise CheckError("invalid credential list")
            fingerprint = hashlib.sha256(identity.encode()).hexdigest()
            if fingerprint in result:
                raise CheckError("invalid credential list")
            index = row.get("auth_index")
            display = (f"index {index}" if isinstance(index, str) and re.fullmatch(r"[0-9a-f]{16}", index)
                       else f"fingerprint {fingerprint[:12]}")
            deadline = None if sign_in else timestamp(row.get("refresh_token_expires_at"))
            result[fingerprint] = display, deadline
        return result
    except (ValueError, RecursionError):
        raise CheckError("invalid credential list") from None


@contextmanager
def open_state(directory):
    with ExitStack() as resources:
        path = ":memory:"
        if directory is not None:
            fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
            resources.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise CheckError("state directory must be private and owned by the caller")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CheckError("another check is running") from None
            path = directory / "alerts.sqlite3"
            db_fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                info = os.fstat(db_fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077 or info.st_nlink != 1):
                    raise CheckError("unsafe state file")
            finally:
                os.close(db_fd)
        db = resources.enter_context(closing(sqlite3.connect(path, isolation_level=None)))
        db.execute("CREATE TABLE IF NOT EXISTS warning (id TEXT, deadline TEXT, PRIMARY KEY (id, deadline))")
        yield db


def local_time(stamp, zone):
    value = datetime.fromisoformat(stamp + "+00:00")
    return value.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")


def same_deadline(first, second):
    earlier, later = sorted((first, second))
    seconds = datetime.fromisoformat(later[:19]) - datetime.fromisoformat(earlier[:19])
    return seconds < DEADLINE_TOLERANCE or (seconds == DEADLINE_TOLERANCE and later[19:] <= earlier[19:])


def check_once(*, origin, load, now, state_dir, send, time_zone="UTC"):
    zone = timezone.utc if time_zone == "UTC" else ZoneInfo(time_zone)
    with open_state(state_dir) as db:
        rows = credentials(load())
        instant = now()
        current = utc_stamp(instant)
        cutoff = utc_stamp(instant + WINDOW)
        failed = False
        for key, (display, deadline) in rows.items():
            if deadline is None or not current < deadline <= cutoff:
                continue
            warned = db.execute("SELECT deadline FROM warning WHERE id = ?", (key,))
            if any(same_deadline(prior, deadline) for prior, in warned):
                continue
            message = (f"Claude subscription ({display}). Reauthorize before {local_time(deadline, zone)} "
                       f"at {origin}/management.html")
            try:
                send(message)
            except CheckError:
                failed = True
                continue
            db.execute("INSERT INTO warning VALUES (?, ?)", (key, deadline))
        if failed:
            raise CheckError("alert delivery failed")


def protected_sender(path, key_env):
    if not path.is_absolute():
        raise CheckError("expected an absolute sender path")
    parent = path.parent.lstat()
    executable = path.lstat()
    if not stat.S_ISDIR(parent.st_mode) or not stat.S_ISREG(executable.st_mode) or not os.access(path, os.X_OK):
        raise CheckError("expected a protected executable sender")
    if any(info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022 for info in (parent, executable)):
        raise CheckError("unsafe sender permissions")
    env = os.environ.copy()
    del env[key_env]

    def send(message):
        try:
            subprocess.run([path], input=(message + "\n").encode(), env=env, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        except (OSError, subprocess.SubprocessError):
            raise CheckError("alert delivery failed") from None

    return send


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise CheckError("invalid command options (see --help)")


def main():
    parser = Parser(description="Check reported Claude subscription login deadlines.", allow_abbrev=False)
    parser.add_argument("--origin", required=True, help="HTTPS management origin")
    parser.add_argument("--key-env", required=True, help="environment variable containing the management key")
    parser.add_argument("--ca-file", help="trusted CA bundle (default: system trust)")
    parser.add_argument("--time-zone", default="UTC", help="IANA time zone for alert text (default: UTC)")
    parser.add_argument("--state-dir", type=Path, help="existing owner-only state directory")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preview", action="store_true", help="print current candidates without persistent state")
    mode.add_argument("--sender", type=Path, help="protected executable receiving one alert on stdin")
    args = parser.parse_args()
    origin = management_origin(args.origin)
    if bool(args.state_dir) != bool(args.sender):
        raise CheckError("use --state-dir only with --sender and supply both together")
    key = os.environ.get(args.key_env, "")
    if not re.fullmatch(r"[!-~]{1,4096}", key):
        raise CheckError("missing or invalid management key")
    send = print if args.preview else protected_sender(args.sender, args.key_env)
    check_once(origin=origin, load=lambda: load_credentials(origin, key, args.ca_file),
               now=lambda: datetime.now(timezone.utc), state_dir=args.state_dir, send=send, time_zone=args.time_zone)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except CheckError as error:
        sys.exit(f"claude-login-alert: {error}")
    except (OSError, sqlite3.Error, ValueError, OverflowError, KeyError):
        sys.exit("claude-login-alert: local configuration or state unavailable")
