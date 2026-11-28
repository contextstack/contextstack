"""Darwin job boundary: a live, disclaimed responsibility supervisor.

The private SPI is resolved with dlsym (ctypes). Host experiments show identity
survives fork, setsid and exec with an empty environment, including /bin/sleep.
It disappears when the responsible process exits, so that process must drain
its descendants before exiting. Audit sessions and coalitions are inherited
but shared with the launcher; neither supplies per-job ownership authority.
"""
import ctypes
import errno
from functools import lru_cache
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from _job_identity import ProbeRefused, _darwin_lib, _darwin_pids, _pid_identity, _signal_pid

# Longer than the parent's cleanup budget (_job_memory._CLEANUP_DEADLINE_S): the parent reports first.
_SUPERVISOR_CLEANUP_S = 30.0


@lru_cache(maxsize=1)
def _responsibility_api():
    lib = _darwin_lib()
    try:
        query = lib.responsibility_get_pid_responsible_for_pid
        disclaim = lib.responsibility_spawnattrs_setdisclaim
    except AttributeError as error:
        raise RuntimeError("Darwin job responsibility SPI unavailable") from error
    query.argtypes, query.restype = [ctypes.c_int], ctypes.c_int
    disclaim.argtypes, disclaim.restype = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_int], ctypes.c_int
    return query, disclaim


def responsible_pid(pid):
    """A nonpositive result is unknown, never ownership authority; a refusal raises."""
    try:
        query, _ = _responsibility_api()
    except RuntimeError:
        return None
    ctypes.set_errno(0)
    responsible = query(int(pid))
    if responsible > 0:
        return responsible
    error = ctypes.get_errno()
    if error in (errno.EPERM, errno.EACCES):
        raise ProbeRefused("process probe refused: responsibility_get_pid_responsible_for_pid(%d): %s"
                           % (int(pid), os.strerror(error)))
    return None


def prepare(command, env):
    """No preexec_fn: establish the boundary in a trusted fresh interpreter."""
    _responsibility_api()  # refuse unsupported hosts before launching any job
    return [sys.executable, str(Path(__file__).resolve()), "--disclaim", *command], env


def _exec_disclaimed(command):
    """SETEXEC keeps Popen's PID and birth identity while disclaiming inheritance."""
    lib = _darwin_lib()
    _, disclaim = _responsibility_api()
    attr = ctypes.c_void_p()
    def checked(result, operation):
        if result:
            raise OSError(result, operation)
    checked(lib.posix_spawnattr_init(ctypes.byref(attr)), "posix_spawnattr_init")
    try:
        checked(disclaim(ctypes.byref(attr), 1), "responsibility_spawnattrs_setdisclaim")
        # Darwin POSIX_SPAWN_SETEXEC, an exec replacement rather than a new pid.
        checked(lib.posix_spawnattr_setflags(ctypes.byref(attr), 0x0040), "POSIX_SPAWN_SETEXEC")
        argv = [sys.executable, str(Path(__file__).resolve()), "--supervise", *command]
        encoded = [os.fsencode(part) for part in argv]
        environment = [os.fsencode(key) + b"=" + os.fsencode(value) for key, value in os.environ.items()]
        cargv = (ctypes.c_char_p * (len(encoded) + 1))(*encoded, None)
        cenv = (ctypes.c_char_p * (len(environment) + 1))(*environment, None)
        pid = ctypes.c_int()
        checked(lib.posix_spawn(ctypes.byref(pid), encoded[0], None,
                               ctypes.byref(attr), cargv, cenv), "posix_spawn SETEXEC")
        raise RuntimeError("Darwin SETEXEC unexpectedly returned")
    finally:
        lib.posix_spawnattr_destroy(ctypes.byref(attr))


def owned_pids(supervisor_pid, identity, deadline):
    """Query only same-uid pids and revalidate both ends of each kernel match."""
    if identity is None or _pid_identity(supervisor_pid) != identity:
        return {}
    if responsible_pid(supervisor_pid) != supervisor_pid:
        return {}  # SETEXEC may not have run yet; no descendants exist then
    owned = {supervisor_pid: identity}
    for pid in _darwin_pids():
        if time.monotonic() >= deadline:
            raise RuntimeError("Darwin job process cleanup deadline exceeded")
        if pid == supervisor_pid:
            continue
        try:
            birth = _pid_identity(pid)
        except ProbeRefused:
            continue  # a stranger, not a descendant: see _job_identity._candidate_identity
        # Responsibility names a numeric PID. A process created before
        # this instance of the anchor cannot belong to its job.
        if birth is not None and birth[-1] > identity[-1] and responsible_pid(pid) == supervisor_pid:
            if _pid_identity(pid) == birth:
                owned[pid] = birth
    return owned if _pid_identity(supervisor_pid) == identity else {}


def finish(supervisor_pid, identity, deadline):
    """Cancel and assist cleanup without destroying its responsibility anchor."""
    if identity is None or _pid_identity(supervisor_pid) != identity:
        return
    _signal_pid(supervisor_pid, identity, signal.SIGTERM)
    while _pid_identity(supervisor_pid) == identity:
        if time.monotonic() >= deadline:
            raise RuntimeError("Darwin job supervisor cleanup deadline exceeded")
        descendants = owned_pids(supervisor_pid, identity, deadline)
        descendants.pop(supervisor_pid, None)
        for sig in (signal.SIGSTOP, signal.SIGKILL):
            for pid, birth in descendants.items():
                _signal_pid(pid, birth, sig)
        time.sleep(min(0.005, max(0, deadline - time.monotonic())))


def _drain(identity, child_pid, child_identity):
    deadline = time.monotonic() + 2
    # A directly launched program can acquire its own responsibility.
    # Freeze that child before sweeping so its anchor stays live until its
    # descendants are gone, then reap the child itself.
    if child_identity is not None:
        _signal_pid(child_pid, child_identity, signal.SIGSTOP)
    while True:
        descendants = owned_pids(os.getpid(), identity, deadline)
        if child_identity is not None:
            descendants.update(owned_pids(child_pid, child_identity, deadline))
            descendants.pop(child_pid, None)
        descendants.pop(os.getpid(), None)
        if not descendants:
            if child_identity is not None:
                _signal_pid(child_pid, child_identity, signal.SIGKILL)
            return
        for sig in (signal.SIGSTOP, signal.SIGKILL):
            for pid, birth in descendants.items():
                _signal_pid(pid, birth, sig)
        if time.monotonic() >= deadline:
            raise RuntimeError("Darwin job descendants survived cleanup")
        time.sleep(0.005)


def _kill_unreaped(child):
    """Last resort when cleanup cannot be proven: an unreaped child still pins its pid and group."""
    if child.returncode is not None:
        return
    for kill in (lambda: os.killpg(child.pid, signal.SIGKILL), child.kill):
        try:
            kill()
        except OSError:
            pass
    try:
        child.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


def supervise(command):
    if responsible_pid(os.getpid()) != os.getpid():
        raise RuntimeError("Darwin job did not acquire its own responsibility")
    identity = _pid_identity(os.getpid())
    if identity is None:
        raise RuntimeError("Darwin job supervisor birth identity unavailable")
    _darwin_pids()  # never launch a job whose descendants we could not enumerate
    cancelled = False
    def cancel(_sig, _frame):
        nonlocal cancelled
        cancelled = True
    signal.signal(signal.SIGTERM, cancel)
    signal.signal(signal.SIGINT, cancel)
    child = child_identity = None
    signal_error = None
    try:
        # Preserve the CLI/check's own session and process group; responsibility
        # ownership survives setsid and remains anchored in this supervisor.
        child = subprocess.Popen(command, start_new_session=True)
        child_identity = _pid_identity(child.pid)
        # This waits for the job itself, whose time limit belongs to the parent (it sends SIGTERM).
        # poll() is waitpid on our own child, which no profile refuses.
        while child.poll() is None and not cancelled:
            time.sleep(0.01)
        return child.returncode if child.returncode is not None else -signal.SIGTERM
    finally:
        if child is not None:
            # Keep the anchor alive on transient sample failures, up to a deadline.
            # A refused probe is not transient: fail at once.
            deadline = time.monotonic() + _SUPERVISOR_CLEANUP_S
            while True:
                try:
                    # A reaped child can no longer act as a responsibility anchor.
                    live_identity = child_identity if child.poll() is None else None
                    _drain(identity, child.pid, live_identity)
                    child.wait(timeout=max(0, deadline - time.monotonic()))
                    break
                except ProbeRefused as error:
                    _kill_unreaped(child)
                    raise ProbeRefused("job cleanup unverified, descendants may survive: %s" % error) from error
                except Exception as error:
                    # Keep ownership while retrying, but a denied signal must
                    # remain a failure even if a later drain succeeds.
                    if isinstance(error, OSError) and signal_error is None:
                        signal_error = error
                        print(f"job cleanup failed: {error}", file=sys.stderr, flush=True)
                    if time.monotonic() >= deadline:
                        _kill_unreaped(child)
                        raise RuntimeError("Darwin job cleanup deadline exceeded, descendants may survive: %s"
                                           % error) from error
                    time.sleep(0.05)
            if signal_error is not None:
                raise signal_error


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("--disclaim", "--supervise"):
        raise SystemExit("usage: _job_darwin.py --disclaim command ...")
    if sys.argv[1] == "--disclaim":
        _exec_disclaimed(sys.argv[2:])
    code = supervise(sys.argv[2:])
    if code < 0:
        sig = -code
        if sig not in (signal.SIGKILL, signal.SIGSTOP):
            signal.signal(sig, signal.SIG_DFL)
        _signal_pid(os.getpid(), _pid_identity(os.getpid()), sig)
        code = 128 + sig
    raise SystemExit(code)
