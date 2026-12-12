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
      cli =
        if managed then
          config.home-manager.users.${user}.services.polylogue.package
        else
          inputs.polylogue-rewrite.packages.${pkgs.stdenv.hostPlatform.system}.polylogue;
    in
    {
      system.build.polylogueCli = cli;

      # CLI-only hosts keep their archive selection without defining a service.
      home-manager.users.${user} = lib.mkIf (!managed) {
        home.packages = [ cli ];
        xdg.configFile."polylogue/polylogue.toml".source =
          (pkgs.formats.toml { }).generate "polylogue.toml"
            {
              archive = "${config.sinnix.services.polylogue.dataHome}/polylogue";
            };
      };
    };
} args
