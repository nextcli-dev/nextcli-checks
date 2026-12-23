#!/usr/bin/env bash
# Run one check file. Path filters skip the agent and still publish a
# successful check run, so a required status check does not stay pending.
# A nextcli run whose provider answered without passing the prompt to the
# model (0 prompt tokens) runs again after a wait. A nextcli run that answered
# without a verdict is first asked for it in its own session (a repair). A
# verdict that still fails to parse is retried once. Configuration errors
# (exit 2) and timeouts are not retried, and neither is a run that stopped at
# a limit (exit 3) but still gave a verdict: that verdict is kept as a partial
# review. CHECKS_TIMEOUT covers the first run, its reruns, a repair and a
# retry together, so a check fits in the job's time limit.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=retry-gh.sh
source "$script_dir/retry-gh.sh"
check_file="${1:?check file is required}"

if [ ! -f "$check_file" ]; then
  echo "Check file not found: $check_file" >&2
  exit 1
fi

name="$(basename "$check_file" .md)"
agent="${CHECKS_AGENT:-nextcli}"
provider="${CHECKS_PROVIDER:-}"
model="${CHECKS_MODEL:-}"
timeout_minutes="${CHECKS_TIMEOUT:-10}"

front_args=(python3 "$script_dir/checks.py" frontmatter --check "$check_file" --provider "$provider")
if [ -f /tmp/changed-files.txt ]; then
  front_args+=(--changed /tmp/changed-files.txt)
fi

eval "$("${front_args[@]}")"
provider="${fm_provider:-$provider}"
model="${fm_model:-$model}"

raw="/tmp/check-${name}.json"
err="/tmp/check-${name}.err"
prompt="/tmp/check-${name}.prompt"
verdict_file="/tmp/check-${name}.verdict.json"
# NextCLI writes one trace line per model call here (NEXTCLI_TRACE=basic).
trace_dir="/tmp/check-${name}.traces"
: > "$err"
rm -rf "$trace_dir"
mkdir -p "$trace_dir"
# NextCLI saves each run as a new <session id>.json here. The names there
# before a run starts tell its own session apart from an earlier check's.
sessions_dir="${CONTINUE_GLOBAL_DIR:-$HOME/.continue}/sessions"
sessions_before="/tmp/check-${name}.sessions-before"

# A check that ends before its agent runs (below) has no check run yet;
# report.sh creates it already completed.
check_run_id=""

# Writes a verdict that isn't the agent's own: ERROR, SKIP or INCOMPLETE.
write_verdict() {
  VERDICT="$1" SUMMARY="$2" python3 -c 'import json,os,sys; v=os.environ["VERDICT"]; json.dump({"verdict":v,"summary":os.environ["SUMMARY"],"complete":v!="INCOMPLETE","findings":[]}, sys.stdout)' > "$verdict_file"
}

write_error_verdict() {
  write_verdict ERROR "$1"
}

if [ "${fm_skip:-0}" = "1" ]; then
  write_verdict SKIP "No changed files match this check's paths."
  echo '{"skipped":true}' > "$raw"
  bash "$script_dir/report.sh" "$name" "$verdict_file" "$check_run_id"
  exit 0
fi

if [ -z "$provider" ] || [ -z "$model" ]; then
  write_error_verdict "provider and model are required."
  echo "missing provider or model" > "$raw"
  bash "$script_dir/report.sh" "$name" "$verdict_file" "$check_run_id"
  exit 0
fi

# The diff this check sees: whole files within CHECKS_MAX_DIFF_BYTES, those
# matching its paths first. The note names the files left out, whose diffs
# go to .checks-diff in the checkout, where the agent can read them.
check_diff="/tmp/check-${name}.diff"
diff_note="/tmp/check-${name}.diff-note"
python3 "$script_dir/checks.py" check-diff --check "$check_file" --diff /tmp/pr.diff \
  --max-bytes "${CHECKS_MAX_DIFF_BYTES:-}" --out "$check_diff" --note "$diff_note" --workspace "$PWD"

# The agent will run: show the check as in progress. close-check-runs.sh
# completes this run if the job is cancelled or times out.
if [ -n "${GITHUB_REPOSITORY:-}" ] && [ -n "${HEAD_SHA:-}" ]; then
  check_run_id="$(retry_gh gh api "repos/${GITHUB_REPOSITORY}/check-runs" \
    -f "name=check/${name}" \
    -f "head_sha=${HEAD_SHA}" \
    -f status=in_progress \
    --jq '.id')"
  echo "$check_run_id" >> /tmp/check-runs-started.txt
fi

# The first run and its retry share one time limit.
deadline=$((SECONDS + timeout_minutes * 60))

# A retry needs at least this much time left to be worth starting: a third of
# the limit, and never less than two minutes. A retry that starts with too
# little time is cut off by the timeout and ends with no result at all.
MIN_RETRY_SECONDS=$((timeout_minutes * 60 / 3))
if [ "$MIN_RETRY_SECONDS" -lt 120 ]; then
  MIN_RETRY_SECONDS=120
fi

time_for_retry() {
  if [ $((deadline - SECONDS)) -ge "$MIN_RETRY_SECONDS" ]; then
    return 0
  fi
  echo "::notice::check/${name} has too little of its ${timeout_minutes} minutes left for a retry."
  return 1
}

# A model call takes about 15 seconds (82 calls in 21 minutes in nextcli run
# 42693558895). 20 leaves room for tool calls and the final answer.
SECONDS_PER_TURN=20
MAX_DERIVED_TURNS=60

# NextCLI's --max-time is the time left minus this margin. cn still makes its
# final call after the deadline, so the margin leaves room for that call and
# the verdict before `timeout` stops the agent. A compaction just before the
# final call can still run past it on a short check. The retry, which starts
# with at least MIN_RETRY_SECONDS left, gets its own shorter --max-time.
MAX_TIME_MARGIN=60

run_agent() {
  local seconds_left=$((deadline - SECONDS))
  if [ "$seconds_left" -lt 1 ]; then
    seconds_left=1
  fi
  local render_args=(python3 "$script_dir/checks.py" render-prompt --check "$check_file" --diff "$check_diff" --diff-note "$diff_note")
  if [ "${1:-}" = "retry" ]; then
    render_args+=(--retry)
  elif [ "${1:-}" = "retry-empty" ]; then
    render_args+=(--retry-empty)
  elif [ "${1:-}" = "repair" ]; then
    render_args+=(--repair)
  fi
  ls -1 "$sessions_dir" > "$sessions_before" 2>/dev/null || : > "$sessions_before"
  # install-deps.sh's results: which dependencies the agent can read.
  if [ -f /tmp/checks-deps.txt ]; then
    render_args+=(--deps /tmp/checks-deps.txt)
  fi
  "${render_args[@]}" > "$prompt"
  # Without an explicit max-turns, allow one model call per SECONDS_PER_TURN of
  # the time left, at most MAX_DERIVED_TURNS, so the agent reaches its turn
  # limit, and still answers, before the timeout kills it with no answer.
  local max_turns="${CHECKS_MAX_TURNS:-}"
  if [ -z "$max_turns" ]; then
    max_turns=$((seconds_left / SECONDS_PER_TURN))
    if [ "$max_turns" -gt "$MAX_DERIVED_TURNS" ]; then
      max_turns=$MAX_DERIVED_TURNS
    elif [ "$max_turns" -lt 1 ]; then
      max_turns=1
    fi
  fi
  # At least 1: with a 1-minute timeout, cn's first call is its final answer,
  # without tools, and the review is marked partial instead of timing out.
  local max_time=$((seconds_left - MAX_TIME_MARGIN))
  if [ "$max_time" -lt 1 ]; then
    max_time=1
  fi
  # The caller turns errexit off around this call. Don't touch it here: turning
  # it back on before the return below would exit the whole script on any
  # non-zero agent status (124 timeout, 3 limit, 2 bad configuration), before
  # a verdict is written.
  # The agent gets the provider key and nothing else secret: no GitHub token
  # and no Actions runtime tokens.
  CHECKS_PROVIDER="$provider" CHECKS_MODEL="$model" CHECKS_TRACE_DIR="$trace_dir" CHECKS_MAX_TURNS="$max_turns" CHECKS_MAX_TIME="$max_time" \
    timeout "${seconds_left}s" \
    env -u GH_TOKEN -u GITHUB_TOKEN \
      -u ACTIONS_RUNTIME_TOKEN -u ACTIONS_RUNTIME_URL -u ACTIONS_RESULTS_URL -u ACTIONS_CACHE_URL \
      -u ACTIONS_ID_TOKEN_REQUEST_TOKEN -u ACTIONS_ID_TOKEN_REQUEST_URL \
      bash "$script_dir/agents/${agent}.sh" "$prompt" > "$raw" 2> "$err"
  return $?
}

# Exit code of an agent that stopped at a limit (NextCLI --max-cost and
# friends). Its answer, if any, is still on stdout.
LIMIT_EXIT=3

# A second run starts a new cost budget. With a cost limit, only nextcli is
# retried, and only with what the first run left of the limit (see
# checks.py retry-budget), so both runs together stay within it.
retry_allowed=true
if [ -n "${CHECKS_MAX_COST:-}" ]; then
  retry_allowed=false
  if [ "$agent" != "nextcli" ]; then
    echo "::notice::max-cost only applies to the nextcli agent. check/${name} runs without a cost limit."
  fi
fi

# What the earlier runs of this check cost, added to the reported usage.
spent_before=0

# The session the last agent run saved: the newest file that was not there
# when it started. Empty for an agent that saves none.
last_session() {
  local file new=()
  for file in "$sessions_dir"/*.json; do
    [ -f "$file" ] || continue
    case "$(basename "$file")" in sessions.json) continue ;; esac
    grep -qxF "$(basename "$file")" "$sessions_before" 2>/dev/null && continue
    new+=("$file")
  done
  if [ "${#new[@]}" -gt 0 ]; then
    ls -t "${new[@]}" | head -n 1
  fi
}

# The kind of each run of this check, oldest first, for the call table.
run_kinds=(first)
# What earlier runs answered and saved, kept as check-<name>.run<N>.json,
# .err and .session.json before the next run overwrites the files.
kept_files=()

keep_run() {
  local base="/tmp/check-${name}.run${#run_kinds[@]}"
  local session
  cp "$raw" "${base}.json" 2>/dev/null || true
  cp "$err" "${base}.err" 2>/dev/null || true
  session="$(last_session)"
  if [ -n "$session" ]; then
    cp "$session" "${base}.session.json"
  fi
  kept_files+=("${base}.json" "${base}.err" "${base}.session.json")
}

# Set when the agent finished normally (not at a limit), but its verdict has
# no findings and did not finish, while the diff is non-empty. That is not a
# review of the change. At a limit, the same verdict is an honest partial
# review: the agent worked until the limit and found nothing.
review_was_empty=false

# Turns one agent run into a verdict file. Returns 1 when the output has no
# verdict and the run may be retried.
judge_run() {
  local code="$1"
  review_was_empty=false
  if [ "$code" -eq 124 ]; then
    write_error_verdict "The check timed out after ${timeout_minutes} minutes."
  elif [ "$code" -eq 2 ]; then
    local message
    message="$(tail -n 1 "$err" 2>/dev/null || true)"
    write_error_verdict "${message:-The agent rejected this provider configuration.}"
  elif bash "$script_dir/parse-verdict.sh" < "$raw" > "$verdict_file"; then
    if [ "$code" -ne "$LIMIT_EXIT" ] &&
      python3 "$script_dir/checks.py" empty-review --verdict "$verdict_file" --diff "$check_diff"; then
      review_was_empty=true
      return 1
    fi
    return 0
  elif [ "$code" -eq "$LIMIT_EXIT" ]; then
    write_verdict INCOMPLETE "$(python3 "$script_dir/checks.py" limit-message --stderr "$err" --max-cost "${CHECKS_MAX_COST:-}")"
  else
    return 1
  fi
  return 0
}

# A repair is one model call over the whole review; the final calls of long
# nextcli reviews took up to 100 seconds.
MIN_REPAIR_SECONDS=120

# A nextcli run that finished and wrote an answer with no verdict in it (JSON
# with keys of its own, or text a provider cut off) has done its review. Ask
# its own session once, with --fork, to write that review as the verdict: one
# model call where a retry reviews the change again. Returns 1 when no repair
# ran or it gave no verdict (or one that reviewed nothing), for the retries
# below.
repair_answer() {
  local first_code="$1" session budget repair_max_cost=""
  if [ "$agent" != "nextcli" ] || [ "$first_code" -ne 0 ] || [ ! -s "$raw" ]; then
    return 1
  fi
  session="$(last_session)"
  if [ -z "$session" ]; then
    return 1
  fi
  if [ $((deadline - SECONDS)) -lt "$MIN_REPAIR_SECONDS" ]; then
    echo "::notice::check/${name} answered without a verdict and has too little of its ${timeout_minutes} minutes left to ask for one."
    return 1
  fi
  if [ -n "${CHECKS_MAX_COST:-}" ]; then
    if ! budget="$(python3 "$script_dir/checks.py" retry-budget --stderr "$err" --max-cost "$CHECKS_MAX_COST")"; then
      echo "::notice::check/${name} answered without a verdict and has too little of its \$${CHECKS_MAX_COST} cost limit left to ask for one."
      return 1
    fi
    read -r repair_max_cost spent_before <<< "$budget"
  fi
  echo "::notice::check/${name} answered without a verdict; asking the same session to write its review as one."
  keep_run
  run_kinds+=(repair)
  set +e
  CHECKS_MAX_COST="$repair_max_cost" CHECKS_FORK_SESSION="$(basename "$session" .json)" run_agent repair
  code=$?
  set -e
  judge_run "$code"
}

set +e
run_agent
code=$?
set -e

# A nextcli run that finished with 0 prompt tokens never reached the model:
# its provider answered in the model's place (checks.py provider-refused). In
# run 45731595637 a provider blocked the runner's network for about half a
# minute and answered three checks, and their retries 5-10 s later, with
# "access is temporarily restricted, try again later". Wait and run the check
# again, up to once per delay, instead of repairing or retrying an answer the
# model never wrote. The waits come out of the check's time limit; the tests
# set CHECKS_REFUSAL_DELAYS to skip them.
read -r -a refusal_delays <<< "${CHECKS_REFUSAL_DELAYS:-30 60 120}"
refused=false
refusals=0
while [ "$agent" = "nextcli" ] && [ "$code" -eq 0 ] &&
  python3 "$script_dir/checks.py" provider-refused --stderr "$err"; do
  refused=true
  if [ "$refusals" -ge "${#refusal_delays[@]}" ]; then
    break
  fi
  delay="${refusal_delays[$refusals]}"
  if [ $((deadline - SECONDS - delay)) -lt "$MIN_RETRY_SECONDS" ]; then
    echo "::notice::check/${name} has too little of its ${timeout_minutes} minutes left to wait for its provider."
    break
  fi
  rerun_max_cost=""
  if [ -n "${CHECKS_MAX_COST:-}" ]; then
    if ! budget="$(python3 "$script_dir/checks.py" retry-budget --stderr "$err" --max-cost "$CHECKS_MAX_COST" --spent-before "$spent_before")"; then
      echo "::notice::check/${name} has too little of its \$${CHECKS_MAX_COST} cost limit left to run again."
      break
    fi
    read -r rerun_max_cost spent_before <<< "$budget"
  fi
  refusals=$((refusals + 1))
  echo "::notice::check/${name}: the provider answered without passing the prompt to the model; running the check again in ${delay} s."
  keep_run
  run_kinds+=(rerun)
  sleep "$delay"
  refused=false
  set +e
  CHECKS_MAX_COST="$rerun_max_cost" run_agent
  code=$?
  set -e
done

if [ "$refused" = true ]; then
  # annotate adds the provider's answer.
  if [ "${#run_kinds[@]}" -eq 1 ]; then
    write_error_verdict "The provider did not pass the check to the model."
  else
    write_error_verdict "The provider did not pass the check to the model in any of ${#run_kinds[@]} runs."
  fi
elif ! judge_run "$code"; then
  if [ "$review_was_empty" != true ] && repair_answer "$code"; then
    : # The session wrote its review as a verdict.
  elif [ "$review_was_empty" = true ]; then
    # With a cost limit, the retry gets only what the earlier runs left of it,
    # so all runs together stay within the limit.
    retry_max_cost=""
    retry_ok=true
    if [ -n "${CHECKS_MAX_COST:-}" ] && [ "$agent" = "nextcli" ]; then
      if budget="$(python3 "$script_dir/checks.py" retry-budget --stderr "$err" --max-cost "$CHECKS_MAX_COST" --spent-before "$spent_before")"; then
        read -r retry_max_cost spent_before <<< "$budget"
      else
        retry_ok=false
        echo "::notice::check/${name} did not review the diff and has too little of its \$${CHECKS_MAX_COST} cost limit left for a retry."
      fi
    fi
    if [ "$retry_ok" != true ] || ! time_for_retry; then
      write_verdict INCOMPLETE "The agent did not review the diff."
    else
      keep_run
      run_kinds+=(retry)
      set +e
      if [ -n "$retry_max_cost" ]; then
        CHECKS_MAX_COST="$retry_max_cost" run_agent retry-empty
      else
        run_agent retry-empty
      fi
      code=$?
      set -e
      if [ "$code" -eq 124 ]; then
        # Never trade the first result for a timeout.
        write_verdict INCOMPLETE "The agent did not review the diff, and its retry ran out of time."
      elif ! judge_run "$code"; then
        if [ "$review_was_empty" = true ]; then
          write_verdict INCOMPLETE "The agent did not review the diff."
        else
          write_error_verdict "The agent did not return a valid verdict."
        fi
      fi
    fi
  elif ! time_for_retry; then
    write_error_verdict "The agent did not return a valid verdict."
  elif [ "$retry_allowed" = true ]; then
    keep_run
    run_kinds+=(retry)
    set +e
    run_agent retry
    code=$?
    set -e
    judge_run "$code" || write_error_verdict "The agent did not return a valid verdict."
  elif [ "$agent" = "nextcli" ] && [ "$code" -ne "$LIMIT_EXIT" ] &&
    budget="$(python3 "$script_dir/checks.py" retry-budget --stderr "$err" --max-cost "$CHECKS_MAX_COST" --spent-before "$spent_before")"; then
    read -r retry_max_cost spent_before <<< "$budget"
    echo "::notice::check/${name} gave no verdict; retrying with the \$${retry_max_cost} left of its \$${CHECKS_MAX_COST} cost limit."
    keep_run
    run_kinds+=(retry)
    set +e
    CHECKS_MAX_COST="$retry_max_cost" run_agent retry
    code=$?
    set -e
    judge_run "$code" || write_error_verdict "The agent did not return a valid verdict."
  else
    write_error_verdict "The agent did not return a valid verdict."
  fi
fi

limit_args=()
if [ "$code" -eq "$LIMIT_EXIT" ]; then
  limit_args+=(--limit-exit)
fi
python3 "$script_dir/checks.py" annotate --verdict "$verdict_file" --stderr "$err" --answer "$raw" --spent-before "$spent_before" ${limit_args[@]+"${limit_args[@]}"}

# NextCLI traces every model call (NEXTCLI_TRACE=basic). Keep that log and the
# last run's session (which tool calls returned what) with the results.
calls="/tmp/check-${name}.calls.jsonl"
session_copy="/tmp/check-${name}.session.json"
if [ "$agent" = "nextcli" ]; then
  cat "$trace_dir"/*.jsonl > "$calls" 2>/dev/null || rm -f "$calls"
  session="$(last_session)"
  if [ -n "$session" ]; then
    cp "$session" "$session_copy"
  fi
fi

# Nothing the agent wrote is posted or uploaded until secrets are removed.
python3 "$script_dir/checks.py" redact "$verdict_file" "$raw" "$err" "$prompt" "$calls" "$session_copy" ${kept_files[@]+"${kept_files[@]}"}
bash "$script_dir/report.sh" "$name" "$verdict_file" "$check_run_id"

if [ -s "$calls" ]; then
  echo "::group::check/${name}: model calls"
  python3 "$script_dir/checks.py" session-report --calls "$calls" --session "$session_copy" --kinds "$(IFS=,; echo "${run_kinds[*]}")" || true
  echo "::endgroup::"
fi
