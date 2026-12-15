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


class SetupNoteTests(unittest.TestCase):
    def assert_run_notes(self, info, skipped):
        import _api_run
        import _run_record

        run = _api_run.runs_dir(self.root) / info['reservation']
        run.mkdir(parents=True)
        row = dict(transcript=_api_run.transcript_id(run.name), note='existing diagnostic')
        # The receipt already has the warning unless a finishing check replaced its note.
        if info['created']:
            lanes.add_setup_note(row, info)
        _run_record.terminal(run, info['path'], row, run.name, 'spec', 'task', 0, 60,
                             cli_row=True, cli_lane=info)
        terminal = run / 'terminal.json'
        cli = json.loads(terminal.read_text())['cli_row']
        terminal.unlink()

        (run / 'execution.lock').touch()
        harness = dict(run_id=run.name, run_dir=str(run), transcript=row['transcript'],
                       workspace=info['path'], stimulus_dir=str(run / 'stimulus'), harness_lane=info,
                       trial=1, spec='spec', task='task', verdict='void', stop='cancelled', stimulus_sha='')
        receipt = dict(version=1, run_id=run.name, row=harness, trial=1, spec_id='spec', task_ref='task',
                       native=dict(stop='cancelled'), stimulus=dict(sha256=''), trace=dict(harness_trace={}),
                       finish=dict(mode='harness', defer=True))
        (run / _api_run.RECEIPT).write_text(json.dumps(receipt))
        _api_run.finish_harness(self.root, run, receipt, foreground=True)
        result = {}
        with patch.dict(self.step_row.__globals__, LEDGER=run / 'ledger.jsonl', estate_id=lambda _: 'fixture'):
            self.step_row(run, json.loads(terminal.read_text()), {'verdict': 'void'}, {}, result)
        fields = json.loads(result['row_line'])
        self.assertTrue(cli['note'].startswith('existing diagnostic'))
        for record in (cli, fields):
            note = record.get('note', '')
            self.assertEqual(note.count('Skipped lane_setup'), int(skipped))
            if skipped:
                self.assertIn('different commits', note)
                self.assertIn('manually', note)

    def test_skipped_setup_notes_on_creation_reuse_and_clear(self):
        with scratch_dir() as tmp, patch.dict(os.environ, hermetic_env(), clear=True):
            self.root = Path(tmp).resolve()
            self.step_row = runpy.run_path(str(HERE.parents[2] / 'ops/bin/finalize-run'))['step_row']
            main, ws = self.root / 'main', self.root / 'safe'
            cfg = dict(lanes.DEFAULTS, name='repo', path=main, lane_setup=[['setup']])
            marker = main / '.git/cs-lanes/safe/setup-skipped'

            def git_output(repo, command, *args):
                if command == 'worktree':
                    ws.mkdir()
                return 'base'

            with patch.object(lanes, 'git_common_dir', return_value=main / '.git'), \
                 patch.object(lanes, 'refuse_tracked_secrets'), patch.object(lanes, 'clone_lane_dependencies'), \
                 patch.object(lanes, 'out', side_effect=git_output), patch.object(lanes, 'workspace_out', side_effect=git_output), \
                 patch.object(lanes, 'git', return_value=Mock(returncode=0)), \
                 patch.object(lanes, 'worktrees') as trees, patch.object(lanes, 'lane_out') as tip, \
                 patch.object(lanes, 'run_lane_setup') as setup, patch('sys.stderr'):
                for clear in ('manual', 'disabled', 'removed', 'success'):
                    with self.subTest(clear=clear):
                        cfg['lane_setup'] = [['setup']]
                        trees.return_value = {}
                        tip.return_value = 'other'
                        first = lanes.ensure_lane(cfg, 'safe', setup_log=self.root / 'log')
                        self.assertTrue(marker.is_file())
                        self.assert_run_notes(first, True)
                        trees.return_value = {str(ws): 'refs/heads/lane/safe'}
                        self.assert_run_notes(lanes.ensure_lane(cfg, 'safe'), True)
                        setup.assert_not_called()
                        if clear == 'manual':
                            marker.unlink()
                        elif clear == 'disabled':
                            del cfg['lane_setup']
                        elif clear == 'removed':
                            with self.assertRaises(lanes.LaneError):
                                lanes._remove_landed_worktree(cfg, 'safe', ws, 'replaced')
                            self.assertTrue(marker.exists(), 'a failed cleanup keeps the warning')
                            registered = trees.return_value
                            trees.side_effect = [registered, {}]
                            lanes._remove_landed_worktree(cfg, 'safe', ws, lanes.worktree_identity(ws))
                            trees.side_effect = None
                            self.assertFalse(marker.exists())
                            ws.mkdir()
                        else:
                            ws.rmdir()
                            trees.return_value = {}
                            tip.return_value = 'base'
                        self.assert_run_notes(lanes.ensure_lane(cfg, 'safe'), False)
                        self.assertFalse(marker.exists())
                        ws.rmdir()
                setup.assert_called_once()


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
        self.g('add', 'file')
        seed = self.g('commit-tree', self.g('write-tree'), '-m', 'seed')
        self.g('update-ref', 'HEAD', seed)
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

    def test_reused_lane_without_new_changes_is_not_harvested(self):
        from _machine_finish import Check, task

        ws = self.lane()
        lane = lanes.ensure_lane(self.cfg, 'safe')
        base = self.g('rev-parse', 'HEAD', cwd=ws)
        row = {"base_sha": base}
        def emit(verdict, stop):
            self.assertEqual(verdict, "fail")
            raise RuntimeError(stop)

        with patch("_machine_finish.publish"), self.assertRaisesRegex(RuntimeError, "no_changes"):
            task(self.root, ws, row, lambda: Check(0, "", ""),
                 emit, None, None, "done", lane, False, None, [], "task", lambda: None,
                 writes=True, writer_reply="No edits needed.")
        self.assertEqual(row["reason"], "agent's last message: No edits needed.")

    def test_harness_commit_refusal_records_harvest_failure_once(self):
        lane = lanes.ensure_lane(self.cfg, 'harness')
        ws = Path(lane['path'])
        head = self.g('rev-parse', 'HEAD', cwd=ws)
        (ws / 'file').write_text('candidate')
        run = self.root / 'run'
        (run / 'evidence').mkdir(parents=True)
        (run / 'evidence/manifest.json').write_text('{"capture_state":"incomplete"}')
        tree = lanes.lane_worktree_tree(lane['main'], lane['lane'], ws)
        (run / 'check.json').write_text(json.dumps(dict(verdict='pass', exit_code=0, candidate_tree=tree)))
        terminal = run / 'terminal.json'
        terminal.write_text(json.dumps(dict(harness_lane=lane, task='task', transcript='run/transcript.md',
                                            stop='done', verdict='pass', turns=1, tool_calls=0, cost_usd=None)))
        ledger = self.root / 'ledger.jsonl'
        finalize = runpy.run_path(str(HERE.parents[2] / 'ops/bin/finalize-run'))['finalize']
        with patch.dict(finalize.__globals__, LEDGER=ledger, estate_id=lambda _: 'fixture',
                        outbox_dir=lambda: self.root / 'outbox', report_cells=lambda: []), \
             patch.object(lanes, 'commit_lane', wraps=lanes.commit_lane) as commit:
            for attempt in range(2):
                result = finalize(run, json.loads(terminal.read_text()))
                self.assertEqual((result['verdict'], result['stop']), ('fail', 'harvest'))
                self.assertEqual(result['row_appended'], attempt == 0)
            commit.assert_called_once()
        row = json.loads(ledger.read_text())
        self.assertEqual(row['note'], 'no complete lane candidate to commit')
        self.assertEqual(json.loads((run / 'check.json').read_text())['verdict'], 'pass')
        for record in (row, json.loads(terminal.read_text()), json.loads((run / 'finalized.json').read_text())):
            self.assertEqual((record['verdict'], record['stop']), ('fail', 'harvest'))
        self.assertEqual(self.g('rev-parse', 'HEAD', cwd=ws), head)
        self.assertEqual((ws / 'file').read_text(), 'candidate')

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

    def test_lane_host_harvest_matches_private_evidence_after_retry(self):
        from _machine_finish import Check, task
        from _read_only_lane import snapshot, changes
        from _executor import allowlist_env

        ws = self.lane()
        (ws / 'remove').touch()
        (ws / 'script').write_text('echo hello\n')
        parent = lanes.commit_lane(ws, 'existing changes', main=self.main, lane='safe')
        lane = lanes.ensure_lane(self.cfg, 'safe')
        self.assertEqual(lane['base'], parent)
        before = snapshot(ws, lane)
        env = allowlist_env([], self.root, ws)
        self.assertEqual(env['GIT_OPTIONAL_LOCKS'], '0')
        for args in (['status'], ['diff'], ['log'], ['show'], ['blame', 'file']):
            subprocess.run(['git', *args], env=env, cwd=ws, check=True, capture_output=True)
        self.assertFalse(changes(ws, lane, before))
        (ws / 'file').write_text('edited')
        (ws / 'new').write_text('new')
        (ws / 'remove').unlink()
        (ws / 'script').chmod(0o755)
        (ws / 'link').symlink_to('file')
        capture = runpy.run_path(str(HERE.parents[2] / 'ops/bin/publish-evidence'))['candidate_diff']
        index = lanes.expected_lane_gitdir(self.main, 'safe') / 'index'
        original = index.read_bytes()
        diff, files, ok, note, tree = capture(ws, dict(kind='git', commit=parent), lane_git=lane)
        self.assertTrue(ok, note)
        self.assertEqual(index.read_bytes(), original)
        self.assertEqual({f['path'] for f in files}, {'file', 'new', 'remove', 'script', 'link'})
        evidence = dict(capture_state='complete', candidate_tree=tree)
        (self.root / 'evidence').mkdir()
        (self.root / 'evidence/manifest.json').write_text(json.dumps(evidence))

        def emit(verdict, stop, **extra):
            raise RuntimeError(verdict + ' ' + stop)

        for stop, code, result in [('done', 1, 'fail check'), ('timeout', 0, 'fail timeout'),
                                   ('done', 0, 'pass done')]:
            self.assertEqual(self.g('rev-parse', 'HEAD', cwd=ws), parent)
            self.assertEqual(index.read_bytes(), original)
            lane = lanes.ensure_lane(self.cfg, 'safe')
            self.assertTrue(lane['dirty_at_start'])
            with patch('_machine_finish.publish', return_value=evidence), self.assertRaisesRegex(RuntimeError, result):
                task(self.root, ws, dict(base_sha=parent, lane={}), lambda: Check(code, '', '', candidate_tree=tree),
                     emit, None, None, stop, lane, False, None, [], 'task', lambda: None, writes=True)
        self.assertEqual(self.g('rev-parse', 'HEAD^', cwd=ws), parent)
        self.assertEqual(self.g('rev-parse', 'HEAD^{tree}', cwd=ws), tree)
        self.assertEqual(self.g('status', '--porcelain', cwd=ws), '')
        self.assertEqual(self.g('show', 'HEAD:file', cwd=ws), 'edited')
        self.assertEqual(self.g('show', 'HEAD:new', cwd=ws), 'new')
        self.assertNotIn('remove', self.g('ls-tree', 'HEAD', cwd=ws))
        self.assertTrue(self.g('ls-tree', 'HEAD', 'script', cwd=ws).startswith('100755'))
        self.assertTrue(self.g('ls-tree', 'HEAD', 'link', cwd=ws).startswith('120000'))
        self.assertEqual(self.g('show', 'HEAD:link', cwd=ws), 'file')

    def candidate_diff(self, lane):
        capture = runpy.run_path(str(HERE.parents[2] / 'ops/bin/publish-evidence'))['candidate_diff']
        return capture(Path(lane['path']), dict(kind='git', commit=lane['base']), lane)

    def capture_lane(self, lane):
        _, files, ok, note, tree = self.candidate_diff(lane)
        self.assertTrue(ok, note)
        (self.root / 'evidence').mkdir()
        (self.root / 'evidence/manifest.json').write_text(json.dumps(dict(capture_state='complete', candidate_tree=tree)))
        return tree, {f['path'] for f in files}

    def test_proposed_and_global_filters(self):
        ws = Path(lanes.ensure_lane(self.cfg, 'safe')['path'])
        for driver in ('git-crypt', 'lfs'):
            self.g('config', f'filter.{driver}.clean', 'touch ran-filter; cat')
        asset = ws / 'asset'
        asset.write_text('PLAINTEXT-KEY')
        blob = self.g('hash-object', '--no-filters', str(asset))
        attrs = ws / '.gitattributes'
        attrs.write_text('asset filter=git-crypt\n')
        with self.assertRaisesRegex(lanes.LaneError, 'asset.*git-crypt'):
            lanes.stage_lane(self.main, 'safe', ws)
        attrs.unlink()
        (self.root / 'owner-attrs').write_text('asset filter=lfs\n')
        (self.root / '.gitconfig').write_text('[core]\nattributesFile = ~/owner-attrs\n')
        with self.assertRaisesRegex(lanes.LaneError, 'asset.*lfs'):
            lanes.stage_lane(self.main, 'safe', ws)
        self.assertFalse((ws / 'ran-filter').exists())
        self.assertNotEqual(lanes.git(self.main, 'cat-file', '-e', blob).returncode, 0)

    def test_changed_attributes_checked_during_manual_staging(self):
        (self.main / '.gitattributes').write_text('file -filter\n')
        self.g('add', '.gitattributes')
        self.g('update-ref', 'HEAD', self.g('commit-tree', self.g('write-tree'), '-m', 'attributes'))
        ws = Path(lanes.ensure_lane(self.cfg, 'safe')['path'])
        self.g('config', 'filter.lfs.clean', 'touch ran-filter; cat')
        (ws / '.gitattributes').write_text('file filter=lfs\n')
        (ws / 'file').write_text('decoded')
        landing = lanes._LAND_GIT.set(lanes.LandGit(self.cfg))
        try:
            with self.assertRaisesRegex(lanes.LaneError, 'file.*lfs'):
                lanes.stage_lane(self.main, 'safe', ws, tracked_only=True)
        finally:
            lanes._LAND_GIT.reset(landing)
        self.assertFalse((ws / 'ran-filter').exists())

    def test_manual_tracked_backup(self):
        ws = Path(lanes.ensure_lane(self.cfg, 'safe')['path'])
        (ws / 'file').write_text('owner staged')
        self.g('add', 'file', cwd=ws)
        staged = self.g('write-tree', cwd=ws)
        (ws / 'file').write_text('later edit')
        oid = lanes.commit_tracked_lane_changes(ws, 'manual', main=self.main, lane='safe')
        self.assertEqual(self.g('show', oid + ':file'), 'later edit')
        self.assertEqual(self.g('show', f'refs/cs-staged/safe/{staged}:file'), 'owner staged')

    def test_red_gate_refuses_to_overwrite_an_edit_to_a_merged_path(self):
        self.lane()
        self.configure(gate='echo owner > file; exit 1')
        code, result = lanes.land('repo', 'safe')
        self.assertEqual((code, result['status']), (2, 'refused'))
        self.assertIn('git reset --merge', result['reason'])
        self.assertEqual((self.main / 'file').read_text(), 'owner\n')

    def test_red_gate_keeps_owner_edit(self):
        ws = Path(lanes.ensure_lane(self.cfg, 'safe')['path'])
        (ws / 'added').write_text('lane')
        lanes.commit_lane(ws, 'add', main=self.main, lane='safe')
        self.configure(gate='echo owner > file; exit 1')
        code, result = lanes.land('repo', 'safe')
        self.assertEqual((code, result['status']), (1, 'red'))
        self.assertEqual((self.main / 'file').read_text(), 'owner\n')
        self.assertFalse((self.main / 'added').exists())
        self.assertFalse(result['main_unchanged'])
        self.assertEqual(self.g('diff', '--cached', '--name-only'), '')

    def test_red_gate_refuses_to_reset_owner_staging(self):
        self.lane()
        self.configure(gate='echo staged > file && git add file && echo later > file; exit 1')
        code, result = lanes.land('repo', 'safe')
        self.assertEqual((code, result['status']), (2, 'refused'))
        self.assertIn('git diff --cached', result['reason'])
        self.assertEqual(self.g('show', ':file'), 'staged')
        self.assertEqual((self.main / 'file').read_text(), 'later\n')

    def test_lane_filter_requires_a_driver_in_owner_config(self):
        (self.main / '.gitattributes').write_text('file filter=other.name\n')
        self.g('add', '.')
        self.g('update-ref', 'HEAD', self.g('commit-tree', self.g('write-tree'), '-m', 'attributes'))
        lane = lanes.ensure_lane(self.cfg, 'safe')
        ws = Path(lane['path'])
        self.g('config', 'extensions.worktreeConfig', 'true')
        self.g('config', '--worktree', 'filter.other.name.clean', 'touch ran-filter; cat', cwd=ws)
        self.g('config', 'filter.other.name.required', 'false')
        (ws / 'file').write_text('edit')
        # No driver in the owner's config: Git would not filter the owner's own commit either.
        self.assertEqual(self.capture_lane(lane)[1], {'file'})
        self.assertFalse((ws / 'ran-filter').exists())
        (self.root / '.gitconfig').write_text('[filter "other.name"]\nprocess = false\n')
        with self.assertRaisesRegex(lanes.LaneError, 'file.*other.name'):
            lanes.lane_worktree_tree(self.main, 'safe', ws)
        # A driver the owner defines through an include counts too.
        (self.root / 'filters.inc').write_text('[filter "other.name"]\nprocess = false\n')
        (self.root / '.gitconfig').write_text('[include]\npath = filters.inc\n')
        with self.assertRaisesRegex(lanes.LaneError, 'file.*other.name'):
            lanes.lane_worktree_tree(self.main, 'safe', ws)
        # Even a pre-existing staged removal cannot hide the committed rule.
        (ws / '.gitattributes').unlink()
        self.g('add', '.gitattributes', cwd=ws)
        with self.assertRaisesRegex(lanes.LaneError, 'file.*other.name'):
            lanes.lane_worktree_tree(self.main, 'safe', ws)

    def test_filtered_lane_preserves_blob_and_refuses_plaintext(self):
        from _machine_finish import lane_unchanged

        (self.main / '.gitattributes').write_text('asset filter=fake\n')
        (self.main / 'asset').write_text('pointer\n')
        self.g('add', '.')
        self.g('update-ref', 'HEAD', self.g('commit-tree', self.g('write-tree'), '-m', 'filtered'))
        # Only the fixture checkout smudges the pointer. Trap any subsequent driver execution.
        self.g('config', 'filter.fake.smudge', 'sed s/pointer/decoded/')
        ws = self.root / 'safe'
        self.g('worktree', 'add', '-qb', 'lane/safe', str(ws))
        self.assertEqual((ws / 'asset').read_text(), 'decoded\n')
        # Model a settled checkout even on Git builds with second-resolution racy checks.
        index = lanes.expected_lane_gitdir(self.main, 'safe') / 'index'
        stamp = index.stat().st_mtime + 2
        os.utime(index, (stamp, stamp))
        for field in ('clean', 'smudge'):
            self.g('config', 'filter.fake.' + field, 'touch ran-filter; cat')
        lane = lanes.ensure_lane(self.cfg, 'safe')
        self.assertTrue(lane_unchanged(ws, lane, lane['base']))
        (ws / 'file').write_text('edit')
        # Force the rewritten evidence index to be racily clean for the untouched asset.
        lane_git = lanes.lane_git

        def racy_add(main, name, path, *args, **kwargs):
            result = lane_git(main, name, path, *args, **kwargs)
            if args == lanes.LANE_ADD and not result.returncode:
                mtime = (ws / 'asset').stat().st_mtime_ns
                os.utime(kwargs['index'], ns=(mtime, mtime))
            return result

        with patch.object(lanes, 'lane_git', racy_add):
            tree, paths = self.capture_lane(lane)
        self.assertEqual(paths, {'file'})
        # Catch a pre-add index rewrite even when the clock crosses a second boundary.
        cutoff = index.stat().st_mtime_ns
        stage = lanes.stage_lane

        def check_index(*args, **kwargs):
            self.assertEqual(index.stat().st_mtime_ns, cutoff)
            return stage(*args, **kwargs)

        with patch.object(lanes, 'stage_lane', check_index):
            oid = lanes.commit_lane(ws, 'edit', main=self.main, lane='safe', run_dir=self.root)
        self.assertEqual(self.g('rev-parse', oid + '^{tree}'), tree)
        self.assertEqual(self.g('show', oid + ':asset'), 'pointer')
        (ws / 'asset').write_text('private data')
        with self.assertRaisesRegex(lanes.LaneError, 'filter.*asset|asset.*filter'):
            lanes.commit_lane(ws, 'unsafe', main=self.main, lane='safe')
        self.assertFalse((ws / 'ran-filter').exists())
        fresh = Path(lanes.ensure_lane(self.cfg, 'fresh')['path'])
        self.assertFalse((fresh / 'ran-filter').exists())
        self.assertFalse((self.main / 'ran-filter').exists())

    def test_reuse_clears_legacy_index_flags(self):
        for flag in ('assume-unchanged', 'skip-worktree'):
            with self.subTest(flag=flag):
                ws = Path(lanes.ensure_lane(self.cfg, flag)['path'])
                self.g('update-index', '--' + flag, 'file', cwd=ws)
                (ws / 'file').write_text(flag)
                self.assertTrue(lanes.ensure_lane(self.cfg, flag)['dirty_at_start'])
                self.assertEqual(self.g('ls-files', '-v', cwd=ws), 'H file')

    def sparse_lane(self):
        (self.main / 'outside').mkdir()
        (self.main / 'outside/file').touch()
        self.g('add', '.')
        self.g('update-ref', 'HEAD', self.g('commit-tree', self.g('write-tree'), '-m', 'sparse'))
        lane = lanes.ensure_lane(self.cfg, 'safe')
        ws = Path(lane['path'])
        self.g('sparse-checkout', 'set', '--cone', 'inside', cwd=ws)
        return lane, ws

    def test_sparse_lane_refuses_unstaged_edits(self):
        lane, ws = self.sparse_lane()
        (ws / 'outside').mkdir()
        (ws / 'outside/file').write_text('hidden')
        _, _, ok, note, tree = self.candidate_diff(lane)
        self.assertFalse(ok)
        self.assertFalse(tree)
        self.assertIn('outside/file', note)
        with self.assertRaisesRegex(lanes.LaneError, 'outside/file'):
            lanes.commit_lane(ws, 'edit', main=self.main, lane='safe')
        self.assertEqual(self.g('rev-parse', 'HEAD', cwd=ws), lane['base'])

    def test_sparse_lane_keeps_skip_worktree(self):
        lane, ws = self.sparse_lane()
        self.g('update-index', '--assume-unchanged', 'file', cwd=ws)
        (ws / 'file').write_text('edit')
        lane = lanes.ensure_lane(self.cfg, 'safe')
        tree, paths = self.capture_lane(lane)
        self.assertEqual(paths, {'file'})
        oid = lanes.commit_lane(ws, 'edit', main=self.main, lane='safe', run_dir=self.root)
        self.assertEqual(self.g('rev-parse', oid + '^{tree}'), tree)
        self.assertEqual(self.g('ls-files', '-t', 'outside/file', cwd=ws), 'S outside/file')
        self.assertEqual(self.g('status', '--porcelain', cwd=ws), '')

    def test_lane_harvest_refuses_evidence_from_a_different_tree(self):
        lane = lanes.ensure_lane(self.cfg, 'safe')
        ws = Path(lane['path'])
        checked = lanes.lane_worktree_tree(self.main, 'safe', ws)
        (ws / 'file').write_text('different candidate')
        self.capture_lane(lane)
        with self.assertRaisesRegex(lanes.LaneError, 'differs from checked tree'):
            lanes.commit_lane(ws, 'refused', main=self.main, lane='safe', run_dir=self.root, checked_tree=checked)
        self.assertEqual(self.g('rev-parse', 'HEAD', cwd=ws), lane['base'])

    def test_lane_harvest_detects_same_size_edit_with_restored_mtime(self):
        lane = lanes.ensure_lane(self.cfg, 'safe')
        ws = Path(lane['path'])
        self.g('config', 'core.trustctime', 'false')
        self.g('config', 'core.checkStat', 'minimal')
        stamp = (ws / 'file').stat().st_mtime_ns
        (ws / 'new').touch()
        self.capture_lane(lane)
        (ws / 'file').write_text('edit\n')
        os.utime(ws / 'file', ns=(stamp, stamp))
        with self.assertRaisesRegex(lanes.LaneError, 'differs from published evidence'):
            lanes.commit_lane(ws, 'refused', main=self.main, lane='safe', run_dir=self.root)
        self.assertEqual(self.g('rev-parse', 'HEAD', cwd=ws), lane['base'])

    def test_lane_harvest_handles_legacy_staging(self):
        lane = lanes.ensure_lane(self.cfg, 'safe')
        ws = Path(lane['path'])
        (ws / 'file').write_text('staged')
        self.g('add', 'file', cwd=ws)
        staged = self.g('write-tree', cwd=ws)
        (ws / 'file').write_text('unstaged')
        candidate, _ = self.capture_lane(lane)
        oid = lanes.commit_lane(ws, 'edit', main=self.main, lane='safe', run_dir=self.root)
        self.assertEqual(self.g('show', candidate + ':file'), 'unstaged')
        self.assertEqual(self.g('show', oid + ':file'), 'unstaged')
        # No branch retains the owner's staged version.
        blob = self.g('rev-parse', staged + ':file')
        self.assertNotIn(blob, self.g('rev-list', '--objects', '--branches'))
        self.assertEqual(self.g('show', f'refs/cs-staged/safe/{staged}:file'), 'staged')

    def test_refuse_lane_inside_bare_common_directory(self):
        bare = self.root / 'proj.git'
        self.g('clone', '-q', '--bare', str(self.main), str(bare))
        main = bare / 'main'
        self.g('worktree', 'add', '-q', str(main), 'main', cwd=bare)
        with self.assertRaisesRegex(lanes.LaneError, 'outside the Git common directory'):
            lanes.ensure_lane(dict(self.cfg, path=main), 'safe')
        self.assertFalse((bare / 'safe').exists())

    def legacy_lane_receipt(self):
        import _machine_finish as finish
        from _estate_io import native_caller

        lane = lanes.ensure_lane(self.cfg, 'safe')
        ws = Path(lane['path'])
        run = self.root / 'run'
        (run / 'stimulus').mkdir(parents=True)
        (run / 'stimulus/check').touch()
        caller, reads = native_caller({}, self.root, run, ws, run / 'tmp', lane)
        legacy = dict(caller, lane=dict(caller['lane'], own_git_dir='old', ref_paths=['old'], other_worktrees=[]))
        row = dict(trial=1, stimulus_sha='sha', transcript=finish.transcript_id(run.name), base_sha=lane['base'])
        receipt = finish.execution_receipt(run, ws, row, 'spec', 'task', 'name', 0, 60, 'gate', 'done',
            None, {}, Mock(terminal_fields=lambda: {}), lane, False, [], self.root / 'policy/sandbox.json',
            legacy, reads, None, [], 0, {})
        return run, ws, receipt, caller, legacy

    def test_finish_records_switched_lane_branch(self):
        import _machine_finish as finish

        run, ws, receipt, _, _ = self.legacy_lane_receipt()
        self.g('switch', '-c', 'other', cwd=ws)
        with patch.object(finish, 'runs_dir', return_value=self.root), patch.object(finish, 'verify_frozen_stimulus'), \
                patch.object(finish, 'result'):
            finish.finish_receipt(self.root, run, receipt)
        row = json.loads((run / 'terminal.json').read_text())['cli_row']
        self.assertEqual(row['verdict'], 'void')
        self.assertIn('refs/heads/lane/safe', row['note'])

    def test_finish_rebuilds_legacy_lane_grant(self):
        import _machine_finish as finish

        run, _, receipt, caller, legacy = self.legacy_lane_receipt()

        def gate(*args):
            args[-1]([], 60, grader=None)
            return dict(verdict='pass', steps=[])

        with patch.object(finish, 'runs_dir', return_value=self.root), patch.object(finish, 'verify_frozen_stimulus'), \
                patch.object(finish, 'gate_check', gate), patch.object(finish, 'sandboxed_check') as check, \
                patch.object(finish, 'emit'):
            finish.finish_receipt(self.root, run, receipt)
        self.assertEqual(check.call_args.args[6], caller)
        self.assertEqual(receipt['sandbox']['caller'], legacy)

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
                marker = lanes.lane_admin(self.main, name) / 'setup-skipped'
                marker.touch()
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
                self.assertFalse(marker.exists())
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
        for path in (ws / '.git', admin / 'index', admin / 'commondir', admin / 'gitdir'):
            saved = path.with_suffix('.saved')
            path.rename(saved)
            path.symlink_to(saved)
            with self.subTest(symlink=path), self.assertRaises(lanes.LaneError):
                lanes.lane_out(self.main, 'safe', ws, 'status')
            path.unlink()
            saved.rename(path)
        self.assertEqual(len(lanes.sandbox_read_roots(self.main, 'safe', ws)), 3)
        from _estate_io import native_caller
        from sandbox_profile import render_profile
        caller, roots = native_caller({}, self.root, self.root / 'run', ws, self.root / 'tmp', dict(main=self.main, lane='safe'))
        self.assertEqual(caller["lane"]["common_git_dir"], str(self.main / ".git"))
        if sys.platform != "darwin":
            return
        rules = render_profile(self.root, ws, self.root / 'tmp', caller=caller, read_roots=roots)
        common = json.dumps(str(self.main / '.git'))
        self.assertEqual(rules.splitlines()[-1], f'(deny file-write* file-link (subpath {common}))')

    def test_packed_lane_needs_no_writable_loose_ref_for_launch(self):
        from _estate_io import native_caller
        ws = self.lane()
        self.g('pack-refs', '--all')
        common = lanes.git_common_dir(self.main)
        packed = (common / 'packed-refs').read_bytes()
        ref = common / 'refs/heads/lane/safe'
        if ref.parent.exists():
            ref.parent.rmdir()
        log = common / 'logs/refs/heads/lane/safe'
        log.unlink()
        log.parent.rmdir()
        native_caller({}, self.root, self.root / 'run', ws, self.root / 'tmp', dict(main=self.main, lane='safe'))
        self.assertFalse(ref.parent.exists())
        self.assertFalse(log.parent.exists())
        (ws / 'file').write_text('new')
        lanes.commit_lane(ws, 'after packing', main=self.main, lane='safe')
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
        staged = self.g('write-tree', cwd=ws)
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
            self.assertIn(str(self.main / ".git"), grants["deny_write"])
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
