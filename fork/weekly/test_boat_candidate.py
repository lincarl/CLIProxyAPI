import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
SNAPSHOT = "239087a4-9331-4f15-992b-99d631a71036"
TEMPLATE = "cliproxyapi-builder-base"
BOX = "bx_23456789"
REMOTE = "/home/user/cliproxyapi-build-check"
FILES = ("build_candidate.py", "lane.sh", "lane.Dockerfile", "runtime.Dockerfile", "netcheck.py")
PINS = dict(tag="v1.1.0", upstream_commit="a" * 40, patch_base_tag="v1.0.0",
            patch_base_commit="b" * 40, patch_ref="refs/heads/patches/reviewed", patch_tip="c" * 40)
ARCHIVE = "cliproxyapi-v1.1.0-soonest-reset-dddddddddddd.tar.gz"


def emit(value):
    print(json.dumps(value), flush=True)


def fake_boat(args):
    home = Path(os.environ["HOME"])
    case = (home / "case").read_text()
    with (home / "calls").open("a") as log:
        print(json.dumps(args), file=log)
    assert "--no-update" in args and "--json" in args
    for flag in ("--no-update", "--json"):
        args.remove(flag)
    for flag, variable, expected in (("--org", "BOAT_ORG", "personal"), ("--api-url", "BOAT_API_URL", "https://boat.dev")):
        if flag in args:
            i = args.index(flag)
            assert args[i+1] == expected
            del args[i:i+2]
        else:
            assert os.environ.get(variable, expected if variable == "BOAT_API_URL" else None) == expected
    assert all(k not in os.environ for k in ("BOAT_API_KEY", "SSH_AUTH_SOCK", "GH_TOKEN", "HTTPS_PROXY"))
    command, *args = args
    if command == "snapshots":
        changed = case == "wrong-snapshot" or case == "retargeted" and (home / "clone").exists()
        emit({"named": [{"name": TEMPLATE, "snapshotId": SNAPSHOT if not changed else "other"}]})
    elif command == "new":
        for flag, value in (("--from", TEMPLATE), ("--visibility", "private"), ("--type", "default"), ("--ttl", "3600")):
            assert args[args.index(flag) + 1] == value
        assert {"--no-env", "--no-snapshots", "project=cliproxyapi"} <= set(args)
        name = args[args.index("--name") + 1]
        labels = dict(args[i+1].split("=", 1) for i, arg in enumerate(args) if arg == "--label")
        (home / "clone").write_text(json.dumps(dict(id=BOX, name=name, labels=labels)))
        if case in ("no-id", "ambiguous"):
            return 1
        emit({"event": "created", "id": BOX if case != "bad-id" else "../somewhere"})
        if case == "truncated":
            print('{"event":')
            return 1
        emit({"event": "ready", "id": BOX if case != "changed-id" else "bx_98765432"})
    elif command == "info":
        assert args == [BOX]
        row = json.loads((home / "clone").read_text())
        emit({"sandbox": dict(row, access="owner", snapshots=case == "snapshots-on",
                              team="shared" if case == "team" else None, holdsCreatorLogins=case == "logins")})
    elif command == "list":
        row = json.loads((home / "clone").read_text())
        assert args == ["--all", "--label", "run=" + row["labels"]["run"]]
        rows = [row] if case != "ambiguous" else [row, dict(row, id="bx_98765432")]
        if (home / "deleted").exists() and case != "delete-visible":
            rows = []
        emit({"sandboxes": [dict(row, id="bx_98765432", name="another-job"), *rows]})
    elif command == "delete":
        assert args == [BOX, "--yes"]
        if case == "delete-error":
            return 1
        (home / "deleted").touch()
        emit({"ok": True})
    elif command == "exec":
        assert args[0] == BOX
        if "--status" in args:
            assert args[-1] == "123"
            if case == "status-errors":
                queue = home / "status-errors.json"
                errors = json.loads(queue.read_text())
                if errors:
                    emit(errors.pop(0))
                    queue.write_text(json.dumps(errors))
                    return 1
            if case == "interrupted":
                os.kill(os.getppid(), signal.SIGTERM)
            if case == "transport" or case == "transient" and not (home / "status-failed").exists():
                (home / "status-failed").touch()
                print("secret-api-response", file=sys.stderr)
                return 10
            if case == "bad-status":
                print('{"running":')
                return 0
            emit(dict(status="lost" if case == "lost" else "exited", running=False, finishedAt="2026-01-01T00:00:00Z",
                      pid=234 if case == "other-process" else 123, processId=123,
                      exitCode=int((home / "exit").read_text()), stdout="remote build output", stderr="remote error tail"))
        else:
            index = args.index("--")
            shell, = args[index+1:]
            proc = subprocess.run(shell.replace("/home/user/", str(home / "sandbox") + "/"),
                                  shell=True, cwd=home / "sandbox", capture_output=True, text=True)
            if "--detach" in args:
                (home / "exit").write_text(str(proc.returncode))
                emit(dict(processId=123, pid=123))
            else:
                emit(dict(exitCode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr))
                return proc.returncode
    elif command == "files":
        action, box, remote, destination = args
        if action == "put":
            assert box == BOX
            target = home / "sandbox" / Path(destination).relative_to("/home/user")
            assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
            assert not target.exists()
            if target.name == "lane.sh" and case == "second-upload-fails":
                return 1
            shutil.copyfile(remote, target)
            target.chmod(0o644)
            if target.name == "lane.sh":
                if case == "bad-upload":
                    target.write_bytes(b"partial")
                if case == "linked-upload":
                    (home / "alias").hardlink_to(target)
                if case == "unexpected-stage-file":
                    (target.parent / "extra").touch()
                if case == "changed-original":
                    (target.parent.parent / "netcheck.py").write_bytes(b"drift")
                if case == "changed-manifest":
                    (target.parent.parent / "SHA256SUMS").write_bytes(b"drift")
            emit({"bytes": Path(remote).stat().st_size})
            return 0
        assert action == "get" and box == BOX
        parts = Path(remote).relative_to(REMOTE)
        assert ".." not in parts.parts
        source = home / "sandbox" / "cliproxyapi-build-check" / parts
        if not source.is_file():
            return 1
        if case == "short-read" and remote.endswith(".tar.gz"):
            Path(destination + ".boat-part").write_bytes(b"partial")
        shutil.copyfile(source, destination)
        size = source.stat().st_size
        emit({"bytes": size + (case == "short-read" and remote.endswith(".tar.gz"))})
    else:
        raise AssertionError(command)
    return 0


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


sys.path.insert(0, str(HERE))


class BoatTest(unittest.TestCase):
    def setUp(self, go_log=None):
        historical = go_log is not None
        if go_log is None:
            from test_build_candidate import passing_go_log
            go_log = passing_go_log
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.output = self.home / "out"
        self.output.mkdir(mode=0o700)
        self.fixture = self.home / "fixture"
        self.tools = tools = self.home / "sandbox/cliproxyapi-builder"
        tools.mkdir(parents=True)
        for name in FILES:
            shutil.copyfile(HERE / name, tools / name)
        for lane in ("stock", "patched"):
            folder = self.fixture / lane
            folder.mkdir(parents=True)
            (folder / "go-test.log").write_text(go_log(lane))
            (folder / "go-test.exit").write_text("0\n")
        binary = self.fixture / "patched/checked/tested/CLIProxyAPI"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"tested")
        archive = self.fixture / ARCHIVE
        archive.write_bytes(b"opaque archive")
        self.result = dict(status="candidate", exit_code=0, inputs=PINS, reason="fixture reason", stage="package",
                           details={"receipt": "receipt.json"})
        bundle = self.fixture / "candidate.bundle"
        bundle.write_bytes(b"tested history")
        self.receipt = dict(tag=PINS["tag"], upstream={"tag": PINS["tag"], "commit": PINS["upstream_commit"],
                                                      "repository": "https://github.com/router-for-me/CLIProxyAPI.git"},
                            patch={"base_tag": PINS["patch_base_tag"], "base_commit": PINS["patch_base_commit"],
                                   "tip": PINS["patch_tip"], "ref": PINS["patch_ref"],
                                   "repository": "https://github.com/lincarl/CLIProxyAPI.git"},
                            candidate={"commit": "d" * 40, "bundle": "candidate.bundle", "bundle_sha256": digest(bundle)},
                            build={"builder_files": {n: digest(tools/n) for n in FILES}},
                            lanes={lane: {"go_test": {"exit": 0, "repeat": None, "known_flakes": [],
                                                       "log_sha256": digest(self.fixture/lane/"go-test.log"),
                                                       "network": [{"network": "cliproxyapi-weekly-tests", "isolated": True}]}}
                                   for lane in ("stock", "patched")},
                            archive={"file": ARCHIVE, "size": archive.stat().st_size, "sha256": digest(archive)},
                            binary={"sha256": digest(binary)})
        launcher = tools / "run-weekly-builder"
        launcher.write_text("""#!/usr/bin/python3 -I
import json, os, shutil, stat, sys
from pathlib import Path
home = Path(os.environ["HOME"])
args = dict(zip(sys.argv[1::2], sys.argv[2::2], strict=True))
out = Path(args.pop("--output"))
assert {k[2:].replace("-", "_"): v for k,v in args.items()} == json.loads((home/"pins").read_text())
assert out == home/"sandbox/cliproxyapi-build-check" and stat.S_IMODE(out.stat().st_mode) == 0o700
shutil.copytree(home/"fixture", out, dirs_exist_ok=True)
sys.exit(int((home/"code").read_text()))
""")
        launcher.chmod(0o700)
        if not historical:
            tools.chmod(0o700)
            for name in FILES:
                (tools / name).chmod(0o600)
            launcher.write_text(launcher.read_text().replace("home = Path", """import subprocess
subprocess.run(["/usr/bin/sha256sum", "--check", "SHA256SUMS"], cwd=Path(__file__).parent, check=True)
home = Path"""))
            launcher.chmod(0o500)
            self.write_manifest()
        self.launcher_sha256 = digest(launcher)
        (self.home / "pins").write_text(json.dumps(PINS))
        boat = self.home / "boat"
        boat.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                                                       "--fake-boat"]) + ' "$@"\n')
        boat.chmod(0o700)

    def write_manifest(self):
        manifest = self.tools / "SHA256SUMS"
        manifest.write_bytes(subprocess.check_output(["sha256sum", *FILES, "run-weekly-builder"], cwd=self.tools))
        manifest.chmod(0o644)

    def original_tools(self):
        base = "14fafbe76bfe8178f91c13e4a28894f9212df1b2"
        for name in ("build_candidate.py", "lane.sh"):
            (self.tools / name).write_bytes(subprocess.check_output(
                ["git", "--no-replace-objects", "show", f"{base}:fork/weekly/{name}"], cwd=HERE))
        self.write_manifest()

    def invoke(self, case="normal", code=0, stderr_pipe=subprocess.PIPE, adapter_dir=None, **overrides):
        (self.fixture / "result.json").write_text(json.dumps(self.result))
        (self.fixture / "receipt.json").write_text(json.dumps(self.receipt))
        (self.home / "case").write_text(case)
        (self.home / "code").write_text(str(code))
        values = {**PINS, "output": str(self.output), "snapshot_id": SNAPSHOT,
                  "launcher_sha256": self.launcher_sha256, **overrides}
        args = [s for k, v in values.items() if v is not None for s in ("--" + k.replace("_", "-"), v)]
        env = dict(PATH=f"{self.home}:/usr/bin:/bin", HOME=str(self.home), SSH_AUTH_SOCK="unrelated",
                   BOAT_API_URL="https://invalid.invalid", BOAT_ORG="unrelated", BOAT_API_KEY="unrelated",
                   GH_TOKEN="unrelated", HTTPS_PROXY="unrelated")
        proc = subprocess.run([sys.executable, "-I", "-B", str((adapter_dir or HERE) / "boat_candidate.py"), *args],
                              env=env, stdout=subprocess.PIPE, stderr=stderr_pipe, text=True, timeout=30)
        self.assertNotIn("secret-api-response", proc.stdout + (proc.stderr or ""))
        calls = self.home / "calls"
        self.calls = [json.loads(row) for row in calls.read_text().splitlines()] if calls.exists() else []
        return proc

    def test_candidate_keeps_recovery_evidence_private_and_byte_identical(self):
        proc = self.invoke()
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        self.assertFalse(any("put" in cmd for cmd in self.calls))
        for file in self.fixture.rglob("*"):
            if file.is_file():
                copy = self.output / file.relative_to(self.fixture)
                self.assertEqual(copy.read_bytes(), file.read_bytes())
                self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        self.assertTrue((self.home / "deleted").exists())

    def test_original_clone_gets_only_reviewed_builder_and_lane_before_launch(self):
        expected = (self.tools / "SHA256SUMS").read_bytes()
        self.original_tools()
        proc = self.invoke()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        puts = [cmd for cmd in self.calls if "put" in cmd]
        self.assertEqual([Path(cmd[-1]).name for cmd in puts], ["build_candidate.py", "lane.sh"])
        self.assertEqual((self.tools / "SHA256SUMS").read_bytes(), expected)
        for name in FILES:
            self.assertEqual((self.tools / name).read_bytes(), (HERE / name).read_bytes())
            self.assertEqual(stat.S_IMODE((self.tools / name).stat().st_mode), 0o600)
        self.assertEqual(set(p.name for p in self.tools.iterdir()), {*FILES, "run-weekly-builder", "SHA256SUMS"})
        self.assertTrue((self.home / "deleted").exists())

    def test_untrusted_or_partly_updated_clone_never_uploads_or_launches(self):
        for case in ("manifest", "original-manifest", "symlink", "hardlink", "mode", "directory",
                     "mixed", "stale-manifest", "stale-stage", "snapshots-on", "team", "logins"):
            with self.subTest(case=case):
                self.setUp()
                if case in ("original-manifest", "mixed", "stale-manifest"):
                    self.original_tools()
                if case in ("manifest", "original-manifest"):
                    with (self.tools / "SHA256SUMS").open("ab") as file:
                        file.write(b"\n")
                elif case == "symlink":
                    path = self.tools / "run-weekly-builder"
                    path.symlink_to(path.rename(self.home / "original"))
                elif case == "hardlink":
                    (self.home / "alias").hardlink_to(self.tools / "SHA256SUMS")
                elif case == "mode":
                    (self.tools / "lane.sh").chmod(0o644)
                elif case == "directory":
                    self.tools.chmod(0o755)
                elif case == "mixed":
                    shutil.copyfile(HERE / "lane.sh", self.tools / "lane.sh")
                    self.write_manifest()
                elif case == "stale-manifest":
                    for name in FILES:
                        shutil.copyfile(HERE / name, self.tools / name)
                elif case == "stale-stage":
                    (self.tools / ".weekly-stage").mkdir()
                self.refused(case)
                self.assertFalse(any("put" in cmd or "--detach" in cmd for cmd in self.calls))

    def test_failed_or_changed_upload_leaves_both_originals_in_place(self):
        for case in ("second-upload-fails", "bad-upload", "linked-upload", "unexpected-stage-file",
                     "changed-original", "changed-manifest"):
            with self.subTest(case=case):
                self.setUp()
                self.original_tools()
                names = ("build_candidate.py", "lane.sh")
                originals = [digest(self.tools / name) for name in names]
                self.refused(case)
                self.assertEqual(sum("put" in cmd for cmd in self.calls), 2)
                self.assertFalse(any("--detach" in cmd for cmd in self.calls))
                self.assertEqual([digest(self.tools / name) for name in names], originals)

    def test_matching_local_and_remote_drift_is_refused_before_cloning(self):
        copy = self.home / "local"
        copy.mkdir()
        for name in (*FILES, "boat_candidate.py"):
            shutil.copyfile(HERE / name, copy / name)
        for folder in (copy, self.tools):
            (folder / "lane.sh").write_bytes(b"changed")
        self.write_manifest()
        self.receipt["build"]["builder_files"]["lane.sh"] = digest(copy / "lane.sh")
        proc = self.invoke(adapter_dir=copy)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("local builder", proc.stderr)
        self.assertEqual(self.calls, [])

    def test_hold_preserves_original_result_and_log_without_reading_receipt(self):
        self.result.update(status="stock-passes", exit_code=10, stage="stock", details={})
        self.assertEqual(self.invoke(code=10).returncode, 10)
        self.assertEqual((self.output/"result.json").read_bytes(), (self.fixture/"result.json").read_bytes())
        self.assertEqual((self.output/"stock/go-test.log").read_bytes(), (self.fixture/"stock/go-test.log").read_bytes())
        self.assertFalse(any(REMOTE+"/receipt.json" in cmd for cmd in self.calls))
        self.assertTrue((self.home / "deleted").exists())

    def test_candidate_refuses_even_a_previously_approved_repeat(self):
        for lane in ("stock", "patched"):
            with self.subTest(lane=lane):
                self.setUp()
                folder = self.fixture / lane
                shutil.copyfile(HERE / "testdata/tunnel-flake.jsonl", folder / "go-test.log")
                (folder / "go-test.exit").write_text("1\n")
                (folder / "go-test-retry.exit").write_text("0\n")
                (folder / "go-test-retry.log").write_text('{"Action":"pass","Package":"example"}\n')
                evidence = self.receipt["lanes"][lane]["go_test"]
                evidence.update(exit=1, known_flakes=["TestServerWebsocketTunnel_EndToEndAndTenantIsolation"],
                                log_sha256=digest(folder / "go-test.log"),
                                repeat={"exit": 0, "log_sha256": digest(folder / "go-test-retry.log")})
                evidence["network"].append(dict(evidence["network"][0]))
                self.refused("normal", reason=f"{lane} Go test")

    def test_rejects_empty_log_even_if_its_hash_matches(self):
        path = self.fixture / "patched/go-test.log"
        path.write_bytes(b"")
        self.receipt["lanes"]["patched"]["go_test"]["log_sha256"] = digest(path)
        self.refused("normal", reason="incomplete go test evidence")

    def test_rejects_replaced_quota_check_even_if_the_log_hash_matches(self):
        path = self.fixture / "patched/go-test.log"
        path.write_bytes(path.read_bytes().replace(b"TestRoutingQuotaSDKRenewalPreservesOwnerObservations",
                                                   b"TestRoutingQuotaSDKRenewalPreservesOwnerObservationsExtra"))
        self.receipt["lanes"]["patched"]["go_test"]["log_sha256"] = digest(path)
        self.refused("normal", reason="incomplete go test evidence")

    def test_invalid_cli_pins_never_start_boat(self):
        for values in (dict(snapshot_id="not-a-uuid"), dict(tag="v1/../bad"), dict(patch_tip="abc"),
                       dict(tag=PINS["patch_base_tag"]), dict(launcher_sha256=None), dict(launcher_sha256="bad")):
            with self.subTest(values=values):
                proc = self.invoke(**values)
                self.assertEqual(proc.returncode, 2)
                self.assertIn("usage:", proc.stderr)
                self.assertEqual(self.calls, [])

    def refused(self, case, deleted=True, *, code=0, reason=None):
        proc = self.invoke(case, code=code)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(json.loads((self.output/"result.json").read_text())["status"], "error")
        if reason:
            self.assertIn(reason, proc.stderr)
        self.assertEqual((self.home/"deleted").exists(), deleted)
        self.assertFalse((self.output/"receipt.json").exists())

    def test_wrong_snapshot_stops_before_create(self):
        self.refused("wrong-snapshot", deleted=False)
        self.assertFalse(any("new" in cmd for cmd in self.calls))

    def test_retargeted_snapshot_deletes_clone_before_exec(self):
        self.refused("retargeted")
        self.assertFalse(any("exec" in cmd for cmd in self.calls))

    def test_remote_builder_mismatch_stops_before_launch(self):
        (self.home/"sandbox/cliproxyapi-builder/lane.sh").write_text("other lane")
        self.refused("normal", reason="remote builder files differ")
        self.assertFalse((self.home/"exit").exists())

    def test_refuses_missing_top_level_builder_even_if_nested_files_match(self):
        root = self.home / "sandbox/cliproxyapi-builder"
        nested = root / "fork/weekly"
        nested.mkdir(parents=True)
        for name in FILES:
            (root / name).rename(nested / name)
        self.refused("normal")
        self.assertFalse((self.home / "exit").exists())

    def test_launcher_hash_mismatch_stops_before_launch(self):
        launcher = self.home / "sandbox/cliproxyapi-builder/run-weekly-builder"
        launcher.chmod(0o700)
        with launcher.open("a") as script:
            script.write("\n")
        launcher.chmod(0o500)
        self.write_manifest()
        self.refused("normal", reason="launcher SHA-256 differs")
        self.assertFalse((self.home / "exit").exists())

    def test_disagreeing_process_exit_rejects_candidate(self):
        self.refused("normal", code=10, reason="result disagrees")

    def test_untrusted_result_cannot_substitute_pins(self):
        self.result["inputs"] = dict(PINS, patch_tip="e"*40)
        self.refused("normal", reason="result disagrees")
        self.assertFalse(any(REMOTE+"/receipt.json" in cmd for cmd in self.calls))

    def test_receipt_must_match_builder_and_both_isolated_lanes(self):
        for key in ("builder", "stock-exit", "patched-network", "wrong-log", "wrong-binary", "wrong-archive"):
            with self.subTest(key=key):
                self.setUp()
                if key == "builder":
                    self.receipt["build"]["builder_files"]["netcheck.py"] = "0"*64
                elif key == "stock-exit":
                    self.receipt["lanes"]["stock"]["go_test"]["exit"] = 1
                elif key == "patched-network":
                    self.receipt["lanes"]["patched"]["go_test"]["network"][0]["isolated"] = False
                elif key == "wrong-log":
                    (self.fixture/"patched/go-test.log").write_bytes(b"partial")
                elif key == "wrong-binary":
                    self.receipt["binary"]["sha256"] = "0"*64
                else:
                    self.receipt["archive"]["sha256"] = "0"*64
                reasons = {"builder": "different builder", "stock-exit": "stock Go test", "patched-network": "isolated patched",
                           "wrong-log": "go-test.log differs", "wrong-binary": "CLIProxyAPI differs", "wrong-archive": ".tar.gz differs"}
                self.refused("normal", reason=reasons[key])

    def test_archive_path_only_comes_from_valid_commit_and_requested_tag(self):
        for field, value in (("commit", "/tmp/bad"), ("file", "../"+ARCHIVE), ("file", "/etc/passwd"),
                             ("file", ARCHIVE.replace("v1.1.0", "v1.1.1"))):
            with self.subTest(value=value):
                self.setUp()
                self.receipt["candidate" if field == "commit" else "archive"][field] = value
                self.refused("normal")
                self.assertFalse(any("get" in cmd and value in arg for cmd in self.calls for arg in cmd))

    def test_truncated_create_and_conflicting_ready_use_only_created_id(self):
        for case in ("truncated", "changed-id"):
            with self.subTest(case=case):
                self.setUp()
                self.refused(case)
                self.assertFalse(any("exec" in cmd for cmd in self.calls))
                self.assertEqual(sum("list" in cmd for cmd in self.calls), 1)
                self.assertIn("list", self.calls[-1])

    def test_create_without_an_id_reconciles_exactly_one_match_once(self):
        for case in ("no-id", "bad-id", "ambiguous"):
            with self.subTest(case=case):
                self.setUp()
                self.refused(case, deleted=case != "ambiguous")
                self.assertEqual(sum("new" in cmd for cmd in self.calls), 1)
                self.assertEqual(sum("list" in cmd for cmd in self.calls), 1 if case == "ambiguous" else 2)

    def test_transport_failure_lost_process_interruption_and_partial_transfer_fail_closed(self):
        reasons = {"transport": "Boat exec failed", "lost": "process exit", "other-process": "different process",
                   "interrupted": "interrupted", "short-read": "incomplete Boat download", "delete-error": "cleanup unconfirmed",
                   "delete-visible": "cleanup unconfirmed"}
        for case, reason in reasons.items():
            with self.subTest(case=case):
                self.setUp()
                self.refused(case, deleted=case != "delete-error", reason=reason)
                self.assertFalse(list(self.output.rglob("*.boat-part")))

    def test_only_transient_status_reads_are_retried_once(self):
        for case, code, polls in (("transient", 0, 2), ("transport", 1, 2), ("bad-status", 1, 1),
                                  ("other-process", 1, 1)):
            with self.subTest(case=case):
                self.setUp()
                self.assertEqual(self.invoke(case).returncode, code)
                self.assertEqual(sum("--status" in cmd for cmd in self.calls), polls)
                self.assertEqual(sum("--detach" in cmd for cmd in self.calls), 1)
                self.assertEqual(sum("new" in cmd for cmd in self.calls), 1)

    def test_structured_status_errors_allow_only_one_retry(self):
        retryable = {"ok": False, "status": 409, "retryable": True}
        unavailable = {"ok": False, "status": 503}
        fatal = {"ok": False, "status": 403, "retryable": False}
        for errors, code, polls in (([retryable], 0, 2), ([unavailable, unavailable], 1, 2), ([fatal], 1, 1)):
            with self.subTest(errors=errors):
                self.setUp()
                (self.home / "status-errors.json").write_text(json.dumps(errors))
                proc = self.invoke("status-errors")
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertEqual(sum("--status" in cmd for cmd in self.calls), polls)
                self.assertEqual(sum("--detach" in cmd for cmd in self.calls), 1)
                self.assertEqual(sum("new" in cmd for cmd in self.calls), 1)

    def test_receipt_pins_and_fixed_history_bundle_before_payloads(self):
        for key in ("upstream", "patch", "bundle", "bundle-digest"):
            with self.subTest(key=key):
                self.setUp()
                if key == "upstream":
                    self.receipt[key]["commit"] = "e" * 40
                elif key == "patch":
                    self.receipt[key]["base_tag"] = "v9.0.0"
                elif key == "bundle":
                    self.receipt["candidate"]["bundle"] = "../candidate.bundle"
                else:
                    (self.fixture / "candidate.bundle").write_bytes(b"corrupt")
                self.refused("normal")
                self.assertFalse((self.output / "candidate.bundle").exists())
                self.assertFalse(any(REMOTE + "/" + ARCHIVE in cmd for cmd in self.calls))
                if key != "bundle-digest":
                    self.assertFalse(any(REMOTE + "/candidate.bundle" in cmd for cmd in self.calls))

    def test_completed_failures_keep_diagnostics_and_the_primary_reason(self):
        logs = ("logs/git.log", "stock/checked/build/build.log", "stock/checked/build/gofmt.log",
                "stock/checked/contract/contract.log", "stock/go-test-retry.log")
        for code in (124, 137, 0):
            with self.subTest(code=code):
                self.setUp()
                for name in logs:
                    path = self.fixture / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("diagnostic\n")
                self.receipt["patch"]["tip"] = "0" * 40
                with open("/dev/full", "w") as broken_stderr:
                    proc = self.invoke(code=code, stderr_pipe=broken_stderr)
                self.assertEqual(proc.returncode, 1)
                reason = json.loads((self.output / "result.json").read_text())["reason"]
                self.assertIn(str(code) if code else "pins", reason)
                self.assertIn("remote error tail", (self.output / "boat-command.log").read_text())
                for name in logs:
                    self.assertEqual((self.output / name).read_text(), "diagnostic\n")

    def test_oversize_download_discards_partial_file(self):
        with (self.fixture / ARCHIVE).open("wb") as file:
            file.truncate(3 << 20)
        self.refused("normal", reason="Boat download failed for " + ARCHIVE)
        self.assertFalse((self.output / ARCHIVE).exists())
        self.assertFalse(list(self.output.rglob("*.part")))

    def test_stock_failure_keeps_remote_exit_and_result_when_diagnostics_fail(self):
        self.result.update(status="stock-failed", exit_code=5, stage="stock", details={})
        (self.fixture / "stock/go-test.log").unlink()
        proc = self.invoke(code=5)
        self.assertEqual(proc.returncode, 5)
        self.assertIn("diagnostic unavailable: stock/go-test.log", proc.stderr)
        self.assertEqual(json.loads((self.output / "result.json").read_text()), self.result)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--fake-boat"]:
        sys.exit(fake_boat(sys.argv[2:]))
    unittest.main()
