"""Local repo registration and the public inventory sent with node status."""
from contextlib import ExitStack, suppress
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from _estate_io import write_atomic
from _lanes import repos_file, validate_lane_setup

NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
DEFAULT_GATE = "no extra gate command; land checks use host mode by default"
FETCH_REFS = "+refs/heads/*:refs/remotes/origin/*"


def read():
    path = repos_file()
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("repos.json must contain an object")
    return value


def inventory_row(name, entry):
    entry = {"path": entry} if isinstance(entry, str) else entry
    return {"name": name, "path": entry["path"], "branch": entry.get("branch", "main")}


def inventory():
    return [inventory_row(name, entry) for name, entry in sorted(read().items())]


def git(path, *args, clone_step=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if clone_step:
        env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run(["git", "-C", str(path), *args], env=env,
                                capture_output=True, text=True, errors="replace",
                                timeout=300 if clone_step else 15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        if clone_step:
            raise ValueError(f"git {clone_step} could not complete") from None
        raise
    if result.returncode:
        if clone_step:
            # Transport and credential helpers can include the original URL in diagnostics.
            raise ValueError(f"git {clone_step} failed")
        raise ValueError(result.stderr.strip() or "git repository has no current branch")
    return result.stdout.strip()


def repo_settings():
    path = repos_file().with_name("settings.json")
    settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(settings, dict):
        raise ValueError("settings.json must contain an object")
    layout = settings.get("repo_layout", "project")
    if layout not in ("project", "sibling"):
        raise ValueError("repo_layout must be project or sibling")
    return layout, settings.get("projects_root")


def clone_destination(url, directory, projects_root):
    if directory is not None:
        return Path(directory).expanduser().resolve()
    if not isinstance(projects_root, str) or not projects_root:
        raise ValueError("DIR is required unless projects_root is set in settings.json")
    try:
        # Git accepts both URLs and SCP-style SSH addresses.
        remote_path = urlsplit(url).path if "://" in url else re.sub(r"^[^/:]+:", "", url)
    except ValueError:
        raise ValueError("invalid clone URL") from None
    leaf = Path(remote_path.rstrip("/")).name.removesuffix(".git")
    if leaf in ("", ".", ".."):
        raise ValueError("could not derive a directory from the clone URL; specify DIR")
    return (Path(projects_root).expanduser() / leaf).resolve()


def checked_out_branch(path):
    ref = git(path, "symbolic-ref", "--quiet", "HEAD", clone_step="branch lookup")
    return ref.removeprefix("refs/heads/")


def clone(url, destination, layout, branch, rollback):
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise ValueError("clone destination must be absent or an empty directory")
    if branch is not None:
        git(Path.cwd(), "check-ref-format", "refs/heads/" + branch, clone_step="branch validation")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Stage transport operations so a failed clone or fetch leaves the destination reusable.
    with TemporaryDirectory(prefix=".cs-clone-", dir=destination.parent) as temp:
        staged = Path(temp) / "project"
        if layout == "sibling":
            options = ["--branch", branch] if branch is not None else []
            git(Path.cwd(), "clone", *options, "--", url, str(staged), clone_step="clone")
            branch = checked_out_branch(staged)
            git(staged, "show-ref", "--verify", "refs/heads/" + branch, clone_step="branch lookup")
            staged.rename(destination)
            rollback.callback(shutil.rmtree, destination)
            return destination, branch

        staged.mkdir()
        git(Path.cwd(), "clone", "--bare", "--", url, str(staged / ".bare"), clone_step="clone")
        (staged / ".git").write_text("gitdir: ./.bare\n", encoding="utf-8")
        git(staged, "config", "remote.origin.fetch", FETCH_REFS, clone_step="fetch setup")
        git(staged, "fetch", "origin", clone_step="fetch")
        if branch is None:
            branch = checked_out_branch(staged)
        git(staged, "show-ref", "--verify", "refs/heads/" + branch, clone_step="branch lookup")
        git(staged, "branch", "--set-upstream-to=refs/remotes/origin/" + branch, "--", branch,
            clone_step="upstream setup")
        staged.rename(destination)
        rollback.callback(shutil.rmtree, destination)

    checkout = destination / branch
    git(destination, "worktree", "add", "--", str(checkout), branch, clone_step="worktree creation")
    return checkout, branch


def primary_checkout(checkout):
    git_dir = Path(git(checkout, "rev-parse", "--absolute-git-dir"))
    common_dir = checkout / git(checkout, "rev-parse", "--git-common-dir")
    return git_dir.resolve() == common_dir.resolve()


def main(args):
    if args.action == "list":
        rows = []
        for name, entry in sorted(read().items()):
            validate_lane_setup(name, entry)
            rows.append(inventory_row(name, entry))
        for row in rows:
            print("{name}\t{path}\t{branch}".format(**row))
        print("Default gate: " + DEFAULT_GATE)
        return 0
    path = repos_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Serialize read-modify-replace so concurrent registrations cannot lose an entry.
    with open(path.with_suffix(".lock"), "a", encoding="utf-8") as lock, ExitStack() as rollback:
        os.chmod(lock.name, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        repos = read()
        if args.action == "remove":
            if args.name not in repos:
                raise ValueError("unknown repo: " + args.name)
            del repos[args.name]
        else:
            if args.clone is None and args.path is None:
                raise ValueError("PATH is required when registering an existing checkout")
            if args.clone is not None:
                layout, projects_root = repo_settings()
                target = clone_destination(args.clone, args.path, projects_root)
            else:
                target = Path(args.path).expanduser().resolve(strict=True)
            name = args.name or target.name
            if not NAME.fullmatch(name):
                raise ValueError("repo name must be 1-63 lowercase letters, digits, '.', '_' or '-', starting with a letter or digit")
            if name in repos:
                validate_lane_setup(name, repos[name])
                raise ValueError("duplicate repo name: " + name)
            for existing_name, entry in repos.items():
                existing = entry if isinstance(entry, str) else entry["path"]
                existing = Path(existing).expanduser().resolve()
                if existing == target or (args.clone is not None and layout == "project"
                                          and target in existing.parents):
                    validate_lane_setup(existing_name, entry)
                    raise ValueError("duplicate repo path: " + str(existing))
            if args.clone is not None:
                checkout, branch = clone(args.clone, target, layout, args.branch, rollback)
            else:
                checkout = target
                top = Path(git(checkout, "rev-parse", "--show-toplevel")).resolve()
                if checkout != top:
                    raise ValueError("PATH must be the git repository's root: " + str(top))
                branch = args.branch or git(checkout, "symbolic-ref", "--quiet", "--short", "HEAD")
                git(checkout, "show-ref", "--verify", "refs/heads/" + branch)
                warn_siblings = False
                if primary_checkout(checkout):
                    with suppress(OSError, ValueError):
                        warn_siblings = repo_settings()[0] == "project"
            repos[name] = {"path": str(checkout), "branch": branch}
            if args.gate is not None:
                repos[name]["gate"] = args.gate
        try:
            write_atomic(path, json.dumps(repos, indent=2) + "\n", mode=0o600)
        except OSError:
            # The directory fsync can fail after repos.json has already been replaced.
            with suppress(OSError, ValueError):
                if read() == repos:
                    rollback.pop_all()
            raise
        rollback.pop_all()
    if args.action == "add":
        if args.clone is None and warn_siblings:
            print("Warning: this checkout's lanes will be siblings of the checkout. "
                  f"To switch layouts, preserve any local work, unregister with 'cs repo remove {name}', "
                  f"then run: cs repo add --clone URL NEW_DIR --name {name} --branch {shlex.quote(branch)}",
                  file=sys.stderr)
        print("Registered %s (%s)" % (name, branch))
        print("Gate: " + (args.gate if args.gate is not None else DEFAULT_GATE))
    else:
        print("Removed " + args.name)
    return 0
