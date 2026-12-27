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
    # Two missed six-hour cuts, with an hour's slack.
    MAX_CUT_AGE_SECONDS = toString (13 * 3600);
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
      serviceConfig = {
        LoadCredential = credential;
        RuntimeDirectory = "polylogue-restic-${command}";
        RuntimeDirectoryMode = "0700";
        UMask = "0077";
      }
      # It reads the whole archive back. Unlimited, it starved other programs
      # of both drives. Mounts, because drive names can swap at a boot.
      // lib.optionalAttrs (command == "restore-check") (
        lib.genAttrs [ "IOReadBandwidthMax" "IOWriteBandwidthMax" ] (_: [
          "${realmRoot} 150M"
          "${polylogueArchive.volume} 150M"
        ])
      );
      unit = {
        restartIfChanged = false;
        requires = [ "restic-layout.service" ];
        # Queued with the development group's cut, the backup runs after
        # it; the restore check runs after a backup queued with it.
        after = [
          "restic-layout.service"
          "btrbk-development.service"
        ]
        ++ lib.optional (command == "restore-check") "polylogue-restic-backup.service";
        unitConfig.RequiresMountsFor = [
          cfg.root
          polylogueArchive.volume
        ];
      };
    }
    // lib.optionalAttrs (timer != null) { inherit timer; };
  # The health sweep flags a receipt that has not been rewritten within
  # its budget, so a job that stops running is noticed, not only one that fails.
  surface = name: receipt: staleAfterSeconds: {
    unit = "${name}.service";
    notifyOnFailure = true;
    captures = [
      {
        name = name;
        path = "${cfg.root}/${receipt}";
        eventDriven = true;
        inherit staleAfterSeconds;
      }
    ];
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
              polylogue-restic-backup = surface "polylogue-restic-backup" "polylogue-backup.json" (30 * 3600);
              # Weekly, so one late run is not stale.
              polylogue-restic-restore-check =
                surface "polylogue-restic-restore-check" "polylogue-restore-check.json"
                  (8 * 86400);
            };
            # Creating the repository is a deliberate act, so a missing mount
            # or a wrong path fails the backup instead of starting a new series.
            systemd.services.polylogue-restic-init = {
              description = "Create the restic repository for Polylogue's archive";
              requires = [ "restic-layout.service" ];
              after = [ "restic-layout.service" ];
              unitConfig.RequiresMountsFor = [ cfg.root ];
              serviceConfig = {
                Type = "oneshot";
                LoadCredential = credential;
                UMask = "0077";
                ExecStart = lib.getExe (
                  pkgs.writeShellApplication {
                    name = "polylogue-restic-init";
                    runtimeInputs = [ pkgs.restic ];
                    text = ''
                      if test -e ${polylogueRepository}/config; then
                        echo "repository already exists at ${polylogueRepository}" >&2
                        exit 0
                      fi
                      RESTIC_PASSWORD_FILE="$CREDENTIALS_DIRECTORY/restic-password" \
                        restic --repo=${polylogueRepository} init
                    '';
                  }
                );
              };
            };
          }
          # btrbk cuts the archive at 00, 06, 12 and 18 and starts this
          # backup when the cut succeeds, including the persistent catch-up
          # cut at boot, so a catch-up never backs up only the previous cut.
          # Each run backs up every cut newer than the last verified one;
          # the :30 timer retries a run that failed.
          {
            systemd.services.btrbk-development.unitConfig.OnSuccess = [ "polylogue-restic-backup.service" ];
          }
          (lib.sinnix.mkScheduledJob
            {
              unitName = "polylogue-restic-backup";
              description = "Back up Polylogue's archive from its newest btrbk cut into restic";
              surface = config.sinnix.runtime.units.polylogue-restic-backup;
            }
            (
              polylogueUnit "Back up Polylogue's archive from its newest btrbk cut into restic" "snapshot" {
                onCalendar = "*-*-* 00,06,12,18:30:00";
                persistent = false;
              }
            )
          )
          (lib.sinnix.mkScheduledJob
            {
              unitName = "polylogue-restic-restore-check";
              description = "Restore Polylogue's newest restic snapshot to scratch and compare it with its cut";
              surface = config.sinnix.runtime.units.polylogue-restic-restore-check;
            }
            (
              # Weekly, an hour after a backup, while its cut is still kept.
              polylogueUnit "Restore Polylogue's newest restic snapshot to scratch and compare it with its cut"
                "restore-check"
                {
                  onCalendar = "Wed *-*-* 07:30:00";
                  persistent = true;
                }
            )
          )
        ]
      ))
    ]
  );
}
