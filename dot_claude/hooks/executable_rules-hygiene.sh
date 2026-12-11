#!/bin/bash
# SessionStart hook — flags drift in auto-memory and permissions so Claude
# runs a cleanup pass when thresholds are exceeded. Degrades silently
# if the project has no auto-memory dir or settings.local.json.

set -euo pipefail

PROJECT_DIR="${CLAUDE_PROJECT_DIR:-$PWD}"
# Claude Code replaces every non-alphanumeric character, so
# /Users/kevin/code/kspears.com -> -Users-kevin-code-kspears-com
SLUG=$(printf '%s' "$PROJECT_DIR" | sed 's/[^A-Za-z0-9]/-/g')

MEMORY_FILE="$HOME/.claude/projects/$SLUG/memory/MEMORY.md"
LOCAL_SETTINGS="$PROJECT_DIR/.claude/settings.local.json"

# Claude Code loads only the first 200 lines or 25 KB of MEMORY.md, whichever
# comes first. Consolidate at ~60% of each cap, while there is still headroom.
MEMORY_LINES_THRESHOLD=120
MEMORY_BYTES_THRESHOLD=15360
PERMS_THRESHOLD=120

if [ -f "$MEMORY_FILE" ]; then
  lines=$(wc -l <"$MEMORY_FILE" | tr -d ' ')
  bytes=$(wc -c <"$MEMORY_FILE" | tr -d ' ')
  if [ "$lines" -gt "$MEMORY_LINES_THRESHOLD" ] || [ "$bytes" -gt "$MEMORY_BYTES_THRESHOLD" ]; then
    echo "Memory hygiene check: MEMORY.md is $lines lines / $bytes bytes" \
      "(thresholds $MEMORY_LINES_THRESHOLD lines / $MEMORY_BYTES_THRESHOLD bytes; it is truncated at 200 lines or 25 KB)."
    echo "  Run the consolidate-memory skill once the user's first request is done."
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
