# Deploy mechanisms.
#
# Two complementary tools:
#
#   nixos-anywhere — first-boot bootstrap. Used once, to seed
#     sinnix-ethereal from the default Hetzner image into a real NixOS
#     install (partitions via disko, transfers system closure over SSH).
#
#   colmena        — steady-state declarative deploys. Reads
#     `colmenaHive` and pushes per-host nixosConfigurations to their
#     deployment targets. Tags map to the per-host names.
#
# Exposed convenience scripts (run via `nix run .#<name>`):
#
#   deploy-ethereal HOSTNAME-OR-IP   — wraps nixos-anywhere for the first boot
#   apply-all                        — colmena apply
#
# Operator prereqs before either script becomes useful:
#
#   1. Provision the Hetzner AX42 in the robot console.
#   2. Generate a Tailscale auth key in the admin console with
#      tag:infra preauthorized.
#   3. `agenix -e secret/tailscale-authkey.age` with that key.
#   4. `agenix -e secret/borg-storagebox-ssh.age` once the StorageBox is up.
{ inputs, ... }:
let
  # Colmena evaluates these host module lists itself; pass imports and
  # specialArgs, never an already-realized system.build.toplevel derivation.
  inherit (import ./host-input.nix) environment;
  hostContext = import ./host-modules.nix { inherit inputs; };
in
{
  flake.colmenaHive = inputs.colmena.lib.makeHive {
    meta = {
      nixpkgs = import inputs.nixpkgs {
        system = "x86_64-linux";
      };
      specialArgs = hostContext.specialArgs;
    };

    sinnix-prime = {
      deployment = {
        targetHost = "sinnix-prime";
        targetUser = "root";
        tags = [
          "workstation"
          "primary"
        ];
      };
      imports = hostContext.hosts.sinnix-prime;
    };

    sinnix-ethereal = {
      deployment = {
        targetHost = "sinnix-ethereal";
        targetUser = "root";
        tags = [
          "infra"
          "replica"
        ];
      };
      imports = hostContext.hosts.sinnix-ethereal;
    };
  };

  perSystem =
    {
      pkgs,
      system,
      ...
    }:
    {
      packages = {
        deploy-ethereal = pkgs.writeShellApplication {
          name = "deploy-ethereal";
          runtimeInputs = [
            inputs.nixos-anywhere.packages.${system}.nixos-anywhere
          ];
          text = ''
            # Usage: deploy-ethereal <root@host-or-ip>
            #
            # First-boot bootstrap. Wipes the target disks per
            # hosts/sinnix-ethereal/disko.nix and installs the
            # sinnix-ethereal flake output. Requires SSH access as root to
            # a running rescue/installer system on the AX42.
            set -euo pipefail
            if [[ $# -lt 1 ]]; then
              echo "usage: deploy-ethereal <root@host-or-ip>" >&2
              exit 64
            fi
            ${environment}
            target="$1"
            shift
            exec nixos-anywhere \
              --option pure-eval false --option eval-cache false \
              --flake .#sinnix-ethereal \
              --target-host "$target" \
              "$@"
          '';
        };

        apply-all = pkgs.writeShellApplication {
          name = "apply-all";
          runtimeInputs = [
            inputs.colmena.packages.${system}.colmena
          ];
          text = ''
            ${environment}
            exec colmena apply --impure "$@"
          '';
        };
      };
    };
}
