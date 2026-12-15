"""Unit coverage for the service backends and generated definitions."""
import os
import plistlib
import subprocess
import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
import _node_services as services  # noqa: E402


class SystemdServiceTest(unittest.TestCase):
    def test_director_stop_reports_disable_failure(self):
        denied = subprocess.CompletedProcess([], 1, "", "access denied")
        with patch.object(services, "systemctl", return_value=denied):
            with self.assertRaisesRegex(services.Refused, "disable.*access denied"):
                services.SystemdBackend().control("stop", services.DIRECTOR_RS_LABEL, None)

    def test_restart_uses_user_manager(self):
        with patch.object(services, "systemctl") as ctl:
            ctl.return_value.returncode = 0
            backend = services.service_backend("linux")
            self.assertEqual(backend.control("restart", services.GATEWAY_LABEL, None), "restarted")
            ctl.assert_called_once_with("restart", services.GATEWAY_LABEL + ".service")

    def test_failed_unit_is_down_with_its_exit_code(self):
        backend = services.service_backend("linux")
        result = subprocess.CompletedProcess([], 0, "LoadState=loaded\nActiveState=failed\nMainPID=0\nExecMainStatus=3\n")
        with patch.object(services, "systemctl", return_value=result):
            view = backend.status(services.GATEWAY_LABEL, {"reason": ""}, {}, None)
        self.assertEqual(view, {"loaded": True, "state": "failed", "pid": None, "last_exit": "3",
                                "up": False, "reason": "failed, last exit 3"})

    def test_reads_generated_unit_metadata(self):
        backend = services.service_backend("linux")
        service = services.Service("fixture", ["/tmp/run%h", "", 'escaped "\\word'],
                                   {"TEST": "with spaces\tand 100%"}, "/tmp/100%ready", "fixture")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.service"
            path.write_bytes(backend.render(service))
            self.assertEqual(backend.read(path), {"ProgramArguments": service.args, "EnvironmentVariables": service.env,
                                                  "WorkingDirectory": service.cwd})


class LaunchdServiceTest(unittest.TestCase):
    def gateway_fixture(self, exit_at=None, plist=None):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.path = self.root / "gateway.plist"
        self.path.write_bytes(plistlib.dumps(plist or {}))
        self.marker = self.root / "gateway/draining.pid"
        self.elapsed = 0
        self.birth = 100
        self.loaded = True
        self.starts = 0

        def launch(action, *args, **kwargs):
            if action == "print":
                return subprocess.CompletedProcess([], 0 if self.loaded else 113, "\tpid = 321\n")
            if action == "bootout":
                self.loaded = False
            if action == "bootstrap":
                self.starts += 1
            return subprocess.CompletedProcess([], 0, "")

        def sleep(seconds):
            self.elapsed += seconds

        def alive():
            return exit_at is None or self.elapsed < exit_at

        def probe(pid, sig):
            if not alive():
                raise ProcessLookupError

        for mock in (patch.object(services, "ROOT", self.root),
                     patch.object(services, "launchctl", launch),
                     patch.object(services.time, "monotonic", lambda: self.elapsed),
                     patch.object(services.time, "sleep", sleep),
                     patch.object(os, "kill", probe),
                     patch.object(services, "_process_birth", lambda pid: self.birth if alive() else None,
                                  create=True)):
            mock.start()
            self.addCleanup(mock.stop)
        return lambda: services.LaunchdBackend().load(services.GATEWAY_LABEL, self.path, True, True)

    def test_gateway_retry_ignores_reused_pid(self):
        replace = self.gateway_fixture()
        with self.assertRaises(services.Refused):
            replace()
        self.assertTrue(self.marker.exists())
        self.birth += 1
        with patch.object(os, "kill", side_effect=PermissionError):
            self.assertEqual(replace(), "bootstrapped")
        self.assertFalse(self.marker.exists())

    def test_gateway_legacy_marker_predates_current_process(self):
        replace = self.gateway_fixture()
        self.loaded = False
        self.marker.parent.mkdir()
        self.marker.write_text("321")
        self.birth = self.marker.stat().st_mtime_ns // 1000 + 1
        self.assertEqual(replace(), "bootstrapped")
        self.assertFalse(self.marker.exists())

    def test_gateway_denied_identity_blocks_bootout_but_cannot_confirm_stale_marker(self):
        replace = self.gateway_fixture()
        with patch.object(services, "_process_birth", side_effect=PermissionError):
            with self.assertRaisesRegex(services.Refused, "Cannot identify loaded gateway"):
                replace()
            self.assertTrue(self.loaded)
            self.loaded = False
            self.marker.parent.mkdir()
            self.marker.write_text("321 100")
            self.assertEqual(replace(), "bootstrapped")
            self.assertFalse(self.marker.exists())

    def test_gateway_exits_during_launchd_grace(self):
        replace = self.gateway_fixture(exit_at=18)
        self.assertEqual(replace(), "bootstrapped")
        self.assertGreaterEqual(self.elapsed, 18)

    def test_gateway_respects_custom_exit_timeout(self):
        replace = self.gateway_fixture(exit_at=31, plist={"ExitTimeOut": 30})
        self.assertEqual(replace(), "bootstrapped")

    def test_wedged_gateway_reports_service_down_on_rollback(self):
        replace = self.gateway_fixture()
        for attempt in ("switch", "rollback"):
            with self.subTest(attempt=attempt), self.assertRaisesRegex(
                    services.Refused, "321.*no gateway is running.*cs start gateway"):
                replace()
        self.assertGreater(self.elapsed, 20)
        self.assertEqual(self.starts, 0)

    def test_gateway_switch_checks_exit_without_sleeping_for_an_exited_pid(self):
        backend = services.LaunchdBackend()
        label = services.GATEWAY_LABEL
        job = subprocess.CompletedProcess([], 0, "\tstate = running\n\tpid = 321\n")
        ok = subprocess.CompletedProcess([], 0, "")
        absent = subprocess.CompletedProcess([], 113, "")
        with TemporaryDirectory() as root, patch.object(services, "ROOT", Path(root)), \
                patch.object(services, "launchctl", side_effect=[job, ok, absent, ok]) as ctl, \
                patch.object(services, "_process_birth", side_effect=[100, None]) as probe, \
                patch.object(services.time, "sleep") as sleep:
            backend.load(label, Path(root) / "gateway.plist", False, True)
            self.assertEqual([call.args[0] for call in ctl.call_args_list],
                             ["print", "bootout", "print", "bootstrap"])
            self.assertEqual([call.args for call in probe.call_args_list], [(321,), (321,)])
            sleep.assert_not_called()

    def test_gateway_replacement_requires_known_process_state(self):
        backend = services.LaunchdBackend()
        label = services.GATEWAY_LABEL
        for job in (subprocess.CompletedProcess([], 5, "", "access denied"),
                    subprocess.CompletedProcess([], 0, "\tstate = running\n\t\tpid = 321\n")):
            with patch.object(services, "launchctl", return_value=job) as ctl:
                with self.assertRaisesRegex(services.Refused, "gateway"):
                    backend.load(label, backend.path(label), True, True)
                ctl.assert_called_once()

    def test_director_load_stops_before_bootstrap_if_enable_fails(self):
        backend = services.LaunchdBackend()
        label = services.DIRECTOR_RS_LABEL
        denied = subprocess.CompletedProcess([], 1, "", "access denied")
        with patch.object(services, "launchctl", return_value=denied) as ctl:
            with self.assertRaisesRegex(services.Refused, "enable.*access denied"):
                backend.load(label, backend.path(label), True, False)
            ctl.assert_called_once_with("enable", f"gui/{os.getuid()}/{label}", timeout=10)

    def test_restart_if_loaded_rejects_ambiguous_print_failures(self):
        backend = services.LaunchdBackend()
        for code, message in ((113, ""), (1, "Could not find service"), (5, "Input/output error")):
            result = subprocess.CompletedProcess([], code, "", message)
            with self.subTest(code=code), patch.object(services, "launchctl", return_value=result) as ctl:
                if code == 5:
                    with self.assertRaisesRegex(services.Refused, "Input/output error"):
                        backend.restart_if_loaded(services.LISTEN_LABEL)
                else:
                    backend.restart_if_loaded(services.LISTEN_LABEL)
                ctl.assert_called_once()

    def test_director_stop_rejects_a_job_still_loaded_between_spawns(self):
        waiting = subprocess.CompletedProcess([], 0, "\tstate = spawn scheduled", "")
        with patch.object(services, "launchctl", return_value=waiting), patch.object(services.time, "sleep"):
            with self.assertRaisesRegex(services.Refused, "still loaded"):
                services.LaunchdBackend().control("stop", services.DIRECTOR_RS_LABEL, None)

    def test_director_stop_requires_confirmed_absence(self):
        def launch(action, *args, **kwargs):
            if action == "print":
                return subprocess.CompletedProcess([], 5, "", "access denied")
            return subprocess.CompletedProcess([], 0, "", "")

        with patch.object(services, "launchctl", side_effect=launch):
            with self.assertRaisesRegex(services.Refused, "access denied"):
                services.LaunchdBackend().control("stop", services.DIRECTOR_RS_LABEL, None)

    def test_start_and_stop_keep_bootstrap_and_bootout(self):
        backend = services.service_backend("macos")
        label = services.GATEWAY_LABEL
        domain = "gui/%d" % os.getuid()
        target = domain + "/" + label
        path = backend.path(label)
        ok = subprocess.CompletedProcess([], 0, "")
        unloaded = subprocess.CompletedProcess([], 113, "")
        with patch.object(services, "launchctl", side_effect=[ok, unloaded, ok, ok, unloaded]) as ctl:
            self.assertEqual(backend.control("start", label, path), "bootstrapped")
            self.assertEqual(backend.control("stop", label, path), "booted out")
            self.assertEqual([call.args for call in ctl.call_args_list], [
                ("enable", target), ("print", target), ("bootstrap", domain, str(path)),
                ("bootout", target), ("print", target),
            ])

    def test_running_status_and_restart_keep_launchd_commands(self):
        backend = services.service_backend("macos")
        label = services.GATEWAY_LABEL
        target = "gui/%d/%s" % (os.getuid(), label)
        result = subprocess.CompletedProcess([], 0, "\tstate = running\n\tpid = 321\n\tlast exit code = 0\n")
        with patch.object(services, "launchctl", return_value=result) as ctl:
            view = backend.status(label, {"pid": None, "reason": ""}, {}, lambda data: [])
            self.assertEqual(view, {"state": "running", "pid": 321, "last_exit": "0", "loaded": True,
                                    "up": True, "reason": ""})
            ctl.assert_called_once_with("print", target, timeout=10)
            ctl.reset_mock()
            self.assertEqual(backend.control("restart", label, backend.path(label)), "restarted")
            self.assertEqual([call.args for call in ctl.call_args_list],
                             [("enable", target), ("print", target), ("kickstart", "-k", target)])


class ClientWebServiceTest(unittest.TestCase):
    def test_service_env_uses_worker_count(self):
        service = services.client_web_service({
            "client_web_php": "/usr/bin/php",
            "serve_client_web": "127.0.0.1:1",
        })

        self.assertEqual(services.CLIENT_WEB_WORKERS, "16")
        self.assertEqual(service.env["PHP_CLI_SERVER_WORKERS"], services.CLIENT_WEB_WORKERS)
