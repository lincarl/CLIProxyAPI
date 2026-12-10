import contextlib
import errno
import fcntl
import hashlib
import io
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_candidate as bc  # noqa: E402
import netcheck  # noqa: E402

FAKE_DOCKER = r'''#!/usr/bin/env python3
import gzip, hashlib, io, json, os, sys, tarfile

args = sys.argv[1:]
here = os.path.dirname(os.path.realpath(__file__))
config_path = os.path.join(os.environ.get("DOCKER_CONFIG", "/nonexistent"), "config.json")
with open(os.path.join(here, "calls.jsonl"), "a") as log:
    log.write(json.dumps({"args": args, "env": dict(os.environ),
                          "config": open(config_path).read() if os.path.exists(config_path) else None}) + "\n")
scenario = json.load(open(os.path.join(here, "scenario.json")))
state_path = os.path.join(here, "state.json")
state = json.load(open(state_path)) if os.path.exists(state_path) else {"images": {}, "runs": {}, "tests": {}, "dests": {},
                                                                          "go_test_runs": []}


def save_state():
    json.dump(state, open(state_path, "w"))


def opt(name):
    return [args[i + 1] for i, a in enumerate(args) if a == name] + [a.split("=", 1)[1] for a in args if a.startswith(name + "=")]


def build_arg(key):
    for value in opt("--build-arg"):
        if value.startswith(key + "="):
            return value.split("=", 1)[1]
    sys.exit("missing build arg " + key)


def write(path, data):
    with open(path, "wb") as handle:
        handle.write(data if isinstance(data, bytes) else data.encode())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def descriptor(media_type, data):
    return {"mediaType": media_type, "digest": "sha256:" + sha(data), "size": len(data)}


def layer_tar(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, kind, data, mode in entries:
            info = tarfile.TarInfo(name)
            info.mode = mode
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif kind == "link":
                info.type, info.linkname = tarfile.SYMTYPE, data
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def image(tag):
    """The image ID docker image inspect reports and the files docker save writes, in the layout of
    Docker 25+ with the classic image store, or with the containerd store for variant containerd."""
    variant = scenario.get("save", "")
    binary, config_example = bytes.fromhex(state["images"][tag]["binary"]), bytes.fromhex(state["images"][tag]["config"])
    if variant == "tamper":
        binary += b"tampered"
    layers = [layer_tar([("etc", "dir", None, 0o755), ("etc/os-release", "file", b"ID=debian\n", 0o644)]),
              layer_tar([("CLIProxyAPI", "dir", None, 0o755), ("CLIProxyAPI/CLIProxyAPI", "file", binary, 0o755),
                         ("CLIProxyAPI/config.example.yaml", "file", config_example, 0o644)])]
    if variant == "whiteout":
        layers.append(layer_tar([("CLIProxyAPI/.wh.CLIProxyAPI", "file", b"", 0o644)]))
    if variant == "symlink":
        layers.append(layer_tar([("CLIProxyAPI/CLIProxyAPI", "link", "/bin/sh", 0o777)]))
    diff_ids = ["sha256:" + sha(layer) for layer in layers]
    if variant == "diff-id":
        diff_ids[1] = "sha256:" + sha(b"another layer")
    containerd = variant == "containerd"
    blobs = [gzip.compress(layer, mtime=0) for layer in layers] if containerd else layers
    layer_type = "application/vnd.oci.image.layer.v1.tar" + ("+gzip" if containerd else "")
    config = json.dumps({"architecture": "amd64", "os": "linux", "rootfs": {"type": "layers", "diff_ids": diff_ids},
                         "config": {"Cmd": ["./CLIProxyAPI"], "WorkingDir": "/CLIProxyAPI", "Env": ["PATH=/usr/local/bin:/usr/bin:/bin"]}}).encode()
    manifest = json.dumps({"schemaVersion": 2, "mediaType": OCI_MANIFEST,
                           "config": descriptor("application/vnd.oci.image.config.v1+json", config),
                           "layers": [descriptor(layer_type, blob) for blob in blobs]}).encode()
    files = {"blobs/sha256/" + sha(blob): blob for blob in [config, manifest] + blobs}
    top, image_id = descriptor(OCI_MANIFEST, manifest), "sha256:" + sha(config)
    if containerd:
        index = json.dumps({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [
            dict(descriptor(OCI_MANIFEST, manifest), platform={"architecture": "amd64", "os": "linux"})]}).encode()
        files["blobs/sha256/" + sha(index)] = index
        top = descriptor(OCI_INDEX, index)
        image_id = top["digest"]
    name = "docker.io/library/" + ("another:image" if variant == "other-tag" else tag)
    top["annotations"] = {"io.containerd.image.name": name, "org.opencontainers.image.ref.name": name.rsplit(":", 1)[1]}
    legacy_layers = ["blobs/sha256/" + sha(blob) for blob in blobs]
    if variant == "layer-order":
        legacy_layers.reverse()
    files.update({"oci-layout": json.dumps({"imageLayoutVersion": "1.0.0"}).encode(),
                  "index.json": json.dumps({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [top]}).encode(),
                  "manifest.json": json.dumps([{"Config": "blobs/sha256/" + sha(config), "RepoTags": [tag],
                                                "Layers": legacy_layers}]).encode()})
    if variant == "swapped-config":
        files["blobs/sha256/" + sha(config)] = config.replace(b"PATH=/usr/local/bin", b"PATH=/tmp/evil1/bin")
    if variant == "other-id":
        image_id = "sha256:" + sha(b"another image")
    return image_id, files


ELF = b"\x7fELF\x02\x01\x01" + bytes(9) + b"\x02\x00\x3e\x00"
if args[:3] == ["buildx", "imagetools", "inspect"]:
    print(json.dumps({"mediaType": "application/vnd.oci.image.index.v1+json",
                      "digest": "sha256:" + hashlib.sha256(args[-1].encode()).hexdigest(), "size": 1}))
elif args[:2] == ["buildx", "build"] and opt("--target") == ["checked"]:
    lane = scenario.get(os.path.basename(args[-1]), {})
    for required in ("main.go", "config.example.yaml"):
        if not os.path.isfile(os.path.join(args[-1], "src", required)):
            sys.exit("lane context lacks src/" + required)
    dest = [o for o in opt("--output") if o.startswith("type=local,dest=")][0].split("=", 2)[2]
    state["dests"][os.path.basename(args[-1])] = dest
    save_state()
    for folder in ("build", "tested", "evidence", "contract"):
        os.makedirs(os.path.join(dest, folder))
    write(os.path.join(dest, "build", "gofmt.exit"), "0\n")
    if lane.get("gofmt_log_link"):
        os.symlink(lane["gofmt_log_link"], os.path.join(dest, "build", "gofmt.log"))
    else:
        write(os.path.join(dest, "build", "gofmt.log"), "".join(f + "\n" for f in lane.get("gofmt", [])))
    write(os.path.join(dest, "build", "build.exit"), "0\n")
    write(os.path.join(dest, "build", "build.log"), "")
    binary = ELF + (build_arg("COMMIT") + build_arg("BUILD_DATE")).encode()
    contract = open(os.path.join(args[-1], "contract.py"), "rb").read()
    sealed = {"CLIProxyAPI": sha(binary), "contract.py": sha(contract if lane.get("seal") != "other-contract" else b"other")}
    after = dict(sealed, CLIProxyAPI=sha(binary + b"x")) if lane.get("seal") == "changed-during-contract" else sealed
    write(os.path.join(dest, "tested", "CLIProxyAPI"), binary + (b"x" if lane.get("seal") == "binary-swapped" else b""))
    write(os.path.join(dest, "tested", "contract.py"), contract)
    write(os.path.join(dest, "tested", "sealed.sha256"), "".join(f"{v}  {k}\n" for k, v in sealed.items()))
    write(os.path.join(dest, "evidence", "after.sha256"), "".join(f"{v}  {k}\n" for k, v in after.items()))
    write(os.path.join(dest, "contract", "contract.exit"), "%d\n" % lane.get("contract_exit", 0))
    write(os.path.join(dest, "contract", "contract.log"), "")
    if lane.get("report_fifo"):
        os.mkfifo(os.path.join(dest, "contract", "contract.json"))
    elif lane.get("report") is not None:
        write(os.path.join(dest, "contract", "contract.json"), json.dumps(lane["report"]))
elif args[:2] == ["buildx", "build"] and opt("--target") == ["tests"]:
    state["tests"][opt("--tag")[0]] = os.path.basename(args[-1])
    save_state()
elif args[:2] == ["buildx", "build"]:
    ctx = args[-1]
    tag = opt("--tag")[0]
    state["images"][tag] = {"binary": open(os.path.join(ctx, "CLIProxyAPI"), "rb").read().hex(),
                            "config": open(os.path.join(ctx, "config.example.yaml"), "rb").read().hex()}
    save_state()
elif args[:2] == ["network", "inspect"]:
    network = scenario.get("network", {"Name": args[-1], "Driver": "bridge", "Internal": True, "EnableIPv6": False,
                                       "Options": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}, "Containers": {}})
    if network is None:
        sys.exit("Error response from daemon: network " + args[-1] + " not found")
    print(json.dumps(network))
elif args[0] == "run":
    image = args[args.index("--log-driver") + 2]
    lane = scenario.get(state["tests"][image], {})
    if args[args.index(image) + 1:] != ["/bin/sh", "/tools/lane.sh", "go-test"]:
        sys.exit("fake docker: unexpected test container command")
    probe = lane.get("probe", {"isolated": True, "problems": []})
    sys.stderr.write(json.dumps(probe) + "\n")
    if not probe["isolated"] or lane.get("probe_exit"):
        sys.exit(lane.get("probe_exit", 97))
    if lane.get("swap_binary_during_tests"):
        binary = os.path.join(state["dests"][state["tests"][image]], "tested", "CLIProxyAPI")
        write(binary, open(binary, "rb").read() + b"swapped")
    runs = state["runs"].get(image, 0)
    state["runs"][image] = runs + 1
    state["go_test_runs"].append(args[args.index("--name") + 1])
    save_state()
    sys.stdout.write(lane.get("go_test_log" if runs == 0 else "retry_go_test_log", ""))
    sys.exit(lane.get("go_test", 0) if runs == 0 else lane["retry_go_test"])
elif args[:2] == ["image", "inspect"]:
    tag = args[-1]
    if tag not in state["images"]:
        sys.exit("Error: No such image: " + tag)
    print(json.dumps([{"Id": image(tag)[0], "Os": "linux", "Architecture": scenario.get("image_architecture", "amd64"),
                       "RepoTags": [tag]}]))
elif args[:2] == ["image", "rm"]:
    state["images"].pop(args[-1], None)
    state["tests"].pop(args[-1], None)
    save_state()
elif args[0] == "rm":
    pass
elif args[0] == "save":
    with tarfile.open(opt("-o")[0], mode="w") as tar:
        for name, data in image(args[-1])[1].items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
else:
    sys.exit("fake docker: unsupported " + " ".join(args))
'''

DOCKERFILE = b"FROM debian:bookworm\n"
CONTRACT = b"print('fixture contract')\n"
ROUND_ROBIN = "stock releases route soonest-reset like round-robin"
# (id, name, reason a release without the patch fails it), as the contract reports them.
CHECKS = (("plain.discovery", "discovery reaches each top-tier account once", None),
          ("plain.earliest-weekly-reset", "new requests go to the earliest weekly reset, not the earliest 5-hour reset", ROUND_ROBIN),
          ("plain.lower-tier-unused", "a lower priority tier is never used while the top tier is available", None),
          ("affinity.earliest-weekly-reset", "with session affinity, new sessions go to the earliest weekly reset", ROUND_ROBIN),
          ("used-up-tier.lower-tier-takes-request", "new requests go to the usable lower tier while the top tier is used up",
           "stock releases spend the one allowed attempt on the used-up top tier"))
STOCK_FAILURES = tuple(check_id for check_id, _, reason in CHECKS if reason)


def report(failed=(), drop=(), exit_code=None, unexpected=(), binary="/opt/tested/CLIProxyAPI"):
    checks = [{"id": check_id, "check": name, "passed": check_id not in failed, "detail": "fixture",
               "stock_expected": "fail" if reason else "pass", "stock_failure_reason": reason}
              for check_id, name, reason in CHECKS if check_id not in drop]
    code = exit_code if exit_code is not None else (1 if failed else 0)
    return {"binary": binary, "exit_code": code, "harness_error": "fixture harness error" if code == 2 else None,
            "checks": checks, "refused_outbound": ["CONNECT updates.example.invalid:443"], "unexpected_upstream": list(unexpected)}


def with_check(base, index, **change):
    changed = json.loads(json.dumps(base))
    changed["checks"][index].update(change)
    return changed


STOCK = {"contract_exit": 1, "report": report(failed=STOCK_FAILURES)}
PATCHED = {"contract_exit": 0, "report": report()}

MODULE = "github.com/router-for-me/CLIProxyAPI/v8"
TESTDATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata")
TUNNEL_TEST = "TestServerWebsocketTunnel_EndToEndAndTenantIsolation"
AISTUDIO_TEST = "TestAIStudioExecutorClaudeMalformedFunctionCallCancelAfterErrorRecordsConductorFailure"
V8_1_20 = "8aaf875c8dddf577d47f57b01206bdffa255ddbb"
# The blobs of the flaky tests and the code they exercise at official v8.1.20.
V8_1_20_SOURCES = {"internal/api/server_tunnel_test.go": "91c25164c6786f8298ea76be1e7865bbad3d4138",
                   "internal/wstunnel/handler.go": "e74129591cdc1869fe226448e4cf67403b7fd420",
                   "internal/runtime/executor/aistudio_executor_test.go": "5334a6e2b0d922698033eceb723e26f5f0b4631b",
                   "internal/runtime/executor/gemini_executor_test.go": "421864fbb6f0273931f22372052a9ea7c203b995"}


def testdata(name):
    """go test -json output captured from Go 1.26.10. tunnel-flake and aistudio-flake are failing
    runs of unchanged v8.1.20; toy-* come from a package with the same module path, test name and
    failure line, with a second test that crashes or prints extra output."""
    with open(os.path.join(TESTDATA, name)) as handle:
        return handle.read()


def go_test_log(package, test, output):
    events = [{"Action": "start", "Package": package}, {"Action": "run", "Package": package, "Test": test},
              {"Action": "output", "Package": package, "Test": test, "Output": f"=== RUN   {test}\n"},
              {"Action": "output", "Package": package, "Test": test, "Output": output},
              {"Action": "output", "Package": package, "Test": test, "Output": f"--- FAIL: {test} (0.01s)\n"},
              {"Action": "fail", "Package": package, "Test": test},
              {"Action": "output", "Package": package, "Output": "FAIL\n"},
              {"Action": "output", "Package": package, "Output": f"FAIL\t{package}\t0.100s\n"},
              {"Action": "fail", "Package": package}]
    return "".join(json.dumps(event) + "\n" for event in events)


class Hang(BaseException):
    pass


@contextlib.contextmanager
def deadline(seconds):
    def expire(signum, frame):
        raise Hang(f"still running after {seconds}s")

    previous = signal.signal(signal.SIGALRM, expire)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


class Fixture:
    def __init__(self, root, host_secret):
        os.makedirs(root)
        self.env = {"PATH": os.environ["PATH"], "HOME": root, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                    "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
                    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}
        self.work = os.path.join(root, "work")
        self.upstream = os.path.join(root, "upstream.git")
        self.fork = os.path.join(root, "fork.git")
        self.sha = {}
        self.git("init", "-q", "-b", "main", self.work, cwd=root)
        self.commit("upstream base", {"go.mod": "module fixture\n", "main.go": "package main\n\nfunc main() {\n\tprintln(\"stock\")\n}\n",
                                      "Dockerfile": DOCKERFILE, "config.example.yaml": "port: 8317\n", "other.txt": "1\n"})
        self.tag("v1.0.0")
        self.commit("upstream next", {"other.txt": "2\n"})
        self.tag("v1.1.0", annotated=True)
        self.commit("upstream conflicting", {"main.go": "package main\n\nfunc main() {\n\tprintln(\"upstream\")\n}\n"})
        self.tag("v1.2.0")
        self.commit("upstream attributes", {"docs/.gitattributes": "*.go export-ignore\n"})
        self.tag("v1.3.0")

        self.branch("union", "v1.0.0")
        self.commit("add contract and attributes", {"fork/soonest-reset/contract.py": CONTRACT, ".gitattributes": "* merge=union\n"})
        self.sha["union"] = self.commit("patch main", {"main.go": "package main\n\nfunc main() {\n\tprintln(\"patched\")\n}\n"})

        self.branch("linked-contract", "v1.0.0")
        self.sha["linked-contract"] = self.commit("link contract", {"fork/soonest-reset/contract.py": ("link", "../../main.go")})

        self.branch("linked-config", "v1.0.0")
        self.sha["linked-config"] = self.commit("add contract and link config", {
            "fork/soonest-reset/contract.py": CONTRACT, "config.example.yaml": ("link", host_secret)})

        self.branch("soonest-reset", "v1.0.0")
        self.sha["p1"] = self.commit("add contract", {"fork/soonest-reset/contract.py": CONTRACT})
        self.sha["p2"] = self.commit("patch main", {"main.go": "package main\n\nfunc main() {\n\tprintln(\"patched\")\n}\n"})
        self.sha["patch"] = self.sha["p2"]

        self.branch("no-contract", "v1.0.0")
        self.sha["no-contract"] = self.commit("patch without contract", {"main.go": "package main\n"})

        self.branch("on-v1.1.0", "v1.1.0")
        self.sha["on-v1.1.0"] = self.commit("add contract on v1.1.0", {"fork/soonest-reset/contract.py": CONTRACT})

        self.branch("nonlinear", "soonest-reset")
        self.git("merge", "-q", "--no-ff", "-m", "merge upstream", "v1.1.0")
        self.sha["nonlinear"] = self.rev("HEAD")

        self.git("init", "-q", "--bare", self.upstream, cwd=root)
        self.git("push", "-q", self.upstream, "refs/tags/*:refs/tags/*")
        self.git("init", "-q", "--bare", self.fork, cwd=root)
        self.git("push", "-q", self.fork, "refs/heads/*:refs/heads/*")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.work, env=self.env, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout.strip()

    def rev(self, ref):
        return self.git("rev-parse", ref + "^{commit}")

    def commit(self, message, files):
        for path, content in files.items():
            full = os.path.join(self.work, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            if os.path.lexists(full):
                os.remove(full)
            if isinstance(content, tuple):
                os.symlink(content[1], full)
            else:
                with open(full, "wb") as handle:
                    handle.write(content if isinstance(content, bytes) else content.encode())
            self.git("add", path)
        self.git("commit", "-q", "-m", message)
        return self.rev("HEAD")

    def tag(self, name, annotated=False):
        self.git("tag", *(["-a", "-m", name] if annotated else []), name)
        self.sha[name] = self.rev(name)

    def branch(self, name, start):
        self.git("checkout", "-q", "-b", name, start)


class BuilderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.host_secret = os.path.join(cls.tmp.name, "host-secret.txt")
        with open(cls.host_secret, "w") as handle:
            handle.write("host-secret-value\n")
        cls.fx = Fixture(os.path.join(cls.tmp.name, "fixture"), cls.host_secret)
        cls.bin = os.path.join(cls.tmp.name, "bin")
        cls.lock_dir = os.path.join(cls.tmp.name, "lock")
        os.makedirs(cls.bin)
        with open(os.path.join(cls.bin, "docker"), "w") as handle:
            handle.write(FAKE_DOCKER)
        os.chmod(os.path.join(cls.bin, "docker"), 0o755)
        cls.count = 0

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def output(self, mode=0o700):
        BuilderTest.count += 1
        path = os.path.join(self.tmp.name, "out-%d" % self.count)
        os.mkdir(path)
        os.chmod(path, mode)
        return path

    def argv(self, output, **override):
        fx = self.fx
        values = {"tag": "v1.1.0", "upstream-commit": fx.sha["v1.1.0"], "patch-base-tag": "v1.0.0",
                  "patch-base-commit": fx.sha["v1.0.0"], "patch-ref": "refs/heads/soonest-reset",
                  "patch-tip": fx.sha["patch"], "output": output}
        values.update({key.replace("_", "-"): value for key, value in override.items()})
        return [item for key, value in values.items() for item in ("--" + key, value)]

    def build(self, output, scenario=None, extra_env=None, dockerfile_sha256=hashlib.sha256(DOCKERFILE).hexdigest(),
              flakes=(), **override):
        scenario = scenario if scenario is not None else {"stock": STOCK, "patched": PATCHED}
        calls = os.path.join(self.bin, "calls.jsonl")
        for leftover in (calls, os.path.join(self.bin, "state.json")):
            if os.path.exists(leftover):
                os.remove(leftover)
        with open(os.path.join(self.bin, "scenario.json"), "w") as handle:
            json.dump(scenario, handle)
        with mock.patch.object(bc, "OFFICIAL_URL", "file://" + self.fx.upstream), \
                mock.patch.object(bc, "LOCK_DIR", self.lock_dir), \
                mock.patch.object(bc, "SAFE_PATH", self.bin + os.pathsep + bc.SAFE_PATH), \
                mock.patch.object(bc, "FORK_URL", "file://" + self.fx.fork), \
                mock.patch.object(bc, "UPSTREAM_DOCKERFILE_SHA256", dockerfile_sha256), \
                mock.patch.object(bc, "KNOWN_FLAKES", flakes), \
                mock.patch.dict(os.environ, extra_env or {}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = bc.main(self.argv(output, **override))
        state_path = os.path.join(self.bin, "state.json")
        self.state = json.load(open(state_path)) if os.path.exists(state_path) else {"go_test_runs": []}
        self.calls = []
        if os.path.exists(calls):
            with open(calls) as handle:
                self.calls = [json.loads(line) for line in handle]
        docker = [call["args"] for call in self.calls]
        result_path = os.path.join(output, "result.json")
        result = json.load(open(result_path)) if os.path.exists(result_path) else None
        return code, result, docker, err.getvalue()

    def lane_builds(self, docker):
        return [os.path.basename(call[-1]) for call in docker if call[:2] == ["buildx", "build"] and "checked" in call]

    def go_test_runs(self, label):
        """How many test containers with this label got past the network check and ran go test."""
        return sum(1 for name in self.state["go_test_runs"] if name.startswith(f"cliproxyapi-weekly-{label}-"))

    def assert_status(self, code, result, status):
        self.assertEqual(result["status"], status, result)
        self.assertEqual(code, bc.EXIT_CODES[status])
        self.assertEqual(result["exit_code"], code)

    def test_rejects_malformed_arguments_without_writing(self):
        fx = self.fx
        cases = {
            "prerelease tag": {"tag": "v1.1.0-rc1"},
            "short SHA": {"upstream_commit": fx.sha["v1.1.0"][:12]},
            "tag ref as patch ref": {"patch_ref": "refs/tags/v1.0.0"},
            "ref git refuses": {"patch_ref": "refs/heads/a..b"},
            "one tag pinned to two commits": {"upstream_commit": fx.sha["v1.0.0"], "patch_base_tag": "v1.1.0",
                                              "patch_base_commit": fx.sha["v1.1.0"], "patch_ref": "refs/heads/on-v1.1.0",
                                              "patch_tip": fx.sha["on-v1.1.0"]},
        }
        for name, override in cases.items():
            with self.subTest(name):
                out = self.output()
                code, result, docker, _ = self.build(out, **override)
                self.assertEqual(code, 2)
                self.assertEqual(os.listdir(out), [])
                self.assertEqual(docker, [])

    def test_rejects_unsafe_output_directories(self):
        nonempty = self.output()
        open(os.path.join(nonempty, "left-over"), "w").close()
        link = os.path.join(self.tmp.name, "out-link")
        os.symlink(self.output(), link)
        linked_parent = os.path.join(self.tmp.name, "parent-link")
        os.symlink(self.tmp.name, linked_parent)
        under_link = os.path.join(linked_parent, os.path.basename(self.output()))
        for name, out in {"missing": os.path.join(self.tmp.name, "missing"), "not empty": nonempty,
                          "group readable": self.output(0o750), "owner cannot write": self.output(0o500),
                          "symlink": link, "symlinked parent": under_link}.items():
            with self.subTest(name):
                before = sorted(os.listdir(out)) if os.path.isdir(out) else None
                code, _, docker, err = self.build(out)
                self.assertEqual(code, 2)
                self.assertIn("output", err)
                self.assertEqual(docker, [])
                if before is not None:
                    self.assertEqual(sorted(os.listdir(out)), before)

    def test_refuses_refs_that_do_not_match_the_given_commits(self):
        fx = self.fx
        cases = {
            "upstream tag at another commit": ({"upstream_commit": fx.sha["v1.0.0"]}, "v1.1.0"),
            "tag missing upstream": ({"tag": "v9.9.9"}, "v9.9.9"),
            "patch base tag at another commit": ({"patch_base_commit": fx.sha["v1.1.0"]}, "v1.0.0"),
            "moved patch ref": ({"patch_tip": fx.sha["p1"]}, "refs/heads/soonest-reset"),
            "patch ref missing on the fork": ({"patch_ref": "refs/heads/absent"}, "refs/heads/absent"),
            "merge in the patch series": ({"patch_ref": "refs/heads/nonlinear", "patch_tip": fx.sha["nonlinear"]}, "linear"),
            "series not based on the base commit": ({"patch_ref": "refs/heads/on-v1.1.0", "patch_tip": fx.sha["on-v1.1.0"]}, "v1.0.0"),
            "tag older than the patch base": ({"tag": "v1.0.0", "upstream_commit": fx.sha["v1.0.0"], "patch_base_tag": "v1.1.0",
                                               "patch_base_commit": fx.sha["v1.1.0"], "patch_ref": "refs/heads/on-v1.1.0",
                                               "patch_tip": fx.sha["on-v1.1.0"]}, "older"),
            "contract missing at the tip": ({"patch_ref": "refs/heads/no-contract", "patch_tip": fx.sha["no-contract"]}, bc.CONTRACT_PATH),
        }
        for name, (override, needle) in cases.items():
            with self.subTest(name):
                code, result, docker, _ = self.build(self.output(), **override)
                self.assert_status(code, result, "refused")
                self.assertIn(needle, result["reason"])
                self.assertEqual(docker, [])

    def test_refuses_when_upstream_packaging_changed(self):
        code, result, docker, _ = self.build(self.output(), dockerfile_sha256="0" * 64)
        self.assert_status(code, result, "refused")
        self.assertIn("Dockerfile", result["reason"])
        self.assertEqual(docker, [])

    def test_refuses_git_attributes_that_change_the_source_or_the_replay(self):
        fx = self.fx
        cases = {
            "merge driver in the patch series": {"tag": "v1.2.0", "upstream_commit": fx.sha["v1.2.0"],
                                                 "patch_ref": "refs/heads/union", "patch_tip": fx.sha["union"]},
            "export rule in the release": {"tag": "v1.3.0", "upstream_commit": fx.sha["v1.3.0"]},
        }
        for name, override in cases.items():
            with self.subTest(name):
                code, result, docker, _ = self.build(self.output(), **override)
                self.assert_status(code, result, "refused")
                self.assertIn(".gitattributes", result["reason"])
                self.assertEqual(self.lane_builds(docker), [])

    def test_reads_contract_and_config_only_from_regular_git_files(self):
        fx = self.fx
        cases = {
            "contract is a symlink": ({"patch_ref": "refs/heads/linked-contract", "patch_tip": fx.sha["linked-contract"]}, []),
            "config example is a symlink to a host file": (
                {"patch_ref": "refs/heads/linked-config", "patch_tip": fx.sha["linked-config"]}, ["stock"]),
        }
        for name, (override, lanes) in cases.items():
            with self.subTest(name):
                out = self.output()
                code, result, docker, _ = self.build(out, **override)
                self.assert_status(code, result, "refused")
                self.assertIn("symlink", result["reason"])
                self.assertEqual(self.lane_builds(docker), lanes)
                self.assertFalse(os.path.exists(os.path.join(out, "receipt.json")))

    def test_lane_results_are_read_without_following_links_or_blocking(self):
        cases = {
            "gofmt log links to a host file": dict(STOCK, gofmt_log_link=self.host_secret),
            "contract report is a FIFO": dict(STOCK, report_fifo=True),
        }
        for name, stock in cases.items():
            with self.subTest(name):
                out = self.output()
                with deadline(60):
                    code, result, _, _ = self.build(out, {"stock": stock, "patched": PATCHED})
                self.assert_status(code, result, "error")
                self.assertIn("not a regular file", result["reason"])
                self.assertNotIn("host-secret-value", json.dumps(result))

    def test_go_test_runs_only_on_a_proven_isolated_network(self):
        isolated = {"Name": "cliproxyapi-weekly-tests", "Driver": "bridge", "Internal": True, "EnableIPv6": False,
                    "Options": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}, "Containers": {}}
        cases = {
            "network missing": ({"network": None}, "no network"),
            "network not internal": ({"network": dict(isolated, Internal=False)}, "not internal"),
            "host keeps an address on the network": ({"network": dict(isolated, Options={})}, "gateway mode"),
            "another container is attached": ({"network": dict(isolated, Containers={"abc": {"Name": "db"}})}, "attached"),
            "the container can still get out": ({"stock": dict(STOCK, probe={"isolated": False, "problems": ["reached 1.1.1.1:443"]})},
                                                 "reached 1.1.1.1:443"),
            "the check failed despite an isolated report": ({"stock": dict(STOCK, probe_exit=97)}, "exited 97"),
        }
        for name, (scenario, needle) in cases.items():
            with self.subTest(name):
                code, result, docker, _ = self.build(self.output(), dict({"stock": STOCK, "patched": PATCHED}, **scenario))
                self.assert_status(code, result, "error")
                self.assertIn(needle, result["reason"])
                self.assertEqual(self.go_test_runs("go-test"), 0)

    def test_lane_must_show_the_contract_ran_the_exported_binary_unchanged(self):
        cases = {
            "exported binary is not the sealed one": "binary-swapped",
            "binary changed while the contract ran": "changed-during-contract",
            "lane sealed another contract": "other-contract",
        }
        for name, seal in cases.items():
            with self.subTest(name):
                code, result, docker, _ = self.build(self.output(), {"stock": STOCK, "patched": dict(PATCHED, seal=seal)})
                self.assert_status(code, result, "error")
                self.assertEqual(result["stage"], "patched")
                self.assertFalse(any("--load" in call and "--target" not in call for call in docker))

    def test_stock_meeting_the_contract_builds_nothing_patched(self):
        out = self.output()
        code, result, docker, _ = self.build(out, {"stock": {"contract_exit": 0, "report": report()}, "patched": PATCHED})
        self.assert_status(code, result, "stock-passes")
        self.assertEqual(self.lane_builds(docker), ["stock"])
        self.assertFalse(os.path.exists(os.path.join(out, "receipt.json")))

    def test_stock_contract_failures_must_all_be_expected_without_the_patch(self):
        without_ids = report(failed=STOCK_FAILURES)
        for check in without_ids["checks"]:
            del check["id"], check["stock_expected"], check["stock_failure_reason"]
        without_harness_field = report(failed=STOCK_FAILURES)
        del without_harness_field["harness_error"]
        cases = {
            "go test fails": dict(STOCK, go_test=1),
            "contract harness error after the checks": dict(STOCK, contract_exit=2, report=report(failed=STOCK_FAILURES, exit_code=2)),
            "unexpected upstream requests": dict(STOCK, report=report(failed=STOCK_FAILURES, unexpected=("POST /v1/complete",))),
            "a check expected to pass fails": dict(STOCK, report=report(failed=STOCK_FAILURES + ("plain.lower-tier-unused",))),
            "report names another binary": dict(STOCK, report=report(failed=STOCK_FAILURES, binary="/tmp/elsewhere/CLIProxyAPI")),
            "report missing": dict(STOCK, report=None),
            "checks in the format without IDs": dict(STOCK, report=without_ids),
            "report in the format without harness_error": dict(STOCK, report=without_harness_field),
            "report lacks a ranking check": dict(STOCK, report=report(failed=STOCK_FAILURES[1:], drop=STOCK_FAILURES[:1])),
            "ranking check expected to pass on stock": dict(STOCK, report=with_check(
                report(failed=STOCK_FAILURES[1:]), 1, stock_expected="pass", stock_failure_reason=None)),
            "check IDs repeat": dict(STOCK, report=with_check(report(failed=STOCK_FAILURES), 2, id="plain.discovery")),
            "unknown expected outcome": dict(STOCK, report=with_check(report(failed=STOCK_FAILURES), 0, stock_expected="flaky")),
            "harness error with exit 1": dict(STOCK, report=dict(report(failed=STOCK_FAILURES), harness_error="setup failed")),
            "report from another exit code": dict(STOCK, report=report(failed=STOCK_FAILURES, exit_code=2)),
            "exit 0 with failed checks": dict(STOCK, contract_exit=0, report=report(failed=STOCK_FAILURES, exit_code=0)),
        }
        for name, stock in cases.items():
            with self.subTest(name):
                code, result, docker, _ = self.build(self.output(), {"stock": stock, "patched": PATCHED})
                self.assert_status(code, result, "stock-failed")
                self.assertEqual(self.lane_builds(docker), ["stock"])

    def test_stock_that_already_passes_some_expected_failures_is_built_and_recorded(self):
        out = self.output()
        code, result, _, _ = self.build(out, {"stock": dict(STOCK, report=report(failed=STOCK_FAILURES[:1])), "patched": PATCHED})
        self.assert_status(code, result, "candidate")
        with open(os.path.join(out, "receipt.json")) as handle:
            stock = json.load(handle)["contract"]["stock"]
        self.assertEqual((stock["failed_ids"], stock["unexpected_passes"]), (["plain.earliest-weekly-reset"], list(STOCK_FAILURES[1:])))

    def test_replay_conflict_names_commit_and_paths_and_stops(self):
        out = self.output()
        code, result, docker, _ = self.build(out, tag="v1.2.0", upstream_commit=self.fx.sha["v1.2.0"])
        self.assert_status(code, result, "replay-conflict")
        self.assertEqual(result["details"]["commit"], self.fx.sha["p2"])
        self.assertEqual(result["details"]["paths"], ["main.go"])
        self.assertEqual(self.lane_builds(docker), ["stock"])

    def test_patched_failures_stop_before_packaging(self):
        cases = {
            "contract fails": (dict(PATCHED, contract_exit=1, report=report(failed=STOCK_FAILURES[:1])), "contract"),
            "new unformatted file": (dict(PATCHED, gofmt=["internal/new.go"]), "internal/new.go"),
            "tests fail": (dict(PATCHED, go_test=1), "go test"),
            "unexpected upstream requests": (dict(PATCHED, report=report(unexpected=("GET /v1/models",))), "GET /v1/models"),
            "report names another binary": (dict(PATCHED, report=report(binary="/tmp/elsewhere/CLIProxyAPI")), "/tmp/elsewhere"),
            "contract ran other checks than on stock": (dict(PATCHED, report=report(drop=("plain.discovery",))), "different checks"),
        }
        for name, (patched, needle) in cases.items():
            with self.subTest(name):
                code, result, docker, _ = self.build(self.output(), {"stock": dict(STOCK, gofmt=["upstream.go"]), "patched": patched})
                self.assert_status(code, result, "patched-failed")
                self.assertIn(needle, json.dumps(result))
                self.assertEqual(self.lane_builds(docker), ["stock", "patched"])

    def test_archive_must_bind_the_tested_files_to_the_image(self):
        variants = {
            "binary in the layer differs": "tamper",
            "a later layer deletes the binary": "whiteout",
            "a later layer replaces the binary with a symlink": "symlink",
            "manifest.json lists the layers in another order": "layer-order",
            "a layer differs from the config's diff_ids": "diff-id",
            "the config blob was swapped for one with another PATH": "swapped-config",
            "index.json names another image": "other-tag",
            "the inspected image ID is not in the archive": "other-id",
        }
        for name, variant in variants.items():
            with self.subTest(name):
                out = self.output()
                code, result, docker, _ = self.build(out, {"stock": STOCK, "patched": PATCHED, "save": variant})
                self.assert_status(code, result, "error")
                self.assertEqual(result["stage"], "package")
                self.assertEqual([f for f in os.listdir(out) if f.endswith((".tar.gz", ".json")) and f != "result.json"], [])
                tag = [call[call.index("--tag") + 1] for call in docker if "--load" in call][0]
                self.assertIn(["image", "rm", tag], docker)

    def test_only_one_builder_run_uses_the_test_network_at_a_time(self):
        os.makedirs(self.lock_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(self.lock_dir, "test-network.lock"), "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            code, result, docker, _ = self.build(self.output())
        self.assert_status(code, result, "error")
        self.assertIn("another builder run", result["reason"])
        self.assertEqual(docker, [])
        code, _, _, _ = self.build(self.output())
        self.assertEqual(code, 0)

    def test_binary_changed_after_the_contract_is_not_packaged(self):
        out = self.output()
        code, result, docker, _ = self.build(out, {"stock": STOCK, "patched": dict(PATCHED, swap_binary_during_tests=True)})
        self.assert_status(code, result, "error")
        self.assertIn("changed after the contract ran it", result["reason"])
        self.assertFalse(any("--load" in call and "--target" not in call for call in docker))
        self.assertFalse(os.path.exists(os.path.join(out, "receipt.json")))

    def test_archive_is_taken_back_when_its_receipt_cannot_be_published(self):
        rename = os.rename

        def failing_receipt(source, target):
            if os.path.basename(target) == "receipt.json":
                raise OSError(errno.EIO, "input/output error")
            return rename(source, target)

        out = self.output()
        with mock.patch.object(bc.os, "rename", failing_receipt):
            code, result, docker, _ = self.build(out)
        self.assert_status(code, result, "error")
        self.assertEqual([f for f in os.listdir(out) if f.endswith((".tar.gz", ".json")) and f != "result.json"], [])
        self.assertTrue(os.listdir(os.path.join(out, "logs")))
        tag = [call[call.index("--tag") + 1] for call in docker if "--load" in call and "--target" not in call][0]
        self.assertIn(["image", "rm", tag], docker)

    def test_containerd_image_store_archive_is_accepted(self):
        out = self.output()
        code, result, docker, _ = self.build(out, {"stock": STOCK, "patched": PATCHED, "save": "containerd"})
        self.assert_status(code, result, "candidate")
        with open(os.path.join(out, "receipt.json")) as handle:
            image = json.load(handle)["image"]
        self.assertEqual(image["id"], image["index_digest"])
        self.assertEqual([layer["media_type"] for layer in image["layers"]], ["application/vnd.oci.image.layer.v1.tar+gzip"] * 2)

    def test_candidate_receipt_pins_inputs_candidate_and_archive(self):
        fx = self.fx
        hooks = os.path.join(self.tmp.name, "hooks")
        os.makedirs(hooks, exist_ok=True)
        marker = os.path.join(self.tmp.name, "hook-ran")
        with open(os.path.join(hooks, "post-checkout"), "w") as handle:
            handle.write("#!/bin/sh\ntouch %s\n" % marker)
        os.chmod(os.path.join(hooks, "post-checkout"), 0o755)
        hostile = os.path.join(self.tmp.name, "hostile.gitconfig")
        with open(hostile, "w") as handle:
            handle.write('[core]\n\thooksPath = %s\n[url "file:///nonexistent/"]\n\tinsteadOf = file://\n' % hooks)
        caller_docker = os.path.join(self.tmp.name, "caller-docker")
        os.makedirs(caller_docker, exist_ok=True)
        with open(os.path.join(caller_docker, "config.json"), "w") as handle:
            json.dump({"auths": {"registry.example.invalid": {"auth": "c2VjcmV0"}},
                       "proxies": {"default": {"httpsProxy": "http://198.51.100.1:3128"}}}, handle)

        out = self.output()
        code, result, docker, _ = self.build(out, extra_env={
            "GIT_CONFIG_GLOBAL": hostile, "GIT_DIR": "/nonexistent", "TAR_OPTIONS": "--exclude=main.go",
            "DOCKER_CONFIG": caller_docker, "DOCKER_HOST": "tcp://198.51.100.1:2375", "DOCKER_CONTEXT": "remote",
            "BUILDX_BUILDER": "remote", "HTTPS_PROXY": "http://198.51.100.1:3128"})
        self.assert_status(code, result, "candidate")
        self.assertFalse(os.path.exists(marker))
        with open(os.path.join(out, "receipt.json")) as handle:
            receipt = json.load(handle)

        self.assertEqual(receipt["tag"], "v1.1.0")
        self.assertEqual(receipt["upstream"]["commit"], fx.sha["v1.1.0"])
        self.assertEqual([c["commit"] for c in receipt["patch"]["commits"]], [fx.sha["p1"], fx.sha["p2"]])
        self.assertEqual(receipt["contract"]["sha256"], hashlib.sha256(CONTRACT).hexdigest())

        candidate = receipt["candidate"]["commit"]
        fx.git("fetch", "-q", os.path.join(out, receipt["candidate"]["bundle"]), "refs/heads/candidate")
        self.assertEqual(fx.rev("FETCH_HEAD"), candidate)
        self.assertEqual(fx.git("rev-parse", "FETCH_HEAD^{tree}"), receipt["candidate"]["tree"])
        self.assertEqual(fx.rev("FETCH_HEAD~2"), fx.sha["v1.1.0"])
        self.assertIn("cherry picked from commit " + fx.sha["p2"], fx.git("log", "-1", "--format=%B", "FETCH_HEAD"))

        archive = os.path.join(out, receipt["archive"]["file"])
        with open(archive, "rb") as handle:
            self.assertEqual(hashlib.sha256(handle.read()).hexdigest(), receipt["archive"]["sha256"])
        self.assertEqual(receipt["image"]["id"], receipt["image"]["config_digest"])
        self.assertEqual((receipt["image"]["os"], receipt["image"]["architecture"]), ("linux", "amd64"))
        self.assertEqual(receipt["image"]["files"]["CLIProxyAPI/CLIProxyAPI"], {"sha256": receipt["binary"]["sha256"], "mode": "0755"})
        self.assertEqual(len(receipt["image"]["layers"]), 2)
        flat = [arg for call in docker for arg in call]
        for forbidden in ("push", "--push", "login", "prune", "--secret", "--ssh", "rmi", "--privileged", "-v", "--volume",
                          "--mount", "-e", "--env"):
            self.assertNotIn(forbidden, flat)
        for call in self.calls:
            self.assertEqual(sorted(call["env"]), ["DOCKER_CONFIG", "DOCKER_HOST", "HOME", "LC_ALL", "PATH", "TZ"])
            self.assertEqual((call["env"]["DOCKER_HOST"], call["config"]), ("unix:///var/run/docker.sock", "{}"))
        containers = [call for call in docker if call[0] == "run"]
        self.assertEqual(len(containers), 2)
        for call in containers:
            options = call[:call.index("--log-driver") + 2]
            self.assertEqual(call[len(options) + 1:], ["/bin/sh", "/tools/lane.sh", "go-test"])
            self.assertEqual(options[options.index("--network") + 1], "cliproxyapi-weekly-tests")
            for option in ("--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "10001:10001"):
                self.assertIn(option, options)
            self.assertIn(["rm", "--force", options[options.index("--name") + 1]], docker)
        for lane in ("stock", "patched"):
            evidence = receipt["lanes"][lane]
            self.assertEqual(evidence["binary_sha256"], evidence["sealed"]["CLIProxyAPI"])
            self.assertEqual(evidence["sealed"], evidence["after_contract"])
            self.assertEqual(evidence["sealed"]["contract.py"], hashlib.sha256(CONTRACT).hexdigest())
            self.assertEqual((evidence["go_test"]["exit"], evidence["go_test"]["repeat"]), (0, None))
        self.assertEqual(receipt["lanes"]["patched"]["binary_sha256"], receipt["binary"]["sha256"])

        again = self.output()
        code, _, _, _ = self.build(again)
        self.assertEqual(code, 0)
        with open(os.path.join(again, "receipt.json")) as handle:
            second = json.load(handle)
        self.assertEqual(second["candidate"]["commit"], candidate)
        self.assertNotEqual(second["image"]["local_tag"], receipt["image"]["local_tag"])

    def test_wrong_image_platform_is_rejected(self):
        code, result, _, _ = self.build(self.output(), {"stock": STOCK, "patched": PATCHED, "image_architecture": "arm64"})
        self.assert_status(code, result, "error")
        self.assertIn("amd64", result["reason"])

    def test_known_flake_gets_one_full_repeat_that_must_pass(self):
        flaky = dict(STOCK, go_test=1, go_test_log=testdata("tunnel-flake.jsonl"))
        # The fixture repository has no tunnel test, so the entry is pinned to a fixture file instead.
        pinned = (dict(bc.KNOWN_FLAKES[0], sources={"other.txt": self.fx.git("rev-parse", "v1.1.0:other.txt")}),)
        moved = (dict(bc.KNOWN_FLAKES[0], sources={"other.txt": self.fx.git("rev-parse", "v1.0.0:other.txt")}),)
        cases = {
            "repeat passes": (dict(flaky, retry_go_test=0), pinned, "candidate", 1),
            "repeat fails": (dict(flaky, retry_go_test=1), pinned, "stock-failed", 1),
            "another test also failed": (dict(flaky, retry_go_test=0, go_test_log=flaky["go_test_log"] + go_test_log(
                MODULE + "/internal/config", "TestLoad", "    load_test.go:3: boom\n")), pinned, "stock-failed", 0),
            "flaky test changed since it was reproduced": (dict(flaky, retry_go_test=0), moved, "stock-failed", 0),
        }
        for name, (stock, flakes, status, repeats) in cases.items():
            with self.subTest(name):
                out = self.output()
                code, result, docker, _ = self.build(out, {"stock": stock, "patched": PATCHED}, flakes=flakes)
                self.assert_status(code, result, status)
                self.assertEqual(self.go_test_runs("go-test-retry"), repeats)
                with open(os.path.join(out, "stock", "go-test.log")) as handle:
                    self.assertEqual(handle.read(), stock["go_test_log"])
                if status == "candidate":
                    with open(os.path.join(out, "receipt.json")) as handle:
                        go_test = json.load(handle)["lanes"]["stock"]["go_test"]
                    self.assertEqual((go_test["exit"], go_test["known_flakes"], go_test["repeat"]["exit"]), (1, [TUNNEL_TEST], 0))


def edit(text, old, new):
    assert text.count(old) == 1, old
    return text.replace(old, new)


def add_after(text, needle, event):
    lines = text.splitlines(keepends=True)
    index = [i for i, line in enumerate(lines) if needle in line]
    assert len(index) == 1, needle
    return "".join(lines[:index[0] + 1] + [json.dumps(event) + "\n"] + lines[index[0] + 1:])


class KnownFlakeTest(unittest.TestCase):
    def test_reproduced_upstream_flakes_get_a_repeat(self):
        tunnel, aistudio = testdata("tunnel-flake.jsonl"), testdata("aistudio-flake.jsonl")
        cases = {
            "tunnel flake on stock": (tunnel, "stock", [TUNNEL_TEST]),
            "tunnel flake on the patched build": (tunnel, "patched", [TUNNEL_TEST]),
            "both flakes on stock": (tunnel + aistudio, "stock", sorted([TUNNEL_TEST, AISTUDIO_TEST + "/stream_end"])),
        }
        for name, (log, lane, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(bc.known_flakes_only(log, 1, lane, V8_1_20, V8_1_20_SOURCES), (expected, None))
        with self.subTest("tunnel flake on a later release with the same tunnel code"):
            self.assertEqual(bc.known_flakes_only(tunnel, 1, "stock", "1" * 40, V8_1_20_SOURCES), ([TUNNEL_TEST], None))

    def test_other_go_test_failures_get_no_repeat(self):
        tunnel, aistudio = testdata("tunnel-flake.jsonl"), testdata("aistudio-flake.jsonl")
        api = MODULE + "/internal/api"
        moved = dict(V8_1_20_SOURCES, **{"internal/wstunnel/handler.go": "0" * 40})
        cases = {
            "cleanup error in the flaky test": (testdata("toy-cleanup.jsonl"), 1, "stock", V8_1_20, V8_1_20_SOURCES, "other than its known failure"),
            "log line in the flaky test": (testdata("toy-log.jsonl"), 1, "stock", V8_1_20, V8_1_20_SOURCES, "other than its known failure"),
            "another test exits the test binary": (testdata("toy-exit.jsonl"), 1, "stock", V8_1_20, V8_1_20_SOURCES, "no single result"),
            "another test panics": (testdata("toy-panic.jsonl"), 1, "stock", V8_1_20, V8_1_20_SOURCES, "no single result"),
            "another test times out": (testdata("toy-hang.jsonl"), 1, "stock", V8_1_20, V8_1_20_SOURCES, "no single result"),
            "the package prints its own failure": (testdata("toy-testmain.jsonl"), 1, "stock", V8_1_20, V8_1_20_SOURCES, "outside its tests"),
            "AIStudio flake on the patched build": (aistudio, 1, "patched", V8_1_20, V8_1_20_SOURCES, "without a known flake for the patched lane"),
            "AIStudio flake on a later stock commit": (aistudio, 1, "stock", "1" * 40, V8_1_20_SOURCES,
                                                       "without a known flake for the stock lane"),
            "tunnel code changed since the flake was reproduced": (tunnel, 1, "stock", V8_1_20, moved, "without a known flake for the stock lane"),
            "same test, different failure": (edit(tunnel, '\\"servers\\":[]', '\\"servers\\":[{\\"uuid\\":\\"srv-b1\\"}]'),
                                             1, "stock", V8_1_20, V8_1_20_SOURCES, "other than its known failure"),
            "another test also failed": (tunnel + go_test_log(MODULE + "/internal/config", "TestLoad", "    load_test.go:3: boom\n"),
                                         1, "stock", V8_1_20, V8_1_20_SOURCES, "without a known flake"),
            "a subtest that never flaked": (aistudio.replace("/stream_end", "/stream_start"), 1, "stock", V8_1_20, V8_1_20_SOURCES,
                                            "without a known flake"),
            "the flake's parent failed on its own": (add_after(aistudio, '"Output":"=== RUN   ' + AISTUDIO_TEST + '\\n"', {
                "Action": "output", "Package": MODULE + "/internal/runtime/executor", "Test": AISTUDIO_TEST,
                "Output": "    aistudio_executor_test.go:700: setup broke\n"}), 1, "stock", V8_1_20, V8_1_20_SOURCES, "its own output"),
            "the package passes despite the failed test": (edit(tunnel, f'"Action":"fail","Package":"{api}","Elapsed"',
                                                                f'"Action":"pass","Package":"{api}","Elapsed"'),
                                                           1, "stock", V8_1_20, V8_1_20_SOURCES, "passed with a failed test"),
            "a package failed to build": (tunnel + json.dumps({"ImportPath": MODULE + "/internal/config", "Action": "build-fail"}) + "\n",
                                          1, "stock", V8_1_20, V8_1_20_SOURCES, "not a test event"),
            "output that is not a test event": (tunnel + "go: inconsistent vendoring\n", 1, "stock", V8_1_20, V8_1_20_SOURCES, "not a test event"),
            "the suite timed out": (tunnel, 124, "stock", V8_1_20, V8_1_20_SOURCES, "timed out"),
            "no test failed": (json.dumps({"Action": "start", "Package": api}) + "\n" + json.dumps({"Action": "pass", "Package": api}),
                               1, "stock", V8_1_20, V8_1_20_SOURCES, "without a failed test"),
        }
        for name, (log, code, lane, commit, sources, needle) in cases.items():
            with self.subTest(name):
                flakes, reason = bc.known_flakes_only(log, code, lane, commit, sources)
                self.assertIsNone(flakes)
                self.assertIn(needle, reason)


ROUTE_HEADER = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
ARP_HEADER = "IP address       HW type     Flags       HW address            Mask     Device\n"


def route_line(iface, destination, gateway, mask):
    def proc(address):
        return "%08X" % struct.unpack("<I", socket.inet_aton(address))[0]

    return f"{iface}\t{proc(destination)}\t{proc(gateway)}\t0001\t0\t0\t0\t{proc(mask)}\t0\t0\t0\n"


class Container:
    """What a container on the test network shows netcheck.py: its /proc files, its interface
    address and how the kernel answers a TCP connect. Like Linux, the container's own address
    refuses a port without a listener, other on-link addresses get no ARP reply and other
    networks have no route, unless answers says otherwise."""

    def __init__(self, address):
        self.files = {"/proc/net/route": ROUTE_HEADER + route_line("eth0", "172.20.0.0", "0.0.0.0", "255.255.0.0"),
                      "/proc/net/if_inet6": "00000000000000000000000000000001 01 80 10 80       lo\n",
                      "/proc/net/ipv6_route": "", "/proc/net/arp": ARP_HEADER}
        self.addresses = {"eth0": address}
        self.answers, self.resolved, self.has_ipv6, self.probed = {}, False, True, []

    def read(self, path):
        content = self.files[path]
        if isinstance(content, OSError):
            raise content
        return content

    def connect(self, host, port, timeout):
        self.probed.append(f"{host}:{port}")
        if f"{host}:{port}" in self.answers:
            return self.answers[f"{host}:{port}"]
        if host in self.addresses.values():
            return "ECONNREFUSED"
        return "EHOSTUNREACH" if host.startswith("172.20.") else "ENETUNREACH"

    def problems(self):
        observed = netcheck.observe(read=self.read, address_of=self.addresses.get, connect=self.connect,
                                    resolves=lambda name, timeout: self.resolved, has_ipv6=lambda: self.has_ipv6)
        return netcheck.problems(**observed)


def container(address="172.20.0.1", files=None, addresses=None, answers=None, resolved=False, has_ipv6=True):
    box = Container(address)
    box.has_ipv6 = has_ipv6
    box.files.update(files or {})
    box.addresses.update(addresses or {})
    box.answers.update(answers or {})
    box.resolved = resolved
    return box


class NetworkCheckTest(unittest.TestCase):
    def test_isolated_network_passes_and_the_gateway_probe_skips_the_containers_own_address(self):
        cases = {
            # Docker 28+ gives the only container the network's first address when the gateway mode is isolated.
            "container holds the first address": (container("172.20.0.1"), "172.20.0.2:9"),
            "container holds a later address": (container("172.20.0.2"), "172.20.0.1:9"),
            "kernel without IPv6": (container(has_ipv6=False, files={"/proc/net/if_inet6": FileNotFoundError(2, "missing"),
                                                                     "/proc/net/ipv6_route": FileNotFoundError(2, "missing")}),
                                    "172.20.0.2:9"),
        }
        for name, (box, target) in cases.items():
            with self.subTest(name):
                self.assertEqual(box.problems(), [])
                self.assertEqual([p for p in box.probed if p.startswith("172.20.")], [target])

    def test_any_way_out_or_anything_it_cannot_check_fails(self):
        routes = ROUTE_HEADER + route_line("eth0", "172.20.0.0", "0.0.0.0", "255.255.0.0")
        cases = {
            "route table unreadable": (container(files={"/proc/net/route": PermissionError(13, "denied")}),
                                       "cannot read /proc/net/route"),
            "route table missing": (container(files={"/proc/net/route": FileNotFoundError(2, "missing")}),
                                    "cannot read /proc/net/route"),
            "neighbor table unreadable": (container(files={"/proc/net/arp": PermissionError(13, "denied")}),
                                          "cannot read /proc/net/arp"),
            "IPv6 addresses unreadable": (container(files={"/proc/net/if_inet6": PermissionError(13, "denied")}),
                                          "cannot read /proc/net/if_inet6"),
            "IPv6 files missing on a kernel with IPv6": (container(files={"/proc/net/if_inet6": FileNotFoundError(2, "missing")}),
                                                         "cannot read /proc/net/if_inet6"),
            "route line that does not parse": (container(files={"/proc/net/route": routes + "eth0\tZZ\n"}), "cannot parse"),
            "route whose mask does not fit its destination": (container(files={"/proc/net/route": routes + route_line(
                "eth0", "10.0.0.5", "0.0.0.0", "255.0.0.0")}), "cannot parse"),
            "default route": (container(files={"/proc/net/route": routes + route_line(
                "eth0", "0.0.0.0", "172.20.0.254", "0.0.0.0")}), "default IPv4 route on eth0 via 172.20.0.254"),
            "route to another network through a gateway": (container(files={"/proc/net/route": routes + route_line(
                "eth0", "10.0.0.0", "172.20.0.254", "255.0.0.0")}), "route to 10.0.0.0/255.0.0.0"),
            "only loopback, which the WebRTC tests cannot use": (container(files={"/proc/net/route": ROUTE_HEADER}), "WebRTC"),
            "interface address cannot be read": (container(addresses={"eth0": None}), "cannot read the IPv4 address of eth0"),
            "a peer refuses on the would-be gateway address": (container(answers={"172.20.0.2:9": "ECONNREFUSED"}),
                                                               "172.20.0.2 on eth0 answers (ECONNREFUSED)"),
            "the host refuses on the gateway address": (container("172.20.0.2", answers={"172.20.0.1:9": "ECONNREFUSED"}),
                                                        "172.20.0.1 on eth0 answers (ECONNREFUSED)"),
            "a peer accepts on the would-be gateway address": (container(answers={"172.20.0.2:9": "connected"}),
                                                               "172.20.0.2 on eth0 answers (connected)"),
            "network with no address but its own": (container(files={"/proc/net/route": ROUTE_HEADER + route_line(
                "eth0", "172.20.0.1", "0.0.0.0", "255.255.255.255")}), "other than its own"),
            "another host in the neighbor table": (container(files={"/proc/net/arp": ARP_HEADER + (
                "172.20.0.9       0x1         0x2         02:42:ac:14:00:09     *        eth0\n")}), "neighbor 172.20.0.9"),
            "an IPv6 address": (container(files={"/proc/net/if_inet6": "fe800000000000000000000000000001 02 40 20 80 eth0\n"}),
                                "IPv6 address on eth0"),
            "a default IPv6 route": (container(files={"/proc/net/ipv6_route": (
                "00000000000000000000000000000000 00 00000000000000000000000000000000 00 "
                "fe800000000000000000000000000001 00000400 00000001 00000000 00000003 eth0\n")}), "default IPv6 route on eth0"),
            "a DNS answer": (container(resolved=True), "DNS answers"),
            "a public connection": (container(answers={"1.1.1.1:443": "connected"}), "reached 1.1.1.1:443"),
        }
        for name, (box, needle) in cases.items():
            with self.subTest(name):
                self.assertIn(needle, " | ".join(box.problems()))


if __name__ == "__main__":
    unittest.main()
