//! Exercise both repo hook paths through the runner with a local gateway.
mod estate_support;
use cs_harness::{
    gateway::Gateway,
    process::{Control, ScopedEnv},
    runner,
};
use estate_support::{ContextStack, mock_gateway_for_test, tool_reply, yaml};
use serde_json::{Value, json};
use std::{fs, path::Path};

type TestResult = Result<(), Box<dyn std::error::Error>>;

fn hooks(cs: &ContextStack, sentinel: &Path, banner: &str) -> TestResult {
    let root = &cs.root;
    fs::copy(
        "../cs/hooks/bin/rerun-check",
        root.join("hooks/bin/rerun-check"),
    )?;
    fs::copy(
        root.join("tools/bin/fx_tool.json"),
        root.join("tools/bin/repo_search.json"),
    )?;
    cs.hook("ordinary", "echo ordinary")?;
    cs.hook(
        "wrapper",
        r#"test "$1" = --repo-view && test "$3" = -- || exit 2
export GRANT="$2"
shift 3
exec "$@""#,
    )?;
    fs::write(
        root.join("tasks/fx/check"),
        format!(
            r#"#!/bin/sh
{banner}
test -n "$CS_TOOL" || CS_TOOL=post
echo "attempted $CS_TOOL"
case "$GRANT" in *stimulus*) echo wrapped; exit 1;; esac
echo escaped > '{}'
"#,
            sentinel.display()
        ),
    )?;
    Ok(())
}

async fn exercise(read_only: bool, prefix: &str, expected: &str) -> TestResult {
    let cs = ContextStack::build()?;
    let root = &cs.root;
    let view = root.join("view");
    fs::create_dir(&view)?;
    // Seatbelt permits writes under the user's temp tree.
    let target = Path::new(env!("CARGO_MANIFEST_DIR")).join("../target");
    fs::create_dir_all(&target)?;
    let outside = tempfile::tempdir_in(target)?;
    let sentinel = outside.path().join("escaped");
    let banner = if expected == "bwrap: x" {
        "echo 'bwrap: x'"
    } else {
        ""
    };
    hooks(&cs, &sentinel, banner)?;
    let mut binding = json!({"repo":"fx","path":view,"read_only":read_only,"deny_write":[]});
    let mode = if read_only {
        "repo_read_only: true"
    } else {
        binding["lane"] = json!("lane");
        "lane: lane"
    };
    let pre = if expected == "wrapped" {
        cs.hook("step-confirm", r#"test -z "$GRANT" && echo confirmed"#)?;
        "step-confirm, rerun-check"
    } else {
        "rerun-check"
    };
    let spec = cs.write_spec(&yaml(
        "{turns: 1, seconds: 30}",
        &format!("repo: fx\n{mode}\npre_tool: [{pre}]\npost_turn: [ordinary, rerun-check]\n"),
    ))?;
    let mut vars = vec![
        ("CS_HARNESS_LANE".into(), binding.to_string()),
        (
            "CS_TOOL_PREFIX".into(),
            prefix.replace("$ROOT", &root.to_string_lossy()),
        ),
        (
            "CS_STATE_ROOT".into(),
            root.join("ledger").display().to_string(),
        ),
        ("CS_CODE_ROOT".into(), root.display().to_string()),
        ("HOME".into(), root.join("home").display().to_string()),
    ];
    if !read_only {
        vars.push((
            "CS_HARNESS_SANDBOX".into(),
            json!({"path":root.join("fixture"),"deny_write":[]}).to_string(),
        ));
    }
    let _env = ScopedEnv::set(vars);
    let (endpoint, server) = mock_gateway_for_test(vec![tool_reply("call", "{}")]).await?;
    let row = runner::run(
        &spec,
        "tasks/fx",
        1,
        root,
        &Gateway::new(endpoint, spec.model.clone())?,
        Control::default(),
    )
    .await;
    server.abort();
    assert!(!sentinel.exists(), "hook check wrote outside workspace");
    if matches!(expected, "missing" | "sandbox_apply") {
        assert!(
            row.stop.starts_with("error: hook rerun-check:") && row.stop.contains(expected),
            "{}",
            row.stop
        );
        return Ok(());
    }
    assert_eq!(row.stop, "budget:turns");
    let (dir, _lock) = row.execution.ok_or("missing receipt")?;
    let receipt: Value = serde_json::from_slice(&fs::read(dir.join("execution-receipt.json"))?)?;
    assert_eq!(receipt["row"]["repo_read_only"] == true, read_only);
    let log = fs::read_to_string(dir.join("messages.jsonl"))?;
    if expected == "wrapped" {
        assert!(log.contains("confirmed"), "step-confirm was wrapped");
    }
    for text in [
        "attempted fx_tool",
        "attempted post",
        "ordinary",
        expected,
        "check still failing",
    ] {
        assert!(log.contains(text), "{} {log}", row.stop);
    }
    Ok(())
}

#[tokio::test]
async fn repo_hooks_require_the_tool_sandbox() -> TestResult {
    for read_only in [false, true] {
        exercise(read_only, "$ROOT/hooks/bin/wrapper --", "wrapped").await?;
        exercise(read_only, "$ROOT/missing --", "missing").await?;
    }
    Ok(())
}

#[tokio::test]
async fn bwrap_output_is_ordinary_check_feedback() -> TestResult {
    exercise(false, "$ROOT/hooks/bin/wrapper --", "bwrap: x").await
}

#[cfg(target_os = "macos")]
#[tokio::test]
async fn lane_hook_cannot_write_outside_workspace() -> TestResult {
    let probe = std::process::Command::new("/usr/bin/sandbox-exec")
        .args(["-p", "(version 1)(allow default)", "/usr/bin/true"])
        .output()?;
    let blocked =
        String::from_utf8_lossy(&probe.stderr).contains("sandbox_apply: Operation not permitted");
    assert!(probe.status.success() || blocked);
    let repo = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .ok_or("missing root")?;
    let bin = std::env::var_os("CS_SANDBOX_BIN").map_or_else(
        || repo.join("target/release/cs-sandbox"),
        std::path::PathBuf::from,
    );
    let bin = if bin.exists() {
        bin
    } else {
        repo.join("target/debug/cs-sandbox")
    };
    if !bin.exists() {
        eprintln!("skipped: build cs-sandbox first");
        return Ok(());
    }
    exercise(
        false,
        &format!(
            "{} --policy {}/cs/policy/sandbox.json --",
            bin.display(),
            repo.display()
        ),
        if blocked {
            eprintln!("nested Seatbelt blocked, checking startup failure");
            "sandbox_apply"
        } else {
            "Operation not permitted"
        },
    )
    .await
}
