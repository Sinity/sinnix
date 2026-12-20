# Generic MCP server tool wrappers; secrets reach them through
# modules/lib/secret-wrapper.nix. Plain helper (not a NixOS module), imported
# directly by mcp.nix's configFn rather than picked up by auto-import.
{
  lib,
  pkgs,
  scriptPkgs,
  config,
  inputs,
}:
let
  inherit
    (import ../../../lib/secret-wrapper.nix {
      inherit lib pkgs;
      inherit (config.sinnix) secrets;
    })
    mkSecretWrapper
    ;
  mcpFirecrawlBin = mkSecretWrapper "mcp-firecrawl" {
    command = "${scriptPkgs.mcp-firecrawl}/bin/mcp-firecrawl";
    secretNames = [ "firecrawl-api-key" ];
  };
  mcpLynchpinBin = mkSecretWrapper "mcp-lynchpin" {
    command = "${scriptPkgs.lynchpin-python}/bin/lynchpin-python";
    args = [
      "-m"
      "lynchpin.mcp.cli"
    ];
    # A managed launcher must not inherit retired roots from an older session.
    # Foundation owns these paths; standalone source overrides stay separate.
    env = {
      inherit (config.environment.variables)
        LYNCHPIN_REPO_ROOT
        SINEX_ROOT
        POLYLOGUE_ROOT
        SINNIX_ROOT
        RAWLOG_FILE
        ;
      LYNCHPIN_LOCAL_ROOT = "${config.environment.variables.LYNCHPIN_REPO_ROOT}/.lynchpin";
    };
  };
  mcpPolylogueBin =
    pkgs.runCommand "mcp-polylogue" { nativeBuildInputs = [ pkgs.makeBinaryWrapper ]; }
      ''
        mkdir -p $out/bin
        makeBinaryWrapper ${config.system.build.polylogueCli}/bin/polylogue $out/bin/mcp-polylogue \
          --set POLYLOGUE_MCP_SOCKET ${lib.escapeShellArg config.sinnix.services.polylogue.mcpSocket} \
          --add-flags mcp
      '';
  sinex = lib.attrByPath [ "services" "sinex" ] null config;
  sinexPackage =
    if sinex == null then
      inputs.sinex.packages.${pkgs.stdenv.hostPlatform.system}.sinexctl
    else
      sinex.package;
  # The address Sinex's module exports to login shells.
  sinexEndpoint = config.environment.sessionVariables.SINEX_ENDPOINT or "http://127.0.0.1:7171";
  mcpSinexText = ''
    #!${pkgs.runtimeShell}
    set -euo pipefail
    export SINEX_ENDPOINT="''${SINEX_ENDPOINT:-${sinexEndpoint}}"
    ${lib.optionalString (sinex != null) ''
      export SINEX_TOKEN_FILE="''${SINEX_TOKEN_FILE:-${sinex.stateDir}/tokens/agent.token}"
    ''}
    exec ${sinexPackage}/bin/sinexctl mcp "$@"
  '';
  # The user-facing files stay tiny out-of-store launchers, while the gateway
  # consumes the identical store-backed commands directly.
  mcpLynchpinText = ''
    #!${pkgs.runtimeShell}
    exec ${mcpLynchpinBin}/bin/mcp-lynchpin "$@"
  '';
  mcpPolylogueText = ''
    #!${pkgs.runtimeShell}
    exec ${mcpPolylogueBin}/bin/mcp-polylogue "$@"
  '';
in
{
  inherit
    mcpFirecrawlBin
    mcpLynchpinBin
    mcpPolylogueBin
    mcpLynchpinText
    mcpPolylogueText
    mcpSinexText
    ;
}
