#!/usr/bin/env python3
"""Pre-Bash hook: deny commands obviously designed to spill secrets.

Reads a PreToolUse JSON envelope on stdin; if the command matches any of the
known secret-dumping patterns, returns a permissionDecision=deny payload with
a short reason hinting at a safer alternative. Otherwise exits 0 silently so
the tool call proceeds.

Every matcher runs in linear time: a single-line command can be hundreds of KB.
"""
import fnmatch
import os
import re
import shlex
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from _hookio import allow, bash_command, deny, read_payload  # noqa: E402

PREFIX = "blocked by secret-dump filter: "

# Command separators, so flags of one command aren't read as another's.
SEGMENT = re.compile(r"[;&|\n]")
# Shell punctuation around a word: `$(cat /proc/self/env*)` -> /proc/self/env*.
WORD_SEP = re.compile(r"[\s;&|()<>'\"`]+")


def segment_words(text):
    """Whitespace-split words of each command segment in text."""
    for segment in SEGMENT.split(text):
        words = segment.split()
        if words:
            yield words


def is_command(word: str, name: str) -> bool:
    return word.lstrip("\\").rsplit("/", 1)[-1] == name


# --- kubectl -----------------------------------------------------------------
KUBECTL_OUTPUT = re.compile(r"(?:-o|--output)=?(?:yaml|json)", re.I)


def is_secret_resource(word: str) -> bool:
    """secret, secrets, secret/name, secrets.v1, or a list like configmaps,secrets."""
    return not word.startswith("-") and any(
        part.split("/")[0].split(".")[0].lower() in ("secret", "secrets")
        for part in word.split(",")
    )


def kubectl_gets_secret_yaml(text: str) -> bool:
    """`kubectl get` of a secret with -o yaml/json, flags in any order."""
    for words in segment_words(text):
        start = next((i for i, w in enumerate(words) if is_command(w, "kubectl")), None)
        if start is None:
            continue
        args = words[start + 1:]
        if "get" not in args or not any(is_secret_resource(a) for a in args):
            continue
        for i, arg in enumerate(args):
            if KUBECTL_OUTPUT.fullmatch(arg):
                return True
            nxt = args[i + 1].lower() if i + 1 < len(args) else ""
            if arg.lower() in ("-o", "--output") and nxt in ("yaml", "json"):
                return True
    return False


# --- ps ------------------------------------------------------------------------
# Options whose value is the next word (or the rest of the cluster). Union of
# procps (Linux) and macOS ps, so `-o user` and `ps U kevin` aren't read as flags.
PS_DASH_ARG = set("CGgOopqstUu")
PS_BSD_ARG = set("OopqtUk")
PS_LONG_NOARG = {"--forest", "--headers", "--no-headers", "--deselect", "--cumulative",
                 "--context", "--info", "--help", "--version"}


def ps_args_show_env(args) -> bool:
    """True if ps args include BSD-style `e`/`E` or dash-style `-E`.

    `-e` with a dash means "all processes" on both Linux and macOS, so `ps -ef`
    stays allowed; without a dash (`ps e`, `ps auxe`) procps prints environments.
    """
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg.startswith("--"):
            skip = "=" not in arg and arg not in PS_LONG_NOARG
            continue
        if arg.startswith("-"):
            letters, env, takes_value = arg[1:], "E", PS_DASH_ARG
        elif arg.isalpha():
            letters, env, takes_value = arg, "eE", PS_BSD_ARG
        else:
            continue
        for j, c in enumerate(letters):
            if c in env:
                return True
            if c in takes_value:
                skip = j == len(letters) - 1  # value is the next word
                break
    return False


def ps_shows_environment(text: str) -> bool:
    return any(
        is_command(w, "ps") and ps_args_show_env(words[i + 1:])
        for words in segment_words(text)
        for i, w in enumerate(words)
    )


# --- /proc/<pid>/environ ---------------------------------------------------------
# Two independent tests instead of one `/proc/.*environ` regex, which backtracks
# from every /proc/ on a long line: the command mentions /proc, and it names
# environ either outright (`cd /proc/self && cat environ`, `f=environ`) or as a
# glob that expands to it (`env*`, `e?viron`, `[e]nviron`, `env{iron,}`).
ENVIRON_WORD = re.compile(r"\benviron\b")
GLOB = re.compile(r"[*?\[{]")
GLOB_SYNTAX = re.compile(r"\[[!^]?\]?[^\]]*\]|[*?]")  # what a glob can match beyond literals
BRACE = re.compile(r"\{([^{}]*,[^{}]*)\}")
MAX_BRACE_EXPANSIONS = 64


def glob_matches_environ(pattern: str) -> bool:
    """True if the shell pattern (globs and {a,b} braces) can expand to 'environ'."""
    todo, expanded = [pattern], 0
    while todo:
        p = todo.pop()
        m = BRACE.search(p)
        if m is None:
            # Cheap reject before fnmatch compiles a regex: every literal must
            # be a letter of "environ". Shells negate with [^...] as well as
            # [!...]; fnmatch reads a leading ^ as a literal.
            if set(GLOB_SYNTAX.sub("", p)) <= set("environ") and fnmatch.fnmatchcase(
                "environ", p.replace("[^", "[!")
            ):
                return True
            continue
        expanded += 1
        if expanded > MAX_BRACE_EXPANSIONS:
            return True  # too many braces to expand: assume the worst
        todo.extend(p[:m.start()] + alt + p[m.end():] for alt in m.group(1).split(","))
    return False


def reads_proc_environ(text: str) -> bool:
    if "/proc" not in text:
        return False
    if ENVIRON_WORD.search(text):
        return True
    return any(
        glob_matches_environ(word.rsplit("/", 1)[-1])
        for word in WORD_SEP.split(text)
        if GLOB.search(word)
    )


def head_then_tail(head, tail, stop):
    """Linear-time form of the regex `head[^stop]*tail`: a tail that starts after a
    head with no stop character in between (the tail itself may run past one).

    As one regex, every head match rescans to the end of its span and back, which is
    quadratic when a long line repeats the head. Instead, keep the leftmost tail and
    stop at or after the current head and search again only once a head passes them,
    so each part of the text is scanned once.
    """
    def matches(text: str) -> bool:
        tail_at = stop_at = -1
        for m in head.finditer(text):
            pos = m.end()
            if tail_at < pos:
                t = tail.search(text, pos)
                if t is None:
                    return False
                tail_at = t.start()
            if stop_at < pos:
                s = stop.search(text, pos)
                stop_at = s.start() if s else len(text)
            if tail_at <= stop_at:
                return True
        return False
    return matches


KUBECTL_REASON = (
    "`kubectl get secret -o yaml/json` prints base64-encoded secret values. "
    "For existence checks use `kubectl get secret <name>` without -o; for a "
    "single field decode with `--template` or a narrow jsonpath."
)

# (matcher(text) -> truthy, deny reason)
RULES = [
    (
        re.compile(r"\bsystemctl\s+show\b", re.I).search,
        "`systemctl show` dumps every unit property including Environment= values "
        "that may carry API keys. Use `systemctl is-active`, `systemctl is-enabled`, "
        "or `systemctl status --no-pager -n 0` (omits Environment) instead.",
    ),
    (
        reads_proc_environ,
        "/proc/<pid>/environ contains the process's environment — including secret "
        "env vars. Use ps/pgrep for existence checks instead.",
    ),
    (
        ps_shows_environment,
        "`ps e` / `ps -E` print every process's environment, including secret env "
        "vars. Use `ps aux`, `ps -ef` or `ps -o pid,command` instead.",
    ),
    (
        re.compile(r"\bansible-vault\s+view\b", re.I).search,
        "`ansible-vault view` decrypts and prints secrets to stdout. Use "
        "`ansible-vault edit` (the editor isolates value visibility) or check "
        "the encrypted ciphertext via grep without view.",
    ),
    (
        # `kubectl get secret ... -o yaml` on one line, as in the original regex.
        head_then_tail(
            re.compile(r"\bkubectl\s+get\s+secrets?\b", re.I),
            re.compile(r"(?<!\w)(?:-o|--output)[\s=]*(?:yaml|json)\b", re.I),
            re.compile(r"\n"),
        ),
        KUBECTL_REASON,
    ),
    (kubectl_gets_secret_yaml, KUBECTL_REASON),
    (
        re.compile(r"\bop\s+(?:read|item\s+get)\b", re.I).search,
        "`op read` / `op item get` retrieves secret values from 1Password into the "
        "shell. Don't fetch secret values into the transcript; ask the user to paste "
        "the value directly when actually needed.",
    ),
    (
        head_then_tail(
            re.compile(r"\bssh\b", re.I),
            re.compile(r"\b(?:printenv|env)\b(?!\s*[A-Z_]+=)", re.I),
            re.compile(r"[|;&]"),
        ),
        "Remote `printenv` or bare `env` over ssh lists the remote shell's "
        "environment including secrets. Inspect specific values via the "
        "application, not the shell.",
    ),
]


def main() -> None:
    # Fail open on malformed envelopes — better than spurious blocks.
    cmd = bash_command(read_payload())
    if not cmd:
        allow()

    # Also match the shell-unquoted text, so quoting (`-o 'json'`,
    # `/proc/self/env"iron"`) can't hide a command from patterns written plain.
    texts = [cmd]
    try:
        texts.append(" ".join(shlex.split(cmd)))
    except ValueError:
        pass  # unbalanced quotes: match the raw text only

    for matches, reason in RULES:
        if any(matches(t) for t in texts):
            deny(reason, PREFIX)
    # No match — silent passthrough.


if __name__ == "__main__":
    main()
