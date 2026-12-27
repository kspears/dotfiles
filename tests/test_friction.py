"""Tests for ci/friction.py against a small made-up transcript."""
import datetime
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SCRIPT = os.path.join(REPO, "ci", "friction.py")
DENY = ("PreToolUse:Bash hook error: blocked by git-safety hook: `rm -rf`-style recursive "
        "force delete: nothing brings the files back.")
ASK = {"hookSpecificOutput": {
    "hookEventName": "PreToolUse", "permissionDecision": "ask",
    "permissionDecisionReason": "git-safety hook: this needs your approval:\n"
                                "- `git reset --hard` discards uncommitted changes for good."}}


def transcript():
    """One session: two user messages, three Bash calls (one denied by a hook, one
    asked about), and two agent turns, the first ending in a question."""
    now = datetime.datetime.now(datetime.timezone.utc)
    records = []

    def add(kind, **fields):
        stamp = (now + datetime.timedelta(seconds=len(records))).isoformat().replace("+00:00", "Z")
        records.append({"type": kind, "uuid": f"u{len(records)}", "timestamp": stamp,
                        "cwd": "/work/project", **fields})

    def human(text):
        add("user", origin={"kind": "human"}, message={"role": "user", "content": text})

    def agent(*blocks):
        add("assistant", message={"role": "assistant", "content": list(blocks)})

    def bash(tool_id, command):
        return {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": command}}

    def result(tool_id, text, error=False, **fields):
        add("user", message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tool_id, "content": text, "is_error": error}]},
            **fields)

    human("tidy the build output")
    agent({"type": "text", "text": "Looking."}, bash("t1", "ls build"))
    result("t1", "out")
    agent(bash("t2", "rm -rf build/tmp"))
    result("t2", DENY, error=True, permissionDecision={"decision": "reject", "source": "hook"})
    agent(bash("t3", "git reset --hard"))
    add("attachment", attachment={
        "type": "hook_success", "hookEvent": "PreToolUse", "hookName": "PreToolUse:Bash",
        "toolUseID": "t3", "command": "~/.claude/hooks/git-safety.py --ask",
        "stdout": json.dumps(ASK)})
    result("t3", "HEAD is now at 1234567")
    agent({"type": "text", "text": "The tree is clean. Shall I merge it?"})
    human("yes")
    agent({"type": "text", "text": "Merged."})
    return "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records)


def run(*args):
    return subprocess.run([sys.executable, "-B", SCRIPT, *args], capture_output=True, text=True,
                          check=False)


class FrictionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.root = os.path.join(self.tmp, "projects")
        os.makedirs(os.path.join(self.root, "project"))
        with open(os.path.join(self.root, "project", "session.jsonl"), "w") as fh:
            fh.write(transcript())
        self.dump = os.path.join(self.tmp, "dump.jsonl")

    def tearDown(self):
        self._tmp.cleanup()

    def test_measures(self):
        res = run("--root", self.root, "--days", "1")
        self.assertEqual(res.returncode, 0, res.stderr)
        main = res.stdout.split("== subagents")[0]
        for line in (
            "main sessions: 1 sessions",
            "turns ending in a question:  1 of 2 (50%)",
            "bare go-ahead messages:      1 of 2 (50%)",
            "tool calls per user message: median 1.5, p90 3",
            "tool calls:                  3",
            "hook denials + asks:         1 + 1, 666.7 per 1,000 tool calls",
            "denied     1  git-safety hook: rm -rf",
            "asked     1  git-safety.py: git reset --hard",
        ):
            self.assertIn(line, main)
        self.assertNotIn("build/tmp", res.stdout)

    def test_dump_is_private_and_holds_every_bash_command(self):
        res = run("--root", self.root, "--days", "1", "--dump", self.dump)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(self.dump).st_mode), 0o600)
        with open(self.dump) as fh:
            rows = [json.loads(line) for line in fh]
        self.assertEqual([(r["cmd"], r["blocked"]) for r in rows], [
            ("ls build", None),
            ("rm -rf build/tmp", "git-safety hook: rm -rf"),
            ("git reset --hard", None),
        ])
        self.assertTrue(all(r["cwd"] == "/work/project" and r["main"] for r in rows))

    def test_dump_over_a_readable_file_becomes_private(self):
        with open(self.dump, "w") as fh:
            fh.write("old\n")
        os.chmod(self.dump, 0o644)
        res = run("--root", self.root, "--days", "1", "--dump", self.dump)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(self.dump).st_mode), 0o600)

    def test_dump_inside_a_repository_is_refused(self):
        link = os.path.join(self.tmp, "link.jsonl")
        os.symlink(os.path.join(REPO, "tests", "dump.jsonl"), link)
        for path, inside, message in (
            (os.path.join(REPO, "tests", "dump.jsonl"), None, "inside the git repository"),
            (os.path.join(REPO, "tests", "no-such-folder", "dump.jsonl"), None,
             "is not a directory"),
            # A link outside the repository that points into it.
            (link, os.path.join(REPO, "tests", "dump.jsonl"), "inside the git repository"),
        ):
            with self.subTest(path=path):
                res = run("--root", self.root, "--days", "1", "--dump", path)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(message, res.stderr)
                self.assertFalse(os.path.exists(inside or path))
                self.assertNotIn("rm -rf", res.stdout + res.stderr)

    def test_empty_root_is_an_error(self):
        res = run("--root", os.path.join(self.tmp, "nothing"), "--days", "1")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("no transcript records", res.stderr)

    def test_replay_counts_decisions_without_printing_commands(self):
        self.assertEqual(run("--root", self.root, "--days", "1", "--dump", self.dump).returncode, 0)
        out = os.path.join(self.tmp, "changed.jsonl")
        res = run("replay", self.dump, "--base", "HEAD", "--out", out)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("3 distinct commands", res.stdout)
        self.assertIn("== git-safety.py: HEAD -> working tree --ask", res.stdout)
        self.assertIn("ask: git reset --hard", res.stdout)
        self.assertIn("not judged (hook error or timeout): 0", res.stdout)
        self.assertNotIn("build/tmp", res.stdout)
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
