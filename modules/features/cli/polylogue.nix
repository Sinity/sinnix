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
      ...
    }:
    let
      # The pinned package already ships the native executable. Its archive
      # wrappers force HOME, XDG directories and --archive/--config, which
      # would bind scratch invocations to live state and bypass the MCP socket.
      cli = inputs.polylogue-rewrite.packages.${pkgs.stdenv.hostPlatform.system}.polylogue;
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
