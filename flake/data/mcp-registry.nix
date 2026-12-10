{ lib }:
let
  pruneAttrs = lib.filterAttrs (_: value: value != null && value != [ ] && value != { });
  readActions =
    tool: actions:
    map (action: {
      inherit tool;
      arguments = { inherit action; };
    }) actions;

  # Every server describes itself in one line: pi lists that description in
  # its system prompt and ranks tool searches by it.
  undescribed = lib.attrNames (
    lib.filterAttrs (_: server: (server.description or "") == "") rawRegistry
  );
  registry = lib.throwIf (undescribed != [ ]) (
    "flake/data/mcp-registry.nix: these servers have no description: "
    + lib.concatStringsSep ", " undescribed
  ) rawRegistry;

  rawRegistry = {
    context7 = {
      description = "Current third-party library and API documentation, resolved by library id";
      transport = "http";
      tier = "remote-core";
      url = "https://mcp.context7.com/mcp";
      clients = [
        "claude"
        "codex"
        "hermes"
        "pi"
        "antigravity"
      ];
      codex.bearer_token_env_var = "CONTEXT7_API_KEY";
      pi.headers.Authorization = "Bearer \${CONTEXT7_API_KEY}";
      hermes.headers.Authorization = "Bearer \${CONTEXT7_API_KEY}";
    };

    claudia = {
      description = "Claudia gallery: music-video production recipes, visual canon, assets, shot planning and prompt lint";
      transport = "http";
      # The shared Claudia skill and kit cover routine media work.
      # Explicit opt-in only; no standard client profile loads this server.
      tier = "optional-media";
      url = "https://claudia.gallery/mcp";
      clients = [
        "claude"
        "codex"
        "hermes"
        "pi"
      ];
    };

    firecrawl = {
      description = "Web page scraping and crawling for readable page content";
      transport = "stdio";
      tier = "browser-mcp";
      command = "mcp-firecrawl";
      clients = [
        "claude"
        "hermes"
      ];
    };

    lynchpin = {
      description = "Personal analysis hub: cross-source timelines, correlations, and materialized products";
      transport = "stdio";
      tier = "deep-evidence";
      # Analyses run for minutes.
      callTimeoutSeconds = 300;
      command = "mcp-lynchpin";
      # Mixed routers stay change at the tool grain. These action contracts are
      # documented reads and are admitted through mcp.call without mcp.change.
      gatewayReadOnlyRoutes =
        readActions "lynchpin_project" [
          "campaign_evidence"
          "campaign_progress"
          "campaign_scope_delta"
          "verification_regression"
          "project_trajectory"
          "project_context"
          "repos"
          "files"
          "commits"
          "github"
        ]
        ++ readActions "lynchpin_evidence" [
          "coverage"
          "confidence"
        ]
        ++ readActions "lynchpin_personal" [
          "phone"
          "health"
          "media"
          "reports"
        ]
        ++ readActions "lynchpin_machine" [
          "status"
          "workloads"
          "benchmarks"
          "diagnostics"
        ]
        ++ readActions "lynchpin_ops" [ "receipt" ];
      clients = [
        "codex"
        "claude"
        "hermes"
      ];
    };

    polylogue = {
      description = "AI session archive and live sessions: search past Claude, Codex and ChatGPT work; find running agents, message them and check delivery";
      transport = "stdio";
      tier = "recall";
      command = "mcp-polylogue";
      # Exceeds the daemon's 30 s read deadline so its typed refusal arrives first.
      callTimeoutSeconds = 35;
      profiles = {
        evidence = { };
        browser = { };
        default = { };
      };
      clients = [
        "codex"
        "claude"
        "hermes"
        "pi"
        "antigravity"
      ];
    };

    skwir = {
      description = "Interactive desktop file manager: search, inspect, select, and propose reviewed file operations in Skwir";
      transport = "stdio";
      tier = "desktop-tools";
      desktopOnly = true;
      command = "mcp-skwir";
      callTimeoutSeconds = 300;
      codex.tool_timeout_sec = 300;
      clients = [
        "claude"
        "codex"
        "hermes"
        "pi"
        "antigravity"
      ];
    };

    sinex = {
      description = "Sinex capture platform: query captured events and their substrate";
      transport = "stdio";
      tier = "recall";
      command = "mcp-sinex";
      clients = [
        "codex"
        "claude"
        "hermes"
        "pi"
        "antigravity"
      ];
    };
  };

  profileTiers = {
    default = [
      "remote-core"
      "recall"
      "desktop-tools"
    ];
    evidence = [
      "remote-core"
      "recall"
      "desktop-tools"
      "deep-evidence"
    ];
    browser = [
      "remote-core"
      "recall"
      "desktop-tools"
      "deep-evidence"
      "browser-mcp"
    ];
  };

  selectClientServersForProfile =
    desktop: profile: client:
    let
      tiers = profileTiers.${profile};
    in
    lib.mapAttrs
      (
        _: server:
        let
          profileOverride = (server.profiles or { }).${profile} or { };
        in
        lib.recursiveUpdate server profileOverride
      )
      (
        lib.filterAttrs (
          _: server:
          (!(server.desktopOnly or false) || desktop)
          && builtins.elem client server.clients
          && builtins.elem (server.tier or "full") tiers
        ) registry
      );

  # Claude Code mcpServers entry.
  renderClaudeServer =
    _name: server:
    pruneAttrs (
      if server.transport == "http" then
        {
          type = "http";
          inherit (server) url;
        }
      else
        let
          claude = server.claude or { };
        in
        {
          inherit (server) command;
          args = claude.args or server.args or [ ];
          env = claude.env or server.env or { };
        }
    );

  # Codex `[mcp_servers.<name>]` TOML entry as a Nix attrset (caller renders TOML).
  renderCodexServer =
    _name: server:
    pruneAttrs (
      if server.transport == "http" then
        let
          codex = server.codex or { };
        in
        {
          inherit (server) url;
          bearer_token_env_var = codex.bearer_token_env_var or null;
        }
      else
        let
          codex = server.codex or { };
        in
        {
          inherit (server) command;
          args = codex.args or server.args or [ ];
          env = codex.env or server.env or { };
          startup_timeout_sec = codex.startup_timeout_sec or null;
          tool_timeout_sec = codex.tool_timeout_sec or null;
        }
    );

  # Hermes mcp_servers entry.  Its YAML format accepts the native stdio and
  # streamable-HTTP shapes, including config-level ${VAR} substitution.
  renderHermesServer =
    _name: server:
    pruneAttrs (
      if server.transport == "http" then
        let
          hermes = server.hermes or { };
        in
        {
          inherit (server) url;
          headers = hermes.headers or server.headers or { };
        }
      else
        let
          hermes = server.hermes or { };
        in
        {
          inherit (server) command;
          args = hermes.args or server.args or [ ];
          env = hermes.env or server.env or { };
        }
    );

  # Pi `mcpServers` entry (~/.pi/agent/mcp.json). Every server is `deferred`:
  # its tools are declared to the model only after `tool_search` finds them,
  # so the servers cost one tool declaration until one is needed. The
  # description is what Pi lists in the system prompt and ranks searches by.
  renderPiServer =
    _name: server:
    let
      pi = server.pi or { };
    in
    pruneAttrs (
      {
        inherit (server) description;
        exposure = pi.exposure or "deferred";
        timeout = server.callTimeoutSeconds or null;
      }
      // (
        if server.transport == "http" then
          {
            inherit (server) url;
            headers = pi.headers or server.headers or { };
          }
        else
          {
            inherit (server) command;
            args = pi.args or server.args or [ ];
            env = pi.env or server.env or { };
          }
      )
    );

  forDesktop = desktop: {
    registry = lib.filterAttrs (_: server: !(server.desktopOnly or false) || desktop) registry;
    selectClientServersForProfile = selectClientServersForProfile desktop;
    inherit
      profileTiers
      renderClaudeServer
      renderCodexServer
      renderHermesServer
      renderPiServer
      ;
  };
in
forDesktop false // { inherit forDesktop; }
