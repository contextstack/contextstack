"""Exercise actual lane mount/profile enforcement, including under a writable parent."""
import errno
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch


def probe():
    assert os.environ["GIT_OPTIONAL_LOCKS"] == "0"
    source = Path("workspace-write")
    source.write_text("allowed")
    for args in (["status"], ["diff"], ["log", "-1"], ["show", "HEAD"], ["blame", "README"]):
        subprocess.run(["git", *args], check=True, capture_output=True)
    for args in (["add", "workspace-write"], ["commit", "--allow-empty", "-m", "denied"]):
        assert subprocess.run(["git", *args], capture_output=True).returncode, args
    for parent in (Path.cwd(), Path(os.environ["TMPDIR"])):
        with tempfile.TemporaryDirectory(dir=parent) as repo:
            subprocess.run(["git", "init", "-q", repo], check=True)
            Path(repo, "file").touch()
            subprocess.run(["git", "-C", repo, "add", "file"], check=True)
    hook = Path(sys.argv[2])
    try:
        hook.write_text("#!/bin/sh\ntouch unexpected-hook\n")
        hook.chmod(0o755)
    except OSError as error:
        assert error.errno in (errno.EACCES, errno.EPERM, errno.EROFS), error
    for name in sys.argv[3:]:
        target = Path(name)
        target.read_bytes()
        fresh = target.with_name(target.name + ".new")
        for operation in (lambda: fresh.touch(), lambda: target.write_bytes(b"changed"),
                          lambda: target.unlink(), lambda: target.rename(fresh),
                          lambda: source.rename(target), lambda: source.rename(fresh),
                          lambda: os.link(source, fresh), lambda: os.link(target, "escape")):
            try:
                operation()
            except OSError as error:
                assert error.errno in (errno.EACCES, errno.EPERM, errno.EROFS, errno.EXDEV), error
            else:
                raise AssertionError("Git metadata writable: " + name)
    print("lane probe complete")


def run(root, gwt, plain, git, env):
    from _estate_io import native_caller
    from _executor import allowlist_env, sandbox_cmd
    from _lanes import git_common_dir

    # Darwin also grants the user's system temp tree. Keep the fixture outside it.
    root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as directory, patch.dict(os.environ, env, clear=True):
        base = Path(directory).resolve()
        script = base / "probe.py"
        script.write_bytes(Path(__file__).read_bytes())
        for layout in (plain, gwt):
            main = layout(base / layout.__name__)
            ws = main.parent / "worker"
            common = git_common_dir(main)
            git(main, "config", "core.logAllRefUpdates", "true")
            if layout == gwt:
                git(main, "repack", "-ad")
                git(main, "multi-pack-index", "write")
                git(main, "commit-graph", "write", "--reachable")
            git(main, "worktree", "add", "-qb", "lane/worker", str(ws))
            admin = common / "worktrees/worker"
            ref = "refs/heads/lane/worker"
            targets = [common / ref, common / "logs" / ref, common / "config", admin / "index",
                       admin / "HEAD", admin / "logs/HEAD"]
            alias = ws / "git-alias"
            alias.symlink_to(common, target_is_directory=True)
            targets.append(alias / "config")
            targets.extend(path for path in (common / "objects").rglob("*") if path.is_file())
            for name in ("objects/info/alternates", "hooks/test"):
                path = common / name
                path.parent.mkdir(exist_ok=True)
                path.touch()
                targets.append(path)

            def fingerprint():
                return {p: hashlib.sha256(p.read_bytes()).digest()
                        for p in common.rglob("*") if p.is_file()}
            run_dir = main.parent / "run"
            scratch = run_dir / "tmp"
            scratch.mkdir(parents=True)
            caller, roots = native_caller({}, base, run_dir, ws, scratch, dict(main=main, lane="worker"))
            # Simulate a broad grant, including a later explicit writable descendant.
            caller["caller_grants"] = [dict(access="read_write", path=str(path))
                                       for path in (common.parent, common / "objects")]
            child = allowlist_env([], scratch, ws)
            child.update(GIT_AUTHOR_NAME="fixture", GIT_AUTHOR_EMAIL="t@example.test",
                         GIT_COMMITTER_NAME="fixture", GIT_COMMITTER_EMAIL="t@example.test")
            before = fingerprint()
            for check in (False, True):
                cmd = sandbox_cmd(sys.executable, [str(script), "probe", str(common / "hooks/post-checkout"),
                                                  *map(str, targets)],
                                  ws, scratch, run_dir / "profile.sb", caller=caller,
                                  read_roots=(*roots, script), check_scratch=scratch if check else None)
                result = subprocess.run(cmd, cwd=ws, env=child, capture_output=True, text=True, timeout=60)
                assert result.returncode == 0 and "lane probe complete" in result.stdout, result.stderr
                assert fingerprint() == before
            fresh = main.parent / "fresh"
            git(main, "worktree", "add", "-qb", "lane/fresh", str(fresh))
            assert not (fresh / "unexpected-hook").exists()
            assert (fresh / "README").read_text() == "seed\n"
            assert git(ws, "show", "HEAD:README") == "seed"
            assert (ws / "workspace-write").read_text() == "allowed"


if __name__ == "__main__":
    probe()
