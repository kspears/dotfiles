#!/usr/bin/env python3
"""Pre-Bash hook: deny commands that plainly spill secrets.

Reads a PreToolUse JSON envelope on stdin; if the command matches any of the
known secret-dumping patterns, returns a permissionDecision=deny payload with
a short reason hinting at a safer alternative. Otherwise exits 0 silently so
the tool call proceeds.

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
in its length: a hook that times out lets the command through. (The shlex
unquoting in main() is not: it is quadratic in one very long unbroken word, and
can time out at a few MB.)
"""
import os
import re
import shlex
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from _hookio import (  # noqa: E402
    WRAPPERS, allow, bash_command, command_argvs, command_index, command_name, deny,
    is_env_file, lead_index, quoted_substitutions, read_payload, strip_file_heredocs,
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
        wrapped = command_name(argv[lead]) in WRAPPERS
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
        lead = command_index(argv)
        if lead == len(argv):
            continue
        wrapped = command_name(argv[lead]) in WRAPPERS
        for i in range(lead, len(argv)):
            reader = command_name(argv[i])
            if reader in READERS and (i == lead or wrapped):
                if any(is_secret_file(a) for a in operands(reader, argv[i + 1:])):
                    return True
                break
    return False


def pattern_from_option(args) -> bool:
    """True if an option gives a searcher its pattern, so no operand is one."""
    return any(
        a.split("=", 1)[0] in PATTERN_LONG if a.startswith("--")
        else a.startswith("-") and ("e" in a or "f" in a)
        for a in args)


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
    if reader in SEARCHERS and not pattern_from_option(args):
        words = words[1:]
    return words


def redirects_secret_file(text: str) -> bool:
    """`cat < .env`: the argv split drops a redirection's target, so check it here."""
    return any(is_secret_file(m.group(2)) for m in INPUT_REDIRECT.finditer(text))


# --- words that are only ever data ----------------------------------------------
# The text rules read the whole command line, so they also fire on text that names a
# command without running it. Two kinds of word are plain data and are taken out
# first: the pattern a text search is given (`grep 'systemctl show' notes.md`) and
# the message of a `git commit`. A `sed` script or `jq` filter is not one: it can
# name a file to read (`sed 1r FILE`) or the environment (`jq env`).
#
# One redirection, shell word (quoted parts included), or character that ends a
# simple command.
SHELL_TOKEN = re.compile(
    r"""(?P<redirect>\d*(?:&>>?|>>?&?|<&?)\d*-?)"""
    r"""|(?P<word>(?:[^\s;&|()<>`'"\\]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")+)"""
    r"""|(?P<end>[;&|()`\n])""", re.S)
DATA_HINT = re.compile(r"\b(?:e?grep|fgrep|rg|ag|commit)\b")
TEXT_SEARCHERS = SEARCHERS - {"sed", "jq"}
PATTERN_OPTS = {"-e", "--regexp", "--expression"}
MESSAGE_OPT = re.compile(r"--message|-[a-zA-Z]*m")
MESSAGE_ATTACHED = re.compile(r"--message=.*|-[a-zA-Z]*m.+", re.S)
# A here-document whose delimiter is not quoted: the shell runs the `$(...)` in its
# body, which quoted_substitutions() does not look for.
EXPANDED_HEREDOC = re.compile(r"<<-?[ \t]*[A-Za-z_]")


def simple_commands(cmd: str):
    """The words of each simple command on the command line, each as
    (word, start, end), without redirections and the files they name. Commands
    inside another command's quoted argument are not split out."""
    words, target = [], False
    for m in SHELL_TOKEN.finditer(cmd):
        if m["end"]:
            if words:
                yield words
            words, target = [], False
        elif m["redirect"]:
            # `2>&1` names its target itself; after `>` or `2>` it is the next word.
            target = not (m["redirect"][-1].isdigit() or m["redirect"].endswith("-"))
        elif target:
            target = False
        else:
            words.append((m["word"], m.start(), m.end()))
    if words:
        yield words


def unquoted(word: str) -> str:
    if not any(c in word for c in "'\"\\"):
        return word  # also keeps shlex, which is slow on one very long word, off it
    try:
        parts = shlex.split(word)
    except ValueError:
        return word
    return parts[0] if parts else ""


def data_spans(words):
    """(start, end) of the words of one simple command that are data: a text
    search's pattern, or a `git commit` message."""
    plain = [unquoted(w) for w, _, _ in words]
    lead = command_index(plain)
    if lead >= len(plain):
        return
    name = command_name(plain[lead])
    args = range(lead + 1, len(plain))
    if name in TEXT_SEARCHERS:
        if pattern_from_option(plain[lead + 1:]):
            # The pattern comes from an option: only the word after -e is one.
            chosen = [i for i in args if plain[i - 1] in PATTERN_OPTS]
        else:
            # The first operand; after `--` that is the next word, dash or not.
            options_end = plain.index("--", lead + 1) if "--" in plain[lead + 1:] else len(plain)
            chosen = ([i for i in range(lead + 1, options_end) if not plain[i].startswith("-")]
                      or [i for i in (options_end + 1,) if i < len(plain)])[:1]
    elif name == "git" and "commit" in plain[lead + 1:]:
        after = range(plain.index("commit", lead + 1) + 1, len(plain))
        chosen = [i for i in after if (MESSAGE_OPT.fullmatch(plain[i - 1])
                                       or MESSAGE_ATTACHED.fullmatch(plain[i]))
                  and not EXPANDED_HEREDOC.search(words[i][0])]
    else:
        return
    for i in chosen:
        yield words[i][1], words[i][2]


def without_data_words(cmd: str) -> str:
    """cmd with each data word replaced by `_`. A `$(...)` or backtick substitution
    inside one still runs, so its text is kept."""
    if not DATA_HINT.search(cmd):
        return cmd
    out, kept = [], 0
    for words in simple_commands(cmd):
        for start, end in data_spans(words):
            ran = "".join(f" $({inner})" for inner in quoted_substitutions(cmd[start:end]))
            out += [cmd[kept:start], "_", ran]
            kept = end
    return "".join(out) + cmd[kept:]


# --- systemctl show (text-based) ---------------------------------------------------
# The words after `systemctl show`, to the end of the command: through the `&` of a
# redirection (`2>&1`, `&>file`). Line continuations are joined before it is used.
SYSTEMCTL_SHOW = re.compile(r"\bsystemctl\s+show\b((?:[^\n;&|)`]|(?<=>)&|&(?=>))*)", re.I)
# Options that take no value and choose no property.
SYSTEMCTL_PLAIN_OPTIONS = {"--no-pager", "--value", "--user", "--system", "--full",
                           "-l", "--all", "-a", "-q", "--quiet"}
QUOTE_OR_ESCAPE = re.compile(r"""\\.|['"]""", re.S)


def systemctl_shows_environment(text: str) -> bool:
    """`systemctl show`, unless it names the properties to print and none of them is
    an Environment one: `systemctl show -p ActiveState,SubState nginx` is how a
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
        # a quoted name), a selector may follow that the reading above did not see.
        line_end = text.find("\n", m.end())
        if "environment" in text[m.end():len(text) if line_end < 0 else line_end].lower():
            return True
    return False


def names_safe_properties(args: str) -> bool:
    """True if these words after `systemctl show` name the properties to print, none
    is an Environment one, and every option among them is one the hook knows: a
    clustered or shortened option (`-ap`, `--prop`) may name a property unseen."""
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
    return bool(named) and all(re.fullmatch(r"[\w,]+", names)
                               and "environment" not in names.lower() for names in named)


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
        # ssh and env as words of their own: not `~/.ssh/config`, `--env-file`,
        # `.env` or `env.sh`. `env <program>` runs the program and prints nothing.
        head_then_tail(
            re.compile(r"(?<![\w.-])ssh(?![\w./-])", re.I),
            re.compile(r"(?<![\w.-])(?:printenv\b|env\b(?![.\-/])(?![ \t]+[A-Z_./~]))"
                       r"(?!\s*[A-Z_]+=)", re.I),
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


READ_REASON = (
    "This file holds secrets (.env, .dev.vars, a private key, .netrc, cloud "
    "credentials). Read a template such as `.env.example`, or ask the user for the "
    "one value needed."
)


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
    # A here-document that only writes a file holds text, not commands.
    cmd = strip_file_heredocs(bash_command(payload))
    if not cmd:
        allow()

    # The text rules read the command line without its data words. Also match the
    # shell-unquoted text, so quoting (`-o 'json'`, `/proc/self/env"iron"`) can't
    # hide a command from patterns written plain.
    texts = [cmd]
    try:
        words = shlex.split(cmd)
        text = without_data_words(cmd)
        if text != cmd:
            texts = [text]
            words = shlex.split(text)
        texts.append(" ".join(words))
    except ValueError:
        # Unbalanced quotes: match the raw text only. Where cmd itself has them, its
        # words can't be told apart, so none is dropped.
        pass

    for matches, reason in TEXT_RULES:
        if any(matches(t) for t in texts):
            deny(reason, PREFIX)

    # The argv rules only fire on a kubectl or ps word or a secret file's name.
    # Splitting drops only quotes and backslashes from inside a word, so a command
    # without those once quotes and backslashes are removed has nothing for them:
    # skip the split.
    bare = cmd.translate({ord('"'): None, ord("'"): None, ord("\\"): None})
    if ("kubectl" not in bare and not re.search(r"\bps\b", bare)
            and not SECRET_HINT.search(bare)):
        return
    argvs = list(command_argvs(cmd))
    for matches, reason in ARGV_RULES:
        if matches(argvs):
            deny(reason, PREFIX)
    # No match — silent passthrough.


if __name__ == "__main__":
    main()
