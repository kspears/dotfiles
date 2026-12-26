"""Behavior tests for dot_claude/hooks/executable_sweep-scratch.py."""
import os
import subprocess
import sys
import tempfile
import time
import unittest

from hookrun import HOOKS_DIR, run_hook

HOUR = 3600


class SweepScratchTest(unittest.TestCase):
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

    def run_event(self, event="SessionStart", own=None):
        payload = {"hook_event_name": event, "session_id": "s", "cwd": self.base}
        if own:
            payload["scratchpad_dir"] = own
        res = run_hook("sweep-scratch.py", payload, env=self.env)
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""))
        return res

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

    def test_dry_run_lists_and_deletes_nothing(self):
        idle = self.scratchpad("s", "111", idle_hours=30)
        fresh = self.scratchpad("s", "222", idle_hours=1)
        script = os.path.join(HOOKS_DIR, "executable_sweep-scratch.py")
        res = subprocess.run([sys.executable, "-B", script, "--dry-run"], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, env={**os.environ, **self.env},
                             timeout=30, check=False)
        self.assertEqual((res.returncode, res.stderr), (0, ""))
        self.assertEqual(res.stdout, "   30h idle  %s\n" % idle)
        self.assertTrue(os.path.isdir(idle))
        self.assertTrue(os.path.isdir(fresh))


if __name__ == "__main__":
    unittest.main()
