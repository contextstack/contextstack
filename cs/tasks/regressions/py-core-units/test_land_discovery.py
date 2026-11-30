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
import _land_prefetch
import _lanes

FILES = {"npm": ("package.json", "package-lock.json"), "composer": ("composer.json", "composer.lock"),
         "uv": ("pyproject.toml", "uv.lock"), "cargo": ("Cargo.toml", "Cargo.lock")}


@unittest.skipUnless(sys.version_info >= (3, 11), "land dependency lockfiles require the runtime Python")
class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True, capture_output=True)
        self.env = {"PATH": os.environ.get("PATH", os.defpath), "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1"}

    def write(self, relative, contents=""):
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
        return path

    def project(self, kind, path):
        for name in FILES[kind]:
            self.write("%s/%s" % (path, name))

    def found(self, override=None):
        return [(p["kind"], p["path"]) for p in _land_prefetch.projects(self.repo, override, self.env)]


class DiscoveryTests(Fixture):
    def test_finds_nested_projects_of_all_four_kinds_sorted(self):
        for kind, path in (("uv", "svc/py"), ("npm", "web"), ("composer", "web"), ("cargo", "."),
                           ("npm", "a/b/c"), ("npm", ".")):
            self.project(kind, path)
        self.assertEqual(self.found(), [("cargo", "."), ("npm", "."), ("npm", "a/b/c"), ("uv", "svc/py"),
                                        ("composer", "web"), ("npm", "web")])

    def test_manifest_or_lockfile_alone_is_not_a_project(self):
        self.write("a/package.json")
        self.write("b/package-lock.json")
        self.write("c/composer.json")
        self.write("d/pyproject.toml")
        self.write("e/Cargo.toml")
        self.assertEqual(self.found(), [])

    def test_root_cargo_manifest_without_a_lock_is_kept_to_be_refused(self):
        self.write("Cargo.toml")
        self.assertEqual(self.found(), [("cargo", ".")])

    def test_cargo_reports_the_workspace_root_not_its_members(self):
        self.project("cargo", ".")
        self.write("Cargo.toml", '[workspace]\nmembers = ["crates/*", "tool"]\nexclude = ["crates/own"]\n')
        for path in ("crates/member", "crates/own", "tool", "fuzz", "crates/nested"):
            self.project("cargo", path)
        self.write("crates/nested/Cargo.toml", "[workspace]\n")
        self.assertEqual(self.found(), [("cargo", "."), ("cargo", "crates/nested"), ("cargo", "crates/own"),
                                        ("cargo", "fuzz")])

    def test_skips_vendored_ignored_and_nested_repository_folders(self):
        for folder in ("node_modules", "vendor", "target", ".venv", ".git", "x/node_modules", "built", "x/cache"):
            self.project("npm", folder + "/dep")
        self.project("npm", "other/dep")
        self.write("other/.git", "gitdir: elsewhere\n")
        self.project("npm", "locked")
        self.write(".gitignore", "built/\ncache\nlocked/package-lock.json\nvendor/\n")
        for kind in ("cargo", "uv"):
            self.write(FILES[kind][1])
        self.project("npm", "kept")
        self.assertEqual(self.found(), [("npm", "kept")])

    def test_unignored_vendor_without_a_sibling_composer_lock_is_discovered(self):
        self.project("npm", "tools/vendor/web")
        self.project("composer", "apps/web")
        self.project("npm", "apps/web/vendor/dependency")
        self.assertEqual(self.found(), [("composer", "apps/web"), ("npm", "tools/vendor/web")])

    def test_never_follows_a_symlinked_directory(self):
        outside = self.root / "outside"
        outside.mkdir()
        for name in FILES["npm"]:
            (outside / name).write_text("")
        (self.repo / "linked").symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.found(), [])

    def test_refuses_a_symlinked_lockfile_or_manifest(self):
        for kind, names in FILES.items():
            for name in names:
                with self.subTest(kind=kind, name=name):
                    self.project(kind, "p")
                    link = self.repo / "p" / name
                    link.unlink()
                    link.symlink_to(self.root / "elsewhere")
                    with self.assertRaisesRegex(RuntimeError, "^p: %s is a symlink.*land_check: host" % name):
                        self.found()
                    for path in (self.repo / "p").iterdir():
                        path.unlink()

    def test_refuses_more_than_the_project_cap(self):
        for number in range(_land_prefetch.PROJECT_CAP):
            self.project("npm", "p%02d" % number)
        self.assertEqual(len(self.found()), 20)
        self.project("npm", "extra")
        with self.assertRaisesRegex(RuntimeError, "21 dependency projects.*at most 20.*land_prefetch"):
            self.found()

    def test_outside_a_git_checkout_discovery_fails_closed(self):
        plain = self.root / "plain"
        (plain / "a").mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "check-ignore"):
            _land_prefetch.projects(plain, None, {**self.env, "GIT_CEILING_DIRECTORIES": str(self.root)})

    def test_contextstack_layout_yields_the_previously_hard_coded_projects(self):
        for kind, path in (("npm", "clients/web"), ("composer", "clients/web"), ("npm", "cs/tools/defuddle"),
                           ("uv", "cs"), ("cargo", ".")):
            self.project(kind, path)
        self.write("Cargo.toml", '[workspace]\nmembers = ["director", "sandbox/landlock"]\n')
        for member in ("director", "sandbox/landlock"):
            self.write(member + "/Cargo.toml")
        self.write("clients/chrome-extension/package.json")
        self.write(".gitignore", "/target/\n")
        self.assertEqual(self.found(), [("cargo", "."), ("composer", "clients/web"), ("npm", "clients/web"),
                                        ("uv", "cs"), ("npm", "cs/tools/defuddle")])


class OverrideTests(Fixture):
    def test_override_replaces_discovery(self):
        self.project("npm", "found")
        self.assertEqual(self.found([{"kind": "uv", "path": "b/"}, {"kind": "npm", "path": "."}]),
                         [("npm", "."), ("uv", "b")])
        self.assertEqual(self.found([]), [])

    def test_invalid_overrides_are_refused_by_the_repo_config(self):
        invalid = ({}, "npm", [1], [{"kind": "npm"}], [{"kind": "pip", "path": "a"}],
                   [{"kind": "npm", "path": "a", "extra": 1}], [{"kind": "npm", "path": 1}],
                   *([{"kind": "npm", "path": path}] for path in ("/tmp/x", "..", "a/../b", "../a", "", "~/a",
                                                                  "a\0b")),
                   [{"kind": "npm", "path": "a"}, {"kind": "npm", "path": "./a"}])
        for value in invalid:
            with self.subTest(value=value), self.assertRaisesRegex(_lanes.LaneError, "repo 'demo': land_prefetch"):
                _lanes.repo_config("demo", repos={"demo": {"path": str(self.repo), "land_prefetch": value}})

    def test_repo_config_defaults_to_discovery_and_keeps_an_empty_list(self):
        config = lambda **extra: _lanes.repo_config("demo", repos={"demo": {"path": str(self.repo), **extra}})
        self.assertIsNone(config()["land_prefetch"])
        self.assertEqual(config(land_prefetch=[])["land_prefetch"], [])
        self.assertEqual(config(land_prefetch=[{"kind": "npm", "path": "./a/"}])["land_prefetch"],
                         [{"kind": "npm", "path": "a"}])


class PrefetchTests(Fixture):
    def prefetch(self, override=None, run=None, build=None):
        scratch, home, target = (self.root / name for name in ("scratch", "home", "target"))
        for path in (scratch, home, target):
            path.mkdir()
        self.calls, record = [], []

        def fake(argv, cwd, env):
            self.calls.append((argv[0], cwd))
            if argv[0] == "npm":
                (cwd / "node_modules").mkdir()
            if argv[0] == "composer":
                (cwd / "vendor").mkdir()
            if argv[0] == "uv":
                Path(env["UV_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
                (Path(env["UV_CACHE_DIR"]) / cwd.name).touch()
            return 0, ""

        with patch.object(_land_check._toolchains, "discover_path_dirs", return_value=()), \
                patch.object(_land_check._toolchains, "discover", return_value=()), \
                patch.object(_land_check._toolchains, "land_entries", return_value=[]), \
                patch.object(_land_check._toolchains, "land_uv_cache", return_value=self.host_cache), \
                patch.object(_land_check._toolchains, "node_toolchain",
                             return_value={"node": None, "npm": None, "prefixes": [], "roots": [], "links": []}), \
                patch.object(_land_check.shutil, "which", return_value="/trusted/tool"), \
                patch.object(_land_check, "composer_auth", return_value={}):
            result = _land_check.prepare_dependencies(self.root / "main", self.repo, target, scratch, home,
                                                      dict(self.env), run or fake, record, override, build)
        return result, record

    host_cache = None

    def npm(self, path, spec=None):
        manifest = {"dependencies": {"x": spec}} if spec else {}
        self.write(path + "/package.json", json.dumps(manifest))
        self.write(path + "/package-lock.json", json.dumps({"lockfileVersion": 3, "packages": {}}))

    def composer(self, path, url="https://api.github.com/repos/a/b/zipball/" + "a" * 40, **manifest):
        self.write(path + "/composer.json", json.dumps(manifest))
        self.write(path + "/composer.lock", json.dumps({"packages": [
            {"name": "a/b", "dist": {"type": "zip", "url": url}}]}))

    def uv(self, path):
        self.write(path + "/pyproject.toml", '[project]\nname = "x"\n')
        self.write(path + "/uv.lock", "")

    def test_same_named_projects_each_get_results_and_a_record(self):
        for path in ("a/web", "b/web"):
            self.npm(path)
            self.composer(path)
            self.uv(path)
        self.host_cache = self.root / "host-cache"
        (roots, build, _, vendors), record = self.prefetch()
        self.assertEqual(build, ([], {}))
        self.assertEqual(vendors, [self.repo / "a/web/vendor", self.repo / "b/web/vendor"])
        for path in ("a/web", "b/web"):
            self.assertTrue((self.repo / path / "node_modules").is_dir())
        # One private copy of the shared uv cache, taken after every sync, never nested.
        cache = self.root / "scratch/uv-cache"
        self.assertEqual(len(list(cache.iterdir())), 2)
        self.assertTrue(all(path.is_file() for path in cache.iterdir()))
        self.assertEqual([(r["kind"], r["path"], r["result"]) for r in record],
                         [(kind, path, "fetched") for kind in ("uv", "npm", "composer")
                          for path in ("a/web", "b/web")])

    def test_empty_override_fetches_nothing(self):
        self.npm("a")
        (_, build, _, vendors), record = self.prefetch([])
        self.assertEqual((self.calls, record, vendors, build), ([], [], [], ([], {})))

    def test_override_project_without_its_lockfile_is_refused(self):
        for kind, (_, lock) in FILES.items():
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(RuntimeError, "^gone: %s" % lock):
                    self.prefetch([{"kind": kind, "path": "gone"}])
                for name in ("scratch", "home", "target"):
                    (self.root / name).rename(self.root / (name + kind))

    def test_override_through_a_symlinked_directory_is_refused(self):
        self.npm("real")
        (self.repo / "link").symlink_to("real", target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "^link: .*symlink"):
            self.prefetch([{"kind": "npm", "path": "link"}])

    def test_refusal_names_path_and_reason_and_records_every_project(self):
        self.npm("a")
        self.npm("b", "git+https://example.com/x.git")
        self.npm("c")
        with self.assertRaises(RuntimeError) as raised:
            self.prefetch()
        self.assertEqual(str(raised.exception), 'b: package.json dependency "x" is a git URL; the sandboxed land '
                         "check pre-fetches registry packages only (use land_check: host for this repo)")

    def test_record_lists_refused_and_unreached_projects(self):
        self.npm("a")
        self.npm("b", "file:../a")
        self.npm("c")
        record = []
        projects = _land_prefetch.projects(self.repo, None, self.env)

        def run(argv, cwd, env):
            (cwd / "node_modules").mkdir()
            return 0, ""

        (self.root / "scratch").mkdir()
        with self.assertRaisesRegex(RuntimeError, 'b: package.json dependency "x" is a file path'):
            _land_check.fetch_projects(projects, self.root / "main", self.repo, self.root / "target",
                                       self.root / "scratch", dict(self.env), run, record, npm="npm",
                                       npm_env=dict(self.env), discovered=True)
        self.assertEqual([(r["path"], r["result"]) for r in record],
                         [("a", "fetched"), ("b", "refused"), ("c", "not run")])

    def test_each_kind_of_refusal_names_the_path_and_reason(self):
        self.npm("n")
        self.write("n/package-lock.json", json.dumps({"lockfileVersion": 3, "packages": {
            "node_modules/x": {"resolved": "https://example.com/x.tgz", "integrity": "sha512-x"}}}))
        self.composer("p", "https://example.com/x.zip")
        self.uv("u")
        self.write("u/uv.lock", '[[package]]\nname = "x"\nsource = { git = "https://example.com/x" }\n')
        self.write("c/Cargo.toml", "")
        self.write("c/Cargo.lock", '[[package]]\nname = "x"\nsource = "git+https://example.com/x"\n')
        for kind, path, reason in (
                ("npm", "n", 'package-lock.json package "node_modules/x" is not a pinned registry'),
                ("composer", "p", 'composer.lock package "a/b" is not a trusted ZIP distribution'),
                ("uv", "u", 'uv.lock package "x" is not from PyPI'),
                ("cargo", "c", 'Cargo.lock package "x" is not from crates.io')):
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(RuntimeError, "^%s: %s.*land_check: host" % (path, reason)):
                    self.prefetch([{"kind": kind, "path": path}])
                self.assertEqual(self.calls, [])
                for name in ("scratch", "home", "target"):
                    (self.root / name).rename(self.root / (name + kind))

    def test_discovered_private_composer_registry_is_skipped_not_fetched(self):
        private = {"repositories": [{"type": "composer", "url": "https://plugins.example.com"}]}
        self.composer("clients/mobile", "https://plugins.example.com/a.zip", **private)
        (_, _, _, vendors), record = self.prefetch()
        self.assertEqual((self.calls, vendors), ([], []))
        self.assertEqual([(r["path"], r["result"]) for r in record], [("clients/mobile", "skipped")])
        self.assertIn("private Composer repository", record[0]["reason"])

    def test_private_composer_registry_is_refused_when_listed_or_built(self):
        private = {"repositories": [{"type": "composer", "url": "https://plugins.example.com"}]}
        self.npm("clients/web")
        for path, override, build in (
                ("clients/web", None, [{"path": "clients/web", "run": "build"}]),
                ("other", [{"kind": "composer", "path": "other"}], None)):
            with self.subTest(path=path):
                self.composer(path, "https://plugins.example.com/a.zip", **private)
                with self.assertRaisesRegex(RuntimeError, "not a trusted ZIP distribution"):
                    self.prefetch(override, build=build)
                for name in ("scratch", "home", "target"):
                    (self.root / name).rename(self.root / (name + path.replace("/", "-")))


if __name__ == "__main__":
    unittest.main()
