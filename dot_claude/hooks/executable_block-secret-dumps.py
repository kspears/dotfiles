#!/usr/bin/env python3
"""Pre-Bash hook: deny commands obviously designed to spill secrets.

Reads a PreToolUse JSON envelope on stdin; if the command matches any of the
known secret-dumping patterns, returns a permissionDecision=deny payload with
a short reason hinting at a safer alternative. Otherwise exits 0 silently so
the tool call proceeds.

A single-line command can be hundreds of KB, so every matcher does work linear
in its length (glob expansion has fixed caps): a hook that times out lets the
command through.
"""
import fnmatch
import os
import re
import shlex
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from _hookio import (  # noqa: E402
    WRAPPERS, allow, bash_command, command_argvs, command_name, deny, lead_index,
    read_payload,
)

PREFIX = "blocked by secret-dump filter: "


def is_command(word: str, name: str) -> bool:
    return command_name(word) == name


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


# --- kubectl (argv-based) ------------------------------------------------------
KUBECTL_OUTPUT = re.compile(r"(?:-o|--output)=?(?:yaml|json)", re.I)
# Flags whose value is the next word, so `-n secrets` isn't read as the resource.
KUBECTL_VALUE_FLAGS = {
    "-n", "--namespace", "--context", "--cluster", "--user", "--kubeconfig",
    "-l", "--selector", "--field-selector", "-f", "--filename", "-c", "--container",
    "-L", "--label-columns", "--sort-by", "-s", "--server", "--as", "--as-group",
    "--template",
}


def is_secret_resource(word: str) -> bool:
    """secret, secrets, secret/name, secrets.v1, or a list like configmaps,secrets."""
    return not word.startswith("-") and any(
        part.split("/")[0].split(".")[0].lower() in ("secret", "secrets")
        for part in word.split(",")
    )


def kubectl_gets_secret_yaml(argvs) -> bool:
    """`kubectl get` of a secret with -o yaml/json, flags in any order."""
    for argv in argvs:
        start = next((i for i, w in enumerate(argv) if is_command(w, "kubectl")), None)
        if start is None:
            continue
        args = argv[start + 1:]
        if "get" not in args:
            continue
        secret = output = skip = False
        for i, arg in enumerate(args):
            if skip:
                skip = False
                continue
            if arg.lower() in ("-o", "--output"):
                nxt = args[i + 1].lower() if i + 1 < len(args) else ""
                output = output or nxt in ("yaml", "json")
                skip = True
            elif KUBECTL_OUTPUT.fullmatch(arg):
                output = True
            elif arg in KUBECTL_VALUE_FLAGS:
                skip = True
            elif is_secret_resource(arg):
                secret = True
        if secret and output:
            return True
    return False


# --- ps (argv-based) -------------------------------------------------------------
# Options whose value is the next word (or the rest of the cluster). Union of
# procps (Linux) and macOS ps, so `-o user` and `ps U kevin` aren't read as flags.
PS_DASH_ARG = set("CGgOopqstUu")
PS_BSD_ARG = set("OopqtUk")
PS_LONG_ARG = {"--sort", "--format", "--cols", "--columns", "--width", "--lines",
               "--rows", "--pid", "--ppid", "--sid", "--tty", "--user", "--User",
               "--group", "--Group", "--quick-pid"}
# Tools with their own `ps` subcommand (`docker compose ps web`).
PS_OWNERS = {"docker", "podman", "compose", "docker-compose", "podman-compose",
             "nerdctl", "container", "crictl", "ctr", "pm2", "lxc", "incus"}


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
            skip = arg in PS_LONG_ARG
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


def ps_shows_environment(argvs) -> bool:
    """ps as the command (`ps e`, `sudo ps e`, `ssh host ps e`), not as an argument
    (`grep ps e`) or another tool's subcommand (`docker compose -f x ps web`)."""
    for argv in argvs:
        lead = lead_index(argv)
        if lead == len(argv):
            continue
        wrapped = command_name(argv[lead]) in WRAPPERS | {"ssh"}
        for i in range(lead, len(argv)):
            if command_name(argv[i]) in PS_OWNERS:
                break
            if (is_command(argv[i], "ps") and (i == lead or wrapped)
                    and ps_args_show_env(argv[i + 1:])):
                return True
    return False


# --- /proc/<pid>/environ (text-based) -----------------------------------------------
# Independent linear tests instead of one `/proc/.*environ` regex, which backtracks
# from every /proc/ on a long line. Denied when a path ends in /environ, or when the
# command mentions /proc (literally or by a glob such as /pr[o]c) and names environ
# outright (`cd /proc/self && cat environ`, `f=environ`), through a glob or brace
# pattern that expands to it (`env*`, `e?viron`, `[^x]nviron`, `env{iron,}`), or
# through a variable in a /proc path's last part (`/proc/1/${e}iron`).
PROC = re.compile(r"/proc(?![\w.-])")
PATH_ENVIRON = re.compile(r"/environ(?![\w.-])")  # not src/environ.py
ENVIRON_WORD = re.compile(r"(?<![\w.])environ\b")  # not os.environ
GLOB = re.compile(r"[*?\[{]")
WORD_SEP = re.compile(r"[\s;&|()<>'\"`]+")
ALT_WORD_SEP = re.compile(r"[\s;&<>'\"`]+")  # keeps zsh/ksh (a|b) groups whole
EXTGLOB = re.compile(r"[@+!]\(")  # ksh/bash extglob @( +( !( : treated as a plain group
# What a glob matches beyond its literal characters: a bracket class (no nested
# '[', so each scan stops at the next one), a stray '[', '*' and '?'.
GLOB_SYNTAX = re.compile(r"\[[!^]?\]?[^\]\[]*\]|[*?\[]")
BRACE = re.compile(r"\{([^{}]*,[^{}]*)\}")
SEQUENCE = re.compile(r"\{([^{}.]*)\.\.([^{}.]*)(?:\.\.[^{}.]*)?\}")
POSIX_CLASS = re.compile(r"\[:(\w+):\]")
POSIX_RANGES = {"digit": "0-9", "xdigit": "0-9A-Fa-f", "upper": "A-Z",
                "space": " ", "blank": " ", "punct": "#", "cntrl": "\x01"}
MAX_GLOB_LEN = 256
MAX_EXPANSIONS = 64
MAX_PATTERNS = 256


def _sequence(m) -> str:
    lo, hi = m.group(1), m.group(2)
    if len(lo) == 1 and len(hi) == 1:
        return "[%s-%s]" % tuple(sorted((lo, hi)))
    return "*"


def expansions(word: str, target: str):
    """Brace expansions of word whose literal characters all occur in target (the
    only ones that can match it), as fnmatch patterns. None when the word is too
    large to judge within the caps.

    Over-approximates what the shell can do: matching ignores case (nocaseglob),
    and {a..z} sequences, [[:alpha:]] classes, [^...] negation, zsh (a|b) groups
    and extglob +(a) are rewritten into forms fnmatch knows; a group may also
    match nothing, and !(a) matches anything.
    """
    if len(word) > MAX_GLOB_LEN and ("{" in word or "(" in word):
        return None
    p = SEQUENCE.sub(_sequence, word.lower())
    p = POSIX_CLASS.sub(lambda m: POSIX_RANGES.get(m.group(1), "a-z"), p)
    p = p.replace("!(", "*(")
    p = EXTGLOB.sub("(", p).replace("(", "{").replace("|", ",").replace(")", ",}")
    found, todo, produced = [], [p], 0
    while todo:
        p = todo.pop()
        m = BRACE.search(p)
        if m is None:
            if set(GLOB_SYNTAX.sub("", p)) <= set(target):
                if len(p) > MAX_GLOB_LEN:
                    return None
                found.append(p.replace("[^", "[!"))
            continue
        alts = m.group(1).split(",")
        produced += len(alts)
        if produced > MAX_EXPANSIONS:
            return None
        todo.extend(p[:m.start()] + alt + p[m.end():] for alt in alts)
    return found


def glob_matches(words, target: str, oversize: bool) -> bool:
    """True if any glob word can expand to target; `oversize` answers for words
    past the caps."""
    patterns = set()
    for word in words:
        found = expansions(word, target)
        if found is None:  # too large to expand
            if oversize:
                return True
            continue
        patterns.update(found)
        if len(patterns) > MAX_PATTERNS:  # too many to fnmatch
            if oversize:
                return True
            break
    return any(fnmatch.fnmatchcase(target, p) for p in patterns)


def reads_proc_environ(text: str) -> bool:
    if PATH_ENVIRON.search(text):
        return True
    # Splitting is the costly part on a long command: skip it when no word can
    # hold a glob, a group or a variable.
    words = WORD_SEP.split(text) if GLOB.search(text) or "$" in text else []
    globs = [w for w in words if GLOB.search(w)]
    if "(" in text:
        globs += [w for w in ALT_WORD_SEP.split(text) if "(" in w and ")" in w]
    parts = (part for w in globs for part in w.split("/") if GLOB.search(part))
    if not PROC.search(text) and not glob_matches(parts, "proc", oversize=False):
        return False
    return (
        bool(ENVIRON_WORD.search(text))
        or any(
            "$" in last and last != "$"  # a bare "$" is the start of $(...)
            for w in words if "$" in w and PROC.search(w)
            for last in [w.rsplit("/", 1)[-1]]
        )
        or glob_matches((w.rsplit("/", 1)[-1] for w in globs), "environ", oversize=True)
    )


KUBECTL_REASON = (
    "`kubectl get secret -o yaml/json` prints base64-encoded secret values. "
    "For existence checks use `kubectl get secret <name>` without -o; for a "
    "single field decode with `--template` or a narrow jsonpath."
)

# (matcher(text) -> bool, deny reason): run on the raw and the shell-unquoted text.
TEXT_RULES = [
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
        re.compile(r"\bansible-vault\s+view\b", re.I).search,
        "`ansible-vault view` decrypts and prints secrets to stdout. Use "
        "`ansible-vault edit` (the editor isolates value visibility) or check "
        "the encrypted ciphertext via grep without view.",
    ),
    (
        # `kubectl get secret ... -o yaml` on one line, in that order.
        head_then_tail(
            re.compile(r"\bkubectl\s+get\s+secrets?\b", re.I),
            re.compile(r"(?<!\w)(?:-o|--output)[\s=]*(?:yaml|json)\b", re.I),
            re.compile(r"\n"),
        ),
        KUBECTL_REASON,
    ),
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

# (matcher(argvs) -> bool, deny reason): run on each simple command's argv, so a
# quoted commit message or echo string is one word, not a command.
ARGV_RULES = [
    (kubectl_gets_secret_yaml, KUBECTL_REASON),
    (
        ps_shows_environment,
        "`ps e` / `ps -E` print every process's environment, including secret env "
        "vars. Use `ps aux`, `ps -ef` or `ps -o pid,command` instead.",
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

    for matches, reason in TEXT_RULES:
        if any(matches(t) for t in texts):
            deny(reason, PREFIX)

    # The argv rules only fire on a kubectl or ps word. Splitting drops only quotes
    # and backslashes from inside a word, so a command without those names once
    # quotes and backslashes are removed has nothing for them: skip the split.
    bare = cmd.translate({ord('"'): None, ord("'"): None, ord("\\"): None})
    if "kubectl" not in bare and not re.search(r"\bps\b", bare):
        return
    argvs = list(command_argvs(cmd))
    for matches, reason in ARGV_RULES:
        if matches(argvs):
            deny(reason, PREFIX)
    # No match — silent passthrough.


if __name__ == "__main__":
    main()
