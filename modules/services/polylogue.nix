# Polylogue's Home Manager module owns the default archive deployment.
{
  mkServiceModule,
  lib,
  config,
  helpers,
  pkgs,
  ...
}@args:
let
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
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

    indexDirectory = lib.mkOption {
      type = lib.types.nullOr (lib.types.strMatching "/.*");
      default = null;
      description = ''
        Where the index lies when it is not in the archive home. The home's
        ``index`` must then be a link to this directory. Moving the index and
        setting the link belong to the cutover; nothing here creates them.
      '';
    };

    volumes = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      example = {
        "/mnt/data" = "00000000-0000-0000-0000-000000000000";
      };
      description = ''
        Mount points with the UUID of the filesystem expected there. When
        declared, the daemon starts only if archive, scratch and index exist on
        them. A refused start is reported like a failure and tried again.
      '';
    };

    voyageApiKeyFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = config.sinnix.secrets.paths.voyage-api-key or null;
      defaultText = lib.literalMD "the declared `voyage-api-key` secret, if there is one";
      description = ''
        The embedding provider's key for the daemon. With ``null`` it starts
        without one and buys no embeddings; texts wait for their vectors.
      '';
    };

    cloud.enable = lib.mkEnableOption ''
      importing the logs of hosted coding sessions from the two directories of
      sinnix.services.agentctl.cloud. This needs a Polylogue that knows the
      settings cloud.sessions and cloud.snapshots; without them the evaluation
      fails. `agentctl cloud capture` makes the directories, so it has to run
      first'';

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
      browser = config.sinnix.features.desktop.browser;
      inherit (config.sinnix.services.agentctl) cloud;
      storageCheck = import ../lib/polylogue/storage-check.nix { inherit pkgs; };
      home = "${cfg.dataHome}/polylogue";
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
          services.polylogue = {
            enable = true;
            archives.live = {
              path = "${cfg.dataHome}/polylogue";
              settings = lib.mkIf cfg.cloud.enable {
                cloud = { inherit (cloud) sessions snapshots; };
              };
            };
            inherit (cfg) voyageApiKeyFile;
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
            # An activation starts what default.target wants. While this file
            # exists nothing starts the daemon, a reboot included, so a
            # cutover can install a version and check its home first. It lies
            # in the state folder because both versions share that one.
            Unit.ConditionPathExists = "!%S/polylogue/start-held";
            Service = {
              IOSchedulingClass = lib.mkForce "none";
              # The Sinnix failure drop-in already routes desktop and phone notices.
              ExecStopPost = lib.mkForce [ ];
            }
            // lib.optionalAttrs (cfg.volumes != { }) {
              # A failing ExecStartPre sends the notice and is tried again. A
              # condition or assertion would only skip the start.
              ExecStartPre = lib.escapeShellArgs (
                [
                  (lib.getExe storageCheck)
                  home
                  (if cfg.indexDirectory == null then "-" else cfg.indexDirectory)
                ]
                ++ lib.mapAttrsToList (volume: uuid: "${volume}=${uuid}") cfg.volumes
              );
              # SQLite spills into the archive's staging scratch subvolume.
              Environment = [ "SQLITE_TMPDIR=${home}/scratch" ];
            };
          };
        };

      # The hold is silent by design, and whoever set it can die.
      systemd.user = {
        services.polylogue-start-held = {
          description = "Say that a cutover left Polylogue switched off";
          onFailure = [ "sinnix-unit-failure-notify@%n.service" ];
          serviceConfig = {
            Type = "oneshot";
            ExecStart = "${
              pkgs.python3.withPackages (_: [ scriptPkgs.sinnix-lib ])
            }/bin/python3 ${../lib/polylogue/start-held.py} %S/polylogue/start-held %t/polylogue-start-held";
          };
        };
        timers.polylogue-start-held = {
          description = "Look for a start hold left behind";
          wantedBy = [ "timers.target" ];
          timerConfig.OnCalendar = "*:0/5";
        };
      };

      sinnix.runtime.units.polylogue-live = {
        unit = "polylogue-live.service";
        manager = "user";
        notifyOnFailure = true;
      };
    };
} args
