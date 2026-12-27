# Agent launcher profile registry. Renderers and wrapper mechanics live in
# modules/features/dev/agents/; this file owns only their variants.
{ ports }:
let
  research = {
    toolsets = [
      "web"
      "browser"
      "file"
      "skills"
      "todo"
      "memory"
      "session_search"
      "code_execution"
      "delegation"
      "clarify"
    ];
    mcpProfile = "browser";
    reasoningEffort = "high";
    delegation = {
      max_iterations = 60;
      max_concurrent_children = 6;
    };
    voiceEnabled = false;
  };

  # Local models through LiteLLM, which requires its master key; names live in local-models.nix.
  localHermes = model: {
    toolsets = [ "hermes-cli" ];
    model = {
      default = model;
      provider = "custom";
      base_url = "http://127.0.0.1:${toString ports.litellm.public}/v1";
    };
    apiKeySecret = "litellm-master-key";
  };
in
{
  # Profile config and matching `hermes-<name>` wrapper. The base `hermes`
  # command is fixed in clis.nix. Builder defaults stay with the builder.
  hermesProfiles = {
    inherit research;
    # Keep a separate interactive profile name with the research behavior.
    oracle = research;

    mirror = {
      toolsets = [
        "skills"
        "todo"
        "memory"
        "session_search"
        "clarify"
        "tts"
      ];
    };

    local = localHermes "local-chat";

    # Completion sampler, deliberately without web, file, or delegation tools.
    sampler = localHermes "local-chat" // {
      voiceEnabled = false;
    };
  };

  # The private npm prefix owns each upstream executable; the managed command
  # selects the default MCP set.
  claudeProfiles = {
    default = {
      binName = "claude";
      mcpConfigName = "mcp";
    };
  };

  # The Shell profile keeps native account and session ownership without
  # importing the interactive workspace or its MCP tools.
  claudeShellProfile = {
    binName = "claude-shell-ai";
    mcpProfile = "shell";
    mcpConfigName = "mcp-shell-ai";
    workspaceAccess = false;
  };
}
