# Polylogue's Home Manager module owns the default archive deployment.
{
  mkServiceModule,
  lib,
  inputs,
  config,
  ...
}@args:
let
  userName = config.sinnix.user.name;
in
mkServiceModule {
  name = "polylogue";
  description = "Polylogue daemon, CLI and browser capture";
  extraOptions = {
    dataHome = lib.mkOption {
      type = lib.types.strMatching "/.*";
      default = "${config.sinnix.paths.stateRoot}/polylogue-live/data";
      description = ''
        The directory whose ``polylogue`` subdirectory is the standalone archive.
        Spools remain under ``~/.local/state/polylogue`` on the root disk.
      '';
    };

    mcpSocket = lib.mkOption {
      type = lib.types.str;
      default = "/run/user/${toString config.users.users.${userName}.uid}/polylogue-mcp.sock";
      internal = true;
      readOnly = true;
      description = "Private runtime socket shared by the installed MCP launcher and daemon.";
    };
  };
  configFn =
    { cfg, ... }:
    let
      inherit (config.sinnix.backup) polylogueStateRoot;
      voyageKey = config.sinnix.secrets.paths.voyage-api-key or null;
      browser = config.sinnix.features.desktop.browser;
    in
    {
      sinnix.features.cli.polylogue.enable = true;

      # The retained databases and inbox must stay private even on a host
      # with backups switched off.
      systemd.tmpfiles.rules = [
        "d ${polylogueStateRoot} 0700 ${userName} ${config.users.users.${userName}.group} -"
        "d ${polylogueStateRoot}/inbox 0700 ${userName} users -"
      ];

      home-manager.users.${userName} =
        { config, lib, ... }:
        let
          chromeDir = "${config.home.homeDirectory}/${browser.chromeUserDataDir}";
        in
        {
          imports = [ inputs.polylogue-rewrite.homeModules.polylogue ];

          services.polylogue = {
            enable = true;
            archives.live.path = "${cfg.dataHome}/polylogue";
            voyageApiKeyFile = voyageKey;
            # Keep the host's existing CPU and I/O shares.
            cpuWeight = 100;
            ioWeight = 100;
            browser = {
              inherit (browser) enable;
              userDataDirectories = [ chromeDir ];
            };
          };

          home.file = lib.mkIf browser.enable {
            "${chromeDir}/NativeMessagingHosts/com.polylogue.browser_capture.json".force = true;
          };

          systemd.user.services.polylogue-live = {
            # A switch must leave a running rebuild alone.
            Unit.X-SwitchMethod = "keep-old";
            Service = {
              IOSchedulingClass = lib.mkForce "none";
              # The Sinnix failure drop-in already routes desktop and phone notices.
              ExecStopPost = lib.mkForce [ ];
            };
          };
        };

      sinnix.runtime.units.polylogue-live = {
        unit = "polylogue-live.service";
        manager = "user";
        notifyOnFailure = true;
      };
    };
} args
