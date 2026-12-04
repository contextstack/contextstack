"""Private staging with a directory lock and a sweep of stale entries."""
import fcntl
import os
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


def _open(path):
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _report(owner, path, error):
    if owner:
        print(f"{owner}: cannot clean up staging {path}: {error}", file=sys.stderr)


def sweep_staging(parent, prefix, *, owner=None):
    cutoff = time.time() - 24 * 60 * 60
    for path in parent.glob(prefix + "*"):
        try:
            fd = _open(path)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # Read the timestamp under the lock so the age check uses current state.
                info = os.fstat(fd)
                if info.st_mtime < cutoff and os.path.samestat(info, path.lstat()):
                    shutil.rmtree(path)
            finally:
                os.close(fd)
        except (FileNotFoundError, BlockingIOError, NotADirectoryError):
            continue
        except OSError as error:
            _report(owner, path, error)


@contextmanager
def locked_staging(parent, prefix, *, owner=None):
    path = Path(tempfile.mkdtemp(dir=parent, prefix=prefix))
    fd = None
    try:
        fd = _open(path)
        fcntl.flock(fd, fcntl.LOCK_EX)
        # Children that use the staging tree inherit the lock across a parent SIGKILL.
        yield path, fd
    finally:
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            pass
        except OSError as error:
            _report(owner, path, error)
        finally:
            if fd is not None:
                os.close(fd)
