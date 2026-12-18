#!/usr/bin/env python3
"""Post-tool hook for Bash, Read and Grep: replace secret-shaped values in tool
output before Claude sees it.

Bash output gets every rule. Read and Grep output, which is how Claude sees code,
gets only the shapes that are secrets wherever they appear: private key blocks,
URL passwords and known token formats. The NAME=value rules would hide ordinary
code, such as a keyword argument named primary_key or api_key, and an Edit of such
a line would then fail. Files that hold secrets by name, such as .env, are
kept from Read and Grep by deny rules in settings.json and by block-secret-dumps.py.
A Grep across a folder can still print lines of a .env variant those don't name,
such as `.env.bak`: every value on those lines is replaced, whatever its name, since
every value in a .env file may be a secret.

Reads a PostToolUse JSON envelope on stdin. Walks the tool_response strings
recursively and applies regex substitutions to known secret shapes. If anything
matched, returns the redacted response as `hookSpecificOutput.updatedToolOutput`
(Claude Code 2.1.121 or later), which Claude gets instead of the original. The
response keeps its own shape (for Bash: stdout, stderr, interrupted, isImage, and
the rest): the docs warn that a replacement in another shape can let the original
through.

As a PreToolUse hook on Write, Edit, MultiEdit and NotebookEdit it guards the other
direction: Claude has seen a file with [REDACTED] in place of its secrets, and
writing that text back into the file would replace the real values. Such a write
is denied (see guard_write).

Output too large to show inline is saved to a tool-results file before this hook
runs, and Claude is given its path. That file is redacted in place too (see
redact_saved_output for what that relies on).

What this does not cover:
- A command that fails (most non-zero exits) runs PostToolUseFailure, not
  PostToolUse, and that event cannot replace what Claude sees: its output reaches
  Claude unredacted.
- The command has already run, so the user's terminal and telemetry hold the
  original; a command moved to the background reaches this hook with no output;
  and Monitor's output does not pass through a Bash hook.
- Every match runs in linear time, because a hook that times out lets the output
  through: keep it that way when adding a pattern.

Scope: like the secret-dump filter, this catches plain, literal forms of a secret,
not every way of spelling one.

If nothing matched, exits 0 silently and the original output passes through.
"""
import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from _hookio import allow, deny, is_env_file, read_payload  # noqa: E402

REDACTED = "[REDACTED]"
# Largest saved output this hook rewrites. Claude Code's tools reference says a saved
# output is truncated past 64 MiB; redacting one takes about 5 s, inside the timeout.
MAX_SAVED_BYTES = 64 * 1024 * 1024

# NAME=value where NAME ends in a secret-bearing suffix, or is PGPASSWORD. The `=`
# may have spaces or tabs around it, as in an INI file such as ~/.aws/credentials,
# but not a line break, and is not `==`.
ENV_ASSIGN = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*(?:_TOKEN|_KEY|_SECRET|_PASS|_PASSWORD)|PGPASSWORD)"
    r"([ \t]*=(?!=)[ \t]*)([^\s\"',]+)",
    re.I,
)

# The password in a URL's user info: what follows `user:`, up to the last `@` before
# the host. The scheme is capped in length so a long run of `a.a.a.` stays linear.
URL_PASSWORD = re.compile(
    r"\b([a-z][a-z0-9+.-]{0,31}://[^\s:/@\"']+:)([^\s/\"']+)(@)", re.I
)

# The quoted form of a .env line: `NAME="value"`, `export NAME='value'`. Unlike the
# unquoted form it needs a bare `=`, a start after a line break, whitespace, `:` or
# `-` (the `file:line:` and `file-line-` grep prints) or `+` (a diff), and nothing
# after the closing quote but a comment or `;`. Only the start of a comment is
# looked at, not the rest of the line, which a line of many matches would rescan
# from each. A double-quoted value that starts with a shell expansion is a reference
# (`"$1"`, `"$HOME/.ssh/id_ed25519"`, `"${PASSWORD:-changeme}"`), not a secret; one
# such as `"$fakeQ9x!"` is a literal.
# So code such as `SORT_KEY = "name"`, `f(sort_key="name")` or `sort_key="name",`
# is left alone.
QUOTED_ASSIGN = re.compile(
    r"(?:^|(?<=[\s:+-]))([A-Za-z_][A-Za-z0-9_]*(?:_TOKEN|_KEY|_SECRET|_PASS|_PASSWORD)"
    r"|PGPASSWORD)=(?:\"([^\"\n]+)\"|'([^'\n]+)')(?=[ \t\r]*(?:[#;]|$))",
    re.I | re.M,
)

# The start of a double-quoted value that the shell expands: `${NAME}` or
# `${NAME:-default}`, `$(`, `$1`, or, as in REFERENCE, an upper-case variable that
# ends the value or is followed by `/` or `:`.
SHELL_EXPANSION = re.compile(
    r"\$(?:\{\w+(?:\}|:?[-=+?])|\(|(?:\d|[A-Z_][A-Z0-9_]*)(?=[/:]|$))")
# The file a Grep content line comes from: a context line, `path-12-text`, or a
# match line, `path:12:text` or `path:text`.
GREP_CONTEXT = re.compile(r"(\S+?)-\d+-")
GREP_MATCH = re.compile(r"([^:]*):(?:\d+:)?")
# A .env line's value: everything after `NAME=` or `export NAME=`.
ENV_VALUE = re.compile(r"([ \t]*(?:export[ \t]+)?[A-Za-z_][\w.]*[ \t]*=[ \t]*)(\S.*)")

# A whole value that refers to a secret instead of holding one: a shell substitution
# or variable (`$(gh auth token)`, `$TOKEN`, `${TOKEN}`) or a `<placeholder>`. Only
# an upper-case name counts unbraced, so a literal such as `$k9fake` is redacted.
REFERENCE = re.compile(r"\$\(.*|\$[A-Z_][A-Z0-9_]*|\$\{\w+\}|<[^\s<>]*>")
# Code, when the `=` has a space or tab on either side: a call or subscript such as
# `PUSH_KEY = re.compile(...)` or `API_KEY = os.environ["X"]`. With a bare `=` it is
# read as a literal, since a generated password can hold `(` or `[`.
CODE = re.compile(r"[\w.]*[(\[]")

# Known opaque secret shapes — match-and-replace the full token.
SHAPE_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),                # Anthropic API
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}\b"),       # OpenAI / Codex
    re.compile(r"\bghp_[A-Za-z0-9]{36}\b"),                  # GitHub PAT
    re.compile(r"\bgho_[A-Za-z0-9]{36}\b"),                  # GitHub OAuth
    re.compile(r"\bAKIA[A-Z0-9]{16}\b"),                     # AWS access key
]

# PEM private keys (RSA, OpenSSH, PKCS#8, ...) and PGP private key blocks.
PEM_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----")
PEM_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----")


def redact_pem(text: str) -> tuple[str, int]:
    """Replace each BEGIN...END private key block with REDACTED.

    Linear, unlike a single `BEGIN[\\s\\S]*?END` regex, which rescans to the end of
    the text from every BEGIN without an END: grep output with thousands of BEGIN
    lines took long enough for the hook to time out, which lets the output through.
    Once a BEGIN has no END after it, no later BEGIN does either.
    """
    out, pos, n = [], 0, 0
    while (begin := PEM_BEGIN.search(text, pos)) and (end := PEM_END.search(text, begin.end())):
        out += [text[pos:begin.start()], REDACTED]
        pos, n = end.end(), n + 1
    out.append(text[pos:])
    return "".join(out), n


def redact_text(text: str, names: bool = True) -> tuple[str, bool]:
    """Return (text, changed). Replace matches with REDACTED. With names False, only
    the shapes that are secrets wherever they appear: no NAME=value rules."""
    if not isinstance(text, str) or not text:
        return text, False
    count = 0

    def assignment(m: re.Match) -> str:
        nonlocal count
        name, eq, value = m.groups()
        if REFERENCE.fullmatch(value) or (eq != "=" and CODE.match(value)):
            return m.group(0)
        count += 1
        return f"{name}{eq}{REDACTED}"

    def quoted(m: re.Match) -> str:
        nonlocal count
        name, double, single = m.groups()
        if ((double and SHELL_EXPANSION.match(double))
                or REFERENCE.fullmatch(double or single)):
            return m.group(0)
        count += 1
        q = '"' if double else "'"
        return f"{name}={q}{REDACTED}{q}"

    def url(m: re.Match) -> str:
        nonlocal count
        if REFERENCE.fullmatch(m.group(2)):
            return m.group(0)
        count += 1
        return f"{m.group(1)}{REDACTED}@"

    # Key blocks first: a key stored as the value of a NAME= assignment would
    # otherwise lose only its first word to the assignment rule.
    text, count = redact_pem(text)
    if names:
        text = QUOTED_ASSIGN.sub(quoted, text)
        text = ENV_ASSIGN.sub(assignment, text)
    text = URL_PASSWORD.sub(url, text)
    for pat in SHAPE_PATTERNS:
        text, n = pat.subn(REDACTED, text)
        count += n
    return text, count > 0


def walk_redact(node, names: bool = True):
    """Recursively redact strings in dict/list payloads; return (node, changed)."""
    if isinstance(node, dict):
        changed = False
        for k, v in list(node.items()):
            new_v, c = walk_redact(v, names)
            node[k] = new_v
            changed = changed or c
        return node, changed
    if isinstance(node, list):
        changed = False
        for i, v in enumerate(node):
            new_v, c = walk_redact(v, names)
            node[i] = new_v
            changed = changed or c
        return node, changed
    if isinstance(node, str):
        return redact_text(node, names)
    return node, False


def redact_env_lines(text: str) -> tuple[str, bool]:
    """Replace the value on each line of Grep output that comes from a .env file."""
    out, changed = [], False
    for line in text.split("\n"):
        m = GREP_CONTEXT.match(line)
        if not (m and is_env_file(m[1])):
            m = GREP_MATCH.match(line)
        if m and is_env_file(m[1]):
            value = ENV_VALUE.match(line, m.end())
            if value and value[2].rstrip("\r") != REDACTED:
                line = line[:value.end(1)] + REDACTED
                changed = True
        out.append(line)
    return "\n".join(out), changed


def redact_saved_output(resp, names: bool = True) -> None:
    """Redact the tool-results file a large output was saved to, in place.

    Relies on how Claude Code saves large output, which its docs don't describe: the
    `persistedOutputPath` field, and files in `<config>/projects/.../tool-results/`.
    Only a file at such a path is rewritten. Anything unexpected leaves the file as it
    is: the inline output is still redacted afterwards.
    """
    path = resp.get("persistedOutputPath") if isinstance(resp, dict) else None
    if not isinstance(path, str) or not path:
        return
    try:
        real = os.path.realpath(os.path.expanduser(path))
        root = os.path.realpath(os.path.expanduser(
            os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"))
        if (not real.startswith(os.path.join(root, "projects", ""))
                or os.path.basename(os.path.dirname(real)) != "tool-results"
                or not os.path.isfile(real) or os.path.getsize(real) > MAX_SAVED_BYTES):
            return
        # newline="" and surrogateescape keep every byte that isn't redacted.
        with open(real, encoding="utf-8", errors="surrogateescape", newline="") as f:
            text, changed = redact_text(f.read(), names)
        if not changed:
            return
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(real), prefix=".redacting-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape",
                           newline="") as f:
                f.write(text)
            os.chmod(tmp, os.stat(real).st_mode & 0o777)
            os.replace(tmp, real)
        except BaseException:
            os.unlink(tmp)
            raise
    except Exception:  # noqa: BLE001 - fail open, never lose the inline redaction
        return


def guard_write(env: dict) -> None:
    """Deny a write (Write, Edit, MultiEdit, NotebookEdit) that puts REDACTED into a
    file without it.

    Such text was most likely copied from redacted output, and would replace the
    file's real secrets with the placeholder, or copy the placeholder in as a value.
    Code that means the placeholder literally, such as a log scrubber, is denied too.
    """
    tool_input = env.get("tool_input")
    if not isinstance(tool_input, dict):
        allow()
    edits = tool_input.get("edits") if isinstance(tool_input.get("edits"), list) else []
    texts = [tool_input.get(k) for k in ("content", "new_string", "new_source")]
    texts += [e.get("new_string") for e in edits if isinstance(e, dict)]
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if (not any(isinstance(t, str) and REDACTED in t for t in texts)
            or not isinstance(path, str)):
        allow()
    try:
        if os.path.getsize(path) > MAX_SAVED_BYTES:
            allow()
        with open(path, encoding="utf-8", errors="surrogateescape") as f:
            if REDACTED in f.read():
                allow()
    except OSError:
        allow()  # a new file, or one this hook cannot read
    deny(
        f"The new text puts {REDACTED} into {path}, which does not have it. If it was "
        "copied from output with its secrets redacted, writing it would replace the "
        "real values: leave those lines out of the change. If the placeholder is meant "
        "literally, ask the user to add it.",
        "blocked by redaction guard: ",
    )


def main() -> None:
    env = read_payload()  # fail open on a malformed envelope
    if env.get("hook_event_name") == "PreToolUse":
        guard_write(env)

    resp = env.get("tool_response")
    if resp is None:
        allow()

    names = env.get("tool_name") not in ("Read", "Grep")
    redact_saved_output(resp, names)
    resp, changed = walk_redact(resp, names)
    if env.get("tool_name") == "Grep" and isinstance(resp, dict) and isinstance(
            resp.get("content"), str):
        resp["content"], env_changed = redact_env_lines(resp["content"])
        changed = changed or env_changed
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
