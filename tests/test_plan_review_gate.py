"""Behavior tests for dot_claude/hooks/executable_plan-review-gate.py."""
import json
import os
import tempfile
import unittest

from hookrun import run_hook

HOOK = "plan-review-gate.py"
MARKER = "<!-- plan-reviewed -->"


class PlanReviewGateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = self._tmp.name
        self.plans = os.path.join(self.home, ".claude", "plans")
        os.makedirs(self.plans)
        # The transcript fallback resolves plans under ~/.claude/plans.
        self.env = {"HOME": self.home}

    def tearDown(self):
        self._tmp.cleanup()

    def plan(self, name, reviewed):
        path = os.path.join(self.plans, name)
        with open(path, "w") as fh:
            fh.write("# Plan\n\n- step\n" + (MARKER + "\n" if reviewed else ""))
        return path

    def transcript(self, *lines):
        path = os.path.join(self.home, "transcript.jsonl")
        with open(path, "w") as fh:
            fh.writelines(json.dumps({"text": line}) + "\n" for line in lines)
        return path

    def gate(self, payload):
        res = run_hook(HOOK, payload, env=self.env)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def test_unreviewed_plan_is_denied(self):
        path = self.plan("quick-fox.md", reviewed=False)
        res = self.gate({"tool_input": {"planFilePath": path}})
        self.assertTrue(res.denied, res.stdout)
        self.assertIn(path, res.reason)
        self.assertIn(MARKER, res.reason)

    def test_reviewed_plan_is_allowed(self):
        path = self.plan("quick-fox.md", reviewed=True)
        res = self.gate({"tool_input": {"planFilePath": path}})
        self.assertTrue(res.allowed)

    def test_plan_path_outside_plans_dir_is_honoured(self):
        path = os.path.join(self.home, "elsewhere.md")
        with open(path, "w") as fh:
            fh.write("# Plan\n")
        self.assertTrue(self.gate({"tool_input": {"planFilePath": path}}).denied)

    def test_missing_plan_file_is_allowed(self):
        res = self.gate({"tool_input": {"planFilePath": os.path.join(self.plans, "gone.md")}})
        self.assertTrue(res.allowed)

    def test_transcript_fallback_uses_last_plan_named(self):
        self.plan("old-plan.md", reviewed=True)
        self.plan("new-plan.md", reviewed=False)
        transcript = self.transcript(
            "wrote ~/.claude/plans/old-plan.md",
            "unrelated line",
            "now editing /Users/x/.claude/plans/new-plan.md",
        )
        res = self.gate({"tool_input": {}, "transcript_path": transcript})
        self.assertTrue(res.denied, res.stdout)
        self.assertIn("new-plan.md", res.reason)
        self.assertIn("transcript scan", res.stderr)

    def test_transcript_fallback_allows_reviewed_plan(self):
        self.plan("new-plan.md", reviewed=True)
        transcript = self.transcript("see .claude/plans/new-plan.md")
        res = self.gate({"tool_input": {}, "transcript_path": transcript})
        self.assertTrue(res.allowed)

    def test_transcript_fallback_runs_for_non_object_tool_input(self):
        self.plan("new-plan.md", reviewed=False)
        transcript = self.transcript("see .claude/plans/new-plan.md")
        for tool_input in ("oops", ["x"], None, {"planFilePath": 42}, {"planFilePath": ""}):
            with self.subTest(tool_input=tool_input):
                res = self.gate({"tool_input": tool_input, "transcript_path": transcript})
                self.assertTrue(res.denied, res.stdout + res.stderr)
                self.assertIn("new-plan.md", res.reason)

    def test_never_guesses_without_a_signal(self):
        self.plan("unreviewed.md", reviewed=False)
        for payload in (
            {"tool_input": {}},
            {"tool_input": {}, "transcript_path": self.transcript("no plans named here")},
            {"tool_input": {}, "transcript_path": os.path.join(self.home, "missing.jsonl")},
        ):
            with self.subTest(payload=payload):
                self.assertTrue(self.gate(payload).allowed)

    def test_malformed_envelopes_are_allowed(self):
        self.plan("unreviewed.md", reviewed=False)
        for payload in ("", "not json", "[]", {"tool_input": "oops"},
                        {"tool_input": "oops", "transcript_path": 42}):
            with self.subTest(payload=payload):
                self.assertTrue(self.gate(payload).allowed)


if __name__ == "__main__":
    unittest.main()
