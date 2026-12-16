# System diagnostics and introspection tools
#
# Hardware introspection and performance-analysis tooling, and a per-boot
# capture of boot timing, high-priority journal lines and the kernel log.
{
  pkgs,
  lib,
  config,
  inputs,
  helpers,
  ...
}:
let
  inherit (config.sinnix.machine) isDesktop;
  telemetryRoot = config.sinnix.paths.machineRoot;
  username = config.sinnix.user.name;
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;

  journaldBaseDir = "${telemetryRoot}/syslog";
  bootMetricsDir = "${journaldBaseDir}/boot-metrics";

  coreDiagnostics = with pkgs; [
    hwinfo
    inxi
    lshw
    smartmontools
    nvme-cli
    hdparm
  ];

  captureBootMetrics = pkgs.writeShellApplication {
    name = "sinnix-capture-boot-metrics";
    runtimeInputs = with pkgs; [
      coreutils
      findutils
      util-linux
      systemd
    ];
    text = ''
      set -euo pipefail
      # A long boot can outlast the timer and multi-user.target. Exit between
      # attempts so this oneshot does not itself hold boot completion open.
      if [ "$(systemctl show --property=FinishTimestampMonotonic --value)" = 0 ]; then
        echo "Boot is still running; retrying capture after 30 seconds."
        exit 75
      fi
      BOOT_ID="$(cat /proc/sys/kernel/random/boot_id)"
      OUT_DIR="${bootMetricsDir}/$BOOT_ID"
      mkdir -p "$OUT_DIR"
      systemd-analyze time > "$OUT_DIR/time.txt"
      systemd-analyze blame > "$OUT_DIR/blame.txt"
      journalctl -b -p 0..3 > "$OUT_DIR/journal-errors.log"
      dmesg > "$OUT_DIR/dmesg.log"
    '';
  };

  # The working disks: the system, /realm and the development volume. The
  # archive disks are filled deliberately and are not watched. One threshold:
  # at 85% Btrfs still has room to allocate metadata and a cleanup can run.
  fillThreshold = 85;
  watchedVolumes = lib.unique [
    "/"
    config.sinnix.paths.realmRoot
    config.sinnix.paths.developmentVolume
  ];
  fillCheck = pkgs.writeShellApplication {
    name = "sinnix-fill-check";
    runtimeInputs = [ pkgs.coreutils ];
    text = ''
      # Fails, and so notifies, while any watched filesystem is at or above
      # the threshold; one line per filesystem says which.
      status=0
      while read -r source target used; do
        used="''${used%\%}"
        if [ "$used" -ge ${toString fillThreshold} ]; then
          echo "$target ($source) is $used% full, at or above ${toString fillThreshold}%" >&2
          status=1
        else
          echo "$target ($source) is $used% full"
        fi
      done < <(df --output=source,target,pcent ${lib.escapeShellArgs watchedVolumes} | tail -n +2 | sort -u -k1,1)
      exit "$status"
    '';
  };

in
{
  config = lib.mkMerge [
    # A filling disk is the earliest warning that some producer lost its
    # bound; the failure notification names the filesystem.
    (lib.mkIf isDesktop (
      lib.sinnix.mkScheduledJob
        {
          unitName = "sinnix-fill-check";
          description = "Check the working disks against the fill threshold";
        }
        {
          manager = "user";
          execStart = lib.getExe fillCheck;
          timer = {
            onCalendar = "hourly";
            persistent = true;
            description = "Hourly disk fill check";
          };
        }
    ))
    # The /realm taxonomy matches its declared shape (sinnix_lib.layout).
    # It reads the live disks, so it is a host check rather than a lint or
    # flake check; a rename that moves data without the manifest, or the
    # reverse, fails here within a day and notifies.
    (lib.mkIf isDesktop (
      lib.sinnix.mkScheduledJob
        {
          unitName = "sinnix-realm-layout";
          description = "Check /realm against its declared taxonomy";
        }
        {
          manager = "user";
          execStart = "${scriptPkgs.sinnix-fs}/bin/sinnix-fs layout";
          serviceConfig.TimeoutStartSec = "10min";
          unit.unitConfig.RequiresMountsFor = [ config.sinnix.paths.realmRoot ];
          timer = {
            onCalendar = "daily";
            persistent = true;
            description = "Daily /realm taxonomy check";
          };
        }
    ))
    (lib.sinnix.mkScheduledJob
      {
        unitName = "sinnix-capture-boot-metrics";
        description = "Capture boot metrics";
        surface = config.sinnix.runtime.units.sinnix-capture-boot-metrics;
      }
      {
        execStart = "${captureBootMetrics}/bin/sinnix-capture-boot-metrics";
        serviceConfig = {
          RestartForceExitStatus = [ 75 ];
          RestartSec = "30s";
        };
        unit = {
          # The script checks actual manager boot completion; ordering after
          # multi-user.target alone does not cover every pending startup job.
          after = [
            "systemd-journald.service"
            "multi-user.target"
          ];
        };
        timer = {
          onBootSec = "3min";
          accuracySec = "10s";
        };
      }
    )
    {
      environment.systemPackages = lib.mkIf isDesktop (
        coreDiagnostics
        ++ [
          scriptPkgs.asbl-no-moar
          scriptPkgs.sinnix-runtime # sinnix-observe
        ]
      );

      # User-owned: these hold boot-metrics captures, not journald's own store.
      systemd.tmpfiles.rules = [
        "d ${journaldBaseDir} 0750 ${username} users -"
        "d ${bootMetricsDir} 0750 ${username} users -"
      ];

      sinnix.runtime.units.sinnix-capture-boot-metrics = {
        unit = "sinnix-capture-boot-metrics.service";
        notifyOnFailure = true;
      };
    }
  ];
}
