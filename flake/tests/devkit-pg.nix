# Evaluate the deployed mount/unit and smoke-test their PostgreSQL command.
{ inputs, ... }:
{
  perSystem =
    { pkgs, ... }:
    let
      inherit (inputs.nixpkgs) lib;
      host = inputs.self.nixosConfigurations.sinnix-prime.config;
      service = host.systemd.user.services.sinnix-devkit-pg.serviceConfig;
      mount = host.fileSystems."/run/devkit-pg";
      manager =
        host.systemd.units."user@${toString host.users.users.${host.sinnix.user.name}.uid}.service";
      findmnt = lib.getExe' pkgs.util-linux "findmnt";
      pre = builtins.head service.ExecStartPre;
      # Preserve the exact server settings, replacing only isolated smoke paths.
      command =
        lib.replaceStrings [ "/run/devkit-pg/data" "%t/devkit/pg" ] [ "$TMPDIR/data" "$TMPDIR/socket" ]
          service.ExecStart;
      postgres = inputs.sinex.packages.${pkgs.stdenv.hostPlatform.system}.postgresql;
    in
    {
      checks.devkit-pg =
        assert mount.fsType == "tmpfs";
        assert lib.all (option: builtins.elem option mount.options) [
          "size=2G"
          "noswap"
          "mode=0700"
          "nodev"
          "nosuid"
          "noexec"
          "uid=${toString host.users.users.${host.sinnix.user.name}.uid}"
          "x-systemd.before=user@${toString host.users.users.${host.sinnix.user.name}.uid}.service"
        ];
        # Force the native user-manager drop-in too: do not replace its template.
        assert manager.overrideStrategy == "asDropin";
        assert lib.hasInfix "X-RestartIfChanged=false" manager.text;
        assert lib.hasInfix "tmpfs /run/devkit-pg tmpfs size=2G,noswap" host.environment.etc.fstab.text;
        assert service.Slice == "agent-service.slice";
        assert host.services.postgresql.finalPackage.outPath == postgres.outPath;
        assert lib.hasPrefix "${postgres}/bin/postgres " service.ExecStart;
        assert lib.hasInfix "-D /run/devkit-pg/data" service.ExecStart;
        assert builtins.length service.ExecStartPre == 1;
        pkgs.runCommand "devkit-pg-check"
          {
            nativeBuildInputs = [
              postgres
              pkgs.util-linux
            ];
          }
          ''
            # A missing mount must fail before initdb can fall back to disk.
            substitute ${pre} "$TMPDIR/guard" --replace-fail '/run/devkit-pg' "$TMPDIR/absent"
            if ${pkgs.runtimeShell} "$TMPDIR/guard" >guard.log 2>&1; then
              echo "accepted an absent tmpfs" >&2
              exit 1
            fi
            grep -F 'requires the size-capped noswap tmpfs' guard.log
            # The Nix sandbox cannot mount tmpfs. Exercise the remaining
            # preparation with fixture-owned data and controlled mount results.
            cat >"$TMPDIR/findmnt" <<'SH'
            #!${pkgs.runtimeShell}
            if [[ " $* " == *" --submounts "* ]]; then
              printf '%s\n' /run/devkit-pg
              if [[ -n "''${DEVKIT_TEST_MOUNT:-}" ]]; then
                printf '%s\n' "$DEVKIT_TEST_MOUNT"
              fi
            fi
            SH
            chmod +x "$TMPDIR/findmnt"
            substitute ${pre} "$TMPDIR/prepare" \
              --replace-fail '/run/devkit-pg/data' "$TMPDIR/data" \
              --replace-fail '${findmnt}' "$TMPDIR/findmnt"
            chmod +x "$TMPDIR/prepare"
            mkdir "$TMPDIR/socket" "$TMPDIR/unowned"
            touch "$TMPDIR/unowned/preserved"
            ln -s "$TMPDIR/unowned" "$TMPDIR/data"
            if "$TMPDIR/prepare"; then
              echo "accepted a symlink in place of the disposable cluster" >&2
              exit 1
            fi
            test -f "$TMPDIR/unowned/preserved"
            unlink "$TMPDIR/data"
            mkdir "$TMPDIR/data"
            printf '18\n' >"$TMPDIR/data/PG_VERSION"
            ln -s "$TMPDIR/other-postgresql-18" "$TMPDIR/data/.devkit-postgresql"
            touch "$TMPDIR/data/obsolete-fixture" "$TMPDIR/outside-cluster"
            for mount in /run/devkit-pg/data /run/devkit-pg/data/nested; do
              if DEVKIT_TEST_MOUNT="$mount" "$TMPDIR/prepare"; then
                echo "accepted an overmount while resetting the disposable cluster" >&2
                exit 1
              fi
              test -f "$TMPDIR/data/obsolete-fixture"
            done
            "$TMPDIR/prepare"
            test ! -e "$TMPDIR/data/obsolete-fixture"
            test -f "$TMPDIR/outside-cluster"
            test "$(readlink "$TMPDIR/data/.devkit-postgresql")" = "${postgres}"
            touch "$TMPDIR/data/retained-fixture"
            "$TMPDIR/prepare"
            test -f "$TMPDIR/data/retained-fixture"
            ${command} >server.log 2>&1 &
            server=$!
            trap 'kill "$server" 2>/dev/null || true; wait "$server" || true' EXIT
            export PGHOST="$TMPDIR/socket" PGDATABASE=postgres
            for attempt in $(seq 1 100); do
              if pg_isready -q; then break; fi
              if ! kill -0 "$server" 2>/dev/null; then cat server.log; exit 1; fi
              sleep 0.1
            done
            pg_isready
            psql -X -v ON_ERROR_STOP=1 <<'SQL'
            DO $$ BEGIN
              ASSERT current_setting('server_encoding') = 'UTF8';
              ASSERT current_setting('fsync') = 'off';
              ASSERT current_setting('synchronous_commit') = 'off';
              ASSERT current_setting('full_page_writes') = 'off';
              ASSERT current_setting('wal_level') = 'minimal';
              ASSERT current_setting('max_wal_senders') = '0';
              ASSERT current_setting('checkpoint_timeout') = '1h';
              ASSERT current_setting('max_wal_size') = '256MB';
            END $$;
            CREATE DATABASE fixture;
            \connect fixture
            CREATE EXTENSION timescaledb;
            CREATE EXTENSION vector;
            DO $$ BEGIN ASSERT vector_dims('[1,2,3]'::vector) = 3; END $$;
            CREATE TABLE sample (value integer);
            INSERT INTO sample VALUES (42);
            -- Its scheduler reconnects at any time and blocks a copy of the database.
            SELECT _timescaledb_functions.stop_background_workers();
            \connect postgres
            CREATE DATABASE file_clone TEMPLATE fixture STRATEGY FILE_COPY;
            CREATE DATABASE wal_clone TEMPLATE fixture STRATEGY WAL_LOG;
            \connect file_clone
            UPDATE sample SET value = 7;
            \connect wal_clone
            DO $$ BEGIN ASSERT (SELECT value FROM sample) = 42; END $$;
            -- Exercise the service default in a fresh connection. A stock
            -- compressor or a disabled byte limit leaves all six rows together.
            CREATE TABLE events (at timestamptz NOT NULL, payload jsonb NOT NULL);
            SELECT create_hypertable('events', by_range('at', INTERVAL '1 day'));
            ALTER TABLE events SET (timescaledb.compress, timescaledb.compress_orderby = 'at ASC');
            INSERT INTO events
            SELECT timestamptz '2026-01-01 00:00:00+00' + n * interval '1 second',
                   CASE WHEN n = 1 THEN jsonb_build_object('text', repeat('a', 65 * 1024 * 1024))
                        ELSE jsonb_build_object('n', n) END
            FROM generate_series(1, 6) n;
            SELECT compress_chunk(c) FROM show_chunks('events') c;
            DO $$
            DECLARE
              chunk regclass;
              batches int[];
            BEGIN
              SELECT oid INTO STRICT chunk FROM pg_class
              WHERE relnamespace = '_timescaledb_internal'::regnamespace
                AND relname LIKE '%chunk_compressed' AND relkind = 'r';
              EXECUTE format('SELECT array_agg(_ts_meta_count ORDER BY _ts_meta_count) FROM %s', chunk)
                INTO batches;
              ASSERT batches = ARRAY[1, 5], format('Unexpected compression batches: %s', batches);
            END $$;
            \connect fixture
            DO $$ BEGIN ASSERT (SELECT value FROM sample) = 42; END $$;
            \connect postgres
            DROP DATABASE file_clone;
            DROP DATABASE wal_clone;
            DROP DATABASE fixture;
            SQL
            touch "$out"
          '';
    };
}
