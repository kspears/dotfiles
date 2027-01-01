#!/usr/bin/env python3
"""Pre-Bash hook: enforce git-safety rules the allowlist would otherwise auto-approve.

Reads a PreToolUse JSON envelope on stdin. Denies (with a short reason) commands
that violate four rules:

  1. Commit on main/master       — create a branch first (opt-out per repo). The
                                   first commit of a repository is allowed.
  2. Force push                  — --force / -f / --force-with-lease and their
                                   abbreviations, --mirror, +refspec, send-pack,
                                   config that makes a push force (a '+' push
                                   refspec or mirror mode: set now, or already
                                   stored when the push runs), and aliases,
                                   expanded with their call arguments.
  3. Destructive commands        — rm -rf, git reset --hard, git clean -fd,
                                   truncate, mkfs, dd of=/dev/*, DROP TABLE/DATABASE.
  4. Staging/committing secrets  — .env, *.pem, id_rsa, vault files, etc.

With --ask, rule 2 and rule 3 apart from mkfs and dd ask the user instead of
denying. Every check still runs on the whole command line first: if any rule
denies, the answer is that deny, and otherwise one ask lists every reason. Without
the flag every rule denies.

Anything in a scratchpad is deleted with `sweep-scratch.py --clear`, which checks
the path itself.

Rules 1 and 4 judge a commit or a `git add` in the directory the command line
starts in, with one exception: a line that begins with its one `cd /absolute/path`
is judged there (see followable). The hook does not emulate a shell, so any other
line (a second `cd`, a relative one, `git switch`, `&`) is judged from where it
starts, and always by the branch and the index as they are when the hook runs.

Detection is segment- and flag-aware so chains (`git add . && git commit`) and
global options (`git -C /path commit`) don't slip past. Text that is only data is
left out first (see Reader): a here-document or a quoted string that a command known
to run nothing prints or stores, where nothing on the line is seen to run a file it
goes to.
A command line the hook can't read is judged on all its words, so rules 2 and 3
still gate it. Fails OPEN on a malformed envelope or git errors — a spurious block
is worse than a missed edge case.
"""
import bisect
import fnmatch
import functools
import os
import re
import shlex
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from _hookio import (  # noqa: E402
    allow, bash_command, command_argvs, command_name, quoted_substitutions, read_payload,
)
from _hookio import ask as _ask  # noqa: E402
from _hookio import deny as _deny  # noqa: E402

GIT_TIMEOUT = 5  # seconds — a hung git must not stall every Bash call
# Set by --ask: rules the user may approve ask instead of denying.
ASK_MODE = "--ask" in sys.argv[1:]
ASKS = []  # their reasons, collected while every check runs
# Shell state while walking one command line: the working directory (from the
# envelope, then each `cd`), variables set with `export`, and aliases set with
# `git config`. Push config is read with these.
CWD = "."
SHELL_ENV = {}
NEW_ALIASES = {}
# The directory of the `cd` the line begins with, when followable() can follow it,
# or None. Only then is a commit or a `git add` judged anywhere but where the line
# starts.
RUNS_IN = None
DEFAULT_BRANCHES = ("main", "master")

# dd targets under /dev that are not disks.
NOT_A_DISK = re.compile(r"of=/dev/(?:null|zero|stdout|stderr|tty|fd/\d+)")
# A word that moves the shell's directory or git's branch, wherever it stands in
# the text of a command line.
STATE_WORD = re.compile(r"(?<![\w/.-])(?:cd|chdir|pushd|popd|switch|checkout)(?![\w/.=-])")
# The one `cd` the hook follows: first on the line, to an absolute path of plain
# characters (no quote, `~`, variable, glob or space), then `&&`, `;` or a newline.
HEAD_CD = re.compile(r"\s*cd[ \t]+(/[\w/.@+-]*)[ \t]*(?:&&|;|\n)")
# A `&` that is not half of `&&` or part of a redirection (`2>&1`, `&>file`). It puts
# the `&&` list before it in a subshell, so a `cd` in that list moves nothing.
LONE_AMPERSAND = re.compile(r"(?<![&>])&(?![&>])")
# What may join two commands of a line the hook follows. Anything else (`(`, `)`, a
# backtick) ends the following.
JOINTS = re.compile(r"(?:&&|\|\||[;|\n])*")
# Words that open or close a block of shell control flow, or a function.
BLOCK_WORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "for",
               "case", "select", "function", "coproc", "fi", "done", "esac"}
# A git command aimed at a repository other than the one its directory is in.
OTHER_REPOSITORY = re.compile(r"--git-dir|--work-tree|GIT_DIR=|GIT_WORK_TREE=")

# The only variables the hook's own git calls take from the command it is judging:
# those that decide which config git reads. Any other could make git run something
# before the command is approved (PATH, GIT_EXEC_PATH, DYLD_INSERT_LIBRARIES) or
# write a file (GIT_TRACE). GIT_CONFIG is left out because only `git config` obeys
# it, so it would hide config that the push itself reads.
CONFIG_ENV = re.compile(
    r"HOME|XDG_CONFIG_HOME|GIT_DIR|GIT_COMMON_DIR|GIT_WORK_TREE|GIT_CEILING_DIRECTORIES"
    r"|GIT_DISCOVERY_ACROSS_FILESYSTEM|GIT_CONFIG_(?:GLOBAL|SYSTEM|NOSYSTEM|PARAMETERS"
    r"|COUNT|KEY_\d+|VALUE_\d+)")
# Set last on every git call the hook makes: config it honours on purpose (through
# GIT_CONFIG_GLOBAL or HOME) could otherwise point trace2 at a file or socket.
NO_TRACE = {"GIT_TRACE2": "0", "GIT_TRACE2_EVENT": "0", "GIT_TRACE2_PERF": "0"}

# git global options that consume the FOLLOWING token as their argument; we skip
# both so the real subcommand isn't misread (e.g. `git -C /path commit`).
GIT_GLOBAL_ARG_OPTS = {
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path",
    "--super-prefix", "--config-env", "--attr-source",
}

SECRET_GLOBS = [
    ".env", ".env.*", "*.env",
    "*.pem", "*.key", "*.p12", "*.pfx",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "*vault*.yml", "*vault*.yaml",
    "*credentials*",
]

# Template/placeholder files that conventionally hold only dummy values and are
# meant to be committed — exempt them even when they match a secret glob
# (e.g. .env.example matches ".env.*").
EXAMPLE_GLOBS = [
    "*.example", "*.example.*",
    "*.sample", "*.sample.*",
    "*.template", "*.template.*",
    "*.dist", "*.tmpl",
]

# Commit-message flags whose VALUES we must not scan for destructive substrings.
# (Deliberately NOT -c/-C — those are global flags like `psql -c`/`bash -c` whose
# contents we DO want to inspect; git's commit-reuse -c/-C take a ref, not free text.)
MSG_FLAGS_WITH_ARG = {"-m", "--message", "-F", "--file"}

# Commands that EXECUTE SQL — DROP TABLE/DATABASE is only dangerous through one of
# these, so we scope the check to them (avoids blocking `grep "DROP TABLE"`).
SQL_CLIENTS = {"psql", "mysql", "mariadb", "sqlite3", "sqlite", "cockroach", "usql"}

# Config keys that can make a later plain `git push` force-update refs: a '+'
# push refspec, mirror mode, or an alias that expands to a forcing push. Section
# and key names are case-insensitive; the remote name may contain dots.
PUSH_KEY = re.compile(r"remote\..+\.push", re.I | re.S)
MIRROR_KEY = re.compile(r"remote\..+\.mirror", re.I | re.S)
ALIAS_KEY = re.compile(r"alias\..+", re.I | re.S)
FORCING_KEYS = (PUSH_KEY, MIRROR_KEY, ALIAS_KEY)
# Names a file that can hold any of them. Only --config-env hides the name from the
# hook; from -c or GIT_CONFIG_KEY_<n>, git reads the file when the hook asks it.
INCLUDE_KEY = re.compile(r"include(?:if\..+)?\.path", re.I | re.S)
FALSE ={"false", "no", "off", "0", ""}  # git's false spellings for a boolean
ENV_CONFIG_KEY = re.compile(r"GIT_CONFIG_KEY_\d+=(.*)", re.S)
ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.S)

# Global options that change which config git reads; passed through when the hook
# reads config the way the command would (other global options can print and exit).
CONFIG_SCOPE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
CONFIG_SCOPE_EQ = tuple(o + "=" for o in CONFIG_SCOPE_OPTS if o.startswith("--"))

# Subcommands that are never aliases (git ignores an alias that shadows a builtin),
# so the hook skips the alias lookup for them. Anything else is looked up.
GIT_BUILTINS = {
    "add", "am", "apply", "archive", "bisect", "blame", "branch", "bundle",
    "cat-file", "check-ignore", "checkout", "cherry-pick", "clean", "clone",
    "commit", "config", "describe", "diff", "fetch", "for-each-ref", "format-patch",
    "fsck", "gc", "grep", "help", "init", "log", "ls-files", "ls-remote", "ls-tree",
    "merge", "merge-base", "mv", "notes", "pull", "push", "rebase", "reflog",
    "remote", "reset", "restore", "rev-list", "rev-parse", "revert", "rm",
    "send-pack", "shortlog", "show", "show-ref", "sparse-checkout", "stash",
    "status", "submodule", "switch", "symbolic-ref", "tag", "update-index",
    "update-ref", "version", "worktree",
}
MAX_ALIAS_DEPTH = 8
# Aliases can call several aliases each, so expansions grow exponentially with depth;
# past this many in one command line the hook denies instead of timing out.
MAX_ALIAS_EXPANSIONS = 256
ALIAS_EXPANSIONS = [0]
# The last part of a config key; anything else (`git grep x src/`) can't be an alias.
ALIAS_NAME = re.compile(r"[A-Za-z][A-Za-z0-9-]*")

# Where git looks for the ref a short name such as `topic` names.
REF_PREFIXES = ("", "refs/", "refs/tags/", "refs/heads/", "refs/remotes/")

# git push options whose value is the next word, so it isn't read as the remote.
PUSH_VALUE_OPTS = {"-o", "--push-option", "--receive-pack", "--exec"}


def deny(reason: str) -> None:
    """Emit the PreToolUse deny envelope and exit: the rules nobody approves in chat."""
    _deny(reason, "blocked by git-safety hook: ")


def gate(what: str) -> None:
    """A rule the user may approve. Without --ask it denies and exits like deny().
    With --ask it notes the reason and returns, so the checks after it still run
    and a deny among them is not hidden behind the ask."""
    if not ASK_MODE:
        deny(what + " Disabled without explicit approval: if intentional, run it "
             "yourself in a terminal.")
    if what not in ASKS:
        ASKS.append(what)


def split_segments(command: str):
    """Split a compound command into segments on &&, ||, ;, |, and newlines."""
    return re.split(r"&&|\|\||;|\n|\|", command)


def tokenize(segment: str):
    """shlex-split a segment; return None if it can't be parsed."""
    try:
        return shlex.split(segment)
    except ValueError:
        return None


def is_git(token: str) -> bool:
    return command_name(token) == "git"


def parse_git(tokens):
    """Return (subcommand, repo_from_dash_C, args_after_subcommand, global_options)
    for a git invocation, else (None, None, [], []).

    Skips global options — including those that take a separate argument — so the
    first real subcommand is identified correctly.
    """
    n = len(tokens)
    for i, tok in enumerate(tokens):
        if not is_git(tok):
            continue
        repo_c = None
        j = i + 1
        while j < n:
            t = tokens[j]
            if t == "-C" and j + 1 < n:
                repo_c = tokens[j + 1]
                j += 2
                continue
            if t in GIT_GLOBAL_ARG_OPTS and j + 1 < n:
                j += 2
                continue
            if t.startswith("-"):  # standalone global flag (e.g. --no-pager) or --opt=val
                j += 1
                continue
            return t, repo_c, tokens[j + 1:], tokens[i + 1:j]  # first bare token = subcommand
        return None, repo_c, [], tokens[i + 1:]
    return None, None, [], []


def start_dir(envelope) -> str:
    """Where the command line starts running."""
    cwd = envelope.get("cwd")
    if isinstance(cwd, str) and cwd:
        return cwd
    return os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()


def resolve_repo(repo_c, start: str) -> str:
    """The directory a git command runs in: its -C, or without one the directory
    the line starts in. On a line followable() follows, both are read from the
    directory of the `cd` it begins with. A -C the hook can't read or that isn't
    there is returned as it is: the hook's own git call fails there and the commit
    is allowed, as it always has been."""
    if RUNS_IN:
        return os.path.join(RUNS_IN, repo_c) if repo_c else RUNS_IN
    return repo_c or start


def run_git(repo: str, *args, env=None):
    """Run a git command in repo; return stripped stdout, or None on any failure.

    git is found on the hook's own PATH. `env` adds variables from the command being
    judged, so it may only hold CONFIG_ENV names.
    """
    own_env = {k: v for k, v in os.environ.items() if k != "GIT_CONFIG"}
    try:
        res = subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True, text=True, timeout=GIT_TIMEOUT,
            env={**own_env, **(env or {}), **NO_TRACE},
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if res.returncode != 0:
        return None
    return res.stdout.strip()


VAULT_MAGIC = "$ANSIBLE_VAULT;"


def is_vault_ciphertext(text) -> bool:
    """True if text is an ansible-vault encrypted payload (its 1.x header line)."""
    return isinstance(text, str) and text.lstrip().startswith(VAULT_MAGIC)


def read_head(path: str):
    """First line of a file on disk, or None if unreadable."""
    try:
        with open(path, "r", errors="replace") as fh:
            return fh.readline()
    except OSError:
        return None


def encrypted_vault(p: str, repo=None, check_staged=True) -> bool:
    """True if the bytes actually being committed/staged are vault ciphertext.

    For a commit, the staged blob is authoritative — that is what gets recorded, and
    it can differ from disk (stage plaintext, then encrypt the working copy). For
    `git add` the staged blob is the *previous* content, so only disk is meaningful;
    callers pass check_staged=False there.
    """
    if repo and check_staged:
        staged = run_git(repo, "show", ":" + p)
        if staged is not None:
            return is_vault_ciphertext(staged)
    for cand in ([os.path.join(repo, p)] if repo else []) + [p]:
        head = read_head(cand)
        if head is not None:
            return is_vault_ciphertext(head)
    return False


def secret_paths(paths, repo=None, check_staged=True):
    """Return the subset of paths whose basename/path matches a secret glob."""
    hits = []
    for p in paths:
        base = p.rsplit("/", 1)[-1]
        if any(fnmatch.fnmatch(base, g) or fnmatch.fnmatch(p, g) for g in EXAMPLE_GLOBS):
            continue
        if any(fnmatch.fnmatch(base, g) or fnmatch.fnmatch(p, g) for g in SECRET_GLOBS):
            # An ansible-vault file is encrypted at rest and belongs in git; a
            # plaintext one matching the same glob still gets blocked.
            if encrypted_vault(p, repo, check_staged):
                continue
            hits.append(p)
    return hits


# --- flag helpers ----------------------------------------------------------
def short_letters(tok: str) -> str:
    """For a short-flag cluster like '-rf' return 'rf'; '' for long/non-flags."""
    if tok.startswith("-") and not tok.startswith("--"):
        return tok[1:]
    return ""


def has_recursive(flags) -> bool:
    return any("--recursive" == f or ("r" in short_letters(f)) or ("R" in short_letters(f))
               for f in flags)


def long_opt(arg: str):
    """(name, value) for a `--name[=value]` argument, else ("", "")."""
    if not arg.startswith("--"):
        return "", ""
    name, _, value = arg[2:].partition("=")
    return name, value


def abbreviates(name: str, option: str) -> bool:
    """git accepts any unambiguous prefix of a long option: --mi is --mirror."""
    return bool(name) and option.startswith(name)


def has_force(flags) -> bool:
    return any("--force" == f or ("f" in short_letters(f)) for f in flags)


# --- checks ----------------------------------------------------------------
@functools.lru_cache(maxsize=None)
def repo_root(repo: str) -> str:
    """One name per working tree, wherever inside it a command runs."""
    return run_git(repo, "rev-parse", "--show-toplevel") or os.path.realpath(repo)


def check_commit_on_main(repo: str):
    root = repo_root(repo)
    sentinel = os.path.join(".claude", "allow-main-commits")
    if any(os.path.exists(os.path.join(d, sentinel)) for d in (repo, root)):
        return
    branch = run_git(repo, "symbolic-ref", "--short", "HEAD")
    if branch not in DEFAULT_BRANCHES:
        return
    if (run_git(repo, "rev-parse", "--verify", "-q", "HEAD") is None
            and run_git(repo, "for-each-ref", "--count=1") == ""):
        return  # no commit and no ref: a new repository's first commit goes here
    deny(
        f"this would commit directly to '{branch}'. Create a feature branch first "
        f"(git switch -c fix/... or feat/...) and commit there. To exempt this repo, "
        f"create {sentinel}."
    )


def check_staged_secrets(repo: str, amend_all: bool):
    names = run_git(repo, "diff", "--cached", "--name-only")
    paths = names.splitlines() if names else []
    if amend_all:
        unstaged = run_git(repo, "diff", "--name-only")
        if unstaged:
            paths += unstaged.splitlines()
    hits = secret_paths(paths, repo)
    if hits:
        deny(
            "this commit includes secret-shaped files: " + ", ".join(sorted(set(hits)))
            + ". Remove them from the index (git restore --staged <f>) and add them to "
            ".gitignore — secrets belong in 1Password / Ansible Vault, not git."
        )


def check_force_push(flags, push_args):
    """One reason per push is enough: return at the first."""
    for f in flags:
        if f in ("--force", "--force-with-lease") or f.startswith("--force-with-lease="):
            return gate(f"{f.partition('=')[0]} makes this a force-push, which can "
                        "overwrite commits on the remote.")
        if "f" in short_letters(f):
            return gate("-f makes this a force-push, which can overwrite commits on "
                        "the remote.")
    for arg in push_args:
        name, _ = long_opt(arg)
        if len(name) >= 3 and (abbreviates(name, "force")
                               or abbreviates(name, "force-with-lease")):
            return gate(f"{arg!r} (an abbreviation of --force or --force-with-lease) "
                        "makes this a force-push, which can overwrite commits on the "
                        "remote.")
        if abbreviates(name, "mirror"):
            return gate(f"{arg!r} is a mirror push: it force-pushes every ref and "
                        "deletes remote refs missing locally.")
        # A leading '+' on a refspec (git push origin +main) force-updates that ref.
        if arg.startswith("+"):
            return gate(f"the '+' refspec {arg!r} makes this a force-push of that ref.")


def misreadable_comment(cmd: str) -> bool:
    """True if cmd holds a comment with a quote character or a backslash in it. The
    hook's splitters do not know comments: to them the apostrophe of `# don't` opens
    a string that runs to the next quote, and whatever stands between (a `&`, a
    subshell) is hidden. Walks the quoting the way a shell does, so `"fix #12"` is
    text and not a comment."""
    quote, i, n = "", 0, len(cmd)
    while i < n:
        c = cmd[i]
        if quote:
            if c == "\\" and quote == '"':
                i += 1
            elif c == quote:
                quote = ""
        elif c == "\\":
            i += 1
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or cmd[i - 1] in " \t\n;&|()"):
            end = cmd.find("\n", i)
            end = n if end < 0 else end
            if set(cmd[i:end]) & set("'\"`\\"):
                return True
            i = end
        i += 1
    return False


def followable(cmd: str):
    """The directory the commands of cmd run in, when that is the directory of a
    `cd` the line begins with; None if there is no such `cd` or the hook can't be
    sure of it.

    The hook does not emulate a shell. It follows one form only: the line begins
    with `cd` to an absolute path of plain characters (HEAD_CD), joined to the rest
    by `&&`, `;` or a newline. What could send a later command somewhere else is
    looked for in the text of the line itself, quoted or not, because quoting the
    hook's splitters misread can hide it from them and not from the shell:

      - any other STATE_WORD: a second `cd`, `pushd`, `git switch`, `git checkout`.
        The hook does not guess which branch a later commit lands on;
      - a LONE_AMPERSAND: in `cd x && build &` the `cd` runs in a subshell;
      - OTHER_REPOSITORY: git aimed at a repository other than the directory's.

    The path is taken as typed: it must be there, be enterable, and hold no `..`,
    which a shell resolves by name and the file system through a link. And the
    line has to be a plain run of commands: joined by `&&`, `;`, newlines, pipes and
    `||` only (JOINTS), with no here-document, whose body may be another shell's
    commands, no `if`, loop, `{ }` or function (BLOCK_WORDS), and no comment the
    splitters may misread (misreadable_comment).
    """
    head = HEAD_CD.match(cmd)
    if not head or STATE_WORD.findall(cmd) != ["cd"]:
        return None
    directory = head.group(1)
    if (".." in directory.split("/") or not os.path.isdir(directory)
            or not os.access(directory, os.X_OK)):
        return None
    if LONE_AMPERSAND.search(cmd) or OTHER_REPOSITORY.search(cmd) or misreadable_comment(cmd):
        return None
    try:
        argvs = [argv for argv in command_argvs(cmd, fallback=False) if not argv.nested]
    except ValueError:
        return None
    for argv in argvs:
        if argv.heredoc or argv[0] in BLOCK_WORDS:
            return None
        if not (JOINTS.fullmatch(argv.before) and JOINTS.fullmatch(argv.after)):
            return None
    if not argvs or list(argvs[0]) != ["cd", directory]:
        return None
    return directory


def reset_shell_state(cwd: str, aliases: bool = True):
    """Start walking the command line from its beginning; `aliases` False keeps the
    aliases already seen, which a config write has stored for good."""
    global CWD
    CWD = cwd
    SHELL_ENV.clear()
    if aliases:
        NEW_ALIASES.clear()


def track_shell_state(argv):
    """Follow `cd` and `export` through one command line, so a later git command's
    config is read where, and with the environment, it will actually run."""
    global CWD
    if not argv:
        return
    name = command_name(argv[0])
    if name in ("cd", "pushd"):
        target = argv[1] if len(argv) > 1 else "~"
        CWD = os.path.join(CWD, os.path.expanduser(target))
    elif name == "export":
        for arg in argv[1:]:
            m = ASSIGNMENT.fullmatch(arg)
            if m:
                SHELL_ENV[m.group(1)] = m.group(2)


def config_scope(tokens, global_opts):
    """Where and how the git command in tokens reads config, as a hashable
    (cwd, global options, env) triple: the cwd after any earlier `cd`, its -c/-C
    style options, and exported plus inline assignments of CONFIG_ENV variables."""
    opts = []
    for i, opt in enumerate(global_opts):
        if opt in CONFIG_SCOPE_OPTS and i + 1 < len(global_opts):
            opts += [opt, global_opts[i + 1]]
        elif opt.startswith(CONFIG_SCOPE_EQ):
            opts.append(opt)
    env = dict(SHELL_ENV)
    for t in tokens:
        if is_git(t):
            break
        m = ASSIGNMENT.fullmatch(t)
        if m:
            env[m.group(1)] = m.group(2)
    return CWD, tuple(opts), tuple((k, v) for k, v in env.items() if CONFIG_ENV.fullmatch(k))


@functools.lru_cache(maxsize=None)
def read_config(scope, *args):
    """`git config <args>` as the command would see it (GIT_CONFIG_GLOBAL=...,
    HOME=..., -c include.path=... all apply). None on any failure."""
    cwd, opts, env = scope
    return run_git(cwd, *opts, "config", *args, env=dict(env))


def push_target(push_args):
    """(remote, refspecs) for a push: the remote it names (None for the default, or
    for one the hook can't read) and the refspecs it names."""
    positional, repo = [], None
    it = iter(push_args)
    for arg in it:
        if arg == "--repo":
            repo = next(it, None)
        elif arg.startswith("--repo="):
            repo = arg[len("--repo="):]
        elif arg in PUSH_VALUE_OPTS:
            next(it, None)
        elif not arg.startswith("-"):
            positional.append(arg)
    remote = positional[0] if positional else repo
    if remote is not None and ("$" in remote or "`" in remote):
        remote = None  # one the hook can't read could be any of them
    return remote, positional[1:]


@functools.lru_cache(maxsize=None)
def local_refs(scope) -> frozenset:
    """Full names of the local refs where the command reads config."""
    cwd, opts, env = scope
    out = run_git(cwd, *opts, "for-each-ref", "--format=%(refname)", env=dict(env))
    return frozenset((out or "").splitlines())


def stored_refspec_applies(stored: str, refspecs, refs) -> bool:
    """True if git uses the configured push refspec `stored` for a push naming
    `refspecs`: always when there are none. Otherwise only for a refspec without a
    destination (`topic`) that names a local ref in `refs` (so never HEAD), when
    the stored refspec has a destination and its source matches that ref's full
    name. git's refspecs know one wildcard, `*`. A refspec the hook can't read
    (`"$branch"`, `"$(git branch --show-current)"`) is taken to match."""
    if not refspecs:
        return True
    source, _, dest = stored.strip().lstrip("+").partition(":")
    if not dest:
        return False
    pattern = re.compile(re.escape(source).replace(r"\*", ".*"), re.S)
    return any(
        "$" in ref or "`" in ref or any(
            pattern.fullmatch(prefix + ref)
            for prefix in REF_PREFIXES if prefix + ref in refs)
        for ref in refspecs if ":" not in ref
    )


def check_stored_push_config(scope, push_args):
    """Gate a push that stored config would turn into a force-push.

    Reads the config git itself would use, so a '+' refspec or mirror mode is
    caught however it got there: git config, an include file, GIT_CONFIG_GLOBAL,
    or an edited .git/config. A push naming no remote, or one the hook can't read,
    checks every remote.
    """
    remote, refspecs = push_target(push_args)
    out = read_config(scope, "--get-regexp", r"^remote\..*\.(push|mirror)$")
    for line in (out or "").splitlines():
        key, sep, value = line.partition(" ")
        if remote is not None and key[len("remote."):key.rfind(".")] != remote:
            continue
        if PUSH_KEY.fullmatch(key) and not stored_refspec_applies(
                value, refspecs, local_refs(scope) if refspecs else frozenset()):
            continue
        if forces_push(key, value if sep else None):  # a bare `mirror` line is true
            return gate(
                f"this push would force-push: git config sets {key} = {value!r} "
                f"(`git config --unset {key}` removes it)."
            )


def check_alias_call(sub, sub_args, global_opts, scope, depth):
    """Expand a call to a git alias and check what it runs, call arguments included:
    `git -c alias.p=push p --force` is a force-push."""
    if not ALIAS_NAME.fullmatch(sub):
        return  # not a valid config key, so git can't have an alias by that name
    # Both the value set earlier in this command line and the one git reads now:
    # the earlier write may have gone to another file or repo.
    values = [v for v in dict.fromkeys((
        NEW_ALIASES.get(sub.lower()), read_config(scope, "--get", f"alias.{sub}"))) if v]
    if not values:
        return
    ALIAS_EXPANSIONS[0] += 1
    if depth >= MAX_ALIAS_DEPTH or ALIAS_EXPANSIONS[0] > MAX_ALIAS_EXPANSIONS:
        deny(f"git alias {sub!r} expands through too many aliases to check; run it "
             "yourself in a terminal.")
    env = [f"{k}={v}" for k, v in scope[2]]
    for value in values:
        for argv in alias_argvs(value, [*env, "git", *global_opts], sub_args):
            check_argv(argv, depth + 1)


def alias_argvs(value: str, prefix, call_args=()):
    """What a git alias runs: `git <value> <args>` (prefix supplies the `git` and
    anything before it), or for a '!' alias, <value> <args> in a shell."""
    if value.startswith("!"):
        return list(command_argvs(value[1:] + "".join(" " + shlex.quote(a) for a in call_args)))
    try:
        return [[*prefix, *shlex.split(value), *call_args]]
    except ValueError:
        return []  # git can't split it either, so the alias doesn't run


def forces_push(key: str, value) -> bool:
    """True if config key=value makes a push force-update refs: a '+' push refspec
    or mirror mode. `value` None means no value, which git reads as true."""
    if PUSH_KEY.fullmatch(key):
        return (value or "").lstrip().startswith("+")
    if MIRROR_KEY.fullmatch(key):
        return value is None or value.strip().lower() not in FALSE
    return False


def check_config_value(key: str, value, depth):
    """Gate config that would make a later plain `git push` force-update refs,
    including an alias whose expansion force-pushes."""
    if forces_push(key, value):
        effect = ("turns every later `git push` into a force-push" if PUSH_KEY.fullmatch(key)
                  else "makes every later `git push` a mirror push, which force-pushes "
                  "every ref")
        return gate(f"setting {key} {effect}.")
    if ALIAS_KEY.fullmatch(key) and value:
        for argv in alias_argvs(value, ["git"]):
            check_push_routes(argv, depth + 1)


def check_hidden_config(key: str, keys=FORCING_KEYS):
    """Gate a forcing-capable key whose value the hook cannot see (env vars)."""
    if any(k.fullmatch(key) for k in keys):
        gate(
            f"{key} is set from an environment variable this hook can't read, so it "
            "could bring in a force-push refspec, mirror mode, or forcing alias "
            f"(`git -c {key}=<value>` passes it where the hook can check it)."
        )


def check_config_overrides(global_opts, depth):
    """Check one-off config given to git itself: -c and --config-env."""
    from_env = (*FORCING_KEYS, INCLUDE_KEY)
    for i, opt in enumerate(global_opts):
        nxt = global_opts[i + 1] if i + 1 < len(global_opts) else None
        if opt == "-c" and nxt is not None:
            key, sep, value = nxt.partition("=")
            check_config_value(key, value if sep else None, depth)
        elif opt == "--config-env" and nxt is not None:
            check_hidden_config(nxt.partition("=")[0], from_env)
        elif opt.startswith("--config-env="):
            check_hidden_config(opt[len("--config-env="):].partition("=")[0], from_env)


def check_env_config(tokens):
    """Check config passed through GIT_CONFIG_KEY_<n> / GIT_CONFIG_PARAMETERS."""
    for t in tokens:
        m = ENV_CONFIG_KEY.match(t)
        if m:
            check_hidden_config(m.group(1))
        elif t.startswith("GIT_CONFIG_PARAMETERS="):
            # Entries are shell-quoted: 'key'='value' or the older 'key=value'.
            for part in t.split("'"):
                check_hidden_config(part.partition("=")[0])


def check_config_set(args, depth):
    """Gate `git config` storing a key that would make a later push force."""
    positional = [a for a in args if not a.startswith("-")]
    if positional[:1] in (["get"], ["unset"], ["list"]) or any(
        a.startswith(("--get", "--unset")) for a in args
    ):
        return  # reading or removing a key never makes a push force
    for i, arg in enumerate(args):
        if any(k.fullmatch(arg) for k in FORCING_KEYS):
            value = next((a for a in args[i + 1:] if not a.startswith("-")), None)
            if value is not None:  # no value is a read: `git config <key>`
                check_config_value(arg, value, depth)
                if ALIAS_KEY.fullmatch(arg):
                    NEW_ALIASES[arg[len("alias."):].lower()] = value


def check_remote_add_mirror(args):
    """Gate `git remote add --mirror[=push]`, which sets remote.<name>.mirror."""
    positional = [a for a in args if not a.startswith("-")]
    if positional[:1] != ["add"]:
        return
    for arg in args:
        name, value = long_opt(arg)
        if abbreviates(name, "mirror") and value != "fetch":
            return gate(
                f"`git remote add {arg}` makes every push to that remote a mirror "
                "push, which force-pushes every ref (--mirror=fetch does not)."
            )


def check_push_routes(tokens, depth=0):
    """Every force-push route in one command: flags, refspecs, one-off and stored
    config, and aliases. `depth` counts alias expansions."""
    check_env_config(tokens)
    sub, _, sub_args, global_opts = parse_git(tokens)
    if sub is None:
        return
    check_config_overrides(global_opts, depth)
    scope = config_scope(tokens, global_opts)
    if sub in ("push", "send-pack"):
        check_force_push([t for t in tokens if t.startswith("-")], sub_args)
        if sub == "push":
            check_stored_push_config(scope, sub_args)
    elif sub == "config":
        check_config_set(sub_args, depth)
    elif sub == "remote":
        check_remote_add_mirror(sub_args)
    elif sub not in GIT_BUILTINS:
        check_alias_call(sub, sub_args, global_opts, scope, depth)


def check_argv(argv, depth=0):
    """Rules that apply to a command wherever it came from: an alias expansion, or
    the quote-aware split that also reaches into sh -c, eval and ssh."""
    check_destructive(argv)
    check_sql_drop(" ".join(argv), argv)
    check_push_routes(argv, depth)


def check_add_secrets(tokens, repo=None):
    """Best-effort: deny `git add <literal-secret-path>` (globs/`.` won't be caught)."""
    args = [t for t in tokens if not t.startswith("-")]
    hits = secret_paths(args, repo, check_staged=False)
    if hits:
        deny(
            "staging secret-shaped files: " + ", ".join(sorted(set(hits)))
            + ". Don't add secrets to git — use 1Password / Ansible Vault."
        )


def strip_message_args(tokens):
    """Drop commit-message flag values so 'fix rm -rf bug' isn't scanned as a command."""
    out = []
    skip_next = False
    for t in tokens:
        if skip_next:
            skip_next = False
            continue
        if t in MSG_FLAGS_WITH_ARG:
            skip_next = True
            continue
        if t.startswith("--message=") or t.startswith("--file="):
            continue
        if re.match(r"^-[a-zA-Z]*m.+", t):  # -m"msg" combined cluster
            continue
        out.append(t)
    return out


def check_destructive(tokens):
    toks = strip_message_args(tokens)

    # rm with recursive AND force (path-prefixed / backslash-escaped ok), as any word:
    # `sudo rm`, `xargs rm` and `find -exec rm` run it too.
    for i, t in enumerate(toks):
        if command_name(t) != "rm":
            continue
        flags = [x for x in toks[i + 1:] if x.startswith("-")]
        if not (has_recursive(flags) and has_force(flags)):
            continue
        gate("`rm -rf`-style recursive force delete: nothing brings the files back. "
             "(A path inside a Claude Code scratchpad is deleted with "
             "`~/.claude/hooks/sweep-scratch.py --clear <path>`, which needs no approval.)")

    # dd writing to a device
    if any(t.startswith("of=/dev/") and not NOT_A_DISK.fullmatch(t) for t in toks):
        deny("`dd` writing to a block device (of=/dev/*) is disabled without approval.")

    # truncate / mkfs as any word, since `sudo`, `xargs`, `find -exec` and a container
    # exec run it too
    for t in toks:
        base = command_name(t)
        if base == "mkfs" or base.startswith("mkfs."):
            deny("`mkfs` (filesystem creation) is disabled without approval.")
        if base == "truncate":
            gate("`truncate` can zero out files.")

    # git reset --hard / git clean -fd
    sub = parse_git(toks)[0]
    if sub == "reset" and "--hard" in toks:
        gate("`git reset --hard` discards uncommitted changes for good.")
    if sub == "clean":
        flags = [x for x in toks if x.startswith("-")]
        if has_force(flags) and any(
            ("d" in short_letters(f) or "x" in short_letters(f)) for f in flags
        ):
            gate("`git clean -fd/-fx` deletes untracked files for good.")


def check_sql_drop(segment: str, tokens):
    """Gate DROP TABLE/DATABASE only when a SQL client actually runs it."""
    invokes_sql = any(
        t.lstrip("\\").rsplit("/", 1)[-1] in SQL_CLIENTS for t in (tokens or [])
    )
    if not invokes_sql:
        return
    if re.search(r"\bDROP\s+(TABLE|DATABASE)\b", segment, re.I):
        gate("`DROP TABLE/DATABASE` through a SQL client destroys that data.")


# --- text that is data, not commands ----------------------------------------
# The checks match words, so text the shell only hands on (a here-document written to
# a file, a commit message) must be taken out before they run. Reader finds it.
# Whatever it does not know to be data stays in, and a command line it can't read
# raises Unsure and is judged as it stands.
# It sees one line: a file written there and run by a later command goes unseen, and so
# does a note (see NOTE) run by a program that is not told its name.

# Commands that only print or store the text they are given.
PRINTERS = {"echo", "printf"}
SEARCHERS = {"grep", "egrep", "fgrep", "rg"}
READERS = SEARCHERS | {"cat", "tee", "head", "tail", "wc", "sort", "uniq", "cut", "tr", "nl",
                       "fold", "column", "jq", "diff", "shasum"}
# Commands that can name a file without running it, besides git and gh.
NAMERS = READERS | PRINTERS | {"ls", "chmod", "stat", "file", "test", "[", "touch", "mkdir", "rm"}
GIT_TEXT_SUBS = {"commit", "tag", "notes"}
GIT_NAMING_SUBS = GIT_TEXT_SUBS | {"add", "diff", "status", "log", "show"}
GH_TEXT_SUBS = {"pr", "issue", "release"}
# Commands that run text given as an argument or on stdin; `source` and `.` only as
# the command word.
TEXT_RUNNERS = {"sh", "bash", "zsh", "dash", "ksh", "eval", "ssh", "su", "watch", "xargs",
                "parallel"}
# Options that name a program to run, and the ones that name a file to read text from.
PROGRAM_OPTIONS = ("--pre", "--compress-program", "--ext-diff", "--open-files-in-pager")
TEXT_FILE_OPTIONS = ("--file=", "--body-file=", "--notes-file=", "--exclude=", "--include=")
# Commands that move the shell, and name a directory without running what is in it.
MOVERS = {"cd", "pushd", "popd"}
# Commands that run no file the line could have written, besides the ones that name one.
# `git commit` is taken for one of those: it runs hooks, which SELF_RUN covers.
RUN_NOTHING = MOVERS | {"export", "true", "false", "sleep", "date", "pwd", "set", "exit",
                        "mktemp"}
# Files for people to read. Any other file written on the line may be run by any program
# on it that is not known to run nothing: `./build.sh` can call a script, and a tool
# reads its configuration, without being told the name.
NOTE = re.compile(r"(?:^|/)(?!cmakelists\.txt$)[^/]*\.(?:md|markdown|mdx|txt|text|rst|adoc|org|log"
                  r"|diff|patch|csv|tsv|html?)$", re.I)
# Files that some tool runs without being given their name.
SELF_RUN = re.compile(
    r"(?:^|/)(?:(?:GNU)?makefile|\.?justfile|taskfile\.ya?ml|\.envrc|crontab|[^/]*\.service"
    r"|\.?lefthook[^/]*\.ya?ml|\.pre-commit-config\.yaml|\.huskyrc[^/]*|config\.fish"
    r"|\.(?:zsh|zlog|bash|profile|zprofile)[^/]*"
    r"|(?:pre|post|prepare|update|commit|applypatch)-(?:commit|push|merge|checkout|rewrite"
    r"|receive|rebase|applypatch|msg|commit-msg))$"
    r"|(?:^|/)(?:\.?(?:git)?hooks|\.husky|cron[^/]*|profile\.d|systemd|LaunchAgents|LaunchDaemons)/", re.I)
MAX_COMMANDS = 400  # the reader compares commands with each other; past this it gives up
MAX_ROUNDS = 5
MAX_RECHECKS = 2000
SEPARATORS = re.compile(r"[;&|\n]+")
PLAIN_TEXT = re.compile(r"""[^\s;&|()<>'"`$\\]+""")
REDIRECTION = re.compile(r"(?:\d+|&)?(?:<<<|<<-?|<>|<&|>>|>&|>\||<|>)")
# A word whose value the hook can't know, once the variable a path starts with is off.
PATH_VARIABLE = re.compile(r"\$(?:\w+|\{\w+\})/")
UNKNOWN = re.compile(r"[$`*?\[{]")


class Unsure(Exception):
    """The reader can't tell how the shell reads this command line."""


class Sql(str):
    """A command with a SQL client in it, substitutions and all."""


class Foreign(str):
    """Text that is not known to be data, for a program that is not known to be a
    shell, such as python3. Its words are checked in the plain split; in the
    quote-aware one only for pushes, unless the quotes of the whole line balance:
    an apostrophe or a backtick in it is no sign of a command."""
    strict = False


class Word:
    def __init__(self, start):
        self.start = self.end = start
        self.value = ""        # quotes removed, substitutions left as typed
        self.literals = []     # spans of quoted text, without the substitutions in it
        self.quoted = False

    @property
    def name(self):
        return self.value.rsplit("/", 1)[-1]


class Simple:
    """One simple command, where it stands and what goes in and out of it."""

    def __init__(self, pipeline, context):
        self.words, self.inputs, self.heredocs, self.strings = [], [], [], []
        self.outputs = []      # files any of its output goes to
        self.stdout = None     # the file its standard output goes to
        self.pipeline = pipeline
        # How its output is used when it is not the line's own: "group" for ( ),
        # (host command, index of the word) for a substitution, None for neither.
        self.context = context

    def lead(self):
        """Index of the command word, after block words and assignments."""
        for i, w in enumerate(self.words):
            if w.value not in BLOCK_WORDS and not ASSIGNMENT.fullmatch(w.value):
                return i
        return len(self.words)

    def name(self):
        i = self.lead()
        return command_name(self.words[i].value) if i < len(self.words) else ""

    def text_from(self, git_subs=GIT_TEXT_SUBS):
        """Index of the first word that is only text to this command, or None when
        the command may run what it is given, or write it where the hook can't see."""
        i, name = self.lead(), self.name()
        args = [w.value for w in self.words[i + 1:]]
        if any(a.startswith(PROGRAM_OPTIONS) for a in args):
            return None
        if name in PRINTERS or name in READERS:
            options = [a for a in args if a.startswith("-")]
            hides_output = (
                name == "printf" and args[:1] == ["-v"]
                or name == "sort" and any("o" in o for o in options)
                or name == "uniq" and len(args) - len(options) > 0
                or name == "diff" and any(o.startswith("--output") for o in options))
            return None if hides_output else i + 1
        if name == "gh" and args:
            return i + 2 if args[0] in GH_TEXT_SUBS else None
        if name != "git":
            return None
        i += 1
        while i < len(self.words):  # a -c could define what git runs
            value = self.words[i].value
            if value == "-C":
                i += 2
            elif value == "--no-pager":
                i += 1
            else:
                return i + 1 if value in git_subs else None
        return None

    def runs_text(self):
        """True if a shell runs text this command is given, or a file it names."""
        if self.text_from() is not None:
            return False
        return self.name() in ("source", ".") or any(
            command_name(w.value) in TEXT_RUNNERS for w in self.words)

    def runs_nothing(self):
        lead = self.lead()
        if lead == len(self.words):
            return True
        if any(ASSIGNMENT.fullmatch(w.value) for w in self.words[:lead]):
            return False  # it could name an editor or a pager
        return self.name() in RUN_NOTHING or self.only_names_files()

    def only_names_files(self):
        if self.text_from() is not None or self.text_from(GIT_NAMING_SUBS) is not None:
            return True
        return self.name() in NAMERS - READERS - PRINTERS


class Heredoc:
    def __init__(self, operator, delimiter):
        self.operator = operator       # span of `<<EOF`
        self.delimiter = delimiter.value
        self.expands = not delimiter.quoted
        self.body = self.closing = None  # spans
        self.subs = []                 # (start, inner start, inner end, end)


class Reader:
    """Reads one command line the way a shell does: quotes, comments, substitutions,
    here-documents, pipelines. Nothing is expanded."""

    def __init__(self, cmd, nested=False):
        self.cmd = cmd
        # True for text taken out of another line, whose commands this reader can't
        # see: nothing in it is taken to be data.
        self.nested = nested
        self.in_backticks = False
        self.commands = []
        self.comments, self.ampersands, self.quoted_subs = [], [], []
        self.pos = 0
        self.has_blocks = False
        self.safe = {}         # id(pipeline) -> is_safe()
        self.read_list("", None)
        self.find_data()

    # -- reading --
    def read_list(self, closer, context):
        """Read commands up to closer, or the end of the line for ""."""
        cmd, n = self.cmd, len(self.cmd)
        command, pipeline, piped, heredocs = None, [], False, []

        def current():
            nonlocal command, pipeline, piped
            if command is None:
                if not piped:
                    pipeline = []
                piped = False
                command = Simple(pipeline, context)
                pipeline.append(command)
                self.commands.append(command)
                if len(self.commands) > MAX_COMMANDS:
                    raise Unsure("too many commands")
            return command

        while self.pos < n:
            c = cmd[self.pos]
            if c in " \t\r":
                self.pos += 1
            elif cmd.startswith("\\\n", self.pos) or cmd.startswith("\\\r\n", self.pos):
                self.pos = cmd.index("\n", self.pos) + 1
            elif c == closer:
                if heredocs:
                    raise Unsure("here-document without a body")
                return
            elif c == "\n":
                self.pos += 1
                if command is not None and command.name() == "exec":
                    raise Unsure("exec, which can redirect all that follows")
                command = None
                for heredoc in heredocs:
                    self.read_body(heredoc)
                heredocs = []
            elif c == "#":
                if self.pos and cmd[self.pos - 1] not in " \t\r\n;&|":
                    raise Unsure("a # that may not be a comment")
                end = cmd.find("\n", self.pos)
                end = n if end < 0 else end
                if closer == "`" and "`" in cmd[self.pos:end]:
                    raise Unsure("a comment in backticks")
                self.comments.append((self.pos, end))
                self.pos = end
            elif REDIRECTION.match(cmd, self.pos):
                self.read_redirection(current(), heredocs)
            elif c in ";&|":
                if command is not None and command.name() == "exec":
                    raise Unsure("exec, which can redirect all that follows")
                op = next(o for o in ("&&", "||", "|&", ";;", ";&", ";", "&", "|")
                          if cmd.startswith(o, self.pos))
                if op in (";;", ";&"):
                    raise Unsure("a case statement")
                if op == "&":
                    self.ampersands.append((self.pos, self.pos + 1))
                piped = op in ("|", "|&")
                command = None
                self.pos += len(op)
            elif c == "(":
                if cmd.startswith("((", self.pos) or piped:
                    raise Unsure("arithmetic, or a pipe into a subshell")
                self.pos += 1
                self.read_list(")", "group" if context is None else (None, 0))
                self.pos += 1
                if heredocs and "\n" in cmd[heredocs[0].operator[0]:self.pos]:
                    raise Unsure("a subshell across a here-document")
                command, pipeline, piped = None, [], False
            elif c == ")":
                raise Unsure("a ) that closes nothing")
            else:
                command = current()
                start = self.pos
                word = self.read_word(command)
                if heredocs and "\n" in cmd[start:self.pos]:
                    raise Unsure("a word across a here-document")
                if word.end == word.start:
                    raise Unsure("a character the reader does not expect")
                if word.value in BLOCK_WORDS and not word.quoted and all(
                        w.value in BLOCK_WORDS for w in command.words):
                    self.has_blocks = True
                    if word.value in ("case", "function", "coproc") and len(command.words) == 0:
                        raise Unsure(word.value)
                command.words.append(word)
        if closer or heredocs:
            raise Unsure("unfinished command")

    def read_redirection(self, command, heredocs):
        cmd, start = self.cmd, self.pos
        op = REDIRECTION.match(cmd, start).group()
        self.pos += len(op)
        if cmd.startswith("(", self.pos):
            raise Unsure("process substitution")
        while cmd[self.pos:self.pos + 1] in (" ", "\t"):
            self.pos += 1
        target = self.read_word(command)
        if target.end == target.start:
            raise Unsure("a redirection without a target")
        kind = op.lstrip("0123456789")
        if kind in ("<<", "<<-"):
            if "$" in target.value or "`" in target.value or "\n" in target.value:
                raise Unsure("a strange delimiter")
            heredoc = Heredoc((start, self.pos), target)
            heredoc.strips_tabs = kind == "<<-"
            command.heredocs.append(heredoc)
            heredocs.append(heredoc)
        elif kind == "<<<":
            command.strings.append(target)
        elif kind.startswith("<"):
            command.inputs.append(target)
        elif target.value.startswith("!"):
            raise Unsure("zsh's >!")
        else:
            is_copy = kind.endswith("&") and (target.value.isdigit() or target.value == "-")
            if not is_copy:
                command.outputs.append(target)
            if op[0] in "1&>":
                known = not is_copy and (target.value == "/dev/null"
                                         or not target.value.startswith("/dev/"))
                command.stdout = target if known else None

    def read_word(self, command):
        cmd, n = self.cmd, len(self.cmd)
        word, parts = Word(self.pos), []
        while self.pos < n:
            m = PLAIN_TEXT.match(cmd, self.pos)
            if m:
                parts.append(m.group())
                self.pos = m.end()
                continue
            c = cmd[self.pos]
            if c in " \t\r\n;&|<>()" or c == "`" and self.in_backticks:
                # `cat <<'EOF'` with CRLF line ends: the \r belongs to the delimiter.
                if c == "\r" and cmd.startswith("\r\n", self.pos):
                    parts.append(c)
                    self.pos += 1
                    continue
                break
            if c == "\\":
                if self.pos + 1 >= n:
                    raise Unsure("a trailing backslash")
                if cmd[self.pos + 1] not in "\r\n":
                    parts.append(cmd[self.pos + 1])
                    word.quoted = True
                elif cmd.startswith("\r\n", self.pos + 1):
                    self.pos += 1
                self.pos += 2
            elif c == "'":
                end = cmd.find("'", self.pos + 1)
                if end < 0:
                    raise Unsure("an unclosed quote")
                word.quoted = True
                word.literals.append((self.pos + 1, end))
                parts.append(cmd[self.pos + 1:end])
                self.pos = end + 1
            elif c == '"':
                word.quoted = True
                self.pos += 1
                parts.append(self.read_quoted(command, word.literals, '"', self.quoted_subs))
            elif cmd.startswith("$'", self.pos):
                end = cmd.find("'", self.pos + 2)
                if end < 0 or "\\" in cmd[self.pos:end]:
                    raise Unsure("an ANSI-C string")
                parts.append("$")
                self.pos += 1
            else:
                parts.append(self.read_expansion(command, None))
        word.end, word.value = self.pos, "".join(parts)
        return word

    def read_quoted(self, command, literals, closer, subs, end=None):
        """Text that only expands `$` and backticks: up to a closing quote, or up to
        `end` in a here-document's body. Returns it with its escapes undone."""
        cmd, parts, start = self.cmd, [], self.pos
        stop = re.compile(r'[\\$`"]' if closer else r"[\\$`]")
        while True:
            m = stop.search(cmd, self.pos)
            at = m.start() if m else len(cmd)
            if end is not None and at >= end:
                parts.append(cmd[self.pos:end])
                literals.append((start, end))
                self.pos = end
                return "".join(parts)
            if m is None:
                raise Unsure("an unclosed quote")
            parts.append(cmd[self.pos:at])
            self.pos = at
            if m.group() == "\\":
                escaped = cmd[at + 1:at + 2]
                parts.append("" if escaped == "\n" else
                             escaped if escaped in tuple('$`"\\') else "\\" + escaped)
                self.pos = at + 2
            elif m.group() == '"':
                literals.append((start, at))
                self.pos = at + 1
                return "".join(parts)
            else:
                expansion = self.read_expansion(command, subs)
                if end is not None and self.pos > end:
                    raise Unsure("a substitution that outlives its here-document")
                parts.append(expansion)
                if len(expansion) > 1:
                    literals.append((start, at))
                    start = self.pos

    def read_expansion(self, command, subs):
        """`$x`, `${...}`, `$(...)` or backticks, returned as typed. The span of a
        substitution is added to `subs` unless that is None."""
        cmd, start = self.cmd, self.pos
        if cmd.startswith("$((", start):
            end = cmd.find("))", start)
            inner = cmd[start + 3:max(end, 0)]
            if end < 0 or set(inner) & set("<`'\"\\;\n") or "$(" in inner:
                raise Unsure("arithmetic the reader does not know")
            self.pos = end + 2
        elif cmd.startswith("$(", start) or cmd[start] == "`":
            closer = ")" if cmd[start] == "$" else "`"
            inner = start + (2 if closer == ")" else 1)
            self.pos = inner
            if closer == "`" and self.in_backticks:
                raise Unsure("a backtick inside backticks")
            outside = self.in_backticks
            self.in_backticks = outside or closer == "`"
            self.read_list(closer, (command, len(command.words)) if command else (None, 0))
            self.in_backticks = outside
            if closer == "`" and "\\" in cmd[inner:self.pos]:
                raise Unsure("an escape in backticks")
            if subs is not None:
                subs.append((start, inner, self.pos, self.pos + 1))
            self.pos += 1
        elif cmd.startswith("${", start):
            end = cmd.find("}", start)
            if end < 0 or set(cmd[start + 2:end]) & set("`'\"\\{\n") or "$(" in cmd[start:end]:
                raise Unsure("an expansion the reader does not know")
            self.pos = end + 1
        else:
            self.pos += 1
        return cmd[start:self.pos]

    def read_body(self, heredoc):
        cmd, start, pos = self.cmd, self.pos, self.pos
        while True:
            if pos >= len(cmd):
                raise Unsure("an unterminated here-document")
            end = cmd.find("\n", pos)
            end = len(cmd) if end < 0 else end
            line = cmd[pos:end]
            if (line.lstrip("\t") if heredoc.strips_tabs else line) == heredoc.delimiter:
                break
            if heredoc.expands and (len(line) - len(line.rstrip("\\"))) % 2:
                raise Unsure("a continued line in a here-document")
            pos = end + 1
        heredoc.body, heredoc.closing = (start, pos), (pos, end)
        if heredoc.expands:
            self.read_quoted(None, [], "", heredoc.subs, end=pos)
        self.pos = min(end + 1, len(cmd))

    # -- what is data --
    def find_data(self):
        """Set self.data: the commands whose text goes nowhere it could be run from."""
        self.has_runner = any(c.runs_text() for c in self.commands)
        self.data = set() if self.nested else {
            id(c) for c in self.commands if self.is_safe(c.pipeline)}
        # A script that runs can run another one written on the line, so each text
        # found not to be data is searched for the names of the files left.
        for _ in range(MAX_ROUNDS):
            self.code_bodies = [self.cmd[slice(*h.body)] for c in self.commands
                                if id(c) not in self.data for h in c.heredocs]
            data = {id(c) for c in self.commands if id(c) in self.data and self.goes_nowhere(c)}
            if data == self.data:
                return
            self.data = data
        raise Unsure("a long chain of scripts")

    def is_safe(self, pipeline):
        """True if every command in it only prints, stores or filters text."""
        if id(pipeline) not in self.safe:
            self.safe[id(pipeline)] = all(c.text_from() is not None for c in pipeline)
        return self.safe[id(pipeline)]

    @staticmethod
    def files_written(pipeline):
        """The files any output of a pipeline goes to."""
        files = [f for c in pipeline for f in c.outputs]
        for c in pipeline:
            if c.name() == "tee":
                files += [w for w in c.words[c.lead() + 1:] if not w.value.startswith("-")]
        return [f for f in files if f.value != "/dev/null"]

    def reaches_only_the_screen(self, command):
        """True if what a pipeline prints is not handed on: not by a substitution, a
        ( ) or a block, whose own output may be piped to a shell."""
        return (command.pipeline[-1].stdout is not None
                or command.context is None and not self.has_blocks)

    def goes_nowhere(self, command):
        pipeline = command.pipeline
        if not self.is_safe(pipeline):
            return False
        if any(self.may_run(f, pipeline) for f in self.files_written(pipeline)):
            return False
        if self.reaches_only_the_screen(command):
            return True
        if command.context in (None, "group") or command.context[0] is None:
            return False
        host, index = command.context
        first = host.text_from()
        return first is not None and index >= first and self.goes_nowhere(host)

    def may_run(self, file, pipeline):
        """True unless it is clear that nothing on the line runs `file`, which pipeline
        writes."""
        name = file.name
        if not name or SELF_RUN.search(file.value):
            return True
        others = [c for c in self.commands if c.pipeline is not pipeline]
        is_note = NOTE.search(file.value) and not any(
            self.cmd.startswith("#!", h.body[0]) for c in pipeline for h in c.heredocs)
        if not is_note and not all(c.runs_nothing() for c in others):
            return True
        if UNKNOWN.search(name) and any(
                c.name() == "git" or SELF_RUN.search(w.value.partition("=")[2])
                for c in others for w in c.words):
            return True  # it could be a git hook, or is another file that runs by itself
        named = re.compile(rf"(?<![\w.-]){re.escape(name)}(?![\w-])", re.I)
        parent = file.value.rpartition("/")[0].rpartition("/")[2].lower()
        if parent in (".", "..") or UNKNOWN.search(parent):
            parent = ""
        if any(named.search(body) for body in self.code_bodies):
            return True
        return any(self.command_may_run(c, file, named, parent) for c in others)

    def command_may_run(self, c, file, named, parent):
        words, lead = c.words + c.inputs + c.strings, c.lead()
        if c.name() in MOVERS:
            return any(SELF_RUN.search(w.value + "/") for w in words)
        if c.runs_text():
            # Only a command whose every word is known can be seen not to run the file.
            if any(command_name(w.value) in ("xargs", "parallel")
                   or UNKNOWN.search(PATH_VARIABLE.sub("", w.value, count=1)) for w in words):
                return True
            if parent and any(parent == w.name.lower() or (
                    re.search(r"\s", w.value) and parent in w.value.lower()) for w in words):
                return True
        elif lead < len(c.words):
            if "$" in c.words[lead].name or "`" in c.words[lead].value:
                return True
            if parent and not c.only_names_files() and any(
                    parent == w.value.rstrip("/").rpartition("/")[2].lower()
                    for w in words[lead + 1:]):
                return True
        mentions = [w for w in words if named.search(w.value) or self.glob_matches(w, file.name)]
        if not mentions:
            return False
        if c.name() in PRINTERS:
            return id(c) not in self.data
        # A reader could copy the file to another name, or print it to a shell.
        return (any(w in c.words[:lead] or w.value.startswith("--")
                    and not w.value.startswith(TEXT_FILE_OPTIONS) for w in mentions)
                or not all(p.only_names_files() for p in c.pipeline)
                or c.context is not None or self.has_blocks
                or bool(self.files_written(c.pipeline)))

    @staticmethod
    def glob_matches(word, name):
        last = word.name
        return bool(set(last) & set("*?[{")) and (
            "{" in last or fnmatch.fnmatchcase(name.lower(), last.lower()))

    # -- what is left --
    def without_data(self):
        """The command line with the bodies of here-documents that are data cut out,
        and nothing else changed."""
        cuts = []
        for c in self.commands:
            for h in c.heredocs if id(c) in self.data else ():
                cuts += self.body_cuts(h)
        return self.render(0, len(self.cmd), sorted(cuts), None)

    def body_cuts(self, heredoc):
        """Cut a body down to the commands in its substitutions, each on its own line."""
        pos, cuts = heredoc.body[0], []
        for start, inner, inner_end, end in heredoc.subs:
            cuts += [(pos, inner, "\n"), (inner_end, end, "\n")]
            pos = end
        return cuts + [(pos, heredoc.body[1], "")]

    def code(self):
        """The texts to judge: the command line without data and comments, then each
        piece that has to be read apart from it."""
        cuts, apart, subs = [(s, e, "") for s, e in self.comments], [], []
        cuts += [(s, e, "&\n") for s, e in self.ampersands]
        cuts += [(start, end, (inner, inner_end))
                 for start, inner, inner_end, end in self.quoted_subs]
        for c in self.commands:
            is_data = id(c) in self.data
            for h in c.heredocs:
                cuts += [(*h.operator, ""), (*h.closing, "")]
                if is_data:
                    cuts += self.body_cuts(h)
                    continue
                cuts.append((*h.body, ""))
                body = self.cmd[slice(*h.body)]
                if c.runs_text():
                    apart += read_shell(body, nested=True)[1]
                else:
                    # What a shell takes for a comment or a quote may be neither here.
                    apart.append(Foreign(body))
                    if self.has_runner:
                        apart += read_shell(body, nested=True)[1]
                # The shell around the command expands these, comment or not.
                subs += [(inner, inner_end) for _, inner, inner_end, _ in h.subs]
            if is_data:
                first = c.text_from()
                for w in c.words[first:]:
                    for start, end in w.literals:
                        cuts += [(start + m.start(), start + m.end(), " ")
                                 for m in SEPARATORS.finditer(self.cmd[start:end])]
            for text in self.fed_strings(c):
                apart += read_shell(text, nested=True)[1]
            if c.words and any(command_name(w.value) in SQL_CLIENTS for w in c.words):
                apart.append(Sql(self.cmd[c.words[0].start:c.words[-1].end]))
        cuts.sort(key=lambda cut: (cut[0], -cut[1]))
        main = self.render(0, len(self.cmd), cuts, apart)
        for inner, inner_end in subs:
            apart.append(self.render(inner, inner_end, cuts, apart))
        return [main, *apart]

    def fed_strings(self, command):
        """Strings this command gives a shell to run: `bash -c "..."`,
        `bash <<< "..."`, and `echo "..." | sh`."""
        fed = []
        if command.runs_text():
            fed = [w.value for w in command.strings]
            fed += [w.value for w in command.words[command.lead() + 1:]
                    if re.search(r"\s", w.value)]
        if command.name() in PRINTERS:
            later = command.pipeline[command.pipeline.index(command) + 1:]
            if any(c.runs_text() for c in later):
                text = " ".join(w.value for w in command.words[command.lead() + 1:])
                fed.append(text.replace("\\n", "\n"))
        return fed

    def render(self, start, end, cuts, apart):
        """cmd[start:end] with cuts applied. A cut whose replacement is a span puts
        that span's own text in `apart` and leaves `$_`, so no quote inside a
        substitution can be taken for one outside it."""
        out, pos = [], start
        i = bisect.bisect_left(cuts, (start,))
        while i < len(cuts) and cuts[i][0] < end:
            cut_start, cut_end, new = cuts[i]
            i += 1
            if cut_start < pos or cut_end > end:
                continue
            out.append(self.cmd[pos:cut_start])
            if isinstance(new, tuple):
                apart.append(self.render(*new, cuts, apart))
                new = "$_"
            out.append(new)
            pos = cut_end
        return "".join(out) + self.cmd[pos:end]


def read_shell(raw: str, nested: bool = False):
    """(raw without the here-document bodies that are data, [texts to check for
    destructive commands and force pushes]). Both are the whole line when the reader
    is unsure of it or fails, so a command it can't read is judged on all its words."""
    try:
        reader = Reader(raw, nested)
        plain, texts = reader.without_data(), reader.code()
    except Exception:
        plain, texts = raw, [raw]
    return joined(plain), [type(t)(joined(t)) for t in texts]


def quotes_balance(cmd: str) -> bool:
    try:
        list(command_argvs(cmd, fallback=False))
    except ValueError:
        return False
    return True


def joined(text: str) -> str:
    """text with its backslash-continued lines joined, as _hookio does it."""
    return bash_command({"tool_input": {"command": text}})


def main() -> None:
    envelope = read_payload()  # fail open on a malformed envelope
    cmd = bash_command(envelope)
    if not cmd:
        allow()
    try:
        judge(envelope, cmd, envelope["tool_input"]["command"])
    except Exception:
        # Fail open, as before, unless a rule already asked: a later crash must not
        # turn that ask into a silent allow.
        if not ASKS:
            raise
    if ASKS:
        _ask("this needs your approval:\n" + "\n".join("- " + what for what in ASKS),
             "git-safety hook: ")
    # No rule matched — silent passthrough.


def judge(envelope, cmd: str, raw: str) -> None:
    """Run every check on a command line: cmd has its continued lines joined, raw is
    as typed. A deny exits at once; asks collect in ASKS."""
    global RUNS_IN
    start = start_dir(envelope)
    RUNS_IN = followable(cmd)
    plain, texts = read_shell(raw)
    Foreign.strict = any(isinstance(t, Foreign) for t in texts) and quotes_balance(cmd)

    # The reader takes some texts out of the line (substitutions, here-documents fed
    # to a shell). They run somewhere between its start and its end, so each is judged
    # at the start, and again in every directory and environment the line goes through,
    # with the aliases it sets.
    reset_shell_state(start)
    main_text, *apart = texts
    for text in apart:
        check_text(text, start, {})
    states = check_text(main_text, start, {})
    if len(states) * len(apart) > MAX_RECHECKS:
        states = [states[0], states[-1]]
    if len(states) > 1 or NEW_ALIASES:
        for cwd, env in states:
            for text in apart:
                check_text(text, cwd, env)

    # Rules 1 and 4, on the plain split.
    reset_shell_state(start)
    for segment in split_segments(plain):
        tokens = tokenize(segment) if segment.strip() else None
        if tokens is None:
            continue  # couldn't parse quoting — fail open
        sub, repo_c, _, _ = parse_git(tokens)
        if sub is None:
            continue
        repo = resolve_repo(repo_c, start)

        if sub == "commit":
            check_commit_on_main(repo)
            amend_all = any(
                t in ("-a", "--all") or re.match(r"^-[a-zA-Z]*a", t) for t in tokens
            )
            check_staged_secrets(repo, amend_all)
        elif sub == "add":
            check_add_secrets(tokens, repo)


def check_text(cmd: str, cwd: str, env) -> list:
    """Rules 2 and 3 on one text, which starts in cwd with the variables of env
    exported. Returns the (cwd, env) states it goes through, the first one first."""
    if isinstance(cmd, Sql):
        check_sql_drop(cmd, SQL_CLIENTS)
        return [(cwd, env)]

    def restart():
        reset_shell_state(cwd, aliases=False)
        SHELL_ENV.update(env)

    # Quote-aware pass: also sees a command inside sh -c, eval, ssh or $(...), and
    # segments the plain split below can't parse. The plain split stays too: it sees
    # commands in quoted text whose command is not known to run it (`docker exec app
    # sh -c "a && b"`). Config reads are cached, so it costs no extra git calls. Text
    # with unbalanced quotes gets the same checks on a best-effort split.
    # judge() has taken the substitutions inside double quotes out of a line the reader
    # could read. In one it could not, they are still here, and command_argvs() yields
    # them last, in the state after every later `cd` and `export`. A substitution runs
    # before the command around it, so judge each one in the state at the start too.
    for inner in quoted_substitutions(cmd):
        restart()
        try:
            argvs = list(command_argvs(inner, fallback=False))
        except ValueError:
            if isinstance(cmd, Foreign):
                continue
            argvs = list(command_argvs(inner))
        for argv in argvs:
            track_shell_state(argv)
            check_argv(argv)
    restart()
    for segment in split_segments(cmd):
        tokens = tokenize(segment) if segment.strip() else None
        if tokens is None:
            continue  # the other pass reads it
        track_shell_state(tokens)
        check_destructive(tokens)
        check_sql_drop(segment, tokens)
        check_push_routes(tokens)
    restart()
    check = check_push_routes if isinstance(cmd, Foreign) and not cmd.strict else check_argv
    try:
        argvs = list(command_argvs(cmd, fallback=False))
    except ValueError:
        argvs = list(command_argvs(cmd))
        if not isinstance(cmd, Foreign):
            # Nothing says which words the quotes hold, so read it without them too.
            argvs += command_argvs(re.sub("['\"]", " ", cmd))
    states = [(cwd, env)]
    for argv in argvs:
        track_shell_state(argv)
        check(argv)
        if (CWD, SHELL_ENV) != states[-1]:
            states.append((CWD, dict(SHELL_ENV)))
    return states


if __name__ == "__main__":
    main()
