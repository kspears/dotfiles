"""Behavior tests for dot_claude/hooks/executable_redact-secrets.py.

Secret-shaped values below are assembled at runtime from harmless pieces so this
file never contains a string a secret scanner would flag.
"""
import unittest

from hookrun import run_hook

HOOK = "redact-secrets.py"
REDACTED = "[REDACTED]"

ANTHROPIC = "sk-" + "ant-" + "a" * 40
OPENAI = "sk-" + "proj-" + "b" * 40
GITHUB_PAT = "ghp" + "_" + "c" * 36
GITHUB_OAUTH = "gho" + "_" + "d" * 36
AWS_KEY = "AKIA" + "E" * 16
PEM = (
    "-----BEGIN OPENSSH " + "PRIVATE KEY-----\n"
    "ZmFrZS1rZXktbWF0ZXJpYWw=\n"
    "-----END OPENSSH " + "PRIVATE KEY-----"
)


def post(response):
    return {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_response": response}


class RedactSecretsTest(unittest.TestCase):
    def assertRedacted(self, response, secret, keeps=()):
        res = run_hook(HOOK, post(response))
        self.assertEqual(res.returncode, 0, res.stderr)
        out = res.output
        self.assertIsNotNone(out, "expected a block decision, hook printed nothing")
        self.assertEqual(out["decision"], "block")
        self.assertNotIn(secret, out["reason"])
        self.assertIn(REDACTED, out["reason"])
        for text in keeps:
            self.assertIn(text, out["reason"])
        return out["reason"]

    def test_secret_shapes_are_redacted(self):
        cases = [
            ("anthropic", ANTHROPIC),
            ("openai", OPENAI),
            ("github pat", GITHUB_PAT),
            ("github oauth", GITHUB_OAUTH),
            ("aws access key", AWS_KEY),
            ("pem private key", PEM),
        ]
        for label, secret in cases:
            with self.subTest(label):
                self.assertRedacted(
                    {"stdout": f"before {secret} after", "stderr": ""}, secret,
                    keeps=("before", "after"),
                )

    def test_env_assignments_keep_the_name_and_drop_the_value(self):
        for line, value in (
            ("GITHUB_TOKEN=abc123xyz", "abc123xyz"),
            ("export DB_PASSWORD = hunter2", "hunter2"),
            ("aws_secret=s3cr3t", "s3cr3t"),
            ("API_KEY=k3y,other", "k3y"),
        ):
            with self.subTest(line=line):
                name = line.split("=")[0].split()[-1]
                self.assertRedacted({"stdout": line}, value, keeps=(name,))

    def test_nested_and_string_responses_are_walked(self):
        self.assertRedacted(f"plain string {AWS_KEY}", AWS_KEY)
        self.assertRedacted({"content": [{"text": f"x {GITHUB_PAT}"}]}, GITHUB_PAT)

    def test_stderr_is_redacted_and_labelled(self):
        reason = self.assertRedacted({"stdout": "ok", "stderr": f"leak {AWS_KEY}"}, AWS_KEY)
        self.assertIn("---stderr---", reason)

    def test_clean_output_passes_through(self):
        for response in (
            {"stdout": "total 0\nREADME.md", "stderr": ""},
            {"stdout": "GITHUB_TOKEN is not set"},
            {"stdout": "sk-short"},
            "AKIA too short",
            [],
            42,
        ):
            with self.subTest(response=response):
                res = run_hook(HOOK, post(response))
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout.strip(), "")

    def test_malformed_envelopes_are_allowed(self):
        for payload in ("", "not json", "[]", {"tool_name": "Bash"}):
            with self.subTest(payload=payload):
                res = run_hook(HOOK, payload)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
