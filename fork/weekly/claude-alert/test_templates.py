import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent


class TemplateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.delivery = self.root / "delivery"
        self.decision = self.root / "checker-args"
        self.key = secrets.token_hex()
        self.env = dict(HOME=str(self.root), PATH=os.defpath, SSLKEYLOGFILE="unused", API_KEY=self.key)

    def install(self, destination="test"):
        for name in ("run", "send"):
            source = (HERE / name).read_text()
            for field, value in dict(ORIGIN="https://example.invalid", DISPLAY_ZONE="Asia/Tokyo",
                                     STATE_DIR=self.state, DELIVERY_CLI=self.delivery, DESTINATION=destination).items():
                source = source.replace(f"@{field}@", str(value))
            (self.root / name).write_text(source)
            (self.root / name).chmod(0o700)
        helper = self.root / "read-key"
        helper.write_text("""#!/usr/bin/python3 -IB
from pathlib import Path
print("MANAGEMENT_KEY=" + (Path.home() / "input").read_text())
""")
        helper.chmod(0o700)
        (self.root / "input").write_text(self.key)
        (self.root / "check.py").write_text("""
import json, os, sys
from pathlib import Path
home = Path(os.environ["HOME"])
assert os.environ["MANAGEMENT_KEY"] == (home / "input").read_text()
assert "SSLKEYLOGFILE" not in os.environ and "API_KEY" not in os.environ
(home / "checker-args").write_text(json.dumps(sys.argv[1:]))
""")
        (self.root / "check.py").chmod(0o600)

    def test_preview_cannot_send_or_create_state_and_live_uses_the_same_zone(self):
        self.install()
        common = {"--origin": "https://example.invalid", "--key-env": "MANAGEMENT_KEY", "--time-zone": "Asia/Tokyo"}
        for args in (["--preview"], []):
            proc = subprocess.run([self.root / "run", *args], env=self.env, capture_output=True, text=True)
            self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
            options = json.loads(self.decision.read_text())
            expected = common.copy()
            if args:
                self.assertIn("--preview", options)
                options.remove("--preview")
            else:
                expected.update({"--state-dir": str(self.state), "--sender": str(self.root / "send")})
            self.assertEqual(dict(zip(options[::2], options[1::2], strict=True)), expected)
            self.assertEqual(self.state.exists(), not args)

    def test_extra_helper_output_never_reaches_checker_or_logs(self):
        self.install()
        (self.root / "input").write_text(self.key + "\nextra")
        proc = subprocess.run([self.root / "run"], env=self.env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("invalid helper output", proc.stderr)
        self.assertNotIn(self.key, proc.stderr + proc.stdout)
        self.assertFalse(self.decision.exists())

    def test_group_writable_checker_never_receives_the_key(self):
        self.install()
        (self.root / "check.py").chmod(0o660)
        proc = subprocess.run([self.root / "run", "--preview"], env=self.env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("unsafe installation", proc.stderr)
        self.assertFalse(self.decision.exists())

    def test_destination_starting_with_a_dash_stops_before_delivery(self):
        self.install(destination="--help")
        self.delivery.write_text("#!/bin/sh\necho invoked\n")
        self.delivery.chmod(0o700)
        proc = subprocess.run([self.root / "send"], env=self.env, input=b"alert\n", capture_output=True)
        self.assertEqual((proc.returncode, proc.stdout), (1, b""))

    def test_sender_forwards_stdin_and_propagates_delivery_failure_without_the_key(self):
        self.install()
        self.delivery.write_text("""#!/bin/sh
test "$*" = "send --to test --file - --quiet" || exit 2
test -z "$MANAGEMENT_KEY$API_KEY$SSLKEYLOGFILE" || exit 3
cat
exit 7
""")
        self.delivery.chmod(0o700)
        proc = subprocess.run([self.root / "send"], env=dict(self.env, MANAGEMENT_KEY=self.key),
                              input=b"alert\n", capture_output=True)
        self.assertEqual((proc.returncode, proc.stdout), (7, b"alert\n"))


if __name__ == "__main__":
    unittest.main()
