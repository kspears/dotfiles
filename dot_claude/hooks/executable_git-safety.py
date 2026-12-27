#!/usr/bin/env python3
"""Pre-Bash hook: enforce git-safety rules the allowlist would otherwise auto-approve.

Reads a PreToolUse JSON envelope on stdin. Denies (with a short reason) commands
that violate four rules:

  1. Commit on main/master       — create a branch first (opt-out per repo). The
                                   first commit of a repository is allowed, and so
                                   is a commit after the same command line created
                                   or switched to another branch in that repository.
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

`rm -rf` of a build or dependency directory that its repository ignores is
allowed without asking (see only_regenerable). Anything in a scratchpad is deleted
with `sweep-scratch.py --clear`, which checks the path itself.

What rule 1 and that allowance let through depends on the directory and branch a
command runs in. The hook reads those off a plain command line (`cd x && git
switch -c y && git commit`). On one it can't follow (a subshell, `if`, a loop, a
here-document, `&`, `cd -`, `cd "$DIR"`: see followable) it lets nothing more through
than it did before it followed any: the commit is judged from the directory the
line starts in and by the branch checked out now, and `rm -rf` is never allowed.

Detection is segment- and flag-aware so chains (`git add . && git commit`) and
global options (`git -C /path commit`) don't slip past. A here-document that only
writes a file is not read as commands (see strip_file_heredocs). Fails OPEN on
malformed input or git errors — a spurious block is worse than a missed edge case.
"""
import fnmatch
import functools
import os
import re
import shlex
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from _hookio import (  # noqa: E402
    RESERVED, allow, bash_command, command_argvs, command_index, command_name,
    quoted_substitutions, read_payload, strip_file_heredocs,
)
from _hookio import ask as _ask  # noqa: E402
from _hookio import deny as _deny  # noqa: E402

GIT_TIMEOUT = 5  # seconds — a hung git must not stall every Bash call
# Set by --ask: rules the user may approve ask instead of denying.
ASK_MODE = "--ask" in sys.argv[1:]
ASKS = []  # their reasons, collected while every check runs
# Shell state while walking one command line: the working directory (from the
# envelope, then each `cd`), variables set with `export`, aliases set with
# `git config`, and the repositories whose branch it has changed.
CWD = "."
SHELL_ENV = {}
NEW_ALIASES = {}
BRANCHED = set()
# True when followable() says CWD and BRANCHED can be relied on to let a command
# through. When it is False they let nothing through: a commit is judged from where
# the command line starts and by the branch checked out now, and no `rm -rf` is
# allowed, as before the hook followed either.
FOLLOWED = False
DEFAULT_BRANCHES = ("main", "master")

# Directories a build or an install recreates. `rm -rf` of one is allowed when its
# repository ignores it; the name alone is not enough, and neither is being ignored
# (.env files and local state are ignored too).
REGENERABLE = {"node_modules", "dist", "build", ".build", "target", "DerivedData",
               "__pycache__", ".venv"}
# A path the shell rewrites before rm sees it: a glob, a brace list, a variable, a
# substitution, `~`, or an escape.
NOT_LITERAL = re.compile(r"[*?\[\]{}$`~\\]")
# `2>/dev/null`, `>out`, `2>&1`, and a bare `>` or `2>>` whose file is the next word.
REDIRECTION = re.compile(r"\d*(?:>>?|<)&?(.*)", re.S)
# dd targets under /dev that are not disks.
NOT_A_DISK = re.compile(r"of=/dev/(?:null|zero|stdout|stderr|tty|fd/\d+)")
# What may join two commands of a line the hook follows. Anything else (`&`, which
# puts the `&&` list before it in a subshell, `(`, `)`, a backtick) ends the following.
JOINTS = re.compile(r"(?:&&|\|\||[;|\n])*")
# Words that open or close a block of shell control flow, or a function.
BLOCK_WORDS = RESERVED | {"}", "for", "case", "select", "function", "coproc",
                          "fi", "done", "esac"}
# A git command aimed at a repository other than the one its directory is in.
OTHER_REPOSITORY = re.compile(r"--git-dir|--work-tree|GIT_DIR=|GIT_WORK_TREE=")
# Commands whose words are patterns and file names, never a command to run.
TEXT_SEARCHERS = {"grep", "egrep", "fgrep", "rg", "ag"}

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
    """The directory a git command runs in: its -C, read from where the command line
    has `cd`-ed to. Where the hook can't follow the line, and where that directory
    is not there (the `cd` fails, or `mkdir x && cd x` has yet to run), it is read
    from `start`, as it was before the hook followed `cd`. A -C the hook can't read
    or that isn't there, and a missing `start`, are returned as they are: the hook's
    own git call fails there and the commit is allowed, as it always has been."""
    path = CWD if FOLLOWED and os.path.isdir(CWD) else start
    return os.path.join(path, os.path.expanduser(repo_c)) if repo_c else path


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


def track_branch_switch(sub: str, args, repo: str):
    """Note the repository whose branch a `git switch` or `git checkout` changes, so a
    commit later on the same command line is judged by the branch it will land on,
    not the one checked out now. followable() has made sure that commit hangs on the
    switch with `&&`, so it does not run when git refuses the switch. What is left
    to tell is a switch from a command that succeeds without one: a new branch
    (-c, -b) and a branch named to `switch` count; `checkout` takes paths and patch
    options too, so there only one existing local branch, named alone, counts.
    Going back to a default branch forgets the repository."""
    if not FOLLOWED or sub not in ("switch", "checkout") or "--" in args:
        return
    created, positional = None, []
    it = iter(args)
    for arg in it:
        if arg in ("-c", "-C", "--create", "--force-create", "-b", "-B", "--orphan"):
            created = next(it, None)
        elif not arg.startswith("-"):
            positional.append(arg)
    name = created or (positional[0] if len(positional) == 1 else None)
    if not name or "$" in name or "`" in name:
        return
    root = repo_root(repo)
    if name in DEFAULT_BRANCHES:
        BRANCHED.discard(root)
    elif created or sub == "switch" or (list(args) == [name] and run_git(
            repo, "rev-parse", "--verify", "-q", "refs/heads/" + name) is not None):
        BRANCHED.add(root)


def check_commit_on_main(repo: str):
    root = repo_root(repo)
    if root in BRANCHED:
        return
    sentinel = os.path.join(".claude", "allow-main-commits")
    if any(os.path.exists(os.path.join(d, sentinel)) for d in (repo, root)):
        return
    branch = run_git(repo, "symbolic-ref", "--short", "HEAD")
    if branch not in DEFAULT_BRANCHES:
        return
    if run_git(repo, "rev-parse", "--verify", "-q", "HEAD") is None:
        return  # no commit yet: a new repository's first commit goes on its default branch
    deny(
        f"this would commit directly to '{branch}'. Create a feature branch first "
        f"(git switch -c fix/... or feat/...) and commit there. To exempt this repo, "
        f"create {sentinel}."
    )


def check_staged_secrets(repo: str, amend_all: bool):
    # --diff-filter=d: a deletion takes a secret-shaped file out of the commit.
    names = run_git(repo, "diff", "--cached", "--name-only", "--diff-filter=d")
    paths = names.splitlines() if names else []
    if amend_all:
        unstaged = run_git(repo, "diff", "--name-only", "--diff-filter=d")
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


def readable_directory(arg: str) -> bool:
    """True if arg is a directory name the hook can read off the command line: not an
    option, `-`, a stack entry (`+1`), a variable, a substitution or a glob."""
    rest = arg[2:] if arg.startswith("~/") else arg
    return arg == "~" or not (arg.startswith(("-", "+")) or NOT_LITERAL.search(rest))


def in_sequence(argv) -> bool:
    """True if argv runs after the command before it and before the one after it, in
    the same shell: joined by `&&`, `;` or a newline, not by a pipe, `||` or `&`."""
    return all(joint.replace("\n", "").replace(";", "") in ("", "&&")
               for joint in (argv.before, argv.after))


def state_steps(argvs) -> list:
    """What the commands among argvs do to the directory and the branch, as
    track_shell_state() and track_branch_switch() will read them."""
    steps = []
    for argv in argvs:
        sub, _, sub_args, _ = parse_git(argv)
        if command_name(argv[0]) in ("cd", "pushd"):
            steps.append(("cd", *argv[1:2]))
        elif sub in ("switch", "checkout"):
            steps.append((sub, *(a for a in sub_args if not REDIRECTION.fullmatch(a))))
    return steps


def followable(cmd: str, start: str) -> bool:
    """True if the directory and branch each command of cmd runs in can be read off
    it, starting in `start`. That takes a plain run of commands:

      - joined by `&&`, `;`, newlines, pipes and `||` only (JOINTS), with no
        here-document, whose body may be another shell's commands, and no `if`,
        loop, `{ }` or function (BLOCK_WORDS);
      - where each `cd` or `pushd` is the command word, names one directory that
        the hook can read (not `-`, `"$DIR"` or a glob) and that is there, and is a
        step of its own, not behind `||` or in a pipeline. `popd` never is;
      - where each `git switch` or `git checkout` is the command word too (not after
        `ssh`, `echo` or `time`) and does not go back with `-` or `@{-1}`;
      - where no git command names another repository (OTHER_REPOSITORY);
      - where, after a branch switch, or after a `cd` that runs only if the command
        before it succeeds (`a && cd x`), the rest of the line hangs on it with `&&`
        or a pipe: past a `;` the next command runs even when that step did not;
      - where no `cd` or switch stands on a line after a `#`, which the hook does not
        tell from a comment;
      - and where the plain split finds the same steps as this quote-aware one. The
        plain split is the one that follows them, and it also sees a `cd` inside
        quoted text.
    """
    try:
        argvs = [argv for argv in command_argvs(cmd, fallback=False) if not argv.nested]
    except ValueError:
        return False
    cwd, chained, commented = start, False, False
    for argv in argvs:
        if argv.heredoc or argv[0] in BLOCK_WORDS:
            return False
        if not (JOINTS.fullmatch(argv.before) and JOINTS.fullmatch(argv.after)):
            return False
        if chained and argv.before.replace("\n", "") not in ("&&", "|"):
            return False
        if any(OTHER_REPOSITORY.match(word) for word in argv):
            return False
        commented = ((commented and "\n" not in argv.before)
                     or any(word.startswith("#") for word in argv))
        name = command_name(argv[0])
        sub, _, sub_args, _ = parse_git(argv)
        if name in ("cd", "pushd", "popd"):
            if name == "popd" or len(argv) > 2 or (name == "pushd" and len(argv) < 2):
                return False
            target = argv[1] if len(argv) > 1 else "~"
            cwd = os.path.normpath(os.path.join(cwd, os.path.expanduser(target)))
            if not (readable_directory(target) and os.path.isdir(cwd)):
                return False
            chains = "&&" in argv.before
        elif any(command_name(a) in ("cd", "pushd", "popd") for a in argv[1:]):
            return False  # `builtin cd x`, `FOO=1 cd x`: a `cd` the hook does not follow
        elif sub in ("switch", "checkout"):
            if not is_git(argv[command_index(argv)]):
                return False
            if any(a == "-" or "@{" in a for a in sub_args):
                return False  # the branch before, which the hook can't name
            chains = True
        else:
            continue
        if commented or not in_sequence(argv):
            return False
        chained = chained or chains
    plain = [tokens for tokens in map(tokenize, split_segments(cmd)) if tokens]
    return state_steps(argvs) == state_steps(plain)


def reset_shell_state(cwd: str, aliases: bool = True):
    """Start walking the command line from its beginning; `aliases` False keeps the
    aliases already seen, which a config write has stored for good."""
    global CWD
    CWD = cwd
    SHELL_ENV.clear()
    BRANCHED.clear()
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
        # normpath: `cd link && cd ..` goes back by name, as the shell does.
        CWD = os.path.normpath(os.path.join(CWD, os.path.expanduser(target)))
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
    """Deny a push that stored config would turn into a force-push.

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
    """Deny config that would make a later plain `git push` force-update refs,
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
    """Deny a forcing-capable key whose value the hook cannot see (env vars)."""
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
    """Deny `git config` storing a key that would make a later push force."""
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
    """Deny `git remote add --mirror[=push]`, which sets remote.<name>.mirror."""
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


def check_argv(argv, depth=0, local=False):
    """Rules that apply to a command wherever it came from: an alias expansion, or
    the quote-aware split that also reaches into sh -c, eval and ssh. `local` says
    the command line itself runs it, here, so its paths can be looked at."""
    check_destructive(argv, local)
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


def searches_text(toks) -> bool:
    """True if toks is a search for text, whose words are patterns and file names and
    never a command to run: `grep truncate notes.md`."""
    i = command_index(toks)
    return i < len(toks) and command_name(toks[i]) in TEXT_SEARCHERS


def clean_dry_run(args) -> bool:
    """True if `git clean`'s own arguments ask for a dry run. Only they are read (not
    the `-n` of a `sudo -n` before git), and -e's pattern is no option: `-e.env`."""
    it = iter(args)
    for arg in it:
        if arg == "--":
            break
        if arg == "--dry-run":
            return True
        if arg == "--exclude":
            next(it, None)
        letters, pattern, attached = short_letters(arg).partition("e")
        if "n" in letters:
            return True
        if pattern and not attached:
            next(it, None)
    return False


def rm_targets(args):
    """The paths in rm's arguments, or None when they can't be told apart from
    options (after `--`). Redirections left in by the plain split are skipped."""
    targets, skip = [], False
    for arg in args:
        if skip:
            skip = False
            continue
        redirect = REDIRECTION.fullmatch(arg)
        if redirect:
            skip = not redirect.group(1)  # `2>` alone: the file is the next word
        elif arg == "--":
            return None
        elif not arg.startswith("-"):
            targets.append(arg)
    return targets


@functools.lru_cache(maxsize=None)
def is_ignored(real: str) -> bool:
    """True if the repository around the real path ignores it. Cached: both passes over
    the command line ask."""
    return run_git(os.path.dirname(real), "check-ignore", "-q", "--", real) is not None


def only_regenerable(targets) -> bool:
    """True if every path is, literally, an existing directory with a REGENERABLE
    name that git reports as ignored in the repository it is in. The real path is
    asked about, so a link among its parents can't point the check at another
    repository, and a link as the target itself is refused."""
    if not targets:
        return False
    for target in targets:
        if NOT_LITERAL.search(target):
            return False
        path = os.path.join(CWD, target).rstrip("/")
        if os.path.islink(path) or not os.path.isdir(path):
            return False
        real = os.path.realpath(path)
        if os.path.basename(real) not in REGENERABLE or not is_ignored(real):
            return False
    return True


def check_destructive(tokens, local=False):
    """`local` is True when the command line runs these tokens itself, in CWD: not
    through ssh, `sh -c`, a substitution or an alias. Only then can a path in them
    be looked up on this machine."""
    toks = strip_message_args(tokens)

    # rm with recursive AND force (path-prefixed / backslash-escaped ok), as any word:
    # `sudo rm`, `xargs rm` and `find -exec rm` run it too.
    for i, t in enumerate(toks):
        if command_name(t) != "rm":
            continue
        flags = [x for x in toks[i + 1:] if x.startswith("-")]
        if not (has_recursive(flags) and has_force(flags)):
            continue
        if (local and FOLLOWED and i == command_index(toks)
                and only_regenerable(rm_targets(toks[i + 1:]))):
            continue
        gate("`rm -rf`-style recursive force delete: nothing brings the files back. "
             "(A path inside a Claude Code scratchpad is deleted with "
             "`~/.claude/hooks/sweep-scratch.py --clear <path>`, which needs no approval.)")

    # dd writing to a device
    if any(t.startswith("of=/dev/") and not NOT_A_DISK.fullmatch(t) for t in toks):
        deny("`dd` writing to a block device (of=/dev/*) is disabled without approval.")

    # truncate / mkfs as any word, since `sudo`, `xargs`, `find -exec` and a container
    # exec run it too; but not as a word of a text search
    for t in () if searches_text(toks) else toks:
        base = command_name(t)
        if base == "mkfs" or base.startswith("mkfs."):
            deny("`mkfs` (filesystem creation) is disabled without approval.")
        if base == "truncate":
            gate("`truncate` can zero out files.")

    # git reset --hard / git clean -fd
    sub, _, sub_args, _ = parse_git(toks)
    if sub == "reset" and "--hard" in toks:
        gate("`git reset --hard` discards uncommitted changes for good.")
    if sub == "clean":
        flags = [x for x in toks if x.startswith("-")]
        if has_force(flags) and not clean_dry_run(sub_args) and any(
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


def main() -> None:
    envelope = read_payload()  # fail open on a malformed envelope
    # A here-document that only writes a file holds text, not commands.
    cmd = strip_file_heredocs(bash_command(envelope))
    if not cmd:
        allow()
    try:
        judge(envelope, cmd)
    except Exception:
        # Fail open, as before, unless a rule already asked: a later crash must not
        # turn that ask into a silent allow.
        if not ASKS:
            raise
    if ASKS:
        _ask("this needs your approval:\n" + "\n".join("- " + what for what in ASKS),
             "git-safety hook: ")
    # No rule matched — silent passthrough.


def judge(envelope, cmd: str) -> None:
    """Run every check on cmd. A deny exits at once; asks collect in ASKS."""
    global FOLLOWED
    start = start_dir(envelope)
    FOLLOWED = followable(cmd, start)

    # Quote-aware pass: also sees a command inside sh -c, eval, ssh or $(...), and
    # segments the plain split below can't parse. The plain split stays too, so
    # every block it made before still holds; config reads are cached, so it costs
    # no extra git calls. Unbalanced quotes still get the push checks on a
    # best-effort split, but not the destructive-command checks, which fail open
    # on unparseable input as before.
    # command_argvs() yields the substitutions inside double quotes last, so they are
    # judged in the state after every later `cd` and `export`. A substitution runs
    # before the command around it, in a subshell of its own, so judge each one in the
    # state at the start too. Where the shell state in between differs from both, as
    # in `cd X && echo "$(...)"; cd -`, a substitution is never judged in the
    # directory and environment it runs in, and a nested one is judged without the
    # `cd` of the one around it: placing them exactly would mean following the
    # shell's control flow.
    reset_shell_state(start)
    for inner in quoted_substitutions(cmd):
        reset_shell_state(start, aliases=False)
        try:
            argvs = list(command_argvs(inner, fallback=False))
        except ValueError:
            continue
        for argv in argvs:
            track_shell_state(argv)
            check_argv(argv)
    reset_shell_state(start, aliases=False)
    try:
        for argv in command_argvs(cmd, fallback=False):
            track_shell_state(argv)
            check_argv(argv, local=not argv.nested)
    except ValueError:
        reset_shell_state(start)
        for argv in command_argvs(cmd):
            track_shell_state(argv)
            check_push_routes(argv)

    reset_shell_state(start)
    for segment in split_segments(cmd):
        if not segment.strip():
            continue
        tokens = tokenize(segment)
        if tokens is None:
            continue  # couldn't parse quoting — fail open

        track_shell_state(tokens)
        check_destructive(tokens, local=True)
        check_sql_drop(segment, tokens)
        check_push_routes(tokens)

        sub, repo_c, sub_args, _ = parse_git(tokens)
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
        else:
            track_branch_switch(sub, sub_args, repo)


if __name__ == "__main__":
    main()
