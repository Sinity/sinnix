#!/usr/bin/env bash
# Provably fails when: the hook stops denying a wrong-checkout git commit or a
# replace-write bd update from a worktree.

set -euo pipefail

hook="$1"
# These cases exercise the replace-write and checkout rules for an agent whose
# actor is set; hooks-harness.sh covers the actor rule itself.
export BEADS_ACTOR=bd-safety-agent
test_root="$(mktemp -d)"
trap 'rm -rf "$test_root"' EXIT

run_hook_at() {
  local cwd="$1"
  local command="$2"
  printf '%s\n' "{\"cwd\":$(printf '%s' "$cwd" | jq -Rs .),\"tool_input\":{\"command\":$(printf '%s' "$command" | jq -Rs .)}}" | "$hook"
}

run_hook() {
  local command="$1"
  run_hook_at "" "$command"
}

assert_denied() {
  local command="$1"
  run_hook "$command" | jq -e '.hookSpecificOutput.permissionDecision == "deny" and (.hookSpecificOutput.permissionDecisionReason | contains("bd update replace-writes blocked"))' >/dev/null
}

assert_allowed() {
  local command="$1"
  test -z "$(run_hook "$command")"
}

assert_denied 'bd update sinnix-test --notes "new note"'
assert_denied 'bd update sinnix-test --design "new design"'
assert_denied 'bd update sinnix-test -d "new description"'
assert_denied 'bd update sinnix-test --description="new description"'
assert_denied 'bd update sinnix-test --append-notes ok; bd update sinnix-test --notes clobber'
assert_denied 'bd update sinnix-test --append-notes ok && bd update sinnix-test --design clobber'

# A project Python environment must not execute startup code in the guard.
poison="$test_root/python-env"
mkdir -p "$poison"
cat >"$poison/sitecustomize.py" <<'PYTHON'
import os
with open(os.environ["SINNIX_HOOK_IMPORT_MARKER"], "w") as handle:
    handle.write("unexpected fixture startup")
PYTHON
for python_home in "" "$test_root/absent-python-home"; do
  PYTHONPATH="$poison" PYTHONHOME="$python_home" SINNIX_HOOK_IMPORT_MARKER="$test_root/imported" \
    run_hook 'bd update sinnix-test --notes clobber' | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
  test ! -e "$test_root/imported"
done

assert_allowed 'bd update sinnix-test --append-notes "new note"'
assert_allowed 'bd update sinnix-test --design-file design.md --body-file body.md'
assert_allowed 'echo "bd update sinnix-test --notes quoted prose"'
assert_allowed 'printf -- "--notes"'
assert_allowed 'bd show sinnix-test --notes'
assert_allowed 'echo before; bd update sinnix-test --append-notes "new note"'

assert_checkout_denied() {
  local command="$1"
  run_hook_at /mnt/nvme-1tb/development/worktree/example "$command" | jq -e '.hookSpecificOutput.permissionDecision == "deny" and (.hookSpecificOutput.permissionDecisionReason | contains("wrong-checkout guard"))' >/dev/null
}

assert_checkout_allowed() {
  local command="$1"
  test -z "$(run_hook_at /mnt/nvme-1tb/development/worktree/example "$command")"
}

assert_checkout_denied 'git commit -m "checkpoint"'
assert_checkout_denied 'echo before; git commit -m "checkpoint"'
assert_checkout_denied 'bd export'
assert_checkout_denied 'bd export -o issues.jsonl'
assert_checkout_allowed 'git -C /mnt/nvme-1tb/development/project/sinnix/repo commit -m "checkpoint"'
assert_checkout_allowed 'bd -C /mnt/nvme-1tb/development/project/sinnix/repo export'
assert_checkout_allowed 'bd export -o /realm/tmp/issues.jsonl'
assert_checkout_allowed 'echo "git commit and bd export"'
assert_checkout_allowed 'git status'

mutated="$test_root/mutated-hook"
cp "$hook" "$mutated"
# Drop the bd guard from the hook's guard list, and hard-fail if the mutation
# did not land -- a silently no-op mutation makes this whole test vacuous.
sed -i -E 's/^    bd_guard,$/    # bd_guard,/' "$mutated"
grep -q '^    # bd_guard,$' "$mutated"
mutated_input="{\"tool_input\":{\"command\":$(printf '%s' 'bd update sinnix-test --notes note' | jq -Rs .)}}"
test -z "$(printf '%s\n' "$mutated_input" | "$mutated")"
