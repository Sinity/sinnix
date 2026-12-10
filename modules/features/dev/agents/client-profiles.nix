# Registry-driven MCP table for the generated Codex system configuration.
# Imported by mcp.nix.
{
  lib,
  inputs,
  mcpRegistry,
  tomlFormat,
  paths,
  projects,
}:
let
  inherit (mcpRegistry)
    selectClientServersForProfile
    renderCodexServer
    ;
  codexDefaults = builtins.fromTOML (builtins.readFile (inputs.self + "/dots/codex/config.toml"));
  trusted =
    lib.genAttrs
      ([
        paths.activeProjectRoot
        projects.sinnix.path
        projects.sinex.path
        projects.polylogue.path
        projects.polylogue_sinex_common.path
        projects.lynchpin.path
      ])
      (_: {
        trust_level = "trusted";
      });
  codexSystemConfigFile = tomlFormat.generate "codex-system-config.toml" (
    codexDefaults
    // {
      log_dir = "${paths.codexStateRoot}/logs";
      sqlite_home = "${paths.codexStateRoot}/sqlite";
      projects = codexDefaults.projects // trusted;
      mcp_servers = lib.mapAttrs renderCodexServer (selectClientServersForProfile "default" "codex");
    }
  );
in
{
  inherit
    codexSystemConfigFile
    ;
}
