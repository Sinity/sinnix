# Resolve into _flake_dir. The caller decides what to do when no checkout
# is known. A linked worktree can override an ambient checkout of the
# same repository, but a Git directory from another repository cannot.
resolve_flake_dir() {
  local git_command=$1 ambient toplevel top_common ambient_common
  _flake_dir=${SINNIX_FLAKE_DIR:-}
  if [ -n "$_flake_dir" ]; then
    return 0
  fi
  ambient=${NH_FLAKE:-${FLAKE:-${PRJ_ROOT:-}}}
  toplevel=$("$git_command" rev-parse --show-toplevel 2>/dev/null || true)
  if [ -n "$toplevel" ]; then
    if [ -z "$ambient" ] || [ ! -f "$ambient/flake.nix" ]; then
      _flake_dir=$toplevel
    else
      top_common=$("$git_command" -C "$toplevel" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)
      ambient_common=$("$git_command" -C "$ambient" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)
      if [ -n "$top_common" ] && [ "$top_common" = "$ambient_common" ]; then
        _flake_dir=$toplevel
      fi
    fi
  fi
  _flake_dir=${_flake_dir:-$ambient}
  [ -n "$_flake_dir" ]
}
