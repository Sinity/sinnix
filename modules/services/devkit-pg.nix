# devkit-pg: the per-user PostgreSQL that devkit (Sinity/polylogue-sinex-common)
# uses for compile-time SQL checks and test databases in Polylogue and Sinex.
#
# Everything in it is disposable: devkit rebuilds each project's schema
# database from source when it is missing, drops each test database when its
# test ends, and drops what killed tests left behind at the start of every
# run. The dedicated /run/devkit-pg tmpfs loses its data at reboot; no caller
# may depend on persistence. Its 2 GiB limit covers the measured 1.125 GB
# cluster plus about 0.9 GiB headroom. This is up to 2 GiB resident RAM, in
# addition to PostgreSQL process memory. noswap prevents tmpfs from filling
# zram; exhaustion reports ENOSPC instead of growing onto disk. Larger test
# populations must reduce concurrency or reap databases, not raise the cap
# casually on this 32 GiB workstation.
#
# Clients use the Unix socket in $XDG_RUNTIME_DIR/devkit/pg.
# This service never opens the live database under /realm/state/sinex.
{
  mkServiceModule,
  lib,
  pkgs,
  helpers,
  inputs,
  ...
}@args:
let
  inherit (helpers.data) runtimeDefaults;
  # Sinex qualifies its PostgreSQL and extension combination as one package.
  postgres = inputs.sinex.packages.${pkgs.stdenv.hostPlatform.system}.postgresql;
  dataDir = "/run/devkit-pg";
  prepareCluster = pkgs.writeShellScript "sinnix-devkit-pg-prepare" ''
    set -eu
    if ! ${lib.getExe' pkgs.util-linux "findmnt"} --mountpoint ${dataDir} --types tmpfs --options noswap --noheadings >/dev/null; then
      echo "devkit-pg requires the size-capped noswap tmpfs at ${dataDir}" >&2
      exit 1
    fi
    data="${dataDir}/data"
    package_marker="$data/.devkit-postgresql"
    if [ -L "$data" ]; then
      echo "devkit-pg refuses a symlink at the disposable data directory" >&2
      exit 1
    fi
    if [ -f "$data/PG_VERSION" ] &&
       [ "$(${pkgs.coreutils}/bin/readlink -- "$package_marker" || true)" = "${postgres}" ]; then
      exit 0
    fi
    # The mount guard confines this to the disposable test cluster.
    # Major-version compatibility does not preserve extension SQL versions.
    if ! mounts=$(${lib.getExe' pkgs.util-linux "findmnt"} --mountpoint ${dataDir} --submounts --raw --noheadings --output TARGET) ||
       [ "$mounts" != "${dataDir}" ]; then
      echo "devkit-pg refuses to reset a test cluster with additional mounts" >&2
      exit 1
    fi
    ${pkgs.coreutils}/bin/rm -rf --one-file-system -- "$data"
    ${postgres}/bin/initdb --no-sync --no-locale --auth=trust --data-checksums -D "$data" >/dev/null
    ${pkgs.coreutils}/bin/ln -s -- "${postgres}" "$package_marker"
  '';
in
mkServiceModule {
  name = "devkit-pg";
  description = "Disposable per-user PostgreSQL for Polylogue and Sinex development";
  surface = {
    unit = "sinnix-devkit-pg.service";
    manager = "user";
    notifyOnFailure = true;
  };
  configFn =
    { config, ... }:
    let
      uid = toString config.users.users.${config.sinnix.user.name}.uid;
    in
    {
      environment.systemPackages = [ postgres ];
      fileSystems.${dataDir} = {
        device = "tmpfs";
        fsType = "tmpfs";
        options = [
          "size=2G"
          "noswap"
          "mode=0700"
          "uid=${uid}"
          "nodev"
          "nosuid"
          "noexec"
          # The system manager must mount this before starting user units.
          "x-systemd.before=user@${uid}.service"
        ];
      };
      systemd.user.services.sinnix-devkit-pg = {
        description = "Disposable PostgreSQL for devkit (socket in %t/devkit/pg)";
        wantedBy = [ "default.target" ];
        serviceConfig = lib.sinnix.mkRuntimeServiceConfig {
          runtimeInventory = config.sinnix.runtime.inventory;
          unit = "sinnix-devkit-pg.service";
          manager = "user";
          overrides = {
            Type = "notify";
            # Test databases are agent work: agent priority, killed first.
            Slice = "agent-tool.slice";
            OOMScoreAdjust = runtimeDefaults.agentOomScoreAdjust.work;
            RuntimeDirectory = "devkit/pg";
            RuntimeDirectoryMode = "0700";
            ExecStartPre = [ prepareCluster ];
            ExecStart = lib.concatStringsSep " " [
              "${postgres}/bin/postgres"
              "-D ${dataDir}/data"
              "-k %t/devkit/pg"
              "-c listen_addresses="
              "-c fsync=off"
              "-c synchronous_commit=off"
              "-c full_page_writes=off"
              # No replication or archive consumers exist for disposable tests.
              "-c wal_level=minimal"
              "-c max_wal_senders=0"
              "-c archive_mode=off"
              "-c checkpoint_timeout=1h"
              "-c checkpoint_completion_target=0.9"
              "-c min_wal_size=64MB"
              "-c max_wal_size=256MB"
              "-c wal_init_zero=off"
              "-c wal_recycle=off"
              "-c shared_buffers=64MB"
              "-c max_connections=300"
              "-c shared_preload_libraries=timescaledb"
              "-c timescaledb.telemetry_level=off"
              "-c timescaledb.enable_chunk_skipping=on"
            ];
            Restart = "on-failure";
            RestartSec = "5s";
          };
        };
      };
    };
} args
