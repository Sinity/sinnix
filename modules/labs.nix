# The active product roots share one Btrfs filesystem. Each nested
# subvolume needs its own snapshot, even for a whole-state rollback.
{
  config,
  lib,
  pkgs,
  helpers,
  inputs,
  ...
}:
let
  cfg = config.sinnix;
  volume = cfg.paths.developmentVolume;
  declaration = pkgs.writeText "labd.json" (
    builtins.toJSON {
      user = cfg.user.name;
      perf = toString config.boot.kernelPackages.perf;
      nats = toString pkgs.nats-server;
      postgres = toString inputs.sinex.packages.${pkgs.stdenv.hostPlatform.system}.postgresql;
      root = "${volume}/state/.labd";
      development = "${volume}/development";
      polylogue = builtins.dirOf cfg.services.polylogue.dataHome;
      sinex = "${cfg.backup.sinexState.volume}/${cfg.backup.sinexState.subvolume}";
    }
  );
  labd = pkgs.writeShellScriptBin "labd" ''
    exec ${pkgs.python3}/bin/python3 -I ${./lib/labd/labd.py} ${declaration} "$@"
  '';
  tools = helpers.mkSinnixPackagesFor pkgs;
  nightly = pkgs.writeShellScript "lab-full" ''
    exec ${pkgs.python3}/bin/python3 -I ${./lib/labd/nightly.py} ${tools.agentctl}/bin/agentctl
  '';
in
{
  config = lib.mkIf (cfg.machine.isDesktop && cfg.services.polylogue.enable) (
    lib.mkMerge [
      {
        environment.systemPackages = [ labd ];
        system.build.labd = labd;
      }
      (lib.sinnix.mkScheduledJob
        {
          unitName = "lab-full";
          description = "Measure Polylogue Full in an offline state lab";
        }
        {
          manager = "user";
          execStart = nightly;
          serviceConfig.TimeoutStartSec = "2h 2min";
          timer = {
            onCalendar = "*-*-* 03:00:00";
            persistent = false;
            description = "Nightly Full before 05:00";
          };
        }
      )
    ]
  );
}
