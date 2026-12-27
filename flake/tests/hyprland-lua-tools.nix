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
            export NO_LIVE_DESKTOP=${./no-live-desktop.sh}
            # A reachable real tool stops the test before it runs any helper.
            mkdir real
            ln -s ${pkgs.coreutils}/bin/true real/wtype
            if PATH="$PWD/real:$PATH" ${pkgs.bash}/bin/bash ${./hyprland-lua-tools.sh} \
              "$chrome" "$hypr" "$keyboard" 2>refusal; then
              echo "the test ran with a real wtype on PATH" >&2
              exit 1
            fi
            grep -F "a real wtype is on PATH" refusal
            test ! -e "$TMPDIR/bin"
            ${pkgs.bash}/bin/bash ${./hyprland-lua-tools.sh} "$chrome" "$hypr" "$keyboard"
            touch "$out"
          '';
    };
}
