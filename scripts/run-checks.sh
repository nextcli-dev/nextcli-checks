#!/usr/bin/env bash
# Run every check, or the single check named by CHECKS_ONLY.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=retry-gh.sh
source "$script_dir/retry-gh.sh"
checks_dir="${CHECKS_DIR:-.checks}"
agent="${CHECKS_AGENT:-nextcli}"

case "$agent" in
  nextcli|opencode|claude-code) ;;
  *)
    echo "Unknown agent '${agent}'. Use nextcli, opencode, or claude-code." >&2
    exit 1
    ;;
esac
export CHECKS_AGENT="$agent"

if [ -n "${PROVIDER_API_KEY:-}" ]; then
  echo "::add-mask::${PROVIDER_API_KEY}"
fi

if [ ! -d "$checks_dir" ]; then
  echo "No ${checks_dir}/ directory; nothing to run."
  exit 0
fi

if [ -n "${CHECKS_ONLY:-}" ]; then
  names=("$CHECKS_ONLY")
else
  names=()
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    names+=("$line")
  done < <(python3 "$script_dir/checks.py" list --dir "$checks_dir" --lines)
fi

if [ "${#names[@]}" -eq 0 ]; then
  echo "No check files in ${checks_dir}/."
  exit 0
fi

# A skipped run still publishes a completed check run per check, so nothing
# waits on a check that will never report.
if [ -n "${CHECKS_SKIP_REASON:-}" ]; then
  for name in "${names[@]}"; do
    echo "check/${name}: skipped (${CHECKS_SKIP_REASON})"
    if [ -n "${GITHUB_REPOSITORY:-}" ] && [ -n "${HEAD_SHA:-}" ]; then
      retry_gh gh api "repos/${GITHUB_REPOSITORY}/check-runs" \
        -f "name=check/${name}" \
        -f "head_sha=${HEAD_SHA}" \
        -f status=completed \
        -f conclusion=skipped \
        -f "output[title]=Skipped" \
        -f "output[summary]=${CHECKS_SKIP_REASON}" >/dev/null
    fi
  done
  exit 0
fi

# The checkout is the pull request's head: agent configuration in it was
# written by whoever opened the pull request. Its instructions, rules and
# skills are read from the base commit's checkout instead.
bash "$script_dir/neutralize-pr-config.sh" . "" "${CHECKS_BASE_CHECKOUT:-}"

for name in "${names[@]}"; do
  bash "$script_dir/run-check.sh" "${checks_dir}/${name}.md"
done
