"""Shared stdin/stdout plumbing for the ~/.claude hooks.

The hooks are standalone scripts wired into ~/.claude/settings.json, but they all
speak the same harness JSON contract on both ends. That contract fails SILENTLY —
a deny envelope the harness no longer recognises is simply ignored, turning a
safety gate off with no error — so it lives here once instead of in three copies.

Importing this from a hook (the scripts run with an arbitrary cwd):

    import os, sys
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    from _hookio import allow, deny, read_payload

FAIL-OPEN CONTRACT: a broken hook must never wedge the tool it gates. Everything
here either allows or emits a well-formed deny or ask; nothing raises on bad input. If
this module itself goes missing the import raises, the hook exits 1, and the
harness treats a non-2 exit as a non-blocking error — loud on stderr, tool still
proceeds. That is deliberate: a broken install should be noisy but not blocking.
"""
import json
import re
import shlex
import sys

# read_payload() on_error modes.
ALLOW = "allow"  # unparseable envelope -> exit 0 now, tool proceeds
EMPTY = "empty"  # unparseable envelope -> return {}, caller decides

# A backslash before a newline continues the line only when it is not itself
# escaped: an even run of backslashes is literal and the newline still ends
# the command.
_CONTINUATION = re.compile(r"(?<!\\)((?:\\\\)*)\\\r?\n")


def allow() -> None:
    """Silent passthrough: the tool call proceeds."""
    sys.exit(0)


def _decide(decision: str, reason: str, prefix: str = None) -> None:
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": (prefix or "") + reason,
        }
    }))
    sys.exit(0)


def deny(reason: str, prefix: str = None) -> None:
    """Emit the PreToolUse deny envelope and exit.

    Exits 0, not non-zero: the decision travels in the JSON body, and a non-zero
    exit would be read as a hook *error* rather than a deny.
    """
    _decide("deny", reason, prefix)


def ask(reason: str, prefix: str = None) -> None:
    """Emit the PreToolUse ask envelope and exit: the user is shown the reason and
    decides. With nobody to answer, as in a headless run, the harness denies the
    call and gives the reason to the model. Any hook's deny, and a deny rule in
    settings, still wins over an ask.
    """
    _decide("ask", reason, prefix)


def bash_command(payload: dict) -> str:
    """The Bash tool's command with backslash-continued lines joined, or "".

    "" covers a missing or non-object tool_input and a missing or non-string
    command, so a filter hook can simply allow on an empty result. Joining
    continuations keeps a flag on the next line (`git push \\<newline> --force`)
    in the same segment as its command.
    """
    tool_input = payload.get("tool_input")
    cmd = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(cmd, str):
        return ""
    return _CONTINUATION.sub(r"\1 ", cmd)


def command_name(word: str) -> str:
    """The command a word names: `/usr/bin/git` and `\\git` are both `git`."""
    return word.lstrip("\\").rsplit("/", 1)[-1]


# Characters shlex splits out as punctuation. A run of them ends a simple command,
# unless it is a redirection (<, >, 2>&1, &>), which only consumes its target word.
_PUNCT = ";&|()<>`\n"
_REDIRECT = set("<>&|")
# Commands whose quoted arguments are themselves shell commands.
_RUNNERS = {"sh", "bash", "zsh", "dash", "ksh", "eval", "ssh", "su", "watch"}
# Commands that run the command given after them: `sudo bash -c ...`, `env A=1 ps e`.
WRAPPERS = {"sudo", "doas", "env", "nohup", "nice", "time", "timeout", "xargs", "exec",
            "command", "stdbuf", "ionice", "watch"}
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


class Argv(list):
    """The words of one simple command. `nested` is True for one found inside another
    command's quoted argument (`sh -c`, `ssh`, `eval`) or inside a substitution: it
    may run on another machine or in another directory than the command line does.
    `before` and `after` are the punctuation around it (`&&`, `|`, `(`), without
    redirections; `heredoc` is True when it is fed a here-document or here-string."""
    nested = False
    before = after = ""
    heredoc = False


def lead_index(argv) -> int:
    """Index of the command word: the first word that isn't a VAR=value prefix
    (len(argv) when there is none)."""
    return next((i for i, w in enumerate(argv) if not _ASSIGNMENT.match(w)), len(argv))


def _runs_commands(argv) -> bool:
    """True if argv's quoted arguments are commands: a runner leads it, or a
    wrapper leads it and a runner follows (`sudo -u root bash -c '...'`)."""
    i = lead_index(argv)
    lead = command_name(argv[i]) if i < len(argv) else ""
    return lead in _RUNNERS or (
        lead in WRAPPERS and any(command_name(a) in _RUNNERS for a in argv[i + 1:])
    )


# What quoted_substitutions() stops at outside and inside double quotes. Outside: an
# escape, a single-quoted string, a comment, a here-document's delimiter, and the
# characters that open or close something. A here-document delimiter is recognised
# only in plain forms; any other (`<<EOF.x`) leaves its body to be read as code.
_IN_CODE = re.compile(
    r"""\\.|'[^']*'|(?<![^\s;&|()])\#[^\n]*|<<<"""
    r"""|<<-?[ \t]*(?:'(?P<sq>[^'\n]+)'|"(?P<dq>[^"\n]+)"|\\?(?P<word>[A-Za-z_][\w-]*))"""
    r"""(?=[\s;&|<>()]|$)|["()`\n]""", re.S)
_IN_QUOTES = re.compile(r'\\.|\$\(|["`]', re.S)


def _heredoc_end(cmd: str, pos: int, delimiter: str) -> int:
    """Where the first line at or after pos that is delimiter ends, or -1. Leading
    tabs are dropped, as `<<-` does."""
    while pos < len(cmd):
        end = cmd.find("\n", pos)
        end = len(cmd) if end < 0 else end
        if cmd[pos:end].lstrip("\t") == delimiter:
            return end
        pos = end + 1
    return -1


def quoted_substitutions(cmd: str):
    """The commands in `$(...)` and backticks inside double quotes, which the shell
    runs although they are part of a quoted word: `echo "$(git push -f)"`.

    One left-to-right scan. A nested substitution is returned on its own, with "_" in
    its place in the one around it, so the results together are no longer than cmd.
    Single-quoted text, comments and here-document bodies are skipped: a body is far
    more often prose, such as a commit message, than commands.
    """
    found, heredocs, pos = [], [], 0
    # One [closing token, text so far, open parentheses, inside double quotes] per
    # nesting level; the first is cmd itself, which nothing closes.
    frames = [["", [], 0, False]]
    while True:
        frame = frames[-1]
        closer, text, depth, quoted = frame
        m = (_IN_QUOTES if quoted else _IN_CODE).search(cmd, pos)
        if m is None:
            return found
        tok = m.group()
        text.append(cmd[pos:m.start()])
        pos = m.end()
        if tok == closer and (tok == "`" or not depth):
            frames.pop()
            found.append("".join(text))
            frames[-1][1].append("_")
            continue
        if quoted and tok in ("$(", "`"):
            frames.append([")" if tok == "$(" else "`", [], 0, False])
            continue
        if tok.startswith("#"):
            continue
        text.append(tok)
        if tok == '"':
            frame[3] = not quoted
        elif tok == "(":
            frame[2] += 1
        elif tok == ")":
            frame[2] -= 1
        elif tok == "\n":
            for delimiter in heredocs:
                pos = _heredoc_end(cmd, pos, delimiter)
                if pos < 0:
                    return found  # unterminated: the rest is all body
            heredocs = []
        elif not quoted and tok.startswith("<<") and tok != "<<<":
            heredocs.append(m["sq"] or m["dq"] or m["word"])


# shlex adds to its token one character at a time and copies the token each time, so
# a word of n characters costs n * n: about 2 s at 400 KB. A run of this many ordinary
# characters is therefore handed to it as one stand-in character.
_LONG_RUN = 256
_STAND_IN = "\0"


def split_words(cmd: str, punctuation: str = "", whitespace: str = " \t\r\n") -> list:
    """shlex's POSIX split of cmd on `whitespace`, comments off, each run of
    `punctuation` a word of its own: with the defaults, `shlex.split(cmd)`. Raises
    ValueError on unbalanced quotes, as shlex does.

    The words are shlex's own, in time linear in a long unbroken run. shlex reads a
    character that is not whitespace, a quote, a backslash or punctuation the same
    way in every state: it adds it to the word. So each long run of them goes in as
    one such character, and comes back out in the word that character lands in. A
    stand-in character already in cmd counts as a run, so each one in shlex's input
    is exactly one run. A word broken up by quotes or backslashes, a quoted one with
    whitespace in it, and a long run of punctuation are still built a character at
    a time.
    """
    special = re.escape(whitespace + punctuation + "'\"\\")
    runs = []

    def stand_in(m):
        runs.append(m.group())
        return _STAND_IN

    # The lookbehind starts a match only where a run starts, so a run too short to
    # match is scanned once, not once from each of its characters.
    lex = shlex.shlex(
        re.sub(rf"(?<![^{special}])[^{special}]{{{_LONG_RUN},}}|{_STAND_IN}", stand_in, cmd),
        posix=True, punctuation_chars=punctuation)
    lex.whitespace = whitespace
    lex.whitespace_split = True
    lex.commenters = ""
    words = list(lex)
    if not runs:
        return words
    restore = iter(runs)
    return [re.sub(_STAND_IN, lambda m: next(restore), word) for word in words]


def command_argvs(cmd: str, fallback: bool = True):
    """Yield the argv of each simple command in cmd, with quoting resolved, then those
    of the substitutions inside its double quotes. A substitution that can't be parsed
    is skipped when `fallback` is False."""
    yield from _plain_argvs(cmd, fallback)
    for inner in quoted_substitutions(cmd):
        try:
            for argv in _plain_argvs(inner, fallback):
                argv.nested = True
                yield argv
        except ValueError:
            continue


def _plain_argvs(cmd: str, fallback: bool):
    """command_argvs() without the substitutions inside double quotes.

    Quote-aware, so `git commit -m "fix; ps e"` is one command whose message is
    one word. Redirections and their targets are dropped, so `git push 2>&1 -f`
    keeps its -f. The quoted arguments of sh -c, eval, ssh and the like are split
    and yielded too, so `bash -c 'git push -f'` is seen as the push it runs. With
    unbalanced quotes, falls back to splitting on whitespace and punctuation,
    or raises ValueError when `fallback` is False. `#` is not treated as a
    comment: checking comment text as a command can over-block, but never hides
    a command the way a `#` inside a word (`a#b; git push -f`) would.
    """
    try:
        tokens = split_words(cmd, _PUNCT, " \t\r")
    except ValueError:
        if not fallback:
            raise
        tokens = re.findall(r"[^\s;&|()<>`]+|\n", cmd)
    argv, redirect_target, before = Argv(), False, ""
    for tok in tokens + ["\n"]:
        if not tok or tok.strip(_PUNCT):  # a word ('' is a quoted empty argument)
            if redirect_target:
                redirect_target = False  # the file or fd a redirection names
            else:
                argv.append(tok)
            continue
        if set(tok) <= _REDIRECT and ("<" in tok or ">" in tok):
            if argv and argv[-1].isdigit():
                argv.pop()  # the fd in 2>&1
            argv.heredoc = argv.heredoc or "<<" in tok
            redirect_target = True
            continue
        redirect_target = False
        if not argv:
            before += tok
            continue
        argv.before, argv.after, before = before, tok, tok
        yield argv
        if _runs_commands(argv):
            for arg in argv:
                if any(c.isspace() for c in arg):
                    for inner in command_argvs(arg, fallback):
                        inner.nested = True
                        yield inner
        argv = Argv()


# The last part of a .env or .dev.vars name that marks a template, such as
# `.env.example`, or a 1Password `op inject` template, `.env.tpl`.
ENV_TEMPLATES = {"example", "sample", "template", "dist", "tpl", "defaults"}


def is_env_file(path: str) -> bool:
    """A .env or .dev.vars file other than a template, such as `.env.bak`."""
    name = path.rsplit("/", 1)[-1] if isinstance(path, str) else ""
    if not (name in (".env", ".dev.vars") or name.startswith((".env.", ".dev.vars."))):
        return False
    return name.rsplit(".", 1)[-1].lower() not in ENV_TEMPLATES


def read_payload(on_error: str = ALLOW) -> dict:
    """Parse the hook envelope from stdin; always returns a dict (or exits).

    `on_error` picks what a malformed or non-object envelope means for THIS hook,
    because the two kinds of hook want opposite things:

      ALLOW (default) — filters like git-safety and block-secret-dumps. With no
        parseable command there is nothing to match against, so denying would be
        a spurious block on garbage input.

      EMPTY — gates like plan-review-gate, which enforce "prove you did the step"
        rather than matching a pattern. Returning {} lets the gate run its own
        fallbacks and reach its own conclusion instead of being disarmed by a
        malformed envelope. (Such a gate may still choose to allow afterwards —
        that is its call to make explicitly, not an accident of parsing.)

    Note both modes are fail-open at the boundary; the difference is only WHO
    decides. Nothing here ever denies on its own.
    """
    try:
        raw = sys.stdin.read()
    except (OSError, ValueError):  # closed/unreadable stdin
        raw = ""

    try:
        payload = json.loads(raw or "{}")
    except ValueError:  # JSONDecodeError subclasses ValueError
        payload = None

    # A bare list/string/number/null is well-formed JSON but not an envelope;
    # treat it exactly like a parse failure so callers can assume a dict.
    if not isinstance(payload, dict):
        if on_error == EMPTY:
            return {}
        allow()

    return payload
