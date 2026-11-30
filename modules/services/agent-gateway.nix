# The OpenAI Secure MCP endpoint for the operator's own ChatGPT.
#
# Single-user and operator-only: the gateway has the operator's full power by
# design. Remote shells and jobs run with the operator's environment, API keys
# included; those secrets stay on this host (docs/agent-gateway.md, Authority).
{
  mkServiceModule,
  config,
  lib,
  helpers,
  pkgs,
  inputs,
  ...
}@args:
let
  userName = config.sinnix.user.name;
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
  mcpTools = import ../features/dev/agents/mcp-tools.nix {
    inherit
      lib
      pkgs
      scriptPkgs
      config
      inputs
      ;
  };
  jsonFormat = pkgs.formats.json { };
  gatewayBin = "${scriptPkgs.sinnix-agent-gateway}/bin/sinnix-agent-gateway";
  tunnelClient = scriptPkgs.tunnel-client;
  brokeredMcpServers = [
    "lynchpin"
    "polylogue"
    "sinex"
  ];
  mcpBrokerCommands = {
    lynchpin = "${mcpTools.mcpLynchpinBin}/bin/mcp-lynchpin";
    polylogue = "${mcpTools.mcpPolylogueBin}/bin/mcp-polylogue";
    sinex = "${pkgs.writeScript "mcp-sinex" mcpTools.mcpSinexText}";
  };
  mcpBrokerServers = lib.mapAttrs (
    name: server:
    let
      brokered = builtins.elem name brokeredMcpServers;
      profile = (server.profiles or { }).lean or { };
    in
    {
      inherit (server) description transport tier;
      inherit brokered;
      callTimeoutSeconds = server.callTimeoutSeconds or 30;
      sessionPolicy = server.gatewaySessionPolicy or "per-call";
    }
    // lib.optionalAttrs brokered {
      command = mcpBrokerCommands.${name};
      args = profile.args or server.args or [ ];
      env = server.env or { };
      readOnlyRoutes = server.gatewayReadOnlyRoutes or [ ];
      readOnlyTools = server.gatewayReadOnlyTools or [ ];
    }
    // lib.optionalAttrs (!brokered) {
      reason =
        if server.transport != "stdio" then
          "transport requires an explicit remote credential contract"
        else
          "not admitted to the initial broker route";
    }
  ) helpers.data.mcpRegistry.registry;

  # Each served task store gets stock `bd serve` on demand: a loopback
  # activation socket the gateway calls, an idle-exiting systemd-socket-proxyd
  # in front, and the store's HTTP server behind it, which stops when the
  # proxy no longer needs it. The socket writes a fresh bearer token for its
  # session; the server and the gateway read the same file.
  servedStores = lib.filterAttrs (
    _: project: project.taskAuthority != null && project.taskAuthority.servePort != null
  ) config.sinnix.projects.entries;
  beadsBin = "${scriptPkgs.beads}/bin/bd";
  beadsServeIdle = "10min";
  beadsServeReady = 30;
  beadsServeUnit = project: "beads-serve-${project}";
  beadsServeToken = project: "%t/beads-serve/${project}.token";
  beadsServeEndpoints = project: {
    public = "127.0.0.1:${toString config.sinnix.projects.entries.${project}.taskAuthority.servePort}";
    backend = "127.0.0.1:${toString helpers.data.ports.beadsServe.${project}.backend}";
  };
  beadsServeTokenScript = pkgs.writeShellScript "beads-serve-token" ''
    set -euo pipefail
    umask 077
    ${pkgs.coreutils}/bin/mkdir -p "$XDG_RUNTIME_DIR/beads-serve"
    token="$XDG_RUNTIME_DIR/beads-serve/$1.token"
    ${pkgs.coreutils}/bin/head -c 32 /dev/urandom | ${pkgs.coreutils}/bin/base64 -w0 > "$token.new"
    ${pkgs.coreutils}/bin/mv "$token.new" "$token"
  '';
  beadsServeWait = pkgs.writeShellScript "beads-serve-wait" ''
    set -euo pipefail
    deadline=$((SECONDS + ${toString beadsServeReady}))
    until ${pkgs.curl}/bin/curl --silent --fail --output /dev/null "http://$1/healthz"; do
      if [ "$SECONDS" -ge "$deadline" ]; then
        echo "bd serve did not answer on $1 within ${toString beadsServeReady}s" >&2
        exit 1
      fi
      sleep 0.2
    done
  '';
in
mkServiceModule {
  name = "agent-gateway";
  description = "operator MCP gateway";
  extraOptions = {
    stateDir = lib.mkOption {
      type = lib.types.str;
      # The path predates single-endpoint configuration; it holds the audit
      # database, results and artifacts.
      default = "/home/${userName}/.local/state/sinnix/agent-gateway/operator";
      description = "Private persisted gateway audit, result and artifact state.";
    };
    maxResultBytes = lib.mkOption {
      type = lib.types.int;
      default = 262144;
      description = "Client response byte budget. Larger successful payloads use artifacts; chunked read operations also use this budget. This is not a Beads owner-output limit.";
    };
    autoStart = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Start the tunnel and its MCP server at user login.";
    };
    projects = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Canonical project IDs the gateway serves; empty means every configured project.";
    };
    tunnelId = lib.mkOption {
      type = lib.types.str;
      description = "Non-secret OpenAI tunnel identifier.";
    };
    runtimeKeyFile = lib.mkOption {
      type = lib.types.str;
      default = "/run/agenix/openai-tunnel-runtime-key";
      description = "Agenix runtime key of the OpenAI tunnel.";
    };
    healthPort = lib.mkOption {
      type = lib.types.port;
      default = 3088;
      description = "Loopback health, readiness, metrics, and UI port of the tunnel client.";
    };
  };
  configFn =
    { cfg, ... }:
    let
      configFile = jsonFormat.generate "sinnix-agent-gateway.json" {
        inherit (cfg) stateDir maxResultBytes;
        endpoint.scope.projects = cfg.projects;
        projects = config.sinnix.projects.entries;
        privateProjectCatalogFile = config.sinnix.projects.privateCatalogFile;
        inherit mcpBrokerServers;
        packageManifestPath = "${scriptPkgs.sinnix-agent-gateway}/share/sinnix-agent-gateway/manifest.json";
      };
      manifestCheck = pkgs.writeShellScriptBin "sinnix-agent-gateway-schema" ''
        set -euo pipefail
        exec ${gatewayBin} --config ${configFile} manifest
      '';
      manifestGate = pkgs.writeShellScript "sinnix-agent-gateway-manifest-check" ''
        set -euo pipefail
        exec ${gatewayBin} --config ${configFile} manifest-check
      '';
      selfTest = pkgs.writeShellScript "sinnix-agent-gateway-self-test" ''
        set -euo pipefail
        exec ${gatewayBin} --config ${configFile} self-test
      '';
      stateScaffold = pkgs.writeShellScript "sinnix-agent-gateway-state-scaffold" ''
        set -euo pipefail
        exec ${pkgs.coreutils}/bin/install -d -m 0700 ${lib.escapeShellArg cfg.stateDir}
      '';
      gatewayPath =
        lib.makeBinPath [
          pkgs.systemd
          scriptPkgs.sinnix-runtime # sinnix-observe
          scriptPkgs.beads
          scriptPkgs.sinnix-capture
        ]
        # Desktop adapters are managed out-of-store scripts. Their shebangs
        # and tools must see the same profiles as the graphical user session.
        # Keep the explicit paths above: capture is not necessarily installed
        # into either profile. AgentCTL tools come from the packaged wrapper.
        + ":/run/current-system/sw/bin:/etc/profiles/per-user/${userName}/bin"
        + ":/home/${userName}/.local/bin";
      giTypelibPath = "${pkgs.at-spi2-core}/lib/girepository-1.0:${pkgs.gobject-introspection}/lib/girepository-1.0";
    in
    {

      environment.systemPackages = [
        scriptPkgs.sinnix-agent-gateway
        tunnelClient
        manifestCheck
      ];

      environment.etc."sinnix/agent-gateway.json".source = configFile;

      sinnix.persistence.home.directories = [
        {
          directory = ".local/state/sinnix/agent-gateway";
          mode = "0700";
        }
      ];

      sinnix.networking.operatorOnlyLocalPorts = lib.concatMap (project: [
        config.sinnix.projects.entries.${project}.taskAuthority.servePort
        helpers.data.ports.beadsServe.${project}.backend
      ]) (lib.attrNames servedStores);

      sinnix.runtime.units =
        lib.mapAttrs' (
          project: _:
          lib.nameValuePair (beadsServeUnit project) {
            unit = "${beadsServeUnit project}.service";
            manager = "user";
            resourceClass = "ordinary";
            workload = {
              class = "sacrificial";
              rationale = "On-demand task-store HTTP API; the next gateway call starts it again.";
              processMatchers = [ "bd" ];
            };
            # Measured on a 1,628-issue store: `bd serve` 112 MiB idle and
            # 144 MiB after an hour's worth of the logged gateway calls, its
            # database proxy 91 MiB. The store's Dolt server is not in it.
            resources = {
              MemoryHigh = "256M";
              MemoryMax = "512M";
            };
            activation = {
              mode = "socket-proxy";
              publicEndpoint = (beadsServeEndpoints project).public;
              backendEndpoint = (beadsServeEndpoints project).backend;
              idleTimeout = beadsServeIdle;
              readinessTimeout = beadsServeReady;
            };
          }
        ) servedStores
        // {
          agent-gateway = {
            unit = "sinnix-agent-gateway.service";
            manager = "user";
            resourceClass = "ordinary";
            notifyOnFailure = true;
            operatorRestart = true;
            workload = {
              class = "protected";
              rationale = "Outbound operator control path; independently bounded and restartable.";
              processMatchers = [ "tunnel-client" ];
            };
            activation = {
              mode = "direct";
              publicEndpoint = "127.0.0.1:${toString cfg.healthPort}";
            };
          };
          agent-gateway-mcp = {
            unit = "sinnix-agent-gateway-mcp.service";
            manager = "user";
            resourceClass = "ordinary";
            notifyOnFailure = true;
            operatorRestart = true;
            workload = {
              class = "protected";
              rationale = "Loopback MCP server for the operator tunnel.";
              processMatchers = [ "sinnix-agent-gateway" ];
            };
            # The server runs a remote agent's tools in process: git and
            # content reads over checkouts, owner subprocesses, and the
            # brokered MCP children. That is agent tool work, so it shares
            # agent-tool.slice's budget instead of running unbounded in
            # app.slice, and MemoryHigh throttles this unit first. Page cache
            # from checkout reads is what reclaim takes: one night of
            # all-worktree content hashing charged 9.4G here.
            # MemoryMax is the safety boundary for remote-driven work: memory
            # that reclaim cannot take past MemoryHigh is a runaway call, and
            # the kernel ends it here instead of in the operator's session.
            # TimeoutStopSec covers the server's own 8 s drain deadline.
            resources = {
              Slice = "agent-tool.slice";
              MemoryHigh = "4G";
              MemoryMax = "6G";
              TimeoutStopSec = "10s";
            };
            activation = {
              mode = "direct";
            };
          };
        };

      home-manager.users.${userName} = {
        systemd.user.sockets = lib.mapAttrs' (
          project: _:
          lib.nameValuePair (beadsServeUnit project) {
            Unit.Description = "Activation socket of the ${project} task store's bd serve";
            Socket = {
              ListenStream = (beadsServeEndpoints project).public;
              Service = "${beadsServeUnit project}-proxy.service";
              ExecStartPre = "${beadsServeTokenScript} ${project}";
            };
            Install.WantedBy = [ "sockets.target" ];
          }
        ) servedStores;
        systemd.user.services =
          lib.concatMapAttrs (project: entry: {
            "${beadsServeUnit project}-proxy" = {
              Unit = {
                Description = "Idle-exiting proxy to the ${project} task store's bd serve";
                Requires = [
                  "${beadsServeUnit project}.service"
                  "${beadsServeUnit project}.socket"
                ];
                After = [
                  "${beadsServeUnit project}.service"
                  "${beadsServeUnit project}.socket"
                ];
              };
              Service = {
                ExecStartPre = "${beadsServeWait} ${(beadsServeEndpoints project).backend}";
                ExecStart = "${pkgs.systemd}/lib/systemd/systemd-socket-proxyd --exit-idle-time=${beadsServeIdle} ${(beadsServeEndpoints project).backend}";
              };
            };
            ${beadsServeUnit project} = {
              Unit = {
                Description = "Stock bd serve for the ${project} task store";
                # Ends with the proxy's idle exit.
                StopWhenUnneeded = true;
              };
              Service =
                lib.sinnix.mkRuntimeServiceConfig {
                  runtimeInventory = config.sinnix.runtime.inventory;
                  unit = "${beadsServeUnit project}.service";
                  manager = "user";
                }
                // {
                  Type = "simple";
                  WorkingDirectory = entry.taskAuthority.workspace;
                  Environment = [
                    "BEADS_DIR=${entry.taskAuthority.workspace}"
                    "PATH=${
                      lib.makeBinPath [
                        scriptPkgs.beads
                        pkgs.git
                        pkgs.coreutils
                      ]
                    }"
                  ];
                  # The store's Dolt server serves coding agents too, so it
                  # must outlive this unit: when it is not running yet it is
                  # started in its own scope. `bd serve`'s database proxy
                  # stays in this unit and ends with it.
                  ExecStartPre = "-${pkgs.systemd}/bin/systemd-run --user --scope --collect --unit=beads-dolt-${project} ${beadsBin} dolt start";
                  ExecStart = "${beadsBin} serve --addr ${(beadsServeEndpoints project).backend} --auth-token-file ${beadsServeToken project}";
                  Restart = "on-failure";
                  RestartSec = "2s";
                };
            };
          }) servedStores
          // {
            sinnix-agent-gateway = {
              Unit = {
                Description = "OpenAI Secure MCP tunnel for the Sinnix gateway";
                After = [
                  "network-online.target"
                  "sinnix-agent-gateway-mcp.service"
                ];
                Wants = [
                  "network-online.target"
                  "sinnix-agent-gateway-mcp.service"
                ];
                ConditionPathExists = cfg.runtimeKeyFile;
                StartLimitIntervalSec = 300;
                StartLimitBurst = 8;
              };
              Service = {
                Type = "simple";
                # The client dispatches at most this many commands to the
                # server at once (default 10); the rest queue inside it while
                # the control plane's per-command response deadline runs. A
                # ChatGPT fleet of 16 tabs exceeds 10.
                ExecStart = ''
                  ${tunnelClient}/bin/tunnel-client run \
                    --control-plane.tunnel-id ${lib.escapeShellArg cfg.tunnelId} \
                    --control-plane.api-key file:%d/runtime-key \
                    --mcp.server-url ${lib.escapeShellArg "url=http://localhost:8000/mcp,channel=main,unix-socket=%t/sinnix-agent-gateway/mcp.sock"} \
                    --mcp.startup-wait-timeout 30s \
                    --mcp.max-concurrent-requests 32 \
                    --health.listen-addr 127.0.0.1:${toString cfg.healthPort} \
                    --log.format json \
                    --log.level warn
                '';
                LoadCredential = "runtime-key:${cfg.runtimeKeyFile}";
                Restart = "always";
                RestartSec = "5s";
                UMask = "0077";
                # warn: at info the client logs its whole dependency graph on
                # every start plus a line per dispatched call.
                # No gateway PATH or typelib path. The client does start
                # `codex app-server` (from the user manager's PATH) to serve
                # Codex over the tunnel; the codex wrapper scopes it under
                # agent-cli.slice. Every input of this unit must be the tunnel's own, since
                # Home Manager restarts a unit whose file changed and a
                # tunnel restart drops every in-flight call. A restart of the
                # server alone does not: the client reconnects to its socket.
              };
              Install.WantedBy = lib.optionals cfg.autoStart [ "default.target" ];
            };
            sinnix-agent-gateway-mcp = {
              Unit = {
                Description = "Loopback MCP server for the Sinnix gateway";
                StartLimitIntervalSec = 300;
                StartLimitBurst = 8;
              };
              Service =
                lib.sinnix.mkRuntimeServiceConfig {
                  runtimeInventory = config.sinnix.runtime.inventory;
                  unit = "sinnix-agent-gateway-mcp.service";
                  manager = "user";
                }
                // {
                  Type = "simple";
                  RuntimeDirectory = "sinnix-agent-gateway";
                  RuntimeDirectoryMode = "0700";
                  ExecStartPre = [
                    stateScaffold
                    manifestGate
                    selfTest
                  ];
                  ExecStart = ''
                    ${gatewayBin} --config ${configFile} serve-http --socket %t/sinnix-agent-gateway/mcp.sock
                  '';
                  Restart = "always";
                  RestartSec = "5s";
                  UMask = "0077";
                  Environment = [
                    "PATH=${gatewayPath}"
                    "GI_TYPELIB_PATH=${giTypelibPath}"
                  ];
                };
              Install.WantedBy = lib.optionals cfg.autoStart [ "default.target" ];
            };
          };
      };
    };
} args
