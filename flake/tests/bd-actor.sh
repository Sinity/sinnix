#!/usr/bin/env bash
# Provably fails when: an agent's bd write is attributed to the store
# checkout's Git user, or an explicit actor is overridden.

set -euo pipefail

wrapper="$1"
upstream="$(mktemp)"
trap 'rm -f "$upstream"' EXIT
printf '#!%s\nprintf "%%s|%%s\\n" "${BEADS_ACTOR:-}" "$*"\n' "$(command -v bash)" > "$upstream"
chmod +x "$upstream"
export BD_UPSTREAM="$upstream"

actor() {
  env -u AGENTCTL_JOB_ID -u CLAUDE_CODE_SESSION_ID -u CODEX_THREAD_ID -u BEADS_ACTOR "$@" \
    | cut -d'|' -f1
}

test "$(actor CLAUDE_CODE_SESSION_ID=s1 "$wrapper" close x)" = claude:s1
test "$(actor CODEX_THREAD_ID=t1 "$wrapper" close x)" = codex:t1
# A queued job is the narrower identity than the session that started it.
test "$(actor CLAUDE_CODE_SESSION_ID=s1 AGENTCTL_JOB_ID=j1 "$wrapper" close x)" = agentctl:j1
# An explicit actor wins either way.
test "$(actor CLAUDE_CODE_SESSION_ID=s1 BEADS_ACTOR=named "$wrapper" close x)" = named
test "$(actor CLAUDE_CODE_SESSION_ID=s1 "$wrapper" --actor named close x)" = ""
test "$(actor CLAUDE_CODE_SESSION_ID=s1 "$wrapper" --actor=named close x)" = ""
# The operator's shell keeps bd's own default.
test "$(actor "$wrapper" close x)" = ""
# Arguments reach bd unchanged.
test "$(env CLAUDE_CODE_SESSION_ID=s1 "$wrapper" -C / update x --append-notes n | cut -d'|' -f2)" = "update x --append-notes n"
