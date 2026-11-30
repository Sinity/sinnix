# System diagnostics and introspection tools
#
# Hardware introspection and performance-analysis tooling.
{
  pkgs,
  lib,
  config,
  helpers,
  ...
}:
let
  inherit (config.sinnix.machine) isDesktop;
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;

  coreDiagnostics = with pkgs; [
    hwinfo
    inxi
    lshw
    smartmontools
    nvme-cli
    hdparm
  ];
in
{
  environment.systemPackages = lib.mkIf isDesktop (
    coreDiagnostics
    ++ [
      scriptPkgs.asbl-no-moar
      scriptPkgs.nuke-builds
      scriptPkgs.sinnix-runtime # sinnix-observe
    ]
  );
}
