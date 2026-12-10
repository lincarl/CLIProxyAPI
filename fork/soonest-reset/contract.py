#!/usr/bin/env python3
"""Black-box contract check for routing.strategy soonest-reset.

Runs a built cli-proxy-api binary against a local fake Anthropic upstream with
synthetic Claude OAuth credentials and a disposable configuration. Nothing
leaves the machine: the binary gets a minimal environment, trusts only a
throwaway test CA, sends every outbound connection to a local proxy, and that
proxy answers only api.anthropic.com, from the fake upstream.

Exit codes: 0 when every check passes, 1 when a check fails, 2 on a harness or
setup error, including a timeout, a binary that is missing or exits, a SIGINT,
SIGTERM or SIGHUP to the harness, and a failed prerequisite that leaves a check
unevaluated. Each of these stops the proxy and writes the report, with the
checks that ran before the error.
"""

import argparse
import datetime
import http.server
import json
import os
import re
import signal
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid

ANTHROPIC_HOST = "api.anthropic.com"
# The account recorded for an attempt with a credential the fake upstream does not know. The
# credential itself is never recorded.
UNRECOGNIZED_CREDENTIAL = "unrecognized-credential"
HOUR = 3600
CLIENT_KEY = "contract-client-key"
MANAGEMENT_KEY = "contract-management-key"


class HarnessError(Exception):
    pass


class HarnessInterrupted(HarnessError):
    pass


def interrupt(signum, frame):
    # Ignore repeats so that stopping the proxy is not interrupted in turn.
    signal.signal(signum, signal.SIG_IGN)
    raise HarnessInterrupted(f"interrupted by signal {signal.Signals(signum).name}")


class Upstream:
    def __init__(self):
        self.lock = threading.Lock()
        self.accounts = {}
        self.calls = []
        self.blocked = []
        self.unexpected = []

    def add(self, name, token, weekly_in, five_hour_in):
        now = int(time.time())
        self.accounts[token] = {
            "name": name,
            "weekly_in": weekly_in,
            "weekly_reset": now + weekly_in,
            "five_hour_reset": now + five_hour_in,
            "reject_five_hour": False,
            "sparse_429": False,
            "used_up": None,
            "enforce_used_up": False,
        }

    def reset_state(self):
        with self.lock:
            now = int(time.time())
            for account in self.accounts.values():
                account["reject_five_hour"] = False
                account["sparse_429"] = False
                account["used_up"] = None
                account["enforce_used_up"] = False
                account["weekly_reset"] = now + account["weekly_in"]
            self.calls.clear()

    def update(self, name, **fields):
        with self.lock:
            for account in self.accounts.values():
                if account["name"] == name:
                    account.update(fields)

    def reject_five_hour(self, name):
        self.update(name, reject_five_hour=True)

    def mark(self):
        with self.lock:
            return len(self.calls)

    def since(self, mark):
        with self.lock:
            return list(self.calls[mark:])

    def lookup(self, token):
        with self.lock:
            account = self.accounts.get(token)
            return dict(account) if account else None

    def record_call(self, entry):
        with self.lock:
            self.calls.append(entry)

    def record_blocked(self, what):
        with self.lock:
            self.blocked.append(what)

    def record_unexpected(self, what):
        with self.lock:
            self.unexpected.append(what)


def ratelimit_headers(account, rejected):
    """Returns the unified rate-limit headers of an answer. rejected marks the 5-hour window
    used up; otherwise the account's used_up window ("5h" or "7d"), if any, is."""
    used_up = "5h" if rejected else account["used_up"]
    return {
        "anthropic-ratelimit-unified-status": "rejected" if used_up else "allowed",
        "anthropic-ratelimit-unified-5h-status": "rejected" if used_up == "5h" else "allowed",
        "anthropic-ratelimit-unified-5h-reset": str(account["five_hour_reset"]),
        "anthropic-ratelimit-unified-5h-utilization": "1.0" if used_up == "5h" else "0.2",
        "anthropic-ratelimit-unified-7d-status": "rejected" if used_up == "7d" else "allowed",
        "anthropic-ratelimit-unified-7d-reset": str(account["weekly_reset"]),
        "anthropic-ratelimit-unified-7d-utilization": "1.0" if used_up == "7d" else "0.5",
        "anthropic-ratelimit-unified-representative-claim": "seven_day" if used_up == "7d" else "five_hour",
        "anthropic-ratelimit-unified-reset": str(account["five_hour_reset"]),
        "anthropic-ratelimit-unified-overage-status": "rejected",
    }


def sse_body(model, message_id):
    events = [
        ("message_start", {"type": "message_start", "message": {"id": message_id, "type": "message", "role": "assistant", "model": model, "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 0}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


class FakeAnthropicHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def read_body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            chunks = []
            while True:
                size = int(self.rfile.readline().strip().split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def reply(self, status, headers, body):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        upstream = self.server.upstream
        token = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        account = upstream.lookup(token)
        if self.path.split("?", 1)[0] == "/api/oauth/profile" and account is not None:
            name = account["name"]
            profile = {
                "account": {"uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, f"contract-account-{name}")), "email": f"synthetic-{name}@example.invalid"},
                "organization": {"uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, f"contract-org-{name}")), "name": f"synthetic-{name}"},
            }
            self.reply(200, {"Content-Type": "application/json"}, json.dumps(profile).encode())
            return
        upstream.record_unexpected(f"GET {self.path}")
        self.reply(404, {"Content-Type": "application/json"}, b'{"type":"error","error":{"type":"not_found_error","message":"not found"}}')

    def do_POST(self):
        upstream = self.server.upstream
        body = self.read_body()
        path = self.path.split("?", 1)[0]
        if path == "/v1/messages/count_tokens":
            token = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            account = upstream.lookup(token)
            if account is None:
                upstream.record_unexpected("token count with an unknown credential")
                upstream.record_call({"kind": "count", "account": UNRECOGNIZED_CREDENTIAL, "stream": False, "status": 401})
                self.reply(401, {"Content-Type": "application/json"}, b'{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}')
                return
            upstream.record_call({"kind": "count", "account": account["name"], "stream": False, "status": 200})
            headers = ratelimit_headers(account, False)
            headers["Content-Type"] = "application/json"
            self.reply(200, headers, b'{"input_tokens":12}')
            return
        if path != "/v1/messages":
            upstream.record_unexpected(f"POST {self.path}")
            self.reply(404, {"Content-Type": "application/json"}, b'{"type":"error","error":{"type":"not_found_error","message":"not found"}}')
            return
        if self.headers.get("Content-Encoding"):
            upstream.record_unexpected(f"compressed request body: {self.headers.get('Content-Encoding')}")
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            payload = {}
        stream = bool(payload.get("stream"))
        model = str(payload.get("model") or "claude")
        token = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        account = upstream.lookup(token)
        if account is None:
            upstream.record_unexpected("request with an unknown credential")
            upstream.record_call({"kind": "message", "account": UNRECOGNIZED_CREDENTIAL, "stream": stream, "status": 401})
            self.reply(401, {"Content-Type": "application/json"}, b'{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}')
            return
        if account["sparse_429"]:
            upstream.record_call({"kind": "message", "account": account["name"], "stream": stream, "status": 429})
            self.reply(429, {"Content-Type": "application/json", "retry-after": "1"},
                       b'{"type":"error","error":{"type":"rate_limit_error","message":"Rate limited. Please try again later."}}')
            return
        rejected = account["reject_five_hour"]
        refused = rejected or (account["used_up"] is not None and account["enforce_used_up"])
        upstream.record_call({"kind": "message", "account": account["name"], "stream": stream, "status": 429 if refused else 200})
        headers = ratelimit_headers(account, rejected)
        headers["request-id"] = "req_contract_" + uuid.uuid4().hex[:12]
        if refused:
            reset = account["weekly_reset"] if account["used_up"] == "7d" and not rejected else account["five_hour_reset"]
            headers["Content-Type"] = "application/json"
            headers["retry-after"] = str(max(1, reset - int(time.time())))
            self.reply(429, headers, b'{"type":"error","error":{"type":"rate_limit_error","message":"This request would exceed your account\'s rate limit. Please try again later."}}')
            return
        message_id = "msg_contract_" + uuid.uuid4().hex[:12]
        if stream:
            headers["Content-Type"] = "text/event-stream"
            self.reply(200, headers, sse_body(model, message_id))
            return
        headers["Content-Type"] = "application/json"
        message = {"id": message_id, "type": "message", "role": "assistant", "model": model, "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
        self.reply(200, headers, json.dumps(message).encode())


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def refuse(self):
        self.server.upstream.record_blocked(f"{self.command} {self.path}")
        self.send_response(403)
        self.send_header("Content-Length", "0")
        self.end_headers()
        self.close_connection = True

    def do_CONNECT(self):
        if self.path != f"{ANTHROPIC_HOST}:443":
            self.refuse()
            return
        self.send_response(200, "Connection Established")
        self.end_headers()
        try:
            tls = self.server.tls_context.wrap_socket(self.connection, server_side=True)
        except (ssl.SSLError, OSError) as err:
            self.server.upstream.record_blocked(f"TLS handshake for {self.path} failed: {err}")
            self.close_connection = True
            return
        try:
            FakeAnthropicHandler(tls, self.client_address, self.server)
        except (ssl.SSLError, OSError):
            pass
        finally:
            try:
                tls.close()
            except OSError:
                pass
        self.close_connection = True

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = refuse


class ProxyServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def run(cmd, cwd):
    result = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if result.returncode != 0:
        raise HarnessError(f"{' '.join(cmd)} failed: {result.stdout}")


def make_certificates(directory):
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, "leaf.ext"), "w") as ext:
        ext.write(f"subjectAltName=DNS:{ANTHROPIC_HOST}\nbasicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n")
    run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
         "-keyout", "ca.key", "-out", "ca.pem", "-days", "2", "-subj", "/CN=soonest-reset contract test CA",
         "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign"], directory)
    run(["openssl", "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
         "-keyout", "leaf.key", "-out", "leaf.csr", "-subj", f"/CN={ANTHROPIC_HOST}"], directory)
    run(["openssl", "x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
         "-out", "leaf.pem", "-days", "2", "-sha256", "-extfile", "leaf.ext"], directory)
    return os.path.join(directory, "ca.pem"), os.path.join(directory, "leaf.pem"), os.path.join(directory, "leaf.key")


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


ACCOUNTS = [
    # name, priority, weekly reset in, five-hour reset in
    ("a", 10, 72 * HOUR, 1 * HOUR),
    ("b", 10, 24 * HOUR, 4 * HOUR),
    ("c", 10, 48 * HOUR, 2 * HOUR),
    ("z", 0, 1 * HOUR, HOUR // 2),
]


def write_auth_files(auth_dir):
    os.makedirs(auth_dir, exist_ok=True)
    expires = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    refreshed = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for name, priority, _, _ in ACCOUNTS:
        record = {
            "type": "claude",
            "email": f"synthetic-{name}@example.invalid",
            "access_token": f"sk-ant-oat01-contract-synthetic-{name}",
            "refresh_token": f"sk-ant-ort01-contract-synthetic-{name}",
            "expired": expires,
            "last_refresh": refreshed,
            "priority": priority,
        }
        with open(os.path.join(auth_dir, f"claude-synthetic-{name}.json"), "w") as handle:
            json.dump(record, handle, indent=2)


def write_config(path, port, proxy_port, auth_dir, strategy, session_affinity, request_retry, max_retry_credentials):
    text = f"""config-version: 8
server:
  host: "127.0.0.1"
  port: {port}
  discovery:
    enabled: false
  kv-store:
    disabled: true
management:
  allow-remote: false
  secret-key: "{MANAGEMENT_KEY}"
  disable-control-panel: true
  disable-auto-update-panel: true
access:
  api-keys:
    - "{CLIENT_KEY}"
routing:
  strategy: "{strategy}"
  session-affinity: {"true" if session_affinity else "false"}
  retry:
    request-retry: {request_retry}
    max-retry-credentials: {max_retry_credentials}
    max-retry-interval: 0
requests:
  proxy-url: "http://127.0.0.1:{proxy_port}"
oauth:
  auth-dir: "{auth_dir}"
observability:
  logs:
    debug: true
    logging-to-file: false
  usage:
    usage-statistics-enabled: false
"""
    with open(path, "w") as handle:
        handle.write(text)


def set_config_strategy(path, strategy):
    with open(path) as handle:
        text = handle.read()
    updated, count = re.subn(r"(?m)^(\s+strategy:\s*).*$", lambda m: m.group(1) + f'"{strategy}"', text)
    if count != 1:
        raise HarnessError(f"expected one routing strategy line in {path}, found {count}")
    with open(path, "w") as handle:
        handle.write(updated)


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_call(method, url, body=None, headers=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with OPENER.open(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


class Proxy:
    def __init__(self, binary, workdir, port, env):
        self.binary = binary
        self.workdir = workdir
        self.port = port
        self.env = env
        self.process = None
        self.log_path = os.path.join(workdir, "proxy.log")
        self.base = f"http://127.0.0.1:{port}"

    def start(self, config_path):
        self.log_handle = open(self.log_path, "a")
        self.process = subprocess.Popen(
            [self.binary, "--config", config_path, "--local-model", "--no-browser"],
            cwd=self.workdir, env=self.env, stdout=self.log_handle, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True,
        )

    def stop(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=5)
        self.process = None
        self.log_handle.close()

    def exited(self, grace=2):
        """Reports whether the proxy has exited, waiting up to grace seconds for an exit that
        a broken connection may announce."""
        if self.process is None:
            return False
        try:
            self.process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            return False
        return True

    def log_text(self):
        with open(self.log_path, errors="replace") as handle:
            return handle.read()

    def wait_ready(self, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.process.poll() is not None:
                raise HarnessError(f"proxy exited with code {self.process.returncode}; see {self.log_path}")
            try:
                status, body = http_call("GET", self.base + "/v1/models", headers={"Authorization": f"Bearer {CLIENT_KEY}"}, timeout=5)
            except OSError:
                status, body = 0, b""
            if status == 200:
                ids = [item.get("id", "") for item in json.loads(body).get("data", [])]
                claude = [model for model in ids if model.startswith("claude-")]
                if claude:
                    sonnet = [model for model in claude if "sonnet" in model]
                    return (sonnet or claude)[0]
            time.sleep(0.25)
        raise HarnessError(f"proxy did not list Claude models within {timeout}s; see {self.log_path}")

    def cooldowns(self, account):
        """Returns the account's active cooldowns. Raises HarnessError when the listing gives no
        cooldown list for it, such as a missing or null field, so that a reading the proxy did
        not give never passes as no cooldown."""
        status, body = http_call("GET", self.base + "/v8/management/credentials", headers={"Authorization": f"Bearer {MANAGEMENT_KEY}"})
        if status != 200:
            raise HarnessError(f"v8 management credentials returned {status}: {body[:300]!r}")
        for entry in json.loads(body).get("files", []):
            if entry.get("name") == f"claude-synthetic-{account}.json":
                cooling = entry.get("cooldowns")
                if not isinstance(cooling, list):
                    raise HarnessError(f"credential claude-synthetic-{account}.json is listed without a cooldown list: {cooling!r}")
                return cooling
        raise HarnessError(f"credential claude-synthetic-{account}.json is not listed")

    def wait_until_cooled_down(self, account, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self.cooldowns(account):
                return
            time.sleep(0.5)
        raise HarnessError(f"account {account} was still cooling down after {timeout}s")

    def wait_for_log(self, needle, previous_count, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.log_text().count(needle) > previous_count:
                return
            time.sleep(0.2)
        raise HarnessError(f"log line {needle!r} did not appear within {timeout}s; see {self.log_path}")


class Contract:
    def __init__(self, upstream, proxy, model, results, unevaluated):
        self.upstream = upstream
        self.proxy = proxy
        self.model = model
        self.results = results
        self.unevaluated_ids = unevaluated

    def send(self, stream, session=None):
        headers = {"Authorization": f"Bearer {CLIENT_KEY}", "anthropic-version": "2023-06-01"}
        if session:
            headers["X-Session-ID"] = session
        body = {"model": self.model, "max_tokens": 16, "stream": stream,
                "messages": [{"role": "user", "content": f"contract request {uuid.uuid4().hex}"}]}
        mark = self.upstream.mark()
        status, payload = http_call("POST", self.proxy.base + "/v1/messages", body=body, headers=headers)
        complete = status == 200 and (complete_stream(payload) if stream else complete_message(payload))
        return {"status": status, "complete": complete, "stream": stream, "accounts": attempts(self.upstream.since(mark), "message")}

    def count(self):
        headers = {"Authorization": f"Bearer {CLIENT_KEY}", "anthropic-version": "2023-06-01"}
        body = {"model": self.model, "messages": [{"role": "user", "content": f"contract count {uuid.uuid4().hex}"}]}
        mark = self.upstream.mark()
        status, payload = http_call("POST", self.proxy.base + "/v1/messages/count_tokens", body=body, headers=headers)
        return {"status": status, "complete": status == 200 and complete_count(payload), "accounts": attempts(self.upstream.since(mark), "count")}

    def check(self, check_id, name, passed, detail):
        if any(result["id"] == check_id for result in self.results):
            raise HarnessError(f"check id {check_id} is used twice")
        self.record(check_id, name, "pass" if passed else "fail", detail)

    def unevaluated(self, check_id, name, prerequisite):
        """Records a check that could not be evaluated because the check named prerequisite
        failed. It does not pass, its detail starts with "not evaluated:", and the run exits 2
        rather than 1, naming it in harness_error."""
        if any(result["id"] == check_id for result in self.results):
            raise HarnessError(f"check id {check_id} is used twice")
        self.unevaluated_ids.append(check_id)
        self.record(check_id, name, "unevaluated", f"not evaluated: the prerequisite {prerequisite} failed")

    def record(self, check_id, name, outcome, detail):
        stock_failure = STOCK_FAILURES.get(check_id)
        self.results.append({"id": check_id, "check": name, "passed": outcome == "pass", "detail": detail,
                             "stock_expected": "fail" if stock_failure else "pass", "stock_failure_reason": stock_failure})
        label = {"pass": "PASS", "fail": "FAIL", "unevaluated": "SKIP"}[outcome]
        print(f"{label}  {check_id}  {name}: {detail}", flush=True)


ROUND_ROBIN = "stock releases route soonest-reset like round-robin, so the request goes to the next account in rotation, not the soonest reset"

# Checks that a release without the patch fails, with the reason. Every other check passes
# on such a release; a failure there means a broken build or harness, not missing support.
STOCK_FAILURES = {
    "plain.earliest-weekly-reset": ROUND_ROBIN,
    "plain.blocked-account-skipped": ROUND_ROBIN,
    "plain.reload-back-to-soonest-reset": ROUND_ROBIN,
    "affinity.earliest-weekly-reset": ROUND_ROBIN,
    "count-tokens.discovery-kept": ROUND_ROBIN,
    "sparse-429.earliest-weekly-reset": ROUND_ROBIN,
    "sparse-429.last-known-reset": ROUND_ROBIN,
    "sticky-sparse-429.sticky-failover": ROUND_ROBIN,
    "sticky-sparse-429.fresh-sessions-prefer-c": ROUND_ROBIN,
    "sticky-sparse-429.fresh-sessions-follow-resets": ROUND_ROBIN,
    "used-up-tier.lower-tier-takes-request": "stock releases hand the selector only the highest priority tier, so the "
                                             "request spends its one allowed attempt on a used-up top-tier account and gets its 429",
}


def attempts(calls, kind):
    """Returns the account of every upstream call a request made. A call of another kind than
    the request is given as "kind:account", so a check that compares accounts fails on it."""
    return [call["account"] if call["kind"] == kind else f"{call['kind']}:{call['account']}" for call in calls]


def json_object(payload):
    try:
        value = json.loads(payload)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def complete_message(payload):
    """Reports whether a non-stream answer is one whole message with a stop reason."""
    message = json_object(payload)
    return message is not None and message.get("type") == "message" and isinstance(message.get("stop_reason"), str) and message["stop_reason"] != ""


def complete_stream(payload):
    """Reports whether every event of a stream parses, none is an error, a message_delta gives a
    stop reason, and the last event is message_stop."""
    events = []
    for block in payload.decode("utf-8", errors="replace").replace("\r\n", "\n").split("\n\n"):
        data = [line[len("data:"):].strip() for line in block.split("\n") if line.startswith("data:")]
        if not data:
            continue
        event = json_object("\n".join(data))
        if event is None:
            return False
        events.append(event)
    types = [event.get("type") for event in events]
    stopped = any(event.get("type") == "message_delta" and isinstance(event.get("delta"), dict) and event["delta"].get("stop_reason") for event in events)
    return bool(events) and types[-1] == "message_stop" and "error" not in types and stopped


def complete_count(payload):
    answer = json_object(payload)
    return answer is not None and isinstance(answer.get("input_tokens"), int)


def served(responses):
    """Returns the account each request reached, or its upstream attempts joined by ">" when it
    made more than one, so that a check expecting one account per request also fails on an
    extra attempt. Failover checks compare the attempts themselves."""
    return [">".join(response["accounts"]) if response["accounts"] else None for response in responses]


def all_complete(responses):
    return all(response["complete"] for response in responses)


def run_without_affinity(contract, upstream, proxy, config_path):
    discovery = [contract.send(stream) for stream in (False, True, False)]
    first = served(discovery)
    contract.check("plain.discovery", "discovery reaches each top-tier account once", all_complete(discovery) and sorted(first) == ["a", "b", "c"],
                   f"served {first}")

    steady = [contract.send(stream) for stream in (False, True, False, True)]
    contract.check("plain.earliest-weekly-reset", "new requests go to the earliest weekly reset, not the earliest 5-hour reset",
                   all_complete(steady) and served(steady) == ["b"] * 4, f"served {served(steady)}, expected b for all")

    upstream.reject_five_hour("b")
    failover = contract.send(False)
    contract.check("plain.failover-to-next-soonest", "a quota-blocked soonest account fails over to the next soonest in the same request",
                   failover["complete"] and failover["accounts"] == ["b", "c"], f"upstream calls {failover['accounts']}, client status {failover['status']}")
    after = [contract.send(stream) for stream in (True, False)]
    contract.check("plain.blocked-account-skipped", "the blocked account stays skipped while cooling down", all_complete(after) and served(after) == ["c", "c"],
                   f"served {served(after)}")

    reloads = proxy.log_text().count("config successfully reloaded")
    status, body = http_call("PATCH", proxy.base + "/v8/management/config", body={"routing": {"strategy": "round-robin"}},
                             headers={"Authorization": f"Bearer {MANAGEMENT_KEY}"})
    if status != 200:
        raise HarnessError(f"v8 management PATCH returned {status}: {body[:300]!r}")
    proxy.wait_for_log("config successfully reloaded", reloads)
    time.sleep(1.5)
    rotation = [contract.send(stream) for stream in (False, True, False, True)]
    contract.check("plain.round-robin-switch", "v8 management switch to round-robin rotates the available accounts",
                   all_complete(rotation) and set(served(rotation)) == {"a", "c"}, f"served {served(rotation)}")

    reloads = proxy.log_text().count("config successfully reloaded")
    set_config_strategy(config_path, "soonest-reset")
    proxy.wait_for_log("config successfully reloaded", reloads)
    time.sleep(1.5)
    back = [contract.send(stream) for stream in (False, True, False)]
    contract.check("plain.reload-back-to-soonest-reset", "config file hot reload back to soonest-reset routes to the soonest available account",
                   all_complete(back) and served(back) == ["c", "c", "c"], f"served {served(back)}")

    contract.check("plain.lower-tier-unused", "a lower priority tier is never used while the top tier is available",
                   "z" not in [call["account"] for call in upstream.since(0)], "account z received no requests")


def run_with_affinity(contract, upstream):
    discovery = [contract.send(False), contract.send(True), contract.send(False, session="contract-old-session")]
    first = served(discovery)
    bound = first[-1]
    contract.check("affinity.discovery", "with session affinity, discovery reaches each top-tier account once",
                   all_complete(discovery) and sorted(first) == ["a", "b", "c"], f"served {first}")

    steady = [contract.send(stream) for stream in (False, True, False, True)]
    contract.check("affinity.earliest-weekly-reset", "with session affinity, new sessions go to the earliest weekly reset",
                   all_complete(steady) and served(steady) == ["b"] * 4, f"served {served(steady)}, expected b for all")

    kept = [contract.send(True, session="contract-old-session"), contract.send(False, session="contract-old-session")]
    contract.check("affinity.binding-kept", "an existing session binding stays on its account", all_complete(kept) and served(kept) == [bound, bound],
                   f"session bound to {bound} was served by {served(kept)}")
    contract.check("affinity.lower-tier-unused", "with session affinity, a lower priority tier is never used",
                   "z" not in [call["account"] for call in upstream.since(0)], "account z received no requests")


def run_token_counts_first(contract, upstream):
    counts = [contract.count() for _ in range(3)]
    counted = [account for count in counts for account in count["accounts"]]
    messages = [contract.send(stream) for stream in (False, True, False, True, False, True)]
    got = served(messages)
    contract.check("count-tokens.discovery-kept", "token counts before messages leave every top-tier account discoverable",
                   all(count["complete"] and len(count["accounts"]) == 1 for count in counts) and all_complete(messages)
                   and sorted(got[:3]) == ["a", "b", "c"] and got[3:] == ["b", "b", "b"],
                   f"token counts reached {counted}, then messages served {got}, expected a, b and c first and then b")


def run_sparse_rate_limit(contract, upstream, proxy):
    warm = [contract.send(stream) for stream in (False, True, False, True)]
    contract.check("sparse-429.earliest-weekly-reset", "before the sparse 429, new requests go to the earliest weekly reset",
                   all_complete(warm) and served(warm)[3] == "b", f"served {served(warm)}")

    upstream.update("b", sparse_429=True)
    failover = contract.send(False)
    upstream.update("b", sparse_429=False, weekly_reset=int(time.time()) + 60 * HOUR)
    cooling = proxy.cooldowns("b")
    contract.check("sparse-429.failover-and-cooldown", "a Retry-After-only 429 fails over in the same request and cools the account down",
                   failover["complete"] and failover["accounts"] == ["b", "c"] and len(cooling) > 0,
                   f"upstream calls {failover['accounts']}, client status {failover['status']}, cooldowns of b {cooling}")

    proxy.wait_until_cooled_down("b")
    after = [contract.send(stream) for stream in (False, True, False)]
    contract.check("sparse-429.last-known-reset", "after its cooldown, the account is tried by its last known weekly reset and then ranked by the new one",
                   all_complete(after) and served(after) == ["b", "c", "c"],
                   f"served {served(after)}, expected b once (reset 24h) and then c once b reports 60h")


def run_sticky_sparse_rate_limit(contract, upstream, proxy):
    upstream.update("c", weekly_reset=int(time.time()) + 12 * HOUR)
    discovery = [contract.send(False, session="contract-a"), contract.send(True, session="contract-b"), contract.send(False, session="contract-c")]
    contract.check("sticky-sparse-429.discovery", "with session affinity, the earliest-reset account c is discovered last",
                   all_complete(discovery) and served(discovery) == ["a", "b", "c"], f"served {served(discovery)}")

    upstream.update("c", sparse_429=True)
    sticky = contract.send(False, session="contract-c")
    upstream.update("c", sparse_429=False)
    cooling = proxy.cooldowns("c")
    contract.check("sticky-sparse-429.sticky-failover", "a sticky request answered by a Retry-After-only 429 fails over in the same request",
                   sticky["complete"] and sticky["accounts"] == ["c", "b"] and len(cooling) > 0,
                   f"upstream calls {sticky['accounts']}, client status {sticky['status']}, cooldowns of c {cooling}")

    proxy.wait_until_cooled_down("c")
    fresh = [contract.send(True, session="contract-fresh-1"), contract.send(False, session="contract-fresh-2")]
    contract.check("sticky-sparse-429.fresh-sessions-prefer-c", "after its cooldown, fresh sessions prefer c again by the weekly reset its sticky traffic reported",
                   all_complete(fresh) and served(fresh) == ["c", "c"], f"served {served(fresh)}, expected c (12h)")

    upstream.update("c", weekly_reset=int(time.time()) + 60 * HOUR)
    later = [contract.send(False, session="contract-fresh-3"), contract.send(True, session="contract-fresh-4"), contract.send(False, session="contract-fresh-5")]
    contract.check("sticky-sparse-429.fresh-sessions-follow-resets", "fresh sessions then follow the weekly resets the accounts report",
                   all_complete(later) and served(later) == ["c", "b", "b"], f"served {served(later)}, expected c once, then b (24h) once c reports 60h")


def run_used_up_top_tier(contract, upstream, proxy):
    # Successful answers report a used-up window, a and c for 5 hours and b for the week.
    # Nothing cools down then; only the headers say these accounts would refuse.
    for name, window in (("a", "5h"), ("b", "7d"), ("c", "5h")):
        upstream.update(name, used_up=window)
    discovery = [contract.send(stream) for stream in (False, True, False)]
    cooling = {name: proxy.cooldowns(name) for name in ("a", "b", "c")}
    ready = all_complete(discovery) and sorted(served(discovery)) == ["a", "b", "c"] and not any(cooling.values())
    contract.check("used-up-tier.top-tier-used-up-not-cooling",
                   "each top-tier account reports a used-up 5-hour or weekly window in a successful answer and is not cooling down",
                   ready, f"served {served(discovery)}, cooldowns {cooling}")

    name = "with request-retry 0 and max-retry-credentials 1, new requests go to the usable lower tier while every top-tier account is used up"
    if not ready:
        contract.unevaluated("used-up-tier.lower-tier-takes-request", name, "used-up-tier.top-tier-used-up-not-cooling")
        return
    for account in ("a", "b", "c"):
        upstream.update(account, enforce_used_up=True)
    after = [contract.send(stream) for stream in (False, True)]
    contract.check("used-up-tier.lower-tier-takes-request", name,
                   all_complete(after) and served(after) == ["z", "z"],
                   f"upstream calls {[response['accounts'] for response in after]}, client status {[response['status'] for response in after]}, "
                   "expected exactly [z] for each")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--binary", required=True, help="path to the cli-proxy-api binary to test")
    parser.add_argument("--workdir", required=True, help="new or empty disposable directory for this run")
    parser.add_argument("--report", help="write the check results as JSON to this file")
    args = parser.parse_args()
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, interrupt)

    binary = os.path.abspath(args.binary)
    workdir = os.path.abspath(args.workdir)
    upstream = Upstream()
    results = []
    error = None
    code = 2
    try:
        if os.path.exists(workdir) and os.listdir(workdir):
            raise HarnessError(f"{workdir} is not empty")
        os.makedirs(workdir, exist_ok=True)
        code = run_all(binary, workdir, upstream, results)
    except HarnessError as err:
        error = str(err)
    except Exception as err:
        traceback.print_exc()
        error = f"{type(err).__name__}: {err}"
    if error is not None:
        print(f"harness error: {error}", file=sys.stderr)
        code = 2

    if upstream.blocked:
        print(f"note: refused outbound attempts: {sorted(set(upstream.blocked))}", flush=True)
    if upstream.unexpected:
        print(f"note: unexpected upstream requests: {sorted(set(upstream.unexpected))}", flush=True)
    summary = {"binary": binary, "exit_code": code, "harness_error": error, "checks": results,
               "refused_outbound": sorted(set(upstream.blocked)), "unexpected_upstream": sorted(set(upstream.unexpected))}
    if args.report:
        with open(args.report, "w") as handle:
            json.dump(summary, handle, indent=2)
    passed = sum(1 for result in results if result["passed"])
    print(f"result: {passed}/{len(results)} checks passed, exit {code}", flush=True)
    return code


def run_all(binary, workdir, upstream, results):
    """Runs every scenario and returns 0 or 1. Raises on a harness or setup error, or when a
    failed prerequisite left a check unevaluated, after stopping the proxy."""
    unevaluated = []
    for name, _, weekly_in, five_hour_in in ACCOUNTS:
        upstream.add(name, f"sk-ant-oat01-contract-synthetic-{name}", weekly_in, five_hour_in)

    proxy_server = None
    proxy = None
    try:
        ca_file, leaf_file, leaf_key = make_certificates(os.path.join(workdir, "certs"))
        tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_context.load_cert_chain(leaf_file, leaf_key)
        tls_context.set_alpn_protocols(["http/1.1"])
        proxy_server = ProxyServer(("127.0.0.1", 0), ProxyHandler)
        proxy_server.upstream = upstream
        proxy_server.tls_context = tls_context
        proxy_port = proxy_server.server_address[1]
        threading.Thread(target=proxy_server.serve_forever, daemon=True).start()

        empty_cert_dir = os.path.join(workdir, "certs", "empty")
        home = os.path.join(workdir, "home")
        os.makedirs(empty_cert_dir, exist_ok=True)
        os.makedirs(home, exist_ok=True)
        proxy_url = f"http://127.0.0.1:{proxy_port}"
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": home,
            "TZ": "UTC",
            "LANG": "C.UTF-8",
            "SSL_CERT_FILE": ca_file,
            "SSL_CERT_DIR": empty_cert_dir,
            "HTTP_PROXY": proxy_url,
            "HTTPS_PROXY": proxy_url,
            "ALL_PROXY": proxy_url,
            "NO_PROXY": "127.0.0.1,localhost",
        }

        runs = (
            # label, folder, session affinity, request-retry, max-retry-credentials, scenario
            ("without session affinity", "plain", False, 1, 0, lambda c, u, p, cfg: run_without_affinity(c, u, p, cfg)),
            ("with session affinity", "affinity", True, 1, 0, lambda c, u, p, cfg: run_with_affinity(c, u)),
            ("with token counts before messages", "count-tokens", False, 1, 0, lambda c, u, p, cfg: run_token_counts_first(c, u)),
            ("with a Retry-After-only 429", "sparse-429", False, 1, 0, lambda c, u, p, cfg: run_sparse_rate_limit(c, u, p)),
            ("with session affinity and a sticky Retry-After-only 429", "sticky-sparse-429", True, 1, 0, lambda c, u, p, cfg: run_sticky_sparse_rate_limit(c, u, p)),
            ("with a used-up top tier and one allowed attempt", "used-up-tier", False, 0, 1, lambda c, u, p, cfg: run_used_up_top_tier(c, u, p)),
        )
        for label, folder, affinity, request_retry, max_retry_credentials, scenario in runs:
            print(f"== run {label}", flush=True)
            run_dir = os.path.join(workdir, folder)
            auth_dir = os.path.join(run_dir, "auths")
            os.makedirs(run_dir)
            write_auth_files(auth_dir)
            config_path = os.path.join(run_dir, "config.yaml")
            port = free_port()
            write_config(config_path, port, proxy_port, auth_dir, "soonest-reset", affinity, request_retry, max_retry_credentials)
            upstream.reset_state()
            proxy = Proxy(binary, run_dir, port, env)
            proxy.start(config_path)
            model = proxy.wait_ready()
            contract = Contract(upstream, proxy, model, results, unevaluated)
            try:
                scenario(contract, upstream, proxy, config_path)
            except Exception as err:
                if proxy.exited():
                    raise HarnessError(f"proxy exited with code {proxy.process.returncode} during the run {label}; see {proxy.log_path}") from err
                raise
            proxy.stop()
            proxy = None
        if unevaluated:
            raise HarnessError(f"a prerequisite failed, so these checks were not evaluated: {', '.join(unevaluated)}")
        return 0 if all(result["passed"] for result in results) else 1
    finally:
        if proxy is not None:
            proxy.stop()
        if proxy_server is not None:
            proxy_server.shutdown()
            proxy_server.server_close()


if __name__ == "__main__":
    sys.exit(main())
