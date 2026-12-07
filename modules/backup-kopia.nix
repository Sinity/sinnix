# Kopia backups of the data products on a second drive. Both live stores are
# on the Kingston drive; the repositories live on Realm's drive, in a nested
# subvolume that Realm's own snapshots leave out. Sinex's own sinex-backup
# service archives its prepared backup pair (modules/services/sinex/bridge.nix
# points it here); this module snapshots Polylogue's archive from its newest
# btrbk cut. Every snapshot is pinned: nothing here deletes a recovery point
# by age, so pruning stays a deliberate act. docs/backups.md ("Kopia") covers
# what is kept where and how to restore.
{
  config,
  helpers,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.sinnix.backup.kopia;
  inherit (config.sinnix.paths) realmRoot;
  inherit (config.sinnix.backup) polylogueArchive;
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
  polylogueRepository = "${cfg.root}/polylogue";
  environment = {
    KOPIA_REPOSITORY = polylogueRepository;
    KOPIA_CACHE = "${realmRoot}/state/cache/kopia/polylogue";
    ARCHIVE_ROOT = "${config.sinnix.runtime.inventory.polylogue.archiveRoot}/archive";
    SNAPSHOT_DIRECTORY = "${polylogueArchive.volume}/.btrfs/polylogue-archive";
    RECEIPT_DIRECTORY = cfg.root;
    RESTORE_SCRATCH = "${realmRoot}/tmp/kopia-restore-check";
  };
  polylogueUnit = description: command: timer: {
    inherit description;
    execStart = "${scriptPkgs.polylogue-kopia-backup}/bin/polylogue-kopia-backup ${command}";
    inherit environment;
    # Idle I/O and CPU priority: a backup yields the disks to everything else.
    serviceConfig = {
      IOSchedulingClass = "idle";
      Nice = 19;
      LoadCredential = [ "kopia-password:${config.sinnix.secrets.paths.kopia-password}" ];
      RuntimeDirectory = "polylogue-kopia-${command}";
      RuntimeDirectoryMode = "0700";
      UMask = "0077";
    };
    unit = {
      restartIfChanged = false;
      unitConfig.RequiresMountsFor = [
        cfg.root
        polylogueArchive.volume
      ];
    };
  }
  // lib.optionalAttrs (timer != null) { inherit timer; };
  surface = name: {
    unit = "${name}.service";
    resourceClass = "backup";
    notifyOnFailure = true;
  };
in
{
  options.sinnix.backup.kopia = {
    enable = lib.mkEnableOption "Kopia backups of Sinex and Polylogue on a second drive";
    root = lib.mkOption {
      type = lib.types.path;
      default = "${realmRoot}/backup/kopia";
      description = "Directory holding the Kopia repositories, created as its own Btrfs subvolume.";
    };
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      {
        environment.systemPackages = [ pkgs.kopia ];
        systemd.tmpfiles.rules = [
          "d ${dirOf cfg.root} 0711 root root -"
          # A nested subvolume: Realm's snapshots never pin repository packs.
          "v ${cfg.root} 0711 root root -"
        ];
      }
      (lib.mkIf (polylogueArchive != null) (
        lib.mkMerge [
          {
            systemd.tmpfiles.rules = [
              "d ${polylogueRepository} 0700 root root -"
              "d ${environment.RESTORE_SCRATCH} 0700 root root -"
            ];
            sinnix.runtime.units = {
              polylogue-kopia-backup = surface "polylogue-kopia-backup";
              polylogue-kopia-restore-check = surface "polylogue-kopia-restore-check";
            };
            # Creating the repository is a deliberate act, so a missing mount
            # or a wrong path fails the backup instead of starting a new series.
            systemd.services.polylogue-kopia-init = {
              description = "Create the Kopia repository for Polylogue's archive";
              unitConfig.RequiresMountsFor = [ cfg.root ];
              path = [ pkgs.kopia ];
              serviceConfig = {
                Type = "oneshot";
                LoadCredential = [ "kopia-password:${config.sinnix.secrets.paths.kopia-password}" ];
                RuntimeDirectory = "polylogue-kopia-init";
                UMask = "0077";
              };
              script = ''
                set -euo pipefail
                if test -e ${polylogueRepository}/kopia.repository.f; then
                  echo "repository already exists at ${polylogueRepository}" >&2
                  exit 0
                fi
                KOPIA_PASSWORD=$(< "$CREDENTIALS_DIRECTORY/kopia-password") KOPIA_CHECK_FOR_UPDATES=false \
                  KOPIA_PERSIST_CREDENTIALS_ON_CONNECT=false \
                  kopia --config-file="$RUNTIME_DIRECTORY/repository.config" --disable-file-logging \
                  repository create filesystem --path=${polylogueRepository} \
                  --cache-directory=${environment.KOPIA_CACHE} --description="Polylogue archive"
              '';
            };
          }
          # btrbk cuts the archive at 00, 06, 12 and 18; the backup takes the
          # newest cut once, so a boot catch-up after a run changes nothing.
          (lib.sinnix.mkScheduledJob
            {
              inherit config;
              unitName = "polylogue-kopia-backup";
              description = "Back up Polylogue's archive from its newest btrbk cut into Kopia";
              surface = config.sinnix.runtime.units.polylogue-kopia-backup;
            }
            (
              polylogueUnit "Back up Polylogue's archive from its newest btrbk cut into Kopia" "snapshot" {
                onCalendar = "*-*-* 06:30:00";
                persistent = true;
              }
            )
          )
          (lib.sinnix.mkScheduledJob
            {
              inherit config;
              unitName = "polylogue-kopia-restore-check";
              description = "Restore Polylogue's newest Kopia snapshot to scratch and compare it with its cut";
              surface = config.sinnix.runtime.units.polylogue-kopia-restore-check;
            }
            (
              polylogueUnit "Restore Polylogue's newest Kopia snapshot to scratch and compare it with its cut" "restore-check" null
            )
          )
        ]
      ))
    ]
  );
}
