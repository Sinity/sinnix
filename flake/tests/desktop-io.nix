# Interactive I/O accounting reaches the shell and the root peer slices.
{ inputs, ... }:
let
  inherit (inputs.nixpkgs) lib;
in
{
  perSystem =
    { system, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      testLib = import ../test-lib.nix { inherit inputs lib; };
      evaluated = testLib.evalTestSpec system (
        testLib.mkFeatureTest {
          name = "desktop-io";
          feature = "sinnix.machine.isDesktop";
          assertions =
            config:
            let
              protected =
                (map (name: config.systemd.slices.${name}.sliceConfig) [
                  "system"
                  "user"
                  "system-critical"
                ])
                ++ (map (name: config.systemd.user.slices.${name}.sliceConfig) [
                  "app"
                  "session"
                  "desktop"
                  "desktop-shell"
                ]);
            in
            (map (policy: {
              assertion = policy.IOAccounting;
              message = "Interactive I/O accounting must reach the shell and root peer slices";
            }) protected);
        }
      );
    in
    {
      checks.desktop-io =
        assert evaluated.config.sinnix.machine.isDesktop;
        pkgs.runCommand "desktop-io-check" { } ''
          touch "$out"
        '';
    };
}
