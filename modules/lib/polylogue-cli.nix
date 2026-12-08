# The installed polylogue command.
#
# The live archive is `archive` in ~/.config/polylogue/polylogue.toml
# (modules/features/cli/polylogue.nix), which every command run with the
# user's configuration directory reads: the CLI, the daemon, hooks, the
# browser host and the MCP launcher. The command sets no XDG variable, so a
# caller's `--archive`, `--config` or temporary XDG directories (with its own
# XDG_CONFIG_HOME) bring their own locations instead of the live ones. The spools stay in the default
# state home (~/.local/state/polylogue) on the root disk, not /realm: each
# hook line is synced before the hook returns, and a sync behind /realm's
# bulk writeback stalls for hundreds of milliseconds.
# modules/persistence.nix persists the directory.
#
# A compiled wrapper, not a shell script: hooks start this command twice per
# agent tool call, and a bash layer (the package's own wrapProgram) costs more
# than Polylogue's work. The package's wrapper only prefixes git onto PATH, so
# when it is present this wrapper execs the binary behind it and adds git
# itself.
{
  lib,
  pkgs,
  inputs,
  ...
}:
let
  package = inputs.polylogue-rewrite.packages.${pkgs.stdenv.hostPlatform.system}.polylogue;
in
pkgs.runCommand "polylogue" { nativeBuildInputs = [ pkgs.makeBinaryWrapper ]; } ''
  target=${package}/bin/polylogue
  extra=()
  if [ -x ${package}/bin/.polylogue-wrapped ]; then
    target=${package}/bin/.polylogue-wrapped
    extra=(--prefix PATH : ${lib.makeBinPath [ pkgs.git ]})
  fi
  mkdir -p $out/bin
  makeBinaryWrapper "$target" $out/bin/polylogue \
    --inherit-argv0 \
    "''${extra[@]}"
''
