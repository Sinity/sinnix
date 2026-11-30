#!/usr/bin/env bash
# @sinnix-package: skip
# pkg-test.sh <package> [pytest args]: run a Sinnix Python package's suite
# from this checkout in its test shell (devShells.pkg-test-<package>, from
# flake/tests/pkg-suites.nix). The suite's own Nix check stays the proof
# before landing.
set -euo pipefail

package="${1:?usage: pkg-test.sh <package> [pytest args]}"
shift
root="$(git rev-parse --show-toplevel)"
[[ -d "$root/pkgs/$package" ]] || { echo "pkg-test: no package pkgs/$package" >&2; exit 64; }

# shellcheck disable=SC2016 # expanded inside the test shell
exec nix develop "$root#pkg-test-$package" --command bash -euo pipefail -c '
  root="$1"; package="$2"; shift 2
  paths=""
  for path in $SINNIX_PKG_TEST_LOCAL_PATHS "pkgs/$package"; do
    paths="$root/$path${paths:+:$paths}"
  done
  export PYTHONPATH="$paths"
  # Short like the build sandbox'"'"'s /build: tests bind Unix sockets under
  # their temporary directories, and a long TMPDIR passes the socket path
  # limit.
  TMPDIR="$(mktemp -d -p "${XDG_RUNTIME_DIR:-/tmp}" pt.XXXXXX)"
  export TMPDIR
  trap '"'"'rm -rf "$TMPDIR"'"'"' EXIT
  cd "$root/pkgs/$package"
  eval "$SINNIX_PKG_TEST_BEFORE"
  if [ "$#" -eq 0 ]; then
    # shellcheck disable=SC2086 # the declared argument list
    set -- $SINNIX_PKG_TEST_DEFAULT_ARGS
  fi
  python -m pytest -q --basetemp "$TMPDIR/t" "$@"
' pkg-test "$root" "$package" "$@"
