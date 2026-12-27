# Sourced first by every test that runs a desktop helper, and by pkg-test.sh
# before a package suite. It cuts the way to a live session, then refuses to go
# on where a real tool could still be found: a stand-in missing from one PATH
# would otherwise send real input.
unset WAYLAND_DISPLAY WAYLAND_SOCKET DISPLAY HYPRLAND_INSTANCE_SIGNATURE
unset KITTY_LISTEN_ON KITTY_PID KITTY_WINDOW_ID
XDG_RUNTIME_DIR=$(mktemp -d)
export XDG_RUNTIME_DIR
for tool in wtype ydotool hyprctl kitty kitten grim slurp wl-copy wl-paste uwsm; do
  if found=$(command -v "$tool"); then
    echo "refusing to test desktop helpers: a real $tool is on PATH at $found" >&2
    exit 1
  fi
done
