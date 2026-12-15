{ inputs, ... }:
{
  # The phone builds from a public revision; `sinnix-phone nix-switch` pushes
  # the private facts and overrides host-input with them.
  flake.nixOnDroidConfigurations.redmi-note-11 = inputs.nix-on-droid.lib.nixOnDroidConfiguration {
    pkgs = import inputs.nixpkgs { system = "aarch64-linux"; };
    extraSpecialArgs.privateFacts =
      (builtins.fromJSON (builtins.readFile inputs.host-input)).facts or { };
    modules = [ ../devices/android/redmi-note-11-userland.nix ];
  };
}
