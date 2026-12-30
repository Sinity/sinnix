# Every backup unit and timer. Each runs one `sinnix-backup` command, which
# reads /etc/sinnix/backup.json; modules/backup.nix builds it.
{
  lib,
  pkgs,
  config,
  scriptPkgs,
  backupConfig,
  borgRepoRoot,
  genomeRoot,
  archiveEnable,
  genomeSnapshots,
  polylogueArchive,
  polylogueArchiveSnapshots,
  sinexStateSnapshots,
  extraLabels,
  developmentLabels,
  developmentVolume,
  dumpUnits,
  archiveUnits,
  finalUnits,
  allAcquisitionGroups,
}:
let
  sinnixBackup = command: "${scriptPkgs.sinnix-backup}/bin/sinnix-backup ${command}";
  outerRealmMountUnit = "outer\\x2drealm.mount";
  # Ordered after, and requiring, these mounts and the backup disk.
  onBackupDisk =
    mounts:
    let
      units = mounts ++ [ outerRealmMountUnit ];
    in
    {
      after = units;
      requires = units;
    };
  timeouts = start: {
    TimeoutStartSec = start;
    TimeoutStopSec = "15s";
  };
  repositoryBandwidth = map (mount: "${mount} 150M") (
    with config.sinnix.paths;
    [
      outerRealm
      realmRoot
    ]
  );
  calendar = onCalendar: persistent: { inherit onCalendar persistent; };
  stateDirectory = backupConfig.state_directory;
  repositoryPath = name: backupConfig.repositories.${name}.path;
  inherit (backupConfig.jobs) polylogue;
  hourlyCacheDirectory = backupConfig.hourly_cache_directory;
  persistBind = backupConfig.sources.persist.bind_path;
  realmBind = backupConfig.sources.realm.bind_path;
  sinexStorePaths = backupConfig.jobs.sinex_store_paths;

  # Activation never restarts a job: a switch mid-run would abandon a bind
  # mount and a held Borg lock.
  # With archive backups off, only btrbk (snapshots and their deletion by
  # count) keeps its timer; every other timer is disabled, so its job starts
  # only by hand. The switch is a disabled timer rather than a missing one:
  # the attribute set's shape cannot depend on config here.
  mkBackupJob =
    name:
    { description, ... }@job:
    lib.mkMerge [
      (lib.sinnix.mkScheduledJob
        {
          inherit description;
          unitName = name;
          surface = config.sinnix.runtime.units.${name};
        }
        (
          lib.removeAttrs job [ "description" ]
          // {
            unit = {
              restartIfChanged = false;
            }
            // (job.unit or { });
            serviceConfig = job.serviceConfig or { };
          }
        )
      )
      (lib.optionalAttrs (job ? timer && !lib.hasPrefix "btrbk-" name) {
        systemd.timers.${name}.enable = lib.mkIf (!archiveEnable) false;
      })
    ];

  maintenanceJob = {
    description = "Prune and compact Borg backup repositories";
    unit = onBackupDisk [ ];
    serviceConfig = timeouts "8h";
    execStart = sinnixBackup "maintain";
  };
in
[
  {
    system.activationScripts.borgRepositoryDirectories.text = ''
      ${pkgs.coreutils}/bin/install -d -m 0750 -o root -g users ${borgRepoRoot}
      ${pkgs.coreutils}/bin/install -d -m 0700 -o root -g root ${repositoryPath "persist"}
      ${pkgs.coreutils}/bin/install -d -m 0700 -o root -g root ${repositoryPath "realm"}
      ${pkgs.coreutils}/bin/install -d -m 0700 -o root -g root ${repositoryPath "sinex-blobs"}
      ${pkgs.coreutils}/bin/install -d -m 0700 -o root -g root ${repositoryPath "polylogue-state"}
    '';

    # The Borg cache survives reboots, so archives stay incremental.
    systemd.tmpfiles.rules = lib.mkAfter (
      [
        "d ${backupConfig.sources.realm.snapshot_directory} 0750 root users -"
        # The operator-run Polylogue dump job cannot create this under root's db-dumps.
        "d ${polylogue.dump_root} 0700 sinity users -"
        "d ${backupConfig.sources.persist.snapshot_directory} 0750 root users -"
        "d ${builtins.dirOf persistBind} 0700 root root -"
        "d ${persistBind} 0700 root root -"
        "d ${realmBind} 0700 root root -"
        "d ${borgRepoRoot} 0750 root users -"
        "d ${backupConfig.cache_directory} 0700 root root -"
        "d ${stateDirectory} 0750 root users -"
        # Exact record directories, created before the operator's probes run.
        "d ${stateDirectory}/realm.latest-archived.by-snapshot 0750 root users -"
        "d ${backupConfig.custody.directory} 0750 root users -"
        "d ${stateDirectory}/persist.latest-archived.by-snapshot 0750 root users -"
        "d ${stateDirectory}/genome.latest-archived.by-snapshot 0750 root users -"
        "f ${backupConfig.lock_path} 0600 root root -"
      ]
      ++ lib.concatMap (label: [
        "d ${backupConfig.sources.${label}.snapshot_directory} 0750 root users -"
        "d ${backupConfig.sources.${label}.bind_path} 0700 root root -"
        "d ${stateDirectory}/${label}.latest-archived.by-snapshot 0750 root users -"
      ]) extraLabels
    );
  }

  # One snapshot unit per filesystem group (modules/backup.nix), each
  # requiring only its own volumes. The timers are persistent: a cut missed
  # while the machine was off is taken at boot, and the Polylogue restic
  # backup follows the development group's cut.
  (lib.mkMerge (
    lib.mapAttrsToList (
      group:
      { sources, volumes }:
      let
        has = label: builtins.elem label sources;
      in
      lib.mkIf (sources != [ ]) (
        mkBackupJob "btrbk-${group}" {
          description = "btrbk snapshots of the ${group} filesystem";
          unit.unitConfig.RequiresMountsFor = volumes;
          execStart = sinnixBackup "take-snapshots ${group}";
          serviceConfig = {
            TimeoutStopSec = "15s";
            ExecStartPre =
              lib.optional (has "genome") "${pkgs.coreutils}/bin/install -d -m 0750 ${genomeSnapshots}"
              ++ lib.optional (has "polylogue-archive") "${pkgs.coreutils}/bin/install -d -m 0750 ${polylogueArchiveSnapshots}"
              # Sinex's cuts hold its keys and tokens: root only.
              ++ lib.optional (has "sinex") "${pkgs.coreutils}/bin/install -d -m 0700 -o root -g root ${sinexStateSnapshots}"
              ++ map (
                label:
                "${pkgs.coreutils}/bin/install -d -m 0750 -o root -g users ${
                  lib.escapeShellArg backupConfig.sources.${label}.snapshot_directory
                }"
              ) (lib.filter has extraLabels);
          };
          # One restore point per drain window.
          timer = calendar "*-*-* 00,06,12,18:00:00" true;
        }
      )
    ) allAcquisitionGroups
  ))
  (mkBackupJob "borgbackup-job-persist" {
    description = "Drain /persist btrbk snapshots into Borg";
    unit = onBackupDisk [ "persist.mount" ];
    # A timeout keeps unarchived snapshots; the next wake resumes the queue.
    serviceConfig = timeouts "4h";
    execStart = sinnixBackup "drain persist";
  })
  (mkBackupJob "borgbackup-job-realm" {
    description = "Drain Realm and development snapshots into Borg";
    unit = onBackupDisk [ "realm.mount" ] // {
      unitConfig.RequiresMountsFor = lib.optional (developmentLabels != [ ]) developmentVolume;
    };
    serviceConfig = timeouts "24h";
    execStart =
      if extraLabels == [ ] then
        sinnixBackup "drain realm"
      else
        toString (
          pkgs.writeShellScript "archive-realm-and-development" ''
            # A failed source must not prevent the independent cuts from
            # being archived. Put the small task stores before bulk data.
            status=0
            ${lib.concatMapStringsSep "\n" (label: "${sinnixBackup "drain ${label}"} || status=1") (
              lib.optional (builtins.elem "beads-state" extraLabels) "beads-state"
              ++ [ "realm" ]
              ++ lib.remove "beads-state" extraLabels
            )}
            exit "$status"
          ''
        );
  })
  (lib.mkIf (polylogueArchive != null) (
    mkBackupJob "borgbackup-job-polylogue-archive" {
      description = "Archive the live Polylogue snapshots into Borg";
      unit = onBackupDisk [ ] // {
        unitConfig.RequiresMountsFor = [ polylogueArchive.volume ];
      };
      serviceConfig = timeouts "4h";
      execStart = sinnixBackup "drain polylogue-archive";
    }
  ))
  (lib.mkIf (genomeRoot != null) (
    mkBackupJob "borgbackup-job-genome" {
      description = "Archive verified genome snapshots from the HDD";
      unit = onBackupDisk [ ] // {
        unitConfig.RequiresMountsFor = [
          genomeRoot
          genomeSnapshots
        ];
      };
      serviceConfig = timeouts "24h" // {
        ExecStartPre = [ "${pkgs.coreutils}/bin/install -d -m 0750 ${genomeSnapshots}" ];
      };
      execStart = sinnixBackup "drain genome";
    }
  ))

  # Holds no Borg lock while a child runs; stopping it stops the children.
  (mkBackupJob "borgbackup-drain-coordinator" {
    description = "Run nightly dumps, snapshot archives and backup maintenance in sequence";
    unit.unitConfig.PropagatesStopTo = map (name: "${name}.service") (
      dumpUnits
      ++ map (group: "btrbk-${group}") (
        lib.attrNames (lib.filterAttrs (_: group: group.sources != [ ]) allAcquisitionGroups)
      )
      ++ archiveUnits
      ++ finalUnits
    );
    # The children's budgets plus the dump and maintenance phases.
    serviceConfig = timeouts "${
      toString (52 + (if genomeRoot == null then 0 else 24) + (if polylogueArchive == null then 0 else 4))
    }h15m";
    execStart = sinnixBackup "nightly";
    # The boot trigger also resumes a night interrupted after the calendar fired.
    timer = calendar "*-*-* 03:05:00" true // {
      onBootSec = "45min";
    };
  })

  # Retained Sinex stores are immutable, so Borg reads them in place.
  (lib.mkIf (sinexStorePaths != [ ]) (
    mkBackupJob "borgbackup-job-sinex-blobs" {
      description = "Back up retained Sinex predecessor stores into Borg";
      unit = onBackupDisk [ "persist.mount" ] // {
        unitConfig.RequiresMountsFor = sinexStorePaths;
      };
      serviceConfig = timeouts "6h";
      execStart = sinnixBackup "sinex-stores";
    }
  ))

  # Consistent dumps of Polylogue's live databases, as the operator.
  (mkBackupJob "polylogue-sqlite-backup" {
    description = "Back up Polylogue SQLite databases";
    unit = {
      after = [ "realm.mount" ];
      requires = [ "realm.mount" ];
      unitConfig.RequiresMountsFor = [
        polylogue.state_root
        polylogue.dump_root
      ];
    };
    user = polylogue.user;
    serviceConfig = {
      Group = "users";
      TimeoutStartSec = "30min";
    };
    execStart = sinnixBackup "polylogue-dumps";
  })

  # Polylogue state except the dumped databases, hooks from a read-only cut.
  (mkBackupJob "borgbackup-job-polylogue-state" {
    description = "Back up Polylogue state (blob CAS and non-live files) into Borg";
    unit = onBackupDisk [ "realm.mount" ] // {
      unitConfig.RequiresMountsFor = [ polylogue.state_root ];
    };
    serviceConfig = timeouts "90min";
    execStart = sinnixBackup "polylogue-state";
  })
  (mkBackupJob "borgbackup-job-persist-hourly" {
    description = "Archive a /persist snapshot into Borg every hour";
    unit = {
      after = [
        "persist.mount"
        "realm.mount"
        outerRealmMountUnit
      ];
      requires = [
        "persist.mount"
        outerRealmMountUnit
      ];
      unitConfig.RequiresMountsFor = [ hourlyCacheDirectory ];
    };
    serviceConfig = timeouts "45min";
    execStart = sinnixBackup "hourly-persist";
    timer = calendar "*-*-* *:17:00" false;
  })
  (mkBackupJob "borgbackup-job-live-small" {
    description = "Archive Polylogue's archive database, Beads and Sinex spools into Borg every hour";
    unit = onBackupDisk [ "realm.mount" ] // {
      unitConfig.RequiresMountsFor = [
        backupConfig.jobs.hourly.tasks_root
        hourlyCacheDirectory
      ];
    };
    serviceConfig = timeouts "45min";
    execStart = sinnixBackup "hourly-live";
    timer = calendar "*-*-* *:47:00" false;
  })
  (mkBackupJob "borgbackup-maintenance" maintenanceJob)
  (mkBackupJob "borgbackup-retention-plan" (
    maintenanceJob
    // {
      description = "Preview Borg retention changes without deleting archives";
      execStart = sinnixBackup "maintain --dry-run";
    }
  ))
  (mkBackupJob "borgbackup-capacity" {
    description = "Record backup capacity and forecast when the destination fills";
    unit = onBackupDisk [ ];
    serviceConfig.TimeoutStartSec = "30min";
    timer = calendar "*-*-* 0/6:45:00" true;
    execStart = "${scriptPkgs.sinnix-backup-capacity}/bin/sinnix-backup-capacity --root ${lib.escapeShellArg (builtins.dirOf (builtins.dirOf (repositoryPath "realm")))} --state ${lib.escapeShellArg "${stateDirectory}/capacity.json"} --compact-marker ${lib.escapeShellArg "${stateDirectory}/compact.last-success"}";
  })

  # Expires local dumps only after their archived copy restores.
  (mkBackupJob "borgbackup-local-dumps" {
    description = "Expire local daily dumps after complete matching Borg restores";
    unit = onBackupDisk [ ];
    serviceConfig.TimeoutStartSec = "2h";
    execStart = sinnixBackup "expire-dumps";
  })
  (mkBackupJob "borgbackup-verify" {
    description = "Borg repository integrity checks with bounded partial passes";
    # Checks, partial checks and overhead end before the 18:00 archive window.
    serviceConfig = timeouts "90min" // {
      # It reads whole repositories and would starve other programs. The
      # mounts are named because drive names can swap at a boot.
      IOReadBandwidthMax = repositoryBandwidth;
      IOWriteBandwidthMax = repositoryBandwidth;
    };
    execStart = sinnixBackup "check-repositories";
    timer = calendar "Sun 13:00:00" false;
  })
  (mkBackupJob "borgbackup-coverage-audit-realm" {
    description = "Compare acknowledged Realm metadata and a bounded content sample";
    unit = onBackupDisk [ "realm.mount" ];
    # A sampled pass takes minutes; the limit frees the pinned snapshot if one hangs.
    serviceConfig = timeouts "2h";
    execStart = sinnixBackup "audit-realm";
  })

  # Not an observed surface, so mkScheduledJob attaches the failure notice.
  (mkBackupJob "sinnix-borg-beads-check" {
    description = "Restore check for every Beads task store";
    # On timer catch-up the first archive may not exist until the
    # coordinator runs. Do not start a whole nightly run for a drill.
    unit = onBackupDisk [ ] // {
      stopIfChanged = false;
      after = [
        outerRealmMountUnit
        "borgbackup-drain-coordinator.service"
      ];
    };
    serviceConfig = {
      PrivateTmp = true;
      # Up to three hours waiting for the Borg lock, then the restores.
      TimeoutStartSec = "4h";
    };
    execStart = sinnixBackup "check-beads-restore";
    # After the nightly run releases the lock, clear of Sunday's check.
    timer = calendar "Thu 12:00:00" true;
  })

  # One file restored from each dataset's newest Borg copy. Reads only
  # archive metadata up to the chosen member and that member's chunks.
  (mkBackupJob "sinnix-backup-custody-sample" {
    description = "Restore one sampled file from each dataset's newest Borg copy";
    # On timer catch-up the first archive may not exist until the
    # coordinator runs. Do not start a whole nightly run for a drill.
    unit = onBackupDisk [ ] // {
      stopIfChanged = false;
      after = [
        outerRealmMountUnit
        "borgbackup-drain-coordinator.service"
      ];
    };
    serviceConfig = {
      PrivateTmp = true;
      TimeoutStartSec = "4h";
    };
    execStart = sinnixBackup "custody-sample";
    timer = calendar "Thu 13:00:00" true;
  })
]
