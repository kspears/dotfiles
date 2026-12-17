#!/bin/bash
# Codex loads ~/.codex/AGENTS.md on its own. A model_instructions_file setting that points
# at the same rules loads them twice and replaces Codex's built-in instructions, so drop it.
# An earlier script here wrote that setting; before it, the path was ~/.agents/shared/rules.md.
# ~/.codex/config.toml is machine-local, so only that line is touched, and only for those paths.
set -e

config="$HOME/.codex/config.toml"
[ -f "$config" ] || exit 0
config=$(readlink -f "$config") # edit the real file if the config is a symlink

home=$(printf '%s' "$HOME" | sed 's/[][\.*^$+?(){}|]/\\&/g')
pattern="^[[:space:]]*model_instructions_file[[:space:]]*=[[:space:]]*[\"']$home/(\.codex/AGENTS|\.agents/shared/rules)\.md[\"'][[:space:]]*(#.*)?\$"
grep -qE "$pattern" "$config" || exit 0

tmp=$(mktemp "$config.XXXXXX")
trap 'rm -f "$tmp"' EXIT
cp -p "$config" "$tmp"                                 # keeps the permissions
grep -vE "$pattern" "$config" > "$tmp" || [ $? -eq 1 ] # 1: no other lines
mv "$tmp" "$config"
