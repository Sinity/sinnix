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
{
  config,
  helpers,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.sinnix.backup.restic;
  inherit (config.sinnix.paths) realmRoot;
  inherit (config.sinnix.backup) polylogueArchive;
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
  polylogueRepository = "${cfg.root}/polylogue";
  environment = {
    RESTIC_REPOSITORY = polylogueRepository;
    ARCHIVE_ROOT = "${config.sinnix.runtime.inventory.polylogue.archiveRoot}/archive";
    SNAPSHOT_DIRECTORY = "${polylogueArchive.volume}/.btrfs/polylogue-archive";
    RECEIPT_DIRECTORY = cfg.root;
    RESTORE_SCRATCH = "${realmRoot}/tmp/restic-restore-check";
    # restic records snapshot times in the local zone; in UTC they order as
    # strings across a daylight-saving change.
    TZ = "UTC";
  };
  # The repository password reaches each unit as a credential.
  credential = [ "restic-password:${config.sinnix.secrets.paths.restic-password}" ];
  polylogueUnit =
    description: command: timer:
    {
      inherit description;
      execStart = "${scriptPkgs.polylogue-restic-backup}/bin/polylogue-restic-backup ${command}";
      inherit environment;
      # Idle I/O and CPU priority: a backup yields the disks to everything else.
      serviceConfig = {
        IOSchedulingClass = "idle";
        Nice = 19;
        LoadCredential = credential;
        RuntimeDirectory = "polylogue-restic-${command}";
        RuntimeDirectoryMode = "0700";
        UMask = "0077";
      };
      unit = {
        restartIfChanged = false;
        requires = [ "restic-layout.service" ];
        after = [ "restic-layout.service" ];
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
  options.sinnix.backup.restic = {
    enable = lib.mkEnableOption "restic backups of Sinex and Polylogue on a second drive";
    root = lib.mkOption {
      type = lib.types.path;
      default = "${realmRoot}/backup/restic";
      description = "Directory holding the restic repositories, created as its own Btrfs subvolume.";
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
        # Kopia stays installed only until the restic repositories hold a
        # verified snapshot; the old Kopia repositories are read with it.
        environment.systemPackages = [
          pkgs.restic
          pkgs.kopia
        ];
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
          path = [
            pkgs.btrfs-progs
            pkgs.coreutils
          ];
          script = ''
            set -eu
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
        };
      }
      (lib.mkIf (polylogueArchive != null) (
        lib.mkMerge [
          {
            sinnix.backup.restic.repositoryDirectories = [
              {
                path = polylogueRepository;
                user = "root";
                group = "root";
              }
              {
                path = environment.RESTORE_SCRATCH;
                user = "root";
                group = "root";
              }
            ];
            sinnix.runtime.units = {
              polylogue-restic-backup = surface "polylogue-restic-backup";
              polylogue-restic-restore-check = surface "polylogue-restic-restore-check";
            };
            # Creating the repository is a deliberate act, so a missing mount
            # or a wrong path fails the backup instead of starting a new series.
            systemd.services.polylogue-restic-init = {
              description = "Create the restic repository for Polylogue's archive";
              requires = [ "restic-layout.service" ];
              after = [ "restic-layout.service" ];
              unitConfig.RequiresMountsFor = [ cfg.root ];
              path = [ pkgs.restic ];
              serviceConfig = {
                Type = "oneshot";
                LoadCredential = credential;
                UMask = "0077";
              };
              script = ''
                set -euo pipefail
                if test -e ${polylogueRepository}/config; then
                  echo "repository already exists at ${polylogueRepository}" >&2
                  exit 0
                fi
                RESTIC_PASSWORD_FILE="$CREDENTIALS_DIRECTORY/restic-password" \
                  restic --repo=${polylogueRepository} init
              '';
            };
          }
          # btrbk cuts the archive at 00, 06, 12 and 18; the backup takes the
          # newest cut once, so a boot catch-up after a run changes nothing.
          (lib.sinnix.mkScheduledJob
            {
              inherit config;
              unitName = "polylogue-restic-backup";
              description = "Back up Polylogue's archive from its newest btrbk cut into restic";
              surface = config.sinnix.runtime.units.polylogue-restic-backup;
            }
            (
              polylogueUnit "Back up Polylogue's archive from its newest btrbk cut into restic" "snapshot" {
                onCalendar = "*-*-* 06:30:00";
                persistent = true;
              }
            )
          )
          (lib.sinnix.mkScheduledJob
            {
              inherit config;
              unitName = "polylogue-restic-restore-check";
              description = "Restore Polylogue's newest restic snapshot to scratch and compare it with its cut";
              surface = config.sinnix.runtime.units.polylogue-restic-restore-check;
            }
            (
              polylogueUnit "Restore Polylogue's newest restic snapshot to scratch and compare it with its cut"
                "restore-check"
                null
            )
          )
        ]
      ))
    ]
  );
}
