#!/usr/bin/env python3
"""Exercise the rendered settings.json modify_ script the way chezmoi runs it.

chezmoi pipes the current ~/.claude/settings.json to the script on stdin (empty
when the file does not exist yet) and writes stdout back. This checks that an
empty, a garbage, and a populated input all produce a JSON object, that runtime
keys survive the merge, that env sets the default subagent model and keeps its
other keys, and that every command the settings point at exists in
the rendered destination next to the script. A home profile must set the auto-mode
keys with the built-in rules kept; a work profile must set neither and keep its own.
git-safety.py must run with --ask at home and without it at work.

Usage: check_modify_settings.py <rendered-modify-script> <rendered-destination> <profile>
"""
import json
import os
import re
import subprocess
import sys

SAMPLE = {
    "model": "opus",
    "enabledPlugins": {"example@market": True},
    "hooks": {"PreToolUse": [{"matcher": "Stale", "hooks": []}]},
    "env": {"EXAMPLE": "1", "CLAUDE_CODE_SUBAGENT_MODEL": "fable"},
    "autoMode": {"environment": ["set on the machine at runtime"], "hard_deny": ["kept"]},
}
AUTO_LISTS = ("environment", "allow", "soft_deny")
# A narrow allow rule resolves before the auto-mode classifier, so none may cover these.
GATED = ("gh pr merge 1 --squash", "gh repo delete x", "gh repo edit x --visibility public",
         "gh repo create x --public", "gh release create v1",
         "gh pr merge --squash --delete-branch 1", "gh repo archive x",
         "gh release upload v1 app.zip", "gh release delete v1", "gh repo rename x y",
         "gh pr merge --admin 1", "gh pr create --repo o/r --fill", "gh pr comment 5 --body x",
         "gh api -X PUT repos/o/r/pulls/1/merge", "gh api --method DELETE repos/o/r",
         "gh api repos/o/r/pulls/1/merge -X PUT", "gh api graphql -f query=mutation",
         "gh pr checkout 5 --force", "gh release download v1 --clobber",
         "gh run rerun 1", "gh run delete 1")
SUBAGENT_MODEL = "opus"


def run(script: str, stdin: str) -> dict:
    res = subprocess.run(
        [sys.executable, script], input=stdin, capture_output=True, text=True, check=False
    )
    if res.returncode != 0:
        sys.exit(f"{script} exited {res.returncode} on input {stdin!r}:\n{res.stderr}")
    try:
        out = json.loads(res.stdout)
    except ValueError as exc:
        sys.exit(f"{script} printed invalid JSON on input {stdin!r}: {exc}")
    if not isinstance(out, dict):
        sys.exit(f"{script} printed a JSON {type(out).__name__}, expected an object")
    return out


def commands(settings: dict):
    yield settings["statusLine"]["command"]
    for groups in settings["hooks"].values():
        for group in groups:
            for hook in group["hooks"]:
                yield hook["command"]


def covers(rule: str, cmd: str) -> bool:
    """Whether a Bash permission rule matches the command, read as Claude Code reads it."""
    if rule == "Bash":
        return True
    if not (rule.startswith("Bash(") and rule.endswith(")")):
        return False
    pattern = rule[len("Bash("):-1]
    if pattern.endswith(":*"):  # the older spelling of a trailing wildcard
        pattern = pattern[:-2] + " *"
    regex = ".*".join(re.escape(part) for part in pattern.split("*"))
    bare = pattern.endswith(" *") and cmd == pattern[:-2]
    return bare or re.fullmatch(regex, cmd) is not None


def check_git_safety(profile: str, settings: dict) -> None:
    """git-safety.py asks at home and denies at work, and runs on Bash exactly once."""
    found = [c for c in commands(settings) if c.split()[0].endswith("/git-safety.py")]
    flags = [c.split()[1:] for c in found]
    expected = [[]] if profile == "work" else [["--ask"]]
    if flags != expected:
        sys.exit(f"the {profile} profile should run git-safety.py once with {expected[0]}: {found!r}")
    bash = [g for g in settings["hooks"]["PreToolUse"] if g.get("matcher") == "Bash"]
    if [h["command"] for g in bash for h in g["hooks"]].count(found[0]) != 1:
        sys.exit("git-safety.py should be a PreToolUse hook on Bash")
    if profile != "work" and not any("rm -rf" in e for e in settings["autoMode"]["soft_deny"]):
        sys.exit("autoMode.soft_deny should keep its `rm -rf` entry: git-safety.py does not "
                 "judge a command it cannot split into words")


def check_auto_mode(profile: str, empty: dict, merged: dict) -> None:
    """Home manages autoMode and the default mode; work leaves both to the machine."""
    if profile == "work":
        if "autoMode" in empty or "defaultMode" in empty["permissions"]:
            sys.exit("the work profile should not set autoMode or permissions.defaultMode")
        if merged.get("autoMode") != SAMPLE["autoMode"]:
            sys.exit(f"the work profile should keep its own autoMode: {merged.get('autoMode')!r}")
        return
    for name, out in (("empty", empty), ("populated", merged)):
        if out["permissions"].get("defaultMode") != "auto":
            sys.exit(f"permissions.defaultMode should be auto for {name} input")
        auto = out.get("autoMode")
        if not isinstance(auto, dict):
            sys.exit(f"autoMode should be an object for {name} input")
        for key in AUTO_LISTS:
            entries = auto.get(key)
            if not isinstance(entries, list):
                sys.exit(f"autoMode.{key} should be a list for {name} input")
            # A list without "$defaults" replaces the built-in rules it holds.
            if "$defaults" not in entries:
                sys.exit(f"autoMode.{key} drops the built-in rules: add \"$defaults\"")
            if not all(isinstance(e, str) and e.strip() for e in entries):
                sys.exit(f"autoMode.{key} should hold only non-empty strings")
        for rule in out["permissions"]["allow"]:
            for cmd in GATED:
                if covers(rule, cmd):
                    sys.exit(f"{rule} approves `{cmd}` before the classifier sees it")
    if merged["autoMode"]["environment"] == SAMPLE["autoMode"]["environment"]:
        sys.exit("managed key 'autoMode' was not enforced over the existing value")
    if merged["autoMode"].get("hard_deny") != SAMPLE["autoMode"]["hard_deny"]:
        sys.exit("autoMode.hard_deny set on the machine was not preserved")


def main() -> None:
    script, dest, profile = sys.argv[1], sys.argv[2], sys.argv[3]

    for stdin in ("", "not json", "[]"):
        empty = run(script, stdin)
        for key in ("permissions", "hooks", "statusLine"):
            if key not in empty:
                sys.exit(f"managed key {key!r} missing for input {stdin!r}")

    merged = run(script, json.dumps(SAMPLE))
    for key in ("model", "enabledPlugins"):
        if merged.get(key) != SAMPLE[key]:
            sys.exit(f"unmanaged key {key!r} was not preserved: {merged.get(key)!r}")
    if merged["hooks"] == SAMPLE["hooks"]:
        sys.exit("managed key 'hooks' was not enforced over the existing value")
    expected_env = {"EXAMPLE": "1", "CLAUDE_CODE_SUBAGENT_MODEL": SUBAGENT_MODEL}
    if merged.get("env") != expected_env:
        sys.exit(f"env should keep other keys and set the subagent model: {merged.get('env')!r}")
    for stdin in ("", '{"env": "not an object"}'):
        env = run(script, stdin).get("env")
        if env != {"CLAUDE_CODE_SUBAGENT_MODEL": SUBAGENT_MODEL}:
            sys.exit(f"env subagent model not set for input {stdin!r}: {env!r}")

    deny = merged["permissions"].get("deny", [])
    for name in (".env", ".env.local", ".env.production", ".dev.vars", "*.pem",
                 "id_ed25519", ".aws/credentials"):
        if f"Read(//**/{name})" not in deny:
            sys.exit(f"permissions.deny should keep Claude from reading {name}: {deny!r}")
    # A deny rule also blocks Edit and `cat`, so a wildcard would lock out templates.
    if "Read(//**/.env.*)" in deny:
        sys.exit("permissions.deny should name .env variants, not deny .env.* and its templates")

    check_auto_mode(profile, run(script, ""), merged)
    check_git_safety(profile, merged)

    for cmd in commands(merged):
        exe = cmd.split()[0]
        path = os.path.join(dest, exe[2:]) if exe.startswith("~/") else exe
        if not os.path.isfile(path):
            sys.exit(f"settings.json runs {exe}, which the profile does not install")
    print(f"ok: {script}")


if __name__ == "__main__":
    main()
