# Registry-driven MCP table for the generated Codex system configuration.
# Imported by mcp.nix.
{
  lib,
  codexDefaults,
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
      mcp_servers = lib.mapAttrs renderCodexServer codexServers;
    }
  );
  # `codex exec -p worker`: a coordinator-started worker keeps the global and
  # repository instructions and its built-in tools, without the skill catalog
  # or registry MCP servers (about 2.6k first-call tokens on 2026-12-15).
  codexWorkerProfileFile = tomlFormat.generate "codex-worker.config.toml" {
    skills.include_instructions = false;
    mcp_servers = lib.mapAttrs (_: _: { enabled = false; }) codexServers;
  };
  codexServers = selectClientServersForProfile "default" "codex";
in
{
  inherit
    codexSystemConfigFile
    codexWorkerProfileFile
    ;
}
