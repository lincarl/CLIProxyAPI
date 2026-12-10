import contextlib
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_candidate as bc  # noqa: E402

FAKE_DOCKER = r'''#!/usr/bin/env python3
import hashlib, io, json, os, sys, tarfile

args = sys.argv[1:]
with open(os.environ["FAKE_DOCKER_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
scenario = json.loads(os.environ["FAKE_DOCKER_SCENARIO"])
state_path = os.environ["FAKE_DOCKER_STATE"]
state = json.load(open(state_path)) if os.path.exists(state_path) else {}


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


ELF = b"\x7fELF\x02\x01\x01" + bytes(9) + b"\x02\x00\x3e\x00"
if args[:3] == ["buildx", "imagetools", "inspect"]:
    print(json.dumps({"mediaType": "application/vnd.oci.image.index.v1+json",
                      "digest": "sha256:" + hashlib.sha256(args[-1].encode()).hexdigest(), "size": 1}))
elif args[:2] == ["buildx", "build"] and "--load" not in args:
    lane = scenario.get(os.path.basename(args[-1]), {})
    for required in ("main.go", "config.example.yaml"):
        if not os.path.isfile(os.path.join(args[-1], "src", required)):
            sys.exit("lane context lacks src/" + required)
    dest = [o for o in opt("--output") if o.startswith("type=local,dest=")][0].split("=", 2)[2]
    os.makedirs(dest)
    if opt("--target") == ["retest-result"]:
        write(os.path.join(dest, "go-test.exit"), "%d\n" % lane["retry_go_test"])
        write(os.path.join(dest, "go-test.log"), lane.get("retry_go_test_log", ""))
        sys.exit(0)
    write(os.path.join(dest, "gofmt.exit"), "0\n")
    write(os.path.join(dest, "gofmt.log"), "".join(f + "\n" for f in lane.get("gofmt", [])))
    write(os.path.join(dest, "build.exit"), "0\n")
    write(os.path.join(dest, "build.log"), "")
    write(os.path.join(dest, "CLIProxyAPI"), ELF + (build_arg("COMMIT") + build_arg("BUILD_DATE")).encode())
    write(os.path.join(dest, "go-test.exit"), "%d\n" % lane.get("go_test", 0))
    if lane.get("go_test_log_link"):
        os.symlink(lane["go_test_log_link"], os.path.join(dest, "go-test.log"))
    else:
        write(os.path.join(dest, "go-test.log"), lane.get("go_test_log", ""))
    write(os.path.join(dest, "contract.exit"), "%d\n" % lane.get("contract_exit", 0))
    write(os.path.join(dest, "contract.log"), "")
    if lane.get("report_fifo"):
        os.mkfifo(os.path.join(dest, "contract.json"))
    elif lane.get("report") is not None:
        write(os.path.join(dest, "contract.json"), json.dumps(lane["report"]))
elif args[:2] == ["buildx", "build"]:
    ctx = args[-1]
    tag = opt("--tag")[0]
    state[tag] = {"binary": open(os.path.join(ctx, "CLIProxyAPI"), "rb").read().hex(),
                  "config": open(os.path.join(ctx, "config.example.yaml"), "rb").read().hex()}
    json.dump(state, open(state_path, "w"))
elif args[:2] == ["image", "inspect"]:
    tag = args[-1]
    if tag not in state:
        sys.exit("Error: No such image: " + tag)
    config = json.dumps({"architecture": "amd64", "os": "linux"}).encode()
    print(json.dumps([{"Id": "sha256:" + hashlib.sha256(config).hexdigest(), "Os": "linux",
                       "Architecture": scenario.get("image_architecture", "amd64"), "RepoTags": [tag]}]))
elif args[0] == "save":
    tag = args[-1]
    binary = bytes.fromhex(state[tag]["binary"])
    if scenario.get("tamper"):
        binary += b"tampered"
    layer = io.BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        for name, data in (("CLIProxyAPI/CLIProxyAPI", binary), ("CLIProxyAPI/config.example.yaml", bytes.fromhex(state[tag]["config"]))):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    config = json.dumps({"architecture": "amd64", "os": "linux"}).encode()
    blobs = {hashlib.sha256(config).hexdigest(): config, hashlib.sha256(layer.getvalue()).hexdigest(): layer.getvalue()}
    manifest = [{"Config": "blobs/sha256/" + hashlib.sha256(config).hexdigest(), "RepoTags": [tag],
                 "Layers": ["blobs/sha256/" + hashlib.sha256(layer.getvalue()).hexdigest()]}]
    with tarfile.open(opt("-o")[0], mode="w") as tar:
        for name, data in [("manifest.json", json.dumps(manifest).encode())] + [("blobs/sha256/" + k, v) for k, v in blobs.items()]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
else:
    sys.exit("fake docker: unsupported " + " ".join(args))
'''

DOCKERFILE = b"FROM debian:bookworm\n"
CONTRACT = b"print('fixture contract')\n"
ALL_CHECKS = list(bc.BASELINE_CHECKS) + list(bc.SOONEST_CHECKS) + ["a check the builder does not know"]


def report(failed=(), drop=(), exit_code=None, unexpected=()):
    checks = [{"check": name, "passed": name not in failed, "detail": "fixture"} for name in ALL_CHECKS if name not in drop]
    code = exit_code if exit_code is not None else (1 if failed else 0)
    return {"binary": "/tmp/out/CLIProxyAPI", "exit_code": code, "checks": checks,
            "refused_outbound": ["CONNECT updates.example.invalid:443"], "unexpected_upstream": list(unexpected)}


STOCK = {"contract_exit": 1, "report": report(failed=bc.SOONEST_CHECKS + ("a check the builder does not know",))}
PATCHED = {"contract_exit": 0, "report": report()}

MODULE = "github.com/router-for-me/CLIProxyAPI/v8"
TUNNEL_FLAKE = (MODULE + "/internal/api", "TestServerWebsocketTunnel_EndToEndAndTenantIsolation",
                '    server_tunnel_test.go:158: unexpected initial server_list: {"type":"server_list","servers":[]}\n')
AISTUDIO_TEST = "TestAIStudioExecutorClaudeMalformedFunctionCallCancelAfterErrorRecordsConductorFailure"
AISTUDIO_FLAKE = (MODULE + "/internal/runtime/executor", AISTUDIO_TEST + "/stream_end",
                  "    aistudio_executor_test.go:804: timed out waiting for conductor result\n")


def go_test_log(*failures, extra=(), parent_output=""):
    events = [{"Action": "start", "Package": MODULE + "/internal/config"},
              {"Action": "output", "Package": MODULE + "/internal/config", "Output": "ok\n"},
              {"Action": "pass", "Package": MODULE + "/internal/config"}]
    for package, test, output in failures:
        events += [{"Action": "run", "Package": package, "Test": test},
                   {"Action": "output", "Package": package, "Test": test, "Output": output},
                   {"Action": "fail", "Package": package, "Test": test}]
        if "/" in test:
            parent = test.split("/")[0]
            events += [{"Action": "output", "Package": package, "Test": parent, "Output": parent_output + f"--- FAIL: {parent} (3.01s)\n"},
                       {"Action": "fail", "Package": package, "Test": parent}]
    for package in sorted({failure[0] for failure in failures}):
        events += [{"Action": "output", "Package": package, "Output": "FAIL\n"}, {"Action": "fail", "Package": package}]
    return "".join(json.dumps(event) + "\n" for event in events + list(extra))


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

    def build(self, output, scenario=None, extra_env=None, dockerfile_sha256=hashlib.sha256(DOCKERFILE).hexdigest(), **override):
        scenario = scenario if scenario is not None else {"stock": STOCK, "patched": PATCHED}
        calls = os.path.join(self.tmp.name, "calls-%d.jsonl" % self.count)
        env = {"PATH": self.bin + os.pathsep + os.environ["PATH"], "FAKE_DOCKER_LOG": calls,
               "FAKE_DOCKER_SCENARIO": json.dumps(scenario), "FAKE_DOCKER_STATE": calls + ".state"}
        env.update(extra_env or {})
        with mock.patch.object(bc, "OFFICIAL_URL", "file://" + self.fx.upstream), \
                mock.patch.object(bc, "FORK_URL", "file://" + self.fx.fork), \
                mock.patch.object(bc, "UPSTREAM_DOCKERFILE_SHA256", dockerfile_sha256), \
                mock.patch.dict(os.environ, env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = bc.main(self.argv(output, **override))
        docker = []
        if os.path.exists(calls):
            with open(calls) as handle:
                docker = [json.loads(line) for line in handle]
        result_path = os.path.join(output, "result.json")
        result = json.load(open(result_path)) if os.path.exists(result_path) else None
        return code, result, docker, err.getvalue()

    def lane_builds(self, docker):
        return [os.path.basename(call[-1]) for call in docker if call[:2] == ["buildx", "build"]]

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
            "go test log links to a host file": dict(STOCK, go_test=1, go_test_log_link=self.host_secret),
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

    def test_stock_meeting_the_contract_builds_nothing_patched(self):
        out = self.output()
        code, result, docker, _ = self.build(out, {"stock": {"contract_exit": 0, "report": report()}, "patched": PATCHED})
        self.assert_status(code, result, "stock-passes")
        self.assertEqual(self.lane_builds(docker), ["stock"])
        self.assertFalse(os.path.exists(os.path.join(out, "receipt.json")))

    def test_generic_stock_failures_are_not_read_as_missing_support(self):
        cases = {
            "go test fails": dict(STOCK, go_test=1),
            "contract harness error after the known checks": dict(STOCK, contract_exit=2, report=report(
                failed=bc.SOONEST_CHECKS + ("a check the builder does not know",), exit_code=2)),
            "unexpected upstream requests": dict(STOCK, report=report(
                failed=bc.SOONEST_CHECKS + ("a check the builder does not know",), unexpected=("POST /v1/complete",))),
            "baseline behavior broken": dict(STOCK, report=report(failed=bc.SOONEST_CHECKS + bc.BASELINE_CHECKS[:1])),
            "report missing": dict(STOCK, report=None),
            "report lacks a known check": dict(STOCK, report=report(failed=bc.SOONEST_CHECKS[1:], drop=bc.SOONEST_CHECKS[:1])),
            "report from another exit code": dict(STOCK, report=report(failed=bc.SOONEST_CHECKS, exit_code=0)),
            "exit 0 with failed checks": dict(STOCK, contract_exit=0, report=report(failed=bc.SOONEST_CHECKS, exit_code=0)),
            "only checks the builder does not know fail": dict(STOCK, report=report(failed=("a check the builder does not know",))),
        }
        for name, stock in cases.items():
            with self.subTest(name):
                code, result, docker, _ = self.build(self.output(), {"stock": stock, "patched": PATCHED})
                self.assert_status(code, result, "stock-failed")
                self.assertEqual(self.lane_builds(docker), ["stock"])

    def test_replay_conflict_names_commit_and_paths_and_stops(self):
        out = self.output()
        code, result, docker, _ = self.build(out, tag="v1.2.0", upstream_commit=self.fx.sha["v1.2.0"])
        self.assert_status(code, result, "replay-conflict")
        self.assertEqual(result["details"]["commit"], self.fx.sha["p2"])
        self.assertEqual(result["details"]["paths"], ["main.go"])
        self.assertEqual(self.lane_builds(docker), ["stock"])

    def test_patched_failures_stop_before_packaging(self):
        cases = {
            "contract fails": (dict(PATCHED, contract_exit=1, report=report(failed=bc.SOONEST_CHECKS[:1])), "contract"),
            "new unformatted file": (dict(PATCHED, gofmt=["internal/new.go"]), "internal/new.go"),
            "tests fail": (dict(PATCHED, go_test=1), "go test"),
            "unexpected upstream requests": (dict(PATCHED, report=report(unexpected=("GET /v1/models",))), "GET /v1/models"),
        }
        for name, (patched, needle) in cases.items():
            with self.subTest(name):
                code, result, docker, _ = self.build(self.output(), {"stock": dict(STOCK, gofmt=["upstream.go"]), "patched": patched})
                self.assert_status(code, result, "patched-failed")
                self.assertIn(needle, json.dumps(result))
                self.assertEqual(self.lane_builds(docker), ["stock", "patched"])

    def test_archive_that_does_not_hold_the_tested_binary_is_rejected(self):
        out = self.output()
        code, result, _, _ = self.build(out, {"stock": STOCK, "patched": PATCHED, "tamper": True})
        self.assert_status(code, result, "error")
        self.assertEqual(result["stage"], "package")
        self.assertFalse(os.path.exists(os.path.join(out, "receipt.json")))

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

        out = self.output()
        code, result, docker, _ = self.build(out, extra_env={"GIT_CONFIG_GLOBAL": hostile, "GIT_DIR": "/nonexistent",
                                                             "TAR_OPTIONS": "--exclude=main.go"})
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
        self.assertTrue(receipt["image"]["id"].startswith("sha256:"))
        self.assertEqual((receipt["image"]["os"], receipt["image"]["architecture"]), ("linux", "amd64"))
        flat = [arg for call in docker for arg in call]
        for forbidden in ("push", "--push", "login", "prune", "run", "--secret", "--ssh", "rmi"):
            self.assertNotIn(forbidden, flat)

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
        flaky = dict(STOCK, go_test=1, go_test_log=go_test_log(TUNNEL_FLAKE))
        cases = {
            "repeat passes": (dict(flaky, retry_go_test=0), "candidate", 1),
            "repeat fails": (dict(flaky, retry_go_test=1), "stock-failed", 1),
            "another test also failed": (dict(flaky, retry_go_test=0, go_test_log=go_test_log(
                TUNNEL_FLAKE, (MODULE + "/internal/api", "TestServerRoutes", "    routes_test.go:9: boom\n"))), "stock-failed", 0),
        }
        for name, (stock, status, repeats) in cases.items():
            with self.subTest(name):
                out = self.output()
                code, result, docker, _ = self.build(out, {"stock": stock, "patched": PATCHED})
                self.assert_status(code, result, status)
                self.assertEqual(sum(1 for call in docker if "retest-result" in call), repeats)
                with open(os.path.join(out, "stock", "go-test.log")) as handle:
                    self.assertEqual(handle.read(), stock["go_test_log"])


class KnownFlakeTest(unittest.TestCase):
    def test_only_reproduced_upstream_flakes_allow_a_repeat(self):
        flakes, reason = bc.known_flakes_only(go_test_log(TUNNEL_FLAKE, AISTUDIO_FLAKE), 1)
        self.assertEqual((sorted(flakes), reason), (sorted([TUNNEL_FLAKE[1], AISTUDIO_FLAKE[1]]), None))

        config = MODULE + "/internal/config"
        refused = {
            "same test, different failure": (go_test_log((TUNNEL_FLAKE[0], TUNNEL_FLAKE[1],
                '    server_tunnel_test.go:158: unexpected initial server_list: {"type":"server_list","servers":[{"uuid":"srv-b1"}]}\n')), 1),
            "another test also failed": (go_test_log(TUNNEL_FLAKE, (config, "TestLoad", "    load_test.go:3: boom\n")), 1),
            "a package failed to build": (go_test_log(TUNNEL_FLAKE, extra=[{"ImportPath": config, "Action": "build-fail"}]), 1),
            "a package failed outside any test": (go_test_log(TUNNEL_FLAKE, extra=[{"Action": "fail", "Package": config}]), 1),
            "a subtest that never flaked": (go_test_log((AISTUDIO_FLAKE[0], AISTUDIO_TEST + "/http_resp", AISTUDIO_FLAKE[2])), 1),
            "the flake's parent failed on its own": (go_test_log(AISTUDIO_FLAKE, parent_output="    aistudio_executor_test.go:700: setup broke\n"), 1),
            "the flake panicked": (go_test_log((TUNNEL_FLAKE[0], TUNNEL_FLAKE[1], TUNNEL_FLAKE[2] + "panic: send on closed channel\n")), 1),
            "the package crashed outside the flake": (go_test_log(TUNNEL_FLAKE, extra=[
                {"Action": "output", "Package": TUNNEL_FLAKE[0], "Output": "fatal error: concurrent map writes\n"}]), 1),
            "output that is not a test event": (go_test_log(TUNNEL_FLAKE) + "go: inconsistent vendoring\n", 1),
            "the suite timed out": (go_test_log(TUNNEL_FLAKE), 124),
            "no test failed": (go_test_log(), 1),
        }
        for name, (log, code) in refused.items():
            with self.subTest(name):
                flakes, reason = bc.known_flakes_only(log, code)
                self.assertIsNone(flakes)
                self.assertTrue(reason)


if __name__ == "__main__":
    unittest.main()
