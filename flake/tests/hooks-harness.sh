#!/usr/bin/env bash
# Provably fails when: a hook fails shellcheck, a guard stops denying what it
# should deny for either harness, a client's hook source stops running the
# command guard on shell commands, a hook blocks on malformed input, or the
# attention notification fires for a short turn or an unattended run, or stays
# silent when an attended session asks for the operator.
set -euo pipefail

hooks_dir=$1
settings=$2
codex_hooks=$3
test_root=$(mktemp -d)
trap 'rm -rf "$test_root"' EXIT
mkdir -p "$test_root/bin" "$test_root/home"
# A PATH holding only basic tools, taken from wherever this test runs (the
# build sandbox has no /run/current-system).
for tool in bash cat date dirname jq mkdir mktemp python3 rm sleep timeout; do
  ln -s "$(command -v "$tool")" "$test_root/bin/$tool"
done

jq -e . "$settings" >/dev/null
shellcheck "$hooks_dir"/*.sh
for hook in "$hooks_dir"/*.sh; do
  bash -n "$hook"
done

# The hook is a command line, as in the harness settings: a path and arguments.
run_hook() {
  local payload=$2
  local -a hook
  read -r -a hook <<<"$1"
  export PATH
  printf '%s' "$payload" | HOME="$test_root/home" XDG_STATE_HOME="$test_root/state" "${hook[@]}"
}

bash_deny=$(run_hook "$hooks_dir/pretooluse-bash.py" '{"tool_input":{"command":"git push --force origin master"}}')
printf '%s' "$bash_deny" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
test -z "$(run_hook "$hooks_dir/pretooluse-bash.py" '{"tool_input":{"command":"printf \"safe\""}}')"
test -z "$(run_hook "$hooks_dir/pretooluse-bash.py" 'not-json' 2>/dev/null)"

agy_hook="$hooks_dir/pretooluse-bash.py antigravity"
run_hook "$agy_hook" '{"toolCall":{"name":"run_command","args":{"CommandLine":"git push --force origin master"}}}' |
  jq -e '.decision == "deny" and (.reason | length > 0)' >/dev/null
run_hook "$agy_hook" '{"toolCall":{"name":"run_command","args":{"CommandLine":"pwd"}}}' |
  jq -e '.decision == "allow"' >/dev/null

# Inspect every update in a compound command, including after a safe update.
for denied in 'bd update x --actor t --append-notes safe; bd update y --actor t --notes replace' 'bd update x --actor t --append-notes safe && bd update y --actor t --description replace'; do
  payload=$(jq -cn --arg command "$denied" '{tool_input: {command: $command}}')
  run_hook "$hooks_dir/pretooluse-bash.py" "$payload" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
done
payload=$(jq -cn --arg command 'bd update x --actor t --append-notes safe; bd update y --actor=t --append-notes safe' '{tool_input: {command: $command}}')
test -z "$(run_hook "$hooks_dir/pretooluse-bash.py" "$payload")"

# Leading shell whitespace must not bypass the lock guard. These commands
# are input to the hook only; the harness never invokes fastboot.
for denied in '  fastboot flashing lock' $'\tfastboot oem lock' '  sudo fastboot flashing lock_critical' 'true;  fastboot flashing lock'; do
  payload=$(jq -cn --arg command "$denied" '{tool_input: {command: $command}}')
  run_hook "$hooks_dir/pretooluse-bash.py" "$payload" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
done
# Shared job pools are not an agent's to pause, resume, resize or empty.
for denied in 'pueue pause --group bulk' 'pueue pause --wait --group compile' 'true; pueue start -g normal' 'pueue parallel 4 -g bulk' 'pueue clean' 'pueue kill --group bulk'; do
  payload=$(jq -cn --arg command "$denied" '{tool_input: {command: $command}}')
  run_hook "$hooks_dir/pretooluse-bash.py" "$payload" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
done
for allowed in 'pueue status --json' 'pueue group' 'pueue kill 12' 'pueue log 12' 'echo pueue pause' 'SINNIX_POOL_CONTROL=1 pueue pause --group bulk' 'agentctl pools apply'; do
  payload=$(jq -cn --arg command "$allowed" '{tool_input: {command: $command}}')
  test -z "$(run_hook "$hooks_dir/pretooluse-bash.py" "$payload")"
done
for allowed in '  fastboot flashing unlock' 'echo fastboot flashing lock'; do
  payload=$(jq -cn --arg command "$allowed" '{tool_input: {command: $command}}')
  test -z "$(run_hook "$hooks_dir/pretooluse-bash.py" "$payload")"
done

# Hook bypass and checkout-wide stashes are denied; named-path stashes, stash
# inspection, and a heredoc message naming the flag stay allowed.
for denied in 'git commit --no-verify -m x' 'git commit -n -m x' 'git commit -anm x' 'git -c core.hooksPath=/dev/null commit -m x' 'git -C /tmp/r push --no-verify origin b' 'git push -f origin b' 'rm -f /tmp/x; git push origin b --force' 'cd /tmp && git stash' 'git stash -u' 'git stash push -m wip' 'git stash save wip'; do
  payload=$(jq -cn --arg command "$denied" '{tool_input: {command: $command}}')
  run_hook "$hooks_dir/pretooluse-bash.py" "$payload" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
done
for allowed in 'git commit -mn' 'git commit -m -n' 'git merge -n topic' 'git stash push -m wip -- a.txt' 'git stash list' 'git stash pop' 'git push origin b' 'git push origin b && rm -f /tmp/x' 'git push --force-with-lease origin b; rm -f /tmp/x' $'git commit -F - <<\'EOF\'\nnever pass --no-verify\nEOF'; do
  payload=$(jq -cn --arg command "$allowed" '{tool_input: {command: $command}}')
  test -z "$(run_hook "$hooks_dir/pretooluse-bash.py" "$payload")"
done

for command in \
  'until agentctl job result 559 | grep -q done; do sleep 30; done' \
  "timeout 590 bash -c 'until [ \"\$(gh pr view 2900 --json state -q .state)\" != OPEN ]; do sleep 30; done'" \
  'for i in $(seq 1 60); do gh pr checks 1 && break; sleep 10; done'; do
  payload=$(jq -n --arg command "$command" '{tool_input: {command: $command}}')
  run_hook "$hooks_dir/pretooluse-bash.py" "$payload" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
done
for payload in \
  "$(jq -n '{tool_input: {command: "until test -s out; do sleep 5; done", run_in_background: true}}')" \
  "$(jq -n '{tool_input: {command: "# poll-ok: socket appears within seconds\nuntil test -S sock; do sleep 1; done"}}')" \
  "$(jq -n '{tool_input: {command: "while read -r line; do echo \"$line\"; done < list"}}')" \
  "$(jq -n '{tool_input: {command: "for j in 1 2; do agentctl job cancel $j; done; sleep 5; free -g"}}')" \
  "$(jq -n '{tool_input: {command: "git commit -F - <<EOF\nuntil x; do sleep 30; done\nEOF"}}')"; do
  test -z "$(run_hook "$hooks_dir/pretooluse-bash.py" "$payload")"
done

# Guards read commands at command position, through wrappers, nested `sh -c`
# scripts and after a heredoc; printed, quoted, commented and heredoc text is data.
for denied in 'sudo -u x env A=1 timeout 5 git push -f' "bash -c 'git push --force origin b'" $'echo hi # note\npip install x' $'cat <<EOF\nbody\nEOF\ncargo install x' '( cd /tmp && git stash )' 'npm i -g x'; do
  payload=$(jq -cn --arg command "$denied" '{tool_input: {command: $command}}')
  run_hook "$hooks_dir/pretooluse-bash.py" "$payload" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
done
for allowed in "printf '%s %s\\n' git push --force" $'cat > doc.md <<\'EOF\'\npip install x\nnix profile install y\nEOF' "echo 'while x; do sleep 1; done'" 'echo hi # git push -f' 'x=$(printf "pip install y"); echo "$x"' 'git log --format=%s 2>&1 | tail -3'; do
  payload=$(jq -cn --arg command "$allowed" '{tool_input: {command: $command}}')
  test -z "$(run_hook "$hooks_dir/pretooluse-bash.py" "$payload")"
done

# Codex sends the same payload shape for a shell command (`tool_name` Bash,
# the script in `tool_input.command`, the session directory in `cwd`) and reads
# the same deny answer. Its hook passes the harness name, which changes only
# the advice in a denial.
codex_payload() {
  jq -cn --arg command "$1" '{
    session_id: "s", turn_id: "t", tool_use_id: "u", hook_event_name: "PreToolUse",
    cwd: "/tmp/r", model: "m", permission_mode: "bypassPermissions",
    tool_name: "Bash", tool_input: {command: $command}
  }'
}
for denied in 'git stash' 'git push --force origin master' 'git commit --no-verify -m x' 'bd update x --notes replace' 'until test -s out; do sleep 30; done'; do
  run_hook "$hooks_dir/pretooluse-bash.py codex" "$(codex_payload "$denied")" |
    jq -e '.hookSpecificOutput.hookEventName == "PreToolUse" and .hookSpecificOutput.permissionDecision == "deny" and (.hookSpecificOutput.permissionDecisionReason | length > 0)' >/dev/null
done
for allowed in 'git status --short' "rg -F 'example /nix/store/*/bin' docs" 'git stash push -m wip -- a.txt' 'git push origin b' $'# poll-ok: socket appears within seconds\nuntil test -S sock; do sleep 1; done'; do
  test -z "$(run_hook "$hooks_dir/pretooluse-bash.py codex" "$(codex_payload "$allowed")")"
done
# Each harness is pointed at tools it has: only Claude Code can background a call.
poll_payload=$(codex_payload 'until test -s out; do sleep 30; done')
run_hook "$hooks_dir/pretooluse-bash.py" "$poll_payload" |
  jq -e '.hookSpecificOutput.permissionDecisionReason | contains("run_in_background")' >/dev/null
run_hook "$hooks_dir/pretooluse-bash.py codex" "$poll_payload" |
  jq -e '.hookSpecificOutput.permissionDecisionReason | contains("run_in_background") | not' >/dev/null

# Both clients run the guard on their shell tool, and Codex names itself.
jq -e '
  [.hooks.PreToolUse[] | select(.matcher == "Bash") | .hooks[].command]
  | any(endswith("/pretooluse-bash.py"))
' "$settings" >/dev/null
jq -e '
  [.hooks.PreToolUse[] | select(.matcher == "^Bash$") | .hooks[].command]
  | any(endswith("/pretooluse-bash.py codex"))
' "$codex_hooks" >/dev/null

# The attention hook notifies only from an attended harness: an ancestor named
# after the harness with a terminal on stdin and stdout, started interactively.
# A stand-in executable of that name, run under a pseudo-terminal, is one.
mkdir -p "$test_root/harness" "$test_root/stub" "$test_root/run"
for name in claude codex; do
  cat >"$test_root/harness/$name" <<EOF
#!$test_root/bin/bash
read -r -a hook <<<"\$ATTENTION_HOOK"
printf '%s' "\$ATTENTION_PAYLOAD" | "\${hook[@]}"
EOF
  chmod +x "$test_root/harness/$name"
done
mkfifo "$test_root/delivered"
cat >"$test_root/stub/notify-send" <<EOF
#!$test_root/bin/bash
printf '%s\n' "\$@" >"$test_root/notice"
printf done >"$test_root/delivered"
EOF
chmod +x "$test_root/stub/notify-send"
attention_env() {
  env PATH="$test_root/stub:$PATH" XDG_RUNTIME_DIR="$test_root/run" HYPRLAND_INSTANCE_SIGNATURE= \
    ATTENTION_HOOK="$1" ATTENTION_PAYLOAD="$2" "${@:3}"
}
# attended <harness> <hook arguments> <payload> [harness arguments]
attended() {
  attention_env "$hooks_dir/attention-notify.py $2" "$3" \
    script -qec "$test_root/harness/$1 ${4:-}" /dev/null >/dev/null </dev/null
}
# The sender is started detached, so its record can trail the hook's exit.
expect_notice() {
  if ! timeout 30 cat "$test_root/delivered" >/dev/null; then
    echo "No desktop notification for $1 ($2)" >&2
    exit 1
  fi
  grep -qxF -- "$1" "$test_root/notice"
  grep -qxF -- "$2" "$test_root/notice"
  grep -qxF -- '--app-name=agent-attention' "$test_root/notice"
  rm "$test_root/notice"
}
expect_silence() {
  sleep 0.3
  test ! -e "$test_root/notice"
}
attention_payload() {
  jq -cn --arg event "$1" --arg type "${2:-}" '{
    session_id: "s1", cwd: "/work/example-project", hook_event_name: $event,
    notification_type: $type, tool_name: "Bash"
  }'
}
stamp="$test_root/run/sinnix-agent-turn/claude-s1"

attended claude '' "$(attention_payload Notification permission_prompt)"
expect_notice 'example-project (Claude Code)' 'needs permission'
attended claude '' "$(attention_payload Notification elicitation_dialog)"
expect_notice 'example-project (Claude Code)' 'asks a question'
attended codex codex "$(attention_payload PermissionRequest)"
expect_notice 'example-project (Codex)' 'needs permission for Bash'
# A checkout kept as <project>/repo is named by its project folder.
attended claude '' "$(attention_payload Notification permission_prompt | jq -c '.cwd = "/work/example-project/repo"')"
expect_notice 'example-project (Claude Code)' 'needs permission'
# Waiting at the prompt after a turn is not a request.
attended claude '' "$(attention_payload Notification idle_prompt)"
expect_silence

# A short turn is silent; one longer than ten minutes is announced once.
attended claude '' "$(attention_payload UserPromptSubmit)"
test -e "$stamp"
attended claude '' "$(attention_payload Stop)"
expect_silence
test ! -e "$stamp"
attended claude '' "$(attention_payload UserPromptSubmit)"
touch -d '11 minutes ago' "$stamp"
attended claude '' "$(attention_payload Stop)"
expect_notice 'example-project (Claude Code)' 'finished after 11 min'
attended claude '' "$(attention_payload Stop)"
expect_silence

# Unattended: no terminal, or a non-interactive start. Nothing is stamped.
attention_env "$hooks_dir/attention-notify.py" "$(attention_payload Notification permission_prompt)" \
  "$test_root/harness/claude" >/dev/null </dev/null
expect_silence
attended claude '' "$(attention_payload Notification permission_prompt)" '-p prompt'
expect_silence
attended codex codex "$(attention_payload PermissionRequest)" 'exec prompt'
expect_silence
attended claude '' "$(attention_payload UserPromptSubmit)" '--print prompt'
test ! -e "$stamp"
# The harness the hook names must be its ancestor: a Codex hook under a
# process named claude finds no Codex.
attended claude codex "$(attention_payload PermissionRequest)"
expect_silence
# Malformed input is a silent success.
test -z "$(attention_env "$hooks_dir/attention-notify.py" 'not-json' "$test_root/harness/claude" 2>&1)"

# Both clients run it on the events that carry the two cases.
jq -e --arg hook attention-notify.py '
  def runs($event): [.hooks[$event][]?.hooks[].command] | any(endswith("/" + $hook));
  runs("UserPromptSubmit") and runs("Stop") and runs("Notification")
  and ([.hooks.Notification[] | select(.hooks[].command | endswith("/" + $hook)) | .matcher]
       == ["permission_prompt|elicitation_dialog"])
  and ([.hooks.PreToolUse[] | select(.matcher == "AskUserQuestion") | .hooks[].command]
       | any(endswith("/" + $hook)))
' "$settings" >/dev/null
jq -e --arg hook 'attention-notify.py codex' '
  def runs($event): [.hooks[$event][]?.hooks[].command] | any(endswith("/" + $hook));
  runs("UserPromptSubmit") and runs("Stop") and runs("PermissionRequest")
' "$codex_hooks" >/dev/null

# Without Polylogue, Sinnix or Sinex on PATH the session-start block is empty.
test -z "$(PATH="$test_root/bin" run_hook "$hooks_dir/sessionstart-context.sh" '{"source":"startup"}')"

# The project part follows the nearest descriptor inside the checkout and
# offers only what it declares, whatever the project is called.
project_part() {
  PATH="$test_root/bin" run_hook "$hooks_dir/sessionstart-context.sh" \
    "{\"source\":\"startup\",\"cwd\":\"$1\"}" | jq -r '.hookSpecificOutput.additionalContext'
}
mkdir -p "$test_root/repo/.agentctl" "$test_root/repo/src/deep" "$test_root/repo/nested/src"
touch "$test_root/repo/nested/.git"
descriptor="$test_root/repo/.agentctl/project.toml"
printf 'id = "renamed"\n[operations.focused]\n[operations.compile]\n' >"$descriptor"
: >"$test_root/repo/flake.nix"
for directory in "$test_root/repo" "$test_root/repo/src/deep"; do
  part=$(project_part "$directory")
  [[ $part == *'agentctl job start'* && $part != *'Use lint'* && $part != *'.#format'* ]]
done
# The same facts in another spelling of TOML.
printf "id='renamed' # moved\n[operations]\nfocused = {exec = ['x']}\ncompile={}\n  lint = { }\n" >"$descriptor"
echo 'devShells = { inherit (shells) default format; };' >"$test_root/repo/flake.nix"
part=$(project_part "$test_root/repo/src")
[[ $part == *'Use lint'* && $part == *'.#format'* ]]
# Another checkout inside this one, a project without these operations, a
# descriptor that does not parse and an unknown directory get no advice.
test -z "$(project_part "$test_root/repo/nested/src")"
printf 'id = "other"\n[operations.check]\n' >"$descriptor"
test -z "$(project_part "$test_root/repo")"
printf 'id = \n[operations.focused]\n[operations.compile]\n' >"$descriptor"
test -z "$(project_part "$test_root/repo")"
test -z "$(project_part "$test_root/absent")"

# A hung client cannot report its own deadline. The hook reports the outer one.
cat >"$test_root/bin/sinexctl" <<EOF
#!$test_root/bin/bash
sleep 3
EOF
chmod +x "$test_root/bin/sinexctl"
test "$(PATH="$test_root/bin" SINEX_SESSIONSTART_RECALL_TIMEOUT_SECS=1 \
  run_hook "$hooks_dir/sessionstart-context.sh" '{"source":"startup"}' |
  jq -r '.hookSpecificOutput.additionalContext')" = 'Sinex status timed out: no reply within 1s'

# One block, the brief first: a stub Polylogue brief and a stub Sinex source.
cat >"$test_root/bin/polylogue" <<EOF
#!$test_root/bin/bash
cat >/dev/null
printf '%s\n' '{"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":"BRIEF"}}'
EOF
cat >"$test_root/bin/sinexctl" <<EOF
#!$test_root/bin/bash
[[ \$* == '--json status --brief --deadline 3500' ]] || exit 1
printf '{"sources":[{"binding":"old","last_event":"2001-01-01T00:00:00Z"},{"binding":"fixture","last_event":"%s"}]}\n' "\$(date -u +%Y-%m-%dT%H:%M:%SZ)"
EOF
chmod +x "$test_root/bin/polylogue" "$test_root/bin/sinexctl"
block=$(PATH="$test_root/bin" run_hook "$hooks_dir/sessionstart-context.sh" '{"source":"startup"}' |
  jq -r '.hookSpecificOutput.additionalContext')
case $block in
BRIEF$'\n\n'"Sinex sources"*": fixture "*) [[ $block != *old* ]] ;;
*)
  echo "session-start block has the wrong order or parts: $block" >&2
  exit 1
  ;;
esac
# Sinex's own verdict and reasons come through, and an unreadable status says
# why instead of dropping the part.
sinex_part() {
  printf '#!%s\nprintf %%s %q\n' "$test_root/bin/bash" "$1" >"$test_root/bin/sinexctl"
  PATH="$test_root/bin" run_hook "$hooks_dir/sessionstart-context.sh" '{"source":"startup"}' |
    jq -r '.hookSpecificOutput.additionalContext'
}
case $(sinex_part '{"verdict":{"state":"degraded","reason":"a"},"reasons":["a","b"]}') in
*"Sinex is degraded: a; b"*) ;;
*)
  echo 'session start lost the Sinex verdict' >&2; exit 1
  ;;
esac
case $(sinex_part '{"daemon":{"unavailable":"token denied"}}') in
*"Sinex status unavailable: token denied"*) ;;
*)
  echo 'session start hid an unreadable Sinex status' >&2; exit 1
  ;;
esac
case $(sinex_part '{"verdict":{"state":"healthy"},"reasons":[]}') in
*Sinex*)
  echo 'session start reported a healthy Sinex' >&2; exit 1
  ;;
esac

[[ $(sinex_part '{"daemon":{"timed_out":"waiting for server"}}') == *"Sinex status timed out: waiting for server" ]]
[[ $(sinex_part '') == *"Sinex status unavailable: no reply" ]]

[[ $(sinex_part '{') == *"Sinex status unavailable: invalid reply" ]]

# A machine read on resume or compaction would append the failure above.
for event in resume compact; do
  test "$(PATH="$test_root/bin" run_hook "$hooks_dir/sessionstart-context.sh" "{\"source\":\"$event\"}" |
    jq -r '.hookSpecificOutput.additionalContext')" = BRIEF
done

# A systemd read cut off by the shared deadline keeps the recorded health
# evidence already written and says the live unit status is unknown.
cat >"$test_root/bin/sinnix" <<EOF
#!$test_root/bin/bash
printf '%s\n' '- health lane failed: fixture'
exec sleep 10
EOF
chmod +x "$test_root/bin/sinnix"
block=$(PATH="$test_root/bin" SINEX_SESSIONSTART_RECALL=0 \
  run_hook "$hooks_dir/sessionstart-context.sh" '{"source":"startup"}' |
  jq -r '.hookSpecificOutput.additionalContext')
case $block in
*"health lane failed: fixture"$'\n'"- systemd did not answer within 4s"*) ;;
*)
  echo "session-start dropped recorded health on a slow systemd read: $block" >&2
  exit 1
  ;;
esac
rm "$test_root/bin/sinnix"

# Work in another checkout brings that checkout's instructions once, from its
# root down to the touched directory; the startup chain and a file identical
# to the global instructions are not repeated. Both clients run the hook.
ctx="$test_root/ctx"
mkdir -p "$ctx/repo/.git" "$ctx/repo/sub/deep" "$ctx/linked" "$ctx/home/.codex" "$ctx/run"
printf 'ROOT RULES\n' >"$ctx/repo/AGENTS.md"
printf 'NESTED RULES\n' >"$ctx/repo/sub/AGENTS.md"
printf 'GLOBAL\n' >"$ctx/home/.codex/AGENTS.md"
printf 'GLOBAL\n' >"$ctx/repo/sub/deep/AGENTS.md"
printf 'gitdir: %s\n' "$ctx/repo/.git/worktrees/linked" >"$ctx/linked/.git"
printf 'LINKED RULES\n' >"$ctx/linked/AGENTS.md"
context_hook() {
  printf '%s' "$2" | HOME="$ctx/home" XDG_RUNTIME_DIR="$ctx/run" CLAUDE_PROJECT_DIR="${PROJECT_DIR:-}" \
    "$hooks_dir/project-context.py" $1
}
read_payload() { jq -cn --arg s "$1" --arg c "$2" --arg f "$3" '{session_id: $s, cwd: $c, tool_input: {file_path: $f}}'; }
out=$(context_hook claude-code "$(read_payload s1 "$ctx/home" "$ctx/repo/sub/deep/x.txt")" | jq -r '.hookSpecificOutput.additionalContext')
case $out in *"ROOT RULES"*"NESTED RULES"*) ;; *)
  echo "project context missing: $out" >&2; exit 1
  ;;
esac
case $out in *GLOBAL*)
  echo 'project context repeated the global instructions' >&2; exit 1
  ;;
esac
test -z "$(context_hook claude-code "$(read_payload s1 "$ctx/home" "$ctx/repo/AGENTS.md")")"
test -z "$(context_hook claude-code "$(read_payload s2 "$ctx/repo/sub" "$ctx/repo/x")")"
# Entering a subtree of the original checkout must add its own rules.
payload=$(read_payload nested "$ctx/repo" "sub/deep/file")
context_hook codex "$payload" | jq -e '.hookSpecificOutput.additionalContext |
  contains("NESTED RULES") and (contains("ROOT RULES") | not)' >/dev/null
test -z "$(context_hook codex "$payload")"
test -z "$(context_hook claude-code "$(read_payload claude-local "$ctx/repo" "sub/deep/file")")"
test -z "$(context_hook codex "$(read_payload local "$ctx/repo/sub" "$ctx/repo/sub/file")")"
printf 'ROOT RULES v2\n' >"$ctx/repo/AGENTS.md"
context_hook claude-code "$(read_payload s1 "$ctx/home" "$ctx/repo/x")" | jq -e '.hookSpecificOutput.additionalContext | contains("v2")' >/dev/null
context_hook claude-code "$(read_payload s3 "$ctx/repo" "$ctx/linked/f")" | jq -e '.hookSpecificOutput.additionalContext | contains("LINKED RULES")' >/dev/null
jq -cn --arg cmd "cd $ctx/repo && make" '{session_id: "c1", cwd: "/", tool_input: {command: $cmd}}' |
  HOME="$ctx/home" XDG_RUNTIME_DIR="$ctx/run" "$hooks_dir/project-context.py" codex |
  jq -e '.hookSpecificOutput.additionalContext | contains("ROOT RULES")' >/dev/null
test -z "$(context_hook codex 'not-json')"
# Claude loads files below its start directory itself, but not a sibling's;
# its start is CLAUDE_PROJECT_DIR even after the shell's cwd moved away.
mkdir -p "$ctx/repo/other"
printf 'SIBLING RULES\n' >"$ctx/repo/other/AGENTS.md"
PROJECT_DIR="$ctx/repo/sub" context_hook claude-code "$(read_payload sib "$ctx/home" "$ctx/repo/other/f")" |
  jq -e '.hookSpecificOutput.additionalContext |
    contains("SIBLING RULES") and (contains("ROOT RULES") | not) and (contains("NESTED RULES") | not)' >/dev/null
test -z "$(PROJECT_DIR="$ctx/repo" context_hook claude-code "$(read_payload drift "$ctx/home" "$ctx/repo/sub/f")")"
# A worktree's identical copy of text already shown is not repeated.
mkdir -p "$ctx/twin"
printf 'gitdir: %s\n' "$ctx/repo/.git/worktrees/twin" >"$ctx/twin/.git"
cp "$ctx/repo/AGENTS.md" "$ctx/twin/AGENTS.md"
test -z "$(context_hook claude-code "$(read_payload s1 "$ctx/home" "$ctx/twin/f")")"
test -z "$(context_hook codex "$(read_payload twin-start "$ctx/repo" "$ctx/twin/f")")"
# A shared checkout behind origin/master shows the fetched guide. A linked
# worktree at the same commit, a local edit and a local commit keep their own.
shared="$ctx/shared"
g() { git -C "$shared" -c user.name=t -c user.email=t@example.invalid "$@"; }
git init -q -b master "$shared"
printf 'OLD GUIDE\n' >"$shared/AGENTS.md"
g add AGENTS.md
g commit -qm old
printf 'NEW GUIDE\n' >"$shared/AGENTS.md"
g commit -qam new
g update-ref refs/remotes/origin/master HEAD
g reset -q --hard HEAD~1
g worktree add -q --detach "$ctx/behind" HEAD
shown() { context_hook "$1" "$(read_payload "$2" "$ctx/home" "$3/f")" | jq -r '.hookSpecificOutput.additionalContext'; }
for client in claude-code codex; do
  case $(shown $client "behind-$client" "$shared") in
  *"OLD GUIDE"*)
    echo "$client got a superseded guide" >&2; exit 1
    ;;
  *"at origin/master"*"NEW GUIDE"*) ;;
  *)
    echo "$client got no guide from a shared checkout" >&2; exit 1
    ;;
  esac
done
case $(shown codex linked-behind "$ctx/behind") in *"OLD GUIDE"*) ;; *) exit 1 ;; esac
printf 'EDITED GUIDE\n' >"$shared/AGENTS.md"
case $(shown codex edited "$shared") in *"EDITED GUIDE"*) ;; *) exit 1 ;; esac
g commit -qam diverged
case $(shown codex diverged "$shared") in *"EDITED GUIDE"*) ;; *) exit 1 ;; esac
# Compaction drops the conversation holding added text, so it comes back.
test -z "$(context_hook claude-code "$(read_payload s1 "$ctx/home" "$ctx/repo/x")")"
context_hook claude-code '{"session_id":"s1","hook_event_name":"SessionStart","source":"compact"}'
context_hook claude-code "$(read_payload s1 "$ctx/home" "$ctx/repo/x")" |
  jq -e '.hookSpecificOutput.additionalContext | contains("ROOT RULES v2")' >/dev/null
for source in "$settings" "$codex_hooks"; do
  jq -e '[.hooks.PostToolUse[].hooks[]?.command] | any(contains("/project-context.py"))' "$source" >/dev/null || {
    echo "PostToolUse in $source does not run project-context.py" >&2
    exit 1
  }
done
jq -e '[.hooks.SessionStart[] | select(.matcher // "" | split("|") | index("compact")) |
  .hooks[].command] | any(contains("/project-context.py"))' "$settings" >/dev/null || {
  echo "Claude SessionStart compact does not run project-context.py" >&2
  exit 1
}

echo 'hooks harness passed'
