#!/usr/bin/env bash
# SessionStart hook for Claude Code and Codex: one context block, most useful
# first.
#
#   1. Polylogue's session-start brief (`polylogue internal hook SessionStart`, which
#      also records the event in Polylogue's hook spool). After compaction it
#      is Polylogue's compaction recipe.
#   2. What on the machine needs attention (`sinnix status --attention`):
#      failed or stuck units, failing health lanes, undelivered desktop
#      notices, and the services that are down on purpose (so a fresh session
#      does not report an intentional outage as a finding). Silent when the
#      machine is healthy. It reads both systemd managers concurrently and
#      writes recorded health evidence before them, so a cut-off read still
#      shows that evidence and says live unit status is unknown.
#   3. Sinex: its own verdict and reasons when it is not healthy, the reason
#      its status could not be read, and sources that recorded something in
#      the last two hours. Names, states and times only, never captured
#      content.
#
# Parts 2 and 3 describe the machine, so they come only on a new session
# (`startup`, `clear`), not on `resume` or `compact`.
#
# One block, because a harness shows each hook's context separately and
# persists an oversized one to a file with only a short preview inline
# (Claude Code 2.1.316: over 10,000 characters, 2 KB preview). The parts run
# in parallel, so the block takes as long as the slowest part; Polylogue
# bounds its own wait for the daemon below the harness hook timeout.
#
# A missing tool drops its part. A status failure never stops session start.
#
# Usage: sessionstart-context.sh [claude-code|codex]   (the event on stdin)

set -uo pipefail

harness=${1:-claude-code}
# Explicit Shell turns supply their selected context through the runtime.
if [ "$harness" = claude-code ] && [ "${SINNIX_CLAUDE_PROFILE:-}" = shell-ai ]; then
  exit 0
fi
payload=$(cat)
source=$(printf '%s' "$payload" | jq -r '.source // "startup"' 2>/dev/null || true)

work=$(mktemp -d) || exit 0
trap 'rm -rf "$work"' EXIT

if command -v polylogue >/dev/null 2>&1; then
  printf '%s' "$payload" | polylogue internal hook SessionStart --harness "$harness" >"$work/brief" 2>/dev/null &
fi

if [ "$source" = startup ] || [ "$source" = clear ]; then
  if command -v sinnix >/dev/null 2>&1; then
    {
      timeout 4s sinnix status --attention >"$work/outages" 2>/dev/null
      echo $? >"$work/outages.status"
    } &
  fi
  if [ "${SINEX_SESSIONSTART_RECALL:-1}" != 0 ] && command -v sinexctl >/dev/null 2>&1; then
    # Give the client half a second to explain a missed deadline.
    seconds=${SINEX_SESSIONSTART_RECALL_TIMEOUT_SECS:-4}
    {
      timeout "${seconds}s" sinexctl --json status --brief --deadline "$((seconds * 1000 - 500))" >"$work/sinex" 2>/dev/null
      if [ "$?" = 124 ]; then
        printf '{"daemon":{"timed_out":"no reply within %ss"}}\n' "$seconds" >"$work/sinex"
      fi
    } &
  fi
fi

wait

brief=$(jq -r '.hookSpecificOutput.additionalContext // empty' "$work/brief" 2>/dev/null || true)
outages=$(cat "$work/outages" 2>/dev/null || true)
if [ "$(cat "$work/outages.status" 2>/dev/null)" = 124 ]; then
  [ -n "$outages" ] || outages="Machine needs attention (\`sinnix status\` for detail):"
  outages+=$'\n- systemd did not answer within 4s; failed units are unknown'
fi
sinex=$(jq -r --argjson hours "${SINEX_SESSIONSTART_RECALL_HOURS:-2}" --argjson limit "${SINEX_SESSIONSTART_RECALL_LIMIT:-8}" '
  def epoch: sub("\\.[0-9]+"; "") | sub("\\+00:00$"; "Z") | fromdateiso8601;
  (now - $hours * 3600) as $since
  | ([.sources[]? | select(.last_event != null and (.last_event | epoch) >= $since)]
     | sort_by(.last_event) | reverse) as $fresh
  | .verdict.reason as $why
  | ([.reasons[]? | strings] | if length > 0 then . else [$why | strings] end) as $reasons
  | [
      (if .daemon.unavailable then "Sinex status unavailable: \(.daemon.unavailable)"
       elif .daemon.timed_out then "Sinex status timed out: \(.daemon.timed_out)"
       else empty end),
      (if (.verdict.state // "healthy") != "healthy" then
         "Sinex is \(.verdict.state)"
         + (if ($reasons | length) > 0 then ": " + ($reasons[0:$limit] | join("; ")) else "" end)
       else empty end),
      (if ($fresh | length) > 0 then
         "Sinex sources with events in the last \($hours)h, newest first (UTC): "
         + ([$fresh[0:$limit][] | "\(.binding) \(.last_event[11:16])"] | join(", "))
         + ". A `sinex_read` recall step or `sinexctl \u0027last \($hours)h\u0027 recall` shows what they recorded."
       else empty end)
    ]
  | join("\n")
' "$work/sinex" 2>/dev/null) || sinex="Sinex status unavailable: invalid reply"
if [ ! -e "$work/sinex" ]; then
  sinex=""
elif [ ! -s "$work/sinex" ]; then
  sinex="Sinex status unavailable: no reply"
fi

# What the checkout's own descriptor offers. This is the lookup of `agentctl
# project get PATH` (config.py, resolve_project_root) without its start-up
# time, which exceeds this hook's budget on a loaded host.
context=$(python3 -I -S - "$(printf '%s' "$payload" | jq -r '.cwd // empty' 2>/dev/null)" 2>/dev/null <<'EOF'
import sys
import tomllib
from pathlib import Path

cwd = Path(sys.argv[1])
if not cwd.is_absolute():
    sys.exit()
for root in (cwd, *cwd.parents):
    descriptor = root / ".agentctl" / "project.toml"
    if descriptor.is_file():
        break
    if (root / ".git").exists():
        sys.exit()
else:
    sys.exit()
operations = tomllib.loads(descriptor.read_text()).get("operations", {})
if not {"focused", "compile"} <= operations.keys():
    sys.exit()
hints = [
    "Rust on this host: builds, checks and tests need an AgentCTL job for memory "
    'limits. Use agentctl project operations "$PWD" and agentctl job start '
    '--project "$PWD" focused -- -p PACKAGE -E "test(NAME)" from the checkout '
    "root. Use compile for type checks. Leave landing queues to their running "
    "controllers."
]
if "lint" in operations:
    hints.append("Use lint for the no-test gate and check for the full suite.")
flake = root / "flake.nix"
if flake.is_file() and "default format;" in flake.read_text():
    hints.append("Format inline with nix develop .#format -c cargo fmt --all.")
print(" ".join(hints))
EOF
) || context=""
for part in "$brief" "$outages" "$sinex"; do
  [ -n "$part" ] || continue
  if [ -n "$context" ]; then
    context+=$'\n\n'
  fi
  context+=$part
done

[ -n "$context" ] || exit 0

jq -n --arg context "$context" \
  '{hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: $context}}'
