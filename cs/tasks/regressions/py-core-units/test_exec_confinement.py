"""exec fails closed: it runs a command bare only under an outer sandbox that denies writes outside the workspace."""
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

EXEC = Path(__file__).resolve().parents[3] / "tools/bin/exec"
REFUSAL = ("exec sandbox unavailable: outer sandbox is broader than the workspace "
           "and nested confinement is refused")
BROAD = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)"]


def load_exec():
    """The script's imports, constants and functions, without its top-level run."""
    tree = ast.parse(EXEC.read_text(encoding="utf-8"))
    keep = (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.Assign)
    body = []
    for node in tree.body:
        if isinstance(node, ast.Try):
            break
        if isinstance(node, keep) and not (isinstance(node, ast.Import) and node.names[0].name == "_calllog"):
            body.append(node)
    module = types.ModuleType("cs_exec")
    module.__file__ = str(EXEC)
    exec(compile(ast.Module(body=body, type_ignores=[]), str(EXEC), "exec"), module.__dict__)
    return module


def can_apply_sandbox():
    return sys.platform == "darwin" and subprocess.run(BROAD + ["/usr/bin/true"], capture_output=True).returncode == 0


class ProbeTests(unittest.TestCase):
    """sandbox_check mocked: 0 allows, 1 denies."""

    def setUp(self):
        self.module = load_exec()
        self.ws = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))

    def plan(self, decide, nests):
        check = MagicMock(side_effect=lambda pid, op, kind, *path: 1 if op is None else decide(path[0].value.decode()))
        library = MagicMock(sandbox_check=check)
        run = MagicMock(return_value=MagicMock(returncode=0 if nests else 71))
        with patch.object(self.module.sys, "platform", "darwin"), \
                patch.object(self.module.ctypes, "CDLL", return_value=library), \
                patch.object(self.module.shutil, "which", return_value="/usr/bin/sandbox-exec"), \
                patch.object(self.module.subprocess, "run", run):
            return self.module.confine(["true"], self.ws)

    def test_outer_narrow_skips_inner_sandbox(self):
        self.assertEqual(self.plan(lambda path: 1, nests=False), ["true"])

    def test_outer_broad_refuses_when_nesting_is_refused(self):
        with self.assertRaises(SystemExit) as caught:
            self.plan(lambda path: 0, nests=False)
        self.assertEqual(str(caught.exception), REFUSAL)

    def test_any_one_writable_probe_is_broad(self):
        for allowed in (os.path.dirname(self.ws), "/private/tmp", self.module.real_home()):
            if not os.path.isdir(allowed):
                continue
            with self.subTest(allowed=allowed), self.assertRaises(SystemExit):
                self.plan(lambda path: 0 if path == allowed else 1, nests=False)

    def test_probe_error_is_not_denial(self):
        with self.assertRaises(SystemExit):
            self.plan(lambda path: -1, nests=False)

    def test_outer_broad_nests_when_allowed(self):
        wrapped = self.plan(lambda path: 0, nests=True)
        self.assertEqual(wrapped[0], "sandbox-exec")
        self.assertIn("(deny file-write*)", wrapped[2])
        self.assertEqual(wrapped[3:], ["true"])

    def linux(self, writable, nests):
        run = MagicMock(return_value=MagicMock(returncode=0 if nests else 1))
        with patch.object(self.module.sys, "platform", "linux"), \
                patch.object(self.module, "already_confined", return_value=True), \
                patch.object(self.module.os, "access", return_value=writable), \
                patch.object(self.module.shutil, "which", return_value="/usr/bin/bwrap"), \
                patch.object(self.module.subprocess, "run", run):
            return self.module.confine(["true"], self.ws)

    def test_linux_same_rule(self):
        self.assertEqual(self.linux(writable=False, nests=False), ["true"])
        self.assertEqual(self.linux(writable=True, nests=True)[0], "/usr/bin/bwrap")
        with self.assertRaises(SystemExit) as caught:
            self.linux(writable=True, nests=False)
        self.assertEqual(str(caught.exception), REFUSAL)


@unittest.skipUnless(sys.platform == "darwin", "Seatbelt is macOS only")
class SeatbeltTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.ws = root / "workspace"
        self.ws.mkdir()
        self.escaped = root / "escaped"

    def escape(self, prefix):
        return subprocess.run(
            prefix + [sys.executable, "-B", str(EXEC)], cwd=self.ws, capture_output=True, text=True, timeout=60,
            input=json.dumps({"cmd": ["sh", "-c", "echo hi > ../escaped"]}),
            env={k: v for k, v in os.environ.items() if k != "CS_REPO_VIEW" and not k.startswith("CS_CALL")})

    def test_foreign_broad_profile_does_not_escape(self):
        # Inside another sandbox the broad profile cannot be applied, so this needs an unconfined host.
        if not can_apply_sandbox():
            self.skipTest("cannot apply a Seatbelt profile here")
        result = self.escape(BROAD)
        self.assertFalse(self.escaped.exists())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(REFUSAL, result.stdout + result.stderr)

    def test_unconfined_applies_own_profile(self):
        if not can_apply_sandbox():
            self.skipTest("cannot apply a Seatbelt profile here")
        result = self.escape([])
        self.assertFalse(self.escaped.exists())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Operation not permitted", result.stdout)
