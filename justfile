set positional-arguments

# List recipes
[private]
default:
    @just --list

# Full CI gate: render every profile, lint the output, test the hooks
check: lint test

# Render every machine profile into build/render/ (never touches $HOME)
render:
    ci/render.sh

# Static checks on rendered output: zsh -n, shellcheck, py_compile, JSON
lint: render
    ci/lint.sh

# Behavior tests for the Claude Code hooks; extra args go to unittest (e.g. -k redact)
test *args:
    python3 -B -m unittest discover -s tests "$@"

# How often sessions wait on the user, from local transcripts (e.g. --days 30; see ci/friction.py)
friction *args:
    python3 -B ci/friction.py "$@"
