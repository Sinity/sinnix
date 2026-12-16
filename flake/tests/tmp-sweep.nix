# Contracts for the NVMe scratch root and its ownership-based sweeper.
{ inputs, ... }:
let
  inherit (inputs.nixpkgs) lib;
in
{
  perSystem =
    {
      system,
      sinnixScriptRegistry,
      ...
    }:
    let
      testLib = import ../test-lib.nix { inherit inputs lib; };
      inherit (testLib) evalTestSpec mkRuntimeCheck;

      spec = testLib.mkFeatureTest {
        name = "tmp-sweep-placement";
        feature = "sinnix.machine.isDesktop";
        assertions =
          config:
          let
            user = config.sinnix.user.name;
            root = config.sinnix.paths.scratchRoot;
            sweeper = config.systemd.services.sinnix-tmp-sweep;
            timer = config.systemd.timers.sinnix-tmp-sweep.timerConfig;
          in
          [
            {
              assertion = config.environment.sessionVariables.TMPDIR == root;
              message = "login sessions must place TMPDIR on the NVMe scratch root";
            }
            {
              assertion = config.systemd.user.settings.Manager.DefaultEnvironment == "TMPDIR=${root}";
              message = "the user manager must hand every unit the same scratch root";
            }
            {
              assertion = lib.any (r: r == "d ${root} 0700 ${user} users -") config.systemd.tmpfiles.rules;
              message = "the scratch root must have one owner and no age-only cleanup";
            }
            {
              assertion =
                config.systemd.timers ? sinnix-tmp-sweep
                && !(config.systemd.user.timers ? sinnix-tmp-sweep)
                && !(config.systemd.user.services ? sinnix-tmp-sweep);
              message = "one system-manager timer must replace the unreadable user-manager route";
            }
            {
              assertion = timer.OnCalendar == "*:0/15" && timer.Persistent == true;
              message = "the sweeper cadence must be declared";
            }
            {
              # A Type=oneshot without RemainAfterExit records no
              # ActiveEnterTimestamp, so a unit-relative schedule resolves its
              # next elapse to infinity and the timer fires exactly once.
              assertion = !(timer ? OnUnitActiveSec) && !(timer ? OnUnitInactiveSec);
              message = "the sweeper cadence must not be anchored on the unit's own activity";
            }
            {
              assertion =
                lib.hasInfix "--owner ${user}" sweeper.serviceConfig.ExecStart
                && !(lib.hasInfix "--dry-run" sweeper.serviceConfig.ExecStart)
                && sweeper.serviceConfig.TimeoutStartSec == "30min"
                && sweeper.environment.TMPDIR == root
                && sweeper.serviceConfig.NoNewPrivileges
                && builtins.elem "CAP_SYS_PTRACE" sweeper.serviceConfig.CapabilityBoundingSet
                && builtins.elem "CAP_SETUID" sweeper.serviceConfig.CapabilityBoundingSet
                && sweeper.unitConfig.RequiresMountsFor == [ root ]
                && sweeper.serviceConfig.User == "root";
              message = "privileged holder observation must name its unprivileged owner and mounted scratch root";
            }
            {
              assertion = lib.hasInfix "sinnix-tmp-sweep" sweeper.serviceConfig.ExecStart;
              message = "the sweeper unit must run the sweeper";
            }
          ];
      };
      evaluated = evalTestSpec system spec;
    in
    {
      # The spec's assertions are forced by evalTestSpec; the check builds the
      # sweeper unit's program. The fixture's toplevel would instantiate a
      # whole desktop system, which the host build already covers.
      checks.tmp-sweep-placement =
        inputs.nixpkgs.legacyPackages.${system}.runCommand "sinnix-tmp-sweep-placement"
          {
            sweeper = evaluated.config.systemd.services.sinnix-tmp-sweep.serviceConfig.ExecStart;
          }
          ''
            touch "$out"
          '';

      checks.tmp-sweep-visibility = mkRuntimeCheck system {
        name = "tmp-sweep-visibility";
        nativeBuildInputs = with inputs.nixpkgs.legacyPackages.${system}; [
          python3
          git
          util-linux
        ];
        script = ''
          PYTHONPATH=${../../pkgs/sinnix-lib} \
          TMP_SWEEP_SOURCE=${../../scripts/sinnix-tmp-sweep} \
            python3 ${../../scripts/tests/test_tmp_sweep.py}
        '';
      };

      # A Claude Code session's scratch goes with the session's end, stays for
      # a stopped session and while a process still works in it.
      checks.claude-session-scratch = mkRuntimeCheck system {
        name = "claude-session-scratch";
        nativeBuildInputs = with inputs.nixpkgs.legacyPackages.${system}; [
          python3
          gitMinimal
        ];
        script = ''
          python3 ${./claude_session_scratch.py} ${../../dots/claude/hooks/sessionend-scratch.py}
        '';
      };

      # Anti-vacuity: a sweeper that removed nothing, or one that ignored a
      # live holder, both fail here. Holders cover cwd and environment paths
      # spelled directly, through symlinks, through symlink/.. and relative
      # to a process whose cwd differs from the sweeper's.
      checks.tmp-sweep-runtime = mkRuntimeCheck system {
        name = "tmp-sweep-runtime";
        nativeBuildInputs = [
          sinnixScriptRegistry.packageSet.sinnix-tmp-sweep
          inputs.nixpkgs.legacyPackages.${system}.pueue
        ];
        script = ''
          # An empty queue: the sweeper retains everything when it cannot
          # read the owner's queue, so the sandbox runs its own daemon.
          export XDG_CONFIG_HOME="$HOME/.config" XDG_DATA_HOME="$HOME/.local/share"
          export XDG_RUNTIME_DIR="$HOME/run"
          mkdir -p "$XDG_RUNTIME_DIR"
          pueued --daemonize
          for _ in $(seq 100); do pueue status --json >/dev/null 2>&1 && break; sleep 0.1; done
          pueue status --json >/dev/null
          root="$HOME/scratch"
          mkdir -p "$root/nix-shell.leaked/deep" "$root/nix-shell.cwd" "$root/nix-shell.named" "$root/nix-shell.symlink" "$root/nix-shell.dotdot" "$root/nix-shell.relative" "$root/deeper" "$root/nix-develop-123-456" "$root/nix-develop-789-012"
          touch "$root/nix-shell.leaked/deep/file"
          touch -d '20 minutes ago' "$root/nix-develop-123-456"

          holders=()
          cleanup() {
            kill "''${holders[@]}" 2>/dev/null || true
            wait "''${holders[@]}" 2>/dev/null || true
          }
          trap cleanup EXIT
          ( cd "$root/nix-shell.cwd" && sleep 120 ) &
          holders+=("$!")
          TMPDIR="$root/nix-shell.named" sleep 120 &
          holders+=("$!")
          ln -s "$root" "$HOME/scratch-alias"
          ln -s "$root/deeper" "$HOME/deep-alias"
          TMPDIR="$HOME/scratch-alias/nix-shell.symlink" sleep 120 &
          holders+=("$!")
          TEMP="$HOME/deep-alias/../nix-shell.dotdot" sleep 120 &
          holders+=("$!")
          ( cd "$HOME" && NIX_BUILD_TOP="scratch/nix-shell.relative" sleep 120 ) &
          holders+=("$!")
          sleep 1

          TMPDIR="$root" sinnix-tmp-sweep > sweep.log
          cat sweep.log

          test ! -e "$root/nix-shell.leaked"
          test ! -e "$root/nix-develop-123-456"
          test -d "$root/nix-develop-789-012"
          test -d "$root/nix-shell.cwd"
          test -d "$root/nix-shell.named"
          test -d "$root/nix-shell.symlink"
          test -d "$root/nix-shell.dotdot"
          test -d "$root/nix-shell.relative"
          grep -q "root=$root removed=2 held=5 skipped=0" sweep.log
        '';
      };

      # Anti-vacuity: the cost of deciding a candidate must not scale with the
      # process table. A probe repeated per candidate -- `fuser`, or a second
      # /proc walk -- is 4000 x 200 process scans here and blows the budget by
      # orders of magnitude; one walk is a fraction of a second. The first
      # deployed sweeper failed exactly this way, at TimeoutStartSec=5min with
      # only a handful of candidates on a host of thousands of processes.
      checks.tmp-sweep-scale = mkRuntimeCheck system {
        name = "tmp-sweep-scale";
        nativeBuildInputs = [
          sinnixScriptRegistry.packageSet.sinnix-tmp-sweep
          inputs.nixpkgs.legacyPackages.${system}.pueue
        ];
        script = ''
          # An empty queue: the sweeper retains everything when it cannot
          # read the owner's queue, so the sandbox runs its own daemon.
          export XDG_CONFIG_HOME="$HOME/.config" XDG_DATA_HOME="$HOME/.local/share"
          export XDG_RUNTIME_DIR="$HOME/run"
          mkdir -p "$XDG_RUNTIME_DIR"
          pueued --daemonize
          for _ in $(seq 100); do pueue status --json >/dev/null 2>&1 && break; sleep 0.1; done
          pueue status --json >/dev/null
          root="$HOME/scale"
          mkdir -p "$root"
          for i in $(seq 1 4000); do
            mkdir -p "$root/nix-shell.$i/sub"
            : > "$root/nix-shell.$i/sub/file"
          done

          holders=()
          cleanup() {
            kill "''${holders[@]}" 2>/dev/null || true
            wait "''${holders[@]}" 2>/dev/null || true
          }
          trap cleanup EXIT
          for _ in $(seq 1 200); do
            sleep 600 &
            holders+=("$!")
          done

          pids=(/proc/[0-9]*)
          procs="''${#pids[@]}"

          start=$SECONDS
          TMPDIR="$root" sinnix-tmp-sweep > scale.log
          cat scale.log
          elapsed=$((SECONDS - start))


          echo "swept 4000 candidates against $procs processes in ''${elapsed}s"
          # Without a real process table the budget below proves nothing.
          test "$procs" -ge 200
          grep -q "root=$root removed=4000 held=0 skipped=0" scale.log
          test "$elapsed" -lt 60
        '';
      };
    };
}
