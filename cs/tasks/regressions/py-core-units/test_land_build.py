from contextlib import contextmanager
import json
import shutil
import sys
import unittest
from unittest.mock import patch

import test_land_discovery as discovery
from test_land_discovery import _land_check, _lanes

WEB_STEP = {"path": "clients/web", "run": "build"}


class BuildFixture(discovery.Fixture):
    def npm(self, path, scripts=None):
        self.write(path + "/package.json", json.dumps({"scripts": scripts or {}}))
        self.write(path + "/package-lock.json", json.dumps({"lockfileVersion": 3, "packages": {}}))

    def composer(self, path):
        self.write(path + "/composer.json", "{}")
        self.write(path + "/composer.lock", '{"packages": []}')

    def config(self, **extra):
        return _lanes.repo_config("demo", repos={"demo": {"path": str(self.repo), **extra}})

    def gate(self, build=None, prefetch=None, build_rc=0, output="", missing=()):
        """Run sandbox_gate over the fixture checkout with fake installs and a fake sandbox launcher."""
        root = self.root / ("gate-%d" % len(list(self.root.glob("gate-*"))))
        root.mkdir()
        self.calls, self.record, self.built = [], [], []

        @contextmanager
        def checkout(main, before, tree, worktree, git, out):
            shutil.copytree(self.repo, worktree, symlinks=True)
            (worktree / ".git").rename(root / "git")
            (worktree / ".git").write_text("gitdir: %s\n" % (root / "git"))
            self.worktree = worktree
            yield worktree

        def run(argv, cwd, env):
            self.calls.append(argv)
            if argv[0] == "LAUNCH":
                return build_rc, output
            if argv[0] == "composer":
                (cwd / "vendor").mkdir()
            else:
                (cwd / "node_modules").mkdir()
            return 0, ""

        toolchains = _land_check._toolchains
        which = lambda name, path=None: None if name in missing else "/bin/" + name
        with patch.object(_land_check, "detached_checkout", checkout), \
                patch.object(_land_check, "composer_auth", return_value={}), \
                patch.object(_land_check, "render_land_check_request", return_value=b""), \
                patch.object(_land_check, "linux_gate_command", return_value=["LAUNCH"]), \
                patch.object(_land_check, "SEATBELT", "LAUNCH"), \
                patch.object(_land_check, "land_check_request", return_value={}), \
                patch.object(_land_check, "tmpdir_parent", lambda: str(self.root)), \
                patch.object(_land_check, "TMPDIR_LIMIT", 4096), \
                patch.object(_land_check.subprocess, "check_output", return_value=str(self.root / "d/T")), \
                patch.object(_land_check.shutil, "which", which), \
                patch.object(toolchains, "discover_path_dirs", return_value=()), \
                patch.object(toolchains, "discover", return_value=()), \
                patch.object(toolchains, "discover_sandbox_links", return_value=()), \
                patch.object(toolchains, "node_toolchain", return_value={
                    "node": None, "npm": None, "prefixes": [], "roots": [], "links": []}):
            (root / "estate/current/bin").mkdir(parents=True)
            (root / "estate/current/bin/cs-sandbox").touch()
            with _land_check.sandbox_gate(
                    self.root / "main", self.root / "common", "before", "tree", root / "scratch",
                    root / "estate", None, None, run, self.record, prefetch, build=build,
                    build_record=self.built) as (_, argv, _, _, _):
                # Darwin passes a profile path to the launcher; only the shell command matters here.
                return [call[-1] for call in self.calls if call[0] == "LAUNCH"]


class ConfigTests(BuildFixture):
    def test_key_defaults_to_none_and_keeps_an_empty_list(self):
        self.assertIsNone(self.config()["land_build"])
        self.assertEqual(self.config(land_build=[])["land_build"], [])

    def test_discovered_and_listed_npm_projects_are_accepted_with_normalized_paths(self):
        self.npm("web")
        steps = [{"path": "./web/", "run": "build:prod_1-x"}]
        expected = [{"path": "web", "run": "build:prod_1-x"}]
        self.assertEqual(self.config(land_build=steps)["land_build"], expected)
        listed = [{"kind": "npm", "path": "web"}]
        self.assertEqual(self.config(land_build=steps, land_prefetch=listed)["land_build"], expected)

    def refused(self, reason, **extra):
        with self.subTest(**extra), self.assertRaisesRegex(_lanes.LaneError, "repo 'demo': .*" + reason):
            self.config(**extra)

    def test_malformed_values_are_refused(self):
        self.npm("web")
        for value in ({}, "build", [1], [{"path": "web"}], [{"run": "build"}],
                      [{"path": "web", "run": "build", "extra": 1}],
                      [{"path": "web", "run": "build"}, {"path": "./web", "run": "build"}]):
            self.refused("land_build", land_build=value)

    def test_paths_outside_the_repo_are_refused(self):
        for path in ("/tmp/x", "..", "web/../web", "../web", "", "~/web", "a\0b", 1):
            self.refused("land_build path", land_build=[{"path": path, "run": "build"}])

    def test_only_a_bare_script_name_is_accepted(self):
        self.npm("web")
        for run in ("", "npm run build", "build && rm -rf x", "build;x", "$(x)", "a/b", "--prefix", "-s",
                    "build\n", 1, ["build"]):
            self.refused("land_build run", land_build=[{"path": "web", "run": run}])

    def test_missing_path_or_non_npm_project_is_refused(self):
        self.composer("php")
        self.write("half/package.json", "{}")
        self.npm("php/vendor/pkg")
        for path in ("gone", "php", "half", "php/vendor/pkg"):
            self.refused("not an npm project", land_build=[{"path": path, "run": "build"}])

    def test_project_the_prefetch_list_leaves_out_is_refused(self):
        self.npm("web")
        for listed in ([], [{"kind": "composer", "path": "web"}]):
            self.refused("not an npm project", land_build=[{"path": "web", "run": "build"}], land_prefetch=listed)

    def test_listed_project_without_its_files_is_refused(self):
        self.refused("not an npm project", land_build=[{"path": "gone", "run": "build"}],
                     land_prefetch=[{"kind": "npm", "path": "gone"}])


class GateTests(BuildFixture):
    def test_steps_run_the_named_script_offline_at_their_path_in_order(self):
        self.npm("b web")
        self.npm("a")
        commands = self.gate([{"path": "b web", "run": "assets"}, {"path": "a", "run": "build:x"}])
        self.assertEqual(commands, ["cd -- 'b web' && npm run assets --offline",
                                    "cd -- a && npm run build:x --offline"])
        # Both installs come before the first step.
        self.assertEqual([call[0] for call in self.calls[:2]], ["npm", "npm"])
        self.assertEqual(self.built, [
            {"path": "b web", "run": "assets", "status": 0, "result": "built"},
            {"path": "a", "run": "build:x", "status": 0, "result": "built"}])

    def test_failing_step_refuses_with_its_path_and_error_and_records_the_rest(self):
        self.npm("a")
        self.npm("b")
        with self.assertRaisesRegex(RuntimeError, r"(?s)^a: offline build step npm run one failed \(2\): .*boom"):
            self.gate([{"path": "a", "run": "one"}, {"path": "b", "run": "two"}], build_rc=2, output="Error: boom")
        self.assertEqual([(r["path"], r["status"], r["result"]) for r in self.built],
                         [("a", 2, "failed"), ("b", "not run", "not run")])

    def test_step_for_a_project_the_checkout_lacks_is_refused_before_any_install(self):
        self.npm("a")
        with self.assertRaisesRegex(ValueError, "^gone: .*not an npm project"):
            self.gate([{"path": "gone", "run": "build"}])
        self.assertEqual(self.calls, [])

    def test_contextstack_layout_build_requires_an_explicit_step(self):
        self.npm("clients/web", {"build": "vite build"})
        self.composer("clients/web")
        self.assertEqual(self.gate(), [])
        self.assertEqual(self.built, [])
        self.assertEqual(self.gate([WEB_STEP]), ["cd -- clients/web && npm run build --offline"])
        self.assertEqual([(r["path"], r["result"]) for r in self.built], [("clients/web", "built")])
        self.assertEqual([call[0] for call in self.calls], ["composer", "npm", "LAUNCH"])

    def test_default_builds_nothing_for_other_layouts(self):
        self.npm("web", {"build": "x"})
        self.composer("web")
        self.npm("clients/web", {"build": "x"})
        self.assertEqual(self.gate(), [])
        self.composer("clients/web")
        self.npm("clients/web", {"test": "x"})
        self.assertEqual(self.gate(), [])
        self.assertEqual(self.built, [])

    def test_empty_list_disables_building(self):
        self.npm("clients/web", {"build": "x"})
        self.composer("clients/web")
        self.assertEqual(self.gate([]), [])
        self.assertEqual(self.built, [])

    def test_step_is_skipped_with_its_composer_install_when_tools_are_missing(self):
        self.npm("clients/web", {"build": "x"})
        self.composer("clients/web")
        self.assertEqual(self.gate([WEB_STEP], missing=("php",)), [])
        self.assertEqual([(r["path"], r["result"], r["reason"]) for r in self.built],
                         [("clients/web", "skipped", "missing tools: php")])
        self.assertEqual([(r["command"], r["result"]) for r in self.record],
                         [("composer install", "skipped"), ("npm ci", "skipped")])


if __name__ == "__main__":
    unittest.main()
