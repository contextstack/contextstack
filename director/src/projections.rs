use crate::policy::projected_action;
use crate::store::{Record, ScopedConnection};
use rusqlite::OptionalExtension;
use serde_json::{Value, json};

pub fn names(db: &ScopedConnection, row: &mut Value) -> rusqlite::Result<()> {
    for (id, name) in [
        ("sponsor_member_id", "sponsor_display_name"),
        ("responsible_member_id", "responsible_display_name"),
        ("assignee_member_id", "assignee_display_name"),
    ] {
        if let Some(member) = row.get(id) {
            let display: Option<String> = db
                .query_row(
                    "SELECT display_name FROM members WHERE +org_id=:org_id AND id=?1",
                    [member.as_str()],
                    |r| r.get(0),
                )
                .optional()?;
            row[name] = json!(display);
        }
    }
    Ok(())
}

pub fn approval_actions(db: &ScopedConnection, row: &mut Value, open: bool) {
    let id = row["action_approval_id"]
        .as_str()
        .or_else(|| row["id"].as_str())
        .unwrap_or_default();
    let decide = open && projected_action(db, "POST", &["action-approvals", id, "decide"], false);
    let acknowledge = row["options"][0]["id"] == "acknowledge"
        || (row["outcome"]["status"] == "rollback_failed"
            && row["outcome"]["waiting_jobs"].is_number()
            && row["outcome"]["acknowledged"] != true);
    let answer = (open || acknowledge)
        && projected_action(db, "POST", &["action-approvals", id, "answer"], false);
    let clear = projected_action(db, "POST", &["action-approvals", id, "clear"], false);
    row["actions"] = json!({"decide":decide, "answer":answer, "clear":clear});
}

pub fn record(db: &ScopedConnection, kind: Record, row: &mut Value) -> rusqlite::Result<()> {
    names(db, row)?;
    let allowed = |method, parts: &[&str]| projected_action(db, method, parts, false);
    let id = |field| row[field].as_str().unwrap_or_default();
    let actions = match kind {
        Record::Intent => {
            json!({
                "control": allowed("PUT", &["intents", id("intent_id"), "owner-messages", "_", "mark"]),
                "run_again": crate::policy::projected_run_again(db, row),
            })
        }
        Record::Job => {
            let job = id("job_id");
            let cancel = row["cancel"].is_null()
                && !matches!(row["state"].as_str(), Some("done" | "error"))
                && allowed("POST", &["jobs", job, "cancel"]);
            let land = allowed("POST", &["jobs", job, "land"])
                && matches!(
                    crate::lead_land::job_land(db, job)?,
                    crate::lead_land::JobLand::Ready { .. }
                );
            row["land_request"] = crate::lead_land::job_request(db, job)?;
            json!({"cancel":cancel,"land":land})
        }
        Record::Run => json!({"decide": row["decision"].is_null()
            && allowed("POST", &["runs", id("run_id"), "decision"])}),
        Record::Conversation => {
            let conversation = id("conversation_id").to_owned();
            let post = row["archived_at"].is_null()
                && allowed("POST", &["conversations", &conversation, "turns"]);
            let actions = json!({
                "control": allowed("PATCH", &["conversations", &conversation]),
                "archive": allowed("POST", &["conversations", &conversation, "archive"]),
                "adopt": projected_action(db, "PATCH", &["conversations", &conversation], true),
                "post": post,
                "brief": allowed("POST", &["conversations", &conversation, "peer-messages"])
                    && crate::peer_messages::has_recipient(db, &conversation),
                "retry": post,
                "regenerate_summary": allowed("POST", &["conversations", &conversation, "summaries", "_", "redo"]),
                "delete": allowed("DELETE", &["conversations", &conversation]),
                "set_budget": allowed("PUT", &["conversations", &conversation, "budget"]),
            });
            if !row["attention"].is_null() {
                attention(db, &conversation, &mut row["attention"])?;
            }
            row["paused_reason"] = paused(crate::sponsorship::can_dispatch(db, &conversation)?);
            actions
        }
        Record::Schedule => {
            let reassign = allowed("PATCH", &["schedules", id("node"), id("schedule_id")]);
            row["paused_reason"] = paused(crate::sponsorship::schedule_can_fire(
                db,
                id("schedule_key"),
            )?);
            json!({"reassign": reassign})
        }
        Record::Project => json!({
            "set_budget": allowed("PUT", &["projects", id("project_id"), "budget"]),
            "heartbeat": allowed("PUT", &["projects", id("project_id"), "heartbeat"]),
        }),
        Record::DecisionLog => json!({
            "edit": row["status"] == "active"
                && allowed("POST", &["projects", id("project_id"), "decision_log", id("entry_id"), "revise"]),
        }),
        Record::BacklogItem => {
            let edit = allowed(
                "POST",
                &[
                    "projects",
                    id("project_id"),
                    "backlog",
                    id("item_id"),
                    "update",
                ],
            );
            json!({
                "edit": edit,
                "start": edit && crate::policy::projected_backlog_status(row, "now"),
                "done": edit && crate::policy::projected_backlog_status(row, "done"),
                "reopen": edit && crate::policy::projected_backlog_status(row, "next"),
                "drop": edit && crate::policy::projected_backlog_status(row, "dropped"),
                "answer": crate::backlog::owner_blocked(row)
                    && backlog_answer(db, &row["project_id"], &row["item_id"]),
            })
        }
        _ => return Ok(()),
    };
    row["actions"] = actions;
    Ok(())
}

fn attention(db: &ScopedConnection, conversation: &str, item: &mut Value) -> rusqlite::Result<()> {
    names(db, item)?;
    if item["action_approval_id"].is_string() {
        let open = item["options"][0]["id"] != "acknowledge";
        approval_actions(db, item, open);
    } else if item["source_kind"] == "backlog_item" {
        item["actions"] = json!({
            "answer": backlog_answer(db, &item["project_id"], &item["backlog_item_id"]),
        });
    } else {
        item["actions"] = json!({"control":projected_action(db, "DELETE", &["conversations", conversation, "attention"], false)});
    }
    Ok(())
}

fn backlog_answer(db: &ScopedConnection, project: &Value, item: &Value) -> bool {
    project
        .as_str()
        .zip(item.as_str())
        .is_some_and(|(project, item)| {
            projected_action(
                db,
                "POST",
                &["projects", project, "backlog", item, "answer"],
                false,
            )
        })
}

fn paused(eligible: bool) -> Value {
    json!((!eligible).then_some("sponsor_ineligible"))
}
