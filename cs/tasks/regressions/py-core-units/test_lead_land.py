"""Hosted landing node tests using a fixture repo and a stub land command."""
import fcntl
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_lanes
import _lead_land as landing


class PollTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        directory = self.root / "node/land-requests"
        directory.mkdir(parents=True)
        self.path = directory / "act_stale.json"
        self.intent = {"id": "act_stale", "claim": {"claim_id": "fixture"}}
        self.path.write_text(json.dumps(self.intent))
        self.client = Mock()

    def poll(self):
        landing.poll(self.client, self.root, self.root, self.root)

    def test_missing_claim_retires_once_and_lists_every_tick(self):
        def rpc(method, path, *args):
            if (method, path) == ("GET", "land-requests"):
                return {"land_requests": []}
            raise landing.DirectorUnreachable("missing", status=404)

        self.client.call.side_effect = rpc
        for _ in range(3):
            self.poll()
        self.assertEqual([c.args[1] for c in self.client.call.call_args_list],
                         ["land-requests/act_stale/claim"] + ["land-requests"] * 3)
        self.assertFalse(self.path.exists())
        self.assertIn("404", self.path.with_suffix(".retired").read_text())

    def test_bad_saved_request_does_not_block_saved_or_pending_work(self):
        self.path.with_name("act_bad.json").write_text("{")
        live = {"id": "act_live", "status": "pending", "repo": "repo", "lane": "safe"}
        self.client.call.side_effect = [landing.DirectorUnreachable("missing", 404),
                                        {"land_requests": [live]}, dict(live, status="needs_owner")]
        with patch.object(landing, "inspect", return_value={}), patch("sys.stderr") as log:
            self.poll()
        self.assertIn("act_bad", str(log.write.call_args_list))
        self.assertFalse(self.path.exists())
        self.client.call.assert_called_with("POST", "land-requests/act_live/inspect", {})

    def test_outage_stops_tick_and_preserves_intent(self):
        for status in (None, 503):
            self.client.call.reset_mock()
            self.client.call.side_effect = landing.DirectorUnreachable("offline", status)
            with self.assertRaises(landing.DirectorUnreachable):
                self.poll()
            self.assertEqual(self.client.call.call_count, 1)
            self.assertEqual(json.loads(self.path.read_text()), self.intent)

    def test_terminal_claim_response_never_executes(self):
        self.client.call.side_effect = [{"status": "approved", "stage": "landed"}, {"land_requests": []}]
        with patch.object(landing, "land") as run:
            self.poll()
        run.assert_not_called()
        self.assertFalse(self.path.exists())
        self.assertIn("landed", self.path.with_suffix(".retired").read_text())

    def test_in_flight_receipt_survives_missing_outcome(self):
        row = {"id": "act_stale", "claim_revision": 2, "claim_id": "fixture"}
        receipt = {"row": row, "in_flight": True, "attempts": []}
        self.path.write_text(json.dumps(receipt))
        self.client.call.side_effect = [landing.DirectorUnreachable("missing", 404), {"land_requests": []}]
        self.poll()
        self.assertEqual(json.loads(self.path.read_text()), receipt)
        self.client.call.assert_called_with("GET", "land-requests")

    def test_locked_claim_is_left_to_its_owner(self):
        self.client.call.return_value = {"land_requests": []}
        with self.path.with_suffix(".lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.poll()
        self.client.call.assert_called_once_with("GET", "land-requests")
        self.assertEqual(json.loads(self.path.read_text()), self.intent)

    def test_conflict_only_retires_after_confirmed_terminal_state(self):
        row = {"id": "act_stale", "claim_id": "fixture", "status": "approved", "claimed_at": "now"}
        conflict = landing.DirectorUnreachable("conflict", 409)
        self.client.call.side_effect = [
            conflict, dict(row, stage="landing"), {"land_requests": [row]},
            conflict, dict(row, stage="landed"), {"land_requests": [dict(row, claimed_at=None)]},
        ]
        with patch.object(landing, "land") as run:
            self.poll()
            self.assertEqual(json.loads(self.path.read_text()), self.intent)
            self.poll()
            run.assert_not_called()
        self.assertFalse(self.path.exists())
        self.assertIn("landed", self.path.with_suffix(".retired").read_text())
        self.assertEqual(self.client.call.call_count, 6)

    def test_missing_run_then_lost_outcome_replays_one_record(self):
        row = {"id": "act_stale", "claim_revision": 2, "claim_id": "fixture", "target_run_id": "run"}
        receipt = {"row": row, "in_flight": False, "attempts": [{"state": "landed"}]}
        self.path.write_text(json.dumps(receipt))
        recorded = {"land_id": "fixture"}
        self.client.call.side_effect = [
            landing.DirectorUnreachable("missing run", 404), {"land_requests": []},
            recorded, landing.DirectorUnreachable("lost answer"),
            recorded, {}, {"land_requests": []},
        ]
        with patch.object(landing, "land") as run:
            self.poll()
            self.assertTrue(self.path.exists())
            with self.assertRaises(landing.DirectorUnreachable):
                self.poll()
            self.poll()
            run.assert_not_called()
        self.assertFalse(self.path.exists())
        posts = [c for c in self.client.call.call_args_list if c.args[1] == "runs/run/land"]
        self.assertEqual(posts, [posts[0]] * 3)
        self.assertEqual(posts[0].kwargs["headers"]["Idempotency-Key"], "act_stale:1")

    def test_lost_claim_and_outcome_answers_execute_once(self):
        row = {"id": "act_stale", "claim_id": "fixture", "claim_revision": 2,
               "stage": "landing", "status": "approved", "claimed_at": "now",
               "repo": "repo", "lane": "safe", "target_run_id": "run"}
        self.client.call.side_effect = [
            landing.DirectorUnreachable("claim answer lost"), row,
            {"land_id": "fixture"}, landing.DirectorUnreachable("outcome answer lost"),
            {"land_id": "fixture", "_idempotent_replay": True}, {}, {"land_requests": []},
        ]
        with patch.object(landing, "land", return_value={"status": "landed", "commit": "f" * 40}) as run:
            for _ in range(2):
                with self.assertRaises(landing.DirectorUnreachable):
                    self.poll()
            self.poll()
            run.assert_called_once()
        calls = self.client.call.call_args_list
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(calls[2:4], calls[4:6])
        self.assertEqual(calls[2].kwargs["headers"]["Idempotency-Key"], "act_stale:1")
        self.assertFalse(self.path.exists())


class LandRequestTests(unittest.TestCase):
    # Reuse the fixture checkout setup without collecting LanesTests a second time.
    setUp = test_lanes.LanesTests.setUp
    g = test_lanes.LanesTests.g
    configure = test_lanes.LanesTests.configure
    commit = test_lanes.LanesTests.commit
    lane = test_lanes.LanesTests.lane

    def test_inspection_uses_pinned_git_paths(self):
        ws = self.lane()
        info = landing.inspect("repo", "safe")
        self.assertEqual(info, {"commit": self.g("rev-parse", "HEAD", cwd=ws),
                                "base": self.g("rev-parse", "HEAD"),
                                "protected": False, "tracing": False,
                                "land_check": "host", "diff_stat": "1 file changed, 1 insertion(+), 1 deletion(-)"})
        self.configure(land_check="sandbox")
        self.assertEqual(landing.inspect("repo", "safe")["land_check"], "sandbox")
        for path, key in (("tracing/probe", "tracing"), ("cs/agents/coder.md", "protected")):
            target = ws / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("fixture")
            self.commit(ws, path)
            self.assertTrue(landing.inspect("repo", "safe")[key])

    def test_pin_mismatch_refuses_before_running_a_gate(self):
        ws = self.lane()
        pin = landing.inspect("repo", "safe")
        (ws / "file").write_text("new candidate")
        self.commit(ws, "candidate changed")
        result = landing.land(test_lanes.HERE.parents[2], dict(pin, repo="repo", lane="safe"))
        self.assertEqual(result["status"], "refused")
        self.assertIn("commit or main base changed", result["reason"])
        self.assertEqual(self.g("rev-parse", "HEAD"), pin["base"])

    def test_changed_land_check_mode_refuses_before_running_a_gate(self):
        self.lane()
        pin = landing.inspect("repo", "safe")
        result = landing.land(test_lanes.HERE.parents[2],
                              dict(pin, repo="repo", lane="safe", land_check="sandbox"))
        self.assertEqual(result["status"], "refused")
        self.assertIn("land_check mode changed", result["reason"])
        self.assertEqual(self.g("rev-parse", "HEAD"), pin["base"])

    def test_landing_keeps_branch_advanced_during_cleanup(self):
        self.lane()
        pin = landing.inspect("repo", "safe")
        tip = self.g("commit-tree", pin["commit"] + "^{tree}", "-p", pin["commit"], "-m", "new work")
        git = landing.lanes.git

        def advance_after_remove(main, *args, **kwargs):
            result = git(main, *args, **kwargs)
            if args[:2] == ("worktree", "remove") and result.returncode == 0:
                self.g("update-ref", "refs/heads/lane/safe", tip, pin["commit"])
            return result

        with patch.object(landing.lanes, "git", side_effect=advance_after_remove):
            code, result = landing.lanes.land("repo", "safe", expected=(pin["commit"], pin["base"]))
        self.assertEqual(code, 0, result)
        self.assertIsNone(result["removed"]["branch"])
        self.assertEqual(self.g("rev-parse", "refs/heads/lane/safe"), tip)

    def test_node_claims_before_two_attempts_and_reports_both(self):
        self.lane()
        inspected = landing.inspect("repo", "safe")
        state = self.root
        config = self.root / "config"
        (config / "policy").mkdir(parents=True)
        (config / "policy/land-retry.json").write_text(json.dumps({"known_flaky": ["fixture flake"]}))
        pending = {"id": "act_fixture", "status": "pending", "repo": "repo", "lane": "safe",
                   "target_run_id": "fixture-run", "job_id": "fixture-job"}
        events = []

        def rpc(method, path, body=None):
            events.append((method, path, body))
            if path == "land-requests":
                return {"land_requests": [pending]}
            if path.endswith("/inspect"):
                self.assertEqual(body, inspected)
                return dict(pending, status="approved", **inspected)
            if path.endswith("/claim"):
                self.assertTrue(body["claim_id"])
                self.assertEqual({k: v for k, v in body.items() if k != "claim_id"}, inspected)
                return dict(pending, status="approved", claimed_at="now", claim_id=body["claim_id"], claim_revision=2, **inspected)
            if path.endswith("/outcome"):
                return {}

        client = Mock()
        client.call.side_effect = rpc
        miss = {"status": "red", "stage": "gate", "main_unchanged": True,
                "failed": [landing.FAILURE + "fixture flake"]}
        success = {"status": "landed", "commit": "f" * 40}

        def fake_land(_code, row, _progress):
            self.assertEqual(events[-1][1], "land-requests/act_fixture/claim")
            self.assertEqual(row["commit"], inspected["commit"])
            return next(results)

        results = iter((miss, success))
        with patch.object(landing, "land", side_effect=fake_land) as run, patch.object(
                landing, "post_land_record", return_value=("recorded", "test-land")) as record:
            landing.poll(client, state, self.root, config)
        self.assertEqual(run.call_count, 2)
        self.assertEqual([call.args[3] for call in record.call_args_list], ["act_fixture:1", "act_fixture:2"])
        self.assertTrue(all(call.args[1] == "fixture-run" for call in record.call_args_list))
        self.assertEqual([a["state"] for a in events[-1][2]["attempts"]], ["failed", "landed"])
        self.assertEqual(list((state / "node/land-requests").glob("*.json")), [])

    def test_lost_claim_response_and_interrupted_execution_never_rerun_gate(self):
        self.lane()
        pin = landing.inspect("repo", "safe")
        approved = dict(pin, id="act_fixture", status="approved", repo="repo", lane="safe",
                        job_id="fixture", target_run_id="fixture-run", revision=1)
        claimed = {}
        outcomes = []

        def rpc(method, path, body=None):
            if method == "GET":
                return {"land_requests": [claimed or approved]}
            if path.endswith("/claim"):
                if not claimed:
                    claimed.update(approved, claim_id=body["claim_id"], claim_revision=2,
                                   revision=2, claimed_at="now")
                    raise landing.DirectorUnreachable("lost claim response")
                self.assertEqual(body["claim_id"], claimed["claim_id"])
                return claimed
            outcomes.append(body)

        client = Mock()
        client.call.side_effect = rpc

        def crash_after_commit(*_):
            status, result = landing.lanes.land("repo", "safe", expected=(pin["commit"], pin["base"]))
            self.assertEqual(status, 0, result)
            raise SystemExit("listener died after commit")

        with patch.object(landing, "land", side_effect=crash_after_commit) as run:
            with self.assertRaises(landing.DirectorUnreachable):
                landing.poll(client, self.root, self.root, self.root)
            run.assert_not_called()
            with self.assertRaises(SystemExit):
                landing.poll(client, self.root, self.root, self.root)
            landed = self.g("rev-parse", "HEAD")
            self.assertNotEqual(landed, pin["base"])
            landing.poll(client, self.root, self.root, self.root)
            run.assert_called_once()
        self.assertEqual(self.g("rev-parse", "HEAD"), landed)
        self.assertEqual(outcomes, [{"status": "interrupted", "attempts": [], "claim_revision": 2,
                                     "claim_id": claimed["claim_id"]}])

    def test_cli_resumes_lost_outcome_without_a_second_land(self):
        self.lane()
        pin = landing.inspect("repo", "safe")
        row = dict(pin, id="act_fixture", status="approved", stage="approved", repo="repo", lane="safe",
                   job_id="fixture", target_run_id="fixture-run")
        records = {}
        outcomes = []

        def rpc(method, path, body=None, **kwargs):
            if path == "land-requests" or method == "GET":
                return dict(row)
            if path.endswith("/claim"):
                row.update(claim_revision=2, claim_id=body["claim_id"], claimed_at="now", stage="landing")
                return dict(row)
            if path.endswith("/progress"):
                return {}
            if path == "runs/fixture-run/land":
                saved = records.setdefault(kwargs["headers"]["Idempotency-Key"], body)
                self.assertEqual(saved, body)
                return {"land_id": "fixture-land"}
            self.assertTrue(path.endswith("/outcome"), path)
            outcomes.append(body)
            row["stage"] = "landed"
            if len(outcomes) == 1:
                raise landing.DirectorUnreachable("outcome response lost")
            return dict(row)

        args = SimpleNamespace(repo="repo", lane="safe", job="fixture", no_wait=False, json=True)
        client = Mock()
        client.call.side_effect = rpc
        code = test_lanes.HERE.parents[2]
        with patch.object(landing, "land", wraps=landing.land) as run, patch("builtins.print"):
            with self.assertRaisesRegex(ValueError, "act_fixture.*outcome response lost"):
                landing.request_cli(client, args, self.root, code, self.root)
            head = self.g("rev-parse", "HEAD")
            self.assertNotEqual(head, pin["base"])
            self.assertEqual(landing.request_cli(client, args, self.root, code, self.root), 0)
            run.assert_called_once()
        self.assertEqual(self.g("rev-parse", "HEAD"), head)
        self.assertEqual(list(records), ["act_fixture:1"])
        self.assertEqual(outcomes, [outcomes[0], outcomes[0]])
        self.assertFalse(list((self.root / "node/land-requests").glob("*.json")))

    def run_gate(self, gate, timeout=5):
        self.configure(gate=gate, gate_timeout_s=timeout)
        self.lane()
        row = dict(landing.inspect("repo", "safe"), repo="repo", lane="safe",
                   id="act_fixture", claim_revision=1, target_run_id="fixture-run")
        client = Mock()
        with patch.object(landing, "post_land_record", return_value=("recorded", "fixture")) as record:
            landing.execute(client, test_lanes.HERE.parents[2], row, self.root / "receipt.json", {})
        progress = [c.args[2]["progress"] for c in client.call.call_args_list[:-1]]
        outcome = client.call.call_args.args[2]
        self.assertEqual(outcome["attempts"][0], record.call_args.args[2])
        self.assertEqual([p["elapsed_s"] for p in progress], sorted(p["elapsed_s"] for p in progress))
        return progress, outcome["attempts"][0]

    def test_green_gate_reports_steps_then_lands(self):
        progress, attempt = self.run_gate("true")
        self.assertEqual([p["step"] for p in progress], ["inspect", "merge", "gate", "commit"])
        self.assertEqual(attempt["state"], "landed")

    def test_red_gate_reports_bounded_redacted_diagnostics(self):
        script = ("for n in range(23): print(f'check: FAIL — rule {n}');\n"
                  "print('é' * 5000);"
                  "print('https://user:fixture-pass@example.test/private?key=fixture-key TEST_TOKEN=fixture-secret')")
        progress, attempt = self.run_gate(f"""{sys.executable} -c "{script}"; exit 1""")
        self.assertEqual([p["step"] for p in progress], ["inspect", "merge", "gate"])
        self.assertEqual(attempt["state"], "failed")
        self.assertEqual(attempt["failed"], [landing.FAILURE + f"rule {n}" for n in range(20)])
        tail = attempt["output_tail"]
        self.assertLessEqual(len(tail.encode()), 8192)
        self.assertNotIn("example.test", tail)
        self.assertNotIn("fixture-secret", tail)
        self.assertNotIn("fixture-pass", tail)
        self.assertNotIn("fixture-key", tail)
        self.assertIn("[redacted URL] TEST_TOKEN=<redacted>", tail)

    def test_timed_out_gate_keeps_partial_output_and_restores_main(self):
        before = self.g("rev-parse", "HEAD")
        with patch.object(landing, "PROGRESS_INTERVAL", 0.3):
            progress, attempt = self.run_gate("echo 'check: FAIL — partial rule'; sleep 10", timeout=2)
        self.assertEqual(progress[-1]["step"], "gate")
        self.assertGreater(sum(p["step"] == "gate" for p in progress), 1)
        self.assertEqual(progress[-1]["rules_failed"], 1)
        self.assertEqual(attempt["state"], "failed")
        self.assertEqual(attempt["failed"], [landing.FAILURE + "partial rule"])
        self.assertIn("timed out", attempt["output_tail"])
        self.assertEqual(self.g("rev-parse", "HEAD"), before)

    def test_retry_requires_known_flake_or_isolated_timeout_pass(self):
        red = {"status": "red", "stage": "gate", "main_unchanged": True,
               "failed": [landing.FAILURE + "fixture"]}
        standalone = Mock(return_value=True)
        self.assertTrue(landing.retry_rule(red, ["fixture"], standalone))
        self.assertFalse(landing.retry_rule(red, [], standalone))
        standalone.assert_not_called()
        unrelated = dict(red, output_tail="other check timed out\n" + landing.FAILURE + "fixture\n"
                         "assertion failed\n" + landing.FAILURE_OUTPUT_END + "fixture.log")
        self.assertFalse(landing.retry_rule(unrelated, [], standalone))
        standalone.assert_not_called()
        timeout = dict(red, output_tail=landing.FAILURE + "fixture\nfixture timed out\n"
                       + landing.FAILURE_OUTPUT_END + "fixture.log")
        self.assertTrue(landing.retry_rule(timeout, [], standalone))
        standalone.assert_called_once_with("fixture")
        self.assertFalse(landing.retry_rule(timeout, [], lambda _: False))
        self.assertFalse(landing.retry_rule(dict(timeout, main_unchanged=False), ["fixture"], standalone))
        self.assertFalse(landing.retry_rule(dict(timeout, failed=[*red["failed"], landing.FAILURE + "other"]),
                                           ["fixture"], standalone))

    def test_busy_preflight_releases_claim_without_recording_a_land_attempt(self):
        row = dict(id="act_fixture", claim_revision=12)
        client = Mock()
        receipt = self.root / "busy.json"
        with patch.object(landing, "land", return_value={"status": "refused", "busy": True}), patch.object(
                landing, "post_land_record") as record:
            landing.execute(client, self.root, row, receipt, {})
        record.assert_not_called()
        client.call.assert_called_once_with("POST", "land-requests/act_fixture/outcome",
                                            {"status": "busy", "claim_revision": 12})
        self.assertFalse(receipt.exists())


if __name__ == "__main__":
    unittest.main()
