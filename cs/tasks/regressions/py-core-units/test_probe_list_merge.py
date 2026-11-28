"""An upgrade merges newly required entries into an existing owner probe list."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

CS = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(CS / "ops/bin"), str(CS / "scripts")]
import _node_layout as layout
from _land_host_probes import DIRECT, TEMPLATE, load_policy

RID = "20990101-probelist"
NEW = ("cs/ops/bin/_check_grader.py", "cs/scripts/check-red-gate")
OWNER_PATH, OWNER_PROBE = "owner/special/", "owner-probe"


class ProbeListMergeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "state"
        releases = self.root / "releases"
        shipped = releases / RID / "cs/policy/land-host-probes.json"
        shipped.parent.mkdir(parents=True)
        shipped.write_bytes(TEMPLATE.read_bytes())
        for rel in layout.SEEDED:
            seeded = releases / RID / "cs" / rel
            seeded.parent.mkdir(parents=True, exist_ok=True)
            seeded.write_text("{}\n")
        self.list = self.root / "config/land-host-probes.json"
        self.list.parent.mkdir(parents=True)
        for patcher in (patch.object(layout, "ROOT", self.root), patch.object(layout, "RELEASES", releases),
                        patch.object(layout, "CONFIG", self.root / "config"),
                        patch.object(layout, "kit", lambda rid: "cs"),
                        patch.dict(os.environ, {"CS_STATE_ROOT": str(self.root)})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def old_policy(self):
        """A pre-upgrade list: newly required paths and one shipped probe absent, plus owner entries."""
        policy = json.loads(TEMPLATE.read_text())
        del policy["probes"]["land-check-sandbox"]
        policy["probes"][OWNER_PROBE] = ["--darwin-probe"]
        changed = next(iter(policy["probes"]))
        policy["probes"][changed] = [] if policy["probes"][changed] else ["--darwin-probe"]
        policy["trigger_paths"] = [path for path in policy["trigger_paths"] if path not in NEW]
        policy["trigger_paths"] += [OWNER_PATH, f"cs/tasks/regressions/{OWNER_PROBE}/"]
        return policy

    def write(self, policy, mode=0o600):
        self.list.write_text(json.dumps(policy))
        self.list.chmod(mode)

    def seed(self):
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            layout.seed_config(RID, {})
        return output.getvalue()

    def assert_merged(self, old):
        probes, triggers = load_policy(self.list)
        shipped = json.loads(TEMPLATE.read_text())
        self.assertTrue({*DIRECT, *NEW, *shipped["trigger_paths"]} <= set(triggers))
        self.assertEqual(triggers[:len(old["trigger_paths"])], old["trigger_paths"])
        self.assertEqual(len(triggers), len(set(triggers)))
        self.assertEqual({name: probes[name] for name in old["probes"]}, old["probes"])
        self.assertIn("land-check-sandbox", probes)
        self.assertEqual(stat.S_IMODE(self.list.stat().st_mode), 0o600)
        self.assertEqual(sorted(path.name for path in self.list.parent.glob("*land-host*")), [self.list.name])

    def test_install_merges_required_entries_and_records_them_once(self):
        old = self.old_policy()
        self.write(old, 0o644)
        output = self.seed()
        self.assert_merged(old)
        self.assertIn(f"added 2 required trigger paths and 1 probe from release {RID}", output)
        log = self.root / "logs/land-host-probes.log"
        record = json.loads(log.read_text())
        self.assertEqual((record["release"], sorted(record["trigger_paths"]), record["probes"]),
                         (RID, sorted(NEW), ["land-check-sandbox"]))
        before = self.list.stat().st_ino
        self.assertNotIn("added", self.seed())
        self.assertEqual((self.list.stat().st_ino, len(log.read_text().splitlines())), (before, 1))
        cli = self.cli()
        with patch.object(cli, "ROOT", self.root), patch.object(cli, "CONFIG", self.root / "config"):
            rows = {row["check"]: row for row in cli.land_check_findings()}
        self.assertEqual(rows["probe list"]["detail"],
                         f"added 2 required trigger paths and 1 probe from release {RID}")
        self.assertTrue(rows["probe list"]["info"])

    def test_cs_init_rerun_merges_on_a_set_up_machine(self):
        import cs_init
        old = self.old_policy()
        self.write(old)
        init = cs_init.Init.__new__(cs_init.Init)
        init.nr, init.url = layout, "http://director"
        init.cs = type("Cs", (), {"CURRENT": self.root / "current"})
        (self.root / "current").symlink_to(self.root / "releases" / RID)
        with patch.object(init, "receiver", lambda: {"url": init.url, "node": "n"}, create=True), \
                patch.object(init, "initialised", lambda: True, create=True), \
                patch.object(init, "detail", lambda *_: None, create=True), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(init.step_services(), "n")
        self.assert_merged(old)

    def test_absent_list_is_seeded_from_the_template(self):
        self.seed()
        self.assertEqual(self.list.read_bytes(), TEMPLATE.read_bytes())
        self.assertEqual(stat.S_IMODE(self.list.stat().st_mode), 0o600)
        self.assertFalse((self.root / "logs/land-host-probes.log").exists())

    def test_invalid_lists_are_left_alone_and_still_refused(self):
        outside = self.root / "elsewhere.json"
        outside.write_text(json.dumps(self.old_policy()))
        outside.chmod(0o600)
        unfixable = self.old_policy()
        unfixable["trigger_paths"].remove(f"cs/tasks/regressions/{OWNER_PROBE}/")
        cases = {
            "corrupt": lambda: self.list.write_text("{broken"),
            "symlink": lambda: self.list.symlink_to(outside),
            "hardlink": lambda: os.link(outside, self.list),
            "writable by others": lambda: self.write(self.old_policy(), 0o666),
            "invalid after merge": lambda: self.write(unfixable),
        }
        for name, make in cases.items():
            with self.subTest(name):
                self.list.unlink(missing_ok=True)
                make()
                before = (self.list.lstat().st_ino, self.list.read_bytes())
                output = self.seed()
                self.assertEqual((self.list.lstat().st_ino, self.list.read_bytes()), before)
                self.assertIn("invalid or missing owner probe list", output)
                self.assertIn("Re-seed the owner probe list", output)
                with self.assertRaisesRegex(ValueError, "invalid or missing owner probe list"):
                    load_policy(self.list)
        with patch.object(os, "getuid", lambda: -1):
            self.list.unlink()
            self.write(self.old_policy())
            before = self.list.read_bytes()
            self.assertIn("owner-controlled", self.seed())
            self.assertEqual(self.list.read_bytes(), before)

    @staticmethod
    def cli():
        loader = importlib.machinery.SourceFileLoader("cs_cli_probe_merge", str(CS / "scripts/cs"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        return module


if __name__ == "__main__":
    unittest.main()
