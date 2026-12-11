#!/bin/bash
# SessionStart hook — flags drift in auto-memory and permissions so Claude
# runs a cleanup pass when thresholds are exceeded. Degrades silently
# if the project has no auto-memory dir or settings.local.json.

set -euo pipefail

# Only check on a fresh start: resume, /clear and compaction would repeat the
# notice mid-task. Skip reading stdin when run by hand from a terminal.
input=""
[ -t 0 ] || input=$(cat)
if [ -n "$input" ] && command -v jq >/dev/null 2>&1; then
  source=$(printf '%s' "$input" | jq -r '.source // "startup"' 2>/dev/null || echo startup)
  [ "$source" = "startup" ] || exit 0
fi

PROJECT_DIR="${CLAUDE_PROJECT_DIR:-$PWD}"

# Claude Code keys auto-memory to the main checkout, shared by its worktrees
# and subdirectories, so resolve the repo root before building the slug.
MEMORY_ROOT="$PROJECT_DIR"
git_common=$(git -C "$PROJECT_DIR" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)
case "$git_common" in
  */.git) MEMORY_ROOT="${git_common%/.git}" ;;
esac

# Claude Code replaces every non-alphanumeric character, so
# /Users/kevin/code/kspears.com -> -Users-kevin-code-kspears-com
SLUG=$(printf '%s' "$MEMORY_ROOT" | LC_ALL=C sed 's/[^A-Za-z0-9]/-/g')

PROJECT_STATE="$HOME/.claude/projects/$SLUG"
MEMORY_DIR="$PROJECT_STATE/memory"
MEMORY_FILE="$MEMORY_DIR/MEMORY.md"
LOCAL_SETTINGS="$PROJECT_DIR/.claude/settings.local.json"

# Claude Code loads only the first 200 lines or 25 KB of MEMORY.md, whichever
# comes first. Consolidate at ~60% of each cap, while there is still headroom.
MEMORY_LINES_THRESHOLD=120
MEMORY_BYTES_THRESHOLD=15000
PERMS_THRESHOLD=120

if [ -f "$MEMORY_FILE" ]; then
  lines=$(wc -l <"$MEMORY_FILE" | tr -d ' ')
  bytes=$(wc -c <"$MEMORY_FILE" | tr -d ' ')
  if [ "$lines" -gt "$MEMORY_LINES_THRESHOLD" ] || [ "$bytes" -gt "$MEMORY_BYTES_THRESHOLD" ]; then
    # One dated snapshot per day, taken before consolidation may merge or
    # delete memory files. mkdir fails if today's exists, so the notice fires
    # at most once a day and concurrent sessions do not both consolidate.
    backup="$PROJECT_STATE/memory-backups/$(date +%F)"
    mkdir -p "$(dirname "$backup")"
    if mkdir "$backup" 2>/dev/null; then
      cp -R "$MEMORY_DIR/." "$backup/"
      echo "Memory hygiene check: MEMORY.md is $lines lines / $bytes bytes" \
        "(thresholds $MEMORY_LINES_THRESHOLD lines / $MEMORY_BYTES_THRESHOLD bytes; it is truncated at 200 lines or 25 KB)."
      echo "  Memory directory: $MEMORY_DIR"
      echo "  Snapshot taken: $backup"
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
