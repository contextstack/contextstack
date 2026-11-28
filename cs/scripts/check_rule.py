"""Run one check rule in its own process group under a time limit.

usage: check_rule.py SECONDS EXPIRED_FILE command [argument ...]

Exits with the command's status. On expiry it writes SECONDS to EXPIRED_FILE, kills the group and exits 124.
Not timeout(1): stock macOS has none, and it stops escalating once its direct child exits, leaving group
members that ignore SIGTERM. A descendant that starts its own group or session is outside this limit.
"""
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

GRACE_S = 2.0
REAP_S = 10.0


def signal_group(group, sig):
    try:
        os.killpg(group, sig)
    except ProcessLookupError:
        pass
    except PermissionError as error:  # macOS: also what a group of only zombies answers
        print("check_rule: signalling process group %d: %s" % (group, error), file=sys.stderr, flush=True)


def kill_group(child):
    # The unreaped leader pins the group id, so both signals go out before any wait.
    signal_group(child.pid, signal.SIGTERM)
    time.sleep(GRACE_S)
    signal_group(child.pid, signal.SIGKILL)
    try:
        child.wait(timeout=REAP_S)
    except subprocess.TimeoutExpired:
        print("check_rule: process %d survived SIGKILL" % child.pid, file=sys.stderr, flush=True)


def main(argv):
    if len(argv) < 3:
        raise SystemExit("usage: check_rule.py SECONDS EXPIRED_FILE command [argument ...]")
    seconds, expired, command = float(argv[0]), Path(argv[1]), argv[2:]
    if not math.isfinite(seconds) or seconds <= 0:
        raise SystemExit("check_rule: the time limit must be a finite positive number, not %r" % argv[0])
    child = None

    def stop(signum, _frame):
        # The rule left the caller's process group: pass its cancellation on.
        if child is not None:
            signal_group(child.pid, signal.SIGKILL)
        os._exit(128 + signum)

    for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        if signal.getsignal(signum) != signal.SIG_IGN:  # background jobs ignore SIGINT; keep that
            signal.signal(signum, stop)
    environment = dict(os.environ)
    environment.pop("RULE_TIMEOUT_S", None)  # this rule's override, not its children's
    try:
        # A background group reading the terminal would stop forever, so no stdin.
        child = subprocess.Popen(command, env=environment, stdin=subprocess.DEVNULL, preexec_fn=os.setpgrp)
    except OSError as error:
        raise SystemExit("check_rule: cannot run %s: %s" % (command[0], error))
    try:
        status = child.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        try:
            expired.write_text("%.12g\n" % seconds)
        finally:
            kill_group(child)
        return 124
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
