#!/usr/bin/env python3
"""Exercise the rendered settings.json modify_ script the way chezmoi runs it.

chezmoi pipes the current ~/.claude/settings.json to the script on stdin (empty
when the file does not exist yet) and writes stdout back. This checks that an
empty, a garbage, and a populated input all produce a JSON object, that runtime
keys survive the merge, that env sets the default subagent model and keeps its
other keys, and that every command the settings point at exists in
the rendered destination next to the script.

Usage: check_modify_settings.py <rendered-modify-script> <rendered-destination>
"""
import json
import os
import subprocess
import sys

SAMPLE = {
    "model": "opus",
    "enabledPlugins": {"example@market": True},
    "hooks": {"PreToolUse": [{"matcher": "Stale", "hooks": []}]},
    "env": {"EXAMPLE": "1", "CLAUDE_CODE_SUBAGENT_MODEL": "fable"},
}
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


def main() -> None:
    script, dest = sys.argv[1], sys.argv[2]

    for stdin in ("", "not json", "[]"):
        out = run(script, stdin)
        for key in ("permissions", "hooks", "statusLine"):
            if key not in out:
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

    for cmd in commands(merged):
        exe = cmd.split()[0]
        path = os.path.join(dest, exe[2:]) if exe.startswith("~/") else exe
        if not os.path.isfile(path):
            sys.exit(f"settings.json runs {exe}, which the profile does not install")
    print(f"ok: {script}")


if __name__ == "__main__":
    main()
