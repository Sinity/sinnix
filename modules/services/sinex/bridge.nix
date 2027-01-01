# Sinex on this host
#
# Host glue between Sinnix and Sinex's NixOS module (`services.sinex`, from the
# pinned `sinex` flake input): where its state lives, the agenix secrets that
# carry the NATS passwords, the operator's session, and the runtime inventory
# entries of its units. The sources a host reads are host facts and are set in
# the host's canonical roots under `services.sinex.discovery`.
#
# Current state is on /var/lib/sinex-current, on the Kingston subvolume.
#   daemon/      API tokens, NATS JetStream, capture spools, and the content
#                store (daemon/store)
#   postgresql/  the PostgreSQL cluster, No_COW (hosts/sinnix-prime/storage.nix
#                sets the attribute so every file the cluster creates inherits it)
#
# Sinex's own sinex-backup.service prepares its backup and archives it into
# two restic repositories (main, keys) under sinnix.backup.restic.root, four
# times a day, and its restore check runs monthly. modules/backup-restic.nix
# owns that directory.
#
# Sinex's module sets restartIfChanged on sinexd and sinex-nats, so an
# activation that changes either unit (a Sinex bump changes sinexd's start
# script; a resource change here changes its unit) restarts it. Check the
# running binary after a deploy.
#
# A Sinex bump that adds schema upgrades needs an explicit step. Until it is
# taken, sinexd's start fails with "database is at schema version N, this
# build declares version M; stop sinexd and run `sinexd admin upgrade`" and
# exits with status 78, which its unit does not restart. Activation never
# runs the upgrade itself: it is one-way and can take long. The switch sets
# the system profile and installs the bootloader before it starts units, so
# the new generation is already the boot default when sinexd refuses; the
# switch reports sinexd as failed, and sinexd's stop step prints the host
# procedure into that report: `systemctl stop sinexd`, then
# `systemctl start sinex-schema-upgrade` and wait for it to finish (one
# transaction, possibly long), then `systemctl start sinexd`.
{
  config,
  helpers,
  inputs,
  secretDeclarations,
  lib,
  options,
  pkgs,
  ...
}:
let
  cfg = config.sinnix.services.sinex;
  operator = config.sinnix.user.name;
  secrets = config.sinnix.secrets.paths;
  shellExecution = cfg.executionCapture && config.sinnix.services.shell-ai.enable;
  root = "/var/lib/sinex-current";
  # The marker lives on the state mount. Check it only after that mount
  # arrives, including for timers catching up at boot.
  hold = {
    RequiresMountsFor = [ root ];
    ConditionPathExists = "!${root}/maintenance-hold";
  };
  # Nightly starts the development cut even when its own timer is stopped.
  # It also backs up other drives, so it waits for the state mount but runs
  # without it.
  cutJobs =
    lib.mapAttrs
      (
        _: unitConfig:
        lib.mkIf (config.sinnix.backup.enable && config.sinnix.backup.sinexState != null) {
          inherit unitConfig;
        }
      )
      {
        btrbk-development = hold;
        borgbackup-drain-coordinator = {
          WantsMountsFor = hold.RequiresMountsFor;
          inherit (hold) ConditionPathExists;
        };
      };
  restoreScratch = "${config.sinnix.paths.realmRoot}/tmp/sinex-restore-check";
  restic = config.sinnix.backup.restic;
  # Sinex's module declares these only when a backup repository is set.
  backupUnits = lib.optionals restic.enable [
    "sinex-backup"
    "sinex-backup-init"
    "sinex-backup-restore-check"
  ];
  # SQLite opens a WAL-mode database's -shm index and -wal log writable even
  # for a read-only connection, which never writes the database; readAnyFile
  # reads files but cannot write them. The sinex user gets write access to
  # both for each database a SQLite source reads, and by default ACL to those
  # the program creates next. SQLite creates the index and log with the
  # database's own permission bits, and on a file with an ACL the group bits
  # are the mask, so a database whose group bits lack write (Atuin's is 0654)
  # gives every index it recreates a mask that cuts the sinex entry to
  # read-only, and reads then fail with "attempt to write a readonly
  # database". Each rule therefore sets the mask: on the database so the files
  # created from it keep the entry writable, and on the index and log so
  # activation repairs ones created before. The mask grants nothing by itself;
  # the database stays read-only to sinex and to the group. Sinex gets no
  # write access to the directory, so sinexd never creates a file there:
  # while the program is closed and its index absent, the source reports the
  # database unavailable.
  # These are the existing local WAL readers' host permissions. Discovery
  # belongs to Sinex and receives roots, rather than per-source path copies.
  sqlitePaths = [
    "${config.users.users.${operator}.home}/.local/share/atuin/history.db"
    "${config.users.users.${operator}.home}/.local/share/activitywatch/aw-server-rust/sqlite.db"
    "${config.sinnix.paths.realmRoot}/project/steering/repo/steering.sqlite"
  ];
  # `-`: an index that does not exist yet (a database not in WAL mode, or a
  # program not running) is not an activation failure.
  sqliteIndexRules = lib.concatMap (path: [
    "a+- ${path} - - - - u:${config.services.sinex.user}:r,m::rw"
    "a+- ${dirOf path} - - - - d:u:${config.services.sinex.user}:rw,d:m::rwx"
    "a+- ${path}-shm - - - - u:${config.services.sinex.user}:rw,m::rw"
    "a+- ${path}-wal - - - - u:${config.services.sinex.user}:rw,m::rw"
  ]) sqlitePaths;
in
{
  config = lib.mkIf (options.services ? sinex && cfg.enable) {
    # Only an evaluation with the private declaration manifest (a host build
    # or activation) materializes agenix secrets; a pure evaluation such as
    # `sinnix check` declares none (flake/secret-declarations.nix), so there
    # the credential's presence is undecidable rather than missing.
    assertions = lib.optional (shellExecution && secretDeclarations != { }) {
      assertion = config.age.secrets ? sinex-nats-shell;
      message = "Sinnix Shell execution capture requires its dedicated Sinex reader credential.";
    };

    services.sinex = {
      # Rollback also understands the original file and numbered successors.
      segmentBytes = 4 * 1024 * 1024 * 1024;
      enable = true;
      stateDir = "${root}/daemon";
      # The PostgreSQL build and extensions Sinex's package is tested with.
      database.package = inputs.sinex.packages.${pkgs.stdenv.hostPlatform.system}.postgresql;
      database.dataDir = "${root}/postgresql";
      # Shell histories, browser and ActivityWatch databases and the capture
      # lanes are private to the operator; sinexd reads them, never writes.
      readAnyFile = true;
      nats = {
        daemonPasswordFile = secrets.sinex-nats-daemon;
        producers.sinnix-shell = lib.mkIf shellExecution {
          passwordFile = secrets.sinex-nats-shell;
          readKindPrefixes = [
            "command.reported"
            "terminal.reported"
          ];
          readClasses = [ "guarded" ];
        };
      };
      session = {
        user = operator;
        stateDir = "${root}/session";
        passwordFile = secrets.sinex-nats-session;
      };
      backup = lib.mkIf restic.enable {
        repository = "${restic.root}/sinex";
        keysRepository = "${restic.root}/sinex-keys";
        passwordFile = secrets.restic-password;
        # The same restic as Polylogue's backup (flake/overlay/package/restic.nix).
        resticPackage = pkgs.restic;
        # A run takes four to five minutes.
        startAt = "*-*-* 04,10,16,22:30:00";
      };
    };

    programs.zsh.interactiveShellInit = lib.mkIf cfg.executionCapture (
      lib.mkBefore ''
        export SINEX_EXECUTION_CAPTURE=1
      ''
    );

    # Leave the rest of the working set to the kernel page cache: a 1GB
    # shared cache rather than Sinex's 4GB default. Ordinary shared memory
    # avoids setting aside a huge-page pool at boot. WAL sizing limits
    # checkpoint frequency.
    services.sinex.database = {
      sharedBuffers = "1GB";
      # Per sort or hash node; with ~15 Sinex connections this bounds query
      # memory to a few GB on a 31 GiB desktop.
      workMem = "32MB";
      # Per-statement counters; the module preloads pg_stat_statements.
      statementStatistics.enable = true;
    };
    # Settings Sinex's module has no option for. Logging large temp files
    # identifies queries that spill.
    services.postgresql.settings = {
      log_temp_files = "16MB";
      track_io_timing = true;
      # Release query work and its transaction when the owning client exits.
      client_connection_check_interval = "1s";
      # Parallel workers multiply every sort and hash budget per query; after a
      # replay, concurrent derivation feed reads used about 1.2 GiB each and
      # pushed the host into swap. Each query runs in one process.
      max_parallel_workers_per_gather = 0;
      hash_mem_multiplier = 1.0;
    };

    # The daemon user owns its two repositories and runs every snapshot.
    sinnix.backup.restic.repositoryDirectories = lib.mkIf restic.enable (
      map
        (path: {
          inherit path;
          inherit (config.services.sinex) user group;
        })
        [
          config.services.sinex.backup.repository
          config.services.sinex.backup.keysRepository
          restoreScratch
        ]
    );

    systemd.tmpfiles.rules =
      sqliteIndexRules
      # Realm's root is private to the operator; the daemon user may only
      # pass through it to reach the repositories. The mask is set so that
      # core.nix's mode on the same directory cannot cut the entry.
      ++ lib.optional (
        restic.enable && lib.hasPrefix "${config.sinnix.paths.realmRoot}/" restic.root
      ) "a+ ${config.sinnix.paths.realmRoot} - - - - u:${config.services.sinex.user}:--x,m::--x"
      # The operator's health sweep stats the backup receipts by name; it may
      # pass through the private artifact directory but not list or read it.
      ++ lib.optional restic.enable "a+ ${config.services.sinex.backup.artifactDir} - - - - u:${operator}:--x,m::--x";
    sinnix.persistence.home.directories = lib.optional (lib.hasPrefix "${config.users.users.${operator}.home}/" config.services.sinex.session.stateDir) (
      lib.removePrefix "${config.users.users.${operator}.home}/" config.services.sinex.session.stateDir
    );

    sinnix.runtime.units = {
      sinexd = {
        unit = "sinexd.service";
        notifyOnFailure = true;
      };
      sinex-nats = {
        unit = "sinex-nats.service";
        notifyOnFailure = true;
      };
      sinex-capture-journald = {
        unit = "sinex-capture-journald.service";
        notifyOnFailure = true;
      };
      # PostgreSQL serves only Sinex on this host.
      postgresql = {
        unit = "postgresql.service";
        notifyOnFailure = true;
      };
      # The session producer waits on sinexd's acknowledgment of each frame.
      sinex-session = {
        unit = "sinex-session.service";
        manager = "user";
        notifyOnFailure = true;
      };
    }
    # A receipt not rewritten within its budget means the job stopped
    # running. latest-complete.json is a link replaced when a pair completes;
    # the sweep reads the link's own time. The restore check runs monthly, so
    # one late run is not stale.
    // lib.genAttrs backupUnits (
      name:
      let
        receipt =
          {
            sinex-backup = {
              file = "latest-complete.json";
              staleAfterSeconds = 30 * 3600;
            };
            sinex-backup-restore-check = {
              file = "latest-restore-check.json";
              staleAfterSeconds = 35 * 86400;
            };
          }
          .${name} or null;
      in
      {
        unit = "${name}.service";
        notifyOnFailure = true;
        captures = lib.optional (receipt != null) {
          inherit name;
          inherit (receipt) staleAfterSeconds;
          path = "${config.services.sinex.backup.artifactDir}/${receipt.file}";
          eventDriven = true;
        };
      }
    );

    # services.sinex.session owns the user unit, including unlimited retries.
    # Slow retries on this host and stage files on the store filesystem.
    systemd.user.services.sinex-session = {
      stopIfChanged = false;
      # Source discovery reads WAYLAND_DISPLAY once at start. The compositor
      # imports it into the user manager before graphical-session.target is
      # reached; starting earlier leaves clipboard, primary and screen
      # capture reporting "capture requires wayland" until a restart.
      after = [ "graphical-session.target" ];
      environment = {
        TMPDIR = "${config.services.sinex.session.stateDir}/tmp";
      }
      // lib.optionalAttrs cfg.executionCapture {
        SINEX_EXECUTION_CAPTURE = "1";
      };
      serviceConfig.RestartSec = lib.mkForce "10s";
    };

    systemd.services = {
      # Statement counters are cluster-wide. Keep their reporting view in
      # the maintenance database, outside the Sinex application schema.
      postgresql-setup.unitConfig = hold;
      sinex-schema-upgrade.unitConfig = hold;
      # Keep serving during activation. Restart the changed dependency
      # chain together after daemon-reload. None needs an old ExecStop
      # script. The session and journal producers can spool independently.
      sinex-db-setup.stopIfChanged = false;
      sinex-nats.stopIfChanged = false;
      sinexd.stopIfChanged = false;
      sinex-db-setup.unitConfig = hold;
      sinex-db-setup.postStart = ''
        ${config.services.postgresql.package}/bin/psql -X -w -d postgres -v ON_ERROR_STOP=1 \
          -c 'CREATE EXTENSION IF NOT EXISTS pg_stat_statements'
      '';

      postgresql = {
        unitConfig = hold;
        serviceConfig = {
          # Shutdown and recovery checkpoints can write gigabytes of WAL; the timeout must cover both.
          TimeoutSec = lib.mkForce 1800;
        };
      };
      sinexd.unitConfig = hold;
      # Exit 78 is the refusal of an older schema. The switch shows a failed
      # unit's recent journal, so the operator sees the procedure there.
      sinexd.postStop = ''
        if [ "''${EXIT_CODE:-}" = exited ] && [ "''${EXIT_STATUS:-}" = 78 ]; then
          echo "sinexd waits for its schema upgrade; the boot default already holds this build. Run:"
          echo "  sudo systemctl stop sinexd && sudo systemctl start sinex-schema-upgrade && sudo systemctl start sinexd"
        fi
      '';
      sinex-nats.unitConfig = hold;
      sinex-capture-journald = {
        stopIfChanged = false;
        unitConfig.RequiresMountsFor = [ root ];
      };
    }
    // cutJobs
    // lib.genAttrs backupUnits (
      name:
      {
        requires = [ "restic-layout.service" ];
        after = [ "restic-layout.service" ];
        unitConfig = hold // {
          RequiresMountsFor = [
            root
            config.services.sinex.backup.artifactDir
          ];
        };
      }
      // lib.optionalAttrs (name == "sinex-backup-restore-check") {
        startAt = "*-*-15 07:30:00";
        after = [
          "restic-layout.service"
          "sinex-backup.service"
        ];
        # The check unpacks the snapshot and loads its database, together
        # larger than the live one. On the state volume that took the space
        # btrfs needs to give its metadata room, and every writer there
        # waited for seconds.
        serviceConfig = {
          BindPaths = [
            "${restoreScratch}:${config.services.sinex.stateDir}/backup-restore-check"
          ];
        }
        # Unlimited, it starved other programs of both drives.
        // lib.genAttrs [ "IOReadBandwidthMax" "IOWriteBandwidthMax" ] (_: [
          "${config.sinnix.paths.realmRoot} 150M"
          "${config.sinnix.paths.developmentVolume} 150M"
        ]);
      }
    );
    # A run missed while the machine was off starts at the next boot. The
    # restore check runs monthly between backups, after any backup queued with
    # it: restic's check in the backup takes the repository's exclusive lock.
    systemd.timers =
      cutJobs
      // lib.genAttrs [ "sinex-backup" "sinex-backup-restore-check" ] (
        _:
        lib.mkIf restic.enable {
          unitConfig = hold;
          timerConfig.Persistent = true;
        }
      );
  };
}
