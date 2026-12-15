# Host-specific storage configuration for sinnix-prime
{
  lib,
  pkgs,
  config,
  ...
}:
let
  # Separate devices can scrub in the same overnight window.
  scrubTargets = {
    root = {
      mountpoint = "/";
      cycleDays = 30;
    };
    realm = {
      mountpoint = realmRoot;
      cycleDays = 30;
    };
    kingston = {
      mountpoint = kingstonMount;
      cycleDays = 30;
    };
  };
  mkScrubService = name: fs: {
    description = "Night-window btrfs scrub of ${fs.mountpoint}";
    unitConfig.RequiresMountsFor = [ fs.mountpoint ];
    serviceConfig = {
      StateDirectory = "sinnix-scrub";
      ExecStart = lib.getExe (
        pkgs.writeShellApplication {
          name = "sinnix-scrub-${name}";
          runtimeInputs = scrubInputs;
          text = ''
            stamp=/var/lib/sinnix-scrub/${name}.completed
            status=$(btrfs scrub status ${fs.mountpoint} || true)
            if printf '%s\n' "$status" | grep -qE 'Status:[[:space:]]+(aborted|interrupted)'; then
              btrfs scrub resume -B ${fs.mountpoint}
            elif [ ! -f "$stamp" ] || [ $(( $(date +%s) - $(date -r "$stamp" +%s) )) -ge ${
              toString (fs.cycleDays * 86400)
            } ]; then
              btrfs scrub start -B ${fs.mountpoint}
            else
              exit 0
            fi
            date -Iseconds > "$stamp"
          '';
        }
      );
      # A cancelled scrub can resume from Btrfs's own status. A completed
      # or skipped scrub has nothing to cancel.
      ExecStopPost = lib.getExe (
        pkgs.writeShellApplication {
          name = "sinnix-scrub-${name}-cancel";
          runtimeInputs = scrubInputs;
          text = ''
            status=$(btrfs scrub status ${fs.mountpoint} || true)
            if printf '%s\n' "$status" | grep -qE 'Status:[[:space:]]+running'; then
              btrfs scrub cancel ${fs.mountpoint}
            fi
          '';
        }
      );
    };
  };
  scrubInputs = [
    pkgs.btrfs-progs
    pkgs.coreutils
    pkgs.gnugrep
  ];
  scrubTimer = {
    wantedBy = [ "timers.target" ];
    timerConfig.OnCalendar = "*-*-* 01:00:00";
  };
  inherit (config.sinnix.paths)
    realmRoot
    outerRealm
    neoOuterRealm
    ;
  username = config.sinnix.user.name;
  home = config.users.users.${username}.home;
  primaryGroupName = config.users.users.${username}.group;
  # The old databases and Chrome's unpacked extension share the XDG mount.
  # The live archive has its own subvolumes on the Kingston.
  polylogueDbRoot = "${realmRoot}/state/polylogue";
  polylogueShareMount = "/home/${username}/.local/share/polylogue";

  realmFsUuid = "43701cf7-7880-4e0c-9725-b6e12d91898a";
  realmFsDevice = "/dev/disk/by-uuid/${realmFsUuid}";
  realmDiscard = "discard=async";
  kingstonFsUuid = "9fb6081a-b6e0-46be-8312-1cf1bfe43579";
  kingstonMount = "/mnt/nvme-1tb";
  developmentMount = subvolume: {
    device = "/dev/disk/by-uuid/${kingstonFsUuid}";
    fsType = "btrfs";
    depends = [
      realmRoot
      kingstonMount
    ];
    options = [
      "subvol=/development/${subvolume}"
      "compress=zstd"
      "noatime"
      "lazytime"
      "discard=async"
      "nofail"
      "x-systemd.before=systemd-tmpfiles-setup.service"
    ];
  };
  polylogueScratch = "${kingstonMount}/polylogue-scratch";
  polylogueHome = "${config.sinnix.services.polylogue.dataHome}/polylogue";
  polylogueIndex = "${polylogueHome}/index";
  polylogueArchive = "${polylogueHome}/archive";
  polylogueStaging = "${polylogueHome}/scratch";
  checkKingston = pkgs.writeShellScript "check-kingston-mount" ''
    # Resolving /. starts the automount, if it has not been used yet.
    test -d "$1/." || exit 1
    uuid="$(${pkgs.util-linux}/bin/findmnt -nr -t btrfs -o UUID --target "$1/.")"
    if [ "$uuid" != ${lib.escapeShellArg kingstonFsUuid} ]; then
      printf 'Expected the Kingston filesystem at %s\n' "$1" >&2
      exit 1
    fi
  '';
  checkPolylogueStorage = pkgs.writeShellScript "check-polylogue-storage" ''
    for dir in ${
      lib.escapeShellArgs [
        polylogueIndex
        polylogueArchive
        polylogueStaging
      ]
    }; do
      ${checkKingston} "$dir" || exit 1
    done
  '';

  # Initrd scaffold: early-boot placeholders derived from persistence config
  scaffoldCfg = config.sinnix.persistence.initrdScaffold;
  scaffoldDirs = lib.unique (scaffoldCfg.directories ++ map builtins.dirOf scaffoldCfg.files);
  scaffoldCmds = lib.concatStringsSep "\n" (
    map (d: "mkdir -p /btrfs_tmp/@${d}") scaffoldDirs
    ++ map (f: "touch /btrfs_tmp/@${f}") scaffoldCfg.files
  );
in
{
  sinnix.paths = {
    developmentVolume = kingstonMount;
    activeProjectRoot = "${kingstonMount}/development/project";
    codexStateRoot = "${kingstonMount}/state/codex";
    taskStateRoot = "${kingstonMount}/state/tasks";
  };
  sinnix.runtime.monitoredMounts = [ { path = kingstonMount; } ];
  sinnix.services.polylogue.dataHome = "${kingstonMount}/state/polylogue/data";
  sinnix.backup.genomeRoot = "${neoOuterRealm}/content/genome";
  sinnix.backup.polylogueStateRoot = polylogueDbRoot;
  sinnix.backup.polylogueArchive = {
    volume = kingstonMount;
    subvolume = lib.removePrefix "${kingstonMount}/" polylogueArchive;
  };
  # /var/lib/sinex-current is the volume's top-level `sinex` subvolume.
  sinnix.backup.sinexState = {
    volume = kingstonMount;
    subvolume = "sinex";
  };
  # 2026-11-23: the operator turned archive backups off for now. Borg units
  # stay defined for manual starts; btrbk snapshots keep their schedule.
  sinnix.backup.archive.enable = false;
  # restic repositories on this drive back up Sinex and Polylogue, whose live
  # stores are on the Kingston drive (modules/backup-restic.nix).
  sinnix.backup.restic.enable = true;

  services = {
    # The 12 TB genome HDD is idle apart from snapshot cuts and the nightly
    # drain; it parks after 10 idle minutes instead of spinning (and
    # vibrating) all day. hdparm -S is a drive setting lost at power-off.
    udev.extraRules = ''
      ACTION=="add", SUBSYSTEM=="block", KERNEL=="sd*", ENV{DEVTYPE}=="disk", ENV{ID_SERIAL}=="OOS14000G_00064481", RUN+="${pkgs.hdparm}/bin/hdparm -S 120 /dev/%k"
    '';

    # Keep online discard disabled on this host; run batched trim from a
    # low-priority daily timer instead, which takes effect without a remount
    # and gives one measurable event a night. Do not use the stock
    # all-filesystems fstrim unit: this host has many Btrfs bind mounts and
    # snapshot mounts, and the root/Nix MX500 has shown very long FITRIM
    # latency even after backlog cleanup. Scheduled trim therefore covers the
    # NVMe realm filesystem only; root trim remains an explicit off-hours
    # maintenance action.
    fstrim.enable = false;
    gvfs.enable = true; # dynamic mount

  };

  fileSystems = {
    # Keep the workspace namespace stable while its large data tree lives on
    # the HDD. The automount fails access when that disk is unavailable rather
    # than letting callers populate the underlying NVMe mountpoint.
    "${realmRoot}/health/genome" = {
      device = "${neoOuterRealm}/content/genome";
      fsType = "none";
      depends = [ neoOuterRealm ];
      options = [
        "bind"
        "nofail"
        "x-systemd.automount"
        "x-systemd.idle-timeout=10min"
        "x-systemd.mount-timeout=60s"
      ];
    };
    "/" = {
      device = "/dev/disk/by-uuid/f4782d9f-aabe-408e-b18b-2f2baa9e9a02";
      fsType = "btrfs";
      options = [
        "subvol=@"
        "compress=zstd"
        "noatime"
        "nodiscard"
      ];
    };

    "/nix" = {
      device = "/dev/disk/by-uuid/f4782d9f-aabe-408e-b18b-2f2baa9e9a02";
      fsType = "btrfs";
      options = [
        "subvol=@nix"
        "compress=zstd"
        "noatime"
        "nodiscard"
      ];
    };

    # There is no @var subvol: /var is a plain dir inside @, populated by
    # /persist bind-mounts declared in modules/persistence.nix.

    "/persist" = {
      device = "/dev/disk/by-uuid/f4782d9f-aabe-408e-b18b-2f2baa9e9a02";
      fsType = "btrfs";
      options = [
        "subvol=@persist"
        "compress=zstd"
        "noatime"
        "nodiscard"
      ];
      neededForBoot = true;
    };

    "/var/lib/sinex-current" = {
      device = "/dev/disk/by-uuid/${kingstonFsUuid}";
      fsType = "btrfs";
      options = [
        "subvol=/sinex"
        "compress=zstd:3"
        "noatime"
        "discard=async"
        "nofail"
        "x-systemd.before=systemd-tmpfiles-setup.service"
      ];
    };

    # systemd-journal-flush orders itself after the standard journal mount.
    "/var/log/journal" = {
      device = "${kingstonMount}/state/journal";
      fsType = "none";
      options = [
        "bind"
        "nofail"
      ];
      depends = [ kingstonMount ];
    };

    # Applications that own a standard path keep that entry point.
    "/var/cache/nix-build" = developmentMount "nix-build";

    # Explicit working caches avoid contention with the system SSD.
    "${home}/.cargo/registry" = developmentMount "cargo-registry";
    "${home}/.cargo/git" = developmentMount "cargo-git";
    "${home}/.cache/go-build" = developmentMount "go-build";
    "${home}/.cache/uv" = developmentMount "uv-home";
    "${home}/.cache/media-preview-cache" = developmentMount "media-preview";

    "/boot" = {
      device = "/dev/disk/by-uuid/9E84-C199";
      fsType = "vfat";
      options = [
        "fmask=0077"
        "dmask=0077"
      ];
    };

    "${realmRoot}" = {
      device = realmFsDevice;
      fsType = "btrfs";
      options = [
        "subvol=/"
        "compress=zstd"
        # Capture lake is write-heavy; atime writes on read are pure waste.
        "noatime"
        "lazytime"
        realmDiscard
        "nofail"
      ];
    };

    "${kingstonMount}" = {
      device = "/dev/disk/by-uuid/${kingstonFsUuid}";
      fsType = "btrfs";
      options = [
        "compress=zstd"
        "noatime"
        "discard=async"
        "nofail"
        "x-systemd.before=systemd-tmpfiles-setup.service"
      ];
    };

    # There is no /realm/home bind mount: /home/${username} is ephemeral (part
    # of @, wiped every boot by the rollback-root initrd script) and populated
    # from /persist bind-mounts plus Home Manager activation.

    # The damaged HGST is a recovery source. Keep its original bytes and Borg history readable.
    "${outerRealm}" = {
      device = "/dev/disk/by-uuid/250683a9-c13f-4546-a29b-a743f3babb43";
      fsType = "btrfs";
      options = [
        "ro"
        "rescue=nologreplay"
        "noatime"
        "nofail"
      ];
    };

    # 14TB Seagate Exos X18 - torrent/media bulk storage. Data CoW stays on
    # because it carries Btrfs data checksums, which scrub uses to find
    # corruption; without preallocation, nodatacow did not keep torrent
    # payloads contiguous anyway. Files written under the earlier nodatacow
    # mount keep their no-checksum flag.
    "${neoOuterRealm}" = {
      device = "/dev/disk/by-uuid/2e20423b-bc3a-4953-8662-393f8aea9f2b";
      fsType = "btrfs";
      options = [
        "subvol=@data"
        "noatime"
        "noauto"
        "nofail"
        "x-systemd.automount"
        "x-systemd.idle-timeout=10min"
      ];
    };

  };

  home-manager.users.${username}.systemd.user.services.polylogue-live.Service = {
    ExecCondition = toString checkPolylogueStorage;
    Environment = [ "SQLITE_TMPDIR=${polylogueScratch}" ];
  };

  systemd = {
    # Scrub runs only in a night window. On a single-device btrfs filesystem a
    # scrub detects corruption (metadata is DUP, data is not), so its value is
    # early warning to restore from backup, not repair. A full pass of /realm
    # (2.9 TiB on QLC NVMe) takes about 38 h at the rate the device sustains
    # under load; run around the clock at a throttled rate it competed with
    # builds and PostgreSQL for days. Each filesystem's pass therefore runs
    # 01:00-07:00 only; at 07:00 the unit is stopped, which cancels the scrub
    # with its progress kept, and the next night resumes it until it finishes.
    #   /            monthly    315 GiB   about one night
    #   /realm       monthly    2.9 TiB   about six nights
    # A new pass starts when the last completed one is older than the cycle;
    # completion dates live in /var/lib/sinnix-scrub.
    services.sinnix-scrub-root = mkScrubService "root" scrubTargets.root;
    services.sinnix-scrub-realm = mkScrubService "realm" scrubTargets.realm;
    services.sinnix-scrub-kingston = mkScrubService "kingston" scrubTargets.kingston;
    services.sinnix-scrub-window-end = {
      description = "End the night scrub window";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${pkgs.systemd}/bin/systemctl stop ${
          lib.concatMapStringsSep " " (n: "sinnix-scrub-${n}.service") (lib.attrNames scrubTargets)
        }";
      };
    };
    timers.sinnix-scrub-root = scrubTimer;
    timers.sinnix-scrub-realm = scrubTimer;
    timers.sinnix-scrub-kingston = scrubTimer;
    timers.sinnix-scrub-window-end = {
      wantedBy = [ "timers.target" ];
      timerConfig.OnCalendar = "*-*-* 07:00:00";
    };

    services.realm-scaffold = {
      description = "Create /realm-backed bind mount source directories and DB subvolumes";
      requires = [ "realm.mount" ];
      after = [ "realm.mount" ];
      before = [
        "home-${username}-.local-share-polylogue.mount"
      ];
      unitConfig.DefaultDependencies = false;
      serviceConfig = {
        Type = "oneshot";
        ExecStart = lib.getExe (
          pkgs.writeShellApplication {
            name = "realm-scaffold";
            runtimeInputs = [
              pkgs.btrfs-progs
              pkgs.coreutils
              pkgs.e2fsprogs
            ];
            text = ''
              if ! btrfs subvolume show ${lib.escapeShellArg polylogueDbRoot} >/dev/null 2>&1; then
                btrfs subvolume create ${lib.escapeShellArg polylogueDbRoot}
                chattr +C ${lib.escapeShellArg polylogueDbRoot} || true
              fi
              chown ${username}:${primaryGroupName} ${lib.escapeShellArg polylogueDbRoot}
              chmod 0700 ${lib.escapeShellArg polylogueDbRoot}
              chattr +C ${lib.escapeShellArg polylogueDbRoot} || true
            '';
          }
        );
      };
    };

    services.sinnix-polylogue-scratch = {
      description = "Prepare private Polylogue SQLite and replay scratch on the Kingston";
      wantedBy = [ "multi-user.target" ];
      unitConfig.RequiresMountsFor = [ kingstonMount ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = lib.getExe (
          pkgs.writeShellApplication {
            name = "sinnix-polylogue-scratch";
            runtimeInputs = [
              pkgs.btrfs-progs
              pkgs.coreutils
            ];
            text = ''
              ${checkKingston} ${lib.escapeShellArg kingstonMount}
              scratch=${lib.escapeShellArg polylogueScratch}
              test ! -L "$scratch"
              if [ ! -e "$scratch" ]; then
                btrfs subvolume create "$scratch"
              fi
              ${checkKingston} "$scratch"
              btrfs subvolume show "$scratch" >/dev/null
              chown ${username}:${primaryGroupName} "$scratch"
              chmod 0700 "$scratch"
            '';
          }
        );
      };
    };

    tmpfiles.rules = lib.mkAfter [
      "d /swap 0750 root root -"
      "h ${config.nix.settings.build-dir} - - - - +C"
      "d /home/${username}/.local/share 0700 ${username} ${primaryGroupName} -"
      "d ${polylogueShareMount} 0700 ${username} ${primaryGroupName} -"
      # The session producer fsyncs small appends; on CoW each one rewrote whole
      # extents (5.6 GB written for 44 MB of frames). New segments inherit No_COW.
      "d ${config.services.sinex.session.stateDir}/spool 0700 ${username} ${primaryGroupName} -"
      "H ${config.services.sinex.session.stateDir}/spool - - - - +C"
      # Prepared frames inherit the store group for the local hard-link handoff.
      "d ${config.services.sinex.session.stateDir}/tmp 2700 ${username} ${config.services.sinex.group} -"
      # Stash's SQLite database is rewritten in place; new files inherit No_COW.
      "h ${realmRoot}/state/stashbox - - - - +C"
    ];

    # Preserve the registered unpacked directory under XDG_DATA_HOME.
    mounts = [
      {
        what = polylogueDbRoot;
        where = polylogueShareMount;
        type = "none";
        options = "bind,x-systemd.requires-mounts-for=${realmRoot}";
        wantedBy = [ "local-fs.target" ];
        requires = [
          "realm.mount"
          "realm-scaffold.service"
        ];
        after = [
          "realm.mount"
          "realm-scaffold.service"
        ];
      }
      {
        what = "/dev/disk/by-uuid/36213474-7e7f-4df7-8fb6-264d9a2e9643";
        where = "/mnt/pendrv";
        type = "btrfs";
        options = "nofail,compress=zstd,x-systemd.device-timeout=5s";
      }
      {
        # By label, which a reformat keeps when it is passed again: the
        # stick's DOS partition table has a zero disk id, so its partitions
        # have no PARTUUID. exFAT labels hold at most 11 characters.
        what = "/dev/disk/by-label/PendrvMedia";
        where = "/mnt/pendrv-media";
        type = "exfat";
        # exFAT stores no owners or modes; the mount gives every file to the
        # user, regular files without execute bits.
        options = lib.concatStringsSep "," [
          "nofail"
          "x-systemd.device-timeout=5s"
          "uid=${toString config.users.users.${username}.uid}"
          "gid=${toString config.ids.gids.users}"
          "dmask=0022"
          "fmask=0133"
        ];
      }
    ];

    automounts = [
      {
        where = "/mnt/pendrv";
        wantedBy = [ "multi-user.target" ];
        automountConfig = {
          TimeoutIdleSec = "600s";
        };
      }
      {
        where = "/mnt/pendrv-media";
        wantedBy = [ "multi-user.target" ];
        automountConfig = {
          TimeoutIdleSec = "600s";
        };
      }
    ];

  };

  sinnix.persistence.system.directories = [
    "/var/lib/btrfs"
    "/var/lib/sinnix-scrub"
  ];
  sinnix.persistence.initrdScaffold.directories = lib.mkAfter [
    "/home/${username}/.local/share"
    polylogueShareMount
  ];

  # Each also installs its mkfs and fsck tools (exfat: exfatprogs).
  boot.supportedFilesystems = [
    "btrfs"
    "exfat"
    "ntfs"
  ];

  # Initrd rollback: on every boot, snapshot current @, then replace with a
  # fresh empty subvolume. All persistent state lives in @persist and is
  # bind-mounted back by impermanence; HM activation recreates config symlinks.
  # Keep the latest three pre-wipe roots under .snapshots.
  boot.initrd.systemd.storePaths = with pkgs; [
    btrfs-progs
    coreutils
    findutils
    gawk
    util-linux
  ];

  boot.initrd.systemd.services.rollback-root = {
    description = "Rollback btrfs root subvolume";
    wantedBy = [ "initrd.target" ];
    requires = [ "dev-disk-by\\x2duuid-f4782d9f\\x2daabe\\x2d408e\\x2db18b\\x2d2f2baa9e9a02.device" ];
    after = [ "dev-disk-by\\x2duuid-f4782d9f\\x2daabe\\x2d408e\\x2db18b\\x2d2f2baa9e9a02.device" ];
    before = [ "sysroot.mount" ];
    unitConfig.DefaultDependencies = "no";
    path = with pkgs; [
      btrfs-progs
      coreutils
      findutils
      gawk
      util-linux
    ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      ${pkgs.coreutils}/bin/mkdir -p /btrfs_tmp
      ${pkgs.util-linux}/bin/mount -o subvol=/,nodiscard /dev/disk/by-uuid/f4782d9f-aabe-408e-b18b-2f2baa9e9a02 /btrfs_tmp
      snapshot_dir=/btrfs_tmp/.snapshots
      if [[ -L "$snapshot_dir" ]]; then
        >&2 echo "Refusing a symlink in the pre-wipe snapshot path"
        exit 1
      fi
      ${pkgs.coreutils}/bin/mkdir -p "$snapshot_dir"

      # Hidden payloads under mountpoint directories are out of scope for the
      # root rollback snapshot. The live mounts for these paths are separate
      # subvolumes/devices; anything under @ here is stale pre-mount data.
      for path in nix swap persist realm outer-realm neo-outer-realm; do
        if [ -d "/btrfs_tmp/@/$path" ]; then
          ${pkgs.findutils}/bin/find "/btrfs_tmp/@/$path" -mindepth 1 -xdev -ignore_readdir_race -exec ${pkgs.coreutils}/bin/rm -rf -- {} + || true
        fi
      done
      for cache_path in /btrfs_tmp/@/root/.cache /btrfs_tmp/@/var/cache /btrfs_tmp/@/home/*/.cache; do
        if [ -d "$cache_path" ]; then
          ${pkgs.findutils}/bin/find "$cache_path" -mindepth 1 -xdev -ignore_readdir_race -exec ${pkgs.coreutils}/bin/rm -rf -- {} + || true
        fi
      done

      snapshot_name="root.$(${pkgs.coreutils}/bin/date -u +%Y%m%dT%H%M%S)"
      ${pkgs.btrfs-progs}/bin/btrfs subvolume snapshot -r /btrfs_tmp/@ "$snapshot_dir/$snapshot_name"

      # Delete nested child subvolumes of @ (required before deleting @)
      ${pkgs.btrfs-progs}/bin/btrfs subvolume list -o /btrfs_tmp/@ \
        | ${pkgs.gawk}/bin/awk '{print $NF}' \
        | ${pkgs.coreutils}/bin/sort -r \
        | while IFS= read -r child; do
            ${pkgs.btrfs-progs}/bin/btrfs subvolume delete "/btrfs_tmp/$child" 2>/dev/null || true
          done
      ${pkgs.btrfs-progs}/bin/btrfs subvolume delete /btrfs_tmp/@

      # Fresh empty root — impermanence and HM populate everything declaratively.
      ${pkgs.btrfs-progs}/bin/btrfs subvolume create /btrfs_tmp/@

      # Scaffold: early-boot placeholders derived from sinnix.persistence.initrdScaffold.
      ${scaffoldCmds}

      # Prune timestamped pre-wipe roots once the new root is ready.
      (
        export LC_ALL=C
        snapshots=()
        for snapshot in "$snapshot_dir"/root.*; do
          if [[ -d "$snapshot" && ! -L "$snapshot" && "''${snapshot##*/}" =~ ^root\.[0-9]{8}T[0-9]{6}$ ]] \
            && [[ "$(${pkgs.btrfs-progs}/bin/btrfs property get -ts "$snapshot" ro 2>/dev/null)" == ro=true ]]; then
            snapshots+=("$snapshot")
          fi
        done
        for (( i=0; i < ''${#snapshots[@]} - 3; i++ )); do
          if ! ${pkgs.btrfs-progs}/bin/btrfs subvolume delete "''${snapshots[i]}"; then
            >&2 echo "Could not prune pre-wipe root: ''${snapshots[i]}"
          fi
        done
      )

      ${pkgs.coreutils}/bin/echo "Rolled back @ (saved to .snapshots/$snapshot_name)"

      ${pkgs.util-linux}/bin/umount /btrfs_tmp
    '';
  };
}
