"""Tests for the helpers in dot_claude/hooks/_hookio.py that the hooks share."""
import sys
import time
import unittest

from hookrun import HOOKS_DIR

sys.path.insert(0, HOOKS_DIR)
sys.dont_write_bytecode = True  # keep _hookio's bytecode out of the source tree
from _hookio import (  # noqa: E402
    bash_code, bash_command, command_argvs, strip_file_heredocs,
)

BODY = "rm -rf build\n"

# (command, what is left): a body that is only ever a file's content goes, with its
# `<<word`, and the rest of the command line stays.
STRIPPED = [
    (f"cat > notes.md <<'EOF'\n{BODY}EOF\necho hi", "cat > notes.md \necho hi"),
    (f"cat <<EOF > notes.md\n{BODY}EOF", "cat  > notes.md"),
    (f"cat >> notes.md <<\"EOF\"\n{BODY}EOF", "cat >> notes.md "),
    (f"cat <<\\EOF > f\n`{BODY}`\nEOF", "cat  > f"),
    (f"/bin/cat >f <<-'EOF'\n\t{BODY}\tEOF\nls", "/bin/cat >f \nls"),
    (f"tee notes.md <<'EOF'\n{BODY}EOF", "tee notes.md "),
    (f"cat > f <<EOF || echo failed\n{BODY}EOF", "cat > f  || echo failed"),
    (f"cat > f <<EOF && make\n{BODY}EOF\nls", "cat > f  && make\nls"),
    (f"mkdir -p d && cat > d/f <<'EOF'\n{BODY}EOF", "mkdir -p d && cat > d/f "),
    (f"cd x && cat > f <<'A'\n{BODY}A\ncat >> g <<'B'\n{BODY}B\nls",
     "cd x && cat > f \ncat >> g \nls"),
    (f"cat > 'my notes.md' <<'EOF'\n$(echo) `x` {BODY}EOF", "cat > 'my notes.md' "),
    (f"tee -a notes.md <<'EOF' >/dev/null 2>&1\n{BODY}EOF\nls >/dev/null",
     "tee -a notes.md  >/dev/null 2>&1\nls >/dev/null"),
    # Named again only to hand it to git, gh or glab as a message file.
    (f"cat > msg.txt <<'EOF'\n{BODY}EOF\ngit commit -F msg.txt",
     "cat > msg.txt \ngit commit -F msg.txt"),
    (f"cat > /tmp/msg.txt <<'EOF'\n{BODY}EOF\ngit -C repo commit -q --file=/tmp/msg.txt && ls",
     "cat > /tmp/msg.txt \ngit -C repo commit -q --file=/tmp/msg.txt && ls"),
    (f"cat > \"$TMP/body.md\" <<'EOF'\n{BODY}EOF\ngh pr create --title x --body-file \"$TMP/body.md\"",
     "cat > \"$TMP/body.md\" \ngh pr create --title x --body-file \"$TMP/body.md\""),
    (f"cat > d.md <<'EOF'\n{BODY}EOF\nglab mr create --description-file d.md",
     "cat > d.md \nglab mr create --description-file d.md"),
]

# Left exactly as written: the body may be run, or the hook can't tell.
KEPT = [
    f"bash <<'EOF'\n{BODY}EOF",
    f"python3 - <<'EOF'\n{BODY}EOF",
    f"ssh host <<'EOF'\n{BODY}EOF",
    f"ssh host cat > f <<'EOF'\n{BODY}EOF",
    f"sudo tee /etc/x <<'EOF'\n{BODY}EOF",
    f"cat <<'EOF'\n{BODY}EOF",                      # printed, not stored
    f"cat <<'EOF' >&2\n{BODY}EOF",
    f"cat <<'EOF' 2> errors\n{BODY}EOF",
    f"cat <<'EOF' | sh\n{BODY}EOF",
    f"cat > f <<'EOF' | sh\n{BODY}EOF",
    f"tee f <<'EOF' | sh\n{BODY}EOF",
    f"cat > >(sh) <<'EOF'\n{BODY}EOF",
    f"cat <<EOF > f\n$(rm -rf build)\nEOF",       # the shell runs these in a body
    f"cat <<EOF > f\n`rm -rf build`\nEOF",
    f"x=$(cat > f <<'EOF'\n{BODY}EOF\n)",
    f"(cat > f <<'EOF'\n{BODY}EOF\n)",
    f"echo \"$(cat > f <<'EOF'\n{BODY}EOF\n)\"",
    f"cat > f <<'A' <<'B'\na\nA\n{BODY}B",          # two on one line
    f"cat > f <<'EOF'\n{BODY}",                    # unterminated
    f"cat > f <<EOF.x\n{BODY}EOF.x",               # not a plain delimiter
    f"echo 'cat > f' <<'EOF'\n{BODY}EOF",
    # The file is named again, so the command line may run it.
    f"cat > x.sh <<'EOF'\n{BODY}EOF\nbash x.sh",
    f"cat > /tmp/x.sh <<'EOF'\n{BODY}EOF\nchmod +x /tmp/x.sh && /tmp/x.sh",
    f"cat > x.sh <<'EOF' && sh ./x.sh\n{BODY}EOF",
    f"tee run.sh <<'EOF'\n{BODY}EOF\n. ./run.sh",
    f"cat > \"$T\" <<'EOF'\n{BODY}EOF\nbash \"$T\"",
    f"cat > job.py <<'EOF'\n{BODY}EOF\npython3 job.py",
    f"cat > notes.md <<'EOF'\n{BODY}EOF\ngit add notes.md",
    f"cat > cfg <<'EOF'\n{BODY}EOF\nssh -F cfg host",
    f"cat > msg <<'EOF'\n{BODY}EOF\ngit commit -F msg && sh msg",
    f"cat > msg <<'EOF'\n{BODY}EOF\nsudo git commit -F msg",
    f"cat > a.sh <<'A'\n{BODY}A\ncat > b.sh <<'B'\nsh a.sh\nB\nsh b.sh",
    "cat notes.md",
    "",
]


class StripFileHeredocsTest(unittest.TestCase):
    def test_bodies_that_only_fill_a_file_are_dropped(self):
        for command, left in STRIPPED:
            with self.subTest(command=command):
                self.assertEqual(strip_file_heredocs(command), left)

    def test_every_other_body_is_kept(self):
        for command in KEPT:
            with self.subTest(command=command):
                self.assertEqual(strip_file_heredocs(command), command)

    def test_stays_linear_on_long_commands(self):
        n = 20_000
        for name, filler in (
            ("here-document operators", "<<A " * n + "\n"),
            ("unclosed here-documents", "cat <<A\n" * n),
            ("file here-documents", "cat > f <<'A'\nx\nA\n" * n),
            ("files written once", "".join(f"cat > f{i} <<'A'\nx\nA\n" for i in range(n))),
            ("mentions of one file", "cat > f <<'A'\nx\nA\n" + "git commit -F f\n" * n),
            ("mentions on one line", "cat > f <<'A'\nx\nA\ngit commit" + " -F f" * n),
            ("unclosed substitutions", '"$(a ' * n),
            ("open parentheses", '"$(' + "(" * n),
            ("backticks", '"`a`" ' * n),
        ):
            with self.subTest(name):
                started = time.monotonic()
                strip_file_heredocs(filler)
                self.assertLess(time.monotonic() - started, 5)


class BashCodeTest(unittest.TestCase):
    """bash_code() drops file here-documents, but nothing from a command whose
    closing line a joined continuation may have moved."""

    @staticmethod
    def payload(command):
        return {"tool_input": {"command": command}}

    def test_file_bodies_are_dropped(self):
        for command in (
            f"cat > f <<'EOF'\n{BODY}EOF\nls",
            f"cat > f <<'EOF'\nmake \\\n  clean\n{BODY}EOF\nls",
        ):
            with self.subTest(command=command):
                self.assertNotIn(BODY.strip(), bash_code(self.payload(command)))

    def test_nothing_is_dropped_when_a_closing_line_follows_a_continued_one(self):
        between = "git status\n"
        for command in (
            # The shell joins nothing in a body whose delimiter is quoted ...
            f"cat > a <<'EOF'\nroot = C:\\data\\\nEOF\n{between}cat > b <<'EOF'\nhi\nEOF",
            f"cat > a <<\"EOF\"\nx \\\n\tEOF\n{between}cat > b <<'EOF'\nhi\nEOF",
            # ... nor after a comment.
            f"cat > a <<'EOF' # note \\\nEOF\n{between}cat > b <<'EOF'\nhi\nEOF",
            # Two continued lines in a row.
            f"cat > a <<'END'\nx \\\ny \\\nEND\n{between}cat > b <<'END'\nhi\nEND",
        ):
            with self.subTest(command=command):
                payload = self.payload(command)
                self.assertEqual(bash_code(payload), bash_command(payload))
                self.assertIn(between.strip(), bash_code(payload))

    def test_missing_command_is_empty(self):
        for payload in ({}, {"tool_input": None}, {"tool_input": {"command": 3}}):
            self.assertEqual(bash_code(payload), "")


class NestedArgvTest(unittest.TestCase):
    def test_commands_inside_another_commands_argument_are_marked_nested(self):
        cases = {
            "rm -rf build": [False],
            "cd web && rm -rf build": [False, False],
            "bash -c 'rm -rf build'": [False, True],
            "ssh host 'cd app && rm -rf build'": [False, True, True],
            'echo "$(rm -rf build)"': [False, True],
            "sudo bash -c 'rm -rf build' && ls": [False, True, False],
        }
        for command, nested in cases.items():
            with self.subTest(command=command):
                self.assertEqual([argv.nested for argv in command_argvs(command)], nested)

    def test_each_command_knows_what_joins_it_to_its_neighbours(self):
        cases = {
            "cd web && ls": [("", "&&"), ("&&", "\n")],
            "cd web 2>/dev/null; ls | head": [("", ";"), (";", "|"), ("|", "\n")],
            "cd web || exit 1": [("", "||"), ("||", "\n")],
            "(cd web && ls)\nls": [("(", "&&"), ("&&", ")\n"), (")\n", "\n")],
            "sleep 5 & ls": [("", "&"), ("&", "\n")],
            'git commit -m "a (b) && c | d"': [("", "\n")],
        }
        for command, joins in cases.items():
            with self.subTest(command=command):
                self.assertEqual([(argv.before, argv.after) for argv in command_argvs(command)],
                                 joins)

    def test_a_here_document_marks_the_command_it_feeds(self):
        cases = {
            "ssh host <<'EOF'\nls\nEOF": [True, False, False],
            "cat <<< text && ls": [True, False],
            "cat < notes.md > copy.md": [False],
            "git commit -m \"$(cat <<'EOF'\nmsg\nEOF\n)\"": [False, True],
        }
        for command, fed in cases.items():
            with self.subTest(command=command):
                self.assertEqual([argv.heredoc for argv in command_argvs(command)], fed)


if __name__ == "__main__":
    unittest.main()
