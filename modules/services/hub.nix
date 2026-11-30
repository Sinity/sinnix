# Sinnix hub: the tailnet's web entry point to this machine, reachable from
# the tailnet and loopback and nowhere else.
#
# One Caddy unit in the user manager (sinnix-hub.service) serves three things:
#
#   :port          /phone/*, the phone app's live plane, reverse-proxied to
#                  the phone dispatcher's Unix socket
#   :reportsPort   /reports/, the published report site, as files
#   frontends      Open WebUI and ComfyUI republished on their own ports
#
# The phone dispatcher unit that answers /phone/* is declared here as well.
#
# ── Why it cannot be seen from the LAN ──────────────────────────────────────
# Two independent layers, either of which alone would suffice:
#
#  1. Binding. Caddy is told to listen on exactly two addresses: loopback, and
#     the host's tailscale0 IPv4 address. Never 0.0.0.0. The tailnet address is
#     not known at build time and is not a repository-publishable fact, so an
#     ExecStartPre resolves it from the interface itself (not `tailscale ip`,
#     which needs the privileged tailscaled socket) and writes it to an
#     environment file the Caddyfile interpolates. Tailscale status supplies
#     this machine's DNS name only after verifying the same bind address.
#     It retries while the interface comes up and fails the unit if it never does — a hub that
#     cannot bind the tailnet is supposed to be down, not listening wider.
#
#  2. Firewall. `sinnix.services.tailscale.useRoutingFeatures = "none"` means
#     upstream does *not* put tailscale0 in trustedInterfaces, so the ports are
#     opened per-interface on tailscale0 only. A LAN peer is dropped by the
#     firewall before it reaches a socket that was never bound for it anyway.
{
  mkServiceModule,
  config,
  lib,
  pkgs,
  helpers,
  ...
}@args:
let
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
  userName = config.sinnix.user.name;
  # The dispatcher's embedded TCP receiver writes phone telemetry beneath the device telemetry root (modules/foundation.nix).
  phoneLaneRoot = "${config.sinnix.paths.devicesRoot}/shared";
  phoneStateRoot = "${config.sinnix.paths.stateRoot}/sinnix-phone";
  phoneAmbientProgressPath = "${phoneStateRoot}/ambient-progress";
  phoneStreamPort = helpers.data.ports.phoneStream;
in
mkServiceModule {
  name = "hub";
  description = "Tailnet-only web entry point: the phone's live plane, reports and AI frontends";

  surface = {
    unit = "sinnix-hub.service";
    manager = "user";
    resourceClass = "ordinary";
    notifyOnFailure = true;
  };

  extraOptions = {
    port = lib.mkOption {
      type = lib.types.port;
      default = helpers.data.ports.hub.self;
      description = "Port of the phone's live plane, on loopback and the tailnet address.";
    };

    reportsPort = lib.mkOption {
      type = lib.types.port;
      default = helpers.data.ports.hub.reports;
      description = "Separate report origin, with no operator action or private read routes.";
    };

    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/realm/state/sinnix-hub";
      description = "Caddy's access log and scratch state, on /realm rather than the wear-limited root.";
    };

    reportsDir = lib.mkOption {
      type = lib.types.str;
      default = "/realm/report/site";
      description = "Explicit report publication projection served under /reports/; catalog sources remain private.";
    };

    frontends = lib.mkOption {
      default = {
        open-webui = {
          label = "Open WebUI";
          port = helpers.data.ports.hub.openWebui;
          upstream = "127.0.0.1:${toString helpers.data.ports.openWebui.public}";
        };
        comfyui = {
          label = "ComfyUI";
          port = helpers.data.ports.hub.comfyui;
          upstream = "127.0.0.1:${toString helpers.data.ports.comfyui.public}";
        };
      };
      description = ''
        Loopback web UIs republished on the tailnet, keyed by the
        `sinnix.services.<name>` that owns them; entries whose service is
        disabled are skipped.

        Each gets its own port with the proxy rooted at `/` rather than a
        subpath of the hub. That is deliberate: these are single-page apps that
        emit absolute asset URLs and have no base-path support, so a
        `/ui/comfyui/` mount would half-work in a way that wastes an
        afternoon. One port each costs one firewall entry and always works.
      '';
      type = lib.types.attrsOf (
        lib.types.submodule {
          options = {
            label = lib.mkOption {
              type = lib.types.str;
              description = "Human-facing name of the frontend.";
            };
            port = lib.mkOption {
              type = lib.types.port;
              description = "Tailnet-facing port for this frontend.";
            };
            upstream = lib.mkOption {
              type = lib.types.str;
              description = "host:port of the loopback service being republished.";
            };
          };
        }
      );
    };
  };

  configFn =
    { cfg, ... }:
    let
      tailscaleInterface = config.sinnix.services.tailscale.interfaceName;

      acceptedHosts = [
        "localhost"
        "127.0.0.1"
        config.networking.hostName
        "{$SINNIX_HUB_TAILNET_IP}"
        "{$SINNIX_HUB_DNS_NAME}"
      ];
      hostGuard = label: ''
        @${label}Host {
          not host ${lib.concatStringsSep " " acceptedHosts}
        }
        header @${label}Host Connection close
        respond @${label}Host "unknown host refused" 403
      '';

      browserGuard = label: listenerPort: ''
        @${label}Origin {
          header Origin *
          ${lib.concatMapStringsSep "\n" (
            host: "not header Origin http://${host}:${toString listenerPort}"
          ) acceptedHosts}
        }
        header @${label}Origin Connection close
        respond @${label}Origin "cross-origin request refused" 403
        @${label}Fetch {
          header Sec-Fetch-Site *
          not header Sec-Fetch-Site same-origin
          not header Sec-Fetch-Site none
          # A deliberate link opens a document; it does not submit an API act.
          not {
            method GET HEAD
            header Sec-Fetch-Mode navigate
            header Sec-Fetch-Dest document
            header Sec-Fetch-User ?1
          }
        }
        header @${label}Fetch Connection close
        respond @${label}Fetch "cross-site request refused" 403
      '';

      # Refuse before the proxy starts forwarding a length-delimited body.
      # The header placeholder joins duplicates with commas; commas are not
      # admitted here, including ambiguous parameter lists.
      jsonGuard = label: paths: ''
        @${label}MediaType {
          method POST
          expression path(${lib.concatMapStringsSep ", " (path: "'${path}'") paths})${
            lib.optionalString (label == "phone") " || path_regexp('^/(phone/)?(v1/)?(intent|job-answer)/*$')"
          }
          not expression {http.request.header.Content-Type}.matches('(?i)^[[:blank:]]*application/json[[:blank:]]*(;[^,]*)?$')
        }
        header @${label}MediaType Connection close
        respond @${label}MediaType "application/json Content-Type required" 415
      '';

      # Only republish a frontend whose owning service is actually enabled.
      activeFrontends = lib.filterAttrs (
        name: _: (config.sinnix.services.${name} or { }).enable or false
      ) cfg.frontends;

      # The reverse-proxy targets live in the operator's runtime directory,
      # whose path depends on a uid this module has no business hardcoding.
      # systemd expands %t for the units; Caddy expands {$VAR} in its own
      # config text, so the units hand the same directory to both and neither
      # side needs the uid at evaluation time.
      phoneSocket = "{$SINNIX_HUB_RUNTIME}/sinnix/phone-dispatcher.sock";

      accessLog = ''
        log {
          output file ${cfg.stateDir}/access.log {
            roll_size 10mb
            roll_keep 5
          }
          level INFO
        }
      '';

      frontendSites = lib.concatStringsSep "\n" (
        lib.mapAttrsToList (_name: frontend: ''
          http://:${toString frontend.port} {
            bind {$SINNIX_HUB_TAILNET_IP} 127.0.0.1
            route {
              ${hostGuard "frontend${toString frontend.port}"}
              ${browserGuard "frontend${toString frontend.port}" frontend.port}
              # The guards above vetted the browser. Upstream AI proxies
              # accept only loopback authorities, so forward as a native
              # client of the upstream rather than replaying browser metadata.
              reverse_proxy ${frontend.upstream} {
                header_up Host {upstream_hostport}
                header_up -Origin
                header_up -Sec-Fetch-Site
                header_up -Sec-Fetch-Mode
                header_up -Sec-Fetch-Dest
                header_up -Sec-Fetch-User
              }
            }
          }
        '') activeFrontends
      );

      # Caddy warns on every start about non-canonical formatting, and the
      # canonical form is tab-indented -- unreadable to write inside a Nix
      # indented string. Normalise at build time instead, so the deployed file
      # is always fmt-clean and the source here stays legible.
      caddyfile = pkgs.runCommand "sinnix-hub.Caddyfile" { } ''
        cp ${rawCaddyfile} "$out"
        chmod +w "$out"
        ${pkgs.caddy}/bin/caddy fmt --overwrite "$out"
      '';

      rawCaddyfile = pkgs.writeText "sinnix-hub.Caddyfile.raw" ''
        {
          admin off
          auto_https off
          persist_config off
          log {
            output stderr
            format console
            level ERROR
          }
        }

        (hub) {
          # Usage evidence for sinnix's own audits (capture rule):
          # the global logger above stays at ERROR for Caddy's own
          # diagnostics, so without a dedicated access logger page usage is
          # otherwise unmeasurable.
          ${accessLog}

          route {
            ${hostGuard "hub"}

          # The phone's native live plane. The receiver rejects browser
          # Origin/Fetch-Metadata before reading or acknowledging a request.
          # Reject at the proxy too, before it can wait for a request body.
          # Native app and drain clients omit these headers.
          handle_path /phone/* {
            ${lib.concatStringsSep "\n" (
              lib.imap0
                (index: header: ''
                  @phoneBrowser${toString index} header ${header} *
                  header @phoneBrowser${toString index} Connection close
                  respond @phoneBrowser${toString index} "browser request refused" 403
                '')
                [
                  "Origin"
                  "Sec-Fetch-Site"
                  "Sec-Fetch-Mode"
                  "Sec-Fetch-Dest"
                  "Sec-Fetch-User"
                ]
            )}
            ${jsonGuard "phone" [
              "/v1/intent"
              "/v1/job-answer"
            ]}
            reverse_proxy unix/${phoneSocket}
          }

          respond "not found" 404
          }
        }

        # `bind` is load-bearing, not decoration. Listing two site addresses
        # (http://<tailnet>:PORT, http://127.0.0.1:PORT) does NOT produce two
        # listeners: Caddy merges same-port sites into one server listening on
        # :PORT -- i.e. 0.0.0.0 -- and separates them by Host header, which is
        # no boundary at all. `bind` sets the socket addresses explicitly, so
        # the listeners really are the tailnet address and loopback.
        # Verify after any edit here with:
        #   caddy adapt | jq '.apps.http.servers | map_values(.listen)'
        http://:${toString cfg.port} {
          bind {$SINNIX_HUB_TAILNET_IP} 127.0.0.1
          import hub
        }

        http://:${toString cfg.reportsPort} {
          bind {$SINNIX_HUB_TAILNET_IP} 127.0.0.1
          ${accessLog}
          route {
            ${hostGuard "reports"}
            redir / /reports/
            redir /reports /reports/
            handle_path /reports/* {
              root * ${cfg.reportsDir}
              file_server browse
            }
            respond "report resource not found" 404
          }
        }

        ${frontendSites}
      '';

      mkResolveBind = import ../lib/tailnet-bind.nix {
        inherit pkgs lib;
        interface = tailscaleInterface;
      };
      resolveBind = mkResolveBind "sinnix-hub-resolve-bind" "SINNIX_HUB_TAILNET_IP" "sinnix-hub";
      resolveBindPhoneStream =
        mkResolveBind "sinnix-phone-dispatcher-resolve-bind" "SINNIX_PHONE_STREAM_HOST"
          "sinnix-phone-dispatcher";
    in
    {
      assertions = [
        {
          assertion = config.sinnix.services.tailscale.enable;
          message = ''
            sinnix.services.hub requires sinnix.services.tailscale.enable — the
            tailnet is the hub's only security boundary, and the unit binds the
            tailscale interface address. Enabling the hub without it would
            leave a control panel with no boundary at all.
          '';
        }
        {
          assertion =
            let
              ports = [
                cfg.port
                cfg.reportsPort
              ]
              ++ (lib.mapAttrsToList (_: f: f.port) cfg.frontends);
            in
            lib.length (lib.unique ports) == lib.length ports;
          message = "sinnix.services.hub: the hub port and every frontend port must be distinct.";
        }
      ];

      # Per-interface, not networking.firewall.allowedTCPPorts: tailscale0 is
      # not a trusted interface under useRoutingFeatures = "none", so this is
      # the only place these ports are reachable from.
      # The hub authorizes whoever reaches it through Caddy, so other local
      # accounts are refused at the firewall; tailnet peers are unaffected.
      sinnix.networking.operatorOnlyLocalPorts = [ cfg.port ];

      networking.firewall.interfaces.${tailscaleInterface}.allowedTCPPorts = [
        cfg.port
        cfg.reportsPort
        phoneStreamPort
      ]
      ++ lib.mapAttrsToList (_: frontend: frontend.port) activeFrontends;

      systemd.tmpfiles.rules = [
        "d ${config.sinnix.paths.photosRoot}/phone-dispatcher 0700 ${userName} users -"
        "d ${config.sinnix.paths.photosRoot}/phone-dispatcher/DCIM 0700 ${userName} users -"
        "d ${cfg.stateDir} 0755 ${userName} users -"
        # Absorbed from an earlier standalone receiver module. The
        # CaptureWriter/SpeechLane ports in the dispatcher script also
        # mkdir(parents=True) these lazily on first write, but declaring them
        # keeps ownership/mode explicit rather than inherited from whatever
        # umask the dispatcher happens to run under.
        "d ${phoneLaneRoot}/phone 0700 ${userName} users -"
        "d ${phoneLaneRoot}/phone-speech 0700 ${userName} users -"
        # Raw utterance audio, kept whether or not transcription succeeded:
        # audio can be re-transcribed by a better engine later, a transcript
        # cannot be un-lost.
        "d ${phoneLaneRoot}/phone/speech 0700 ${userName} users -"
        # Phone state includes fetched files and executed-intent tokens; /realm/state preserves tokens across reboot to prevent replay.
        "d ${phoneStateRoot} 0700 ${userName} users -"
        "d ${phoneStateRoot}/inbox 0700 ${userName} users -"
        "d ${phoneStateRoot}/inbox/receipts 0700 ${userName} users -"
        "d ${phoneStateRoot}/inbox/notify 0700 ${userName} users -"
        "d ${phoneStateRoot}/inbox/decks 0700 ${userName} users -"
        "d ${phoneStateRoot}/tokens 0700 ${userName} users -"
      ];

      environment.systemPackages = [
        scriptPkgs.sinnix-phone-dispatcher
      ];

      sinnix.runtime.units = {
        phone-dispatcher = {
          unit = "sinnix-phone-dispatcher.service";
          manager = "user";
          resourceClass = "ordinary";
          notifyOnFailure = true;
          # The app deletes each ambient chunk only after its hash is verified; the receiving unit owns its capture.
          # Chunks ship every five minutes, so the freshness budget is two hours.
          captures = [
            {
              name = "phone-ambient";
              path = "${phoneLaneRoot}/phone/ambient";
              cadenceSeconds = 300;
              staleAfterSeconds = 7200;
              producerProgressPath = phoneAmbientProgressPath;
            }
            {
              # eventDriven with no staleness budget: the phone pushes when
              # it has something to say, so silence measures the operator's
              # day rather than this service.
              name = "phone-speech";
              path = "${phoneLaneRoot}/phone-speech";
              eventDriven = true;
            }
            {
              # The app's event log includes battery, health, location, thermal, notifications and instrument runs.
              # Batches arrive as byte ranges every 20 seconds; the half-hour budget allows for time off the tailnet.
              name = "phone-events";
              path = "${phoneLaneRoot}/phone/events";
              cadenceSeconds = 20;
              staleAfterSeconds = 1800;
            }
          ];
        };
      };

      home-manager.users.${userName} = {
        systemd.user.services.sinnix-hub = {
          Unit.Description = "Sinnix tailnet hub (Caddy)";
          Service = {
            Type = "simple";
            # Resolves the tailnet address into the environment file the
            # Caddyfile interpolates. systemd re-reads EnvironmentFile for each
            # exec, so ExecStart sees what ExecStartPre just wrote.
            ExecStartPre = "${resolveBind} %t/sinnix/hub-bind.env";
            # The leading `-` is load-bearing: systemd loads EnvironmentFile
            # before running ExecStartPre, so without it the unit dies on a
            # cold start ("Failed to load environment files") having never
            # spawned the step that creates the file. Marked optional, the
            # pre-step writes it and ExecStart's own re-read picks it up.
            EnvironmentFile = "-%t/sinnix/hub-bind.env";
            Environment = [
              "XDG_DATA_HOME=${cfg.stateDir}/caddy"
              "SINNIX_HUB_RUNTIME=%t"
            ];
            ExecStart = "${pkgs.caddy}/bin/caddy run --config ${caddyfile} --adapter caddyfile";
            ExecReload = "${pkgs.caddy}/bin/caddy reload --config ${caddyfile} --adapter caddyfile";
            Restart = "on-failure";
            RestartSec = "5s";
            NoNewPrivileges = true;
            UMask = "0077";
          };
          Install.WantedBy = [ "default.target" ];
        };

        systemd.user.services.sinnix-phone-dispatcher = {
          Unit.Description = "Prime's live half of the phone's dual transport, plus the always-on telemetry receiver";
          Service = {
            Type = "simple";
            # This is the baseline PATH for subprocesses; sinnix-score comes from the package wrapper.
            Environment = [
              "PATH=/run/wrappers/bin:/run/current-system/sw/bin"
              "SINNIX_PHONE_STATE_DIR=${phoneStateRoot}"
              "SINNIX_PHONE_LAKE=${phoneLaneRoot}/phone"
              "SINNIX_PHONE_AMBIENT_PROGRESS_MARKER=${phoneAmbientProgressPath}"
              "SINNIX_PHONE_CAMERA_DIR=${config.sinnix.paths.photosRoot}/phone-dispatcher/DCIM"
            ];
            # Resolves the tailnet bind address for the embedded telemetry
            # receiver (SINNIX_PHONE_STREAM_HOST), same pattern as the hub's
            # own resolveBind above and the earlier standalone receiver
            # unit it replaces. Optional-EnvironmentFile for the same reason:
            # systemd loads it before ExecStartPre runs, so it must not be
            # required on a cold start.
            ExecStartPre = "${resolveBindPhoneStream} %t/sinnix/phone-dispatcher-bind.env";
            EnvironmentFile = "-%t/sinnix/phone-dispatcher-bind.env";
            ExecStart = lib.concatStringsSep " " [
              "${scriptPkgs.sinnix-phone-dispatcher}/bin/sinnix-phone-dispatcher"
              "serve"
              "--socket %t/sinnix/phone-dispatcher.sock"
              "--phone-stream-port ${toString phoneStreamPort}"
              "--capture-root ${phoneLaneRoot}"
            ];
            Restart = "on-failure";
            RestartSec = "5s";
            # sd_notify from the serve loop's own thread (server.py): this
            # detects a stalled main loop, not an independently blocked HTTP
            # worker or stream receiver. Type stays simple rather than notify:
            # the value wanted is the crash detection WatchdogSec buys, not a
            # start-order dependency on READY.
            NotifyAccess = "main";
            WatchdogSec = "60s";
            NoNewPrivileges = true;
            UMask = "0077";
          };
          Install.WantedBy = [ "default.target" ];
        };

      };
    };
} args
