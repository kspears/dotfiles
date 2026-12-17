#!/usr/bin/env python3
"""Post-Bash hook: replace secret-shaped values in tool output before Claude sees it.

Reads a PostToolUse JSON envelope on stdin. Walks the tool_response strings
recursively and applies regex substitutions to known secret shapes. If anything
matched, returns the redacted response as `hookSpecificOutput.updatedToolOutput`
(Claude Code 2.1.121 or later), which Claude gets instead of the original. The
response keeps its own shape (for Bash: stdout, stderr, interrupted, isImage):
the docs warn that a replacement in another shape can let the original through.

What this does not cover: the command has already run, so the user's terminal and
telemetry still hold the original; a command moved to the background reaches this
hook with no output; and Monitor's output does not pass through a Bash hook.

Scope: like the secret-dump filter, this catches plain, literal forms of a secret,
not every way of spelling one.

If nothing matched, exits 0 silently and the original output passes through.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from _hookio import allow, read_payload  # noqa: E402

REDACTED = "[REDACTED]"

# A value that refers to a secret instead of holding one: a call or subscript
# (`PUSH_KEY = re.compile(...)`, `API_KEY = os.environ["X"]`, `TOKEN=$(cat f)`), a
# shell variable (`$TOKEN`, `${TOKEN}`), or a <placeholder>.
REFERENCE = r"(?![\w.$]*[(\[]|\$\{?\w+\}?(?![^\s\"',@])|<[^\s<>]*>)"

# NAME=value where NAME ends in a secret-bearing suffix, or is PGPASSWORD. The `=`
# may have spaces or tabs around it, as in an INI file such as ~/.aws/credentials,
# but not a line break, and is not `==`.
ENV_ASSIGN = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*(?:_TOKEN|_KEY|_SECRET|_PASS|_PASSWORD)|PGPASSWORD)"
    r"([ \t]*=(?!=)[ \t]*)" + REFERENCE + r"([^\s\"',]+)",
    re.I,
)

# The password in a URL's user info: the part after `user:` and before `@host`.
URL_PASSWORD = re.compile(
    r"\b([a-z][a-z0-9+.-]*://[^\s:/@\"']+:)" + REFERENCE + r"([^\s/@\"']+)(@)", re.I
)

# Known opaque secret shapes — match-and-replace the full token.
SHAPE_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),                # Anthropic API
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}\b"),       # OpenAI / Codex
    re.compile(r"\bghp_[A-Za-z0-9]{36}\b"),                  # GitHub PAT
    re.compile(r"\bgho_[A-Za-z0-9]{36}\b"),                  # GitHub OAuth
    re.compile(r"\bAKIA[A-Z0-9]{16}\b"),                     # AWS access key
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    ),  # PEM-encoded private keys (SSH, PGP, etc.)
]


def redact_text(text: str) -> tuple[str, bool]:
    """Return (text, changed). Replace matches with REDACTED."""
    if not isinstance(text, str) or not text:
        return text, False
    text, n_env = ENV_ASSIGN.subn(rf"\1\2{REDACTED}", text)
    text, n_url = URL_PASSWORD.subn(rf"\1{REDACTED}\3", text)
    changed = bool(n_env or n_url)

    for pat in SHAPE_PATTERNS:
        text, n = pat.subn(REDACTED, text)
        changed = changed or bool(n)
    return text, changed


def walk_redact(node):
    """Recursively redact strings in dict/list payloads; return (node, changed)."""
    if isinstance(node, dict):
        changed = False
        for k, v in list(node.items()):
            new_v, c = walk_redact(v)
            node[k] = new_v
            changed = changed or c
        return node, changed
    if isinstance(node, list):
        changed = False
        for i, v in enumerate(node):
            new_v, c = walk_redact(v)
            node[i] = new_v
            changed = changed or c
        return node, changed
    if isinstance(node, str):
        return redact_text(node)
    return node, False


def main() -> None:
    env = read_payload()  # fail open on a malformed envelope

    resp = env.get("tool_response")
    if resp is None:
        allow()

    resp, changed = walk_redact(resp)
    if not changed:
        allow()

    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "updatedToolOutput": resp,
        }
    }))


if __name__ == "__main__":
    main()
