//! Host policy, descriptor request, and the intersection that becomes the policy in force.

use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::ffi::OsString;
use std::path::{Component, Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::failure::{Failure, unenforceable};
use crate::profile::Profile;
use crate::write_env;

/// Network capability, least to most permissive.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Net {
    /// No network at all.
    #[default]
    None,
    /// One unix socket, the gateway's, and nothing else.
    Gateway,
    /// Localhost traffic for an action, with ports recorded separately.
    Loopback,
    /// Unrestricted network.
    All,
}

impl Net {
    /// The policy word for this value.
    pub fn word(self) -> &'static str {
        match self {
            Net::None => "none",
            Net::Gateway => "gateway",
            Net::Loopback => "loopback",
            Net::All => "all",
        }
    }
}

/// The host policy file (`cs/policy/sandbox.json`): what every tool may read, which network
/// values a descriptor may ask for, and which variables may name a write target, under which
/// roots. The tmp directory is the wrapper's, one per call.
#[derive(Debug, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct HostPolicy {
    /// Shape version; only 1 exists.
    pub version: u32,
    /// Absolute paths every tool may read; `$CODE_ROOT` and `$HOME` expand, and `$TOOL_PYTHON` is
    /// the tool interpreter's installation (`tool_python`). One list for every OS, or one list per
    /// OS (`{"macos": [...], "linux": [...]}`).
    pub runtime_read: RuntimeRead,
    /// Network values a descriptor may request; `none` is always granted.
    pub allow_net: Vec<Net>,
    /// Variable name -> absolute roots (`$HOME`, `$CODE_ROOT` expand) its directory must lie under.
    #[serde(default)]
    pub write_env: BTreeMap<String, Vec<String>>,
    /// Named profiles this host allows, each with its host-specific read paths. A profile not
    /// listed here is narrowed away when a descriptor asks for it.
    #[serde(default)]
    pub profiles: Profiles,
    /// Named unix sockets a descriptor may ask to reach: name -> absolute path (`$HOME`,
    /// `$CODE_ROOT` expand). A granted socket is the only network endpoint added; `net` is unchanged.
    #[serde(default)]
    pub sockets: BTreeMap<String, String>,
}

/// `profiles`: one optional entry per profile the wrapper knows; any other key is invalid.
#[derive(Debug, Default, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Profiles {
    /// The `browser` profile (`profile.rs`).
    pub browser: Option<ProfileGrant>,
    /// The coding-agent executor profile (`cli_executor.rs`).
    #[serde(rename = "cli-executor")]
    pub cli_executor: Option<ProfileGrant>,
}

/// What the host adds when it grants a profile.
#[derive(Debug, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct ProfileGrant {
    /// Extra absolute read paths, in the `runtime_read` shapes (`$CODE_ROOT`, `$HOME`, `$TOOL_PYTHON`);
    /// an absent one is skipped on Linux and reported, as for `runtime_read`.
    pub read: RuntimeRead,
}

impl HostPolicy {
    fn grant(&self, profile: Profile) -> Option<&ProfileGrant> {
        match profile {
            Profile::Browser => self.profiles.browser.as_ref(),
            Profile::CliExecutor => self.profiles.cli_executor.as_ref(),
        }
    }

    /// Every read list in force on `os`: `runtime_read`, then the granted profile's.
    fn read_lists(&self, os: &str, profile: Option<Profile>) -> Result<Vec<&String>, Failure> {
        let mut lists: Vec<&String> = self.runtime_read.for_os(os)?.iter().collect();
        if let Some(grant) = profile.and_then(|p| self.grant(p)) {
            lists.extend(grant.read.for_os(os)?);
        }
        Ok(lists)
    }
}

/// `runtime_read`: a list that holds on every OS, or a list per OS (phase 3b: the macOS and Linux
/// runtimes live at different paths).
#[derive(Debug, Deserialize, PartialEq, Eq)]
#[serde(untagged)]
pub enum RuntimeRead {
    /// The same paths on every OS.
    All(Vec<String>),
    /// Paths per OS; an OS without a list cannot be enforced (exit 101).
    PerOs(PerOs),
}

/// The per-OS form of `runtime_read`; keys are `std::env::consts::OS` values.
#[derive(Debug, Default, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct PerOs {
    /// Paths on macOS.
    pub macos: Option<Vec<String>>,
    /// Paths on Linux.
    pub linux: Option<Vec<String>>,
}

impl RuntimeRead {
    /// The list for `os`; a per-OS policy without one is unenforceable here.
    pub fn for_os(&self, os: &str) -> Result<&[String], Failure> {
        let list = match self {
            RuntimeRead::All(list) => Some(list),
            RuntimeRead::PerOs(per) => match os {
                "macos" => per.macos.as_ref(),
                "linux" => per.linux.as_ref(),
                _ => None,
            },
        };
        list.map(Vec::as_slice).ok_or_else(|| {
            unenforceable(format!(
                "invalid policy: runtime_read has no list for {os}; the tool was not run"
            ))
        })
    }
}

/// The descriptor's optional `sandbox` object: what the tool asks for.
#[derive(Debug, Default, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields, default)]
pub struct Request {
    /// Requested network capability.
    pub net: Net,
    /// Extra workspace-relative read paths.
    pub read: Vec<String>,
    /// Extra workspace-relative write paths.
    pub write: Vec<String>,
    /// Variables naming a directory outside the workspace the tool writes to.
    pub write_env: Vec<String>,
    /// A named profile (`browser`); granted only when the host lists it.
    pub profile: Option<Profile>,
    /// Named unix sockets (host `sockets`) the tool connects to.
    pub sockets: Vec<String>,
}

/// One request the host policy did not grant in full; the report lists every one.
#[derive(Debug, Serialize, PartialEq, Eq)]
pub struct Narrowing {
    /// Which capability was narrowed.
    pub capability: String,
    /// What the descriptor asked for.
    pub requested: String,
    /// What the tool got.
    pub granted: String,
    /// Why.
    pub reason: String,
}

/// Whether `path` lies under any granted read or write subtree.
fn path_covered(path: &Path, effective: &Effective) -> bool {
    effective
        .read
        .iter()
        .chain(effective.write.iter())
        .any(|root| path.starts_with(root))
}

/// The tool binary must be readable under a deny-default profile (shell scripts and loaders);
/// native tools may need siblings beside the binary. Adds the canonical tool path and, when it was
/// not already covered, its parent directory.
pub fn grant_tool_read(effective: &mut Effective, tool: &Path) {
    let tool = tool.canonicalize().unwrap_or_else(|_| tool.to_path_buf());
    if path_covered(&tool, effective) {
        return;
    }
    effective.read.push(tool.clone());
    if let Some(parent) = tool.parent()
        && parent != Path::new("/")
        && !path_covered(parent, effective)
    {
        effective.read.push(parent.to_path_buf());
    }
}

/// The policy in force for one call, after the intersection.
#[derive(Debug, Serialize, PartialEq, Eq)]
pub struct Effective {
    /// The canonical workspace path.
    pub workspace: PathBuf,
    /// Every readable subtree.
    pub read: Vec<PathBuf>,
    /// The resolved developer directory passed to macOS tools.
    #[serde(skip_serializing)]
    pub developer_dir: Option<PathBuf>,
    /// Every writable subtree.
    pub write: Vec<PathBuf>,
    /// The network capability granted.
    pub net: Net,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub loopback_ports: Vec<u16>,
    /// The call's private tmp directory, outside the workspace, named by `TMPDIR`.
    pub tmp: PathBuf,
    /// Each granted `write_env` variable and its canonical directory (also in `read` and `write`).
    pub write_env: BTreeMap<String, PathBuf>,
    /// The granted profile, if any; its reads are already in `read`.
    pub profile: Option<Profile>,
    /// Each granted socket name and its path as the host lists it (the tool sees this path, named
    /// by `CS_SOCKET_<NAME>`).
    pub sockets: BTreeMap<String, PathBuf>,
}

/// Read and validate the host policy file.
pub fn load_host(path: &Path) -> Result<HostPolicy, Failure> {
    let shown = path.display();
    let text = std::fs::read_to_string(path)
        .map_err(|error| unenforceable(format!("cannot read policy {shown}: {error}")))?;
    let host: HostPolicy = serde_json::from_str(&text)
        .map_err(|error| unenforceable(format!("invalid policy {shown}: {error}")))?;
    if host.version != 1 {
        return Err(unenforceable(format!(
            "invalid policy {shown}: version {} is not 1",
            host.version
        )));
    }
    if let Some(name) = host.sockets.keys().find(|name| !socket_name_ok(name)) {
        return Err(unenforceable(format!(
            "invalid policy {shown}: socket name {name:?} is not [a-z0-9][a-z0-9-]*"
        )));
    }
    Ok(host)
}

/// A socket name: lowercase letters, digits and dashes, starting with a letter or digit, so
/// `CS_SOCKET_<NAME>` is a valid variable name.
fn socket_name_ok(name: &str) -> bool {
    name.chars()
        .next()
        .is_some_and(|c| c.is_ascii_lowercase() || c.is_ascii_digit())
        && name
            .chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-')
}

/// The variable naming a granted socket's path for the tool: `browser-public` ->
/// `CS_SOCKET_BROWSER_PUBLIC`.
pub fn socket_var(name: &str) -> String {
    format!("CS_SOCKET_{}", name.to_ascii_uppercase().replace('-', "_"))
}

/// `$CODE_ROOT`: `CS_CODE_ROOT` when set, else the policy file's grandparent directory
/// (the code root when the file is `cs/policy/sandbox.json`).
pub fn code_root(policy_path: &Path) -> PathBuf {
    if let Some(root) = env::var_os("CS_CODE_ROOT") {
        return PathBuf::from(root);
    }
    let absolute = if policy_path.is_absolute() {
        policy_path.to_path_buf()
    } else {
        env::current_dir().unwrap_or_default().join(policy_path)
    };
    let grandparent = absolute.parent().and_then(Path::parent);
    grandparent.map_or_else(|| PathBuf::from("/"), Path::to_path_buf)
}

/// The monorepo directory holding the code root (`cs`'s parent in a checkout).
pub fn repo_root(code_root: &Path) -> PathBuf {
    code_root
        .parent()
        .map_or_else(|| code_root.to_path_buf(), Path::to_path_buf)
}

/// The read-only token for the repo root; read lists only.
#[allow(dead_code)] // named token in policy JSON; only the string appears in read lists.
pub const REPO_ROOT: &str = "$REPO_ROOT";

/// Refuse when `HOME` is unset or empty (same class as a missing gateway socket).
pub fn require_home(home: Option<&std::ffi::OsStr>) -> Result<PathBuf, Failure> {
    match home {
        Some(value) if !value.is_empty() => Ok(PathBuf::from(value)),
        _ => Err(unenforceable(
            "HOME is unset or empty; the tool was not run".to_owned(),
        )),
    }
}

/// The process `HOME`, when set and non-empty.
pub fn home_from_env() -> Result<PathBuf, Failure> {
    require_home(env::var_os("HOME").as_deref())
}

/// Expand `$CODE_ROOT`, `$REPO_ROOT` and `$HOME` in a policy path.
pub fn expand(raw: &str, code_root: &Path, home: &Path) -> Result<String, Failure> {
    if home.as_os_str().is_empty() {
        return Err(unenforceable(
            "HOME is unset or empty; the tool was not run".to_owned(),
        ));
    }
    let repo = repo_root(code_root);
    Ok(raw
        .replace("$CODE_ROOT", &code_root.to_string_lossy())
        .replace("$REPO_ROOT", &repo.to_string_lossy())
        .replace("$HOME", &home.to_string_lossy()))
}

/// The read-only token for the tool interpreter's own installation. Read lists only.
pub const TOOL_PYTHON: &str = "$TOOL_PYTHON";

/// Follow `#!/usr/bin/env python3` in the tool's working directory. In particular,
/// the node's PATH can point through current/cs/.venv into an installed release
/// even when the policy belongs to a checkout with a different (or no) venv.
fn path_python(workspace: &Path, search: &std::ffi::OsStr) -> Option<PathBuf> {
    env::split_paths(search)
        .map(|dir| workspace.join(dir).join("python3"))
        .find(|path| {
            path.is_file() && rustix::fs::access(path, rustix::fs::Access::EXEC_OK).is_ok()
        })
}

fn python_prefix(bin: &Path) -> Option<&Path> {
    (bin.file_name()? == "bin").then_some(bin.parent()?)
}

/// Resolve symlinked interpreters without executing anything from PATH. For a
/// copied venv executable only, consult that executable's own pyvenv.cfg.
fn tool_python(executable: &Path, home: &Path) -> Option<PathBuf> {
    let python = executable.canonicalize().ok()?;
    let prefix = python_prefix(python.parent()?)?;
    let cfg = prefix.join("pyvenv.cfg");
    let base = if cfg.is_file() {
        let contents = std::fs::read_to_string(cfg).ok()?;
        let value = contents.lines().find_map(|line| {
            let (key, value) = line.split_once('=')?;
            (key.trim() == "home").then(|| value.trim())
        })?;
        let bin = Path::new(value);
        if !bin.is_absolute() {
            return None;
        }
        python_prefix(&bin.canonicalize().ok()?)?.to_owned()
    } else {
        prefix.to_owned()
    };
    // A shim in ~/bin must never turn into a read of the whole home. Require
    // CPython's stdlib landmark before granting a prefix derived from PATH.
    let home = home.canonicalize().unwrap_or_else(|_| home.to_owned());
    if home.starts_with(&base) || base.file_name()? == "releases" {
        return None;
    }
    let installed = std::fs::read_dir(base.join("lib"))
        .ok()?
        .flatten()
        .any(|entry| {
            entry
                .file_name()
                .as_encoded_bytes()
                .starts_with(b"python3.")
                && entry.path().join("os.py").is_file()
        });
    installed.then_some(base)
}

fn read_narrowing(raw: &str, reason: String) -> Narrowing {
    Narrowing {
        capability: "read".to_owned(),
        requested: raw.to_owned(),
        granted: "none".to_owned(),
        reason,
    }
}

/// The macOS developer tools used by xcrun shims. Read lists only.
const DEVELOPER_DIR: &str = "$DEVELOPER_DIR";

const COMMAND_LINE_TOOLS: &str = "/Library/Developer/CommandLineTools";

fn developer_dir(
    configured: Option<OsString>,
    command_line_tools: &Path,
    selected: impl FnOnce() -> Option<PathBuf>,
) -> Option<PathBuf> {
    let configured = configured
        .filter(|value| !value.is_empty())
        .map(PathBuf::from);
    let configured_dir = configured.as_deref().and_then(canonical_developer_dir);
    // Preserve operator overrides outside Xcode bundles. Inside an .app, prefer
    // CLT so xcrun does not invoke xcodebuild's first-launch checks in the sandbox.
    let prefer_clt = configured.is_none()
        || configured
            .as_deref()
            .into_iter()
            .chain(configured_dir.as_deref())
            .any(|path| {
                path.ancestors()
                    .any(|part| part.extension().is_some_and(|ext| ext == "app"))
            });
    if prefer_clt
        && command_line_tools.is_absolute()
        && ["usr/bin/git", "usr/bin/xcrun"]
            .iter()
            .any(|tool| command_line_tools.join(tool).is_file())
        && let Some(path) = canonical_developer_dir(command_line_tools)
    {
        return Some(path);
    }
    match configured {
        Some(_) => configured_dir,
        None => canonical_developer_dir(&selected()?),
    }
}

fn canonical_developer_dir(path: &Path) -> Option<PathBuf> {
    if !path.is_absolute() {
        return None;
    }
    let path = path.canonicalize().ok()?;
    (path.parent().is_some() && path.is_dir()).then_some(path)
}

fn host_developer_dir(configured: Option<OsString>) -> Option<PathBuf> {
    let command_line_tools = if cfg!(target_os = "macos") {
        Path::new(COMMAND_LINE_TOOLS)
    } else {
        Path::new("")
    };
    developer_dir(configured, command_line_tools, selected_developer_dir)
}

fn selected_developer_dir() -> Option<PathBuf> {
    if !cfg!(target_os = "macos") {
        return None;
    }
    let output = std::process::Command::new("/usr/bin/xcode-select")
        .arg("-p")
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    Some(PathBuf::from(
        std::str::from_utf8(&output.stdout)
            .ok()?
            .trim_end_matches('\n'),
    ))
}

fn developer_read_root(developer: &Path) -> &Path {
    // Xcode tools read Info.plist and load frameworks outside Contents/Developer.
    if developer.ends_with("Contents/Developer")
        && let Some(bundle) = developer.ancestors().nth(2)
        && bundle
            .extension()
            .is_some_and(|extension| extension == "app")
    {
        return bundle;
    }
    developer
}

/// Expand one read-list entry, dropping it when an optional token cannot be resolved.
fn expand_read(
    raw: &str,
    code_root: &Path,
    home: &Path,
    resolve_python: &dyn Fn() -> Option<PathBuf>,
    resolve_developer_dir: &dyn Fn() -> Option<PathBuf>,
) -> Result<Option<PathBuf>, Failure> {
    if raw == DEVELOPER_DIR {
        return Ok(resolve_developer_dir());
    }
    if raw == TOOL_PYTHON {
        return Ok(resolve_python());
    }
    let mut expanded = expand(raw, code_root, home)?;
    if raw.contains(TOOL_PYTHON) {
        let Some(base) = resolve_python() else {
            return Ok(None);
        };
        expanded = expanded.replace(TOOL_PYTHON, &base.to_string_lossy());
    }
    Ok(Some(PathBuf::from(expanded)))
}

/// The tool's descriptor. The file pair's sidecar `<tool>.json` when it exists; else, for a
/// `runtime: exe` tool: the one descriptor in `$CODE_ROOT/tools/bin` whose `bin`,
/// resolved as both runners resolve it (relative to the directory holding the code root, unless
/// absolute), is this tool and whose `args` are exactly this call's arguments. The runners exec
/// nothing else for such a descriptor, and the model cannot choose argv, so the match names the
/// descriptor the runner used. Two matches cannot be told apart: exit 101. None: the default request.
pub fn descriptor_for(
    tool: &Path,
    args: &[String],
    code_root: &Path,
) -> Result<Option<PathBuf>, Failure> {
    let mut name = tool.as_os_str().to_owned();
    name.push(".json");
    let sidecar = PathBuf::from(name);
    if sidecar.is_file() {
        return Ok(Some(sidecar));
    }
    let Ok(target) = tool.canonicalize() else {
        return Ok(None);
    };
    let repo = code_root.parent().unwrap_or(code_root);
    let Ok(entries) = std::fs::read_dir(code_root.join("tools/bin")) else {
        return Ok(None);
    };
    let mut found: Vec<PathBuf> = entries
        .filter_map(Result::ok)
        .map(|entry| entry.path())
        .filter(|path| path.extension().is_some_and(|ext| ext == "json"))
        .filter(|path| exe_matches(path, repo, &target, args))
        .collect();
    found.sort();
    match found.len() {
        0 => Ok(None),
        1 => Ok(found.pop()),
        _ => Err(unenforceable(format!(
            "{} runtime exe descriptors name {} with these args: {}",
            found.len(),
            target.display(),
            found
                .iter()
                .map(|path| path.display().to_string())
                .collect::<Vec<_>>()
                .join(", ")
        ))),
    }
}

/// Whether the descriptor at `path` is `runtime: exe` with this `bin` and exactly these `args`.
/// An unreadable or malformed file is not a match: it cannot be the descriptor a runner exec'd.
fn exe_matches(path: &Path, repo: &Path, target: &Path, args: &[String]) -> bool {
    let Ok(text) = std::fs::read_to_string(path) else {
        return false;
    };
    let Ok(value) = serde_json::from_str::<serde_json::Value>(&text) else {
        return false;
    };
    let Some(bin) = value.get("bin").and_then(serde_json::Value::as_str) else {
        return false;
    };
    let wanted: Option<Vec<&str>> = match value.get("args") {
        None | Some(serde_json::Value::Null) => Some(Vec::new()),
        Some(list) => list
            .as_array()
            .and_then(|items| items.iter().map(serde_json::Value::as_str).collect()),
    };
    value.get("runtime").and_then(serde_json::Value::as_str) == Some("exe")
        && !bin.is_empty()
        && wanted.is_some_and(|wanted| wanted == args)
        && repo.join(bin).canonicalize().is_ok_and(|bin| bin == target)
}

/// Read the descriptor's `sandbox` object; no descriptor, or an absent object, is the default
/// request (net none, nothing extra).
pub fn load_request(descriptor: Option<&Path>) -> Result<Request, Failure> {
    let Some(descriptor) = descriptor else {
        return Ok(Request::default());
    };
    let shown = descriptor.display();
    let text = std::fs::read_to_string(descriptor)
        .map_err(|error| unenforceable(format!("cannot read descriptor {shown}: {error}")))?;
    let value: serde_json::Value = serde_json::from_str(&text)
        .map_err(|error| unenforceable(format!("invalid descriptor {shown}: {error}")))?;
    match value.get("sandbox") {
        None | Some(serde_json::Value::Null) => Ok(Request::default()),
        Some(sandbox) if !sandbox.is_object() => Err(unenforceable(format!(
            "invalid descriptor {shown}: sandbox must be an object"
        ))),
        Some(sandbox) => serde_json::from_value(sandbox.clone())
            .map_err(|error| unenforceable(format!("invalid descriptor {shown}: sandbox {error}"))),
    }
}

/// Resolve a workspace-relative request inside the canonical workspace. Absolute paths, `..`,
/// and symlinks that leave the workspace are refused; the part that does not exist yet is kept
/// lexically under the deepest existing ancestor.
pub fn resolve_inside(workspace: &Path, relative: &str) -> Result<PathBuf, Failure> {
    let escape = || unenforceable(format!("requested path escapes the workspace: {relative}"));
    let path = Path::new(relative);
    if relative.is_empty() || path.is_absolute() {
        return Err(escape());
    }
    for component in path.components() {
        match component {
            Component::Normal(_) | Component::CurDir => {}
            _ => return Err(escape()),
        }
    }
    let mut existing = workspace.join(path);
    let mut missing: Vec<OsString> = Vec::new();
    while !existing.exists() {
        let Some(name) = existing.file_name() else {
            return Err(escape());
        };
        missing.push(name.to_owned());
        let Some(parent) = existing.parent() else {
            return Err(escape());
        };
        existing = parent.to_path_buf();
    }
    let mut resolved = existing.canonicalize().map_err(|_| escape())?;
    if !resolved.starts_with(workspace) {
        return Err(escape());
    }
    for name in missing.iter().rev() {
        resolved.push(name);
    }
    Ok(resolved)
}

fn runtime_paths(
    host: &HostPolicy,
    profile: Option<Profile>,
    code_root: &Path,
    home: &Path,
    narrowed: &mut Vec<Narrowing>,
    resolve_python: &dyn Fn() -> Option<PathBuf>,
    resolve_developer_dir: &dyn Fn() -> Option<PathBuf>,
) -> Result<(BTreeSet<PathBuf>, Option<PathBuf>), Failure> {
    let mut paths = BTreeSet::new();
    let mut developer_dir = None;
    for raw in host.read_lists(env::consts::OS, profile)? {
        let Some(expanded) =
            expand_read(raw, code_root, home, resolve_python, resolve_developer_dir)?
        else {
            if raw.contains(TOOL_PYTHON) {
                narrowed.push(read_narrowing(
                    raw,
                    format!("{TOOL_PYTHON} does not resolve from python3 on PATH"),
                ));
            }
            continue;
        };
        if raw == DEVELOPER_DIR {
            paths.insert(developer_read_root(&expanded).to_path_buf());
            developer_dir = Some(expanded);
            continue;
        }
        if !expanded.is_absolute() {
            return Err(unenforceable(format!(
                "invalid policy: runtime_read entry is not absolute: {raw}"
            )));
        }
        paths.insert(expanded.canonicalize().unwrap_or(expanded));
    }
    Ok((paths, developer_dir))
}

/// Every symlink on the way to a `runtime_read` path, as (link, canonical target): `/lib64` on most
/// Linux hosts, `/etc/resolv.conf` on Ubuntu. Seatbelt resolves links in the kernel and needs none
/// of these; bwrap's empty root must recreate them, or `#!/bin/sh` and the ELF interpreter
/// `/lib64/ld-linux-x86-64.so.2` would not exist inside the sandbox.
pub fn runtime_links(
    workspace: &Path,
    search: Option<&std::ffi::OsStr>,
    host: &HostPolicy,
    profile: Option<Profile>,
    code_root: &Path,
    home: &Path,
) -> Result<Vec<(PathBuf, PathBuf)>, Failure> {
    let mut links = BTreeSet::new();
    let python = std::cell::LazyCell::new(|| path_python(workspace, search?));
    for raw in host.read_lists(env::consts::OS, profile)? {
        let Some(expanded) = expand_read(
            raw,
            code_root,
            home,
            &|| tool_python(python.as_deref()?, home),
            &|| host_developer_dir(env::var_os("DEVELOPER_DIR")),
        )?
        else {
            continue;
        };
        // Recreate an external venv/shim alias in bwrap's empty root. The
        // mount planner only adds links to already visible targets.
        if raw == TOOL_PYTHON
            && let Some(alias) = python.as_ref()
            && !alias.components().any(|c| c == Component::ParentDir)
            && let Ok(target) = alias.canonicalize()
            && *alias != target
        {
            links.insert((alias.clone(), target));
        }
        let mut prefix = PathBuf::new();
        for component in expanded.components() {
            prefix.push(component);
            let is_link = std::fs::symlink_metadata(&prefix).is_ok_and(|m| m.is_symlink());
            if is_link && let Ok(target) = prefix.canonicalize() {
                links.insert((prefix.clone(), target));
            }
        }
    }
    Ok(links.into_iter().collect())
}

/// The intersection: reads = runtime reads, the workspace, the tmp directory and the requested
/// reads; writes = the workspace, the tmp directory and the requested writes; net = the request
/// when the host lists it, else `none`, recorded as a narrowing. Denial wins; nothing is widened.
/// `tmp` is the call's canonical private tmp directory, already created by the caller. A requested
/// `write_env` variable adds its directory to reads and writes when `write_env::grant` allows it
/// (`var` reads the environment). Protected overlaps fail closed. Other unavailable grants are narrowed.
pub fn intersect(
    host: &HostPolicy,
    request: &Request,
    workspace: &Path,
    tmp: &Path,
    code_root: &Path,
    home: &Path,
    var: &dyn Fn(&str) -> Option<OsString>,
) -> Result<(Effective, Vec<Narrowing>), Failure> {
    let mut narrowed = Vec::new();
    let profile = match request.profile {
        Some(wanted) if host.grant(wanted).is_none() => {
            narrowed.push(Narrowing {
                capability: "profile".to_owned(),
                requested: wanted.word().to_owned(),
                granted: "none".to_owned(),
                reason: format!("host profiles does not list {}", wanted.word()),
            });
            None
        }
        other => other,
    };
    let resolve_python = || tool_python(&path_python(workspace, &var("PATH")?)?, home);
    let (mut read, developer_dir) = runtime_paths(
        host,
        profile,
        code_root,
        home,
        &mut narrowed,
        &resolve_python,
        &|| host_developer_dir(var("DEVELOPER_DIR")),
    )?;
    read.insert(workspace.to_path_buf());
    read.insert(tmp.to_path_buf());
    for relative in &request.read {
        read.insert(resolve_inside(workspace, relative)?);
    }
    let mut write = BTreeSet::new();
    write.insert(workspace.to_path_buf());
    write.insert(tmp.to_path_buf());
    for relative in &request.write {
        write.insert(resolve_inside(workspace, relative)?);
    }
    let mut env_writes = BTreeMap::new();
    for name in &request.write_env {
        let Some(raw_roots) = host.write_env.get(name) else {
            narrowed.push(write_env_narrowing(
                name,
                format!("host write_env does not list {name}"),
            ));
            continue;
        };
        let roots = absolute_roots(raw_roots, code_root, home)?;
        let bounds = write_env::Bounds {
            workspace,
            code_root,
            home,
            roots: &roots,
        };
        match write_env::grant(name, var(name), &bounds) {
            Ok(dir) => {
                read.insert(dir.clone());
                write.insert(dir.clone());
                env_writes.insert(name.clone(), dir);
            }
            Err(write_env::GrantError::Narrowed(reason)) => {
                narrowed.push(write_env_narrowing(name, reason));
            }
            Err(write_env::GrantError::Unenforceable(failure)) => return Err(failure),
        }
    }
    let sockets = grant_sockets(host, &request.sockets, code_root, home, &mut narrowed)?;
    let net = if request.net == Net::None || host.allow_net.contains(&request.net) {
        request.net
    } else {
        narrowed.push(Narrowing {
            capability: "net".to_owned(),
            requested: request.net.word().to_owned(),
            granted: Net::None.word().to_owned(),
            reason: format!("host allow_net does not list {}", request.net.word()),
        });
        Net::None
    };
    let effective = Effective {
        workspace: workspace.to_path_buf(),
        read: read.into_iter().collect(),
        developer_dir,
        write: write.into_iter().collect(),
        net,
        loopback_ports: Vec::new(),
        tmp: tmp.to_path_buf(),
        write_env: env_writes,
        profile,
        sockets,
    };
    Ok((effective, narrowed))
}

/// The requested sockets the host lists and that exist as sockets now; every other request is a
/// `socket` narrowing. A listed path that is not absolute is an invalid policy (exit 101).
fn grant_sockets(
    host: &HostPolicy,
    requested: &[String],
    code_root: &Path,
    home: &Path,
    narrowed: &mut Vec<Narrowing>,
) -> Result<BTreeMap<String, PathBuf>, Failure> {
    use std::os::unix::fs::FileTypeExt;
    let mut granted = BTreeMap::new();
    for name in requested {
        let refuse = |reason: String| Narrowing {
            capability: "socket".to_owned(),
            requested: name.clone(),
            granted: "none".to_owned(),
            reason,
        };
        let Some(raw) = host.sockets.get(name) else {
            narrowed.push(refuse(format!("host sockets does not list {name}")));
            continue;
        };
        let path = PathBuf::from(expand(raw, code_root, home)?);
        if !path.is_absolute() {
            return Err(unenforceable(format!(
                "invalid policy: socket {name} is not absolute: {raw}"
            )));
        }
        match std::fs::metadata(&path) {
            Ok(meta) if meta.file_type().is_socket() => {
                granted.insert(name.clone(), path);
            }
            Ok(_) => narrowed.push(refuse(format!("{} is not a socket", path.display()))),
            Err(error) => narrowed.push(refuse(format!("{}: {error}", path.display()))),
        }
    }
    Ok(granted)
}

fn write_env_narrowing(name: &str, reason: String) -> Narrowing {
    Narrowing {
        capability: "write_env".to_owned(),
        requested: name.to_owned(),
        granted: "none".to_owned(),
        reason,
    }
}

fn absolute_roots(raw: &[String], code_root: &Path, home: &Path) -> Result<Vec<PathBuf>, Failure> {
    let mut roots = Vec::new();
    for entry in raw {
        let expanded = PathBuf::from(expand(entry, code_root, home)?);
        if !expanded.is_absolute() {
            return Err(unenforceable(format!(
                "invalid policy: write_env root is not absolute: {entry}"
            )));
        }
        roots.push(expanded);
    }
    Ok(roots)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn no_env(_: &str) -> Option<OsString> {
        None
    }

    fn host(allow_net: &[Net]) -> HostPolicy {
        HostPolicy {
            version: 1,
            runtime_read: RuntimeRead::All(vec!["/usr".to_owned(), "$CODE_ROOT/tools".to_owned()]),
            allow_net: allow_net.to_vec(),
            write_env: BTreeMap::new(),
            profiles: Profiles::default(),
            sockets: BTreeMap::new(),
        }
    }

    fn workspace() -> Result<tempfile::TempDir, String> {
        let dir = tempfile::tempdir().map_err(|error| error.to_string())?;
        std::fs::create_dir(dir.path().join("sub")).map_err(|error| error.to_string())?;
        std::fs::write(dir.path().join("a.txt"), "alpha\n").map_err(|error| error.to_string())?;
        Ok(dir)
    }

    fn canonical(dir: &tempfile::TempDir) -> Result<PathBuf, String> {
        dir.path().canonicalize().map_err(|error| error.to_string())
    }

    #[test]
    fn host_policy_parses_and_rejects_bad_shapes() -> Result<(), String> {
        let dir = tempfile::tempdir().map_err(|error| error.to_string())?;
        let file = dir.path().join("p.json");
        let good = r#"{"version":1,"runtime_read":["/usr"],"allow_net":["none","all"]}"#;
        std::fs::write(&file, good).map_err(|error| error.to_string())?;
        let parsed = load_host(&file).map_err(|failure| failure.message().to_owned())?;
        assert_eq!(parsed, host(&[Net::None, Net::All]).with_usr_only());
        let with_env = r#"{"version":1,"runtime_read":["/usr"],"allow_net":["none"],"write_env":{"CS_X":["$HOME/.contextstack"]}}"#;
        std::fs::write(&file, with_env).map_err(|error| error.to_string())?;
        let parsed = load_host(&file).map_err(|failure| failure.message().to_owned())?;
        assert_eq!(
            parsed.write_env.get("CS_X"),
            Some(&vec!["$HOME/.contextstack".to_owned()])
        );
        let with_profile = r#"{"version":1,"runtime_read":["/usr"],"allow_net":["all"],"profiles":{"browser":{"read":{"macos":["$HOME/b"]}}}}"#;
        std::fs::write(&file, with_profile).map_err(|error| error.to_string())?;
        let parsed = load_host(&file).map_err(|failure| failure.message().to_owned())?;
        let reads = parsed.profiles.browser.map(|grant| grant.read);
        let want = RuntimeRead::PerOs(PerOs {
            macos: Some(vec!["$HOME/b".to_owned()]),
            linux: None,
        });
        assert_eq!(reads, Some(want));
        for bad in [
            "{not json",
            r#"{"version":2,"runtime_read":[],"allow_net":[]}"#,
            r#"{"version":1,"runtime_read":[],"allow_net":["lan"]}"#,
            r#"{"version":1,"runtime_read":[],"allow_net":[],"extra":1}"#,
            r#"{"version":1,"runtime_read":[],"allow_net":[],"tmp_in_workspace":".cs-tmp"}"#,
            r#"{"version":1,"runtime_read":[],"allow_net":[],"write_env":["CS_X"]}"#,
            r#"{"version":1,"runtime_read":[],"allow_net":[],"write_env":{"CS_X":"/s"}}"#,
            r#"{"version":1,"allow_net":[]}"#,
            r#"{"version":1,"runtime_read":{"windows":["/x"]},"allow_net":[]}"#,
            r#"{"version":1,"runtime_read":{"linux":"/usr"},"allow_net":[]}"#,
            r#"{"version":1,"runtime_read":[],"allow_net":[],"profiles":{"gpu":{"read":[]}}}"#,
            r#"{"version":1,"runtime_read":[],"allow_net":[],"profiles":{"browser":{}}}"#,
            r#"{"version":1,"runtime_read":[],"allow_net":[],"profiles":{"browser":{"read":[],"mach":[]}}}"#,
        ] {
            std::fs::write(&file, bad).map_err(|error| error.to_string())?;
            let code = load_host(&file).err().map(|failure| failure.code());
            assert_eq!(code, Some(101), "{bad}");
        }
        let missing = load_host(&dir.path().join("absent.json"))
            .err()
            .map(|f| f.code());
        assert_eq!(missing, Some(101));
        Ok(())
    }

    #[test]
    fn runtime_read_is_one_list_or_one_list_per_os() -> Result<(), String> {
        let dir = tempfile::tempdir().map_err(|error| error.to_string())?;
        let file = dir.path().join("p.json");
        let per_os = r#"{"version":1,"runtime_read":{"macos":["/opt/homebrew"],"linux":["/usr"]},"allow_net":["none"]}"#;
        std::fs::write(&file, per_os).map_err(|error| error.to_string())?;
        let parsed = load_host(&file).map_err(|failure| failure.message().to_owned())?;
        let list = |os: &str| parsed.runtime_read.for_os(os).map(<[String]>::to_vec);
        assert_eq!(list("macos"), Ok(vec!["/opt/homebrew".to_owned()]));
        assert_eq!(list("linux"), Ok(vec!["/usr".to_owned()]));
        assert_eq!(list("freebsd").err().map(|f| f.code()), Some(101));
        let only_mac = RuntimeRead::PerOs(PerOs {
            macos: Some(vec!["/usr".to_owned()]),
            linux: None,
        });
        let missing = only_mac.for_os("linux").err();
        assert_eq!(missing.as_ref().map(Failure::code), Some(101));
        assert!(
            missing
                .map(|f| f.message().to_owned())
                .unwrap_or_default()
                .contains("no list for linux")
        );
        let all = RuntimeRead::All(vec!["/usr".to_owned()]);
        assert_eq!(all.for_os("linux"), all.for_os("macos"));
        Ok(())
    }

    #[test]
    fn developer_dir_prefers_environment() -> Result<(), String> {
        let dir = tempfile::tempdir().map_err(|e| e.to_string())?;
        let path = canonical(&dir)?;
        let resolved = developer_dir(Some(path.clone().into_os_string()), Path::new(""), || {
            panic!("xcode-select should not run with DEVELOPER_DIR set")
        });
        assert_eq!(resolved, Some(path));
        Ok(())
    }

    #[test]
    fn developer_dir_uses_xcode_select_when_unset() -> Result<(), String> {
        let dir = tempfile::tempdir().map_err(|e| e.to_string())?;
        let path = canonical(&dir)?;
        assert_eq!(
            developer_dir(None, Path::new(""), || Some(dir.path().to_path_buf())),
            Some(path)
        );
        Ok(())
    }

    #[test]
    fn developer_dir_drops_failed_or_unsafe_resolution() {
        assert_eq!(developer_dir(None, Path::new(""), || None), None);
        assert_eq!(
            developer_dir(None, Path::new(""), || Some(PathBuf::from("/"))),
            None
        );
        assert_eq!(
            developer_dir(None, Path::new(""), || Some(PathBuf::from("relative"))),
            None
        );
    }

    #[test]
    fn developer_dir_grants_bundle_read_and_sets_environment() -> Result<(), String> {
        check_developer_dir(
            Some("Xcode.app/Contents/Developer"),
            None,
            "Xcode.app/Contents/Developer",
            "Xcode.app",
        )
    }

    #[test]
    fn developer_dir_grants_command_line_tools_read_and_sets_environment() -> Result<(), String> {
        check_developer_dir(None, Some("git"), "CommandLineTools", "CommandLineTools")
    }

    #[test]
    fn developer_dir_prefers_clt_over_configured_xcode() -> Result<(), String> {
        check_developer_dir(
            Some("Xcode.app/Contents/Developer"),
            Some("xcrun"),
            "CommandLineTools",
            "CommandLineTools",
        )
    }

    #[test]
    fn developer_dir_retains_custom_override_with_clt_installed() -> Result<(), String> {
        check_developer_dir(Some("custom"), Some("git"), "custom", "custom")
    }

    fn check_developer_dir(
        configured_path: Option<&str>,
        clt_tool: Option<&str>,
        developer_path: &str,
        read_path: &str,
    ) -> Result<(), String> {
        let dir = tempfile::tempdir().map_err(|e| e.to_string())?;
        let root = canonical(&dir)?;
        let developer = root.join(developer_path);
        let read_root = root.join(read_path);
        let clt = root.join("CommandLineTools");
        if let Some(tool) = clt_tool {
            std::fs::create_dir_all(clt.join("usr/bin")).map_err(|e| e.to_string())?;
            std::fs::write(clt.join("usr/bin").join(tool), "").map_err(|e| e.to_string())?;
        }
        let configured = configured_path
            .map(|path| {
                let path = root.join(path);
                std::fs::create_dir_all(&path).map_err(|e| e.to_string())?;
                let alias = root.join("configured");
                std::os::unix::fs::symlink(path, &alias).map_err(|e| e.to_string())?;
                Ok::<_, String>(alias.into_os_string())
            })
            .transpose()?;
        let mut host = host(&[Net::None]);
        host.runtime_read = RuntimeRead::All(vec![DEVELOPER_DIR.to_owned()]);
        let (paths, chosen) = runtime_paths(
            &host,
            None,
            Path::new("/code"),
            Path::new("/home"),
            &mut Vec::new(),
            &|| None,
            &|| {
                developer_dir(configured.clone(), &clt, || {
                    panic!("xcode-select should not run")
                })
            },
        )
        .map_err(|failure| failure.message().to_owned())?;
        assert_eq!(paths, BTreeSet::from([read_root]));
        assert_eq!(chosen.as_ref(), Some(&developer));
        let (mut effective, _) = intersect(
            &self::host(&[Net::None]),
            &Request::default(),
            Path::new("/workspace"),
            Path::new("/tmp/sandbox"),
            Path::new("/code"),
            Path::new("/home"),
            &no_env,
        )
        .map_err(|failure| failure.message().to_owned())?;
        effective.developer_dir = chosen;
        let mut command = std::process::Command::new(crate::seatbelt::SANDBOX_EXEC);
        crate::seatbelt::apply_developer_dir(&mut command, &effective);
        assert_eq!(
            command.get_envs().collect::<Vec<_>>(),
            vec![("DEVELOPER_DIR".as_ref(), Some(developer.as_os_str()))]
        );
        Ok(())
    }

    #[test]
    fn runtime_links_name_every_symlinked_prefix() -> Result<(), String> {
        let dir = tempfile::tempdir().map_err(|error| error.to_string())?;
        let root = dir
            .path()
            .canonicalize()
            .map_err(|error| error.to_string())?;
        std::fs::create_dir_all(root.join("usr/lib")).map_err(|e| e.to_string())?;
        std::fs::write(root.join("usr/lib/ld.so"), "").map_err(|e| e.to_string())?;
        std::os::unix::fs::symlink("usr/lib", root.join("lib64")).map_err(|e| e.to_string())?;
        let mut policy = host(&[]);
        policy.runtime_read = RuntimeRead::All(vec![
            format!("{}/lib64/ld.so", root.display()),
            format!("{}/usr", root.display()),
        ]);
        let links = runtime_links(
            Path::new("/ws"),
            None,
            &policy,
            None,
            Path::new("/c"),
            Path::new("/h"),
        )
        .map_err(|failure| failure.message().to_owned())?;
        assert_eq!(links, vec![(root.join("lib64"), root.join("usr/lib"))]);
        Ok(())
    }

    fn python_install(prefix: &Path) -> std::io::Result<()> {
        use std::os::unix::fs::{PermissionsExt, symlink};
        std::fs::create_dir_all(prefix.join("bin"))?;
        std::fs::create_dir_all(prefix.join("lib/python3.13"))?;
        std::fs::write(prefix.join("lib/python3.13/os.py"), "")?;
        let python = prefix.join("bin/python3.13");
        std::fs::write(&python, "")?;
        std::fs::set_permissions(&python, std::fs::Permissions::from_mode(0o755))?;
        symlink("python3.13", prefix.join("bin/python3"))
    }

    #[test]
    fn tool_python_follows_path_with_or_without_a_checkout_venv()
    -> Result<(), Box<dyn std::error::Error>> {
        let dir = tempfile::tempdir()?;
        let root = dir.path().canonicalize()?;
        let code = root.join("cs");
        let base = root.join("releases/id/python/cpython-3.13");
        let other = root.join("uv/cpython-3.13");
        let ws = root.join("ws");
        let tmp = root.join("tmp");
        python_install(&base)?;
        python_install(&other)?;
        std::fs::create_dir_all(ws.join("shim"))?;
        std::fs::write(ws.join("shim/python3"), "not executable")?;
        std::os::unix::fs::symlink(base.join("bin/python3"), ws.join("python3"))?;
        let mut policy = host(&[Net::None]);
        policy.runtime_read = RuntimeRead::All(vec![TOOL_PYTHON.to_owned()]);
        let check = |path: OsString, expected: &Path| -> Result<(), String> {
            let (effective, narrowed) = intersect(
                &policy,
                &Request::default(),
                &ws,
                &tmp,
                &code,
                &root,
                &|name| (name == "PATH").then(|| path.clone()),
            )
            .map_err(|f| f.message().to_owned())?;
            assert!(narrowed.is_empty(), "{narrowed:?}");
            let mut reads = vec![ws.clone(), tmp.clone(), expected.to_owned()];
            reads.sort();
            assert_eq!(effective.read, reads);
            assert!(!effective.write.contains(&expected.to_owned()));
            Ok(())
        };
        let path = env::join_paths([Path::new("shim"), Path::new("."), &other.join("bin")])?;
        check(path.clone(), &base)?;
        let links = runtime_links(&ws, Some(&path), &policy, None, &code, &root)
            .map_err(|f| f.message().to_owned())?;
        assert_eq!(
            links,
            vec![(ws.join("python3"), base.join("bin/python3.13"))]
        );
        let venv = code.join(".venv");
        std::fs::create_dir_all(venv.join("bin"))?;
        std::fs::copy(other.join("bin/python3"), venv.join("bin/python3"))?;
        std::fs::write(
            venv.join("pyvenv.cfg"),
            format!("home = {}/bin", other.display()),
        )?;
        check(path, &base)?;
        check(venv.join("bin").into_os_string(), &other)?;
        Ok(())
    }

    #[test]
    fn tool_python_rejects_broad_or_missing_prefixes() -> Result<(), Box<dyn std::error::Error>> {
        let dir = tempfile::tempdir()?;
        let root = dir.path().canonicalize()?;
        let home = root.join("home");
        python_install(&home)?;
        python_install(&root.join("releases"))?;
        let mut policy = host(&[Net::None]);
        policy.runtime_read = RuntimeRead::All(vec![TOOL_PYTHON.to_owned()]);
        let shim = root.join("shim");
        python_install(&shim)?;
        std::fs::remove_file(shim.join("lib/python3.13/os.py"))?;
        for prefix in [&home, &root.join("releases"), &root.join("missing"), &shim] {
            let bin = prefix.join("bin");
            let (effective, narrowed) = intersect(
                &policy,
                &Request::default(),
                &root.join("ws"),
                &root.join("tmp"),
                &root,
                &home,
                &|name| (name == "PATH").then(|| bin.clone().into_os_string()),
            )
            .map_err(|f| f.message().to_owned())?;
            assert!(!effective.read.contains(prefix));
            assert_eq!(narrowed.len(), 1);
            assert_eq!(narrowed[0].requested, TOOL_PYTHON);
            assert_eq!(narrowed[0].granted, "none");
        }
        Ok(())
    }

    impl HostPolicy {
        fn with_usr_only(mut self) -> Self {
            self.runtime_read = RuntimeRead::All(vec!["/usr".to_owned()]);
            self
        }
    }

    #[test]
    fn expansion_covers_both_variables() -> Result<(), Failure> {
        let expanded = expand(
            "$CODE_ROOT/tools:$HOME/.local",
            Path::new("/code"),
            Path::new("/me"),
        )?;
        assert_eq!(expanded, "/code/tools:/me/.local");
        Ok(())
    }

    #[test]
    fn expansion_includes_repo_root() -> Result<(), Failure> {
        let expanded = expand(
            "$REPO_ROOT/target/release",
            Path::new("/repo/cs"),
            Path::new("/me"),
        )?;
        assert_eq!(expanded, "/repo/target/release");
        Ok(())
    }

    #[test]
    fn expansion_refuses_empty_home() {
        assert_eq!(
            expand("$HOME/.contextstack", Path::new("/code"), Path::new(""))
                .err()
                .map(|f| f.code()),
            Some(crate::failure::UNENFORCEABLE),
        );
    }

    #[test]
    fn require_home_refuses_unset_and_empty() {
        assert_eq!(
            require_home(None).err().map(|f| f.code()),
            Some(crate::failure::UNENFORCEABLE),
        );
        assert_eq!(
            require_home(Some(std::ffi::OsStr::new("")))
                .err()
                .map(|f| f.code()),
            Some(crate::failure::UNENFORCEABLE),
        );
    }

    #[test]
    fn request_defaults_and_rejects_unknown_fields() -> Result<(), String> {
        let dir = tempfile::tempdir().map_err(|error| error.to_string())?;
        assert_eq!(load_request(None), Ok(Request::default()));
        let descriptor = dir.path().join("tool.json");
        let tool = Some(descriptor.as_path());
        std::fs::write(&descriptor, r#"{"runtime":"python3"}"#)
            .map_err(|error| error.to_string())?;
        assert_eq!(load_request(tool), Ok(Request::default()));
        std::fs::write(
            &descriptor,
            r#"{"sandbox":{"net":"all","read":["in"],"write":["out"]}}"#,
        )
        .map_err(|error| error.to_string())?;
        let request = load_request(tool).map_err(|failure| failure.message().to_owned())?;
        assert_eq!(request.net, Net::All);
        assert_eq!(request.read, vec!["in".to_owned()]);
        assert_eq!(request.write, vec!["out".to_owned()]);
        for bad in [
            r#"{"sandbox":{"net":"lan"}}"#,
            r#"{"sandbox":{"exec":true}}"#,
            r#"{"sandbox":{"profile":"gpu"}}"#,
            r#"{"sandbox":[]}"#,
            "{broken",
        ] {
            std::fs::write(&descriptor, bad).map_err(|error| error.to_string())?;
            assert_eq!(
                load_request(tool).err().map(|f| f.code()),
                Some(101),
                "{bad}"
            );
        }
        Ok(())
    }

    #[test]
    fn exe_tools_find_their_descriptor_by_bin_and_args() -> Result<(), String> {
        let dir = tempfile::tempdir().map_err(|error| error.to_string())?;
        let repo = dir
            .path()
            .canonicalize()
            .map_err(|error| error.to_string())?;
        let code_root = repo.join("cs");
        let bin_dir = code_root.join("tools/bin");
        std::fs::create_dir_all(&bin_dir).map_err(|error| error.to_string())?;
        std::fs::create_dir_all(repo.join("target")).map_err(|error| error.to_string())?;
        let exe = repo.join("target/multi");
        std::fs::write(&exe, "").map_err(|error| error.to_string())?;
        let write = |name: &str, body: &str| std::fs::write(bin_dir.join(name), body);
        write(
            "fs_read.json",
            r#"{"runtime":"exe","bin":"target/multi","args":["fs_read"],"sandbox":{"net":"all"}}"#,
        )
        .map_err(|error| error.to_string())?;
        write(
            "fs_edit.json",
            r#"{"runtime":"exe","bin":"target/multi","args":["fs_edit"]}"#,
        )
        .map_err(|error| error.to_string())?;
        write("py.json", r#"{"runtime":"python3","args":["fs_read"]}"#)
            .map_err(|error| error.to_string())?;
        write("broken.json", "{broken").map_err(|error| error.to_string())?;
        let args = |words: &[&str]| words.iter().map(|w| (*w).to_owned()).collect::<Vec<_>>();
        let found = descriptor_for(&exe, &args(&["fs_read"]), &code_root)
            .map_err(|failure| failure.message().to_owned())?;
        assert_eq!(found, Some(bin_dir.join("fs_read.json")));
        let request = load_request(found.as_deref()).map_err(|f| f.message().to_owned())?;
        assert_eq!(request.net, Net::All);
        for other in [&["fs_read", "extra"][..], &[], &["fs_list"]] {
            assert_eq!(descriptor_for(&exe, &args(other), &code_root), Ok(None));
        }
        let absolute = format!(
            r#"{{"runtime":"exe","bin":"{}","args":["fs_read"]}}"#,
            exe.display()
        );
        write("twin.json", &absolute).map_err(|error| error.to_string())?;
        assert_eq!(
            descriptor_for(&exe, &args(&["fs_read"]), &code_root)
                .err()
                .map(|f| f.code()),
            Some(101)
        );
        std::fs::write(repo.join("target/multi.json"), "{}").map_err(|e| e.to_string())?;
        assert_eq!(
            descriptor_for(&exe, &args(&["fs_read"]), &code_root),
            Ok(Some(repo.join("target/multi.json")))
        );
        Ok(())
    }

    #[test]
    fn grant_tool_read_adds_the_binary_and_parent_when_outside_runtime_paths() -> Result<(), String>
    {
        let dir = workspace()?;
        let ws = canonical(&dir)?;
        let host = host(&[Net::None]);
        let (mut effective, _) = intersect(
            &host,
            &Request::default(),
            &ws,
            Path::new("/private/tmp/cs-sandbox-grant"),
            Path::new("/code"),
            Path::new("/me"),
            &no_env,
        )
        .map_err(|failure| failure.message().to_owned())?;
        let tool = PathBuf::from("/code/fixture/multi");
        assert!(!effective.read.iter().any(|p| tool.starts_with(p)));
        grant_tool_read(&mut effective, &tool);
        assert!(effective.read.contains(&tool));
        assert!(effective.read.contains(&PathBuf::from("/code/fixture")));
        let covered = PathBuf::from("/code/tools/bin/fs_read");
        let before = effective.read.len();
        grant_tool_read(&mut effective, &covered);
        assert_eq!(effective.read.len(), before);
        Ok(())
    }

    #[test]
    fn intersection_narrows_net_and_records_it() -> Result<(), String> {
        let dir = workspace()?;
        let ws = canonical(&dir)?;
        let request = Request {
            net: Net::All,
            read: vec!["sub".to_owned()],
            write: vec!["sub/new".to_owned()],
            write_env: Vec::new(),
            profile: None,
            sockets: Vec::new(),
        };
        let (effective, narrowed) = intersect(
            &host(&[Net::None]),
            &request,
            &ws,
            Path::new("/private/tmp/cs-sandbox-1-2"),
            Path::new("/code"),
            Path::new("/me"),
            &no_env,
        )
        .map_err(|failure| failure.message().to_owned())?;
        assert_eq!(effective.net, Net::None);
        assert_eq!(narrowed.len(), 1);
        assert_eq!(narrowed[0].capability, "net");
        assert_eq!(narrowed[0].requested, "all");
        assert_eq!(narrowed[0].granted, "none");
        assert!(effective.read.contains(&PathBuf::from("/code/tools")));
        assert!(effective.read.contains(&ws));
        assert!(effective.read.contains(&ws.join("sub")));
        let tmp = PathBuf::from("/private/tmp/cs-sandbox-1-2");
        assert_eq!(effective.tmp, tmp);
        assert!(effective.read.contains(&tmp));
        assert!(effective.write.contains(&tmp));
        assert!(effective.write.contains(&ws.join("sub/new")));
        Ok(())
    }

    #[test]
    fn intersection_grants_a_listed_net_without_narrowing() -> Result<(), String> {
        let dir = workspace()?;
        let ws = canonical(&dir)?;
        let request = Request {
            net: Net::Gateway,
            ..Request::default()
        };
        let (effective, narrowed) = intersect(
            &host(&[Net::Gateway]),
            &request,
            &ws,
            Path::new("/private/tmp/cs-sandbox-3-4"),
            Path::new("/code"),
            Path::new("/me"),
            &no_env,
        )
        .map_err(|failure| failure.message().to_owned())?;
        assert_eq!(effective.net, Net::Gateway);
        assert_eq!(narrowed, Vec::new());
        let tmp = PathBuf::from("/private/tmp/cs-sandbox-3-4");
        assert_eq!(effective.tmp, tmp);
        let mut want = vec![ws, tmp];
        want.sort();
        assert_eq!(effective.write, want);
        Ok(())
    }

    #[test]
    fn a_profile_is_granted_only_when_the_host_lists_it() -> Result<(), String> {
        let dir = workspace()?;
        let ws = canonical(&dir)?;
        let request = Request {
            profile: Some(Profile::Browser),
            ..Request::default()
        };
        let tmp = Path::new("/private/tmp/cs-sandbox-9-9");
        let run = |host: &HostPolicy| {
            intersect(
                host,
                &request,
                &ws,
                tmp,
                Path::new("/code"),
                Path::new("/me"),
                &no_env,
            )
            .map_err(|failure| failure.message().to_owned())
        };
        let (effective, narrowed) = run(&host(&[]))?;
        assert_eq!(effective.profile, None);
        assert!(!effective.read.contains(&PathBuf::from("/me/browsers")));
        assert_eq!(
            narrowed,
            vec![Narrowing {
                capability: "profile".to_owned(),
                requested: "browser".to_owned(),
                granted: "none".to_owned(),
                reason: "host profiles does not list browser".to_owned(),
            }]
        );
        let mut allowing = host(&[]);
        allowing.profiles.browser = Some(ProfileGrant {
            read: RuntimeRead::All(vec!["$HOME/browsers".to_owned()]),
        });
        let (effective, narrowed) = run(&allowing)?;
        assert_eq!(effective.profile, Some(Profile::Browser));
        assert!(effective.read.contains(&PathBuf::from("/me/browsers")));
        assert!(!effective.write.contains(&PathBuf::from("/me/browsers")));
        assert_eq!(narrowed, Vec::new());
        let (effective, _) = intersect(
            &allowing,
            &Request::default(),
            &ws,
            tmp,
            Path::new("/code"),
            Path::new("/me"),
            &no_env,
        )
        .map_err(|failure| failure.message().to_owned())?;
        assert_eq!(effective.profile, None);
        assert!(!effective.read.contains(&PathBuf::from("/me/browsers")));
        Ok(())
    }

    #[test]
    fn a_socket_is_granted_only_when_listed_and_a_live_socket() -> Result<(), String> {
        let dir = workspace()?;
        let ws = canonical(&dir)?;
        let state = tempfile::tempdir_in("/tmp").map_err(|error| error.to_string())?;
        let live = state.path().join("live.sock");
        let _listener =
            std::os::unix::net::UnixListener::bind(&live).map_err(|error| error.to_string())?;
        std::fs::write(state.path().join("file.sock"), "").map_err(|error| error.to_string())?;
        let mut policy = host(&[Net::None]);
        for name in ["live", "file", "gone"] {
            let path = state.path().join(format!("{name}.sock"));
            policy
                .sockets
                .insert(format!("b-{name}"), path.display().to_string());
        }
        let request = Request {
            sockets: ["b-live", "b-file", "b-gone", "b-unlisted"]
                .map(str::to_owned)
                .to_vec(),
            ..Request::default()
        };
        let tmp = Path::new("/private/tmp/cs-sandbox-9-9");
        let (effective, narrowed) = intersect(
            &policy,
            &request,
            &ws,
            tmp,
            Path::new("/code"),
            Path::new("/home/me"),
            &no_env,
        )
        .map_err(|failure| failure.message().to_owned())?;
        assert_eq!(
            effective.sockets,
            BTreeMap::from([("b-live".to_owned(), live.clone())])
        );
        assert_eq!(effective.net, Net::None);
        let refused: Vec<(&str, &str)> = narrowed
            .iter()
            .map(|n| (n.capability.as_str(), n.requested.as_str()))
            .collect();
        assert_eq!(
            refused,
            [
                ("socket", "b-file"),
                ("socket", "b-gone"),
                ("socket", "b-unlisted")
            ]
        );
        assert!(narrowed[0].reason.ends_with("is not a socket"));
        assert_eq!(narrowed[2].reason, "host sockets does not list b-unlisted");
        policy
            .sockets
            .insert("b-rel".to_owned(), "rel.sock".to_owned());
        let relative = Request {
            sockets: vec!["b-rel".to_owned()],
            ..Request::default()
        };
        let refused = intersect(
            &policy,
            &relative,
            &ws,
            tmp,
            Path::new("/code"),
            Path::new("/home/me"),
            &no_env,
        );
        assert_eq!(refused.err().map(|f| f.code()), Some(101));
        Ok(())
    }

    #[test]
    fn socket_names_are_checked_and_become_variables() -> Result<(), String> {
        let dir = tempfile::tempdir().map_err(|error| error.to_string())?;
        let file = dir.path().join("p.json");
        let good = r#"{"version":1,"runtime_read":["/usr"],"allow_net":["none"],"sockets":{"browser-public":"$HOME/.contextstack/b.sock"}}"#;
        std::fs::write(&file, good).map_err(|error| error.to_string())?;
        let parsed = load_host(&file).map_err(|failure| failure.message().to_owned())?;
        assert_eq!(parsed.sockets.len(), 1);
        for bad in ["Browser", "-x", "a_b", "a b", ""] {
            let text = format!(
                r#"{{"version":1,"runtime_read":["/usr"],"allow_net":["none"],"sockets":{{"{bad}":"/s"}}}}"#
            );
            std::fs::write(&file, text).map_err(|error| error.to_string())?;
            assert_eq!(load_host(&file).err().map(|f| f.code()), Some(101), "{bad}");
        }
        assert_eq!(socket_var("browser-public"), "CS_SOCKET_BROWSER_PUBLIC");
        let parsed: Request = serde_json::from_str(r#"{"sockets":["browser-public"]}"#)
            .map_err(|error| error.to_string())?;
        assert_eq!(parsed.sockets, vec!["browser-public".to_owned()]);
        Ok(())
    }

    #[test]
    fn relative_runtime_read_is_refused() -> Result<(), String> {
        let dir = workspace()?;
        let ws = canonical(&dir)?;
        let mut bad = host(&[]);
        bad.runtime_read = RuntimeRead::All(vec!["tools".to_owned()]);
        let code = intersect(
            &bad,
            &Request::default(),
            &ws,
            Path::new("/private/tmp/cs-sandbox-5-6"),
            Path::new("/c"),
            Path::new("/h"),
            &no_env,
        )
        .err()
        .map(|failure| failure.code());
        assert_eq!(code, Some(101));
        Ok(())
    }

    #[test]
    fn escapes_are_refused_lexically_and_through_symlinks() -> Result<(), String> {
        let dir = workspace()?;
        let ws = canonical(&dir)?;
        let outside = tempfile::tempdir().map_err(|error| error.to_string())?;
        std::os::unix::fs::symlink(outside.path(), ws.join("linkdir"))
            .map_err(|error| error.to_string())?;
        for relative in [
            "../x",
            "/abs",
            "",
            "sub/../../x",
            "linkdir",
            "linkdir/new.txt",
        ] {
            let code = resolve_inside(&ws, relative)
                .err()
                .map(|failure| failure.code());
            assert_eq!(code, Some(101), "{relative}");
        }
        assert_eq!(resolve_inside(&ws, "sub"), Ok(ws.join("sub")));
        assert_eq!(resolve_inside(&ws, "./a.txt"), Ok(ws.join("a.txt")));
        assert_eq!(
            resolve_inside(&ws, "sub/deep/new"),
            Ok(ws.join("sub/deep/new"))
        );
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn runtime_reads_are_canonical_on_macos() -> Result<(), String> {
        let dir = workspace()?;
        let ws = canonical(&dir)?;
        let mut policy = host(&[]);
        policy.runtime_read = RuntimeRead::All(vec!["/etc".to_owned(), "/tmp".to_owned()]);
        let (effective, _) = intersect(
            &policy,
            &Request::default(),
            &ws,
            Path::new("/private/tmp/cs-sandbox-5-6"),
            Path::new("/c"),
            Path::new("/h"),
            &no_env,
        )
        .map_err(|failure| failure.message().to_owned())?;
        assert!(effective.read.contains(&PathBuf::from("/private/etc")));
        assert!(effective.read.contains(&PathBuf::from("/private/tmp")));
        Ok(())
    }

    #[test]
    fn write_env_is_granted_under_its_root_and_narrowed_otherwise() -> Result<(), String> {
        let dir = workspace()?;
        let ws = canonical(&dir)?;
        let home_dir = tempfile::tempdir().map_err(|error| error.to_string())?;
        let home = home_dir
            .path()
            .canonicalize()
            .map_err(|error| error.to_string())?;
        let state = home.join(".contextstack/state/browser-state");
        let mut policy = host(&[Net::None]);
        policy
            .write_env
            .insert("CS_X".to_owned(), vec!["$HOME/.contextstack".to_owned()]);
        let request = Request {
            write_env: vec!["CS_X".to_owned(), "CS_UNLISTED".to_owned()],
            ..Request::default()
        };
        let tmp = Path::new("/private/tmp/cs-sandbox-9-9");
        let set = |name: &str| (name == "CS_X").then(|| state.clone().into_os_string());
        let (effective, narrowed) =
            intersect(&policy, &request, &ws, tmp, Path::new("/code"), &home, &set)
                .map_err(|failure| failure.message().to_owned())?;
        assert_eq!(effective.write_env.get("CS_X"), Some(&state));
        assert!(effective.write.contains(&state));
        assert!(effective.read.contains(&state));
        assert_eq!(narrowed.len(), 1);
        assert_eq!(narrowed[0].capability, "write_env");
        assert_eq!(narrowed[0].requested, "CS_UNLISTED");
        assert!(narrowed[0].reason.contains("does not list"));
        let broad = |_: &str| Some(home.join(".contextstack").into_os_string());
        let failure = intersect(
            &policy,
            &request,
            &ws,
            tmp,
            Path::new("/code"),
            &home,
            &broad,
        )
        .err()
        .ok_or("state root must be refused")?;
        assert_eq!(failure.code(), 101);
        assert!(failure.message().contains("unenforceable write_env"));
        let (unset, narrowed) = intersect(
            &policy,
            &request,
            &ws,
            tmp,
            Path::new("/code"),
            &home,
            &no_env,
        )
        .map_err(|failure| failure.message().to_owned())?;
        assert!(unset.write_env.is_empty());
        assert!(!unset.write.contains(&state));
        assert_eq!(narrowed[0].reason, "CS_X is unset");
        policy
            .write_env
            .insert("CS_X".to_owned(), vec!["relative/root".to_owned()]);
        let code = intersect(&policy, &request, &ws, tmp, Path::new("/code"), &home, &set)
            .err()
            .map(|failure| failure.code());
        assert_eq!(code, Some(101));
        Ok(())
    }
}
