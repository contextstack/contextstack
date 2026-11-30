import os
from contextlib import contextmanager
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "ops/bin"))
import _land_check


class LandTmpdirTests(unittest.TestCase):
    def setUp(self):
        # Not under the OS user temp dir: the land refuses scratch that overlaps it (a protected path).
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=_land_check.tmpdir_parent()))).resolve()
        for name in ("main", "common", "estate/current/bin"):
            (self.root / name).mkdir(parents=True)
        (self.root / "estate/current/bin/cs-sandbox").touch()

    def stand_in_parent(self):
        """Create land TMPDIRs in the fixture, so this also runs where an outer sandbox denies /private/tmp."""
        self.enterContext(patch.object(_land_check, "tmpdir_parent", lambda: str(self.root)))
        self.enterContext(patch.object(_land_check, "TMPDIR_LIMIT", 4096))

    def gate(self, fail):
        """Run sandbox_gate with the checkout, dependencies and renderer stubbed; return what it requested."""
        seen = {}

        @contextmanager
        def checkout(main, before, tree, worktree, git, out):
            worktree.mkdir()
            (worktree / ".git").write_text("pointer")
            yield worktree

        def capture(binary, request):
            path = Path(request["tmpdir"])
            info = path.lstat()
            seen.update(request=request, directory=stat.S_ISDIR(info.st_mode),
                        mode=stat.S_IMODE(info.st_mode), uid=info.st_uid)
            return b""

        with patch.object(_land_check, "detached_checkout", checkout), \
                patch.object(_land_check, "prepare_dependencies", return_value=((), ([], {}), {"links": []}, [])), \
                patch.object(_land_check, "render_land_check_request", capture), \
                patch.object(_land_check, "linux_gate_command", capture):
            try:
                with _land_check.sandbox_gate(
                        self.root / "main", self.root / "common", "before", "tree", self.root / "scratch",
                        self.root / "estate", None, None, None, [], build_record=[]) as (_, _, env, _, _):
                    seen["env"] = env["TMPDIR"]
                    (Path(env["TMPDIR"]) / "leftover").write_text("x")
                    if fail:
                        raise ValueError("red check")
            except ValueError:
                pass
        return seen

    def test_real_tmpdir_is_short(self):
        try:
            with _land_check.land_tmpdir() as path:
                self.assertEqual(str(path.parent), _land_check.tmpdir_parent())
                self.assertLessEqual(len(os.fsencode(path)), 32)
        except PermissionError:
            self.skipTest("needs host (an outer sandbox denies the short TMPDIR parent)")
        self.assertFalse(os.path.lexists(path))

    def test_request_tmpdir_is_private_and_removed(self):
        self.stand_in_parent()
        for fail in (False, True):
            with self.subTest(fail=fail):
                seen = self.gate(fail)
                path = seen["request"]["tmpdir"]
                self.assertEqual(seen["env"], path)
                self.assertEqual(Path(path).parent, self.root)
                self.assertTrue(Path(path).name.startswith("csl-"))
                self.assertEqual((seen["directory"], seen["mode"], seen["uid"]), (True, 0o700, os.getuid()))
                self.assertFalse(os.path.lexists(path))
                self.assertEqual(list((self.root / "scratch").iterdir()), [])

    def test_replacing_the_tmpdir_with_a_symlink_never_removes_its_target(self):
        self.stand_in_parent()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        with _land_check.land_tmpdir() as path:
            path.rmdir()
            path.symlink_to(outside)
        self.assertFalse(os.path.lexists(path))
        self.assertTrue((outside / "keep").exists())

    def test_unsafe_paths_are_refused(self):
        private = self.root / "private"
        private.mkdir(mode=0o700)
        link = self.root / "link"
        link.symlink_to(private)
        with patch.object(_land_check, "TMPDIR_LIMIT", 4096):
            _land_check.validate_land_tmpdir(private)
            with self.assertRaisesRegex(RuntimeError, "symlink"):
                _land_check.validate_land_tmpdir(link)
            with patch.object(_land_check.tempfile, "mkdtemp", return_value=str(link)), \
                    self.assertRaisesRegex(RuntimeError, "symlink"):
                with _land_check.land_tmpdir():
                    self.fail("a symlink was accepted")
            self.assertTrue(private.is_dir())
            private.chmod(0o755)
            with self.assertRaisesRegex(RuntimeError, "0700"):
                _land_check.validate_land_tmpdir(private)
            private.chmod(0o700)
            with patch.object(_land_check.os, "getuid", return_value=os.getuid() + 1), \
                    self.assertRaisesRegex(RuntimeError, "owned"):
                _land_check.validate_land_tmpdir(private)
        with patch.object(_land_check, "TMPDIR_LIMIT", len(os.fsencode(private)) - 1), \
                self.assertRaisesRegex(RuntimeError, "bytes"):
            _land_check.validate_land_tmpdir(private)

    def test_scratch_key_is_short_and_per_repository(self):
        first = _land_check.land_scratch(self.root, self.root / "one")
        self.assertEqual(len(first.name), 16)
        self.assertNotEqual(first, _land_check.land_scratch(self.root, self.root / "two"))


class KeptLogTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_failure_logs_outlive_the_land_without_following_candidate_links(self):
        scratch = self.root / "state/land-check/key"
        keep = scratch / "land-x/run/scratch/check-failed"
        keep.mkdir(parents=True)
        secret = self.root / "secret"
        secret.write_text("owner secret")
        (keep / "check-failed-rule.log").write_text("evidence")
        (keep / "check-failed-link.log").symlink_to(secret)
        os.link(secret, keep / "check-failed-hard.log")
        os.mkfifo(keep / "check-failed-pipe.log")
        output = "check: FAIL output kept: %s/check-failed-rule.log\\n" % keep
        durable, named = _land_check.keep_failure_logs(keep, scratch, output)
        shutil.rmtree(scratch)
        self.assertEqual(durable.parent, self.root / "state/logs/land-check")
        self.assertEqual(sorted(p.name for p in durable.iterdir()), ["check-failed-rule.log", "gate.log"])
        self.assertEqual((durable / "check-failed-rule.log").read_text(), "evidence")
        self.assertEqual((durable / "gate.log").read_text(), named)
        self.assertIn("%s/check-failed-rule.log" % durable, named)

    def test_a_replaced_keep_directory_is_not_read(self):
        scratch = self.root / "state/land-check/key"
        scratch.mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "check-failed-secret.log").write_text("owner secret")
        (scratch / "keep").symlink_to(outside)
        durable, _ = _land_check.keep_failure_logs(scratch / "keep", scratch, "red")
        self.assertEqual([p.name for p in durable.iterdir()], ["gate.log"])


if __name__ == "__main__":
    unittest.main()
