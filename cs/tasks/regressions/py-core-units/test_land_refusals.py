"""Each sandboxed-land refusal prints its documented message, naming the path.

Covers what test_land_discovery, test_land_build and test_land_prefetch do not: whole messages, and the
refusals none of them reaches.
"""
import json
import shutil
import unittest
from unittest.mock import patch

import test_land_discovery as discovery
from test_land_discovery import _land_check, _land_prefetch, _lanes

HOST = " (use land_check: host for this repo)"
REGISTRY = "; the sandboxed land check pre-fetches registry packages only" + HOST


class RefusalFixture(discovery.Fixture):
    def npm(self, path, manifest=None, packages=None):
        self.write(path + "/package.json", json.dumps(manifest or {}))
        self.write(path + "/package-lock.json", json.dumps({"lockfileVersion": 3, "packages": packages or {}}))

    def uv(self, path, manifest='[project]\nname = "x"\n', lock=""):
        self.write(path + "/pyproject.toml", manifest)
        self.write(path + "/uv.lock", lock)

    def refused(self, kind, path, message):
        """Pre-fetch one listed project: nothing may run, and the refusal is exactly `message`."""
        scratch = self.root / "scratch"
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir()
        record = []

        def run(argv, cwd, env):
            self.fail("a refused project ran %r" % argv)

        with patch.object(_land_check.shutil, "which", return_value="/trusted/tool"), \
                self.assertRaises(RuntimeError) as raised:
            _land_check.fetch_projects([{"kind": kind, "path": path}], self.root / "main", self.repo,
                                       self.root / "target", scratch, dict(self.env), run, record, npm="npm",
                                       npm_env=dict(self.env), discovered=False)
        self.assertEqual(str(raised.exception), message)
        self.assertEqual([(r["path"], r["result"], r["reason"]) for r in record], [(path, "refused", message)])


class NpmRefusalTests(RefusalFixture):
    def test_link_workspace_url_and_other_specs_say_what_they_are(self):
        for spec, problem in (("link:../x", "is a link"), ("workspace:*", "is a workspace link"),
                              ("https://example.com/x.tgz", "is a URL"), ("owner/repo", "is a git URL"),
                              ("../x", "is a file path"), ("latest", "is not a registry version range")):
            with self.subTest(spec=spec):
                self.npm("apps/web", {"devDependencies": {"x": spec}})
                self.refused("npm", "apps/web", 'apps/web: package.json dependency "x" %s%s' % (problem, REGISTRY))

    def test_a_lockfile_entry_with_a_url_spec_names_the_entry(self):
        self.npm("w", packages={"node_modules/a": {"dependencies": {"b": "https://example.com/b.tgz"}}})
        self.refused("npm", "w", 'w: package-lock.json node_modules/a dependencies "b" is a URL' + REGISTRY)

    def test_linked_and_unpinned_lockfile_packages_are_refused(self):
        pinned = {"resolved": "https://registry.npmjs.org/x/-/x-1.tgz", "integrity": "sha512-x"}
        for entry in ({**pinned, "link": True}, {"resolved": pinned["resolved"]}):
            with self.subTest(entry=entry):
                self.npm("w", packages={"node_modules/x": entry})
                self.refused("npm", "w", 'w: package-lock.json package "node_modules/x" is not a pinned registry '
                                         "tarball or a bundled package" + REGISTRY)

    def test_old_lockfile_version_and_invalid_json(self):
        self.npm("w")
        self.write("w/package-lock.json", '{"lockfileVersion": 2, "packages": {}}')
        self.refused("npm", "w", "w: expected npm lockfile version 3 and a package manifest" + REGISTRY)
        self.write("w/package-lock.json", "{")
        self.refused("npm", "w", "w: package-lock.json is not valid JSON" + HOST)

    def test_checked_in_node_modules(self):
        self.npm("w")
        self.write("w/node_modules/x")
        self.refused("npm", "w", "w: node_modules must come from the dependency install" + HOST)


class OtherKindRefusalTests(RefusalFixture):
    def test_uv_direct_url_dependency_in_every_group(self):
        url = '"six @ https://example.com/six.whl"'
        for manifest in ("[project]\ndependencies = [%s]\n" % url,
                         "[project.optional-dependencies]\nextra = [%s]\n" % url,
                         "[dependency-groups]\ndev = [%s]\n" % url):
            with self.subTest(manifest=manifest):
                self.uv("svc", manifest)
                self.refused("uv", "svc", 'svc: pyproject.toml dependency "six" is a direct URL' + REGISTRY)

    def test_uv_overrides_and_untrusted_lock_entries(self):
        self.uv("u", '[tool.uv.sources]\nx = { path = "../x" }\n')
        self.refused("uv", "u", "u: pyproject.toml has project uv overrides (tool.uv)" + REGISTRY)
        registry = 'source = { registry = "https://pypi.org/simple" }\n'
        for entry, reason in (
                ("", "uv.lock package is missing 'source'"),
                ('source = { directory = "../x" }\n', 'uv.lock package "x" is not from PyPI'),
                ('source = { url = "https://example.com/x.whl" }\n', 'uv.lock package "x" is not from PyPI'),
                (registry + 'wheels = [{ url = "https://example.com/x.whl" }]\n',
                 "uv.lock wheel is missing a valid 'url' on files.pythonhosted.org")):
            with self.subTest(entry=entry):
                self.uv("u", lock='[[package]]\nname = "x"\n' + entry)
                self.refused("uv", "u", "u: " + reason + REGISTRY)

    def test_composer_lock_shape_path_package_and_checked_in_vendor(self):
        self.write("php/composer.json", "{}")
        self.write("php/composer.lock", "{}")
        self.refused("composer", "php", "php: composer.lock requires a 'packages' list" + REGISTRY)
        self.write("php/composer.lock", json.dumps({"packages": [
            {"name": "a/local", "dist": {"type": "path", "url": "../local"}}]}))
        self.refused("composer", "php",
                     'php: composer.lock package "a/local" is not a trusted ZIP distribution' + REGISTRY)

    def test_composer_empty_shasum_requires_an_immutable_archive(self):
        self.write("php/composer.json", "{}")
        for ref in ("main", "abc123"):
            with self.subTest(ref=ref):
                self.write("php/composer.lock", json.dumps({"packages": [{"name": "a/b", "dist": {
                    "type": "zip", "url": "https://api.github.com/repos/a/b/zipball/" + ref, "shasum": ""
                }}]}))
                self.refused("composer", "php", 'php: composer.lock package "a/b" requires a dist.shasum or an '
                             "immutable GitHub/GitLab ZIP URL with a full 40-hex commit" + REGISTRY)

    def test_uv_requires_hashes_on_wheels_and_sdists(self):
        for kind in ("wheel", "sdist"):
            with self.subTest(kind=kind):
                artifact = '{ url = "https://files.pythonhosted.org/x" }'
                entry = "wheels = [" + artifact + "]" if kind == "wheel" else "sdist = " + artifact
                self.uv("u", lock='[[package]]\nname = "x"\nsource = { registry = "https://pypi.org/simple" }\n' + entry)
                self.refused("uv", "u", 'u: uv.lock package "x" %s is missing a valid SHA-256 hash' % kind + REGISTRY)

    def test_cargo_external_path_dependency(self):
        self.write("c/Cargo.toml", '[package]\nname = "app"\n[dependencies]\nx = { path = "../../x" }\n')
        self.write("c/Cargo.lock", '[[package]]\nname = "x"\nversion = "1.0.0"\n')
        self.refused("cargo", "c", 'c: Cargo.toml dependency "x" uses a path outside the project' + REGISTRY)

    def test_cargo_external_workspace_manifest_is_never_read(self):
        outside = self.root / "outside.toml"
        outside.write_text("outside content that must stay private")
        self.write("c/Cargo.toml", '[workspace]\nmembers = ["member"]\n')
        self.write("c/Cargo.lock")
        self.write("c/member/placeholder").with_name("Cargo.toml").symlink_to(outside)
        self.refused("cargo", "c", "c: Cargo workspace requires a regular Cargo.toml" + REGISTRY)

    def test_explicit_cargo_member_still_checked_when_also_excluded(self):
        self.write("c/Cargo.toml", '[workspace]\nmembers = ["member"]\nexclude = ["member"]\n')
        self.write("c/Cargo.lock")
        self.write("c/member/Cargo.toml", '[package]\nname = "member"\n[build-dependencies]\nx = { path = "../../x" }\n')
        self.refused("cargo", "c", 'c: Cargo.toml dependency "x" uses a path outside the project' + REGISTRY)

    def test_cargo_tracked_target(self):
        self.write("c/Cargo.toml")
        self.write("c/Cargo.lock")
        self.write("c/target/x")
        self.refused("cargo", "c", "c: tracked target path conflicts with the private Cargo target directory" + HOST)


class DependencyFileTests(RefusalFixture):
    def test_missing_or_symlinked_lockfile_of_a_listed_project(self):
        for kind, (manifest, lock) in discovery.FILES.items():
            message = "%s/p: %s must exist and be a regular file%s" % (kind, lock, HOST)
            with self.subTest(kind=kind, case="missing"):
                self.write("%s/p/%s" % (kind, manifest), "{}")
                self.refused(kind, kind + "/p", message)
            with self.subTest(kind=kind, case="symlink"):
                (self.repo / kind / "p" / lock).symlink_to(manifest)
                self.refused(kind, kind + "/p", message)

    def test_discovered_root_cargo_project_without_a_lockfile(self):
        self.write("Cargo.toml", "")
        self.assertEqual(_land_prefetch.projects(self.repo, None, self.env), [{"kind": "cargo", "path": "."}])
        self.refused("cargo", ".", ".: Cargo.lock must exist and be a regular file" + HOST)

    def test_listed_project_through_a_symlink(self):
        self.npm("real")
        (self.repo / "link").symlink_to("real", target_is_directory=True)
        self.refused("npm", "link", "link: dependency project path must not traverse a symlink" + HOST)


class ConfigMessageTests(RefusalFixture):
    def check(self, key, value, message):
        with self.subTest(key=key, value=value), self.assertRaises(_lanes.LaneError) as raised:
            _lanes.repo_config("demo", repos={"demo": {"path": str(self.repo), key: value}})
        self.assertEqual(str(raised.exception), "repo 'demo': " + message)

    def test_bad_land_prefetch_entries(self):
        shape = "land_prefetch entries must be {kind, path} with kind one of npm, composer, uv, cargo"
        self.check("land_prefetch", "npm", "land_prefetch must be a list of {kind, path}")
        self.check("land_prefetch", [{"kind": "pip", "path": "a"}], shape)
        self.check("land_prefetch", [{"path": "a"}], shape)
        self.check("land_prefetch", [{"kind": "npm", "path": "../a"}],
                   "land_prefetch path must be relative and inside the repo: '../a'")
        self.check("land_prefetch", [{"kind": "npm", "path": "a"}] * 2, "land_prefetch lists npm a twice")

    def test_bad_land_build_entries(self):
        self.npm("web")
        step = {"path": "web", "run": "build"}
        self.check("land_build", "build", "land_build must be a list of {path, run}")
        self.check("land_build", [{"path": "web"}], "land_build entries must be {path, run}")
        self.check("land_build", [{**step, "path": "/web"}],
                   "land_build path must be relative and inside the repo: '/web'")
        self.check("land_build", [{**step, "run": "a b"}],
                   "land_build run must be a bare npm script name ([A-Za-z0-9:_-]+): 'a b'")
        self.check("land_build", [step, step], "land_build lists web build twice")
        self.check("land_build", [{**step, "path": "gone"}],
                   "gone: land_build path is not an npm project the pre-fetch covers (discovered, or listed in "
                   "land_prefetch)")


if __name__ == "__main__":
    unittest.main()
