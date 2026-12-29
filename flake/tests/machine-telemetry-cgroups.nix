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

      evaluated = evalTestSpec system (mkFeatureTest {
        name = "machine-telemetry-cgroups";
        feature = "sinnix.services.machine-telemetry.enable";
        extraModules = [ { sinnix.backup.enable = lib.mkForce false; } ];
        assertions = _: [ ];
      });
      pools = lib.attrNames evaluated.config.sinnix.services.agentctl.pools;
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
            python3 - <<'PY'
            import shlex
            from pathlib import Path

            args = shlex.split(Path("exec-start").read_text())
            unit_args = args[args.index("--units") + 1]
            declared_units = Path("declared-units").read_text().strip().split(",")
            units = unit_args.split(",") if unit_args else []
            assert units == list(dict.fromkeys(declared_units)), (units, declared_units)

            # Compare whole arguments, including scope and the parent of each
            # slice. Substring matches would accept a path with an extra suffix.
            root = Path("/user.slice/user-1000.slice/user@1000.service")
            expected = {
                "agent-budget": "agent.slice",
                "agent": "agent-cli.slice",
                "agenttool": "agent-tool.slice",
                "agentctl-work": "agent-ctl.slice",
                "app": "app.slice",
                "background": "background.slice",
                "desktop": "desktop.slice",
                "session": "session.slice",
                "desktop-shell": "desktop-shell.slice",
            }
            for pool in ${builtins.toJSON pools}:
                expected[f"agentctl-pool-{pool}"] = f"agent-ctl-{pool}.slice"
            groups = {}
            for spec in args[args.index("--cgroups") + 1].split(","):
                label, scope, path = spec.split("|")
                assert scope == "user" and label not in groups, spec
                groups[label] = Path(path)
            assert groups["user.nix-build"] == root / "nix-build.slice"
            for label, leaf in expected.items():
                path = groups["user." + label]
                assert path.name == leaf, (label, path)
                while path != root:
                    parent, _, _ = path.stem.rpartition("-")
                    if not parent:
                        assert path.parent == root, path
                        break
                    assert path.parent.name == parent + ".slice", path
                    path = path.parent
            PY
            touch "$out"
          '';
    };
}
