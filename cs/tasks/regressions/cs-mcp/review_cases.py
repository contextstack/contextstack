"""Hermetic regressions for the MCP review findings; never execute git."""
import io
import http.server
import json
import os
import socket
import threading
import time
from pathlib import Path
from unittest.mock import patch


def check(m, scratch_dir):
    def call(tools, name, args):
        output = io.StringIO()
        m.serve(tools, io.StringIO(json.dumps({"id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": args}}) + "\n"), output)
        return output.getvalue()

    class LandDirector:
        def __init__(self, hosted, stage, attempt=None, reason=None):
            self.hosted = hosted
            self.terminal = stage
            self.row = {"id": "act_fixture", "kind": "land", "stage": "pinning",
                        "revision": 42, "progress": None}
            self.outcome = {"attempts": [attempt] if attempt else [], "reason": reason}
            self.snapshot = threading.Event()

        def post(self, path, body, *, timeout):
            if self.hosted:
                assert path == "conversations/thread/land" and body == {"repo": "fake", "lane": "fake"}
            else:
                assert path == "jobs/job-finished/land" and body == {"requested_by": "lead"}
            assert 0 < timeout <= 2
            return self.row.copy()

        def get(self, path, timeout=30):
            if path == "me":
                assert self.hosted
                return {"conversation_id": "thread"}
            prefix = "action-approvals/" if self.hosted else "land-requests/"
            assert path == prefix + self.row["id"], path
            row = self.row.copy()
            self.snapshot.set()
            return row

        def finish(self):
            self.row.update(stage=self.terminal, revision=44, outcome=self.outcome)
            return self.row.copy()

    progress = {"step": "gate", "elapsed_s": 1, "rules_failed": 1}
    scenarios = [
        ("landed", {"commit": "a" * 40}, None),
        ("red", {"failed": ["FAIL: land check timed out"], "output_tail": "gate timed out"}, None),
        ("expired", None, "The land request timed out."),
        ("denied", None, "Owner declined."),
        ("refused", None, "Dirty main."),
    ]
    for stage, attempt, reason in scenarios:
        hosted = stage == "red"
        director = LandDirector(hosted, stage, attempt, reason)
        tools = m.Tools(director, "fake", request_land=hosted)
        args = {} if hosted else {"job_id": "job-finished"}
        start = time.monotonic()
        reply = json.loads(call(tools, "land_task", {"repo": "fake", "lane": "fake", **args}))
        result = json.loads(reply["result"]["content"][0]["text"])
        assert result == {"land_request_id": "act_fixture", "stage": "pinning", "revision": 42}, result
        assert time.monotonic() - start < 2
        land_id = result["land_request_id"]
        director.row.update(stage="landing", revision=43, progress=progress)
        assert tools.task_status(land_id) == dict(result, stage="landing", revision=43, progress=progress)
        director.snapshot.clear()

        left, right = socket.socketpair()
        with left, right, left.makefile("rb") as stream:
            class Stream:
                fp = type("FP", (), {"raw": type("Raw", (), {"_sock": left})()})()
                readline = stream.readline

                def close(self):
                    pass

            def finish():
                if director.snapshot.wait(5):
                    row = director.finish()
                    if stage != "expired":
                        right.sendall(("event: land_request.updated\ndata: " + json.dumps(row) + "\n\n").encode())

            if stage != "expired":
                right.sendall(b"event: hello\n\n")
            worker = threading.Thread(target=finish)
            worker.start()
            poll = "0.1" if stage == "expired" else "60"
            opened = None if stage == "expired" else Stream()
            try:
                with patch.dict(os.environ, {"CS_MCP_POLL_SECONDS": poll}), \
                     patch.object(tools, "open_stream", return_value=opened):
                    start = time.monotonic()
                    result = tools.wait_tasks([land_id], 5)
                    assert time.monotonic() - start < 3, result
            finally:
                worker.join()

        expected = dict(land_request_id=land_id, stage=stage, revision=44, progress=progress, **(attempt or {}))
        if reason:
            expected["reason"] = reason
        assert result == {"ended": [expected], "timed_out": False, "still_running": []}, result
        assert tools.task_output(land_id) == expected

    secrets = ["-----BEGIN PRIVATE KEY-----\nprivatebody\n-----END PRIVATE KEY-----",
               "https://user:password@example.test", "Authorization: Basic abcdefghi",
               "Authorization: Bearer abcdefghi", "TEST_API_KEY=secretvalue",
               "bearer abcdefghi", "csl_" + "a" * 64, "csn_" + "b" * 64,
               "csd_" + "c" * 64, "cslead_abcdef", "sk-ant-abcdef",
               "sk-abcdefghijk", "ghp_abcdef", "github_pat_abcdef",
               "xoxb-abcdefghijk", "AKIA" + "A" * 16, "AIza" + "a" * 35,
               "eyJ" + "a" * 25 + ".abcdef"]
    director = LandDirector(False, "red", {"failed": secrets})
    director.finish()
    tools = m.Tools(director, "fake")
    answer = json.loads(call(tools, "task_output", {"job_id": "act_fixture"}))
    result = json.loads(answer["result"]["content"][0]["text"])
    assert all("<redacted>" in line for line in result["failed"]), result
    with patch.object(tools, "task_status", side_effect=m.Refused("sk-abcdefghijk")):
        assert "sk-abcdefghijk" not in call(tools, "task_status", {"job_id": "fake"})

    # A JSON line that is not an object is an invalid request (-32600), and the server keeps serving
    output = io.StringIO()
    m.serve(tools, io.StringIO("[1, 2]\n42\n\"text\"\nnull\n" + json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list"}) + "\n"),
            output)
    lines = [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]
    invalid = [r for r in lines if (r.get("error") or {}).get("code") == -32600 and r.get("id") is None]
    assert len(invalid) == 4 and any(r.get("id") == 7 and "result" in r for r in lines), lines

    class Delayed:
        def get(self, path, timeout=30):
            time.sleep(min(2, timeout))
            if timeout < 2:
                raise TimeoutError()
            return {"job": {"id": path.split("/")[-1], "state": "running"}}
    tools = m.Tools(Delayed(), "fake")
    with patch.object(tools, "open_stream", return_value=None):
        start = time.monotonic()
        assert tools.wait_tasks(["a", "b"], 1)["timed_out"]
        assert time.monotonic() - start < 3

    # A Director that stalls real HTTP job reads must honor the caller's remaining second.
    class SlowHTTP(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            time.sleep(2)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"job":{"id":"a","state":"running"}}')
            except (BrokenPipeError, ConnectionResetError):
                pass
        def log_message(self, *args):
            pass
    with scratch_dir(prefix="mcp-http-") as root:
        credential = Path(root) / "credential"
        credential.write_text("synthetic")
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowHTTP)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            director = m.Director("http://127.0.0.1:%s" % server.server_port, credential)
            tools = m.Tools(director, "fake")
            with patch.object(tools, "open_stream", return_value=None):
                start = time.monotonic()
                assert tools.wait_tasks(["a", "b"], 1)["timed_out"]
                assert time.monotonic() - start < 3
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    # Real sockets exercise hello and change reads; polling is too long to satisfy the assertion.
    for race in (False, True):
        left, right = socket.socketpair()
        stream = left.makefile("rb")
        class Stream:
            fp = type("FP", (), {"raw": type("Raw", (), {"_sock": left})()})()
            readline = stream.readline
            def close(self):
                pass
        ended = threading.Event()
        subscribed = threading.Event()
        class Events:
            def request(self, *args, **kwargs):
                subscribed.set()
                if race:
                    ended.set()
                right.sendall(b"event: hello\n\n")
                return 200, Stream()
            def get(self, path, timeout=30):
                return {"job": {"id": "a", "state": "done" if ended.is_set() else "running"}}
        def finish():
            subscribed.wait()
            time.sleep(.15)
            ended.set()
            right.sendall(b'event: change\ndata: {"kind":"job","id":"a","record":{"state":"done"}}\n\n')
        worker = threading.Thread(target=finish)
        worker.start()
        try:
            with patch.dict(os.environ, {"CS_MCP_POLL_SECONDS": "60"}):
                start = time.monotonic()
                result = m.Tools(Events(), "fake").wait_tasks(["a"], 4)
                assert not result["timed_out"] and time.monotonic() - start < 2, result
        finally:
            worker.join()
            stream.close()
            left.close()
            right.close()
    print("ok   MCP timeout, redaction, stream wakeup and subscribe/snapshot race regressions")
