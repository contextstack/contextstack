"""Repo lanes: a coding-agent job's git worktree beside a repo's main checkout, and landing it on main.
Not an op; stdlib only. Plan.RealWork.Install 2026-11-11, decisions 4 and 5.

A job's spec names `repo:` and `lane:` (both or neither). The repo name resolves through the node's repos file,
`~/.contextstack/config/repos.json` by default (CS_CONFIG_ROOT sets its directory,
and CS_REPOS_FILE overrides the full path):

  {"contextstack": {"path": "/Users/me/src/contextstack/main",   the main checkout (required)
                    "branch": "main",                             the branch lanes start from and land on
                    "hooks_path": "scripts/git-hooks",            core.hooksPath for the landing commit
                                                                  (relative to the checkout; absent: the repo's own)
                    "gate": "cs/scripts/check",              run in the checkout before the landing commit
                    "gate_steps": [{"name": "...", "command": ["..."], "host_only": false}],
                    "hook_gated": ["cs/"],                   paths whose change makes the hooks run the gate
                                                                  themselves: then the explicit gate is skipped
                    "gate_timeout_s": 3600,
                    "lane_setup": [["command", "arg"]],           runs on the host in each new lane worktree
                    "land_check": "sandbox",                      opts a repo into the sandboxed land check
                    "land_prefetch": [{"kind": "npm", "path": "web"}],
                                                                  the dependency projects it pre-fetches (npm,
                                                                  composer, uv, cargo); absent: discovered in
                                                                  the checkout; []: none
                    "land_build": [{"path": "web", "run": "build"}],
                                                                  npm scripts the sandboxed land check then runs
                                                                  offline, in order, before the gate; each path an
                                                                  npm project it pre-fetches; absent or []: none
                    "land": "squash"},                            squash (one commit) or merge (--no-ff)
   "ai-usage-ledger": "/Users/me/sites/ai-usage-ledger"}          short form: the path, every default

Tracked secret names anywhere reachable (every ref, including stash and notes) refuse lane setup
before a worktree is created. The scan runs on the host, names only, and is cached for the repo's
current ref tips. The owner may allowlist known decoy fixtures by exact path, for example:
  "tracked_secret_allowlist": ["cs/tasks/find-password/setup/secrets.env"]
No fixture is exempt by default; purge real secrets from history instead of allowlisting them.

The lane is the worktree `<parent of path>/<lane>` on branch `lane/<lane>`, made from the branch's head (or reused).
The agent can write working files. The entire Git common directory is read-only in the sandbox.
After a passing check the host commits changes on the lane branch without hooks
(commit_lane): the repo's gate is enforced once, when the lane lands on main, which is also where contextstack's
hook accepts rules-tier commits. land() merges the lane into main, runs the gate, and commits only on green; on red
or a conflict main is reset to where it was. It never pushes.
"""
import fcntl
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
import fnmatch
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _lane_policy import lane_changed_names, refuse_agent_configs
from _harvest_git import environment as git_environment, host_git
from _land_prefetch import check_build, projects, validate_build, validate_override
from _job_reason import diagnostic_tail
from _estate_io import write_atomic

LANE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
DEFAULTS = {"branch": "main", "hooks_path": None, "gate": None, "gate_steps": None, "hook_gated": [],
            "gate_timeout_s": 3600, "land": "squash", "land_check": "host", "land_prefetch": None,
            "land_build": None, "tracked_secret_allowlist": [], "lane_setup": []}
TAIL = 4000
LANE_UNAVAILABLE_MAX_AGE_S = 24 * 60 * 60


class LaneError(ValueError):
    """A lane request refused before anything changed; the message says why."""


class LaneBusy(LaneError):
    """A lock another process holds: says nothing about the lane's content (never a Director land record)."""


class LaneUnavailable(LaneError):
    """The main checkout is inaccessible, so lane loss cannot be established."""

    def record_once(self, run_dir):
        try:
            with (run_dir / "lane-unavailable.log").open("x", encoding="utf-8") as log:
                log.write(str(self) + "\n")
        except OSError:
            pass  # Already recorded, or the run directory cannot accept the log.


def repos_file():
    override = os.environ.get("CS_REPOS_FILE")
    if override:
        return Path(override)
    config_root = os.environ.get("CS_CONFIG_ROOT")
    if not config_root:
        return Path.home() / ".contextstack/config/repos.json"
    config = Path(os.path.normpath(config_root))
    if not config.is_absolute() or not config.is_dir():
        raise ValueError('CS_CONFIG_ROOT="%s": want an absolute existing directory' % config)
    return config.resolve() / "repos.json"


def clean_env(extra=None):
    """The caller's environment without GIT_* (a hook's GIT_DIR must not redirect these commands)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.update(extra or {})
    return env


def git_common_dir(main):
    """The repo's shared git directory (main checkout); never read from a lane worktree's .git file."""
    return Path(out(main, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


def expected_lane_gitdir(main, lane):
    """Administrative git dir for the lane worktree beside main (basename of the worktree path)."""
    return git_common_dir(main) / "worktrees" / lane


def expected_lane_gitfile(gitdir):
    return "gitdir: %s\n" % Path(gitdir).resolve()


def assert_lane_git_pointer(lane_path, main, lane):
    """Refuse when the lane's .git file does not point at the worktree git dir derived from main."""
    work_tree = Path(lane_path).resolve()
    expected_gitdir = expected_lane_gitdir(main, lane)
    gitfile = work_tree / ".git"
    if gitfile.is_symlink() or not gitfile.is_file() or expected_gitdir.resolve() != expected_gitdir:
        raise LaneError("%s: expected a regular pointer and direct admin directory" % gitfile)
    for name in ("commondir", "gitdir", "index", "config", "config.worktree"):
        if (expected_gitdir / name).is_symlink():
            raise LaneError("%s: symbolic admin file refused" % (expected_gitdir / name))
    try:
        got = gitfile.read_text(encoding="utf-8")
    except OSError as error:
        raise LaneError("%s: %s" % (gitfile, error))
    want = expected_lane_gitfile(expected_gitdir)
    if got != want:
        raise LaneError("%s: expected %r, got %r" % (gitfile, want.rstrip("\n"), got.rstrip("\n")))
    return expected_gitdir


def _admin_pointer_path(admin, name):
    """Resolve commondir or gitdir under a worktree admin dir (relative paths are from admin)."""
    path = Path(admin) / name
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise LaneError("%s: %s" % (path, error))
    if not raw:
        raise LaneError("%s: empty" % path)
    target = Path(raw)
    if not target.is_absolute():
        target = (path.parent / target).resolve()
    else:
        target = target.resolve()
    return path, target


def assert_lane_git_admin(git_dir, main, lane, lane_path):
    """Refuse when commondir or gitdir in the lane admin dir were rewired away from this repo."""
    admin = Path(git_dir).resolve()
    common = git_common_dir(main)
    _, got_common = _admin_pointer_path(admin, "commondir")
    if got_common != common:
        raise LaneError("%s/commondir: expected %s, got %s" % (admin, common, got_common))
    want_gitdir = Path(lane_path).resolve() / ".git"
    gitdir_path, got_gitdir = _admin_pointer_path(admin, "gitdir")
    if got_gitdir != want_gitdir.resolve():
        raise LaneError("%s: expected %r, got %r" % (gitdir_path, str(want_gitdir), str(got_gitdir)))


def assert_lane_refs(main, lane, git_dir):
    """Read untrusted refs without Git: neither HEAD nor the branch may redirect Git."""
    ref = "refs/heads/lane/" + lane
    head = Path(git_dir) / "HEAD"
    try:
        if head.is_symlink() or head.read_bytes() != ("ref: " + ref + "\n").encode():
            raise LaneError("%s: expected ref: %s" % (head, ref))
        branch = git_common_dir(main) / ref
        # A missing loose ref is normal when refs are packed. A loose ref must be an OID.
        if branch.is_symlink():
            raise LaneError("%s: symbolic branch ref refused" % branch)
        if branch.exists() and not re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?\n", branch.read_bytes()):
            raise LaneError("%s: expected a direct object ID" % branch)
    except OSError as error:
        raise LaneError("lane refs: %s" % error)
    return ref


def prepare_lane_refs(main, lane, git_dir):
    """Host preparation: packed refs may have lost their loose parent directories."""
    ref = assert_lane_refs(main, lane, git_dir)
    if any(component in ("", ".", "..") for component in ref.split("/")):
        raise LaneError("invalid lane ref")
    common = git_common_dir(main)
    try:
        for relative in (ref, "logs/" + ref):
            parent = common
            for component in Path(relative).parts[:-1]:
                parent = parent / component
                if parent.is_symlink():
                    raise LaneError("%s: symbolic ref directory refused" % parent)
                parent.mkdir(exist_ok=True)
    except OSError as error:
        raise LaneError("lane refs: %s" % error)
    # Git reads the packed OID and writes a loose ref under these parents. No
    # host-side ref update (or packed-refs write grant) is needed.
    return ref


def lane_git(main, lane, lane_path, *args, ident=None, env=None, index=None):
    """Host git against a lane worktree with pinned admin metadata."""
    work_tree = Path(lane_path).resolve()
    git_dir = assert_lane_git_pointer(work_tree, main, lane)
    assert_lane_git_admin(git_dir, main, lane, work_tree)
    prepare_lane_refs(main, lane, git_dir)
    landing = _LAND_GIT.get()
    return host_git(work_tree, *args, git_dir=git_dir, env=env, ident=ident or (),
                    index=index, attributes=landing.attributes if landing else None)


def lane_out(main, lane, lane_path, *args, ident=None, env=None):
    done = lane_git(main, lane, lane_path, *args, ident=ident, env=env)
    if done.returncode != 0:
        raise LaneError("git %s: %s" % (" ".join(args), (done.stderr or done.stdout).strip()))
    return done.stdout.strip()


def workspace_git(ws, *args, lane_ctx=None, env=None, index=None):
    """Use pinned Git metadata for lanes."""
    if lane_ctx:
        return lane_git(lane_ctx["main"], lane_ctx["lane"], ws, *args, env=env, index=index)
    return host_git(ws, *args, env=env, index=index)


def workspace_out(ws, *args, lane_ctx=None, env=None):
    done = workspace_git(ws, *args, lane_ctx=lane_ctx, env=env)
    if done.returncode != 0:
        raise LaneError("git %s: %s" % (" ".join(args), (done.stderr or done.stdout).strip()))
    return done.stdout.strip()


def workspace_changed_paths(ws, base, lane_ctx=None, env=None):
    """Paths touched since base through HEAD, index, and untracked (grant enforcement)."""
    names = {}
    for spec in (
        ("diff", "--name-only", "-z", "%s..HEAD" % base),
        ("diff", "--cached", "--name-only", "-z"),
        ("diff", "--name-only", "-z"),
        # No exclude sources: an in-workspace ignore rule cannot narrow a grant.
        ("ls-files", "--others", "-z"),
    ):
        done = workspace_git(ws, *spec, lane_ctx=lane_ctx, env=env)
        if done.returncode != 0:
            raise LaneError("git %s: %s" % (" ".join(spec), (done.stderr or done.stdout).strip()))
        names.update(dict.fromkeys(filter(None, done.stdout.split("\0"))))
    return list(names)


# Shared validation helpers use git()/out() too. Scope the landing policy to this
# invocation so they cannot accidentally fall back to ordinary host git.
_LAND_GIT = ContextVar("land_git", default=None)


class LandGit:
    """All main/common-dir git during land, with owner hooks and inert attributes."""

    def __init__(self, cfg):
        main = cfg["path"]
        # The sole normal-config read: retain today's owner identity, default hooks and
        # ignore file (patterns only; nothing executes) before removing global/system
        # config from every subsequent call. Without the owner's excludes file, files it
        # hides look untracked and land refuses main as dirty (2026-11-12).
        saved = subprocess.run(
            ["git", "-C", str(main), "config", "--null", "--get-regexp",
             r"^(user\.(name|email)|author\.(name|email)|committer\.(name|email)|core\.hookspath|core\.excludesfile)$"],
            capture_output=True, text=True, env=clean_env(), stdin=subprocess.DEVNULL,
        )
        if saved.returncode not in (0, 1):
            raise LaneError("cannot read landing identity: " + saved.stderr.strip())
        values = dict(record.split("\n", 1) for record in saved.stdout.split("\0") if record)
        self.options = []
        for key, value in values.items():
            if key != "core.hookspath":
                self.options += ["-c", key + "=" + value]
        self.original_hooks = values.get("core.hookspath")
        hooks = cfg["hooks_path"] or self.original_hooks
        self.hooks = "/dev/null"
        if hooks is not None:
            self.hooks = str(main / Path(hooks).expanduser()) if hooks else ""
        self.attributes = None
        # hash-object and rev-parse do not consult attributes or execute hooks.
        self.attributes = self.output(main, "hash-object", "-w", "-t", "tree", "--stdin", input="")
        if hooks is None:
            common = self.output(main, "rev-parse", "--path-format=absolute", "--git-common-dir")
            self.hooks = str(Path(common) / "hooks")

    def environment(self, extra=None, *, sandbox_commit=False):
        if sandbox_commit:
            names = ("LANG", "LC_ALL", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE",
                     "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE")
            host_env = {name: os.environ[name] for name in names if name in os.environ}
            host_env.update(PATH="/usr/bin:/bin", **(extra or {}))
        else:
            host_env = clean_env(extra)
        host_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_ATTR_NOSYSTEM="1")
        if self.attributes:
            host_env["GIT_ATTR_SOURCE"] = self.attributes
        # Gates and hooks may themselves invoke git. Inherit the same overrides.
        hooks = "/dev/null" if sandbox_commit else self.hooks
        config = ["core.hooksPath=" + hooks, "core.attributesFile=/dev/null", *self.options[1::2]]
        host_env["GIT_CONFIG_COUNT"] = str(len(config))
        for n, entry in enumerate(config):
            key, value = entry.split("=", 1)
            host_env["GIT_CONFIG_KEY_%d" % n] = key
            host_env["GIT_CONFIG_VALUE_%d" % n] = value
        return host_env

    def run(self, cwd, *args, env=None, input=None, sandbox_commit=False):
        host_env = self.environment(env, sandbox_commit=sandbox_commit)
        hooks = "/dev/null" if sandbox_commit else self.hooks
        command = ["git", "-C", str(cwd), "-c", "core.hooksPath=" + hooks,
                   "-c", "core.attributesFile=/dev/null", *self.options, *args]
        if sandbox_commit:
            command[3:3] = ["-c", "commit.gpgSign=false", "-c", "core.fsmonitor=false"]
        return subprocess.run(command, capture_output=True, text=True, env=host_env,
                              **({"input": input} if input is not None else {"stdin": subprocess.DEVNULL}))

    def output(self, cwd, *args, **kwargs):
        done = self.run(cwd, *args, **kwargs)
        if done.returncode:
            raise LaneError("git %s: %s" % (" ".join(args), (done.stderr or done.stdout).strip()))
        return done.stdout.strip()


def git(cwd, *args, env=None):
    if landing := _LAND_GIT.get():
        return landing.run(cwd, *args, env=env)
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          env=env or clean_env(), stdin=subprocess.DEVNULL)


def out(cwd, *args):
    done = git(cwd, *args)
    if done.returncode != 0:
        raise LaneError("git %s: %s" % (" ".join(args), (done.stderr or done.stdout).strip()))
    return done.stdout.strip()


def read_repos():
    path = repos_file()
    try:
        repos = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise LaneError("no repos file at %s (it maps repo names to main checkouts)" % path)
    except (OSError, ValueError) as error:
        raise LaneError("repos file %s: %s" % (path, error))
    if not isinstance(repos, dict):
        raise LaneError("repos file %s must contain an object" % path)
    return repos


def validate_lane_setup(name, entry):
    commands = entry.get("lane_setup", []) if isinstance(entry, dict) else []
    if not isinstance(commands, list) or any(
        not isinstance(argv, list) or not argv
        or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
        or not argv[0]
        for argv in commands
    ):
        raise LaneError(f"repo {name!r}: lane_setup must be a list of non-empty argv arrays of strings")


def repo_config(name, *, repos=None):
    """The repos file's entry for `name`, with defaults filled and `path` a resolved Path."""
    path = repos_file()
    repos = read_repos() if repos is None else repos
    if name not in repos:
        raise LaneError("repo %r is not in %s" % (name, path))
    entry = repos[name]
    entry = {"path": entry} if isinstance(entry, str) else entry
    if not isinstance(entry, dict) or not str(entry.get("path") or "").strip():
        raise LaneError("repo %r in %s has no path" % (name, path))
    unknown = set(entry) - set(DEFAULTS) - {"path"}
    if unknown:
        raise LaneError("repo %r in %s: unknown keys %s" % (name, path, ", ".join(sorted(unknown))))
    validate_lane_setup(name, entry)
    cfg = {**DEFAULTS, **entry, "name": name}
    cfg["path"] = Path(os.path.expanduser(str(entry["path"]))).resolve()
    if cfg["land"] not in ("squash", "merge"):
        raise LaneError("repo %r: land must be squash or merge" % name)
    if cfg["land_check"] not in ("host", "sandbox"):
        raise LaneError("repo %r: land_check must be host or sandbox" % name)
    if cfg["land_prefetch"] is not None:
        try:
            cfg["land_prefetch"] = validate_override(cfg["land_prefetch"])
        except ValueError as error:
            raise LaneError("repo %r: %s" % (name, error)) from None
    if cfg["land_build"] is not None:
        try:
            cfg["land_build"] = validate_build(cfg["land_build"])
        except ValueError as error:
            raise LaneError("repo %r: %s" % (name, error)) from None
    if not isinstance(cfg["hook_gated"], list):
        raise LaneError("repo %r: hook_gated must be a list of path prefixes" % name)
    validate_secret_allowlist(cfg)
    if not (cfg["path"] / ".git").exists():
        raise LaneError("repo %r: %s is not a git checkout" % (name, cfg["path"]))
    if cfg["land_build"]:
        try:
            check_build(cfg["path"], cfg["land_build"], projects(cfg["path"], cfg["land_prefetch"]))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            raise LaneError("repo %r: %s" % (name, error)) from None
    return cfg


def check_lane(cfg, lane):
    if not isinstance(lane, str) or not LANE.match(lane) or ".." in lane:
        raise LaneError("lane %r: want lowercase letters, digits, '.', '_' or '-' (at most 63)" % (lane,))
    if cfg["path"].parent / lane == cfg["path"] or lane == cfg["branch"]:
        raise LaneError("lane %r is the main checkout" % lane)


def worktrees(main):
    """{resolved path: branch ref or ''} for every registered worktree of the repo."""
    found, current = {}, None
    for line in out(main, "worktree", "list", "--porcelain", "-z").split("\0"):
        if line.startswith("worktree "):
            current = str(Path(line[9:]).resolve())
            found[current] = ""
        elif line.startswith("branch ") and current:
            found[current] = line[7:]
    return found


def lane_path(cfg, lane):
    return cfg["path"].parent / lane


def _remove_landed_worktree(cfg, lane, path, identity):
    main = cfg["path"]
    if path != lane_path(cfg, lane) or path.parent != main.parent or path.resolve() != path:
        raise LaneError("path no longer matches the configured lane")
    if path.exists() and worktree_identity(path) != identity:
        raise LaneError("lane directory was replaced during landing")
    if worktrees(main).get(str(path)) != "refs/heads/lane/" + lane:
        raise LaneError("worktree registration no longer matches the lane branch")
    removal = git(main, "worktree", "remove", str(path))
    if str(path) in worktrees(main):
        raise LaneError((removal.stderr or removal.stdout).strip() or "worktree is still registered")
    (lane_admin(main, lane) / "setup-skipped").unlink(missing_ok=True)
    # Git's registration can be gone while the original working directory remains.
    if not path.exists() and not path.is_symlink():
        return
    if path.resolve() != path or worktree_identity(path) != identity:
        raise LaneError("lane directory was replaced during worktree removal")
    if not shutil.rmtree.avoids_symlink_attacks:
        raise LaneError("symlink-safe directory removal is unavailable")
    shutil.rmtree(path)


SECRET_NAMES = (".env", ".env.*", ".env_*", ".env-*", ".envrc*", "*.env", "*.env.*")
_OID = re.compile(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_SECRET_SCAN_CACHE = {}  # resolved repo -> (ref tips, {path: [commit, ...]})
_SECRET_CACHE_NAME = "cs-tracked-secret-scan.json"


def validate_secret_allowlist(cfg):
    allowed = cfg.get("tracked_secret_allowlist", [])
    if not isinstance(allowed, list) or any(
        not isinstance(p, str) or not p or p.startswith("/") or
        any(part in ("", ".", "..") for part in p.split("/")) or
        any(c in p for c in "*?[") for p in allowed
    ):
        raise LaneError("tracked_secret_allowlist must be a list of exact repo-relative paths")
    return allowed


def _git_bytes(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], env=clean_env(),
                          capture_output=True, stdin=subprocess.DEVNULL)


def _secret_path(path):
    """Case-insensitive basename match. `.example` and `.sample` suffixes stay exempt."""
    name = path.rsplit("/", 1)[-1]
    folded = name.casefold()
    if folded.endswith(".example") or folded.endswith(".sample"):
        return False
    return any(fnmatch.fnmatchcase(folded, pattern) for pattern in SECRET_NAMES)


def _paths_for(meta, paths):
    """Added path, or the destination of a rename/copy. Names only; the raw line has no contents."""
    if not meta or not paths:
        return []
    kind = meta.rsplit(b" ", 1)[-1][:1]
    if kind in (b"R", b"C"):
        return paths[-1:]
    if kind == b"A":
        return list(paths)
    return []


def _parse_secret_log(raw):
    """`git log --raw -z` records -> {path: sorted commits} for secret-named paths."""
    found, parts, i = {}, raw.split(b"\0"), 0
    while i < len(parts):
        if parts[i] != b"COMMIT":
            i += 1
            continue
        i += 1
        if i >= len(parts) or b"\n" not in parts[i]:
            continue
        commit_b, meta = parts[i].split(b"\n", 1)
        i += 1
        if not _OID.fullmatch(commit_b):
            continue
        current, chosen = [], []
        while i < len(parts) and parts[i] not in (b"", b"COMMIT"):
            item = parts[i]
            i += 1
            if item.startswith(b":"):
                chosen.extend(_paths_for(meta, current))
                meta, current = item, []
            else:
                current.append(item)
        chosen.extend(_paths_for(meta, current))
        if i < len(parts) and parts[i] == b"":
            i += 1
        commit = commit_b.decode("ascii")
        for raw_path in chosen:
            path = os.fsdecode(raw_path)
            if path and _secret_path(path):
                found.setdefault(path, set()).add(commit)
    return {path: sorted(commits) for path, commits in found.items()}


def _ref_tips(repo):
    """Every ref tip, plus HEAD, so a moved branch, stash, or notes ref misses the cache."""
    listed = _git_bytes(repo, "for-each-ref", "--format=%(refname) %(objectname)")
    if listed.returncode:
        raise LaneError("cannot list refs: " + os.fsdecode(listed.stderr).strip())
    tips = []
    for line in os.fsdecode(listed.stdout).splitlines():
        name, _, oid = line.partition(" ")
        if name and _OID.fullmatch(oid.encode("ascii")):
            tips.append((name, oid))
    head = _git_bytes(repo, "rev-parse", "-q", "--verify", "HEAD^{commit}")
    if head.returncode == 0:
        oid = os.fsdecode(head.stdout).strip()
        if _OID.fullmatch(oid.encode("ascii")):
            tips.append(("HEAD", oid))
    return tuple(sorted(tips))


def _secret_cache_file(repo):
    return git_common_dir(repo) / _SECRET_CACHE_NAME


def _read_secret_cache(repo, tips):
    try:
        data = json.loads(_secret_cache_file(repo).read_text(encoding="utf-8"))
    except (OSError, ValueError, LaneError):
        return None
    if not isinstance(data, dict) or data.get("v") != 1 or data.get("tips") != [list(tip) for tip in tips]:
        return None
    paths = data.get("paths")
    if not isinstance(paths, dict):
        return None
    found = {}
    for path, commits in paths.items():
        if not isinstance(path, str) or not isinstance(commits, list) or any(not isinstance(c, str) for c in commits):
            return None
        found[path] = list(commits)
    return found


def _write_secret_cache(repo, tips, found):
    try:
        path = _secret_cache_file(repo)
        body = json.dumps({"v": 1, "tips": [list(tip) for tip in tips], "paths": found}, sort_keys=True) + "\n"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, LaneError):
        return


def scan_reachable_secrets(repo):
    """Names of secret files introduced anywhere `git log --all` can reach, with the introducing commits.

    `--all` walks every ref under refs/ (branches, tags, stash, notes) and HEAD. `-m` includes files that
    exist only in a merge such as a stash commit; `-M` keeps a rename onto a secret name. Raw names only.
    """
    done = _git_bytes(repo, "log", "--all", "-m", "-M", "--diff-filter=AR", "--raw", "-z",
                      "--pretty=format:COMMIT%x00%H")
    if done.returncode:
        err = os.fsdecode(done.stderr)
        if "does not have any commits" in err:
            return {}
        raise LaneError("cannot scan tracked secret paths: " + err.strip())
    return _parse_secret_log(done.stdout)


def tracked_secret_index(repo):
    """Cached scan for this repo's current ref tips. The allowlist is applied by the caller, not stored."""
    repo = Path(repo).resolve()
    tips = _ref_tips(repo)
    key = str(repo)
    hit = _SECRET_SCAN_CACHE.get(key)
    if hit is not None and hit[0] == tips:
        return hit[1]
    found = _read_secret_cache(repo, tips)
    if found is None:
        found = scan_reachable_secrets(repo)
        _write_secret_cache(repo, tips, found)
    _SECRET_SCAN_CACHE[key] = (tips, found)
    return found


def refuse_tracked_secrets(cfg, _ref="HEAD"):
    """Refuse when any reachable commit names a secret file. Names only, never file contents.

    `_ref` is accepted so older callers keep working; one tip is not enough, so the scan is the whole history.
    """
    del _ref
    allowed = set(validate_secret_allowlist(cfg))
    denied = [(path, commits) for path, commits in sorted(tracked_secret_index(cfg["path"]).items())
              if path not in allowed]
    if not denied:
        return
    bits = []
    for path, commits in denied:
        shown = ", ".join(commits[:12])
        if len(commits) > 12:
            shown += " +%d more" % (len(commits) - 12)
        bits.append("%s (commits %s)" % (repr(path), shown))
    raise LaneError("lane refused: tracked secret files: %s; purge them from history with git filter-repo or BFG. "
                    "For known decoy fixtures only, the owner can set tracked_secret_allowlist "
                    "in config/repos.json for this repo." % "; ".join(bits))


def archive_main(cfg, destination, lane=None):
    """Export the lane tip, or its configured base if the lane does not exist."""
    main = cfg["path"]
    ref = "refs/heads/" + cfg["branch"]
    if lane is not None:
        if not isinstance(lane, str) or not LANE.fullmatch(lane) or ".." in lane:
            raise LaneError("invalid planning lane")
        lane_ref = "refs/heads/lane/" + lane
        if lane_ref in out(main, "for-each-ref", "--format=%(refname)", lane_ref).splitlines():
            ref = lane_ref
    commit = out(main, "rev-parse", "--verify", ref + "^{commit}")
    refuse_tracked_secrets(cfg)
    # Give archive its own attributes and object access. Export settings in the
    # source tree must not omit files or substitute their committed contents.
    staging = destination.parent
    bare = staging / "archive.git"
    object_format = out(main, "rev-parse", "--show-object-format")
    env = git_environment()
    subprocess.run(["git", "init", "-q", "--bare", "--template=", "--object-format=" + object_format, str(bare)],
                   env=env, check=True, stdin=subprocess.DEVNULL)
    (bare / "info").mkdir(exist_ok=True)
    (bare / "info/attributes").write_text("* -export-ignore -export-subst\n")
    objects = out(main, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    (bare / "objects/info/alternates").write_text(objects + "\n")
    archive = staging / "repo.tar"
    subprocess.run(["git", "-C", str(bare), "archive", "--format=tar", "--output=" + str(archive), commit],
                   env=env, check=True, stdin=subprocess.DEVNULL)
    shutil.rmtree(bare)
    destination.mkdir()
    subprocess.run(["tar", "-xf", str(archive), "-C", str(destination)], check=True)
    archive.unlink()



def prepare_repo_view(cfg, destination, lane=None):
    archive_main(cfg, destination, lane)
    main = cfg["path"]
    return [str(path) for path in (destination.resolve(), Path(main).resolve(), git_common_dir(main))]


def clone_lane_dependencies(main, lane):
    """Seed ignored dependencies as independent files, never links back into main."""
    for name in ("vendor", "node_modules", "public/build"):
        source = Path(main) / "clients/web" / name
        target = Path(lane) / "clients/web" / name
        if not source.is_dir() or target.exists() or target.is_symlink():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform == "darwin":
            copied = subprocess.run(["/bin/cp", "-c", "-R", "-L", str(source), str(target)],
                                    env=clean_env(), capture_output=True)
            if copied.returncode == 0:
                continue
            # Filesystems without clone support still get an independent copy.
            if target.exists():
                shutil.rmtree(target)
        shutil.copytree(source, target)


def lane_admin(main, lane):
    # Git removes its worktree metadata when a lane lands. Keep leases in
    # stable host-owned metadata, outside the sandbox's lane write grants.
    if not isinstance(lane, str) or not LANE.fullmatch(lane) or ".." in lane:
        raise LaneError("invalid lane %r" % lane)
    return git_common_dir(main) / "cs-lanes" / lane


def require_lane_repo(lane):
    # Lanes are siblings of the main checkout. If main is inaccessible too,
    # a missing lane may be on a temporarily unavailable filesystem.
    main = Path(lane["main"])
    try:
        if main.is_dir():
            return
    except OSError:
        pass
    raise LaneUnavailable("lane repository unavailable: %s" % main)


def lane_finish_exit(run_dir, lane, job_id=None):
    """Return a terminal (stop, reason) when an unavailable lane should stop waiting."""
    from _node_spool import cancelled

    log = run_dir / "lane-unavailable.log"
    if not job_id:
        try:
            job_id = (run_dir / ".dispatch-job").read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            pass
    if log.is_file() and cancelled(run_dir.parent.parent, job_id):
        return "cancelled", "director_cancel"
    try:
        require_lane_repo(lane)
    except LaneUnavailable as error:
        if cancelled(run_dir.parent.parent, job_id):
            return "cancelled", "director_cancel"
        if lane_repo_reconfigured(lane):
            return "workspace", "workspace_missing"
        error.record_once(run_dir)
        try:
            # The log is created exclusively and never rewritten by retries.
            first_unavailable = log.stat().st_mtime
        except OSError:
            pass
        else:
            if time.time() - first_unavailable >= LANE_UNAVAILABLE_MAX_AGE_S:
                return "workspace", "workspace_missing"
        raise
    log.unlink(missing_ok=True)
    return None


def lane_repo_reconfigured(lane):
    name = lane.get("repo")
    if not name:
        return False
    try:
        repos = read_repos()
        if name not in repos:
            return True
        entry = repos[name]
        if isinstance(entry, str):
            entry = {"path": entry}
        if not isinstance(entry, dict):
            return False
        configured = str(entry.get("path") or "")
        return bool(configured.strip() and Path(os.path.expanduser(configured)).resolve() != Path(lane["main"]))
    except (ValueError, OSError, RuntimeError):
        return False


def lane_loss(lane):
    """Identify a lost workspace before grading, publishing, or committing it."""
    path = Path(lane["path"])
    workspace_present = path.is_dir()
    require_lane_repo(lane)
    if not workspace_present and not path.is_dir():
        return "workspace_missing"
    try:
        gitdir = assert_lane_git_pointer(path, lane["main"], lane["lane"])
        assert_lane_git_admin(gitdir, lane["main"], lane["lane"], path)
    except LaneError:
        require_lane_repo(lane)
        return "lane_superseded"
    except FileNotFoundError:
        return "workspace_missing"
    if path.resolve() != path:
        return "lane_superseded"
    if not {"reservation", "worktree_identity"} <= lane.keys():
        return None
    try:
        if worktree_identity(path) != lane["worktree_identity"]:
            return "lane_superseded"
    except FileNotFoundError:
        return "workspace_missing"
    reservation = lane_admin(lane["main"], lane["lane"]) / "reservation"
    try:
        if reservation.read_text() != lane["reservation"]:
            return "lane_superseded"
    except FileNotFoundError:
        return "lane_superseded"
    return None


def worktree_identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino]


@contextmanager
def _lane_flock(path, lane):
    with path.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise LaneBusy("lane %s is busy" % lane) from error
        yield lock


@contextmanager
def lane_lock(cfg, lane):
    check_lane(cfg, lane)
    with lane_owner(cfg["path"], lane) as binding:
        yield binding


@contextmanager
def lane_owner(main, lane):
    admin = lane_admin(main, lane)
    admin.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _lane_flock(admin / "owner.lock", lane) as owner:
        binding = secrets.token_hex(32)
        # A gateway executor can outlive its launcher briefly. Keep its
        # separate lock authoritative until it exits.
        with _lane_flock(admin / "execution.lock", lane):
            owner.seek(0)
            owner.truncate()
            owner.write(binding)
            owner.flush()
        try:
            yield binding
        finally:
            owner.truncate(0)
            owner.flush()


@contextmanager
def lane_execution(main, lane, binding):
    admin = lane_admin(main, lane)
    with _lane_flock(admin / "execution.lock", lane):
        # A valid binding is written by the machine launcher, never by the
        # gateway caller. Check under the execution lock against owner turnover.
        with (admin / "owner.lock").open() as owner:
            if binding and owner.read() == binding:
                try:
                    fcntl.flock(owner, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    yield
                    return
        raise LaneError("lane %s has no matching machine reservation" % lane)


def add_setup_note(row, lane):
    if lane and lane.get("setup_skipped"):
        warning = ("Skipped lane_setup because the lane and base branches pointed to different commits"
                   " when the worktree was recreated — review the code and run lane_setup manually in the lane.")
        note = row.get("note") or ""
        if warning not in note:
            row["note"] = (note + " " + warning).strip()


def run_lane_setup(commands, path, log_path):
    from _job_reason import redact

    env = git_environment()
    with log_path.open("w", encoding="utf-8") as log:
        for argv in commands:
            command = redact(json.dumps(argv))
            log.write(f"lane_setup {command}\n")
            log.flush()
            try:
                with subprocess.Popen(argv, cwd=path, env=env, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      text=True, errors="replace", start_new_session=True) as process:
                    try:
                        stdout, _ = process.communicate(timeout=300)
                    except BaseException:
                        # Stop setup and its child processes before removing the worktree.
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        process.wait()
                        raise
            except subprocess.TimeoutExpired as error:
                log.write(redact((error.output or b"").decode("utf-8", errors="replace")))
                raise LaneError(f"lane_setup {command} timed out after 300 seconds (log: {log_path})") from None
            except OSError as error:
                reason = redact(str(error))
                log.write(reason + "\n")
                raise LaneError(f"lane_setup {command} could not start: {reason} (log: {log_path})") from None
            log.write(redact(stdout) + f"\nexit={process.returncode}\n")
            if process.returncode:
                raise LaneError(f"lane_setup {command} failed with exit code {process.returncode} (log: {log_path})")


def _clear_legacy_index_flags(main, lane, path):
    """Expose pre-upgrade edits without materializing sparse checkout exclusions."""
    entries = lane_out(main, lane, path, "ls-files", "-v", "-z").split("\0")[:-1]
    # Lowercase tags mean assume-unchanged, including 's' when both bits are set.
    assumed = [entry[2:] for entry in entries if entry[0].islower()]
    skipped = [entry[2:] for entry in entries if entry[0] in "Ss"]
    if skipped and lane_out(main, lane, path, "config", "--bool", "--default=false", "core.sparseCheckout") == "true":
        skipped = []
    for flag, names in (("--no-assume-unchanged", assumed), ("--no-skip-worktree", skipped)):
        for start in range(0, len(names), 128):
            lane_out(main, lane, path, "update-index", flag, "--", *names[start:start + 128])


def ensure_lane(cfg, lane, *, setup_log=None):
    """Create (or reuse) the lane's worktree; returns {repo, lane, path, branch, base, created, dirty_at_start}."""
    check_lane(cfg, lane)
    main, path, branch = cfg["path"], lane_path(cfg, lane), "lane/" + lane
    if path.resolve().is_relative_to(git_common_dir(main)):
        raise LaneError("lane worktrees must be outside the Git common directory; move the main checkout outside it")
    head = out(main, "rev-parse", "--verify", "refs/heads/%s^{commit}" % cfg["branch"])
    refuse_tracked_secrets(cfg)
    admin = lane_admin(main, lane)
    skipped = admin / "setup-skipped"
    if not cfg.get("lane_setup"):
        skipped.unlink(missing_ok=True)
    trees = worktrees(main)
    created = False
    created_branch = False
    if str(path.resolve()) in trees and not path.is_dir():
        out(main, "worktree", "prune")  # registered but gone: forget it, then add it again
        trees = worktrees(main)
    if str(path.resolve()) in trees:
        if trees[str(path.resolve())] != "refs/heads/" + branch:
            raise LaneError("%s is a worktree on %s, not %s" % (path, trees[str(path.resolve())] or "a detached HEAD",
                                                                 branch))
    elif path.exists():
        raise LaneError("%s exists and is not the lane's worktree" % path)
    elif git(main, "rev-parse", "--verify", "-q", "refs/heads/" + branch).returncode == 0:
        workspace_out(main, "worktree", "add", "-q", str(path), branch)
        created = True
    else:
        workspace_out(main, "worktree", "add", "-q", "-b", branch, str(path), head)
        created = True
        created_branch = True
    if created:
        # A launcher with the default SIGTERM disposition must unwind so setup can roll back.
        from threading import current_thread, main_thread

        def interrupt_setup(signum, _frame):
            raise SystemExit(128 + signum)

        handle_term = (cfg.get("lane_setup") and current_thread() is main_thread()
                       and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL)
        try:
            if handle_term:
                signal.signal(signal.SIGTERM, interrupt_setup)
            clone_lane_dependencies(main, path)
            if cfg.get("lane_setup"):
                if setup_log is None:
                    admin.mkdir(mode=0o700, parents=True, exist_ok=True)
                    setup_log = admin / "lane-setup.log"
                # Compare full IDs without relying on commit-graph ancestry.
                if not created_branch and lane_out(main, lane, path, "rev-parse", "--verify", "HEAD") != head:
                    warning = (f"Skipped lane_setup for {branch}: its tip differs from {cfg['branch']}'s "
                               f"current commit. Review the code before running the lane_setup commands "
                               f"from repos.json manually in {path}.")
                    write_atomic(skipped, warning + "\n")
                    setup_log.write_text(warning + "\n", encoding="utf-8")
                    print(warning, file=sys.stderr)
                else:
                    run_lane_setup(cfg["lane_setup"], path, setup_log)
                    skipped.unlink(missing_ok=True)
        except BaseException as error:
            try:
                out(main, "worktree", "remove", "--force", str(path))
                if created_branch:
                    out(main, "branch", "-D", branch)
            except (OSError, LaneError) as cleanup:
                if isinstance(error, (OSError, ValueError)):
                    raise LaneError(f"{error}; lane cleanup failed: {cleanup}") from None
                raise error from cleanup
            if isinstance(error, (OSError, ValueError)) and not isinstance(error, LaneError):
                raise LaneError(str(error)) from None
            raise
        finally:
            if handle_term:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
    else:
        _clear_legacy_index_flags(main, lane, path)
    dirty = bool(lane_out(main, lane, path, "status", "--porcelain"))
    base = lane_out(main, lane, path, "rev-parse", "HEAD")
    grader_base = base if base == head else out(main, "merge-base", head, base)
    # Only execution setup supersedes the previous reservation. Land and
    # recovery also acquire lane ownership, but do not rotate this marker.
    reservation = secrets.token_hex(16)
    write_atomic(admin / "reservation", reservation)
    return {"repo": cfg["name"], "lane": lane, "path": str(path.resolve()), "branch": branch,
            "base": base, "grader_base_sha": grader_base,
            "main": str(main), "created": created,
            "dirty_at_start": dirty, "reservation": reservation,
            **({"setup_skipped": True} if skipped.is_file() else {}),
            "worktree_identity": worktree_identity(path)}


def sandbox_read_roots(main, lane, lane_dir):
    """Read grants for Git, including HOME traversal and estate-root exceptions."""
    main, lane_dir = Path(main).resolve(), Path(lane_dir).resolve()
    gitdir = assert_lane_git_pointer(lane_dir, main, lane)
    assert_lane_git_admin(gitdir, main, lane, lane_dir)
    assert_lane_refs(main, lane, gitdir)
    return (lane_dir, gitdir, git_common_dir(main))


def _lane_commit_idents(main, lane, lane_dir):
    if lane_git(main, lane, lane_dir, "config", "user.email").stdout.strip():
        return []
    return ["-c", "user.name=contextstack lane", "-c", "user.email=lane@example.test"]


def _commit_lane_index(main, lane, lane_path, message, *, expected=None):
    """Build without HEAD, then CAS only the named ref without following symbolic refs."""
    if not isinstance(lane, str) or not LANE.fullmatch(lane) or ".." in lane:
        raise LaneError("invalid lane ref")
    ref = "refs/heads/lane/" + lane
    old = lane_out(main, lane, lane_path, "rev-parse", "--verify", ref + "^{commit}")
    if not re.fullmatch(r"[0-9a-f]{40}", old):
        raise LaneError("lane parent must be a full 40-hex commit ID")
    tree = lane_out(main, lane, lane_path, "write-tree")
    if expected and tree != expected:
        raise LaneError("lane tree differs from published evidence")
    if tree == lane_out(main, lane, lane_path, "rev-parse", old + "^{tree}"):
        return None
    ident = _lane_commit_idents(main, lane, lane_path)
    new = lane_out(main, lane, lane_path, "commit-tree", tree, "-p", old, "-m", message, ident=ident)
    if not re.fullmatch(r"[0-9a-f]{40}", new):
        raise LaneError("lane commit must be a full 40-hex commit ID")
    lane_out(main, lane, lane_path, "update-ref", "--no-deref", "-m", message, ref, new, old)
    return new


LANE_ADD = ("add", "-A", "--", ".", ":(exclude).cs-*", ":(exclude).cs-*/**")


def _configured_filters(main):
    # Read owner config from main, never the lane's config.worktree or injected overrides.
    # Follow includes: they are the owner's config too, and agents cannot write it.
    result = subprocess.run(
        ["git", "-C", str(main), "config", "--null", "--name-only",
         "--get-regexp", r"^filter\..+\.(clean|smudge|process)$"],
        capture_output=True, text=True, env=clean_env(), stdin=subprocess.DEVNULL,
    )
    if result.returncode not in (0, 1):
        raise LaneError("cannot read Git filters: " + result.stderr.strip())
    return {key[7:].rsplit(".", 1)[0] for key in result.stdout.split("\0") if key}


def _check_lane_filters(main, lane, lane_path, names):
    from _harvest_git import check_filters

    admin = assert_lane_git_pointer(lane_path, main, lane)
    assert_lane_git_admin(admin, main, lane, lane_path)
    configured = _configured_filters(main)
    if not configured:
        return
    # HEAD and the protected index may differ. Neither a staged removal nor
    # a worktree edit should hide a filter from the pre-add check.
    for source in (("--source=HEAD",), ("--cached",), ()):
        result = check_filters(lane_path, admin, names, source, clean_env())
        if result.returncode:
            raise LaneError("cannot check Git filters: " + os.fsdecode(result.stderr).strip())
        attrs = result.stdout.split(b"\0")
        if len(attrs) != 3 * len(names) + 1:
            raise LaneError("incomplete Git filter check")
        for name, driver in zip(names, attrs[2::3]):
            # Git applies a filter only when the owner configured its driver; an unconfigured
            # name commits the same bytes the owner's own commit would.
            if driver not in (b"unspecified", b"unset") and os.fsdecode(driver) in configured:
                raise LaneError(f"cannot stage {name!r}: Git filter {os.fsdecode(driver)!r} is disabled on the host")


def _copy_lane_index(main, lane, lane_path, index):
    try:
        shutil.copy2(assert_lane_git_pointer(lane_path, main, lane) / "index", index)
    except OSError as error:
        raise LaneError(f"cannot copy lane index: {error}") from error


def stage_lane(main, lane, lane_path, *, index=None, tracked_only=False):
    """Apply the same host-only staging rules to evidence, change detection and harvest."""
    # The sandbox protects the index. Preserve its racy-Git cutoff as well as
    # skip-worktree bits. Restoring mtime cannot restore kernel-managed ctime.
    stat = ["-c", "core.trustctime=true", "-c", "core.checkStat=default"]
    if index is not None:
        _copy_lane_index(main, lane, lane_path, index)
    # Check the original attributes before add can store decoded bytes. A
    # worktree edit to .gitattributes must not disable this protection.
    add = ("add", "-u", "--", ".") if tracked_only else LANE_ADD
    others = () if tracked_only else ("-o", "--exclude-standard")

    def unstaged():
        paths = lane_git(main, lane, lane_path, "ls-files", "-z", "-m", *others, *add[2:], ident=stat, index=index)
        if paths.returncode:
            raise LaneError(paths.stderr.strip())
        return paths.stdout.split("\0")[:-1]

    names = unstaged()
    if names:
        _check_lane_filters(main, lane, lane_path, names)
    done = lane_git(main, lane, lane_path, *add, index=index, ident=stat)
    if done.returncode:
        raise LaneError("git add failed in %s: %s" % (lane_path, done.stderr.strip()))
    # Git can skip out-of-cone edits. Only recheck known changes: rewriting the
    # index can make an untouched smudged file look modified with filters off.
    if names and (remaining := sorted(set(names).intersection(unstaged()))):
        raise LaneError("unstaged lane changes after git add: " + ", ".join(map(repr, remaining)))


def lane_worktree_tree(main, lane, lane_path, *, staged_only=False):
    import tempfile
    with tempfile.TemporaryDirectory(prefix="cs-lane-tree-") as scratch:
        index = Path(scratch) / "index"
        if staged_only:
            _copy_lane_index(main, lane, lane_path, index)
        else:
            stage_lane(main, lane, lane_path, index=index)
        result = lane_git(main, lane, lane_path, "write-tree", index=index)
        if result.returncode:
            raise LaneError(result.stderr.strip())
        return result.stdout.strip()


def _preserve_lane_index(main, lane, lane_path, expected=None):
    # Retain any pre-upgrade staged snapshot that add would supersede.
    # write-tree can rewrite the live index and reset its racy-Git cutoff before add.
    staged = lane_worktree_tree(main, lane, lane_path, staged_only=True)
    if staged != expected and staged != lane_out(main, lane, lane_path, "rev-parse", "HEAD^{tree}"):
        lane_out(main, lane, lane_path, "update-ref", "--no-deref", f"refs/cs-staged/{lane}/{staged}", staged)


def commit_lane(lane_dir, message, *, main, lane, run_dir=None, checked_tree=None):
    """Commit everything in the worktree on its lane branch, without hooks: the gate runs when the lane lands.
    Returns the new commit, or None when there was nothing to commit."""
    main, lane_path = Path(main).resolve(), Path(lane_dir).resolve()
    expected = None
    if run_dir is not None:
        try:
            evidence = json.loads((run_dir / "evidence/manifest.json").read_bytes())
        except (OSError, ValueError) as error:
            raise LaneError("cannot read lane evidence: %s" % error) from error
        expected = evidence.get("candidate_tree")
        if not expected or evidence.get("capture_state") != "complete":
            raise LaneError("no complete lane candidate to commit")
        if checked_tree is not None and expected != checked_tree:
            raise LaneError("published lane tree differs from checked tree")
    _preserve_lane_index(main, lane, lane_path, expected)
    stage_lane(main, lane, lane_path)
    return _commit_lane_index(main, lane, lane_path, message, expected=expected)


def commit_tracked_lane_changes(lane_dir, message, *, main, lane):
    """Commit only tracked edits in a lane worktree; untracked files are handled by land() policy."""
    main, lane_path = Path(main).resolve(), Path(lane_dir).resolve()
    # Recognize checkout-only EOL and encoding conversions before landing with
    # attributes suppressed. Use committed attributes and keep drivers disabled.
    tracked = lane_git(main, lane, lane_path, "diff", "--quiet", ident=["--attr-source=HEAD"]).returncode != 0 \
        or lane_git(main, lane, lane_path, "diff", "--cached", "--quiet").returncode != 0
    if not tracked:
        return None
    _preserve_lane_index(main, lane, lane_path)
    stage_lane(main, lane, lane_path, tracked_only=True)
    if lane_git(main, lane, lane_path, "diff", "--cached", "--quiet").returncode == 0:
        return None
    return _commit_lane_index(main, lane, lane_path, message)


# ---- landing -----------------------------------------------------------------------------------------------------

def failed_lines(text):
    rules = [line for line in text.splitlines() if line.startswith("check: FAIL — ")]
    if rules:
        return rules[:20]
    lines = [line.strip() for line in text.splitlines() if re.search(r"\bFAIL\b|^FAILED|^error:", line.strip())]
    return lines[:20] or [line.strip() for line in text.strip().splitlines()[-3:]]


# After land() decides, `cs land` reports the outcome to the Director (ops/bin/_land_record.py)
def land(name, lane, message=None, *, allow_agent_config=False, state=None, expected=None, owner_approved=False,
         host_probes=False, yes_host_probes=False, expected_check=None, progress_dir=None):
    """Land lane/<lane> on the repo's main branch. Returns (exit code, result):
    0 landed, 1 red or conflict, 2 refused (including an unsafe rollback)."""
    result = {"ok": False, "repo": name, "lane": lane, "branch": "lane/%s" % lane}

    def progress(step):
        if progress_dir is not None:
            with (progress_dir / "steps").open("a", encoding="ascii") as handle:
                handle.write(step + "\n")

    progress("inspect")

    def refused(reason, **more):
        result.update(status="refused", reason=reason, **more)
        return 2, result

    try:
        cfg = repo_config(name)
        check_lane(cfg, lane)
    except LaneError as error:
        return refused(str(error))
    if expected_check is not None and cfg["land_check"] != expected_check:
        return refused("the approved land_check mode changed")
    if yes_host_probes and not host_probes:
        return refused("--yes-host-probes requires --host-probes")
    if host_probes and cfg["land_check"] != "sandbox":
        return refused("--host-probes requires sandboxed land")
    main = cfg["path"]
    result["main"] = str(main)
    try:
        landing = LandGit(cfg)
    except LaneError as error:
        return refused(str(error))
    token = _LAND_GIT.set(landing)
    # A kernel lock on a file that is never removed: it dies with its process, so a killed
    # land leaves no stale lock, and no second land can lock a fresh inode after an unlink.
    fd = None
    entered_land = False
    try:
        lock_path = git_common_dir(main) / "cs-land.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return refused("another landing is running in %s" % main, busy=True)
        try:
            with lane_lock(cfg, lane):
                previous = os.read(fd, 128).strip()
                dead_lock = bool(previous) and _land_lock_holder(main) is None
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, ("%d\n" % os.getpid()).encode())
                try:
                    entered_land = True
                    return _land(cfg, lane, message, result, refused, allow_agent_config, dead_lock, state,
                                 expected, owner_approved, host_probes, yes_host_probes, progress,
                                 progress_dir / "gate" if progress_dir is not None else None)
                finally:
                    os.ftruncate(fd, 0)
        except LaneBusy as error:
            return refused(str(error), busy=True)
        except LaneError as error:
            return refused(str(error))
    except OSError as error:
        if not entered_land:
            return refused("cannot hold the landing lock in %s: %s" % (main, error), busy=True)
        return refused("landing in %s encountered an I/O error: %s" % (main, error))
    finally:
        _LAND_GIT.reset(token)
        if fd is not None:
            os.close(fd)


def _land_lock_holder(main):
    lock_path = git_common_dir(main) / "cs-land.lock"
    if not lock_path.is_file():
        return None
    try:
        pid = int(lock_path.read_text(encoding="utf-8").strip().split()[0])
        if pid <= 0:
            return None
    except (OSError, ValueError, IndexError):
        return None
    try:
        os.kill(pid, 0)
        return pid
    except PermissionError:
        return pid
    except (OSError, ValueError, TypeError):
        return None


def _lane_branch_heads(main):
    heads = []
    for ref in out(main, "for-each-ref", "--format=%(refname:short)", "refs/heads/lane/").splitlines():
        if ref:
            heads.append(ref)
    return heads


def _squash_merge_tree(main, branch):
    done = git(main, "merge-tree", "--write-tree", "HEAD", branch)
    if done.returncode != 0:
        return None
    line = (done.stdout or "").strip().splitlines()
    return line[0].strip() if line else None


def _recover_leftover_squash(main, dead_lock=False):
    if not dead_lock or git(main, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
        return False
    if any(git(main, *args).returncode != expected for args, expected in (
        (("diff", "--cached", "--quiet"), 1), (("diff", "--quiet"), 0),
    )):
        return False
    index_tree = out(main, "write-tree")
    if any(_squash_merge_tree(main, branch) == index_tree for branch in _lane_branch_heads(main)):
        # The index and tracked working tree are the squash. Preserve untracked files.
        return git(main, "read-tree", "-m", "-u", "HEAD").returncode == 0
    return False


def red_marker(message):
    """contextstack's commit-msg lets a red rules commit through under a check-red: subject; a landing never does."""
    return message.lstrip().lower().startswith("check-red:")


def host_only_coverage(output):
    prefix = "check: host-only covered: "
    return sorted({line[len(prefix):] for line in output.splitlines() if line.startswith(prefix)})


def _land(cfg, lane, message, result, refused, allow_agent_config, dead_lock, state,
          expected, owner_approved, host_probes, yes_host_probes, progress, gate_output):
    from _process_group import stop_group

    main, branch = cfg["path"], result["branch"]
    sandboxed = cfg["land_check"] == "sandbox"
    if message is not None and red_marker(message):
        return refused("a landing message may not start with check-red: (landing refuses on red)")
    current = git(main, "symbolic-ref", "-q", "--short", "HEAD").stdout.strip()
    if current != cfg["branch"]:
        return refused("%s is on %s, not %s" % (main, current or "a detached HEAD", cfg["branch"]))
    if sandboxed:
        from _land_check import clean_stale_land, land_scratch, validate_land_scratch

        common = git_common_dir(main)
        estate = Path.home() / ".contextstack"
        scratch_root = land_scratch(state or estate / "state", common)
        try:
            validate_land_scratch(scratch_root, main, common, (estate / "current/bin/cs-sandbox").resolve())
            clean_stale_land(main, common, scratch_root, git, out)
        except (OSError, RuntimeError, LaneError) as error:
            return refused("land-check cleanup failed: " + str(error), stage="sandbox-readiness",
                           main_unchanged=True)
    _recover_leftover_squash(main, dead_lock)
    dirty = out(main, "status", "--porcelain")
    if dirty:
        return refused("main has uncommitted changes: " + "; ".join(dirty.splitlines()[:10]))
    if git(main, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
        return refused("main has a merge in progress")
    if git(main, "rev-parse", "-q", "--verify", "refs/heads/" + branch).returncode != 0:
        return refused("no branch %s" % branch)
    lane_tip = out(main, "rev-parse", "--verify", "refs/heads/" + branch + "^{commit}")
    before = out(main, "rev-parse", "HEAD")
    if expected and expected != (lane_tip, before):
        return refused("the approved lane commit or main base changed")
    path = lane_path(cfg, lane)
    trees = worktrees(main)
    registered = str(path.resolve()) in trees
    identity = None
    if registered and path.is_dir():
        if path.resolve() != path or trees[str(path)] != "refs/heads/" + branch:
            return refused("%s is not the configured worktree for %s" % (path, branch))
        identity = worktree_identity(path)
        untracked = [p for p in lane_out(main, lane, path, "ls-files", "--others", "--exclude-standard").splitlines()
                     if p]
        if untracked:
            return refused("the lane has untracked files; commit, ignore or remove them before landing",
                           paths=untracked[:100])
        if expected and lane_out(main, lane, path, "status", "--porcelain", "--untracked-files=no"):
            return refused("the approved lane has uncommitted tracked changes")
        if not expected:
            lane_commit = commit_tracked_lane_changes(path, "land %s: tracked changes before landing" % branch,
                                                      main=main, lane=lane)
            if lane_commit:
                result["lane_commit"] = lane_commit
    # Preserve tracked work on the lane before enforcing the owner-only landing policy.
    if not allow_agent_config:
        policy_tip = lane_tip if expected else branch
        refuse_agent_configs(main, lane_changed_names(out, main, policy_tip),
                             out, LaneError, repos_file(), branch=policy_tip,
                             hooks_paths=(_LAND_GIT.get().original_hooks,))
    assert_lane_refs(main, lane, expected_lane_gitdir(main, lane))
    lane_tip = out(main, "rev-parse", "--verify", "refs/heads/" + branch + "^{commit}")
    before = out(main, "rev-parse", "HEAD")
    if expected and expected != (lane_tip, before):
        return refused("the approved lane commit or main base changed")
    result["before"] = before
    subjects = out(main, "log", "--reverse", "--format=%s", "%s..%s" % (before, lane_tip)).splitlines()
    if not subjects:
        return refused("nothing to land: %s has no commits that %s lacks" % (branch, cfg["branch"]))

    if expected and not owner_approved and any(
            p.casefold().split("/", 1)[0] == "tracing" for p in lane_changed_names(out, main, lane_tip)):
        return refused("tracing/ changes require an owner decision")

    existing_dirs = set()
    merged_index = None

    def restore():
        nonlocal main_updated
        # Run once, even on a failed rollback. A second attempt could act on
        # owner changes made after the first reset.
        main_updated = False
        result["main_unchanged"] = False
        if (out(main, "rev-parse", "HEAD") != before
                or git(main, "symbolic-ref", "-q", "--short", "HEAD").stdout.strip() != cfg["branch"]):
            raise LaneError(f"HEAD changed during landing. Inspect git status and git log, save your changes "
                            f"and check out a clean {cfg['branch']} before retrying (original HEAD {before})")
        if merged_index and git(main, "diff", "--cached", "--quiet", merged_index).returncode:
            raise LaneError(f"main index changed during landing. Inspect git diff --cached {merged_index} "
                            f"and git diff, save both versions of your edits outside the repo, then run "
                            f"git reset --merge {before} and reapply your edits")
        # --merge rolls back the staged merge, preserves unrelated edits and
        # refuses to overwrite edits to paths that need to be restored.
        reset = git(main, "reset", "-q", "--merge", before)
        if reset.returncode:
            raise LaneError(f"cannot roll back main: {reset.stderr.strip()}. Save your changes outside the repo, "
                            f"resolve the listed paths and run git reset --merge {before} before retrying")
        for directory in existing_dirs:
            directory.mkdir(parents=True, exist_ok=True)
        result["main_unchanged"] = out(main, "rev-parse", "HEAD") == before and not out(main, "status", "--porcelain",
                                                                                         "--untracked-files=no")

    merge = ["merge", "--squash"] if cfg["land"] == "squash" else ["merge", "--no-ff", "--no-commit"]
    committed = False
    interrupted = False
    gate_proc = None
    managed_gate = False
    old_handlers = {}
    sandbox_deadline = None
    memory_cap_mb = None
    main_updated = False
    receipt = None
    land_worktree = ExitStack()

    class GateInterrupted(Exception):
        pass

    def _on_land_signal(_signum, _frame):
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            if managed_gate:
                raise KeyboardInterrupt
            if gate_proc is not None:
                raise GateInterrupted

    def run_gate(argv, cwd, env):
        nonlocal gate_proc, managed_gate
        if interrupted:
            raise GateInterrupted
        capture = (land_worktree.enter_context(gate_output.open("a+", encoding="utf-8", errors="replace"))
                   if gate_output is not None else None)
        if sandboxed:
            from _muse import Cancelled, run_process

            remaining = sandbox_deadline - time.monotonic()
            if remaining <= 0:
                return 124, "FAIL: sandboxed land check exceeded its total time limit"
            managed_gate = True
            try:
                output_args = {"merged_output": capture} if capture is not None else {}
                done = run_process(argv, str(cwd), env, remaining, memory_cap_mb=memory_cap_mb, **output_args)
            except (Cancelled, KeyboardInterrupt):
                raise GateInterrupted from None
            except subprocess.TimeoutExpired as error:
                return 124, ((error.stdout or "") + (error.stderr or "")
                             + "\nFAIL: sandboxed land check exceeded its total time limit")
            finally:
                managed_gate = False
            output = done.stdout + done.stderr
            if getattr(done, "forced_stop", None) == "memory_cap":
                return 1, output + "\nFAIL: land check exceeded its job memory cap\n"
            return done.returncode, output
        gate_proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE if capture is None else capture,
                                     stderr=subprocess.STDOUT,
                                     text=True, env=env, stdin=subprocess.DEVNULL, start_new_session=True)
        timed_out = False
        try:
            if interrupted:
                raise GateInterrupted
            output, _ = gate_proc.communicate(timeout=int(cfg["gate_timeout_s"]))
            rc = gate_proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            stop_group(gate_proc)
            output, _ = gate_proc.communicate()
            rc = 124
        except GateInterrupted:
            stop_group(gate_proc)
            gate_proc.wait()
            if gate_proc.stdout is not None:
                gate_proc.stdout.close()
            gate_proc = None
            raise
        gate_proc = None
        if capture is not None:
            capture.seek(0)
            output = capture.read()
        if timed_out:
            output = (output or "") + "\nFAIL: land check timed out"
        return rc, output or ""

    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            old_handlers[sig] = signal.signal(sig, _on_land_signal)
        progress("merge")
        if sandboxed:
            done = git(main, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", before, lane_tip)
            tree, *conflicts = done.stdout.rstrip("\0").split("\0")
            if done.returncode == 1:
                result.update(status="conflict", files=conflicts, reason="the lane does not merge cleanly",
                              main_unchanged=True, output_tail=done.stderr[-TAIL:])
                return 1, result
            if done.returncode:
                return refused("git merge-tree: " + done.stderr.strip())
            files = out(main, "diff", "--no-renames", "--name-only", "-z", before, tree).split("\0")
            files = list(filter(None, files))
        else:
            changed = out(main, "diff", "--name-only", "-z", before + "..." + lane_tip)
            for relative in filter(None, changed.split("\0")):
                directory = main
                for part in Path(relative).parts[:-1]:
                    directory /= part
                    if directory.is_symlink() or not directory.is_dir():
                        break
                    existing_dirs.add(directory)
            main_updated = True
            done = git(main, *merge, "--no-overwrite-ignore", lane_tip)
            if done.returncode != 0:
                conflicts = git(main, "diff", "--name-only", "--diff-filter=U").stdout.split()
                restore()
                result.update(status="conflict", files=conflicts, reason="the lane does not merge cleanly",
                              output_tail=(done.stdout + done.stderr)[-TAIL:])
                return 1, result
            merged_index = out(main, "write-tree")
            files = out(main, "diff", "--cached", "--name-only", before).splitlines()
        result["files"] = files
        if not files:
            return refused("nothing to land: main already has the lane's changes")

        if interrupted:
            return refused("land interrupted")
        hooks_cover = bool(cfg["hooks_path"]) and any(f.startswith(tuple(cfg["hook_gated"])) for f in files)
        result["gate"] = {"hooks": cfg["hooks_path"] or "repo default", "command": None}
        progress("gate")
        if sandboxed:
            from _job_memory import job_memory_cap_bytes
            from _land_check import (KILL_SWITCH, keep_failure_logs, sandbox_gate, sandbox_readiness, uncovered,
                                     verify_worktree)
            from _land_host_probes import config_path, confirm, load_policy, policy_repair, report, run_probes, touched_paths

            dispatcher = _LAND_GIT.get().hooks == str(main / "scripts/git-hooks")
            cs_changed = any(f.startswith("cs/") for f in files)
            command = cfg["gate"] or ("cs/scripts/check" if hooks_cover or (dispatcher and cs_changed) else "true")
            if dispatcher and any(f == "clients/web/package.json" or f.startswith("clients/web/resources/js/")
                                  for f in files):
                command = "(\n%s\n) && (cd clients/web && node --test 'resources/js/**/*.test.js')" % command
            result["gate"].update(mode="sandbox", command=command, prefetch=[], build=[])
            gate = result["gate"]
            kill_switch = KILL_SWITCH % repos_file()
            try:
                try:
                    probes, triggers = load_policy(config_path(estate), main, path)
                except ValueError as error:
                    return refused("%s. %s." % (error, policy_repair()),
                                   stage="host-probes", main_unchanged=True)
                report(gate, probes)
                touched = touched_paths(files, triggers)
                if touched and not host_probes:
                    return refused("needs owner host probes: use cs land --host-probes",
                                   stage="host-probes", trigger_paths=touched, main_unchanged=True)
                # Only the shipped dispatcher understands the receipt and skips its host gate.
                hooks = _LAND_GIT.get().hooks
                if hooks and not dispatcher and os.access(Path(hooks) / "pre-commit", os.X_OK):
                    return refused("sandboxed land cannot run this pre-commit hook on the host. Configure the "
                                   "check as the repo's gate in %s and remove the hook from its landing configuration"
                                   % repos_file(),
                                   stage="sandbox-readiness", main_unchanged=True)
                if host_probes:
                    confirm(yes_host_probes)
                ready, detail = sandbox_readiness(estate)
                if not ready:
                    return refused("sandboxed land check is not ready: %s. Repair the installed backend or rerun "
                                   "cs init. Owner-only fallback: %s."
                                   % (detail, kill_switch),
                                   stage="sandbox-readiness", main_unchanged=True)
                cap = job_memory_cap_bytes()
                memory_cap_mb = cap // (1024 * 1024) if cap else None
                sandbox_deadline = time.monotonic() + int(cfg["gate_timeout_s"])
                worktree, argv, env, host_only, pointer = land_worktree.enter_context(
                    sandbox_gate(main, common, before, tree, scratch_root, estate, git, out,
                                 run_gate, gate["prefetch"], cfg["land_prefetch"], build=cfg["land_build"],
                                 build_record=gate["build"]))
                expected_probes = set(probes) | host_only
                report(gate, expected_probes)
                gate_rc, gate_out = run_gate([*argv, command], worktree, env)
                report(gate, uncovered(expected_probes, gate_out))
                if gate_rc:
                    try:
                        durable, gate_out = keep_failure_logs(Path(env["CS_CHECK_KEEP_DIR"]), scratch_root, gate_out)
                        gate["failure_logs"] = str(durable)
                    except OSError as error:  # the gate stays red; only its evidence is incomplete
                        gate["failure_logs_error"] = str(error)
                verify_worktree(main, worktree, tree, pointer, git, out)
                if not gate_rc and host_probes:
                    failures = run_probes(main, before, tree, scratch_root, probes, run_gate, gate, git, out)
                    if failures:
                        result.update(status="red", stage="host-probes", failed=failed_lines("\n".join(failures)),
                                      output_tail=diagnostic_tail("\n".join(failures)), main_unchanged=True)
                        return 1, result
                    if gate["uncovered"]:
                        return refused("needs owner host probes: some probes remain uncovered",
                                       stage="host-probes", main_unchanged=True)
            except GateInterrupted:
                return refused("land interrupted", main_unchanged=True)
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
                return refused(str(error), main_unchanged=True)
            if gate_rc:
                result.update(status="red", stage="gate", failed=failed_lines(gate_out),
                              output_tail=diagnostic_tail(gate_out), main_unchanged=True)
                return 1, result
        elif cfg["gate"] and not hooks_cover:
            result["gate"]["command"] = cfg["gate"]
            try:
                gate_rc, gate_out = run_gate(["/bin/sh", "-c", cfg["gate"]], main, _LAND_GIT.get().environment())
            except GateInterrupted:
                return refused("land interrupted")
            except OSError as error:
                gate_rc, gate_out = 1, str(error)
            if gate_rc != 0:
                restore()
                result.update(status="red", stage="gate", failed=failed_lines(gate_out), output_tail=diagnostic_tail(gate_out))
                return 1, result

        if not sandboxed and not hooks_cover and cfg["gate"]:
            result["gate"]["host_only_covered"] = host_only_coverage(gate_out)

        if message is None:
            if len(subjects) == 1:
                message = out(main, "log", "-1", "--format=%B", lane_tip)
            else:
                message = "Land %s\n\n%s\n" % (branch, "\n".join("- " + s for s in subjects))
            if red_marker(message):
                return refused("the lane's commit message starts with check-red:; land it with -m")
        if interrupted:  # a signal after the gate (gate_proc gone, so the handler only set the flag)
            return refused("land interrupted")
        progress("commit")
        commit_env = {"CS_LAND_COMMIT": "1", "CS_LAND_CHECK_RECEIPT": ""}
        if sandboxed:
            head = out(main, "rev-parse", "HEAD")
            checkout_branch = git(main, "symbolic-ref", "-q", "--short", "HEAD").stdout.strip()
            merging = git(main, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0
            dirty = out(main, "status", "--porcelain")
            if head != before or checkout_branch != cfg["branch"] or merging or dirty:
                return refused("main changed while the land check ran; rerun after restoring a clean landing branch",
                               actual_head=head, actual_branch=checkout_branch, merge_in_progress=merging,
                               dirty_paths=dirty.splitlines()[:10])
            nonce = secrets.token_hex(16)
            receipt = common / ("cs-land-check-" + nonce)
            with receipt.open("x", encoding="ascii") as handle:
                handle.write(tree + "\n")
            commit_env["CS_LAND_CHECK_RECEIPT"] = nonce
            out(main, "read-tree", "-m", "-u", before, tree)
            main_updated = True
            merged_index = tree
            if out(main, "write-tree") != tree:
                return refused("main index differs from the checked merge tree")
            if cfg["land"] == "merge":
                for name, content in (("MERGE_HEAD", lane_tip + "\n"), ("MERGE_MODE", "no-ff")):
                    file = out(main, "rev-parse", "--path-format=absolute", "--git-path", name)
                    Path(file).write_text(content)
        if sandboxed:
            result["gate"]["commit_hooks_skipped"] = "sandboxed gate checked the exact index tree; commit hooks can invoke candidate code"
        commit = _LAND_GIT.get().run(main, "commit", "-q", "-F", "-", input=message, env=commit_env,
                                    sandbox_commit=sandboxed)
        after = out(main, "rev-parse", "HEAD")
        wrong_tree = sandboxed and out(main, "rev-parse", "HEAD^{tree}") != tree
        if commit.returncode != 0 or after == before or wrong_tree:
            text = commit.stdout + commit.stderr
            if wrong_tree and after != before:
                text += "\nFAIL: committed tree differs from the checked merge tree"
            restore()
            result.update(status="red", stage="commit", failed=failed_lines(text), output_tail=diagnostic_tail(text))
            return 1, result
        if hooks_cover and not sandboxed:
            result["gate"]["host_only_covered"] = host_only_coverage(commit.stdout + commit.stderr)
        committed = True
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
        try:
            if gate_proc is not None:
                stop_group(gate_proc)
                gate_proc.wait()
                if gate_proc.stdout is not None:
                    gate_proc.stdout.close()
        finally:
            try:
                if not committed and main_updated:
                    restore()
            finally:
                try:
                    if receipt is not None:
                        receipt.unlink(missing_ok=True)
                finally:
                    try:
                        land_worktree.close()
                    except (OSError, RuntimeError) as error:
                        result["land_check_cleanup"] = str(error)

    result.update(ok=True, status="landed", commit=after, removed={"worktree": None, "branch": None})
    if registered:
        try:
            _remove_landed_worktree(cfg, lane, path, identity)
            result["removed"]["worktree"] = str(path)
        except (OSError, LaneError, RuntimeError) as error:
            result["cleanup"] = "lane cleanup failed for %s: %s" % (path, error)
    if not result.get("cleanup"):
        if git(main, "update-ref", "-d", "refs/heads/" + branch, lane_tip).returncode == 0:
            result["removed"]["branch"] = branch
    return 0, result
