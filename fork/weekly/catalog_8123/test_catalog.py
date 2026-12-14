import argparse
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import materialize
import test_boat_candidate as boat_test

TAG = "v8.1.23"
COMMIT = "60c4f9a7395c20c140d244740a766158137efbae"
PINS = dict(boat_test.PINS, tag=TAG, upstream_commit=COMMIT, patch_base_tag=TAG, patch_base_commit=COMMIT)
ARCHIVE = f"cliproxyapi-{TAG}-soonest-reset-dddddddddddd.tar.gz"
CATALOG = "internal/registry/models/codex_client_models.json"
CORRECTION = dict(path=CATALOG, model="gpt-5.5", removed_input_modality="audio",
                  before_sha256="ba257446383f27e44a5060a14ca4f10cb1164013db0015d037bbfc7a1b0dfb72",
                  after_sha256="57047b58522a8df383653dd003718a040dd6fba9361e5ddf3dac97d018e3cc12")


def change_bytes(path):
    mode = stat.S_IMODE(path.stat().st_mode)
    path.chmod(0o600)
    path.write_bytes(b"changed")
    path.chmod(mode)


def fake_boat(args):
    if args[2:4] != ["files", "put"]:
        return boat_test.fake_boat(args)
    home = Path(os.environ["HOME"])
    with (home / "calls").open("a") as log:
        print(json.dumps(args), file=log)
    case = (home / "case").read_text()
    if case == "upload-failed":
        return 1
    _, _, _, _, box, source, dest = args
    assert box == boat_test.BOX
    tools = home / "sandbox/cliproxyapi-builder"
    uploaded = home / "sandbox" / Path(dest).relative_to("/home/user")
    shutil.copyfile(source, uploaded)
    if case == "bad-upload":
        uploaded.write_bytes(b"changed")
    if case == "linked-upload":
        (home / "alias").hardlink_to(uploaded)
    if case.startswith("changed-"):
        change_bytes(tools / case.removeprefix("changed-"))
    boat_test.emit({"bytes": Path(source).stat().st_size})
    return 0


if __name__ == "__main__" and sys.argv[1:2] == ["--fake-boat"]:
    sys.exit(fake_boat(sys.argv[2:]))


def setUpModule():
    global tools, adapter, builder, fixture, original
    tools = materialize.materialize()
    unittest.addModuleCleanup(shutil.rmtree, tools)
    sys.path.insert(0, str(tools))
    import boat_candidate as adapter
    import build_candidate as builder
    import test_build_candidate as fixture
    original = subprocess.check_output(["git", "show", f"{COMMIT}:{CATALOG}"], cwd=HERE)


class CatalogTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=tools)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_both_controller_commands_are_owner_only_executables(self):
        for name in ("boat_candidate.py", "build_candidate.py"):
            with self.subTest(name=name):
                self.assertEqual(stat.S_IMODE((tools / name).stat().st_mode), 0o700)

    def test_materializer_refuses_the_original_builder_with_the_one_off_adapter(self):
        patch = (HERE / "catalog.patch").read_text()
        (self.root / "catalog.patch").write_text(patch[patch.index("--- a/boat_candidate.py"):])
        with mock.patch.object(materialize, "HERE", self.root), self.assertRaisesRegex(ValueError, "build_candidate.py"):
            self.addCleanup(shutil.rmtree, materialize.materialize())

    def test_only_the_approved_release_can_start_either_command(self):
        for parse, extra in ((builder.parse_args, {}), (adapter.parse_args, dict(
                snapshot_id=boat_test.SNAPSHOT, launcher_sha256="1"*64))):
            pins = {**PINS, **extra, "output": str(self.root)}
            for override in ({}, dict(tag="v8.1.24"), dict(upstream_commit="0"*40)):
                with self.subTest(command=parse.__module__, override=override):
                    values = dict(pins, **override)
                    if "upstream_commit" in override:
                        values["patch_base_commit"] = values["upstream_commit"]
                    argv = [arg for k, v in values.items() for arg in ("--" + k.replace("_", "-"), v)]
                    if override:
                        with self.assertRaises(SystemExit) as error, contextlib.redirect_stderr(io.StringIO()):
                            parse(argv)
                        self.assertEqual(error.exception.code, 2)
                    else:
                        self.assertEqual(parse(argv).upstream_commit, COMMIT)

    def test_both_extracted_lanes_build_and_record_only_the_approved_change(self):
        self.assertEqual(hashlib.sha256(original).hexdigest(), CORRECTION["before_sha256"])
        repo = fixture.Fixture(str(self.root / "git"), str(self.root / "unused"))
        stock = repo.commit("stock catalog", {CATALOG: original})
        patched = repo.commit("patch", {"other.txt": "patched"})
        run = builder.Builder(argparse.Namespace(output=str(self.root), tag=TAG))
        run.repo = repo.work
        run.contract = str(self.root / "contract.py")
        Path(run.logs).mkdir()
        Path(run.contract).write_bytes(fixture.CONTRACT)
        run.snapshot_tools()
        run.go_image = "fixture"
        docker = self.root / "docker"
        docker.write_text(fixture.FAKE_DOCKER)
        docker.chmod(0o700)
        (self.root / "scenario.json").write_text(json.dumps(dict(stock=fixture.STOCK, patched=fixture.PATCHED)))
        with mock.patch.object(builder, "SAFE_PATH", f"{self.root}:/usr/bin:/bin"):
            for lane, commit in (("stock", stock), ("patched", patched)):
                with self.subTest(lane=lane):
                    result = run.lane(lane, commit)
                    self.assertEqual(boat_test.digest(Path(run.scratch) / lane / "src" / CATALOG), CORRECTION["after_sha256"])
                    self.assertEqual(run.evidence(result)["source_correction"], CORRECTION)
                    self.assertEqual(result["go_test"], 0)
        self.assertEqual((Path(repo.work) / CATALOG).read_bytes(), original)

    def test_drift_missing_and_links_cannot_be_corrected(self):
        outside = self.root / Path(CATALOG).name
        outside.write_bytes(original)
        for kind in ("missing", "drift", "symlink", "parent", "hardlink"):
            with self.subTest(kind=kind):
                src = self.root / kind
                target = src / CATALOG
                target.parent.mkdir(parents=True)
                if kind == "drift":
                    target.write_bytes(original[:-1])
                elif kind == "symlink":
                    target.symlink_to(outside)
                elif kind == "parent":
                    target.parent.rmdir()
                    target.parent.symlink_to(self.root)
                elif kind == "hardlink":
                    target.hardlink_to(outside)
                with self.assertRaises(builder.Stop):
                    builder.correct_catalog(src)
                self.assertEqual(outside.read_bytes(), original)
                if target.exists():
                    self.assertEqual(target.read_bytes(), original[:-1] if kind == "drift" else original)


class AdapterTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.multiple(boat_test, PINS=PINS, ARCHIVE=ARCHIVE))

    def example(self):
        case = boat_test.BoatTest()
        self.addCleanup(case.doCleanups)
        with mock.patch.object(boat_test, "HERE", tools):
            case.setUp(go_log=lambda lane: f"{lane} full log\n")
        remote = case.home / "sandbox/cliproxyapi-builder"
        (remote / "build_candidate.py").write_bytes(subprocess.check_output(
            ["git", "show", f"{materialize.BASE}:fork/weekly/build_candidate.py"], cwd=HERE))
        remote.chmod(0o700)
        for name in boat_test.FILES:
            (remote / name).chmod(0o600)
        launcher = remote / "run-weekly-builder"
        launcher.write_text(launcher.read_text().replace("home = Path", """import subprocess
subprocess.run(["/usr/bin/sha256sum", "--check", "SHA256SUMS"], cwd=Path(__file__).parent, check=True)
home = Path"""))
        launcher.chmod(0o500)
        case.launcher_sha256 = boat_test.digest(launcher)
        manifest = remote / "SHA256SUMS"
        manifest.write_bytes(subprocess.check_output(["sha256sum", *boat_test.FILES, launcher.name], cwd=remote))
        manifest.chmod(0o644)
        cli = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--fake-boat"]
        (case.home / "boat").write_text("#!/bin/sh\nexec " + shlex.join(cli) + ' "$@"\n')
        self.enterContext(mock.patch.object(boat_test, "HERE", tools))
        case.receipt["build"]["builder_files"]["build_candidate.py"] = boat_test.digest(tools / "build_candidate.py")
        for lane in case.receipt["lanes"].values():
            lane["source_correction"] = CORRECTION.copy()
        return case

    def test_launcher_accepts_only_the_new_builder_pin_with_all_other_entries_unchanged(self):
        case = self.example()
        remote = case.home / "sandbox/cliproxyapi-builder"
        manifest = remote / "SHA256SUMS"
        expected = b"dd7e38897789d0f152bc93b575c402c361571f7dcc2aa43b0522071ae8c55784" + manifest.read_bytes()[64:]
        proc = case.invoke()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(manifest.read_bytes(), expected)
        self.assertEqual([c[5] for c in case.calls if "put" in c], [str(tools / "build_candidate.py")])
        self.assertTrue(any("sha256sum --check SHA256SUMS" in c[-1] for c in case.calls if "--detach" not in c))
        for name in ("receipt.json", "result.json", ARCHIVE):
            self.assertEqual((case.output / name).read_bytes(), (case.fixture / name).read_bytes())
        self.assertTrue((case.home / "deleted").exists())

    def test_manifest_must_match_exactly_before_upload(self):
        for change in ("missing", "extra", "format", "wrong-pin", "order"):
            with self.subTest(change=change):
                case = self.example()
                path = case.home / "sandbox/cliproxyapi-builder/SHA256SUMS"
                lines = path.read_bytes().splitlines(keepends=True)
                if change == "missing":
                    path.unlink()
                elif change == "extra":
                    path.write_bytes(b"".join(lines + lines[:1]))
                elif change == "format":
                    path.write_bytes(b"".join(lines).replace(b"  ", b" *", 1))
                elif change == "wrong-pin":
                    path.write_bytes(b"0" * 64 + b"".join(lines)[64:])
                else:
                    path.write_bytes(b"".join(reversed(lines)))
                case.refused("normal")
                self.assertFalse(any("put" in c or "--detach" in c for c in case.calls))

    def test_links_and_wrong_modes_stop_before_upload(self):
        for name in ("SHA256SUMS", "run-weekly-builder", "lane.sh"):
            for kind in ("symlink", "hardlink", "mode"):
                with self.subTest(name=name, kind=kind):
                    case = self.example()
                    path = case.home / "sandbox/cliproxyapi-builder" / name
                    alias = case.home / "alias"
                    if kind == "symlink":
                        path.symlink_to(path.rename(alias))
                    elif kind == "hardlink":
                        alias.hardlink_to(path)
                    else:
                        path.chmod(0o666)
                    case.refused("normal")
                    self.assertFalse(any("put" in c or "--detach" in c for c in case.calls))

    def test_wrong_snapshot_bytes_stop_before_upload(self):
        for name in (*boat_test.FILES, "run-weekly-builder"):
            with self.subTest(name=name):
                case = self.example()
                change_bytes(case.home / "sandbox/cliproxyapi-builder" / name)
                case.refused("normal", reason="launcher SHA-256" if name == "run-weekly-builder" else "remote builder")
                self.assertFalse(any("put" in c or "--detach" in c for c in case.calls))

    def test_matching_symlink_cannot_replace_the_snapshot_builder(self):
        case = self.example()
        remote = case.home / "sandbox/cliproxyapi-builder/build_candidate.py"
        old = remote.rename(case.home / "original")
        remote.symlink_to(old)
        case.refused("normal")
        self.assertFalse(any("put" in c or "--detach" in c for c in case.calls))
        self.assertEqual(boat_test.digest(old), "6307ee09b898422f4cf3e48d9ca019df85118c421cfbbd317b3ea53b4224f205")

    def test_matching_local_and_remote_drift_is_still_refused(self):
        case = self.example()
        (case.home / "sandbox/cliproxyapi-builder/lane.sh").write_bytes(b"changed")
        copy = case.home / "local"
        shutil.copytree(tools, copy)
        (copy / "lane.sh").write_bytes(b"changed")
        with mock.patch.object(boat_test, "HERE", copy):
            case.refused("normal", deleted=False, reason="local builder files")
        self.assertEqual(case.calls, [])

    def test_upload_error_or_drift_after_upload_deletes_clone_without_launch(self):
        for mode in ("upload-failed", "bad-upload", "linked-upload", "changed-SHA256SUMS",
                     "changed-build_candidate.py", "changed-lane.sh", "changed-run-weekly-builder"):
            with self.subTest(mode=mode):
                case = self.example()
                case.refused(mode)
                self.assertEqual(sum("put" in c for c in case.calls), 1)
                self.assertFalse(any("--detach" in c for c in case.calls))

    def test_rejects_missing_or_incorrect_evidence_before_downloading_candidate(self):
        for lane in ("stock", "patched"):
            with self.subTest(lane=lane):
                case = self.example()
                evidence = case.receipt["lanes"][lane]
                if lane == "stock":
                    del evidence["source_correction"]
                else:
                    evidence["source_correction"]["after_sha256"] = "0"*64
                case.refused("normal", reason=lane + " source correction")
                self.assertFalse((case.output / "candidate.bundle").exists())

    def test_corrected_source_cannot_excuse_failed_tests_or_a_different_builder(self):
        case = self.example()
        case.receipt["lanes"]["patched"]["go_test"]["exit"] = 1
        case.refused("normal", reason="approved repeat")
        case = self.example()
        case.receipt["build"]["builder_files"]["build_candidate.py"] = boat_test.digest(HERE.parent / "build_candidate.py")
        case.refused("normal", reason="different builder")


if __name__ == "__main__":
    unittest.main()
