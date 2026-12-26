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

`scratchpad_dir` is cleaned once ("." and extra or trailing "/" removed) and only
that copy is used. A scratchpad it names through a
link is not touched, since that would change a folder the link chose.

Separately, a sweep asks the system once, before it deletes anything, which
folder `scratchpad_dir` opens, links and ".." followed, and deletes neither that
folder nor anything that holds it. Skipping a delete is always safe, so this
check can afford to follow links; other sessions judge that scratchpad by its
file times.

A sweep deletes only directories named `scratchpad`, owned by this user, exactly
two directories below the temp directory. Every folder from the temp directory
down must be a real directory: no symlink is followed at any level, by the
sweep, the heartbeat or --clear. Links above the temp directory, such as macOS's
/tmp, are the system's and are allowed. A path containing ".." is refused: read
as text it can name a different folder from the one the system would open.

Nothing is deleted on another volume. A tree that holds a mount point, such as
an attached disk image, loses none of its files, to the sweep or to --clear:
deleting a tree does not stop at a mount point by itself. Looking for one can
leave a folder that its owner could not open readable, and nothing else changed.

What cannot be examined is not deleted. A tree is also left alone whole when a
folder in it cannot be opened, or looks locked and its permissions cannot be
changed, or when it is nested deeper than the process may hold folders open at
once (or, before Python 3.12, deeper than its recursion limit). Nothing reports
such a tree: it stays until the folder is dealt with.

Two cases end with part of an examined tree left behind, as any file that
cannot be deleted does. A folder that can be listed but not entered, and holds
no folder of its own, keeps its files. Before Python 3.12, a tree within a level
or two of the recursion limit can pass the check and then stop the delete.

An idle scratchpad is first renamed to `scratchpad.swept.<time>` and then
deleted. Its session, if it wakes, finds the scratchpad gone and not half
deleted, and a sweep that is killed part way, as happens to a background hook
when a headless run ends, is finished by the next one. A file that cannot be
deleted stays under that name and is tried again by every sweep; it does not
hold up the session's later scratchpads.

As a command, for a person or an agent:

    sweep-scratch.py --dry-run         list what a sweep would delete
    sweep-scratch.py --clear PATH...   delete PATH, only if it is inside a scratchpad

--clear is how an agent deletes the clones and build output it left in its
scratchpad. It refuses any path that is not strictly inside a scratchpad, so it
is safe to run without the confirmation that `rm -rf` needs. It cannot tell
whose scratchpad a path is in: deleting only your own is the caller's job.

As a hook it is fail-open like the others: on any error the scratchpad stays for
the next sweep, and nothing is reported to the session.
"""
import os
import re
import shutil
import stat
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from _hookio import EMPTY, read_payload  # noqa: E402

MAX_IDLE_HOURS = 24

# An idle scratchpad is renamed to this plus ".<time>", in its session folder,
# before it is deleted. Only these exact names count as a sweep's leftovers.
SWEPT = "scratchpad.swept"
_LEFTOVER = re.compile(re.escape(SWEPT) + r"(\.\d+)?")

# shutil.rmtree's error-handler argument was renamed in Python 3.12.
_ON_ERROR = "onexc" if sys.version_info >= (3, 12) else "onerror"


def temp_root() -> str:
    """Claude Code's temp directory, located the way its documentation says."""
    base = os.environ.get("CLAUDE_CODE_TMPDIR")
    if not base:
        base = "/private/tmp" if sys.platform == "darwin" else os.environ.get("TMPDIR") or "/tmp"
    return os.path.join(base, "claude-%d" % os.getuid())


def is_own_dir(path: str, device=None) -> bool:
    """True for a real directory, not a link to one, that this user owns. With
    `device`, it must also be on that volume, so not a mount point."""
    try:
        info = os.lstat(path)
    except (OSError, ValueError):  # ValueError: a NUL or unencodable character
        return False
    return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and device in (None, info.st_dev))


def one_volume(top: str, device: int, unlock: bool) -> bool:
    """True when the directory `top` and every directory below it are on
    `device`, so that no volume is mounted anywhere inside. Links are not
    followed. Checked before a tree is deleted.

    The walk goes by directory descriptor, so a path too long to name is no
    obstacle. With `unlock`, a directory its owner cannot list or enter is
    opened up on the way, as deleting it needs anyway, and the answer is False
    if anything at all could not be examined: whether a delete could still get
    in there is not something to reason about.

    Without `unlock`, for a dry run, the walk changes nothing and passes over
    what it cannot open, so it can say True of a tree that a sweep then leaves.
    """
    def walkable(name: str, dir_fd=None) -> bool:
        """True for a directory to walk into. LookupError if it is off-volume."""
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except PermissionError:
            if unlock:
                raise
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False            # a link, even one to a folder: not followed
        if info.st_dev != device:
            raise LookupError(name)
        if unlock and info.st_mode & 0o500 != 0o500:
            os.chmod(name, 0o700, dir_fd=dir_fd)
        return True

    failed = []
    try:
        if not stat.S_ISDIR(os.lstat(top).st_mode):
            return False
        walkable(top)
        # os.fwalk lists links to folders too, and would open one to find out
        # that it is a link: only the names left in dirnames are entered.
        for _, dirnames, _, here in os.fwalk(top, onerror=failed.append):
            dirnames[:] = [name for name in dirnames if walkable(name, here)]
    except PermissionError:
        return not unlock
    except (OSError, LookupError, RecursionError):
        return False
    # os.fwalk reports a directory it could not open and carries on without it.
    return all(not unlock and isinstance(err, PermissionError) for err in failed)


def subdirs(path: str) -> list:
    """The real directories directly inside path. Links are left out."""
    try:
        with os.scandir(path) as entries:
            return sorted(e.path for e in entries if e.is_dir(follow_symlinks=False))
    except OSError:
        return []


def locate(path: str, root: str):
    """Where path sits below the temp directory `root`, as a list of names:
    [project, session, "scratchpad", ...]. None unless path is a scratchpad or
    inside one, and every folder from root down to path's parent is a real
    directory this user owns, on root's volume. path itself is not examined and
    may be a link.

    Nothing is resolved with realpath, which would follow a link and then accept
    wherever it led. The root is found among path's own leading folders by
    identity, so /tmp and /private/tmp spellings both work. A path with ".." in
    it is refused, since abspath drops "link/.." without asking where link leads.
    """
    try:
        if os.pardir in path.split(os.sep) or not is_own_dir(root):
            return None
        root_info = os.lstat(root)
        names = os.path.abspath(path).split(os.sep)
        for i in range(1, len(names)):
            here = os.sep.join(names[:i]) or os.sep
            if os.path.samestat(os.lstat(here), root_info):
                break
        else:
            return None
    except (OSError, ValueError):
        return None
    below = names[i:]
    if len(below) < 3 or below[2] != "scratchpad":
        return None
    for name in below[:-1]:
        here = os.path.join(here, name)
        if not is_own_dir(here, root_info.st_dev):
            return None
    return below


def last_activity(scratchpad: str) -> float:
    """Newest mtime of the scratchpad and its direct children. The folder's own
    time is read last, so a heartbeat that lands during the scan still counts."""
    with os.scandir(scratchpad) as entries:
        newest = max((e.stat(follow_symlinks=False).st_mtime for e in entries), default=0.0)
    return max(newest, os.lstat(scratchpad).st_mtime)


def identity(path, follow_symlinks: bool = True):
    """What the system opens for path, as (device, inode). None if nothing."""
    try:
        info = os.stat(path, follow_symlinks=follow_symlinks)
    except (OSError, ValueError):
        return None
    return info.st_dev, info.st_ino


def opened(path: str) -> set:
    """Identities of the folder the system opens for path, links and ".."
    followed, and of every folder above it. A sweep deletes none of them."""
    try:
        here = os.path.realpath(path)
    except (OSError, ValueError):
        return set()
    found = set()
    while True:
        found.add(identity(here))
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    found.discard(None)
    return found


def remove_tree(top: str) -> None:
    """Delete the directory `top`, as far as permissions allow.

    A read-only directory, such as a Go module cache, blocks deleting what it
    holds, and an unreadable one cannot be listed. The handler makes such a
    directory writable and retries the delete; the second pass enters the ones
    the first could not list. Nothing outside `top` is changed.

    The caller checks one_volume(top) first: this does not stop at a mount point.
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


def finish_leftover(swept: str, keep, device: int, dry_run: bool) -> bool:
    """Delete what an earlier sweep renamed and did not finish deleting. True
    if anything was deleted."""
    if identity(swept, follow_symlinks=False) in keep:
        return False
    if not is_own_dir(swept, device) or not one_volume(swept, device, unlock=not dry_run):
        return False
    if dry_run:
        print(" unfinished  %s" % swept)
        return False
    remove_tree(swept)
    return True


def sweep_scratchpad(pad: str, keep, device: int, dry_run: bool) -> bool:
    """Delete the scratchpad if it is idle. True if it was deleted."""
    def idle_hours() -> float:
        return (time.time() - last_activity(pad)) / 3600

    if not is_own_dir(pad, device) or identity(pad, follow_symlinks=False) in keep:
        return False
    hours = idle_hours()
    if hours < MAX_IDLE_HOURS or not one_volume(pad, device, unlock=not dry_run):
        return False
    if dry_run:
        print("%5.0fh idle  %s" % (hours, pad))
        return False
    # Looked at again: the walk above takes a while on a big tree, and the
    # session may have had a turn meanwhile.
    if idle_hours() < MAX_IDLE_HOURS:
        return False
    swept = "%s.%d" % (os.path.join(os.path.dirname(pad), SWEPT), time.time_ns())
    os.rename(pad, swept)
    remove_tree(swept)
    return True


def sweep(keep, dry_run: bool) -> None:
    """`keep` holds the identities of the folders never to delete."""
    root = temp_root()
    if not is_own_dir(root):
        return
    try:
        device = os.lstat(root).st_dev
    except OSError:
        return
    for project in subdirs(root):
        for session in subdirs(project):
            # Leftovers first, each on its own, then the scratchpad.
            jobs = [(finish_leftover, path) for path in subdirs(session)
                    if _LEFTOVER.fullmatch(os.path.basename(path))]
            jobs.append((sweep_scratchpad, os.path.join(session, "scratchpad")))
            deleted = False
            for job, path in jobs:
                try:
                    deleted = job(path, keep, device, dry_run) or deleted
                except Exception:  # pylint: disable=broad-except
                    # Fail open, one folder at a time: whatever went wrong, this
                    # one stays for the next sweep and the rest are still done.
                    continue
            if deleted:
                try:
                    # The desktop layout's s/<id>/ holds nothing else. A CLI
                    # session's folder also holds task output, so this fails
                    # there and it stays.
                    os.rmdir(session)
                except OSError:
                    pass


def clear(paths) -> int:
    """Delete each path that lies strictly inside a scratchpad; refuse the rest."""
    root = temp_root()
    status = 0
    for path in paths:
        below = locate(path, root) if path else None
        if not below or len(below) < 4:
            print("sweep-scratch: not deleting %r: it is not inside a Claude Code scratchpad "
                  "under %s, it contains '..', or a folder on the way to it is a link or a "
                  "mounted volume. Ask the user before deleting it another way."
                  % (path, root), file=sys.stderr)
            status = 1
            continue
        # The target itself may be a link: it is then deleted as a link.
        target = os.path.abspath(path)
        try:
            if is_own_dir(target):
                if not one_volume(target, os.lstat(root).st_dev, unlock=True):
                    print("sweep-scratch: not deleting %s: a volume is mounted inside it, or "
                          "part of it could not be examined. If a volume is mounted there, "
                          "unmount it first." % path, file=sys.stderr)
                    status = 1
                    continue
                remove_tree(target)
            else:
                os.unlink(target)
        except FileNotFoundError:
            continue
        except (OSError, RecursionError) as exc:  # RecursionError: a very deep tree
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
        # A flag after --clear is a mistake, not a path: nothing is deleted.
        if len(args) < 2 or any(arg.startswith("-") for arg in args[1:]):
            sys.exit("usage: sweep-scratch.py --clear PATH...   "
                     "(write a name that starts with '-' as ./-name)")
        sys.exit(clear(args[1:]))
    if args == ["--dry-run"]:
        sweep(frozenset(), dry_run=True)
        return
    if args:
        sys.exit("usage: sweep-scratch.py [--dry-run | --clear PATH...]")

    payload = read_payload(EMPTY)
    named = payload.get("scratchpad_dir")
    if not isinstance(named, str) or not os.path.isabs(named):
        named = None
    # The folders never to delete: whatever the system opens for the path as
    # sent, found now, since the sweep may delete a link the path goes through.
    keep = opened(named) if named else frozenset()
    # The folder to touch: one cleaned spelling, used for the checks and the
    # touch alike. The raw one can reach through a link (a trailing "/") that
    # checks made on a cleaned copy never see.
    own = os.path.abspath(named) if named else None
    if own and is_own_dir(own) and len(locate(named, temp_root()) or ()) == 3:
        try:
            os.utime(own, follow_symlinks=False)
        except (OSError, NotImplementedError):
            pass
    if payload.get("hook_event_name") == "SessionStart":
        sweep(keep, dry_run=False)


if __name__ == "__main__":
    main()
