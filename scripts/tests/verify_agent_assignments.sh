#!/usr/bin/env bash
# @sinnix-package: skip
#
# Live check of agentctl's assignment reconciliation with a real Claude Code
# supervisor and a native Workflow, on the cheapest model. Run it through the
# queue with a declared assignment set:
#
#   printf '["fast-1","fast-2","slow-1","slow-2"]' > ids.json
#   agentctl job start --assignments ids.json sinnix verify_agent_assignments -- DIR
#
# Each pending assignment becomes one workflow agent that records its own
# result with `agentctl assignment done`; the slow ones wait first (in
# Python: the harness refuses a leading foreground `sleep`). An agent
# that puts its command in the background and replies early leaves its
# assignment unrecorded when the supervisor ends, and agentctl reports that
# too; the prompt asks for the foreground so the normal run can finish. When
# DIR/inject-early-exit exists, this attempt consumes it and gives print mode a
# 20-second background ceiling: the supervisor's process then stops its
# still-running agents and exits 0, as a ten-minute ceiling did to a real
# supervisor. agentctl must record that attempt `incomplete`, and `job retry`
# must run only the missing assignments.
set -euo pipefail

dir=${1:?usage: verify_agent_assignments.sh DIR}
: "${AGENTCTL_ASSIGNMENTS:?run inside an agentctl job started with --assignments}"

if [ -e "$dir/inject-early-exit" ]; then
  rm -- "$dir/inject-early-exit"
  export CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=20000
  echo "injected: print-mode background ceiling 20 s for this attempt"
fi
echo "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=${CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS:-unset}"

mapfile -t pending < <(agentctl assignment pending)
echo "pending: ${pending[*]:-none}"
[ "${#pending[@]}" -gt 0 ] || exit 0

calls=""
for id in "${pending[@]}"; do
  case $id in slow-*) pause=30 ;; *) pause=0 ;; esac
  calls+="  agent('Run exactly this one shell command in the foreground (never with run_in_background), wait for it to finish, then reply with the word ok: python3 -c \"import time; time.sleep($pause)\" && echo result-of-$id | agentctl assignment done $id --result -', { label: '$id', model: 'haiku', effort: 'low' }),"$'\n'
done
script="export const meta = { name: 'assignment-check', description: 'Each agent records one assignment' }
await Promise.all([
$calls])
return 'launched'"

prompt="Call the Workflow tool exactly once, with this script as its script argument, unchanged:

$script

Do not run any other tool. After the Workflow call returns, end your turn with the single word: started. When a workflow notification arrives later, reply with the single word: finished."

exec claude -p "$prompt" \
  --model haiku --effort low \
  --permission-mode acceptEdits \
  --allowedTools 'Workflow,Bash(python3 -c:*),Bash(echo:*),Bash(agentctl assignment:*)' \
  --output-format stream-json --verbose
