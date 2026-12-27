#!/usr/bin/env python3
"""Measure how often Claude Code sessions wait on the user, from local transcripts.

    friction.py [--days N] [--root DIR]        print the measures
    friction.py --dump FILE                    also write every Bash command
    friction.py replay FILE [--base REF]       run old and new hooks over a dump

The measures, over the transcripts under ~/.claude/projects of the last N days
(60 by default), main sessions and subagents apart:

  - agent turns that end in a question
  - user messages that are a bare go-ahead ("yes", "merge it"), by keyword
  - tool calls per user message
  - hook denials and hook asks per 1,000 tool calls, by hook and rule
  - review agent calls, and how many a commit followed before the next one

They are heuristics read from text, good for comparing one period with another,
not for exact counts. Nothing a transcript holds is printed besides counts: rules
are named from the hook's own reason, never from the command.

--dump writes one JSON object per Bash call (command, working directory, and the
hook rule that blocked it, if one did). Commands can hold secrets, so the file is
created readable by its owner only, is refused inside a git repository, and is
yours to delete: keep it in a scratch directory.

replay runs the PreToolUse hooks of a git ref (--base, default origin/master) and
of the working tree over each distinct command in a dump, the working tree's
git-safety.py both without and with --ask, and counts how the decisions differ.
The hooks read the command and never run it. Rules that look at a repository
(commit on a default branch, staged secrets, ignored directories) see it as it is
today, not as it was, so a change in those rows needs a second look. --out writes
the changed commands to a scratch file for that.
"""
import argparse
import collections
import datetime
import glob
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = ("block-secret-dumps.py", "git-safety.py")

QUESTION_TAIL = '*_)" '
GO_AHEAD = re.compile(
    r"^\s*(y|yes|yep|yeah|ok|okay|sure|go|go ahead|do it|proceed|approved?"
    r"|merge( it| the pr| pr)?|ship it|lgtm|continue|sounds good|yes please|please do"
    r"|looks good|push it|deploy( it)?|apply( it)?|1|2|a|b)\b[\s.!,]*(.{0,25})$",
    re.I | re.S)
GO_AHEAD_MAX = 40
REVIEW = re.compile(r"review|adversar|verifier|\bverify\b|\bblind\b", re.I)
HOOK_ERROR = re.compile(r"\s*PreToolUse:(\S+) hook error: (?:blocked by ([\w -]+?): )?(.*)", re.S)
COMMIT = re.compile(r"\bgit\b[^\n;&|]*\bcommit\b")
# Replay outcomes that are not a decision, and those that are not a block.
UNJUDGED = {"error", "timeout"}
NO_BLOCK = UNJUDGED | {"allow"}

# (text in a hook's reason, the rule's name), first match wins.
RULES = (
    ("recursive force delete", "rm -rf"),
    ("commit directly to", "commit on a default branch"),
    ("secret-shaped files", "secret-shaped file staged or committed"),
    ("too many aliases", "alias expansion limit"),
    ("force-push", "force push"),
    ("mirror push", "force push"),
    ("git reset --hard", "git reset --hard"),
    ("git clean", "git clean"),
    ("truncate", "truncate"),
    ("mkfs", "mkfs"),
    ("`dd`", "dd to a device"),
    ("DROP TABLE", "SQL drop"),
    ("/proc/<pid>/environ", "/proc environ"),
    ("systemctl show", "systemctl show"),
    ("ansible-vault view", "ansible-vault view"),
    ("kubectl get secret", "kubectl get secret"),
    ("service account token", "1Password service token"),
    ("op read", "1Password read"),
    ("printenv", "env over ssh"),
    ("ps e", "ps environment"),
    ("prints a file that holds secrets", "secret file printed"),
    ("This file holds secrets", "secret file read"),
)


def rule_name(reason: str) -> str:
    return next((name for text, name in RULES if text in reason), "other")


def text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict))
    return ""


class Tally:
    """Counts for one group of sessions."""

    def __init__(self):
        self.count = collections.Counter()
        self.blocks = collections.Counter()   # (hook, rule) -> denials
        self.asks = collections.Counter()     # (hook, rule) -> asks
        self.per_message = []                 # tool calls after each user message
        self.bash = []                        # dump rows


def hook_ask(attachment):
    """(hook, rule) when a PreToolUse hook answered "ask", else None."""
    if attachment.get("type") != "hook_success" or attachment.get("hookEvent") != "PreToolUse":
        return None
    try:
        spec = json.loads(attachment.get("stdout") or "")["hookSpecificOutput"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(spec, dict) or spec.get("permissionDecision") != "ask":
        return None
    reason = str(spec.get("permissionDecisionReason", ""))
    hook = os.path.basename(str(attachment.get("command", "")).split(" ")[0]) or "other"
    return hook, rule_name(reason)


def hook_block(rec, text):
    """(hook, rule) when this error result is a PreToolUse hook's deny, else None."""
    decision = rec.get("permissionDecision") or {}
    m = HOOK_ERROR.match(text)
    if m:
        return (m.group(2) or "other"), rule_name(m.group(3))
    if decision.get("source") == "hook" and decision.get("decision") == "reject":
        return "other", "other"
    return None


def scan(path, since, seen, tally, main):
    """Add one transcript file to tally. `seen` drops records a resumed session repeats."""
    count = tally.count
    uses = {}           # tool_use id -> dump row, for Bash
    counted = set()     # tool_use ids
    asked = set()
    last_text = None    # the agent's latest text since the last user message
    after_message = None
    review_open = False
    has_assistant = False

    def end_turn():
        nonlocal last_text
        if last_text is not None:
            count["turns"] += 1
            if last_text.rstrip().rstrip(QUESTION_TAIL).endswith("?"):
                count["turns ending in a question"] += 1
        last_text = None

    with open(path, errors="replace") as fh:
        for line in fh:
            if '"type":"user"' not in line and '"type":"assistant"' not in line \
                    and '"type":"attachment"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            kind = rec.get("type") if isinstance(rec, dict) else None
            if kind not in ("user", "assistant", "attachment"):
                continue
            if rec.get("timestamp", "9") < since or rec.get("uuid") in seen:
                continue
            seen.add(rec.get("uuid"))

            if kind == "attachment":
                attachment = rec.get("attachment") or {}
                ask = hook_ask(attachment)
                if ask and attachment.get("toolUseID") not in asked:
                    asked.add(attachment.get("toolUseID"))
                    tally.asks[ask] += 1
                continue

            content = (rec.get("message") or {}).get("content")
            blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
            if kind == "assistant":
                has_assistant = True
                for block in blocks:
                    if block.get("type") == "text" and block.get("text", "").strip():
                        last_text = block["text"]
                    elif block.get("type") == "tool_use" and block.get("id") not in counted:
                        name, args = block.get("name"), block.get("input") or {}
                        counted.add(block["id"])
                        count["tool calls"] += 1
                        if after_message is not None:
                            after_message += 1
                        if name == "Bash":
                            command = str(args.get("command", ""))
                            uses[block["id"]] = {"cmd": command, "cwd": rec.get("cwd"),
                                                 "main": main, "blocked": None}
                            if review_open and COMMIT.search(command):
                                count["review calls a commit followed"] += 1
                                review_open = False
                        elif name in ("Agent", "Task"):
                            count["agent calls"] += 1
                            label = f"{args.get('description', '')} {args.get('subagent_type', '')}"
                            if REVIEW.search(label):
                                count["review agent calls"] += 1
                                review_open = True
                continue

            results = [b for b in blocks if b.get("type") == "tool_result"]
            if results:
                for block in results:
                    if not block.get("is_error"):
                        continue
                    blocked = hook_block(rec, text_of(block.get("content")))
                    if blocked:
                        tally.blocks[blocked] += 1
                        row = uses.get(block.get("tool_use_id"))
                        if row:
                            row["blocked"] = ": ".join(blocked)
                continue

            origin = (rec.get("origin") or {}).get("kind")
            turn_origin = rec.get("turnOrigin")
            peer = "peer" in (origin, turn_origin)
            if rec.get("isCompactSummary") or (rec.get("isMeta") and not peer):
                continue
            end_turn()
            human = turn_origin == "human" or (turn_origin is None and origin == "human")
            if human and not rec.get("isMeta"):
                count["user messages"] += 1
                if after_message is not None:
                    tally.per_message.append(after_message)
                after_message = 0
                text = text_of(content).strip()
                if text and len(text) <= GO_AHEAD_MAX and GO_AHEAD.match(text):
                    count["bare go-ahead messages"] += 1

    end_turn()
    if after_message is not None:
        tally.per_message.append(after_message)
    if has_assistant:
        count["sessions"] += 1
    tally.bash.extend(uses.values())


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))] if ordered else None


def share(part, whole) -> str:
    return f"{part:,} of {whole:,} ({100 * part / whole:.0f}%)" if whole else "0 of 0"


def print_tally(label, tally):
    count = tally.count
    tools = count["tool calls"]
    denials, asks = sum(tally.blocks.values()), sum(tally.asks.values())
    print(f"\n== {label}: {count['sessions']:,} sessions")
    print("turns ending in a question:  " + share(count["turns ending in a question"], count["turns"]))
    print("bare go-ahead messages:      " + share(count["bare go-ahead messages"], count["user messages"]))
    if tally.per_message:
        print(f"tool calls per user message: median {statistics.median(tally.per_message):g}, "
              f"p90 {percentile(tally.per_message, 0.9)}")
    print(f"tool calls:                  {tools:,}")
    per_thousand = 1000 * (denials + asks) / tools if tools else 0
    print(f"hook denials + asks:         {denials:,} + {asks:,}, {per_thousand:.1f} per 1,000 tool calls")
    for title, rows in (("denied", tally.blocks), ("asked", tally.asks)):
        for (hook, rule), n in rows.most_common():
            print(f"  {title} {n:5,}  {hook}: {rule}")
    print("review agent calls:          " + share(count["review agent calls"], count["agent calls"])
          + f"; a commit followed {count['review calls a commit followed']:,}")


def outside_repositories(path: str) -> str:
    """path, absolute and with links followed, or exit: a dump may hold secrets and
    must never be committed."""
    path = os.path.realpath(path)
    directory = os.path.dirname(path)
    if not os.path.isdir(directory):
        sys.exit(f"cannot write {path}: {directory} is not a directory")
    inside = subprocess.run(["git", "-C", directory, "rev-parse", "--show-toplevel"],
                            capture_output=True, text=True, check=False)
    if inside.returncode == 0:
        sys.exit(f"refusing to write {path}: it is inside the git repository "
                 f"{inside.stdout.strip()}. Use a scratch directory.")
    return path


def write_private(path: str, rows) -> None:
    """Write rows to path, readable by its owner only, also when the file was there
    already with a wider mode. A link at path is refused, not followed."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as fh:
        os.fchmod(fd, 0o600)
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def report(args) -> None:
    dump = outside_repositories(args.dump) if args.dump else None
    root = os.path.expanduser(args.root)
    cutoff = time.time() - args.days * 86400
    since = datetime.datetime.fromtimestamp(cutoff, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    groups = (
        ("main sessions", True, glob.glob(os.path.join(root, "*", "*.jsonl"))),
        ("subagents", False,
         glob.glob(os.path.join(root, "*", "*", "subagents", "**", "*.jsonl"), recursive=True)),
    )
    seen, rows = set(), []
    print(f"Claude Code transcripts under {args.root}, last {args.days} days")
    for label, main, files in groups:
        tally = Tally()
        for path in sorted(f for f in files if os.path.getmtime(f) > cutoff):
            scan(path, since, seen, tally, main)
        print_tally(label, tally)
        rows += tally.bash
    if not seen:
        sys.exit(f"no transcript records found under {root}: wrong --root, or the format changed")
    if dump:
        write_private(dump, rows)
        blocked = sum(1 for r in rows if r["blocked"])
        print(f"\nwrote {len(rows):,} Bash commands ({blocked:,} blocked by a hook) to {dump}; "
              "it may hold secrets, delete it when done")


# --- replay ------------------------------------------------------------------
def hook_path(directory: str, name: str) -> str:
    """The hook in a source tree (executable_<name>) or an installed one (<name>)."""
    for candidate in ("executable_" + name, name):
        path = os.path.join(directory, candidate)
        if os.path.isfile(path):
            return path
    sys.exit(f"no {name} in {directory}")


def decide(script, flags, row) -> str:
    """One hook's answer to one command: "allow", "deny: <rule>", "ask: <rule>"."""
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": {"command": row["cmd"]}}
    if row.get("cwd"):
        payload["cwd"] = row["cwd"]
    try:
        res = subprocess.run([sys.executable, "-B", script, *flags], input=json.dumps(payload),
                             capture_output=True, text=True, timeout=120, check=False)
    except subprocess.TimeoutExpired:
        return "timeout"
    if res.returncode != 0:
        return "error"
    if not res.stdout.strip():
        return "allow"
    try:
        spec = json.loads(res.stdout)["hookSpecificOutput"]
        decision, reason = spec["permissionDecision"], spec["permissionDecisionReason"]
    except (ValueError, KeyError, TypeError):
        return "error"
    if decision == "ask":
        # One ask can list several reasons, one per line after the first.
        rules = sorted({rule_name(line) for line in reason.splitlines()[1:] or [reason]})
        return "ask: " + " + ".join(rules)
    return f"{decision}: {rule_name(reason)}"


def replay(args) -> None:
    out = outside_repositories(args.out) if args.out else None
    with open(args.dump) as fh:
        rows = list({(r["cmd"], r.get("cwd")): r for r in map(json.loads, fh)}.values())
    new_dir = os.path.join(REPO, "dot_claude", "hooks")
    with tempfile.TemporaryDirectory() as tmp:
        archive = subprocess.run(["git", "-C", REPO, "archive", args.base, "dot_claude/hooks"],
                                 capture_output=True, check=False)
        if archive.returncode != 0:
            sys.exit(f"cannot read the hooks at {args.base}: {archive.stderr.decode().strip()}")
        subprocess.run(["tar", "-x", "-C", tmp], input=archive.stdout, check=True)
        old_dir = os.path.join(tmp, "dot_claude", "hooks")
        # (column, hook) -> (script, flags)
        runs = {(title, name): (hook_path(directory, name), [])
                for title, directory in ((args.base, old_dir), ("working tree", new_dir))
                for name in HOOKS}
        runs["working tree --ask", "git-safety.py"] = (hook_path(new_dir, "git-safety.py"), ["--ask"])

        def judge(row):
            return {run: decide(script, flags, row) for run, (script, flags) in runs.items()}

        with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
            results = list(pool.map(judge, rows))

    print(f"{len(rows):,} distinct commands; hooks of {args.base} against the working tree")
    changed = []
    for new in runs:
        title, name = new
        if title == args.base:
            continue
        old = args.base, name
        moves = collections.Counter((r[old], r[new]) for r in results)
        print(f"\n== {name}: {args.base} -> {title}")
        for (before, after), n in sorted(moves.items(), key=lambda kv: (kv[0][0], -kv[1])):
            mark = "  " if before == after else "* "
            print(f"{mark}{n:6,}  {before}  ->  {after}")
        # A hook that crashed or timed out gave no decision: neither a block nor a pass.
        new_blocks = sum(n for (b, a), n in moves.items() if b == "allow" and a not in NO_BLOCK)
        lost = sum(n for (b, a), n in moves.items() if b not in NO_BLOCK and a == "allow")
        unjudged = sum(n for pair, n in moves.items() if UNJUDGED & set(pair))
        print(f"new blocks: {new_blocks:,}; lost blocks: {lost:,}; "
              f"not judged (hook error or timeout): {unjudged:,}")
        changed += [{**row, "hook": name, "column": title, "old": r[old], "new": r[new]}
                    for row, r in zip(rows, results) if r[old] != r[new]]
    if out:
        write_private(out, changed)
        print(f"\nwrote {len(changed):,} changed decisions to {out}; it may hold secrets")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--days", type=int, default=60, help="how far back to read (default 60)")
    parser.add_argument("--root", default="~/.claude/projects", help="transcript directory")
    parser.add_argument("--dump", metavar="FILE",
                        help="write every Bash command to FILE, outside any repository")
    parser.set_defaults(run=report)
    sub = parser.add_subparsers()
    rp = sub.add_parser("replay", help="run old and new hooks over a dump and count the changes")
    rp.add_argument("dump", help="a file written by --dump")
    rp.add_argument("--base", default="origin/master", help="git ref holding the old hooks")
    rp.add_argument("--out", metavar="FILE",
                    help="write the commands whose decision changed to FILE, outside any repository")
    rp.set_defaults(run=replay)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
