//! Exercise the land-check renderer through its command-line interface.

use std::process::{Command, Output};

mod support;

#[test]
fn finds_sandbox_without_compile_time_path() {
    let path = support::resolve_bin(None);
    assert!(path.is_absolute() && path.is_file(), "{}", path.display());
    let expected = format!("cs-sandbox{}", std::env::consts::EXE_SUFFIX);
    assert_eq!(path.file_name(), Some(std::ffi::OsStr::new(&expected)));
}

fn render(path: &str) -> std::io::Result<Output> {
    Command::new(support::bin_path())
        .args(["--profile", "land-check", "--request", path])
        .output()
}

#[cfg(target_os = "macos")]
#[test]
fn renders_land_check() -> std::io::Result<()> {
    let output = render(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/tests/fixtures/land-check.json"
    ))?;
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        String::from_utf8_lossy(&output.stdout),
        include_str!("fixtures/land-check.sb")
    );
    Ok(())
}

/// The profile starts from `(allow default)`, so process-info needs an explicit deny.
/// `renders_land_check` ties the golden file to the renderer.
#[test]
fn limits_process_info_to_the_same_sandbox() {
    let rules: Vec<_> = include_str!("fixtures/land-check.sb")
        .lines()
        .filter(|line| line.contains("process-info"))
        .collect();
    assert_eq!(
        rules,
        [
            "(deny process-info*)",
            "(allow process-info* (target same-sandbox))",
            "(allow process-info-listpids)"
        ]
    );
}

/// A setuid binary such as /bin/ps could only run by leaving the sandbox.
#[test]
fn never_runs_anything_outside_the_sandbox() {
    let profile = include_str!("fixtures/land-check.sb");
    assert!(!profile.contains("no-sandbox"));
    assert!(!profile.contains("no-profile"));
}

#[test]
fn allows_hard_links_only_in_tmpdir_and_scratch() {
    let rules: Vec<_> = include_str!("fixtures/land-check.sb")
        .lines()
        .filter(|line| line.contains("file-link"))
        .collect();
    assert_eq!(
        rules,
        [
            "(deny file-write* file-link)",
            r#"(allow file-link (subpath "/private/tmp/csl-fixture"))"#,
            r#"(allow file-link (subpath "/private/tmp/land-run/scratch"))"#,
        ]
    );
}

#[cfg(target_os = "macos")]
#[test]
fn refuses_overlapping_write_grants() -> std::io::Result<()> {
    let fixture = include_str!("fixtures/land-check.json");
    for (from, to) in [
        (
            "/private/tmp/land-run/target",
            "/Users/check-owner/main/target",
        ),
        (
            "/private/tmp/land-run/cache",
            "/private/tmp/land-run/../outside",
        ),
        ("/private/tmp/land-run/target", "/Users/check-owner/.rustup"),
        ("/Users/check-owner/land", "/Users/check-owner"),
        ("/private/var/folders/zz/land/T", "/private/var/folders"),
        ("/private/tmp/csl-fixture", "/private/tmp"),
        ("/private/tmp/csl-fixture", "/private/tmp/land-run/tmp"),
        (
            "/private/tmp/csl-fixture",
            "/private/tmp/csl-fixture/nested",
        ),
        (
            "/private/tmp/csl-fixture",
            "/private/tmp/csl-name-over-the-limit",
        ),
    ] {
        use std::io::Write;
        let mut request = tempfile::NamedTempFile::new()?;
        request.write_all(fixture.replace(from, to).as_bytes())?;
        let output = render(&request.path().to_string_lossy())?;
        assert_eq!(output.status.code(), Some(101), "{from} -> {to}");
        assert_eq!(output.stdout, [] as [u8; 0]);
    }
    Ok(())
}

#[cfg(target_os = "macos")]
#[test]
fn refuses_the_main_targets_resolved_location() -> Result<(), Box<dyn std::error::Error>> {
    let directory = tempfile::tempdir()?;
    let main = directory.path().join("main");
    let target = directory.path().join("shared-target");
    std::fs::create_dir(&main)?;
    std::fs::create_dir(&target)?;
    std::os::unix::fs::symlink(&target, main.join("target"))?;
    let mut request: serde_json::Value =
        serde_json::from_str(include_str!("fixtures/land-check.json"))?;
    request["main_checkout"] = serde_json::to_value(main)?;
    request["cargo_target_dir"] = serde_json::to_value(target)?;
    let path = directory.path().join("request.json");
    std::fs::write(&path, serde_json::to_vec(&request)?)?;
    let output = render(&path.to_string_lossy())?;
    assert_eq!(output.status.code(), Some(101));
    assert!(String::from_utf8_lossy(&output.stderr).contains("overlaps a protected path"));
    Ok(())
}

#[cfg(not(target_os = "macos"))]
#[test]
fn reports_unsupported_before_loading_request() -> std::io::Result<()> {
    let output = render("missing-request.json")?;
    assert_eq!(output.status.code(), Some(101));
    assert!(String::from_utf8_lossy(&output.stderr).contains("unsupported"));
    Ok(())
}
