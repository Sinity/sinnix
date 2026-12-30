#!/usr/bin/env bash
# Provably fails when: the OCR helper acts on a cancelled (empty) selection,
# or the scratchpad toggle stops showing/hiding or cold-launching its app.
set -euo pipefail
# shellcheck source=flake/tests/no-live-desktop.sh
. "${NO_LIVE_DESKTOP:?run this test through its Nix check}"

ocr_helper=$1
toggle_helper=$2
fixture_bin=$TMPDIR/bin
mkdir -p "$fixture_bin"

cat >"$fixture_bin/slurp" <<'EOF'
#!/usr/bin/env bash
printf '10,20 100x50\n'
EOF
cat >"$fixture_bin/grim" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
[ "$1" = "-g" ]
[ "$2" = "10,20 100x50" ]
printf 'fixture-image' > "$3"
EOF
cat >"$fixture_bin/tesseract" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
[ "$2" = "stdout" ]
printf 'fixture OCR text\n'
EOF
cat >"$fixture_bin/wl-copy" <<'EOF'
#!/usr/bin/env bash
cat > "$OCR_CLIPBOARD"
EOF
cat >"$fixture_bin/hyprctl" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
case "$*" in
  "-j monitors")
    special=""
    [ -s "${HYPR_SPECIAL_STATE:-/nonexistent}" ] && special=$(cat "$HYPR_SPECIAL_STATE")
    printf '[{"focused":true,"width":1920,"height":1080,"specialWorkspace":{"name":"%s"}}]\n' "$special"
    ;;
  "-j clients")
    if [ "${HYPR_COLD_LAUNCH:-0}" = 1 ] && [ ! -e "$HYPR_APP_STARTED" ]; then
      printf '[]\n'
      exit 0
    fi
    printf '%s\n' '[{"address":"0xabc","class":"rawlog-capture","workspace":{"name":"special:scratch_rawlog"},"at":[100,100],"size":[900,500]}]'
    ;;
  "eval hl.dispatch(hl.dsp.workspace.toggle_special(\"scratch_rawlog\"))")
    if [ "$(cat "$HYPR_SPECIAL_STATE" 2>/dev/null || true)" = "special:scratch_rawlog" ]; then
      : > "$HYPR_SPECIAL_STATE"
    else
      printf 'special:scratch_rawlog' > "$HYPR_SPECIAL_STATE"
    fi
    ;;
  "eval "*) printf '%s\n' "$2" >> "$HYPR_ACTIONS" ;;
  *) echo "unexpected hyprctl call: $*" >&2; exit 1 ;;
esac
EOF
chmod +x "$fixture_bin"/*
for fixture in "$fixture_bin"/*; do
  sed -i "1c#!$(command -v bash)" "$fixture"
done

export OCR_CLIPBOARD=$TMPDIR/clipboard
PATH="$fixture_bin:$PATH" "$ocr_helper"
[ "$(cat "$OCR_CLIPBOARD")" = "fixture OCR text" ]

# A cancelled selection must stop there: without the empty-geometry guard,
# grim is asked to capture "" and the OCR helper would clobber the clipboard
# with whatever that produced.
cat >"$fixture_bin/slurp" <<EOF
#!$(command -v bash)
printf ''
EOF
chmod +x "$fixture_bin/slurp"
rm -f "$OCR_CLIPBOARD"
PATH="$fixture_bin:$PATH" "$ocr_helper"
[ ! -e "$OCR_CLIPBOARD" ]

export HYPR_ACTIONS=$TMPDIR/actions
export HYPR_SPECIAL_STATE=$TMPDIR/special-state

config_dir=$TMPDIR/scratchpads
mkdir -p "$config_dir"
cat >"$config_dir/rawlog.conf" <<'EOF'
COMMAND=(false)
CLASS="rawlog-capture"
WORKSPACE="scratch_rawlog"
EOF
: >"$HYPR_SPECIAL_STATE"
SCRATCHPAD_CONFIG_DIR="$config_dir" PATH="$fixture_bin:$PATH" "$toggle_helper" rawlog
[ "$(cat "$HYPR_SPECIAL_STATE")" = "special:scratch_rawlog" ]
readarray -t actions <"$HYPR_ACTIONS"
[ "${actions[0]}" = 'hl.dispatch(hl.dsp.focus({ window = "address:0xabc" }))' ]
[ "${actions[1]}" = 'hl.dispatch(hl.dsp.cursor.move({ x = 550, y = 350 }))' ]
SCRATCHPAD_CONFIG_DIR="$config_dir" PATH="$fixture_bin:$PATH" "$toggle_helper" rawlog
[ ! -s "$HYPR_SPECIAL_STATE" ]
[ "$(wc -l <"$HYPR_ACTIONS")" -eq 2 ]

# A cold launch must outlive the ephemeral toggle controller's scope.
cat >"$fixture_bin/uwsm" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
[ "$1 $2 $3 $4" = "app -t service --" ]
shift 4
[ "$1" = false ]
touch "$HYPR_APP_STARTED"
EOF
sed -i "1c#!$(command -v bash)" "$fixture_bin/uwsm"
chmod +x "$fixture_bin/uwsm"
export HYPR_COLD_LAUNCH=1 HYPR_APP_STARTED=$TMPDIR/app-started
SCRATCHPAD_CONFIG_DIR="$config_dir" PATH="$fixture_bin:$PATH" "$toggle_helper" rawlog
[ -e "$HYPR_APP_STARTED" ]
