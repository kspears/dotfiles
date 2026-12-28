"""split_words() in dot_claude/hooks/_hookio.py must return shlex's own words."""
import itertools
import shlex
import sys
import unittest

from hookrun import HOOKS_DIR

sys.path.insert(0, HOOKS_DIR)
sys.dont_write_bytecode = True  # keep _hookio's bytecode out of the source tree
from _hookio import _LONG_RUN, _PUNCT, split_words  # noqa: E402

# The two ways the hooks split: shlex.split(), and the command splitter's lexer.
CONFIGS = (("", " \t\r\n"), (_PUNCT, " \t\r"))
# Runs just under and at the length that is handed to shlex as a stand-in, and the
# stand-in character itself, alone and inside a run.
RUNS = ("a" * (_LONG_RUN - 1), "a" * _LONG_RUN, ".key" * (_LONG_RUN // 4), "\0",
        "a\0" * _LONG_RUN)
# What can stand next to a run: whitespace, quotes, escapes and punctuation.
GLUE = (" ", "\t", "\n", "'", '"', "\\", ";", "<", "`", "\\'", '\\"', "' '", '" "', "#",
        "$(", "")


def shlex_words(cmd, punctuation, whitespace):
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=punctuation)
    lex.whitespace = whitespace
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


def outcome(split, *args):
    try:
        return split(*args)
    except ValueError as error:
        return "ValueError: %s" % error


class SplitWordsTest(unittest.TestCase):
    def test_words_are_the_ones_shlex_returns(self):
        for run, (before, after) in itertools.product(RUNS, itertools.product(GLUE, GLUE)):
            cmd = before + run + after + run + before
            for config in CONFIGS:
                with self.subTest(before=before, after=after, run=run[:8], config=config):
                    self.assertEqual(outcome(split_words, cmd, *config),
                                     outcome(shlex_words, cmd, *config))

    def test_the_defaults_are_shlex_split(self):
        for cmd in ("cat 'a b' \"c d\" e\\ f", "a" * 300 + " 'b" + "c" * 300 + "' d\\\n",
                    "x\0y " + "\0" * 300, ""):
            with self.subTest(cmd=cmd[:20]):
                self.assertEqual(split_words(cmd), shlex.split(cmd))


if __name__ == "__main__":
    unittest.main()
