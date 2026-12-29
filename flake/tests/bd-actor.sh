#!/usr/bin/env bash
# Observe the identity reaching bd independently of the checkout's Git user.
set -euo pipefail

wrapper="$1"
upstream="$(mktemp)"
trap 'rm -f "$upstream"' EXIT
printf '#!%s\nprintf "%%s|%%s\\n" "${BEADS_ACTOR:-}" "$*"\n' "$(command -v bash)" >"$upstream"
chmod +x "$upstream"
export BD_UPSTREAM="$upstream"
unset AGENTCTL_JOB_ID SINNIX_OWNER CLAUDE_CODE_SESSION_ID CODEX_THREAD_ID SINNIX_AGENT_SCOPE BEADS_ACTOR
# Use a real terminal on stderr alone, even in a headless build.
python3 - "$wrapper" <<'PYTHON'
import os
import subprocess
import sys

master, terminal = os.openpty()
for env_actor, args, expected in (
    ("", [], f"operator:{os.getuid()}"),
    ("named", [], "named"),
    ("", ["--actor", "named"], "named"),
    ("", ["--readonly=false"], f"operator:{os.getuid()}"),
):
    cmd = [sys.argv[1], *args, "create", "X", "--stdin"]
    output = subprocess.check_output(cmd, input=b"notes", stderr=terminal,
                                     env={**os.environ, "BEADS_ACTOR": env_actor})
    assert output.decode().startswith(expected + "|"), output
PYTHON
exec </dev/null 2>/dev/null

test "$(CLAUDE_CODE_SESSION_ID=s1 "$wrapper" close x)" = 'claude:s1|close x'
test "$(CODEX_THREAD_ID=t1 "$wrapper" create x)" = 'codex:t1|create x'
test "$(SINNIX_AGENT_SCOPE=pi:run-1.scope "$wrapper" update x)" = 'scope:pi:run-1.scope|update x'
test "$(SINNIX_AGENT_SCOPE=hermes:run-2.scope "$wrapper" comment x n)" = 'scope:hermes:run-2.scope|comment x n'
test "$(BEADS_ACTOR=fixture "$wrapper" list)" = '|--readonly list'
test "$("$wrapper" ready --claim)" = '|--readonly ready --claim'
test "$("$wrapper" show x -- --actor named)" = '|--readonly show x -- --actor named'
if "$wrapper" --readonly=false close x; then exit 1; fi
if "$wrapper" --actor fixture close x; then exit 1; fi

export SINNIX_OWNER=worker CODEX_THREAD_ID=t1 BEADS_ACTOR=fixture
test "$("$wrapper" --actor owner-worker -C / update x --append-notes n)" = 'owner-worker|update x --append-notes n'
test "$("$wrapper" --directory=/ update x --actor=owner-worker --claim)" = 'owner-worker|update x --claim'
if "$wrapper" close x --actor fixture; then exit 1; fi
if "$wrapper" --actor=fixture close x; then exit 1; fi
# A queued job has a narrower identity than the owner that submitted it.
export AGENTCTL_JOB_ID=j1
for action in create update comment dep close reopen; do
  test "$("$wrapper" -C/ "$action" x)" = "agentctl:j1|$action x"
done

# The owner's email is a different lookup from the audit actor. Inherited
# command settings outrank the checkout and numbered environment entries.
printf '#!%s\ngit config --get user.email\ngit config --get example.keep\n' "$(command -v bash)" >"$upstream"
export GIT_CONFIG_GLOBAL="$upstream.config"
trap 'rm -f "$upstream" "$GIT_CONFIG_GLOBAL"' EXIT
unset GIT_CONFIG_PARAMETERS
git config --global user.email operator@example.invalid
git config --global example.keep global
test "$("$wrapper" init)" = "operator@example.invalid
global"
export GIT_CONFIG_PARAMETERS="'user.email'='fixture@example.invalid' 'example.keep'='yes'"
test "$("$wrapper" create x)" = "operator@example.invalid
yes"
git config --global user.email "o'neal@example.invalid"
test "$("$wrapper" show x)" = "o'neal@example.invalid
yes"
