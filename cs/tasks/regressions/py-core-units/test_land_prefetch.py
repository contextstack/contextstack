import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "ops/bin"))
import _land_check


@unittest.skipUnless(sys.version_info >= (3, 11), "land dependency lockfiles require the runtime Python")
class LandPrefetchTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory).resolve()
        self.main = self.root / "main"
        self.lane = self.root / "lane"
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.home = self.root / "home"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))
        self.enterContext(patch.object(_land_check.shutil, "which", return_value="/trusted/tool"))
        self.flux = {"http-basic": {"composer.fluxui.dev": {"username": "flux-user", "password": "flux-secret"}}}

    web = {"kind": "composer", "path": "clients/web"}

    def write_auth(self, path, contents, mode=0o600):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(contents))
        path.chmod(mode)
        return path

    def fetch_flux(self, run, record):
        project = self.lane / "clients/web"
        project.mkdir(parents=True, exist_ok=True)
        (project / "composer.json").write_text("{}")
        (project / "composer.lock").write_text(json.dumps({"packages": [{"dist": {
            "type": "zip", "url": "https://composer.fluxui.dev/download/abc123/flux-pro-1.2.zip", "shasum": "a" * 40
        }}]}))
        return _land_check.composer_dependencies(self.main, self.lane, self.scratch,
                                                 {"PATH": os.defpath}, run, record, "clients/web")

    def test_prefetch_uses_only_flux_credentials_from_main_when_home_has_none(self):
        other = {"other.example": {"username": "other-user", "password": "other-secret"}}
        self.write_auth(self.home / ".composer/auth.json", {"http-basic": other})
        self.write_auth(self.main / "clients/web/auth.json",
                        {"http-basic": {**self.flux["http-basic"], **other}})
        self.write_auth(self.lane / "clients/web/auth.json", {"bearer": {"composer.fluxui.dev": "lane-secret"}})

        def run(argv, cwd, env):
            self.assertEqual(json.loads(env["COMPOSER_AUTH"]), self.flux)
            self.assertNotIn("flux-secret", str(argv))
            self.assertFalse((cwd / "auth.json").exists())
            (cwd / "vendor").mkdir()
            return 0, ""

        record = []
        self.assertIsNone(self.fetch_flux(run, record))
        self.assertEqual(record, [{"command": "composer install", "status": 0, **self.web, "result": "fetched"}])

    def test_missing_credentials_do_not_use_lane_auth(self):
        self.write_auth(self.lane / "clients/web/auth.json", self.flux)
        with self.assertRaisesRegex(RuntimeError, "no credentials for composer.fluxui.dev: put them in"
                                    " ~/.composer/auth.json or .*main/clients/web/auth.json"):
            self.fetch_flux(lambda *_: self.fail("Composer ran without Flux credentials"), [])

    def test_public_prefetch_uses_empty_composer_home_without_reading_auth(self):
        self.write_auth(self.home / ".composer/auth.json", {"unrelated": {}}, mode=0)
        project = self.lane / "public"
        project.mkdir(parents=True)
        (project / "composer.json").write_text("{}")
        (project / "composer.lock").write_text(json.dumps({"packages": [{"name": "a/b", "dist": {
            "type": "zip", "url": "https://api.github.com/repos/a/b/zipball/" + "a" * 40,
            "reference": "main", "shasum": ""
        }, "transport-options": {"http": {}}}], "repositories": [], "mirrors": []}))

        def run(argv, cwd, env):
            home = Path(env["COMPOSER_HOME"])
            self.assertTrue(home.is_relative_to(self.scratch))
            self.assertEqual(list(home.iterdir()), [])
            self.assertEqual(json.loads(env["COMPOSER_AUTH"]), {})
            lock = json.loads((cwd / "composer.lock").read_text())
            self.assertEqual(set(lock), {"packages"})
            self.assertNotIn("transport-options", lock["packages"][0])
            self.assertEqual(lock["packages"][0]["dist"]["reference"], "a" * 40)
            (cwd / "vendor").mkdir()
            return 0, ""

        with patch.object(_land_check, "composer_auth", side_effect=AssertionError("read host auth")):
            _land_check.composer_dependencies(self.main, self.lane, self.scratch,
                                              {"PATH": os.defpath}, run, [], "public")

    def test_composer_refuses_dist_mirrors_before_running_composer(self):
        self.lane.mkdir()
        (self.lane / "composer.json").write_text("{}")
        (self.lane / "composer.lock").write_text(json.dumps({"packages": [{"name": "a/b", "dist": {
            "type": "zip", "url": "https://api.github.com/repos/a/b/zipball/" + "a" * 40,
            "mirrors": [{"url": "https://archive.example/a.zip", "preferred": True}],
        }}]}))
        with self.assertRaisesRegex(RuntimeError, r'package "a/b" contains dist\.mirrors'):
            _land_check.composer_dependencies(self.main, self.lane, self.scratch, {"PATH": os.defpath},
                                              lambda *_: self.fail("Composer ran"), [], ".")

    def test_malformed_cargo_dependency_tables_are_refused(self):
        self.lane.mkdir()
        manifest = self.lane / "Cargo.toml"
        for contents, key in (("dependencies = false", "dependencies"), ("[target]\nfixture = []", "fixture")):
            with self.subTest(contents=contents):
                manifest.write_text(contents)
                with self.assertRaisesRegex(RuntimeError, f'Cargo.toml "{key}" must be a table'):
                    _land_check._land_prefetch.validate_cargo(self.lane, ".")

    def test_standalone_cargo_fetch_does_not_search_for_parent_workspaces(self):
        self.lane.mkdir()
        manifest = self.lane / "Cargo.toml"
        original = b'[package]\nname = "standalone"\nversion = "1.0.0"'
        manifest.write_bytes(original)
        (self.lane / "Cargo.lock").write_text('[[package]]\nname = "standalone"\nversion = "1.0.0"\n')

        def run(argv, cwd, env):
            self.assertEqual(Path(argv[-1]).read_bytes(), original + b"\n[workspace]\n")
            return 1, "fetch failed"

        with patch.object(_land_check._toolchains, "land_entries", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "fetch failed"):
                _land_check.cargo_dependencies(self.lane, self.root / "target", self.scratch, {}, run, [], ".")
        self.assertEqual(manifest.read_bytes(), original)

    def test_refuses_readable_or_symlinked_auth_file(self):
        path = self.write_auth(self.main / "clients/web/auth.json", self.flux)
        for mode in (0o644, 0o620, 0o601):
            path.chmod(mode)
            with self.assertRaisesRegex(RuntimeError, "unsafe Composer credentials file"):
                _land_check.composer_auth(self.main, "clients/web")
        path.rename(path.with_name("target.json")).chmod(0o600)
        path.symlink_to("target.json")
        with self.assertRaisesRegex(RuntimeError, "unsafe Composer credentials file"):
            _land_check.composer_auth(self.main, "clients/web")

    def test_composer_failure_surfaces_sanitized_last_error(self):
        self.write_auth(self.main / "clients/web/auth.json", self.flux)
        record = []
        with self.assertRaises(RuntimeError) as raised:
            self.fetch_flux(lambda *_: (100, "Earlier output\n"
                "Failed to download https://composer.fluxui.dev/download/abc123/flux-pro-1.2.zip (HTTP 403)\n"
                "\ninstall [--prefer-dist] [--no-dev]\n"), record)
        self.assertEqual(str(raised.exception), "clients/web: composer install pre-fetch failed (100): "
                         "Failed to download https://composer.fluxui.dev/download/[redacted]/flux-pro-1.2.zip (HTTP 403)")
        self.assertEqual(record, [{"command": "composer install", "status": 100, **self.web, "result": "failed"}])
        self.assertEqual(_land_check.composer_error("Rejected password flux-secret", self.flux),
                         "[redacted Composer error]")

    def stage_npm(self, extra):
        """Stage a manifest carrying `extra`; return the manifest npm was given."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        project, scratch = root / "wt/clients/web", root / "scratch"
        project.mkdir(parents=True)
        scratch.mkdir()
        (project / "package.json").write_text(json.dumps({"dependencies": {"added": "1"}, **extra}))
        (project / "package-lock.json").write_text(json.dumps({"lockfileVersion": 3, "packages": {}}))
        staged = []

        def run(argv, cwd, env):
            staged.append(json.loads((cwd / "package.json").read_text()))
            (cwd / "node_modules").mkdir()
            return 0, ""

        _land_check.npm_dependencies(root / "wt", run, scratch, {}, [], "clients/web")
        return staged[0]

    def test_registry_overrides_are_staged_without_executable_settings(self):
        overrides = {"vite": "npm:@voidzero-dev/vite-plus-core@8.3.8000",
                     "parent@^2": {".": "2.1.0", "child": {"leaf": "~1.2.3"}}}
        resolutions = {"**/leaf": "^1.0.0"}
        staged = self.stage_npm({"overrides": overrides, "resolutions": resolutions,
                                 "scripts": {"postinstall": "exit 99"}, "workspaces": ["../*"],
                                 "config": {"x": "y"}})
        self.assertEqual(staged, {"dependencies": {"added": "1"}, "overrides": overrides,
                                  "resolutions": resolutions})

    def test_refuses_overrides_that_are_not_registry_specs(self):
        specs = ("git+https://example.com/vite.git", "git@example.com:org/vite.git", "org/vite",
                 "https://example.com/vite.tgz", "file:../vite", "link:../vite", "workspace:*",
                 "../vite", "/tmp/vite", "~/vite", ".", "..", "1.tgz", "x.tar.gz",
                 "npm:vite@file:../vite", "$vite", "latest", "", 1, None, ["1"])
        for key in ("overrides", "resolutions"):
            for spec in specs:
                with self.subTest(key=key, spec=spec), self.assertRaisesRegex(RuntimeError, "^clients/web: .*registry"):
                    self.stage_npm({key: {"vite": spec}})
            for value in ("1", ["1"], None):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(RuntimeError, "^clients/web: .*registry"):
                    self.stage_npm({key: value})

    def test_nested_overrides_are_validated(self):
        with self.assertRaisesRegex(RuntimeError, "^clients/web: .*registry"):
            self.stage_npm({"overrides": {"a": {".": "1", "b": {"c": "file:../c"}}}})
        with self.assertRaisesRegex(RuntimeError, "^clients/web: .*registry"):
            self.stage_npm({"resolutions": {"a": {"b": "1"}}})

    def test_refuses_dependency_specs_npm_reads_as_paths(self):
        for spec in (".", "..", "1.tgz", "x.tar"):
            with self.subTest(spec=spec), self.assertRaisesRegex(RuntimeError, "^clients/web: .*registry"):
                self.stage_npm({"dependencies": {"added": spec}})

    def test_new_locked_dependencies_are_prepared_before_running_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            checkout, scratch, target, home = (root / name for name in ("wt", "scratch", "target", "home"))
            for path in (checkout, scratch, target, home):
                path.mkdir()
            subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
            registry = root / "registry"
            registry.mkdir()
            (registry / "cached").touch()
            toolchains = [{"name": "cargo", "bin": str(root), "rustup": str(root),
                           "toolchain": str(root), "registry": str(registry)}]

            def write(relative, contents):
                path = checkout / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents)

            write("Cargo.toml", '[workspace]\nmembers = ["crates/*"]\n[dependencies]\nadded = "1"\n')
            write("crates/member/Cargo.toml", '[package]\nname = "member"\nversion = "1.0.0"\n')
            write("Cargo.lock", '[[package]]\nname = "added"\nsource = '
                  '"registry+https://github.com/rust-lang/crates.io-index"\nchecksum = "' + "a" * 64
                  + '"\n[[package]]\nname = "member"\nversion = "1.0.0"\n')
            write("cs/pyproject.toml", '[project]\nname = "fixture"\ndependencies = ["added==1"]\n')
            write("cs/uv.lock", '[[package]]\nname = "added"\nsource = { registry = "https://pypi.org/simple" }\n')
            write("cs/.python-version", "3.13\n")
            for name in ("cs/tools/defuddle", "clients/web"):
                write(name + "/package.json", json.dumps({"dependencies": {"added": "npm:@fixture/added@1"},
                      "scripts": {"postinstall": "exit 99", "build": "exit 0"}}))
                write(name + "/package-lock.json", json.dumps({"lockfileVersion": 3, "packages": {
                      "": {"dependencies": {"added": "npm:@fixture/added@1"}},
                      "node_modules/added": {"resolved": "https://registry.npmjs.org/added/-/added-1.tgz",
                                             "integrity": "sha512-fixture"}}}))
            write("clients/web/composer.json", json.dumps({"require": {"vendor/added": "1"},
                  "scripts": {"post-install-cmd": ["exit 99"]}}))
            write("clients/web/composer.lock", json.dumps({"packages": [{"name": "vendor/added",
                  "dist": {"type": "zip", "url": "https://api.github.com/repos/vendor/added/zipball/" + "a" * 40}}]}))

            def run(argv, cwd, env):
                self.assertTrue(cwd.is_relative_to(scratch))
                if argv[0] == "cargo":
                    self.assertEqual(argv[1:3], ["fetch", "--locked"])
                    self.assertEqual(env["CARGO_NET_OFFLINE"], "false")
                    self.assertIn('name = "added"', (checkout / "Cargo.lock").read_text())
                    local_registry = Path(env["CARGO_HOME"]) / "registry"
                    self.assertTrue((local_registry / "cached").is_file())
                    (local_registry / "added").touch()
                if argv[0] == "uv":
                    self.assertIn("--no-build", argv)
                    self.assertEqual(env["UV_OFFLINE"], "0")
                    self.assertIn('name = "added"', (cwd / "uv.lock").read_text())
                    cache = Path(env["UV_CACHE_DIR"])
                    cache.mkdir()
                    (cache / "added.whl").touch()
                if argv[0] == "npm":
                    self.assertIn("--ignore-scripts", argv)
                    # npm refuses one file loaded as both user and global config ("double-loading config").
                    configs = {a.split("=", 1)[0]: a.split("=", 1)[1] for a in argv
                               if a.startswith(("--userconfig=", "--globalconfig="))}
                    self.assertEqual(set(configs), {"--userconfig", "--globalconfig"})
                    self.assertNotEqual(configs["--userconfig"], configs["--globalconfig"])
                    self.assertTrue(all(Path(p).is_file() and Path(p).read_text() == "" for p in configs.values()))
                    self.assertNotIn("scripts", json.loads((cwd / "package.json").read_text()))
                    (cwd / "node_modules/added").mkdir(parents=True)
                if argv[0] == "composer":
                    self.assertIn("--no-plugins", argv)
                    self.assertIn("--no-scripts", argv)
                    self.assertNotIn("scripts", json.loads((cwd / "composer.json").read_text()))
                    (cwd / "vendor/added").mkdir(parents=True)
                return 0, ""

            env, record = {"PATH": os.defpath, "HOME": str(home)}, []
            with patch.object(_land_check._toolchains, "land_entries", return_value=toolchains):
                _, build, _, vendors = _land_check.prepare_dependencies(
                    self.main, checkout, target, scratch, home, env, run, record,
                    build=[{"path": "clients/web", "run": "build"}])
            self.assertEqual(build, ([{"path": "clients/web", "run": "build"}], {}))
            self.assertEqual(vendors, [checkout / "clients/web/vendor"])
            self.assertEqual([(item["kind"], item["path"]) for item in record],
                             [("cargo", "."), ("uv", "cs"), ("npm", "cs/tools/defuddle"),
                              ("composer", "clients/web"), ("npm", "clients/web")])
            self.assertEqual([item["command"] for item in record],
                             ["cargo fetch", "uv sync", "npm ci", "composer install", "npm ci"])
            self.assertTrue(all(item["status"] == 0 for item in record))
            self.assertEqual(env["CARGO_NET_OFFLINE"], "true")
            self.assertEqual(env["UV_OFFLINE"], "1")
            self.assertEqual(env["npm_config_offline"], "true")
            self.assertEqual(env["COMPOSER_DISABLE_NETWORK"], "1")
            self.assertEqual((checkout / "target").resolve(), target)
            self.assertTrue((Path(env["CARGO_HOME"]) / "registry/added").is_file())
            self.assertFalse((registry / "added").exists())
            self.assertTrue((Path(env["UV_CACHE_DIR"]) / "added.whl").is_file())
            self.assertTrue((checkout / "cs/tools/defuddle/node_modules/added").is_dir())
            self.assertTrue((checkout / "clients/web/vendor/added").is_dir())


class ErrorTailTests(unittest.TestCase):
    frames = "".join("    at step%d (file:///lane/node_modules/rolldown.mjs:%d:34)\n" % (i, i) for i in range(20))

    def test_vite_failure_keeps_the_cause_and_collapses_frames(self):
        output = ("vite building for production...\nerror during build:\n[plugin laravel:fonts]\n"
                  "TypeError: fetch failed\n" + self.frames +
                  "  Caused by: Error: getaddrinfo ENOTFOUND fonts.bunny.net\n"
                  "    at GetAddrInfoReqWrap.onlookup [as oncomplete] (node:dns:122:26) {\n"
                  "  errno: -3008,\n  syscall: 'getaddrinfo',\n}\n" + self.frames)
        detail = _land_check.error_tail(output).splitlines()
        for line in ("error during build:", "[plugin laravel:fonts]", "TypeError: fetch failed",
                     "Caused by: Error: getaddrinfo ENOTFOUND fonts.bunny.net"):
            self.assertIn(line, detail)
        self.assertEqual(detail[-1], "… 20 stack frames …")
        self.assertFalse([line for line in detail if line.startswith("at ")])

    def test_npm_eresolve_keeps_its_summary(self):
        summary = ["npm error code ERESOLVE", "npm error ERESOLVE unable to resolve dependency tree"]
        output = "\n".join(summary + ["npm error peer detail %d" % i for i in range(40)]
                           + ["npm error A complete log of this run is in /scratch/debug.log"])
        detail = _land_check.error_tail(output).splitlines()
        self.assertEqual(detail[:2], summary)
        self.assertEqual(len(detail), 12)
        self.assertIn("complete log", detail[-1])

    def test_head_and_tail_are_redacted_and_bounded(self):
        url = "https://user:hunter2@registry.example/download/token123/pkg.tgz?key=hunter2 "
        detail = _land_check.error_tail(("error: GET " + url + "x" * 5000 + "\n") * 30)
        self.assertIn("[redacted URL]", detail)
        self.assertNotIn("hunter2", detail)
        self.assertNotIn("token123", detail)
        self.assertLess(len(detail), 3000)

    def test_ordinary_lines_are_not_mistaken_for_errors_or_frames(self):
        output = "Compiling thiserror v1\nat least one target is required\nb\nc\nd\ne\n"
        self.assertEqual(_land_check.error_tail(output), "b\nc\nd\ne")
        self.assertEqual(_land_check.error_tail("at least one target\n"), "at least one target")
        self.assertEqual(_land_check.error_tail(""), "")
