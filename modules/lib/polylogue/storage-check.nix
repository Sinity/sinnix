# Whether Polylogue's home and index are the declared ones, before it starts.
# With a disk missing, a writable directory below its mount point would
# otherwise receive a new, empty archive. Creates nothing.
#
# usage: polylogue-storage-check HOME INDEX_DIRECTORY|- VOLUME=UUID...
{ pkgs }:
pkgs.writeShellApplication {
  name = "polylogue-storage-check";
  runtimeInputs = [
    pkgs.coreutils
    pkgs.util-linux
  ];
  text = ''
    home=$1 index=$2
    shift 2
    refuse() {
      echo "Polylogue is not started: $*. Nothing was created; the start is tried again." >&2
      exit 1
    }
    filesystem() { findmnt -nr -o UUID --target "$1" | tail -n1; }

    if [ "$index" != - ]; then
      # A link, because an empty mount point would take a new index.
      [ -L "$home/index" ] || [ ! -e "$home/index" ] || refuse "$home/index is not a link to $index"
    else
      index=$home/index
    fi
    for path in "$home/archive/archive.json" "$home/archive" "$home/scratch" "$index"; do
      declared="" expected=""
      for volume in "$@"; do
        case $path/ in
          "''${volume%%=*}"/*)
            mount=''${volume%%=*}
            if [ "''${#mount}" -gt "''${#declared}" ]; then
              declared=$mount expected=''${volume#*=}
            fi
            ;;
        esac
      done
      [ -n "$declared" ] || refuse "$path lies on no declared volume"
      # Resolving /. starts an automount that has not been used yet.
      test -d "$declared/." || refuse "$declared does not exist"
      [ "$(filesystem "$declared/.")" = "$expected" ] || refuse "the disk for $declared is not mounted there"
      [ -e "$path" ] || refuse "$path is missing"
      [ "$(filesystem "$(realpath -e -- "$path")")" = "$expected" ] || refuse "$path is not on the disk of $declared"
    done
    [ "$(realpath -e -- "$home/index")" = "$(realpath -e -- "$index")" ] || refuse "$home/index does not lead to $index"
  '';
}
