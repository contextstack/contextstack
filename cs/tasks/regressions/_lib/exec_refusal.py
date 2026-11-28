"""When may a regression accept exec's fail-closed refusal in place of a command's own result?

Only when this process cannot apply a sandbox at all (it already runs inside one), established here
independently of exec. On an unconfined host this is False, so a refusal there stays a failure.
"""
import functools
import shutil
import subprocess
import sys

REFUSAL = ("exec sandbox unavailable: outer sandbox is broader than the workspace "
           "and nested confinement is refused")


@functools.lru_cache(maxsize=None)
def cannot_nest():
    if sys.platform == "darwin":
        argv = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"]
    else:
        argv = [shutil.which("bwrap") or "bwrap", "--ro-bind", "/", "/", "/usr/bin/true"]
    try:
        return subprocess.run(argv, capture_output=True, timeout=10).returncode != 0
    except (OSError, subprocess.SubprocessError):
        return True
