#!/usr/bin/env bash
# Provably fails when: a gate stops blocking the condition it exists for
# (verified by making the nix-storage gate always report healthy), a BLOCK
# line exits 0, or an unreadable queue or partial scan reads as clean.
set -euo pipefail

preflight="$1"
tmp="$(mktemp -d)"
trap 'chmod -R u+rwx "$tmp"; rm -rf "$tmp"' EXIT
mkdir -p "$tmp/home/unpersisted" "$tmp/home/sealed" "$tmp/var" "$tmp/bin" "$tmp/sys/module/nvidia"
export PATH="$tmp/bin:$PATH"
truncate -s 101M "$tmp/home/unpersisted/private.bin"
chmod 000 "$tmp/home/sealed"
# The loaded module's version comes from its sysfs attribute, the userspace
# one from nvidia-smi; a queue that cannot be read is not an idle queue.
printf '570.1\n' >"$tmp/sys/module/nvidia/version"
printf '#!/bin/sh\necho 560.1\n' >"$tmp/bin/nvidia-smi"
printf '#!/bin/sh\necho "fixture: queue daemon unreachable" >&2\nexit 1\n' >"$tmp/bin/pueue"
chmod +x "$tmp/bin/nvidia-smi" "$tmp/bin/pueue"

reboot() {
  SINNIX_PREFLIGHT_HOME_ROOT="$tmp/home" \
    SINNIX_PREFLIGHT_VARLIB_ROOT="$tmp/var" \
    SINNIX_PREFLIGHT_SYS_ROOT="$tmp/sys" \
    "$@" "$preflight" reboot 2>&1
}

set +e
output="$(reboot env SINNIX_PREFLIGHT_SNAPSHOT_FREE_KIB=100)"
status=$?
set -e
printf '%s\n' "$output"
[ "$status" -eq 75 ]
grep -Fq 'WARN unpersisted-files: 1 files over 100 MiB outside persistence; largest=105906176 bytes' <<<"$output"
grep -Fq 'BLOCK nvidia-pairing: module=570.1, userspace=560.1' <<<"$output"
grep -Fq 'BLOCK snapshot-headroom: free=100 KiB' <<<"$output"
grep -Fq 'WARN live-work: queue unavailable: fixture: queue daemon unreachable' <<<"$output"
if [ "$(id -u)" != 0 ]; then
  grep -Fq 'WARN unpersisted-scan: incomplete: 1 paths unreadable' <<<"$output"
fi
if grep -Fq 'private.bin' <<<"$output"; then
  printf 'forbidden content matched a negative assertion\n' >&2
  exit 1
fi

# Warnings alone are advisory: matching versions and enough headroom exit 0.
printf '560.1\n' >"$tmp/sys/module/nvidia/version"
printf '#!/bin/sh\necho "{\\"tasks\\":{\\"0\\":{\\"status\\":\\"Running\\",\\"group\\":\\"bulk\\"}}}"\n' >"$tmp/bin/pueue"
output="$(reboot env SINNIX_PREFLIGHT_SNAPSHOT_FREE_KIB=99999999)"
grep -Fq 'PASS nvidia-pairing: module=560.1, userspace=560.1' <<<"$output"
grep -Eq "WARN live-work: running pueue tasks in .*'s queue: bulk=1" <<<"$output"
if grep -q '^BLOCK' <<<"$output"; then exit 1; fi

# switch mode blocks on a REAL condition and FORCE overrides it. This used to
# stub `pgrep` to exit 0 and assert that the resulting "concurrent switch"
# verdict blocked -- which tested the detection mechanism rather than the
# behaviour, and kept passing while that mechanism false-positived on any
# process whose command line merely mentioned "nh os switch". The nix-storage
# floor is a genuine blocker with a genuine threshold, so demand more free
# space than any machine has.
set +e
switch_output="$(SINNIX_PREFLIGHT_MIN_NIX_FREE_KB=999999999999 "$preflight" switch 2>&1)"
status=$?
set -e
[ "$status" -eq 75 ]
grep -Fq 'BLOCK nix-storage' <<<"$switch_output"

SINNIX_PREFLIGHT_FORCE=1 SINNIX_PREFLIGHT_MIN_NIX_FREE_KB=999999999999 "$preflight" switch >/dev/null
echo 'preflight fixture passed'
