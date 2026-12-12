# Run the installed CLI, MCP launcher and no-sources daemon in an isolated
# XDG home. Check the login unit and the Chrome registration separately.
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
            sinnix.backup.polylogueStateRoot = sentinelDataDir;
            sinnix.services.polylogue.dataHome = "${liveRoot}/data";
            sinnix.features.desktop.browser.enable = true;
          })
        ];
        assertions = _config: [ ];
      };
      liveEvaluated = evalTestSpec system liveSpec;
      hm = hmFor liveEvaluated.config;
      liveService = hm.systemd.user.services.polylogue-live;
      cli = liveEvaluated.config.system.build.polylogueCli;
      manual =
        hmFor
          (evalTestSpec system (mkServiceTest {
            name = "polylogue-manual";
            service = "polylogue";
            extraModules = [
              {
                sinnix.services.polylogue = {
                  startDaemon = false;
                  readSources = false;
                };
                # Keep other public runtime contracts. The manual daemon must
                # start with no readable Voyage file, before a login shell.
                sinnix.secrets.paths = lib.mkOverride 40 (
                  liveEvaluated.config.sinnix.secrets.paths
                  // {
                    voyage-api-key = "/nonexistent/fixture-voyage";
                  }
                );
              }
            ];
            assertions = _: [ ];
          })).config;
      manualService = manual.systemd.user.services.polylogue-live;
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
            mcp =
              cli: mcpSocket:
              (import ../../modules/features/dev/agents/mcp-tools.nix {
                inherit lib pkgs inputs;
                scriptPkgs = { };
                config.system.build.polylogueCli = cli;
                config.sinnix.services.polylogue.mcpSocket = mcpSocket;
              }).mcpPolylogueBin;
            endpoint = "/tmp/polylogue-session/polylogue-mcp.sock";
          in
          assert manualService.Install.WantedBy == [ ];
          pkgs.runCommand "polylogue-command-binding"
            {
              start = lib.head manualService.Service.ExecStart;
              deployment = hm.xdg.configFile."polylogue/polylogue.toml".source;
            }
            ''
              XDG_DATA_HOME=/caller/data XDG_STATE_HOME=/caller/state XDG_CONFIG_HOME=/caller/config \
                EXPECTED_MCP_SOCKET=${endpoint} ${(mcp probe endpoint)}/bin/mcp-polylogue 'one argument'
              # Polylogue reads /etc/machine-id at start-up and the build sandbox
              # has none: run the MCP check with a copy of /etc that has one.
              mkdir etc
              cp -r /etc/. etc/
              echo 00000000000000000000000000000001 > etc/machine-id
              export HOME="$PWD/home" XDG_CONFIG_HOME="$PWD/config" XDG_RUNTIME_DIR="$PWD/run"
              export XDG_DATA_HOME="$PWD/data" XDG_STATE_HOME="$PWD/state" TZ=UTC
              mkdir -p "$HOME" "$XDG_CONFIG_HOME/polylogue"
              mkdir -m 0700 "$XDG_RUNTIME_DIR" ${dirOf endpoint}
              ln -s "$deployment" "$XDG_CONFIG_HOME/polylogue/polylogue.toml"
              ${pkgs.util-linux}/bin/unshare --user --map-root-user --mount ${pkgs.bash}/bin/sh -c \
                '${pkgs.util-linux}/bin/mount --bind "$PWD/etc" /etc && exec "$0" "$@"' \
                ${pkgs.python3}/bin/python ${./polylogue-mcp.py} ${(mcp cli endpoint)}/bin/mcp-polylogue \
                "$start" ${cli}/bin/polylogue ${endpoint}
              touch "$out"
            '';
        polylogue-live =
          assert liveService.Unit.X-SwitchMethod == "keep-old";
          assert liveService.Install.WantedBy == [ "default.target" ];
          assert liveService.Service.Type == "notify" && liveService.Service.NotifyAccess == "main";
          assert liveService.Service.WatchdogSec == 30;
          assert liveService.Service.Restart == "always" && liveService.Service.RestartSec == "5s";
          assert liveService.Service.RestartPreventExitStatus == "74 78";
          assert liveService.Service.TimeoutStopSec == "15min";
          assert linkedExtension.recursive;
          assert toString linkedExtension.source == "${extension}/share/polylogue/extension";
          pkgs.runCommand "sinnix-polylogue-live-check"
            {
              nativeBuildInputs = [ pkgs.jq ];
              execStart = lib.head liveService.Service.ExecStart;
              deployment = hm.xdg.configFile."polylogue/polylogue.toml".source;
              archiveRoot = "${liveRoot}/data/polylogue";
              inherit cli;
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
              grep -Fxq "exec $cli/bin/polylogue daemon" "$execStart"
              jq -e --arg program "$cli/bin/polylogue" --arg id "$id" '
                .path == $program and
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
