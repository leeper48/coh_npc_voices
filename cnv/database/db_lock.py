"""
A sign that another program is writing to voices.db, so Sidekick holds off.

SQLite lets one program write at a time.  A job run beside Sidekick (a script
that re-records a group's lines, say) puts up the sign while it works:

    from cnv.database import db_lock
    with db_lock.outside_writer("re-recording the Tsoo"):
        ...

While the sign is up Sidekick starts no new line (getting one ready writes to
the database); the lines wait and go on when the sign comes down.  A sign
whose program has ended, or that is very old, is ignored and taken down, so a
job that crashed can't silence Sidekick.
"""
import ctypes
import json
import logging
import os
import time
from contextlib import contextmanager

log = logging.getLogger(__name__)

LOCK_FILE = "voices.db.busy"
# a sign older than this is from a job that never took it down
STALE_SECONDS = 2 * 60 * 60
# time for Sidekick to finish a write it had already started
SETTLE_SECONDS = 2


def _running(pid):
    """Is this process still running?  (Windows.)"""
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    except Exception:
        return True  # can't tell: believe the sign


def held():
    """What the job is doing ("re-recording the Tsoo"), or None when no sign is up."""
    try:
        with open(LOCK_FILE, encoding="utf-8") as handle:
            sign = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return "another program"  # being written this moment
    if not _running(sign.get("pid", 0)) or time.time() - sign.get("since", 0) > STALE_SECONDS:
        log.info("Taking down an old database sign: %s", sign)
        try:
            os.remove(LOCK_FILE)
        except OSError:
            pass
        return None
    return sign.get("reason") or "another program"


@contextmanager
def outside_writer(reason="another program"):
    """Put up the sign for the length of the with block."""
    with open(LOCK_FILE, "w", encoding="utf-8") as handle:
        json.dump({"pid": os.getpid(), "reason": reason, "since": time.time()}, handle)
    try:
        time.sleep(SETTLE_SECONDS)
        yield
    finally:
        try:
            os.remove(LOCK_FILE)
        except OSError:
            pass
