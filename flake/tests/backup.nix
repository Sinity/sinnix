# Backup checks. Evaluations assert the units, timers, surfaces and the
# policy file /etc/sinnix/backup.json; the sinnix-backup package's pytest
# suite runs every job against real Borg with mount, btrfs and systemctl
# faked, reading the policy file this fixture host evaluates.
{ inputs, ... }:
let
  inherit (inputs.nixpkgs) lib;
  defaultBeadsPath = "state/tasks/sinex-next/.beads";
  protectedPathMatches = import ../../modules/lib/backup/protected-paths.nix {
    inherit lib;
    paths = [
      defaultBeadsPath
      "${defaultBeadsPath}/metadata.json"
      "${defaultBeadsPath}/config.yaml"
      "${defaultBeadsPath}/embeddeddolt/sxnext/.dolt"
      "library/model/control-vector"
    ];
  };
  backupJson =
    evaluated: builtins.fromJSON evaluated.config.environment.etc."sinnix/backup.json".text;
  # Every unit modules/lib/backup/units.nix declares.
  backupJobNames = [
    "btrbk-realm"
    "btrbk-persist"
    "btrbk-genome"
    "borgbackup-job-persist"
    "borgbackup-job-realm"
    "borgbackup-job-genome"
    "borgbackup-drain-coordinator"
    "borgbackup-job-sinex-blobs"
    "polylogue-sqlite-backup"
    "borgbackup-job-polylogue-state"
    "borgbackup-job-persist-hourly"
    "borgbackup-job-live-small"
    "borgbackup-maintenance"
    "borgbackup-retention-plan"
    "borgbackup-capacity"
    "borgbackup-local-dumps"
    "borgbackup-verify"
    "borgbackup-coverage-audit-realm"
    "sinnix-borg-beads-check"
  ];
  # A systemd time span ("76h15m", "90min", "4h30m") in seconds.
  spanSeconds =
    span:
    let
      parts = builtins.filter builtins.isList (builtins.split "([0-9]+)(h|min|m|s)" span);
      unitSeconds = {
        h = 3600;
        min = 60;
        m = 60;
        s = 1;
      };
    in
    assert lib.assertMsg (parts != [ ]) "not a finite time span: ${span}";
    lib.foldl' (
      sum: part: sum + lib.toIntBase10 (lib.head part) * unitSeconds.${lib.last part}
    ) 0 parts;
  # A weekly calendar time "Sun 13:00:00" as seconds since midnight.
  clockSeconds =
    calendar:
    let
      hms = builtins.match ".* ([0-9]+):([0-9]+):([0-9]+)" calendar;
    in
    lib.toIntBase10 (builtins.elemAt hms 0) * 3600 + lib.toIntBase10 (builtins.elemAt hms 1) * 60;
  packageDirectory = ../../pkgs/sinnix-backup/sinnix_backup;
  packageText = lib.concatMapStrings (name: builtins.readFile (packageDirectory + "/${name}")) (
    lib.filter (lib.hasSuffix ".py") (builtins.attrNames (builtins.readDir packageDirectory))
  );
in
assert lib.assertMsg (
  lib.all protectedPathMatches [
    "state"
    "state/tasks"
    "state/tasks/sinex-next"
    defaultBeadsPath
    "${defaultBeadsPath}/embeddeddolt"
    "${defaultBeadsPath}/embeddeddolt/sxnext/.dolt"
    "${defaultBeadsPath}/metadata.json"
    "state/**"
  ]
  && lib.all protectedPathMatches [
    "library"
    "library/model"
    "library/model/control-vector"
    "library/model/**"
  ]
  && !protectedPathMatches "library/model/ollama"
  && !protectedPathMatches "project/sinex/.beads"
) "Realm exclusions must reject the canonical Sinex task store and every ancestor";
{
  perSystem =
    { system, sinnixScriptRegistry, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      testLib = import ../test-lib.nix { inherit inputs lib; };
      inherit (testLib)
        baseTestConfig
        evalTestSpec
        mountTmpfsRoots
        mkRuntimeCheck
        ;

      # evalTestSpec throws when any of these assertions fails, whenever the
      # evaluation is used.
      backupRuntimeEval = evalTestSpec system {
        name = "backup-borg-hook-runtime";
        modules = [
          mountTmpfsRoots
          baseTestConfig
          inputs.sinex.nixosModules.default
          ../../modules/services/sinex/bridge.nix
          (_: {
            networking.hostName = "backup-runtime";
            sinnix.backup.enable = true;
            sinnix.backup.restic.enable = true;
            sinnix.backup.genomeRoot = "/neo-outer-realm/content/genome";
            sinnix.services = {
              "machine-telemetry".enable = true;
              polylogue.enable = true;
              sinex.enable = true;
            };
            sinnix.services.sinex.retainedStores = [ "/var/lib/sinex/retained" ];
            services.sinex = {
              enable = true;
              storeDir = "/var/lib/sinex/daemon/store";
              nats.daemonPasswordFile = "/run/agenix/sinex-nats-daemon";
            };
            sinnix.backup.polylogueStateRoot = "/tmp/sentinel-polylogue-root";
          })
        ];
        assertions =
          config:
          let
            backup = builtins.fromJSON config.environment.etc."sinnix/backup.json".text;
            services = config.systemd.services;
          in
          [
            {
              assertion =
                let
                  unit = config.systemd.services.machine-telemetry-seal;
                in
                !unit.restartIfChanged && unit.serviceConfig.TimeoutStartSec == "infinity";
              message = "Telemetry sealing must not restart on activation, and each sealed file's one structural check must run to completion.";
            }
            {
              assertion =
                backup.jobs.sinex_store_paths == config.sinnix.services.sinex.retainedStores
                &&
                  services.borgbackup-job-sinex-blobs.unitConfig.RequiresMountsFor
                  == config.sinnix.services.sinex.retainedStores;
              message = "The predecessor archive job must cover every retained Sinex store";
            }
            {
              assertion =
                let
                  inherit (config.sinnix.backup.restic) root;
                in
                config.services.sinex.backup.repository == "${root}/sinex"
                && config.services.sinex.backup.keysRepository == "${root}/sinex-keys"
                && config.services.sinex.backup.passwordFile == config.sinnix.secrets.paths.restic-password
                && config.services.sinex.backup.resticPackage.outPath == config._module.args.pkgs.restic.outPath
                && config.systemd.timers.sinex-backup.timerConfig.Persistent
                && !(builtins.elem "sinex-backup.service" backup.nightly.archive_units)
                && !(backup.repositories ? sinex-core)
                && builtins.elem "a+ /realm - - - - u:sinex:--x,m::--x" config.systemd.tmpfiles.rules
                && builtins.elem {
                  path = "${root}/sinex-keys";
                  user = "sinex";
                  group = "sinex";
                } config.sinnix.backup.restic.repositoryDirectories
                && lib.all (name: builtins.elem "restic-layout.service" services.${name}.requires) [
                  "sinex-backup"
                  "sinex-backup-init"
                  "sinex-backup-restore-check"
                ]
                && !(lib.any (lib.hasInfix root) config.systemd.tmpfiles.rules);
              message = "Sinex's backup pair goes to its restic repositories on its own timer, outside the Borg sequence, with the host's restic; restic-layout, not tmpfiles, creates the repositories under the operator-owned Realm root.";
            }
            {
              # Each backup unit runs one sinnix-backup command; the capacity
              # job runs its own packaged script.
              assertion = lib.all (
                name:
                let
                  service = services.${name};
                in
                service.script == ""
                && (
                  name == "borgbackup-capacity" || lib.hasInfix "/bin/sinnix-backup " service.serviceConfig.ExecStart
                )
              ) backupJobNames;
              message = "Every backup unit must run a sinnix-backup command from ExecStart, with no inline script";
            }
            {
              # A capture lane's path and the file its unit writes must be the
              # same, or the health sweep watches a file nothing writes. The
              # unit writes paths named in backup.json or its ExecStart, the
              # markers sinnix-backup names in the state directory, and files
              # of the packaged scripts it runs.
              assertion =
                let
                  # builtins.match (behind lib.hasInfix) overflows the stack on
                  # text this long; a literal split does not.
                  contains = needle: text: builtins.length (builtins.split (lib.escapeRegex needle) text) > 1;
                  backupText = config.environment.etc."sinnix/backup.json".text;
                  packagedScriptNames = builtins.attrNames (
                    lib.filterAttrs (_: type: type == "regular") (builtins.readDir ../../scripts)
                  );
                  writerText =
                    name:
                    let
                      execStart = services.${name}.serviceConfig.ExecStart or "";
                      runsBackup = contains "/bin/sinnix-backup " execStart;
                      invoked = lib.filter (
                        scriptName:
                        contains "/bin/${scriptName}" execStart || (runsBackup && contains "\"${scriptName}\"" packageText)
                      ) packagedScriptNames;
                    in
                    backupText
                    + execStart
                    + lib.concatMapStrings (scriptName: builtins.readFile (../../scripts + "/${scriptName}")) invoked;
                  stateMarker =
                    path:
                    let
                      base = baseNameOf path;
                      stem = builtins.head (lib.splitString "." base);
                      kind = lib.removePrefix "${stem}." base;
                    in
                    dirOf path == backup.state_directory
                    && (
                      contains base packageText
                      || ((backup.sources ? ${stem} || contains "\"${stem}\"" packageText) && contains kind packageText)
                    );
                  jobs = lib.filterAttrs (
                    name: surface: lib.hasPrefix "borgbackup-" name && surface.captures != [ ]
                  ) config.sinnix.runtime.units;
                in
                jobs != { }
                && lib.all (
                  name:
                  lib.all (lane: contains lane.path (writerText name) || stateMarker lane.path) jobs.${name}.captures
                ) (lib.attrNames jobs);
              message = "Every Borg job's capture lane must point at a path its unit -- or a packaged script that unit runs -- actually writes";
            }
            {
              # A liveness probe that cannot run is worse than none: the lane
              # reads healthy because nothing contradicts it.
              assertion = lib.all (
                surface:
                lib.all (
                  lane:
                  lane.livenessProbe == null
                  || (lane.livenessProbe.command != "" && lane.livenessProbe.timeoutSeconds > 0)
                ) surface.captures
              ) (lib.attrValues config.sinnix.runtime.units);
              message = "A capture lane's liveness probe must carry a real command and a bounded timeout";
            }
          ];
      };
      customAuthorityEval = evalTestSpec system {
        name = "backup-custom-sinex-task-authority";
        modules = [
          mountTmpfsRoots
          baseTestConfig
          inputs.sinex.nixosModules.default
          (_: {
            networking.hostName = "backup-custom-authority";
            sinnix.backup.recovery = {
              subvolume = "archive/rescued";
              localOnly = [
                "large/image"
                "downloads"
              ];
            };
            sinnix.backup.enable = true;
            sinnix.services = {
              "machine-telemetry".enable = true;
              polylogue.enable = true;
            };
            services.sinex = {
              enable = true;
              storeDir = "/var/lib/sinex/daemon/store";
              nats.daemonPasswordFile = "/run/agenix/sinex-nats-daemon";
            };
            sinnix.backup.polylogueStateRoot = "/tmp/sentinel-polylogue-root";
            sinnix.projects.entries.sinex.taskAuthority = {
              workspace = "/realm/authority/sinex/.beads";
              database = "/realm/authority/sinex/.beads/dolt";
            };
          })
        ];
        assertions = _: [ ];
      };
      headlessBackupEval = evalTestSpec system {
        name = "backup-headless-default";
        modules = [
          mountTmpfsRoots
          baseTestConfig
          inputs.sinex.nixosModules.default
          ({ ... }: {
            networking.hostName = "backup-headless";
            sinnix.machine.isDesktop = false;
          })
        ];
        assertions = _: [ ];
      };
      minimalBackupEval = evalTestSpec system {
        name = "backup-optional-producers";
        modules = [
          mountTmpfsRoots
          baseTestConfig
          inputs.sinex.nixosModules.default
          (_: {
            sinnix.machine.isDesktop = false;
            sinnix.backup.enable = true;
            sinnix.services.machine-telemetry.enable = false;
            sinnix.services.polylogue.enable = false;
          })
        ];
        assertions = _: [ ];
      };
      archiveOffEval = evalTestSpec system {
        name = "backup-archive-off";
        modules = [
          mountTmpfsRoots
          baseTestConfig
          inputs.sinex.nixosModules.default
          ../../modules/services/sinex/bridge.nix
          (_: {
            sinnix.backup.enable = true;
            sinnix.backup.archive.enable = false;
            sinnix.backup.restic.enable = true;
            sinnix.backup.restic.second = {
              volume = "/mnt/other";
              root = "/mnt/other/restic";
              minimumFreeBytes = 500;
            };
            sinnix.backup.polylogueArchive = {
              volume = "/mnt/kingston";
              subvolume = "state/polylogue/archive";
            };
            sinnix.backup.genomeRoot = "/neo-outer-realm/content/genome";
            sinnix.services = {
              "machine-telemetry".enable = true;
              polylogue.enable = true;
              sinex.enable = true;
            };
            sinnix.services.sinex.retainedStores = [ "/var/lib/sinex/retained" ];
            services.sinex = {
              enable = true;
              storeDir = "/var/lib/sinex/daemon/store";
              nats.daemonPasswordFile = "/run/agenix/sinex-nats-daemon";
            };
          })
        ];
        assertions = _: [ ];
      };
      telemetryOnlyEval = evalTestSpec system {
        name = "telemetry-without-backups";
        modules = [
          mountTmpfsRoots
          baseTestConfig
          (_: {
            sinnix.machine.isDesktop = false;
            sinnix.backup.enable = false;
            sinnix.services.machine-telemetry.enable = true;
          })
        ];
        assertions = _: [ ];
      };
      headlessBackupUnits =
        builtins.filter (name: lib.hasInfix "borg" name || lib.hasInfix "btrbk" name)
          (
            builtins.attrNames headlessBackupEval.config.systemd.services
            ++ builtins.attrNames headlessBackupEval.config.systemd.timers
          );

      services = backupRuntimeEval.config.systemd.services;
      timers = backupRuntimeEval.config.systemd.timers;
      backup = backupJson backupRuntimeEval;
      runsCommand =
        name: command:
        lib.hasSuffix "/bin/sinnix-backup ${command}" services.${name}.serviceConfig.ExecStart;

      backupBorgHookRuntime =
        assert lib.assertMsg (
          let
            inherit (backupRuntimeEval.config.sinnix) paths runtime;
            rebuild = lib.removePrefix "${paths.realmRoot}/" "${runtime.inventory.polylogue.archiveRoot}/index-rebuild";
            coverage = backup.sources.realm.coverage;
          in
          builtins.elem rebuild coverage.noncanonical
          && builtins.elem "run/borgbackup-snapshot-inputs/realm/${rebuild}" coverage.borg_excludes
        ) "Realm backups must omit Polylogue's rebuild work files";
        assert lib.assertMsg
          (
            let
              inherit (backup.jobs) polylogue;
            in
            polylogue.state_root == "/tmp/sentinel-polylogue-root"
            && lib.all (name: builtins.elem name polylogue.state_excludes) [
              "source.db"
              "source.db-wal"
              ".salvage-internals-20261008"
            ]
            && !(lib.any (lib.hasInfix "embeddings.db.retired") polylogue.state_excludes)
            && polylogue.hook_cut_directory == "/realm/state/cache/polylogue-backup-hooks"
            && runsCommand "borgbackup-job-polylogue-state" "polylogue-state"
            && !(timers ? borgbackup-job-polylogue-state)
          )
          "Polylogue state excludes its live databases by name, keeps retired siblings covered, cuts hooks in its private storage, and keeps its deadline inside the nightly coordinator";
        assert lib.assertMsg
          (
            let
              verify = services.borgbackup-verify;
              checkScript = builtins.readFile ../../scripts/sinnix-borg-check;
              audit = services.borgbackup-coverage-audit-realm;
            in
            verify.description == "Borg repository integrity checks with bounded partial passes"
            # The partial checks' budgets fit its deadline, which ends before
            # the 18:00 archive window (btrbk's calendar) starts.
            &&
              lib.foldl' (sum: entry: sum + entry.seconds) 0 backup.jobs.integrity.repositories
              < spanSeconds verify.serviceConfig.TimeoutStartSec
            &&
              clockSeconds timers.borgbackup-verify.timerConfig.OnCalendar
              + spanSeconds verify.serviceConfig.TimeoutStartSec <= 18 * 3600
            && lib.hasInfix "18" timers.btrbk-realm.timerConfig.OnCalendar
            && runsCommand "borgbackup-verify" "check-repositories"
            && lib.foldl' (sum: entry: sum + entry.seconds) 0 backup.jobs.integrity.repositories == 3600
            &&
              lib.take 3 backup.jobs.integrity.repositories == [
                {
                  repository = "persist";
                  seconds = 600;
                }
                {
                  repository = "realm";
                  seconds = 1800;
                }
                {
                  repository = "sinex-blobs";
                  seconds = 600;
                }
              ]
            # Every declared repository, preserved or not, has a weekly pass.
            &&
              lib.sort lib.lessThan (map (entry: entry.repository) backup.jobs.integrity.repositories)
              == lib.sort lib.lessThan (lib.attrNames backup.repositories)
            && lib.hasInfix "MAX_DURATION=1800" checkScript
            && lib.hasInfix "VERIFY_DATA=0" checkScript
            && lib.hasInfix "file:///outer-realm/backup/borg-persist-v1" checkScript
            && lib.hasInfix "file:///outer-realm/backup/borg-realm-v2" checkScript
            && spanSeconds audit.serviceConfig.TimeoutStartSec > 0
            && !(timers ? borgbackup-coverage-audit-realm)
            && runsCommand "borgbackup-coverage-audit-realm" "audit-realm"
            && backup.jobs.audit.sample_bytes == 1073741824
            && backup.jobs.audit.sample_files == 128
          )
          "Weekly Borg verification must keep its CRC budgets and partial-check semantics while ending before the next archive window";
        assert lib.assertMsg (
          spanSeconds services.borgbackup-job-persist.serviceConfig.TimeoutStartSec > 0
        ) "The Persist backlog drain must have a finite per-wake deadline";
        # Hourly archives end before the next hour's run.
        assert lib.assertMsg (lib.all
          (name: spanSeconds services.${name}.serviceConfig.TimeoutStartSec < 3600)
          [
            "borgbackup-job-persist-hourly"
            "borgbackup-job-live-small"
          ]
        ) "An hourly archive's deadline must be shorter than its period";
        # The coordinator runs its children in sequence, so its deadline must
        # hold every child's deadline; otherwise it stops a child that is
        # still within its own budget.
        assert lib.assertMsg (
          let
            coordinator = services.borgbackup-drain-coordinator;
            children = map (lib.removeSuffix ".service") coordinator.unitConfig.PropagatesStopTo;
            childDeadline =
              name:
              let
                start = services.${name}.serviceConfig.TimeoutStartSec or null;
              in
              if start == null || start == "infinity" then 0 else spanSeconds start;
          in
          lib.foldl' (sum: name: sum + childDeadline name) 0 children
          <= spanSeconds coordinator.serviceConfig.TimeoutStartSec
        ) "The nightly coordinator's deadline must hold its children's deadlines in sequence";
        assert lib.assertMsg (
          services.borgbackup-drain-coordinator.unitConfig.PropagatesStopTo == [
            "machine-telemetry-sqlite-backup.service"
            "polylogue-sqlite-backup.service"
            "btrbk-genome.service"
            "btrbk-persist.service"
            "btrbk-realm.service"
            "borgbackup-job-polylogue-state.service"
            "borgbackup-job-sinex-blobs.service"
            "borgbackup-job-realm.service"
            "borgbackup-job-genome.service"
            "borgbackup-job-persist.service"
            "borgbackup-maintenance.service"
            "borgbackup-coverage-audit-realm.service"
            "borgbackup-local-dumps.service"
          ]
          && lib.all (name: !(builtins.hasAttr name timers)) [
            "polylogue-sqlite-backup"
            "borgbackup-job-polylogue-state"
            "borgbackup-job-sinex-blobs"
            "borgbackup-maintenance"
            "borgbackup-local-dumps"
            "borgbackup-job-persist"
            "borgbackup-job-realm"
            "borgbackup-job-genome"
          ]
          && !timers.machine-telemetry-sqlite-backup.enable
          && !(backupRuntimeEval.config.sinnix.runtime.units ? machine-telemetry-sqlite-backup-timer)
          && !(backupRuntimeEval.config.sinnix.runtime.units ? polylogue-sqlite-backup-timer)
          # The coordinator stops only the resumable integrity check for drain work.
          && backup.nightly.verify_unit == "borgbackup-verify.service"
          && runsCommand "borgbackup-drain-coordinator" "nightly"
          && timers.borgbackup-drain-coordinator.timerConfig.OnCalendar == "*-*-* 03:05:00"
          && timers.borgbackup-drain-coordinator.timerConfig.OnBootSec == "45min"
          && timers.btrbk-realm.timerConfig.OnCalendar == "*-*-* 00,06,12,18:00:00"
          &&
            lib.count (
              pattern: pattern == "run/borgbackup-snapshot-inputs/realm/state/cache"
            ) backup.sources.realm.coverage.borg_excludes == 1
        ) "Six-hour acquisition and bounded lossless archival must have separate schedules";
        assert lib.assertMsg (
          let
            children =
              minimalBackupEval.config.systemd.services.borgbackup-drain-coordinator.unitConfig.PropagatesStopTo;
          in
          lib.all (name: !(builtins.elem name children)) [
            "polylogue-sqlite-backup.service"
            "borgbackup-job-polylogue-state.service"
            "machine-telemetry-sqlite-backup.service"
            "borgbackup-job-sinex-blobs.service"
            "borgbackup-job-genome.service"
          ]
          && telemetryOnlyEval.config.systemd.timers.machine-telemetry-sqlite-backup.enable
          && telemetryOnlyEval.config.sinnix.runtime.units ? machine-telemetry-sqlite-backup-timer
        ) "Optional or disabled producer jobs must not become dangling coordinator calls";
        assert lib.assertMsg
          (
            let
              inherit (archiveOffEval) config;
              enabledTimers = lib.attrNames (lib.filterAttrs (_: timer: timer.enable) config.systemd.timers);
              monitorsArchive =
                host:
                lib.any (mount: mount.path == host.sinnix.paths.outerRealm) host.sinnix.runtime.inventory.mounts;
              # Repository upkeep pauses with the archives; copy and
              # restore-check lanes stay, since a paused series leaves its
              # datasets without a current second copy.
              upkeepSurfaces = lib.getAttrs [
                "borgbackup-verify"
                "borgbackup-maintenance"
                "borgbackup-capacity"
              ] config.sinnix.runtime.units;
              laneNames = lib.concatMap (surface: map (lane: lane.name) surface.captures) (
                lib.attrValues config.sinnix.runtime.units
              );
            in
            !(lib.any (name: lib.hasInfix "borg" name) enabledTimers)
            # restic backups do not belong to the paused Borg sequence.
            && lib.all (name: builtins.elem name enabledTimers) [
              "sinex-backup"
              "polylogue-restic-backup"
              "polylogue-restic-restore-check"
              "polylogue-restic-second-backup"
              "polylogue-restic-second-restore-check"
            ]
            # The second repository reads the same cuts, notifies like the
            # first, and its missing drive does not stop the first.
            && (
              let
                inherit (config.systemd) services;
                second = services.polylogue-restic-second-backup;
                serialized =
                  service:
                  lib.hasInfix "/bin/flock --no-fork --exclusive /run/sinnix-polylogue-transfer.lock " (
                    toString service.serviceConfig.ExecStart
                  );
                onOther = lib.any (lib.hasPrefix "/mnt/other");
              in
              second.environment.RESTIC_REPOSITORY == "/mnt/other/restic/polylogue"
              && second.environment.MINIMUM_FREE_BYTES == "500"
              && serialized second
              && serialized services.polylogue-restic-restore-check
              && serialized services.polylogue-restic-second-restore-check
              && !(serialized services.polylogue-restic-backup)
              &&
                lib.all
                  (
                    service:
                    service.environment.RESTORE_SCRATCH == "/var/cache/polylogue-restic-verify"
                    && service.serviceConfig.CacheDirectoryMode == "0700"
                    && builtins.elem "/var/cache 150M" service.serviceConfig.IOWriteBandwidthMax
                  )
                  [
                    services.polylogue-restic-restore-check
                    services.polylogue-restic-second-restore-check
                  ]
              && !onOther services.polylogue-restic-restore-check.unitConfig.RequiresMountsFor
              &&
                second.environment.SNAPSHOT_DIRECTORY
                == services.polylogue-restic-backup.environment.SNAPSHOT_DIRECTORY
              && builtins.elem "/mnt/other 150M" second.serviceConfig.IOWriteBandwidthMax
              && config.sinnix.runtime.units.polylogue-restic-second-backup.notifyOnFailure
              && onOther second.unitConfig.RequiresMountsFor
              && !onOther services.polylogue-restic-backup.unitConfig.RequiresMountsFor
              && !onOther services.restic-layout.unitConfig.RequiresMountsFor
              && !onOther (map (d: d.path) config.sinnix.backup.restic.repositoryDirectories)
            )
            &&
              config.systemd.services.polylogue-restic-backup.environment.SNAPSHOT_DIRECTORY
              == "/mnt/kingston/.btrfs/polylogue-archive"
            # The development group's cut, including its boot catch-up,
            # starts the Polylogue backup, so a catch-up backup cannot run
            # only against the previous cut.
            &&
              config.systemd.services.btrbk-development.unitConfig.OnSuccess == [
                "polylogue-restic-backup.service"
              ]
            && config.systemd.timers.btrbk-development.timerConfig.Persistent
            && builtins.elem "btrbk-development.service" config.systemd.services.polylogue-restic-backup.after
            && monitorsArchive backupRuntimeEval.config
            && !monitorsArchive config
            &&
              lib.all
                (
                  group:
                  config.systemd.timers."btrbk-${group}".enable
                  && config.systemd.timers."btrbk-${group}".timerConfig.OnCalendar == "*-*-* 00,06,12,18:00:00"
                )
                [
                  "realm"
                  "persist"
                  "development"
                ]
            && lib.all (name: config.systemd.services ? ${name}) backupJobNames
            && lib.all (surface: surface.captures == [ ]) (lib.attrValues upkeepSurfaces)
            && lib.all (lane: builtins.elem lane laneNames) [
              "borg-realm-archive"
              "borg-persist-archive"
              "borg-beads-check"
              "custody-realm-sampled-restore"
            ]
            && lib.all (group: config.sinnix.runtime.units ? "btrbk-${group}") [
              "realm"
              "persist"
              "development"
            ]
            # The paused coordinator no longer takes the telemetry dump, so
            # its own daily timer and freshness observation return.
            && config.systemd.timers.machine-telemetry-sqlite-backup.enable
            && config.sinnix.runtime.units ? machine-telemetry-sqlite-backup-timer
            && lib.any (
              capture: capture.name == "telemetry-daily-dump"
            ) config.sinnix.runtime.units.machine-telemetry-sqlite-backup.captures
          )
          "With archive backups off, backup jobs stay defined with no archival timer or upkeep lane; copy and restore-check lanes stay. Btrbk keeps its schedule";
        assert lib.assertMsg
          (
            let
              units = backupRuntimeEval.config.sinnix.runtime.units;
              probe = name: (builtins.head units.${name}.captures).livenessProbe.command;
              rules = backupRuntimeEval.config.systemd.tmpfiles.rules;
            in
            spanSeconds services.borgbackup-job-sinex-blobs.serviceConfig.TimeoutStartSec > 0
            && lib.hasSuffix "/bin/sinnix-backup freshness realm" (probe "borgbackup-job-realm")
            && lib.hasSuffix "/bin/sinnix-backup freshness persist" (probe "borgbackup-job-persist")
            && backup.jobs.freshness_seconds == 108000
            && lib.hasSuffix "/bin/sinnix-backup acquisition-freshness" (probe "borgbackup-job-genome")
            && lib.hasSuffix "/bin/sinnix-backup audit-status" (probe "borgbackup-coverage-audit-realm")
            && lib.hasSuffix "/bin/sinnix-backup integrity-status" (probe "borgbackup-verify")
            && backup.jobs.genome.source == "/neo-outer-realm/content/genome"
            && backup.jobs.genome.max_observation_age_seconds == 64800
            && backup.jobs.genome.producer_unit == "btrbk-genome.service"
            && runsCommand "btrbk-genome" "take-snapshots genome"
            && runsCommand "btrbk-realm" "take-snapshots realm"
            # Each filesystem group needs only its own volumes, so an absent
            # genome disk cannot stop the SSDs' snapshots or retention.
            && services.btrbk-genome.unitConfig.RequiresMountsFor == [ "/neo-outer-realm/content/genome" ]
            &&
              lib.all
                (
                  group:
                  !(lib.any (lib.hasPrefix "/neo-outer-realm") services."btrbk-${group}".unitConfig.RequiresMountsFor)
                  && timers."btrbk-${group}".timerConfig.Persistent
                )
                [
                  "realm"
                  "persist"
                ]
            && (builtins.head units.btrbk-genome.captures).name == "genome-acquisition-inventory"
            && builtins.elem "d /persist/root/.cache/borg-drain 0750 root users -" rules
            &&
              lib.all
                (
                  name:
                  builtins.elem "d /persist/root/.cache/borg-drain/${name}.latest-archived.by-snapshot 0750 root users -" rules
                )
                [
                  "realm"
                  "persist"
                  "genome"
                ]
            && builtins.elem "d /realm/state/cache/borg 0700 root root -" rules
          )
          "Operator probes must read receipts with nightly/change-aware budgets while credentials stay private";
        assert lib.assertMsg (
          let
            policy = backupJson customAuthorityEval;
            source = policy.sources.recovery;
            btrbk = customAuthorityEval.config.environment.etc."btrbk/btrbk.conf".text;
            retention = lib.findFirst (
              repo: repo.repository == "realm"
            ) null policy.jobs.maintenance.repositories;
          in
          builtins.elem "recovery" policy.acquisitions.realm
          && policy.jobs.nested_boundaries.realm.covered ? "archive/rescued"
          && lib.hasInfix "subvolume archive/rescued" btrbk
          && lib.hasInfix "group recovery snapshots-realm" btrbk
          && source.repository == "realm"
          &&
            source.coverage.borg_excludes == [
              "run/borgbackup-snapshot-inputs/recovery/large/image"
              "run/borgbackup-snapshot-inputs/recovery/downloads"
            ]
          && policy.custody.datasets.recovery.root == "/realm/archive/rescued"
          && builtins.elem "recovery" policy.nightly.drain_sources
          && builtins.elem "recovery-*" retention.active
        ) "A nested recovery cut must be acquired, archived and retained with scoped exclusions";
        assert lib.assertMsg
          (builtins.elem "borgbackup-drain-coordinator.service" services.sinnix-borg-beads-check.after)
          "Simultaneous timer catch-up must let the coordinator create the first task archive before the drill";
        assert lib.assertMsg (
          let
            stores = (backupJson customAuthorityEval).jobs.beads.stores;
          in
          lib.any (store: store.path == "authority/sinex/.beads") stores
        ) "The Beads restore check must follow a configured task authority outside state/tasks";
        assert lib.assertMsg (
          let
            units = evaluated: builtins.attrNames evaluated.config.sinnix.runtime.units;
            backupUnits = units backupRuntimeEval;
            telemetryUnits = units telemetryOnlyEval;
          in
          builtins.elem "machine-telemetry-sqlite-backup" backupUnits
          && !(builtins.elem "machine-telemetry-sqlite-backup-timer" backupUnits)
          && builtins.elem "machine-telemetry-sqlite-backup-timer" telemetryUnits
        ) "The backup runtime must replace the standalone telemetry backup timer with its producer unit";
        mkRuntimeCheck system {
          name = "backup-borg-hook-runtime-check";
          nativeBuildInputs = [
            pkgs.acl
            pkgs.bash
            pkgs.borgbackup
            pkgs.coreutils
            pkgs.findutils
            pkgs.gnugrep
            pkgs.python3
            pkgs.jq
            pkgs.util-linux
          ];
          script = ''
            ${pkgs.python3}/bin/python3 ${./backup_capacity.py} ${../../scripts/sinnix-backup-capacity}
            ${pkgs.python3}/bin/python3 ${./backup_native_restore_test.py} ${./backup_native_restore.py}
            ${pkgs.python3}/bin/python3 ${./borg-check-arguments.py} ${../../scripts/sinnix-borg-check}
          '';
        };

      # The freshness/liveness questions the retired borgbackup-status script
      # asked are capture lanes and livenessProbes on the surfaces that own
      # the marker files (see modules/backup.nix). The backupRuntimeEval
      # assertions check them -- each lane must point at a path its own unit
      # writes, and each probe must be runnable. This derivation forces that
      # evaluation and publishes the lanes it checked.
      borgHealthLanesJson = builtins.toJSON {
        inherit (backupRuntimeEval.config.sinnix.runtime.units)
          borgbackup-job-persist
          borgbackup-job-realm
          borgbackup-job-sinex-blobs
          borgbackup-job-polylogue-state
          borgbackup-verify
          ;
        allSurfaceNames = builtins.attrNames backupRuntimeEval.config.sinnix.runtime.units;
      };

      borgHealthLanesRuntime = pkgs.runCommand "backup-health-lanes-check" { } ''
        cat > "$out" <<'EOF_LANES'
        ${borgHealthLanesJson}
        EOF_LANES
      '';
      # The evaluated policy file of the fixture host above. Package tests
      # relocate its absolute paths into a scratch tree, so they run against
      # the schema and values production reads.
      backupFixtureConfig =
        pkgs.writeText "backup-fixture-config.json"
          backupRuntimeEval.config.environment.etc."sinnix/backup.json".text;
      backupTestInputs = [
        (pkgs.python3.withPackages (ps: [
          ps.pytest
          sinnixScriptRegistry.packageSet.sinnix-backup
        ]))
        pkgs.acl
        pkgs.bash
        pkgs.borgbackup
        pkgs.coreutils
        pkgs.sqlite
        pkgs.util-linux
        sinnixScriptRegistry.packageSet.sinnix-borg-check
        sinnixScriptRegistry.packageSet.sinnix-borg-expire
        sinnixScriptRegistry.packageSet.sinnix-borg-prune-dumps
      ];
      backupUnitSuite =
        assert backup.sources.genome.files_cache_suffix == "genome";
        assert backup.sources.realm.files_cache_suffix == null;
        pkgs.runCommand "sinnix-backup-unit-suite"
          {
            nativeBuildInputs = backupTestInputs;
            SINNIX_BACKUP_FIXTURE_CONFIG = backupFixtureConfig;
            TZ = "UTC";
          }
          ''
            cp -r ${../../pkgs/sinnix-backup/tests} tests
            chmod -R u+w tests
            python3 -m pytest -q -rs --durations=15 -m "not filesystem_metadata" tests
            touch "$out"
          '';
      # The Polylogue job's script against real restic and real btrfs cuts of
      # a fixture archive: a first snapshot, a repeated cut skipped, a second
      # cut that reads only what changed, the restore check comparing the
      # newest snapshot with its cut, stalled cuts failing the job, and two
      # pending cuts backed up in order.
      resticPolylogue = pkgs.testers.runNixOSTest {
        name = "sinnix-backup-restic-polylogue";
        nodes.machine = {
          virtualisation.memorySize = 2048;
          virtualisation.emptyDiskImages = [ 512 ];
          environment.systemPackages = [
            sinnixScriptRegistry.packageSet.polylogue-restic-backup
            pkgs.btrfs-progs
            pkgs.jq
            pkgs.restic
            inputs.polylogue-rewrite.packages.${system}.polylogue
          ];
          environment.etc."restic-fixture/password".text = "fixture-password";
        };
        testScript = ''
          import json
          machine.start()
          machine.wait_for_unit("multi-user.target")
          machine.succeed(
              "mkfs.btrfs -q /dev/vdb && mkdir -p /mnt/k && mount /dev/vdb /mnt/k",
              "btrfs subvolume create /mnt/k/archive",
              "mkdir -p /mnt/k/.btrfs/polylogue-archive /backup /scratch /run/credentials",
              "cp /etc/restic-fixture/password /run/credentials/restic-password",
              "TZ=Europe/Paris XDG_RUNTIME_DIR=/run HOME=/root polylogue --archive /mnt/k daemon --until-idle --no-sources",
              "head -c 3000000 /dev/urandom > /mnt/k/archive/one",
              "head -c 5000000 /dev/urandom > /mnt/k/archive/two",
              "echo shared-memory-index > /mnt/k/archive/index.db-shm",
          )

          env = (
              "env CREDENTIALS_DIRECTORY=/run/credentials RUNTIME_DIRECTORY=/run/job TZ=UTC "
              "POLYLOGUE=/run/current-system/sw/bin/polylogue HOME=/root XDG_RUNTIME_DIR=/run "
              "RESTIC_REPOSITORY=/backup/polylogue ARCHIVE_ROOT=/mnt/k/archive "
              "SNAPSHOT_DIRECTORY=/mnt/k/.btrfs/polylogue-archive RECEIPT_DIRECTORY=/backup "
              "RESTORE_SCRATCH=/scratch MAX_CUT_AGE_SECONDS=46800 MINIMUM_FREE_BYTES=0 "
          )
          def job(command):
              machine.succeed("rm -rf /run/job && mkdir -m 0700 /run/job")
              return machine.succeed(env + "polylogue-restic-backup " + command)
          def cut(name):
              machine.succeed(f"btrfs subvolume snapshot -r /mnt/k/archive /mnt/k/.btrfs/polylogue-archive/polylogue-archive.{name}")

          machine.succeed("RESTIC_PASSWORD_FILE=/etc/restic-fixture/password restic --repo=/backup/polylogue init")
          cut("20260101T000000+0000")
          first = json.loads(job("snapshot"))
          assert first["verification"] == "structure", first
          assert first["cut"] == "polylogue-archive.20260101T000000+0000" and first["parent"] is None, first
          assert first["files_new"] >= 7 and first["snapshots"] == 1, first

          job("snapshot")
          assert json.loads(machine.succeed("cat /backup/polylogue-backup.json"))["snapshot"] == first["snapshot"]

          machine.succeed("head -c 1000000 /dev/urandom >> /mnt/k/archive/two")
          cut("20260101T060000+0000")
          second = json.loads(job("snapshot"))
          assert second["parent"] == first["snapshot"] and second["snapshots"] == 2, second
          assert second["files_unmodified"] == first["files_new"] - 1 and second["files_changed"] == 1, second

          old = env.replace("POLYLOGUE=/run/current-system/sw/bin/polylogue", "POLYLOGUE=/no-such-release")
          assert "requires Polylogue" in machine.fail(old + "polylogue-restic-backup restore-check 2>&1")
          # A nearly full scratch volume must fail before extracting.
          machine.succeed("mkdir /small && mount -t tmpfs -o size=1M tmpfs /small")
          # Leave space for the snapshot listing, but less than the cut.
          tiny = env.replace("RESTORE_SCRATCH=/scratch", "RESTORE_SCRATCH=/small")
          assert "available in restore scratch" in machine.fail(tiny + "polylogue-restic-backup restore-check 2>&1")
          machine.succeed("umount /small")
          check = json.loads(job("restore-check"))
          assert check["result"] == "ok" and check["snapshot"] == second["snapshot"], check
          assert len(check["commit_numbers"]) == 4, check
          assert check["files"] == first["files_new"], check
          machine.succeed("test -z \"$(ls -A /scratch)\"")

          # The archive changed after a newest cut older than the limit: the
          # cuts stopped, and the job fails rather than finding nothing to do.
          machine.succeed("head -c 1000 /dev/urandom >> /mnt/k/archive/one && sync")
          machine.succeed("rm -rf /run/job && mkdir -m 0700 /run/job")
          machine.fail(env.replace("MAX_CUT_AGE_SECONDS=46800", "MAX_CUT_AGE_SECONDS=0") + "polylogue-restic-backup snapshot")

          # A drive that must keep room for others is not filled up.
          cut("20260101T090000+0000")
          full = env.replace("MINIMUM_FREE_BYTES=0", f"MINIMUM_FREE_BYTES={10**15}")
          assert "must stay free" in machine.fail(full + "polylogue-restic-backup snapshot 2>&1")
          machine.succeed("btrfs subvolume delete /mnt/k/.btrfs/polylogue-archive/polylogue-archive.20260101T090000+0000")

          # Two cuts taken since the last backup are both backed up, oldest first.
          cut("20260101T120000+0000")
          machine.succeed("head -c 1000 /dev/urandom >> /mnt/k/archive/two")
          cut("20260101T180000+0000")
          # Failure after creating the first snapshot leaves the old receipt
          # intact. Retrying replaces the unverified snapshot before checking both.
          newest = "/mnt/k/.btrfs/polylogue-archive/polylogue-archive.20260101T180000+0000"
          machine.succeed(f"btrfs property set -ts {newest} ro false")
          assert "not a read-only snapshot" in machine.fail(env + "polylogue-restic-backup snapshot 2>&1")
          assert json.loads(machine.succeed("cat /backup/polylogue-backup.json")) == second
          machine.succeed(f"btrfs property set -ts {newest} ro true")
          batch = json.loads(job("snapshot"))
          snapshots = json.loads(machine.succeed(
              "RESTIC_PASSWORD_FILE=/etc/restic-fixture/password restic --repo=/backup/polylogue snapshots --json"
          ))
          cuts = [tag for s in sorted(snapshots, key=lambda s: s["time"]) for tag in s["tags"]]
          assert cuts == [f"cut:polylogue-archive.20260101T{h}0000+0000" for h in ["00", "06", "12", "18"]], cuts
          last = json.loads(machine.succeed("cat /backup/polylogue-backup.json"))
          prior, = [s for s in snapshots if "cut:polylogue-archive.20260101T120000+0000" in s["tags"]]
          assert last == batch and last["parent"] == prior["id"] and prior["parent"] == second["snapshot"]
          assert last["cut"] == "polylogue-archive.20260101T180000+0000" and last["snapshots"] == 4, last

          def raw_snapshot(name):
              # A snapshot written without the job's structural check: what an
              # interrupted run or restic's partial-snapshot exit 3 leaves.
              machine.succeed(
                  f"cd /mnt/k/.btrfs/polylogue-archive/polylogue-archive.{name} && "
                  "RESTIC_PASSWORD_FILE=/etc/restic-fixture/password "
                  f"restic --repo=/backup/polylogue backup --quiet --tag=cut:polylogue-archive.{name} ."
              )
          def carrying(name):
              return [s for s in json.loads(machine.succeed(
                  "RESTIC_PASSWORD_FILE=/etc/restic-fixture/password restic --repo=/backup/polylogue snapshots --json"
              )) if f"cut:polylogue-archive.{name}" in s["tags"]]

          # An unverified snapshot does not mark its cut backed up: the next
          # run replaces it with a verified one.
          cut("20260102T000000+0000")
          raw_snapshot("20260102T000000+0000")
          adopted = json.loads(job("snapshot"))
          assert adopted["cut"] == "polylogue-archive.20260102T000000+0000", adopted
          assert [s["id"] for s in carrying("20260102T000000+0000")] == [adopted["snapshot"]], adopted

          # The restore check reads the newest verified snapshot, not a newer
          # unverified one.
          cut("20260102T060000+0000")
          raw_snapshot("20260102T060000+0000")
          check = json.loads(job("restore-check"))
          assert check["snapshot"] == adopted["snapshot"], check
          job("snapshot")

          # A snapshot whose cut is gone cannot be compared, and says so.
          machine.succeed("btrfs subvolume delete /mnt/k/.btrfs/polylogue-archive/polylogue-archive.20260102T060000+0000")
          machine.fail(env + "polylogue-restic-backup restore-check")

          # Equal file hashes cannot certify a cut that already lost a file.
          machine.succeed("rm /mnt/k/archive/authored.db")
          cut("20260102T120000+0000")
          job("snapshot")
          machine.fail(env + "polylogue-restic-backup restore-check")
          machine.succeed("test -z \"$(ls -A /scratch)\"")
        '';
      };
      # Nix filters extended-attribute syscalls in the builder. The guest
      # tests Borg against real xattrs and ACLs without changing that policy.
      backupSuite = pkgs.testers.runNixOSTest {
        name = "sinnix-backup-suite";
        nodes.machine = {
          virtualisation.memorySize = 2048;
          virtualisation.cores = 2;
          users.users.backup-fixture.isNormalUser = true;
          environment.systemPackages = backupTestInputs;
          time.timeZone = "UTC";
        };
        testScript = ''
          machine.start()
          machine.wait_for_unit("multi-user.target")
          print(machine.succeed(
              "runuser -l backup-fixture -c "
              "'cp -r ${../../pkgs/sinnix-backup/tests} tests && chmod -R u+w tests && "
              "SINNIX_BACKUP_FIXTURE_CONFIG=${backupFixtureConfig} "
              "python3 -m pytest -q -rs --durations=15 -m filesystem_metadata tests'"
          ))
        '';
      };
    in
    {
      checks = {
        backup-unit-suite = backupUnitSuite;
        backup-suite = backupSuite // {
          fixtureConfig = backupFixtureConfig;
        };
        backup-borg-hook-runtime = backupBorgHookRuntime;
        backup-restic-polylogue = resticPolylogue;
        backup-health-lanes-runtime = borgHealthLanesRuntime;
        backup-headless-default =
          assert headlessBackupUnits == [ ];
          pkgs.runCommand "backup-headless-default-check" { } ''
            touch "$out"
          '';
      };
    };
}
