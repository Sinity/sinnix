{
  mkFeatureModule,
  pkgs,
  inputs,
  ...
}@args:
mkFeatureModule {
  path = [
    "cli"
    "polylogue"
  ];
  description = "Polylogue commands over the live archive";
  configFn =
    {
      user,
      lib,
      pkgs,
      inputs,
      config,
      ...
    }:
    let
      cli = import ../../lib/polylogue-cli.nix {
        inherit
          lib
          pkgs
          inputs
          config
          ;
      };
      # A command given no `--archive`, `--config` or XDG_CONFIG_HOME of its
      # own selects the live archive through this file.
      deployment = (pkgs.formats.toml { }).generate "polylogue.toml" {
        archive = "${config.sinnix.services.polylogue.dataHome}/polylogue";
      };
    in
    {
      system.build.polylogueCli = cli;
      home-manager.users.${user} = {
        home.packages = [ cli ];
        xdg.configFile."polylogue/polylogue.toml".source = deployment;
      };
    };
} args
