#!/usr/bin/env bash
set -euo pipefail
# shellcheck source=flake/tests/no-live-desktop.sh
. "${NO_LIVE_DESKTOP:?run this test through its Nix check}"

chrome=$1
hypr=$2
keyboard=$3
fixture_bin=$TMPDIR/bin
calls=$TMPDIR/hyprctl-calls
mkdir -p "$fixture_bin"

printf '#!%s\n' "$(command -v bash)" >"$fixture_bin/hyprctl"
cat >>"$fixture_bin/hyprctl" <<'EOF'
set -euo pipefail
printf '%s\n' "$*" >> "$HYPRCTL_CALLS"
case "$*" in
  "instances -j") printf '%s\n' '[{"instance":"fixture"}]' ;;
  "activeworkspace -j") printf '%s\n' '{"name":"1"}' ;;
  "eval "*) printf '%s\n' ok ;;
  *) printf 'unexpected hyprctl call: %s\n' "$*" >&2; exit 1 ;;
esac
EOF
printf '#!%s\n' "$(command -v bash)" >"$fixture_bin/wtype"
cat >>"$fixture_bin/wtype" <<'EOF'
if [[ ${*: -1} == - ]]; then cat >/dev/null; exit 0; fi
printf '%s\n' "$*" >> "$WTYPE_CALLS"
EOF
chmod +x "$fixture_bin/hyprctl" "$fixture_bin/wtype"
export HYPRCTL_CALLS=$calls
export WTYPE_CALLS=$TMPDIR/wtype-calls
: >"$WTYPE_CALLS"

PATH="$fixture_bin:$PATH" "$hypr" focus-window 'address:0xabc' >/dev/null
PATH="$fixture_bin:$PATH" "$hypr" dispatch 'hl.dsp.focus({ workspace = 3 })' >/dev/null
PATH="$fixture_bin:$PATH" "$keyboard" type --text fixture --window 'address:0xabc' >/dev/null
PATH="$fixture_bin:$PATH" "$chrome" toggle-agent-workspace >/dev/null

expected=$TMPDIR/expected-hyprctl-calls
cat >"$expected" <<'EOF'
eval hl.dispatch(hl.dsp.focus({ window = "address:0xabc" }))
eval hl.dispatch(hl.dsp.focus({ workspace = 3 }))
eval hl.dispatch(hl.dsp.focus({ window = "address:0xabc" }))
instances -j
activeworkspace -j
eval hl.dispatch(hl.dsp.focus({ workspace = "name:agentbrowser" }))
EOF
cmp "$expected" "$calls"

# Modifiers go down before the key and come up after it, in the order given.
: >"$WTYPE_CALLS"
export PATH="$fixture_bin:$PATH"
"$keyboard" key --key Return --mod CTRL --mod Shift >/dev/null
"$keyboard" shortcut --mod ctrl --key t >/dev/null
"$keyboard" key --key a >/dev/null
"$keyboard" press --key a --mod Ctrl --mod Alt >/dev/null
"$keyboard" release --key a --mod Ctrl --mod Alt >/dev/null
cat >"$expected" <<'EOF'
-M ctrl -M shift -k Return -m ctrl -m shift
-M ctrl -k t -m ctrl
-k a
-M ctrl -M alt -P a
-p a -m ctrl -m alt
EOF
cmp "$expected" "$WTYPE_CALLS"
