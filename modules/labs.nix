# Each nested subvolume needs its own snapshot, even for a whole-state
# rollback, and a snapshot stays on the filesystem of its source. So every
# volume that may hold a product's state has a cut directory of its own.
{
  config,
  lib,
  pkgs,
  inputs,
  ...
}:
let
  cfg = config.sinnix;
  volume = cfg.paths.developmentVolume;
  declaration = pkgs.writeText "labd.json" (
    builtins.toJSON {
      user = cfg.user.name;
      formatGuard = "${../flake/format-guard.py}";
      perf = toString pkgs.perf;
      nats = toString pkgs.nats-server;
      postgres = toString inputs.sinex.packages.${pkgs.stdenv.hostPlatform.system}.postgresql;
      root = "${volume}/state/.labd";
      roots = lib.genAttrs [ volume cfg.paths.realmRoot ] (path: "${path}/state/.labd");
      development = "${volume}/development";
      polylogue = builtins.dirOf cfg.services.polylogue.dataHome;
      sinex = "${cfg.backup.sinexState.volume}/${cfg.backup.sinexState.subvolume}";
    }
  );
  labd = pkgs.writeShellScriptBin "labd" ''
    exec ${pkgs.python3}/bin/python3 -I ${./lib/labd}/labd.py ${declaration} "$@"
  '';
in
{
  config = lib.mkIf (cfg.machine.isDesktop && cfg.services.polylogue.enable) (
    lib.mkMerge [
      {
        environment.systemPackages = [ labd ];
        system.build.labd = labd;
      }
      # The cut of the last activation stays until the next one. While the live
      # index is refilled, its copy there would grow to the size of an index.
      (lib.sinnix.mkScheduledJob
        {
          unitName = "labd-expire-index";
          description = "Drop Polylogue's index from state cuts older than a day";
        }
        {
          execStart = "${lib.getExe labd} expire-index 24";
          timer = {
            onCalendar = "daily";
            persistent = true;
            description = "Daily removal of the index from older state cuts";
          };
        }
      )
    ]
  );
}
