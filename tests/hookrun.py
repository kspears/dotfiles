"""Run a Claude Code hook from dot_claude/hooks/ the way the harness does.

Hooks get a JSON envelope on stdin and answer through their exit code and stdout.
Tests go through a subprocess, not an import, so the real `__main__` path, the
sys.exit() calls, and the `_hookio` import from the script's own directory all
run as they do in production.
"""
import json
import os
import subprocess
import sys
from dataclasses import dataclass

HOOKS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "dot_claude", "hooks")


@dataclass
class HookResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def output(self):
        """Parsed stdout, or None when the hook printed nothing (a silent allow)."""
        return json.loads(self.stdout) if self.stdout.strip() else None

    @property
    def denied(self) -> bool:
        """True when stdout carries a PreToolUse deny envelope."""
        out = self.output or {}
        return out.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"

    @property
    def reason(self) -> str:
        return self.output["hookSpecificOutput"]["permissionDecisionReason"]


def run_hook(name: str, payload, env=None) -> HookResult:
    """Run hook `name` (e.g. "git-safety.py") with `payload` on stdin.

    A str payload is sent as-is (for malformed-input cases); anything else is
    JSON-encoded.
    """
    script = os.path.join(HOOKS_DIR, "executable_" + name)
    stdin = payload if isinstance(payload, str) else json.dumps(payload)
    res = subprocess.run(
        [sys.executable, script],
        input=stdin,
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
        timeout=30,
        check=False,
    )
    return HookResult(res.returncode, res.stdout, res.stderr)


def bash_payload(command: str, cwd: str = None) -> dict:
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": {"command": command}}
    if cwd:
        payload["cwd"] = cwd
    return payload
