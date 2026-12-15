#!/usr/bin/env bash
# Provably fails when: Hermes bootstrap deletes an unrecognized installation
# directory or a linked worktree, or stops installing a fresh checkout.
set -euo pipefail

ensure="$1"
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT
export HOME="$root/home" GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
mkdir -p "$HOME" "$root/bin"
printf '#!/bin/sh\nexit 0\n' >"$root/bin/uv"
chmod +x "$root/bin/uv"
export PATH="$root/bin:$PATH"

upstream="$root/upstream"
git init -q "$upstream"
echo example >"$upstream/.env.example"
git -C "$upstream" add .env.example
git -C "$upstream" commit -qm init
export HERMES_REPO_URL="file://$upstream"

# Fresh install clones and publishes a checkout.
export HERMES_HOME="$root/h1" HERMES_INSTALL_DIR="$root/h1/hermes-agent"
"$ensure"
test -f "$HERMES_INSTALL_DIR/.env.example"
test "$(cat "$HERMES_HOME/.env")" = example
"$ensure" # idempotent on a recognized checkout

# Unrecognized nonempty directory survives and the bootstrap refuses.
export HERMES_HOME="$root/h2" HERMES_INSTALL_DIR="$root/h2/hermes-agent"
mkdir -p "$HERMES_INSTALL_DIR"
echo precious >"$HERMES_INSTALL_DIR/data"
if "$ensure" 2>/dev/null; then
  echo "unrecognized dir accepted" >&2; exit 1
fi
test "$(cat "$HERMES_INSTALL_DIR/data")" = precious

# A linked worktree (.git is a file) of a different repository survives.
other="$root/other"
git init -q "$other"
git -C "$other" commit -q --allow-empty -m init
export HERMES_HOME="$root/h3" HERMES_INSTALL_DIR="$root/h3/hermes-agent"
mkdir -p "$HERMES_HOME"
git -C "$other" worktree add -q "$HERMES_INSTALL_DIR"
echo work >"$HERMES_INSTALL_DIR/edit"
if "$ensure" 2>/dev/null; then
  echo "foreign worktree accepted" >&2; exit 1
fi
test "$(cat "$HERMES_INSTALL_DIR/edit")" = work

echo ok
