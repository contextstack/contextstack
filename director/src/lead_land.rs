//! Hosted land requests. The node inspects and executes a pinned local candidate.

use crate::access::Client;
use crate::action_approvals::{
    LAND_TIMED_OUT, land_cutoffs, record, record_outcome, reply, touch_conversations,
};
use crate::server::{Call, Reply, State, internal, json, refusal};
use crate::store::{Record, ScopedConnection, touch, write_tx};
use crate::util::{now_utc, ulid};
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};

fn text<'a>(body: &'a Value, name: &str) -> &'a str {
    body[name].as_str().unwrap_or_default()
}

fn slug(s: &str) -> bool {
    s.len() <= 63
        && s.as_bytes().first().is_some_and(u8::is_ascii_alphanumeric)
        && !s.contains("..")
        && s.bytes()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || b"-_.".contains(&c))
}

fn oid(s: &str) -> bool {
    matches!(s.len(), 40 | 64) && s.bytes().all(|c| c.is_ascii_hexdigit())
}

fn bad(message: &str) -> Reply {
    refusal(422, "invalid_request", message, Value::Null)
}

fn missing() -> Reply {
    refusal(
        404,
        "land_lane_not_found",
        "no eligible finished lane for this land request",
        Value::Null,
    )
}

fn conflict() -> Reply {
    refusal(
        409,
        "conflict",
        "the land request is no longer in the required state",
        Value::Null,
    )
}

// A projectless conversation may use lanes it started. An ambiguous repo/lane
// shared by projects on the same node is never eligible for hosted landing.
const TARGET: &str = "
    SELECT j.node_id,j.run_id FROM (SELECT * FROM conversations WHERE +org_id = :org_id) c
    JOIN (SELECT * FROM intents WHERE +org_id = :org_id) i ON c.node=i.node
    JOIN (SELECT rowid,* FROM jobs WHERE +org_id = :org_id) j ON j.intent_id=i.intent_id
    JOIN (SELECT * FROM runs WHERE +org_id = :org_id) r ON r.run_id=j.run_id AND r.node_id=j.node_id
    WHERE c.conversation_id=?1 AND c.lead=1 AND c.archived_at IS NULL
      AND ((c.project_id IS NOT NULL AND c.project_id=i.project_id)
           OR (c.project_id IS NULL AND i.project_id IS NULL AND i.lead_conversation_id=c.conversation_id))
      AND json_extract(i.meta,'$.repo')=?2 AND json_extract(i.meta,'$.lane')=?3
      AND COALESCE(json_extract(i.meta,'$.repo_read_only'),'false')='false'
      AND COALESCE(json_extract(i.meta,'$.agent'),'') NOT IN ('gate','reviewer')
      AND j.state='done'
      AND json_extract(r.row_line,'$.lane.repo')=?2 AND json_extract(r.row_line,'$.lane.lane')=?3
      AND NOT EXISTS (SELECT 1 FROM intents other WHERE +org_id = :org_id AND other.node=i.node
          AND json_extract(other.meta,'$.repo')=?2 AND json_extract(other.meta,'$.lane')=?3
          AND COALESCE(json_extract(other.meta,'$.repo_read_only'),'false')='false'
          AND (other.project_id IS NOT i.project_id OR
               (i.project_id IS NULL AND other.lead_conversation_id IS NOT i.lead_conversation_id
                 AND COALESCE(json_extract(other.meta,'$.agent'),'') NOT IN ('gate','reviewer'))))
    ORDER BY j.rowid DESC LIMIT 1";

fn target(
    db: &ScopedConnection,
    conversation: &str,
    repo: &str,
    lane: &str,
) -> rusqlite::Result<Option<(i64, String)>> {
    db.query_row(TARGET, params![conversation, repo, lane], |r| {
        Ok((r.get(0)?, r.get(1)?))
    })
    .optional()
}

pub fn request(state: &State, call: &Call, client: &Client, conversation: &str) -> Reply {
    let body: Value = serde_json::from_slice(&call.body).unwrap_or_default();
    let (repo, lane) = (text(&body, "repo"), text(&body, "lane"));
    if !slug(repo) || !slug(lane) || body.as_object().is_none_or(|m| m.len() != 2) {
        return bad("supply a repo and lane");
    }
    let mut db = state.store.db();
    let result = (|| -> rusqlite::Result<Reply> {
        crate::action_approvals::expire_land_requests(&db)?;
        let tx = write_tx(&mut db)?;
        if !crate::sponsorship::can_dispatch(&tx, conversation)? {
            return Ok(crate::sponsorship::ineligible());
        }
        let Some((node, run)) = target(&tx, conversation, repo, lane)? else {
            return Ok(missing());
        };
        // A repeated request is also how the lead checks its outcome.
        if let Some(id) = existing_lane_request(&tx, node, repo, lane, &run)? {
            let row = record(&tx, &id)?.unwrap_or_default();
            return Ok(if row["conversation_id"] == conversation {
                json(200, &with_stage(row))
            } else {
                conflict()
            });
        }
        let id = create(
            &tx,
            client.member_id(),
            (repo, lane, &run),
            Some((conversation, node)),
            None,
            client.kind == crate::access::Kind::Lead,
        )?;
        tx.commit()?;
        let row = record(&db, &id)?.unwrap_or_default();
        Ok(json(200, &with_stage(row)))
    })();
    result.unwrap_or_else(|e| internal(&e))
}

// Use the job/run association already supported by action approvals. The node is
// derived from the job for standalone requests.
const NODE_LANDS: &str = "
    FROM (SELECT rowid,* FROM action_approvals WHERE +org_id = :org_id) a
    JOIN (SELECT approval_id FROM land_requests WHERE +org_id = :org_id) l
      ON l.approval_id=a.id
    LEFT JOIN (SELECT job_id,node_id FROM jobs WHERE +org_id = :org_id) j ON j.job_id=a.job_id
    WHERE COALESCE(a.node_id,j.node_id)=?1";

fn existing_lane_request(
    db: &ScopedConnection,
    node: i64,
    repo: &str,
    lane: &str,
    run: &str,
) -> rusqlite::Result<Option<String>> {
    let [pending_cutoff, decision_cutoff] = land_cutoffs();
    db.query_row(
        &format!(
            "SELECT id {NODE_LANDS}
          AND json_extract(request,'$.repo')=?2 AND json_extract(request,'$.lane')=?3
          AND (status IN ('pending','needs_owner') OR (status='approved'
              AND (outcome IS NULL OR json_extract(outcome,'$.status') IN ('unknown','busy')
                   OR (json_extract(request,'$.target_run_id')=?4
                       AND json_extract(outcome,'$.status')='succeeded'))))
          AND NOT COALESCE({LAND_TIMED_OUT},0)
          ORDER BY a.rowid DESC LIMIT 1"
        ),
        params![node, repo, lane, run, pending_cutoff, decision_cutoff],
        |r| r.get(0),
    )
    .optional()
}

const JOB_LANES: &str = "
    FROM (SELECT rowid,* FROM jobs WHERE +org_id = :org_id) j
    JOIN (SELECT * FROM intents WHERE +org_id = :org_id) i ON i.intent_id=j.intent_id
    JOIN (SELECT * FROM runs WHERE +org_id = :org_id) r ON r.run_id=j.run_id AND r.node_id=j.node_id
    WHERE j.state='done'
      AND COALESCE(json_extract(i.meta,'$.repo_read_only'),'false')='false'
      AND COALESCE(json_extract(i.meta,'$.agent'),'') NOT IN ('gate','reviewer')
      AND json_extract(r.row_line,'$.lane.repo')=json_extract(i.meta,'$.repo')
      AND json_extract(r.row_line,'$.lane.lane')=json_extract(i.meta,'$.lane')";

const LATE_OUTCOME_WINDOW_SECONDS: i64 = 1_800;

const LATEST_JOB_REQUEST: &str =
    "SELECT a.id FROM (SELECT rowid,* FROM action_approvals WHERE +org_id = :org_id) a
     JOIN (SELECT approval_id FROM land_requests WHERE +org_id = :org_id) l ON l.approval_id=a.id
     WHERE a.job_id=?1 ORDER BY a.rowid DESC LIMIT 1";

fn create(
    db: &ScopedConnection,
    requester: &str,
    (repo, lane, run): (&str, &str, &str),
    conversation: Option<(&str, i64)>,
    job: Option<&str>,
    lead_requested: bool,
) -> rusqlite::Result<String> {
    let id = format!(
        "act_{}",
        ulid()
            .map_err(rusqlite::Error::InvalidParameterName)?
            .to_lowercase()
    );
    let mut request = json!({"kind":"land","repo":repo,"lane":lane,"target_run_id":run,
                            "reason":format!("Land {repo}/{lane} locally"),"argv":["cs","land",repo,lane]});
    if lead_requested {
        request["lead_requested"] = json!(true);
    }
    if job.is_some() {
        // The approvals table keys requests by job, run and JSON. A fresh
        // approval can pin the same commit and base as a terminal request.
        request["id"] = json!(id);
    }
    db.execute(
        "INSERT INTO action_approvals
             (org_id,id,conversation_id,node_id,job_id,run_id,request,created_at,assigned_member_id)
         VALUES (:org_id,?1,?2,?3,?4,?5,?6,?7,:member_id)",
        params![
            id,
            conversation.map(|(id, _)| id),
            conversation.map(|(_, node)| node),
            job,
            job.map(|_| run),
            request.to_string(),
            now_utc()
        ],
    )?;
    db.execute(
        "INSERT INTO land_requests (org_id,approval_id,requested_by_member_id) VALUES (:org_id,?1,?2)",
        params![id, requester],
    )?;
    touch(db, Record::ActionApproval, &id)?;
    Ok(id)
}

pub(crate) fn standalone_visible(
    db: &ScopedConnection,
    client: &Client,
    id: &str,
) -> rusqlite::Result<bool> {
    if client.kind == crate::access::Kind::Lead {
        let job =
            standalone_record(db, id)?.and_then(|row| row["job_id"].as_str().map(str::to_owned));
        return job.map_or(Ok(false), |job| {
            crate::lead::visible(db, client, Record::Job, &job)
        });
    }
    db.prepare(
        "SELECT 1 FROM (SELECT id,job_id FROM action_approvals WHERE +org_id = :org_id) a
         JOIN (SELECT approval_id FROM land_requests WHERE +org_id = :org_id) l ON l.approval_id=a.id
         JOIN (SELECT job_id,responsible_member_id FROM jobs WHERE +org_id = :org_id) j ON j.job_id=a.job_id
         WHERE id=?1 AND (?2 OR COALESCE(j.responsible_member_id,:member_id)=?3)",
    )?.exists(params![id, client.member.scope.role == Some(crate::access::Role::Owner), client.member_id()])
}

pub(crate) fn standalone_record(
    db: &ScopedConnection,
    id: &str,
) -> rusqlite::Result<Option<Value>> {
    if !db
        .prepare("SELECT 1 FROM land_requests WHERE +org_id = :org_id AND approval_id=?1")?
        .exists([id])?
    {
        return Ok(None);
    }
    Ok(record(db, id)?.filter(|row| row["job_id"].is_string()))
}

pub(crate) fn job_intent(db: &ScopedConnection, job: &str) -> rusqlite::Result<Option<String>> {
    Ok(db
        .query_row(
            "SELECT intent_id FROM jobs WHERE +org_id = :org_id AND job_id=?1",
            [job],
            |row| row.get::<_, Option<String>>(0),
        )
        .optional()?
        .flatten())
}

pub(crate) fn add_actions(
    db: &ScopedConnection,
    client: &Client,
    row: &mut Value,
) -> rusqlite::Result<()> {
    use crate::policy::{Capability, land_action_allowed};
    let job = text(row, "job_id");
    let red = stage(row) == "red" && !job.is_empty();
    let retry = red
        && land_action_allowed(db, client, row, Capability::Land)?
        && matches!(job_land(db, job)?, JobLand::Ready { run, .. } if row["target_run_id"] == run);
    let send_back = red
        && land_action_allowed(db, client, row, Capability::StartWork)?
        && current_send_back(db, row)?
        && crate::work::additional_job_block(db, &job_intent(db, job)?.unwrap_or_default())?
            .is_none();
    row["actions"]["retry"] = json!(retry);
    row["actions"]["send_back"] = json!(send_back);
    Ok(())
}

fn standalone_reply(db: &ScopedConnection, client: &Client, id: &str) -> rusqlite::Result<Reply> {
    if !standalone_visible(db, client, id)? {
        return Ok(missing());
    }
    let mut row = record(db, id)?.unwrap_or_default();
    row["conversation_id"] = Value::Null;
    add_actions(db, client, &mut row)?;
    Ok(json(200, &with_stage(row)))
}

pub(crate) fn with_stage(mut row: Value) -> Value {
    row["stage"] = json!(stage(&row));
    row["progress"] = row["progress"].clone();
    if row["outcome"]["status"] == "interrupted" && row["outcome"]["reason"].is_null() {
        row["outcome"]["reason"] =
            json!("The node was interrupted before recording a final landing result.");
    }
    row
}

pub fn detail(state: &State, client: &Client, id: &str) -> Reply {
    let db = state.store.db();
    (|| {
        crate::action_approvals::expire_land_requests(&db)?;
        standalone_reply(&db, client, id)
    })()
    .unwrap_or_else(|e| internal(&e))
}

pub fn request_job(state: &State, call: &Call, client: &Client, job: &str) -> Reply {
    request_job_land(state, call, client, job, None)
}

pub fn retry(state: &State, call: &Call, client: &Client, id: &str) -> Reply {
    let key = match crate::work::key(call) {
        Ok(key) => key,
        Err(no) => return no.reply(),
    };
    request_job_land(state, call, client, "", Some((id, &key)))
}

fn request_job_land(
    state: &State,
    call: &Call,
    client: &Client,
    job: &str,
    retry: Option<(&str, &str)>,
) -> Reply {
    let body: Value = serde_json::from_slice(&call.body).unwrap_or_default();
    // Lead credentials are always lead requests. An owner's own `cs mcp` marks its requests as a lead's so D16
    // applies; the marker is ignored for anyone else, so a member cannot opt out of owner confirmation.
    let lead_requested = client.kind == crate::access::Kind::Lead
        || (body["requested_by"] == "lead"
            && client.member.scope.role == Some(crate::access::Role::Owner));
    let mut db = state.store.db();
    let result = (|| -> rusqlite::Result<Reply> {
        crate::action_approvals::expire_land_requests(&db)?;
        let tx = write_tx(&mut db)?;
        let retry_write =
            retry.map(|(id, key)| (id, key, crate::work::content("land_retry", id, &body)));
        let original = if let Some((id, key, sha)) = &retry_write {
            match crate::work::scoped_prior_with(&tx, key, sha, client, |kind, id| {
                if kind == Record::ActionApproval {
                    standalone_visible(&tx, client, id)
                } else {
                    crate::lead::visible(&tx, client, kind, id)
                }
            }) {
                Ok(Some((_, id))) => return standalone_reply(&tx, client, &id),
                Ok(None) => {}
                Err(no) => return Ok(no.reply()),
            }
            let Some(row) = standalone_record(&tx, id)? else {
                return Ok(missing());
            };
            if stage(&row) != "red" {
                return Ok(conflict());
            }
            if !current_job_pin(&tx, &row)? {
                return Ok(refusal(409, "conflict", STALE_PIN, Value::Null));
            }
            row
        } else {
            Value::Null
        };
        let job = original["job_id"].as_str().unwrap_or(job);
        let (repo, lane, run) = match job_land(&tx, job)? {
            JobLand::Ready { repo, lane, run } => (repo, lane, run),
            _ if retry.is_some() => return Ok(conflict()),
            JobLand::Replay(id) => return standalone_reply(&tx, client, &id),
            JobLand::Missing => return Ok(missing()),
            JobLand::Blocked => return Ok(conflict()),
        };
        let id = create(
            &tx,
            client.member_id(),
            (&repo, &lane, &run),
            None,
            Some(job),
            lead_requested,
        )?;
        if let Some((_, key, sha)) = retry_write {
            crate::work::remember(&tx, key, &sha, Record::ActionApproval, &id, client)?;
        }
        tx.commit()?;
        standalone_reply(&db, client, &id)
    })();
    result.unwrap_or_else(|e| internal(&e))
}

pub fn send_back(state: &State, call: &Call, client: &Client, id: &str) -> Reply {
    let key = match crate::work::key(call) {
        Ok(key) => key,
        Err(no) => return no.reply(),
    };
    let body: Value = if call.body.is_empty() {
        json!({})
    } else {
        match serde_json::from_slice(&call.body) {
            Ok(body) => body,
            Err(_) => return bad("supply an optional note in a JSON object"),
        }
    };
    let note = match body.get("note") {
        None if body.is_object() => "",
        Some(Value::String(note)) if note.len() <= 4000 => note,
        _ => return bad("note must be a string of at most 4000 bytes"),
    };
    let mut db = state.store.db();
    let result = (|| -> rusqlite::Result<Reply> {
        let tx = write_tx(&mut db)?;
        let Some(row) = standalone_record(&tx, id)? else {
            return Ok(missing());
        };
        if stage(&row) != "red" {
            return Ok(conflict());
        }
        let job_id = text(&row, "job_id");
        let Some(job) = crate::records::one(&tx, Record::Job, job_id)? else {
            return Ok(missing());
        };
        let intent_id = text(&job, "intent_id");
        let Some(intent) = crate::records::one(&tx, Record::Intent, intent_id)? else {
            return Ok(missing());
        };
        let mut meta = job["meta"].as_object().cloned().unwrap_or_default();
        meta.insert("retry_of".into(), json!(job_id));
        let root = meta
            .get("retry_root")
            .and_then(Value::as_str)
            .unwrap_or(job_id);
        meta.insert("retry_root".into(), json!(root));
        let attempt = meta
            .get("attempt")
            .and_then(Value::as_str)
            .and_then(|s| s.parse::<u32>().ok())
            .unwrap_or(1);
        meta.insert(
            "attempt".into(),
            json!(attempt.saturating_add(1).to_string()),
        );
        let body = serde_json::Map::from_iter([
            ("node".into(), intent["node"].clone()),
            ("spec".into(), intent["spec"].clone()),
            ("task".into(), intent["task"].clone()),
            ("from_job".into(), json!(job_id)),
            ("meta".into(), json!(meta)),
        ]);
        Ok(crate::work::add_job_in(
            state,
            tx,
            client,
            intent_id,
            (&key, &body),
            Some((&row, &red_note(&row, note))),
        ))
    })();
    result.unwrap_or_else(|e| internal(&e))
}

fn red_note(row: &Value, note: &str) -> String {
    use std::fmt::Write as _;

    let mut data = String::new();
    let attempt = row["outcome"]["attempts"]
        .as_array()
        .and_then(|attempts| attempts.last());
    if let Some(detail) = attempt {
        if let Some(rules) = detail["failed"].as_array() {
            data.push_str("\n\nFailing rules");
            for rule in rules.iter().filter_map(Value::as_str) {
                let _ = write!(data, "\n- {rule}");
            }
        }
        if let Some(tail) = detail["output_tail"].as_str() {
            let start = tail.ceil_char_boundary(tail.len().saturating_sub(4096));
            let _ = write!(data, "\n\nRedacted output tail\n{}", &tail[start..]);
        }
    }
    if !note.is_empty() {
        let _ = write!(data, "\n\nCaller note\n{note}");
    }
    data
}

pub(crate) enum JobLand {
    Ready {
        repo: String,
        lane: String,
        run: String,
    },
    Replay(String),
    Missing,
    Blocked,
}

// The POST route and the job projection both apply the Land policy before
// checking whether a new request can be created.
pub(crate) fn job_land(db: &ScopedConnection, job: &str) -> rusqlite::Result<JobLand> {
    let Some((node, run, repo, lane)) = db.query_row(
        &format!("SELECT j.node_id,j.run_id,json_extract(i.meta,'$.repo'),json_extract(i.meta,'$.lane')
                 {JOB_LANES} AND j.job_id=?1 AND r.verdict='pass'"),
        [job],
        |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?, r.get::<_, String>(2)?, r.get::<_, String>(3)?)),
    ).optional()? else {
        return Ok(JobLand::Missing);
    };
    if !slug(&repo) || !slug(&lane) {
        return Ok(JobLand::Missing);
    }
    // Expiring a claim touches its approval, so its revision records when the window began.
    let awaiting_outcome: Option<String> = db
        .query_row(
            &format!(
                "SELECT id FROM action_approvals WHERE +org_id = :org_id
                 AND id=({LATEST_JOB_REQUEST}) AND status='expired'
                 AND json_type(outcome,'$.while_landing')='true'
                 AND (SELECT at FROM changes WHERE +org_id = :org_id AND seq=action_approvals.revision)>?2"
            ),
            params![job, crate::util::utc_in(-LATE_OUTCOME_WINDOW_SECONDS)],
            |r| r.get(0),
        )
        .optional()?;
    if let Some(id) = awaiting_outcome {
        return Ok(JobLand::Replay(id));
    }
    if !current_job(db, node, &repo, &lane, job, &run)? {
        return Ok(JobLand::Blocked);
    }
    if let Some(id) = existing_lane_request(db, node, &repo, &lane, &run)? {
        let row = record(db, &id)?.unwrap_or_default();
        return Ok(if row["job_id"] == job && row["run_id"] == run {
            JobLand::Replay(id)
        } else {
            JobLand::Blocked
        });
    }
    if already_landed(db, &run)? {
        return Ok(JobLand::Blocked);
    }
    Ok(JobLand::Ready { repo, lane, run })
}

fn already_landed(db: &ScopedConnection, run: &str) -> rusqlite::Result<bool> {
    db.prepare(
        "SELECT 1 FROM lands WHERE +org_id = :org_id AND run_id=?1 AND current=1 AND state='landed'",
    )?.exists([run])
}

pub(crate) fn stage(row: &Value) -> &'static str {
    let outcome = &row["outcome"];
    match text(row, "status") {
        "pending" => "pinning",
        "needs_owner" => "waiting_on_owner",
        "denied" => "denied",
        "approved" => match text(outcome, "status") {
            "succeeded" => "landed",
            "failed"
                if outcome["attempts"]
                    .as_array()
                    .and_then(|a| a.last())
                    .is_some_and(|attempt| attempt["state"] == "refused") =>
            {
                "refused"
            }
            "failed" => "red",
            "refused" | "interrupted" => "refused",
            _ if row["claimed_at"].is_null() => "approved",
            _ => "landing",
        },
        _ => "expired",
    }
}

const STALE_PIN: &str = "The approved lane pin or finished run changed before execution.";

pub(crate) fn job_request(db: &ScopedConnection, job: &str) -> rusqlite::Result<Value> {
    let id: Option<String> = db
        .query_row(LATEST_JOB_REQUEST, [job], |r| r.get(0))
        .optional()?;
    if let Some(id) = id
        && let Some(row) = record(db, &id)?
    {
        return Ok(
            json!({"id":id,"stage":stage(&row),"revision":row["revision"],"progress":row["progress"]}),
        );
    }
    Ok(Value::Null)
}

fn current_job(
    db: &ScopedConnection,
    node: i64,
    repo: &str,
    lane: &str,
    job: &str,
    run: &str,
) -> rusqlite::Result<bool> {
    Ok(latest_lane_job(db, node, repo, lane)?.is_some_and(|(j, r)| j == job && r == run))
}

fn latest_lane_job(
    db: &ScopedConnection,
    node: i64,
    repo: &str,
    lane: &str,
) -> rusqlite::Result<Option<(String, String)>> {
    db.query_row(
        &format!(
            "SELECT j.job_id,j.run_id {JOB_LANES} AND j.node_id=?1
             AND json_extract(i.meta,'$.repo')=?2 AND json_extract(i.meta,'$.lane')=?3
             ORDER BY j.rowid DESC LIMIT 1"
        ),
        params![node, repo, lane],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )
    .optional()
}

pub(crate) fn current_job_pin(db: &ScopedConnection, row: &Value) -> rusqlite::Result<bool> {
    let job = text(row, "job_id");
    let node = db.query_row(
        "SELECT node_id FROM jobs WHERE +org_id=:org_id AND job_id=?1",
        [job],
        |r| r.get(0),
    )?;
    current_job(
        db,
        node,
        text(row, "repo"),
        text(row, "lane"),
        job,
        text(row, "target_run_id"),
    )
}

pub(crate) fn send_back_refusal(db: &ScopedConnection, row: &Value) -> Option<Reply> {
    match current_send_back(db, row) {
        Ok(true) => None,
        Ok(false) => Some(refusal(
            409,
            "conflict",
            "The red request is no longer current on the lane.",
            Value::Null,
        )),
        Err(e) => Some(internal(&e)),
    }
}

fn current_send_back(db: &ScopedConnection, row: &Value) -> rusqlite::Result<bool> {
    if !current_job_pin(db, row)? {
        return Ok(false);
    }
    let job = text(row, "job_id");
    let latest_request: Option<String> = db
        .query_row(LATEST_JOB_REQUEST, [job], |r| r.get(0))
        .optional()?;
    if latest_request.as_deref() != Some(text(row, "id")) {
        return Ok(false);
    }
    // The land pin only considers finished jobs. A new attempt supersedes send-back as soon as it exists.
    db.prepare(
        "SELECT 1 FROM (SELECT j.job_id
         FROM (SELECT rowid,* FROM jobs WHERE +org_id = :org_id) j
         JOIN (SELECT * FROM intents WHERE +org_id = :org_id) i ON i.intent_id=j.intent_id
         JOIN (SELECT node_id FROM jobs WHERE +org_id = :org_id AND job_id=?1) pin
           ON pin.node_id=j.node_id
         WHERE json_extract(i.meta,'$.repo')=?2 AND json_extract(i.meta,'$.lane')=?3
           AND COALESCE(json_extract(i.meta,'$.repo_read_only'),'false')='false'
           AND COALESCE(json_extract(i.meta,'$.agent'),'') NOT IN ('gate','reviewer')
         ORDER BY j.rowid DESC LIMIT 1) WHERE job_id=?1",
    )?
    .exists(params![job, text(row, "repo"), text(row, "lane")])
}

// Match reviewer runs to the target builder's project (or its projectless
// conversation), node and lane. The node executes the actual land gate.
const EVIDENCE: &str = "
    SELECT builder.row_line, builder.usage, review.row_line, review.usage
    FROM (SELECT * FROM runs WHERE +org_id = :org_id) builder
    JOIN (SELECT * FROM jobs WHERE +org_id = :org_id) bj
      ON bj.run_id=builder.run_id AND bj.node_id=builder.node_id
    JOIN (SELECT * FROM intents WHERE +org_id = :org_id) bi ON bi.intent_id=bj.intent_id
    JOIN (SELECT * FROM intents WHERE +org_id = :org_id) ri
      ON ri.project_id IS bi.project_id
      AND (bi.project_id IS NOT NULL OR ri.lead_conversation_id IS bi.lead_conversation_id)
    JOIN (SELECT * FROM jobs WHERE +org_id = :org_id) rj
      ON rj.intent_id=ri.intent_id AND rj.node_id=bj.node_id AND rj.state='done'
    JOIN (SELECT * FROM runs WHERE +org_id = :org_id) review
      ON review.run_id=rj.run_id AND review.node_id=rj.node_id AND review.verdict='pass'
    WHERE builder.run_id=?1 AND builder.node_id=?2
      AND json_extract(ri.meta,'$.repo')=?3 AND json_extract(ri.meta,'$.lane')=?4
      AND json_extract(ri.meta,'$.agent')='reviewer' AND json_extract(ri.meta,'$.task_type')='review'";

// A writer whose recorded result is the pinned base authored the base itself.
// Keep other runs when the Director cannot prove their changes predate the pin.
const LANE_WRITERS: &str = "
    SELECT r.row_line, r.usage
    FROM (SELECT * FROM runs WHERE +org_id = :org_id) r
    LEFT JOIN (SELECT * FROM jobs WHERE +org_id = :org_id) j ON j.node_id=r.node_id
      AND (j.job_id=r.job_id OR (r.job_id IS NULL AND j.run_id=r.run_id))
    LEFT JOIN (SELECT * FROM intents WHERE +org_id = :org_id) i ON i.intent_id=j.intent_id
    WHERE r.node_id=?1 AND json_extract(r.row_line,'$.lane.repo')=?2
      AND json_extract(r.row_line,'$.lane.lane')=?3
      AND json_extract(r.row_line,'$.lane.commit') IS NOT ?4
      AND (json_type(r.row_line,'$.lane.commit')='text'
           OR CASE json_extract(i.meta,'$.writes')
                WHEN 'true' THEN 1 WHEN 'false' THEN 0
                ELSE COALESCE(json_extract(i.meta,'$.agent'),'') NOT IN
                     ('gate','reviewer','researcher','verifier','action-reviewer')
              END)";

fn run_vendor(run: &Value, usage: &Value) -> Option<&'static str> {
    if let Some(model) = usage["source"]["reported_model"]
        .as_str()
        .filter(|model| !model.trim().is_empty())
    {
        return model_vendor(model);
    }
    // Only a snapshot supplied by the node describes the template it used.
    let template = &run["executor_template"];
    if let Some(model) = template["args"].as_array().and_then(|args| {
        args.windows(2)
            .find(|pair| pair[0] == "--model")
            .and_then(|pair| pair[1].as_str())
    }) {
        return model_vendor(model);
    }
    let binary = template["binary"].as_str()?;
    if binary == "cursor-agent" {
        return None;
    }
    match template["harness"]["provider"].as_str() {
        Some("anthropic") => Some("anthropic"),
        Some("openai") => Some("openai"),
        Some("google") => Some("google"),
        Some("xai") => Some("xai"),
        Some("cursor") => Some("cursor"),
        None if binary == "claude" => Some("anthropic"),
        _ => None,
    }
}

fn different_vendor(builder: Option<&str>, reviewer: &str) -> bool {
    builder.is_some_and(|vendor| vendor != reviewer)
}

fn run_evidence(
    row: &rusqlite::Row<'_>,
    column: usize,
) -> rusqlite::Result<(Value, Option<&'static str>)> {
    let run = row
        .get::<_, Option<String>>(column)?
        .and_then(|line| serde_json::from_str(&line).ok())
        .unwrap_or_default();
    let usage = serde_json::from_str(&row.get::<_, String>(column + 1)?).unwrap_or_default();
    let vendor = run_vendor(&run, &usage);
    Ok((run, vendor))
}

fn model_vendor(model: &str) -> Option<&'static str> {
    let model = model.split_once(':').map_or(model, |(_, model)| model);
    let model = model.trim().rsplit('/').next()?;
    let model = model.strip_prefix("cursor-").unwrap_or(model);
    match model.split('-').next()? {
        "claude" | "opus" | "sonnet" | "haiku" => Some("anthropic"),
        "gpt" | "codex" | "o1" | "o2" | "o3" | "o4" => Some("openai"),
        "gemini" => Some("google"),
        "grok" => Some("xai"),
        "composer" => Some("cursor"),
        _ => None,
    }
}

fn policy(db: &ScopedConnection, node: i64, row: &Value) -> rusqlite::Result<&'static str> {
    if row["protected"] != false {
        return Ok("waiting for owner: protected paths changed");
    }
    if row["tracing"] != false {
        return Ok("waiting for owner: tracing paths changed");
    }
    match row["land_check"].as_str() {
        Some("sandbox") => {}
        Some("host") => return Ok("waiting for owner: check runs in host mode"),
        _ => return Ok("waiting for owner: sandbox check mode could not be verified"),
    }
    let mut writers = db.prepare(LANE_WRITERS)?;
    let writers = writers
        .query_map(
            params![
                node,
                text(row, "repo"),
                text(row, "lane"),
                text(row, "base")
            ],
            |r| Ok(run_evidence(r, 0)?.1),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut stmt = db.prepare(EVIDENCE)?;
    let reviews = stmt.query_map(
        params![
            text(row, "target_run_id"),
            node,
            text(row, "repo"),
            text(row, "lane")
        ],
        |r| Ok((run_evidence(r, 0)?.1, run_evidence(r, 2)?)),
    )?;
    for review in reviews {
        let (builder, (review, reviewer)) = review?;
        if review["base_sha"] == row["commit"]
            && review["lane"]["repo"] == row["repo"]
            && review["lane"]["lane"] == row["lane"]
            && review["lane"]["dirty_at_start"] == false
            && matches!(review["review_verdict"].as_str(), Some("approve" | "go"))
            && reviewer.is_some_and(|reviewer| {
                different_vendor(builder, reviewer)
                    && writers
                        .iter()
                        .all(|writer| different_vendor(*writer, reviewer))
            })
        {
            return Ok("");
        }
    }
    Ok("waiting for owner: no approving review from a different vendor")
}

#[test]
fn land_same_reported_model_across_labels() {
    let builder = json!({"model": "claude-code"});
    let review = json!({"model": "codex"});
    let usage = json!({"source": {"reported_model": "gpt-6.2-sol"}});
    assert!(
        run_vendor(&review, &usage)
            .is_some_and(|reviewer| !different_vendor(run_vendor(&builder, &usage), reviewer))
    );
}

#[test]
fn land_reported_model_takes_precedence() {
    let run = json!({
        "model": "codex",
        "executor_template": {"binary": "codex", "harness": {"provider": "openai"}},
    });
    let mut usage = json!({"source": {"reported_model": "claude-opus-5-5"}});
    assert_eq!(run_vendor(&run, &usage), Some("anthropic"));
    usage["source"]["reported_model"] = json!("unrecognised");
    assert_eq!(run_vendor(&run, &usage), None);
}

#[test]
fn land_missing_reported_model_requires_recorded_template() {
    let mut run = json!({"model": "codex:gpt-6.2-sol"});
    let usage = json!({"source": {"model": "gpt-6.2-sol"}});
    assert_eq!(run_vendor(&run, &usage), None);
    assert!(!different_vendor(run_vendor(&run, &usage), "anthropic"));
    run["executor_template"] =
        serde_json::json!({"binary": "cursor-agent", "args": ["--model", "o2-preview"]});
    assert_eq!(run_vendor(&run, &usage), Some("openai"));
    run["executor_template"] =
        serde_json::json!({"binary": "opencode", "harness": {"provider": "vllm"}});
    assert_eq!(run_vendor(&run, &usage), None);
}

#[test]
fn land_model_vendors() {
    for (model, expected) in [
        (
            "cursor-sonnet:claude-sonnet-5-thinking-high",
            Some("anthropic"),
        ),
        ("cursor-sol:gpt-5.6-sol-high", Some("openai")),
        ("codex:gpt-6.2-sol", Some("openai")),
        ("pi:openai-codex/gpt-6.1-sol", Some("openai")),
        ("harness:claude-sonnet-4-20250514", Some("anthropic")),
        ("harness:gpt-4o", Some("openai")),
        ("harness:local-coder", None),
        ("cursor-agent:auto", None),
        ("opus", Some("anthropic")),
        ("sonnet", Some("anthropic")),
        ("gpt-5.6-sol", Some("openai")),
        ("gemini-4-hydrogen", Some("google")),
        ("cursor-claude-sonnet-5-thinking-high", Some("anthropic")),
        ("cursor-gpt-5.3-codex-high", Some("openai")),
        ("cursor-gemini-4-hydrogen", Some("google")),
        ("cursor-grok-4.7-high", Some("xai")),
        ("cursor-composer-2.5", Some("cursor")),
        ("unknown", None),
    ] {
        assert_eq!(model_vendor(model), expected, "{model}");
    }
}

fn inspect(
    db: &ScopedConnection,
    node: i64,
    id: &str,
    mut row: Value,
    body: &Value,
) -> rusqlite::Result<Reply> {
    let (commit, base) = (text(body, "commit"), text(body, "base"));
    let standalone = row["job_id"].is_string();
    let mode = matches!(body["land_check"].as_str(), Some("host" | "sandbox"));
    let diff_stat = body["diff_stat"]
        .as_str()
        .is_some_and(|stat| stat.len() <= 4096);
    if standalone && !(mode && diff_stat) {
        return Ok(bad("a land_check mode and diff_stat are required"));
    }
    if !oid(commit)
        || !oid(base)
        || !body["protected"].is_boolean()
        || !body["tracing"].is_boolean()
    {
        return Ok(bad(
            "a pinned commit, base and path inspection are required",
        ));
    }
    for key in ["commit", "base", "protected", "tracing"] {
        row[key] = body[key].clone();
    }
    if mode {
        row["land_check"] = body["land_check"].clone();
    }
    let tx = db.unchecked_transaction()?;
    let lead_requested: bool = tx.query_row(
        "SELECT COALESCE(json_extract(request,'$.lead_requested'),0)
         FROM action_approvals WHERE +org_id = :org_id AND id=?1",
        [id],
        |r| r.get(0),
    )?;
    // An interrupted child may have committed without reporting it. Only an
    // owner-mediated retry of the same run and unchanged main pin is safe.
    let (repo, lane) = (text(&row, "repo"), text(&row, "lane"));
    let run = text(&row, "target_run_id");
    let owner_retry = standalone && !lead_requested;
    let prior: Option<String> = tx
        .query_row(
            &format!(
                "SELECT CASE
             WHEN json_extract(outcome,'$.status') IN ('failed','expired') THEN 'retry'
             WHEN ?5 AND status='approved' AND json_extract(outcome,'$.status')='interrupted'
                 AND json_array_length(outcome,'$.attempts')=0
                 AND json_extract(request,'$.target_run_id')=?6
             THEN CASE json_extract(request,'$.base') WHEN ?7 THEN 'retry' ELSE 'moved' END
             ELSE 'blocked' END AS decision
           {NODE_LANDS}
           AND json_extract(request,'$.repo')=?2 AND json_extract(request,'$.lane')=?3
           AND json_extract(request,'$.commit')=?4 AND (status='denied' OR claimed_at IS NOT NULL)
           ORDER BY decision='retry', decision='moved' LIMIT 1"
            ),
            params![node, repo, lane, commit, owner_retry, run, base],
            |r| r.get(0),
        )
        .optional()?;
    let already_decided = matches!(prior.as_deref(), Some("blocked" | "moved"))
        || (standalone && already_landed(&tx, run)?);
    let reason = if prior.as_deref() == Some("moved") {
        "The earlier land was interrupted and main has moved since. Check whether it committed. If it did not, make a new lane commit and try again."
    } else if already_decided {
        "This lane commit was already claimed or denied."
    } else if lead_requested {
        policy(&tx, node, &row)?
    } else {
        "The owner must approve this pinned land request."
    };
    let (status, verdict) = if reason.is_empty() {
        ("approved", "go")
    } else if already_decided {
        ("expired", "no_go")
    } else {
        ("needs_owner", "no_go")
    };
    let mut pin = json!({
        "commit":commit,"base":base,"protected":body["protected"],"tracing":body["tracing"],
        "reason": format!("Land {repo}/{lane} at {commit} locally")
    });
    if mode {
        pin["land_check"] = row["land_check"].clone();
    }
    if diff_stat {
        pin["diff_stat"] = body["diff_stat"].clone();
    }
    if tx.execute(
        "UPDATE action_approvals SET request=json_patch(request,?2),status=?3,verdict=?4,
            review_reason=?5,reviewed_at=?6,
            outcome=CASE WHEN ?3='needs_owner' THEN json_object('status','waiting_on_owner','reason',?5)
                         WHEN ?7 AND ?3='expired' THEN json_object('status','refused','reason',?5) END
            WHERE +org_id = :org_id AND id=?1 AND status='pending'",
        params![id, pin.to_string(), status, verdict, reason, now_utc(), standalone],
    )? == 0
    {
        return Ok(conflict());
    }
    touch(&tx, Record::ActionApproval, id)?;
    touch_conversations(&tx, id)?;
    tx.commit()?;
    Ok(reply(db, id))
}

fn claim(
    db: &ScopedConnection,
    node: i64,
    id: &str,
    row: &Value,
    body: &Value,
) -> rusqlite::Result<Reply> {
    let Some(claim_id) = body["claim_id"]
        .as_str()
        .filter(|s| !s.is_empty() && s.len() <= 128)
    else {
        return Ok(bad("invalid land claim id"));
    };
    if stage(row) == "landing" && row["claim_id"] == claim_id {
        return Ok(json(200, row));
    }
    if row["status"] != "approved" || !row["claimed_at"].is_null() {
        return Ok(conflict());
    }
    let tx = db.unchecked_transaction()?;
    let standalone = row["job_id"].is_string();
    let pin_changed = (standalone
        || (row["decided_by"].is_null() && row["land_check"].is_string()))
        && ["commit", "base", "land_check", "protected", "tracing"]
            .iter()
            .any(|&key| body[key] != row[key]);
    let target_changed = if standalone {
        !current_job_pin(&tx, row)? || already_landed(&tx, text(row, "target_run_id"))?
    } else {
        target(
            &tx,
            text(row, "conversation_id"),
            text(row, "repo"),
            text(row, "lane"),
        )?
        .is_none_or(|(n, run)| n != node || run != text(row, "target_run_id"))
    };
    let reason = if pin_changed || (standalone && target_changed) {
        STALE_PIN
    } else if target_changed {
        "The lane's finished run changed before execution."
    } else if row["decided_by"].is_null() {
        policy(&tx, node, row)?
    } else {
        ""
    };
    if reason.is_empty() {
        if tx.execute(
            "UPDATE action_approvals SET claimed_at=?2,outcome=json_object('status','unknown')
             WHERE +org_id = :org_id AND id=?1 AND status='approved' AND claimed_at IS NULL",
            params![id, now_utc()],
        )? == 0
        {
            return Ok(conflict());
        }
    } else {
        tx.execute(
            "UPDATE action_approvals SET status=?2,verdict='no_go',review_reason=?3,reviewed_at=?4,
             outcome=json_object('status',CASE WHEN ?2='expired' THEN 'expired' ELSE 'waiting_on_owner' END,'reason',?3)
             WHERE +org_id = :org_id AND id=?1 AND status='approved' AND claimed_at IS NULL",
            params![
                id,
                if pin_changed || target_changed {
                    "expired"
                } else {
                    "needs_owner"
                },
                reason,
                now_utc()
            ],
        )?;
    }
    let revision = touch(&tx, Record::ActionApproval, id)?;
    if reason.is_empty() {
        tx.execute(
            "UPDATE action_approvals SET request=json_set(request,'$.claim_revision',?2,'$.claim_id',?3)
             WHERE +org_id = :org_id AND id=?1",
            params![id, revision, claim_id],
        )?;
    }
    touch_conversations(&tx, id)?;
    tx.commit()?;
    Ok(if reason.is_empty() {
        reply(db, id)
    } else {
        conflict()
    })
}

fn node_request(
    db: &mut ScopedConnection,
    node: i64,
    requester: &str,
    body: &Value,
) -> rusqlite::Result<Reply> {
    let (repo, lane) = (text(body, "repo"), text(body, "lane"));
    let job_id = body.get("job_id");
    if !slug(repo)
        || !slug(lane)
        || job_id.is_some_and(|id| id.as_str().is_none_or(str::is_empty))
        || body
            .as_object()
            .is_none_or(|m| m.len() != 2 + usize::from(job_id.is_some()))
    {
        return Ok(bad("supply a repo and lane, and optionally a job_id"));
    }
    let tx = write_tx(db)?;
    let Some((job, run)) = latest_lane_job(&tx, node, repo, lane)?
        .filter(|(job, _)| job_id.is_none_or(|id| id == job))
    else {
        return Ok(missing());
    };
    let eligible = job_land(&tx, &job)?;
    if let JobLand::Replay(id) = eligible {
        return node_detail(&tx, &id);
    }
    // Refused attempts are retryable. The same display stage also covers
    // interruptions, but only a settled interruption with no attempts qualifies.
    if let Some(id) = tx
        .query_row(LATEST_JOB_REQUEST, [&job], |r| r.get::<_, String>(0))
        .optional()?
        && let Some(row) = record(&tx, &id)?
        && row["target_run_id"] == run
        && (matches!(stage(&row), "denied" | "landed" | "red")
            || (row["outcome"]["status"] == "interrupted"
                && row["outcome"]["attempts"] != json!([])))
    {
        return Ok(json(200, &with_stage(row)));
    }
    match eligible {
        JobLand::Ready { .. } => {
            let id = create(&tx, requester, (repo, lane, &run), None, Some(&job), false)?;
            tx.commit()?;
            node_detail(db, &id)
        }
        JobLand::Missing => Ok(missing()),
        _ => Ok(conflict()),
    }
}

fn node_detail(db: &ScopedConnection, id: &str) -> rusqlite::Result<Reply> {
    Ok(record(db, id)?.map_or_else(missing, |row| json(200, &with_stage(row))))
}

pub fn node(
    state: &State,
    call: &Call,
    principal: &crate::access::NodePrincipal,
    path: &str,
) -> Reply {
    let node = principal.id;
    let mut db = state.store.db();
    let parts: Vec<_> = path.split('/').collect();
    let result = (|| {
        crate::action_approvals::expire_land_requests(&db)?;
        match (call.method.as_str(), parts.as_slice()) {
            ("POST", ["land-requests"]) => {
                let body = serde_json::from_slice(&call.body).unwrap_or_default();
                node_request(
                    &mut db,
                    node,
                    &principal.registered_by.scope.member_id,
                    &body,
                )
            }
            ("GET", ["land-requests", id]) => {
                if !db
                    .prepare(&format!("SELECT 1 {NODE_LANDS} AND id=?2"))?
                    .exists(params![node, id])?
                {
                    return Ok(missing());
                }
                node_detail(&db, id)
            }
            ("GET", ["land-requests"]) => {
                let mut stmt = db.prepare(&format!(
                    "SELECT id {NODE_LANDS} AND status IN ('pending','approved')
                     AND (claimed_at IS NULL OR (status='approved'
                          AND json_extract(outcome,'$.status')='unknown'
                          AND json_extract(request,'$.claim_id') IS NOT NULL))
                     ORDER BY claimed_at IS NOT NULL,created_at,id LIMIT 100"
                ))?;
                let ids = stmt.query_map([node], |r| r.get::<_, String>(0))?;
                let mut rows = Vec::new();
                for id in ids {
                    rows.extend(record(&db, &id?)?);
                }
                Ok(json(200, &json!({"land_requests":rows})))
            }
            ("POST", ["land-requests", id, op]) => {
                if !db
                    .prepare(&format!("SELECT 1 {NODE_LANDS} AND id=?2"))?
                    .exists(params![node, id])?
                {
                    return Ok(missing());
                }
                let row = record(&db, id)?.unwrap_or_default();
                let mut body: Value = serde_json::from_slice(&call.body).unwrap_or_default();
                match *op {
                    "inspect" => inspect(&db, node, id, row, &body),
                    "unavailable" => unavailable(&db, id),
                    "claim" => claim(&db, node, id, &row, &body),
                    "progress" => update_progress(&db, id, &row, &body),
                    "outcome" => {
                        if body["status"] == "busy" {
                            return release_busy(&db, id, &row, &body);
                        }
                        if !valid_outcome(&body) {
                            return Ok(bad("invalid land outcome"));
                        }
                        let Some(revision) = body["claim_revision"].as_i64() else {
                            return Ok(conflict());
                        };
                        let Some(fields) = body.as_object_mut() else {
                            return Ok(bad("invalid land outcome"));
                        };
                        fields.remove("claim_revision");
                        let claim_id = fields.remove("claim_id");
                        let claim_id = match claim_id.as_ref() {
                            Some(Value::String(id)) => Some(id.as_str()),
                            None => None,
                            _ => return Ok(conflict()),
                        };
                        let claim = (revision, claim_id);
                        Ok(
                            if record_outcome(&db, id, &body.to_string(), Some(claim))? {
                                reply(&db, id)
                            } else {
                                conflict()
                            },
                        )
                    }
                    _ => Ok(crate::server::unknown_route()),
                }
            }
            _ => Ok(crate::server::unknown_route()),
        }
    })();
    result.unwrap_or_else(|e| internal(&e))
}

fn unavailable(db: &ScopedConnection, id: &str) -> rusqlite::Result<Reply> {
    let tx = db.unchecked_transaction()?;
    if tx.execute(
        "UPDATE action_approvals SET status='expired',verdict='no_go',
           review_reason='The node could not pin a local commit and base. Check the lane and request landing again.',
           outcome=json_object('status','unavailable'),
           reviewed_at=?2 WHERE +org_id = :org_id AND id=?1 AND status='pending'",
        params![id,now_utc()],
    )? == 0 {
        return Ok(conflict());
    }
    touch(&tx, Record::ActionApproval, id)?;
    touch_conversations(&tx, id)?;
    tx.commit()?;
    Ok(reply(db, id))
}

fn update_progress(
    db: &ScopedConnection,
    id: &str,
    row: &Value,
    body: &Value,
) -> rusqlite::Result<Reply> {
    let progress = &body["progress"];
    let Some(elapsed) = progress["elapsed_s"]
        .as_f64()
        .filter(|s| s.is_finite() && *s >= 0.0)
    else {
        return Ok(bad("invalid land progress"));
    };
    if body["claim_revision"].as_i64().is_none()
        || !matches!(
            text(progress, "step"),
            "inspect" | "merge" | "gate" | "commit"
        )
        || progress["rules_failed"].as_u64().is_none()
        || progress
            .get("rules_done")
            .is_some_and(|n| n.as_u64().is_none())
        || progress
            .as_object()
            .is_none_or(|o| o.len() != 3 + usize::from(o.contains_key("rules_done")))
    {
        return Ok(bad("invalid land progress"));
    }
    if row["claim_revision"] != body["claim_revision"] {
        return Ok(conflict());
    }
    if row["progress"] == *progress {
        return Ok(reply(db, id));
    }
    if stage(row) != "landing"
        || row["progress"]["elapsed_s"]
            .as_f64()
            .is_some_and(|last| last >= elapsed)
    {
        return Ok(conflict());
    }
    let tx = db.unchecked_transaction()?;
    if tx.execute(
        "UPDATE action_approvals SET request=json_set(request,'$.progress',json(?2),'$.claim_progress_at',?4)
         WHERE +org_id = :org_id AND id=?1 AND revision=?3",
        params![id, progress.to_string(), row["revision"].as_i64(), now_utc()],
    )? == 0
    {
        return Ok(conflict());
    }
    touch(&tx, Record::ActionApproval, id)?;
    tx.commit()?;
    Ok(reply(db, id))
}

fn release_busy(
    db: &ScopedConnection,
    id: &str,
    row: &Value,
    body: &Value,
) -> rusqlite::Result<Reply> {
    let Some(revision) = body["claim_revision"].as_i64().filter(|r| *r > 0) else {
        return Ok(bad("busy outcome requires a claim revision"));
    };
    if row["claim_revision"]
        .as_i64()
        .or_else(|| row["revision"].as_i64())
        .is_some_and(|current| current > revision)
    {
        // A lost response can be retried after the release or subsequent claim.
        return Ok(reply(db, id));
    }
    let tx = db.unchecked_transaction()?;
    if tx.execute(
        "UPDATE action_approvals SET claimed_at=NULL,outcome=json_object('status','busy'),
         request=json_remove(request,'$.progress','$.claim_revision','$.claim_id','$.claim_progress_at')
         WHERE +org_id = :org_id AND id=?1 AND json_extract(request,'$.claim_revision')=?2 AND status='approved'
         AND claimed_at IS NOT NULL AND json_extract(outcome,'$.status')='unknown'",
        params![id, revision],
    )? == 0
    {
        return Ok(conflict());
    }
    touch(&tx, Record::ActionApproval, id)?;
    tx.commit()?;
    Ok(reply(db, id))
}

fn valid_outcome(body: &Value) -> bool {
    let mut summary = body.clone();
    let Some(attempts) = summary.get_mut("attempts").and_then(Value::as_array_mut) else {
        return false;
    };
    let valid_count = match text(body, "status") {
        "succeeded" | "failed" => matches!(attempts.len(), 1 | 2),
        "interrupted" => attempts.len() < 2,
        _ => false,
    };
    if !valid_count {
        return false;
    }
    for attempt in attempts {
        let Some(fields) = attempt.as_object_mut() else {
            return false;
        };
        if crate::land::red_detail(fields).is_err() {
            return false;
        }
        fields.remove("failed");
        fields.remove("output_tail");
    }
    summary.to_string().len() <= 16_000
}
