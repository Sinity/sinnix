# Provably fails when: sinnix-observe stops classifying a gap it can see in
# its inputs (a sampled process without a cgroup),
# drops a source from the merged report, or changes the report schema without
# the consumers being updated.
#
# sinnix-observe packaged CLI check with Polylogue status outcomes and
# `below` cgroup and process fixtures.
{ inputs, ... }:
{
  perSystem =
    {
      system,
      sinnixScriptRegistry,
      ...
    }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      sinnixObserve = sinnixScriptRegistry.packageSet.sinnix-runtime;
      lib = inputs.nixpkgs.lib;
      testLib = import ../test-lib.nix { inherit inputs lib; };
      generationLogCheck =
        name: revision: expected:
        let
          dataDir = "/build/generation-${name}";
          evaluated = testLib.evalTestSpec system (
            testLib.mkServiceTest {
              name = "generation-${name}";
              service = "machine-telemetry";
              extraModules = [
                {
                  system.configurationRevision = revision;
                  sinnix.paths.machineRoot = dataDir;
                }
              ];
              assertions = _: [ ];
            }
          );
          activation = pkgs.writeShellScript "generation-${name}" evaluated.config.system.activationScripts.lynchpinGenerationLog.text;
        in
        pkgs.runCommand "telemetry-generation-${name}" { inherit expected; } ''
          ${activation}
          ${pkgs.jq}/bin/jq -e --arg expected "$expected" '.sinnix_revision == $expected' ${dataDir}/generations.jsonl
          touch "$out"
        '';

      sinnixObserveRuntime =
        pkgs.runCommand "sinnix-observe-runtime-check"
          {
            nativeBuildInputs = [
              pkgs.coreutils
              pkgs.gnugrep
              pkgs.jq
            ];
          }
          ''
            export HOME="$TMPDIR/home"
            mkdir -p "$HOME"

            cat > "$TMPDIR/polylogue" <<'EOF'
            #!/bin/sh
            [ "$*" = "status --json" ] || exit 2
            status='{"pid":1002,"uptime_seconds":60,"busy":false,"caught_up":true,"full_scans":3,"last_report":{"inputs_seen":10,"inputs_changed":2,"bytes_read":4096,"messages_written":5,"seconds":0.5,"errors":[]},"store":{"sessions":7,"messages":70,"stored_bytes":4096},"running":{"sessions":[{"cwd":"/fixture/private-detail"}]}}'
            case "$POLYLOGUE_FIXTURE" in
              ok)
                printf '{"outcome":"ok","value":%s}\n' "$status"
                ;;
              failed)
                printf '{"outcome":"error","error":{"kind":"not_running","message":"private-detail"}}\n'
                echo 'private-detail' >&2
                exit 6
                ;;
              *)
                printf '{"outcome":"degraded","value":%s,"missing":["private-detail"]}\n' "$status"
                exit 5
                ;;
            esac
            EOF
            chmod +x "$TMPDIR/polylogue"
            export SINNIX_OBSERVE_POLYLOGUE="$TMPDIR/polylogue"

            cat > "$TMPDIR/below-cgroup.tsv" <<'EOF'
            2026-05-03T12:00:10Z	worker	/user.slice/user-1000.slice/user@1000.service/build.slice/worker.scope	120.0	536870912	104857600	7.5	0.0
            2026-05-03T12:00:11Z	polylogue	/user.slice/user-1000.slice/user@1000.service/live.slice/polylogue-live.service	30.0	268435456	20971520	1.5	0.0
            EOF
            cat > "$TMPDIR/below-process.tsv" <<'EOF'
            2026-05-03T12:00:10Z	1001	worker	S	/user.slice/user-1000.slice/user@1000.service/build.slice/worker.scope	104857600	536870912	120.0	worker check
            2026-05-03T12:00:11Z	1002	polylogue	S	/user.slice/user-1000.slice/user@1000.service/live.slice/polylogue-live.service	20971520	268435456	30.0	polylogue daemon
            2026-05-03T12:00:12Z	1003	worker	S		0	1048576	1.0	worker inspect
            EOF

            SINNIX_OBSERVE_BELOW_CGROUP_TSV="$TMPDIR/below-cgroup.tsv" \
            SINNIX_OBSERVE_BELOW_PROCESS_TSV="$TMPDIR/below-process.tsv" \
              ${sinnixObserve}/bin/sinnix-observe \
                --offline --format json --since '1 day ago' --duration '1 day' --limit 5 \
                > "$TMPDIR/report.json"

            jq -e '
              .schema == "sinnix-observe-v1" and
              (.workload_rows | any(.source == "polylogue.daemon" and .project == "polylogue" and
                .unit == "polylogue-live.service" and .outcome == "degraded" and
                .metrics.last_report_messages_written == 5 and
                (.below.process_peaks | any(.pid == 1002)) and
                (.below.cgroup_peaks | any(.cgroup | endswith("/polylogue-live.service"))))) and
              (.workload_rows | any(.source == "below.process" and .pid == 1001 and
                .slice == "build.slice" and .unit == "worker.scope" and (.cgroup | endswith("/worker.scope")))) and
              (.workload_rows | any(.source == "below.process" and .project == "polylogue" and
                .slice == "live.slice" and .unit == "polylogue-live.service")) and
              (.gaps_summary."below.process.lacks_cgroup" == 1) and
              (.gaps_summary."polylogue.status.degraded" == 1)
            ' "$TMPDIR/report.json" >/dev/null

            SINNIX_OBSERVE_BELOW_CGROUP_TSV="$TMPDIR/below-cgroup.tsv" \
            SINNIX_OBSERVE_BELOW_PROCESS_TSV="$TMPDIR/below-process.tsv" \
              ${sinnixObserve}/bin/sinnix-observe \
                --offline --format human --since '1 day ago' --duration '1 day' --limit 5 \
                > "$TMPDIR/report.txt"

            grep -q '== workload rows ==' "$TMPDIR/report.txt"
            grep -Eq 'below.process +build\.slice +worker gaps=0' "$TMPDIR/report.txt"
            grep -q 'below.process.lacks_cgroup' "$TMPDIR/report.txt"
            grep -q 'unit=polylogue-live.service outcome=degraded' "$TMPDIR/report.txt"
            grep -q 'last report: .*messages_written=5' "$TMPDIR/report.txt"

            for fixture in ok degraded failed; do
              POLYLOGUE_FIXTURE="$fixture" \
                ${sinnixObserve}/bin/sinnix-observe --offline --format json --section ingestion \
                > "$TMPDIR/ingestion.json"
              jq -e --arg fixture "$fixture" '
                .polylogue_status as $status |
                if $fixture == "failed" then
                  $status.available == false and $status.outcome == "unavailable" and
                  $status.returncode == 6 and $status.gaps == ["polylogue.status.failed"]
                else
                  $status.available and $status.outcome == $fixture and
                  $status.store.sessions == 7 and $status.last_report.messages_written == 5
                end
              ' "$TMPDIR/ingestion.json" >/dev/null
              if grep -q 'private-detail' "$TMPDIR/ingestion.json"; then
                exit 1
              fi
            done

            touch "$out"
          '';
    in
    {
      checks = {
        sinnix-observe-runtime = sinnixObserveRuntime;
        telemetry-generation-unknown = generationLogCheck "unknown" null "unknown";
        telemetry-generation-known = generationLogCheck "known" "fixture-revision" "fixture-revision";
      };
    };
}
