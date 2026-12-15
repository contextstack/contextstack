//! `cs-sandbox`: run one CS tool under OS confinement (Seatbelt on macOS, bwrap plus seccomp on Linux).
//!
//! The wrapper reads a host policy and the tool's descriptor request, intersects them, and runs
//! the tool under the host's backend: on macOS a deny-default Seatbelt profile exec'd through
//! `sandbox-exec`; on Linux bwrap with an empty root built from the policy plus a seccomp
//! denylist. Stdin, stdout, stderr and the environment pass through. On success it prints nothing
//! and exits with the tool's code (128+n on a signal). Exit 2 is a usage error; exit 101 means
//! the policy cannot be enforced on this host, and the tool never ran.

#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
mod bwrap;
mod cli;
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
mod cli_executor;
mod env_deny;
#[cfg(any(target_os = "linux", test))]
mod executor_mounts;
mod failure;
mod json_status;
#[cfg(target_os = "macos")]
mod land_check;
#[cfg(target_os = "linux")]
mod linux;
#[cfg(target_os = "linux")]
mod linux_relay;
mod policy;
mod probe;
mod profile;
mod report;
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
mod sbpl;
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
mod seatbelt;
#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
mod seccomp;
mod ssh_agent_deny;
mod tmp;
mod widening;
mod write_env;

use std::env;
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
#[cfg(target_os = "macos")]
use std::process::Command;
use std::process::ExitStatus;
use std::time::Instant;

use sha2::{Digest, Sha256};

use crate::failure::{Failure, unenforceable, usage};
use crate::policy::{Effective, Narrowing, Net};

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    let code = match run(args) {
        Ok(code) => code,
        Err(failure) => {
            eprintln!("cs-sandbox: {}", failure.message());
            failure.code()
        }
    };
    std::process::exit(code);
}

fn run(args: Vec<String>) -> Result<i32, Failure> {
    #[cfg(target_os = "linux")]
    if args.first().is_some_and(|arg| arg == "--exec-with-sockets") {
        return linux::exec_with_sockets(&args[1..]);
    }
    #[cfg(target_os = "linux")]
    if let [flag, socket] = args.as_slice()
        && flag == "--executor-loopback-relay"
    {
        return linux_relay::serve_sandbox(std::path::Path::new(socket));
    }
    match cli::parse(args)? {
        cli::Command::Probe { policy } => probe(&policy),
        cli::Command::EmitCliExecutor { policy, request } => emit_cli_executor(&policy, &request),
        cli::Command::RunCliExecutor {
            policy,
            request,
            command,
        } => run_cli_executor(&policy, &request, &command),
        cli::Command::EmitLandCheck { request } => emit_land_check(&request),
        cli::Command::Run(run) => execute(&run),
    }
}

fn emit_land_check(request: &Path) -> Result<i32, Failure> {
    #[cfg(target_os = "macos")]
    {
        print!(
            "{}",
            land_check::profile(&read_profile_request(request, "land-check")?)?
        );
        Ok(0)
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = request;
        Err(unenforceable(
            "land-check profile is unsupported outside macOS",
        ))
    }
}

#[cfg(target_os = "macos")]
fn read_profile_request<T: serde::de::DeserializeOwned>(
    path: &Path,
    kind: &str,
) -> Result<T, Failure> {
    let body = if path == Path::new("-") {
        std::io::read_to_string(std::io::stdin())
    } else {
        std::fs::read_to_string(path)
    }
    .map_err(|error| unenforceable(format!("cannot read {}: {error}", path.display())))?;
    serde_json::from_str(&body).map_err(|error| {
        unenforceable(format!(
            "invalid {kind} request {}: {error}",
            path.display()
        ))
    })
}

fn emit_cli_executor(policy_path: &Path, request_path: &Path) -> Result<i32, Failure> {
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (policy_path, request_path);
        Err(unenforceable(
            "cli-executor profile emit is only implemented on macOS".to_owned(),
        ))
    }
    #[cfg(target_os = "macos")]
    {
        let host = policy::load_host(policy_path)?;
        cli_executor::assert_host_allows_cli_executor(&host)?;
        let profile =
            cli_executor::seatbelt_profile(&read_profile_request(request_path, "executor")?)?;
        print!("{profile}");
        Ok(0)
    }
}

#[cfg(target_os = "linux")]
fn run_cli_executor(policy: &Path, request: &str, command: &[String]) -> Result<i32, Failure> {
    let host = policy::load_host(policy)?;
    cli_executor::assert_host_allows_cli_executor(&host)?;
    let request = serde_json::from_str(request)
        .map_err(|e| unenforceable(format!("invalid executor request: {e}")))?;
    linux::run_executor(&request, command).map(|status| outcome(status).2)
}

#[cfg(not(target_os = "linux"))]
fn run_cli_executor(_: &Path, _: &str, _: &[String]) -> Result<i32, Failure> {
    Err(unenforceable("bwrap executor runs require Linux"))
}

#[cfg(target_os = "macos")]
fn backend_available() -> Result<(), Failure> {
    if !Path::new(seatbelt::SANDBOX_EXEC).is_file() {
        return Err(unenforceable(format!(
            "{} is missing; the tool was not run",
            seatbelt::SANDBOX_EXEC
        )));
    }
    Ok(())
}

#[cfg(target_os = "linux")]
fn backend_available() -> Result<(), Failure> {
    linux::bwrap_path().map(|_| ()).ok_or_else(|| {
        unenforceable(format!(
            "bwrap is not installed ({}); the tool was not run",
            linux::BWRAP_CANDIDATES.join(" or ")
        ))
    })
}

#[cfg(not(any(target_os = "macos", target_os = "linux")))]
fn backend_available() -> Result<(), Failure> {
    Err(unenforceable(format!(
        "no sandbox backend on {}; the tool was not run",
        env::consts::OS
    )))
}

#[cfg(not(target_os = "linux"))]
fn probe(policy_path: &Path) -> Result<i32, Failure> {
    policy::load_host(policy_path)?;
    let availability = backend_available();
    println!("{}", probe::document(availability.is_ok()));
    availability.map(|()| 0)
}

#[cfg(target_os = "linux")]
fn probe(policy_path: &Path) -> Result<i32, Failure> {
    policy::load_host(policy_path)?;
    let bwrap = linux::bwrap_path();
    let facts = probe::LinuxFacts {
        bwrap: bwrap
            .as_ref()
            .map(|path| path.to_string_lossy().into_owned()),
        userns: bwrap.as_deref().is_some_and(linux::userns_works),
        apparmor_restrict_unprivileged_userns: linux::apparmor_userns_restriction(),
    };
    let enforceable = facts.bwrap.is_some() && facts.userns;
    println!("{}", probe::linux_document(enforceable, &facts));
    if enforceable {
        return Ok(0);
    }
    backend_available()?;
    Err(unenforceable(format!(
        "bwrap cannot create a user namespace on this host (apparmor_restrict_unprivileged_userns={}); tools cannot run confined",
        facts
            .apparmor_restrict_unprivileged_userns
            .map_or_else(|| "absent".to_owned(), |value| value.to_string())
    )))
}

fn resolve_tool(name: &str) -> Result<PathBuf, Failure> {
    let path = Path::new(name);
    if name.contains('/') {
        let absolute = if path.is_absolute() {
            path.to_path_buf()
        } else {
            env::current_dir()
                .map_err(|error| usage(format!("cannot read the current directory: {error}")))?
                .join(path)
        };
        if absolute.is_file() {
            return Ok(absolute);
        }
        return Err(usage(format!("tool not found: {name}")));
    }
    let search = env::var_os("PATH").unwrap_or_default();
    for dir in env::split_paths(&search) {
        let candidate = dir.join(name);
        if candidate.is_file() {
            return Ok(candidate);
        }
    }
    Err(usage(format!("tool not found on PATH: {name}")))
}

fn workspace(cwd: Option<&Path>) -> Result<PathBuf, Failure> {
    let given = match cwd {
        Some(dir) => dir.to_path_buf(),
        None => env::current_dir()
            .map_err(|error| usage(format!("cannot read the current directory: {error}")))?,
    };
    let canonical = given
        .canonicalize()
        .map_err(|error| usage(format!("--cwd {}: {error}", given.display())))?;
    if !canonical.is_dir() {
        return Err(usage(format!(
            "--cwd {} is not a directory",
            given.display()
        )));
    }
    Ok(canonical)
}

fn gateway_socket(net: Net) -> Result<Option<PathBuf>, Failure> {
    if net != Net::Gateway {
        return Ok(None);
    }
    match env::var_os(seatbelt::GATEWAY_SOCKET_VAR) {
        Some(value) if !value.is_empty() => Ok(Some(PathBuf::from(value))),
        _ => Err(unenforceable(format!(
            "net gateway needs {} to name the gateway socket; the tool was not run",
            seatbelt::GATEWAY_SOCKET_VAR
        ))),
    }
}

fn outcome(status: ExitStatus) -> (Option<i32>, Option<i32>, i32) {
    if let Some(code) = status.code() {
        return (Some(code), None, code);
    }
    if let Some(signal) = status.signal() {
        return (None, Some(signal), 128 + signal);
    }
    (None, None, 1)
}

/// What every backend needs to launch one call.
struct Call<'a> {
    run: &'a cli::Run,
    tool: &'a Path,
    workspace: &'a Path,
    tmp: &'a Path,
    socket: Option<&'a Path>,
    /// Symlinks on the way to runtime paths; bwrap recreates them, Seatbelt needs none.
    #[cfg_attr(not(target_os = "linux"), allow(dead_code))]
    links: Vec<(PathBuf, PathBuf)>,
    #[cfg(target_os = "macos")]
    deny_write: Vec<PathBuf>,
    #[cfg(target_os = "macos")]
    deny_unlink: Vec<PathBuf>,
}

/// What a backend reports back: the exit status, the pid for the report name, the profile hash.
struct Launched {
    status: ExitStatus,
    pid: u32,
    profile_sha256: String,
}

#[cfg(target_os = "macos")]
const BACKEND: &str = seatbelt::BACKEND;
#[cfg(not(target_os = "macos"))]
const BACKEND: &str = bwrap::BACKEND;

#[cfg(target_os = "macos")]
fn launch(
    call: &Call<'_>,
    effective: &mut Effective,
    _: &mut Vec<Narrowing>,
) -> Result<Launched, Failure> {
    let mut profile = seatbelt::profile(effective, call.socket)?;
    for path in &call.deny_unlink {
        use std::fmt::Write as _;
        let path = sbpl::quote(path)?;
        let _ = writeln!(profile, "(deny file-write-unlink (subpath {path}))");
    }
    for path in &call.deny_write {
        use std::fmt::Write as _;
        let quoted = sbpl::quote(path)?;
        let _ = writeln!(profile, "(deny file-write* file-link (subpath {quoted}))");
    }
    let profile_sha256 = hex::encode(Sha256::digest(profile.as_bytes()));
    let mut command = Command::new(seatbelt::SANDBOX_EXEC);
    cs_child_signals::reset_on_exec(&mut command);
    command
        .arg("-p")
        .arg(&profile)
        .arg(call.tool)
        .args(&call.run.args);
    command.current_dir(call.workspace);
    let tmp = call.tmp;
    command.env("TMPDIR", tmp).env("TMP", tmp).env("TEMP", tmp);
    let extra = effective.profile.map(|p| p.env(tmp, env::consts::OS));
    for (name, value) in extra.unwrap_or_default() {
        command.env(name, value);
    }
    for (name, path) in &effective.sockets {
        command.env(policy::socket_var(name), path);
    }
    seatbelt::apply_developer_dir(&mut command, effective);
    let mut child = command.spawn().map_err(|error| {
        unenforceable(format!("cannot start {}: {error}", seatbelt::SANDBOX_EXEC))
    })?;
    let status = child
        .wait()
        .map_err(|error| unenforceable(format!("waiting for the tool failed: {error}")))?;
    Ok(Launched {
        status,
        pid: child.id(),
        profile_sha256,
    })
}

#[cfg(target_os = "linux")]
fn launch(
    call: &Call<'_>,
    effective: &mut Effective,
    narrowed: &mut Vec<Narrowing>,
) -> Result<Launched, Failure> {
    let bwrap_bin = linux::bwrap_path()
        .ok_or_else(|| unenforceable("bwrap is not installed; the tool was not run"))?;
    let plan = bwrap::plan(effective, &call.links, call.tool);
    effective.read.retain(|path| !plan.missing.contains(path));
    narrowed.extend(bwrap::missing_narrowings(&plan.missing));
    let canonical_socket = match call.socket {
        Some(socket) => Some(socket.canonicalize().map_err(|error| {
            unenforceable(format!(
                "gateway socket {}: {error}; the tool was not run",
                socket.display()
            ))
        })?),
        None => None,
    };
    let mut sockets = Vec::new();
    let mut socket_vars = Vec::new();
    for (name, seen) in &effective.sockets {
        let canonical = seen.canonicalize().map_err(|error| {
            unenforceable(format!(
                "socket {name} {}: {error}; the tool was not run",
                seen.display()
            ))
        })?;
        sockets.push((canonical, seen.clone()));
        socket_vars.push(policy::socket_var(name));
    }
    let tmp = call.tmp;
    let mut env = vec![
        ("TMPDIR", tmp.as_os_str()),
        ("TMP", tmp.as_os_str()),
        ("TEMP", tmp.as_os_str()),
    ];
    let extra = effective
        .profile
        .map(|p| p.env(tmp, env::consts::OS))
        .unwrap_or_default();
    env.extend(extra.iter().map(|(name, value)| (*name, value.as_os_str())));
    env.extend(
        socket_vars
            .iter()
            .zip(&sockets)
            .map(|(name, (_, seen))| (name.as_str(), seen.as_os_str())),
    );
    let ran = linux::run(
        &bwrap_bin,
        &plan,
        &linux::Call {
            net: effective.net,
            gateway: canonical_socket.as_deref().zip(call.socket),
            sockets: &sockets,
            workspace: call.workspace,
            tool: call.tool,
            args: &call.run.args,
            env: &env,
        },
    )?;
    Ok(Launched {
        status: ran.status,
        pid: ran.pid,
        profile_sha256: hex::encode(Sha256::digest(&ran.identity)),
    })
}

#[cfg(not(any(target_os = "macos", target_os = "linux")))]
fn launch(_: &Call<'_>, _: &mut Effective, _: &mut Vec<Narrowing>) -> Result<Launched, Failure> {
    backend_available().map(|()| unreachable!())
}

fn grant_repo_view(
    effective: &mut Effective,
    view: &cli::RepoView,
) -> Result<Vec<PathBuf>, Failure> {
    let canonical = |path: &Path| {
        path.canonicalize()
            .map_err(|error| unenforceable(format!("repo view {}: {error}", path.display())))
    };
    let snapshot = canonical(&view.path)?;
    let mut denied = vec![snapshot.clone()];
    for path in &view.deny_write {
        let path = canonical(path)?;
        if !denied.contains(&path) {
            denied.push(path);
        }
    }
    let mut readable = vec![snapshot];
    for path in view.read_roots.iter().chain(&view.read_links) {
        let path = canonical(path)?;
        if !denied.contains(&path) {
            denied.push(path.clone());
        }
        readable.push(path);
    }
    // Reject intersecting writable binds. A parent bind or a nested write grant would
    // otherwise expose these trees on Linux, where reads use read-only mounts.
    for path in &denied {
        if effective
            .write
            .iter()
            .any(|root| path.starts_with(root) || root.starts_with(path))
        {
            return Err(unenforceable(format!(
                "repo view overlaps writable root: {}",
                path.display()
            )));
        }
    }
    effective.read.extend(readable);
    Ok(denied)
}

fn execute(run: &cli::Run) -> Result<i32, Failure> {
    backend_available()?;
    let host = policy::load_host(&run.policy)?;
    let code_root = policy::code_root(&run.policy);
    let home = policy::home_from_env()?;
    let workspace = workspace(run.cwd.as_deref())?;
    let tool = resolve_tool(&run.tool)?;
    let descriptor = if run.widening.is_some() {
        None
    } else {
        policy::descriptor_for(&tool, &run.args, &code_root)?
    };
    let request = policy::load_request(descriptor.as_deref())?;
    // Removed when this function returns, on every path, after the child has exited.
    // A call SIGKILLed by its runner never ran `Drop`; clear such leftovers first.
    tmp::sweep_orphans(&env::temp_dir());
    let call_tmp = tmp::CallTmp::create(&env::temp_dir())?;
    let tmp = call_tmp.path();
    let (mut effective, mut narrowed) = policy::intersect(
        &host,
        &request,
        &workspace,
        tmp,
        &code_root,
        &home,
        &|name: &str| env::var_os(name),
    )?;
    #[cfg_attr(not(target_os = "macos"), allow(unused_variables))]
    let deny_unlink = if let Some(grant) = &run.widening {
        widening::apply(&mut effective, grant, &host, &tool, &run.args)?
    } else {
        Vec::new()
    };
    if run.widening.is_some() {
        effective.read.push(tool.canonicalize().map_err(|error| {
            unenforceable(format!("cannot resolve approved executable: {error}"))
        })?);
    } else {
        policy::grant_tool_read(&mut effective, &tool);
    }
    let deny_write = run
        .repo_view
        .as_ref()
        .map(|view| grant_repo_view(&mut effective, view))
        .transpose()?
        .unwrap_or_default();
    let socket = gateway_socket(effective.net)?;
    let mut links = Vec::new();
    if cfg!(target_os = "linux") {
        let path = env::var_os("PATH");
        let search = path.as_deref();
        let profile = effective.profile;
        links = policy::runtime_links(&workspace, search, &host, profile, &code_root, &home)?;
        if let Some(view) = &run.repo_view {
            for path in &view.read_links {
                let target = path
                    .canonicalize()
                    .map_err(|error| unenforceable(error.to_string()))?;
                if *path != target {
                    links.push((path.clone(), target));
                }
            }
        }
    } else if let Some(view) = &run.repo_view {
        effective.read.extend(view.read_links.iter().cloned());
    }
    let call = Call {
        run,
        tool: &tool,
        workspace: &workspace,
        tmp,
        socket: socket.as_deref(),
        links,
        #[cfg(target_os = "macos")]
        deny_write,
        #[cfg(target_os = "macos")]
        deny_unlink,
    };
    #[cfg(not(target_os = "macos"))]
    drop(deny_write);
    let started = Instant::now();
    let launched = launch(&call, &mut effective, &mut narrowed)?;
    let duration_ms = u64::try_from(started.elapsed().as_millis()).unwrap_or(u64::MAX);
    let (exit, signal, code) = outcome(launched.status);
    if let Some(dir) = &run.report_dir {
        let report = report::Report {
            backend: BACKEND,
            tool: tool.to_string_lossy().into_owned(),
            args: &run.args,
            cwd: &workspace,
            effective_policy: &effective,
            profile_sha256: launched.profile_sha256,
            narrowed: &narrowed,
            exit,
            signal,
            duration_ms,
        };
        if let Err(error) = report::write(dir, launched.pid, &report) {
            eprintln!("cs-sandbox: report not written: {error}");
        }
    }
    Ok(code)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lane_git_and_toolchain_bindings_stay_read_only() -> Result<(), Box<dyn std::error::Error>> {
        let temp = tempfile::tempdir()?;
        let base = temp.path().canonicalize()?;
        let workspace = base.join("workspace");
        let gitdir = base.join("worktree-admin");
        let objects = base.join("objects");
        let toolchain = base.join("toolchain");
        for dir in [&workspace, &gitdir, &objects, &toolchain] {
            std::fs::create_dir(dir)?;
        }
        let host = serde_json::from_str(r#"{"version":1,"runtime_read":[],"allow_net":["none"]}"#)?;
        let (mut effective, _) = policy::intersect(
            &host,
            &policy::Request::default(),
            &workspace,
            &base.join("tmp"),
            &base,
            &base,
            &|_: &str| None,
        )
        .map_err(|error| error.message().to_owned())?;
        let mut binding = cli::RepoView {
            path: gitdir.clone(),
            deny_write: Vec::new(),
            read_roots: vec![objects.clone(), toolchain.clone()],
            read_links: Vec::new(),
        };
        let denied = grant_repo_view(&mut effective, &binding)
            .map_err(|error| error.message().to_owned())?;
        for path in [gitdir, objects, toolchain] {
            assert!(effective.read.contains(&path));
            assert!(denied.contains(&path));
            assert!(!effective.write.contains(&path));
        }
        binding.read_roots.push(workspace);
        assert!(grant_repo_view(&mut effective, &binding).is_err());
        Ok(())
    }

    #[test]
    fn signal_deaths_map_to_128_plus_n() {
        let killed = ExitStatus::from_raw(9);
        assert_eq!(outcome(killed), (None, Some(9), 137));
        let exited = ExitStatus::from_raw(3 << 8);
        assert_eq!(outcome(exited), (Some(3), None, 3));
    }

    #[test]
    fn home_from_env_refuses_unset_and_empty() {
        assert_eq!(
            policy::require_home(None).err().map(|f| f.code()),
            Some(crate::failure::UNENFORCEABLE),
        );
        assert_eq!(
            policy::require_home(Some(std::ffi::OsStr::new("")))
                .err()
                .map(|f| f.code()),
            Some(crate::failure::UNENFORCEABLE),
        );
        let home = env::var_os("HOME");
        if let Some(value) = home.as_ref()
            && !value.is_empty()
        {
            assert_eq!(policy::home_from_env(), Ok(PathBuf::from(value)));
        }
    }

    #[test]
    fn gateway_without_socket_is_unenforceable() {
        // SAFETY-free: std::env mutation is unsafe in edition 2024, so this test only reads.
        if env::var_os(seatbelt::GATEWAY_SOCKET_VAR).is_none() {
            assert_eq!(
                gateway_socket(Net::Gateway).err().map(|f| f.code()),
                Some(101)
            );
        }
        assert_eq!(gateway_socket(Net::None), Ok(None));
        assert_eq!(gateway_socket(Net::All), Ok(None));
    }

    #[test]
    fn bare_names_resolve_on_path_and_missing_tools_are_usage_errors() {
        let echo = resolve_tool("echo");
        assert!(echo.is_ok(), "{echo:?}");
        assert_eq!(
            resolve_tool("/no/such/tool").err().map(|f| f.code()),
            Some(2)
        );
        assert_eq!(
            resolve_tool("no-such-tool-xyz").err().map(|f| f.code()),
            Some(2)
        );
    }
}
