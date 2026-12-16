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
          unitProperties = lib.mkOption {
            type = lib.types.listOf lib.types.str;
            default = [ ];
            description = ''
              Limits every job unit of this pool gets before the job's own
              unit properties (which take precedence), e.g. MemoryHigh and
              MemoryMax.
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
    # Agent work's priority decides who yields CPU (docs/resource-control.md),
    # but not memory: on 2026-12-14 unbounded parallel cargo builds held
    # agent.slice at its ceiling and thrashed executable pages for hours.
    # The pools that build therefore run a few jobs at a time. Agent CLIs
    # (codex), long-lived services and shells stay unbounded: they are light
    # and a waiting supervisor must not hold a slot its own jobs need.
    default =
      let
        # One runaway job is reclaimed (MemoryHigh) and then killed
        # (MemoryMax, MemorySwapMax) inside its own unit instead of pushing
        # the machine into swap. Sizes sit above each pool's measured job
        # peaks (memory.peak, which includes page cache) over the 30 days
        # to 2026-12-16: p99 / largest successful job, in GiB:
        # interactive 0.5 / 0.8, shell-quick 2.7 / 8.4, shell-long 9.7 / 10,
        # compile 4.5 / 6.4, normal 8.7 / 14.5, bulk 8 / 14.3,
        # background 7.2 / 10.8. MemoryMax bounds RAM only; the swap bound
        # is what turns a runaway into a kill rather than a thrash.
        bounded = high: max: {
          unitProperties = [
            "MemoryHigh=${high}"
            "MemoryMax=${max}"
            "MemorySwapMax=4G"
          ];
        };
      in
      {
        # An agent CLI's session and the work it has paid for die with it.
        # Its runs are mostly API-bound and last hours, so it does not hold a
        # measurement off; the builds and checks it starts run as jobs of the
        # yielding pools and wait for one like any other.
        codex = {
          parallel = 0;
          disposable = false;
          measurement = "independent";
        };
        normal = bounded "12G" "16G" // {
          parallel = 2;
          disposable = true;
        };
        bulk = bounded "14G" "18G" // {
          parallel = 1;
          disposable = true;
        };
        # Landing queues and other long-lived services agents depend on. Their
        # checks run as jobs of the other pools, which yield to a measurement;
        # holding a share for a whole landing would keep measurements out for
        # hours.
        service = {
          parallel = 0;
          disposable = false;
          measurement = "independent";
        };
        interactive = bounded "2G" "3G" // {
          parallel = 0;
          disposable = true;
        };
        shell-quick = bounded "6G" "10G" // {
          parallel = 0;
          disposable = true;
        };
        shell-long = bounded "10G" "14G" // {
          parallel = 0;
          disposable = true;
        };
        background = bounded "12G" "16G" // {
          parallel = 0;
          disposable = true;
        };
        compile = bounded "8G" "10G" // {
          parallel = 2;
          disposable = true;
        };
        # A measurement's numbers are only valid with no other measurement
        # beside it, and every yielding pool stays out of its way
        # (pkgs/agentctl/agentctl/exclusion.py). It must not die from its
        # neighbours' pressure either.
        measure = {
          parallel = 1;
          disposable = false;
          measurement = "exclusive";
        };
        # One workstation build or activation at a time.
        system-build = {
          parallel = 1;
          disposable = false;
        };
      };
    description = "Each pueue group's width and whether oomd may kill its jobs; every pool has its own agent-ctl-<pool>.slice.";
  };

  # Where and how long each product operation runs on this host. A product's
  # descriptor says what an operation does; these settings take precedence
  # over its pool, deadline and unit limits (pkgs/agentctl/agentctl/config.py),
  # so the descriptor can stay portable to a host with other pools.
  extraOptions.operations = lib.mkOption {
    type = lib.types.attrsOf (
      lib.types.attrsOf (
        lib.types.submodule {
          options = {
            pool = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              description = "The declared pool the operation queues in; null keeps the descriptor's.";
            };
            timeoutSeconds = lib.mkOption {
              type = lib.types.nullOr (lib.types.ints.between 0 28800);
              default = null;
              description = "Its runtime deadline, 0 for none; null keeps the descriptor's.";
            };
            unitProperties = lib.mkOption {
              type = lib.types.nullOr (lib.types.listOf lib.types.str);
              default = null;
              description = "Resource limits for its unit; null keeps the descriptor's.";
            };
          };
        }
      )
    );
    default =
      let
        on = pool: timeoutSeconds: { inherit pool timeoutSeconds; };
        shared = {
          fmt = on "interactive" 300;
          lock = on "interactive" 300;
          exec = on "bulk" 1800;
          compile = on "compile" 1800;
          focused = on "normal" 3600;
          # gh and git calls only, for as long as the landing runs.
          land_queue = on "service" 0;
          codex = on "codex" 28800;
        };
      in
      {
        polylogue = shared // {
          fast = on "compile" 1800;
          check = on "bulk" 7200;
          scenarios = on "bulk" 1800;
          package = on "bulk" 1800;
          measure = on "measure" 10800;
          extension = on "normal" 900;
          extension_package = on "normal" 900;
        };
        sinex = shared // {
          check = on "compile" 1800;
          # A contended first build can take an hour; the tests about ten
          # minutes. Individual nextest deadlines are the crate's own.
          test = on "bulk" 4500;
          catalog = on "compile" 1800;
          package = on "bulk" 2400;
          bench = on "measure" 14400;
          measure_run = on "measure" 28800;
          vm = on "bulk" 7200;
          development = on "normal" 28800;
          coverage = on "bulk" 3600;
        };
      };
    description = "Per project and operation, this host's pool, deadline and unit limits over the descriptor's.";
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
          # A table of its own: agentctl binaries from before it existed
          # refuse unknown pool fields, and long-lived shells keep them.
          pool_unit_properties = lib.mapAttrs (_: pool: pool.unitProperties) (
            lib.filterAttrs (_: pool: pool.unitProperties != [ ]) cfg.pools
          );
          operations = lib.mapAttrs (
            _:
            lib.mapAttrs (
              _: settings:
              lib.filterAttrs (_: value: value != null) {
                inherit (settings) pool;
                timeout_seconds = settings.timeoutSeconds;
                unit_properties = settings.unitProperties;
              }
            )
          ) cfg.operations;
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
      # process with files open there, not a shell in the checkout. Each
      # removal waits while I/O pressure is high.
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
