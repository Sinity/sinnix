# The VM measurement of the host's out-of-memory handling
# (memory-stall-vm.nix). It runs only as the declared operation
# `memory_stall_vm_verify`, never as part of the ordinary checks.
{ inputs, ... }:
{
  perSystem =
    { system, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      host = inputs.self.nixosConfigurations.sinnix-prime.config;
    in
    {
      heavyChecks.memory-stall-vm = import ./memory-stall-vm.nix { inherit pkgs host; };
    };
}
