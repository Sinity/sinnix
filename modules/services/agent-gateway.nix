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
  # One owner per store's Dolt server: this user service, on a fixed port.
  # The store's config.yaml turns bd's auto-start off and names the port, so
  # no bd call, `bd dolt start` or `bd serve` starts a second server or
  # rewrites the store's port and pid files: two starters race for the
  # database lock, and the loser rewrites the files the winner needs.
  beadsDoltUnit = project: "beads-dolt-${project}";
  beadsDoltPort = project: helpers.data.ports.beadsServe.${project}.dolt;
  beadsDoltConfig =
    project: entry:
    pkgs.writeText "beads-dolt-${project}.yaml" (
      builtins.toJSON {
        log_level = "warning";
        behavior.auto_gc_behavior.archive_level = 0;
        listener = {
          host = "127.0.0.1";
          port = beadsDoltPort project;
        };
        cfg_dir = "${entry.taskAuthority.database}/.doltcfg";
      }
    );
  # bd takes the server port from the first of: BEADS_DOLT_SERVER_PORT, its
  # own port file (`bd dolt stop` removes it), `listener.port` in the Dolt
  # data directory's config.yaml, then `dolt.port` in the store's
  # config.yaml (`bd dolt show` prints the order). A data-directory file
  # left by an earlier bd-started server would send bd to the old port, so
  # the owner sets its port there too; the owner's server reads only its
  # --config file. Arguments: data directory, port.
  beadsDoltListenerPort = pkgs.writeShellScript "beads-dolt-listener-port" ''
    set -euo pipefail
    config="$1/config.yaml"
    [ -e "$config" ] || exit 0
    ${pkgs.yq-go}/bin/yq --inplace ".listener.port = $2" "$config"
  '';
  beadsDoltWait = pkgs.writeShellScript "beads-dolt-wait" ''
    for _ in $(${pkgs.coreutils}/bin/seq 150); do
      (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null && exit 0
      ${pkgs.coreutils}/bin/sleep 0.2
    done
    echo "Dolt did not accept connections on port $1 within 30 s" >&2
    exit 1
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
        (beadsDoltPort project)
      ]) (lib.attrNames servedStores);

      sinnix.runtime.units =
        lib.mapAttrs' (
          project: _:
          lib.nameValuePair (beadsServeUnit project) {
            unit = "${beadsServeUnit project}.service";
            manager = "user";
            workload = {
              class = "sacrificial";
              rationale = "On-demand task-store HTTP API; the next gateway call starts it again.";
              processMatchers = [ "bd" ];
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
            notifyOnFailure = true;
            workload = {
              class = "protected";
              rationale = "Outbound operator control path; independently bounded and restartable.";
              processMatchers = [ "tunnel-client" ];
            };
            activation = {
              publicEndpoint = "127.0.0.1:${toString cfg.healthPort}";
            };
          };
          agent-gateway-mcp = {
            unit = "sinnix-agent-gateway-mcp.service";
            manager = "user";
            notifyOnFailure = true;
            workload = {
              class = "protected";
              rationale = "Loopback MCP server for the operator tunnel.";
              processMatchers = [ "sinnix-agent-gateway" ];
            };
            # The server runs a remote agent's tools in process (git and
            # content reads over checkouts, owner subprocesses, brokered MCP
            # children), so it runs as agent tool work, under the agent
            # ceiling. TimeoutStopSec covers the server's own 8 s drain
            # deadline.
            resources = {
              Slice = "agent-tool.slice";
              TimeoutStopSec = "10s";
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
            ${beadsDoltUnit project} = {
              Unit = {
                Description = "Dolt SQL server of the ${project} task store";
              };
              Service = {
                Type = "simple";
                WorkingDirectory = entry.taskAuthority.database;
                Environment = [
                  "BEADS_DIR=${entry.taskAuthority.workspace}"
                  # bd's own calls below reach the server before config.yaml
                  # names its port.
                  "BEADS_DOLT_SERVER_PORT=${toString (beadsDoltPort project)}"
                ];
                # Take over from a server bd started for this store (it holds
                # the database lock); this also clears bd's port and pid
                # files. Then the data directory's server config, which bd
                # reads before config.yaml, names the owner's port.
                ExecStartPre = [
                  "-${beadsBin} dolt stop"
                  "${beadsDoltListenerPort} ${entry.taskAuthority.database} ${toString (beadsDoltPort project)}"
                ];
                # `bd config set` opens the database, so it runs once the
                # server answers.
                ExecStartPost = [
                  "${beadsDoltWait} ${toString (beadsDoltPort project)}"
                  "${beadsBin} config set dolt.port ${toString (beadsDoltPort project)}"
                  "${beadsBin} config set dolt.auto-start false"
                ];
                ExecStart = "${scriptPkgs.beads.passthru.dolt}/bin/dolt sql-server --config ${beadsDoltConfig project entry}";
                Restart = "on-failure";
                RestartSec = "2s";
                # A clean stop lets Dolt flush and release its lock.
                TimeoutStopSec = "60s";
              };
              Install.WantedBy = [ "default.target" ];
            };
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
                Wants = [ "${beadsDoltUnit project}.service" ];
                After = [ "${beadsDoltUnit project}.service" ];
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
