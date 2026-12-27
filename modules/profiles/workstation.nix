# Interactive workstation profile.
#
# Applied automatically to desktop hosts: zram swap, the slices' memory
# protection and priorities, RAPL power caps, panic capture, scratch
# sweeping, and the bounded stop timeout that keeps one wedged session unit
# from owning the whole reboot (docs/resource-control.md).
{
  lib,
  config,
  pkgs,
  helpers,
  ...
}:
let
  runtimeInventory = config.sinnix.runtime.inventory;
  inherit (helpers.data) runtimeDefaults;
  primaryUserUid = toString config.users.users.${config.sinnix.user.name}.uid;
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
  userTmpRoot = config.sinnix.paths.scratchRoot;
  panicLogCapture = pkgs.writeShellApplication {
    name = "sinnix-capture-panic-log";
    runtimeInputs = [ pkgs.coreutils ];
    text = ''
      set -eu

      out=/var/log/panic
      mkdir -p "$out"

      if [ -d /sys/fs/pstore ]; then
        for f in /sys/fs/pstore/*; do
          [ -e "$f" ] || continue
          cp -a "$f" "$out/$(date -u +%Y%m%dT%H%M%SZ)-$(basename "$f")" || true
        done
      fi
    '';
  };
  applyCpuPowerLimits = pkgs.writeShellApplication {
    name = "sinnix-apply-cpu-power-limits";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.gnugrep
    ];
    text = ''
      set -eu

      package=
      for candidate in /sys/class/powercap/intel-rapl:*; do
        [ -f "$candidate/name" ] || continue
        if grep -qx 'package-0' "$candidate/name"; then
          package="$candidate"
          break
        fi
      done

      [ -n "$package" ] || exit 0

      # Intel's maximum turbo power for the i7-13700K, also when sustained.
      # The processor slows itself down at its critical temperature.
      for constraint in 0 1; do
        printf '%s\n' 253000000 >"$package/constraint_''${constraint}_power_limit_uw"
      done
    '';
  };
in
{
  config = lib.mkIf config.sinnix.machine.isDesktop (
    lib.mkMerge [
      (lib.sinnix.mkScheduledJob
        {
          unitName = "sinnix-tmp-sweep";
          description = "Remove abandoned scratch with process and Git custody checks";
        }
        {
          # Root can observe non-dumpable holders. The program drops to the
          # declared owner before removal; no privileged deletion is allowed.
          manager = "system";
          user = "root";
          execStart = "${scriptPkgs.sinnix-tmp-sweep}/bin/sinnix-tmp-sweep --owner ${lib.escapeShellArg config.sinnix.user.name}";
          environment = {
            TMPDIR = userTmpRoot;
            SINNIX_TEMPORARY_ROOT = userTmpRoot;
          };
          unit.unitConfig.RequiresMountsFor = [ userTmpRoot ];
          serviceConfig = {
            # Cold metadata scans can wait on the busy scratch filesystem.
            TimeoutStartSec = "30min";
            NoNewPrivileges = true;
            CapabilityBoundingSet = [
              "CAP_DAC_READ_SEARCH"
              "CAP_SYS_PTRACE"
              "CAP_SETUID"
              "CAP_SETGID"
            ];
            ProtectSystem = "strict";
            ProtectHome = "read-only";
            ReadWritePaths = [
              userTmpRoot
              "/tmp"
            ];
          };
          timer = {
            # Nix scratch uses holder checks; PID-qualified producer scratch
            # also requires a dead allocator and a 24-hour age floor.
            # Unclassified managed scratch is proposed in dry-run only.
            #
            # Persistent catches an elapse missed while logged out.
            intervalSec = 900;
            persistent = true;
            description = "Periodic owned scratch sweep";
          };
        }
      )
      {
        # Zram is the only swap. Half of RAM (the module's default) fills
        # under concurrent load; cold pages compress about 3:1, so a device
        # the size of RAM gives the kernel room to keep compressing them
        # (docs/resource-control.md).
        zramSwap = {
          enable = true;
          memoryPercent = 100;
        };

        # The multi-generation LRU swaps the browser and daemons out while
        # gigabytes of file cache could be dropped. The classic LRU drops the
        # cache first (measured in docs/resource-control.md).
        systemd.tmpfiles.rules = [
          "w /sys/kernel/mm/lru_gen/enabled - - - - 0"
          # Keep opportunistic THP. Avoid synchronous reclaim for 2 MiB
          # faults on fragmented desktops (see docs/resource-control.md).
          "w /sys/kernel/mm/transparent_hugepage/defrag - - - - never"
        ];

        systemd.settings.Manager.StatusUnitFormat = "name";

        # No polkit password dialogs for wheel on unit management and power
        # actions: wheel already has NOPASSWD sudo, so the prompt is friction with
        # no security boundary behind it. Deliberately scoped to systemd1 and
        # login1 rather than a blanket YES, so genuinely unusual actions (disk
        # reformat via udisks, etc.) still surface.
        security.polkit.extraConfig = ''
          polkit.addRule(function(action, subject) {
            if (!subject.isInGroup("wheel")) return undefined;
            if (action.id.indexOf("org.freedesktop.systemd1.") === 0) {
              return polkit.Result.YES;
            }
            if (action.id.indexOf("org.freedesktop.login1.") === 0) {
              return polkit.Result.YES;
            }
            return undefined;
          });
        '';

        boot.kernel.sysctl = {
          # Rebuild and Home Manager activation reload a large user unit/D-Bus
          # surface in bursts; a longer queue keeps those events from being lost.
          "fs.inotify.max_queued_events" = 262144;

          "kernel.panic" = 60;
          "kernel.oops_all_cpu_backtrace" = 1;
          "kernel.hardlockup_all_cpu_backtrace" = 1;
          "kernel.softlockup_all_cpu_backtrace" = 1;
        };

        boot.kernelModules = [ "ramoops" ];
        boot.kernelParams = [
          "ramoops.record_size=262144"
          "ramoops.console_size=262144"
          "ramoops.ftrace_size=131072"
          "ramoops.dump_oops=1"
        ];

        systemd.services.sinnix-capture-panic-log = {
          description = "Capture previous-boot kernel panic/oops logs from pstore";
          wantedBy = [ "multi-user.target" ];
          after = [ "local-fs.target" ];
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
            ExecStart = "${panicLogCapture}/bin/sinnix-capture-panic-log";
          };
        };

        systemd.services.sinnix-cpu-power-limits = {
          description = "Set the Intel CPU package power limits";
          wantedBy = [ "multi-user.target" ];
          after = [ "multi-user.target" ];
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
            ExecStart = "${applyCpuPowerLimits}/bin/sinnix-apply-cpu-power-limits";
          };
        };

        # No periodic cache-drop machinery: kernel LRU reclaim is the cache bound,
        # and a drop_caches timer manufactures the pressure it claims to relieve
        # since MemAvailable already counts reclaimable cache.

        # systemd-oomd watches disposable agent work only: agent-tool.slice
        # and the slices of pools declared disposable in
        # sinnix.services.agentctl.pools carry ManagedOOMMemoryPressure
        # (runtime-defaults; agent CLIs, services and measurements do not).
        # This detects stalls inside the affected pool. The pressure
        # handler separately observes the host and desktop (agentctl.nix).
        systemd.oomd = {
          enable = true;
          enableRootSlice = false;
          enableSystemSlice = false;
          enableUserSlices = false;
        };

        # Devshell/agent scratch belongs on /realm NVMe, not the RAM-backed /tmp
        # tmpfs: `nix develop` uses `nix-shell.*` and `nix-develop-*` scratch
        # directories and can leave them after a normal exit. On the
        # /tmp tmpfs that population reaches ENOSPC, which truncates
        # heredocs and gives EMFILE in unrelated processes. The scratch root is
        # private to the operator (0700) rather than a shared 1777 tree, so the
        # sweeper below can decide ownership from the filesystem.
        #
        # Login sessions and the systemd user manager both use this scratch
        # root. System services keep the default /tmp.
        environment.sessionVariables.TMPDIR = userTmpRoot;
        systemd.user.settings.Manager.DefaultEnvironment = "TMPDIR=${userTmpRoot}";
        # The root is declared once in core.nix. Claude Code's separate
        # CLAUDE_CODE_TMPDIR points to this same location.

        # This native systemd instance owns the whole desktop and job plane.
        # A drop-in updates its settings without replacing the template or
        # restarting the user manager during activation.
        systemd.units."user@${primaryUserUid}.service" = {
          overrideStrategy = "asDropin";
          # The service builder also injects environment settings. This native
          # drop-in sets only activation flags, the umask and the user tree's
          # memory protection (flake/data/runtime-defaults.nix).
          # It is named overrides.conf like the template's drop-in and so
          # shadows it for this instance; the umask from modules/core.nix is
          # therefore restated here.
          text = ''
            [Service]
            UMask=${config.systemd.services."user@".serviceConfig.UMask}
            MemoryLow=${toString runtimeDefaults.userTreeMemoryLowMiB}M
            MemoryMin=${toString runtimeDefaults.userTreeMemoryMinMiB}M
            X-RestartIfChanged=false
            X-StopIfChanged=false
          '';
        };

        # user-<uid>.slice stays declared for the same reason as the
        # inventory's empty slices and carries the user tree's protection
        # (flake/data/runtime-defaults.nix).
        systemd.slices =
          lib.mapAttrs (_: sliceConfig: {
            inherit sliceConfig;
          }) runtimeInventory.slices.system
          // {
            "user-${primaryUserUid}".sliceConfig = {
              MemoryMin = "${toString runtimeDefaults.userTreeMemoryMinMiB}M";
              MemoryLow = "${toString runtimeDefaults.userTreeMemoryLowMiB}M";
            };
          };
        systemd.user.slices = lib.mapAttrs (_: sliceConfig: {
          inherit sliceConfig;
        }) runtimeInventory.slices.user;

        # The user manager stop timeout bounds shutdown of graphical-session members and their session scope.
        # Per-unit TimeoutStopSec overrides this default; the system manager keeps its own timeout for services that flush data.
        systemd.user.settings.Manager = {
          DefaultTimeoutStopSec = "15s";
          # Account I/O per user unit for systemd and machine telemetry.
          DefaultIOAccounting = true;
        };
      }
    ]
  );
}
