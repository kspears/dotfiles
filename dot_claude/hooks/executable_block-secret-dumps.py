#!/usr/bin/env python3
"""Pre-Bash hook: deny commands that plainly spill secrets.

Reads a PreToolUse JSON envelope on stdin; if the command matches any of the
known secret-dumping patterns, returns a permissionDecision=deny payload with
a short reason hinting at a safer alternative. Otherwise exits 0 silently so
the tool call proceeds.

A match is judged again without the text that is only data (see StoredText): a note
written with a here-document, a commit message, a search pattern. What is left decides,
so a line that only mentions a dump goes through. A line the reader is unsure of is
judged on all its words.

On Read and Grep it denies a file that holds secrets, by the same names as the
Bash rule for them (see is_secret_file), which reach past the deny rules in
settings.json: those can't except templates, so they name only the usual .env
variants.

Scope: this is a seatbelt against accidental or careless dumps, not a sandbox.
It matches the plain, literal forms of each command. Spellings built to evade it
are out of scope: globs, braces or variables standing in for a name, and names
assembled at run time (`$(printf ...)`, string concatenation in another
language). Catching those by reading the command as text does not converge, and
blocking every glob broke ordinary commands such as `ls *`.

A single-line command can be hundreds of KB, so every matcher does work linear
in its length: a hook that times out lets the command through. (Splitting it into
words is not, for one very long word that is not a single unbroken run: a quoted
string with whitespace in it, a word full of quotes or backslashes, or a run of
punctuation. That is quadratic, about 2 s per split at 400 KB; see split_words()
in _hookio.py.)
"""
import ast
import functools
import io
import os
import re
import sys
import tokenize
import warnings

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from _hookio import (  # noqa: E402
    WRAPPERS, allow, bash_command, command_argvs, command_name, deny, is_env_file,
    lead_index, read_payload, split_words,
)
from _shell import (  # noqa: E402
    GIT_TEXT_SUBS, MOVERS, NOTE, PRINTERS, SEARCHERS as TEXT_SEARCHERS, UNKNOWN, Reader,
    Simple, Unsure, Word, joined,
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
# Shorthands that take a value, which ends a cluster of them (`-An prod`).
KUBECTL_SHORT_VALUE = set("nlfcLsko")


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
            nxt = args[i + 1].lower() if i + 1 < len(args) else ""
            if arg.lower() in ("-o", "--output"):
                output = output or nxt in ("yaml", "json")
                skip = True
            elif KUBECTL_OUTPUT.fullmatch(arg):
                output = True
            elif arg in KUBECTL_VALUE_FLAGS:
                skip = True
            elif arg.startswith("-") and not arg.startswith("--"):
                # A cluster of shorthands, such as `-Ao yaml`, `-Aojson` or `-An prod`.
                for j, c in enumerate(arg[1:], 2):
                    if c in "oO":
                        value = arg[j:].removeprefix("=").lower() or nxt
                        output = output or value in ("yaml", "json")
                        skip = j == len(arg)
                        break
                    if c in KUBECTL_SHORT_VALUE:
                        skip = j == len(arg)
                        break
            elif is_secret_resource(arg):
                secret = True
        if secret and output:
            return True
    return False


# --- ps (argv-based) -------------------------------------------------------------
# Options whose value is the next word (or the rest of the cluster). Union of
# procps (Linux) and macOS ps, so `-o user` and `ps U kevin` aren't read as flags.
PS_DASH_ARG = set("CGgOopqstUu")
# Of those, the ones that are plain flags on macOS: read as a flag when more letters
# follow in the same word, so macOS `ps -CE` is caught and `ps -C sleep` is not.
PS_DASH_MACOS_FLAG = set("C")
PS_BSD_ARG = set("OopqtUk")
PS_LONG_ARG = {"--sort", "--format", "--cols", "--columns", "--width", "--lines",
               "--rows", "--pid", "--ppid", "--sid", "--tty", "--user", "--User",
               "--group", "--Group", "--quick-pid"}
# Tools with their own `ps` subcommand (`docker compose ps web`).
PS_OWNERS = {"docker", "podman", "compose", "docker-compose", "podman-compose",
             "nerdctl", "container", "crictl", "ctr", "pm2", "lxc", "incus"}
# Tools whose `exec` runs a command in a container (`docker exec web ps e`), and those
# among them that take options after the container and run what follows `--`.
EXEC_TOOLS = {"docker", "podman", "nerdctl", "docker-compose", "podman-compose", "kubectl",
              "container", "crictl", "lxc", "incus"}
EXEC_AFTER_DASHES = {"kubectl", "lxc", "incus"}
# Options of those tools and their `exec` subcommands whose value is the next word
# (`docker -c ctx compose -f x.yml exec -u root web`, `kubectl --cluster c exec`).
EXEC_VALUE_FLAGS = KUBECTL_VALUE_FLAGS | {
    "-e", "--env", "--env-file", "-u", "--user", "-w", "--workdir", "--detach-keys",
    "--index", "--file", "-H", "--host", "--config", "-p", "--project-name", "--profile",
    "--project-directory", "--pod-running-timeout", "-l", "--log-level", "--tlscacert",
    "--tlscert", "--tlskey", "--ansi", "--connection", "--url", "--identity",
    "--progress", "--parallel", "-r", "--runtime-endpoint", "--image-endpoint",
    "--project",
}
# Short options among those, which end a cluster such as `-itu root`.
EXEC_SHORT_VALUE = {f[1] for f in EXEC_VALUE_FLAGS if len(f) == 2}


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
        macos_flag = False
        for j, c in enumerate(letters):
            if c in env:
                return True
            last = j == len(letters) - 1
            if c in takes_value:
                if env == "E" and c in PS_DASH_MACOS_FLAG and not last:
                    macos_flag = True
                    continue
                # The value is the next word, unless -C took the rest of this word
                # as its value, as procps reads it (`ps -Cu e`): then check it.
                skip = last and not macos_flag
                break
    return False


def skip_options(args):
    """args from the first word that is neither an option nor an option's value."""
    skip = False
    for i, arg in enumerate(args):
        if skip:
            skip = False
        elif arg.startswith("-"):
            skip = arg in EXEC_VALUE_FLAGS or (
                not arg.startswith("--") and arg[-1] in EXEC_SHORT_VALUE)
        else:
            return args[i:]
    return []


# Container execs nested deeper than this (`docker exec a docker exec b ...`) are not
# followed: they are not a plain form, and each level would cost another full scan.
MAX_EXEC_DEPTH = 4


def exec_shows_environment(tool: str, args, depth: int) -> bool:
    """`docker exec web ps eww` and the like: args are the words after the tool. The
    command is what follows the container, or with kubectl, what follows `--`. It is
    checked like any other command, so `docker exec web sudo ps e` is caught too."""
    args = skip_options(args)
    if args[:1] in (["compose"], ["container"]):
        args = skip_options(args[1:])
    if args[:1] != ["exec"]:
        return False
    if tool in EXEC_AFTER_DASHES and "--" in args:
        command = args[args.index("--") + 1:]
    else:
        command = skip_options(args[1:])[1:]  # past the options and the container
        if tool in EXEC_AFTER_DASHES:
            command = skip_options(command)  # `kubectl exec pod -c app ps e`
        command = command[1:] if command[:1] == ["--"] else command
    return bool(command) and ps_shows_environment([command], depth + 1)


def ps_shows_environment(argvs, depth: int = 0) -> bool:
    """ps as the command (`ps e`, `sudo ps e`, `ssh host ps e`) or the command a
    container exec runs (`docker exec web ps e`), not as an argument (`grep ps e`) or
    another tool's subcommand (`docker compose -f x ps web`)."""
    for argv in argvs:
        lead = lead_index(argv)
        if lead == len(argv):
            continue
        wrapped = command_name(argv[lead]) in WRAPPERS | {"ssh"}
        exec_checked = False  # only the first tool word can be the command
        for i in range(lead, len(argv)):
            tool = command_name(argv[i])
            if tool in EXEC_TOOLS and (i == lead or wrapped) and not exec_checked:
                exec_checked = True
                if depth < MAX_EXEC_DEPTH and exec_shows_environment(
                        tool, argv[i + 1:], depth):
                    return True
            if tool in PS_OWNERS:
                break
            if (is_command(argv[i], "ps") and (i == lead or wrapped)
                    and ps_args_show_env(argv[i + 1:])):
                return True
    return False


# --- /proc/<pid>/environ (text-based, literal) ------------------------------------
# Catches the plain forms: a path component named environ (`cat /proc/1/environ`), or
# a literal /proc and the word environ in one command (`cd /proc/self && cat environ`).
# Spellings that hide either name, such as globs (`cat /proc/1/env*`, `cd /p*/1`) or
# variables, are out of scope (see the module docstring). Two independent searches
# instead of one `/proc/.*environ` regex, which backtracks from every /proc/ on a long
# line.
PROC = re.compile(r"/proc(?![\w.-])")
PATH_ENVIRON = re.compile(r"/environ(?![\w.-])")  # not src/environ.py
ENVIRON_WORD = re.compile(r"(?<![\w.])environ\b")  # not os.environ


def reads_proc_environ(text: str) -> bool:
    return bool(PATH_ENVIRON.search(text) or (PROC.search(text) and ENVIRON_WORD.search(text)))


# --- secret files (argv-based, plus input redirects) -------------------------------
# The Bash side of the Read deny rules in modify_private_settings.json.tmpl: a
# command that prints a file, given the file by name. Claude Code applies those rules
# to some Bash readers itself. This covers the rest, and every .env and .dev.vars
# variant, such as `.env.bak`, not only the ones the deny rules name. Templates such
# as `.env.example` stay readable, and so does a command that reads without printing
# the values, such as `cut -d= -f1 .env`, `sed -i ... .env` or `grep -c NAME .env`.
SECRET_NAMES = {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".netrc", "credentials.json"}
READERS = {"cat", "bat", "batcat", "less", "more", "head", "tail", "tac", "nl", "strings",
           "xxd", "od", "hexdump", "base64", "grep", "egrep", "fgrep", "rg", "ag", "diff",
           "sort", "paste", "jq", "sed"}
# Readers whose first operand is a pattern, script or filter, unless an option gives
# it (`-e`, `-f`, also attached as in `-eTOKEN`).
SEARCHERS = {"grep", "egrep", "fgrep", "rg", "ag", "sed", "jq"}
PATTERN_LONG = {"--regexp", "--file", "--expression", "--from-file"}
# Words that can come before a command: `then cat .env`, `{ cat .env; }`. (`time` is
# a wrapper, which the reader scan already looks past, options and all.)
RESERVED = {"if", "then", "else", "elif", "do", "while", "until", "!", "{"}
# Options under which a searcher or diff prints no line of the file: a count, file
# names, or only an exit status. Each tool's own, since a letter can mean something
# else elsewhere (`diff -c` prints a context diff, `rg -L` follows links).
QUIET_SHORT = {"grep": "cqlL", "egrep": "cqlL", "fgrep": "cqlL", "rg": "cql", "ag": "clL",
               "diff": "q"}
QUIET_LONG = {"--count", "--quiet", "--silent", "--files-with-matches",
              "--files-without-match", "--files-without-matches", "--brief"}
# A word that may name a secret file: the argv rules are skipped without one.
SECRET_HINT = re.compile(
    r"\.env|\.dev\.vars|\.pem|\.key|id_(?:rsa|dsa|ecdsa|ed25519)|\.netrc|credentials")
# `< file`, with the file a plain path, quoted or not, and then the end of the word,
# so `x < ".env.local",` in the body of a here-document is not read as a redirect.
INPUT_REDIRECT = re.compile(r"(?<!<)<[ \t]*([\"']?)([\w./~@+$-]+)\1(?=[\s;&|)]|$)")


def is_secret_file(word: str) -> bool:
    word = word.strip("'\"")
    name = word.rsplit("/", 1)[-1]
    return (is_env_file(name) or name in SECRET_NAMES or name.endswith((".pem", ".key"))
            or word.endswith(".aws/credentials"))


def prints_secret_file(argvs) -> bool:
    """A reader as the command, or after a wrapper (`sudo cat .env`), with a secret
    file among its arguments."""
    for argv in argvs:
        start = 0
        while start < len(argv) and argv[start] in RESERVED:
            start += 1
        argv = argv[start:]
        lead = lead_index(argv)
        if lead == len(argv):
            continue
        wrapped = command_name(argv[lead]) in WRAPPERS | {"ssh"}
        for i in range(lead, len(argv)):
            reader = command_name(argv[i])
            if reader in READERS and (i == lead or wrapped):
                if any(is_secret_file(a) for a in operands(reader, argv[i + 1:])):
                    return True
                break
    return False


def operands(reader: str, args) -> list:
    """The file operands of a reader that prints file content: none under a quiet
    option or `sed -i`, and a searcher's pattern left out
    (`git ls-files | grep -x .env`)."""
    options = [a for a in args if a.startswith("-")]
    short = [a[1:] for a in options if not a.startswith("--")]
    if reader == "sed" and ("--in-place" in options or any("i" in s for s in short)
                            or any(a.startswith("--in-place=") for a in options)):
        return []
    quiet = set(QUIET_SHORT.get(reader, ""))
    if quiet and any(
            a in QUIET_LONG or (not a.startswith("--") and quiet & set(a[1:]))
            for a in options):
        return []
    words = [a for a in args if not a.startswith("-")]
    if reader in SEARCHERS and not (
            any(a.split("=", 1)[0] in PATTERN_LONG for a in options)
            or any("e" in s or "f" in s for s in short)):
        words = words[1:]
    return words


def redirects_secret_file(text: str) -> bool:
    """`cat < .env`: the argv split drops a redirection's target, so check it here."""
    return any(is_secret_file(m.group(2)) for m in INPUT_REDIRECT.finditer(text))


# --- systemctl show (text-based) ---------------------------------------------------
# The words after `systemctl show`, to the end of the command: through the `&` of a
# redirection (`2>&1`, `&>file`), and up to a comment, whose words are no options, or
# to a substitution, which is read as a command of its own.
# Line continuations are joined before it is used.
SYSTEMCTL_SHOW = re.compile(
    r"\bsystemctl\s+show\b((?:[^\n;&|()`#]|(?<=\S)#|(?<=>)&|&(?=>))*)", re.I)
# Options that take no value and choose no property.
SYSTEMCTL_PLAIN_OPTIONS = {"--no-pager", "--value", "--user", "--system", "--full",
                           "-l", "--all", "-a", "-q", "--quiet"}
QUOTE_OR_ESCAPE = re.compile(r"""\\.|['"]""", re.S)


def systemctl_shows_environment(text: str) -> bool:
    """`systemctl show`, unless it names the properties to print and none of them is
    an Environment or credential one: `systemctl show -p ActiveState,SubState nginx` is how a
    unit's state is read. A property list the hook can't read, such as a variable
    (`-p "$PROPS"`), counts as one that may name it.

    The command ends where the quoted string it stands in ends
    (`ssh host 'systemctl show unit' -p 22`); quotes inside it only wrap its words
    (`ssh host "systemctl show -p ActiveState 'unit' -p Environment"`)."""
    text = text.replace("\\\n", " ")
    quote, pos = "", 0  # the quote that is open at pos
    for m in SYSTEMCTL_SHOW.finditer(text):
        for q in QUOTE_OR_ESCAPE.finditer(text, pos, m.start()):
            mark = q.group()[-1] if quote == "'" else q.group()
            if mark == quote:
                quote = ""
            elif not quote and mark in "'\"":
                quote = mark
        pos = m.start()
        # Read it both ways: the quote tracking above is off when a quote character
        # stands in a comment, and then the list goes on past the cut.
        readings = {m.group(1), m.group(1).partition(quote)[0] if quote else m.group(1)}
        if not all(names_safe_properties(args) for args in readings):
            return True
        # Where the words stop short of the line's end (a substitution, a `;` inside
        # a quoted name, a `#` that is not a comment after all), a selector may
        # follow that the reading above did not see.
        line_end = text.find("\n", m.end())
        if "environment" in text[m.end():len(text) if line_end < 0 else line_end].lower():
            return True
    return False


def names_safe_properties(args: str) -> bool:
    """True if these words after `systemctl show` name the properties to print, none
    is an Environment or credential one, and every option among them is one the hook knows: a
    clustered or shortened option (`-ap`, `--prop`) may name a property unseen."""
    if re.search(r"""(['"])\1""", args):
        return False  # an empty word: the value of a -p before it would be read wrong
    words = iter(args.replace("'", "").replace('"', "").split())
    named = []
    for word in words:
        if word in ("-p", "-P", "--property"):
            named.append(next(words, ""))
        elif word.startswith("--property="):
            named.append(word.partition("=")[2])
        elif re.fullmatch(r"-[pP].+", word):
            named.append(word[2:])
        elif word.startswith("-") and word not in SYSTEMCTL_PLAIN_OPTIONS:
            return False
    return bool(named) and all(
        re.fullmatch(r"[\w,]+", names) and not re.search("environment|credential", names, re.I)
        for names in named)


SECRET_FILE_REASON = (
    "This prints a file that holds secrets (.env, .dev.vars, a private key, .netrc, cloud "
    "credentials). List the names with `cut -d= -f1 .env`, read a template such as "
    "`.env.example`, or ask the user for the one value needed."
)


KUBECTL_REASON = (
    "`kubectl get secret -o yaml/json` prints base64-encoded secret values. "
    "For existence checks use `kubectl get secret <name>` without -o; for a "
    "single field decode with `--template` or a narrow jsonpath."
)

# (matcher(text) -> bool, deny reason): run on the raw and the shell-unquoted text.
TEXT_RULES = [
    (
        systemctl_shows_environment,
        "`systemctl show` dumps every unit property including Environment= values "
        "that may carry API keys. Name the properties needed (`systemctl show -p "
        "ActiveState,SubState <unit>`), or use `systemctl is-active`, `systemctl "
        "is-enabled`, or `systemctl status --no-pager -n 0` (omits Environment).",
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
        re.compile(r"\bop(?:-agent)?\s+(?:read|item\s+get)\b", re.I).search,
        "`op read` / `op item get` retrieves secret values from 1Password into the "
        "shell. Don't fetch secret values into the transcript; ask the user to paste "
        "the value directly when actually needed.",
    ),
    (
        # op-agent's service account token. Without -w/-g, `security` prints only
        # the item's attributes, which is a safe existence check.
        lambda text: all(
            re.search(p, text)
            for p in (
                r"\bsecurity\s+find-generic-password\b",
                r"\bop-service-account\b",
                r"(?<!\S)-[a-zA-Z]*[wg]",
            )
        ),
        "That prints the 1Password service account token stored for op-agent. "
        "Run `op-agent run --env-file=... -- <cmd>` to use the secrets it reaches "
        "instead; check the item exists with `security find-generic-password -s "
        "op-service-account` (no -w).",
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
    (redirects_secret_file, SECRET_FILE_REASON),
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
    (prints_secret_file, SECRET_FILE_REASON),
]


# --- text that is only data -------------------------------------------------------
# Options of `git commit`, `git tag`, `git notes` and of `gh pr`, `gh issue`,
# `gh release` whose value is text: with the value attached, and as the word before it.
MESSAGE_ATTACHED = {"git": re.compile(r"--message=|-[aqsvne]*m."),
                    "gh": re.compile(r"--(?:title|body|notes)=|-[tbn].")}
MESSAGE_BEFORE = {"git": re.compile(r"--message|-[aqsvne]*m"),
                  "gh": re.compile(r"--(?:title|body|notes)|-[tbn]")}

# What a Python script on a here-document may use and still be known to run no command.
# Anything else, such as os, subprocess or a module of the project, leaves its text in.
PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?")
PYTHON_OPTIONS = re.compile(r"-[IBEsSuq]+|-")
PYTHON_MODULES = {"ast", "collections", "csv", "datetime", "difflib", "hashlib", "html",
                  "itertools", "json", "math", "pathlib", "re", "string", "sys", "textwrap", "time"}
PYTHON_UNKNOWN = {"__builtins__", "__import__", "__loader__", "__spec__", "breakpoint", "compile",
                  "delattr", "eval", "exec", "getattr", "globals", "locals", "setattr", "vars"}
# Attributes that reach another module, or give a file another name.
PYTHON_UNKNOWN_ATTRIBUTES = {"os", "sys", "io", "builtins", "modules", "system", "popen",
                             "rename", "symlink_to", "hardlink_to", "link_to", "move", "copy_into",
                             "move_into"}
PYTHON_PATHS = {"Path", "PosixPath"}
PYTHON_OPENERS = {"open", "read_text", "read_bytes", "write_text", "write_bytes"}
# Past these a line is judged whole: a deep or long one can crash Python's own parser, or
# take the reader so long that the hook times out, which lets the line through.
MAX_LINE = 20_000
MAX_WORK = 50_000  # words compared with the files that the line writes
# What the reader does not follow: `$_`, the last word of the command before, and a
# carriage return, which a shell does not take for the end of a word.
NOT_FOLLOWED = re.compile(r"\$_(?!\w)|\$\{_\W|\r")
# Options of a search whose value is the next word, so it isn't read as the pattern.
SEARCH_VALUE = {"-A", "-B", "-C", "-m", "--include", "--exclude", "--exclude-dir"}
RG_VALUE = {"-A", "-B", "-C", "-m", "-g", "--glob", "-t", "--type"}


def python_writes(source: str):
    """(files a Python script opens, files it writes), or None unless it is clear that it
    runs no command and which files those are: each has to be named by a plain string."""
    if re.search(r"[\f\0]", source):
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        nodes = list(ast.walk(ast.parse(source)))

    def path(node):
        """node without the `Path()` around it."""
        while (isinstance(node, ast.Call) and len(node.args) == 1 and not node.keywords
               and getattr(node.func, "attr", getattr(node.func, "id", "")) == "Path"):
            node = node.args[0]
        return node

    # What each name is set to: plain strings, or None for anything else.
    values, known = {}, set()

    def bind(target, sources):
        if isinstance(target, ast.Name):
            known.add(id(target))
            values.setdefault(target.id, set()).update(
                getattr(path(node), "value", None) if isinstance(path(node), ast.Constant) else None
                for node in sources)

    for node in nodes:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                bind(target, [node.value])
        elif isinstance(node, ast.For) and isinstance(node.iter, (ast.Tuple, ast.List)):
            bind(node.target, node.iter.elts)
    for node in nodes:  # a parameter, an import, `with ... as`, `+=`
        names = [getattr(node, field, None) for field in ("arg", "name", "asname")]
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load) and id(node) not in known:
            names.append(node.id)
        for name in names:
            if isinstance(name, str):
                values.setdefault(name, set()).add(None)

    called = {id(node.func) for node in nodes if isinstance(node, ast.Call)}
    opened, written = set(), set()
    for node in nodes:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            modules = ([a.name for a in node.names] if isinstance(node, ast.Import)
                       else [node.module or ""])
            if not PYTHON_MODULES.issuperset(modules) or isinstance(node, ast.ImportFrom) and any(
                    a.name in PYTHON_UNKNOWN_ATTRIBUTES | {"*"}
                    or a.asname and a.name in PYTHON_PATHS for a in node.names):
                return None
        elif isinstance(node, ast.Name):
            if node.id in PYTHON_UNKNOWN or (
                    node.id in PYTHON_PATHS | {"open"} and id(node) not in called):
                return None
        elif isinstance(node, ast.Attribute):
            if (node.attr in PYTHON_UNKNOWN_ATTRIBUTES or node.attr.startswith("__")
                    or node.attr in PYTHON_PATHS | PYTHON_OPENERS and id(node) not in called):
                return None
        elif isinstance(node, ast.Call):
            is_method = isinstance(node.func, ast.Attribute)
            name = node.func.attr if is_method else getattr(node.func, "id", "")
            if is_method and (name == "replace" and (len(node.args) < 2 or node.keywords)
                              or name == "copy" and (node.args or node.keywords)):
                return None  # a Path's, not a string's or a dict's
            if name not in PYTHON_OPENERS:
                continue
            target = path(node.func.value if is_method else node.args[0] if node.args else None)
            files = ({target.value} if isinstance(target, ast.Constant)
                     else values.get(target.id, {None}) if isinstance(target, ast.Name) else {None})
            if not all(isinstance(f, str) and not re.search(r"\s", f) for f in files):
                return None
            opened |= files
            modes = node.args[0 if is_method else 1:][:1] + [
                k.value for k in node.keywords if k.arg in ("mode", None)]
            if name.startswith("write") or name == "open" and not all(
                    isinstance(m, ast.Constant) and isinstance(m.value, str)
                    and not set(m.value) & set("wax+") for m in modes):
                written |= files
    return None if written and "#!" in source else (opened, written)


def python_script(source: str):
    """(files a Python script writes, spans of its text), or None when its text may be
    more than text. The name of each file it opens has to be in what is left of it."""
    files = python_writes(source)
    if files is None:
        return None
    spans, left, pos = python_text(source), "", 0
    for start, end in spans:
        left, pos = left + source[pos:start] + "\n", end
    left += source[pos:]
    return (files[1], spans) if all(f in left for f in files[0]) else None


def python_text(source: str) -> list:
    """Spans of a Python script that are text: comments, and strings with a space or a
    line break in them. Any other string stays, since it may name a file the script
    prints, and so does an f-string."""
    starts = [0]
    for line in source.split("\n"):
        starts.append(starts[-1] + len(line) + 1)
    spans = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        kind = tokenize.tok_name[token.type]
        if kind == "COMMENT" or kind == "STRING" and re.search(r"\s", token.string) and not re.match(
                "[a-z]*f", token.string, re.I):
            start = starts[token.start[0] - 1] + token.start[1]
            end = starts[token.end[0] - 1] + token.end[1]
            if source[start:end] != token.string:
                raise ValueError("a token that is not where Python says it is")
            spans.append((start, end))
    return spans


class Command(Simple):
    script = None  # python_script() of a Python here-document

    def text_from(self, git_subs=GIT_TEXT_SUBS):
        return super().text_from(git_subs) if self.script is None else len(self.words)

    def text_words(self) -> set:
        """Indexes of the words whose quoted text is only text to this command, and
        names no file that it reads."""
        first, name = self.text_from(), self.name()
        if first is None:
            return set()
        values = [w.value for w in self.words]
        if name in PRINTERS:
            return set(range(first, len(values)))
        if name in TEXT_SEARCHERS:
            options = [v for v in values[first:] if v.startswith("-")]
            # With one of these the first operand is a file. ("--" begins both names.)
            if any(long.startswith(o.partition("=")[0]) for o in options
                   for long in ("--regexp", "--file")) or any(
                    set("ef") & set(o) for o in options if not o.startswith("--")):
                return set()
            takes_value = RG_VALUE if name == "rg" else SEARCH_VALUE
            return set([i for i in range(first, len(values)) if not values[i].startswith("-")
                        and values[i - 1] not in takes_value][:1])
        if name not in MESSAGE_BEFORE:
            return set()
        return {i for i in range(first, len(values))
                if MESSAGE_ATTACHED[name].match(values[i])
                or i > first and MESSAGE_BEFORE[name].fullmatch(values[i - 1])}


@functools.lru_cache(maxsize=None)
def real_path(directory: str) -> str:
    return os.path.realpath(directory).lower().rstrip("/") + "/"


class StoredText(Reader):
    """Finds the text on a command line that is only printed, stored or searched for."""
    simple = Command
    work = 0

    def find_data(self):
        for c in self.commands:
            self.read_script(c)
        super().find_data()

    def read_script(self, c):
        """Set c.script if c is a Python here-document that runs no command."""
        if (c.lead() or not PYTHON.fullmatch(c.name()) or c.inputs or c.strings
                or len(c.heredocs) != 1 or c.heredocs[0].expands or c.heredocs[0].strips_tabs
                or not all(PYTHON_OPTIONS.fullmatch(w.value) for w in c.words[1:])):
            return
        try:
            c.script = python_script(self.cmd[slice(*c.heredocs[0].body)])
        except (SyntaxError, ValueError):
            return

    @staticmethod
    def files_written(pipeline):
        files = Reader.files_written(pipeline)
        for c in pipeline:
            values = [w.value for w in c.words]
            if c.name() == "tee" and "--" in values:
                files += [w for w in c.words[values.index("--") + 1:] if w.value.startswith("-")]
            for name in c.script[0] if c.script else ():
                file = Word(0)
                file.value = name
                files.append(file)
        return files

    def goes_nowhere(self, command):
        # Text a substitution hands to a word that names a file: `cat "$(echo ...)"`.
        if command.pipeline[-1].stdout is None and isinstance(command.context, tuple):
            host, index = command.context
            if host is None or index not in host.text_words():
                return False
        return super().goes_nowhere(command)

    def may_run(self, file, pipeline):
        # Only a file named like a note is clearly for reading. A script that dumps a
        # secret is stopped where it is written: the command that runs it later does not
        # show what is in it.
        if (not NOTE.search(file.value) or UNKNOWN.search(file.name)
                or any(self.cmd.startswith("#!", h.body[0]) for c in pipeline for h in c.heredocs)
                or any(w.value.startswith("#!") for c in pipeline for w in c.words)):
            return True
        self.work += sum(len(c.words) + 1 for c in self.commands)
        if self.work > MAX_WORK:
            raise Unsure("too much to compare")
        return super().may_run(file, pipeline)

    def glob_matches(self, word, file):
        """False too when the glob is in a directory that the file is not under."""
        if not super().glob_matches(word, file):
            return False
        globbed, directory = word.value.rpartition("/")[0], self.directory(file)
        if not globbed.startswith("/") or UNKNOWN.search(globbed) or not directory:
            return True
        return real_path(directory).startswith(real_path(globbed))

    def directory(self, file):
        """The absolute directory file is written in, or None when the hook can't tell:
        its own, or that of the only `cd` on the line, which begins it and is
        joined to what follows by `&&`."""
        path = os.path.dirname(file.value)
        if not path.startswith("/"):
            moves = [c for c in self.commands if c.name() in MOVERS]
            first = self.commands[0]
            if (moves != [first] or first.context or first.lead() or len(first.words) != 2
                    or not re.match(r"\s*&&", self.cmd[first.words[1].end:])):
                return None
            path = os.path.join(first.words[1].value, path)
        return path if path.startswith("/") and not UNKNOWN.search(path) else None

    def without_text(self) -> str:
        """The command line without that text and without comments."""
        cuts = [(start, end, "") for start, end in self.comments]
        for c in self.commands:
            if id(c) not in self.data:
                continue
            cuts += [(start, end, "_") for i in c.text_words() for start, end in c.words[i].literals]
            for heredoc in c.heredocs:
                if c.script is None:
                    cuts += self.body_cuts(heredoc)
                    continue
                offset = heredoc.body[0]
                cuts += [(offset + start, offset + end, "_")
                         for start, end in c.script[1]]
        # The rules stop at the end of a command or a line: leave what ends one.
        cuts = [(start, end, new + ";" * bool(set(self.cmd[start:end]) & set(";|&"))
                 + "\n" * ("\n" in self.cmd[start:end])) for start, end, new in cuts]
        return self.render(0, len(self.cmd), sorted(cuts), None)


def without_stored_text(raw: str) -> str:
    """The command line as typed, without the text that is only data; all of it when the
    reader is unsure of it or fails."""
    try:
        if len(raw) <= MAX_LINE and not NOT_FOLLOWED.search(raw):
            return joined(StoredText(raw).without_text())
    except Exception:
        pass
    return joined(raw)


READ_REASON = (
    "This file holds secrets (.env, .dev.vars, a private key, .netrc, cloud "
    "credentials). Read a template such as `.env.example`, or ask the user for the "
    "one value needed."
)


def find_dump(cmd: str):
    """Why this command is denied, or None."""
    # Also match the shell-unquoted text, so quoting (`-o 'json'`,
    # `/proc/self/env"iron"`) can't hide a command from patterns written plain.
    texts = [cmd]
    try:
        texts.append(" ".join(split_words(cmd)))
    except ValueError:
        pass  # unbalanced quotes: match the raw text only

    for matches, reason in TEXT_RULES:
        if any(matches(t) for t in texts):
            return reason

    # The argv rules only fire on a kubectl or ps word or a secret file's name.
    # Splitting drops only quotes and backslashes from inside a word, so a command
    # without those once quotes and backslashes are removed has nothing for them:
    # skip the split.
    bare = cmd.translate({ord('"'): None, ord("'"): None, ord("\\"): None})
    if ("kubectl" not in bare and not re.search(r"\bps\b", bare)
            and not SECRET_HINT.search(bare)):
        return None
    argvs = list(command_argvs(cmd))
    for matches, reason in ARGV_RULES:
        if matches(argvs):
            return reason
    return None


def main() -> None:
    # Fail open on malformed envelopes — better than spurious blocks.
    payload = read_payload()
    if payload.get("tool_name") in ("Read", "Grep"):
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            allow()
        # Grep's glob counts when it is a plain name, such as `.env.bak`.
        for key in ("file_path", "path", "glob"):
            path = tool_input.get(key)
            if isinstance(path, str) and is_secret_file(path):
                deny(READ_REASON, PREFIX)
        allow()
    cmd = bash_command(payload)
    if not cmd:
        allow()

    reason = find_dump(cmd)
    if reason:
        left = without_stored_text(payload["tool_input"]["command"])
        if left != cmd:
            reason = find_dump(left)
    if reason:
        deny(reason, PREFIX)
    # No match — silent passthrough.


if __name__ == "__main__":
    main()
