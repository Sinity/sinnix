# Home Manager Integration
#
# Imports HM module, configures extraSpecialArgs, sets up
# primary user home with XDG paths and state version.
{
  inputs,
  lib,
  config,
  helpers,
  ...
}:
let
  user = config.sinnix.user.name;
  flakePath = config.sinnix.paths.projectRoot;
  # A switch's user pass (switch-to-configuration) starts the active user
  # targets right after reloading the user manager, before Home Manager has
  # linked the new generation into ~/.config/systemd/user: a stopped Home
  # Manager unit those targets want started on its old definition (on
  # 2026-12-07 22:36 the Polylogue daemon, kept on its old binary because it
  # is keep-old). The user pass leaves these targets alone, and Home Manager
  # starts them once sd-switch has put the new definitions in place.
  userTargets = [
    "basic.target"
    "default.target"
    "paths.target"
    "sockets.target"
    "timers.target"
  ];
in
{
  imports = [ inputs.home-manager.nixosModules.home-manager ];

  options.sinnix.home.userImports = lib.mkOption {
    type = lib.types.listOf lib.types.path;
    default = [ ];
    description = "Additional Home Manager modules to import for the primary user.";
  };

  config.systemd.user.targets = lib.genAttrs (map (lib.removeSuffix ".target") userTargets) (_: {
    unitConfig.X-OnlyManualStart = true;
  });

  config.home-manager = {
    useUserPackages = true;
    useGlobalPkgs = true;
    extraSpecialArgs = {
      inherit inputs helpers;
      dotsRepoPath = config.sinnix.paths.dotsRoot;
      secretPaths = config.sinnix.secrets.paths;
      inherit (config) sinnix;
      # Pre-bound: modules use `let mkDotsFile = mkDotsFileFor config;`
      mkDotsFileFor = helpers.mkDotsFileFor config.sinnix;
    };
    users."${user}" = hm: {
      imports = config.sinnix.home.userImports;

      home = {
        username = user;
        homeDirectory = "/home/${user}";
        inherit (config.system) stateVersion;
        sessionPath = [ "$HOME/.local/bin" ];
        sessionVariables = {
          FLAKE = flakePath;
          XDG_CONFIG_HOME = "\${HOME}/.config";
          XDG_CACHE_HOME = "\${HOME}/.cache";
          XDG_DATA_HOME = "\${HOME}/.local/share";
          XDG_STATE_HOME = "\${HOME}/.local/state";
        };
      };

      programs.home-manager.enable = true;
      systemd.user.startServices = "sd-switch";

      # After sd-switch: the units the user targets want and that are not
      # running (NixOS-declared user units included) start on the new
      # definitions. At boot the user manager is not up yet and starts them
      # itself.
      home.activation.startUserTargets = hm.lib.hm.dag.entryAfter [ "reloadSystemd" ] ''
        systemctl() {
          env XDG_RUNTIME_DIR="''${XDG_RUNTIME_DIR:-/run/user/$(id -u)}" ${hm.config.systemd.user.systemctlPath} "$@"
        }
        case "$(systemctl --user is-system-running 2>&1 || true)" in
          running | degraded) run systemctl --user start ${lib.concatStringsSep " " userTargets} ;;
        esac
      '';
    };
  };
}
