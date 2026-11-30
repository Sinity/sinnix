#!/usr/bin/env bash

set -euo pipefail

wallpaper_script="$(realpath -e "${1:?wallpaper script required}")"
timeofday_script="$(realpath -e "${2:?time-of-day script required}")"
timeofday_contract="$(realpath -e "${3:?time-of-day behavior test required}")"

bash -n "$wallpaper_script" "$timeofday_script"
bash "$timeofday_contract" "$timeofday_script"
if rg -q '(^|[^[:alnum:]_])(awk|mv)[[:space:]].*config\.toml' "$wallpaper_script"; then
  printf 'forbidden content matched a negative assertion\n' >&2
  exit 1
else
  test "$?" -eq 1
fi
if rg -q 'settings\.toml|repoint_state' "$timeofday_script"; then
  printf 'forbidden content matched a negative assertion\n' >&2
  exit 1
else
  test "$?" -eq 1
fi
rg -q 'config-set wallpaper.automation.enabled' "$wallpaper_script"
rg -q 'config-get wallpaper.automation.enabled' "$timeofday_script"
