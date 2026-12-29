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
      pkgs,
      inputs,
      config,
      lib,
      ...
    }:
    let
      managed = config.sinnix.services.polylogue.enable;
      cli = config.home-manager.users.${user}.services.polylogue.package;
    in
    {
      system.build.polylogueCli = cli;

      # The CLI also supplies the managed hooks on hosts without a daemon.
      home-manager.users.${user} = {
        imports = [ inputs.polylogue-rewrite.homeModules.polylogue ];
        # Target the managed npm installations. Their versions are not
        # available inside the build sandbox.
        services.polylogue.harnessVersions = {
          claude-code = "2.1.355";
          codex = "0.180.0";
        };
        home.packages = lib.optional (!managed) cli;
        xdg.configFile."polylogue/polylogue.toml" = lib.mkIf (!managed) {
          source = (pkgs.formats.toml { }).generate "polylogue.toml" {
            archive = "${config.sinnix.services.polylogue.dataHome}/polylogue";
          };
        };
      };
    };
} args
