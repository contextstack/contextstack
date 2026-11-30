import os
import pwd
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from credential_guard import LiveCredentialAccess, install_guard


class CredentialGuardTests(unittest.TestCase):
    def test_refuses_live_local_credential(self):
        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        self.assertNotEqual(Path.home(), real_home)
        self.assertNotIn("CS_STATE_ROOT", os.environ)
        self.assertNotIn("CS_CONFIG_ROOT", os.environ)
        credential = real_home / ".contextstack/state/director/local-credential"
        with self.assertRaisesRegex(LiveCredentialAccess, "attempted to open a live"):
            credential.open("rb").close()

    def test_guard_scope_with_fixture_home(self):
        blocked = (
            ".contextstack/config/client-credential.json",
            ".contextstack/config/node.env",
            ".contextstack/credentials/nested/fixture",
            "Library/LaunchAgents/com.contextstack.fixture.plist",
        )
        allowed = (
            ".contextstack/state/runs/fixture/check",
            ".contextstack/releases/fixture/check",
            ".contextstack/state/director/fixture.db",
            ".contextstack/config/install.json",
            "Library/LaunchAgents/com.other.fixture.plist",
        )
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            for name in allowed:
                path = home / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            with patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=root)):
                install_guard()
            for name in blocked:
                with self.subTest(name=name), self.assertRaises(LiveCredentialAccess):
                    (home / name).open("rb").close()
            for name in allowed:
                with self.subTest(name=name), (home / name).open("rb") as stream:
                    self.assertEqual(stream.read(), b"")
