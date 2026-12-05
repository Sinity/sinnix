{
  mkServiceModule,
  pkgs,
  helpers,
  ...
}@args:
let
  scripts = helpers.mkSinnixPackagesFor pkgs;
  shared = pkgs.callPackage ../../pkgs/sinnix-lib/pkg.nix { };
  rank = pkgs.callPackage ../../pkgs/sinnix-rank-core/pkg.nix { sinnix-lib = shared; };
  python = pkgs.python3.withPackages (ps: [
    rank
    ps.pillow
  ]);
in
mkServiceModule {
  name = "phone-compare";
  description = "Serve media comparisons to the enrolled phone";
  configFn = { config, ... }: {
    boot.kernelModules = [ "tcp_bbr" ];
    sinnix.persistence.home.directories = [
      ".config/phone-compare"
      ".local/share/phone-compare"
    ];
    networking.firewall.interfaces.${config.sinnix.services.tailscale.interfaceName}.allowedTCPPorts = [
      8643
    ];
    systemd.user.services.phone-compare = {
      description = "Phone media comparison service";
      wantedBy = [ "default.target" ];
      unitConfig.ConditionPathExists = "%h/.config/phone-compare/server.py";
      path = [
        pkgs.ffmpeg-full
        pkgs.tailscale
        scripts.media-preview-cache
        scripts.video-projection
      ];
      serviceConfig = {
        ExecStart = "${python}/bin/python %h/.config/phone-compare/server.py";
        Restart = "on-failure";
        RestartSec = 5;
        UMask = "0077";
        Slice = "background.slice";
      };
    };
  };
} args
