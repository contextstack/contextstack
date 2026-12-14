"""Repository registration uses hermetic state and real disposable Git repositories."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

HERE = Path(__file__).resolve().parent
CS = HERE.parents[2]
sys.path[:0] = [str(HERE.parent / '_lib'), str(CS / 'ops/bin'), str(CS / 'scripts')]
from hermetic_env import hermetic_env
from scratch import scratch_dir
import _estate_io
import _repos


class ReposTests(unittest.TestCase):
    def setUp(self):
        temp = scratch_dir(prefix='repos-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = hermetic_env()
        env.update(HOME=str(self.root), CS_REPOS_FILE=str(self.root / 'config/repos.json'),
                   GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')
        patched = patch.dict(os.environ, env, clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        self.repo = self.root / 'project'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                 'commit', '-q', '--allow-empty', '-m', 'seed')
        self.remote = self.root / 'remote.git'

    def make_remote(self):
        self.git('branch', 'dev')
        self.git('clone', '-q', '--bare', str(self.repo), str(self.remote))

    def settings(self, **values):
        path = _repos.repos_file().with_name('settings.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(values))

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True)

    def cli(self, *args, ok=True):
        result = subprocess.run([sys.executable, str(CS / 'scripts/cs'), 'repo', *args],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0 if ok else 2, result.stdout + result.stderr)
        return result

    def test_round_trip(self):
        self.assertIn('no extra gate command', self.cli('list').stdout)
        result = self.cli('add', str(self.repo))
        self.assertIn('lanes will be siblings', result.stderr)
        self.assertIn('cs repo add --clone', result.stderr)
        path = _repos.repos_file()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text()),
                         {'project': {'path': str(self.repo), 'branch': 'main'}})
        self.assertEqual(_repos.inventory(), [{'name': 'project', 'path': str(self.repo), 'branch': 'main'}])
        self.assertIn('project\t' + str(self.repo) + '\tmain', self.cli('list').stdout)
        self.cli('remove', 'project')
        self.assertEqual(json.loads(path.read_text()), {})
        self.git('branch', 'dev')
        self.cli('add', str(self.repo), '--name', 'custom', '--branch', 'dev', '--gate', 'test -f ready')
        self.assertEqual(json.loads(path.read_text())['custom']['gate'], 'test -f ready')
        self.assertEqual(_repos.inventory()[0]['branch'], 'dev')

    def test_refusals_preserve_config(self):
        self.cli('add', str(self.root), ok=False)
        self.cli('add', str(self.repo), '--branch', 'missing', ok=False)
        self.cli('add', str(self.repo), '--name', 'Bad Name', ok=False)
        self.cli('add', str(self.repo))
        before = _repos.repos_file().read_bytes()
        self.cli('add', str(self.repo), ok=False)
        self.cli('add', str(self.repo), '--name', 'alias', ok=False)
        other = self.root / 'other'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(other)], check=True)
        self.cli('add', str(other), '--name', 'project', ok=False)
        self.cli('remove', 'missing', ok=False)
        self.assertEqual(_repos.repos_file().read_bytes(), before)

    def test_invalid_lane_setup_is_refused(self):
        from _lanes import LaneError, repo_config

        self.cli('add', str(self.repo))
        path = _repos.repos_file()
        config = json.loads(path.read_text())
        config['healthy'] = str(self.repo)
        for invalid in (None, 'touch file', ['touch file'], [[]], [['']], [['touch', 42]], [['a\0b']]):
            with self.subTest(invalid=invalid):
                config['project']['lane_setup'] = invalid
                path.write_text(json.dumps(config))
                self.assertEqual([row['name'] for row in _repos.inventory()], ['healthy', 'project'])
                self.assertEqual(repo_config('healthy')['lane_setup'], [])
                with self.assertRaisesRegex(LaneError, "repo 'project': lane_setup must be a list"):
                    repo_config('project')
                for args in (('list',), ('add', str(self.repo))):
                    self.assertIn('lane_setup must be a list', self.cli(*args, ok=False).stderr)
        other = self.root / 'other'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(other)], check=True)
        self.cli('add', str(other))

    def test_project_clone_and_lane(self):
        import _lanes

        self.make_remote()
        projects = self.root / 'projects'
        self.settings(projects_root='~/projects')
        self.cli('add', '--clone', str(self.remote), '--branch', 'dev')
        project = projects / 'remote'
        self.assertTrue((project / '.bare').is_dir())
        self.assertEqual((project / '.git').read_text(), 'gitdir: ./.bare\n')
        checkout = project / 'dev'
        self.assertEqual(_repos.read(), {'remote': {'path': str(checkout), 'branch': 'dev'}})
        self.assertEqual(_repos.git(checkout, 'rev-parse', '--abbrev-ref', '@{upstream}'), 'origin/dev')
        self.assertEqual(_repos.git(checkout, 'config', 'remote.origin.fetch'), _repos.FETCH_REFS)
        lane = _lanes.ensure_lane(_lanes.repo_config('remote'), 'test-lane')
        self.assertTrue((project / 'test-lane' / '.git').is_file())
        self.assertEqual(Path(lane['path']), project / 'test-lane')

    def test_sibling_clone(self):
        self.make_remote()
        self.settings(repo_layout='sibling')
        destination = self.root / 'plain'
        destination.mkdir()
        self.cli('add', '--clone', str(self.remote), str(destination), '--name', 'custom')
        self.assertTrue((destination / '.git').is_dir())
        self.assertEqual(_repos.read(), {'custom': {'path': str(destination), 'branch': 'main'}})
        self.assertEqual(self.cli('add', str(self.repo)).stderr, '')

    def test_settings_follow_config_root_without_repos_override(self):
        config = self.root / 'node-config'
        config.mkdir()
        config_link = self.root / 'config-link'
        config_link.symlink_to(config, target_is_directory=True)
        with patch.dict(os.environ, CS_CONFIG_ROOT=str(config_link)):
            os.environ.pop('CS_REPOS_FILE')
            self.settings(repo_layout='sibling')
            self.assertEqual(self.cli('add', str(self.repo)).stderr, '')
            import _lanes
            self.assertEqual(_lanes.repos_file(), config / 'repos.json')
            self.assertTrue((config / 'repos.json').is_file())

    def test_invalid_settings_allow_plain_registration(self):
        self.make_remote()
        settings = _repos.repos_file().with_name('settings.json')
        settings.parent.mkdir()
        settings.write_text('{')
        self.assertEqual(self.cli('add', str(self.repo)).stderr, '')
        self.assertIn('project', _repos.read())
        destination = self.root / 'clone'
        self.cli('add', '--clone', str(self.remote), str(destination), ok=False)
        self.assertFalse(destination.exists())

    def test_worktree_failure_rolls_back_destination(self):
        self.make_remote()
        git = _repos.git

        def fail_worktree(path, *args, **kwargs):
            if args[:2] == ('worktree', 'add'):
                self.assertTrue((path / '.bare').is_dir())
                Path(args[3]).mkdir()
                raise ValueError('git worktree creation failed')
            return git(path, *args, **kwargs)

        for existing in (False, True):
            with self.subTest(existing=existing):
                destination = self.root / ('clone-empty' if existing else 'clone-absent')
                if existing:
                    destination.mkdir()
                args = SimpleNamespace(action='add', clone=str(self.remote), path=str(destination),
                                       name='clone', branch=None, gate=None)
                with patch.object(_repos, 'git', side_effect=fail_worktree):
                    with self.assertRaisesRegex(ValueError, 'worktree creation failed'):
                        _repos.main(args)
                self.assertFalse(destination.exists())
                self.assertEqual(_repos.read(), {})
                self.cli('add', '--clone', str(self.remote), str(destination))
                self.cli('remove', destination.name)

    def test_registration_failure_rolls_back_destination(self):
        self.make_remote()
        destination = self.root / 'clone'
        args = SimpleNamespace(action='add', clone=str(self.remote), path=str(destination),
                               name=None, branch=None, gate=None)
        with patch.object(_repos, 'write_atomic', side_effect=OSError('write failed')):
            with self.assertRaisesRegex(OSError, 'write failed'):
                _repos.main(args)
        self.assertFalse(destination.exists())
        self.assertEqual(_repos.read(), {})

    def test_registration_fsync_failure_keeps_registered_checkout(self):
        self.make_remote()
        destination = self.root / 'clone'
        args = SimpleNamespace(action='add', clone=str(self.remote), path=str(destination),
                               name=None, branch=None, gate=None)
        with patch.object(_estate_io, '_fsync_dir', side_effect=OSError('fsync failed')):
            with self.assertRaisesRegex(OSError, 'fsync failed'):
                _repos.main(args)
        checkout = destination / 'main'
        self.assertTrue((checkout / '.git').is_file())
        self.assertEqual(_repos.read(), {'clone': {'path': str(checkout), 'branch': 'main'}})

    def test_clone_refuses_missing_or_nonempty_destination(self):
        self.make_remote()
        result = self.cli('add', '--clone', str(self.remote), ok=False)
        self.assertIn('DIR is required', result.stderr)
        existing = self.root / 'existing'
        existing.mkdir()
        marker = existing / '.keep'
        marker.touch()
        result = self.cli('add', '--clone', str(self.remote), str(existing), ok=False)
        self.assertIn('empty directory', result.stderr)
        self.assertEqual(list(existing.iterdir()), [marker])
        self.assertEqual(_repos.read(), {})

    def test_clone_errors_do_not_echo_url_credentials(self):
        # An invalid file URL forces a local Git error without contacting any host.
        url = 'file://test-user:test-password@localhost/nonexistent.git'
        destination = self.root / 'failed-clone'
        result = self.cli('add', '--clone', url, str(destination), ok=False)
        output = result.stdout + result.stderr
        self.assertIn('git clone failed', output)
        self.assertNotIn('test-user', output)
        self.assertNotIn('test-password', output)
        self.assertFalse(destination.exists())
        self.assertEqual(_repos.read(), {})

    def test_mcp_list_repos_dispatches_to_director(self):
        import cs_mcp
        repos = {'repos': [{'node': 'mac', 'name': 'project', 'path': str(self.repo), 'branch': 'main'}]}
        director = Mock()
        director.get.return_value = repos
        tools = cs_mcp.Tools(director, 'mac', can_land=False)
        schema = cs_mcp.handle(tools, {'method': 'tools/list'})
        self.assertIn('list_repos', [row['name'] for row in schema['tools']])
        response = cs_mcp.handle(tools, {'method': 'tools/call',
                                      'params': {'name': 'list_repos', 'arguments': {}}})
        self.assertEqual(json.loads(response['content'][0]['text']), repos)
        self.assertFalse(response.get('isError', False))
        director.get.assert_called_once_with('repos')

    def test_init_hints_only_when_unregistered(self):
        import cs_init
        cs = MagicMock(CONFIG=self.root / 'config', ROOT=self.root, CURRENT=self.root / 'current')
        init = MagicMock()
        init.step_first_job.return_value = 0
        with patch.object(cs_init._install_setup, 'init_setup_refusal', return_value=None), \
             patch.object(cs_init, 'Init', return_value=init), \
             patch.object(cs_init.os, 'readlink', return_value='releases/test'), \
             patch('builtins.print') as output:
            self.assertEqual(cs_init.main(cs, MagicMock()), 0)
            output.assert_called_once_with('Add a repository: cs repo add ~/path/to/project')
            output.reset_mock()
            self.cli('add', str(self.repo))
            self.assertEqual(cs_init.main(cs, MagicMock()), 0)
            output.assert_not_called()

    def test_short_form_inventory_and_preserved_fields(self):
        path = _repos.repos_file()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'old': str(self.repo), 'custom': {'path': '/other', 'hooks_path': 'hooks'}}))
        self.assertEqual(_repos.inventory()[1], {'name': 'old', 'path': str(self.repo), 'branch': 'main'})
        self.cli('remove', 'old')
        self.assertEqual(json.loads(path.read_text())['custom']['hooks_path'], 'hooks')


if __name__ == '__main__':
    unittest.main()
