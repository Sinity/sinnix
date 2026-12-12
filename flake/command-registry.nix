{
  inputs,
  pkgs,
  system,
  # The shared per-pkgs registry from flake/script-registry.nix (one
  # `_module.args` publication per perSystem, not a fresh scripts.nix
  # evaluation per caller).
  sinnixScriptRegistry,
}:
let
  inherit (pkgs) lib;
  mkAppCommand =
    name: spec:
    pkgs.writeShellScriptBin name ''
      set -euo pipefail
      ${spec.script}
    '';
  scriptPkgs = sinnixScriptRegistry.packageSet;
  rebuildServicePath = lib.makeBinPath [
    pkgs.coreutils
    pkgs.findutils
    pkgs.gnugrep
    pkgs.gnused
    pkgs.systemd
    pkgs.util-linux
  ];
  # Packaged commands carry no checkout source. Host commands and shell
  # aliases resolve it with the same rules at invocation.
  resolveFlakeDir = ''
    ${builtins.readFile ./resolve-flake-dir.sh}
    if ! resolve_flake_dir ${pkgs.git}/bin/git; then
      echo "sinnix: no checkout found; run inside the repository or set SINNIX_FLAKE_DIR" >&2
      exit 64
    fi
  '';
  # The evaluator never returns memory, so one process evaluating a whole tier
  # holds every NixOS fixture the tier instantiates at once. Each worker
  # evaluates one check at a time and is replaced once it passes
  # checkEvalWorkerMiB, so a worker's peak is that threshold plus the largest
  # single check (about 1 GiB), and the tier's is that times the workers.
  # The workers run without the flake eval cache: they contend for its one
  # SQLite file, and AgentCTL already reuses a check run on an unchanged tree.
  checkEvalWorkers = 4;
  checkEvalWorkerMiB = 512;
  loadCheckTargets = outputName: ''
    if ! _check_jobs=$(${pkgs.nix-eval-jobs}/bin/nix-eval-jobs \
        --flake "$_flake_dir#${outputName}.${system}" \
        --option accept-flake-config true \
        --option eval-cache false \
        --workers ${toString checkEvalWorkers} --max-memory-size ${toString checkEvalWorkerMiB}); then
      echo "sinnix: failed to evaluate ${outputName}" >&2
      exit 1
    fi
    # nix-eval-jobs exits 0 when a single attribute fails; its error is a
    # field of that attribute's line.
    if ! _check_derivations=$(printf '%s\n' "$_check_jobs" | ${pkgs.jq}/bin/jq -esc \
        'if all(.[]; type == "object" and (.attr | type == "string") and (has("error") | not)) then map({ key: .attr, value: .drvPath }) | from_entries else error("check evaluation failed") end'); then
      printf '%s\n' "$_check_jobs" | ${pkgs.jq}/bin/jq -r 'select(type == "object" and has("error")) | "sinnix: ${outputName}.\(.attr) failed to evaluate"' >&2 || true
      echo "sinnix: invalid or failed ${outputName} evaluation" >&2
      exit 1
    fi
    if ! _check_targets=$(printf '%s' "$_check_derivations" | ${pkgs.jq}/bin/jq -er \
        'if type == "object" and length > 0 and all(to_entries[]; (.key | length > 0) and (.value | type == "string" and startswith("/nix/store/") and endswith(".drv"))) then to_entries[] | .value + "^*" else error("expected nonempty check derivations") end'); then
      echo "sinnix: invalid or empty ${outputName} evaluation" >&2
      exit 1
    fi
    mapfile -t ${outputName}_targets <<<"$_check_targets"
    printf '%s' "$_check_derivations" | ${pkgs.jq}/bin/jq -r 'keys[] | "Selected ${outputName}: \(.)"'
  '';
  avoidRepoCwdForActivation = ''
    # nixos-rebuild-ng can trip over a git checkout cwd during activation.
    # Keep the resolved flake path, then leave the repository before invoking it.
    _invoke_flake_dir="$_flake_dir"
    cd "''${SUDO_HOME:-''${HOME:-/root}}"
  '';
  localInputOverrideArgs = ''
    nix_override_args=()
    append_override_arg() {
      nix_override_args+=(
        --override-input "$1" "$2"
        --no-write-lock-file
      )
    }
    if [ -n "''${SINNIX_SINEX_OVERRIDE:-}" ]; then
      append_override_arg sinex "$SINNIX_SINEX_OVERRIDE"
    fi
    if [ -n "''${SINNIX_POLYLOGUE_OVERRIDE:-}" ]; then
      append_override_arg polylogue-rewrite "$SINNIX_POLYLOGUE_OVERRIDE"
    fi
    if [ -n "''${SINNIX_LYNCHPIN_OVERRIDE:-}" ]; then
      append_override_arg lynchpin "$SINNIX_LYNCHPIN_OVERRIDE"
    fi
    # Live host builds use the established private agenix declaration map.
    # Pure evaluations omit it, so public checks remain reproducible.
    export SINNIX_SECRET_DECLARATIONS="''${SINNIX_SECRET_DECLARATIONS:-/realm/state/secrets/sinnix/runtime.nix}"
    if [[ ! -r "$SINNIX_SECRET_DECLARATIONS" ]]; then
      echo "sinnix: secret declaration manifest is not readable: $SINNIX_SECRET_DECLARATIONS" >&2
      exit 66
    fi
  '';
  # Both jobs use the shell's immutable source. Only reading the deployment
  # input needs impure evaluation. Nix keys its normal flake evaluation cache
  # on the source and every locked/overridden input, and realizes the output
  # again if it was collected between commands.
  hostBuildArgs = ''
    ${localInputOverrideArgs}
    if [[ -n "''${SINNIX_DEV_SHELL_SOURCE:-}" ]]; then
      : "''${SINNIX_DEV_SHELL_REV:?devshell source has no revision}"
      _invoke_flake_dir="$SINNIX_DEV_SHELL_SOURCE"
      _host_input=$(${pkgs.nix}/bin/nix eval --impure --raw --expr '
        (import ${./host-input.nix}).snapshot
          (builtins.getEnv "SINNIX_DEV_SHELL_REV")
          (import ${./secret-declarations.nix} { })
      ')
      append_override_arg host-input "path:$_host_input"
      echo "sinnix: source $_invoke_flake_dir at $SINNIX_DEV_SHELL_REV" >&2
    else
      nix_override_args+=(--impure)
    fi
  '';
  rebuildDefaultArgs = ''
    rebuild_jobs="''${SINNIX_REBUILD_MAX_JOBS:-}"
    rebuild_cores="''${SINNIX_REBUILD_CORES:-}"
    rebuild_args=()
    if [[ -n "$rebuild_jobs" ]]; then rebuild_args+=(--max-jobs "$rebuild_jobs"); fi
    if [[ -n "$rebuild_cores" ]]; then rebuild_args+=(--cores "$rebuild_cores"); fi
  '';
  # Native Nix settings supply concurrency defaults; overrides are explicit.
  # Every activation executable takes this lock and runs under the same idle
  # scheduling, so no app or devshell path becomes an escape hatch around
  # containment. The lock is a correctness guard against two concurrent
  # activations racing on the system profile, not a resource-serialization
  # policy.
  rebuildLock = name: ''
    exec 9>/tmp/sinnix-switch.lock
    if ! ${pkgs.util-linux}/bin/flock --nonblock 9; then
      echo "sinnix ${name}: another activation is running — queued behind it (waiting for the lock)" >&2
      ${pkgs.util-linux}/bin/flock 9
    fi
  '';
  # NOT a ''...'' block: this is spliced mid-line into a backslash-continued
  # systemd-run invocation at each call site. A ''...'' string's trailing
  # newline plus the call site's own newline yields a blank line in the
  # middle of the continued command, which bash treats as a broken
  # continuation — systemd-run then silently gets zero command args.
  # concatStringsSep has no trailing separator, so it cannot reproduce that
  # however it is indented at the call site.
  # The rebuild's evaluation runs in its own slice, outside agent work and
  # its priority and kill order: activation is how the host's own fixes land. CPUSchedulingPolicy resets a caller's batch or idle class.
  rebuildContainmentFlags =
    lib.concatStringsSep " \\\n    " [
      ''--setenv=NIX_CONFIG="''${NIX_CONFIG:-}"''
      "--setenv=SINNIX_REBUILD_ACTIVE=1"
      ''--setenv=SINNIX_SECRET_DECLARATIONS="$SINNIX_SECRET_DECLARATIONS"''
      "--slice=nix-build.slice"
      "-p CPUSchedulingPolicy=other"
      "-p KillMode=control-group"
      "-p ExitType=main"
      "-p TimeoutStopSec=5s"
    ]
    + " \\";
  # Build the generation, refuse an activation that would stop a slice or the
  # session (flake/activation-guard.py), then activate exactly what was
  # checked. Arguments: switch|test, the flake reference, then nh's build
  # arguments.
  guardedActivate = pkgs.writeShellScript "sinnix-guarded-activate" ''
    set -euo pipefail
    action="$1" flake="$2"
    shift 2
    link_dir="$(${pkgs.coreutils}/bin/mktemp -d)"
    trap '${pkgs.coreutils}/bin/rm -rf "$link_dir"' EXIT
    ${pkgs.nh}/bin/nh os build "$flake" --no-rom --out-link "$link_dir/result" "$@"
    new="$(${pkgs.coreutils}/bin/readlink -f "$link_dir/result")"
    revision="$("$new/sw/bin/nixos-version" --configuration-revision)"
    echo "sinnix $action: target $new at $revision"
    if [[ "$action" = switch && -n "''${SINNIX_ACTIVATION_SOURCE_REV:-}" && "$revision" != "$SINNIX_ACTIVATION_SOURCE_REV" ]]; then
      echo "sinnix switch: target revision differs from $SINNIX_ACTIVATION_SOURCE_REV; refusing" >&2
      exit 65
    fi
    ${pkgs.python3}/bin/python3 ${./activation-guard.py} "$new" "/run/current-system" "$link_dir/ways-in"
    if [ "$action" = switch ]; then
      sudo /run/current-system/sw/bin/nix-env -p /nix/var/nix/profiles/system --set "$new"
    fi
    status=0
    sudo "$new/bin/switch-to-configuration" "$action" || status=$?
    # The ways in that were active before must be active again, whatever the
    # activation's own status.
    ${pkgs.python3}/bin/python3 ${./activation-guard.py} --ways-in-active "$link_dir/ways-in" || status=$?
    # Every letter key must still pass the keyboard remapper's installed job.
    sudo ${pkgs.python3}/bin/python3 ${./keyboard-probe.py} || status=$?
    exit "$status"
  '';
  rebuildGuard = pkgs.writeShellScript "sinnix-rebuild-guard" ''
    exec ${pkgs.python3}/bin/python3 ${./rebuild-guard.py} \
      --chrt ${pkgs.util-linux}/bin/chrt "$@"
  '';
  rebuildOwner = name: systemManager: ''
    _rebuild_unit="sinnix-${name}-$$"
    _rebuild_complete=0
    exec 8</dev/null
    _rebuild_condition="/proc/$$/fd/8"
    IFS= read -r _rebuild_stat < "/proc/$$/stat"
    _rebuild_stat_tail="''${_rebuild_stat##*) }"
    read -r -a _rebuild_stat_fields <<< "$_rebuild_stat_tail"
    _rebuild_start_ticks="''${_rebuild_stat_fields[19]}"
    cleanup_rebuild() {
      exec 8<&-
      if [ "$_rebuild_complete" -eq 0 ]; then
        ${pkgs.coreutils}/bin/timeout 5s ${lib.optionalString systemManager "sudo -n "}${pkgs.systemd}/bin/systemctl \
          ${
            lib.optionalString (!systemManager) "--user"
          } --no-block stop "$_rebuild_unit.service" >&2 || true
      fi
    }
    trap cleanup_rebuild EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
  '';
  rebuildWait = ''
    _rebuild_runner=$!
    _rebuild_status=0
    wait "$_rebuild_runner" || _rebuild_status=$?
    if [ "$_rebuild_status" -eq 0 ]; then
      _rebuild_complete=1
      exec 8<&-
      trap - EXIT INT TERM
    fi
  '';
  activationGuard = name: ''
    if [ "''${AGENTCTL_PRINCIPAL:-}" = agent-control ]; then
      echo "sinnix ${name}: refused in a managed lane; declare a pueue operation and run it with agentctl" >&2
      exit 64
    fi
  '';
  switchSourceGuard = ''
    # Activation must have a real, current Git revision. Fetch failure is a
    # refusal: a cached tracking ref cannot establish remote currency.
    if ! ${pkgs.git}/bin/git -C "$_flake_dir" rev-parse --show-toplevel >/dev/null 2>&1; then
      echo "sinnix switch: flake source is not a Git checkout: $_flake_dir" >&2
      exit 64
    fi
    if [ -z "''${SINNIX_DEV_SHELL_SOURCE:-}" ] && [ "''${SINNIX_ALLOW_DIRTY:-0}" != 1 ] \
      && [ -n "$(${pkgs.git}/bin/git -C "$_flake_dir" status --porcelain --untracked-files=normal)" ]; then
      echo "sinnix switch: source is dirty; set SINNIX_ALLOW_DIRTY=1 to allow it" >&2
      exit 64
    fi
    if ! ${pkgs.git}/bin/git -C "$_flake_dir" fetch --quiet origin master; then
      echo "sinnix switch: cannot verify origin/master" >&2
      exit 69
    fi
    _switch_commit=HEAD
    if [ -n "''${SINNIX_DEV_SHELL_SOURCE:-}" ]; then
      _switch_commit="''${SINNIX_DEV_SHELL_REV%-dirty}"
      if ! ${pkgs.git}/bin/git -C "$_flake_dir" cat-file -e "$_switch_commit^{commit}" 2>/dev/null; then
        echo "sinnix switch: devshell source revision is unavailable in $_flake_dir" >&2
        exit 64
      fi
    fi
    if ! ${pkgs.git}/bin/git -C "$_flake_dir" merge-base --is-ancestor refs/remotes/origin/master "$_switch_commit"; then
      echo "sinnix switch: source revision is behind or diverged from origin/master" >&2
      exit 64
    fi
  '';
  activationCommands = {
    test-vm = {
      description = "Build a QEMU VM from the current configuration (nixos-rebuild build-vm)";
      script = ''
        ${activationGuard "test-vm"}
        ${resolveFlakeDir}
        ${rebuildLock "test-vm"}
        ${localInputOverrideArgs}
        ${rebuildDefaultArgs}
        # build-vm builds a separate guest and does not activate the live host.
        # Not `exec`: sudo may close inherited fds (including the lock fd held
        # above), so this shell retains the lock until the build completes.
        ${rebuildOwner "test-vm" true}
        sudo ${pkgs.systemd}/bin/systemd-run \
          --quiet --collect --pipe --service-type=exec --wait --unit="$_rebuild_unit" --description="Sinnix rebuild" \
          --property="ConditionPathExists=$_rebuild_condition" \
          --setenv=PATH="/run/wrappers/bin:${rebuildServicePath}:$PATH" \
          ${rebuildContainmentFlags}
          ${rebuildGuard} \
            --owner-pid "$$" --owner-start-ticks "$_rebuild_start_ticks" -- \
          ${pkgs.nixos-rebuild}/bin/nixos-rebuild build-vm \
            --flake "$_flake_dir#sinnix-prime" \
            "''${rebuild_args[@]}" \
            --impure \
            "''${nix_override_args[@]}" &
        ${rebuildWait}
        exit "$_rebuild_status"
      '';
    };

    test-system = {
      description = "Build and test a temporary workstation generation";
      script = ''
        ${activationGuard "test-system"}
        ${resolveFlakeDir}
        ${rebuildLock "test-system"}
        ${avoidRepoCwdForActivation}
        ${localInputOverrideArgs}
        ${rebuildDefaultArgs}
        ${rebuildOwner "test-system" false}
        ${pkgs.systemd}/bin/systemd-run \
          --user \
          --quiet --collect --pipe --service-type=exec --wait --unit="$_rebuild_unit" --description="Sinnix rebuild" \
          --property="ConditionPathExists=$_rebuild_condition" \
          --setenv=PATH="/run/wrappers/bin:${rebuildServicePath}:$PATH" \
          ${rebuildContainmentFlags}
          ${rebuildGuard} \
            --owner-pid "$$" --owner-start-ticks "$_rebuild_start_ticks" -- \
          ${pkgs.coreutils}/bin/env -u FLAKE NH_FLAKE="$_invoke_flake_dir" \
            ${guardedActivate} test \
            "''${_invoke_flake_dir}#sinnix-prime" \
            "''${rebuild_args[@]}" \
            -- --impure "''${nix_override_args[@]}" &
        ${rebuildWait}
        exit "$_rebuild_status"
      '';
    };

    boot = {
      description = "Build and set the boot default for activation on the next reboot (nh os boot)";
      script = ''
        ${activationGuard "boot"}
        ${resolveFlakeDir}
        ${rebuildLock "boot"}
        ${avoidRepoCwdForActivation}
        ${localInputOverrideArgs}
        ${rebuildDefaultArgs}
        ${scriptPkgs.sinnix-preflight}/bin/sinnix-preflight switch
        ${rebuildOwner "boot" false}
        ${pkgs.systemd}/bin/systemd-run \
          --user \
          --quiet --collect --pipe --service-type=exec --wait --unit="$_rebuild_unit" --description="Sinnix rebuild" \
          --property="ConditionPathExists=$_rebuild_condition" \
          --setenv=PATH="/run/wrappers/bin:${rebuildServicePath}:$PATH" \
          ${rebuildContainmentFlags}
          ${rebuildGuard} \
            --owner-pid "$$" --owner-start-ticks "$_rebuild_start_ticks" -- \
          ${pkgs.coreutils}/bin/env -u FLAKE NH_FLAKE="$_invoke_flake_dir" \
            ${pkgs.nh}/bin/nh os boot \
            "''${_invoke_flake_dir}#sinnix-prime" \
            --no-rom \
            "''${rebuild_args[@]}" \
            -- --impure "''${nix_override_args[@]}" &
        ${rebuildWait}
        exit "$_rebuild_status"
      '';
    };

    switch = {
      description = "Build, check for disruption and activate the workstation generation";
      script = ''
        ${activationGuard "switch"}
        if [ -n "''${SINNIX_DEV_SHELL_FLAKE:-}" ]; then
          export SINNIX_FLAKE_DIR="$SINNIX_DEV_SHELL_FLAKE"
        fi
        if [ -n "''${SINNIX_DEV_SHELL_REV:-}" ] && [ -z "''${SINNIX_DEV_SHELL_SOURCE:-}" ]; then
          echo "sinnix switch: devshell source path is unavailable" >&2
          exit 64
        fi
        ${resolveFlakeDir}
        if [ -n "''${SINNIX_DEV_SHELL_SOURCE:-}" ] && [ ! -f "$SINNIX_DEV_SHELL_SOURCE/flake.nix" ]; then
          echo "sinnix switch: devshell source is unavailable: $SINNIX_DEV_SHELL_SOURCE" >&2
          exit 64
        fi
        if [[ "''${SINNIX_DEV_SHELL_REV:-}" == *-dirty ]] && [ "''${SINNIX_ALLOW_DIRTY:-0}" != 1 ]; then
          echo "sinnix switch: devshell source is dirty; set SINNIX_ALLOW_DIRTY=1 to allow it" >&2
          exit 64
        fi
        if [ -n "''${SINNIX_DEV_SHELL_SOURCE:-}" ] && [ -z "''${SINNIX_DEV_SHELL_REV:-}" ]; then
          echo "sinnix switch: devshell source has no revision" >&2
          exit 64
        fi
        ${rebuildLock "switch"}
        ${switchSourceGuard}
        ${avoidRepoCwdForActivation}
        ${hostBuildArgs}
        ${rebuildDefaultArgs}
        ${scriptPkgs.sinnix-preflight}/bin/sinnix-preflight switch
        ${rebuildOwner "switch" false}
        ${pkgs.systemd}/bin/systemd-run \
          --user \
          --quiet --collect --pipe --service-type=exec --wait --unit="$_rebuild_unit" --description="Sinnix rebuild" \
          --property="ConditionPathExists=$_rebuild_condition" \
          --setenv="SINNIX_ACTIVATION_SOURCE_REV=''${SINNIX_DEV_SHELL_REV:-}" \
          --setenv=PATH="/run/wrappers/bin:${rebuildServicePath}:$PATH" \
          ${rebuildContainmentFlags}
          ${rebuildGuard} \
            --owner-pid "$$" --owner-start-ticks "$_rebuild_start_ticks" -- \
          ${pkgs.coreutils}/bin/env -u FLAKE NH_FLAKE="$_invoke_flake_dir" \
            ${guardedActivate} switch \
            "''${_invoke_flake_dir}#sinnix-prime" \
            "''${rebuild_args[@]}" \
            -- "''${nix_override_args[@]}" &
        ${rebuildWait}
        exit "$_rebuild_status"
      '';
    };
  };
  activationPackages = lib.mapAttrs (
    name: command:
    pkgs.writeShellScriptBin name ''
      set -euo pipefail
      ${command.script}
    ''
  ) activationCommands;
  activationCommandNames = [
    "switch"
    "boot"
    "test-system"
    "test-vm"
  ];
  activationCommandDocs = map (name: {
    inherit name;
    category = "Core";
    description = activationCommands.${name}.description;
  }) activationCommandNames;
  hostSmokeTerminalScript = ''
    session="sinnix-host-smoke-$$"
    artifact_dir="''${SINNIX_HOST_SMOKE_ARTIFACT_DIR:-}"
    cleanup_artifacts=0
    if [ -n "$artifact_dir" ]; then
      mkdir -p "$artifact_dir"
      transcript="$artifact_dir/transcript.log"
    else
      artifact_dir="$(mktemp -d -t sinnix-host-smoke-terminal.XXXXXX)"
      transcript="$artifact_dir/transcript.log"
      cleanup_artifacts=1
    fi

    cleanup() {
      ${pkgs.tmux}/bin/tmux kill-session -t "$session" >/dev/null 2>&1 || true
      if [ "$cleanup_artifacts" -eq 1 ]; then
        rm -f "$transcript"
        rm -f "$artifact_dir/summary.txt"
        rmdir "$artifact_dir" >/dev/null 2>&1 || true
      fi
    }
    trap cleanup EXIT

    if ! command -v ${pkgs.tmux}/bin/tmux >/dev/null 2>&1; then
      echo "tmux is required for host-smoke-terminal"
      exit 1
    fi

    ${pkgs.tmux}/bin/tmux new-session -d -s "$session" "env ZDOTDIR=\$HOME HOME=\$HOME ${pkgs.zsh}/bin/zsh -i"

    wait_for() {
      pattern="$1"
      timeout_secs="$2"
      start="$(${pkgs.coreutils}/bin/date +%s)"
      while true; do
        ${pkgs.tmux}/bin/tmux capture-pane -pt "$session" > "$transcript"
        if ${pkgs.gnugrep}/bin/grep -qE "$pattern" "$transcript"; then
          return 0
        fi

        now="$(${pkgs.coreutils}/bin/date +%s)"
        if [ $((now - start)) -ge "$timeout_secs" ]; then
          echo "Timed out waiting for pattern: $pattern" >&2
          cat "$transcript" >&2
          exit 1
        fi

        ${pkgs.coreutils}/bin/sleep 0.2
      done
    }

    ${pkgs.tmux}/bin/tmux send-keys -t "$session" 'print READY' Enter
    wait_for 'READY' 10

    ${pkgs.tmux}/bin/tmux send-keys -t "$session" ':env' Enter
    wait_for 'TOOL CONFIGURATION' 10
    wait_for 'debug requests' 10

    printf 'terminal smoke ok\n' > "$artifact_dir/summary.txt"
    echo "Host terminal smoke passed."
    cat "$transcript"
  '';
  hostSmokeServicesScript = ''
    ${resolveFlakeDir}
    artifact_dir="''${SINNIX_HOST_SMOKE_ARTIFACT_DIR:-}"
    cleanup_artifacts=0
    if [ -n "$artifact_dir" ]; then
      mkdir -p "$artifact_dir"
    else
      artifact_dir="$(mktemp -d -t sinnix-host-smoke-services.XXXXXX)"
      cleanup_artifacts=1
    fi
    headers_file="$artifact_dir/transmission.headers"
    body_file="$artifact_dir/transmission.body"

    unit_path_audit_out="$artifact_dir/unit-path-audit.txt"

    cleanup() {
      if [ "$cleanup_artifacts" -eq 1 ]; then
        rm -f "$headers_file" "$body_file" "$unit_path_audit_out" "$artifact_dir/summary.txt"
        rmdir "$artifact_dir" >/dev/null 2>&1 || true
      fi
    }
    trap cleanup EXIT

    need_active() {
      unit="$1"
      if [ "$(${pkgs.systemd}/bin/systemctl is-active "$unit")" != "active" ]; then
        echo "$unit is not active" >&2
        exit 1
      fi
    }

    need_active below.service
    need_active machine-telemetry.service

    telemetry_db="/realm/state/machine-telemetry/telemetry.sqlite"
    [ -s "$telemetry_db" ]

    now="$(${pkgs.coreutils}/bin/date +%s)"
    latest_sample="$(${pkgs.sqlite}/bin/sqlite3 "$telemetry_db" "SELECT COALESCE(MAX(strftime('%s', observed_at)), 0) FROM metric_sample;")"
    if [ $((now - latest_sample)) -gt 120 ]; then
      echo "machine telemetry output is stale: $telemetry_db" >&2
      exit 1
    fi

    ${pkgs.findutils}/bin/find /realm/state/below/store -type f | ${pkgs.gnugrep}/bin/grep -q .

    session_id="inactive"
    if [ "$(${pkgs.systemd}/bin/systemctl is-active transmission.service)" = "active" ]; then
      ${pkgs.curl}/bin/curl -sS -D "$headers_file" -o "$body_file" \
        http://127.0.0.1:9091/transmission/rpc || true
      ${pkgs.gnugrep}/bin/grep -q '409 Conflict' "$headers_file"
      session_id="$(${pkgs.gawk}/bin/awk -F': ' '/X-Transmission-Session-Id/ {print $2}' "$headers_file" | ${pkgs.coreutils}/bin/tr -d '\r')"
      [ -n "$session_id" ]
    fi

    if ! ${pkgs.python3}/bin/python3 "$_flake_dir/dots/_ai/tools/unit_path_audit.py" \
        > "$unit_path_audit_out" 2>&1
    then
      echo "unit_path_audit found a command missing from a unit's resolved PATH:" >&2
      cat "$unit_path_audit_out" >&2
      exit 1
    fi

    printf 'services smoke ok\nsession_id=%s\n' "$session_id" > "$artifact_dir/summary.txt"
    echo "Host service smoke passed."
  '';
  hostSmokeCliScript = ''
    artifact_dir="''${SINNIX_HOST_SMOKE_ARTIFACT_DIR:-}"
    cleanup_artifacts=0
    if [ -n "$artifact_dir" ]; then
      mkdir -p "$artifact_dir"
    else
      artifact_dir="$(mktemp -d -t sinnix-host-smoke-cli.XXXXXX)"
      cleanup_artifacts=1
    fi

    cleanup() {
      if [ "$cleanup_artifacts" -eq 1 ]; then
        rm -f \
          "$artifact_dir/polylogue-help.txt" \
          "$artifact_dir/summary.txt"
        rmdir "$artifact_dir" >/dev/null 2>&1 || true
      fi
    }
    trap cleanup EXIT

    polylogue --help > "$artifact_dir/polylogue-help.txt"

    printf 'cli smoke ok\n' > "$artifact_dir/summary.txt"
    echo "Host CLI smoke passed."
  '';
  hostSmokeAllScript = ''
    ${resolveFlakeDir}
    artifact_root="''${SINNIX_HOST_SMOKE_ROOT:-/realm/device/sinnix-prime/host-smoke}"
    run_id="$(${pkgs.coreutils}/bin/date -u +%Y%m%dT%H%M%SZ)-$$"
    run_dir="$artifact_root/$run_id"
    mkdir -p "$run_dir"

    (
      export SINNIX_HOST_SMOKE_ARTIFACT_DIR="$run_dir/terminal"
      ${hostSmokeTerminalScript}
    )

    (
      export SINNIX_HOST_SMOKE_ARTIFACT_DIR="$run_dir/services"
      ${hostSmokeServicesScript}
    )

    (
      export SINNIX_HOST_SMOKE_ARTIFACT_DIR="$run_dir/cli"
      ${hostSmokeCliScript}
    )

    cat > "$run_dir/summary.json" <<EOF
    {
      "run_id": "$run_id",
      "flake_dir": "$_flake_dir",
      "artifacts": {
        "terminal": "$run_dir/terminal",
        "services": "$run_dir/services",
        "cli": "$run_dir/cli"
      }
    }
    EOF

    echo "Host smoke suite passed."
    echo "Artifacts: $run_dir"
  '';
in
{
  inherit
    mkAppCommand
    scriptPkgs
    resolveFlakeDir
    loadCheckTargets
    rebuildLock
    rebuildContainmentFlags
    rebuildGuard
    guardedActivate
    rebuildDefaultArgs
    rebuildServicePath
    hostBuildArgs
    avoidRepoCwdForActivation
    activationCommands
    activationPackages
    ;

  appCommands = activationCommands // {
    build-system = {
      description = "Build the workstation generation without activation";
      script = ''
        ${resolveFlakeDir}
        _invoke_flake_dir="$_flake_dir"
        ${hostBuildArgs}
        ${rebuildDefaultArgs}
        exec ${pkgs.nix}/bin/nix build --no-link --print-out-paths \
          "$_invoke_flake_dir#nixosConfigurations.sinnix-prime.config.system.build.toplevel" \
          "''${rebuild_args[@]}" "''${nix_override_args[@]}"
      '';
    };
    check = {
      description = "Run the default semantic check tier, or evaluate it with --no-build";
      script = ''
        ${resolveFlakeDir}
        if [ "''${AGENTCTL_PRINCIPAL:-}" = agent-control ] \
          && [ "''${AGENTCTL_OPERATION:-}" != check ] \
          && [ "''${AGENTCTL_OPERATION:-}" != verify_quick ]; then
          exec agentctl job start sinnix check --workspace "$_flake_dir" --wait -- "$@"
        fi
        exec 9>/tmp/sinnix-switch.lock
        if ! ${pkgs.util-linux}/bin/flock --nonblock 9; then
          echo "sinnix check: waiting for the current Nix operation" >&2
          ${pkgs.util-linux}/bin/flock 9
        fi
        _check_no_build=0
        _check_build_args=()
        while (( $# )); do
          case "$1" in
            --no-build) _check_no_build=1; shift ;;
            --max-jobs|--cores)
              if (( $# < 2 )) || ! [[ "$2" =~ ^[1-9][0-9]*$ ]]; then
                echo "sinnix check: $1 requires a positive integer" >&2
                exit 64
              fi
              _check_build_args+=("$1" "$2")
              shift 2
              ;;
            *) echo "sinnix check: unsupported argument '$1'" >&2; exit 64 ;;
          esac
        done
        ${loadCheckTargets "checks"}
        cd "$_flake_dir"
        if [ "$_check_no_build" = 0 ]; then
          # Build every check even after one fails, so one run names all failures.
          ${pkgs.nix}/bin/nix build --no-link --keep-going --accept-flake-config "''${_check_build_args[@]}" "''${checks_targets[@]}"
        fi
        echo "Default check tier complete."
      '';
    };
    check-master = {
      description = "Verify committed master on explicit request";
      script = ''
        _flake_dir="git+file://''${SINNIX_ROOT:-/mnt/nvme-1tb/development/project/sinnix/repo}?ref=master"
        ${loadCheckTargets "checks"}
        ${pkgs.nix}/bin/nix build --no-link --accept-flake-config "''${checks_targets[@]}"
      '';
    };
    lint = {
      description = "Lint Nix and shell files without modifying sources, and assert the /realm taxonomy";
      script = ''
        ${resolveFlakeDir}
        cd "$_flake_dir"
        # Every tool runs, then the command reports. Under `set -e` a failing
        # first tool aborted the whole script, so a red deadnix meant statix
        # and shellcheck simply never executed -- two thirds of this command's
        # advertised surface was dark for as long as any deadnix warning
        # stood, and the output looked like a normal short failure rather than
        # a skipped suite. Whoever fixes one tool deserves to see the others.
        lint_failed=""

        echo "Running deadnix..."
        ${pkgs.deadnix}/bin/deadnix --fail --no-lambda-arg --no-lambda-pattern-names . \
          || lint_failed="$lint_failed deadnix"

        echo "Running statix..."
        ${pkgs.statix}/bin/statix check || lint_failed="$lint_failed statix"

        # Include shell test harnesses: an assertion that cannot fail gives
        # false verification even when the runtime script itself is sound.
        # Zsh is excluded because shellcheck cannot parse it.
        echo "Running shellcheck on runtime and test scripts..."
        shellcheck_targets="$(${pkgs.ripgrep}/bin/rg -Il '^#!.*\b(bash|sh)\b' scripts pkgs modules flake/tests || true)"
        if [ -n "$shellcheck_targets" ]; then
          while IFS= read -r target; do
            [ -n "$target" ] || continue
            ${pkgs.shellcheck}/bin/shellcheck --severity=warning "$target" || lint_failed="$lint_failed shellcheck:$target"
          done <<<"$shellcheck_targets"
        fi

        # The /realm taxonomy assertion rides here because this command backs
        # the `verify_quick` operation every lane crosses before it publishes,
        # so a rename that moves data without updating the manifest (or the
        # reverse) fails at the commit that authors it. It reads the live
        # filesystem and so cannot be a flake check; it skips absent roots, so
        # it is a no-op wherever /realm is not mounted.
        echo "Running sinnix fs layout on the /realm taxonomy..."
        ${scriptPkgs.sinnix-fs}/bin/sinnix-fs layout || lint_failed="$lint_failed filesystem-layout"

        if [ -n "$lint_failed" ]; then
          echo
          echo "Lint FAILED:$lint_failed"
          exit 1
        fi
        echo "Linting complete!"
      '';
    };

    check-heavy = {
      description = "Evaluate and build the heavy non-default check tier";
      script = ''
        ${resolveFlakeDir}
        if [ "''${AGENTCTL_PRINCIPAL:-}" = agent-control ] \
          && [ "''${AGENTCTL_OPERATION:-}" != check_heavy ]; then
          exec agentctl job start sinnix check_heavy --workspace "$_flake_dir" --wait -- "$@"
        fi
        cd "$_flake_dir"

        ${loadCheckTargets "heavyChecks"}

        ${pkgs.nix}/bin/nix build --no-link --accept-flake-config "''${heavyChecks_targets[@]}"

        echo "Heavy check suite complete."
      '';
    };

    check-all = {
      description = "Evaluate both semantic tiers once and build their selected derivations";
      script = ''
        ${resolveFlakeDir}
        if [ "''${AGENTCTL_PRINCIPAL:-}" = agent-control ] \
          && [ "''${AGENTCTL_OPERATION:-}" != check_all ]; then
          exec agentctl job start sinnix check_all --workspace "$_flake_dir" --wait -- "$@"
        fi
        cd "$_flake_dir"

        ${loadCheckTargets "checks"}
        ${loadCheckTargets "heavyChecks"}
        ${pkgs.nix}/bin/nix build --no-link --accept-flake-config \
          "''${checks_targets[@]}" "''${heavyChecks_targets[@]}"

        echo "Full non-host semantic check suite complete."
      '';
    };

    clean = {
      description = "Garbage collect + optimise nix store (nh clean all)";
      script = ''
        if [ "$(id -u)" -ne 0 ]; then
          echo "Error: This command must be run as root (use 'sudo nix run .#clean')"
          exit 1
        fi
        exec ${pkgs.nh}/bin/nh clean all
      '';
    };

    agenix = {
      description = "Manage encrypted secrets with agenix";
      script = ''
        cd /realm/state/secrets/sinnix && exec ${inputs.agenix.packages.${system}.default}/bin/agenix "$@"
      '';
    };

    beads-migrate = {
      description = "Move every task store to stock bd 1.3.4 with a verified backup (run once after the reboot that installs it)";
      script = ''
        exec ${scriptPkgs.beads-migrate}/bin/beads-migrate "$@"
      '';
    };

    host-smoke-terminal = {
      description = "Run an opt-in tmux-driven host smoke probe for interactive terminal integrations";
      script = hostSmokeTerminalScript;
    };

    host-smoke-services = {
      description = "Run an opt-in live host smoke probe for long-running service surfaces, including the exit-127 unit-PATH audit";
      script = hostSmokeServicesScript;
    };

    host-smoke-all = {
      description = "Run the full opt-in host smoke suite and persist terminal/service/CLI artifacts";
      script = hostSmokeAllScript;
    };
  };

  # Category order for display grouping
  categoryOrder = [
    "Core"
    "Validate"
    "Maintain"
    "Smoke"
  ];

  commandDocs = [
    {
      name = "check";
      category = "Core";
      description = "Validate flake outputs and config assertion tests";
    }
    {
      name = "build-system";
      category = "Core";
      description = "Build the workstation generation without activation";
    }
    {
      name = "format";
      category = "Core";
      description = "Format via treefmt";
    }
  ]
  ++ activationCommandDocs
  ++ [
    {
      name = "lint";
      category = "Validate";
      description = "Run deadnix/statix/shellcheck and the /realm taxonomy assertion";
    }
    {
      name = "check-heavy";
      category = "Validate";
      description = "Heavy semantic check tier";
    }
    {
      name = "check-all";
      category = "Validate";
      description = "Default + heavy semantic check tiers";
    }
    {
      name = "update";
      category = "Maintain";
      description = "Update flake inputs";
    }
    {
      name = "clean";
      category = "Maintain";
      description = "Garbage collect + optimise store (nh clean all)";
    }
    {
      name = "agenix";
      category = "Maintain";
      description = "Manage encrypted secrets";
    }
    {
      name = "beads-migrate";
      category = "Maintain";
      description = "Move the task stores to stock bd 1.3.4 with verified backups";
    }
    {
      name = "smoke";
      category = "Smoke";
      description = "Host smoke suite (smoke [terminal|services])";
    }
  ];
}
