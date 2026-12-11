"""Behavior tests for dot_claude/hooks/executable_rules-hygiene.sh (memory check)."""
import os
import re
import subprocess
import tempfile
import unittest

from hookrun import HOOKS_DIR

SCRIPT = os.path.join(HOOKS_DIR, "executable_rules-hygiene.sh")
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "init.defaultBranch=main"]


def slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", path)


class RulesHygieneMemoryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        # realpath: macOS tempdirs live under /var, a symlink to /private/var,
        # and git reports the resolved path.
        self.root = os.path.realpath(self._tmp.name)
        self.home = os.path.join(self.root, "home")
        os.makedirs(self.home)

    def tearDown(self):
        self._tmp.cleanup()

    def memory(self, project_root: str, lines: int, width: int = 10) -> str:
        mem = os.path.join(self.home, ".claude", "projects", slug(project_root), "memory")
        os.makedirs(mem, exist_ok=True)
        with open(os.path.join(mem, "MEMORY.md"), "w") as fh:
            fh.writelines("x" * width + "\n" for _ in range(lines))
        return mem

    def run_hook(self, project_dir: str, entrypoint: str = "cli") -> subprocess.CompletedProcess:
        env = {**os.environ, "HOME": self.home, "CLAUDE_PROJECT_DIR": project_dir,
               "CLAUDE_CODE_ENTRYPOINT": entrypoint}
        res = subprocess.run(["bash", SCRIPT], stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, env=env, timeout=30, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def backups(self, project_root: str) -> list:
        path = os.path.join(self.home, ".claude", "projects", slug(project_root), "memory-backups")
        return os.listdir(path) if os.path.isdir(path) else []

    def project(self, name: str = "site.com") -> str:
        path = os.path.join(self.root, name)
        os.makedirs(path)
        return path

    def test_under_threshold_is_silent(self):
        proj = self.project()
        self.memory(proj, lines=100)
        self.assertEqual(self.run_hook(proj).stdout, "")
        self.assertEqual(self.backups(proj), [])

    def test_no_memory_dir_is_silent(self):
        self.assertEqual(self.run_hook(self.project()).stdout, "")

    @unittest.skipIf(os.geteuid() == 0, "root reads mode-000 files")
    def test_unreadable_memory_is_silent(self):
        proj = self.project()
        mem = self.memory(proj, lines=121)
        os.chmod(os.path.join(mem, "MEMORY.md"), 0)
        res = self.run_hook(proj)
        self.assertEqual((res.stdout, res.stderr), ("", ""))

    def test_over_line_threshold_snapshots_and_notifies(self):
        proj = self.project()  # dotted name: the slug must turn "." into "-"
        self.memory(proj, lines=121)
        out = self.run_hook(proj).stdout
        self.assertIn("Memory hygiene check: MEMORY.md is 121 lines", out)
        self.assertIn("consolidate-memory", out)
        self.assertIn("under 80 lines and 10000 bytes", out)
        (snap,) = self.backups(proj)
        snap_dir = os.path.join(self.home, ".claude", "projects", slug(proj), "memory-backups", snap)
        self.assertTrue(os.path.isfile(os.path.join(snap_dir, "MEMORY.md")))
        self.assertIn(snap_dir, out)

    def test_over_byte_threshold_alone_notifies(self):
        proj = self.project()
        self.memory(proj, lines=100, width=200)  # ~20 KB in 100 lines
        self.assertIn("Memory hygiene check", self.run_hook(proj).stdout)

    def test_fires_once_a_day(self):
        proj = self.project()
        self.memory(proj, lines=121)
        self.assertIn("Memory hygiene check", self.run_hook(proj).stdout)
        self.assertEqual(self.run_hook(proj).stdout, "")
        self.assertEqual(len(self.backups(proj)), 1)

    def test_headless_run_leaves_the_day_alone(self):
        proj = self.project()
        self.memory(proj, lines=121)
        self.assertEqual(self.run_hook(proj, entrypoint="sdk-cli").stdout, "")
        self.assertEqual(self.backups(proj), [])
        self.assertIn("Memory hygiene check", self.run_hook(proj).stdout)

    def test_worktree_and_subdir_use_main_checkout_memory(self):
        repo = self.project("repo")
        subprocess.run(GIT + ["init", "-q", repo], check=True)
        subprocess.run(GIT + ["-C", repo, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        worktree = os.path.join(repo, ".claude", "worktrees", "feature")
        subprocess.run(GIT + ["-C", repo, "worktree", "add", "-q", worktree], check=True)
        sub = os.path.join(repo, "src")
        os.makedirs(sub)
        self.memory(repo, lines=121)

        self.assertIn("Memory hygiene check", self.run_hook(worktree).stdout)
        self.assertEqual(len(self.backups(repo)), 1)
        # Same repo, same day: the subdirectory resolves to the same lock.
        self.assertEqual(self.run_hook(sub).stdout, "")


if __name__ == "__main__":
    unittest.main()
