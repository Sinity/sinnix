# Exercise the rendered commands: failed discovery must never mean zero green checks.
{ inputs, ... }:
{
  perSystem =
    {
      pkgs,
      system,
      sinnixCommandRegistry,
      ...
    }:
    let
      fakeEvalJobs = pkgs.writeShellScriptBin "nix-eval-jobs" ''
        echo eval >> "$EVALUATION_LOG"
        [ "''${DISCOVERY_FAIL:-0}" = 0 ] || exit 7
        printf '%s\n' "$DISCOVERY_JOBS"
      '';
      fakeNix = pkgs.writeShellScriptBin "nix" ''
        case "$1" in
          build)
            echo build >> "$BUILD_CALLS"
            shift
            printf '%s\n' "$@" >> "$BUILD_LOG"
            exit "''${BUILD_STATUS:-0}"
            ;;
          *) exit 64 ;;
        esac
      '';
      registry = import ../command-registry.nix {
        inherit inputs system;
        pkgs = pkgs // {
          nix = fakeNix;
          nix-eval-jobs = fakeEvalJobs;
        };
        sinnixScriptRegistry.packageSet = { };
      };
      commands = map (name: "${registry.mkAppCommand name registry.appCommands.${name}}/bin/${name}") [
        "check"
        "check-master"
        "check-heavy"
        "check-all"
      ];
      activationRegistry = import ../command-registry.nix {
        inherit inputs system;
        pkgs = pkgs // {
          systemd = pkgs.symlinkJoin {
            name = "fake-systemd-activation";
            paths = [
              (pkgs.writeShellScriptBin "systemd-run" ''
                if [ "''${ACTIVATION_BEFORE_REGISTER:-0}" = 1 ]; then
                  for arg in "$@"; do
                    case "$arg" in --property=ConditionPathExists=*) marker="''${arg#*=}"; marker="''${marker#*=}" ;; esac
                  done
                  if [ ! -e "$marker" ]; then
                    echo 'start condition missing before interruption' >&2
                    exit 88
                  fi
                  touch "$ACTIVATION_ENTERED"
                  while [ ! -e "$ACTIVATION_RELEASE" ]; do sleep 0.1; done
                  if [ ! -e "$marker" ]; then
                    echo skipped-registration >> "$ACTIVATION_LOG"
                    touch "$ACTIVATION_REGISTER_RESULT"
                    exit 143
                  fi
                fi
                printf '%s\n' "$*" >> "$ACTIVATION_LOG"
                if [ "''${ACTIVATION_HANG:-0}" = 1 ]; then
                  while [ ! -e "$ACTIVATION_RELEASE" ]; do sleep 0.1; done
                fi
                exit "$ACTIVATION_STATUS"
              '')
              (pkgs.writeShellScriptBin "systemctl" ''
                printf 'stop %s\n' "$*" >> "$ACTIVATION_LOG"
              '')
            ];
          };
          nix = pkgs.writeShellScriptBin "nix" ''
            if [[ "$1" = eval ]]; then
              echo "/nix/store/fixture-$SINNIX_DEV_SHELL_REV"
            else
              echo unexpected-nix >> "$ACTIVATION_LOG"
              exit 99
            fi
          '';
          nh = pkgs.writeShellScriptBin "nh" ''
            set -eu
            test "$1 $2" = "os build"
            test "$4" = --no-rom
            test "$5" = --out-link
            ln -s "$TMPDIR/wrong-target" "$6"
          '';
        };
        sinnixScriptRegistry.packageSet = {
          sinnix-preflight = pkgs.writeShellScriptBin "sinnix-preflight" "exit 0";
        };
      };
      fakeSudo = pkgs.writeShellScriptBin "sudo" ''
        if [ "$1" = -n ]; then shift; fi
        exec "$@"
      '';
      activationExecutables = builtins.mapAttrs (
        name: package: "${package}/bin/${name}"
      ) activationRegistry.activationPackages;
      activationCases =
        pkgs.lib.concatMapStringsSep "\n"
          (
            name:
            let
              expectedArgv =
                {
                  switch = "sinnix-guarded-activate switch";
                  boot = "sinnix-guarded-activate boot";
                  test-system = "sinnix-guarded-activate test";
                  test-vm = "nixos-rebuild build-vm";
                }
                .${name};
            in
            "check_activation ${pkgs.lib.escapeShellArg name} ${
              pkgs.lib.escapeShellArg activationExecutables.${name}
            } ${pkgs.lib.escapeShellArg expectedArgv}"
          )
          [
            "switch"
            "boot"
            "test-system"
            "test-vm"
          ];
    in
    {
      checks.host-build-input =
        let
          build = sinnixCommandRegistry.mkAppCommand "build-system" sinnixCommandRegistry.appCommands.build-system;
        in
        pkgs.runCommand "host-build-input"
          {
            nativeBuildInputs = [
              (pkgs.lib.getBin pkgs.nix)
              build
            ];
          }
          ''
            # A separate local store and a tiny flake exercise the rendered
            # command and Nix's evaluation cache without a host or daemon.
            export HOME="$TMPDIR/home" NIX_REMOTE=local NIX_STORE_DIR="$TMPDIR/store"
            export NIX_STATE_DIR="$TMPDIR/state" NIX_LOG_DIR="$TMPDIR/log"
            export NIX_CONFIG="experimental-features = nix-command flakes
            substituters =
            build-users-group =
            sandbox = false"
            mkdir -p "$HOME" source
            export SINNIX_DEV_SHELL_SOURCE="$PWD/source" SINNIX_DEV_SHELL_REV=first
            export SINNIX_FLAKE_DIR="$PWD/other" SINNIX_SECRET_DECLARATIONS="$PWD/private.nix"
            printf '{}\n' > private-facts.json
            export SINNIX_PRIVATE_FACTS="$PWD/private-facts.json"
            echo '{ fixture.file = ./fixture.age; }' > private.nix
            echo original > fixture.age
            cp ${../host-input.nix} source/host-input.nix
            cp ${../host-input.json} source/host-input.json
            cat >source/flake.nix <<'EOF'
            {
              inputs.host-input = { url = "path:./host-input.json"; flake = false; };
              outputs = { self, host-input }:
                let
                  input = builtins.fromJSON (builtins.readFile host-input);
                  files = if input ? files then (import ./host-input.nix).declarations input.files
                    else import (builtins.getEnv "SINNIX_SECRET_DECLARATIONS");
                in {
                  nixosConfigurations.sinnix-prime.config.system.build.toplevel =
                    builtins.trace "evaluating fixture" (builtins.derivation {
                      name = "generation";
                      system = "${system}";
                      builder = "/bin/sh";
                      revision = input.revision or (builtins.getEnv "SINNIX_DEV_SHELL_REV");
                      inherit (files.fixture) file;
                      args = [ "-c" "read data < $file; echo $revision $data > $out" ];
                    });
                };
            }
            EOF
            nix flake lock "$PWD/source"
            SINNIX_DEV_SHELL_SOURCE="$(nix flake archive --json "$PWD/source" | ${pkgs.jq}/bin/jq -er .path)"
            first=$(build-system 2>first.log) || { cat first.log; exit 1; }
            grep -Fq 'evaluating fixture' first.log
            test "$(cat "$first")" = "first original"
            nix-store -q --references "$(nix-store -q --deriver "$first")" | grep -q -- "-fixture.age$"
            # Exercise nh's actual switch build invocation on the same store
            # source. Keep the fixture entirely outside the activation phase.
            ${sinnixCommandRegistry.hostBuildArgs}
            check_target() {
              ${pkgs.nh}/bin/nh os build "$_invoke_flake_dir#sinnix-prime" --no-rom --diff=never \
                --out-link "$PWD/result" -- "$@" >nh.log 2>&1 || { cat nh.log; exit 1; }
              test "$first" = "$(readlink -f result)"
            }
            check_target "''${nix_override_args[@]}"
            if grep -Fq 'evaluating fixture' nh.log; then exit 1; fi
            # Control: the former impure invocation evaluates again and must
            # produce exactly the same derivation and output.
            check_target --impure
            grep -Fq 'evaluating fixture' nh.log
            export SINNIX_DEV_SHELL_REV=next
            test "$(cat "$(build-system)")" = "next original"
            echo rotated > fixture.age
            test "$(cat "$(build-system)")" = "next rotated"
            touch "$out"
          '';
      checks.check-discovery =
        pkgs.runCommand "check-discovery" { REBUILD_GUARD = toString registry.rebuildGuard; }
          ''
            export SINNIX_FLAKE_DIR="$TMPDIR" BUILD_LOG="$TMPDIR/builds"
            export BUILD_CALLS="$TMPDIR/build-calls" EVALUATION_LOG="$TMPDIR/evaluations"
            one='{"attr":"one","drvPath":"/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-one.drv"}'
            two='{"attr":"two","drvPath":"/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-two.drv"}'
            good=$(printf '%s\n%s' "$one" "$two")
            failed=$(printf '%s\n%s' "$one" '{"attr":"two","error":"boom"}')
            unset AGENTCTL_PRINCIPAL AGENTCTL_OPERATION
            for command in ${pkgs.lib.escapeShellArgs commands}; do
              for malformed in "" '[]' '{}' 'null' 'invalid' '[1]' '{"attr":"","drvPath":"/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-one.drv"}' '{"attr":"one"}' '{"attr":"one","drvPath":1}' '{"attr":"one","drvPath":"relative.drv"}' '{"attr":"one","drvPath":"/nix/store/value"}' "$failed"; do
                : > "$BUILD_LOG"
                if DISCOVERY_JOBS="$malformed" "$command"; then
                  echo "invalid discovery succeeded: $malformed" >&2
                  exit 1
                fi
                test ! -s "$BUILD_LOG"
              done
              : > "$BUILD_LOG"
              if DISCOVERY_FAIL=1 DISCOVERY_JOBS="$good" "$command"; then
                echo "evaluation failure succeeded" >&2
                exit 1
              fi
              test ! -s "$BUILD_LOG"
              : > "$BUILD_LOG"
              : > "$BUILD_CALLS"
              : > "$EVALUATION_LOG"
              DISCOVERY_JOBS="$good" "$command"
              test "$(wc -l < "$BUILD_CALLS")" = 1
              expected_evaluations=1
              case "$command" in */check-all) expected_evaluations=2 ;; esac
              test "$(wc -l < "$EVALUATION_LOG")" = "$expected_evaluations"
              grep -Fxq '/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-one.drv^*' "$BUILD_LOG"
              grep -Fxq '/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-two.drv^*' "$BUILD_LOG"
              if BUILD_STATUS=9 DISCOVERY_JOBS="$good" "$command"; then
                echo "build failure succeeded" >&2
                exit 1
              fi
            done
            : > "$BUILD_LOG"
            DISCOVERY_JOBS="$good" ${builtins.head commands} --no-build
            test ! -s "$BUILD_LOG"
            : > "$BUILD_LOG"
            : > "$EVALUATION_LOG"
            DISCOVERY_JOBS="$good" ${builtins.head commands} --max-jobs 1 --cores 2
            test "$(wc -l < "$EVALUATION_LOG")" = 1
            ${pkgs.python3}/bin/python3 - "$BUILD_LOG" <<'PY'
            import pathlib, sys
            args = pathlib.Path(sys.argv[1]).read_text().splitlines()
            assert args == ["--no-link", "--keep-going", "--accept-flake-config", "--max-jobs", "1", "--cores", "2",
                            "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-one.drv^*",
                            "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-two.drv^*"]
            PY
            for option in --max-jobs --cores; do
              for value in missing 0 -1 auto invalid; do
                : > "$BUILD_LOG"
                : > "$EVALUATION_LOG"
                args=("$option")
                if [ "$value" != missing ]; then args+=("$value"); fi
                if DISCOVERY_JOBS="$good" ${builtins.head commands} "''${args[@]}"; then
                  echo "invalid resource option succeeded: $option $value" >&2
                  exit 1
                fi
                test ! -s "$BUILD_LOG"
                test ! -s "$EVALUATION_LOG"
              done
            done
            ${pkgs.python3}/bin/python3 ${./rebuild_guard_test.py} "$REBUILD_GUARD"
            ${pkgs.python3}/bin/python3 ${./activation_guard_test.py} ${../activation-guard.py}
            ${pkgs.python3}/bin/python3 ${./format_guard_test.py} ${../format-guard.py}
            ${pkgs.python3}/bin/python3 ${./lab_cut_test.py} ${../../modules/lib/labd/labd.py}
            ${pkgs.python3}/bin/python3 ${./polylogue_start_held_test.py} ${../../modules/lib/polylogue/start-held.py}
            ${pkgs.python3}/bin/python3 ${./rehearse_polylogue_store_test.py} ${../../modules/lib/labd}
            PATH=${pkgs.e2fsprogs}/bin:$PATH ${pkgs.python3}/bin/python3 ${./rehearse_polylogue_test.py} ${../../modules/lib/labd/rehearse_polylogue.py}
            export SUDO_HOME="$TMPDIR" ACTIVATION_LOG="$TMPDIR/activation"
            ${pkgs.git}/bin/git init -q --bare "$TMPDIR/remote.git"
            ${pkgs.git}/bin/git init -q -b master "$TMPDIR/source"
            printf '{ }\n' > "$TMPDIR/source/flake.nix"
            ${pkgs.git}/bin/git -C "$TMPDIR/source" add flake.nix
            ${pkgs.git}/bin/git -C "$TMPDIR/source" -c user.name=Fixture -c user.email=fixture@example.test commit -qm initial
            ${pkgs.git}/bin/git -C "$TMPDIR/source" remote add origin "$TMPDIR/remote.git"
            ${pkgs.git}/bin/git -C "$TMPDIR/source" push -q -u origin master
            export SINNIX_FLAKE_DIR="$TMPDIR/source"
            # A long-lived parent can retain a retired ambient address. A valid
            # current checkout must still be selected, without recreating aliases.
            SINNIX_FLAKE_DIR= NH_FLAKE="$TMPDIR/retired-subject-home" FLAKE= \
              DISCOVERY_JOBS="$good" ${pkgs.coreutils}/bin/env -C "$TMPDIR/source" \
              ${builtins.head commands} --no-build
            printf '{ }\n' > "$TMPDIR/secret-declarations.nix"
            export SINNIX_SECRET_DECLARATIONS="$TMPDIR/secret-declarations.nix"
            printf '{}\n' > "$TMPDIR/private-facts.json"
            export SINNIX_PRIVATE_FACTS="$TMPDIR/private-facts.json"
            export PATH="${fakeSudo}/bin:$PATH"
            check_activation() {
              name="$1"
              command="$2"
              expected_argv="$3"

              : > "$ACTIVATION_LOG"
              status=0
              SINNIX_SECRET_DECLARATIONS="$TMPDIR/missing-secret-declarations.nix" "$command" || status=$?
              test "$status" = 66
              test ! -s "$ACTIVATION_LOG"
              status=0
              SINNIX_PRIVATE_FACTS="$TMPDIR/missing-private-facts.json" "$command" || status=$?
              test "$status" = 66
              test ! -s "$ACTIVATION_LOG"

              for expected in 7 130; do
                : > "$ACTIVATION_LOG"
                status=0
                SINNIX_SINEX_OVERRIDE=/tmp/sinex ACTIVATION_STATUS="$expected" "$command" || status=$?
                test "$status" = "$expected"
                expected_lines=2
                test "$(wc -l < "$ACTIVATION_LOG")" = "$expected_lines"
                grep -Fq "$expected_argv" "$ACTIVATION_LOG"
                grep -Fq -- '--override-input sinex /tmp/sinex' "$ACTIVATION_LOG"
                grep -Fq -- '--slice=nix-build.slice' "$ACTIVATION_LOG"
                grep -Fq -- '-p CPUSchedulingPolicy=other' "$ACTIVATION_LOG"
                grep -Fq -- '-p KillMode=control-group' "$ACTIVATION_LOG"
                grep -Fq -- '-p ExitType=main' "$ACTIVATION_LOG"
                grep -Fq -- '${registry.rebuildGuard} --owner-pid' "$ACTIVATION_LOG"
                grep -Eq -- '--owner-pid [0-9]+ --owner-start-ticks [0-9]+' "$ACTIVATION_LOG"
                if grep -q 'unexpected-nix' "$ACTIVATION_LOG"; then
                  echo "$name failure attempted another execution route" >&2
                  exit 1
                fi
              done
              : > "$ACTIVATION_LOG"
              ACTIVATION_STATUS=7 "$command" || test "$?" = 7
              if grep -Eq -- '--max-jobs|--cores|eval-cache = false' "$ACTIVATION_LOG"; then
                echo "$name overrode native Nix defaults" >&2
                exit 1
              fi
              : > "$ACTIVATION_LOG"
              SINNIX_REBUILD_MAX_JOBS=1 SINNIX_REBUILD_CORES=3 NIX_CONFIG="eval-cache = true" ACTIVATION_STATUS=7 "$command" || test "$?" = 7
              grep -Fq -- '--max-jobs 1 --cores 3' "$ACTIVATION_LOG"
              grep -Fq -- '--setenv=NIX_CONFIG=eval-cache = true' "$ACTIVATION_LOG"
            }
            ${activationCases}
            printf 'dirty\n' > "$TMPDIR/source/untracked"
            : > "$ACTIVATION_LOG"
            status=0
            ACTIVATION_STATUS=0 "${activationExecutables.switch}" || status=$?
            test "$status" = 64
            test ! -s "$ACTIVATION_LOG"
            SINNIX_ALLOW_DIRTY=1 ACTIVATION_STATUS=7 "${activationExecutables.switch}" || test "$?" = 7
            ${pkgs.coreutils}/bin/rm "$TMPDIR/source/untracked"
            ${pkgs.git}/bin/git -C "$TMPDIR/source" -c user.name=Fixture -c user.email=fixture@example.test commit -q --allow-empty -m newer
            ${pkgs.git}/bin/git -C "$TMPDIR/source" push -q origin master
            ${pkgs.git}/bin/git -C "$TMPDIR/source" reset -q --hard HEAD~1
            : > "$ACTIVATION_LOG"
            status=0
            ACTIVATION_STATUS=0 "${activationExecutables.switch}" || status=$?
            test "$status" = 64
            test ! -s "$ACTIVATION_LOG"
            ${pkgs.git}/bin/git -C "$TMPDIR/source" reset -q --hard origin/master
            : > "$ACTIVATION_LOG"
            source_revision="$(${pkgs.git}/bin/git -C "$TMPDIR/source" rev-parse HEAD)"
            SINNIX_FLAKE_DIR= NH_FLAKE="$TMPDIR/other" SINNIX_DEV_SHELL_REV="$source_revision" SINNIX_DEV_SHELL_FLAKE="$TMPDIR/source" SINNIX_DEV_SHELL_SOURCE="$TMPDIR/source" ACTIVATION_STATUS=7 "${activationExecutables.switch}" || test "$?" = 7
            grep -Fq "$TMPDIR/source#sinnix-prime" "$ACTIVATION_LOG"
            grep -Fq -- "--override-input host-input path:/nix/store/fixture-$source_revision" "$ACTIVATION_LOG"
            grep -Fq -- "--setenv=SINNIX_ACTIVATION_SOURCE_REV=$source_revision" "$ACTIVATION_LOG"
            if grep -Fq -- '--impure' "$ACTIVATION_LOG"; then exit 1; fi
            mkdir -p "$TMPDIR/wrong-target/sw/bin"
            ln -s ${pkgs.writeShellScript "wrong-version" "echo wrong-revision"} "$TMPDIR/wrong-target/sw/bin/nixos-version"
            status=0
            SINNIX_ACTIVATION_SOURCE_REV="$source_revision" ${activationRegistry.guardedActivate} switch fixture#sinnix-prime > target.log || status=$?
            test "$status" = 65
            grep -Fq "target $TMPDIR/wrong-target at wrong-revision" target.log
            ${pkgs.git}/bin/git clone -q "$TMPDIR/source" "$TMPDIR/other"
            for caller_revision in same ahead; do
              shell_checkout="$TMPDIR/other"
              if [ "$caller_revision" = ahead ]; then
                ${pkgs.git}/bin/git -C "$TMPDIR/other" -c user.name=Fixture -c user.email=fixture@example.test commit -q --allow-empty -m caller-ahead
                shell_checkout=
              fi
              : > "$ACTIVATION_LOG"
              SINNIX_FLAKE_DIR= NH_FLAKE="$TMPDIR/other" SINNIX_DEV_SHELL_REV="$source_revision" \
                SINNIX_DEV_SHELL_FLAKE="$shell_checkout" SINNIX_DEV_SHELL_SOURCE="$TMPDIR/source" \
                ACTIVATION_STATUS=7 "${activationExecutables.switch}" || test "$?" = 7
              grep -Fq "$TMPDIR/source#sinnix-prime" "$ACTIVATION_LOG"
              if grep -Fq "$TMPDIR/other#sinnix-prime" "$ACTIVATION_LOG"; then
                echo 'devshell rebuilt the caller checkout' >&2
                exit 1
              fi
            done
            : > "$ACTIVATION_LOG"
            status=0
            SINNIX_DEV_SHELL_REV=0000000000000000000000000000000000000000 SINNIX_DEV_SHELL_FLAKE="$TMPDIR/source" ACTIVATION_STATUS=0 "${activationExecutables.switch}" || status=$?
            test "$status" = 64
            test ! -s "$ACTIVATION_LOG"
            status=0
            SINNIX_DEV_SHELL_REV=0000000000000000000000000000000000000000 SINNIX_DEV_SHELL_FLAKE= ACTIVATION_STATUS=0 "${activationExecutables.switch}" || status=$?
            test "$status" = 64
            test ! -s "$ACTIVATION_LOG"
            : > "$ACTIVATION_LOG"
            ACTIVATION_RELEASE="$TMPDIR/release" ACTIVATION_HANG=1 ACTIVATION_STATUS=0 "${activationExecutables.switch}" &
            wrapper=$!
            while [ ! -s "$ACTIVATION_LOG" ]; do sleep 0.1; done
            kill -TERM "$wrapper"
            status=0
            wait "$wrapper" || status=$?
            test "$status" = 143
            grep -Eq '^stop --user --no-block stop sinnix-switch-[0-9]+.service$' "$ACTIVATION_LOG"
            touch "$TMPDIR/release"
            : > "$ACTIVATION_LOG"
            ACTIVATION_BEFORE_REGISTER=1 ACTIVATION_ENTERED="$TMPDIR/entered" \
              ACTIVATION_RELEASE="$TMPDIR/register-release" ACTIVATION_REGISTER_RESULT="$TMPDIR/register-result" ACTIVATION_STATUS=0 \
              "${activationExecutables.switch}" &
            wrapper=$!
            while [ ! -e "$TMPDIR/entered" ]; do sleep 0.1; done
            kill -TERM "$wrapper"
            status=0
            wait "$wrapper" || status=$?
            test "$status" = 143
            touch "$TMPDIR/register-release"
            while [ ! -e "$TMPDIR/register-result" ]; do sleep 0.1; done
            grep -Fq skipped-registration "$ACTIVATION_LOG"
            if grep -Fq 'sinnix-guarded-activate switch' "$ACTIVATION_LOG"; then
              echo 'rebuild registered after wrapper exit' >&2
              exit 1
            fi
            # AgentCTL jobs do not inherit /run/wrappers/bin.
            # nh needs the NixOS setuid sudo wrapper for privileged actions.
            grep -Fq '/run/wrappers/bin:' "${activationExecutables.switch}"
            grep -Fq '/run/wrappers/bin:' "${activationExecutables.boot}"
            test -x "${activationExecutables.test-system}"
            test ! -e "${activationRegistry.activationPackages.test-system}/bin/test"

            : > "$ACTIVATION_LOG"
            ACTIVATION_STATUS=0 "${activationExecutables.switch}"
            test "$(wc -l < "$ACTIVATION_LOG")" = 1
            grep -Fq 'sinnix-guarded-activate switch' "$ACTIVATION_LOG"

            : > "$ACTIVATION_LOG"
            ACTIVATION_STATUS=0 "${activationExecutables.test-vm}"
            test "$(wc -l < "$ACTIVATION_LOG")" = 1
            grep -Fq 'nixos-rebuild build-vm' "$ACTIVATION_LOG"
            if grep -q 'run-sinnix-prime-vm' "$ACTIVATION_LOG"; then
              echo 'test-vm launched a VM instead of stopping after the build' >&2
              exit 1
            fi
            touch "$out"
          '';
    };
}
