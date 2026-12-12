# CLI feature runtime checks over the evaluated Home Manager packages.
{ inputs, ... }:
let
  inherit (inputs.nixpkgs) lib;
in
{
  perSystem =
    { system, sinnixScriptRegistry, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      testLib = import ../test-lib.nix { inherit inputs lib; };
      inherit (testLib)
        evalTestSpec
        mkFeatureTest
        mkHmRuntimeCheck
        ;

      cliCoreRuntimeSpec = mkFeatureTest {
        name = "cli-core-runtime";
        feature = "sinnix.features.cli.core.enable";
        assertions = _config: [ ];
      };

      cliPolylogueRuntimeSpec = mkFeatureTest {
        name = "cli-polylogue-runtime";
        feature = "sinnix.features.cli.polylogue.enable";
        assertions = _config: [ ];
      };
      cliPolylogueRuntime = mkHmRuntimeCheck system {
        name = "cli-polylogue-runtime-check";
        evaluated = evalTestSpec system cliPolylogueRuntimeSpec;
        homePackages = [ "polylogue" ];
        nativeBuildInputs = [ pkgs.gnugrep ];
        # The installed CLI answers its help, lists its verbs, describes one
        # verb and serves MCP; the help's wording belongs to Polylogue.
        script = ''
          expect() {
            if ! grep -q -- "$2" "$1"; then
              echo "cli-polylogue-runtime: $1 has no line matching '$2'; it reads:" >&2
              cat "$1" >&2
              exit 1
            fi
          }
          polylogue --help > help
          expect help '^look .*read'
          polylogue help read > read-help
          expect read-help '^read('
          polylogue mcp --help > mcp-help
          expect mcp-help 'MCP'
        '';
      };
      # Provably fails when: the rendered ssh config stops isolating the
      # GitHub key from the agent (verified by removing IdentityAgent = none
      # from modules/features/cli/core.nix), or the wildcard host stops
      # setting AddKeysToAgent=false.
      cliCoreRuntime = mkHmRuntimeCheck system {
        name = "cli-core-runtime-check";
        evaluated = evalTestSpec system cliCoreRuntimeSpec;
        nativeBuildInputs = [ pkgs.openssh.out ];
        homeFiles = [ ".ssh/config" ];
        script = ''
          ssh_config="$HOME/.ssh/config"
          ssh -G -F "$ssh_config" github.com > "$TMPDIR/github-ssh-config"
          grep -qx 'batchmode yes' "$TMPDIR/github-ssh-config"
          grep -qx 'identityagent none' "$TMPDIR/github-ssh-config"
          grep -qx "identityfile $HOME/.ssh/id_ed25519" "$TMPDIR/github-ssh-config"
          grep -qx 'identitiesonly yes' "$TMPDIR/github-ssh-config"

          # The wildcard prevents unrelated hosts from importing keys into
          # gpg-agent as well.
          ssh -G -F "$ssh_config" example.org > "$TMPDIR/default-ssh-config"
          grep -qx 'addkeystoagent false' "$TMPDIR/default-ssh-config"
        '';
      };
    in
    {
      checks = {
        cli-core-runtime = cliCoreRuntime;
        cli-lynchpin-mcp-roots =
          let
            probe = pkgs.writeShellScriptBin "lynchpin-python" ''
              set -euo pipefail
              [[ "$LYNCHPIN_REPO_ROOT" = /fixture/lynchpin/repo ]]
              [[ "$LYNCHPIN_LOCAL_ROOT" = /fixture/lynchpin/repo/.lynchpin ]]
              [[ "$SINEX_ROOT" = /fixture/sinex/repo ]]
              [[ "$POLYLOGUE_ROOT" = /fixture/polylogue/repo ]]
              [[ "$SINNIX_ROOT" = /fixture/sinnix/repo ]]
              [[ "$RAWLOG_FILE" = /fixture/journal/raw-log.md ]]
              [[ "$1" = -m && "$2" = lynchpin.mcp.cli && "$3" = fixture-argument ]]
            '';
            wrappers = import ../../modules/features/dev/agents/mcp-tools.nix {
              inherit lib pkgs inputs;
              scriptPkgs.lynchpin-python = probe;
              config = {
                environment.variables = {
                  LYNCHPIN_REPO_ROOT = "/fixture/lynchpin/repo";
                  SINEX_ROOT = "/fixture/sinex/repo";
                  POLYLOGUE_ROOT = "/fixture/polylogue/repo";
                  SINNIX_ROOT = "/fixture/sinnix/repo";
                  RAWLOG_FILE = "/fixture/journal/raw-log.md";
                };
              };
            };
          in
          pkgs.runCommand "cli-lynchpin-mcp-roots" { } ''
            export LYNCHPIN_REPO_ROOT=/retired/lynchpin
            export LYNCHPIN_LOCAL_ROOT=/retired/lynchpin/.lynchpin
            export SINEX_ROOT=/retired/sinex
            export POLYLOGUE_ROOT=/retired/polylogue
            export SINNIX_ROOT=/retired/sinnix
            export RAWLOG_FILE=/retired/journal.md
            ${wrappers.mcpLynchpinBin}/bin/mcp-lynchpin fixture-argument
            touch "$out"
          '';
        cli-lynchpin-host-storage =
          let
            host = inputs.self.nixosConfigurations.sinnix-prime.config;
            runtime = host.system.build.lynchpinRuntime;
            home = host.home-manager.users.${host.sinnix.user.name};
          in
          assert home.home.sessionVariables.LYNCHPIN_PYTHON == "${runtime}/bin/lynchpin-python";
          assert lib.any (package: toString package == toString runtime) home.home.packages;
          pkgs.runCommand "cli-lynchpin-host-storage" { } ''
            test -x ${runtime}/bin/lynchpin-python
            test -x ${runtime}/bin/lynchpin-mcp
            touch "$out"
          '';
        cli-lynchpin-python-runtime =
          let
            cli = inputs.self.nixosConfigurations.sinnix-prime.config.system.build.polylogueCli;
            privatePython = inputs.lynchpin.packages.${system}.api-python;
          in
          pkgs.runCommand "cli-lynchpin-python-runtime"
            {
              nativeBuildInputs = [ cli ];
              EXPECTED_POLYLOGUE = "${cli}/bin/polylogue";
            }
            ''
              export PATH="${privatePython}/bin:${cli}/bin:$PATH"
              mkdir poisoned
              printf 'raise RuntimeError("foreign Python path was inherited")\n' > poisoned/duckdb.py
              export PYTHONPATH="$PWD/poisoned"
              export _PYTHON_SYSCONFIGDATA_NAME=foreign_sysconfig
              export _PYTHON_HOST_PLATFORM=foreign_platform
              ${sinnixScriptRegistry.packageSet.lynchpin-python}/bin/lynchpin-python - <<'EOF'
              import os
              import sys
              import shutil
              import subprocess
              from pathlib import Path
              import duckdb
              import lynchpin
              import lynchpin.sources.activitywatch
              import lynchpin.sources.activitywatch_raw
              assert sys.version_info[:2] == (3, 14)
              assert "site-packages" in lynchpin.__file__
              assert Path(shutil.which("polylogue")).resolve() == Path(os.environ["EXPECTED_POLYLOGUE"]).resolve()
              subprocess.run(["polylogue", "help", "read"], check=True, stdout=subprocess.DEVNULL)
              assert not any(name in os.environ for name in (
                  "PYTHONPATH", "_PYTHON_SYSCONFIGDATA_NAME", "_PYTHON_HOST_PLATFORM"
              ))
              EOF
              touch "$out"
            '';
      };

      checks = {
        cli-polylogue-runtime = cliPolylogueRuntime;
      };

      checks = {
      };
    };
}
