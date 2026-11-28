#!/usr/bin/env python3
"""`_proc` and its call sites: process inspection without the setuid ps binary."""
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

CS = Path(__file__).resolve().parents[3]
OPS = CS / "ops" / "bin"
sys.path[:0] = [str(OPS), str(CS / "tasks" / "regressions" / "_lib")]

import _browser_reliability as browser  # noqa: E402
import _job_memory  # noqa: E402
import _node_control  # noqa: E402
import _proc  # noqa: E402
import _runner  # noqa: E402
from hermetic_env import hermetic_env  # noqa: E402

SLEEP = "import sys, time; print('ready', flush=True); time.sleep(60)"


class Child(unittest.TestCase):
    def spawn(self, *extra):
        child = subprocess.Popen([sys.executable, "-c", SLEEP, *extra], stdout=subprocess.PIPE,
                                 env=hermetic_env(), start_new_session=True)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assertEqual(child.stdout.readline().strip(), b"ready")
        return child

    def dead_pid(self):
        child = self.spawn()
        child.kill()
        child.wait()
        return child.pid


class ProcTest(Child):
    def test_current_process(self):
        row = _proc.info(os.getpid())
        self.assertEqual(set(row), {"pid", "ppid", "pgid", "comm", "start", "rss_bytes"})
        self.assertEqual((row["pid"], row["ppid"], row["pgid"]), (os.getpid(), os.getppid(), os.getpgrp()))
        self.assertTrue(row["comm"].lower().startswith("python"), row)
        self.assertGreater(row["rss_bytes"], 1024 * 1024)
        self.assertGreater(row["start"], 0)
        self.assertEqual(Path(_proc.executable(os.getpid())).resolve(), self.interpreter())

    def interpreter(self):
        # A framework Python re-execs, so ask a child what the kernel sees rather than sys.executable.
        return Path(_proc.executable(self.spawn().pid)).resolve()

    def test_child(self):
        child = self.spawn("two words", "--flag=x")
        self.assertIn(child.pid, _proc.list_pids())
        row = _proc.info(child.pid)
        self.assertEqual((row["ppid"], row["pgid"]), (os.getpid(), child.pid))
        self.assertTrue(row["comm"].lower().startswith("python"), row)
        self.assertGreater(row["rss_bytes"], 0)
        self.assertGreaterEqual(row["start"], _proc.info(os.getpid())["start"])
        self.assertEqual(row["start"], _proc.info(child.pid)["start"])
        command = _proc.command(child.pid)
        self.assertTrue(command.endswith(" -c %s two words --flag=x" % SLEEP), command)
        self.assertTrue(_proc.argv0(child.pid).lower().rsplit("/", 1)[-1].startswith("python"))

    def test_gone_process_is_none(self):
        pid = self.dead_pid()
        self.assertNotIn(pid, _proc.list_pids())
        for probe in (_proc.info, _proc.command, _proc.argv0, _proc.executable):
            self.assertIsNone(probe(pid), probe.__name__)

    def test_unreaped_zombie_has_no_info(self):
        child = self.spawn()
        child.kill()
        deadline = time.monotonic() + 5
        while _proc.info(child.pid) is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsNone(_proc.info(child.pid))

    def test_nonpositive_pid_is_none(self):
        for pid in (0, -1):
            self.assertIsNone(_proc.info(pid))
            self.assertIsNone(_proc.command(pid))

    @unittest.skipUnless(sys.platform == "darwin", "libproc is macOS")
    def test_missing_libproc_raises(self):
        _proc._libproc.cache_clear()
        self.addCleanup(_proc._libproc.cache_clear)
        with patch.object(_proc, "LIBPROC", "/nonexistent/libproc.dylib"):
            for probe in (_proc.list_pids, lambda: _proc.info(os.getpid())):
                with self.assertRaises(OSError):
                    probe()


class RunnerCountTest(unittest.TestCase):
    """Selected and built harnesses count by executable path; argv[0] covers an unlinked image."""

    def count(self, executables, argv0=None):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            runner = root / "target/release/cs-harness"
            table = {pid: path and path.format(root=root) for pid, path in executables.items()}
            names = {pid: path.format(root=root) for pid, path in (argv0 or {}).items()}
            with patch.dict(os.environ, {"CS_RUNNER_BIN": str(runner)}), \
                 patch.object(_proc, "list_pids", return_value=sorted(table)), \
                 patch.object(_proc, "executable", side_effect=table.get), \
                 patch.object(_proc, "argv0", side_effect=names.get):
                return _runner.running_count(root / "cs")

    def test_counts_exact_paths_only(self):
        count = self.count({1: "{root}/target/release/cs-harness", 2: "{root}/target/debug/cs-harness",
                            3: "{root}/other/cs-harness", 4: "/usr/bin/true", 5: None})
        self.assertIs(type(count), int)
        self.assertEqual(count, 2)

    def test_unlinked_image_counts_by_argv0(self):
        self.assertEqual(self.count({1: None, 2: "/usr/bin/true"},
                                    {1: "{root}/target/release/cs-harness",
                                     2: "{root}/target/release/cs-harness"}), 1)

    def test_enumeration_failure_raises(self):
        with patch.object(_proc, "list_pids", side_effect=OSError("denied")), \
             self.assertRaisesRegex(RuntimeError, "cannot inspect running runner processes: denied"):
            _runner.running_count(CS)


class ProcessRowsTest(Child):
    def test_rows_map_pid_to_parent_and_group(self):
        child = self.spawn()
        rows = _node_control.process_rows()
        self.assertEqual(rows[child.pid], (os.getpid(), child.pid))
        self.assertEqual(rows[os.getpid()], (os.getppid(), os.getpgrp()))

    def test_vanished_process_is_omitted(self):
        own = os.getpid()
        with patch.object(_proc, "list_pids", return_value=[own, 99999999]):
            self.assertEqual(list(_node_control.process_rows()), [own])

    def test_blind_inspection_raises(self):
        with patch.object(_proc, "info", return_value=None), self.assertRaises(RuntimeError):
            _node_control.process_rows()


class JobMemoryRssTest(Child):
    def test_rss_is_kib(self):
        with patch.object(_proc, "info", return_value={"rss_bytes": 5 * 1024 + 1023}):
            self.assertEqual(_job_memory._pid_rss_kb(123), 5)
        self.assertGreater(_job_memory._pid_rss_kb(self.spawn().pid), 0)

    def test_gone_process_is_zero(self):
        self.assertEqual(_job_memory._pid_rss_kb(self.dead_pid()), 0)


class RunningProductTest(unittest.TestCase):
    def product(self, command):
        def pgrep(argv, **_kwargs):
            self.assertEqual(argv[0], "pgrep")
            return subprocess.CompletedProcess(argv, 0, "123\n" if "Google" in argv[-1] else "", "")
        with patch.object(browser.subprocess, "run", side_effect=pgrep), \
             patch.object(_proc, "command", return_value=command):
            return browser.running_product()

    def test_browser_but_not_helper_or_broker(self):
        chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        self.assertEqual(self.product(chrome), "google-chrome")
        for command in (chrome + " --type=renderer", chrome + " --user-data-dir=/x", "", None):
            self.assertIsNone(self.product(command), command)

    def test_inspection_error_is_unknown(self):
        with patch.object(browser.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, "123\n", "")), \
             patch.object(_proc, "command", side_effect=OSError("libproc")):
            self.assertIsNone(browser.running_product())


class NoPsSubprocessTest(unittest.TestCase):
    def test_ops_bin_never_runs_ps(self):
        call = re.compile(r"""[\[(]\s*["'](?:/bin/|/usr/bin/)?ps["']\s*[,\])]""")
        self.assertTrue(call.search('run(["ps", "-p"])'))
        found = []
        for path in sorted(OPS.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            text = path.read_bytes().decode("utf-8", "replace")
            if path.suffix == ".py" or text.startswith("#!"):
                found += ["%s: %s" % (path.relative_to(OPS), m.group()) for m in call.finditer(text)]
        # _job_memory_test names "ps" only as the argv of a fabricated TimeoutExpired.
        self.assertEqual([hit for hit in found if "_test.py" not in hit], [])


if __name__ == "__main__":
    unittest.main()
