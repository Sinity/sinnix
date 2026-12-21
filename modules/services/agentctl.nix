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
  eventSpool = "${stateDir}/events.jsonl";
in
mkServiceModule {
  name = "agentctl";
  defaultOnDesktop = true;
  description = "agentctl: jobs over pueue, worktrees over worktrunk, gh and bd, and their timers";
  extraOptions.projectRoots = lib.mkOption {
    type = lib.types.nonEmptyListOf lib.types.str;
    default = map (project: project.path) (
      lib.attrValues (lib.filterAttrs (_: project: project.agentctl) config.sinnix.projects.entries)
    );
    apply =
      roots:
      if
        lib.all (root: lib.hasPrefix "/" root) roots && lib.length roots == lib.length (lib.unique roots)
      then
        roots
      else
        throw "sinnix.services.agentctl.projectRoots must contain unique absolute project roots";
    description = "Explicit project roots whose .agentctl/project.toml descriptors agentctl reads; no parent directory is scanned.";
  };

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
    # Only measurements and activations need exclusive queue slots.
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
      # Merge checks of Polylogue, Sinex and their common repository. A
      # landing batch checks every head at once and each check peaked at
      # 7.0-8.6 GiB (December 2026); three together exhausted the 31 GiB
      # host beside the operator's 14 GiB protected working set. A failed
      # check fails the whole queue, so relief never takes one.
      gate = {
        parallel = 2;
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
          options.pool = lib.mkOption {
            type = lib.types.str;
            description = "Queue role for this operation.";
          };
        }
      )
    );
    default =
      lib.genAttrs [ "polylogue" "sinex" "polylogue_sinex_common" ] (_: {
        land_queue.pool = "service";
        codex.pool = "codex";
        bench.pool = "measurement";
        lab.pool = "measurement";
        measure.pool = "measurement";
        measure_run.pool = "measurement";
      })
      // {
        sinnix = {
          switch.pool = "activation";
          boot.pool = "activation";
          build_system.pool = "activation";
          backup_drain.pool = "service";
          verify_agent_assignments.pool = "codex";
          codex.pool = "codex";
          agy.pool = "codex";
        };
      };
    description = "Project operations that require a non-default queue role.";
  };

  # No runtime surface: the queue is pueued (declared by the CLI feature,
  # outside agent.slice) and jobs run in the agent-ctl slice hierarchy; the
  # units here drive it.
  configFn =
    { cfg, ... }:
    let
      configFile = pkgs.writeText "agentctl.json" (
        builtins.toJSON {
          project_roots = cfg.projectRoots;
          # Foundation owns workstation roots. Long-lived callers may still
          # carry the values exported before a filesystem migration.
          inherited_environment =
            lib.filterAttrs (
              name: _:
              builtins.elem name [
                "LYNCHPIN_REPO_ROOT"
                "SINEX_ROOT"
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
            ];
          };
          operations = cfg.operations;
        }
      );
      undeclaredPools = lib.unique (
        lib.filter (pool: pool != null && !(cfg.pools ? ${pool})) (
          lib.concatMap (operations: map (settings: settings.pool) (lib.attrValues operations)) (
            lib.attrValues cfg.operations
          )
        )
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
          serviceConfig.TimeoutStartSec = "15min";
          timer = {
            onCalendar = "hourly";
            persistent = true;
            description = "Hourly filing of failing default-branch workflows";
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
          # Keep the most recent 24 hours of task IDs while releasing older
          # queue rows. Inputs and output stay in agentctl's state directory.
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
            description = "Hourly cleanup of queue tasks finished over 24 hours ago";
          };
        }
      )
      # Every checkout's Cargo target takes 5 to 60 GiB and lives as long as
      # the checkout, so many concurrent worktrees can fill the drive that
      # also holds the live archives. Release the build output of checkouts
      # that are not live, least recently used first: whatever has been idle
      # a day, and more while the cache's filesystem is short of the floor
      # or the output is over the ceiling (du size, before compression).
      # A target over 40 GiB goes whenever nothing uses it: main checkouts,
      # where landing controllers sit for days without building, grew past
      # 60 GiB. Use of a main checkout's target is a held Cargo lock or a
      # process with files open there, not a shell in the checkout. While
      # host I/O pressure is high, removal stops and the rest waits for the
      # next quarter-hourly run.
      # Sources, Git state and checkouts are never touched; the next build
      # reseeds dependencies from another target and sccache.
      (lib.sinnix.mkScheduledJob
        {
          unitName = "agentctl-build-output";
          description = "Release idle checkouts' build output within the space bound";
        }
        {
          manager = "user";
          environment.SINNIX_CARGO_CACHE_ROOT = cargoCacheRoot;
          # Compiler targets are retired by their one owner, the selector.
          path = [ scriptPkgs.sinnix-cargo-target ];
          execStart = lib.concatStringsSep " " [
            "${scriptPkgs.agentctl}/bin/agentctl worktree build-output"
            "--expire-idle-days 1"
            "--min-free-gib 200"
            "--max-total-gib 500"
            "--max-target-gib 40"
            "--apply"
          ];
          serviceConfig = {
            TimeoutStartSec = "30min";
          };
          timer = {
            onCalendar = "*:0/15";
            description = "Quarter-hourly release of idle build output";
          };
        }
      )
      # A finished worktree otherwise stays until someone asks for its
      # removal, and dozens accumulate across campaigns. Daily, each project's
      # worktrees that are published (on the default branch, or the exact
      # head of a merged pull request), clean, not locked (verification
      # slots are), without a job or process and unused for three days go
      # through `worktree clean`, which saves HEAD in a recovery ref first.
      # Anything it cannot prove finished stays.
      (lib.sinnix.mkScheduledJob
        {
          unitName = "agentctl-worktree-expiry";
          description = "Retire published worktrees unused for three days";
        }
        {
          manager = "user";
          environment.SINNIX_CARGO_CACHE_ROOT = cargoCacheRoot;
          path = [ scriptPkgs.sinnix-cargo-target ];
          execStart = lib.getExe (
            pkgs.writeShellApplication {
              name = "agentctl-worktree-expiry";
              runtimeInputs = [
                scriptPkgs.agentctl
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
                exit "$status"
              '';
            }
          );
          serviceConfig = {
            IOSchedulingClass = "idle";
            TimeoutStartSec = "1h";
          };
          timer = {
            onCalendar = "daily";
            persistent = true;
            description = "Daily retirement of finished worktrees";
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
      {
        assertions = [
          {
            assertion = undeclaredPools == [ ];
            message = "sinnix.services.agentctl.operations names undeclared pools: ${lib.concatStringsSep ", " undeclaredPools}";
          }
          {
            assertion = unknownProjects == [ ];
            message = "sinnix.services.agentctl.operations names projects outside sinnix.projects.entries: ${lib.concatStringsSep ", " unknownProjects}";
          }
        ];
        environment.etc."sinnix/agentctl.json".source = configFile;
        systemd.user.services.sinnix-pressure = {
          description = "Keep the desktop responsive under build pressure";
          wantedBy = [ "default.target" ];
          unitConfig.ConditionUser = userName;
          restartTriggers = [ configFile ];
          serviceConfig = {
            ExecStart = "${scriptPkgs.agentctl}/bin/nuke-builds --watch";
            Slice = "session.slice";
            MemoryMin = "32M";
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
          "L ${config.users.users.${userName}.home}/.local/state/agentctl - - - - ${stateDir}"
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
