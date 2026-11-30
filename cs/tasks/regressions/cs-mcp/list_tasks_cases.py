"""Exercise the MCP listing against a fake Director with a large history."""
import io
import json
import time
from itertools import islice
from urllib.parse import parse_qs, urlsplit


def check(mcp):
    class Director(mcp.Director):
        def __init__(self):
            self.intents = {}
            self.jobs = {}
            self.runs = {}
            self.calls = []
            for i in reversed(range(2000)):
                intent_id, job_id = "intent-%04d" % i, "job-%04d" % i
                active = i < 2  # Older than the Director's unfiltered list cap.
                self.intents[intent_id] = {"intent_id": intent_id, "title": "Implement the task %04d" % i}
                job = {"job_id": job_id, "intent_id": intent_id, "node": "fixture",
                       "state": "running" if active else "done", "meta": {"lane": "lane-%04d" % i},
                       "created_at": "2026-11-29T12:%02d:%02dZ" % divmod(i, 60)}
                if not active and i % 2 == 0:
                    run_id = "run-%04d" % i
                    job["run_id"] = run_id
                    self.runs[run_id] = {"run_id": run_id, "verdict": "pass",
                                         "usage": {"input_tokens": 123, "output_tokens": 45}}
                self.jobs[intent_id] = job

        def request(self, method, path, **kwargs):
            assert method == "GET"
            url = urlsplit(path)
            route, query = url.path, parse_qs(url.query)
            self.calls.append((route, query))
            if route == "intents":
                assert query.get("order") == ["latest_job"], query
                candidates = (j for j in self.jobs.values()
                              if "active" not in query or j["state"] not in mcp.ENDED)
                jobs = list(islice(candidates, int(query["limit"][0])))
                body = {"jobs": jobs, "intents": [self.intents[j["intent_id"]] for j in jobs]}
            else:
                assert route == "runs" and "ids" in query, path
                ids = query["ids"][0].split(",")
                body = {"runs": [self.runs[run_id] for run_id in ids]}
            return 200, json.loads(json.dumps(body))

    director = Director()
    tools = mcp.Tools(director, "fixture")
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "list_tasks", "arguments": {"limit": 20}}}
    stdout = io.StringIO()
    started = time.perf_counter()
    mcp.serve(tools, io.StringIO(json.dumps(message)), stdout)
    elapsed = time.perf_counter() - started
    wire = stdout.getvalue()
    response = json.loads(wire)["result"]
    content = response["content"][0]["text"]
    assert not response["isError"], content
    lanes = json.loads(content)["lanes"]
    assert elapsed < 0.250, "list_tasks took %.0f ms" % (elapsed * 1000)
    size = len(wire.encode())
    assert size < 8000, "list_tasks returned %d bytes" % size
    assert [lane["intent_id"] for lane in lanes] == ["intent-%04d" % i for i in range(1999, 1979, -1)]
    assert all(lane["title"] and "title" not in lane["jobs"][0] for lane in lanes)
    assert lanes[1]["run"]["tokens"]["input_tokens"] == 123
    assert all("created_at" in lane and "created_at" not in lane["jobs"][0] for lane in lanes)
    assert director.calls == [
        ("intents", {"limit": ["20"], "order": ["latest_job"]}),
        ("runs", {"ids": [",".join("run-%04d" % i for i in range(1998, 1979, -2))]}),
    ], director.calls

    director.calls.clear()
    lanes = tools.list_tasks(node="fixture", active_only=True, limit=1)["lanes"]
    assert [lane["intent_id"] for lane in lanes] == ["intent-0001"], lanes
    assert director.calls == [
        ("intents", {"limit": ["1"], "order": ["latest_job"], "active": ["1"], "node": ["fixture"]}),
    ], director.calls
    lanes = tools.list_tasks(active_only=True, limit=20)["lanes"]
    assert [lane["intent_id"] for lane in lanes] == ["intent-0001", "intent-0000"], lanes
    assert all(lane["state"] not in mcp.ENDED for lane in lanes)
    print("ok   list_tasks: 2,000 jobs, %.1f ms, %d wire bytes, active filter" % (elapsed * 1000, size))
