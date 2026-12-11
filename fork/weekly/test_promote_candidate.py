import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import build_candidate as bc  # noqa: E402
import test_build_candidate as tbc  # noqa: E402

SCRIPT = os.path.join(HERE, "promote_candidate.py")

FAKE_LANE = r'''
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def record(event, **details):
    with open(HERE / "events.jsonl", "a") as handle:
        handle.write(json.dumps(dict(details, event=event)) + "\n")


def state():
    return json.loads((HERE / "state.json").read_text())


def load_config(path):
    return json.loads(Path(path).read_text())


def latest_official_release():
    current = state()
    calls = current.get("release_calls", 0)
    (HERE / "state.json").write_text(json.dumps(dict(current, release_calls=calls + 1)))
    return tuple(current["releases"][min(calls, len(current["releases"]) - 1)])


def verify_patch_pins(cfg):
    if state().get("branch_moved"):
        raise RuntimeError("the fork branch moved")


def read_build_output(output, expected, returncode):
    result = json.loads((output / "result.json").read_text())
    receipt = json.loads((output / "receipt.json").read_text())
    pins = {"tag": receipt["upstream"]["tag"], "upstream_commit": receipt["upstream"]["commit"],
            "patch_ref": receipt["patch"]["ref"], "patch_tip": receipt["patch"]["tip"],
            "patch_base_tag": receipt["patch"]["base_tag"], "patch_base_commit": receipt["patch"]["base_commit"]}
    if returncode != 0 or result["status"] != "candidate" or result["inputs"] != expected or pins != expected:
        raise RuntimeError("fake parser: not the requested candidate")
    archive = output / receipt["archive"]["file"]
    data = archive.read_bytes()
    if hashlib.sha256(data).hexdigest() != receipt["archive"]["sha256"] or len(data) != receipt["archive"]["size"]:
        raise RuntimeError("fake parser: archive hash or size does not match its receipt")
    return {"status": "candidate", "image_tag": receipt["image"]["local_tag"], "runtime_id": receipt["image"]["config_digest"],
            "archive": archive, "archive_sha256": receipt["archive"]["sha256"]}


def build_candidate(cfg, expected, run_dir):
    record("builder ran")
    raise RuntimeError("the real builder must not run")
'''

FAKE_UPDATER = r'''
import hashlib
import sys
import tempfile
from pathlib import Path

CLAUDE_LANE_CONFIG = Path(__file__).resolve().parent / "lane.json"


def main():
    import cliproxyapi_claude_lane as lane
    lane.record("main", argv=sys.argv)
    cfg = lane.load_config(CLAUDE_LANE_CONFIG)
    tag, commit = lane.latest_official_release()
    expected = dict({key: cfg[key] for key in ("patch_base_tag", "patch_base_commit", "patch_ref", "patch_tip")},
                    tag=tag, upstream_commit=commit)
    run_dir = Path(tempfile.mkdtemp(dir=cfg["staging_dir"]))
    tamper = lane.state().get("tamper_archive")
    if tamper:
        with open(tamper, "ab") as handle:
            handle.write(b"x")
    try:
        returned = lane.build_candidate(cfg, expected, run_dir)
    except RuntimeError as err:
        lane.record("failed", reason=str(err), run_dir=str(run_dir))
        return 1
    copies = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in (run_dir / "output").iterdir()}
    lane.record("deployed", run_dir=str(run_dir), archive=str(returned["archive"]), copies=copies)
    returned["archive"].unlink()
    return 0
'''


def sha256(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def write(path, text, mode=0o644):
    with open(path, "w") as handle:
        handle.write(text)
    os.chmod(path, mode)


def tree(path):
    def entry(full):
        info = os.lstat(full)
        return info.st_mode, info.st_mtime_ns, sha256(full) if stat.S_ISREG(info.st_mode) else None

    found = {".": entry(path)}
    for folder, dirs, files in os.walk(path):
        for name in dirs + files:
            found[os.path.relpath(os.path.join(folder, name), path)] = entry(os.path.join(folder, name))
    return found


class PromoteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = os.path.realpath(cls.tmp.name)
        link_target = os.path.join(cls.root, "link-target")
        write(link_target, "")
        cls.fx = fx = tbc.Fixture(os.path.join(cls.root, "fixture"), link_target)
        docker_bin = os.path.join(cls.root, "bin")
        os.makedirs(docker_bin)
        write(os.path.join(docker_bin, "docker"), tbc.FAKE_DOCKER, 0o755)
        write(os.path.join(docker_bin, "scenario.json"), json.dumps({"stock": tbc.STOCK, "patched": tbc.PATCHED}))
        cls.built = os.path.join(cls.root, "built")
        os.mkdir(cls.built)
        os.chmod(cls.built, 0o700)
        argv = ["--tag", "v1.1.0", "--upstream-commit", fx.sha["v1.1.0"], "--patch-base-tag", "v1.0.0",
                "--patch-base-commit", fx.sha["v1.0.0"], "--patch-ref", "refs/heads/soonest-reset",
                "--patch-tip", fx.sha["patch"], "--output", cls.built]
        with mock.patch.object(bc, "OFFICIAL_URL", "file://" + fx.upstream), \
                mock.patch.object(bc, "FORK_URL", "file://" + fx.fork), \
                mock.patch.object(bc, "LOCK_DIR", os.path.join(cls.root, "lock")), \
                mock.patch.object(bc, "SAFE_PATH", docker_bin + os.pathsep + bc.SAFE_PATH), \
                mock.patch.object(bc, "UPSTREAM_DOCKERFILE_SHA256", hashlib.sha256(tbc.DOCKERFILE).hexdigest()), \
                mock.patch.object(bc, "KNOWN_FLAKES", ()), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = bc.main(argv)
        if code != 0:
            with open(os.path.join(cls.built, "result.json")) as handle:
                raise AssertionError("the fixture build failed: " + handle.read())

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def env(self):
        root = tempfile.mkdtemp(dir=self.root)
        env = types.SimpleNamespace(root=root, output=os.path.join(root, "output"), adapter=os.path.join(root, "adapter"),
                                    builder=os.path.join(root, "builder"), staging=os.path.join(root, "staging"))
        shutil.copytree(self.built, env.output, symlinks=True)
        os.chmod(env.output, 0o700)
        os.mkdir(env.builder)
        for name in bc.BUILDER_FILES:
            shutil.copyfile(os.path.join(HERE, name), os.path.join(env.builder, name))
        os.mkdir(env.staging, 0o700)
        os.mkdir(env.adapter)
        os.chmod(env.adapter, 0o775)
        write(os.path.join(env.adapter, "cliproxyapi_claude_lane.py"), FAKE_LANE)
        write(os.path.join(env.adapter, "truenas_weekly_apps.py"), FAKE_UPDATER)
        fx = self.fx
        self.update(env, "lane.json", {"patch_ref": "refs/heads/soonest-reset", "patch_tip": fx.sha["patch"],
                                       "patch_base_tag": "v1.0.0", "patch_base_commit": fx.sha["v1.0.0"],
                                       "builder": os.path.join(env.builder, "build_candidate.py"), "staging_dir": env.staging})
        self.update(env, "state.json", {"releases": [["v1.1.0", fx.sha["v1.1.0"]]]})
        return env

    def update(self, env, name, values):
        path = os.path.join(env.adapter, name)
        current = {}
        if os.path.exists(path):
            with open(path) as handle:
                current = json.load(handle)
        write(path, json.dumps(dict(current, **values)))

    def receipt(self, env):
        with open(os.path.join(env.output, "receipt.json")) as handle:
            return json.load(handle)

    def archive(self, env):
        return os.path.join(env.output, self.receipt(env)["archive"]["file"])

    def promote(self, env, *options):
        proc = subprocess.run([sys.executable, "-I", "-B", SCRIPT, "--adapter-dir", env.adapter, "--output", env.output, *options],
                              capture_output=True, text=True, timeout=300)
        events = []
        path = os.path.join(env.adapter, "events.jsonl")
        if os.path.exists(path):
            with open(path) as handle:
                events = [json.loads(line) for line in handle]
        return proc, events

    def test_check_reports_the_verified_candidate_and_changes_nothing(self):
        env = self.env()
        receipt, digest = self.receipt(env), sha256(self.archive(env))
        before = {path: tree(path) for path in (env.output, env.staging, env.builder)}
        proc, events = self.promote(env)
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        self.assertEqual(len(proc.stdout.splitlines()), 1)
        self.assertEqual(json.loads(proc.stdout), {
            "status": "verified", "tag": "v1.1.0", "upstream_commit": self.fx.sha["v1.1.0"],
            "patch_ref": "refs/heads/soonest-reset", "patch_tip": self.fx.sha["patch"],
            "candidate_commit": receipt["candidate"]["commit"], "image_tag": receipt["image"]["local_tag"],
            "runtime_id": receipt["image"]["config_digest"], "archive": receipt["archive"]["file"], "archive_sha256": digest})
        self.assertEqual({path: tree(path) for path in before}, before)
        self.assertEqual(events, [])

    def test_apply_hands_the_updater_private_copies_and_keeps_the_originals(self):
        env = self.env()
        archive = self.archive(env)
        name, digest = os.path.basename(archive), sha256(archive)
        originals = {item: sha256(os.path.join(env.output, item)) for item in ("result.json", "receipt.json", name)}
        before = tree(env.output)
        proc, events = self.promote(env, "--apply", "--archive-sha256", digest)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([event["event"] for event in events], ["main", "deployed"])
        self.assertEqual(events[0]["argv"], [os.path.join(env.adapter, "truenas_weekly_apps.py"), "--claude-only"])
        copies = os.path.join(events[1]["run_dir"], "output")
        self.assertEqual(events[1]["copies"], originals)
        self.assertEqual(events[1]["archive"], os.path.join(copies, name))
        self.assertEqual(stat.S_IMODE(os.stat(copies).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(copies, "receipt.json")).st_mode), 0o600)
        with open(os.path.join(events[1]["run_dir"], "builder.log")) as handle:
            log = handle.read()
        self.assertIn(env.output, log)
        self.assertIn(digest, log)
        self.assertFalse(os.path.exists(os.path.join(copies, name)))
        self.assertEqual(tree(env.output), before)

    def test_apply_needs_the_independently_recorded_archive_digest(self):
        cases = {"digest missing": ((), 2), "digest of other bytes": (("--archive-sha256", hashlib.sha256(b"x").hexdigest()), 3),
                 "digest in upper case": (("--archive-sha256", "A" * 64), 2)}
        for name, (options, code) in cases.items():
            with self.subTest(name):
                env = self.env()
                proc, events = self.promote(env, "--apply", *options)
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertIn("--archive-sha256", proc.stderr)
                self.assertEqual(events, [])

    def test_hand_over_refuses_what_changed_after_the_check(self):
        cases = {"the updater resolved another release": (
                     lambda env: {"releases": [["v1.1.0", self.fx.sha["v1.1.0"]], ["v1.2.0", self.fx.sha["v1.2.0"]]]},
                     "another release"),
                 "the archive changed after the check": (lambda env: {"tamper_archive": self.archive(env)},
                                                         "does not have the SHA-256 given with --archive-sha256")}
        for name, (state, needle) in cases.items():
            with self.subTest(name):
                env = self.env()
                digest = sha256(self.archive(env))
                self.update(env, "state.json", state(env))
                proc, events = self.promote(env, "--apply", "--archive-sha256", digest)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertEqual([event["event"] for event in events], ["main", "failed"])
                self.assertIn(needle, events[1]["reason"])

    def test_refuses_before_the_updater_runs_when_the_candidate_is_not_proven(self):
        fx = self.fx

        def append(*parts):
            with open(os.path.join(*parts), "ab") as handle:
                handle.write(b"x")

        def flip_archive(env):
            with open(self.archive(env), "r+b") as handle:
                data = bytearray(handle.read())
                data[len(data) // 2] ^= 0xFF
                handle.seek(0)
                handle.write(data)

        def record_repeat(env):
            receipt = self.receipt(env)
            receipt["lanes"]["stock"]["go_test"].update(exit=1, known_flakes=[tbc.TUNNEL_TEST],
                                                       repeat={"exit": 0, "log_sha256": hashlib.sha256(b"").hexdigest()})
            write(os.path.join(env.output, "receipt.json"), json.dumps(receipt), 0o600)
            for name, text in (("go-test.exit", "1\n"), ("go-test-retry.log", ""), ("go-test-retry.exit", "0\n")):
                write(os.path.join(env.output, "stock", name), text)

        def link_result(env):
            moved = os.path.join(env.root, "result.json")
            os.rename(os.path.join(env.output, "result.json"), moved)
            os.symlink(moved, os.path.join(env.output, "result.json"))

        def open_adapter(env):
            shared = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, shared)
            os.chmod(shared, 0o755)
            moved = os.path.join(os.path.realpath(shared), "adapter")
            shutil.move(env.adapter, moved)
            env.adapter = moved

        cases = {
            "official tag now points to another commit": (
                lambda env: self.update(env, "state.json", {"releases": [["v1.1.0", fx.sha["v1.0.0"]]]}), "not the requested"),
            "patch branch moved": (lambda env: self.update(env, "state.json", {"branch_moved": True}), "the fork branch moved"),
            "approved tip is not the built one": (lambda env: self.update(env, "lane.json", {"patch_tip": fx.sha["p1"]}),
                                                  "not the requested"),
            "go test log changed": (lambda env: append(env.output, "stock", "go-test.log"), "stock/go-test.log or go-test.exit"),
            "go test repeated after a known flake": (record_repeat, "rebuild into a new output folder"),
            "archive changed": (flip_archive, "archive hash or size"),
            "tested binary changed": (lambda env: append(env.output, "patched", "checked", "tested", "CLIProxyAPI"),
                                      "the tested binary, the packaged binary and the receipt disagree"),
            "installed builder changed": (lambda env: append(env.builder, "lane.sh"), "installed builder files differ"),
            "result.json is a symlink": (link_result, "result.json is not a regular file reached without symlinks"),
            "output folder open to the group": (lambda env: os.chmod(env.output, 0o750), "must be private to this user"),
            "adapter writable by the group with no private folder above it": (open_adapter, "can be changed by others"),
        }
        for name, (change, needle) in cases.items():
            with self.subTest(name):
                env = self.env()
                digest = sha256(self.archive(env))
                change(env)
                proc, events = self.promote(env, "--apply", "--archive-sha256", digest)
                self.assertEqual((proc.returncode, proc.stdout), (3, ""), proc.stderr)
                self.assertTrue(proc.stderr.startswith("refused: "), proc.stderr)
                self.assertIn(needle, proc.stderr)
                self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
