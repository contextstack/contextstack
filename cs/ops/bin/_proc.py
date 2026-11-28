"""Read-only process inspection without `ps`, which is setuid on macOS and cannot run sandboxed.

macOS asks libproc and sysctl; Linux reads /proc. A process that is gone, exited but unreaped,
or not visible to this user is None. Only a broken probe (libproc missing, enumeration refused)
raises. Signal authority stays with `_job_identity`: nothing here is a birth identity to kill by.
"""
import ctypes
from functools import lru_cache
import os
import struct
import sys
from pathlib import Path

LIBPROC = "/usr/lib/libproc.dylib"
_BSDINFO, _BSDINFO_SIZE = 3, 136  # PROC_PIDTBSDINFO, struct proc_bsdinfo
_TASKINFO, _TASKINFO_SIZE = 4, 96  # PROC_PIDTASKINFO, struct proc_taskinfo


@lru_cache(maxsize=1)
def _libproc():
    lib = ctypes.CDLL(LIBPROC, use_errno=True)
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    return lib


def list_pids():
    if sys.platform != "darwin":
        return [int(path.name) for path in Path("/proc").iterdir() if path.name.isdigit()]
    lib = _libproc()
    capacity = 4096
    while True:
        pids = (ctypes.c_int * capacity)()
        count = lib.proc_listallpids(pids, ctypes.sizeof(pids))
        if count <= 0:
            raise OSError(ctypes.get_errno(), "proc_listallpids")
        if count < capacity:
            return [pid for pid in pids[:count] if pid > 0]
        capacity *= 2


def _pidinfo(pid, flavor, size):
    buf = ctypes.create_string_buffer(size)
    return buf.raw if _libproc().proc_pidinfo(pid, flavor, 0, buf, size) == size else None


def _darwin_info(pid):
    bsd = _pidinfo(pid, _BSDINFO, _BSDINFO_SIZE)
    task = bsd and _pidinfo(pid, _TASKINFO, _TASKINFO_SIZE)
    if not task:
        return None
    seconds, micros = struct.unpack_from("=QQ", bsd, 120)
    return {"pid": pid, "ppid": struct.unpack_from("=I", bsd, 16)[0],
            "pgid": struct.unpack_from("=I", bsd, 100)[0],
            "comm": os.fsdecode(bsd[48:64].split(b"\0", 1)[0]),
            "start": seconds * 1_000_000 + micros,
            "rss_bytes": struct.unpack_from("=Q", task, 8)[0]}


def _linux_info(pid):
    try:
        stat = Path("/proc/%d/stat" % pid).read_bytes()
        status = Path("/proc/%d/status" % pid).read_bytes()
        head, tail = stat.rsplit(b")", 1)
        fields = tail.split()
        if fields[0] == b"Z":
            return None
        # Kernel threads have no VmRSS line.
        rss = next((int(line.split()[1]) * 1024 for line in status.splitlines()
                    if line.startswith(b"VmRSS:")), 0)
        return {"pid": pid, "ppid": int(fields[1]), "pgid": int(fields[2]),
                "comm": os.fsdecode(head.split(b"(", 1)[1]),
                "start": int(fields[19]),  # field 22, clock ticks since boot
                "rss_bytes": rss}
    except (OSError, ValueError, IndexError):
        return None


def info(pid):
    """{pid, ppid, pgid, comm, start, rss_bytes}, or None. `start` compares only on one host and boot."""
    if pid <= 0:
        return None
    return _darwin_info(pid) if sys.platform == "darwin" else _linux_info(pid)


def executable(pid):
    """Path of the running image, or None (macOS also loses it once the file is unlinked)."""
    if pid <= 0:
        return None
    if sys.platform != "darwin":
        try:
            return os.readlink("/proc/%d/exe" % pid)
        except OSError:
            return None
    path = ctypes.create_string_buffer(4096)  # PROC_PIDPATHINFO_MAXSIZE
    length = _libproc().proc_pidpath(pid, path, len(path))
    return os.fsdecode(path.value) if length > 0 else None


@lru_cache(maxsize=1)
def _argmax():
    value = ctypes.c_int()
    length = ctypes.c_size_t(ctypes.sizeof(value))
    mib = (ctypes.c_int * 2)(1, 8)  # CTL_KERN, KERN_ARGMAX
    if _libproc().sysctl(mib, 2, ctypes.byref(value), ctypes.byref(length), None, 0):
        raise OSError(ctypes.get_errno(), "KERN_ARGMAX")
    return value.value


def _argv(pid):
    if pid <= 0:
        return []
    if sys.platform != "darwin":
        try:
            raw = Path("/proc/%d/cmdline" % pid).read_bytes()
        except OSError:
            return []
        return raw.removesuffix(b"\0").split(b"\0") if raw else []
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    buf = ctypes.create_string_buffer(_argmax())
    length = ctypes.c_size_t(len(buf))
    # Refusals (gone, zombie, another user's process) arrive as several errnos; all mean unavailable.
    if _libproc().sysctl(mib, 3, buf, ctypes.byref(length), None, 0):
        return []
    raw = buf.raw[:length.value]
    if len(raw) < 4:
        return []
    argc = struct.unpack_from("=i", raw)[0]
    # argc, executable path, NUL padding, then argc NUL-terminated arguments (the environment follows).
    rest = raw[4:].partition(b"\0")[2].lstrip(b"\0")
    parts = rest.split(b"\0")
    return parts[:argc] if 0 < argc < len(parts) else []


def argv0(pid):
    argv = _argv(pid)
    return os.fsdecode(argv[0]) if argv else None


def command(pid):
    """The arguments joined by spaces, as `ps -o command=` shows them, or None."""
    argv = _argv(pid)
    return os.fsdecode(b" ".join(argv)) if argv else None
