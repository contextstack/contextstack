//! Live updates (CLIENT-API.md §8): one server-sent-events stream per client carrying every
//! record change with its revision. Writes go through ordinary requests.
//!
//! Every change is a row in `changes`, written in the transaction that made it (`store::touch`). After each
//! request, and once a second for changes made by the administrative commands, the hub reads the rows it has
//! not published yet, renders each changed record as it now is, and sends the batch to every open stream.
//! Commits are serialised by the database lock, so revisions are published in order and without gaps. A stream
//! can resume from the bounded journal of published events.

use crate::access::{Client, Kind};
use crate::records;
use crate::server::{Reply, State};
use crate::store::{self, Record, ScopedConnection, Store};
use bytes::Bytes;
use hyper::body::{Body, Frame};
use rusqlite::params;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::HashSet;
use std::convert::Infallible;
use std::pin::Pin;
use std::sync::{Arc, Mutex, PoisonError};
use std::task::{Context, Poll};
use std::time::Duration;
use tokio::sync::{broadcast, mpsc};
use tokio_util::sync::CancellationToken;

/// How often an idle stream gets a comment line, and its credential is checked again.
const HEARTBEAT: Duration = Duration::from_secs(15);
/// Batches a slow stream may fall behind by before it is told to resync.
const BACKLOG: usize = 256;

/// Replayable events retained per organization.
const RETAINED: i64 = 1024;
const REPLAY_BYTES: usize = 4 * 1024 * 1024;

#[derive(Deserialize, Serialize)]
enum Event {
    Removed,
    Change(Value),
    LandRequest(Value),
    Run(Value),
    Land(Value),
}

type Batch = Vec<(i64, Event)>;

/// What the hub sends to every stream.
#[derive(Clone)]
enum Msg {
    Events(Arc<Batch>),
    Revoked(String),
    AuthorizationChanged(String, i64),
}

fn cursor(db: &ScopedConnection) -> rusqlite::Result<i64> {
    db.query_row(
        "SELECT COALESCE(MAX(seq), 0) FROM client_events WHERE +org_id = :org_id",
        params![],
        |r| r.get(0),
    )
}

fn retain(db: &ScopedConnection, events: Vec<Event>) -> rusqlite::Result<Batch> {
    let tx = db.unchecked_transaction()?;
    let last = cursor(&tx)?;
    let mut batch = Vec::with_capacity(events.len());
    {
        let mut insert = tx.prepare_cached(
            "INSERT INTO client_events (org_id, seq, payload) VALUES (:org_id, ?1, ?2)",
        )?;
        for (id, event) in (last + 1..).zip(events) {
            let payload = serde_json::to_string(&event)
                .map_err(|e| rusqlite::Error::ToSqlConversionFailure(Box::new(e)))?;
            insert.execute(params![id, payload])?;
            batch.push((id, event));
        }
    }
    if let Some((id, _)) = batch.last() {
        tx.execute(
            "DELETE FROM client_events WHERE +org_id = :org_id AND seq <= ?1",
            params![id - RETAINED],
        )?;
    }
    tx.commit()?;
    Ok(batch)
}

/// Preserve sequence positions when deleting journal payloads.
pub(crate) fn forget_conversation(db: &ScopedConnection, id: &str) -> rusqlite::Result<()> {
    db.execute(
        "UPDATE client_events SET payload = '\"Removed\"' WHERE +org_id = :org_id AND (
            (json_extract(payload, '$.Change.kind') = 'conversation' AND json_extract(payload, '$.Change.id') = ?1)
            OR (json_extract(payload, '$.Change.kind') IN ('turn', 'summary')
                AND json_extract(payload, '$.Change.id') IN (
                    SELECT turn_id FROM turns WHERE +org_id = :org_id AND conversation_id = ?1
                    UNION ALL SELECT summary_id FROM summaries WHERE +org_id = :org_id AND conversation_id = ?1
                ))
            OR json_extract(payload, '$.Change.record.conversation_id') = ?1
            OR json_extract(payload, '$.Change.record.lead_conversation_id') = ?1
            OR json_extract(payload, '$.LandRequest.record.conversation_id') = ?1
            OR json_extract(payload, '$.Run.conversation_id') = ?1
            OR json_extract(payload, '$.Land.conversation_id') = ?1
        )",
        [id],
    )?;
    Ok(())
}

fn replay(db: &ScopedConnection, after: i64, head: i64) -> rusqlite::Result<Option<Batch>> {
    let mut stmt = db.prepare_cached(
        "SELECT seq, payload FROM client_events WHERE +org_id = :org_id AND seq > ?1 AND seq <= ?2 ORDER BY seq",
    )?;
    let mut bytes = 0;
    let rows = stmt.query_map(params![after, head], |row| {
        let payload = row.get_ref(1)?.as_str()?;
        bytes += payload.len();
        if bytes > REPLAY_BYTES {
            return Ok(None);
        }
        let event = serde_json::from_str(payload).map_err(|e| {
            rusqlite::Error::FromSqlConversionFailure(1, rusqlite::types::Type::Text, Box::new(e))
        })?;
        Ok(Some((row.get::<_, i64>(0)?, event)))
    })?;
    let mut batch = Vec::new();
    let mut expected = after;
    for row in rows {
        let Some((seq, event)) = row? else {
            return Ok(None);
        };
        expected += 1;
        if seq != expected {
            return Ok(None);
        }
        batch.push((seq, event));
    }
    Ok((expected == head).then_some(batch))
}

fn cursor_id(epoch: &str, seq: i64) -> String {
    format!("{epoch}:{seq}")
}

/// The publisher every stream listens to.
pub struct Hub {
    tx: broadcast::Sender<Msg>,
    published: Mutex<i64>,
    epoch: String,
    /// Cancelled at shutdown: every stream ends.
    pub stop: CancellationToken,
    /// Woken whenever changes are published: held-open requests for work look again.
    pub changed: tokio::sync::Notify,
}

impl Hub {
    /// A hub starting at the store's newest revision.
    pub fn new(store: &Store) -> Result<Self, String> {
        let db = store.db();
        let now = store::revision(&db).map_err(|e| e.to_string())?;
        // Rotate on each server start so even a restored database gets a new epoch.
        let epoch = crate::util::ulid()?;
        db.execute(
            "INSERT INTO meta (key, value) VALUES ('event_epoch', ?1)
             ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            [&epoch],
        )
        .map_err(|e| e.to_string())?;
        Ok(Self {
            tx: broadcast::channel(BACKLOG).0,
            published: Mutex::new(now),
            epoch,
            stop: CancellationToken::new(),
            changed: tokio::sync::Notify::new(),
        })
    }

    /// The newest revision published.
    fn published(&self) -> i64 {
        *self
            .published
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
    }

    /// Send every change recorded since the last publish.
    pub fn publish(&self, store: &Store) {
        let db = store.db();
        let mut published = self
            .published
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        let rows: Result<Vec<(i64, String, String)>, _> = db
            .prepare_cached("SELECT seq, kind, record_id FROM changes WHERE +org_id = :org_id AND seq > ?1 ORDER BY seq")
            .and_then(|mut stmt| {
                stmt.query_map(params![*published], |r| {
                    Ok((r.get(0)?, r.get(1)?, r.get(2)?))
                })?
                .collect()
            });
        let rows = match rows {
            Ok(r) if !r.is_empty() => r,
            Ok(_) => return,
            Err(e) => {
                crate::logf!("events: {e}");
                return;
            }
        };
        // Each record once, at its newest change, rendered as it is now.
        let mut seen = HashSet::new();
        let mut events = Vec::new();
        for (seq, kind, id) in rows.iter().rev() {
            if kind == "credential_revoked" {
                self.revoked(id);
                continue;
            }
            if kind == "authorization_changed" {
                let _ = self.tx.send(Msg::AuthorizationChanged(id.clone(), *seq));
                continue;
            }
            if kind == "chief_of_staff" {
                if seen.insert((Record::Conversation, "chief_of_staff"))
                    && let Ok(record) = crate::chief_of_staff::read(&db)
                {
                    events.push(json!({"kind": kind, "id": id, "revision": record["revision"], "record": record}));
                }
                continue;
            }
            let Some(kind) = Record::named(kind) else {
                continue;
            };
            if !seen.insert((kind, id.as_str())) {
                continue;
            }
            match records::one(&db, kind, id) {
                Ok(Some(record)) => {
                    let mut event = json!({"kind": kind.name(), "id": id,
                                           "revision": record["revision"], "record": record});
                    if kind == Record::ActionApproval
                        && let Ok(Some(approval)) = crate::action_approvals::record(&db, id)
                        && approval["kind"] == "land"
                    {
                        event["land_request"] = json!({
                            "id":id, "job_id":approval["job_id"], "revision":approval["revision"],
                            "stage":crate::lead_land::stage(&approval), "progress":approval["progress"],
                        });
                    }
                    events.push(event);
                }
                Ok(None) if kind == Record::Conversation => events.push(
                    json!({"kind": "conversation", "id": id, "revision": seq, "deleted": true}),
                ),
                Ok(None) => {}
                Err(e) => crate::logf!("events: {} {id}: {e}", kind.name()),
            }
        }
        events.reverse();
        let events = events
            .into_iter()
            .flat_map(|event| {
                let land = event
                    .get("land_request")
                    .map(|_| Event::LandRequest(event.clone()));
                [Some(Event::Change(event)), land].into_iter().flatten()
            })
            .collect();
        if self.send(&db, events) {
            *published = rows.last().map_or(*published, |r| r.0);
            self.changed.notify_waiters();
        }
    }

    // The database guard serializes journal writes, broadcasts and subscriptions.
    fn send(&self, db: &ScopedConnection, events: Vec<Event>) -> bool {
        if events.is_empty() {
            return true;
        }
        match retain(db, events) {
            Ok(batch) => {
                let _ = self.tx.send(Msg::Events(Arc::new(batch)));
                true
            }
            Err(e) => {
                crate::logf!("events journal: {e}");
                false
            }
        }
    }

    /// Send runs' live events to every stream.
    pub fn run_events(&self, db: &ScopedConnection, events: Vec<Value>) {
        self.send(db, events.into_iter().map(Event::Run).collect());
    }

    /// Send land events to every stream.
    pub fn land_events(&self, db: &ScopedConnection, events: Vec<Value>) {
        self.send(db, events.into_iter().map(Event::Land).collect());
    }

    /// End every stream of a revoked credential.
    pub fn revoked(&self, credential: &str) {
        let _ = self.tx.send(Msg::Revoked(credential.to_string()));
    }
}

/// A streamed response body fed by a channel.
pub struct Stream(mpsc::Receiver<Bytes>);

impl Body for Stream {
    type Data = Bytes;
    type Error = Infallible;

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, Infallible>>> {
        self.get_mut()
            .0
            .poll_recv(cx)
            .map(|chunk| chunk.map(|b| Ok(Frame::data(b))))
    }
}

fn frame(event: &str, id: Option<&str>, data: &Value) -> Bytes {
    let id = id.map(|i| format!("id: {i}\n")).unwrap_or_default();
    Bytes::from(format!("{id}event: {event}\ndata: {data}\n\n"))
}

fn live(store: &Store, client: &Client) -> bool {
    let db = store.db();
    db
        .query_row(
            "SELECT member_id FROM credentials WHERE +org_id = :org_id AND id = ?1 AND revoked_at IS NULL",
            params![client.id],
            |row| row.get(0),
        )
        .and_then(|member| crate::access::Member::load(&db, member))
        .is_ok_and(|member| member.is_some_and(|member| member.can_authenticate() && member.scope.role == client.member.scope.role && member.scope.member_id == client.member_id()))
}

fn visible(db: &ScopedConnection, client: &Client, event: &Value, change: bool) -> bool {
    if change && event["kind"] == "action_approval" {
        return event["id"]
            .as_str()
            .is_some_and(|id| crate::policy::approval_visible(db, client, id).unwrap_or(false));
    }
    if client.kind != Kind::Lead {
        return true;
    }
    let target = if change {
        event["kind"]
            .as_str()
            .and_then(Record::named)
            .zip(event["id"].as_str())
    } else {
        event["run_id"].as_str().map(|id| (Record::Run, id))
    };
    let Some((kind, id)) = target else {
        return false;
    };
    crate::lead::visible(db, client, kind, id).unwrap_or(false)
}

fn change_frame(db: &ScopedConnection, id: &str, event: &Value) -> Bytes {
    let kind = event["kind"].as_str().and_then(Record::named);
    if let Some(
        kind @ (Record::Intent
        | Record::Job
        | Record::Run
        | Record::Conversation
        | Record::BacklogItem
        | Record::DecisionLog
        | Record::Project
        | Record::Schedule),
    ) = kind
        && event["deleted"] != true
        && let Some(record_id) = event["id"].as_str()
    {
        let mut filtered = event.clone();
        if kind == Record::Conversation {
            filtered["record"] = records::one(db, kind, record_id)
                .ok()
                .flatten()
                .unwrap_or_default();
        } else if let Err(error) = crate::projections::record(db, kind, &mut filtered["record"]) {
            crate::logf!("events: {} {record_id}: {error}", kind.name());
        }
        return frame("change", Some(id), &filtered);
    }
    if event.get("land_request").is_some() {
        let mut change = event.clone();
        if let Some(fields) = change.as_object_mut() {
            fields.remove("land_request");
        }
        return frame("change", Some(id), &change);
    }
    frame("change", Some(id), event)
}

fn land_request_visible(db: &ScopedConnection, client: &Client, event: &Value) -> bool {
    if event["record"]["conversation_id"].is_string() {
        return visible(db, client, event, true);
    }
    crate::policy::allows(
        client,
        crate::policy::Capability::Land,
        crate::policy::Target::Org(&db.scope().org_id),
    ) && event["id"]
        .as_str()
        .is_some_and(|id| crate::lead_land::standalone_visible(db, client, id).unwrap_or(false))
}

fn render(
    store: &Store,
    client: &Client,
    epoch: &str,
    batch: &[(i64, Event)],
    ours: &impl Fn(&Value, bool) -> bool,
) -> Vec<Bytes> {
    batch
        .iter()
        .filter_map(|(seq, event)| {
            let db = store.db();
            let _visibility = crate::policy::enter_read_context(client);
            let id = cursor_id(epoch, *seq);
            match event {
                Event::Change(e) if ours(e, true) && visible(&db, client, e, true) => {
                    Some(change_frame(&db, &id, e))
                }
                _ => render_other(&db, client, &id, event, ours),
            }
        })
        .collect()
}

fn render_other(
    db: &ScopedConnection,
    client: &Client,
    id: &str,
    event: &Event,
    ours: &impl Fn(&Value, bool) -> bool,
) -> Option<Bytes> {
    match event {
        Event::LandRequest(e) if ours(e, true) && land_request_visible(db, client, e) => {
            Some(frame("land_request.updated", Some(id), &e["land_request"]))
        }
        Event::Run(e) if ours(e, false) && visible(db, client, e, false) => {
            Some(frame("run_event", Some(id), e))
        }
        Event::Land(e) if ours(e, false) && visible(db, client, e, false) => {
            Some(frame("run.land", Some(id), e))
        }
        _ => None,
    }
}

fn current_change(db: &ScopedConnection, event: &Value) -> Option<Value> {
    let id = event["id"].as_str()?;
    let name = event["kind"].as_str()?;
    let record = if name == "chief_of_staff" {
        crate::chief_of_staff::read(db).ok()?
    } else {
        match Record::named(name)? {
            Record::Land => current_land(db, id)?,
            kind => records::one(db, kind, id).ok()??,
        }
    };
    Some(json!({"kind": name, "id": id, "revision": record["revision"], "record": record}))
}

fn current_land(db: &ScopedConnection, id: &str) -> Option<Value> {
    let current = db
        .prepare_cached(
            "SELECT 1 FROM lands l WHERE +org_id = :org_id AND l.land_id = ?1 AND l.current = 1
             AND EXISTS (SELECT 1 FROM runs WHERE +org_id = :org_id AND run_id = l.run_id)",
        )
        .ok()?
        .exists([id])
        .ok()?;
    if !current {
        return None;
    }
    records::one(db, Record::Land, id).ok()?
}

fn current_event(db: &ScopedConnection, event: Event) -> Option<Event> {
    match event {
        Event::Removed => None,
        Event::Change(e) => current_change(db, &e).map(Event::Change),
        Event::LandRequest(e) => {
            let mut change = current_change(db, &e)?;
            let id = e["id"].as_str()?;
            let approval = crate::action_approvals::record(db, id).ok()??;
            if approval["kind"] != "land" {
                return None;
            }
            change["land_request"] = json!({
                "id": id, "job_id": approval["job_id"], "revision": approval["revision"],
                "stage": crate::lead_land::stage(&approval), "progress": approval["progress"],
            });
            Some(Event::LandRequest(change))
        }
        Event::Run(e) => crate::live::replay_event(db, &e).ok()?.map(Event::Run),
        Event::Land(mut e) => {
            let id = e["land"]["land_id"].as_str()?;
            let land = current_land(db, id)?;
            e["job_id"] = land["job_id"].clone();
            if land["intent_id"].is_string() {
                e["intent_id"] = land["intent_id"].clone();
            } else if let Some(fields) = e.as_object_mut() {
                fields.remove("intent_id");
            }
            e["land"] = land;
            crate::live::refresh_event_tags(db, &mut e);
            Some(Event::Land(e))
        }
    }
}

fn replay_frames(
    store: &Store,
    client: &Client,
    epoch: &str,
    after: i64,
    head: i64,
    ours: &impl Fn(&Value, bool) -> bool,
) -> rusqlite::Result<Option<Vec<Bytes>>> {
    let db = store.event_reader()?;
    let tx = db.unchecked_transaction()?;
    let Some(events) = replay(&tx, after, head)? else {
        return Ok(None);
    };
    let _visibility = crate::policy::enter_read_context(client);
    let mut frames = Vec::new();
    let mut bytes = 0;
    for (seq, event) in events {
        let Some(event) = current_event(&tx, event) else {
            continue;
        };
        let id = cursor_id(epoch, seq);
        let chunk = match &event {
            Event::Change(e) if ours(e, true) && visible(&tx, client, e, true) => {
                Some(frame("change", Some(&id), e))
            }
            _ => render_other(&tx, client, &id, &event, ours),
        };
        if let Some(chunk) = chunk {
            bytes += chunk.len();
            if bytes > REPLAY_BYTES {
                return Ok(None);
            }
            frames.push(chunk);
        }
    }
    Ok(Some(frames))
}

/// `GET events`: open a stream. It begins with `hello` naming the newest published revision; every later
/// change is a `change` event; it ends with `revoked` or `resync` when it must.
///
/// With `conversation`, only that conversation's events pass: records whose `conversation_id` is it,
/// `change` events for intents and jobs whose `lead_conversation_id` is it, and its runs' live events.
pub fn stream(
    state: &Arc<State>,
    client: &Client,
    conversation: Option<&str>,
    last_event_id: Option<&str>,
) -> Reply {
    stream_inner(state, client, conversation, last_event_id, HEARTBEAT)
}

fn event_stream_response(body: mpsc::Receiver<Bytes>) -> Reply {
    let mut reply = hyper::Response::new(http_body_util::Either::Right(Stream(body)));
    for (name, value) in [
        ("content-type", "text/event-stream"),
        ("cache-control", "no-store"),
        ("x-accel-buffering", "no"),
    ] {
        if let Ok(v) = value.parse() {
            reply.headers_mut().insert(name, v);
        }
    }
    reply
}

// Bound delivery of the entire authorized batch for slow subscribers.
async fn deliver(
    out: &mpsc::Sender<Bytes>,
    chunk: impl IntoIterator<Item = Bytes>,
    timeout: Duration,
) -> bool {
    tokio::time::timeout(timeout, async {
        for c in chunk {
            out.send(c).await?;
        }
        Ok::<_, mpsc::error::SendError<Bytes>>(())
    })
    .await
    .is_ok_and(|result| result.is_ok())
}

#[allow(clippy::too_many_lines)]
fn stream_inner(
    state: &Arc<State>,
    client: &Client,
    conversation: Option<&str>,
    last_event_id: Option<&str>,
    heartbeat: Duration,
) -> Reply {
    if let Err(no) = crate::policy::stream_target(state, client, conversation) {
        return no;
    }
    // Subscribe under the same lock used to append and broadcast. The snapshot and
    // the live receiver then cover disjoint, consecutive ranges of IDs.
    let (mut changes, from, head) = {
        let db = state.store.db();
        let Ok(head) = cursor(&db) else {
            return crate::server::internal(&"could not read event cursor");
        };
        (state.hub.tx.subscribe(), state.hub.published(), head)
    };
    let resume = last_event_id.is_some();
    let after = last_event_id
        .and_then(|raw| raw.split_once(':'))
        .filter(|(epoch, _)| *epoch == state.hub.epoch)
        .and_then(|(_, seq)| seq.parse::<i64>().ok())
        .filter(|id| (head - RETAINED).max(0) <= *id && *id <= head);
    let (out, body) = mpsc::channel::<Bytes>(64);
    let state = Arc::clone(state);
    let client = client.clone();
    let me = client.id.clone();
    let only = conversation.map(String::from);
    let ours = move |e: &Value, record: bool| {
        only.as_ref().is_none_or(|c| {
            if record && e["kind"] == "chief_of_staff" {
                return false;
            }
            let v = if record { &e["record"] } else { e };
            (record && e["kind"] == "conversation" && e["id"] == c.as_str())
                || v.get("conversation_id").and_then(Value::as_str) == Some(c.as_str())
                || v.get("lead_conversation_id").and_then(Value::as_str) == Some(c.as_str())
        })
    };
    let hello_conversation = conversation.map(String::from);
    tokio::spawn(async move {
        let revoke = || deliver(&out, [frame("revoked", None, &json!({}))], heartbeat);
        let authorized = || live(&state.store, &client);
        let epoch = &state.hub.epoch;
        if !authorized() {
            revoke().await;
            return;
        }
        let missed = if let Some(after) = after {
            let replay_state = Arc::clone(&state);
            let replay_client = client.clone();
            let filter = ours.clone();
            let result = tokio::task::spawn_blocking(move || {
                replay_frames(
                    &replay_state.store,
                    &replay_client,
                    &replay_state.hub.epoch,
                    after,
                    head,
                    &filter,
                )
            })
            .await;
            match result {
                Ok(Ok(frames)) => frames,
                Ok(Err(e)) => {
                    crate::logf!("event replay: {e}");
                    None
                }
                Err(e) => {
                    crate::logf!("event replay task: {e}");
                    None
                }
            }
        } else {
            None
        };
        if resume && !authorized() {
            revoke().await;
            return;
        }
        let reset = resume && missed.is_none();
        let mut hello = json!({"revision": from, "epoch": epoch, "cursor": cursor_id(epoch, head),
            "replay": missed.is_some(), "credential_id": me});
        if let Some(c) = hello_conversation {
            hello["conversation"] = json!(c);
        }
        if out
            .send(Bytes::from_static(b"retry: 2000\n\n"))
            .await
            .is_err()
            || out.send(frame("hello", None, &hello)).await.is_err()
        {
            return;
        }
        if reset && !deliver(&out, [frame("reset", None, &json!({}))], heartbeat).await {
            return;
        }
        if let Some(frames) = missed {
            for chunk in frames.chunks(64) {
                if !authorized() {
                    revoke().await;
                    return;
                }
                if !deliver(&out, chunk.iter().cloned(), heartbeat).await {
                    return;
                }
            }
        }
        let mut beat = tokio::time::interval(heartbeat);
        beat.tick().await;
        loop {
            let chunk = tokio::select! {
                () = state.hub.stop.cancelled() => break,
                () = out.closed() => break,
                _ = beat.tick() => vec![Bytes::from_static(b": ping\n\n")],
                m = changes.recv() => match m {
                    Ok(Msg::Events(events)) => render(&state.store, &client, epoch, &events, &ours),
                    Ok(Msg::Revoked(id)) if id == me => {
                        revoke().await;
                        break;
                    }
                    Ok(Msg::AuthorizationChanged(id, seq)) if id == client.member_id() => {
                        if client.kind != Kind::Lead {
                            deliver(&out, [frame("change", None,
                                &json!({"kind":"authorization_changed","id":id,"revision":seq}))], heartbeat).await;
                        }
                        revoke().await;
                        break;
                    }
                    Ok(Msg::Revoked(_) | Msg::AuthorizationChanged(..)) => continue,
                    Err(broadcast::error::RecvError::Lagged(_)) => {
                        let _ = out
                            .try_send(frame("resync", None, &json!({"reason": "this stream fell behind"})));
                        break;
                    }
                    Err(broadcast::error::RecvError::Closed) => break,
                },
            };
            if chunk.is_empty() {
                continue;
            }
            if !authorized() {
                revoke().await;
                break;
            }
            if !deliver(&out, chunk, heartbeat).await {
                break;
            }
        }
    });
    event_stream_response(body)
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::settings::{Args, Settings};
    use http_body_util::BodyExt;

    type Res = Result<(), Box<dyn std::error::Error + Send + Sync>>;

    pub(crate) type Fixture = (tempfile::TempDir, Arc<State>, Client);

    pub(crate) fn fixture() -> Result<Fixture, Box<dyn std::error::Error + Send + Sync>> {
        let tmp = tempfile::tempdir()?;
        let store = Store::open(&tmp.path().join("data"))?;
        crate::access::ensure_local_credential(&store)?;
        let bearer = std::fs::read_to_string(crate::access::local_credential_path(&store))?;
        let client = crate::access::client(&store, bearer.trim())?.ok_or("missing local actor")?;
        let args = Args::parse(&[
            "--data-dir".into(),
            store.dir.to_string_lossy().into_owned(),
        ])?;
        let hub = Hub::new(&store)?;
        let state = Arc::new(State {
            store,
            settings: Settings::from_args(&args)?,
            hub,
        });
        Ok((tmp, state, client))
    }

    #[test]
    fn journal_keeps_its_cursor_and_window_across_reopen() -> Res {
        let (_tmp, state, _) = fixture()?;
        let dir = state.store.dir.clone();
        let epoch = state.hub.epoch.clone();
        let batch = (0..=RETAINED)
            .map(|n| Event::Run(json!({"seq": n})))
            .collect();
        assert!(state.hub.send(&state.store.db(), batch));
        drop(state);

        let store = Store::open(&dir)?;
        let hub = Hub::new(&store)?;
        assert_ne!(hub.epoch, epoch);
        let db = store.db();
        let head = cursor(&db)?;
        assert_eq!(head, RETAINED + 1);
        let retained = replay(&db, head - RETAINED, head)?.ok_or("retained range unavailable")?;
        assert_eq!(retained.first().map(|entry| entry.0), Some(2));
        assert_eq!(retained.last().map(|entry| entry.0), Some(head));
        assert_eq!(retain(&db, vec![Event::Land(json!({}))])?[0].0, head + 1);
        Ok(())
    }

    #[test]
    fn replay_reads_through_head_independently_of_writer_lock() -> Res {
        let (_tmp, state, client) = fixture()?;
        crate::access::register_node(&state.store, "home")?;
        let db = state.store.db();
        let event = || Event::Change(json!({"kind": "node", "id": "home"}));
        assert!(state.hub.send(&db, vec![event()]));
        let head = cursor(&db)?;
        assert!(state.hub.send(&db, vec![event()]));
        let frames = replay_frames(&state.store, &client, &state.hub.epoch, 0, head, &|_, _| {
            true
        })?
        .ok_or("replay unexpectedly reset")?;
        drop(db);
        assert_eq!(frames.len(), 1);
        assert!(String::from_utf8_lossy(&frames[0]).contains(&cursor_id(&state.hub.epoch, head)));
        Ok(())
    }

    #[tokio::test]
    async fn replay_over_byte_limit_resets() -> Res {
        let (_tmp, state, client) = fixture()?;
        let payload = "x".repeat(60 * 1024);
        let events = (0..72).map(|_| Event::Run(json!({"payload": payload})));
        assert!(state.hub.send(&state.store.db(), events.collect()));
        let cursor = cursor_id(&state.hub.epoch, 0);
        let mut reply = stream(&state, &client, None, Some(&cursor));
        opened(&mut reply).await?;
        let next = tokio::time::timeout(Duration::from_secs(1), reply.body_mut().frame())
            .await?
            .ok_or("stream closed")??
            .into_data()
            .map_err(|_| "not data")?;
        assert_eq!(next, frame("reset", None, &json!({})));
        Ok(())
    }

    #[test]
    fn conversation_filter_matches_lead_lanes() {
        let matches = |v: &Value, c: &str| {
            v.get("conversation_id").and_then(Value::as_str) == Some(c)
                || v.get("lead_conversation_id").and_then(Value::as_str) == Some(c)
        };
        assert!(matches(&json!({"conversation_id": "c1"}), "c1"));
        assert!(matches(&json!({"lead_conversation_id": "c1"}), "c1"));
        assert!(!matches(&json!({"lead_conversation_id": "c2"}), "c1"));
    }

    #[tokio::test]
    async fn conversation_stream_skips_chief_of_staff_change() -> Res {
        let (_tmp, state, client) = fixture()?;
        let mut reply = stream(&state, &client, Some("c1"), None);
        opened(&mut reply).await?;
        state.hub.send(
            &state.store.db(),
            vec![
                Event::Change(json!({"kind":"chief_of_staff", "record":{"conversation_id":"c1"}})),
                Event::Change(json!({"kind":"conversation", "id":"c1", "record":{}})),
            ],
        );
        let frame = tokio::time::timeout(Duration::from_secs(1), reply.body_mut().frame())
            .await?
            .ok_or("stream closed")??
            .into_data()
            .map_err(|_| "not data")?;
        assert!(String::from_utf8_lossy(&frame).contains("\"kind\":\"conversation\""));
        Ok(())
    }

    #[tokio::test]
    async fn rotating_lead_credential_closes_open_stream() -> Res {
        let (_tmp, state, _client) = fixture()?;
        crate::access::register_node(&state.store, "home")?;
        let node = {
            let db = state.store.db();
            db.fixture_batch(
                "INSERT INTO conversations (org_id, conversation_id,node,spec,spec_version,model,
                instructions_tokens,tools,created_by,created_at,lead)
                VALUES(:org_id, 'c1','home','s','v','m',0,0,'local','now',1);",
            )?;
            db.query_row(
                "SELECT id FROM nodes WHERE +org_id = :org_id AND name='home'",
                rusqlite::params![],
                |r| r.get(0),
            )?
        };
        let minted = crate::access::mint_lead(&state.store, "first", "c1", None, "cred_test")?;
        let lead = crate::access::client(
            &state.store,
            minted["token"].as_str().ok_or("missing token")?,
        )?
        .ok_or("missing lead actor")?;
        let mut reply = stream(&state, &lead, None, None);
        opened(&mut reply).await?;
        assert_eq!(
            crate::lead_node::issue_credential(&state, node, "home", "c1").status(),
            201
        );
        let body =
            tokio::time::timeout(Duration::from_secs(1), reply.into_body().collect()).await??;
        assert!(String::from_utf8_lossy(&body.to_bytes()).contains("event: revoked"));
        Ok(())
    }

    async fn opened(body: &mut crate::server::Reply) -> Res {
        for _ in 0..2 {
            assert!(body.body_mut().frame().await.transpose()?.is_some());
        }
        Ok(())
    }

    #[tokio::test]
    async fn bearer_stream_reports_revocation_when_the_next_batch_arrives() -> Res {
        let (_tmp, state, owner) = fixture()?;
        let (code, _) = crate::access::issue_pairing(&state.store, "device", &owner.id, None)?;
        let (id, _, token) =
            crate::access::exchange_pairing(&state.store, &code)?.ok_or("pairing refused")?;
        let client = crate::access::client(&state.store, &token)?.ok_or("device refused")?;
        let mut reply = stream(&state, &client, None, None);
        opened(&mut reply).await?;
        state
            .hub
            .run_events(&state.store.db(), vec![json!({"message": "first"})]);
        let first = tokio::time::timeout(Duration::from_secs(1), reply.body_mut().frame())
            .await?
            .ok_or("stream closed")??
            .into_data()
            .map_err(|_| "not data")?;
        assert!(String::from_utf8_lossy(&first).contains("first"));
        // A direct store update leaves the stream to detect revocation on delivery.
        state.store.db().execute(
            "UPDATE credentials SET revoked_at = 'now' WHERE +org_id = :org_id AND id = ?1",
            params![id],
        )?;
        state.hub.run_events(
            &state.store.db(),
            vec![json!({"message": "after revocation"})],
        );
        let bytes = tokio::time::timeout(Duration::from_secs(1), reply.into_body().collect())
            .await??
            .to_bytes();
        assert_eq!(bytes, frame("revoked", None, &json!({})));
        Ok(())
    }
}
