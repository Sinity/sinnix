{
  mkServiceModule,
  config,
  helpers,
  lib,
  pkgs,
  ...
}@args:
let
  userName = config.sinnix.user.name;
  inherit (config.users.users.${userName}) home uid;
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
  inherit (config.sinnix.paths) taskStateRoot cargoCacheRoot;
  taskAuthorityParents = lib.unique (
    lib.filter (path: path != taskStateRoot) (
      lib.mapAttrsToList (
        _: project:
        if project.taskAuthority == null then
          taskStateRoot
        else
          builtins.dirOf project.taskAuthority.workspace
      ) config.sinnix.projects.entries
    )
  );
  stateDir = "${config.sinnix.paths.stateRoot}/agentctl";
  devloopDir = "${config.sinnix.paths.stateRoot}/devloop";
  eventSpool = "${stateDir}/events.jsonl";
  # Free memory before a compiling job starts. Merge checks peaked at 10.5 GiB,
  # most builds stay below 9.
  compileGiB = 9;
in
mkServiceModule {
  name = "agentctl";
  defaultOnDesktop = true;
  description = "agentctl: jobs over pueue, worktrees over worktrunk, gh and bd, and their timers";
  extraOptions.pools = lib.mkOption {
    type = lib.types.attrsOf (
      lib.types.submodule {
        options = {
          parallel = lib.mkOption {
            type = lib.types.ints.unsigned;
            description = "How many tasks this pueue group runs at once; 0 is no limit.";
          };
          measurement = lib.mkOption {
            type = lib.types.enum [
              "exclusive"
              "yields"
              "independent"
            ];
            default = "yields";
            description = ''
              How this pool's jobs meet a measurement
              (pkgs/agentctl/agentctl/exclusion.py): `exclusive` jobs run
              only when no yielding job runs, `yields` jobs wait while one
              runs, and `independent` jobs ignore it. Everything that uses
              CPU or the disk yields; work whose own load runs as nested
              jobs, and API-bound agent CLI runs, are independent.
            '';
          };
          disposable = lib.mkOption {
            type = lib.types.bool;
            description = ''
              Whether pressure relief and F9 may kill this pool's jobs. Only work
              that can simply run again is disposable: not an agent CLI, a
              measurement, a service or a system build.
            '';
          };
        };
      }
    );
    default = {
      codex = {
        parallel = 0;
        disposable = false;
        measurement = "independent";
      };
      service = {
        parallel = 0;
        disposable = false;
        measurement = "independent";
      };
      disposable = {
        parallel = 0;
        disposable = true;
      };
      # Merge checks and system builds, which pressure relief leaves alone.
      # They peak at 7.5 to 10.5 GiB and run one at a time through the
      # compile turn. A width here would let a job that waits for the turn
      # keep the slot that the turn's holder needs.
      gate = {
        parallel = 0;
        disposable = false;
      };
      measurement = {
        parallel = 1;
        disposable = false;
        measurement = "exclusive";
      };
      activation = {
        parallel = 1;
        disposable = false;
      };
    };
    description = "Queue roles and their pressure and measurement behavior.";
  };

  extraOptions.operations = lib.mkOption {
    type = lib.types.attrsOf (
      lib.types.attrsOf (
        lib.types.submodule {
          options = {
            pool = lib.mkOption {
              type = lib.types.str;
              default = "disposable";
              description = "Queue role for this operation.";
            };
            turn = lib.mkOption {
              type = lib.types.nullOr lib.types.ints.positive;
              default = null;
              description = ''
                Take the compile turn (pkgs/agentctl/agentctl/turn.py) for the
                whole run and start once this many GiB of memory are free.
                For operations that compile. Their pool must have no width
                limit, because a job keeps its slot while it waits.
              '';
            };
            turnExcept = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              default = [ ];
              description = ''
                Skip the compile turn for selections consisting entirely of
                these literal arguments and containing at least one target.
                An explicit --turn still takes it.
              '';
            };
            turnFor = lib.mkOption {
              type = lib.types.enum [
                "always"
                "snapshot"
                "request"
              ];
              default = "always";
              description = ''
                Which jobs of an operation with `turn` take it: every one, only
                those started with --snapshot, or only those started with
                --turn. For operations that can be a server or run for hours.
              '';
            };
          };
        }
      )
    );
    default =
      lib.genAttrs [ "polylogue" "sinex" "polylogue_sinex_common" ] (
        _:
        {
          land_queue.pool = "service";
          codex.pool = "codex";
          gate_check = {
            pool = "gate";
            turn = compileGiB;
          };
          exec = {
            turn = compileGiB;
            turnFor = "snapshot";
          };
          fuzz = {
            turn = compileGiB;
            turnFor = "request";
          };
        }
        //
          lib.genAttrs
            [
              "build"
              "check"
              "compile"
              "coverage"
              "focused"
              "gen"
              "gen_check"
              "lint"
              "package"
              "scenarios"
              "test"
              "vm"
            ]
            (_: {
              turn = compileGiB;
            })
      )
      // {
        sinnix = {
          switch.pool = "activation";
          boot.pool = "activation";
          # Not in the activation pool: a build that waits for the turn must
          # not hold up a switch.
          build_system = {
            pool = "gate";
            turn = compileGiB;
          };
          # These tests run Borg and restic fixtures and small VMs. The
          # backup checks alone can hold a waiting compiler for minutes.
          check_focused = {
            turn = compileGiB;
            turnExcept = [
              "--keep-going"
              ".#checks.x86_64-linux.backup-suite"
              ".#checks.x86_64-linux.backup-unit-suite"
              ".#checks.x86_64-linux.backup-restic-polylogue"
              ".#checks.x86_64-linux.treefmt"
            ];
          };
          # Queue research before the measurement share and the command
          # timer, using the same thresholds as the foreground launchers.
          lean_lake.turn = 12;
          lefttosolve_lean.turn = 12;
          # The submission checker also starts the Lean compiler.
          lefttosolve_check.turn = 12;
          lefttosolve_research.turn = 9;
          backup_drain.pool = "service";
          verify_agent_assignments.pool = "codex";
          codex.pool = "codex";
          agy.pool = "codex";
          # Only the stream runs locally. A disconnected client may leave
          # a live remote task, so never select it for disposable relief.
          cloud.pool = "codex";
        }
        //
          lib.genAttrs
            [
              "check"
              "check_all"
              "check_heavy"
              "check_master"
            ]
            (_: {
              turn = compileGiB;
            });
      };
    description = "Project operations with a non-default queue role or the compile turn.";
  };

  # The logs of hosted coding sessions (docs/hosted-work.md, "Logs"). The two
  # directories of the delivery are declared here only: `agentctl cloud capture`
  # fills them, and modules/services/polylogue.nix points Polylogue at them.
  extraOptions.cloud =
    let
      path = lib.types.strMatching "/.*";
      delivery =
        name: description:
        lib.mkOption {
          type = path;
          default = "${home}/.local/state/polylogue/cloud/${name}";
          inherit description;
        };
      source =
        description:
        lib.mkOption {
          type = lib.types.nullOr path;
          default = null;
          inherit description;
        };
    in
    {
      sessions = delivery "sessions" "Where the hosted-session/1 lines go, one file per session and store.";
      snapshots = delivery "snapshots" ''
        Where the logs themselves go. Each stays as it was delivered: a later one
        never replaces it, and nothing here removes any.
      '';
      sources = {
        claudeClones = lib.mkOption {
          type = lib.types.listOf path;
          default = [
            "/run/user/${toString uid}"
            config.environment.variables.AGENTCTL_NVME_SCRATCH_ROOT
          ];
          defaultText = lib.literalMD "the user's runtime directory and the scratch directory of AgentCTL jobs";
          description = ''
            Directories with clones in which somebody copied a hosted Claude
            session. Of Claude's local history, only the conversations of clones
            below these are examined, because the whole history is very large.
          '';
        };
        submissions = source "Folder of confirmed submissions (agentctl-confirmed-submission/1) that were collected before.";
        codexExports = source "Folder of threads that Codex exported as Markdown, as UUID/NANOSECONDS.md with its .meta.json.";
        codexManifest = source "Manifest that names one typed history (codex-typed-history/1) for each Codex thread.";
        codexTools = source "Folder with the undecoded tool records (codex-cloud-opaque-tools/1) of the histories in the manifest.";
      };
      # A capture reads local files only, unless one of these is on.
      readers = {
        codex.enable = lib.mkEnableOption ''
          reading the full history of Codex threads from the provider. This uses the
          login of the Codex client and the client's own library, whose backend is
          not a documented interface'';
        claude.enable = lib.mkEnableOption ''
          copying hosted Claude sessions with `claude --teleport`. This starts the
          signed-in client in a throwaway clone'';
      };
      capture.enable = lib.mkEnableOption "capturing the logs of hosted sessions every half hour";
    };

  # No runtime surface: the queue is pueued (declared by the CLI feature,
  # outside agent.slice) and jobs run in the agent-ctl slice hierarchy; the
  # units here drive it.
  configFn =
    { cfg, ... }:
    let
      roots = map (project: project.path) (
        lib.attrValues (lib.filterAttrs (_: project: project.agentctl) config.sinnix.projects.entries)
      );
      claudeConfig =
        config.home-manager.users.${userName}.home.sessionVariables.CLAUDE_CONFIG_DIR or null;
      configFile = pkgs.writeText "agentctl.json" (
        builtins.toJSON {
          project_roots = lib.throwIf (
            roots == [ ]
            || !(lib.all (lib.hasPrefix "/") roots)
            || lib.length roots != lib.length (lib.unique roots)
          ) "AgentCTL projects must have nonempty, unique absolute roots" roots;
          # Foundation owns workstation roots. Long-lived callers may still
          # carry the values exported before a filesystem migration.
          inherited_environment =
            lib.filterAttrs (
              name: _:
              builtins.elem name [
                "LYNCHPIN_REPO_ROOT"
                "SINEX_ROOT"
                "SINEX_BENCH_HOME"
                "SCCACHE_CLIENT"
                "SCCACHE_DIR"
                "SCCACHE_SERVER_UDS"
                "POLYLOGUE_ROOT"
                "SINNIX_ROOT"
                "SINNIX_WORKTREE_ROOT"
                "SINNIX_TEMPORARY_ROOT"
                "SINNIX_CARGO_CACHE_ROOT"
                "AGENTCTL_NVME_SCRATCH_ROOT"
                "UV_CACHE_DIR"
                "RAWLOG_FILE"
              ]
            ) config.environment.variables
            // {
              SINNIX_GATE_SEEDER = "${scriptPkgs.sinnix-cargo-target}/bin/sinnix-cargo-target";
              LYNCHPIN_LOCAL_ROOT = "${config.environment.variables.LYNCHPIN_REPO_ROOT}/.lynchpin";
            };
          private_project_catalog = config.sinnix.projects.privateCatalogFile;
          event_spool = eventSpool;
          agentctl = "${scriptPkgs.agentctl}/bin/agentctl";
          pools = lib.mapAttrs (_: pool: {
            inherit (pool) parallel disposable measurement;
          }) cfg.pools;
          # Only transient devkit test data uses the unit's private mount.
          test_tmpfs = {
            # `check` reproduces `gate_check`, so it runs in the same environment.
            polylogue = [
              "gate_check"
              "check"
              "focused"
            ];
            sinex = [
              "gate_check"
              "check"
            ];
            polylogue_sinex_common = [
              "gate_check"
              "check"
              "focused"
              "test"
            ];
          };
          operations = cfg.operations;
          # AgentCTL ignores a null, so that source or reader is not used.
          cloud = {
            inherit (cfg.cloud) sessions snapshots;
            claude_projects = lib.mapNullable (directory: "${directory}/projects") claudeConfig;
            claude_clones = cfg.cloud.sources.claudeClones;
            inherit (cfg.cloud.sources) submissions;
            codex_exports = cfg.cloud.sources.codexExports;
            codex_manifest = cfg.cloud.sources.codexManifest;
            codex_tools = cfg.cloud.sources.codexTools;
            codex_history =
              if cfg.cloud.readers.codex.enable then lib.getExe scriptPkgs.codex-cloud-history else null;
            teleport = cfg.cloud.readers.claude.enable;
          };
        }
      );
      undeclaredPools = lib.unique (
        lib.filter (pool: pool != null && !(cfg.pools ? ${pool})) (
          lib.concatMap (operations: map (settings: settings.pool) (lib.attrValues operations)) (
            lib.attrValues cfg.operations
          )
        )
      );
      # AgentCTL refuses such a configuration too, but only when it reads it.
      limitedTurns = lib.concatLists (
        lib.mapAttrsToList (
          project: operations:
          lib.concatLists (
            lib.mapAttrsToList (
              name: settings:
              lib.optional (
                settings.turn != null && (cfg.pools.${settings.pool}.parallel or 0) != 0
              ) "${project}.${name}"
            ) operations
          )
        ) cfg.operations
      );
      unknownProjects = lib.filter (project: !(config.sinnix.projects.entries ? ${project})) (
        lib.attrNames cfg.operations
      );
    in
    lib.mkMerge [
      # Products check light before merge and run full suites on their default
      # branch on a schedule. A failing workflow there becomes a Beads issue
      # in the product's store, updated by later failures and closed when the
      # workflow passes again.
      (lib.sinnix.mkScheduledJob
        {
          unitName = "ci-failures";
          description = "File failing default-branch workflows as Beads issues";
        }
        {
          manager = "user";
          execStart =
            let
              store = name: dirOf config.sinnix.projects.entries.${name}.taskAuthority.workspace;
            in
            lib.concatStringsSep " " [
              "${scriptPkgs.ci-failures}/bin/ci-failures"
              "Sinity/polylogue=${store "polylogue"}"
              "Sinity/polylogue-sinex-common=${store "polylogue"}"
              "Sinity/sinex=${store "sinex"}"
            ];
          serviceConfig.Environment = [ "BEADS_ACTOR=ci-failures" ];
          serviceConfig.TimeoutStartSec = "15min";
          timer = {
            onCalendar = "hourly";
            persistent = true;
            description = "Hourly filing of failing default-branch workflows";
          };
        }
      )
      # The Stop hook tries once, when the final turn ends. A job, claim or
      # attached client that clears later leaves nothing else to close it.
      (lib.sinnix.mkScheduledJob
        {
          unitName = "agentctl-close-finished";
          description = "Close signed-off engineering owners";
        }
        {
          manager = "user";
          execStart = "${scriptPkgs.agentctl}/bin/agentctl agent close-finished";
          serviceConfig.TimeoutStartSec = "2min";
          timer = {
            onCalendar = "*:0/2";
            description = "Close signed-off engineering owners once nothing holds them open";
          };
        }
      )
      (lib.sinnix.mkScheduledJob
        {
          unitName = "agentctl-clean-queue";
          description = "Remove finished queue tasks";
        }
        {
          manager = "user";
          # Keep 24 hours of declared jobs and one hour of gateway shell
          # commands in the queue. Inputs and output stay in agentctl's state directory.
          execStart = "${scriptPkgs.agentctl}/bin/agentctl job clean --all-terminal";
          serviceConfig = {
            TimeoutStartSec = "5min";
            # Job records already live in AgentCTL. Keep the summary and
            # failures on stderr without copying every record to journald.
            StandardOutput = "null";
            StandardError = "journal";
          };
          timer = {
            onCalendar = "hourly";
            persistent = true;
            description = "Hourly cleanup of finished queue tasks";
          };
        }
      )
      # A finished worktree otherwise stays until someone asks for its
      # removal, and dozens accumulate across campaigns. Daily, each project's
      # worktrees that are published (on the default branch, or the exact
      # head of a merged pull request), clean, not locked (verification
      # slots are), without a job or process and unused for three days go
      # through `worktree clean`, which saves HEAD in a recovery ref first.
      # Anything it cannot prove finished stays, but any other checkout unused
      # for as long gives up its build output, and so does a checkout removed
      # behind Git's or worktrunk's back. Verification slots keep theirs until
      # the default branch changes its dependencies.
      (lib.sinnix.mkScheduledJob
        {
          unitName = "agentctl-worktree-expiry";
          description = "Retire published worktrees and build output unused for three days";
        }
        {
          manager = "user";
          environment.SINNIX_CARGO_CACHE_ROOT = cargoCacheRoot;
          execStart = lib.getExe (
            pkgs.writeShellApplication {
              name = "agentctl-worktree-expiry";
              runtimeInputs = [
                scriptPkgs.agentctl
                scriptPkgs.sinnix-cargo-target
                pkgs.git
                pkgs.jq
              ];
              # Every Git-backed project: worktrees are found through each
              # repository's own registry, wherever they were made.
              text = ''
                status=0
                while IFS=$'\t' read -r project root; do
                  git -C "$root" rev-parse --git-dir >/dev/null 2>&1 || continue
                  agentctl worktree clean "$project" --all --idle-days 3 || status=1
                done < <(agentctl project list --json | jq -r '.projects[] | "\(.id)\t\(.root)"')
                agentctl worktree build-output --expire-idle-days 3 --apply || status=1
                sinnix-cargo-target --release-orphans || status=1
                exit "$status"
              '';
            }
          );
          serviceConfig = {
            TimeoutStartSec = "1h";
          };
          timer = {
            onCalendar = "daily";
            persistent = true;
            description = "Daily retirement of finished worktrees and build output";
          };
        }
      )
      (lib.sinnix.mkScheduledJob
        {
          unitName = "agentctl-pools";
          description = "Apply the declared parallelism of every pueue group";
        }
        {
          manager = "user";
          path = [ pkgs.pueue ];
          execStart = "${scriptPkgs.agentctl}/bin/agentctl pools apply";
          serviceConfig = {
            # PartOf propagates a restart only to a unit that is still active.
            RemainAfterExit = true;
            TimeoutStartSec = "60s";
          };
          unit = {
            after = [ "pueued.service" ];
            requires = [ "pueued.service" ];
            # A daemon that lost its state file comes back with no groups, so
            # the declaration is applied again with every pueued start.
            partOf = [ "pueued.service" ];
            wantedBy = [ "default.target" ];
            # The declaration is in the configuration file rather than in this
            # unit; naming that file is what makes a switch which changed it
            # run this job again.
            restartTriggers = [ configFile ];
          };
        }
      )
      (lib.mkIf cfg.cloud.capture.enable (
        lib.sinnix.mkScheduledJob
          {
            unitName = "agentctl-cloud-capture";
            description = "Capture the logs of hosted coding sessions";
          }
          {
            manager = "user";
            # The provider's clients are the user's own programs.
            path = [
              "/run/current-system/sw"
              "/etc/profiles/per-user/${userName}"
              "${home}/.local"
            ];
            execStart = "${scriptPkgs.agentctl}/bin/agentctl cloud capture --if-idle";
            serviceConfig = {
              # A run ends by itself after 20 minutes. To stop it is safe at any
              # time: it ends the client it started and removes that clone.
              TimeoutStartSec = "30min";
              KillMode = "mixed";
            };
            # The delivery belongs to this user, whoever else has a manager.
            unit.unitConfig.ConditionUser = userName;
            timer = {
              intervalSec = 1800;
              description = "Half-hourly capture of the logs of hosted coding sessions";
            };
          }
      ))
      {
        assertions = [
          {
            assertion = undeclaredPools == [ ];
            message = "sinnix.services.agentctl.operations names undeclared pools: ${lib.concatStringsSep ", " undeclaredPools}";
          }
          {
            assertion = limitedTurns == [ ];
            message = "sinnix.services.agentctl.operations takes the compile turn in a pool with a width limit: ${lib.concatStringsSep ", " limitedTurns}";
          }
          {
            assertion = unknownProjects == [ ];
            message = "sinnix.services.agentctl.operations names projects outside sinnix.projects.entries: ${lib.concatStringsSep ", " unknownProjects}";
          }
        ];
        environment.etc."sinnix/agentctl.json".source = configFile;
        systemd.user.services.sinnix-pressure = {
          description = "Keep the desktop responsive under memory pressure";
          wantedBy = [ "default.target" ];
          unitConfig.ConditionUser = userName;
          restartTriggers = [ configFile ];
          serviceConfig = {
            ExecStart = "${scriptPkgs.agentctl}/bin/nuke-builds --watch";
            Slice = "session.slice";
            MemorySwapMax = 0;
            Restart = "always";
            RestartSec = "1s";
          };
        };
        # Queued commands and the timers run with the system PATH, not an
        # interactive profile, so the tools agentctl shells out to must be
        # system packages.
        environment.systemPackages = [
          scriptPkgs.agentctl
          config.system.build.polylogueCli
          pkgs.worktrunk
          pkgs.pueue
          pkgs.gh
        ];
        systemd.tmpfiles.rules = [
          "d ${taskStateRoot} 0700 ${userName} users -"
          # Launch inputs, logs, outcomes and typed results of queued jobs.
          # Owner only: job logs hold whatever a command printed. They live on
          # Realm rather than the wear-limited root disk, at the path that
          # agentctl and every recorded launch input name.
          "d ${stateDir} 0700 ${userName} users -"
          "L ${home}/.local/state/agentctl - - - - ${stateDir}"
          # Keep evidence, judgments and receipts across ephemeral-root boots.
          # A plain L preserves any existing directory during migration.
          "d ${devloopDir} 0700 ${userName} users -"
          "L ${home}/.local/state/devloop - - - - ${devloopDir}"
        ]
        ++ map (path: "d ${path} 0700 ${userName} users -") taskAuthorityParents;
        # Beads' Dolt chunk files use random I/O.  Mark the per-project
        # parent NOCOW before bd creates a fresh authority, which makes the
        # inheritance rule durable without putting mutable task data in Nix.
        system.activationScripts.sinnixBeadsTaskStorage.text = lib.concatMapStringsSep "\n" (path: ''
          ${pkgs.coreutils}/bin/install -d -m 0700 -o ${userName} -g users ${lib.escapeShellArg path}
          if [ "$( ${pkgs.coreutils}/bin/stat -f -c %T ${lib.escapeShellArg path} )" = btrfs ]; then
            ${pkgs.e2fsprogs}/bin/chattr +C ${lib.escapeShellArg path}
          fi
        '') taskAuthorityParents;
      }
    ];
} args
