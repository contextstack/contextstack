"""Gemini CLI is opt-in because individual accounts cannot run it."""
import json
import runpy
import sys
import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

CS = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(CS / "scripts"))
import cs_init
import cs_smoke
from _executor import cli_failure_stop


class GeminiCliTests(unittest.TestCase):
    def test_individual_account_advice(self):
        problems = runpy.run_path(str(CS / "scripts/cs"))["model_problems"]
        agent = dict(name="gemini", template="gemini-cli")
        with TemporaryDirectory() as tmp, patch.dict(problems.__globals__, state_root=lambda: Path(tmp)):
            row = dict(template=agent["template"], ts=datetime.now(timezone.utc).isoformat())
            cli = CompletedProcess(["gemini"], 1, "", "no longer supported for Gemini Code Assist for individuals")
            row["stop"] = cli_failure_stop("gemini", cli, "executor_exit_1", cli.stderr, row=row)
            ledger = Path(tmp) / "ledger.jsonl"
            ledger.write_text(json.dumps(row))
            problem, = problems()
            self.assertEqual(problem["detail"], "Google retired Gemini CLI for individual accounts.")
            self.assertEqual(problem["fix"], "Use a Google Cloud project or another agent.")

            init = Mock()
            # The real lookup, which puts ops/bin on the path itself (a release's smoke has no other route).
            init.cs.gemini_retirement = problems.__globals__["gemini_retirement"]
            init.cs.read_body.return_value = {"job_id": "trial"}
            init.run.return_value.returncode = 0
            init.job_row.return_value = ("failed", "run", json.dumps(row))
            with self.assertRaises(cs_smoke.Skipped) as skipped:
                cs_smoke.agent_check(init, agent)
            self.assertEqual(str(skipped.exception), problem["detail"] + " " + problem["fix"])
            init.cs.state_root.return_value = Path(tmp)
            with self.assertRaises(cs_smoke.Skipped) as held:
                cs_smoke.report_hold(init, agent, "trial", (row["stop"], row["reason"]))
            self.assertEqual(str(held.exception), str(skipped.exception))

            cli.stderr = "Not signed in"
            row.pop("reason")
            row["stop"] = cli_failure_stop("gemini", cli, "executor_exit_1", cli.stderr, row=row)
            ledger.write_text(json.dumps(row))
            self.assertEqual(problems()[0]["fix"], "Run gemini, then sign in.")

    def test_individual_account_refusal(self):
        message = ("This client is no longer supported for Gemini Code Assist for individuals. "
                   "To continue using Gemini, please migrate to the Antigravity suite of products")

        def classify(binary="gemini", code=1, stdout="", stderr=message):
            cli = CompletedProcess([binary], code, stdout, stderr)
            stop = f"executor_exit_{code}" if code else "done"
            return cli_failure_stop(binary, cli, stop, stdout + "\n" + stderr)

        self.assertEqual(classify(), "auth_expired")
        self.assertEqual(classify(stderr="no longer supported for Gemini Code Assist for individuals"), "auth_expired")
        self.assertIsNone(classify(code=0))
        self.assertIsNone(classify(stdout=message, stderr=""))
        self.assertIsNone(classify(binary="codex"))

    def test_shipped_fallbacks(self):
        for profile in (CS / "agents").glob("*.md"):
            frontmatter = profile.read_text().split("---", 2)[1]
            self.assertNotRegex(frontmatter, r"(?m)^fallback:.*gemini-cli", profile.name)

    def test_first_job_requires_explicit_gemini(self):
        init = cs_init.Init.__new__(cs_init.Init)
        init.args = SimpleNamespace(no_first_job=False, first_job=False, agent=None)
        init.marker_data = lambda: {}
        init.stage = lambda name: nullcontext()
        init.try_first_job = Mock(return_value=0)
        agents = [
            dict(name=name, template=cs_init.AGENTS[name], signed_in=True, path=name)
            for name in ("gemini", "codex")
        ]
        gemini, codex = agents
        init.step_first_job("node", agents)
        init.try_first_job.assert_called_once_with("node", codex)
        init.try_first_job.reset_mock()
        init.step_first_job("node", [gemini])
        init.try_first_job.assert_not_called()
        self.assertTrue(init.needs_agent)
        init.args.agent = "gemini"
        init.step_first_job("node", agents)
        init.try_first_job.assert_called_once_with("node", gemini)
