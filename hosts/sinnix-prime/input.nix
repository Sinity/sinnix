{
  pkgs,
  lib,
  inputs,
  config,
  ...
}:
let
  username = config.sinnix.user.name;
  keylogRoot = config.sinnix.paths.capturePaths.keylog;
  interceptTools = pkgs.interception-tools;
  capsPlugin = pkgs.interception-tools-plugins.caps2esc;
  interceptBouncePkg =
    inputs.intercept-bounce.packages.${pkgs.stdenv.hostPlatform.system}.intercept-bounce;
  scribePkg = inputs.scribe-tap.packages.${pkgs.stdenv.hostPlatform.system}.default;
  # The grab waits for every held key to be released (input/grab-when-released.py).
  grabWhenReleased = pkgs.writers.writePython3 "grab-when-released" { flakeIgnore = [ "E501" ]; } (
    builtins.readFile ./input/grab-when-released.py
  );
  interceptCmd = "${grabWhenReleased} ${interceptTools}/bin/intercept $DEVNODE";
  bounceCmd = lib.escapeShellArgs [
    "${interceptBouncePkg}/bin/intercept-bounce"
    "--debounce-time"
    "40ms"
    # Statistics go to stderr daily and at exit, in the plain-text form: the
    # JSON form is ~830 lines per device node, and the exit dump of a stop
    # exhausted journald's per-unit rate limit (7,016 lines suppressed on
    # 2026-12-07), which would also drop the next start's grab-when-released
    # line. Individual bounces are still logged by --log-bounces.
    "--log-interval"
    "24h"
    "--log-bounces"
  ];
  # scribe-tap does no window/app attribution: root-privileged compositor
  # polling does not work against this host's Hyprland runtime layout, so
  # attribution is a downstream timestamp-join against ActivityWatch.
  # Raw mouse/pointer events (motion, buttons, scroll) are captured alongside
  # keyboard content unconditionally -- there is no flag for it.
  scribeCmd = lib.escapeShellArgs [
    "${scribePkg}/bin/scribe-tap"
    "--data-dir"
    keylogRoot
    "--log-dir"
    "${keylogRoot}/logs"
    "--log-mode"
    "events"
    "--translate"
    "xkb"
    "--xkb-layout"
    "pl"
  ];
  capsCmd = lib.escapeShellArgs [
    "${capsPlugin}/bin/caps2esc"
    "-m"
    "1"
  ];
  uinputCmd = "${interceptTools}/bin/uinput -d $DEVNODE";
  pipeline = lib.concatStringsSep " | " [
    interceptCmd
    bounceCmd
    scribeCmd
    capsCmd
    uinputCmd
  ];
  # Pointer devices need their own job rather than the keyboard `pipeline`:
  # intercept-bounce's 40ms debounce window is tuned for keyboard chatter and
  # would eat legitimate fast double-clicks/scroll ticks, and caps2esc is a
  # keyboard-specific remapper with no defined behavior for EV_REL/EV_ABS.
  # Mouse events pass through unmodified other than scribe-tap's capture tap.
  mousePipeline = lib.concatStringsSep " | " [
    interceptCmd
    scribeCmd
    uinputCmd
  ];

  logitechMaintenance = pkgs.writeShellScript "logitech-maintenance" ''
    #!/usr/bin/env bash
    set -uo pipefail

    SOLAAR="${pkgs.solaar}/bin/solaar"
    RATBAGCTL="${pkgs.libratbag}/bin/ratbagctl"
    MKTEMP="${pkgs.coreutils}/bin/mktemp"
    RM="${pkgs.coreutils}/bin/rm"

    tmp=$($MKTEMP 2>/dev/null || true)
    if [ -n "$tmp" ]; then
      if "$SOLAAR" show >"$tmp" 2>/dev/null; then
        for name in "Powerplay Wireless Charging System" "Wireless Charging System" "POWERPLAY" "Powerplay"; do
          "$SOLAAR" config "$name" charge_control_mode max >/dev/null 2>&1 && break
        done
        for name in "G502 Wireless" "G502" "Wireless Gaming Mouse"; do
          if "$SOLAAR" config "$name" battery_saver off >/dev/null 2>&1; then
            "$SOLAAR" config "$name" battery_alert_threshold 0 >/dev/null 2>&1 || true
            break
          fi
        done
      fi
      "$RM" -f "$tmp" >/dev/null 2>&1 || true
    fi

    if "$RATBAGCTL" list >/dev/null 2>&1; then
      "$RATBAGCTL" list | while IFS=: read -r dev desc; do
        case "$desc" in
          *G502*|*G-POWERPLAY*|*Powerplay*)
            for led in 0 1; do
              "$RATBAGCTL" "$dev" led "$led" set mode on >/dev/null 2>&1 || true
              "$RATBAGCTL" "$dev" led "$led" set color ff9900 >/dev/null 2>&1 || true
              "$RATBAGCTL" "$dev" led "$led" set brightness 8 >/dev/null 2>&1 || true
              "$RATBAGCTL" "$dev" led "$led" set duration 0 >/dev/null 2>&1 || true
            done
            ;;
        esac
      done
    fi

    exit 0
  '';
in
{
  services = {
    interception-tools = {
      enable = true;
      udevmonConfig = ''
        - JOB: "${pipeline}"
          DEVICE:
            LINK: "/dev/input/by-id/.*Logitech.*event-kbd"
            NAME: ".*Logitech.*"
        - JOB: "${mousePipeline}"
          DEVICE:
            LINK: "/dev/input/by-id/.*Logitech.*event-mouse"
            NAME: ".*Logitech.*"
      '';
    };
    ratbagd.enable = true;
    udev.packages = [ pkgs.solaar ];
  };
  programs.dconf.enable = true;

  sinnix.runtime.units.interception-tools = {
    unit = "interception-tools.service";
    captures = [
      {
        name = "keylog";
        path = "${keylogRoot}/logs";
        eventDriven = true;
        staleAfterSeconds = 3600;
      }
    ];
  };

  systemd = {
    tmpfiles.rules = [
      "d ${keylogRoot} 0700 ${username} users -"
      "d ${keylogRoot}/events 0700 ${username} users -"
      "d ${keylogRoot}/logs 0700 ${username} users -"
    ];

    user = {
      services.logitech-maintenance = {
        description = "Ensure Logitech G502/Powerplay charge and LED state";
        after = [
          "graphical-session.target"
          "ratbagd.service"
        ];
        wants = [
          "graphical-session.target"
          "ratbagd.service"
        ];
        serviceConfig = {
          Type = "oneshot";
          ExecStartPre = "${pkgs.coreutils}/bin/sleep 5";
          ExecStart = logitechMaintenance;
          Restart = "on-failure";
          RestartSec = 10;
        };
        wantedBy = [ "graphical-session.target" ];
      };
    };
  };

  systemd.services.interception-tools = {
    unitConfig.RequiresMountsFor = [ keylogRoot ];
    # An activation never restarts the remapper: a restart takes the keyboard
    # away from whoever is typing (2026-12-07 21:46: 40 s of raw keyboard, then
    # stuck keys). A changed remapper applies at boot or at a chosen restart.
    restartIfChanged = false;
    serviceConfig =
      (lib.sinnix.mkRuntimeServiceConfig {
        runtimeInventory = config.sinnix.runtime.inventory;
        unit = "interception-tools.service";
      })
      // {
        ExecStartPre = [
          (pkgs.writeShellScript "interception-tools-init-keylog" ''
            install -d -m 0700 -o ${username} -g users ${keylogRoot} ${keylogRoot}/events ${keylogRoot}/logs
          '')
        ];
      };
  };
}
