"""Tests for the helpers in dot_claude/hooks/_hookio.py that the hooks share."""
import sys
import unittest

from hookrun import HOOKS_DIR

sys.path.insert(0, HOOKS_DIR)
sys.dont_write_bytecode = True  # keep _hookio's bytecode out of the source tree
from _hookio import command_argvs  # noqa: E402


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
