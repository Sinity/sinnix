{
  mkFeatureModule,
  pkgs,
  ...
}@args:
mkFeatureModule {
  path = [
    "desktop"
    "sessionRestore"
  ];
  description = "Save the desktop working session and restore it after a reboot";
  configFn =
    {
      config,
      lib,
      helpers,
      user,
      pkgs,
      ...
    }:
    let
      scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
      executable = "${scriptPkgs.sinnix-desktop-session}/bin/sinnix-desktop-session";
      graphical = "graphical-session.target";
      restore = "sinnix-desktop-restore";
      snapshot = "sinnix-desktop-snapshot";
      sessionBound = {
        partOf = [ graphical ];
        requisite = [ graphical ];
        after = [ graphical ];
      };
    in
    lib.mkIf
      (config.sinnix.features.desktop.hyprland.enable && config.sinnix.features.desktop.terminal.enable)
      (
        lib.mkMerge [
          (lib.sinnix.mkScheduledJob
            {
              unitName = snapshot;
              description = "Save the desktop working session";
            }
            {
              manager = "user";
              execStart = "${executable} snapshot";
              unit = sessionBound // {
                after = sessionBound.after ++ [ "${restore}.service" ];
              };
              serviceConfig = {
                Slice = "background.slice";
                TimeoutStartSec = "20s";
                UMask = "0077";
                # A run every minute: drop the manager's per-run
                # Starting/Finished/Deactivated lines; failures still log.
                LogLevelMax = "notice";
              };
              timer = {
                intervalSec = 60;
                accuracySec = "1us";
              };
            }
          )
          {
            environment.systemPackages = [ scriptPkgs.sinnix-desktop-session ];
            sinnix.persistence.home.directories = lib.mkIf (!config.sinnix.features.desktop.browser.enable) [
              ".local/state/sinnix"
            ];

            systemd.user.timers.${snapshot} = sessionBound // {
              wantedBy = lib.mkForce [ graphical ];
              after = sessionBound.after ++ [ "${restore}.service" ];
              timerConfig.OnActiveSec = "1s";
            };

            systemd.user.services.${restore} = sessionBound // {
              # Home Manager installs the scoped Chrome launcher in the user
              # profile. The user manager supplies a separate PATH at login.
              path = [ "/etc/profiles/per-user/${user}" ];
              description = "Restore the previous boot's desktop working session";
              after = sessionBound.after ++ [
                "noctalia.service"
                "agentctl-pools.service"
              ];
              wantedBy = [ graphical ];
              serviceConfig = {
                Type = "oneshot";
                ExecStart = "${executable} restore --executable ${executable}";
                TimeoutStartSec = "55s";
                UMask = "0077";
              };
            };
          }
        ]
      );
} args
