# Polylogue service module evaluation checks.
#
# The live wrapper is the daemon's command and the browser host, and the
# user's polylogue.toml names the archive for both; the host manifest allows
# the packaged extension ID.
#
# Provably fails when: the unit's ExecStart or the host manifest stops going
# through the polylogue wrapper, the wrapper overrides its caller's XDG
# directories, the deployment file stops naming the archive under liveRoot,
# or the configured extension and manifest disagree.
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
      inherit (testLib)
        evalTestSpec
        hmFor
        mkServiceTest
        ;

      sentinelDataDir = "/tmp/sinnix-polylogue-service-sentinel";
      liveRoot = "/tmp/sinnix-polylogue-live-sentinel";
      liveSpec = mkServiceTest {
        name = "polylogue-live";
        service = "polylogue";
        extraModules = [
          (_: {
            sinnix.services.polylogue.dataDir = sentinelDataDir;
            sinnix.services.polylogue.liveRoot = liveRoot;
            sinnix.features.desktop.browser.enable = true;
          })
        ];
        assertions = _config: [ ];
      };
      liveEvaluated = evalTestSpec system liveSpec;
      hm = hmFor liveEvaluated.config;
      liveService = hm.systemd.user.services.polylogue-live;
      extension = inputs.polylogue-rewrite.packages.${system}.polylogue-extension;
      linkedExtension = hm.xdg.dataFile."polylogue/extension";
      hostManifest =
        hm.home.file.".config/chrome-ws/NativeMessagingHosts/com.polylogue.browser_capture.json".source;
      polylogueTmpfiles = liveEvaluated.config.systemd.tmpfiles.rules;
      archiveInventory = liveEvaluated.config.sinnix.runtime.inventory.polylogue;
    in
    {
      checks = {
        polylogue-command-binding =
          let
            probe = pkgs.writeShellScriptBin "polylogue" ''
              set -euo pipefail
              test "$XDG_DATA_HOME" = /caller/data
              test "$XDG_STATE_HOME" = /caller/state
              test "$XDG_CONFIG_HOME" = /caller/config
              test "''${POLYLOGUE_MCP_SOCKET:-}" = "''${EXPECTED_MCP_SOCKET:-}"
              test "$1" = mcp
              test "$2" = 'one argument'
            '';
            wrapper = import ../../modules/lib/polylogue-cli.nix {
              inherit lib pkgs;
              inputs.polylogue-rewrite.packages.${system}.polylogue = probe;
            };
            mcp =
              cli: mcpSocket:
              (import ../../modules/features/dev/agents/mcp-tools.nix {
                inherit lib pkgs inputs;
                scriptPkgs = { };
                config.system.build.polylogueCli = cli;
                config.sinnix.services.polylogue.mcpSocket = mcpSocket;
              }).mcpPolylogueBin;
            endpoint = "/run/user/1234/polylogue-mcp.sock";
          in
          pkgs.runCommand "polylogue-command-binding" { } ''
            # The command passes its caller's directories through: a caller
            # with its own XDG directories never reaches the live ones.
            export XDG_DATA_HOME=/caller/data XDG_STATE_HOME=/caller/state XDG_CONFIG_HOME=/caller/config
            ${wrapper}/bin/polylogue mcp 'one argument'
            EXPECTED_MCP_SOCKET=${endpoint} ${(mcp wrapper endpoint)}/bin/mcp-polylogue 'one argument'
            # Polylogue reads /etc/machine-id at start-up and the build sandbox
            # has none: run the MCP check with a copy of /etc that has one.
            mkdir etc
            cp -r /etc/. etc/
            echo 00000000000000000000000000000001 > etc/machine-id
            ${pkgs.util-linux}/bin/unshare --user --map-root-user --mount ${pkgs.bash}/bin/sh -c \
              '${pkgs.util-linux}/bin/mount --bind "$PWD/etc" /etc && exec "$0" "$@"' \
              ${pkgs.python3}/bin/python ${./polylogue-mcp.py} ${(mcp liveEvaluated.config.system.build.polylogueCli liveEvaluated.config.sinnix.services.polylogue.mcpSocket)}/bin/mcp-polylogue
            touch "$out"
          '';
        polylogue-live =
          assert liveService.Unit.X-SwitchMethod == "keep-old";
          assert linkedExtension.recursive;
          assert toString linkedExtension.source == "${extension}/share/polylogue/extension";
          pkgs.runCommand "sinnix-polylogue-live-check"
            {
              nativeBuildInputs = [ pkgs.jq ];
              execStart = liveService.Service.ExecStart;
              deployment = hm.xdg.configFile."polylogue/polylogue.toml".source;
              archiveRoot = "${liveRoot}/data/polylogue";
              cli = liveEvaluated.config.system.build.polylogueCli;
              wantedBy = builtins.toJSON liveService.Install.WantedBy;
              servicePolicy = builtins.toJSON liveService.Service;
              endpoint = liveEvaluated.config.sinnix.services.polylogue.mcpSocket;
              inherit extension hostManifest;
            }
            ''
              set -eu
              jq -e --arg endpoint "$endpoint" '.Environment | index("POLYLOGUE_MCP_SOCKET=" + $endpoint) != null' <<<"$servicePolicy"
              case "$endpoint" in /run/user/[0-9]*/polylogue-mcp.sock) ;; *) exit 1 ;; esac
              # The user's deployment file is the only archive binding.
              test "$(cat "$deployment")" = "archive = \"$archiveRoot\""
              id="$(cat "$extension/share/polylogue/extension-id")"
              wrapper="''${execStart% daemon}"
              test "$execStart" = "$cli/bin/polylogue daemon"
              case "$wrapper" in */bin/polylogue) ;; *) exit 1 ;; esac
              jq -e 'index("default.target") != null' <<<"$wantedBy" >/dev/null
              jq -e --arg wrapper "$wrapper" --arg id "$id" '
                .path == $wrapper and
                .allowed_origins == ["chrome-extension://\($id)/"]
              ' "$hostManifest" >/dev/null
              touch "$out"
            '';
        polylogue-archive-root =
          pkgs.runCommand "sinnix-polylogue-archive-root-check"
            {
              inherit sentinelDataDir;
              nativeBuildInputs = [ pkgs.jq ];
              actualTmpfiles = builtins.toJSON polylogueTmpfiles;
            }
            ''
              jq -e --arg root "$sentinelDataDir" '
                index("d \($root)/inbox 0700 sinity users -") != null and
                (map(select(startswith("L+ \($root)/inbox/"))) | length) == 0
              ' <<<"$actualTmpfiles" >/dev/null
              touch "$out"
            '';
        polylogue-runtime-inventory =
          pkgs.runCommand "sinnix-polylogue-runtime-inventory-check"
            {
              archiveRoot = "${liveRoot}/data/polylogue";
              nativeBuildInputs = [ pkgs.jq ];
              actual = builtins.toJSON archiveInventory;
            }
            ''
              jq -e --arg root "$archiveRoot" '.archiveRoot == $root' <<<"$actual" >/dev/null
              touch "$out"
            '';
      };
    };
}
