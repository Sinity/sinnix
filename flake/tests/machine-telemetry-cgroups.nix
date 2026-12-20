# The collector only records the cgroups it is told to sample, so a pool slice
# that is absent from `--cgroups` is not "low priority telemetry" -- it is
# unmeasurable. The telemetry module therefore derives the pool slices from
# the agentctl pool declarations.
#
# Provably fails when: a declared agentctl pool's slice stops reaching the
# collector, or when a pool's cgroup path stops
# nesting under its parent slice, or when the desktop slices fall out of the
# sampled set.
{ inputs, ... }:
let
  inherit (inputs.nixpkgs) lib;
in
{
  perSystem =
    { system, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      testLib = import ../test-lib.nix { inherit inputs lib; };
      inherit (testLib) evalTestSpec mkFeatureTest;

      # Read the expectation from the declared pools, not from a list restated
      # here: a new pool must fail this check until it is sampled.
      poolsEvaluated = evalTestSpec system (mkFeatureTest {
        name = "machine-telemetry-pools";
        feature = "sinnix.services.machine-telemetry.enable";
        assertions = _: [ ];
      });
      poolSliceNames = map (pool: "agent-ctl-${pool}") (
        lib.attrNames poolsEvaluated.config.sinnix.services.agentctl.pools
      );
      userSliceRoot = "/user.slice/user-1000.slice/user@1000.service";
      expectedPoolPath =
        name:
        "${userSliceRoot}/${
          lib.concatStringsSep "/" (
            lib.imap1 (
              index: _: "${lib.concatStringsSep "-" (lib.take index (lib.splitString "-" name))}.slice"
            ) (lib.splitString "-" name)
          )
        }";
      expectedSpecs =
        map (
          name: "user.agentctl-pool-${lib.removePrefix "agent-ctl-" name}|user|${expectedPoolPath name}"
        ) poolSliceNames
        ++ [
          "user.agent-budget|user|${userSliceRoot}/agent.slice"
          "user.agent|user|${userSliceRoot}/agent.slice/agent-cli.slice"
          "user.agenttool|user|${userSliceRoot}/agent.slice/agent-tool.slice"
          "user.agentctl-work|user|${userSliceRoot}/agent.slice/agent-ctl.slice"
          "user.app|user|${userSliceRoot}/app.slice"
          "user.session|user|${userSliceRoot}/session.slice"
          "user.desktop-shell|user|${userSliceRoot}/desktop.slice/desktop-shell.slice"
        ];

      spec = mkFeatureTest {
        name = "machine-telemetry-cgroups";
        feature = "sinnix.services.machine-telemetry.enable";
        extraModules = [ { sinnix.backup.enable = lib.mkForce false; } ];
        assertions =
          config:
          let
            rendered = toString config.systemd.services.machine-telemetry.serviceConfig.ExecStart;
          in
          map (want: {
            assertion = lib.hasInfix want rendered;
            message = "machine-telemetry must sample the cgroup spec ${want}; without it the slice cannot be sized from evidence";
          }) expectedSpecs;
      };
      evaluated = evalTestSpec system spec;
      renderedExecStart = toString evaluated.config.systemd.services.machine-telemetry.serviceConfig.ExecStart;
      declaredUnitArgs = lib.concatStringsSep "," (
        map (
          surface: "${surface.manager}:${surface.unit}"
        ) evaluated.config.sinnix.runtime.inventory.observedServices
      );
    in
    {
      checks.machine-telemetry-cgroups =
        pkgs.runCommand "machine-telemetry-cgroups-check"
          {
            nativeBuildInputs = [
              pkgs.python3
              pkgs.bash
              pkgs.jq
              pkgs.util-linux
            ];
          }
          ''
            # archive starts this helper by name. Check the actual unit PATH
            # before the owner fixture replaces its commands with stubs.
            grep '^export PATH=' ${toString evaluated.config.systemd.services.machine-telemetry-seal.serviceConfig.ExecStart} > seal-path
            (
              PATH=
              source ./seal-path
              sinnix-sqlite-backup --help >/dev/null
            )
            # The units' packaged scripts, without the PATH they pin, so the
            # fixtures' stub commands take effect.
            grep -v '^export PATH=' ${toString evaluated.config.systemd.services.machine-telemetry-seal.serviceConfig.ExecStart} > seal-owner
            grep -v '^export PATH=' ${toString evaluated.config.systemd.services.machine-telemetry-sqlite-backup.serviceConfig.ExecStart} > backup-owner
            # Sealing and the daily backup serialize on the maintenance lock.
            grep -q '\.maintenance\.lock' seal-owner
            grep -q '\.maintenance\.lock' backup-owner
            python3 ${./machine-telemetry-seal-owner.py} seal-owner
            python3 ${./machine-telemetry-backup-owner.py} backup-owner
            cat > exec-start <<'EOF_EXEC_START'
            ${renderedExecStart}
            EOF_EXEC_START
            cat > declared-units <<'EOF_UNITS'
            ${declaredUnitArgs}
            EOF_UNITS
            ${lib.concatMapStringsSep "\n" (want: ''
              grep -qF ${lib.escapeShellArg want} exec-start || {
                echo "FAIL: machine-telemetry does not sample ${want}"
                cat exec-start
                exit 1
              }
            '') expectedSpecs}
            python3 - <<'PY'
            import shlex
            from pathlib import Path

            args = shlex.split(Path("exec-start").read_text())
            unit_args = args[args.index("--units") + 1]
            declared_units = Path("declared-units").read_text().strip().split(",")
            units = unit_args.split(",") if unit_args else []
            assert units == list(dict.fromkeys(declared_units)), (units, declared_units)

            cgroup_args = args[args.index("--cgroups") + 1]
            specs = cgroup_args.split(",")
            labels = [spec.split("|", 1)[0] for spec in specs]
            assert len(labels) == len(set(labels)), labels
            assert "user.agentctl-work" in labels
            # The queue daemon and the job wrappers are in app.slice.
            assert "user.app" in labels
            PY
            touch "$out"
          '';
    };
}
