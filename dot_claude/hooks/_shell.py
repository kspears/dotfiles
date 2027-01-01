"""Reads a command line the way a shell does, to tell text that is only data from
commands. Shared by git-safety.py and block-secret-dumps.py; import it as _hookio.py is
imported.
"""
import bisect
import fnmatch
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from _hookio import bash_command, command_name  # noqa: E402

# Words that open or close a block of shell control flow, or a function.
BLOCK_WORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "for",
               "case", "select", "function", "coproc", "fi", "done", "esac"}
ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.S)
# Commands that EXECUTE SQL — DROP TABLE/DATABASE is only dangerous through one of
# these, so we scope the check to them (avoids blocking `grep "DROP TABLE"`).
SQL_CLIENTS = {"psql", "mysql", "mariadb", "sqlite3", "sqlite", "cockroach", "usql"}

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
    simple = Simple  # what it makes of each command; a subclass may know more of them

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
                command = self.simple(pipeline, context)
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
        mentions = [w for w in words if named.search(w.value) or self.glob_matches(w, file)]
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

    def glob_matches(self, word, file):
        last, name = word.name, file.name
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


def joined(text: str) -> str:
    """text with its backslash-continued lines joined, as _hookio does it."""
    return bash_command({"tool_input": {"command": text}})
