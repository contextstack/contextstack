"""Lane lifecycle and landing contracts against isolated, disposable Git repositories."""
import json
import os
import runpy
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / '_lib'), str(HERE.parents[2] / 'ops/bin')]
from hermetic_env import hermetic_env
from scratch import scratch_dir
import _lanes as lanes


class LanesTests(unittest.TestCase):
    def setUp(self):
        self.temp = scratch_dir(prefix='lanes-units-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()  # macOS /var is /private/var; repo_config resolves paths
        env = {k: v for k, v in hermetic_env().items() if not k.startswith('GIT_')}
        env.update(HOME=str(self.root), GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1',
                   CS_REPOS_FILE=str(self.root / 'repos.json'), PYTHONDONTWRITEBYTECODE='1')
        self.env = patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.main = self.root / 'main'
        self.main.mkdir()
        self.g('init', '-q', '-b', 'main')
        self.g('config', 'user.name', 'Repo Owner')
        self.g('config', 'user.email', 'owner@example.test')
        (self.main / 'file').write_text('seed\n')
        self.commit(self.main, 'seed')
        self.cfg = {**lanes.DEFAULTS, 'name': 'repo', 'path': self.main, 'land_check': 'host'}
        self.configure()

    def g(self, *args, cwd=None):
        return subprocess.run(['git', '-C', str(cwd or self.main), '-c', 'user.name=Repo Owner',
                               '-c', 'user.email=owner@example.test', '-c', 'core.hooksPath=/dev/null', *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    def configure(self, **kw):
        self.cfg.update(kw)
        Path(os.environ['CS_REPOS_FILE']).write_text(json.dumps({'repo': {
            k: str(v) if isinstance(v, Path) else v for k, v in self.cfg.items() if k != 'name'}}))

    def commit(self, where, message):
        self.g('add', '-A', cwd=where)
        self.g('commit', '-q', '-m', message, cwd=where)
        return self.g('rev-parse', 'HEAD', cwd=where)

    def lane(self, name='safe', content='lane\n', message='lane subject\n\nDetailed body'):
        info = lanes.ensure_lane(self.cfg, name)
        ws = Path(info['path'])
        (ws / 'file').write_text(content)
        lanes.commit_lane(ws, message, main=self.main, lane=name)
        return ws

    def assert_clean(self, before):
        self.assertEqual(self.g('rev-parse', 'HEAD'), before)
        self.assertEqual(self.g('status', '--porcelain'), '')

    def test_lane_setup_runs_once_in_order_and_ignored_files_can_land(self):
        (self.main / '.gitignore').write_text('/local-setup\n')
        self.commit(self.main, 'ignore lane setup output')
        self.configure(lane_setup=[
            [sys.executable, '-c', "import os; from pathlib import Path; "
             "assert 'SETUP_TEST_SECRET' not in os.environ; Path('local-setup').write_text('first')"],
            [sys.executable, '-c', "from pathlib import Path; p = Path('local-setup'); "
             "print(p.read_text()); p.write_text(p.read_text() + ' second')"],
        ])
        cfg = lanes.repo_config('repo')
        log = self.root / 'lane-setup.log'
        with patch.dict(os.environ, SETUP_TEST_SECRET='fixture'):
            info = lanes.ensure_lane(cfg, 'safe', setup_log=log)
        workspace = Path(info['path'])
        self.assertFalse(info['dirty_at_start'])
        self.assertIn('\nfirst\n', log.read_text())
        self.assertFalse((self.main / 'local-setup').exists())
        (workspace / 'local-setup').write_text('kept')
        self.assertFalse(lanes.ensure_lane(cfg, 'safe')['created'])
        self.assertEqual((workspace / 'local-setup').read_text(), 'kept')
        (workspace / 'file').write_text('lane change\n')
        lanes.commit_lane(workspace, 'lane edit', main=self.main, lane='safe')
        self.assertEqual(self.g('ls-files', 'local-setup', cwd=workspace), '')
        rc, result = lanes.land('repo', 'safe')
        self.assertEqual(rc, 0, result)
        self.assertEqual((self.main / 'file').read_text(), 'lane change\n')

    def test_recreated_worktree_setup_requires_review_of_lane_commits(self):
        import io

        marker = self.root / 'ran'
        log = self.root / 'setup.log'
        self.configure(lane_setup=[[sys.executable, '-c',
                                    'import pathlib, sys; pathlib.Path(sys.argv[1]).touch()', str(marker)]])
        for situation in ('new', 'equal', 'behind', 'ahead'):
            with self.subTest(situation=situation), patch('sys.stderr', new_callable=io.StringIO) as stderr:
                ws = Path(lanes.ensure_lane(self.cfg, 'safe', setup_log=log)['path'])
                if situation in ('behind', 'ahead'):
                    self.assertFalse(marker.exists())
                    self.assertEqual(stderr.getvalue(), log.read_text())
                    self.assertIn('Skipped lane_setup', log.read_text())
                    self.assertIn(str(ws), log.read_text())
                    self.assertIn('manually', log.read_text())
                else:
                    self.assertTrue(marker.exists())
                    marker.unlink()
                if situation == 'equal':
                    (self.main / 'extra').touch()
                    self.commit(self.main, 'advance main')
                if situation == 'behind':
                    self.g('reset', '--hard', 'main', cwd=ws)
                    (ws / 'file').write_text('unreviewed')
                    self.commit(ws, 'lane change')
                self.g('worktree', 'remove', str(ws))

    def test_recreated_lane_setup_ignores_forged_commit_graph(self):
        ws = self.lane()
        self.g('worktree', 'remove', str(ws))
        (self.main / 'extra').touch()
        self.commit(self.main, 'advance main')
        (self.main / 'another').touch()
        main = self.commit(self.main, 'advance again')
        self.g('commit-graph', 'write', '--reachable')

        # Replace the first parent in main's CDAT entry with the position of the lane tip.
        graph = self.main / '.git/objects/info/commit-graph'
        data = bytearray(graph.read_bytes())
        chunk = data.index(b'CDAT') + 4
        offset = int.from_bytes(data[chunk:chunk + 8], 'big')
        ids = sorted(self.g('rev-list', '--all').splitlines())
        size = len(main) // 2
        parent = offset + ids.index(main) * (size + 16) + size
        data[parent:parent + 4] = ids.index(self.g('rev-parse', 'lane/safe')).to_bytes(4, 'big')
        graph.unlink()
        graph.write_bytes(data)

        # Put the forged edge below the tip so rev-list follows the cached parent.
        (self.main / 'tip').touch()
        head = self.commit(self.main, 'tip')
        self.assertEqual(self.g('rev-list', '-1', f'{head}..lane/safe'), '')
        self.configure(lane_setup=[[sys.executable, '-V']])
        with patch.object(lanes, 'run_lane_setup') as setup, patch('sys.stderr'):
            lanes.ensure_lane(self.cfg, 'safe')
            setup.assert_not_called()

    def test_lane_setup_failure_rolls_back_and_allows_retry_without_setup(self):
        log = self.root / 'lane-setup.log'
        cfg = {**self.cfg, 'lane_setup': [
            [sys.executable, '-c', "from pathlib import Path; Path('partial').touch(); "
             "print('setup diagnostic'); raise SystemExit(17)"],
        ]}
        with self.assertRaisesRegex(lanes.LaneError, r'lane_setup .*failed with exit code 17'):
            lanes.ensure_lane(cfg, 'safe', setup_log=log)
        self.assertIn('\nsetup diagnostic\n', log.read_text())
        self.assertNotIn(str(self.root / 'safe'), lanes.worktrees(self.main))
        self.assertFalse((self.root / 'safe').exists())
        self.assertEqual(self.g('branch', '--list', 'lane/safe'), '')
        self.assertFalse((lanes.lane_admin(self.main, 'safe') / 'reservation').exists())

        log.unlink()
        cfg.pop('lane_setup')
        info = lanes.ensure_lane(cfg, 'safe', setup_log=log)
        self.assertTrue(info['created'])
        self.assertFalse(info['dirty_at_start'])
        self.assertFalse(log.exists())

    def test_interrupted_setup_stops_process_and_rolls_back(self):
        pid_file = self.root / 'setup.pid'
        self.configure(lane_setup=[
            [sys.executable, '-c', "import os, signal, sys; from pathlib import Path; "
             "Path('partial').touch(); Path(sys.argv[1]).write_text(str(os.getpid())); "
             "signal.alarm(10); os.kill(os.getppid(), signal.SIGTERM); signal.pause()", str(pid_file)],
        ])

        def assert_rolled_back():
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pid_file.read_text()), 0)
            self.assertNotIn(str(self.root / 'safe'), lanes.worktrees(self.main))
            self.assertFalse((self.root / 'safe').exists())
            self.assertEqual(self.g('branch', '--list', 'lane/safe'), '')

        done = subprocess.run(
            [sys.executable, '-c', "import _lanes; _lanes.ensure_lane(_lanes.repo_config('repo'), 'safe')"],
            env={**os.environ, 'PYTHONPATH': str(Path(lanes.__file__).parent)},
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(done.returncode, 128 + signal.SIGTERM, done.stderr)
        assert_rolled_back()

        interruption = KeyboardInterrupt()

        def cancel(*_):
            raise interruption

        previous = signal.signal(signal.SIGTERM, cancel)
        try:
            with self.assertRaises(KeyboardInterrupt) as caught:
                lanes.ensure_lane(lanes.repo_config('repo'), 'safe')
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertIs(caught.exception, interruption)
        assert_rolled_back()
        self.assertTrue(lanes.ensure_lane({**self.cfg, 'lane_setup': []}, 'safe')['created'])

    def test_lane_loss_without_reservation_metadata_checks_workspace(self):
        first = lanes.ensure_lane(self.cfg, 'safe')
        second = lanes.ensure_lane(self.cfg, 'safe')
        self.assertNotEqual(first['reservation'], second['reservation'])
        self.assertEqual(lanes.lane_loss(first), 'lane_superseded')
        self.assertIsNone(lanes.lane_loss(second))
        legacy = {key: value for key, value in first.items()
                  if key not in ('reservation', 'worktree_identity')}
        self.assertIsNone(lanes.lane_loss(legacy))

        pointer = Path(legacy['path']) / '.git'
        original = pointer.read_text()
        pointer.write_text('invalid pointer\n')
        self.assertEqual(lanes.lane_loss(legacy), 'lane_superseded')
        pointer.write_text(original)
        self.g('worktree', 'remove', '--force', legacy['path'])
        self.assertEqual(lanes.lane_loss(legacy), 'workspace_missing')
        self.assertEqual(lanes.lane_loss(second), 'workspace_missing')

    def test_lane_loss_defers_until_checkout_and_worktree_return(self):
        volume = self.root / 'volume'
        volume.mkdir()
        self.cfg['path'] = self.main.rename(volume / 'main')
        lane = lanes.ensure_lane(self.cfg, 'safe')
        unmounted = volume.rename(self.root / 'unmounted')
        with self.assertRaisesRegex(lanes.LaneUnavailable, 'lane repository unavailable'):
            lanes.lane_loss(lane)
        unmounted.rename(volume)
        self.assertIsNone(lanes.lane_loss(lane))

    def test_lane_loss_rechecks_worktree_after_remount(self):
        lane = lanes.ensure_lane(self.cfg, 'safe')
        path = Path(lane['path'])
        unmounted = path.rename(self.root / 'unmounted')

        def remount(lane):
            unmounted.rename(path)
            require_repo(lane)

        require_repo = lanes.require_lane_repo
        with patch.object(lanes, 'require_lane_repo', side_effect=remount):
            self.assertIsNone(lanes.lane_loss(lane))

    def test_unavailable_lane_exits_when_repo_is_removed_or_relocated(self):
        lane = lanes.ensure_lane(self.cfg, 'safe')
        self.main.rename(self.root / 'unmounted')
        for repos in ({}, {'repo': {'path': str(self.root / 'relocated')}}):
            with self.subTest(repos=repos):
                lanes.repos_file().write_text(json.dumps(repos))
                self.assertEqual(lanes.lane_finish_exit(self.root, lane), ('workspace', 'workspace_missing'))

    def test_unavailable_lane_expires_from_first_pending_attempt(self):
        lane = lanes.ensure_lane(self.cfg, 'safe')
        self.main.rename(self.root / 'unmounted')
        with self.assertRaises(lanes.LaneUnavailable):
            lanes.lane_finish_exit(self.root, lane)
        first = (self.root / 'lane-unavailable.log').stat().st_mtime
        expires = first + lanes.LANE_UNAVAILABLE_MAX_AGE_S
        with patch.object(lanes.time, 'time', return_value=expires - 1):
            with self.assertRaises(lanes.LaneUnavailable):
                lanes.lane_finish_exit(self.root, lane)
        with patch.object(lanes.time, 'time', return_value=expires):
            self.assertEqual(lanes.lane_finish_exit(self.root, lane), ('workspace', 'workspace_missing'))

    def test_unavailable_lane_restarts_timeout_after_recovery(self):
        lane = lanes.ensure_lane(self.cfg, 'safe')
        unmounted = self.main.rename(self.root / 'unmounted')
        log = self.root / 'lane-unavailable.log'
        with self.assertRaises(lanes.LaneUnavailable):
            lanes.lane_finish_exit(self.root, lane)
        first = log.stat().st_mtime - lanes.LANE_UNAVAILABLE_MAX_AGE_S - 1
        os.utime(log, (first, first))

        unmounted.rename(self.main)
        self.assertIsNone(lanes.lane_finish_exit(self.root, lane))
        self.main.rename(unmounted)
        with self.assertRaises(lanes.LaneUnavailable):
            lanes.lane_finish_exit(self.root, lane)
        self.assertGreater(log.stat().st_mtime, first + lanes.LANE_UNAVAILABLE_MAX_AGE_S)

    def test_director_cancel_ends_pending_lane_even_after_remount(self):
        lane = lanes.ensure_lane(self.cfg, 'safe')
        run_dir = self.root / 'runs' / 'run'
        run_dir.mkdir(parents=True)
        unmounted = self.main.rename(self.root / 'unmounted')
        with self.assertRaises(lanes.LaneUnavailable):
            lanes.lane_finish_exit(run_dir, lane, 'job-1')
        marker = self.root / 'node' / 'cancelled' / 'job-1'
        marker.parent.mkdir(parents=True)
        marker.touch()
        self.assertEqual(lanes.lane_finish_exit(run_dir, lane, 'job-1'), ('cancelled', 'director_cancel'))
        unmounted.rename(self.main)
        (run_dir / '.dispatch-job').write_text('job-1')
        self.assertEqual(lanes.lane_finish_exit(run_dir, lane), ('cancelled', 'director_cancel'))

    def test_empty_commit_leaves_lane_tree_unchanged(self):
        from _machine_finish import Check, task

        base = self.g('rev-parse', 'HEAD')
        lane = lanes.ensure_lane(self.cfg, 'empty')
        ws = Path(lane['path'])
        self.g('commit', '--allow-empty', '-m', 'empty', cwd=ws)
        self.assertNotEqual(self.g('rev-parse', 'HEAD', cwd=ws), base)
        row = {"base_sha": base}
        def emit(verdict, stop):
            self.assertEqual(verdict, "fail")
            raise RuntimeError(stop)

        with patch("_machine_finish.publish"), self.assertRaisesRegex(RuntimeError, "no_changes"):
            task(self.root, ws, row, lambda: Check(0, "", ""),
                 emit, None, None, "done", lane, False, None, [], "task", lambda: None,
                 writes=True, writer_reply="I left an empty commit.")
        self.assertEqual(row["reason"], "agent's last message: I left an empty commit.")

    def test_harness_no_change_records_failed_stop_and_last_reply(self):
        lane = lanes.ensure_lane(self.cfg, 'harness')
        run_dir = self.root / 'run'
        run_dir.mkdir()
        (run_dir / 'messages.jsonl').write_text(
            '{"event":"turn","text":"I checked the lane."}\n'
            '{"event":"turn","text":""}\n')
        finalizer = runpy.run_path(str(HERE.parents[2] / 'ops/bin/finalize-run'))
        finalize = finalizer["finalize"]
        term = {"stop": "done", "verdict": "pass", "harness_lane": lane}
        with patch.dict(finalize.__globals__, {
            "step_check": Mock(return_value={"verdict": "pass"}),
            **{step: Mock() for step in ("step_render", "step_transcript", "commit_harness_lane",
                                        "step_row", "finalize_trace", "step_envelope")},
            "step_publish": Mock(return_value=None),
            "step_sandbox": Mock(return_value=({}, [])),
            "sandbox_tools": Mock(),
            "sandbox_summary": Mock(),
        }):
            # These two steps normally populate the finalizer's result.
            def record_row(run_dir, term, check, steps, result, by_tool):
                self.assertEqual(check["verdict"], "fail")
                steps.update(row="appended", publish="ok")
            finalize.__globals__["step_row"].side_effect = record_row
            result = finalize(run_dir, term)
        self.assertEqual((result["verdict"], result["stop"]), ("fail", "no_changes"))
        self.assertEqual(json.loads((run_dir / 'check.json').read_text())["verdict"], "fail")
        self.assertEqual(json.loads((run_dir / 'terminal.json').read_text())["reason"],
                         "agent's last message: I checked the lane.")

    def test_lane_slugs_pin_allowed_characters_length_and_main_collision(self):
        for name in ('a', 'a.b_c-9', 'a' * 63):
            lanes.check_lane(self.cfg, name)
        for name in ('', None, 'A', '-a', 'a/b', 'a..b', 'a' * 64, 'main'):
            with self.subTest(name=name), self.assertRaises(lanes.LaneError):
                lanes.check_lane(self.cfg, name)
        with self.assertRaisesRegex(lanes.LaneError, 'main checkout'):
            lanes.check_lane({**self.cfg, 'branch': 'release'}, 'main')
        with self.assertRaisesRegex(lanes.LaneError, 'invalid lane ref'):
            lanes._commit_lane_index(self.main, '../bad', self.main, 'bad')

    def test_repo_config_pins_short_form_defaults_and_invalid_entries(self):
        repos = Path(os.environ['CS_REPOS_FILE'])
        repos.write_text(json.dumps({'repo': str(self.main)}))
        self.assertEqual(lanes.repo_config('repo'), {**self.cfg, 'land_check': 'host'})
        for value, reason in (({}, 'not in'), ({'repo': {}}, 'no path'),
                              ({'repo': {'path': str(self.main), 'land_check': 'bad'}}, 'land_check must'),
                              ({'repo': {'path': str(self.main), 'unknown': 1}}, 'unknown keys'),
                              ({'repo': {'path': str(self.main), 'land': 'bad'}}, 'land must'),
                              ({'repo': {'path': str(self.main), 'hook_gated': 'bad'}}, 'hook_gated'),
                              ({'repo': {'path': str(self.root / 'absent')}}, 'not a git checkout'),
                              ({'repo': {'path': str(self.main), 'tracked_secret_allowlist': ['../bad']}},
                               'exact repo-relative')):
            repos.write_text(json.dumps(value))
            with self.subTest(value=value), self.assertRaisesRegex(lanes.LaneError, reason):
                lanes.repo_config('repo')
        repos.write_text('{')
        with self.assertRaisesRegex(lanes.LaneError, 'repos file'):
            lanes.repo_config('repo')
        repos.unlink()
        with self.assertRaisesRegex(lanes.LaneError, 'no repos file'):
            lanes.repo_config('repo')
        self.assertEqual(lanes.land('missing', 'safe')[0], 2)

    def test_grader_base_stays_on_main_when_reusing_lane(self):
        base = self.g("rev-parse", "HEAD")
        ws = self.lane()
        (self.main / "main-only").write_text("new main content")
        self.commit(self.main, "main advanced")
        info = lanes.ensure_lane(self.cfg, "safe")
        self.assertEqual(info["base"], self.g("rev-parse", "HEAD", cwd=ws))
        self.assertEqual(info["grader_base_sha"], base)

    def test_land_records_host_only_coverage_from_its_gate(self):
        self.configure(gate="printf 'check: host-only covered: fixture\\n'")
        self.lane()
        rc, result = lanes.land("repo", "safe")
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["gate"]["host_only_covered"], ["fixture"])

    def test_worktree_creation_reuse_dirty_state_and_existing_branch(self):
        info = lanes.ensure_lane(self.cfg, 'safe')
        self.assertTrue(info['created'])
        self.assertFalse(info['dirty_at_start'])
        ws = Path(info['path'])
        (ws / 'untracked').write_text('pending')
        reused = lanes.ensure_lane(self.cfg, 'safe')
        self.assertFalse(reused['created'])
        self.assertTrue(reused['dirty_at_start'])
        self.g('worktree', 'remove', '--force', str(ws))
        self.assertTrue(lanes.ensure_lane(self.cfg, 'safe')['created'])
        self.g('worktree', 'remove', '--force', str(ws))
        ws.mkdir()
        with self.assertRaisesRegex(lanes.LaneError, 'not the lane'):
            lanes.ensure_lane(self.cfg, 'safe')
        ws.rmdir()
        self.g('worktree', 'add', '-q', '--detach', str(ws))
        with self.assertRaisesRegex(lanes.LaneError, 'detached HEAD'):
            lanes.ensure_lane(self.cfg, 'safe')

    def test_commit_lane_pins_noop_excluded_lab_files_message_and_fallback_identity(self):
        ws = Path(lanes.ensure_lane(self.cfg, 'safe')['path'])
        self.assertIsNone(lanes.commit_lane(ws, 'noop', main=self.main, lane='safe'))
        self.g('config', '--unset', 'user.email')
        self.g('config', '--unset', 'user.name')
        (ws / '.cs-private').write_text('excluded')
        (ws / 'new').write_text('included')
        oid = lanes.commit_lane(ws, 'subject\n\nbody', main=self.main, lane='safe')
        self.assertEqual(self.g('show', '-s', '--format=%B', oid), 'subject\n\nbody')
        self.assertEqual(self.g('show', '-s', '--format=%an <%ae>', oid),
                         'contextstack lane <lane@example.test>')
        self.assertNotIn('.cs-private', self.g('ls-tree', '-r', '--name-only', oid))

    def test_green_gate_commits_with_owner_identity_full_message_and_cleanup(self):
        ws = self.lane()
        (ws / '.vite').mkdir()
        (ws / '.vite/index').write_text('cache')
        (self.main / '.git/info/exclude').write_text('/.vite/\n')
        self.g('commit', '--amend', '--no-edit', '--author=Lane Agent <agent@example.test>', cwd=ws)
        self.configure(gate='printf green')
        code, result = lanes.land('repo', 'safe')
        self.assertEqual((code, result['status']), (0, 'landed'))
        self.assertEqual(self.g('show', '-s', '--format=%B'), 'lane subject\n\nDetailed body')
        self.assertEqual(self.g('show', '-s', '--format=%an <%ae>|%cn <%ce>'),
                         'Repo Owner <owner@example.test>|Repo Owner <owner@example.test>')
        self.assertEqual(result['removed']['branch'], 'lane/safe')
        self.assertFalse((self.root / 'safe').exists())

    def test_land_cleans_leftovers_after_git_unregisters_the_lane(self):
        outside = self.root / 'outside'
        outside.mkdir()
        sentinel = outside / 'keep'
        sentinel.write_text('owner data')
        names = ('.vite', 'node_modules', 'vendor')
        (self.main / '.git/info/exclude').write_text(''.join('/%s/\n' % name for name in names))
        real_git = lanes.git
        for name, fail in (('clean-leftovers', False), ('failed-cleanup', True)):
            with self.subTest(fail=fail):
                ws = self.lane(name=name, content=name + '\n')
                for cache in names:
                    (ws / cache).mkdir()
                    (ws / cache / 'cache').write_text('build output')
                (ws / '.vite/outside').symlink_to(outside, target_is_directory=True)

                def leave_ignored_files(main, *args, **kwargs):
                    if args != ('worktree', 'remove', str(ws)):
                        return real_git(main, *args, **kwargs)
                    # Keep the original directory inode while Git unregisters the worktree.
                    parked = self.root / 'parked'
                    ws.rename(parked)
                    try:
                        removed = real_git(main, *args, **kwargs)
                        self.assertEqual(removed.returncode, 0, removed.stderr)
                        (parked / '.git').unlink()
                        (parked / 'file').unlink()
                        return removed
                    finally:
                        parked.rename(ws)

                with patch.object(lanes, 'git', side_effect=leave_ignored_files):
                    if fail:
                        with patch.object(lanes.shutil, 'rmtree', side_effect=PermissionError('fixture denied')):
                            code, result = lanes.land('repo', name)
                    else:
                        code, result = lanes.land('repo', name)
                self.assertEqual((code, result['status']), (0, 'landed'), result)
                self.assertEqual((self.main / 'file').read_text(), name + '\n')
                self.assertNotIn(str(ws), lanes.worktrees(self.main))
                self.assertEqual(sentinel.read_text(), 'owner data')
                if fail:
                    self.assertIn(str(ws), result['cleanup'])
                    self.assertIn('fixture denied', result['cleanup'])
                    self.assertTrue((ws / '.vite/cache').is_file())
                    self.assertIsNone(result['removed']['worktree'])
                else:
                    self.assertNotIn('cleanup', result)
                    self.assertFalse(ws.exists())
                    self.assertEqual(result['removed']['worktree'], str(ws))

    def test_red_gate_restores_main_and_keeps_lane_for_retry(self):
        self.lane()
        before = self.g('rev-parse', 'HEAD')
        self.configure(gate='echo FAIL deliberate; exit 7')
        code, result = lanes.land('repo', 'safe')
        self.assertEqual((code, result['status'], result['stage']), (1, 'red', 'gate'))
        self.assertEqual(result['failed'], ['FAIL deliberate'])
        self.assertTrue(result['main_unchanged'])
        self.assert_clean(before)
        self.assertTrue((self.root / 'safe').is_dir())

    def test_conflicting_lane_is_refused_and_main_is_restored(self):
        self.lane()
        (self.main / 'file').write_text('main diverged\n')
        before = self.commit(self.main, 'main edit')
        code, result = lanes.land('repo', 'safe')
        self.assertEqual((code, result['status'], result['files']), (1, 'conflict', ['file']))
        self.assert_clean(before)

    def test_policy_uses_lane_three_dot_and_ignores_main_only_protected_change(self):
        self.lane()
        (self.main / 'AGENTS.md').write_text('owner instructions')
        self.commit(self.main, 'owner policy')
        names = lanes.lane_changed_names(lanes.out, self.main, 'lane/safe')
        self.assertEqual(names, ['file', ''])
        self.assertEqual(lanes.land('repo', 'safe')[0], 0)

    def test_policy_blocks_lane_protected_file_and_symlink_target(self):
        for symlink in (False, True):
            name = 'link' if symlink else 'config'
            ws = self.lane(name)
            if symlink:
                (ws / 'alias').symlink_to('AGENTS.md')
            else:
                (ws / 'AGENTS.md').write_text('agent policy')
            lanes.commit_lane(ws, 'protected', main=self.main, lane=name)
            before = self.g('rev-parse', 'HEAD')
            code, result = lanes.land('repo', name)
            self.assertEqual(code, 2)
            self.assertIn('owner to land by hand', result['reason'])
            self.assert_clean(before)
        self.assertEqual(lanes.land('repo', 'config', allow_agent_config=True)[0], 0)

    def test_leftover_squash_is_detected_reset_and_landed_on_retry(self):
        self.lane()
        before = self.g('rev-parse', 'HEAD')
        self.g('merge', '--squash', 'lane/safe')
        self.assertTrue(lanes._recover_leftover_squash(self.main, dead_lock=True))
        self.assert_clean(before)
        self.assertFalse(lanes._recover_leftover_squash(self.main))
        self.g('merge', '--squash', 'lane/safe')
        (self.main / '.git/cs-land.lock').write_text('999999999\n')
        self.assertEqual(lanes.land('repo', 'safe')[0], 0)

    def test_dirty_main_is_refused_without_discarding_owner_work(self):
        self.lane()
        (self.main / 'file').write_text('owner pending\n')
        code, result = lanes.land('repo', 'safe')
        self.assertEqual(code, 2)
        self.assertIn('main has uncommitted', result['reason'])
        self.assertEqual((self.main / 'file').read_text(), 'owner pending\n')

    def test_land_refuses_wrong_branch_missing_lane_untracked_lane_and_red_message(self):
        self.assertIn('no branch', lanes.land('repo', 'safe')[1]['reason'])
        ws = self.lane()
        (ws / 'new').write_text('pending')
        self.assertIn('untracked', lanes.land('repo', 'safe')[1]['reason'])
        (ws / 'new').unlink()
        self.assertIn('check-red:', lanes.land('repo', 'safe', 'check-red: no')[1]['reason'])
        self.g('checkout', '-q', '-b', 'other')
        self.assertIn('not main', lanes.land('repo', 'safe')[1]['reason'])

    def test_tracked_lane_edits_are_preserved_and_multiple_subjects_form_message(self):
        ws = self.lane(message='first')
        (ws / 'file').write_text('second\n')
        code, result = lanes.land('repo', 'safe')
        self.assertEqual(code, 0)
        self.assertIn('lane_commit', result)
        self.assertEqual(self.g('show', '-s', '--format=%B'),
                         'Land lane/safe\n\n- first\n- land lane/safe: tracked changes before landing')

    def test_landgit_environment_pins_identity_hooks_and_inert_attributes(self):
        self.configure(hooks_path='owner-hooks')
        landing = lanes.LandGit(self.cfg)
        with patch.dict(os.environ, {'GIT_DIR': '/untrusted'}):
            env = landing.environment({'CS_LAND_COMMIT': '1'})
        self.assertNotIn('GIT_DIR', env)
        self.assertEqual(env['GIT_CONFIG_GLOBAL'], '/dev/null')
        self.assertEqual(env['GIT_ATTR_SOURCE'], landing.attributes)
        self.assertEqual(landing.output(self.main, 'config', 'core.hooksPath'), str(self.main / 'owner-hooks'))
        self.assertEqual(landing.output(self.main, 'config', 'user.email'), 'owner@example.test')
        with self.assertRaises(lanes.LaneError):
            landing.output(self.main, 'rev-parse', '--verify', 'absent')

    def test_lane_admin_hardening_refuses_rewired_gitfile_admin_head_and_branch(self):
        ws = self.lane()
        admin = lanes.expected_lane_gitdir(self.main, 'safe')
        for path, content in ((ws / '.git', 'gitdir: /wrong\n'), (admin / 'commondir', '/wrong\n'),
                              (admin / 'gitdir', '/wrong\n'), (admin / 'HEAD', 'ref: refs/heads/main\n'),
                              (self.main / '.git/refs/heads/lane/safe', 'ref: refs/heads/main\n')):
            original = path.read_bytes()
            try:
                path.write_text(content)
                with self.subTest(path=path.name), self.assertRaises(lanes.LaneError):
                    lanes.lane_out(self.main, 'safe', ws, 'status')
            finally:
                path.write_bytes(original)
        self.assertEqual(len(lanes.sandbox_read_roots(self.main, 'safe', ws)), 3)
        from _estate_io import native_caller
        from sandbox_profile import render_profile
        caller, roots = native_caller({}, self.root, self.root / 'run', ws, self.root / 'tmp', dict(main=self.main, lane='safe'))
        rules = render_profile(self.root, ws, self.root / 'tmp', caller=caller, read_roots=roots)
        self.assertIn('config.worktree', rules)
        self.assertIn('deny file-write*', rules)

    def test_packed_lane_prepares_only_parent_directories_before_agent_and_host_commits(self):
        from _estate_io import native_caller
        for entry in ('agent', 'host'):
            with self.subTest(entry=entry):
                ws = self.lane()
                tip = self.g('rev-parse', 'HEAD', cwd=ws)
                self.g('pack-refs', '--all')
                common = lanes.git_common_dir(self.main)
                packed = (common / 'packed-refs').read_bytes()
                ref = common / 'refs/heads/lane/safe'
                if ref.parent.exists():
                    ref.parent.rmdir()
                log = common / 'logs/refs/heads/lane/safe'
                log.unlink()
                log.parent.rmdir()
                if entry == 'agent':
                    native_caller({}, self.root, self.root / 'run', ws, self.root / 'tmp',
                                  dict(main=self.main, lane='safe'))
                else:
                    lanes.lane_out(self.main, 'safe', ws, 'status', '--porcelain')
                self.assertTrue(ref.parent.is_dir())
                self.assertTrue(log.parent.is_dir())
                self.assertFalse(ref.exists())
                self.assertEqual(self.g('rev-parse', 'HEAD', cwd=ws), tip)
                self.g('commit', '--allow-empty', '-qm', 'after packing', cwd=ws)
                self.assertTrue(ref.is_file())
                self.assertTrue(log.is_file())
                self.assertEqual((common / 'packed-refs').read_bytes(), packed)

    def test_packed_nested_ref_prepares_all_ref_and_reflog_parents(self):
        ws = self.root / 'nested'
        self.g('worktree', 'add', '-qb', 'lane/group/worker', str(ws))
        admin = Path(self.g('rev-parse', '--absolute-git-dir', cwd=ws))
        self.g('pack-refs', '--all')
        common = lanes.git_common_dir(self.main)
        log = common / 'logs/refs/heads/lane/group/worker'
        log.unlink()
        log.parent.rmdir()
        log.parent.parent.rmdir()
        lanes.prepare_lane_refs(self.main, 'group/worker', admin)
        self.assertTrue((common / 'refs/heads/lane/group').is_dir())
        self.assertTrue(log.parent.is_dir())
        self.g('commit', '--allow-empty', '-qm', 'nested packed lane', cwd=ws)
        self.assertTrue((common / 'refs/heads/lane/group/worker').is_file())
        self.assertTrue(log.is_file())

    def test_workspace_changed_paths_pin_committed_staged_unstaged_and_untracked_union(self):
        base = self.g('rev-parse', 'HEAD')
        ws = self.lane()
        (ws / 'staged').write_text('stage')
        self.g('add', 'staged', cwd=ws)
        (ws / 'file').write_text('unstaged')
        (ws / 'new').write_text('untracked')
        for ctx in (None, {'main': self.main, 'lane': 'safe'}):
            self.assertEqual(set(lanes.workspace_changed_paths(ws, base, lane_ctx=ctx)),
                             {'file', 'staged', 'new'})
        with self.assertRaises(lanes.LaneError):
            lanes.workspace_out(self.main, 'rev-parse', '--verify', 'absent')

    def test_gate_timeout_and_interrupt_restore_main_and_signal_handlers(self):
        self.lane()
        self.configure(gate='fake gate')
        before = self.g('rev-parse', 'HEAD')
        for interrupt in (False, True):
            proc = Mock()
            proc.poll.return_value = None
            proc.returncode = -9
            def communicate(**kwargs):
                if not kwargs:
                    return ('timeout tail', None)
                if interrupt:
                    signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
                    return ('interrupted', None)
                raise subprocess.TimeoutExpired('gate', 1, output='timeout ')
            proc.communicate.side_effect = communicate
            original = signal.getsignal(signal.SIGINT)
            real_popen = subprocess.Popen
            def popen(command, *args, **kw):
                return proc if command[0] == '/bin/sh' else real_popen(command, *args, **kw)
            with patch.object(lanes.subprocess, 'Popen', side_effect=popen), patch('_process_group.stop_group') as stop:
                code, result = lanes.land('repo', 'safe')
            stop.assert_called_once_with(proc)
            self.assertEqual(code, 2 if interrupt else 1)
            self.assertEqual(signal.getsignal(signal.SIGINT), original)
            self.assert_clean(before)

    def test_red_gate_restore_removes_only_merge_paths_and_keeps_gate_untracked_files(self):
        ws = lanes.ensure_lane(self.cfg, 'safe')['path']
        (Path(ws) / 'added').mkdir()
        (Path(ws) / 'added/new').write_text('from the lane\n')
        lanes.commit_lane(Path(ws), 'add a file', main=self.main, lane='safe')
        self.configure(gate='mkdir -p gate-out && echo log > gate-out/artifact && echo note > gate-note && exit 1')
        before = self.g('rev-parse', 'HEAD')
        code, result = lanes.land('repo', 'safe')
        self.assertEqual((code, result['status']), (1, 'red'))
        self.assertEqual(self.g('rev-parse', 'HEAD'), before)
        self.assertFalse((self.main / 'added').exists())
        self.assertEqual((self.main / 'gate-note').read_text(), 'note\n')
        self.assertEqual((self.main / 'gate-out/artifact').read_text(), 'log\n')
        self.assertEqual(self.g('status', '--porcelain', '--untracked-files=no'), '')
        self.assertTrue(result['main_unchanged'])

    def test_sigterm_after_the_gate_refuses_and_rolls_back(self):
        self.lane()
        self.configure(gate='true')
        before = self.g('rev-parse', 'HEAD')
        real = lanes.red_marker
        def term_then(message):  # the first call after the gate: deliver SIGTERM through the land's handler
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            return real(message)
        original = signal.getsignal(signal.SIGTERM)
        with patch.object(lanes, 'red_marker', side_effect=term_then):
            code, result = lanes.land('repo', 'safe')
        self.assertEqual((code, result.get('reason')), (2, 'land interrupted'))
        self.assertEqual(signal.getsignal(signal.SIGTERM), original)
        self.assert_clean(before)

    def test_secret_history_scan_cache_and_allowlist_pin_names_without_contents(self):
        # Decoy names only: construct the tree without writing a secret-named file.
        blob = self.g('rev-parse', 'HEAD:file')
        self.g('update-index', '--add', '--cacheinfo', '100644', blob, 'nested/decoy.env')
        self.g('commit', '-q', '-m', 'decoy name')
        found = lanes.scan_reachable_secrets(self.main)
        self.assertEqual(set(found), {'nested/decoy.env'})
        with self.assertRaisesRegex(lanes.LaneError, 'purge them from history'):
            lanes.refuse_tracked_secrets(self.cfg)
        lanes.refuse_tracked_secrets({**self.cfg, 'tracked_secret_allowlist': ['nested/decoy.env']})
        tips = lanes._ref_tips(self.main)
        self.assertEqual(lanes._read_secret_cache(self.main, tips), found)
        lanes._SECRET_SCAN_CACHE.pop(str(self.main), None)
        self.assertEqual(lanes.tracked_secret_index(self.main), found)
        cache = lanes._secret_cache_file(self.main)
        for data in ('bad json', '[]', json.dumps({'v': 1, 'tips': [list(t) for t in tips], 'paths': []}),
                     json.dumps({'v': 1, 'tips': [list(t) for t in tips], 'paths': {'x': [1]}})):
            cache.write_text(data)
            self.assertIsNone(lanes._read_secret_cache(self.main, tips))
        self.assertEqual(lanes._paths_for(b':100644 100644 a b R100', [b'old', b'new']), [b'new'])
        self.assertEqual(lanes._paths_for(b':100644 000000 a b D', [b'old']), [])
        self.assertEqual(lanes._parse_secret_log(b'COMMIT\0malformed\0COMMIT\0bad\n:meta\0'), {})
        self.assertFalse(lanes._secret_path('nested/DECOY.ENV.sample'))

    def test_dependency_seed_copies_independent_files_and_skips_existing_target(self):
        source = self.main / 'clients/web/vendor'
        source.mkdir(parents=True)
        (source / 'dependency').write_text('owner copy')
        target = self.root / 'dependency-lane'
        lanes.clone_lane_dependencies(self.main, target)
        copied = target / 'clients/web/vendor/dependency'
        self.assertEqual(copied.read_text(), 'owner copy')
        copied.write_text('lane copy')
        self.assertEqual((source / 'dependency').read_text(), 'owner copy')
        lanes.clone_lane_dependencies(self.main, target)
        self.assertEqual(copied.read_text(), 'lane copy')

    def test_merge_landing_and_explicit_message_pin_two_parents(self):
        self.lane()
        self.configure(land='merge')
        self.assertEqual(lanes.land('repo', 'safe', 'Owner message')[0], 0)
        self.assertEqual(len(self.g('show', '-s', '--format=%P').split()), 2)
        self.assertEqual(self.g('show', '-s', '--format=%B'), 'Owner message')

    def test_commit_hook_red_restores_main_and_inherited_red_subject_requires_override(self):
        self.lane(message='check-red: deliberate')
        before = self.g('rev-parse', 'HEAD')
        self.assertIn('land it with -m', lanes.land('repo', 'safe')[1]['reason'])
        self.assert_clean(before)
        hooks = self.root / 'owner-hooks'
        hooks.mkdir()
        hook = hooks / 'commit-msg'
        hook.write_text('#!/bin/sh\necho "error: owner hook refused" >&2\nexit 1\n')
        hook.chmod(0o755)
        self.configure(hooks_path=str(hooks))
        code, result = lanes.land('repo', 'safe', 'override')
        self.assertEqual((code, result['status'], result['stage']), (1, 'red', 'commit'))
        self.assert_clean(before)

    def test_leftover_recovery_preserves_merge_and_unrelated_staged_owner_work(self):
        (self.main / 'owner').write_text('pending')
        self.g('add', 'owner')
        self.assertFalse(lanes._recover_leftover_squash(self.main))
        self.assertTrue((self.main / 'owner').exists())
        self.g('reset', '--hard', 'HEAD')
        lock = self.main / '.git/cs-land.lock'
        for contents in ('', 'invalid', str(os.getpid())):
            lock.write_text(contents)
            self.assertEqual(lanes._land_lock_holder(self.main), os.getpid() if contents.isdigit() else None)
        (self.main / '.git/MERGE_HEAD').write_text(self.g('rev-parse', 'HEAD') + '\n')
        self.assertFalse(lanes._recover_leftover_squash(self.main))

    def test_cli_job_owns_lane_through_machine_finish(self):
        import _api_run

        self.lane()
        spec = self.root / "spec.yaml"
        spec.write_text("repo: repo\nlane: safe\n")
        finished = []

        def execute(*args, order, **kwargs):
            binding = json.loads(order)["order"]["_cs_lane_binding"]
            with lanes.lane_execution(self.main, "safe", binding):
                self.assertIn("busy", lanes.land("repo", "safe")[1]["reason"])
            return 0, json.dumps({"run_id": "fixture", "detail": {"stderr": "", "receipt": {}}}), False

        def finish(*args, input, **kwargs):
            binding = json.loads(input)["lane_binding"]
            with lanes.lane_execution(self.main, "safe", binding):
                self.assertIn("busy", lanes.land("repo", "safe")[1]["reason"])
            finished.append(True)
            return subprocess.CompletedProcess([], 0)

        with patch("_yaml.load", return_value={"repo": "repo", "lane": "safe"}), \
             patch("_node_env.node_env", return_value={}), patch.object(_api_run, "execute_harness", side_effect=execute):
            real_run = subprocess.run
            with patch.object(_api_run.subprocess, "run", side_effect=lambda argv, *args, **kwargs:
                              finish(argv, *args, **kwargs) if str(argv[0]).endswith("/machine-finish")
                              else real_run(argv, *args, **kwargs)):
                self.assertEqual(_api_run.launch_cli(self.root, "runner", json.dumps({"spec": spec.name})), 0)
        self.assertEqual(finished, [True])
        with lanes.lane_lock(self.cfg, "safe"):
            pass

    def test_harness_job_keeps_toolchain_grants_and_lane_reservation(self):
        import _api_run

        workspace = self.lane()
        spec = self.root / "spec.yaml"
        spec.write_text("repo: repo\nlane: safe\n")
        gitdir = lanes.assert_lane_git_pointer(workspace, self.main, "safe")
        scratch = None

        def execute(*args, env):
            nonlocal scratch
            self.assertEqual(json.loads(env["CS_HARNESS_LANE"])["path"], str(workspace))
            grants = json.loads(env["CS_HARNESS_SANDBOX"])
            self.assertEqual(grants["path"], str(gitdir))
            self.assertIn(str(self.main / ".git/objects"), grants["read_roots"])
            toolchain = json.loads(env["CS_HARNESS_TOOLCHAIN_ENV"])
            self.assertEqual(env["PATH"], toolchain["PATH"])
            self.assertEqual(toolchain["GIT_OPTIONAL_LOCKS"], "0")
            scratch = Path(toolchain["UV_CACHE_DIR"]).parent
            self.assertEqual(scratch.parent, workspace)
            self.assertTrue(scratch.is_dir())
            self.assertIn("busy", lanes.land("repo", "safe")[1]["reason"])
            return 0, json.dumps({"run_dir": str(self.root / "fixture")}), None

        def finish(*args, foreground, lane_binding):
            self.assertTrue(foreground)
            self.assertFalse(scratch.exists())
            with lanes.lane_execution(self.main, "safe", lane_binding):
                self.assertIn("busy", lanes.land("repo", "safe")[1]["reason"])
            row = {"task": "fixture", "trial": 1, "verdict": "pass", "stop": "done",
                   "turns": 1, "tool_calls": 0, "cost_usd": 0}
            return {"row": row}, subprocess.CompletedProcess([], 0, '{"state":"finalized"}', "")

        with patch("_yaml.load", return_value={"repo": "repo", "lane": "safe"}), \
             patch("_node_env.node_env", return_value={}), \
             patch.object(_api_run, "execute_harness", side_effect=execute), \
             patch.object(_api_run, "finish_request", side_effect=finish):
            self.assertEqual(_api_run.launch(self.root, "runner", [spec.name]), 0)
        with lanes.lane_lock(self.cfg, "safe"):
            pass

    def test_second_landing_cannot_take_live_kernel_lock(self):
        import fcntl
        lock = self.main / '.git/cs-land.lock'
        with lock.open('w') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, result = lanes.land('repo', 'safe')
            self.assertEqual(code, 2)
            self.assertIn('another landing', result['reason'])
        self.assertIsNone(lanes._LAND_GIT.get())

    def test_identical_lane_changes_are_refused_without_a_duplicate_commit(self):
        self.lane()
        (self.main / 'file').write_text('lane\n')
        before = self.commit(self.main, 'owner independently applied')
        code, result = lanes.land('repo', 'safe')
        self.assertEqual(code, 2)
        self.assertIn('already has', result['reason'])
        self.assert_clean(before)

    def test_hook_gated_paths_skip_explicit_gate_and_keep_owner_hook(self):
        self.lane()
        hooks = self.root / 'hooks'
        hooks.mkdir()
        hook = hooks / 'commit-msg'
        hook.write_text('#!/bin/sh\ntest "$CS_LAND_COMMIT" = 1\n')
        hook.chmod(0o755)
        self.configure(hooks_path=str(hooks), hook_gated=['file'], gate='exit 99')
        code, result = lanes.land('repo', 'safe')
        self.assertEqual(code, 0)
        self.assertIsNone(result['gate']['command'])
