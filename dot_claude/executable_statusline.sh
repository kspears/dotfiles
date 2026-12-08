#!/bin/bash
input=$(cat)

# -- Shell prompt fields --
TIME=$(date +%H:%M)
CWD=$(echo "$input" | jq -r '.workspace.current_dir // ""')
# Abbreviate home directory as ~
HOME_ESC=$(printf '%s\n' "$HOME" | sed 's/[[\.*^$()+?{|]/\\&/g')
CWD_DISPLAY=$(echo "$CWD" | sed "s|^$HOME_ESC|~|")

# Git info (skip locks to avoid contention)
GIT_INFO=""
if branch=$(cd "$CWD" 2>/dev/null && git --no-optional-locks symbolic-ref --short HEAD 2>/dev/null); then
  dirty=""
  [[ -n $(cd "$CWD" 2>/dev/null && git --no-optional-locks status --porcelain 2>/dev/null) ]] && dirty="*"
  GIT_INFO=" ($branch$dirty)"
fi

# AWS profile
AWS_INFO=""
[[ -n "$AWS_PROFILE" ]] && AWS_INFO=" aws:$AWS_PROFILE"

# k8s context
K8S_INFO=""
kubeconfig="${KUBECONFIG:-$HOME/.kube/config}"
if [[ -f "$kubeconfig" ]]; then
  ctx=$(grep "^current-context:" "$kubeconfig" 2>/dev/null | awk '{print $2}')
  [[ -n "$ctx" && "$ctx" != "null" ]] && K8S_INFO=" ⎈ $ctx"
fi

# -- Claude fields --
MODEL=$(echo "$input" | jq -r '.model.display_name // "unknown"')
PCT=$(echo "$input" | jq -r '.context_window.used_percentage // 0' | cut -d. -f1)

FILLED=$((PCT / 10))
EMPTY=$((10 - FILLED))
BAR=$(printf "%${FILLED}s" | tr ' ' '▓')$(printf "%${EMPTY}s" | tr ' ' '░')

# Ayu Dark colors from ~/prompt.zsh (truecolor)
GRAY='\033[38;2;98;106;115m'
BLUE='\033[38;2;57;186;230m'
GREEN='\033[38;2;145;179;98m'
YELLOW='\033[38;2;230;180;80m'
CYAN='\033[38;2;149;230;203m'
RST='\033[0m'

printf "${GRAY}[%s]${RST} ${BLUE}%s${RST}${GREEN}%s${RST}${YELLOW}%s${RST}${CYAN}%s${RST} ${GRAY}|${RST} ${GRAY}[%s]${RST} %s %s%%\n" \
  "$TIME" "$CWD_DISPLAY" "$GIT_INFO" "$AWS_INFO" "$K8S_INFO" \
  "$MODEL" "$BAR" "$PCT"
