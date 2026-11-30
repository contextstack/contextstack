import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from _agent_discovery import probe_agent


class AntigravityDiscovery(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.bin = self.home / "bin"
        self.bin.mkdir()

    def executable(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o700)
        return path

    def probe(self, platform="darwin"):
        def run(argv, timeout, **kwargs):
            if argv[0] == "/usr/bin/security":
                self.assertEqual(argv[1:], ["find-generic-password", "-s", "gemini", "-a", "antigravity",
                                           str(self.home / "Library/Keychains/login.keychain-db")])
                argv = [str(self.bin / "security"), *argv[1:]]
            return subprocess.run(argv, timeout=timeout, capture_output=True, text=True, **kwargs)

        def read_json(path, default):
            return json.loads(path.read_text()) if path.is_file() else default

        with patch("_agent_discovery.sys.platform", platform):
            return probe_agent("agy", str(self.bin), self.home, run, read_json)

    def install_agy(self):
        return self.executable("agy", 'test "$1" = --version || exit 1\necho 1.5.16\n')

    def test_keychain_sign_in(self):
        path = self.install_agy()
        self.executable("security", "exit 0\n")
        result = self.probe()
        self.assertEqual(result["path"], str(path))
        self.assertEqual(result["template"], "antigravity")
        self.assertEqual(result["version"], "1.5.16")
        self.assertIs(result["signed_in"], True)

    def test_installed_without_sign_in(self):
        self.install_agy()
        self.executable("security", "exit 44\n")
        result = self.probe()
        self.assertEqual(result["version"], "1.5.16")
        self.assertIs(result["signed_in"], False)

    def test_not_installed(self):
        result = self.probe()
        for field in ("path", "version", "signed_in"):
            self.assertIsNone(result[field])

    def test_file_sign_in_requires_token_shape(self):
        self.install_agy()
        marker = self.home / ".gemini/antigravity-cli/antigravity-oauth-token"
        marker.parent.mkdir(parents=True)
        marker.write_text('{"token": {}}')
        self.assertIsNone(self.probe("linux")["signed_in"])
        marker.write_text('{"token": {"refresh_token": "fake-token"}}')
        result = self.probe("linux")
        self.assertIs(result["signed_in"], True)
        self.assertNotIn("fake-token", str(result))
