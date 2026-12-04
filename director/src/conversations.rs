//! The Client API's conversations (CLIENT-API.md §11): create one on a spec, post turns, stop and
//! resume, read the whole thread, and redo a summary. Every write carries an `Idempotency-Key` (§7).
//!
//! | Call | Answer |
//! | --- | --- |
//! | `POST conversations` (key) `{node, spec, files \| from_job, title?, intent_id?}` or `{node, model, title?}` | 201 `{conversation}` |
//! | `GET conversations[?node=&intent=&lead=1&project=ID&limit=N]`, `GET conversations/{id}` | `{conversations}`, `{conversation}` |
//! | `GET conversations/{id}/thread` | `{conversation, turns, summaries}`: the whole thread, always |
//! | `POST conversations/{id}/turns` (key) `{message}` | 201 `{turn, conversation}` |
//! | `POST conversations/{id}/notes` (key) `{message, schedule_key?}` | 201 `{turn, conversation}`: completed note (local owner only) |
//! | `POST conversations/{id}/wake-turns` (key) `{nudge, reply, jobs?}` | 201 `{turn, conversation}`: `origin: wake` (hosted lead only) |
//! | `POST conversations/{id}/stop` (key) | 202 `{conversation, cancel}` |
//! | `POST conversations/{id}/resume` (key) | 200 `{conversation, cancel}` |
//! | `POST conversations/{id}/summaries/{sid}/redo` (key) | 202 `{summary}` |
//! | `PUT conversations/{id}/attention` `{question, job_id?}` | 200 `{conversation}` |
//! | `DELETE conversations/{id}/attention` | 200 `{conversation}` |
//! | `GET turns/{id}`, `GET summaries/{id}` | one record |

use crate::access::{Client, Kind, Role};
use crate::jobs::{self, BundleFile, Unusable};
use crate::records;
use crate::server::{Call, Reply, State, internal, json, refusal};
use crate::store::ScopedConnection;
use crate::store::{Record, touch};
use crate::thread;
use crate::util::{self, now_utc};
use crate::work::{No, body, content, key, remember, scoped_prior};
use rusqlite::{OptionalExtension, params};
use serde_json::{Map, Value, json};

/// The longest message a turn takes.
const MAX_MESSAGE: usize = 200_000;
/// The longest attention question.
const MAX_ATTENTION: usize = 4_000;
/// The longest optional job id on attention.
const MAX_ATTENTION_JOB: usize = 128;

/// Serve a call under `conversations`, `turns` or `summaries`.
pub fn handle(state: &State, call: &Call, client: &Client, parts: &[&str]) -> Reply {
    let db = || state.store.db();
    let found = match (call.method.as_str(), parts) {
        ("PATCH", ["conversations", id]) => {
            if serde_json::from_slice::<Value>(&call.body)
                .is_ok_and(|body| body.get("sponsor_member_id").is_some())
            {
                return crate::sponsorship::adopt(state, call, client, id);
            }
            return crate::chief_of_staff::rename(state, call, client, id);
        }
        ("DELETE", ["conversations", id]) => return delete(state, call, client, id),
        ("POST", ["conversations", id, word @ ("archive" | "unarchive")]) => {
            return archive(state, call, client, id, word);
        }
        ("POST", ["conversations"]) => return create(state, call, client),
        ("GET", ["conversations"]) => return list_conversations(&db(), call),
        ("GET", ["conversations", id]) => answer(&db(), id, false),
        ("GET", ["conversations", id, "thread"]) => thread_of(&db(), id),
        ("POST", ["conversations", id, "turns"]) => return post_turn(state, call, client, id),
        ("POST", ["conversations", id, "notes"]) => return post_note(state, call, client, id),
        ("POST", ["conversations", id, "wake-turns"]) => {
            return post_wake_turn(state, call, client, id);
        }
        ("POST", ["conversations", id, op @ ("install-release" | "rollback")])
        | ("GET", ["conversations", id, op @ "smoke"]) => {
            return crate::lead_install::request(state, call, id, op);
        }
        ("GET", ["conversations", id, "peer-messages"]) => {
            return crate::peer_messages::peers(state, id);
        }
        ("POST", ["conversations", id, "peer-messages"]) => {
            return crate::peer_messages::post(state, call, client, id);
        }
        ("POST", ["conversations", id, word @ ("stop" | "resume")]) => {
            return hold(state, call, client, id, word);
        }
        ("POST", ["conversations", id, "summaries", sid, "redo"]) => {
            return redo(state, call, client, id, sid);
        }
        ("PUT", ["conversations", id, "attention"]) => {
            return set_attention(state, call, client, id);
        }
        ("DELETE", ["conversations", id, "attention"]) => {
            return clear_attention(state, client, id);
        }
        ("GET", ["turns", id]) => {
            records::one(&db(), Record::Turn, id).map(Option::unwrap_or_default)
        }
        ("GET", ["summaries", id]) => {
            records::one(&db(), Record::Summary, id).map(Option::unwrap_or_default)
        }
        _ => return crate::server::unknown_route(),
    };
    match found {
        Ok(Value::Null) => refusal(404, "not_found", "no such record", Value::Null),
        Ok(v) => json(200, &v),
        Err(e) => internal(&e),
    }
}

fn list_conversations(db: &ScopedConnection, call: &Call) -> Reply {
    let limit = match call.query("limit") {
        None => records::MAX_INTENTS,
        Some(raw) => match raw
            .parse::<u32>()
            .ok()
            .filter(|n| (1..=records::MAX_INTENTS).contains(n))
        {
            Some(n) => n,
            None => {
                return refusal(
                    422,
                    "invalid_request",
                    "limit must be from 1 to 500",
                    Value::Null,
                );
            }
        },
    };
    let lead_only = match call.query("lead") {
        None => false,
        Some("1") => true,
        Some(_) => return refusal(422, "invalid_request", "lead must be 1", Value::Null),
    };
    let archived = match call.query("archived") {
        None => Some(false),
        Some("1") => Some(true),
        Some("all") => None,
        Some(_) => return No::invalid("archived must be 1 or all").reply(),
    };
    let project = match call.query("project") {
        None => None,
        Some(id) => {
            if let Err(no) = crate::work::project_exists(db, Some(id)) {
                return no.reply();
            }
            Some(id)
        }
    };
    match records::list_conversations(
        db,
        call.query("node"),
        call.query("intent"),
        lead_only,
        project,
        limit,
        archived,
    ) {
        Ok(conversations) => json(200, &json!({"conversations": conversations})),
        Err(e) => internal(&e),
    }
}

/// `{conversation}`, with the active turn's `cancel` when asked; null for an unknown conversation.
fn answer(db: &ScopedConnection, id: &str, with_cancel: bool) -> rusqlite::Result<Value> {
    let Some(conversation) = records::one(db, Record::Conversation, id)? else {
        return Ok(Value::Null);
    };
    let mut out = json!({"conversation": conversation});
    if with_cancel {
        let cancel: Option<String> = db
            .query_row(
                "SELECT c.cancel_id FROM (SELECT * FROM turns WHERE +org_id = :org_id) t JOIN (SELECT * FROM cancels WHERE +org_id = :org_id) c ON c.job_id = t.job_id
                 WHERE t.conversation_id = ?1 ORDER BY t.seq DESC LIMIT 1",
                params![id],
                |r| r.get(0),
            )
            .optional()?;
        out["cancel"] = match cancel {
            Some(c) => records::one(db, Record::Cancel, &c)?.unwrap_or_default(),
            None => Value::Null,
        };
    }
    Ok(out)
}

fn thread_of(db: &ScopedConnection, id: &str) -> rusqlite::Result<Value> {
    let Some(conversation) = records::one(db, Record::Conversation, id)? else {
        return Ok(Value::Null);
    };
    let turns = records::thread_rows(db, Record::Turn, id)?;
    let summaries = records::thread_rows(db, Record::Summary, id)?;
    Ok(json!({"conversation": conversation, "turns": turns, "summaries": summaries}))
}

fn reply_with(status: u16, v: rusqlite::Result<Value>, replayed: bool) -> Reply {
    match v {
        Ok(Value::Null) => refusal(404, "not_found", "no such record", Value::Null),
        Ok(v) => {
            let mut reply = json(status, &v);
            if replayed && let Ok(h) = "true".parse() {
                reply.headers_mut().insert("idempotent-replayed", h);
            }
            reply
        }
        Err(e) => internal(&e),
    }
}

/// The resolved create body used to validate and write the conversation.
fn normalise(m: &Map<String, Value>) -> Result<Value, No> {
    let need = |f: &str| {
        m.get(f)
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(String::from)
            .ok_or_else(|| No::invalid(&format!("a conversation names its {f}")))
    };
    let opt = |f: &str, max: usize| match m.get(f) {
        None | Some(Value::Null) => Ok(Value::Null),
        Some(Value::String(s)) if s.len() <= max => Ok(json!(s)),
        Some(_) => Err(No::invalid(&format!(
            "{f} must be a string of at most {max} bytes"
        ))),
    };
    let spec = need("spec")?;
    let source = match (m.get("files"), m.get("from_job")) {
        (Some(f), None) => json!({"files": f}),
        (None, Some(Value::String(j))) => json!({"from_job": j}),
        _ => return Err(No::invalid("give exactly one of files or from_job")),
    };
    let mut want = json!({"node": need("node")?, "spec": spec, "title": opt("title", 200)?,
                          "intent_id": opt("intent_id", 128)?, "source": source});
    // Only when given, so a create without it hashes as it did before projects existed.
    if let Value::String(p) = opt("project_id", 128)? {
        want["project_id"] = json!(p);
    }
    Ok(want)
}

/// Fingerprint the submitted fields before resolving the model, bundle or home node.
fn create_content(m: &Map<String, Value>) -> String {
    let mut submitted = Map::new();
    for field in ["spec", "model", "harness", "files", "from_job"] {
        if let Some(value) = m.get(field) {
            submitted.insert(field.into(), value.clone());
        }
    }
    for field in ["node", "title", "intent_id", "project_id"] {
        if let Some(value) = m.get(field).filter(|value| !value.is_null()) {
            submitted.insert(field.into(), value.clone());
        }
    }
    content("conversation", "", &Value::Object(submitted))
}

/// The conversation's project: the one named, else its intent's. Naming another than its intent's is refused.
fn project_of(db: &ScopedConnection, want: &Value) -> Result<Option<String>, No> {
    let named = want["project_id"].as_str().map(String::from);
    crate::work::project_exists(db, named.as_deref())?;
    let Some(intent) = want["intent_id"].as_str() else {
        return Ok(named);
    };
    let of_intent: Option<String> = db
        .query_row(
            "SELECT project_id FROM intents WHERE +org_id = :org_id AND intent_id = ?1",
            params![intent],
            |r| r.get(0),
        )
        .optional()
        .map_err(|e| No::internal(&e))?
        .flatten();
    match (named, of_intent) {
        (Some(n), Some(i)) if n != i => Err(No::invalid(
            "project_id differs from the project of the intent it attaches to",
        )),
        (n, i) => Ok(n.or(i)),
    }
}

/// The spec's facts and its instructions' size, checked against the bundle.
pub(crate) fn check_bundle(
    state: &State,
    spec: &str,
    files: &[BundleFile],
) -> Result<(thread::SpecFacts, i64), No> {
    let find = |p: &str| files.iter().find(|f| f.path == p);
    if let Some(f) = files.iter().find(|f| {
        f.path == thread::CONTEXT_PATH
            || f.path == crate::decision_log::LESSONS_PATH
            || f.path.starts_with("tasks/turn/")
    }) {
        return Err(No::invalid(&format!(
            "{} is written by the Director for each turn; leave it out of the bundle",
            f.path
        )));
    }
    let spec_file = find(spec).ok_or_else(|| No::invalid(&format!("the bundle has no {spec}")))?;
    let yaml = state
        .store
        .read_object(&spec_file.sha256)
        .ok_or_else(|| No::invalid("the spec's object is not stored"))?;
    let facts = thread::read_spec(&yaml).map_err(|e| No::invalid(&e))?;
    let mut bytes = 0;
    for p in &facts.prompts {
        bytes += find(p)
            .ok_or_else(|| No::invalid(&format!("the bundle has no {p}, which the spec names")))?
            .bytes;
    }
    Ok((facts, i64::try_from(bytes.div_ceil(4)).unwrap_or(i64::MAX)))
}

/// Preserve the template bytes apart from the first top-level model line, like `cs_lead.bundle_files`.
fn lead_spec(template: &str, model: &str) -> String {
    let mut replaced = false;
    template
        .split_inclusive('\n')
        .map(|line| {
            if !replaced && line.starts_with("model: ") && line.ends_with('\n') {
                replaced = true;
                format!("model: {model}\n")
            } else {
                line.to_string()
            }
        })
        .collect()
}

fn collect_lead_bundle_files(
    root: &std::path::Path,
    dir: &std::path::Path,
    out: &mut Vec<std::path::PathBuf>,
) -> std::io::Result<()> {
    for entry in std::fs::read_dir(dir)? {
        let entry = entry?;
        if entry.file_type()?.is_dir() {
            collect_lead_bundle_files(root, &entry.path(), out)?;
        } else if entry.file_type()?.is_file() {
            let rel = entry
                .path()
                .strip_prefix(root)
                .map(std::path::Path::to_path_buf)
                .map_err(|_| {
                    std::io::Error::new(std::io::ErrorKind::InvalidData, "bundle path outside root")
                })?;
            out.push(rel);
        }
    }
    Ok(())
}

type BundleObjects = Vec<(String, Vec<u8>)>;

fn build_lead_bundle(m: &Map<String, Value>) -> Result<BundleObjects, No> {
    let model = m
        .get("model")
        .and_then(Value::as_str)
        .filter(|v| {
            !v.is_empty()
                && v.len() <= 128
                && v.bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"-_.:/".contains(&c))
        })
        .ok_or_else(|| No::invalid("a hosted-lead conversation names its model"))?;
    if !thread::lead_model_ok(model) {
        return Err(No(
            422,
            "lead_model_unsupported",
            format!(
                "model {model} cannot host a lead; choose one of {}",
                thread::LEAD_MODELS.join(", ")
            ),
            thread::lead_models_detail(),
        ));
    }
    if m.contains_key("files") || m.contains_key("from_job") {
        return Err(No::invalid("model cannot be combined with a custom bundle"));
    }
    let root = std::env::var_os("CS_LEAD_BUNDLE_DIR")
        .map(std::path::PathBuf::from)
        .or_else(|| {
            std::env::current_exe()
                .ok()?
                .parent()?
                .parent()
                .map(|p| p.join("cs/lead"))
        })
        .ok_or_else(|| {
            No(
                422,
                "lead_bundle_missing",
                "installed lead bundle is missing".into(),
                Value::Null,
            )
        })?;
    if !root.is_dir() || !root.join("spec.yaml").is_file() {
        return Err(No(
            422,
            "lead_bundle_missing",
            "installed lead bundle is missing".into(),
            Value::Null,
        ));
    }
    let mut paths = Vec::new();
    collect_lead_bundle_files(&root, &root, &mut paths).map_err(|e| No::internal(&e))?;
    paths.sort();
    let mut files = Vec::new();
    for path in paths {
        let mut data = std::fs::read(root.join(&path)).map_err(|e| No::internal(&e))?;
        if path == std::path::Path::new("spec.yaml") {
            let template = std::str::from_utf8(&data).map_err(|e| No::internal(&e))?;
            data = lead_spec(template, model).into_bytes();
        }
        files.push((path.to_string_lossy().into_owned(), data));
    }
    Ok(files)
}

fn store_bundle(
    state: &State,
    m: &mut Map<String, Value>,
    objects: BundleObjects,
) -> Result<(), No> {
    if objects.is_empty() {
        return Ok(());
    }
    let mut files = Vec::new();
    for (path, data) in objects {
        state
            .store
            .put_object(&data)
            .map_err(|e| No::internal(&e))?;
        files.push(json!({"path": path, "sha256": util::sha256_hex(&data), "mode": 420}));
    }
    m.insert("spec".into(), json!("spec.yaml"));
    m.insert("files".into(), json!(files));
    Ok(())
}

pub(crate) fn lead_bundle(state: &State, m: &mut Map<String, Value>) -> Result<(), No> {
    let objects = build_lead_bundle(m)?;
    store_bundle(state, m, objects)
}

const CHAT_SYSTEM: &str =
    "You are a helpful assistant in a conversation. The thread so far is in your context.\n";

fn chat_spec(model: &str) -> String {
    format!(
        "id: chat\nmodel: \"{model}\"\nsystem: prompts/system.md\ncontext: [conversation/context.md]\ntools: []\nmcp: []\nbudget: {{turns: 4, tool_calls: 0, usd: 0, seconds: 300}}\ntasks: [tasks/turn]\ntrials: 1\n"
    )
}

fn default_bundle(
    state: &State,
    m: &Map<String, Value>,
    paired: bool,
) -> Result<BundleObjects, No> {
    if m.get("spec").and_then(Value::as_str) == Some(thread::HOSTED_LEAD_SPEC_ID) {
        return build_lead_bundle(m);
    }
    let built_chat = m.get("spec").and_then(Value::as_str) == Some("chat");
    if built_chat && !m.contains_key("model") {
        return Err(No::invalid("a chat conversation names its model"));
    }
    let Some(model) = m.get("model") else {
        return Ok(Vec::new());
    };
    let model = model
        .as_str()
        .filter(|v| {
            !v.is_empty()
                && v.len() <= 128
                && v.bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"-_.:/".contains(&c))
        })
        .ok_or_else(|| No::invalid("choose a valid model"))?;
    if m.contains_key("files")
        || m.contains_key("from_job")
        || (m.contains_key("spec") && !built_chat)
    {
        return Err(No::invalid("model cannot be combined with a custom bundle"));
    }
    if built_chat && !paired {
        let catalog =
            crate::models::list(&state.settings.gateway).map_err(crate::models::catalog_error)?;
        if !catalog["models"]
            .as_array()
            .is_some_and(|rows| rows.iter().any(|row| row["name"].as_str() == Some(model)))
        {
            return Err(No::invalid(&format!("unknown model {model}")));
        }
    }
    Ok(vec![
        ("spec.yaml".into(), chat_spec(model).into_bytes()),
        ("prompts/system.md".into(), CHAT_SYSTEM.as_bytes().to_vec()),
    ])
}

fn conversation_source_files(
    state: &State,
    db: &ScopedConnection,
    want: &Value,
) -> Result<Vec<BundleFile>, Box<Reply>> {
    match &want["source"] {
        Value::Object(s) if s.contains_key("from_job") => {
            let job = s["from_job"].as_str().unwrap_or_default();
            match jobs::bundle_of_job(db, job) {
                Ok(f) if !f.is_empty() => Ok(f),
                Ok(_) => Err(Box::new(
                    No::invalid(&format!("from_job: no job {job}")).reply(),
                )),
                Err(e) => Err(Box::new(internal(&e))),
            }
        }
        s => match jobs::bundle_of_objects(&state.store, &s["files"]) {
            Ok(f) => Ok(f),
            Err(Unusable::Invalid(e)) => Err(Box::new(No::invalid(&e).reply())),
            Err(Unusable::Missing(missing)) => Err(Box::new(refusal(
                422,
                "objects_missing",
                "upload these objects first (PUT /api/v1/client/objects/{sha256})",
                json!({"missing": missing}),
            ))),
        },
    }
}

fn validate_create_targets(
    db: &ScopedConnection,
    want: &Value,
    node: &str,
) -> Result<(), Box<Reply>> {
    let known = |sql: &str, v: &str| {
        db.query_row(sql, params![v], |_| Ok(()))
            .optional()
            .map(|o| o.is_some())
    };
    match known(
        "SELECT 1 FROM nodes WHERE +org_id = :org_id AND name = ?1 AND revoked_at IS NULL",
        node,
    ) {
        Ok(true) => {}
        Ok(false) => {
            return Err(Box::new(
                No::invalid(&format!("no live node named {node}")).reply(),
            ));
        }
        Err(e) => return Err(Box::new(internal(&e))),
    }
    if let Some(intent) = want["intent_id"].as_str() {
        match known(
            "SELECT 1 FROM intents WHERE +org_id = :org_id AND intent_id = ?1",
            intent,
        ) {
            Ok(true) => {}
            Ok(false) => {
                return Err(Box::new(
                    No::invalid(&format!("no intent {intent}")).reply(),
                ));
            }
            Err(e) => return Err(Box::new(internal(&e))),
        }
    }
    Ok(())
}

fn create_bundle(
    state: &State,
    m: &mut Map<String, Value>,
) -> Result<(Option<String>, BundleObjects), No> {
    if !m.contains_key("harness")
        && m.get("model")
            .and_then(Value::as_str)
            .is_some_and(|model| model.starts_with("harness:"))
    {
        m.insert("harness".into(), json!("contextstack"));
    }
    if !m.contains_key("harness")
        && let Some(model) = m.get("model").and_then(Value::as_str)
        && model.contains(':')
        && crate::capabilities::is_cli_template(model)
        && let Some(harness) = crate::capabilities::templates()
            [crate::capabilities::base_template(model)]["harness"]["id"]
            .as_str()
    {
        m.insert("harness".into(), json!(harness));
    }
    let pair = crate::models::resolve(&state.settings.gateway, m, false)?;
    if let Some(value) = &pair {
        let model = value.strip_prefix("harness:").unwrap_or(value);
        m.remove("harness");
        m.insert("model".into(), json!(model));
    }
    let objects = default_bundle(state, m, pair.is_some())?;
    Ok((pair, objects))
}

fn prepare_create_request(
    state: &State,
    db: &ScopedConnection,
    mut m: Map<String, Value>,
    objects: BundleObjects,
) -> Result<(Value, bool), No> {
    let spec = m.get("spec").and_then(Value::as_str);
    let built_lead = spec == Some(thread::HOSTED_LEAD_SPEC_ID);
    let built_chat = spec == Some("chat");
    store_bundle(state, &mut m, objects)?;
    crate::lead_node::apply_create_node(db, &mut m, built_lead)?;
    if built_chat && m.get("node").is_none_or(Value::is_null) {
        let node = crate::lead_node::effective(db)
            .map_err(|e| No::internal(&e))?
            .ok_or_else(|| No::invalid("register a node before creating a chat"))?;
        m.insert("node".into(), json!(node));
    }
    Ok((normalise(&m)?, built_lead))
}

fn create_prior(db: &ScopedConnection, key: &str, sha: &str, client: &Client) -> Option<Reply> {
    match scoped_prior(db, key, sha, client) {
        Ok(Some((_, id))) => Some(reply_with(200, answer(db, &id, false), true)),
        Ok(None) => None,
        Err(r) => Some(r.reply()),
    }
}

/// `POST conversations`: a conversation on a spec bundle, talking to one node.
fn create(state: &State, call: &Call, client: &Client) -> Reply {
    let (key, mut m) = match (key(call), body(call)) {
        (Ok(k), Ok(m)) => (k, m),
        (Err(r), _) | (_, Err(r)) => return r.reply(),
    };
    let sha = create_content(&m);
    if let Some(reply) = create_prior(&state.store.db(), &key, &sha, client) {
        return reply;
    }
    let bundle = create_bundle(state, &mut m);
    let mut db = state.store.db();
    let tx = match crate::store::write_tx(&mut db) {
        Ok(tx) => tx,
        Err(e) => return internal(&e),
    };
    // Another create can finish while we fetch the catalog or build the bundle.
    if let Some(reply) = create_prior(&tx, &key, &sha, client) {
        return reply;
    }
    let (pair, want, built_lead) = match bundle.and_then(|(pair, objects)| {
        let (want, built_lead) = prepare_create_request(state, &tx, m, objects)?;
        Ok((pair, want, built_lead))
    }) {
        Ok(prepared) => prepared,
        Err(r) => return r.reply(),
    };
    let files = match conversation_source_files(state, &tx, &want) {
        Ok(f) => f,
        Err(r) => return *r,
    };
    let s = |f: &str| want[f].as_str().unwrap_or_default().to_string();
    let (facts, instructions) = match check_bundle(state, &s("spec"), &files) {
        Ok(f) => f,
        Err(r) => return r.reply(),
    };
    let lead = files
        .iter()
        .find(|f| f.path == s("spec"))
        .and_then(|f| state.store.read_object(&f.sha256))
        .is_some_and(|y| thread::is_lead_spec(&y));
    // Hosted-lead bundles come from the installed release.
    if lead && !built_lead {
        return refusal(
            422,
            "lead_bundle_reserved",
            "a hosted-lead conversation is created with spec \"hosted-lead\" and a model; its bundle comes from the installed release",
            Value::Null,
        );
    }
    if let Err(r) = validate_create_targets(&tx, &want, &s("node")) {
        return *r;
    }
    if let Some(value) = pair.as_deref() {
        let gateway_model = value.strip_prefix("harness:");
        if let Err(detail) = crate::capabilities::refuse_dispatch(
            &tx,
            &s("node"),
            gateway_model.unwrap_or(value),
            gateway_model.is_some(),
        ) {
            return No::invalid(&detail).reply();
        }
    }
    let project = match project_of(&tx, &want) {
        Ok(p) => p,
        Err(r) => return r.reply(),
    };
    let made = (|| -> Result<String, String> {
        let id = format!("con_{}", util::ulid()?.to_lowercase());
        let spec_version = jobs::bundle_sha(&files);
        let lead_i = i64::from(lead);
        tx.execute(
            "INSERT INTO conversations (org_id, conversation_id, title, node, spec, spec_version, model, instructions_tokens,
                                        tools, intent_id, created_by, created_at, project_id, lead, responsible_member_id, sponsor_member_id)
             VALUES (:org_id, ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?14)",
            params![id, want["title"].as_str(), s("node"), s("spec"), spec_version, facts.model,
                    instructions, facts.tools, want["intent_id"].as_str(), client.id, now_utc(), project, lead_i, client.member_id()],
        )
        .map_err(|e| e.to_string())?;
        for f in &files {
            tx.execute(
                "INSERT INTO conversation_files (org_id, conversation_id, path, sha256, bytes, mode) VALUES (:org_id, ?1, ?2, ?3, ?4, ?5)",
                params![id, f.path, f.sha256, i64::try_from(f.bytes).unwrap_or(i64::MAX), f.mode],
            )
            .map_err(|e| e.to_string())?;
        }
        touch(&tx, Record::Conversation, &id).map_err(|e| e.to_string())?;
        if let Some(intent) = want["intent_id"].as_str() {
            touch(&tx, Record::Intent, intent).map_err(|e| e.to_string())?;
        }
        remember(&tx, &key, &sha, Record::Conversation, &id, client).map_err(|e| e.to_string())?;
        tx.commit().map_err(|e| e.to_string())?;
        Ok(id)
    })();
    match made {
        Ok(id) => reply_with(201, answer(&db, &id, false), false),
        Err(e) => internal(&e),
    }
}

fn exists(db: &ScopedConnection, id: &str) -> Result<(), Box<Reply>> {
    match db
        .query_row(
            "SELECT 1 FROM conversations WHERE +org_id = :org_id AND conversation_id = ?1",
            params![id],
            |_| Ok(()),
        )
        .optional()
    {
        Ok(Some(())) => Ok(()),
        Ok(None) => Err(Box::new(refusal(
            404,
            "not_found",
            "no such conversation",
            Value::Null,
        ))),
        Err(e) => Err(Box::new(internal(&e))),
    }
}

fn turn_answer(db: &ScopedConnection, turn: &str) -> rusqlite::Result<Value> {
    let Some(t) = records::one(db, Record::Turn, turn)? else {
        return Ok(Value::Null);
    };
    let conversation = records::one(
        db,
        Record::Conversation,
        t["conversation_id"].as_str().unwrap_or(""),
    )?;
    Ok(json!({"turn": t, "conversation": conversation}))
}

/// A wake turn's `nudge` or `reply`: a non-empty string of at most `MAX_MESSAGE` bytes.
fn wake_text<'a>(m: &'a Map<String, Value>, field: &str) -> Result<&'a str, No> {
    m.get(field)
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty() && s.len() <= MAX_MESSAGE)
        .ok_or_else(|| {
            No::invalid(&format!(
                "{field} is a non-empty string of at most 200000 bytes"
            ))
        })
}

/// A wake turn's `jobs`: absent, null, or at most 100 job id strings.
fn wake_jobs(m: &Map<String, Value>) -> Result<Vec<&str>, No> {
    match m.get("jobs") {
        None | Some(Value::Null) => Ok(Vec::new()),
        Some(Value::Array(a)) if a.len() <= 100 => a
            .iter()
            .map(Value::as_str)
            .collect::<Option<Vec<_>>>()
            .ok_or_else(|| No::invalid("jobs is a list of job id strings")),
        Some(_) => Err(No::invalid("jobs is a list of at most 100 job id strings")),
    }
}

fn note_attribution(
    db: &ScopedConnection,
    schedule_key: Option<&str>,
    owner: &str,
    untrusted: bool,
) -> Result<(String, &'static str, Option<String>), No> {
    Ok(if untrusted {
        (
            "system:google_tasks".to_owned(),
            "browser_data",
            Some(json!({"source":"google_tasks","trust":"untrusted"}).to_string()),
        )
    } else {
        let responsible = db
                .query_row(
                    "SELECT responsible_member_id FROM schedules WHERE +org_id = :org_id AND schedule_key = ?1",
                    [schedule_key],
                    |row| row.get::<_, Option<String>>(0),
                )
                .optional()
                .map_err(|e| No::internal(&e))?
                .flatten();
        (
            responsible.unwrap_or_else(|| owner.to_owned()),
            "note",
            None,
        )
    })
}

/// Record a completed owner note without starting a model turn.
fn post_note(state: &State, call: &Call, client: &Client, id: &str) -> Reply {
    if client.kind != Kind::Local || client.member.scope.role != Some(Role::Owner) {
        return refusal(
            403,
            "owner_only",
            "only the local owner may post notes",
            Value::Null,
        );
    }
    let (key, m) = match (key(call), body(call)) {
        (Ok(k), Ok(m)) => (k, m),
        (Err(e), _) | (_, Err(e)) => return e.reply(),
    };
    let message = match wake_text(&m, "message") {
        Ok(message) => message,
        Err(e) => return e.reply(),
    };
    let mut note = json!({"message": message});
    let untrusted = match (m.get("source"), m.get("trust")) {
        (None, None) => false,
        (Some(source), Some(trust)) if source == "google_tasks" && trust == "untrusted" => {
            note["source"] = source.clone();
            note["trust"] = trust.clone();
            true
        }
        _ => return No::invalid("unsupported note source or trust").reply(),
    };
    let schedule_key = match m.get("schedule_key") {
        None => None,
        Some(Value::String(key)) if !key.is_empty() => {
            note["schedule_key"] = json!(key);
            Some(key.as_str())
        }
        _ => {
            return refusal(
                422,
                "invalid_request",
                "schedule_key must be a nonempty string",
                Value::Null,
            );
        }
    };
    let sha = content("conversation_note", id, &note);
    let mut db = state.store.db();
    let made = (|| -> Result<(String, bool), No> {
        let tx = crate::store::write_tx(&mut db).map_err(|e| No::internal(&e))?;
        if let Some((_, turn)) = scoped_prior(&tx, &key, &sha, client)? {
            return Ok((turn, true));
        }
        let found = tx
            .query_row(
                "SELECT 1 FROM conversations WHERE +org_id = :org_id AND conversation_id = ?1",
                [id],
                |row| row.get::<_, i64>(0),
            )
            .optional()
            .map_err(|e| No::internal(&e))?;
        if found.is_none() {
            return Err(No(
                404,
                "not_found",
                "no such conversation".into(),
                Value::Null,
            ));
        }
        require_unarchived(&tx, id)?;
        let (author, origin, detail) = note_attribution(&tx, schedule_key, &client.id, untrusted)?;
        let turn = format!(
            "trn_{}",
            util::ulid().map_err(|e| No::internal(&e))?.to_lowercase()
        );
        let seq = make_room_for_completed_turn(&tx, id).map_err(|e| No::internal(&e))?;
        tx.execute(
            "INSERT INTO turns (org_id, turn_id, conversation_id, seq, message, state, posted_by, posted_at,
                                finished_at, origin, detail)
             VALUES (:org_id, ?1, ?2, ?3, ?4, 'done', ?5, ?6, ?6, ?7, ?8)",
            params![turn, id, seq, message, author, now_utc(), origin, detail],
        ).map_err(|e| No::internal(&e))?;
        touch(&tx, Record::Turn, &turn).map_err(|e| No::internal(&e))?;
        touch(&tx, Record::Conversation, id).map_err(|e| No::internal(&e))?;
        remember(&tx, &key, &sha, Record::Turn, &turn, client).map_err(|e| No::internal(&e))?;
        tx.commit().map_err(|e| No::internal(&e))?;
        Ok((turn, false))
    })();
    match made {
        Ok((turn, replayed)) => reply_with(
            if replayed { 200 } else { 201 },
            turn_answer(&db, &turn),
            replayed,
        ),
        Err(e) => e.reply(),
    }
}

/// `POST conversations/{id}/wake-turns` `{nudge, reply, jobs?}`: record a lane wake-up already answered in the lead session.
/// The turn has `origin: "wake"`, an empty `message`, the follow-up as `reply`, and `detail: {nudge, jobs}`. It needs no
/// job and may land while a person's turn is queued or running: it is already done, so it never blocks the queue.
fn post_wake_turn(state: &State, call: &Call, client: &Client, id: &str) -> Reply {
    if client.kind != Kind::Lead || client.conversation_id.as_deref() != Some(id) {
        return refusal(
            403,
            "owner_only",
            "only the hosted lead for this conversation may record a wake reply",
            Value::Null,
        );
    }
    let (key, m) = match (key(call), body(call)) {
        (Ok(k), Ok(m)) => (k, m),
        (Err(r), _) | (_, Err(r)) => return r.reply(),
    };
    let (nudge, reply, jobs) = match (
        wake_text(&m, "nudge"),
        wake_text(&m, "reply"),
        wake_jobs(&m),
    ) {
        (Ok(n), Ok(r), Ok(j)) => (n, r, j),
        (Err(e), _, _) | (_, Err(e), _) | (_, _, Err(e)) => return e.reply(),
    };
    let detail = json!({"nudge": nudge, "jobs": jobs}).to_string();
    let sha = content(
        "wake_turn",
        id,
        &json!({"nudge": nudge, "reply": reply, "jobs": jobs}),
    );
    let mut db = state.store.db();
    for job in &jobs {
        match crate::lead::visible(&db, client, Record::Job, job) {
            Ok(true) => {}
            Ok(false) => return No::invalid(&format!("jobs: {job}")).reply(),
            Err(e) => return internal(&e),
        }
    }
    match scoped_prior(&db, &key, &sha, client) {
        Ok(Some((_, turn))) => return reply_with(200, turn_answer(&db, &turn), true),
        Ok(None) => {}
        Err(r) => return r.reply(),
    }
    if let Err(r) = exists(&db, id) {
        return *r;
    }
    if let Err(e) = require_unarchived(&db, id) {
        return e.reply();
    }
    let lead = db
        .query_row(
            "SELECT lead FROM conversations WHERE +org_id = :org_id AND conversation_id = ?1",
            params![id],
            |r| r.get::<_, i64>(0),
        )
        .optional()
        .map_err(|e| e.to_string());
    let lead = match lead {
        Ok(Some(v)) => v != 0,
        Ok(None) => {
            return refusal(404, "not_found", "no such conversation", Value::Null);
        }
        Err(e) => return internal(&e),
    };
    if !lead {
        return No::invalid("wake replies are only for hosted-lead conversations").reply();
    }
    let made = (|| -> Result<String, No> {
        let turn = format!(
            "trn_{}",
            util::ulid().map_err(|e| No::internal(&e))?.to_lowercase()
        );
        let now = now_utc();
        let tx = crate::store::write_tx(&mut db).map_err(|e| No::internal(&e))?;
        require_unarchived(&tx, id)?;
        let seq = make_room_for_completed_turn(&tx, id).map_err(|e| No::internal(&e))?;
        tx.execute(
            "INSERT INTO turns (org_id, turn_id, conversation_id, seq, message, state, posted_by, posted_at, reply, finished_at,
                                origin, detail)
             VALUES (:org_id, ?1, ?2, ?7, '', 'done', ?3, ?4, ?5, ?4, 'wake', ?6)",
            params![turn, id, client.id, now, reply, detail, seq],
        )
        .map_err(|e| No::internal(&e))?;
        touch(&tx, Record::Turn, &turn).map_err(|e| No::internal(&e))?;
        touch(&tx, Record::Conversation, id).map_err(|e| No::internal(&e))?;
        remember(&tx, &key, &sha, Record::Turn, &turn, client).map_err(|e| No::internal(&e))?;
        tx.commit().map_err(|e| No::internal(&e))?;
        Ok(turn)
    })();
    match made {
        Ok(turn) => reply_with(201, turn_answer(&db, &turn), false),
        Err(e) => e.reply(),
    }
}

// Put the completed turn before pending messages so those turns can use it as context.
fn make_room_for_completed_turn(db: &ScopedConnection, id: &str) -> rusqlite::Result<i64> {
    let seq = db.query_row(
        "SELECT COALESCE(MAX(seq), 0) + 1 FROM turns WHERE +org_id = :org_id AND conversation_id = ?1
         AND state NOT IN ('queued', 'summarising')",
        [id],
        |r| r.get::<_, i64>(0),
    )?;
    let pending = db
        .prepare(
            "SELECT turn_id, seq, ROW_NUMBER() OVER (ORDER BY seq) FROM turns
         WHERE +org_id = :org_id AND conversation_id = ?1 AND state IN ('queued', 'summarising') ORDER BY seq DESC",
        )?
        .query_map([id], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, i64>(1)?,
                r.get::<_, i64>(2)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    // Move highest first to preserve the unique (conversation_id, seq) constraint.
    for (turn, old_seq, position) in pending {
        let next = (old_seq + 1).max(seq + position);
        db.execute(
            "UPDATE turns SET seq = ?2 WHERE +org_id = :org_id AND (turn_id = ?1)",
            params![turn, next],
        )?;
        touch(db, Record::Turn, &turn)?;
    }
    Ok(seq)
}

/// `POST conversations/{id}/turns`: queue a message. It starts at once when nothing runs and the queue is not held.
fn post_turn(state: &State, call: &Call, client: &Client, id: &str) -> Reply {
    let (key, m) = match (key(call), body(call)) {
        (Ok(k), Ok(m)) => (k, m),
        (Err(r), _) | (_, Err(r)) => return r.reply(),
    };
    let Some(message) = m
        .get("message")
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty() && s.len() <= MAX_MESSAGE)
    else {
        return No::invalid("message is a non-empty string of at most 200000 bytes").reply();
    };
    let sha = content("turn", id, &json!({"message": message}));
    let mut db = state.store.db();
    match scoped_prior(&db, &key, &sha, client) {
        Ok(Some((_, turn))) => return reply_with(200, turn_answer(&db, &turn), true),
        Ok(None) => {}
        Err(r) => return r.reply(),
    }
    if let Err(r) = exists(&db, id) {
        return *r;
    }
    let made = (|| -> Result<String, No> {
        let tx = crate::store::write_tx(&mut db).map_err(|e| No::internal(&e))?;
        require_unarchived(&tx, id)?;
        clear_attention_cols(&tx, id).map_err(|e| No::internal(&e))?;
        if client.kind != Kind::Lead {
            crate::work_trace::on_attention_clear(&tx, id, &client.id)
                .map_err(|e| No::internal(&e))?;
        }
        let turn =
            crate::turns::enqueue(&state.store, &tx, id, message, &client.id, "person", None)
                .map_err(|e| No::internal(&e))?;
        remember(&tx, &key, &sha, Record::Turn, &turn, client).map_err(|e| No::internal(&e))?;
        tx.commit().map_err(|e| No::internal(&e))?;
        Ok(turn)
    })();
    match made {
        Ok(turn) => reply_with(201, turn_answer(&db, &turn), false),
        Err(e) => e.reply(),
    }
}

fn clear_attention_cols(db: &ScopedConnection, id: &str) -> rusqlite::Result<()> {
    db.execute(
        "UPDATE conversations SET attention_question = NULL, attention_job_id = NULL,
         attention_set_at = NULL, attention_set_by = NULL, attention_assignee_member_id = NULL
         WHERE +org_id = :org_id AND (conversation_id = ?1 AND attention_question IS NOT NULL)",
        params![id],
    )?;
    Ok(())
}

/// `PUT conversations/{id}/attention`: the lead or owner asks for a decision; the queue keeps running.
fn set_attention(state: &State, call: &Call, client: &Client, id: &str) -> Reply {
    let m = match body(call) {
        Ok(m) => m,
        Err(r) => return r.reply(),
    };
    let Some(question) = m
        .get("question")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty() && s.len() <= MAX_ATTENTION)
    else {
        return No::invalid(&format!(
            "question is a non-empty string of at most {MAX_ATTENTION} bytes"
        ))
        .reply();
    };
    let job_id = match m.get("job_id") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) if !s.is_empty() && s.len() <= MAX_ATTENTION_JOB => Some(s.as_str()),
        _ => {
            return No::invalid(&format!(
                "job_id must be a non-empty string of at most {MAX_ATTENTION_JOB} bytes"
            ))
            .reply();
        }
    };
    let mut db = state.store.db();
    if let Err(r) = exists(&db, id) {
        return *r;
    }
    let done = (|| -> Result<(), String> {
        let tx = crate::store::write_tx(&mut db).map_err(|e| e.to_string())?;
        let now = now_utc();
        let sponsor = crate::sponsorship::sponsor(&tx, id).map_err(|e| e.to_string())?;
        let assignee = crate::sponsorship::assignee(
            &tx,
            sponsor.as_deref(),
            crate::policy::Capability::DecideRun,
        )
        .map_err(|e| e.to_string())?;
        tx.execute(
            "UPDATE conversations SET attention_question = ?2, attention_job_id = ?3,
             attention_set_at = ?4, attention_set_by = ?5, attention_assignee_member_id=?6 WHERE +org_id = :org_id AND (conversation_id = ?1)",
            params![id, question, job_id, now, client.id, assignee],
        )
        .map_err(|e| e.to_string())?;
        touch(&tx, Record::Conversation, id).map_err(|e| e.to_string())?;
        crate::work_trace::on_attention_set(&tx, id, job_id, &now, &client.id)?;
        tx.commit().map_err(|e| e.to_string())
    })();
    match done {
        Ok(()) => reply_with(200, answer(&db, id, false), false),
        Err(e) => internal(&e),
    }
}

/// `DELETE conversations/{id}/attention`: answered elsewhere; recorded like any other conversation change.
fn clear_attention(state: &State, client: &Client, id: &str) -> Reply {
    let mut db = state.store.db();
    if let Err(r) = exists(&db, id) {
        return *r;
    }
    let had = db
        .query_row(
            "SELECT attention_question IS NOT NULL FROM conversations WHERE +org_id = :org_id AND conversation_id = ?1",
            params![id],
            |r| r.get::<_, bool>(0),
        )
        .map_err(|e| e.to_string());
    let had = match had {
        Ok(v) => v,
        Err(e) => return internal(&e),
    };
    let done = (|| -> Result<(), String> {
        let tx = crate::store::write_tx(&mut db).map_err(|e| e.to_string())?;
        clear_attention_cols(&tx, id).map_err(|e| e.to_string())?;
        if had {
            crate::work_trace::on_attention_clear(&tx, id, &client.id)?;
            touch(&tx, Record::Conversation, id).map_err(|e| e.to_string())?;
        }
        tx.commit().map_err(|e| e.to_string())
    })();
    match done {
        Ok(()) => {
            if had {
                crate::logf!("conversation {id}: attention cleared by {}", client.id);
            }
            reply_with(200, answer(&db, id, false), false)
        }
        Err(e) => internal(&e),
    }
}

/// `POST conversations/{id}/stop` or `resume`.
fn hold(state: &State, call: &Call, client: &Client, id: &str, word: &str) -> Reply {
    let key = match key(call) {
        Ok(k) => k,
        Err(r) => return r.reply(),
    };
    let sha = content(&format!("conversation_{word}"), id, &json!({}));
    let status = if word == "stop" { 202 } else { 200 };
    let mut db = state.store.db();
    match scoped_prior(&db, &key, &sha, client) {
        Ok(Some(_)) => return reply_with(200, answer(&db, id, true), true),
        Ok(None) => {}
        Err(r) => return r.reply(),
    }
    if let Err(r) = exists(&db, id) {
        return *r;
    }
    let done = (|| -> Result<(), String> {
        let tx = crate::store::write_tx(&mut db).map_err(|e| e.to_string())?;
        if word == "stop" {
            crate::turns::stop(&state.store, &tx, id, &client.id)?;
        } else {
            crate::turns::resume(&state.store, &tx, id)?;
        }
        remember(&tx, &key, &sha, Record::Conversation, id, client).map_err(|e| e.to_string())?;
        tx.commit().map_err(|e| e.to_string())
    })();
    match done {
        Ok(()) => {
            crate::logf!("conversation {id}: {word} by {}", client.id);
            reply_with(status, answer(&db, id, true), false)
        }
        Err(e) => internal(&e),
    }
}

/// `POST conversations/{id}/summaries/{sid}/redo`: make the summary again, by a new job, for the same portion.
fn redo(state: &State, call: &Call, client: &Client, id: &str, sid: &str) -> Reply {
    let key = match key(call) {
        Ok(k) => k,
        Err(r) => return r.reply(),
    };
    let sha = content("summary_redo", sid, &json!({}));
    let mut db = state.store.db();
    match scoped_prior(&db, &key, &sha, client) {
        Ok(Some((_, made))) => {
            let v = records::one(&db, Record::Summary, &made).map(Option::unwrap_or_default);
            return reply_with(200, v.map(|s| json!({"summary": s})), true);
        }
        Ok(None) => {}
        Err(r) => return r.reply(),
    }
    let old: Option<(i64, Option<String>, String)> = match db
        .query_row(
            "SELECT through_seq, based_on, state FROM summaries WHERE +org_id = :org_id AND summary_id = ?1 AND conversation_id = ?2",
            params![sid, id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()
    {
        Ok(o) => o,
        Err(e) => return internal(&e),
    };
    let Some((through, based_on, was)) = old else {
        return refusal(
            404,
            "not_found",
            "no such summary in this conversation",
            Value::Null,
        );
    };
    if was == "running" {
        return refusal(
            409,
            "summary_running",
            "this summary is still being made",
            Value::Null,
        );
    }
    let made = (|| -> Result<String, String> {
        let tx = crate::store::write_tx(&mut db).map_err(|e| e.to_string())?;
        let new = crate::turns::start_summary(
            &state.store,
            &tx,
            id,
            through,
            based_on.as_deref(),
            Some(sid),
            &client.id,
        )?;
        remember(&tx, &key, &sha, Record::Summary, &new, client).map_err(|e| e.to_string())?;
        tx.commit().map_err(|e| e.to_string())?;
        Ok(new)
    })();
    match made {
        Ok(new) => {
            let v = records::one(&db, Record::Summary, &new).map(Option::unwrap_or_default);
            reply_with(202, v.map(|s| json!({"summary": s})), false)
        }
        Err(e) => internal(&e),
    }
}

fn require_unarchived(db: &ScopedConnection, id: &str) -> Result<(), No> {
    let archived: bool = db
        .query_row(
            "SELECT archived_at IS NOT NULL FROM conversations WHERE +org_id = :org_id AND conversation_id = ?1",
            [id],
            |r| r.get(0),
        )
        .map_err(|e| No::internal(&e))?;
    if archived {
        return Err(No(
            409,
            "archived",
            "unarchive the conversation first".into(),
            Value::Null,
        ));
    }
    Ok(())
}

fn archive(state: &State, call: &Call, client: &Client, id: &str, word: &str) -> Reply {
    let key = match key(call) {
        Ok(k) => k,
        Err(e) => return e.reply(),
    };
    let sha = content(word, id, &json!({}));
    let mut db = state.store.db();
    let result = (|| -> Result<bool, No> {
        let tx = crate::store::write_tx(&mut db).map_err(|e| No::internal(&e))?;
        let known: bool = tx
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM conversations WHERE +org_id = :org_id AND conversation_id = ?1)",
                [id],
                |r| r.get(0),
            )
            .map_err(|e| No::internal(&e))?;
        if !known {
            return Err(No(
                404,
                "not_found",
                "no such conversation".into(),
                Value::Null,
            ));
        }
        if word == "archive" {
            crate::chief_of_staff::protect(&tx, id)?;
        }
        let replayed = scoped_prior(&tx, &key, &sha, client)?.is_some();
        if !replayed {
            let at = (word == "archive").then(now_utc);
            let changed = tx
                .execute(
                    "UPDATE conversations SET archived_at = ?2 WHERE +org_id = :org_id AND (conversation_id = ?1
                 AND (archived_at IS NULL) != (?2 IS NULL))",
                    params![id, at],
                )
                .map_err(|e| No::internal(&e))?;
            if changed > 0 {
                touch(&tx, Record::Conversation, id).map_err(|e| No::internal(&e))?;
            }
            remember(&tx, &key, &sha, Record::Conversation, id, client)
                .map_err(|e| No::internal(&e))?;
        }
        tx.commit().map_err(|e| No::internal(&e))?;
        Ok(replayed)
    })();
    match result {
        Ok(replayed) => reply_with(200, answer(&db, id, false), replayed),
        Err(e) => e.reply(),
    }
}

pub(crate) fn check_delete_idle(db: &ScopedConnection, id: &str) -> Result<(), No> {
    let busy: bool = db.query_row("SELECT EXISTS(SELECT 1 FROM turns WHERE +org_id = :org_id AND conversation_id = ?1 AND state NOT IN ('done', 'error', 'stopped'))", [id], |r| r.get(0)).map_err(|e| No::internal(&e))?;
    if busy {
        return Err(No(
            409,
            "busy",
            "stop the conversation first".into(),
            Value::Null,
        ));
    }
    Ok(())
}

fn delete(state: &State, call: &Call, client: &Client, id: &str) -> Reply {
    if client.kind == Kind::Lead {
        return crate::lead::denied();
    }
    let key = match key(call) {
        Ok(k) => k,
        Err(e) => return e.reply(),
    };
    let sha = content("conversation_delete", id, &json!({}));
    let mut db = state.store.db();
    let result = (|| -> Result<Vec<String>, No> {
        let tx = crate::store::write_tx(&mut db).map_err(|e| No::internal(&e))?;
        crate::chief_of_staff::protect(&tx, id)?;
        let sql = |q: &str| tx.execute(q, [id]).map_err(|e| No::internal(&e));
        let exists: bool = tx
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM conversations WHERE +org_id = :org_id AND conversation_id = ?1)",
                [id],
                |r| r.get(0),
            )
            .map_err(|e| No::internal(&e))?;
        if !exists {
            return Err(No(
                404,
                "not_found",
                "no such conversation".into(),
                Value::Null,
            ));
        }
        scoped_prior(&tx, &key, &sha, client)?;
        check_delete_idle(&tx, id)?;
        let credentials = tx
            .prepare("SELECT id FROM credentials WHERE +org_id = :org_id AND conversation_id = ?1 AND kind = 'lead'")
            .and_then(|mut s| {
                s.query_map([id], |r| r.get::<_, String>(0))?
                    .collect::<rusqlite::Result<Vec<_>>>()
            })
            .map_err(|e| No::internal(&e))?;
        sql(
            "DELETE FROM lead_objects WHERE +org_id = :org_id AND (credential_id IN (SELECT id FROM credentials WHERE +org_id = :org_id AND conversation_id = ?1 AND kind = 'lead'))",
        )?;
        tx.execute(
            "UPDATE credentials SET revoked_by = CASE WHEN revoked_at IS NULL THEN ?2 ELSE revoked_by END,
             revoked_at = COALESCE(revoked_at, ?3), conversation_id = NULL WHERE +org_id = :org_id AND (conversation_id = ?1)",
            params![id, client.id, now_utc()],
        ).map_err(|e| No::internal(&e))?;
        let jobs = tx.prepare("SELECT job_id FROM turns WHERE +org_id = :org_id AND conversation_id = ?1 AND job_id IS NOT NULL UNION SELECT job_id FROM summaries WHERE +org_id = :org_id AND conversation_id = ?1 UNION SELECT job_id FROM jobs WHERE +org_id = :org_id AND intent_id IN (SELECT intent_id FROM intents WHERE +org_id = :org_id AND (conversation_id = ?1 OR lead_conversation_id = ?1))").and_then(|mut s| s.query_map([id], |r| r.get::<_, String>(0))?.collect::<rusqlite::Result<Vec<_>>>()).map_err(|e| No::internal(&e))?;
        for job in jobs {
            touch(&tx, Record::Job, &job).map_err(|e| No::internal(&e))?;
        }
        sql("DELETE FROM conversation_files WHERE +org_id = :org_id AND (conversation_id = ?1)")?;
        crate::events::forget_conversation(&tx, id).map_err(|e| No::internal(&e))?;
        sql("DELETE FROM turns WHERE +org_id = :org_id AND (conversation_id = ?1)")?;
        sql("DELETE FROM summaries WHERE +org_id = :org_id AND (conversation_id = ?1)")?;
        let intents = tx
            .prepare(
                "SELECT intent_id FROM intents WHERE +org_id = :org_id AND (conversation_id = ?1 OR lead_conversation_id = ?1)
                 UNION
                 SELECT intent_id FROM conversations WHERE +org_id = :org_id AND conversation_id = ?1 AND intent_id IS NOT NULL",
            )
            .and_then(|mut stmt| {
                stmt.query_map([id], |r| r.get::<_, String>(0))?
                    .collect::<rusqlite::Result<Vec<_>>>()
            })
            .map_err(|e| No::internal(&e))?;
        sql(
            "UPDATE intents SET conversation_id = CASE WHEN conversation_id = ?1 THEN NULL ELSE conversation_id END, lead_conversation_id = CASE WHEN lead_conversation_id = ?1 THEN NULL ELSE lead_conversation_id END WHERE +org_id = :org_id AND (conversation_id = ?1 OR lead_conversation_id = ?1)",
        )?;
        for intent in intents {
            touch(&tx, Record::Intent, &intent).map_err(|e| No::internal(&e))?;
        }
        sql(
            "UPDATE job_budgets SET conversation_id = NULL WHERE +org_id = :org_id AND (conversation_id = ?1)",
        )?;
        sql(
            "DELETE FROM budgets WHERE +org_id = :org_id AND scope = 'conversation' AND scope_id = ?1",
        )?;
        touch(&tx, Record::Conversation, id).map_err(|e| No::internal(&e))?;
        crate::work_trace::on_attention_clear(&tx, id, &client.id).map_err(|e| No::internal(&e))?;
        sql("DELETE FROM conversations WHERE +org_id = :org_id AND (conversation_id = ?1)")?;
        remember(&tx, &key, &sha, Record::Conversation, id, client)
            .map_err(|e| No::internal(&e))?;
        tx.commit().map_err(|e| No::internal(&e))?;
        Ok(credentials)
    })();
    match result {
        Ok(credentials) => {
            for credential in credentials {
                state.hub.revoked(&credential);
            }
            json(200, &json!({"deleted": id}))
        }
        Err(e) => e.reply(),
    }
}

#[cfg(test)]
mod lead_bundle_tests {
    #[test]
    fn python_and_rust_specs_match() {
        let Some(repo) = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).parent() else {
            panic!("manifest parent missing");
        };
        let Ok(template) = std::fs::read_to_string(repo.join("cs/lead/spec.yaml")) else {
            panic!("lead spec.yaml missing from repo");
        };
        for model in ["claude-code-sonnet", "claude-code-opus", "dspec-model"] {
            let Ok(output) = std::process::Command::new("python3")
                .arg("-c").arg("import sys; sys.path.insert(0, 'cs/scripts'); import cs_lead; sys.stdout.buffer.write(cs_lead.bundle_files(sys.argv[1])['spec.yaml'])")
                .arg(model).current_dir(repo).output() else {
                panic!("python3 cs_lead bundle_files failed to run");
            };
            assert!(output.status.success());
            assert_eq!(super::lead_spec(&template, model).as_bytes(), output.stdout);
        }
    }
}

#[cfg(test)]
mod chat_bundle_tests {
    use super::*;
    use std::time::Duration;
    use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
    use tokio::net::TcpListener;

    async fn answer_overlapping_catalog_reads(gateway: TcpListener) -> std::io::Result<()> {
        let mut pending = Vec::new();
        // Each paired create has passed the early lookup when it asks for the catalog.
        for _ in 0..2 {
            let (stream, _) = gateway.accept().await?;
            let mut reader = BufReader::new(stream);
            let mut line = String::new();
            reader.read_line(&mut line).await?;
            assert_eq!(line, "GET /v1/models?available_only=false HTTP/1.1\r\n");
            loop {
                line.clear();
                if reader.read_line(&mut line).await? == 0 || line == "\r\n" {
                    break;
                }
            }
            pending.push(reader.into_inner());
        }
        let catalog = include_str!("../../gateway/models.json");
        let answer = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{catalog}",
            catalog.len()
        );
        for mut stream in pending {
            stream.write_all(answer.as_bytes()).await?;
        }
        Ok(())
    }

    fn assert_chat_objects(
        state: &State,
        model: &str,
    ) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
        let objects = state.store.dir.join("objects");
        let mut stored = Vec::new();
        for shard in std::fs::read_dir(objects)? {
            for object in std::fs::read_dir(shard?.path())? {
                stored.push(
                    object?
                        .file_name()
                        .into_string()
                        .map_err(|_| "invalid object name")?,
                );
            }
        }
        stored.sort();
        let mut expected = [
            util::sha256_hex(chat_spec(model).as_bytes()),
            util::sha256_hex(CHAT_SYSTEM.as_bytes()),
        ];
        expected.sort();
        assert_eq!(stored, expected);
        Ok(())
    }

    #[tokio::test]
    async fn overlapping_creates_replay_or_conflict()
    -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
        use http_body_util::BodyExt;

        for same_body in [true, false] {
            let (_tmp, mut state, client) = crate::events::tests::fixture()?;
            state.store.db().execute(
                "INSERT INTO nodes (org_id, name, token_hash, created_at)
                 VALUES (:org_id, 'home', 'hash', 'then')",
                params![],
            )?;
            let gateway = TcpListener::bind("127.0.0.1:0").await?;
            std::sync::Arc::get_mut(&mut state)
                .ok_or("fixture state is already shared")?
                .settings
                .gateway
                .addr = gateway.local_addr()?;
            let request = |harness: &'static str, model: &'static str| {
                let state = state.clone();
                let client = client.clone();
                tokio::task::spawn_blocking(move || {
                    let call = Call {
                        method: "POST".into(),
                        path: "/api/v1/client/conversations".into(),
                        query: String::new(),
                        headers: [(
                            hyper::header::HeaderName::from_static("idempotency-key"),
                            hyper::header::HeaderValue::from_static("overlap"),
                        )]
                        .into_iter()
                        .collect(),
                        body: json!({"node": "home", "spec": "chat", "harness": harness, "model": model})
                            .to_string()
                            .into(),
                    };
                    crate::client_api::handle_as(&state, &call, &client)
                })
            };
            let first = request("codex", "gpt-6.2-sol");
            let second = if same_body {
                request("codex", "gpt-6.2-sol")
            } else {
                request("claude-code", "sonnet")
            };
            tokio::time::timeout(
                Duration::from_secs(4),
                answer_overlapping_catalog_reads(gateway),
            )
            .await??;
            let mut replies = [first.await?, second.await?];
            replies.sort_by_key(|r| r.status() != 201);
            let [created, other] = replies;
            assert_eq!(created.status(), 201);
            let expected = if same_body { 200 } else { 409 };
            let status = other.status();
            let replayed = other.headers().get("idempotent-replayed").cloned();
            let other_body = other.into_body().collect().await?.to_bytes();
            assert_eq!(status, expected, "{}", String::from_utf8_lossy(&other_body));
            let body = created.into_body().collect().await?.to_bytes();
            if same_body {
                assert_eq!(
                    replayed.as_ref().and_then(|v| v.to_str().ok()),
                    Some("true")
                );
                assert_eq!(other_body, body);
            } else {
                assert_eq!(
                    serde_json::from_slice::<Value>(&other_body)?["code"],
                    "idempotency_conflict"
                );
            }
            let db = state.store.db();
            for (sql, expected) in [
                (
                    "SELECT count(*) FROM conversations WHERE +org_id = :org_id",
                    1,
                ),
                ("SELECT count(*) FROM writes WHERE +org_id = :org_id", 1),
                (
                    "SELECT count(*) FROM conversation_files WHERE +org_id = :org_id",
                    2,
                ),
            ] {
                assert_eq!(
                    db.query_row(sql, params![], |row| row.get::<_, i64>(0))?,
                    expected
                );
            }
            let made: Value = serde_json::from_slice(&body)?;
            let model = made["conversation"]["model"]
                .as_str()
                .ok_or("missing model")?;
            assert_chat_objects(&state, model)?;
        }
        Ok(())
    }

    #[test]
    fn chat_spec_has_desktop_fields() -> Result<(), Box<dyn std::error::Error>> {
        let spec = super::chat_spec("codex");
        let doc: serde_yaml::Value = serde_yaml::from_str(&spec)?;
        assert_eq!(doc["id"], "chat");
        assert_eq!(doc["model"], "codex");
        assert_eq!(doc["system"], "prompts/system.md");
        assert_eq!(doc["budget"]["turns"], 4);
        assert_eq!(doc["budget"]["seconds"], 300);
        assert_eq!(doc["budget"]["tool_calls"], 0);
        assert_eq!(doc["budget"]["usd"], 0);
        assert_eq!(doc["trials"], 1);
        assert_eq!(doc["tools"].as_sequence().map(Vec::len), Some(0));
        assert_eq!(doc["mcp"].as_sequence().map(Vec::len), Some(0));
        let facts = crate::thread::read_spec(spec.as_bytes()).map_err(|e| e.clone())?;
        assert_eq!(facts.prompts, ["prompts/system.md"]);
        assert!(!crate::thread::is_lead_spec(spec.as_bytes()));
        Ok(())
    }

    #[test]
    fn chat_prompt_and_model_substitution() -> Result<(), String> {
        assert_eq!(
            super::CHAT_SYSTEM,
            "You are a helpful assistant in a conversation. The thread so far is in your context.\n"
        );
        for model in ["codex", "provider/model:variant", "local-coder"] {
            let facts = crate::thread::read_spec(super::chat_spec(model).as_bytes())?;
            assert_eq!(facts.model, model);
        }
        Ok(())
    }
}
