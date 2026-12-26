#!/usr/bin/env python3
"""Keep Claude Code scratchpads from filling the disk.

Every session gets a scratchpad under Claude Code's temp directory, at
claude-<uid>/s/<id>/scratchpad (desktop app) or
claude-<uid>/<project>/<session>/scratchpad (CLI). Claude Code deletes one only
along with the session's transcript: after cleanupPeriodDays for a CLI session,
and never for a desktop one. Until then, or until a reboot clears /tmp, the
clones and build output that proof and review runs leave there pile up.

As a hook, registered in the background (async) on three events:

  SessionStart            delete every scratchpad idle for MAX_IDLE_HOURS
  UserPromptSubmit, Stop  heartbeat only

Every run first touches the session's own scratchpad, named by `scratchpad_dir`
in the payload, so a session that has had a turn within MAX_IDLE_HOURS keeps its
scratchpad whether or not it wrote there. A scratchpad counts as idle by the
newest mtime of the directory and its direct children, which also covers a
Claude Code too old to send `scratchpad_dir`. A session left untouched for
longer, or a single turn that runs longer and writes only deep inside a
subfolder, loses its scratchpad: Claude Code already tells sessions that routine
cleanup may clear it.

A sweep deletes only directories named `scratchpad`, owned by this user, exactly
two real directories below the temp directory. No symlink is followed at any
level, so nothing outside the temp directory is reached.

As a command, for a person or an agent:

    sweep-scratch.py --dry-run         list what a sweep would delete
    sweep-scratch.py --clear PATH...   delete PATH, only if it is inside a scratchpad

--clear is how an agent deletes the clones and build output it left in its
scratchpad. It refuses any path that is not strictly inside a scratchpad, so it
is safe to run without the confirmation that `rm -rf` needs.

As a hook it is fail-open like the others: on any error the scratchpad stays for
the next sweep, and nothing is reported to the session.
"""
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


def is_own_dir(path: str) -> bool:
    """True for a real directory, not a link to one, that this user owns."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()


def subdirs(path: str) -> list:
    """The real directories directly inside path. Links are left out."""
    try:
        with os.scandir(path) as entries:
            return sorted(e.path for e in entries if e.is_dir(follow_symlinks=False))
    except OSError:
        return []


def scratchpad_parts(path: str, root: str):
    """path relative to root as a list, if it is a scratchpad or inside one:
    [project, session, "scratchpad", ...]. None for any other path. Both
    arguments must already have their symlinks resolved."""
    parts = os.path.relpath(path, root).split(os.sep)
    if len(parts) < 3 or parts[0] == os.pardir or parts[2] != "scratchpad":
        return None
    return parts


def last_activity(scratchpad: str) -> float:
    newest = os.lstat(scratchpad).st_mtime
    with os.scandir(scratchpad) as entries:
        for entry in entries:
            newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
    return newest


def idle_scratchpads(root: str, own, now: float):
    """Yield (path, hours idle) for each scratchpad past MAX_IDLE_HOURS, except `own`."""
    if not is_own_dir(root):
        return
    for project in subdirs(root):
        for session in subdirs(project):
            path = os.path.join(session, "scratchpad")
            if not is_own_dir(path):
                continue
            try:
                if own and os.path.samefile(path, own):
                    continue
                hours = (now - last_activity(path)) / 3600
            except OSError:
                continue
            if hours >= MAX_IDLE_HOURS:
                yield path, hours


def remove_tree(top: str) -> None:
    """Delete the directory `top`, as far as permissions allow.

    A read-only directory, such as a Go module cache, blocks deleting what it
    holds, and an unreadable one cannot be listed. The handler makes such a
    directory writable and retries the delete; the second pass enters the ones
    the first could not list. Nothing outside `top` is changed.
    """
    def unlock(func, path, _exc) -> None:
        try:
            if path != top:
                os.chmod(os.path.dirname(path), 0o700)
            if stat.S_ISDIR(os.lstat(path).st_mode):
                os.chmod(path, 0o700)
            if func in (os.unlink, os.rmdir):
                func(path)
        except OSError:
            pass

    for _ in range(2):
        if not is_own_dir(top):
            return
        shutil.rmtree(top, **{_ON_ERROR: unlock})


def sweep(own, dry_run: bool) -> None:
    for path, hours in idle_scratchpads(temp_root(), own, time.time()):
        if dry_run:
            print("%5.0fh idle  %s" % (hours, path))
            continue
        remove_tree(path)
        try:
            # The desktop layout's s/<id>/ holds nothing else. A CLI session's
            # folder also holds task output, so this fails there and it stays.
            os.rmdir(os.path.dirname(path))
        except OSError:
            pass


def clear(paths) -> int:
    """Delete each path that lies strictly inside a scratchpad; refuse the rest."""
    root = os.path.realpath(temp_root())
    status = 0
    for path in paths:
        full = os.path.abspath(path)
        # Resolve links in the folders above the target, never the target itself:
        # a link is deleted as a link.
        target = os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full))
        parts = scratchpad_parts(target, root)
        if not parts or len(parts) < 4 or not is_own_dir(os.path.join(root, *parts[:3])):
            print("sweep-scratch: not deleting %s: it is not inside a Claude Code scratchpad "
                  "under %s. Ask the user before deleting it another way." % (path, root),
                  file=sys.stderr)
            status = 1
            continue
        try:
            if is_own_dir(target):
                remove_tree(target)
            else:
                os.unlink(target)
        except FileNotFoundError:
            continue
        except OSError as exc:
            print("sweep-scratch: could not delete %s: %s" % (path, exc), file=sys.stderr)
            status = 1
            continue
        if os.path.lexists(target):
            print("sweep-scratch: could not delete all of %s: check its permissions" % path,
                  file=sys.stderr)
            status = 1
    return status


def main() -> None:
    args = sys.argv[1:]
    if args[:1] == ["--clear"]:
        if len(args) < 2:
            sys.exit("usage: sweep-scratch.py --clear PATH...")
        sys.exit(clear(args[1:]))
    if args == ["--dry-run"]:
        sweep(None, dry_run=True)
        return
    if args:
        sys.exit("usage: sweep-scratch.py [--dry-run | --clear PATH...]")

    payload = read_payload(EMPTY)
    own = payload.get("scratchpad_dir")
    root = os.path.realpath(temp_root())
    if (not isinstance(own, str) or not is_own_dir(own)
            or len(scratchpad_parts(os.path.realpath(own), root) or ()) != 3):
        own = None
    if own:
        try:
            os.utime(own)
        except OSError:
            pass
    if payload.get("hook_event_name") == "SessionStart":
        sweep(own, dry_run=False)


if __name__ == "__main__":
    main()
