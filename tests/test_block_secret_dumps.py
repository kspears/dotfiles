"""Behavior tests for dot_claude/hooks/executable_block-secret-dumps.py."""
import unittest

from hookrun import bash_payload, run_hook

HOOK = "block-secret-dumps.py"
PREFIX = "blocked by secret-dump filter: "

DENIED = [
    ("systemctl show nginx", "systemctl show"),
    ("SYSTEMCTL SHOW nginx", "systemctl show"),
    ("sudo systemctl show --property=Environment app", "systemctl show"),
    ("cat /proc/1234/environ", "/proc/<pid>/environ"),
    ("tr '\\0' '\\n' < /proc/1/environ", "/proc/<pid>/environ"),
    ("cat /proc/self/environ", "/proc/<pid>/environ"),
    ("cat /proc/thread-self/environ", "/proc/<pid>/environ"),
    ("cat /proc/$$/environ", "/proc/<pid>/environ"),
    ("xargs -0 < /proc/$(pgrep app)/environ", "/proc/<pid>/environ"),
    ("cat /proc/1/task/1/environ", "/proc/<pid>/environ"),
    ("cat /proc/self/'environ'", "/proc/<pid>/environ"),
    ("cat /proc/self/\\environ", "/proc/<pid>/environ"),
    ("cat /proc/self/env\"iron\"", "/proc/<pid>/environ"),
    ("ansible-vault view group_vars/all/vault.yml", "ansible-vault view"),
    ("kubectl get secret db-creds -o yaml", "kubectl get secret"),
    ("kubectl get secrets -n prod -o json", "kubectl get secret"),
    ("kubectl get secret db-creds -ojson", "kubectl get secret"),
    ("kubectl get secret db-creds -oyaml", "kubectl get secret"),
    ("kubectl get secret db-creds -o=json", "kubectl get secret"),
    ("kubectl get secret db-creds --output yaml", "kubectl get secret"),
    ("kubectl get secret db-creds --output=json", "kubectl get secret"),
    ("kubectl get secret db-creds -o 'json'", "kubectl get secret"),
    ('kubectl get secret db-creds --output="yaml"', "kubectl get secret"),
    ("kubectl get secret db-creds -o j'son'", "kubectl get secret"),
    ("kubectl get secret db-creds \\\n  -n prod -o yaml", "kubectl get secret"),
    ("op read op://vault/item/password", "op read"),
    ("op item get 'GitHub Token' --fields credential", "op read"),
    ("ssh web1 printenv", "printenv"),
    ("ssh -p 2222 web1 env", "printenv"),
    ("ssh web1 'env | sort'", "printenv"),
]

ALLOWED = [
    "systemctl status --no-pager -n 0 nginx",
    "systemctl is-active nginx",
    "ps aux | grep nginx",
    "ansible-vault edit group_vars/all/vault.yml",
    "ansible-vault encrypt vault.yml",
    "kubectl get secret db-creds",
    "kubectl get pods -o yaml",
    "kubectl get pods -o json",
    "kubectl get secret db-creds -o jsonpath='{.metadata.name}'",
    "cat /etc/hosts",
    "cat /proc/cpuinfo /etc/environment",
    "kubectl get secret db-creds -o name",
    "kubectl get secrets -o wide",
    "ls /proc/self/fd",
    "op item list",
    "op signin",
    "printenv PATH",
    "env | grep PATH",
    "ssh web1 uptime",
    "ssh web1 env FOO=bar ./run.sh",
]


class BlockSecretDumpsTest(unittest.TestCase):
    def test_secret_dumping_commands_are_denied(self):
        for command, mentions in DENIED:
            with self.subTest(command=command):
                res = run_hook(HOOK, bash_payload(command))
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertTrue(res.denied, f"expected deny, got {res.stdout!r}")
                self.assertTrue(res.reason.startswith(PREFIX), res.reason)
                self.assertIn(mentions, res.reason)

    def test_safe_commands_are_allowed(self):
        for command in ALLOWED:
            with self.subTest(command=command):
                res = run_hook(HOOK, bash_payload(command))
                self.assertTrue(res.allowed, res.stdout + res.stderr)

    def test_malformed_envelopes_are_allowed(self):
        for payload in ("", "not json", "[]", {"tool_input": None},
                        {"tool_input": {"command": ["systemctl", "show"]}},
                        {"tool_input": "systemctl show nginx"},
                        {"tool_input": ["systemctl show nginx"]}):
            with self.subTest(payload=payload):
                res = run_hook(HOOK, payload)
                self.assertTrue(res.allowed, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
