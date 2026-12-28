# ========================================
# PACKAGES: Custom packages for sinnix
# ========================================
#
# Script packages are defined in scripts.nix registry.
# This file re-exports them and can add non-script packages.
{
  # sinnixScriptRegistry (flake/script-registry.nix) is the one evaluation of
  # scripts.nix per perSystem `pkgs`, shared via `_module.args` -- not a
  # second re-walk of scripts/ for this file.
  perSystem =
    { lib, sinnixScriptRegistry, ... }:
    let
      publicPackageNames = [
        "rea"
        "beads"
        "ccusage"
        "codex-cloud-history"
        "freefall"
        "lynchpin-cli"
        "lynchpin-python"
        "mcp-firecrawl"
        "sinnix"
        "sinnix-agent-cli-locks"
        "sinnix-agent-gateway"
        "agentctl"
        "sinnix-rank-desktop"
        "sinnix-ui-run"
        "sinnix-phone-app"
        "sinnix-phone-app-install"
        "tunnel-client"
      ];
    in
    {
      # Keep the public flake package surface small. The full script registry is
      # still imported directly by modules/tests; only the explicitly supported
      # external package names stay under `packages` so `nix flake check` does
      # not walk every local convenience wrapper.
      packages = lib.getAttrs publicPackageNames sinnixScriptRegistry.packageSet;
    };
}
