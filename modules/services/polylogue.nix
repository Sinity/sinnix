# The CLI, daemon, MCP and native host read the same XDG deployment.
# Explicit --archive/--config suppress the MCP socket in Polylogue's client.
# The pinned Home Manager module forces both flags and the user's XDG homes,
# so use the lifecycle declaration shared with its NixOS module directly.
{
  mkServiceModule,
  lib,
  pkgs,
  inputs,
  config,
  ...
}@args:
let
  userName = config.sinnix.user.name;
  product = inputs.polylogue-rewrite;
  deployment = import "${product}/nix/lib/deployment.nix" {
    inherit lib pkgs;
    packageFor = system: product.packages.${system};
  };
  lifecycle = deployment.serviceConfig {
    watchdogSec = deployment.options.watchdogSec.default;
  };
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

    readSources = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Whether the daemon reads the session sources (agent transcripts,
        hooks, browser capture) into the archive. Off, it serves and keeps
        deriving what the archive already stores, and new sessions wait.
      '';
    };

    startDaemon = deployment.options.autoStart;
  };
  configFn =
    { cfg, ... }:
    let
      inherit (config.sinnix.backup) polylogueStateRoot;
      cli = config.system.build.polylogueCli;
      voyageKey = config.sinnix.secrets.paths.voyage-api-key or null;
      startDaemon = pkgs.writeShellScript "start-polylogue-live" ''
        ${lib.optionalString (voyageKey != null) ''
          key_path=${lib.escapeShellArg voyageKey}
          if [[ -r "$key_path" ]]; then
            export VOYAGE_API_KEY="$(<"$key_path")"
          fi
        ''}
        exec ${cli}/bin/polylogue daemon${lib.optionalString (!cfg.readSources) " --no-sources"}
      '';

      extension = product.packages.${pkgs.stdenv.hostPlatform.system}.polylogue-extension;
      browser = config.sinnix.features.desktop.browser;
      hostName = "com.polylogue.browser_capture";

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
        { lib, ... }:
        {
          # Completion asks the daemon for a query's fields, values seen and
          # recent session IDs while one is typed.
          programs.zsh.initContent = lib.mkAfter ''
            source <(${cli}/bin/polylogue install zsh --dry-run --program polylogue)
          '';

          # Chrome reads the native host manifest from its profile directory.
          home.file = lib.optionalAttrs browser.enable {
            "${browser.chromeUserDataDir}/NativeMessagingHosts/${hostName}.json" = {
              force = true;
              source = product.lib.browserHostManifest pkgs {
                inherit extension;
                program = "${cli}/bin/polylogue";
              };
            };
          };

          # Chrome resolves the unpacked directory when it loads it. Link
          # each file so updates keep that directory and registration.
          xdg.dataFile."polylogue/extension" = lib.mkIf browser.enable {
            recursive = true;
            source = "${extension}/share/polylogue/extension";
          };

          systemd.user.services.polylogue-live = {
            Unit = {
              Description = "Polylogue daemon over the live archive";
              # An ordinary system switch must not discard a running rebuild.
              # Deploying a changed daemon/archive needs an explicit restart.
              X-SwitchMethod = "keep-old";
            };
            Service = {
              ExecStart = "${startDaemon}";
              Environment = [ "POLYLOGUE_MCP_SOCKET=${cfg.mcpSocket}" ];
              # Keep the host's scheduling, stop policy and failure notifier.
              # The product owns readiness, the watchdog and fatal exit codes
              # (including a failed disk sync, which must not restart).
              inherit (lifecycle)
                Type
                NotifyAccess
                WatchdogSec
                Restart
                RestartSec
                RestartPreventExitStatus
                ;
              # A clean stop drains queued writes. After interruption the
              # next start also resumes from the last committed work.
              TimeoutStopSec = "15min";
            };
            Install.WantedBy = lib.optional cfg.startDaemon "default.target";
          };
        };

      sinnix.runtime.units.polylogue-live = {
        unit = "polylogue-live.service";
        manager = "user";
        notifyOnFailure = true;
      };
    };
} args
