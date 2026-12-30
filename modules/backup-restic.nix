# restic backups of the data products on a second drive. Both live stores are
# on the Kingston drive; the repositories live on Realm's drive, in a nested
# subvolume that Realm's own snapshots leave out. Sinex's own sinex-backup
# service archives its prepared backup pair (modules/services/sinex/bridge.nix
# points it here); this module backs up Polylogue's archive from its newest
# btrbk cut. Nothing here forgets a snapshot: no recovery point is deleted by
# age, so pruning stays a deliberate act. pkgs.restic is Sinex's restic, with
# the local backend syncing the directories it creates
# (flake/overlay/package/restic.nix). docs/backups.md ("restic") covers what
# is kept where and how to restore.
#
# `second` keeps the archive in a repository on another drive as well, for a
# host whose live archive and first repository share one. It is the same job
# reading the same cuts, not a copy of the first repository, so a fault in one
# repository cannot reach the other.
{
  config,
  helpers,
  inputs,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.sinnix.backup.restic;
  inherit (config.sinnix.paths) realmRoot;
  inherit (config.sinnix.backup) polylogueArchive;
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
  inherit (cfg) second;
  # Each repository with its own units, receipts and schedule.
  first = {
    name = "polylogue-restic";
    where = "restic";
    inherit (cfg) root;
    volume = realmRoot;
    minimumFreeBytes = 0;
    after = [ "btrbk-development.service" ];
    backupTimer = {
      onCalendar = "*-*-* 00,06,12,18:30:00";
      persistent = false;
    };
    # Monthly, an hour after a backup, while its cut is still kept.
    checkTimer = {
      onCalendar = "*-*-08 07:30:00";
      persistent = true;
    };
    backupStale = 30 * 3600;
  };
  other = {
    name = "polylogue-restic-second";
    where = "the second restic repository";
    inherit (second) root volume minimumFreeBytes;
    # Never beside the first copy: both read the same cuts.
    after = [ "polylogue-restic-backup.service" ];
    backupTimer = {
      onCalendar = "*-*-* 13:15:00";
      persistent = true;
    };
    checkTimer = {
      onCalendar = "*-*-01 14:30:00";
      persistent = true;
    };
    backupStale = 54 * 3600;
  };
  repositoryOf = target: "${target.root}/polylogue";
  # Verification does small random SQLite reads. Keep disposable files
  # on the system SSD, outside the repositories and the live archive.
  restoreCache = "polylogue-restic-verify";
  restoreScratch = "/var/cache/${restoreCache}";
  environmentOf = target: {
    RESTIC_REPOSITORY = repositoryOf target;
    ARCHIVE_ROOT = "${config.sinnix.runtime.inventory.polylogue.archiveRoot}/archive";
    SNAPSHOT_DIRECTORY = "${polylogueArchive.volume}/.btrfs/polylogue-archive";
    RECEIPT_DIRECTORY = target.root;
    MINIMUM_FREE_BYTES = toString target.minimumFreeBytes;
    # Two missed six-hour cuts, with an hour's slack.
    MAX_CUT_AGE_SECONDS = toString (13 * 3600);
    # restic records snapshot times in the local zone; in UTC they order as
    # strings across a daylight-saving change.
    TZ = "UTC";
  };
  # The repository password reaches each unit as a credential.
  credential = [ "restic-password:${config.sinnix.secrets.paths.restic-password}" ];
  volumesOf =
    target: command:
    lib.unique (
      [
        target.volume
        polylogueArchive.volume
      ]
      ++ lib.optional (command == "restore-check") "/var/cache"
    );
  polylogueUnit = target: description: command: timer: {
    inherit description timer;
    # After= only orders already queued starts. Never run two full restores
    # or the secondary copy alongside a restore. Keep primary cuts independent.
    execStart =
      lib.optionalString (
        second != null && (command == "restore-check" || target.name != first.name)
      ) "${pkgs.util-linux}/bin/flock --no-fork --exclusive /run/sinnix-polylogue-transfer.lock "
      + "${scriptPkgs.polylogue-restic-backup}/bin/polylogue-restic-backup ${command}";
    environment =
      environmentOf target
      // lib.optionalAttrs (command == "restore-check") {
        RESTORE_SCRATCH = restoreScratch;
        POLYLOGUE = "${
          config.system.build.polylogueCli
            or inputs.polylogue-rewrite.packages.${pkgs.stdenv.hostPlatform.system}.polylogue
        }/bin/polylogue";
      };
    serviceConfig = {
      LoadCredential = credential;
      RuntimeDirectory = "${target.name}-${command}";
      RuntimeDirectoryMode = "0700";
      UMask = "0077";
    }
    // lib.optionalAttrs (command == "restore-check") {
      CacheDirectory = restoreCache;
      CacheDirectoryMode = "0700";
    }
    # The restore check reads the whole archive back, and the second copy
    # starts by writing it. Unlimited, that starved other programs of the
    # drives. Mounts, because drive names can swap at a boot.
    // lib.optionalAttrs (command == "restore-check" || target.name != first.name) (
      lib.genAttrs [ "IOReadBandwidthMax" "IOWriteBandwidthMax" ] (
        _: map (volume: "${volume} 150M") (volumesOf target command)
      )
    );
    unit = {
      restartIfChanged = false;
      requires = [ "restic-layout.service" ];
      # Queued with the development group's cut, the backup runs after
      # it; the restore check runs after a backup queued with it.
      after = [
        "restic-layout.service"
      ]
      ++ target.after
      ++ lib.optional (command == "restore-check") "${target.name}-backup.service";
      unitConfig.RequiresMountsFor = [
        target.root
        polylogueArchive.volume
      ]
      ++ lib.optional (command == "restore-check") restoreScratch;
    };
  };
  # The health sweep flags a receipt that has not been rewritten within
  # its budget, so a job that stops running is noticed, not only one that fails.
  surface = target: job: receipt: staleAfterSeconds: rec {
    name = "${target.name}-${job}";
    value = {
      unit = "${name}.service";
      notifyOnFailure = true;
      captures = [
        {
          inherit name;
          path = "${target.root}/${receipt}";
          eventDriven = true;
          inherit staleAfterSeconds;
        }
      ];
    };
  };
  unitsOf = target: {
    sinnix.runtime.units = lib.listToAttrs [
      (surface target "backup" "polylogue-backup.json" target.backupStale)
      # Allow a 31-day month and four days of grace.
      (surface target "restore-check" "polylogue-restore-check.json" (35 * 86400))
    ];
    # Creating the repository is a deliberate act, so a missing mount or a
    # wrong path fails the backup instead of starting a new series.
    systemd.services."${target.name}-init" = {
      description = "Create ${target.where} for Polylogue's archive";
      requires = [ "restic-layout.service" ];
      after = [ "restic-layout.service" ];
      unitConfig.RequiresMountsFor = [ target.root ];
      serviceConfig = {
        Type = "oneshot";
        LoadCredential = credential;
        UMask = "0077";
        ExecStart = lib.getExe (
          pkgs.writeShellApplication {
            name = "${target.name}-init";
            runtimeInputs = [
              pkgs.coreutils
              pkgs.restic
            ];
            text = ''
              if test -e ${repositoryOf target}/config; then
                echo "repository already exists at ${repositoryOf target}" >&2
                exit 0
              fi
              ${lib.optionalString (target.name != first.name) ''
                # Not part of restic-layout: without this drive the first
                # repository has to go on.
                install -d -m 0711 ${target.root}
                install -d -m 0700 ${repositoryOf target}
              ''}
              RESTIC_PASSWORD_FILE="$CREDENTIALS_DIRECTORY/restic-password" \
                restic --repo=${repositoryOf target} init
            '';
          }
        );
      };
    };
  };
  jobsOf =
    target:
    let
      job =
        command: name: description: timer:
        lib.sinnix.mkScheduledJob {
          unitName = "${target.name}-${name}";
          inherit description;
          surface = config.sinnix.runtime.units."${target.name}-${name}";
        } (polylogueUnit target description command timer);
    in
    [
      (job "snapshot" "backup"
        "Back up Polylogue's archive from its newest btrbk cut into ${target.where}"
        target.backupTimer
      )
      (job "restore-check" "restore-check"
        "Restore Polylogue's newest snapshot from ${target.where} to scratch and compare it with its cut"
        target.checkTimer
      )
    ];
in
{
  options.sinnix.backup.restic = {
    enable = lib.mkEnableOption "restic backups of Sinex and Polylogue on a second drive";
    root = lib.mkOption {
      type = lib.types.path;
      default = "${realmRoot}/backup/restic";
      description = "Directory holding the restic repositories, created as its own Btrfs subvolume.";
    };
    second = lib.mkOption {
      type = lib.types.nullOr (
        lib.types.submodule {
          options = {
            volume = lib.mkOption {
              type = lib.types.path;
              description = "Mount point of the other drive.";
            };
            root = lib.mkOption {
              type = lib.types.path;
              description = "Directory on it for the repository, the receipts and restore checks.";
            };
            minimumFreeBytes = lib.mkOption {
              type = lib.types.ints.unsigned;
              description = "A backup that could leave less than this free on the drive fails before it writes.";
            };
          };
        }
      );
      default = null;
      description = "A second restic repository of Polylogue's archive, on another drive.";
    };
    repositoryDirectories = lib.mkOption {
      type = lib.types.listOf (
        lib.types.submodule {
          options = {
            path = lib.mkOption { type = lib.types.path; };
            user = lib.mkOption { type = lib.types.str; };
            group = lib.mkOption { type = lib.types.str; };
          };
        }
      );
      default = [ ];
      internal = true;
      description = "Repository directories (mode 0700) that restic-layout creates under the root for their owners.";
    };
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      {
        environment.systemPackages = [ pkgs.restic ];
        # Realm's root belongs to the operator, so systemd-tmpfiles refuses
        # every root- or daemon-owned path below it as an unsafe ownership
        # transition; this unit lays out the repository root instead. The
        # root is a nested subvolume so Realm's snapshots never pin
        # repository packs. An empty plain directory left in its place is
        # replaced; a non-empty one is kept and fails the unit.
        systemd.services.restic-layout = {
          description = "Create the restic repository root and its repository directories";
          wantedBy = [ "multi-user.target" ];
          unitConfig.RequiresMountsFor = [ (dirOf cfg.root) ];
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
          };
          serviceConfig.ExecStart = lib.getExe (
            pkgs.writeShellApplication {
              name = "restic-layout";
              runtimeInputs = [
                pkgs.btrfs-progs
                pkgs.coreutils
              ];
              text = ''
                root=${lib.escapeShellArg cfg.root}
                install -d -m 0711 -o root -g root "$(dirname "$root")"
                test ! -L "$root"
                if [ -d "$root" ] && ! btrfs subvolume show "$root" >/dev/null 2>&1; then
                  rmdir "$root"
                fi
                if [ ! -e "$root" ]; then
                  btrfs subvolume create "$root"
                fi
                btrfs subvolume show "$root" >/dev/null
                chown root:root "$root"
                chmod 0711 "$root"
                ${lib.concatMapStrings (d: ''
                  install -d -m 0700 -o ${lib.escapeShellArg d.user} -g ${lib.escapeShellArg d.group} ${lib.escapeShellArg d.path}
                '') cfg.repositoryDirectories}
              '';
            }
          );
        };
      }
      (lib.mkIf (polylogueArchive != null) (
        lib.mkMerge [
          {
            sinnix.backup.restic.repositoryDirectories = [
              {
                path = repositoryOf first;
                user = "root";
                group = "root";
              }
            ];
          }
          (unitsOf first)
          (lib.mkIf (second != null) (unitsOf other))
          # btrbk cuts the archive at 00, 06, 12 and 18 and starts this
          # backup when the cut succeeds, including the persistent catch-up
          # cut at boot, so a catch-up never backs up only the previous cut.
          # Each run backs up every cut newer than the last recorded one;
          # the :30 timer retries a run that failed.
          {
            systemd.services.btrbk-development.unitConfig.OnSuccess = [ "polylogue-restic-backup.service" ];
          }
          (lib.mkMerge (jobsOf first))
          (lib.mkIf (second != null) (lib.mkMerge (jobsOf other)))
        ]
      ))
    ]
  );
}
