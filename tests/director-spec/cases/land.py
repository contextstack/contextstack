"""Land records: the node reports landing; clients read land and land_state (CLIENT-API.md §6.4)."""
from harness.client import new_key
from harness.node2 import land_body
from harness.run import case

# Reuse the client work helpers.
from cases.client import accept, finish, refused, submitted, owner


def revision(record):
    return record.get("revision")


C = "client"


@case(C, "land", "node-land-request")
def node_land_request(ctx):
    exercise_requests(ctx, ("deny", "approve"))


@case(C, "land", "node-land-refused-retry")
def node_land_refused_retry(ctx):
    exercise_requests(ctx, ("refused", "red"))


@case(C, "land", "node-land-interrupted-retry")
def node_land_interrupted_retry(ctx):
    exercise_requests(ctx, ("interrupted", "moved", "recorded", "partial", "late"))


def exercise_requests(ctx, lanes):
    n, other, c = ctx.node2(), ctx.node2("other"), owner(ctx)
    for lane in lanes:
        decision = "deny" if lane == "deny" else "approve"
        repo = "fixture"
        body = {"repo": repo, "lane": lane}
        got = submitted(ctx, c, n, meta=body)
        job = got["jobs"][0]["job_id"]
        accept(ctx, n, job)
        run = finish(ctx, n, job, run_id=f"{ctx.serial_tag()}-{lane}",
                     row_fields={"verdict": "pass", "lane": {**body, "path": lane,
                                 "branch": "lane/" + lane, "base": "main", "dirty_at_start": False}})["envelope"]["run_id"]
        selected = dict(body, job_id=job)
        refused(ctx, other.call("POST", "land-requests", body=body),
                404, "land_lane_not_found", "implicit lookup stays on the authenticated node")
        refused(ctx, other.call("POST", "land-requests", body=selected),
                404, "land_lane_not_found", "another node cannot select this job")
        created = n.call("POST", "land-requests", body=body)
        ctx.expect(created.status == 200 and created.json["stage"] == "pinning"
                   and created.json["target_run_id"] == run, "node selects its own finished run", created)
        row = created.json
        path = "land-requests/" + row["id"]
        ctx.expect(n.call("POST", "land-requests", body=selected).json["id"] == row["id"],
                   "explicit job resumes the same request")
        refused(ctx, other.call("GET", path), 404, "land_lane_not_found", "another node cannot read this request")
        evidence = {"commit": "1" * 40, "base": "2" * 40, "protected": False,
                    "tracing": False, "land_check": "host", "diff_stat": "1 file changed"}
        pinned = n.call("POST", path + "/inspect", body=evidence)
        ctx.expect(pinned.status == 200 and pinned.json["status"] == "needs_owner",
                   "node request requires owner confirmation", pinned)
        claim_body = dict(evidence, claim_id="node-claim")
        refused(ctx, n.call("POST", path + "/claim", body=claim_body), 409, "conflict", "waiting for owner")
        decided = c.call("POST", f"action-approvals/{row['id']}/decide",
                         body={"decision": decision, "revision": pinned.json["revision"]})
        ctx.expect(decided.status == 200, "owner decides the request", decided)
        if decision == "deny":
            refused(ctx, n.call("POST", path + "/claim", body=claim_body), 409, "conflict", "owner denied")
            replay = n.call("POST", "land-requests", body=selected)
            ctx.expect(replay.json["stage"] == "denied" and replay.json["id"] == row["id"],
                       "resubmission preserves denial", replay)
            ctx.expect(c.call("GET", "runs/" + run).json.get("land") is None, "denial has no land record")
            continue
        claim = n.call("POST", path + "/claim", body=claim_body)
        ctx.expect(claim.status == 200, "approved node claim", claim)
        landed = dict(land_body("landed", commit="3" * 40), **body)
        if lane != "approve":
            retry_after_outcome(ctx, n, c, selected, run, path, evidence, claim.json, landed)
            continue
        key = row["id"] + ":1"
        first = n.land(run, landed, key)
        ctx.expect(first.status == 201, "canonical land record created", first)
        outcome = {"status": "succeeded", "attempts": [landed], "claim_id": "node-claim",
                   "claim_revision": claim.json["claim_revision"]}
        settled = n.call("POST", path + "/outcome", body=outcome)
        ctx.expect(settled.status == 200, "outcome saved", settled)
        retried = n.land(run, landed, key)
        ctx.expect(retried.status == 200 and retried.json["land_id"] == first.json["land_id"],
                   "land replay retains its record", retried)
        replay = n.call("POST", path + "/outcome", body=outcome)
        ctx.expect(replay.status == 200 and replay.json["revision"] == settled.json["revision"],
                   "outcome replay retains its revision", replay)
        observed = n.call("GET", path)
        ctx.expect(observed.status == 200 and observed.json["stage"] == "landed", "node sees outcome", observed)
        resumed = n.call("POST", "land-requests", body=selected)
        ctx.expect(resumed.json["id"] == row["id"] and resumed.json["stage"] == "landed",
                   "resubmitting a landed run returns its settled request", resumed)
        canonical = c.call("GET", "runs/" + run).json["land"]
        ctx.expect(canonical["land_id"] == first.json["land_id"] and canonical["attempts"] == [],
                   "only one land record", canonical)


def retry_after_outcome(ctx, n, c, selected, run, path, evidence, claim, landed):
    lane = selected["lane"]
    ctx.expect(n.call("POST", "land-requests", body=selected).json["id"] == claim["id"],
               "an unsettled claim is still active")
    attempts = []
    if lane in ("refused", "red", "partial"):
        attempt = land_body("refused" if lane == "refused" else "failed", repo=selected["repo"], lane=lane)
        attempts.append(attempt)
        ctx.expect(n.land(run, attempt, claim["id"] + ":1").status == 201, "record attempt")
    if lane == "recorded":
        ctx.expect(n.land(run, landed, claim["id"] + ":1").status == 201, "child recorded a land")
    outcome = {"status": "failed" if lane in ("refused", "red") else "interrupted",
               "attempts": attempts, "claim_revision": claim["claim_revision"], "claim_id": "node-claim"}
    result = n.call("POST", path + "/outcome", body=outcome)
    ctx.expect(result.status == 200, "settle the original claim", result)
    retry = n.call("POST", "land-requests", body=selected)
    if lane == "recorded":
        refused(ctx, retry, 409, "conflict", "a landed run cannot be retried")
        return
    if lane in ("red", "partial"):
        ctx.expect(retry.json["id"] == claim["id"] and retry.json["stage"] == ("red" if lane == "red" else "refused"),
                   "red and interrupted second attempts preserve their result", retry)
        return
    new_id = retry.json["id"]
    ctx.expect(new_id != claim["id"] and retry.json["stage"] == "pinning", "fresh inspection required", retry)
    new_path = "land-requests/" + new_id
    refused(ctx, n.call("POST", path + "/claim", body=dict(evidence, claim_id="node-claim")),
            409, "conflict", "old approval consumed")
    refused(ctx, n.call("POST", path + "/outcome", body=dict(outcome, status="succeeded", attempts=[landed])),
            409, "conflict", "late success cannot replace settled outcome")
    if lane == "moved":
        changed = n.call("POST", new_path + "/inspect", body=dict(evidence, base=landed["commit"]))
        ctx.expect(changed.json["status"] == "expired", "child may have committed without reporting", changed)
        ctx.expect(changed.json["outcome"]["reason"] ==
                   "The earlier land was interrupted and main has moved since. Check whether it committed. "
                   "If it did not, make a new lane commit and try again.",
                   "explain how to recover after main moved", changed)
        return
    pinned = n.call("POST", new_path + "/inspect", body=evidence)
    ctx.expect(pinned.json["status"] == "needs_owner", "same pin requires fresh approval", pinned)
    new_claim = dict(evidence, claim_id="retry")
    refused(ctx, n.call("POST", new_path + "/claim", body=new_claim), 409, "conflict", "no approval yet")
    approved = c.call("POST", f"action-approvals/{new_id}/decide",
                      body={"decision": "approve", "revision": pinned.json["revision"]})
    ctx.expect(approved.status == 200, "owner approves the retry", approved)
    if lane == "late":
        ctx.expect(n.land(run, landed, claim["id"] + ":1").status == 201, "child reports after reapproval")
        refused(ctx, n.call("POST", new_path + "/claim", body=new_claim),
                409, "conflict", "landed record blocks a new claim")
        return
    claimed = n.call("POST", new_path + "/claim", body=new_claim)
    ctx.expect(claimed.status == 200, "fresh claim succeeds", claimed)
    refused(ctx, n.call("POST", new_path + "/claim", body=dict(new_claim, claim_id="another")),
            409, "conflict", "cannot claim twice")


def ready_run(ctx):
    n = ctx.node2()
    c = owner(ctx)
    got = submitted(ctx, c, n)
    job_id = got["jobs"][0]["job_id"]
    accept(ctx, n, job_id)
    run_id = finish(ctx, n, job_id)["envelope"]["run_id"]
    return n, c, got, job_id, run_id


@case(C, "land", "land-record")
def land_record(ctx):
    """Record a landing; replay; green then red and green then green are 409; red then green replaces it."""
    n, c, got, job_id, run_id = ready_run(ctx)
    intent_id = got["intent"]["intent_id"]
    key = new_key("land")
    coverage = {"covered": ["probe-a"], "uncovered": ["probe-b"]}
    body = land_body("landed", commit="cafebabe", host_probe_coverage=coverage)
    s = c.stream()
    try:
        s.until(lambda name, _d: name == "hello")
        a = n.land(run_id, body, key)
        ctx.expect(a.status == 201 and a.json["state"] == "landed" and a.json["run_id"] == run_id, "landed", a)
        r = a.json
        ctx.expect(r["commit"] == "cafebabe" and r.get("attempts") == [] and isinstance(r["land_id"], str)
                   and isinstance(revision(r), int), "the record", r)
        run = c.call("GET", "runs/" + run_id).json
        job = c.call("GET", "jobs/" + job_id).json
        ctx.expect((run.get("land") or {}).get("land_id") == r["land_id"], "run carries land", run)
        ctx.expect((run.get("land") or {}).get("attempts") == [], "run land has no earlier attempt", run)
        ctx.expect(job.get("land_state") == "landed" and (job.get("land") or {}).get("state") == "landed", "job", job)
        for land in (r, run.get("land") or {}, job.get("land") or {}):
            ctx.expect(land.get("host_probe_coverage") == coverage, "land carries host probe coverage", land)
        view = c.call("GET", "intents/" + intent_id).json
        j = next(j for j in view["jobs"] if j["job_id"] == job_id)
        ctx.expect(j.get("land_state") == "landed", "intent bundle job", j)
        ev, _ = s.until(lambda name, d: name == "run.land" and d.get("run_id") == run_id, timeout=5)
        ctx.expect(ev is not None and (ev[1].get("land") or {}).get("land_id") == r["land_id"], "run.land", ev)
        replay = n.land(run_id, body, key)
        ctx.expect(replay.status == 200 and replay.headers.get("idempotent-replayed") == "true", "replay", replay)
        conflict = n.land(run_id, land_body("failed", reason="other"), new_key("land2"))
        refused(ctx, conflict, 409, "already_landed", "green then red")
        again = n.land(run_id, land_body("landed", commit="feedface"), new_key("land3"))
        refused(ctx, again, 409, "already_landed", "green then green")
    finally:
        s.close()

    n2 = ctx.node2("f")
    c2 = owner(ctx)
    got2 = submitted(ctx, c2, n2)
    job2 = got2["jobs"][0]["job_id"]
    accept(ctx, n2, job2)
    run2 = finish(ctx, n2, job2, run_id="%s-fail" % ctx.serial_tag())["envelope"]["run_id"]
    s2 = c2.stream()
    try:
        s2.until(lambda name, _d: name == "hello")
        fail_key = new_key("lf")
        failed_body = land_body("failed", reason="regressions failed", host_probe_coverage=coverage)
        f = n2.land(run2, failed_body, fail_key)
        ctx.expect(f.status == 201 and f.json["state"] == "failed" and f.json.get("attempts") == [], "failed", f)
        ev_f, _ = s2.until(
            lambda name, d: name == "run.land" and (d.get("land") or {}).get("state") == "failed", timeout=5)
        ctx.expect(ev_f is not None and (ev_f[1].get("land") or {}).get("land_id") == f.json["land_id"],
                   "run.land for the failure", ev_f)
        ok_key = new_key("lg")
        landed_body = land_body("landed", commit="cafebabe")
        g = n2.land(run2, landed_body, ok_key)
        ctx.expect(g.status == 201 and g.json["state"] == "landed" and g.json["land_id"] != f.json["land_id"],
                   "landed after failed", g)
        ctx.expect("host_probe_coverage" not in g.json, "coverage belongs to the original attempt", g)
        attempt = g.json.get("attempts") or []
        ctx.expect(len(attempt) == 1 and attempt[0].get("state") == "failed"
                   and attempt[0].get("reason") == "regressions failed"
                   and attempt[0].get("land_id") == f.json["land_id"]
                   and attempt[0].get("time") == f.json["landed_at"], "one earlier attempt", g.json)
        run = c2.call("GET", "runs/" + run2).json
        ctx.expect((run.get("land") or {}).get("state") == "landed"
                   and (run.get("land") or {}).get("land_id") == g.json["land_id"]
                   and (run.get("land") or {}).get("attempts") == attempt, "run ends landed", run)
        job = c2.call("GET", "jobs/" + job2).json
        ctx.expect(job.get("land_state") == "landed" and (job.get("land") or {}).get("attempts") == attempt,
                   "job ends landed", job)
        ev_g, _ = s2.until(
            lambda name, d: name == "run.land" and (d.get("land") or {}).get("land_id") == g.json["land_id"],
            timeout=5)
        ctx.expect(ev_g is not None and (ev_g[1].get("land") or {}).get("attempts") == attempt,
                   "run.land for the landing", ev_g)
        replay_fail = n2.land(run2, failed_body, fail_key)
        ctx.expect(replay_fail.status == 200 and replay_fail.headers.get("idempotent-replayed") == "true"
                   and replay_fail.json["state"] == "failed" and replay_fail.json["land_id"] == f.json["land_id"]
                   and replay_fail.json.get("attempts") == []
                   and replay_fail.json.get("host_probe_coverage") == coverage,
                   "failed key still answers the original record", replay_fail)
        replay_ok = n2.land(run2, landed_body, ok_key)
        ctx.expect(replay_ok.status == 200 and replay_ok.headers.get("idempotent-replayed") == "true"
                   and replay_ok.json["state"] == "landed" and replay_ok.json.get("attempts") == attempt,
                   "landed key replays the replacement", replay_ok)
    finally:
        s2.close()


@case(C, "land", "land-wrong-node")
def land_wrong_node(ctx):
    """Another node cannot record a land for a run it does not own."""
    n, _, _, job_id, run_id = ready_run(ctx)
    other = ctx.node2("b")
    refused(ctx, other.land(run_id, land_body("landed"), new_key("x")), 404, "not_found", "wrong node")


@case(C, "land", "land-idempotency-required")
def land_idempotency_required(ctx):
    """Land requires Idempotency-Key."""
    n, _, _, _job_id, run_id = ready_run(ctx)
    h = n.headers()
    refused(ctx, n.call("POST", "runs/%s/land" % run_id, body=land_body("landed"), headers=h), 428,
            "idempotency_key_required", "missing key")
