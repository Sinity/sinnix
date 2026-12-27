# restic as Sinex packages it, with the local backend syncing the directories
# it creates, so Sinex's backup units and Polylogue's backup run one restic.
# recheck: when Sinex's nix/restic.nix drops its patch, this overlay can go.
{ inputs, ... }:
_final: prev: {
  restic = inputs.sinex.packages.${prev.stdenv.hostPlatform.system}.restic;
}
