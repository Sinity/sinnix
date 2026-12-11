# Event-driven focused-window capture with a periodic attempt floor.
# The daemon owns capture mechanics; its CLI arguments below set policy.
# The daily byte ceiling stops runaway writes until the next UTC day.
{
  mkServiceModule,
  config,
  lib,
  helpers,
  pkgs,
  ...
}@args:
let
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
  screenDaemon = scriptPkgs.sinnix-capture-screen;
  lakeRoot = config.sinnix.paths.activityRoot;
  laneDir = "${config.sinnix.paths.capturePaths.screen-frames}";
  uid = toString config.users.users.${config.sinnix.user.name}.uid;
  outcomePath = "/run/user/${uid}/sinnix-capture-screen-outcome.json";
  cfg = config.sinnix.services.capture-screen;
in
mkServiceModule {
  name = "capture-screen";
  defaultOnDesktop = true;
  description = "Per-window screen frame capture: Hyprland events + idle-pause + 30s floor, p-hash dedup, WebP q80";
  extraOptions = {
    periodicFloorSeconds = lib.mkOption {
      type = lib.types.int;
      default = 30;
      description = "Seconds between periodic capture attempts when no other trigger fires.";
    };
    idlePauseSeconds = lib.mkOption {
      type = lib.types.int;
      default = 3;
      description = "Seconds the cursor must sit still before the idle-pause trigger fires (approximates a typing/attention pause).";
    };
    dedupHammingThreshold = lib.mkOption {
      type = lib.types.int;
      default = 4;
      description = "Max p-hash Hamming distance (out of 64 bits) still treated as a duplicate of the previous frame for the same window.";
    };
    maxWidth = lib.mkOption {
      type = lib.types.int;
      default = 1920;
      description = "Frames wider than this are downscaled before WebP encoding.";
    };
    quality = lib.mkOption {
      type = lib.types.int;
      default = 80;
      description = "WebP encode quality.";
    };
    dailyCeilingBytes = lib.mkOption {
      type = lib.types.int;
      default = 10000000000;
      description = "Daily write ceiling that suspends capture until the next UTC day (default 10GB).";
    };
  };
  configFn = _: {
    sinnix.capture.producers.capture-screen = {
      directories = [ laneDir ];
      outputs = [
        {
          path = laneDir;
          name = "screen-frames";
          eventDriven = true;
          committedEnvelope = true;
          producerOutcome = {
            path = outcomePath;
            maxAgeSeconds = lib.max 300 (3 * cfg.periodicFloorSeconds);
          };
          # A resolved focused window is this lane's whole product: without it a
          # frame cannot be attributed to an application, a workspace, or a
          # terminal session, and the daemon can keep reporting "active (running)"
          # while every record it writes has these fields null. `monitor` is
          # included because a frame with no output identity is equally unusable.
          requiredPayloadFields = [
            "window_class"
            "workspace"
            "geometry.width"
            "monitor"
          ];
        }
      ];
      stream.startLimit = {
        intervalSec = 300;
        burst = 5;
      };

      execStart = lib.escapeShellArgs [
        "${screenDaemon}/bin/sinnix-capture-screen"
        "--capture-root"
        lakeRoot
        "--lane"
        "screen-frames"
        "--outcome-path"
        outcomePath
        "--grim-bin"
        "${pkgs.grim}/bin/grim"
        "--hyprctl-bin"
        "${pkgs.hyprland}/bin/hyprctl"
        "--sinnix-capture-bin"
        "${scriptPkgs.sinnix-capture}/bin/sinnix-capture"
        "--periodic-floor-seconds"
        (toString cfg.periodicFloorSeconds)
        "--idle-pause-seconds"
        (toString cfg.idlePauseSeconds)
        "--dedup-hamming-threshold"
        (toString cfg.dedupHammingThreshold)
        "--max-width"
        (toString cfg.maxWidth)
        "--quality"
        (toString cfg.quality)
        "--daily-ceiling-bytes"
        (toString cfg.dailyCeilingBytes)
      ];
      description = "Per-window screen frame capture (Hyprland events + idle-pause + 30s floor)";
    };
  };
} args
