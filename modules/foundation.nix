# Unified System Foundation and Project Topology
#
# Primary user and machine identity, global filesystem paths and realm
# topology, project constellation mapping, and system-wide localization.
{
  lib,
  pkgs,
  config,
  helpers,
  ...
}:
let
  inherit (lib) types mkOption;
  cfg = config.sinnix;
  filesystemLayout = builtins.fromJSON (
    builtins.readFile ../pkgs/sinnix-lib/sinnix_lib/filesystem-layout.json
  );
in
{
  options.sinnix = {
    user.name = mkOption {
      type = types.str;
      default = "sinity";
      description = "Primary local user account name.";
    };

    machine.isDesktop = mkOption {
      type = types.bool;
      default = true;
      description = "Whether this host runs the desktop stack.";
    };

    paths = mkOption {
      type = types.submodule (
        { config, ... }:
        {
          options = {
            realmRoot = mkOption {
              type = types.str;
              default = "/realm";
            };
            activityRoot = mkOption {
              type = types.str;
              default = "${config.realmRoot}/activity";
              description = "Personal activity records: app focus, terminal, media playback, notifications, browsing, messages, transcripts, and ranking sessions.";
            };
            capturePaths = mkOption {
              type = types.attrsOf types.str;
              default = lib.mapAttrs (
                _: relative: "${config.activityRoot}/${relative}"
              ) filesystemLayout.activity_lanes;
              description = "Physical activity homes keyed by stable producer identity, from the shared layout manifest.";
            };
            personalRoot = mkOption {
              type = types.str;
              default = "${config.realmRoot}/personal";
            };
            devicesRoot = mkOption {
              type = types.str;
              default = "${config.realmRoot}/device";
            };
            machineRoot = mkOption {
              type = types.str;
              default = "${config.devicesRoot}/sinnix-prime";
              description = "Host/device telemetry: machine-telemetry, syslog, router, monitor DDC, audio device/topology streams, the phone app's own lane.";
            };
            machinePaths = mkOption {
              type = types.attrsOf types.str;
              default = lib.mapAttrs (
                _: relative: "${config.machineRoot}/${relative}"
              ) filesystemLayout.machine_lanes;
              description = "Managed machine destinations from the shared layout manifest.";
            };
            collectionPaths = mkOption {
              type = types.attrsOf types.str;
              default = lib.mapAttrs (
                _: relative:
                if lib.hasPrefix "library/model/" relative then
                  "${config.modelsRoot}/${lib.removePrefix "library/model/" relative}"
                else if lib.hasPrefix "library/dataset/" relative then
                  "${config.datasetsRoot}/${lib.removePrefix "library/dataset/" relative}"
                else
                  "${config.realmRoot}/${relative}"
              ) filesystemLayout.collection_paths;
              description = "Managed outer collection containers, excluding native package internals.";
            };
            healthRoot = mkOption {
              type = types.str;
              default = "${config.realmRoot}/health";
              description = "Health records, measurements, genome data, and therapy material.";
            };
            journalRoot = mkOption {
              type = types.str;
              default = "${config.personalRoot}/journal";
              description = "The operator journal and its historical entries.";
            };
            documentsRoot = mkOption {
              type = types.str;
              default = "${config.realmRoot}/document";
              description = "Subject-organized records and workflows, including finance, career and insurance.";
            };
            photosRoot = mkOption {
              type = types.str;
              default = "${config.personalRoot}/photo";
            };
            libraryRoot = mkOption {
              type = types.str;
              default = "${config.realmRoot}/library";
              description = "Books, media, reference datasets, models and game libraries.";
            };
            datasetsRoot = mkOption {
              type = types.str;
              default = "${config.realmRoot}/library/dataset";
              description = "Third-party reference datasets with acquisition-specific preservation requirements.";
            };
            modelsRoot = mkOption {
              type = types.str;
              default = "${config.realmRoot}/library/model";
              description = "Model weights used by workstation services and analysis tools.";
            };
            stateRoot = mkOption {
              type = types.str;
              default = "${config.realmRoot}/state";
            };
            developmentVolume = mkOption {
              type = types.str;
              default = config.realmRoot;
              description = "Mount that carries the workstation's development state.";
            };
            developmentRoot = mkOption {
              type = types.str;
              default = "${config.developmentVolume}/development";
              description = "Physical home of working checkouts, scratch and development caches.";
            };
            worktreeRoot = mkOption {
              type = types.str;
              default = "${config.developmentRoot}/worktree";
            };
            scratchRoot = mkOption {
              type = types.str;
              default = "${config.developmentRoot}/scratch";
            };
            cargoCacheRoot = mkOption {
              type = types.str;
              default = "${config.developmentRoot}/cargo";
            };
            uvCacheRoot = mkOption {
              type = types.str;
              default = "${config.developmentRoot}/uv";
            };
            activeProjectRoot = mkOption {
              type = types.str;
              default = "${config.realmRoot}/project";
              description = "Homes of the actively developed campaign repositories.";
            };
            codexStateRoot = mkOption {
              type = types.str;
              default = "${config.stateRoot}/codex";
            };
            taskStateRoot = mkOption {
              type = types.str;
              default = "${config.stateRoot}/tasks";
            };
            outerRealm = mkOption {
              type = types.str;
              default = "/outer-realm";
            };
            neoOuterRealm = mkOption {
              type = types.str;
              default = "/neo-outer-realm";
            };
            torrentInbox = mkOption {
              type = types.str;
              default = "${config.neoOuterRealm}/inbox";
            };
            projectRoot = mkOption {
              type = types.str;
              default = "${config.activeProjectRoot}/sinnix/repo";
            };
            dotsRoot = mkOption {
              type = types.str;
              default = "${config.projectRoot}/dots";
            };
          };
        }
      );
      default = { };
    };

    projects = mkOption {
      type = types.submodule (
        { config, ... }:
        {
          options = {
            root = mkOption {
              type = types.str;
              default = "/realm/project";
            };
            privateCatalogFile = mkOption {
              type = types.str;
              default = cfg.secrets.paths.private-project-catalog;
              description = "Optional runtime catalog for projects whose metadata is not tracked publicly.";
            };
            entries = mkOption {
              type = types.attrsOf (
                types.submodule {
                  options = {
                    path = mkOption { type = types.str; };
                    remote = mkOption {
                      type = types.nullOr types.str;
                      default = null;
                    };
                    defaultRef = mkOption {
                      type = types.str;
                      default = "master";
                    };
                    defaultCheckout = mkOption {
                      type = types.nullOr types.str;
                      default = null;
                      description = "Explicit linked worktree path used as the default code checkout when path names a bare repository.";
                    };
                    agentctl = mkOption {
                      type = types.bool;
                      default = true;
                      description = "Whether this repository supplies an agentctl project descriptor.";
                    };
                    devtoolsEntrypoint = mkOption {
                      type = types.nullOr types.str;
                      default = null;
                      description = "Optional project-native development entrypoint.";
                    };
                    taskAuthority = mkOption {
                      type = types.nullOr (
                        types.submodule {
                          options = {
                            owner = mkOption {
                              type = types.enum [ "beads" ];
                              default = "beads";
                            };
                            workspace = mkOption { type = types.str; };
                            database = mkOption { type = types.str; };
                            projectUuid = mkOption {
                              type = types.nullOr types.str;
                              default = null;
                            };
                            publicationPolicy = mkOption {
                              type = types.enum [
                                "local"
                                "dolt-sync"
                              ];
                              default = "local";
                            };
                            servePort = mkOption {
                              type = types.nullOr types.port;
                              default = null;
                              description = "Loopback port of the store's on-demand `bd serve` HTTP API, which the agent gateway calls; null serves none.";
                            };
                          };
                        }
                      );
                      default = null;
                      description = "Optional canonical Beads task authority for this project.";
                    };
                  };
                }
              );
              default = {
                sinnix = {
                  path = cfg.paths.projectRoot;
                  remote = "https://github.com/Sinity/sinnix.git";
                  devtoolsEntrypoint = "nix develop";
                  taskAuthority = {
                    workspace = "${cfg.paths.taskStateRoot}/sinnix/.beads";
                    database = "${cfg.paths.taskStateRoot}/sinnix/.beads/dolt";
                    publicationPolicy = "dolt-sync";
                    servePort = helpers.data.ports.beadsServe.sinnix.public;
                  };
                };
                sinex = {
                  path = "${cfg.paths.activeProjectRoot}/sinex/repo";
                  remote = "https://github.com/Sinity/sinex.git";
                  taskAuthority = {
                    workspace = "${cfg.paths.taskStateRoot}/sinex-next/.beads";
                    projectUuid = "9a23622c-4af5-4f3a-99d9-467edd816653";
                    database = "${cfg.paths.taskStateRoot}/sinex-next/.beads/dolt";
                    publicationPolicy = "dolt-sync";
                    servePort = helpers.data.ports.beadsServe.sinex.public;
                  };
                };
                polylogue = {
                  path = "${cfg.paths.activeProjectRoot}/polylogue/repo";
                  remote = "https://github.com/Sinity/polylogue.git";
                  taskAuthority = {
                    workspace = "${cfg.paths.taskStateRoot}/polylogue-next/.beads";
                    projectUuid = "d06821b6-158a-4b18-add6-6d26e936a97e";
                    database = "${cfg.paths.taskStateRoot}/polylogue-next/.beads/dolt";
                    publicationPolicy = "dolt-sync";
                    servePort = helpers.data.ports.beadsServe.polylogue.public;
                  };
                };
                polylogue_sinex_common = {
                  path = "${cfg.paths.activeProjectRoot}/polylogue-sinex-common/repo";
                  remote = "https://github.com/Sinity/polylogue-sinex-common.git";
                };
                hawken = {
                  path = "${config.root}/hawken/repo";
                  devtoolsEntrypoint = "nix develop";
                };
                vrp = {
                  path = "${config.root}/vrp/repo";
                  devtoolsEntrypoint = "nix develop";
                };
                turing_studio = {
                  path = "${config.root}/turing-studio/repo";
                  defaultRef = "main";
                  devtoolsEntrypoint = "nix develop";
                };
                yt_polisher = {
                  path = "${config.root}/yt-polisher/repo";
                  remote = "https://github.com/Sinity/yt-polisher.git";
                };
                lynchpin = {
                  path = "${config.root}/sinity-lynchpin/repo";
                  remote = "https://github.com/Sinity/sinity-lynchpin.git";
                  taskAuthority = {
                    workspace = "${cfg.paths.taskStateRoot}/lynchpin/.beads";
                    database = "${cfg.paths.taskStateRoot}/lynchpin/.beads/dolt";
                    publicationPolicy = "local";
                    servePort = helpers.data.ports.beadsServe.lynchpin.public;
                  };
                };
              };
              description = "Public project metadata consumed by agent and evidence surfaces.";
            };
          };
        }
      );
      default = { };
    };

  };

  config = {
    # Lynchpin and other capture readers resolve lane placement from this
    # exported copy of the layout manifest.
    environment.etc."sinnix/filesystem-layout.json".source =
      ../pkgs/sinnix-lib/sinnix_lib/filesystem-layout.json;

    # Localization
    time.timeZone = "Europe/Warsaw";
    i18n = {
      extraLocaleSettings = lib.genAttrs [
        "LC_ADDRESS"
        "LC_IDENTIFICATION"
        "LC_MEASUREMENT"
        "LC_MONETARY"
        "LC_NAME"
        "LC_NUMERIC"
        "LC_PAPER"
        "LC_TELEPHONE"
        "LC_TIME"
      ] (_: "pl_PL.UTF-8");
    };
    console = {
      earlySetup = true;
      keyMap = "pl2";
      font = "ter-220n";
      packages = [ pkgs.terminus_font ];
    };

    # User definition
    users.mutableUsers = false;
    users.groups.${cfg.user.name} = { };
    users.users.${cfg.user.name} = {
      isNormalUser = true;
      # Fixed so units may name the user runtime directory (/run/user/<uid>).
      uid = 1000;
      group = cfg.user.name;
      extraGroups = [
        "networkmanager"
        "wheel"
        "users"
        "seat"
        "video"
        "fuse"
      ];
      shell = pkgs.zsh;
      hashedPasswordFile = config.sinnix.secrets.paths."${cfg.user.name}-password";
    };
    users.users.root = {
      shell = pkgs.zsh;
      hashedPasswordFile = config.sinnix.secrets.paths.root-password;
    };

    # Global environment exports
    environment.variables = {
      LYNCHPIN_REPO_ROOT = cfg.projects.entries.lynchpin.path;
      SINEX_ROOT = cfg.projects.entries.sinex.path;
      SINEX_BENCH_HOME = "${dirOf cfg.projects.entries.sinex.path}/bench";
      POLYLOGUE_ROOT = cfg.projects.entries.polylogue.path;
      SINNIX_ROOT = cfg.projects.entries.sinnix.path;
      SINNIX_WORKTREE_ROOT = cfg.paths.worktreeRoot;
      SINNIX_TEMPORARY_ROOT = cfg.paths.scratchRoot;
      SINNIX_CARGO_CACHE_ROOT = cfg.paths.cargoCacheRoot;
      AGENTCTL_NVME_SCRATCH_ROOT = "${cfg.paths.scratchRoot}/agentctl";
      RAWLOG_FILE = "${cfg.paths.journalRoot}/raw-log.md";
    };
  };
}
