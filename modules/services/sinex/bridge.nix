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
# two restic repositories (main, keys) under sinnix.backup.restic.root, daily
# at idle priority. modules/backup-restic.nix owns that directory.
#
# Sinex's module sets restartIfChanged on sinexd and sinex-nats, so an
# activation that changes either unit (a Sinex bump changes sinexd's start
# script; a resource change here changes its unit) restarts it. Check the
# running binary after a deploy.
{
  config,
  helpers,
  inputs,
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
  # The published pin advertises all session-socket kinds even in its
  # restricted execution mode. Patch only the session binary until the
  # upstream fix ships; every other binary stays on the signed product pin.
  patchExecutionProducer =
    shellExecution && (inputs.sinex.rev or "") == "5541bec3b4d4595f51bee0fabcb98b7875ff98dd";
  pinnedSinex = inputs.sinex.packages.${pkgs.stdenv.hostPlatform.system}.default;
  scopedSession = pinnedSinex.overrideAttrs (old: {
    pname = "sinex-execution-session";
    patches = (old.patches or [ ]) ++ [ ./execution-publication.patch ];
    cargoExtraArgs = "--locked -p sinex-session --bin sinex-session";
    preBuild = "";
  });
  scopedSinex = pkgs.runCommand "sinex-with-scoped-execution-session" { } ''
    mkdir -p "$out/bin"
    for entry in ${pinnedSinex}/*; do
      if [ "''${entry##*/}" != bin ]; then
        ln -s "$entry" "$out/"
      fi
    done
    for entry in ${pinnedSinex}/bin/*; do
      if [ "''${entry##*/}" != sinex-session ]; then
        ln -s "$entry" "$out/bin/"
      fi
    done
    ln -s ${scopedSession}/bin/sinex-session "$out/bin/sinex-session"
  '';

  root = "/var/lib/sinex-current";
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
  # Retry indefinitely with backoff after I/O stalls or startup failures while producers spool frames.
  restartForever = {
    StartLimitIntervalSec = 0;
    RestartSec = "10s";
    RestartSteps = 6;
    RestartMaxDelaySec = "5min";
  };
in
{
  config = lib.mkIf (options.services ? sinex && cfg.enable) {
    assertions = lib.optional shellExecution {
      assertion = config.age.secrets ? sinex-nats-shell;
      message = "Sinnix Shell execution capture requires its dedicated Sinex reader credential.";
    };

    system.build.scopedSinexSession = lib.mkIf patchExecutionProducer scopedSession;

    services.sinex = {
      enable = true;
      package = lib.mkIf patchExecutionProducer scopedSinex;
      stateDir = "${root}/daemon";
      # The PostgreSQL build and extensions Sinex's package is tested with.
      database.package = inputs.sinex.packages.${pkgs.stdenv.hostPlatform.system}.postgresql;
      database.dataDir = "${root}/postgresql";
      # Shell histories, browser and ActivityWatch databases and the capture
      # lanes are private to the operator; sinexd reads them, never writes.
      readAnyFile = true;
      nats = {
        daemonPasswordFile = secrets.sinex-nats-daemon;
        producers.polylogue.passwordFile = secrets.sinex-nats-polylogue;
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
        startAt = "*-*-* 04:30:00";
      };
    };

    programs.zsh.interactiveShellInit = lib.mkIf cfg.executionCapture (
      lib.mkBefore ''
        export SINEX_EXECUTION_CAPTURE=1
      ''
    );

    # Leave the rest of the working set to the kernel page cache. Ordinary
    # shared memory avoids setting aside a huge-page pool at boot. WAL sizing
    # limits checkpoint frequency, and logging large temp files identifies
    # queries that spill.
    services.postgresql.settings = {
      shared_buffers = "1GB";
      huge_pages = "off";
      effective_cache_size = "12GB";
      work_mem = "64MB";
      maintenance_work_mem = "512MB";
      max_wal_size = "16GB";
      checkpoint_timeout = "30min";
      log_temp_files = "16MB";
      shared_preload_libraries = "timescaledb,pg_stat_statements";
      track_io_timing = true;
      # Release query work and its transaction when the owning client exits.
      client_connection_check_interval = "1s";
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
        ]
    );

    systemd.tmpfiles.rules =
      sqliteIndexRules
      # Realm's root is private to the operator; the daemon user may only
      # pass through it to reach the repositories. The mask is set so that
      # core.nix's mode on the same directory cannot cut the entry.
      ++ lib.optional (
        restic.enable && lib.hasPrefix "${config.sinnix.paths.realmRoot}/" restic.root
      ) "a+ ${config.sinnix.paths.realmRoot} - - - - u:${config.services.sinex.user}:--x,m::--x";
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
    // lib.genAttrs backupUnits (name: {
      unit = "${name}.service";
      notifyOnFailure = true;
    });

    # services.sinex.session owns the user unit, including unlimited retries.
    # Slow retries on this host and stage files on the store filesystem.
    systemd.user.services.sinex-session = {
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
      sinex-db-setup.postStart = ''
        ${config.services.postgresql.package}/bin/psql -X -w -d postgres -v ON_ERROR_STOP=1 \
          -c 'CREATE EXTENSION IF NOT EXISTS pg_stat_statements'
      '';

      postgresql = {
        unitConfig.RequiresMountsFor = [ root ];
        serviceConfig = {
          # Shutdown and recovery checkpoints can write gigabytes of WAL; the timeout must cover both.
          TimeoutSec = lib.mkForce 1800;
        };
      };
      sinexd = {
        unitConfig = {
          RequiresMountsFor = [ root ];
          StartLimitIntervalSec = lib.mkForce restartForever.StartLimitIntervalSec;
        };
        serviceConfig = {
          RestartSec = lib.mkForce restartForever.RestartSec;
          inherit (restartForever) RestartSteps RestartMaxDelaySec;
        };
      };
      sinex-nats = {
        unitConfig = {
          RequiresMountsFor = [ root ];
          StartLimitIntervalSec = lib.mkForce restartForever.StartLimitIntervalSec;
        };
        serviceConfig = {
          RestartSec = lib.mkForce restartForever.RestartSec;
          inherit (restartForever) RestartSteps RestartMaxDelaySec;
        };
      };
      sinex-capture-journald = {
        unitConfig.RequiresMountsFor = [ root ];
      };
    }
    // lib.genAttrs backupUnits (_: {
      requires = [ "restic-layout.service" ];
      after = [ "restic-layout.service" ];
      unitConfig.RequiresMountsFor = [
        root
        config.services.sinex.backup.artifactDir
      ];
    });
    # A run missed while the machine was off starts at the next boot.
    systemd.timers = lib.mkIf restic.enable { sinex-backup.timerConfig.Persistent = true; };
  };
}
