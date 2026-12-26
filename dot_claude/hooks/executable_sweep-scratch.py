#!/usr/bin/env python3
"""Keep Claude Code scratchpads from filling the disk.

Every session gets a scratchpad under Claude Code's temp directory, at
claude-<uid>/s/<id>/scratchpad (desktop app) or
claude-<uid>/<project>/<session>/scratchpad (CLI). Claude Code deletes one only
along with the session's transcript: after cleanupPeriodDays for a CLI session,
and never for a desktop one. Until then, or until a reboot clears /tmp, the
clones and build output that proof and review runs leave there pile up.

Registered as a background (async) hook on three events:

  SessionStart            delete every scratchpad idle for MAX_IDLE_HOURS
  UserPromptSubmit, Stop  heartbeat only

Every run first touches the session's own scratchpad, named by `scratchpad_dir`
in the payload. That heartbeat is what makes a session in use never look idle,
whether or not it writes to its scratchpad. A scratchpad counts as idle by the
newest mtime of the directory and its direct children, so one written to by a
Claude Code too old to send `scratchpad_dir` is still seen as active.

Only real directories named `scratchpad`, owned by this user, two levels below
the temp directory are deleted. Symlinks are never followed.

    sweep-scratch.py --dry-run

lists what a sweep would delete, and deletes nothing.

Fail-open like the other hooks: on any error the scratchpad stays for the next
sweep, and nothing is reported to the session.
"""
import glob
import os
import shutil
import stat
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from _hookio import EMPTY, read_payload  # noqa: E402

MAX_IDLE_HOURS = 24

# shutil.rmtree's error-handler argument was renamed in Python 3.12.
_ON_ERROR = "onexc" if sys.version_info >= (3, 12) else "onerror"


def temp_root() -> str:
    """Claude Code's temp directory, located the way its documentation says."""
    base = os.environ.get("CLAUDE_CODE_TMPDIR")
    if not base:
        base = "/private/tmp" if sys.platform == "darwin" else os.environ.get("TMPDIR") or "/tmp"
    return os.path.join(base, "claude-%d" % os.getuid())


def last_activity(scratchpad: str) -> float:
    newest = os.lstat(scratchpad).st_mtime
    with os.scandir(scratchpad) as entries:
        for entry in entries:
            newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
    return newest


def idle_scratchpads(root: str, own, now: float):
    """Yield (path, hours idle) for each scratchpad past MAX_IDLE_HOURS, except `own`."""
    pattern = os.path.join(glob.escape(root), "*", "*", "scratchpad")
    for path in sorted(glob.glob(pattern)):
        try:
            info = os.lstat(path)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                continue
            if own and os.path.samefile(path, own):
                continue
            hours = (now - last_activity(path)) / 3600
        except OSError:
            continue
        if hours >= MAX_IDLE_HOURS:
            yield path, hours


def _unlock(func, path, _exc) -> None:
    """rmtree error handler: a read-only directory, such as a Go module cache,
    blocks deleting what it holds. Make it writable and retry the delete once."""
    if func not in (os.unlink, os.rmdir):
        return
    try:
        os.chmod(os.path.dirname(path), 0o700)
        func(path)
    except OSError:
        pass


def remove(scratchpad: str) -> None:
    try:
        shutil.rmtree(scratchpad, **{_ON_ERROR: _unlock})
        # The desktop layout's s/<id>/ holds nothing else. A CLI session's folder
        # also holds task output, so this fails there and the folder stays.
        os.rmdir(os.path.dirname(scratchpad))
    except OSError:
        pass


def main() -> None:
    dry_run = "--dry-run" in sys.argv[1:]
    payload = {} if dry_run else read_payload(EMPTY)

    own = payload.get("scratchpad_dir")
    if not isinstance(own, str) or not os.path.isdir(own):
        own = None
    if own:
        try:
            os.utime(own)
        except OSError:
            pass

    if not dry_run and payload.get("hook_event_name") != "SessionStart":
        return

    for path, hours in idle_scratchpads(temp_root(), own, time.time()):
        if dry_run:
            print("%5.0fh idle  %s" % (hours, path))
        else:
            remove(path)


if __name__ == "__main__":
    main()
