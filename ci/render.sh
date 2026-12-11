#!/usr/bin/env bash
# Render every machine profile into build/render/<profile>/ without touching $HOME.
#
# For each profile: init a throwaway chezmoi config, apply into a temp destination
# (scripts excluded, so nothing is installed or executed), render the .chezmoiscripts
# templates on their own, and exercise the settings.json modify_ script against an
# empty and a sample input. Any template error in any profile fails the run.
set -euo pipefail

src="$(cd "$(dirname "$0")/.." && pwd)"
out="$src/build/render"
profiles=(home work consulting)

rm -rf "$out"
mkdir -p "$out"

for profile in "${profiles[@]}"; do
  echo "==> render $profile"
  root="$out/$profile"
  dest="$root/dest"
  mkdir -p "$dest" "$root/home" "$root/scripts"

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

  chezmoi init "${common[@]}" --promptChoice "Which machine type=$profile"
  grep -q "machine = \"$profile\"" "$root/chezmoi.toml"
  chezmoi apply "${common[@]}" --destination "$dest" --exclude scripts

  for script in "$src"/.chezmoiscripts/*; do
    name="$(basename "$script")"
    if [[ "$name" == *.tmpl ]]; then
      chezmoi execute-template "${common[@]}" < "$script" > "$root/scripts/${name%.tmpl}"
    else
      cp "$script" "$root/scripts/$name"
    fi
  done

  modify="$root/modify_settings.py"
  chezmoi execute-template "${common[@]}" \
    < "$src/dot_claude/modify_private_settings.json.tmpl" > "$modify"
  python3 "$src/ci/check_modify_settings.py" "$modify" "$dest"
done

echo "rendered ${#profiles[@]} profiles into $out"
