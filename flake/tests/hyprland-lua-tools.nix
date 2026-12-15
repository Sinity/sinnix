{ inputs, ... }:
{
  perSystem =
    { system, sinnixScriptRegistry, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
    in
    {
      checks.hyprland-lua-tools =
        pkgs.runCommand "hyprland-lua-tools-check"
          {
            nativeBuildInputs = [
              pkgs.bash
              pkgs.coreutils
              pkgs.jq
              pkgs.python3
              pkgs.shellcheck
            ];
          }
          ''
            chrome=${sinnixScriptRegistry.packageSet.sinnix-chrome-control}/bin/sinnix-chrome-control
            hypr="$TMPDIR/sinnix-hypr-control"
            keyboard="$TMPDIR/sinnix-keyboard-control"
            cp ${../../dots/_ai/skills/desktop-control/scripts/hypr-control.sh} "$hypr"
            cp ${../../dots/_ai/skills/desktop-control/scripts/keyboard-control.sh} "$keyboard"
            chmod +x "$hypr" "$keyboard"
            patchShebangs "$hypr" "$keyboard"
            shellcheck -S warning "$hypr" "$keyboard"
            ${pkgs.bash}/bin/bash ${./hyprland-lua-tools.sh} "$chrome" "$hypr" "$keyboard"
            touch "$out"
          '';
    };
}
