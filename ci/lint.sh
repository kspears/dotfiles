#!/usr/bin/env bash
# Static checks on the rendered profiles in build/render/ (run ci/render.sh first).
#
# Files are classified by name and shebang rather than listed, so a file added to
# the repo is checked without touching this script: zsh -n for zsh, shellcheck for
# sh/bash, py_compile for Python, and a parse for every JSON file. An executable
# that fits none of those fails the run rather than going unchecked.
set -euo pipefail

src="$(cd "$(dirname "$0")/.." && pwd)"
out="$src/build/render"

[[ -d "$out" ]] || { echo "no render output in $out; run ci/render.sh first" >&2; exit 1; }

echo "==> shellcheck ci/"
shellcheck "$src"/ci/*.sh

status=0
for root in "$out"/*/; do
  root="${root%/}"
  profile="$(basename "$root")"
  zsh_files=() sh_files=() py_files=() json_files=()
  inputs=("$root/dest" "$root/scripts" "$root/modify_settings.py")

  # find runs in a process substitution, where set -e cannot see it fail.
  for path in "${inputs[@]}"; do
    [[ -e "$path" ]] || { echo "[$profile] missing $path; rerun ci/render.sh" >&2; exit 1; }
  done

  # -type f skips the skill symlinks, which point back into the source tree.
  while IFS= read -r -d '' f; do
    case "$f" in
      *.json) json_files+=("$f"); continue ;;
      *.py) py_files+=("$f"); continue ;;
      *.sh) sh_files+=("$f"); continue ;;
      *.zsh | */.zshrc | */.zshenv) zsh_files+=("$f"); continue ;;
    esac
    first=""
    IFS= read -r first < "$f" || true
    case "$first" in
      '#!'*zsh*) zsh_files+=("$f") ;;
      '#!'*python*) py_files+=("$f") ;;
      '#!'*bash* | '#!'*/sh | '#!'*' sh') sh_files+=("$f") ;;
      *)
        if [[ -x "$f" ]]; then
          echo "[$profile] unclassified executable: ${f#"$root"}" >&2
          status=1
        fi
        ;;
    esac
  done < <(find "${inputs[@]}" -type f -print0)

  # An empty bucket means classification broke, not that everything passed.
  if ((${#zsh_files[@]} == 0 || ${#sh_files[@]} == 0 || ${#py_files[@]} == 0 || ${#json_files[@]} == 0)); then
    echo "[$profile] a file type matched nothing; classification is broken" >&2
    exit 1
  fi

  echo "==> [$profile] zsh -n (${#zsh_files[@]} files)"
  for f in "${zsh_files[@]}"; do
    zsh -n "$f" || { echo "[$profile] zsh syntax error: ${f#"$root"}" >&2; status=1; }
  done

  echo "==> [$profile] shellcheck (${#sh_files[@]} files)"
  shellcheck --severity=warning "${sh_files[@]}" || status=1

  echo "==> [$profile] py_compile (${#py_files[@]} files)"
  python3 -m py_compile "${py_files[@]}" || status=1

  echo "==> [$profile] json (${#json_files[@]} files)"
  for f in "${json_files[@]}"; do
    python3 -m json.tool "$f" > /dev/null \
      || { echo "[$profile] invalid JSON: ${f#"$root"}" >&2; status=1; }
  done
done

exit "$status"
