#!/usr/bin/env bash
# Proves that the pinned Beads binary reads its Dolt authority, not a mutable
# JSONL export, during ordinary read-only operations.

set -euo pipefail

bd="$1"
test_root="$(mktemp -d "${TMPDIR:?}/bd-dolt-authority.XXXXXX")"
trap 'rm -rf "$test_root"' EXIT
export AGENTCTL_JOB_ID=authority-check
export HOME="$test_root/home"
mkdir -p "$HOME"
export GIT_CONFIG_GLOBAL="$HOME/.gitconfig"

# Each case starts with a new store. A broken Git invocation may silently
# drop the owner in the main checkout and lose the store in a linked one.
for mode in unset inherited apostrophe; do
  unset GIT_CONFIG_PARAMETERS
  email=operator@example.invalid
  if [[ $mode == apostrophe ]]; then email="o'neal@example.invalid"; fi
  git config --global user.email "$email"
  repo="$test_root/$mode"
  worktree="$repo-linked"
  git init --quiet "$repo"
  cd "$repo"
  git config user.name fixture
  git config user.email fixture@example.invalid
  git commit --allow-empty --quiet -m fixture
  git worktree add --quiet -b fixture-linked "$worktree"
  if [[ $mode != unset ]]; then
    export GIT_CONFIG_PARAMETERS="'user.email'='inherited@example.invalid'"
  fi
  "$bd" init --non-interactive --prefix fixture --skip-hooks --skip-agents >/dev/null
  for checkout in "$repo" "$worktree"; do
    issue_id=$(GIT_AUTHOR_EMAIL=other@example.invalid "$bd" -C "$checkout" --json create "Dolt authority fixture $mode ${checkout##*/}" |
      jq -er --arg owner "$email" 'select(.owner == $owner and .created_by == "agentctl:authority-check") | .id')
    "$bd" -C "$checkout" --json show "$issue_id" |
      jq -e --arg owner "$email" --arg id "$issue_id" '.[0] | .id == $id and .owner == $owner and .created_by == "agentctl:authority-check"' >/dev/null
  done
done
(
  # The same client can read without a principal.
  # A write must not acquire its identity from that checkout.
  anonymous() {
    env -u AGENTCTL_JOB_ID -u SINNIX_OWNER -u CLAUDE_CODE_SESSION_ID -u CODEX_THREAD_ID \
      -u SINNIX_AGENT_SCOPE BEADS_ACTOR=fixture "$bd" "$@" </dev/null 2>/dev/null
  }
  anonymous show "$issue_id" >/dev/null
  if anonymous close "$issue_id"; then
    echo "unidentified close succeeded" >&2
    exit 1
  fi
  if anonymous ready --unassigned --claim --limit 1; then
    echo "unidentified ready --claim succeeded" >&2
    exit 1
  fi
  "$bd" export -o .beads/issues.jsonl >/dev/null

  normalize_issue='if type == "array" then .[0] else . end | {id, title, status}'
  before="$("$bd" --readonly --json show "$issue_id" | jq -c "$normalize_issue")"
  workspace="$("$bd" --readonly --json where | jq -r .path)"
  database="$("$bd" --readonly --json where | jq -r .database_path)"
  test "$(realpath "$workspace")" = "$(realpath "$repo/.beads")"
  test -d "$database"

  linked_workspace="$("$bd" --directory "$worktree" --readonly --json where | jq -r .path)"
  linked_database="$("$bd" --directory "$worktree" --readonly --json where | jq -r .database_path)"
  test "$(realpath "$linked_workspace")" = "$(realpath "$workspace")"
  test "$(realpath "$linked_database")" = "$(realpath "$database")"

  if anonymous -C "$worktree" update "$issue_id" --claim; then
    echo "unidentified claim succeeded" >&2
    exit 1
  fi

  # Follow the same issue through a linked checkout with its own local Git
  # identity. Read actual comments and events, independently of CLI output.
  linked() { "$bd" -C "$worktree" "$@"; }
  linked update "$issue_id" --claim >/dev/null
  linked update "$issue_id" --claim >/dev/null
  linked show "$issue_id" --json | jq -e '.[0].assignee == "agentctl:authority-check"' >/dev/null
  linked comments add "$issue_id" "fixture note" >/dev/null
  linked comments "$issue_id" --json | jq -e '.[0].author == "agentctl:authority-check"' >/dev/null
  blocker=$(GIT_CONFIG_GLOBAL=/dev/null linked create "Fixture dependency" --json |
    jq -er 'select((.owner // "") == "") | .id')
  linked dep add "$issue_id" "$blocker" >/dev/null
  linked dep remove "$issue_id" "$blocker" >/dev/null
  linked close "$issue_id" >/dev/null
  linked reopen "$issue_id" >/dev/null
  linked history "$issue_id" --events --json | jq -e '
    all(.actor == "agentctl:authority-check") and
    ([.[].event_type] | contains(["created", "claimed", "closed", "reopened"]))
  ' >/dev/null

  jq --arg issue_id "$issue_id" 'if .id == $issue_id then .title = "forged JSONL export" else . end' \
    .beads/issues.jsonl >.beads/issues.jsonl.tmp
  mv .beads/issues.jsonl.tmp .beads/issues.jsonl

  after="$("$bd" --readonly --json show "$issue_id" | jq -c "$normalize_issue")"
  test "$before" = "$after"
)
