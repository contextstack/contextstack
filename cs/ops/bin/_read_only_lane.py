"""Fingerprint a lane independently of Git's worktree stat cache."""
import base64
import hashlib
import json
import os
import signal
import stat
import subprocess
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from functools import partial
from pathlib import Path

from _estate_io import hardened_git_env, write_atomic
from _lanes import LaneError, clean_env, expected_lane_gitdir, lane_out


def _ignore_bytes(path):
    return path.read_bytes() if path.is_file() else b""


def _encode(raw):
    return base64.b64encode(raw).decode("ascii")


def _ignore_config(ws, git):
    # The harvest helper overrides core.excludesFile. Read the repository's
    # actual setting separately, without inherited Git environment overrides.
    result = subprocess.run(
        ["git", "-C", str(ws), "config", "--null", "--path", "--get", "core.excludesFile"],
        env=clean_env(), capture_output=True,
    )
    if result.returncode == 1:
        config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        excludes = config_home / "git/ignore"
    else:
        result.check_returncode()
        excludes = ws / os.fsdecode(result.stdout.removesuffix(b"\0"))
    return {
        "global": _encode(_ignore_bytes(excludes)),
        "info": _encode(_ignore_bytes(ws / git("rev-parse", "--git-path", "info/exclude"))),
        "ignore_case": git("config", "--type=bool", "--default=false", "--get", "core.ignoreCase"),
        "rules": {},
    }


READ_ONLY_BASELINE = "read-only-baseline.json"


def save_baseline(run_dir, baseline):
    data = json.dumps(baseline, separators=(",", ":")).encode()
    write_atomic(run_dir / READ_ONLY_BASELINE, data, mode=0o600)
    return hashlib.sha256(data).hexdigest()


def load_baseline(run_dir, reference):
    data = (run_dir / READ_ONLY_BASELINE).read_bytes()
    if hashlib.sha256(data).hexdigest() != reference:
        raise ValueError("read-only lane baseline differs from execution")
    return json.loads(data)


@contextmanager
def comparison_timeout(timeout):
    def expired(*_):
        raise subprocess.TimeoutExpired("read-only lane comparison", timeout)

    if timeout <= 0:
        expired()
    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, timeout)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _fingerprint(path, mode, size):
    digest = hashlib.sha256()
    if stat.S_ISLNK(mode):
        digest.update(os.fsencode(os.readlink(path)))
    elif stat.S_ISREG(mode):
        with path.open("rb") as stream:
            remaining = size
            while remaining:
                block = stream.read(min(remaining, 1024 * 1024))
                if not block:
                    return [mode, size, None]
                digest.update(block)
                remaining -= len(block)
            if stream.read(1):
                return [mode, size, None]
    else:
        return [mode, size, None]
    return [mode, size, digest.hexdigest()]


def _file_state(path, metadata, previous, *, comparing):
    mode = metadata.st_mode
    size = metadata.st_size if stat.S_ISREG(mode) or stat.S_ISLNK(mode) else None
    if comparing and (previous is None or previous[:2] != [mode, size]):
        return [mode, size, None]
    return _fingerprint(path, mode, size)


def _pointer(ws, previous=None):
    path = ws / ".git"
    try:
        return _file_state(path, path.lstat(), previous, comparing=previous is not None)
    except FileNotFoundError:
        return None


def _bisect_state(gitdir, before=None):
    paths = list(gitdir.glob("BISECT_*"))
    refs = gitdir / "refs"
    if refs.is_dir() and not refs.is_symlink() and os.path.lexists(refs / "bisect"):
        paths.append(refs / "bisect")
    state = {}
    while paths:
        path = paths.pop()
        metadata = path.lstat()
        if stat.S_ISDIR(metadata.st_mode):
            paths.extend(path.iterdir())
        else:
            name = path.relative_to(gitdir).as_posix()
            state[name] = _file_state(path, metadata, (before or {}).get(name), comparing=before is not None)
    return state


def _operations(gitdir, ref):
    names = [path.name for path in gitdir.iterdir()
             if path.name in {"MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                              "sequencer", "index.lock", "HEAD.lock", "config.lock"}
             or path.name.startswith("rebase-")]
    if os.path.lexists(gitdir.parent.parent / "config.lock") and "config.lock" not in names:
        names.append("config.lock")
    branch_lock = gitdir.parent.parent / (ref + ".lock")
    if os.path.lexists(branch_lock):
        names.append(ref + ".lock")
    return names


def _excluded(git, env, entries):
    paths = {"./" + name + ("/" if stat.S_ISDIR(metadata.st_mode) else ""): name
             for name, (metadata, parent_ignored) in entries.items() if not parent_ignored}
    if not paths:
        return set()
    result = subprocess.run(
        [*git, "check-ignore", "--no-index", "-z", "--stdin"],
        input=b"\0".join(map(os.fsencode, paths)) + b"\0", env=env, capture_output=True,
    )
    if result.returncode not in (0, 1):
        raise ValueError("cannot evaluate frozen ignore rules")
    return {paths[os.fsdecode(path)] for path in result.stdout.split(b"\0") if path}


def _workspace_files(ws, tracked, ignores, before):
    capture = before is None
    previous = before or {}
    # Evaluate the captured rules in an empty Git worktree. Walk the actual
    # tree ourselves so Git does not collapse embedded repositories to one path.
    files = {}
    tracked_children = defaultdict(set)
    for name in tracked:
        path = Path(name)
        while path != Path("."):
            tracked_children[path.parent.as_posix()].add(path)
            path = path.parent
    rules = ignores["rules"]
    with tempfile.TemporaryDirectory(prefix="read-only-ignore-") as tmp:
        shadow = Path(tmp)
        env = hardened_git_env()
        git = ["git", "-C", tmp, "-c", "core.ignoreCase=" + ignores["ignore_case"]]
        subprocess.run([*git, "init", "-q", "--template="], env=env, capture_output=True, check=True)
        info = shadow / ".git/info"
        info.mkdir(exist_ok=True)
        (info / "exclude").write_bytes(base64.b64decode(ignores["info"]))
        global_rules = shadow / ".git/global-exclude"
        global_rules.write_bytes(base64.b64decode(ignores["global"]))
        git += ["-c", f"core.excludesFile={global_rules}"]
        directories = [(ws, False)]
        while directories:
            entries = {}
            for directory, parent_ignored in directories:
                relative = directory.relative_to(ws)
                key = relative.as_posix()
                if not parent_ignored:
                    rule = directory / ".gitignore"
                    if capture and not rule.is_symlink() and (content := _ignore_bytes(rule)):
                        rules[key] = _encode(content)
                    if key in rules:
                        dest = shadow / relative / ".gitignore"
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(base64.b64decode(rules[key]))
                paths = (ws / path for path in tracked_children[key]) if parent_ignored else directory.iterdir()
                for path in paths:
                    try:
                        metadata = path.lstat()
                    except FileNotFoundError:
                        continue
                    if path == ws / ".git":
                        continue
                    name = path.relative_to(ws).as_posix()
                    entries[name] = (metadata, parent_ignored)
            excluded = _excluded(git, env, entries)
            directories = []
            for name, (metadata, parent_ignored) in entries.items():
                path = ws / name
                ignored = parent_ignored or name in excluded
                if stat.S_ISDIR(metadata.st_mode):
                    if not ignored or name in tracked_children:
                        directories.append((path, ignored))
                    if name not in tracked:
                        continue
                if not ignored or name in tracked:
                    files[name] = _file_state(path, metadata, previous.get(name), comparing=not capture)
    return files


class GitStateError(ValueError):
    pass


def _git_state(git, path, *args):
    try:
        return git(*args)
    except LaneError:
        # Git errors can quote administrative file contents.
        raise GitStateError(path) from None


def snapshot(ws, lane, before=None):
    gitdir = expected_lane_gitdir(lane["main"], lane["lane"])
    bisect = _bisect_state(gitdir) if before is None else before["bisect"]
    git = partial(lane_out, lane["main"], lane["lane"], ws)
    ref = "refs/heads/lane/" + lane["lane"]
    branch = _git_state(git, ref, "rev-parse", "--verify", ref)
    head = _git_state(git, "HEAD", "rev-parse", "--verify", "HEAD")
    index = defaultdict(list)
    # -v tags skip-worktree entries and lowercases assume-unchanged entries.
    for entry in _git_state(git, "index", "ls-files", "--stage", "-v", "-z").split("\0"):
        if entry:
            metadata, name = entry.split("\t", 1)
            index[name].append(metadata)
    ignores = _ignore_config(ws, git) if before is None else before["ignores"]
    return {
        "head": head,
        "branch": branch,
        "pointer": _pointer(ws) if before is None else before["pointer"],
        "index": dict(index),
        "bisect": bisect,
        "ignores": ignores,
        "files": _workspace_files(ws, index, ignores, None if before is None else before["files"]),
    }


def changes(ws, lane, before):
    if _pointer(ws, before["pointer"]) != before["pointer"]:
        return [".git"]
    gitdir = expected_lane_gitdir(lane["main"], lane["lane"])
    ref = "refs/heads/lane/" + lane["lane"]
    operations = _operations(gitdir, ref)
    old_bisect = before["bisect"]
    bisect = _bisect_state(gitdir, old_bisect)
    operations.extend(name for name in old_bisect.keys() | bisect.keys()
                      if old_bisect.get(name) != bisect.get(name))
    if operations:
        return sorted(operations)
    head = gitdir / "HEAD"
    expected_head = os.fsencode("ref: " + ref + "\n")
    if not head.is_file() or head.is_symlink() or head.stat().st_size != len(expected_head):
        return ["HEAD"]
    if head.read_bytes() != expected_head:
        return ["HEAD"]
    try:
        after = snapshot(ws, lane, before)
    except GitStateError as error:
        return [str(error)]
    changed = {name for key, name in (("head", "HEAD"), ("branch", ref))
               if before[key] != after[key]}
    for key in ("index", "files"):
        old, new = before[key], after[key]
        changed.update(name for name in old.keys() | new.keys() if old.get(name) != new.get(name))
    return sorted(changed)
