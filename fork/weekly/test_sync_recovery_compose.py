import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().with_name("sync_recovery_compose.py")
sys.path.insert(0, str(SCRIPT.parent))
import sync_recovery_compose as src  # noqa: E402
OLD = "registry.example/app/web:1.2.3"
OLD_ID = "sha256:" + "01" * 32
NEW = "sha256:" + "ab" * 32
OTHER = "sha256:" + "cd" * 32
XATTR = "user.test-acl"
YAML = """services:
  web:
    image: @IMAGE@
    pull_policy: never
    restart: unless-stopped
    environment:
      TZ: Etc/UTC
      LOG_LEVEL: info
    ports:
      - "8080:8080"
    volumes:
      - ./data:/data
"""
IMAGE_LINE = f"    image: {OLD}\n"
JSON_CRLF = (
    '{\r\n  "services": {\r\n    "web": {\r\n      "image": "@IMAGE@",\r\n'
    '      "pull_policy": "never"\r\n    }\r\n  }\r\n}\r\n'
)
FAKE_DOCKER = """#!{python} -I
import json, os, pathlib, sys
here = pathlib.Path(__file__).parent
(here / "call.json").write_text(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ)}}))
answer = json.loads((here / "answer.json").read_text())
sys.stdout.write(answer["stdout"])
sys.exit(answer["code"])
"""


def sha(data):
    return hashlib.sha256(data).hexdigest()


def state(path):
    st = path.stat()
    return path.read_bytes(), st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode), {n: os.getxattr(path, n) for n in os.listxattr(path)}


class SyncRecoveryComposeTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.app, self.bin = self.root / "app", self.root / "bin"
        for folder in (self.app, self.bin, self.root / "backups"):
            folder.mkdir()
        self.compose = self.app / "compose.yaml"
        self.backup = self.root / "backups" / "compose.yaml.bak"
        docker = self.bin / "docker"
        docker.write_text(FAKE_DOCKER.format(python=sys.executable))
        docker.chmod(0o755)
        self.answer(True, NEW)
        self.write(YAML.replace("@IMAGE@", OLD))

    def answer(self, running, image, code=0):
        stdout = json.dumps({"Id": "f" * 64, "State": {"Running": running}, "Image": image}) + "\n"
        (self.bin / "answer.json").write_text(json.dumps({"stdout": stdout, "code": code}))

    def write(self, text):
        self.compose.write_bytes(text.encode())
        self.compose.chmod(0o640)
        os.setxattr(self.compose, XATTR, b"acl-blob")

    def run_tool(self, *extra, compose=None, old=OLD, new=NEW, apply=True):
        args = ["--compose", str(compose or self.compose), "--container", "demo-web", "--old", old, "--new", new,
                "--docker", str(self.bin / "docker")]
        if apply:
            args += ["--apply", "--backup", str(self.backup)]
        return subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), *args, *extra], capture_output=True, text=True)

    def assert_refused(self, reason, **run_args):
        before, backup_existed = state(self.compose), self.backup.exists()
        result = self.run_tool(**run_args)
        self.assertEqual((result.returncode, result.stdout), (3, ""), result.stderr)
        self.assertTrue(result.stderr.startswith("refused: "), result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertEqual(state(self.compose), before)
        self.assertEqual(self.backup.exists(), backup_existed)
        self.assertEqual([name for name in os.listdir(self.app) if name.startswith(".")], [])

    def assert_applied(self, template, old, line):
        self.write(template.replace("@IMAGE@", old))
        original = state(self.compose)
        result = self.run_tool(old=old)
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = template.replace("@IMAGE@", NEW).encode()
        self.assertEqual(json.loads(result.stdout), {
            "status": "updated", "line": line, "old": old, "new": NEW, "backup": str(self.backup),
            "sha256_before": sha(original[0]), "sha256_after": sha(expected)})
        self.assertEqual(original[3:], (0o640, {XATTR: b"acl-blob"}))
        self.assertEqual(state(self.compose), (expected, *original[1:]))
        self.assertEqual(state(self.backup), original)
        self.assertEqual(os.listdir(self.app), ["compose.yaml"])

    def test_check_reports_would_update_and_changes_nothing(self):
        before = state(self.compose)
        result = self.run_tool(apply=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "status": "would-update", "line": 3, "old": OLD, "new": NEW,
            "sha256_before": sha(before[0]), "sha256_after": sha(YAML.replace("@IMAGE@", NEW).encode())})
        self.assertEqual(state(self.compose), before)
        self.assertFalse(self.backup.exists())
        self.assertEqual(os.listdir(self.app), ["compose.yaml"])
        self.assertEqual(json.loads((self.bin / "call.json").read_text()), {
            "argv": ["container", "inspect", "--format", "{{json .}}", "demo-web"],
            "env": {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}})

    def test_apply_changes_only_the_yaml_image_value_and_keeps_mode_xattrs_and_backup(self):
        self.assert_applied(YAML, OLD, 3)

    def test_apply_changes_only_the_json_style_image_value_with_crlf_line_endings(self):
        self.assert_applied(JSON_CRLF, OLD_ID, 4)

    def test_already_synced_changes_nothing_and_writes_no_backup(self):
        self.write(YAML.replace("@IMAGE@", NEW))
        before = state(self.compose)
        result = self.run_tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "status": "already-synced", "line": 3, "old": OLD, "new": NEW,
            "sha256_before": sha(before[0]), "sha256_after": sha(before[0])})
        self.assertEqual(state(self.compose), before)
        self.assertFalse(self.backup.exists())
        self.assertEqual(os.listdir(self.app), ["compose.yaml"])

    def test_container_that_does_not_run_new_refuses(self):
        for name, answer, reason in [
            ("stopped", (False, NEW), "not running"),
            ("other image", (True, OTHER), "another image"),
            ("inspect fails", (True, NEW, 1), "exited with 1"),
        ]:
            with self.subTest(name):
                self.answer(*answer)
                self.assert_refused(reason)

    def test_image_text_inside_a_block_scalar_is_never_the_image(self):
        block = f"    environment:\n      DESCRIPTION: |\n        image: {OLD}\n"
        self.write(YAML.replace("@IMAGE@", OLD).replace("    environment:\n", block))
        original = self.compose.read_bytes()
        result = self.run_tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.compose.read_bytes(), original.replace(IMAGE_LINE.encode(), IMAGE_LINE.replace(OLD, NEW).encode(), 1))
        self.assertIn(f"        image: {OLD}\n".encode(), self.compose.read_bytes())
        self.backup.unlink()
        self.write(YAML.replace(IMAGE_LINE.replace(OLD, "@IMAGE@"), "").replace("    environment:\n", block))
        self.assert_refused("must have an image")

    def test_layout_drift_refuses(self):
        base = YAML.replace("@IMAGE@", OLD)
        for name, text, reason in [
            ("two services", base + "  worker:\n    image: busybox:1\n", "exactly one service"),
            ("service in a flow mapping", base + "  worker: {image: busybox:1}\n", "exactly one service"),
            ("build-based service", base.replace("    pull_policy", "    build: .\n    pull_policy"), "no build"),
            ("extended service", base.replace("    pull_policy", "    extends: base.yaml\n    pull_policy"), "no build or extends"),
            ("included Compose file", "include:\n  - other.yaml\n" + base, "includes other Compose files"),
            ("merge key", base.replace("    pull_policy: never", "    <<: {pull_policy: never}"), "merge key"),
            ("repeated image key", base.replace("    pull_policy", f"    image: {OLD}\n    pull_policy"), "repeats a key"),
            ("anchored image", base.replace(f"image: {OLD}", f"image: &web {OLD}"), "anchors or aliases"),
            ("folded block image", base.replace(f"image: {OLD}", f"image: >-\n      {OLD}"), "plain or quoted"),
            ("old value missing", YAML.replace("@IMAGE@", "registry.example/app/web:1.2.2"), "neither --old nor --new"),
            ("bare value with comma", base.replace(IMAGE_LINE, f"    image: {OLD},\n"), "neither --old nor --new"),
            ("not YAML", base + "  : [\n", "not plain YAML"),
        ]:
            with self.subTest(name):
                self.write(text)
                self.assert_refused(reason)

    def test_symlinked_compose_file_refuses(self):
        link = self.app / "link.yaml"
        link.symlink_to("compose.yaml")
        self.assert_refused("symlinks", compose=link)

    def test_hard_linked_compose_file_refuses(self):
        os.link(self.compose, self.root / "second-name.yaml")
        self.assert_refused("exactly one link")

    def test_existing_backup_refuses_and_is_kept(self):
        self.backup.write_bytes(b"older backup\n")
        self.assert_refused("already exists")
        self.assertEqual(self.backup.read_bytes(), b"older backup\n")

    def in_process(self):
        args = ["--compose", str(self.compose), "--container", "demo-web", "--old", OLD, "--new", NEW,
                "--docker", str(self.bin / "docker"), "--apply", "--backup", str(self.backup)]
        with mock.patch("sys.stderr") as err, mock.patch("sys.stdout"):
            code = src.main(args)
        return code, "".join(call.args[0] for call in err.write.call_args_list)

    def test_failed_backup_is_removed_and_nothing_changes(self):
        before = state(self.compose)
        with mock.patch.object(src.os, "write", side_effect=OSError(5, "simulated write failure")):
            code, err = self.in_process()
        self.assertEqual(code, 3, err)
        self.assertIn("simulated write failure", err)
        self.assertFalse(self.backup.exists())
        self.assertEqual(state(self.compose), before)
        self.assertEqual(os.listdir(self.app), ["compose.yaml"])

    def test_failure_after_the_replace_exits_4_and_keeps_the_backup(self):
        original = state(self.compose)
        real, calls = os.fsync, []

        def fail_after_the_replace(fd):
            calls.append(fd)
            if len(calls) == 4:
                raise OSError(5, "simulated failure after the replace")
            real(fd)

        with mock.patch.object(src.os, "fsync", side_effect=fail_after_the_replace):
            code, err = self.in_process()
        self.assertEqual(code, 4, err)
        self.assertIn("backup holds the original", err)
        self.assertEqual(state(self.backup), original)
        self.assertEqual(self.compose.read_bytes(), YAML.replace("@IMAGE@", NEW).encode())

    def test_backup_on_another_filesystem_refuses_in_check_and_apply(self):
        device = os.stat(self.root).st_dev
        other = next((d for d in ("/dev/shm", "/var/tmp", os.path.expanduser("~"))
                      if os.path.isdir(d) and os.access(d, os.W_OK) and os.stat(d).st_dev != device), None)
        if other is None:
            self.skipTest("no writable folder on another filesystem")
        folder = os.path.realpath(tempfile.mkdtemp(dir=other))
        self.addCleanup(shutil.rmtree, folder)
        self.backup = Path(folder) / "compose.yaml.bak"
        for apply in (False, True):
            with self.subTest(apply=apply):
                result = self.run_tool(*([] if apply else ["--backup", str(self.backup)]), apply=apply)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn("another filesystem", result.stderr)
                self.assertFalse(self.backup.exists())

    def test_invalid_arguments_exit_2_before_docker_runs(self):
        for name, extra, run_args in [
            ("apply without backup", ["--apply"], {"apply": False}),
            ("new is not a config digest", [], {"new": f"registry.example/app/web@{NEW}"}),
        ]:
            with self.subTest(name):
                (self.bin / "call.json").unlink(missing_ok=True)
                before = state(self.compose)
                result = self.run_tool(*extra, **run_args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(state(self.compose), before)
                self.assertFalse(self.backup.exists())
                self.assertFalse((self.bin / "call.json").exists())


if __name__ == "__main__":
    unittest.main()
