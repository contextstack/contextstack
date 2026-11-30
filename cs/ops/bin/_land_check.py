"""Prepare and verify a detached sandboxed land checkout."""
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from itertools import groupby
from pathlib import Path
from urllib.parse import quote, quote_plus

import _land_prefetch
import _toolchains
from _estate_io import land_check_request, render_land_check_request, sandbox_request
from _land_prefetch import HOST_MODE, refusal

SEATBELT = "/usr/bin/sandbox-exec"
KIT = Path(__file__).resolve().parents[2]
SEATBELT_PROBE = KIT / "policy/seatbelt-probe.sb"
LINUX_BWRAP_PATH = "/usr/bin:/usr/local/bin"
KILL_SWITCH = 'set "land_check": "host" (the default) for the repo in %s to run its check on the host'
FLUX_HOST = "composer.fluxui.dev"
# macOS caps a Unix socket path at 104 bytes; this leaves over 70 for the names checks bind.
TMPDIR_LIMIT = 32
KEPT_LOG_BYTES = 4 * 1024 * 1024
KEPT_LOG_COUNT = 100
# Git URLs, hosting shorthands and "owner/repository".
GIT_SPEC = re.compile(r"(?i)git[+:@]|(?:github|gitlab|bitbucket|gist):|[^#]*\.git(?:#|$)|[\w-][\w.-]*/[\w.-]+(?:#|$)")
# "\berror" leaves out dependency names such as thiserror.
ERROR_LINE = re.compile(r"\berror|Error|ERROR|ERR!|\[plugin|Caused by:|\b[Ff]ailed|ENOTFOUND|EPERM")
STACK_FRAME = re.compile(r"at .*(?::\d+:\d+|<anonymous>|\bnative|\bindex \d+)\)?(?: \{)?$")


def sandbox_readiness(estate, *, platform=None):
    """The installed launcher and OS facilities needed to confine a land check."""
    platform = platform or sys.platform
    binary = estate / "current/bin/cs-sandbox"
    if platform in ("darwin", "macos"):
        try:
            result = subprocess.run([SEATBELT, "-f", str(SEATBELT_PROBE), "/usr/bin/true"],
                                    env=tool_environment(), stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, errors="replace", timeout=10)
            if result.returncode:
                return False, "cannot apply Seatbelt: " + (result.stderr.strip() or str(result.returncode))
        except (OSError, subprocess.TimeoutExpired) as error:
            return False, "cannot apply Seatbelt: " + str(error)
        backend = "Seatbelt"
    elif platform == "linux":
        from _linux_sandbox import sandbox_findings
        for finding in sandbox_findings(bwrap_path=LINUX_BWRAP_PATH):
            if not finding["ok"]:
                return False, "%s: %s" % (finding["check"], finding["detail"])
        backend = "bubblewrap (bwrap), user namespaces and seccomp"
    else:
        return False, "no land sandbox backend for " + platform
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return False, "installed cs-sandbox is missing or not executable at %s" % binary
    return True, backend + " ready"


def linux_gate_command(binary, request):
    """Use the existing Linux check launcher with private scratch and no host sockets or port relays."""
    reads = [*request["toolchain_roots"], *request["toolchain_links"], request["git_dir"]]
    writes = [request["cargo_target_dir"], *request["cache_dirs"]]
    executor = sandbox_request(
        workspace=request["worktree"], tmpdir=request["tmpdir"], home=request["home"],
        executable="/bin/sh", lookup_path=(), ssh_auth_sock=request["ssh_auth_sock"],
        check_scratch=request["scratch"], read_roots=[*reads, *writes],
        caller_grants=[dict(path=path, access="read_write") for path in writes],
        deny_write_roots=[request["main_checkout"], request["git_dir"], *request["readonly_dirs"]],
        toolchains=dict(cargo_configured=True, read_roots=request["toolchain_roots"],
                        proxy_paths=request["toolchain_links"]))
    return [str(binary), "--policy", str(KIT / "policy/sandbox.json"), "--profile", "lane-check-run",
            "--request-json", json.dumps(executor, separators=(",", ":")), "--", "/bin/sh", "-c"]


def host_only_regressions(worktree):
    goals = (worktree / "cs/tasks/regressions").glob("*/goal.md")
    result = set()
    for goal in goals:
        if goal.is_symlink() or not goal.is_file() or goal.resolve() != goal:
            continue
        frontmatter = goal.read_text().split("---\n", 2)
        if len(frontmatter) == 3 and not frontmatter[0] and re.search(r"^host_only: ", frontmatter[1], re.M):
            result.add(goal.parent.name)
    return result


def uncovered(host_only, output):
    names = r"([a-z0-9][a-z0-9_.-]*(?:/[a-z0-9][a-z0-9_.-]*)?)"
    legacy = re.findall(r"^([^:\n]+): skipped: needs host \(", output, re.M)
    markers = re.findall(r"^check: host-only uncovered: " + names + r"$", output, re.M)
    return sorted(host_only.union(legacy, markers))


def tool_environment():
    names = ("LANG", "LC_ALL", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "UV_PYTHON_INSTALL_DIR")
    env = {name: os.environ[name] for name in names if name in os.environ}
    path = os.environ.get("PATH", os.defpath)
    env["PATH"] = os.pathsep.join(p for p in path.split(os.pathsep) if os.path.isabs(p))
    return env


def error_tail(output):
    """The first error lines and the last few, with stack frames collapsed: at most 12 lines of 240."""
    # Registry and proxy diagnostics can embed credentials in URLs. Redact before truncating.
    from _job_reason import redact_diagnostic

    output = redact_diagnostic(output)
    lines = []
    for is_frame, group in groupby(filter(None, map(str.strip, output.splitlines())),
                                   lambda line: bool(STACK_FRAME.match(line))):
        lines.extend(["… %d stack frames …" % len(list(group))] if is_frame else group)
    errors = [index for index, line in enumerate(lines) if ERROR_LINE.search(line)][:8]
    return "\n".join(lines[index][:240] for index in sorted({*errors, *range(len(lines))[-4:]}))


def prep(run, argv, cwd, env, record, *, kind, path, command=None, error_detail=error_tail):
    entry = {"command": command or " ".join(argv[:2]), "status": "started", "kind": kind, "path": path,
             "result": "failed"}
    record.append(entry)
    rc, output = run(argv, cwd, env)
    entry["status"] = rc
    if rc:
        detail = error_detail(output)
        raise RuntimeError("%s: %s pre-fetch failed (%s)%s"
                           % (path, entry["command"], rc, ": " + detail if detail else ""))
    entry["result"] = "fetched"


def skip(record, command, kind, path, reason):
    record.append({"command": command, "status": "skipped", "kind": kind, "path": path, "result": "skipped",
                   "reason": reason})


def copy_cache(source, destination):
    flags = "-cR" if sys.platform == "darwin" else "-R"
    subprocess.run(["/bin/cp", flags, str(source), str(destination)], check=True, stdin=subprocess.DEVNULL)


def project_files(worktree, relative, names):
    """The project directory, whose dependency inputs are regular files reached through no symlink."""
    project = worktree / relative
    if project.resolve() != project:
        raise RuntimeError("%s: dependency project path must not traverse a symlink %s" % (relative, HOST_MODE))
    for name in names:
        source = project / name
        if source.is_symlink() or not source.is_file():
            raise RuntimeError("%s: %s must exist and be a regular file %s" % (relative, name, HOST_MODE))
    return project


def staging_directory(scratch, kind, relative):
    # Projects share names (a/web, b/web), so each is staged under its kind and whole path.
    staging = scratch / "prefetch" / ("%s-%s" % (kind, hashlib.sha256(os.fsencode(relative)).hexdigest()[:12]))
    staging.mkdir(parents=True)
    return staging


def load_json(path, relative):
    try:
        return json.loads(path.read_text())
    except ValueError:
        raise RuntimeError("%s: %s is not valid JSON %s" % (relative, path.name, HOST_MODE)) from None


def spec_problem(spec):
    """What a refused npm dependency spec is, for the refusal message."""
    if isinstance(spec, str):
        for prefix, problem in (("file:", "is a file path"), ("link:", "is a link"),
                                ("workspace:", "is a workspace link")):
            if prefix in spec:
                return problem
        if spec.startswith((".", "/", "~/")):
            return "is a file path"
        if GIT_SPEC.match(spec):
            return "is a git URL"
        if "://" in spec:
            return "is a URL"
    return "is not a registry version range"


def npm_dependencies(worktree, run, scratch, env, record, relative, npm="npm"):
    project = project_files(worktree, relative, ("package-lock.json", "package.json"))
    lock, manifest = project / "package-lock.json", project / "package.json"
    modules = project / "node_modules"
    if modules.exists() or modules.is_symlink():
        raise RuntimeError("%s: node_modules must come from the dependency install %s" % (relative, HOST_MODE))
    staging = staging_directory(scratch, "npm", relative)
    # Keep candidate .npmrc, local dependencies and Git helpers out of the host install.
    lock_data = load_json(lock, relative)
    manifest_data = load_json(manifest, relative)
    packages = lock_data.get("packages") if isinstance(lock_data, dict) else None
    if not isinstance(packages, dict) or not isinstance(manifest_data, dict) or lock_data.get("lockfileVersion") != 3:
        raise refusal(relative, "expected npm lockfile version 3 and a package manifest")
    dependency_keys = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
    version_range = r"[\d*^~<>=xX|. +\-]+[\w.*^~<>=| +\-]*"
    # npm reads a leading dot or an archive suffix as a local path.
    not_path = r"(?!\.|.*\.(?i:tgz|tar|tar\.gz)$)"
    registry_spec = re.compile(r"(?:npm:(?:@[\w.-]+/)?[\w.-]+@)?" + not_path + version_range)

    def check_specs(specs, where, nested=False):
        if not isinstance(specs, dict):
            raise refusal(relative, "%s entries must be registry version ranges" % where)
        for name, spec in specs.items():
            if nested and isinstance(spec, dict):
                check_specs(spec, where, nested)
            elif not isinstance(spec, str) or not registry_spec.fullmatch(spec):
                raise refusal(relative, '%s "%s" %s' % (where, name, spec_problem(spec)))

    for source, package in [(None, manifest_data), *packages.items()]:
        if not isinstance(package, dict):
            raise refusal(relative, "invalid npm dependency entry")
        for key in dependency_keys:
            where = ("package.json dependency" if source is None
                     else "package-lock.json %s %s" % (source or "root", key))
            check_specs(package.get(key, {}), where)
    check_specs(manifest_data.get("overrides", {}), "package.json override", nested=True)
    check_specs(manifest_data.get("resolutions", {}), "package.json resolution")
    for name, spec in packages.items():
        if not name:
            continue
        if spec.get("link") or not (
            str(spec.get("resolved", "")).startswith("https://registry.npmjs.org/") and spec.get("integrity")
            or spec.get("inBundle") is True and "resolved" not in spec and "/node_modules/" in name
        ):
            raise refusal(relative, 'package-lock.json package "%s" is not a pinned registry tarball '
                                    "or a bundled package" % name)
    # npm only needs package identity and dependency specs, including the version
    # overrides it resolved the lock with. Omit executable and project-discovery
    # settings such as scripts and workspaces.
    install_keys = ("name", "version", *dependency_keys)
    manifest_keys = (*install_keys, "overrides", "resolutions")
    (staging / manifest.name).write_text(json.dumps({k: manifest_data[k] for k in manifest_keys if k in manifest_data}))
    (staging / lock.name).write_text(json.dumps({k: lock_data[k] for k in (*install_keys, "lockfileVersion",
                                                                        "requires", "packages") if k in lock_data}))
    # npm refuses to load one file as both user and global config, so each gets its own empty file.
    user_rc, global_rc = scratch / "npmrc-user", scratch / "npmrc-global"
    user_rc.write_text(""); global_rc.write_text("")
    prep(run, [npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund",
               "--userconfig=%s" % user_rc, "--globalconfig=%s" % global_rc], staging, env, record,
         command="npm ci", kind="npm", path=relative)
    # npm creates no node_modules for a project without dependencies.
    if (staging / "node_modules").is_dir():
        (staging / "node_modules").rename(modules)


def cargo_dependencies(worktree, target, scratch, env, run, record, relative):
    project = project_files(worktree, relative, ("Cargo.lock", "Cargo.toml"))
    checkout_target = project / "target"
    if checkout_target.exists() or checkout_target.is_symlink():
        raise RuntimeError("%s: tracked target path conflicts with the private Cargo target directory %s"
                           % (relative, HOST_MODE))
    workspace = _land_prefetch.validate_cargo(project, relative)
    # Outside the checkout, Cargo cannot discover candidate config or rustup overrides.
    cargo_env = _toolchains.cargo_lane_env(scratch, land=True)
    registry = Path(cargo_env["CARGO_HOME"]) / "registry"
    if registry.is_symlink():
        host_registry = registry.resolve()
        registry.unlink()
        # Cargo's cache lock is relative to CARGO_HOME. Use a private
        # registry with that lock rather than writing to the host cache.
        copy_cache(host_registry, registry)
    manifest = project / "Cargo.toml"
    original = None if workspace else manifest.read_bytes()
    try:
        # Cargo searches parent directories for a workspace when the manifest is standalone.
        if original is not None:
            manifest.write_bytes(original + b"\n[workspace]\n")
        prep(run, ["cargo", "fetch", "--locked", "--manifest-path", str(manifest)], scratch,
             {**env, **cargo_env, "CARGO_NET_OFFLINE": "false", "RUSTUP_AUTO_INSTALL": "0",
              "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}, record, kind="cargo", path=relative)
    finally:
        if original is not None:
            manifest.write_bytes(original)
    env.update(cargo_env)
    # The check also locates built binaries using checkout-relative paths.
    checkout_target.symlink_to(target, target_is_directory=True)


def python_dependencies(worktree, scratch, env, run, record, relative):
    """Sync one uv project. Returns the host cache to copy once every project is synced, if there is one."""
    names = ["uv.lock", "pyproject.toml"]
    pin = worktree / relative / ".python-version"
    if pin.exists() or pin.is_symlink():
        names.append(pin.name)
    project = project_files(worktree, relative, names)
    if not shutil.which("uv", path=env["PATH"]):
        skip(record, "uv sync", "uv", relative, "missing tools: uv")
        return None
    import tomllib

    staging = staging_directory(scratch, "uv", relative)
    for name in names:
        shutil.copyfile(project / name, staging / name)
    config = tomllib.loads((staging / "pyproject.toml").read_text())
    if set(config.get("tool", {}).get("uv", {})) - {"package", "python-preference"}:
        raise refusal(relative, "pyproject.toml has project uv overrides (tool.uv)")
    project_config = config.get("project", {})
    dependency_groups = (project_config.get("dependencies", []),
                         *project_config.get("optional-dependencies", {}).values(),
                         *config.get("dependency-groups", {}).values())
    for group in dependency_groups:
        for requirement in group:
            if isinstance(requirement, str) and "@" in requirement:
                raise refusal(relative, 'pyproject.toml dependency "%s" is a direct URL'
                              % requirement.split("@")[0].strip())
    for package in tomllib.loads((staging / "uv.lock").read_text()).get("package", []):
        if "source" not in package:
            raise refusal(relative, "uv.lock package is missing 'source'")
        if package["source"] not in ({"virtual": "."}, {"registry": "https://pypi.org/simple"}):
            raise refusal(relative, 'uv.lock package "%s" is not from PyPI' % package.get("name"))
        artifacts = [("wheel", wheel) for wheel in package.get("wheels", [])]
        if "sdist" in package:
            artifacts.append(("sdist", package["sdist"]))
        for kind, artifact in artifacts:
            if not re.fullmatch(r"https://files\.pythonhosted\.org/[^\s]+", artifact.get("url", "")):
                raise refusal(relative, "uv.lock %s is missing a valid 'url' on files.pythonhosted.org" % kind)
            if not re.fullmatch(r"sha256:[a-fA-F0-9]{64}", str(artifact.get("hash", ""))):
                raise refusal(relative, 'uv.lock package "%s" %s is missing a valid SHA-256 hash'
                              % (package.get("name"), kind))
    uv_env = _toolchains.uv_lane_env(scratch, land=True)
    uv_env.update(UV_LINK_MODE="copy", UV_NO_BUILD="1", UV_KEYRING_PROVIDER="disabled")
    host_cache = _toolchains.land_uv_cache()
    host_env = {**env, **uv_env, "UV_OFFLINE": "0"}
    if host_cache is not None:
        host_env["UV_CACHE_DIR"] = str(host_cache)
    prep(run, ["uv", "sync", "--locked", "--no-install-project", "--no-build"], staging,
         host_env, record, kind="uv", path=relative)
    env.update(uv_env)
    return host_cache


def read_composer_auth(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ""
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("unsafe Composer credentials file %s: use a regular file you own with mode 0600" % path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        if os.fstat(stream.fileno()) != info:
            raise RuntimeError("Composer credentials file changed while opening %s" % path)
        return stream.read()


def composer_auth(main, relative):
    home = Path.home()
    config = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config"))
    directories = [home / ".composer", config / "composer", main / relative]
    if "COMPOSER_HOME" in os.environ:
        directories.insert(0, Path(os.environ["COMPOSER_HOME"]))
    for source in (None, *(directory / "auth.json" for directory in directories)):
        try:
            raw = os.environ.get("COMPOSER_AUTH") if source is None else read_composer_auth(source)
            auth = json.loads(raw) if raw else {}
            if not isinstance(auth, dict):
                raise ValueError
        except ValueError:
            raise RuntimeError("invalid Composer credentials in %s" % (source or "COMPOSER_AUTH")) from None
        filtered = {method: {FLUX_HOST: hosts[FLUX_HOST]} for method, hosts in auth.items()
                    if isinstance(hosts, dict) and hosts.get(FLUX_HOST)}
        if filtered:
            return filtered
    return {}


def composer_error(output, auth):
    # Composer can append the install command synopsis after its exception.
    line = next((line.strip() for line in reversed(output.splitlines())
                 if line.strip() and not line.lstrip().startswith("install [")), "")
    line = re.sub(r"/download/[^/\s?#]+", "/download/[redacted]", line)
    line = re.sub(r"(https?://)[^/\s@]+@", r"\1[redacted]@", line)
    for hosts in auth.values():
        credentials = hosts[FLUX_HOST]
        for value in credentials.values() if isinstance(credentials, dict) else (credentials,):
            if isinstance(value, str) and value and any(
                    candidate in line for candidate in (value, quote(value, safe=""), quote_plus(value))):
                return "[redacted Composer error]"
    return line


def private_registry_only(manifest, downloads):
    """Whether every refused download is a ZIP, beside a private Composer repository the manifest declares."""
    repositories = manifest.get("repositories")
    if isinstance(repositories, dict):
        repositories = list(repositories.values())
    return (isinstance(repositories, list)
            and any(isinstance(item, dict) and item.get("type") == "composer" for item in repositories)
            and all(kind == "zip" and str(url).startswith("https://") for kind, url in downloads))


def composer_dependencies(main, worktree, scratch, env, run, record, relative, *, discovered=False, builds=False):
    """Install one Composer project's vendor/. Returns why it was skipped, else None.

    `builds`: a build step runs in this project, so it also needs npm and is never skipped over a private registry.
    """
    project = project_files(worktree, relative, ("composer.lock", "composer.json"))
    tools = ("composer", "php", "npm") if builds else ("composer", "php")
    missing = [tool for tool in tools if not shutil.which(tool, path=env["PATH"])]
    if missing:
        reason = "missing tools: " + ", ".join(missing)
        skip(record, "composer install", "composer", relative, reason)
        return reason
    staging = staging_directory(scratch, "composer", relative)
    for name in ("composer.json", "composer.lock"):
        shutil.copyfile(project / name, staging / name)
    manifest = staging / "composer.json"
    original = load_json(manifest, relative)
    # Omit project commands, plugins, repositories, and host path overrides.
    manifest.write_text(json.dumps({k: original[k] for k in ("name", "require", "autoload") if k in original}))
    staged_lock = staging / "composer.lock"
    data = load_json(staged_lock, relative)
    needs_flux, untrusted = False, []
    packages = data.get("packages") if isinstance(data, dict) else None
    if not isinstance(packages, list):
        raise refusal(relative, "composer.lock requires a 'packages' list")
    dev_packages = data.get("packages-dev", [])
    if not isinstance(dev_packages, list):
        raise refusal(relative, "composer.lock requires a 'packages-dev' list")
    for key in ("repositories", "mirrors", "transport-options"):
        data.pop(key, None)
    for index, package in enumerate([*packages, *dev_packages]):
        dist = package.get("dist", {})
        if "mirrors" in dist:
            raise refusal(relative, 'composer.lock package "%s" contains dist.mirrors' % package.get("name"))
        url = str(dist.get("url", ""))
        github = re.fullmatch(r"https://api\.github\.com/repos/[\w.-]+/[\w.-]+/zipball/(.+)", url)
        gitlab = re.fullmatch(r"https://gitlab\.com/api/v4/projects/(?:[\w.-]|%2[fF])+/repository/"
                              r"archive\.zip\?sha=(.+)", url)
        flux = re.fullmatch(r"https://composer\.fluxui\.dev/download/[a-f0-9-]+/flux-pro-[0-9.]+\.zip", url)
        if dist.get("type") != "zip" or not (github or gitlab or flux):
            untrusted.append((package.get("name"), dist.get("type"), url))
            continue
        # Composer omits checksums for public VCS archives. Pin those archives to a full commit.
        archive = github or gitlab
        checksum = re.fullmatch(r"[a-fA-F0-9]{40}", str(dist.get("shasum", "")))
        if (archive and not re.fullmatch(r"[a-fA-F0-9]{40}", archive[1])) or (not archive and not checksum):
            raise refusal(relative, 'composer.lock package "%s" requires a dist.shasum or an immutable '
                          "GitHub/GitLab ZIP URL with a full 40-hex commit" % package.get("name"))
        needs_flux |= bool(flux) and index < len(packages)
        # Composer can rewrite the archive URL using dist.reference.
        if archive:
            dist["reference"] = archive[1]
        package.pop("source", None)
        package.pop("notification-url", None)
        package.pop("transport-options", None)
        dist.pop("transport-options", None)
    if untrusted:
        reason = 'composer.lock package "%s" is not a trusted ZIP distribution' % untrusted[0][0]
        # Discovery alone does not stop a land over a project that needs a private registry: nothing of it is
        # fetched. Listed in land_prefetch, or a build step's project, it is refused like any other.
        if discovered and not builds and private_registry_only(original, [item[1:] for item in untrusted]):
            reason += " (private Composer repository; nothing fetched)"
            skip(record, "composer install", "composer", relative, reason)
            return reason
        raise refusal(relative, reason)
    staged_lock.write_text(json.dumps(data))
    auth = composer_auth(main, relative) if needs_flux else {}
    if needs_flux and not auth:
        places = "~/.composer/auth.json or %s" % (main / relative / "auth.json")
        raise RuntimeError("%s: no credentials for composer.fluxui.dev: put them in %s" % (relative, places))
    composer_home = staging / ".composer-home"
    composer_home.mkdir()
    composer_env = {**env, "COMPOSER_HOME": str(composer_home),
                    "COMPOSER_NO_INTERACTION": "1", "COMPOSER_AUTH": json.dumps(auth)}
    prep(run, ["composer", "install", "--prefer-dist", "--no-dev", "--no-plugins", "--no-scripts", "--no-ansi"],
         staging, composer_env, record, error_detail=lambda output: composer_error(output, auth),
         kind="composer", path=relative)
    vendor = project / "vendor"
    if vendor.exists() or vendor.is_symlink():
        raise RuntimeError("%s: vendor must come from the dependency install %s" % (relative, HOST_MODE))
    (staging / "vendor").rename(vendor)
    return None


def npm_path(node, path):
    """PATH for npm: `env node` finds the resolved node first, without passing through its shortcuts."""
    binary = Path(node["node"] or "")
    if binary.name != "node" or shutil.which("node", path=path) == str(binary):
        return path
    return os.pathsep.join((str(binary.parent), path))


def build_command(step, node, path):
    """One offline build step, in its project, using the npm and node the pre-fetch used."""
    pinned = npm_path(node, path)
    prefix = "PATH=%s " % shlex.quote(pinned) if pinned != path else ""
    return "cd -- %s && %s%s run %s --offline" % (
        shlex.quote(step["path"]), prefix, shlex.quote(node["npm"] or "npm"), shlex.quote(step["run"]))


def run_build_steps(steps, skipped, argv, node, worktree, env, run, record):
    """Run each step through the sandbox launcher `argv`, recording every one; the first failure refuses."""
    entries = [{**step, "status": "not run", "result": "not run"} for step in steps]
    record.extend(entries)
    for entry in entries:
        if entry["path"] in skipped:
            entry.update(status="skipped", result="skipped", reason=skipped[entry["path"]])
            continue
        rc, output = run([*argv, build_command(entry, node, env["PATH"])], worktree, env)
        entry.update(status=rc, result="failed" if rc else "built")
        if rc:
            raise RuntimeError("%s: offline build step npm run %s failed (%s): %s"
                               % (entry["path"], entry["run"], rc, error_tail(output)))


def fetch_order(project, build_paths):
    # A build project's npm install follows its Composer install, which decides whether its steps run.
    after_composer = project["kind"] == "npm" and project["path"] in build_paths
    return (("cargo", "uv", "npm", "composer").index(project["kind"]) + 2 * after_composer, project["path"])


def fetch_projects(projects, main, worktree, target, scratch, env, run, record, *, npm, npm_env, discovered,
                   build_paths=frozenset()):
    """Pre-fetch and record every project.

    Returns the vendor folders installed and, for each build project whose steps cannot run, why.
    """
    pending = sorted(projects, key=lambda project: fetch_order(project, build_paths))
    vendors, skipped, host_cache = [], {}, None
    for index, project in enumerate(pending):
        kind, relative = project["kind"], project["path"]
        recorded = len(record)
        try:
            if kind == "cargo":
                cargo_dependencies(worktree, target, scratch, env, run, record, relative)
            elif kind == "uv":
                host_cache = python_dependencies(worktree, scratch, env, run, record, relative) or host_cache
            elif kind == "composer":
                reason = composer_dependencies(main, worktree, scratch, env, run, record, relative,
                                               discovered=discovered, builds=relative in build_paths)
                if reason is None:
                    vendors.append(worktree / relative / "vendor")
                elif relative in build_paths:
                    skipped[relative] = reason
            elif relative in skipped:
                skip(record, "npm ci", kind, relative, "its build step is skipped")
            else:
                npm_dependencies(worktree, run, scratch, npm_env, record, relative, npm)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
            if len(record) == recorded:
                record.append({"command": kind + " pre-fetch", "status": "refused", **project,
                               "result": "refused", "reason": str(error)})
            record.extend({"command": later["kind"] + " pre-fetch", "status": "not run", **later,
                           "result": "not run"} for later in pending[index + 1:])
            raise
    if host_cache is not None:
        # uv takes cache locks even offline. Give it a private copy while the
        # shared cache remains read-only in the gate.
        copy_cache(host_cache, env["UV_CACHE_DIR"])
    return vendors, skipped


def prepare_dependencies(main, worktree, target, scratch, home, env, run, record, prefetch=None, build=None):
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_OPTIONAL_LOCKS="0")
    env["PATH"] = os.pathsep.join((*_toolchains.discover_path_dirs(land=True), env["PATH"]))
    # Listed before any install adds to the checkout.
    projects = _land_prefetch.projects(worktree, prefetch, env)
    steps = _land_prefetch.build_steps(worktree, projects, build)
    # Resolved from the final land PATH: another install may shadow the configured one.
    node = _toolchains.node_toolchain(env["PATH"])
    if node["prefixes"]:
        record.append({"command": "node toolchain", "status": 0,
                       **{key: node[key] for key in ("node", "npm", "prefixes")}})
    npm_env = {**env, "PATH": npm_path(node, env["PATH"]), "npm_config_cache": str(home / ".npm")}
    vendors, skipped = fetch_projects(projects, main, worktree, target, scratch, env, run, record,
                                      npm=node["npm"] or "npm", npm_env=npm_env, discovered=prefetch is None,
                                      build_paths={step["path"] for step in steps})
    env.update(npm_config_cache=npm_env["npm_config_cache"], npm_config_offline="true",
               COMPOSER_DISABLE_NETWORK="1")
    toolchains = tuple(dict.fromkeys((*_toolchains.discover(land=True), *node["roots"])))
    return toolchains, (steps, skipped), node, vendors


def land_scratch(state, common):
    # Different repositories can land concurrently under the same state root.
    key = hashlib.sha256(os.fsencode(common)).hexdigest()
    return (state / "land-check").resolve() / key[:16]


def tmpdir_parent():
    return "/private/tmp" if sys.platform == "darwin" else "/tmp"


def validate_land_tmpdir(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        problem = "must not be a symlink"
    elif not stat.S_ISDIR(info.st_mode):
        problem = "must be a directory"
    elif info.st_uid != os.getuid():
        problem = "must be owned by the current user"
    elif stat.S_IMODE(info.st_mode) != 0o700:
        problem = "must have mode 0700"
    elif len(os.fsencode(path)) > TMPDIR_LIMIT:
        problem = "is over %d bytes, too long for Unix socket names" % TMPDIR_LIMIT
    else:
        return
    raise RuntimeError("land-check TMPDIR %s: %s" % (problem, path))


@contextmanager
def land_tmpdir():
    """A short private TMPDIR for the sandboxed check, removed however the land ends."""
    holder = tempfile.TemporaryDirectory(prefix="csl-", dir=tmpdir_parent())
    path = Path(holder.name)
    try:
        validate_land_tmpdir(path)
        yield path
    finally:
        # The check can replace its own TMPDIR: remove a link itself, never what it names.
        if path.is_symlink():
            path.unlink()
        holder.cleanup()


def clean_stale_land(main, common, scratch, git, out):
    prune = False
    for directory in scratch.glob("land-*"):
        if directory.is_dir() and not directory.is_symlink():
            shutil.rmtree(directory)
            prune = True
    # Older releases used a shared scratch directory. Only reclaim entries
    # whose registration belongs to this repository.
    for entry in out(main, "worktree", "list", "--porcelain", "-z").split("\0"):
        if entry.startswith("worktree "):
            path = Path(entry.removeprefix("worktree "))
            if (path.name == "wt" and path.parent.parent == scratch.parent
                    and path.parent.name.startswith("land-") and not path.parent.is_symlink()):
                if path.exists():
                    out(main, "worktree", "remove", "--force", str(path))
                if path.parent.is_dir():
                    shutil.rmtree(path.parent)
                prune = True
    if prune:
        out(main, "worktree", "prune", "--expire=now")
    for receipt in common.glob("cs-land-check-*"):
        if re.fullmatch(r"cs-land-check-[0-9a-f]{32}", receipt.name):
            receipt.unlink(missing_ok=True)


@contextmanager
def detached_checkout(main, before, tree, worktree, git, out):
    detached = out(main, "commit-tree", tree, "-p", before, "-m", "Detached land check")
    out(main, "worktree", "add", "--detach", "--no-checkout", str(worktree), detached)
    try:
        out(worktree, "read-tree", "--reset", "-u", tree)
        yield worktree
    finally:
        removed = git(main, "worktree", "remove", "--force", str(worktree))
        if removed.returncode:
            raise RuntimeError("cannot remove land worktree: " + removed.stderr.strip())


@contextmanager
def sandbox_gate(main, common, before, tree, scratch_root, estate, git, out, run, record, prefetch=None, *,
                 build=None, build_record):
    binary = (estate / "current/bin/cs-sandbox").resolve(strict=True)
    darwin_temp = None
    if sys.platform == "darwin":
        darwin_temp = Path(subprocess.check_output(
            ["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip()).resolve()
    protected = (main, common, binary, *((darwin_temp.parent,) if darwin_temp else ()))
    validate_land_scratch(scratch_root, *protected)
    scratch_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="land-", dir=scratch_root) as tmp, land_tmpdir() as tmpdir:
        validate_land_scratch(tmpdir, *protected)
        root = Path(tmp)
        target = root / "target"
        target.mkdir()
        # No post-checkout hook, and no writes to the main index or working tree.
        with detached_checkout(main, before, tree, root / "wt", git, out) as worktree:
            pointer = (worktree / ".git").read_bytes()
            env = tool_environment()
            run_tmp, home, scratch = (root / name for name in ("run", "run/home", "run/scratch"))
            keep = scratch / "check-failed"
            for path in (run_tmp, home, scratch, keep):
                path.mkdir()
            env.update(HOME=str(home), TMPDIR=str(tmpdir), CARGO_TARGET_DIR=str(target), CS_SANDBOXED_LAND_CHECK="1",
                       CS_CHECK_KEEP_DIR=str(keep))
            if darwin_temp:
                for variable, name in (("DARWIN_USER_TEMP_DIR", "T"), ("DARWIN_USER_CACHE_DIR", "C"),
                                       ("XDG_CACHE_HOME", "xdg-cache")):
                    private = scratch / name
                    private.mkdir()
                    env[variable] = str(private)
            toolchains, (steps, skipped), node, vendors = prepare_dependencies(
                main, worktree, target, scratch, home, env, run, record, prefetch, build)
            request = land_check_request(
                root=estate, home=Path.home(), main_checkout=main, worktree=worktree,
                run_tmp=run_tmp, cargo_target_dir=target, tmpdir=tmpdir, scratch=scratch,
                darwin_user_temp=darwin_temp, cache_dirs=(home,), toolchain_roots=toolchains,
                ssh_auth_sock=os.environ.get("SSH_AUTH_SOCK"),
                toolchain_links=(*_toolchains.discover_sandbox_links(land=True), *node["links"]), git_dir=common,
                readonly_dirs=tuple(vendors))
            if darwin_temp:
                profile = root / "seatbelt.sb"
                profile.write_bytes(render_land_check_request(binary, request))
                argv = [SEATBELT, "-f", str(profile), "/bin/sh", "-c"]
            else:
                argv = linux_gate_command(binary, request)
            run_build_steps(steps, skipped, argv, node, worktree, env, run, build_record)
            yield (worktree, argv, env,
                   host_only_regressions(worktree), pointer)


def keep_failure_logs(keep, scratch_root, output):
    """Save a red gate output and its kept rule logs under the state logs, which outlive the land.

    Returns the durable directory and the output naming it. The candidate could write KEEP: no link is
    followed, and only regular single-link files are read, each up to its last KEPT_LOG_BYTES.
    """
    logs = scratch_root.parent.parent / "logs/land-check"
    logs.mkdir(mode=0o700, parents=True, exist_ok=True)
    durable = Path(tempfile.mkdtemp(prefix=time.strftime("%Y%m%d-%H%M%S-", time.gmtime()), dir=logs))
    (durable / "gate.log").write_text(output.replace(str(keep), str(durable)), errors="replace")
    if not keep.is_symlink() and keep.is_dir() and keep.resolve() == keep:
        for source in sorted(keep.glob("check-failed-*.log"))[:KEPT_LOG_COUNT]:
            try:
                fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:
                continue
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    handle.seek(max(0, info.st_size - KEPT_LOG_BYTES))
                    (durable / source.name).write_bytes(handle.read(KEPT_LOG_BYTES))
    return durable, output.replace(str(keep), str(durable))


def validate_land_scratch(scratch, *protected_paths):
    if scratch.is_symlink():
        raise RuntimeError("land-check repository scratch must not be a symlink")
    for path in protected_paths:
        if path.is_relative_to(scratch) or scratch.is_relative_to(path):
            raise RuntimeError("land-check writable paths overlap %s" % path)


def verify_worktree(main, worktree, tree, pointer, git, out):
    gitfile = worktree / ".git"
    if gitfile.is_symlink() or not gitfile.is_file() or gitfile.read_bytes() != pointer:
        raise RuntimeError("land check modified the worktree Git pointer")
    # The linked index is in the protected common dir. Verify tracked bytes
    # separately and avoid running Git against the just-tested checkout.
    if not tracked_matches(main, worktree, tree, git, out):
        raise RuntimeError("land check modified the tracked merge tree")


def tracked_matches(main, worktree, tree, git, out):
    """Hash tracked bytes directly, bypassing Git's stat cache and clean filters."""
    algorithm = out(main, "rev-parse", "--show-object-format")
    listing = git(main, "ls-tree", "-rz", tree)
    if listing.returncode:
        raise RuntimeError("cannot read the merge tree")
    for entry in filter(None, listing.stdout.split("\0")):
        metadata, relative = entry.split("\t", 1)
        mode, _, oid = metadata.split()
        path = worktree / relative
        try:
            if path.parent.resolve() != path.parent:
                return False
            info = path.lstat()
            if mode == "160000" and stat.S_ISDIR(info.st_mode):
                if any(path.iterdir()):
                    return False
                continue
            digest = hashlib.new(algorithm)
            if mode == "120000" and stat.S_ISLNK(info.st_mode):
                data = os.fsencode(os.readlink(path))
                digest.update(b"blob %d\0" % len(data) + data)
            elif stat.S_ISREG(info.st_mode) and mode == ("100755" if info.st_mode & stat.S_IXUSR else "100644"):
                digest.update(b"blob %d\0" % info.st_size)
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as source:
                    if os.fstat(source.fileno()) != info:
                        return False
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        digest.update(chunk)
            else:
                return False
            if digest.hexdigest() != oid:
                return False
        except OSError:
            return False
    return True
