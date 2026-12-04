set -euo pipefail

# Args (all supplied by capture-peripherals.nix's ExecStart, all Nix store
# paths or config values -- never user input):
#   $1 capture_bin      sinnix-capture CLI
#   $2 capture_root     local lane root, .../captures/peripherals
#   $3 parse_bluez_py    store path to parse_bluez.py
#   $4 batteries_py     store path to logitech_batteries.py
capture_bin="$1"
capture_root="$2"
parse_bluez_py="$3"
batteries_py="$4"

logitech_json="$(python3 "$batteries_py")"
echo "$logitech_json" | "$capture_bin" write --capture-root "$capture_root" --lane logitech

# Bluetooth: one ObjectManager call returns bluez's entire live object tree
# (devices, GATT battery service exposed via org.bluez.Battery1 once
# Experimental=true, and AVRCP media transports) -- cheaper and more robust
# than walking the D-Bus tree path by path. An empty battery[] array is
# expected whenever no paired device is currently connected in range (a
# closed earbuds case does not advertise); that is a device-presence fact,
# not a lane failure, so it is still a normal envelope, not an error exit.
bluez_json="$(busctl call org.bluez / org.freedesktop.DBus.ObjectManager GetManagedObjects --json=short |
  python3 "$parse_bluez_py")"
echo "$bluez_json" | jq '.battery' | "$capture_bin" write --capture-root "$capture_root" --lane bt-battery
echo "$bluez_json" | jq '.transport' | "$capture_bin" write --capture-root "$capture_root" --lane bt-audio
