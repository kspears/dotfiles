"""Behavior tests for dot_claude/hooks/executable_sweep-scratch.py."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

from hookrun import HOOKS_DIR, run_hook

HOUR = 3600
SCRIPT = os.path.join(HOOKS_DIR, "executable_sweep-scratch.py")

# Runs the hook as __main__ with a few os functions doctored, for what a test
# cannot stage for real:
#   FAKE_MOUNT      this folder is reported as being on another device, as a
#                   mount point is, however it is reached
#   FAKE_BROKEN     lstat of a path starting with this raises an error that is
#                   not an OSError, once the path exists: the RecursionError
#                   that a very deep tree gives an older Python
#   FAKE_HEARTBEAT  this scratchpad is touched when the walk over it starts, as
#                   by its session's heartbeat arriving mid-sweep
#   FAKE_NO_LINKS   opening a symlink raises an error that is not an OSError
#   FAKE_LOCKED     this folder's permission bits read as 000 and chmod of it
#                   is refused, yet it opens: an immutable or foreign folder
#                   that an access-control list still lets this user into
#   FAKE_SEALED     this folder cannot be opened, whatever its bits say
#   FAKE_UNSEEN     a folder of this name cannot even be looked at from the
#                   folder that holds it
DOCTORED = """
import os, runpy, shutil, sys       # shutil first: it picks its delete by what os offers
mount, broken, beat, no_links, locked, sealed, unseen = (os.environ.get("FAKE_" + k) for k in (
    "MOUNT", "BROKEN", "HEARTBEAT", "NO_LINKS", "LOCKED", "SEALED", "UNSEEN"))
real_stat, real_lstat, real_fwalk, real_open, real_chmod = (
    os.stat, os.lstat, os.fwalk, os.open, os.chmod)
def same(info, path):
    return path is not None and os.path.samestat(info, real_lstat(path))
def doctor(info):
    fields = list(info[:10])
    if same(info, mount):
        fields[2] += 1              # st_dev
    if same(info, locked):
        fields[0] &= ~0o777         # st_mode
    return os.stat_result(fields) if fields != list(info[:10]) else info
def stat(path, *args, **kwargs):
    if unseen and path == unseen and kwargs.get("dir_fd") is not None:
        raise PermissionError(13, "doctored: Permission denied", path)
    return doctor(real_stat(path, *args, **kwargs))
def lstat(path, *args, **kwargs):
    if broken and isinstance(path, str) and path.startswith(broken):
        real_lstat(path)            # FileNotFoundError until it exists
        raise RecursionError("doctored")
    return doctor(real_lstat(path, *args, **kwargs))
def fwalk(top, *args, **kwargs):
    if top == beat:
        os.utime(top)
    return real_fwalk(top, *args, **kwargs)
def open_(path, flags, mode=0o777, *, dir_fd=None):
    if no_links and os.path.stat.S_ISLNK(real_lstat(path, dir_fd=dir_fd).st_mode):
        raise RuntimeError("doctored: opened the link %r" % (path,))
    if sealed and same(real_stat(path, dir_fd=dir_fd), sealed):
        raise PermissionError(13, "doctored: Permission denied", path)
    return real_open(path, flags, mode, dir_fd=dir_fd)
def chmod(path, mode, *, dir_fd=None, follow_symlinks=True):
    if same(real_stat(path, dir_fd=dir_fd, follow_symlinks=False), locked):
        raise PermissionError(1, "doctored: Operation not permitted", path)
    return real_chmod(path, mode, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
os.stat, os.lstat, os.fwalk, os.open, os.chmod = stat, lstat, fwalk, open_, chmod
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class ScratchTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = os.path.realpath(self._tmp.name)
        self.root = os.path.join(self.base, "claude-%d" % os.getuid())
        os.makedirs(self.root)
        self.env = {"CLAUDE_CODE_TMPDIR": self.base}

    def tearDown(self):
        # A failed test can leave a read-only tree behind; cleanup needs it writable.
        for dirpath, _, _ in os.walk(self.base):
            os.chmod(dirpath, 0o700)
        self._tmp.cleanup()

    def scratchpad(self, *parts, idle_hours=0.0, files=("clone/big.bin",)) -> str:
        """Create <root>/<parts>/scratchpad holding `files`, last used idle_hours ago."""
        path = os.path.join(self.root, *parts, "scratchpad")
        for rel in files:
            target = os.path.join(path, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w") as fh:
                fh.write("x")
        os.makedirs(path, exist_ok=True)
        self.age(path, idle_hours)
        return path

    def age(self, scratchpad: str, idle_hours: float) -> None:
        """Set the mtimes the hook reads: the scratchpad and its direct children."""
        when = time.time() - idle_hours * HOUR
        for name in os.listdir(scratchpad):
            os.utime(os.path.join(scratchpad, name), (when, when), follow_symlinks=False)
        os.utime(scratchpad, (when, when))

    def cli(self, *args, cwd=None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-B", SCRIPT, *args], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, env={**os.environ, **self.env},
                              cwd=cwd, timeout=30, check=False)

    def doctored(self, *args, payload=None, **fakes) -> subprocess.CompletedProcess:
        """Run the hook (payload) or the command (args) with FAKE_<name> set from `fakes`."""
        env = {**os.environ, **self.env, **{"FAKE_" + k.upper(): v for k, v in fakes.items()}}
        return subprocess.run([sys.executable, "-B", "-c", DOCTORED, SCRIPT, *args],
                              input=json.dumps(payload) if payload else "", capture_output=True,
                              text=True, env=env, timeout=30, check=False)

    def run_event(self, event="SessionStart", own=None):
        payload = {"hook_event_name": event, "session_id": "s", "cwd": self.base}
        if own:
            payload["scratchpad_dir"] = own
        res = run_hook("sweep-scratch.py", payload, env=self.env)
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""))
        return res


class SweepScratchTest(ScratchTestCase):
    def test_idle_desktop_scratchpad_is_removed_with_its_folder(self):
        pad = self.scratchpad("s", "111", idle_hours=25)
        self.run_event()
        self.assertFalse(os.path.exists(os.path.dirname(pad)))
        self.assertTrue(os.path.isdir(os.path.join(self.root, "s")))

    def test_idle_cli_scratchpad_is_removed_and_task_output_stays(self):
        pad = self.scratchpad("-Users-me-proj", "uuid-1", idle_hours=25)
        tasks = os.path.join(os.path.dirname(pad), "tasks")
        os.makedirs(tasks)
        old = time.time() - 100 * HOUR
        os.utime(tasks, (old, old))
        self.run_event()
        self.assertFalse(os.path.exists(pad))
        self.assertTrue(os.path.isdir(tasks))

    def test_recent_scratchpad_is_kept(self):
        pad = self.scratchpad("s", "111", idle_hours=23)
        self.run_event()
        self.assertTrue(os.path.isfile(os.path.join(pad, "clone", "big.bin")))

    def test_old_scratchpad_with_a_recent_child_is_kept(self):
        pad = self.scratchpad("s", "111", idle_hours=72, files=("old.log", "new.log"))
        os.utime(os.path.join(pad, "new.log"))
        self.run_event()
        self.assertTrue(os.path.isfile(os.path.join(pad, "old.log")))

    def test_own_scratchpad_is_kept_and_marked_in_use(self):
        own = self.scratchpad("s", "111", idle_hours=72)
        other = self.scratchpad("s", "222", idle_hours=72)
        self.run_event(own=own)
        self.assertTrue(os.path.isfile(os.path.join(own, "clone", "big.bin")))
        self.assertLess(time.time() - os.stat(own).st_mtime, 60)
        self.assertFalse(os.path.exists(other))

    def test_other_events_only_mark_own_scratchpad(self):
        own = self.scratchpad("s", "111", idle_hours=72)
        other = self.scratchpad("s", "222", idle_hours=72)
        for event in ("Stop", "UserPromptSubmit"):
            self.age(own, 72)
            self.run_event(event, own=own)
            self.assertLess(time.time() - os.stat(own).st_mtime, 60)
            self.assertTrue(os.path.isdir(other))

    def test_heartbeat_protects_a_session_from_another_sessions_sweep(self):
        live = self.scratchpad("s", "111", idle_hours=72)
        self.run_event("Stop", own=live)
        self.run_event("SessionStart", own=self.scratchpad("s", "222"))
        self.assertTrue(os.path.isfile(os.path.join(live, "clone", "big.bin")))

    def test_read_only_tree_is_removed(self):
        pad = self.scratchpad("s", "111", files=("gomod/pkg/a.go",))
        os.chmod(os.path.join(pad, "gomod", "pkg", "a.go"), 0o444)
        os.chmod(os.path.join(pad, "gomod", "pkg"), 0o555)
        os.chmod(os.path.join(pad, "gomod"), 0o555)
        self.age(pad, 25)
        self.run_event()
        self.assertFalse(os.path.exists(pad))

    def test_symlinks_are_not_followed(self):
        outside = os.path.join(self.base, "outside")
        os.makedirs(outside)
        keep = os.path.join(outside, "keep.txt")
        with open(keep, "w") as fh:
            fh.write("x")
        old = time.time() - 72 * HOUR
        os.utime(outside, (old, old))

        # A scratchpad that is itself a link, and a link inside a real one.
        linked = os.path.join(self.root, "s", "333")
        os.makedirs(linked)
        os.symlink(outside, os.path.join(linked, "scratchpad"))
        pad = self.scratchpad("s", "111", files=("a.txt",))
        os.symlink(outside, os.path.join(pad, "link"))
        self.age(pad, 72)

        self.run_event()
        self.assertFalse(os.path.exists(pad))
        self.assertTrue(os.path.islink(os.path.join(linked, "scratchpad")))
        self.assertTrue(os.path.isfile(keep))

    def test_only_scratchpad_folders_at_session_depth_are_swept(self):
        old = time.time() - 72 * HOUR
        others = [
            os.path.join(self.root, "-Users-me-proj", "uuid-1", "tasks"),
            os.path.join(self.root, "scratchpad"),
            os.path.join(self.root, "s", "scratchpad"),
            os.path.join(self.root, "a", "b", "c", "scratchpad"),
        ]
        for path in others:
            os.makedirs(path)
            os.utime(path, (old, old))
        self.run_event()
        for path in others:
            self.assertTrue(os.path.isdir(path), path)

    def test_missing_temp_directory_is_silent(self):
        os.rmdir(self.root)
        self.run_event()

    def test_malformed_payload_deletes_nothing(self):
        pad = self.scratchpad("s", "111", idle_hours=72)
        for payload in ("not json", "[]", ""):
            res = run_hook("sweep-scratch.py", payload, env=self.env)
            self.assertEqual((res.returncode, res.stdout), (0, ""))
        self.assertTrue(os.path.isdir(pad))

    def test_symlinked_parent_folders_are_not_followed(self):
        outside = os.path.join(self.base, "outside")
        pad = os.path.join(outside, "sess", "scratchpad")
        os.makedirs(pad)
        with open(os.path.join(pad, "keep.txt"), "w") as fh:
            fh.write("x")
        self.age(pad, 72)
        os.makedirs(os.path.join(self.root, "s"))
        os.symlink(outside, os.path.join(self.root, "plink"))              # project level
        os.symlink(os.path.join(outside, "sess"), os.path.join(self.root, "s", "9"))  # session level
        self.run_event()
        self.assertTrue(os.path.isfile(os.path.join(pad, "keep.txt")))

    def test_symlinked_temp_directory_is_not_swept(self):
        real = os.path.join(self.base, "elsewhere")
        os.rename(self.root, real)
        os.symlink(real, self.root)
        pad = os.path.join(real, "s", "111", "scratchpad")
        os.makedirs(pad)
        self.age(pad, 72)
        self.run_event()
        self.assertTrue(os.path.isdir(pad))

    def test_dot_named_session_folder_is_swept(self):
        pad = self.scratchpad(".hidden", ".sess", idle_hours=72)
        self.run_event()
        self.assertFalse(os.path.exists(pad))

    def test_unreadable_folder_is_removed_and_nothing_outside_is_changed(self):
        pad = self.scratchpad("s", "111", files=("locked/a.txt",))
        session = os.path.dirname(pad)
        os.chmod(session, 0o755)
        os.chmod(os.path.join(pad, "locked"), 0)
        self.age(pad, 72)
        keep = self.scratchpad("s", "222", idle_hours=1)
        watched = [os.path.dirname(keep), os.path.join(self.root, "s"), self.root]
        for path in watched:
            os.chmod(path, 0o755)
        self.run_event()
        self.assertFalse(os.path.exists(session))
        for path in watched:
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o755, path)

    def test_heartbeat_ignores_a_path_that_is_not_a_scratchpad(self):
        old = time.time() - 72 * HOUR
        elsewhere = os.path.join(self.base, "elsewhere", "scratchpad")
        inside = os.path.join(self.root, "s", "111", "tasks")
        for path in (elsewhere, inside):
            os.makedirs(path)
            os.utime(path, (old, old))
            self.run_event("Stop", own=path)
            self.assertGreater(time.time() - os.stat(path).st_mtime, 71 * HOUR, path)

    def test_heartbeat_does_not_follow_a_linked_temp_directory(self):
        real = os.path.join(self.base, "elsewhere")
        os.rename(self.root, real)
        os.symlink(real, self.root)
        pad = os.path.join(real, "s", "111", "scratchpad")
        os.makedirs(pad)
        self.age(pad, 72)
        self.run_event("Stop", own=os.path.join(self.root, "s", "111", "scratchpad"))
        self.assertGreater(time.time() - os.stat(pad).st_mtime, 71 * HOUR)

    def test_heartbeat_does_not_follow_a_link_named_by_an_unclean_path(self):
        old = time.time() - 72 * HOUR
        outside = os.path.join(self.base, "outside")
        os.makedirs(os.path.join(outside, "sub"))
        # fresh.txt is never aged, so a sweep keeps this scratchpad whatever else happens.
        other = self.scratchpad("s", "222", files=("sub/a.txt", "fresh.txt"))
        # A scratchpad that is a link, to a folder outside and to another session's.
        for name, target in (("333", outside), ("444", other)):
            os.makedirs(os.path.join(self.root, "s", name))
            os.symlink(target, os.path.join(self.root, "s", name, "scratchpad"))
        # A real scratchpad holding links whose ".." leads somewhere else.
        pad = self.scratchpad("s", "111")
        os.symlink(os.path.join(outside, "sub"), os.path.join(pad, "out"))
        os.symlink(os.path.join(other, "sub"), os.path.join(pad, "peer"))
        watched = [outside, os.path.join(outside, "sub"), other, os.path.join(other, "sub")]

        spellings = [os.path.join(self.root, "s", name, "scratchpad") + tail
                     for name in ("333", "444") for tail in ("", "/", "//", "/.", "/./")]
        spellings += [os.path.join(pad, link, "..") + tail
                      for link in ("out", "peer") for tail in ("", "/")]
        for event in ("Stop", "SessionStart"):
            for own in spellings:
                for path in watched:
                    os.utime(path, (old, old))
                self.run_event(event, own=own)
                for path in watched:
                    self.assertGreater(time.time() - os.stat(path).st_mtime, 71 * HOUR,
                                       (event, own, path))
        self.assertTrue(os.path.isfile(os.path.join(other, "sub", "a.txt")))

    def test_unclean_spelling_of_own_scratchpad_still_counts(self):
        for tail in ("/", "/.", "//./"):
            own = self.scratchpad("s", "111", idle_hours=72)
            other = self.scratchpad("s", "222", idle_hours=72)
            self.run_event(own=own + tail)
            self.assertTrue(os.path.isfile(os.path.join(own, "clone", "big.bin")), tail)
            self.assertLess(time.time() - os.stat(own).st_mtime, 60, tail)
            self.assertFalse(os.path.exists(other), tail)

    def test_heartbeat_refuses_a_path_with_dot_dot(self):
        own = self.scratchpad("s", "111", idle_hours=72)
        self.run_event("Stop", own=os.path.join(own, "clone", ".."))
        self.assertGreater(time.time() - os.stat(own).st_mtime, 71 * HOUR)
        self.run_event("SessionStart", own=os.path.join(own, "clone", ".."))
        self.assertTrue(os.path.isdir(own))      # still its own: never swept

    def test_own_scratchpad_named_through_a_link_is_left_alone(self):
        own = self.scratchpad("s", "111", idle_hours=72)
        other = self.scratchpad("s", "222", idle_hours=72)
        os.symlink(os.path.dirname(own), os.path.join(self.root, "s", "alias"))
        self.run_event(own=os.path.join(self.root, "s", "alias", "scratchpad"))
        # Not swept by its own session, and not touched through the link either.
        self.assertTrue(os.path.isfile(os.path.join(own, "clone", "big.bin")))
        self.assertGreater(time.time() - os.stat(own).st_mtime, 71 * HOUR)
        self.assertFalse(os.path.exists(other))

    def test_own_scratchpad_is_the_folder_the_system_opens(self):
        """The sweep keeps what the path resolves to, however it is spelled, even
        when it deletes a link the path goes through."""
        def peer_to_sub(s, t):      # ".." after a link inside another scratchpad
            os.symlink(os.path.join(t, "222", "scratchpad", "sub"),
                       os.path.join(s, "111", "scratchpad", "peer"))
            return os.path.join(s, "111", "scratchpad", "peer", "..")

        def session_link(s, t):     # ".." after a linked session folder
            os.symlink(os.path.join(t, "333"), os.path.join(s, "al"))
            return os.path.join(s, "al", "..", "222", "scratchpad")

        def peer_to_pad(s, t):      # a link the sweep deletes before it gets there
            os.symlink(os.path.join(t, "222", "scratchpad"),
                       os.path.join(s, "111", "scratchpad", "peer"))
            return os.path.join(s, "111", "scratchpad", "peer")

        for n, layout in enumerate((peer_to_sub, session_link, peer_to_pad)):
            s, t = (os.path.join(self.root, "%s%d" % (name, n)) for name in "st")
            first = self.scratchpad("s%d" % n, "111", files=("sub/x",))
            own = self.scratchpad("t%d" % n, "222", files=("sub/x",))
            last = self.scratchpad("t%d" % n, "333", files=("sub/x",))
            named = layout(s, t)
            for pad in (first, own, last):
                self.age(pad, 72)
            self.run_event(own=named)
            self.assertTrue(os.path.isfile(os.path.join(own, "sub", "x")), layout.__name__)
            self.assertGreater(time.time() - os.stat(own).st_mtime, 71 * HOUR, layout.__name__)
            self.assertFalse(os.path.exists(first), layout.__name__)
            self.assertFalse(os.path.exists(last), layout.__name__)

    def test_missing_own_scratchpad_does_not_stop_the_sweep(self):
        idle = self.scratchpad("s", "111", idle_hours=72)
        self.run_event(own=os.path.join(self.root, "s", "gone", "scratchpad"))
        self.assertFalse(os.path.exists(idle))

    def test_unusable_scratchpad_path_in_the_payload_is_silent(self):
        idle = self.scratchpad("s", "111", idle_hours=72)
        for own in ("bad\x00path", "bad\udcffpath", "relative/s/1/scratchpad", "", 5, ["x"], None):
            payload = {"hook_event_name": "SessionStart", "scratchpad_dir": own}
            res = run_hook("sweep-scratch.py", payload, env=self.env)
            self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""), repr(own))
        self.assertFalse(os.path.exists(idle))

    def test_what_a_killed_sweep_left_is_finished_by_the_next(self):
        gone = os.path.join(self.root, "s", "111")
        os.makedirs(os.path.join(gone, "scratchpad.swept", "clone", "src"))
        kept = self.scratchpad("-Users-me-proj", "uuid-1", idle_hours=1)
        os.makedirs(os.path.join(os.path.dirname(kept), "scratchpad.swept", "half"))
        for event in ("Stop", "UserPromptSubmit"):
            self.run_event(event)
            self.assertTrue(os.path.isdir(os.path.join(gone, "scratchpad.swept")))
        self.run_event()
        self.assertFalse(os.path.exists(gone))
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(kept), "scratchpad.swept")))
        self.assertTrue(os.path.isfile(os.path.join(kept, "clone", "big.bin")))

    def test_leftover_and_idle_scratchpad_go_in_one_sweep(self):
        pad = self.scratchpad("s", "111", idle_hours=72)
        os.makedirs(os.path.join(os.path.dirname(pad), "scratchpad.swept", "half"))
        self.run_event()
        self.assertFalse(os.path.exists(os.path.dirname(pad)))

    def test_leftover_that_is_a_link_is_not_followed(self):
        outside = os.path.join(self.base, "outside")
        os.makedirs(os.path.join(outside, "keep"))
        os.makedirs(os.path.join(self.root, "s", "111"))
        link = os.path.join(self.root, "s", "111", "scratchpad.swept")
        os.symlink(outside, link)
        self.run_event()
        self.assertTrue(os.path.islink(link))
        self.assertTrue(os.path.isdir(os.path.join(outside, "keep")))

    def test_session_never_sees_a_half_deleted_scratchpad(self):
        # The rename comes first: with deletion blocked, the scratchpad is whole or absent.
        pad = self.scratchpad("s", "111", files=("locked/a.txt",), idle_hours=72)
        res = self.doctored(payload={"hook_event_name": "SessionStart"},
                            broken=os.path.join(os.path.dirname(pad), "scratchpad.swept"))
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""))
        self.assertFalse(os.path.exists(pad))
        (name,) = os.listdir(os.path.dirname(pad))
        self.assertTrue(name.startswith("scratchpad.swept."), name)
        self.assertTrue(os.path.isfile(os.path.join(os.path.dirname(pad), name, "locked", "a.txt")))
        self.run_event()
        self.assertFalse(os.path.exists(os.path.dirname(pad)))

    def test_leftover_that_cannot_be_deleted_does_not_hold_up_later_scratchpads(self):
        pad = self.scratchpad("s", "111", idle_hours=72)
        stuck = os.path.join(os.path.dirname(pad), "scratchpad.swept.7")
        os.makedirs(os.path.join(stuck, "half"))
        res = self.doctored(payload={"hook_event_name": "SessionStart"}, broken=stuck)
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""))
        self.assertEqual(os.listdir(os.path.dirname(pad)), ["scratchpad.swept.7"])

    def test_only_a_sweeps_own_names_count_as_leftovers(self):
        session = os.path.dirname(self.scratchpad("s", "111", idle_hours=1))
        names = ("scratchpad.swept-notes", "scratchpad.sweptfoo", "scratchpad.swept.old",
                 "scratchpad.swept.1.bak", "xscratchpad.swept")
        for name in names:
            os.makedirs(os.path.join(session, name, "keep"))
        self.run_event()
        self.assertEqual(sorted(os.listdir(session)), sorted(names + ("scratchpad",)))

    def test_one_broken_leftover_does_not_hold_up_the_next(self):
        session = os.path.join(self.root, "s", "111")
        broken, fine = (os.path.join(session, "scratchpad.swept.%d" % n) for n in (1, 2))
        for path in (broken, fine):
            os.makedirs(os.path.join(path, "half"))
        res = self.doctored(payload={"hook_event_name": "SessionStart"}, broken=broken)
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""))
        self.assertEqual(os.listdir(session), ["scratchpad.swept.1"])

    def test_link_to_a_folder_that_cannot_be_opened_is_no_obstacle(self):
        outside = os.path.join(self.base, "outside")
        os.makedirs(os.path.join(outside, "locked", "keep"))
        os.chmod(os.path.join(outside, "locked"), 0)
        pad = self.scratchpad("s", "111")
        os.symlink(os.path.join(outside, "locked"), os.path.join(pad, "clone", "link"))
        self.age(pad, 72)
        self.run_event()
        self.assertFalse(os.path.exists(pad))
        self.assertEqual(os.stat(os.path.join(outside, "locked")).st_mode & 0o777, 0)

    def test_links_to_folders_are_not_opened(self):
        outside = os.path.join(self.base, "outside")
        os.makedirs(os.path.join(outside, "keep"))
        pad = self.scratchpad("s", "111")
        os.symlink(outside, os.path.join(pad, "clone", "link"))
        os.symlink(outside, os.path.join(pad, "toplink"))
        self.age(pad, 72)
        res = self.doctored(payload={"hook_event_name": "SessionStart"}, no_links="1")
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""))
        self.assertFalse(os.path.exists(os.path.dirname(pad)))
        self.assertTrue(os.path.isdir(os.path.join(outside, "keep")))

    def test_tree_with_a_folder_that_cannot_be_examined_is_left_whole(self):
        # What cannot be examined is not deleted: a volume could be mounted in there,
        # and a delete may get into a folder that looks locked.
        pad = self.scratchpad("s", "111", files=("deep/stuck/x.txt", "clone/a.txt"),
                              idle_hours=72)
        stuck = os.path.join(pad, "deep", "stuck")
        other = self.scratchpad("s", "222", idle_hours=72)
        for fake, value in (("locked", stuck), ("sealed", stuck), ("unseen", "stuck")):
            res = self.doctored(payload={"hook_event_name": "SessionStart"}, **{fake: value})
            self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""), fake)
            self.assertEqual(os.listdir(os.path.dirname(pad)), ["scratchpad"], fake)
            self.assertTrue(os.path.isfile(os.path.join(stuck, "x.txt")), fake)
            self.assertTrue(os.path.isfile(os.path.join(pad, "clone", "a.txt")), fake)
        self.assertFalse(os.path.exists(other))
        self.run_event()                    # once it can be examined, the tree goes
        self.assertFalse(os.path.exists(pad))

    def test_unreadable_scratchpad_does_not_hold_up_its_leftover(self):
        pad = self.scratchpad("s", "111", idle_hours=72)
        swept = os.path.join(os.path.dirname(pad), "scratchpad.swept.1")
        os.makedirs(os.path.join(swept, "half"))
        os.chmod(pad, 0)
        self.run_event()
        self.assertFalse(os.path.exists(swept))
        self.assertTrue(os.path.isdir(pad))

    def test_heartbeat_that_lands_during_the_sweep_saves_the_scratchpad(self):
        pad = self.scratchpad("s", "111", idle_hours=72)
        other = self.scratchpad("s", "222", idle_hours=72)
        res = self.doctored(payload={"hook_event_name": "SessionStart"}, heartbeat=pad)
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""))
        self.assertEqual(os.listdir(os.path.dirname(pad)), ["scratchpad"])
        self.assertTrue(os.path.isfile(os.path.join(pad, "clone", "big.bin")))
        self.assertFalse(os.path.exists(other))

    def test_tree_with_a_path_too_long_to_name_is_swept(self):
        pad = self.scratchpad("s", "111")
        here = os.open(pad, os.O_RDONLY)
        try:
            for _ in range(14):                 # 14 x 100 bytes: past any PATH_MAX in use here
                os.mkdir("d" * 100, dir_fd=here)
                deeper = os.open("d" * 100, os.O_RDONLY, dir_fd=here)
                os.close(here)
                here = deeper
        finally:
            os.close(here)
        self.age(pad, 72)
        self.run_event()
        self.assertFalse(os.path.exists(pad))

    def test_folder_the_session_names_inside_a_scratchpad_protects_all_of_it(self):
        pad = self.scratchpad("s", "111", idle_hours=72)
        other = self.scratchpad("s", "222", idle_hours=72)
        alias = os.path.join(self.base, "alias")
        os.symlink(os.path.join(pad, "clone"), alias)
        self.run_event(own=alias)
        self.assertTrue(os.path.isfile(os.path.join(pad, "clone", "big.bin")))
        self.assertFalse(os.path.exists(other))

    def test_deeply_locked_folders_go_in_one_sweep(self):
        pad = self.scratchpad("s", "111", files=("a/b/c/d/x.txt",))
        for rel in ("a/b/c/d", "a/b/c", "a/b", "a"):
            os.chmod(os.path.join(pad, rel), 0)
        self.age(pad, 72)
        self.run_event()
        self.assertFalse(os.path.exists(pad))

    def test_scratchpad_holding_a_mounted_volume_is_left_whole(self):
        pad = self.scratchpad("s", "111", files=("build/out/vol/keep.txt", "clone/a.txt"))
        os.chmod(os.path.join(pad, "build", "out"), 0o555)
        os.chmod(os.path.join(pad, "clone"), 0o555)
        self.age(pad, 72)
        other = self.scratchpad("s", "222", idle_hours=72)
        payload = {"hook_event_name": "SessionStart"}
        for mount in (os.path.join(pad, "build", "out", "vol"), pad):
            res = self.doctored(payload=payload, mount=mount)
            self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""), mount)
            self.assertEqual(os.listdir(os.path.dirname(pad)), ["scratchpad"], mount)
            self.assertTrue(os.path.isfile(os.path.join(pad, "build", "out", "vol", "keep.txt")), mount)
            self.assertTrue(os.path.isfile(os.path.join(pad, "clone", "a.txt")), mount)
            for locked in ("build/out", "clone"):   # a readable folder is not opened up
                self.assertEqual(os.stat(os.path.join(pad, locked)).st_mode & 0o777, 0o555, mount)
        self.assertFalse(os.path.exists(other))
        res = self.doctored("--dry-run", mount=os.path.join(pad, "build", "out", "vol"))
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""))
        self.run_event()                    # and without the mount it is swept as usual
        self.assertFalse(os.path.exists(pad))

    def test_leftover_holding_a_mounted_volume_is_left_whole(self):
        session = os.path.join(self.root, "s", "111")
        vol = os.path.join(session, "scratchpad.swept.3", "build", "vol")
        os.makedirs(vol)
        with open(os.path.join(vol, "keep.txt"), "w") as fh:
            fh.write("x")
        other = self.scratchpad("s", "222", idle_hours=72)
        for mount in (vol, os.path.dirname(os.path.dirname(vol))):
            res = self.doctored(payload={"hook_event_name": "SessionStart"}, mount=mount)
            self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""), mount)
            self.assertTrue(os.path.isfile(os.path.join(vol, "keep.txt")), mount)
        self.assertFalse(os.path.exists(other))
        self.run_event()                    # and without the mount it is finished
        self.assertFalse(os.path.exists(session))

    def test_one_broken_session_does_not_stop_the_sweep(self):
        first = self.scratchpad("s", "111", idle_hours=72)
        last = self.scratchpad("s", "333", idle_hours=72)
        broken = self.scratchpad("s", "222", idle_hours=72)
        res = self.doctored(payload={"hook_event_name": "SessionStart"}, broken=broken)
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""))
        self.assertTrue(os.path.isdir(broken))
        self.assertFalse(os.path.exists(first))
        self.assertFalse(os.path.exists(last))

    def test_dry_run_lists_leftovers_and_changes_nothing(self):
        pad = self.scratchpad("s", "111", files=("locked/a.txt",))
        os.chmod(os.path.join(pad, "locked"), 0)
        os.makedirs(os.path.join(pad, "listed", "sub"))
        os.chmod(os.path.join(pad, "listed"), 0o400)      # can be listed, not entered
        self.age(pad, 30)
        swept = os.path.join(self.root, "s", "222", "scratchpad.swept.1")
        os.makedirs(swept)
        os.chmod(swept, 0)
        res = self.cli("--dry-run")
        self.assertEqual((res.returncode, res.stderr), (0, ""))
        self.assertEqual(res.stdout, "   30h idle  %s\n unfinished  %s\n" % (pad, swept))
        self.assertEqual(os.stat(os.path.join(pad, "locked")).st_mode & 0o777, 0)
        self.assertEqual(os.stat(os.path.join(pad, "listed")).st_mode & 0o777, 0o400)
        self.assertEqual(os.stat(swept).st_mode & 0o777, 0)
        self.run_event()                    # and the real sweep finishes the leftover
        self.assertFalse(os.path.exists(swept))

    def test_dry_run_lists_and_deletes_nothing(self):
        idle = self.scratchpad("s", "111", idle_hours=30)
        fresh = self.scratchpad("s", "222", idle_hours=1)
        res = self.cli("--dry-run")
        self.assertEqual((res.returncode, res.stderr), (0, ""))
        self.assertEqual(res.stdout, "   30h idle  %s\n" % idle)
        self.assertTrue(os.path.isdir(idle))
        self.assertTrue(os.path.isdir(fresh))

    def test_unknown_arguments_delete_nothing(self):
        idle = self.scratchpad("s", "111", idle_hours=30)
        for args in (("--dry-run", "extra"), ("--sweep",), ("--clear",)):
            res = self.cli(*args)
            self.assertNotEqual(res.returncode, 0, args)
            self.assertIn("usage:", res.stderr)
        self.assertTrue(os.path.isdir(idle))


class ClearTest(ScratchTestCase):
    """`--clear PATH...`: how an agent deletes what it left in a scratchpad."""

    def setUp(self):
        super().setUp()
        self.pad = self.scratchpad("s", "111", files=("clone/src/a.go", "evidence.log", "one.txt"))

    def assertCleared(self, res):
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""))

    def assertRefused(self, res):
        self.assertEqual((res.returncode, res.stdout), (1, ""))
        self.assertIn("not inside a Claude Code scratchpad", res.stderr)

    def test_folder_and_file_inside_a_scratchpad_are_deleted(self):
        clone, one = os.path.join(self.pad, "clone"), os.path.join(self.pad, "one.txt")
        self.assertCleared(self.cli("--clear", clone, one))
        self.assertEqual(os.listdir(self.pad), ["evidence.log"])

    def test_relative_path_and_cli_layout(self):
        pad = self.scratchpad("-Users-me-proj", "uuid-1", files=("a b/[x]/f",))
        self.assertCleared(self.cli("--clear", "a b", cwd=pad))
        self.assertEqual(os.listdir(pad), [])

    def test_read_only_and_unreadable_trees_are_deleted(self):
        clone = os.path.join(self.pad, "clone")
        os.makedirs(os.path.join(clone, "locked", "deep"))
        os.chmod(os.path.join(clone, "locked"), 0)
        os.chmod(os.path.join(clone, "src", "a.go"), 0o444)
        os.chmod(os.path.join(clone, "src"), 0o555)
        os.chmod(self.pad, 0o755)
        self.assertCleared(self.cli("--clear", clone))
        self.assertFalse(os.path.exists(clone))
        # Unlocking the tree must not reach the folder that holds it.
        self.assertEqual(os.stat(self.pad).st_mode & 0o777, 0o755)

    def test_missing_path_is_not_an_error(self):
        self.assertCleared(self.cli("--clear", os.path.join(self.pad, "gone")))

    def test_link_inside_a_scratchpad_is_deleted_as_a_link(self):
        outside = os.path.join(self.base, "outside")
        os.makedirs(outside)
        link = os.path.join(self.pad, "link")
        os.symlink(outside, link)
        self.assertCleared(self.cli("--clear", link))
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(os.path.isdir(outside))

    def test_paths_outside_a_scratchpad_are_refused(self):
        outside = os.path.join(self.base, "outside", "s", "111", "scratchpad", "clone")
        tasks = os.path.join(self.root, "s", "111", "tasks", "out")
        deep = os.path.join(self.root, "a", "b", "c", "scratchpad", "clone")
        for path in (outside, tasks, deep):
            os.makedirs(path)
        os.symlink(os.path.dirname(outside), os.path.join(self.pad, "exit"))
        refused = [
            outside,                                    # same shape, wrong root
            tasks,                                      # a session's other folder
            deep,                                       # a scratchpad at the wrong depth
            self.pad,                                   # the scratchpad itself
            os.path.join(self.pad, "."),
            os.path.dirname(self.pad),                  # its session folder
            self.root,
            os.path.join(self.pad, "..", "tasks", "out"),      # climbs out
            os.path.join(self.pad, "clone", "..", "one.txt"),  # ".." is never read as text
            os.path.join(self.pad, "exit", "..", "one.txt"),
            os.path.join(self.pad, "exit", "clone"),           # leaves through a link
            self.base,
            "",
        ]
        for path in refused:
            with self.subTest(path=path):
                self.assertRefused(self.cli("--clear", path))
        for path in (outside, tasks, deep, os.path.join(self.pad, "clone", "src", "a.go"),
                     os.path.join(self.pad, "one.txt")):
            self.assertTrue(os.path.exists(path), path)

    def test_links_between_sessions_are_refused(self):
        other = self.scratchpad("s", "222", files=("clone/f",))
        os.symlink(other, os.path.join(self.pad, "peer"))                    # inside a scratchpad
        os.symlink(os.path.dirname(other), os.path.join(self.root, "s", "7"))  # a session folder
        for path in (os.path.join(self.pad, "peer", "clone"),
                     os.path.join(self.root, "s", "7", "scratchpad", "clone")):
            with self.subTest(path=path):
                self.assertRefused(self.cli("--clear", path))
        self.assertTrue(os.path.isfile(os.path.join(other, "clone", "f")))

    def test_linked_temp_directory_is_refused(self):
        real = os.path.join(self.base, "elsewhere")
        os.rename(self.root, real)
        os.symlink(real, self.root)
        self.assertRefused(self.cli("--clear", os.path.join(self.pad, "clone")))
        self.assertTrue(os.path.isdir(os.path.join(real, "s", "111", "scratchpad", "clone")))

    def test_link_above_the_temp_directory_is_allowed(self):
        # macOS reaches /private/tmp through the /tmp link.
        alias = os.path.join(os.path.dirname(self.base), os.path.basename(self.base) + "-alias")
        os.symlink(self.base, alias)
        self.addCleanup(os.unlink, alias)
        rel = os.path.relpath(os.path.join(self.pad, "clone"), self.base)
        self.assertCleared(self.cli("--clear", os.path.join(alias, rel)))
        self.assertFalse(os.path.exists(os.path.join(self.pad, "clone")))

    def test_a_name_that_starts_with_a_dash_can_be_written_with_a_dot(self):
        dashed = os.path.join(self.pad, "-odd")
        os.makedirs(dashed)
        self.assertCleared(self.cli("--clear", "./-odd", cwd=self.pad))
        self.assertFalse(os.path.exists(dashed))

    def test_mounted_volume_is_refused(self):
        vol = os.path.join(self.pad, "clone", "src")
        clone = os.path.join(self.pad, "clone")
        for path in (clone, vol):
            with self.subTest(path=path):
                res = self.doctored("--clear", path, mount=vol)
                self.assertEqual((res.returncode, res.stdout), (1, ""))
                self.assertIn("a volume is mounted inside it", res.stderr)
        self.assertRefused(self.doctored("--clear", os.path.join(vol, "a.go"), mount=vol))
        self.assertTrue(os.path.isfile(os.path.join(vol, "a.go")))
        self.assertCleared(self.doctored("--clear", os.path.join(self.pad, "one.txt"), mount=vol))
        self.assertFalse(os.path.exists(os.path.join(self.pad, "one.txt")))

    def test_tree_with_a_path_too_long_to_name_is_deleted(self):
        top = os.path.join(self.pad, "deep")
        os.mkdir(top)
        here = os.open(top, os.O_RDONLY)
        try:
            for _ in range(14):
                os.mkdir("d" * 100, dir_fd=here)
                deeper = os.open("d" * 100, os.O_RDONLY, dir_fd=here)
                os.close(here)
                here = deeper
        finally:
            os.close(here)
        self.assertCleared(self.cli("--clear", top))
        self.assertFalse(os.path.exists(top))

    def test_link_to_a_folder_that_cannot_be_opened_is_no_obstacle(self):
        outside = os.path.join(self.base, "outside")
        os.makedirs(os.path.join(outside, "locked", "keep"))
        os.chmod(os.path.join(outside, "locked"), 0)
        clone = os.path.join(self.pad, "clone")
        os.symlink(os.path.join(outside, "locked"), os.path.join(clone, "link"))
        self.assertCleared(self.cli("--clear", clone))
        self.assertFalse(os.path.exists(clone))
        self.assertEqual(os.stat(os.path.join(outside, "locked")).st_mode & 0o777, 0)

    def test_tree_with_a_folder_that_cannot_be_examined_is_refused(self):
        clone, stuck = os.path.join(self.pad, "clone"), os.path.join(self.pad, "clone", "src")
        for n, (fake, value) in enumerate((("locked", stuck), ("sealed", stuck), ("unseen", "src"))):
            extra = os.path.join(self.pad, "extra%d.txt" % n)
            open(extra, "w").close()
            res = self.doctored("--clear", clone, extra, **{fake: value})
            self.assertEqual((res.returncode, res.stdout), (1, ""), fake)
            self.assertIn("could not be examined", res.stderr)
            self.assertTrue(os.path.isfile(os.path.join(stuck, "a.go")), fake)
            self.assertFalse(os.path.exists(extra), fake)

    def test_deeply_locked_folders_are_deleted_in_one_run(self):
        deep = os.path.join(self.pad, "a", "b", "c", "d")
        os.makedirs(deep)
        for rel in ("a/b/c/d", "a/b/c", "a/b", "a"):
            os.chmod(os.path.join(self.pad, rel), 0)
        self.assertCleared(self.cli("--clear", os.path.join(self.pad, "a")))
        self.assertFalse(os.path.exists(os.path.join(self.pad, "a")))

    def test_tree_too_deep_for_this_python_is_reported_and_the_rest_cleared(self):
        clone, one = os.path.join(self.pad, "clone"), os.path.join(self.pad, "one.txt")
        res = self.doctored("--clear", clone, one, broken=clone)
        self.assertEqual((res.returncode, res.stdout), (1, ""))
        self.assertIn("could not delete", res.stderr)
        self.assertNotIn("Traceback", res.stderr)
        self.assertTrue(os.path.isdir(clone))
        self.assertFalse(os.path.exists(one))

    def test_empty_argument_does_not_mean_the_current_folder(self):
        clone = os.path.join(self.pad, "clone")
        self.assertRefused(self.cli("--clear", "", cwd=clone))
        self.assertTrue(os.path.isdir(clone))

    def test_a_flag_after_clear_deletes_nothing(self):
        one = os.path.join(self.pad, "one.txt")
        for args in (("--clear", one, "--dry-run"), ("--clear", "--dry-run", one),
                     ("--clear", one, "--clear"), ("--clear", one, "--dryrun"),
                     ("--clear", "-n", one), ("--clear", one, "-")):
            res = self.cli(*args)
            self.assertNotEqual(res.returncode, 0, args)
            self.assertIn("usage:", res.stderr)
        self.assertTrue(os.path.isfile(one))

    def test_a_refused_path_does_not_stop_the_others(self):
        res = self.cli("--clear", self.base, os.path.join(self.pad, "one.txt"))
        self.assertRefused(res)
        self.assertFalse(os.path.exists(os.path.join(self.pad, "one.txt")))

    def test_scratchpad_reached_through_a_linked_session_folder_is_refused(self):
        outside = os.path.join(self.base, "outside", "sess")
        os.makedirs(os.path.join(outside, "scratchpad", "clone"))
        os.symlink(outside, os.path.join(self.root, "s", "9"))
        self.assertRefused(self.cli("--clear", os.path.join(self.root, "s", "9", "scratchpad", "clone")))
        self.assertTrue(os.path.isdir(os.path.join(outside, "scratchpad", "clone")))


if __name__ == "__main__":
    unittest.main()
