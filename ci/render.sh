#!/usr/bin/env bash
# Render every machine profile into build/render/<profile>/ without touching $HOME.
#
# For each profile: init a throwaway chezmoi config, apply into a temp destination
# (run_ scripts excluded, so nothing is installed or executed), render every *.tmpl
# on its own so templates the OS filter skips (e.g. the macOS-only Brewfile on a
# Linux runner) are still executed, and exercise the settings.json modify_ script
# against empty and sample input. Any template error in any profile fails the run.
set -euo pipefail

src="$(cd "$(dirname "$0")/.." && pwd)"
out="$src/build/render"
# The profile list comes from the prompt in .chezmoi.toml.tmpl, so a new profile
# is rendered without editing this script.
# shellcheck disable=SC2016 # the $ is a literal in the sed pattern
read -r -a profiles <<< "$(sed -n 's/.*\$choices := list \(.*\) -}}.*/\1/p' "$src/.chezmoi.toml.tmpl" | tr -d '"')"
if ((${#profiles[@]} == 0)); then
  echo "could not read the machine choices from .chezmoi.toml.tmpl" >&2
  exit 1
fi

rm -rf "$out"
mkdir -p "$out"

for profile in "${profiles[@]}"; do
  echo "==> render $profile"
  root="$out/$profile"
  dest="$root/dest"
  mkdir -p "$dest" "$root/home" "$root/scripts" "$root/templates"

  # A private HOME keeps chezmoi's defaults (config, state, cache) and every
  # .chezmoi.homeDir reference inside the temp tree.
  export HOME="$root/home"
  export XDG_CONFIG_HOME="$HOME/.config" XDG_CACHE_HOME="$HOME/.cache"
  export XDG_DATA_HOME="$HOME/.local/share" XDG_STATE_HOME="$HOME/.local/state"
  common=(
    --source "$src"
    --config "$root/chezmoi.toml"
    --persistent-state "$root/chezmoistate.boltdb"
    --cache "$root/cache"
    --no-tty
  )

  # stdin from /dev/null: if the prompt text drifts from this answer, init fails
  # instead of waiting on a terminal or silently taking the default.
  chezmoi init "${common[@]}" --promptChoice "Which machine type=$profile" < /dev/null
  grep -q "machine = \"$profile\"" "$root/chezmoi.toml"
  chezmoi apply "${common[@]}" --destination "$dest" --exclude scripts

  # Every template is rendered exactly once, here; the steps below copy from it.
  # Dot-directories other than .chezmoi* are pruned, as chezmoi itself ignores
  # them; that also keeps nested worktrees under .claude/ out of the scan.
  while IFS= read -r -d '' tmpl; do
    rel="${tmpl#"$src"/}"
    mkdir -p "$root/templates/$(dirname "$rel")"
    chezmoi execute-template "${common[@]}" < "$tmpl" > "$root/templates/${rel%.tmpl}"
  done < <(find "$src" -mindepth 1 \( -type d -name '.*' ! -name '.chezmoi*' -o -path "$src/build" \) \
    -prune -o -name '*.tmpl' ! -name .chezmoi.toml.tmpl -type f -print0)

  for script in "$src"/.chezmoiscripts/*; do
    name="$(basename "$script")"
    if [[ "$name" == *.tmpl ]]; then
      cp "$root/templates/.chezmoiscripts/${name%.tmpl}" "$root/scripts/"
    else
      cp "$script" "$root/scripts/"
    fi
  done

  modify="$root/modify_settings.py"
  cp "$root/templates/dot_claude/modify_private_settings.json" "$modify"
  python3 "$src/ci/check_modify_settings.py" "$modify" "$dest" "$profile"
done

echo "rendered ${#profiles[@]} profiles into $out"
