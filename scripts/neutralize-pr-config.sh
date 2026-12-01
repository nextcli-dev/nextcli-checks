#!/usr/bin/env bash
# Move agent configuration a pull request could have added out of the checkout
# before any agent runs. The checkout is the pull request's head, so these
# files are written by whoever opened it, and each agent reads them from its
# working directory: a .env that sets environment variables (NODE_OPTIONS,
# GIT_CONFIG_*, a proxy), Claude Code hooks and MCP servers, OpenCode plugins
# and MCP commands. The diff the agents review still shows them.
#
# The project's instructions (AGENTS.md and the like) and its rules and
# skills become the agent's system prompt and tools, so they are moved out
# too, and the base commit's copies are put in their place from `base`, a
# checkout of the base commit.
#
# Usage: neutralize-pr-config.sh [checkout] [destination] [base]
set -euo pipefail

checkout="${1:-.}"
dest="${2:-${RUNNER_TEMP:-/tmp}/pr-agent-config}"
base="${3:-}"

# Read from the base commit instead of the pull request
instructions=(
  AGENTS.md
  AGENT.md
  CLAUDE.md
  CODEX.md
  .continue/rules
  .continue/skills
  .claude/rules
  .claude/skills
)

paths=(
  .env
  .claude
  .mcp.json
  opencode.json
  opencode.jsonc
  .opencode
  .continue/.env
  .continue/environment.json
  "${instructions[@]}"
)

moved=()
move() {
  local rel="$1"
  local src="$checkout/$rel"
  # -L too: a symlink is moved, never followed
  if [ -e "$src" ] || [ -L "$src" ]; then
    mkdir -p "$dest/$(dirname "$rel")"
    mv "$src" "$dest/$rel"
    moved+=("$rel")
  fi
}

for rel in "${paths[@]}"; do
  move "$rel"
done
# .env.local, .env.production and the like; .continue/settings*.json
shopt -s nullglob dotglob
for src in "$checkout"/.env.* "$checkout"/.continue/settings*.json; do
  move "${src#"$checkout"/}"
done

# Whether a symlink in the restored copies stays inside them: one that leads
# anywhere else, the pull request's own files included, is removed
inside_restored() {
  local target
  target="$(realpath "$1" 2>/dev/null)" || return 1
  local rel
  for rel in "${restored[@]}"; do
    case "$target" in
      "$root/$rel" | "$root/$rel"/*) return 0 ;;
    esac
  done
  return 1
}

restored=()
dropped=()
if [ -n "$base" ] && [ -d "$base" ]; then
  for rel in "${instructions[@]}"; do
    if [ -e "$base/$rel" ] || [ -L "$base/$rel" ]; then
      mkdir -p "$checkout/$(dirname "$rel")"
      # -P: links are copied as links, never followed
      cp -RP "$base/$rel" "$checkout/$rel"
      restored+=("$rel")
    fi
  done
  root="$(cd "$checkout" && pwd -P)"
  if [ "${#restored[@]}" -gt 0 ]; then
    for rel in "${restored[@]}"; do
      while IFS= read -r -d '' link; do
        if ! inside_restored "$link"; then
          rm -f "$link"
          dropped+=("${link#"$checkout"/}")
        fi
      done < <(find "$checkout/$rel" -type l -print0)
    done
  fi
fi

if [ "${#moved[@]}" -gt 0 ]; then
  echo "Moved agent configuration from the pull request out of the checkout: ${moved[*]}"
fi
if [ "${#restored[@]}" -gt 0 ]; then
  echo "Restored from the base commit: ${restored[*]}"
fi
if [ "${#dropped[@]}" -gt 0 ]; then
  echo "Removed symlinks in the base commit's copies that lead out of them: ${dropped[*]}" >&2
fi
if [ -n "${GITHUB_STEP_SUMMARY:-}" ] && [ "${#moved[@]}" -gt 0 ]; then
  {
    echo "Agent configuration from the pull request was not used (the diff still shows it):"
    for rel in "${moved[@]}"; do
      echo "- \`$rel\`"
    done
    if [ "${#restored[@]}" -gt 0 ]; then
      echo
      echo "Read from the base commit instead: ${restored[*]}"
    fi
  } >> "$GITHUB_STEP_SUMMARY"
fi
