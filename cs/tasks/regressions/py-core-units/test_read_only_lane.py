import os
import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from scratch import scratch_dir


class ReadOnlyLaneTests(unittest.TestCase):
    def setUp(self):
        context = scratch_dir()
        scratch = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.root = Path(scratch).resolve()
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(HOME=str(self.root), XDG_CONFIG_HOME=str(self.root))
        override = patch.dict(os.environ, env, clear=True)
        override.start()
        self.addCleanup(override.stop)
        self.main = self.root / "main"
        self.main.mkdir()
        self.ws = self.root / "review"
        self.lane = {"main": str(self.main), "lane": "review"}
        self.git("init", "-q", "--template=", cwd=self.main)
        (self.main / ".tracked").write_text("base")
        (self.main / ".gitignore").write_text("ignored/\n")
        self.git("add", ".", cwd=self.main)
        self.git("commit", "-qm", "base", cwd=self.main)
        self.git("worktree", "add", "-qb", "lane/review", str(self.ws), cwd=self.main)
        (self.ws / "existing").write_text("seed")
        excludes = self.root / "owner-ignore"
        excludes.write_text("owner-output\n")
        self.git("config", "--global", "core.excludesFile", str(excludes))

    def git(self, *args, cwd=None):
        subprocess.run(["git", "-C", str(cwd or self.ws), "-c", "user.name=Test",
                        "-c", "user.email=test@example.test", *args], check=True, capture_output=True)

    def baseline(self):
        from _read_only_lane import snapshot
        return snapshot(self.ws, self.lane)

    def changes(self, before):
        from _read_only_lane import changes
        return changes(self.ws, self.lane, before)

    def test_unchanged_and_ignored(self):
        before = self.baseline()
        (self.root / "owner-ignore").write_text("newly-hidden\n")
        (self.ws / "ignored").mkdir()
        (self.ws / "ignored/output").write_text("output")
        (self.ws / "owner-output").write_text("ignored by owner")
        self.assertEqual(self.changes(before), [])
        (self.ws / "newly-hidden").touch()
        (self.ws / ".tracked").write_text("edit")
        (self.ws / "existing").write_text("edit")
        self.assertEqual(self.changes(before), [".tracked", "existing", "newly-hidden"])

    def test_delete_and_type_change(self):
        before = self.baseline()
        file = self.ws / ".tracked"
        file.unlink()
        self.assertEqual(self.changes(before), [".tracked"])
        file.symlink_to("base")
        self.assertEqual(self.changes(before), [".tracked"])

    def test_frozen_rules_and_no_hash_for_new_or_resized_files(self):
        before = self.baseline()
        (self.ws / ".gitignore").write_text("hidden\nexisting\n")
        for name in ("hidden", "existing"):
            with (self.ws / name).open("wb") as stream:
                stream.truncate(1 << 34)
        from _read_only_lane import _fingerprint
        with patch("_read_only_lane._fingerprint", wraps=_fingerprint) as digest:
            self.assertEqual(self.changes(before), [".gitignore", "existing", "hidden"])
            self.assertTrue({"existing", "hidden"}.isdisjoint(call.args[0].name for call in digest.call_args_list))

    def test_commit_and_undo(self):
        before = self.baseline()
        self.git("commit", "--allow-empty", "-qm", "left in place")
        self.assertEqual(self.changes(before), ["HEAD", "refs/heads/lane/review"])
        self.git("reset", "--hard", "HEAD^")
        self.assertEqual(self.changes(before), [])
        self.git("update-ref", "-d", "refs/heads/lane/review")
        self.assertEqual(self.changes(before), ["refs/heads/lane/review"])

    def test_index_staging(self):
        before = self.baseline()
        path = self.ws / ".tracked"
        path.write_text("edited")
        self.git("add", ".tracked")
        path.write_text("base")
        self.assertEqual(self.changes(before), [".tracked"])

    def test_index_flags(self):
        clean = self.baseline()
        for flag in ("assume-unchanged", "skip-worktree"):
            self.git("update-index", "--" + flag, ".tracked")
            self.assertEqual(self.changes(clean), [".tracked"])
            flagged = self.baseline()
            self.assertEqual(self.changes(flagged), [])
            self.git("update-index", "--no-" + flag, ".tracked")
            self.assertEqual(self.changes(flagged), [".tracked"])
            self.assertEqual(self.changes(clean), [])

    def test_changed_git_pointer(self):
        before = self.baseline()
        (self.ws / ".git").write_text("invalid pointer")
        self.assertEqual(self.changes(before), [".git"])

    def test_comparison_interrupts_slow_work(self):
        from _machine_finish import compare_lane
        from _read_only_lane import save_baseline

        digest = save_baseline(self.root, self.baseline())
        with patch("_machine_finish.changes", side_effect=lambda *_: time.sleep(10)) as compare:
            check = compare_lane(self.root, self.ws, self.lane, digest, 0.1)
        compare.assert_called_once()
        self.assertEqual(check.interruption, "check_timeout")
        self.assertTrue(check.read_only_failure)

    def test_operation_state(self):
        from _lanes import expected_lane_gitdir
        gitdir = expected_lane_gitdir(self.main, "review")
        bisect_log = gitdir / "BISECT_LOG"
        bisect_log.write_text("old")
        before = self.baseline()
        self.assertEqual(self.changes(before), [])
        bisect_log.write_text("new")
        self.assertEqual(self.changes(before), ["BISECT_LOG"])
        bisect_log.write_text("old")
        (gitdir / "MERGE_HEAD").write_text("old")
        (gitdir / "MERGE_HEAD").write_text("new")
        (gitdir / "sequencer").mkdir()
        (gitdir / "HEAD.lock").touch()
        (gitdir.parent.parent / "refs/heads/lane/review.lock").touch()
        (gitdir.parent.parent / "config.lock").touch()
        self.assertEqual(set(self.changes(before)), {
            "MERGE_HEAD", "sequencer", "HEAD.lock", "refs/heads/lane/review.lock", "config.lock",
        })

    def test_detached_head_fails(self):
        from _read_only_lane import GitStateError

        clean = self.baseline()
        self.git("switch", "--detach")
        self.assertEqual(self.changes(clean), ["HEAD"])
        with self.assertRaises(GitStateError):
            self.baseline()

    def test_active_bisect_fails_and_finished_bisect_passes(self):
        from _lanes import expected_lane_gitdir
        from _read_only_lane import GitStateError

        gitdir = expected_lane_gitdir(self.main, "review")
        self.git("commit", "--allow-empty", "-qm", "middle")
        self.git("commit", "--allow-empty", "-qm", "tip")
        clean = self.baseline()
        self.git("bisect", "start", "HEAD", "HEAD~2")
        self.assertIn("BISECT_START", self.changes(clean))
        with self.assertRaises(GitStateError):
            self.baseline()
        self.git("bisect", "bad")
        self.git("bisect", "reset")
        # Git versions differ in whether reset removes the directory.
        (gitdir / "refs/bisect/empty").mkdir(parents=True, exist_ok=True)
        self.assertEqual(self.changes(clean), [])
        self.assertEqual(self.changes(self.baseline()), [])
