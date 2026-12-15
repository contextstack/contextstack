"""Poll, inspect, and execute one-use hosted land requests on the node.

The optional node policy/land-retry.json lists exact check rule messages in
known_flaky and maps timeout-eligible rule messages to standalone argv in
isolated_checks. Both default to empty.
"""
import fcntl
import json
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import _lanes as lanes
from _director_client import DirectorUnreachable
from _land_record import FAIL_RULE as FAILURE, _body, _now, post_land_record
from _node_control import write_json
from _lane_policy import lane_changed_names, refuse_agent_configs

FAILURE_OUTPUT_END = "check: FAIL output kept: "
PROGRESS_INTERVAL = 15
OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
TERMINAL = {"denied", "expired", "landed", "red", "refused", "succeeded", "failed", "interrupted"}


def inspect(repo, lane):
    cfg = lanes.repo_config(repo)
    lanes.check_lane(cfg, lane)
    main = cfg["path"]
    branch = "refs/heads/lane/" + lane
    git_out = lanes.workspace_out
    commit = git_out(main, "rev-parse", "--verify", branch + "^{commit}")
    base = git_out(main, "rev-parse", "--verify", "refs/heads/" + cfg["branch"] + "^{commit}")
    if git_out(main, "rev-parse", "HEAD") != base:
        raise lanes.LaneError("main checkout is on a different branch")
    names = lane_changed_names(git_out, main, commit)
    tracing = any(p.casefold().split("/", 1)[0] == "tracing" for p in names)
    protected = False
    hooks = lanes.git(main, "config", "--get", "core.hooksPath").stdout.strip()
    try:
        refuse_agent_configs(main, names, git_out, lanes.LaneError, lanes.repos_file(),
                             branch=commit, hooks_paths=(hooks,))
    except lanes.LaneError:
        protected = True
    diff_stat = git_out(main, "diff", "--shortstat", "--no-ext-diff", base + "..." + commit)
    return {"commit": commit, "base": base, "protected": protected, "tracing": tracing,
            "diff_stat": diff_stat, "land_check": cfg["land_check"]}


def retry_rule(result, flaky, isolated_pass):
    """Require a restored main and a single identified failing check rule."""
    if result.get("status") != "red" or result.get("stage") not in ("gate", "commit") or not result.get("main_unchanged"):
        return False
    rules = [line.removeprefix(FAILURE) for line in result.get("failed", []) if line.startswith(FAILURE)]
    if len(rules) != 1:
        return False
    rule = rules[0]
    if rule in flaky:
        return True
    output = result.get("output_tail", "").splitlines()
    # The check prints each failed rule's captured output between these markers.
    for index, line in enumerate(output):
        if line != FAILURE + rule:
            continue
        for end in range(index + 1, len(output)):
            if output[end].startswith(FAILURE_OUTPUT_END):
                rule_output = "\n".join(output[index + 1:end])
                return bool(re.search(r"\b(?:TimeoutExpired|timed out)\b", rule_output, re.I)
                            and isolated_pass(rule))
            if output[end].startswith(FAILURE):
                break
    return False


def isolated_pass(rule, configs, row):
    """An owner-supplied standalone check for this rule, run from the pinned lane."""
    argv = configs.get(rule)
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
        return False
    try:
        cfg = lanes.repo_config(row["repo"])
        lane = row["lane"]
        cwd = lanes.lane_path(cfg, lane)
        candidate = inspect(row["repo"], lane)
        if any(candidate[key] != row[key] for key in ("commit", "base")):
            return False
        if lanes.lane_out(cfg["path"], lane, cwd, "status", "--porcelain"):
            return False
        return subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=120,
                              env=lanes.clean_env()).returncode == 0
    except (OSError, ValueError, subprocess.TimeoutExpired, lanes.LaneError):
        return False


def _run_land(argv, report_progress):
    if report_progress is None:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    with tempfile.TemporaryDirectory(prefix="cs-land-progress-") as tmp:
        directory = Path(tmp)
        argv.extend(["--request-progress-dir", tmp])
        last = time.monotonic()
        step = None
        failed = 0
        pending = b""
        with (directory / "steps").open("w+") as steps, (directory / "gate").open("w+b") as gate:
            with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as proc:
                while True:
                    try:
                        stdout, stderr = proc.communicate(timeout=0.2)
                        done = subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
                    except subprocess.TimeoutExpired:
                        done = None
                    next_steps = steps.read().splitlines()
                    lines = (pending + gate.read()).split(b"\n")
                    pending = lines.pop()
                    failed += sum(line.startswith(FAILURE.encode()) for line in lines)
                    for step in next_steps:
                        last = time.monotonic()
                        report_progress(step, failed if step in ("gate", "commit") else 0)
                    now = time.monotonic()
                    if step and done is None and now - last >= PROGRESS_INTERVAL:
                        last = now
                        report_progress(step, failed)
                    if done:
                        return done


def land(code, row, report_progress=None):
    if not all(OID.fullmatch(row.get(key, "")) for key in ("commit", "base")):
        return {"status": "refused", "reason": "the request has no valid commit pin"}
    argv = [sys.executable, "-I", str(code / "scripts/cs"), "land", row["repo"], row["lane"],
            "--json", "--request-pin", row["commit"], row["base"]]
    if row.get("land_check"):
        argv.extend(["--request-land-check", row["land_check"]])
    if row.get("decided_by"):
        argv.append("--request-owner")
        if row["protected"]:
            argv.append("--allow-agent-config")
    try:
        done = _run_land(argv, report_progress)
        value = json.loads(done.stdout)
        if not isinstance(value, dict) or (done.returncode == 0) != (value.get("status") == "landed"):
            raise ValueError("unexpected cs land result")
        return value
    except (OSError, ValueError):
        return {"status": "refused", "reason": "cs land did not return a valid result"}


def execute(client, code, row, receipt_path, policy):
    receipt = {"row": row, "attempts": []}
    started = time.monotonic()
    prefix = "land-requests/" + row["id"]

    def progress(step, failed):
        try:
            client.call("POST", prefix + "/progress", {
                "claim_revision": row["claim_revision"],
                "progress": {"step": step, "elapsed_s": time.monotonic() - started, "rules_failed": failed},
            }, timeout=3)
        except DirectorUnreachable:
            pass  # Progress is best-effort. The receipt and outcome still settle the claim.

    for attempt in range(2):
        receipt["in_flight"] = True
        write_json(receipt_path, receipt)
        result = land(code, row, progress)
        if not attempt and result.get("status") == "refused" and result.get("busy") is True:
            receipt.update(in_flight=False, busy=True)
            write_json(receipt_path, receipt)
            break
        result.update(repo=row["repo"], lane=row["lane"])
        landed = _body(result, landed_by="hosted-lead", landed_at=_now())
        receipt["attempts"].append(landed)
        receipt["in_flight"] = False
        write_json(receipt_path, receipt)
        if attempt or not retry_rule(result, policy.get("known_flaky", []),
                                     lambda rule: isolated_pass(rule, policy.get("isolated_checks", {}), row)):
            break
    settle(client, receipt_path, receipt)


def record_attempts(client, receipt):
    row, attempts = receipt["row"], receipt["attempts"]
    if receipt.get("busy"):
        return {"status": "busy", "claim_revision": row["claim_revision"]}
    for number, attempt in enumerate(attempts, 1):
        status, detail = post_land_record(client, row["target_run_id"], attempt,
                                          "%s:%d" % (row["id"], number), raise_errors=True)
        if status == "error":
            raise ValueError(detail)
    status = ("interrupted" if receipt["in_flight"] else
              "succeeded" if attempts[-1]["state"] == "landed" else "failed")
    outcome = {"status": status, "attempts": attempts, "claim_revision": row["claim_revision"]}
    if "claim_id" in row:
        outcome["claim_id"] = row["claim_id"]
    return outcome


def terminal_reason(row):
    for value in (row.get("stage"), row.get("status"), (row.get("outcome") or {}).get("status")):
        if value in TERMINAL:
            return value


def retire(path, reason):
    # Under the request lock, leave evidence before removing the replay intent.
    write_json(path.with_suffix(".retired"), {"id": path.stem, "at": _now(), "reason": reason})
    path.unlink()


def resolve_refusal(client, path, error, *, protect=False):
    if error.status == 409:
        # Conflict alone doesn't distinguish a finished request from a live claim.
        try:
            row = client.call("GET", "land-requests/" + path.stem)
        except DirectorUnreachable as lookup:
            error = lookup
        else:
            reason = terminal_reason(row)
            if reason:
                retire(path, reason)
                return
            if not protect and row.get("status") == "needs_owner":
                path.unlink()  # A later approval needs a fresh inspection.
                return
    if error.status == 404 and not protect:
        retire(path, "HTTP 404")
        return
    raise error


def settle(client, path, receipt):
    # A missing run or conflicting record says nothing about the request.
    outcome = record_attempts(client, receipt)
    try:
        client.call("POST", "land-requests/" + receipt["row"]["id"] + "/outcome", outcome)
    except DirectorUnreachable as error:
        # A child may have committed even if it never returned a result.
        protect = receipt["in_flight"] or any(a["state"] == "landed" for a in receipt["attempts"])
        resolve_refusal(client, path, error, protect=protect)
    else:
        path.unlink()


def claim_and_execute(client, code, path, intent, policy):
    try:
        row = client.call("POST", "land-requests/" + intent["id"] + "/claim", intent["claim"])
    except DirectorUnreachable as error:
        resolve_refusal(client, path, error)
        return
    reason = terminal_reason(row)
    if reason:
        retire(path, reason)
        return
    # Git checks the pinned base and rejects an empty merge before running the gate.
    execute(client, code, row, path, policy)


def retry_policy(config):
    try:
        policy = json.loads((config / "policy/land-retry.json").read_text())
    except (OSError, ValueError):
        policy = {}
    if not isinstance(policy, dict):
        policy = {}
    flaky = policy.get("known_flaky")
    commands = policy.get("isolated_checks")
    return {"known_flaky": flaky if isinstance(flaky, list) else [],
            "isolated_checks": commands if isinstance(commands, dict) else {}}


def advance(client, code, directory, request_id, policy, *, row=None, inspect_only=False):
    """Serialize receipt handling between the listener and foreground commands."""
    prefix = "land-requests/" + request_id
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep the lock inode stable while other processes may have it open.
    with (directory / (request_id + ".lock")).open("a") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return row
        path = directory / (request_id + ".json")
        if path.with_suffix(".retired").exists():
            path.unlink(missing_ok=True)
            return None
        if path.exists():
            if not inspect_only:
                receipt = json.loads(path.read_text())
                if "claim" in receipt:
                    claim_and_execute(client, code, path, receipt, policy)
                else:
                    settle(client, path, receipt)
            return None
        if row is None:
            row = client.call("GET", prefix)
        if row["status"] == "pending":
            try:
                evidence = inspect(row["repo"], row["lane"])
            except (lanes.LaneError, ValueError, OSError):
                return client.call("POST", prefix + "/unavailable", {})
            row = client.call("POST", prefix + "/inspect", evidence)
        if not inspect_only and row["status"] == "approved" and not row.get("claimed_at"):
            observed = {}
            if row.get("job_id") or (row.get("land_check") and not row.get("decided_by")):
                try:
                    observed = inspect(row["repo"], row["lane"])
                except (lanes.LaneError, ValueError, OSError):
                    pass  # The node can no longer verify the approved pin.
            observed["claim_id"] = uuid.uuid4().hex
            intent = {"id": request_id, "claim": observed}
            write_json(path, intent)
            claim_and_execute(client, code, path, intent, policy)
            return None
        return row


def poll(client, state, code, config):
    directory = state / "node/land-requests"
    policy = retry_policy(config)

    def poll_one(request_id=None, *, row=None):
        try:
            if request_id is None:
                request_id = row["id"]
                if row["status"] not in ("pending", "approved") or row.get("claimed_at"):
                    return
            advance(client, code, directory, request_id, policy, row=row)
        except Exception as error:
            detail = type(error).__name__
            if isinstance(error, DirectorUnreachable):
                if error.status is None or error.status >= 500:
                    raise
                detail = "HTTP %s" % error.status
            print(json.dumps({"ts": _now(), "event": "error", "what": "land request",
                              "id": request_id, "detail": detail}), file=sys.stderr, flush=True)

    for path in sorted(directory.glob("act_*.json")):
        poll_one(path.stem)
    for row in client.call("GET", "land-requests").get("land_requests", []):
        poll_one(row=row)


def request_cli(client, args, state, code, config):
    body = {"repo": args.repo, "lane": args.lane}
    if args.job is not None:
        body["job_id"] = args.job
    row = client.call("POST", "land-requests", body)
    request_id = row["id"]
    prefix = "land-requests/" + request_id
    directory = state / "node/land-requests"
    policy = retry_policy(config)
    announced = None
    while True:
        try:
            updated = advance(client, code, directory, request_id, policy, inspect_only=args.no_wait)
            row = updated if updated and "stage" in updated else client.call("GET", prefix)
        except DirectorUnreachable as error:
            if error.status == 409:
                row = client.call("GET", prefix)
            else:
                raise ValueError(f"land request {request_id}: {error}. Rerun cs land to resume.") from error
        stage = row["stage"]
        if stage not in ("pinning", "waiting_on_owner", "approved", "landing") or args.no_wait:
            if args.json:
                print(json.dumps(row, sort_keys=True))
            else:
                print(request_status(row))
            return 0 if stage in ("landed", "pinning", "waiting_on_owner", "approved", "landing") else 2
        if stage != announced:
            print(request_status(row), file=sys.stderr, flush=True)
            announced = stage
        time.sleep(1)


def request_status(row):
    stage = row["stage"]
    message = f"land request {row['id']} for {row['repo']}/{row['lane']}: {stage.replace('_', ' ')}"
    if stage in ("pinning", "waiting_on_owner"):
        job = row.get("job_id")
        page = f" under Lanes, job {job}" if job else " under Lanes"
        return message + f". Approve in the ContextStack client{page} once pinned."
    reason = (row.get("outcome") or {}).get("reason") or row.get("review_reason")
    return message + (f". {reason}" if reason and stage not in ("landed", "approved", "landing") else "")
