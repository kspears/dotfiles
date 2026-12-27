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
    def allowed(self) -> bool:
        """True for a silent passthrough: exit 0 and nothing on stdout."""
        return self.returncode == 0 and not self.stdout.strip()

    def _decided(self, decision: str) -> bool:
        """True when stdout is exactly the PreToolUse envelope for `decision`.

        Checked strictly: the harness ignores an envelope it does not recognise,
        so a wrong event name or a missing key silently turns a deny into an allow.
        """
        out = self.output
        if not isinstance(out, dict) or set(out) != {"hookSpecificOutput"}:
            return False
        spec = out["hookSpecificOutput"]
        return (
            set(spec) == {"hookEventName", "permissionDecision", "permissionDecisionReason"}
            and spec["hookEventName"] == "PreToolUse"
            and spec["permissionDecision"] == decision
            and isinstance(spec["permissionDecisionReason"], str)
        )

    @property
    def denied(self) -> bool:
        """True when stdout is exactly the PreToolUse deny envelope."""
        return self._decided("deny")

    @property
    def asked(self) -> bool:
        """True when stdout is exactly the PreToolUse ask envelope, checked as
        strictly as a deny: an ask the harness ignores is an allow."""
        return self._decided("ask")

    @property
    def reason(self) -> str:
        return self.output["hookSpecificOutput"]["permissionDecisionReason"]


def run_hook(name: str, payload, env=None, args=()) -> HookResult:
    """Run hook `name` (e.g. "git-safety.py") with `payload` on stdin and `args` on
    its command line.

    A str payload is sent as-is (for malformed-input cases); anything else is
    JSON-encoded.
    """
    script = os.path.join(HOOKS_DIR, "executable_" + name)
    stdin = payload if isinstance(payload, str) else json.dumps(payload)
    # -B: the hooks import _hookio; keep its bytecode out of the source tree.
    res = subprocess.run(
        [sys.executable, "-B", script, *args],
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
