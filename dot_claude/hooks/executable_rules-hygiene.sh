#!/bin/bash
# SessionStart hook (registered for "startup" only) — flags drift in auto-memory
# and permissions so Claude runs a cleanup pass when thresholds are exceeded.
# Degrades silently if the project has no auto-memory dir or settings.local.json.

set -euo pipefail

PROJECT_DIR="${CLAUDE_PROJECT_DIR:-$PWD}"

# Claude Code keys auto-memory to the main checkout, shared by its worktrees
# and subdirectories, so resolve the repo root before building the slug.
MEMORY_ROOT="$PROJECT_DIR"
git_common=$(git -C "$PROJECT_DIR" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)
case "$git_common" in
  */.git) MEMORY_ROOT="${git_common%/.git}" ;;
esac

# Claude Code replaces every character outside ASCII letters and digits with
# one '-', so /Users/kevin/code/kspears.com -> -Users-kevin-code-kspears-com.
# The set is spelled out: locale-aware A-Z ranges can match accented letters.
SLUG=${MEMORY_ROOT//[^ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789]/-}

PROJECT_STATE="$HOME/.claude/projects/$SLUG"
MEMORY_DIR="$PROJECT_STATE/memory"
MEMORY_FILE="$MEMORY_DIR/MEMORY.md"
LOCAL_SETTINGS="$PROJECT_DIR/.claude/settings.local.json"

# Claude Code loads only the first 200 lines or 25 KB of MEMORY.md, whichever
# comes first. Consolidate at ~60% of each cap, down to ~two-thirds of that.
MEMORY_LINES_THRESHOLD=120
MEMORY_BYTES_THRESHOLD=15000
MEMORY_LINES_TARGET=80
MEMORY_BYTES_TARGET=10000
PERMS_THRESHOLD=120

# Headless runs (claude -p, Agent SDK) set an sdk-* entrypoint. Leave the
# day's snapshot and notice for an interactive session.
case "${CLAUDE_CODE_ENTRYPOINT:-}" in
  sdk-*) interactive=false ;;
  *) interactive=true ;;
esac

if $interactive && [ -f "$MEMORY_FILE" ] && [ -r "$MEMORY_FILE" ]; then
  read -r lines bytes _ < <(wc -lc <"$MEMORY_FILE")
  if [ "$lines" -gt "$MEMORY_LINES_THRESHOLD" ] || [ "$bytes" -gt "$MEMORY_BYTES_THRESHOLD" ]; then
    # One dated snapshot per day, taken before consolidation may merge or
    # delete memory files. mkdir fails if today's exists, so the notice fires
    # at most once a day and concurrent sessions do not both consolidate.
    mkdir -p "$PROJECT_STATE/memory-backups"
    backup="$PROJECT_STATE/memory-backups/$(date +%F)"
    if mkdir "$backup" 2>/dev/null; then
      # No snapshot, no notice: release today's lock and retry next session.
      cp -R "$MEMORY_DIR/." "$backup/" 2>/dev/null || { rm -r "$backup"; exit 0; }
      echo "Memory hygiene check: MEMORY.md is $lines lines / $bytes bytes" \
        "(thresholds $MEMORY_LINES_THRESHOLD lines / $MEMORY_BYTES_THRESHOLD bytes; it is truncated at 200 lines or 25 KB)."
      echo "  Memory directory: $MEMORY_DIR"
      echo "  Snapshot taken: $backup"
      echo "  After the requested work in your first response is done (in plan mode, after the plan is approved)," \
        "consolidate this memory directory with the consolidate-memory skill, or without it: merge duplicates," \
        "retire stale or finished-project memories (including Saved Plans rows marked Done), convert relative dates" \
        "to absolute, and tidy the index." \
        "Do not delete memory files created or edited in this session: the snapshot predates them."
      echo "  Target: MEMORY.md under $MEMORY_LINES_TARGET lines and $MEMORY_BYTES_TARGET bytes." \
        "Report what was merged or pruned, and the snapshot path, in one line."
    fi
  fi
fi

if [ -f "$LOCAL_SETTINGS" ] && command -v jq >/dev/null 2>&1; then
  count=$(jq -r '.permissions.allow | length // 0' "$LOCAL_SETTINGS" 2>/dev/null || echo 0)
  if [ "$count" -gt "$PERMS_THRESHOLD" ]; then
    echo "Permissions hygiene check: .claude/settings.local.json has $count permission entries" \
      "(threshold $PERMS_THRESHOLD) — likely has duplicates or stale one-offs."
    echo "  Suggest a cleanup pass: prune stale entries, de-dupe, promote common permissions to global."
  fi
fi
