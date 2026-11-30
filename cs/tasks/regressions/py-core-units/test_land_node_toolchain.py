import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "ops/bin"))
import _land_check
import _toolchains


@unittest.skipUnless(sys.version_info >= (3, 11), "land dependency lockfiles require the runtime Python")
class LandNodeToolchainTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.prefix = self.home / ".hermes/node"
        self.node = self.executable(self.prefix / "bin/node")
        self.cli = self.executable(self.prefix / "lib/node_modules/npm/bin/npm-cli.js")
        (self.prefix / "bin/npm").symlink_to("../lib/node_modules/npm/bin/npm-cli.js")
        # An installer's shortcut earlier on PATH, in a directory that is not itself granted.
        self.shortcuts = self.home / ".local/bin"
        self.shortcuts.mkdir(parents=True)
        for name in ("node", "npm"):
            (self.shortcuts / name).symlink_to(self.prefix / "bin" / name)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))

    def executable(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/usr/bin/env node\n")
        path.chmod(0o755)
        return path

    def test_resolved_prefix_is_granted_without_home_or_siblings(self):
        found = _toolchains.node_toolchain(str(self.shortcuts))
        self.assertEqual(found["npm"], str(self.cli))
        self.assertEqual(found["node"], str(self.node))
        self.assertEqual(found["prefixes"], [str(self.prefix)])
        self.assertEqual(set(found["roots"]),
                         {str(self.prefix / "bin"), str(self.prefix / "lib/node_modules")})
        # Every link the shell follows from PATH to the install is readable.
        self.assertLessEqual({str(self.shortcuts / "npm"), str(self.prefix / "bin/npm"), str(self.cli),
                              str(self.shortcuts / "node"), str(self.node)}, set(found["links"]))
        for granted in map(Path, (*found["roots"], *found["links"])):
            for denied in (self.home, self.home / ".hermes", self.prefix, self.home / ".ssh", self.shortcuts):
                self.assertFalse(denied.is_relative_to(granted), "%s exposes %s" % (granted, denied))

    def test_prefix_that_would_expose_private_state_is_not_granted(self):
        (self.prefix / "lib/node_modules").rename(self.root / "modules")
        (self.prefix / "lib/node_modules").symlink_to(self.home)
        (self.home / "npm/bin").mkdir(parents=True)
        self.executable(self.home / "npm/bin/npm-cli.js")
        found = _toolchains.node_toolchain(str(self.prefix / "bin"))
        self.assertNotIn(str(self.home), found["roots"])

    def test_no_node_install_changes_nothing(self):
        self.assertEqual(_toolchains.node_toolchain(str(self.root / "empty")),
                         {"node": None, "npm": None, "prefixes": [], "roots": [], "links": []})

    def test_prefetch_and_build_use_the_same_npm_and_record_its_prefix(self):
        checkout, scratch = self.root / "checkout", self.root / "scratch"
        scratch.mkdir()
        project = checkout / "cs/tools/defuddle"
        project.mkdir(parents=True)
        (project / "package.json").write_text("{}")
        (project / "package-lock.json").write_text(json.dumps({"lockfileVersion": 3, "packages": {}}))
        calls, record = [], []

        def run(argv, cwd, env):
            calls.append((argv[0], env["PATH"].split(os.pathsep)[0]))
            (cwd / "node_modules").mkdir()
            return 0, ""

        env = {"PATH": str(self.shortcuts)}
        found = [{"kind": "npm", "path": "cs/tools/defuddle"}]
        with patch.object(_toolchains, "discover_path_dirs", return_value=()), \
                patch.object(_land_check._land_prefetch, "projects", return_value=found), \
                patch.object(_toolchains, "discover", return_value=()):
            roots, build, node, _ = _land_check.prepare_dependencies(
                self.root / "main", checkout, self.root / "target", scratch, self.home, env, run, record)
        self.assertEqual(calls, [(str(self.cli), str(self.prefix / "bin"))])
        pinned = os.pathsep.join((str(self.prefix / "bin"), str(self.shortcuts)))
        self.assertEqual(_land_check.build_command({"path": "web", "run": "build"}, node, env["PATH"]),
                         "cd -- web && PATH=%s %s run build --offline"
                         % (shlex.quote(pinned), shlex.quote(str(self.cli))))
        # Only npm commands are re-pinned; the rest of the land keeps its PATH order.
        self.assertEqual(env["PATH"], str(self.shortcuts))
        self.assertIn(str(self.prefix / "lib/node_modules"), roots)
        self.assertIn(str(self.shortcuts / "npm"), node["links"])
        self.assertEqual(record[0], {"command": "node toolchain", "status": 0, "node": str(self.node),
                                     "npm": str(self.cli), "prefixes": [str(self.prefix)]})
        self.assertEqual(record[1], {"command": "npm ci", "status": 0, "kind": "npm",
                                     "path": "cs/tools/defuddle", "result": "fetched"})
        self.assertEqual(build, ([], {}))


if __name__ == "__main__":
    unittest.main()
