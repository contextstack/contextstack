"""The sandboxed land check's dependency projects (discovery, or the repo's land_prefetch list) and build steps."""
import json
import os
import re
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

# kind -> (manifest, lockfile)
KINDS = {"npm": ("package.json", "package-lock.json"), "composer": ("composer.json", "composer.lock"),
         "uv": ("pyproject.toml", "uv.lock"), "cargo": ("Cargo.toml", "Cargo.lock")}
NAMES = frozenset(name for pair in KINDS.values() for name in pair)
SKIPPED = frozenset(("node_modules", ".git"))
OUTPUT_LOCKS = {"vendor": "composer.lock", "target": "Cargo.lock", ".venv": "uv.lock"}
PROJECT_CAP = 20
HOST_MODE = "(use land_check: host for this repo)"
# A leading "-" would reach npm as an option.
SCRIPT = re.compile(r"(?!-)[A-Za-z0-9:_-]+")


def refusal(path, reason):
    return RuntimeError("%s: %s; the sandboxed land check pre-fetches registry packages only %s"
                        % (path, reason, HOST_MODE))


def relative_path(path, key):
    """The normalized form of a path inside the repo; ValueError for any other."""
    if (not isinstance(path, str) or not path or "\0" in path or path.startswith(("/", "~"))
            or ".." in PurePosixPath(path).parts):
        raise ValueError("%s path must be relative and inside the repo: %r" % (key, path))
    return str(PurePosixPath(path))


def validate_override(value):
    """The land_prefetch list with normalized paths; ValueError says what is wrong with it."""
    if not isinstance(value, list):
        raise ValueError("land_prefetch must be a list of {kind, path}")
    result = []
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != {"kind", "path"} or entry["kind"] not in tuple(KINDS):
            raise ValueError("land_prefetch entries must be {kind, path} with kind one of %s" % ", ".join(KINDS))
        project = {"kind": entry["kind"], "path": relative_path(entry["path"], "land_prefetch")}
        if project in result:
            raise ValueError("land_prefetch lists %s %s twice" % (project["kind"], project["path"]))
        result.append(project)
    return result


def validate_build(value):
    """The land_build list with normalized paths, in the order given; ValueError says what is wrong with it."""
    if not isinstance(value, list):
        raise ValueError("land_build must be a list of {path, run}")
    result = []
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != {"path", "run"}:
            raise ValueError("land_build entries must be {path, run}")
        run = entry["run"]
        if not isinstance(run, str) or not SCRIPT.fullmatch(run):
            raise ValueError("land_build run must be a bare npm script name ([A-Za-z0-9:_-]+): %r" % (run,))
        step = {"path": relative_path(entry["path"], "land_build"), "run": run}
        if step in result:
            raise ValueError("land_build lists %s %s twice" % (step["path"], step["run"]))
        result.append(step)
    return result


def check_build(worktree, steps, found):
    """Refuse a step whose path is not an npm project among `found` with its files in the checkout."""
    worktree = Path(worktree).resolve()
    covered = {project["path"] for project in found if project["kind"] == "npm"}
    for step in steps:
        directory = worktree / step["path"]
        if (step["path"] not in covered or directory.resolve() != directory
                or any((directory / name).is_symlink() or not (directory / name).is_file() for name in KINDS["npm"])):
            raise ValueError("%s: land_build path is not an npm project the pre-fetch covers (discovered, or listed "
                             "in land_prefetch)" % step["path"])


def build_steps(worktree, found, configured=None):
    """Validate the configured build steps for this checkout."""
    if configured is None:
        return []
    steps = validate_build(configured)
    check_build(worktree, steps, found)
    return steps


def projects(worktree, override=None, env=None):
    """Sorted [{kind, path}]: the override when the repo has one (even empty), else what discovery finds."""
    found = discover(worktree, env) if override is None else validate_override(override)
    return sorted(found, key=lambda project: (project["path"], project["kind"]))


def ignored(worktree, paths, env):
    """The members of `paths` Git ignores. Fails closed when Git cannot say."""
    if not paths:
        return set()
    # "./" keeps a name that starts with ":" from being read as pathspec magic.
    done = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(worktree), "check-ignore", "-z", "--stdin"],
                          input=b"".join(os.fsencode("./" + path) + b"\0" for path in paths),
                          capture_output=True, env=env, timeout=60)
    if done.returncode not in (0, 1):
        raise RuntimeError("git check-ignore failed during dependency discovery: %s"
                           % done.stderr.decode(errors="replace").strip())
    return {os.fsdecode(item)[2:] for item in done.stdout.split(b"\0") if item}


def discover(worktree, env=None):
    """Projects in the checkout. Symlinks are never followed; ignored and installed folders are skipped."""
    if env is None:
        env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    worktree = Path(worktree)
    found, level = [], [""]
    while level:
        directories, files = [], {}
        for relative in level:
            with os.scandir(worktree / relative) as scan:
                entries = list(scan)
            # Another repository's checkout is not part of this repository's tree.
            if relative and any(entry.name == ".git" for entry in entries):
                continue
            for entry in entries:
                child = "%s/%s" % (relative, entry.name) if relative else entry.name
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in SKIPPED:
                        directories.append(child)
                elif entry.name in NAMES:
                    files.setdefault(relative, {})[entry.name] = (child, entry.is_symlink())
        skip = ignored(worktree, [*directories, *(child for names in files.values() for child, _ in names.values())],
                       env)
        for relative, names in files.items():
            names = {name: link for name, (child, link) in names.items() if child not in skip}
            path = relative or "."
            for kind, (manifest, lock) in KINDS.items():
                # A root Cargo.toml without its lock is kept, so the fetch refuses it.
                if manifest not in names or (lock not in names and not (kind == "cargo" and not relative)):
                    continue
                for name in (manifest, lock):
                    if names.get(name):
                        raise RuntimeError("%s: %s is a symlink; the sandboxed land check reads regular dependency "
                                           "files only %s" % (path, name, HOST_MODE))
                found.append({"kind": kind, "path": path})
        level = []
        for child in directories:
            parent, _, name = child.rpartition("/")
            lock = files.get(parent, {}).get(OUTPUT_LOCKS.get(name))
            if child not in skip and not (lock and not lock[1] and lock[0] not in skip):
                level.append(child)
    found = without_cargo_members(worktree, found)
    if len(found) > PROJECT_CAP:
        raise RuntimeError("found %d dependency projects and the sandboxed land check pre-fetches at most %d: list "
                           "the ones the check needs in land_prefetch for this repo, or use land_check: host"
                           % (len(found), PROJECT_CAP))
    return found


def without_cargo_members(worktree, found):
    """Drop Cargo projects that an enclosing workspace already covers."""
    cargo = [PurePosixPath(project["path"]) for project in found if project["kind"] == "cargo"]
    if len(cargo) < 2:
        return found
    import tomllib

    workspaces = {}
    for path in cargo:
        try:
            workspaces[path] = tomllib.loads((worktree / path / "Cargo.toml").read_text()).get("workspace")
        except ValueError:
            raise RuntimeError("%s: Cargo.toml is not valid TOML %s" % (path, HOST_MODE)) from None

    def matches(relative, patterns, *, prefix=False):
        for pattern in patterns:
            parts = PurePosixPath(pattern).parts
            head = relative.parts[:len(parts)] if prefix else relative.parts
            if len(head) == len(parts) and all(map(fnmatchcase, head, parts)):
                return True
        return False

    def member(path):
        if workspaces[path] is not None:
            return False
        for root in cargo:
            workspace = workspaces[root]
            if root != path and workspace is not None and path.is_relative_to(root):
                relative = path.relative_to(root)
                if (matches(relative, workspace.get("members", []))
                        and not matches(relative, workspace.get("exclude", []), prefix=True)):
                    return True
        return False

    return [project for project in found
            if project["kind"] != "cargo" or not member(PurePosixPath(project["path"]))]


def describe(found):
    return ", ".join("%s %s" % (project["kind"], project["path"]) for project in found) or "none"


def cargo_toml(path, relative):
    import tomllib

    if path.is_symlink() or not path.is_file():
        raise refusal(relative, "Cargo workspace requires a regular %s" % path.name)
    try:
        return tomllib.loads(path.read_text())
    except (OSError, ValueError):
        raise refusal(relative, "%s could not be read as TOML" % path.name) from None


def cargo_local_path(project, directory, value, relative, label):
    path = Path(value)
    if path.is_absolute():
        raise refusal(relative, label + " uses an absolute path")
    for part in path.parts:
        directory = directory.parent if part == ".." else directory / part
        if not directory.is_relative_to(project):
            raise refusal(relative, label + " uses a path outside the project")
        if directory.is_symlink():
            raise refusal(relative, label + " uses a symlink")
    return directory


def cargo_descendants(project, path, relative, label):
    for root, directories, _ in os.walk(path):
        root = Path(root)
        for name in directories:
            cargo_local_path(project, root, name, relative, label)
        yield root


def cargo_workspace_paths(project, patterns, relative, label):
    expanded = []
    for pattern in patterns:
        cargo_local_path(project, project, pattern, relative, label)
        paths = [project]
        for part in Path(pattern).parts:
            if part == "..":
                raise refusal(relative, label + " uses an unsupported path pattern")
            if part == "**":
                paths = [root for path in paths for root in cargo_descendants(project, path, relative, label)]
            else:
                paths = [cargo_local_path(project, parent, match.name, relative, label)
                         for parent in paths for match in parent.glob(part) if match.is_symlink() or match.is_dir()]
        expanded.extend(paths)
    return expanded


def cargo_table(data, key, relative):
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise refusal(relative, 'Cargo.toml "%s" must be a table' % key)
    return value


def cargo_dependency_specs(data, relative):
    targets = cargo_table(data, "target", relative)
    for table in (data, *(cargo_table(targets, key, relative) for key in targets),
                  cargo_table(data, "workspace", relative)):
        for key in ("dependencies", "dev-dependencies", "build-dependencies", "dev_dependencies", "build_dependencies"):
            yield from cargo_table(table, key, relative).items()
    patches = cargo_table(data, "patch", relative)
    for key in patches:
        yield from cargo_table(patches, key, relative).items()
    yield from cargo_table(data, "replace", relative).items()


def validate_cargo(project, relative):
    """Check Cargo inputs before fetching on the host. Return whether this is an explicit workspace."""
    data = cargo_toml(project / "Cargo.toml", relative)
    workspace = cargo_table(data, "workspace", relative)
    patterns = workspace.get("members", [])
    candidates = cargo_workspace_paths(project, patterns, relative, "Cargo.toml workspace members")
    literal = [project / pattern for pattern in patterns]
    excluded = [cargo_local_path(project, project, path, relative, "Cargo.toml workspace exclude")
                for path in workspace.get("exclude", [])]
    members = {project}
    for member in candidates:
        # Cargo gives literal member entries precedence over excluded directories.
        explicitly_listed = any(member.is_relative_to(path) for path in literal)
        if explicitly_listed or not any(member.is_relative_to(path) for path in excluded):
            members.add(member)
    cargo_workspace_paths(project, workspace.get("default-members", []), relative, "Cargo.toml workspace default-members")

    names = set()
    for directory in sorted(members):
        # Cargo may look for a workspace in intermediate ancestor manifests.
        parent = directory
        while parent != project:
            parent = parent.parent
            if (parent / "Cargo.toml").is_symlink():
                raise refusal(relative, "Cargo workspace ancestor manifest uses a symlink")
        manifest = data if directory == project else cargo_toml(directory / "Cargo.toml", relative)
        package = cargo_table(manifest, "package", relative)
        name = package.get("name")
        if name:
            names.add(name)
        if "workspace" in package:
            label = 'Cargo.toml package "%s" workspace' % name
            if cargo_local_path(project, directory, package["workspace"], relative, label) != project:
                raise refusal(relative, label + " does not refer to the project workspace")
        if cargo_table(manifest, "patch", relative).keys() - {"crates-io"}:
            raise refusal(relative, 'Cargo.toml package "%s" patches a non-default registry or Git source' % name)
        for name, spec in cargo_dependency_specs(manifest, relative):
            if not isinstance(spec, dict):
                continue
            label = 'Cargo.toml dependency "%s"' % name
            if {"git", "registry", "registry-index"} & spec.keys():
                raise refusal(relative, label + " uses a non-default registry or Git source")
            if "path" in spec and cargo_local_path(project, directory, spec["path"], relative, label) not in members:
                raise refusal(relative, label + " uses a path outside the workspace members")

    for package in cargo_toml(project / "Cargo.lock", relative).get("package", []):
        name, source = package.get("name"), package.get("source")
        label = 'Cargo.lock package "%s"' % name
        if source is None:
            if name not in names:
                raise refusal(relative, label + " has no registry source and is not a workspace member")
        elif source != "registry+https://github.com/rust-lang/crates.io-index":
            raise refusal(relative, label + " is not from crates.io")
        elif not re.fullmatch(r"[a-fA-F0-9]{64}", str(package.get("checksum", ""))):
            raise refusal(relative, label + " is missing a valid registry checksum")
    return "workspace" in data
