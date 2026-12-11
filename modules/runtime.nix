# Runtime inventory registry
#
# One source of truth for Sinnix runtime units, their failure notification,
# and capture inventory.
{
  lib,
  config,
  helpers,
  pkgs,
  ...
}:
let
  cfg = config.sinnix;
  inherit (helpers.data) runtimeDefaults;
  scriptPkgs = helpers.mkSinnixPackagesFor pkgs;

  # A failure is a line in the hook's journal, a transition in the health
  # ledger, and a desktop and phone notice (sinnix-health emit-failure); the
  # health sweep shares the same per-unit state, so root and user templates
  # share group users and umask 0002.
  # Normal system restarts run OnFailure as root. Its monitor environment
  # identifies the triggering failure even if the service has since recovered.
  # User ExecStopPost also observes SERVICE_RESULT in the user manager.
  unitFailureNotify = pkgs.writeShellApplication {
    name = "sinnix-unit-failure-notify";
    runtimeInputs = [
      scriptPkgs.sinnix-runtime
    ]
    ++ lib.optional cfg.services.hub.enable scriptPkgs.sinnix-phone-dispatcher;
    text = ''
      umask 0002
      unit="$1"
      if [ "''${2:-}" = "--user" ]; then
        manager=user
        result="''${SERVICE_RESULT:-''${MONITOR_SERVICE_RESULT:-unknown}}"
      else
        manager=system
        result="''${MONITOR_SERVICE_RESULT:-unknown}"
      fi
      if [ "$result" = success ]; then
        exit 0
      fi
      sinnix-health emit-failure --unit "$unit" --result "$result" --manager "$manager"
    '';
  };
  # Units reach the helper through a fixed path, the system one under /etc
  # and the user one under the home directory. A store path in every unit's
  # ExecStopPost would change with the runtime package and every library it
  # imports, and each change would restart every notified service,
  # PostgreSQL included.
  systemFailureNotifyFile = "sinnix/unit-failure-notify";
  systemFailureNotifyCommand = "/etc/${systemFailureNotifyFile}";
  userFailureNotifyFile = ".local/libexec/sinnix-unit-failure-notify";
  userFailureNotifyCommand = "%h/${userFailureNotifyFile}";

  units = config.sinnix.runtime.units;
  systemFailureSurfaces = lib.filterAttrs (
    _: surface: surface.manager == "system" && surface.kind == "service" && surface.notifyOnFailure
  ) units;
  surfaceRows = lib.mapAttrsToList (name: surface: {
    inherit name;
    inherit (surface)
      kind
      manager
      unit
      ;
  }) units;
  surfaceUnitKeys = map (surface: "${surface.manager}:${surface.unit}") surfaceRows;
  duplicateSurfaceUnitKeys = lib.unique (
    builtins.filter (
      key: (builtins.length (builtins.filter (candidate: candidate == key) surfaceUnitKeys)) > 1
    ) surfaceUnitKeys
  );

  # Capture outputs share one shape, inline on their owning unit or standalone
  # in sinnix.runtime.captures when their writer is not a systemd unit.
  captureLaneType = import ./lib/capture-output-type.nix { inherit lib; };

  runtimeInventory =
    runtimeDefaults.mkInventory {
      hostname = config.networking.hostName;
      inherit units;
      captures = config.sinnix.runtime.captures;
      mounts = cfg.runtime.monitoredMounts;
    }
    // {
      # The archive root is configuration, not a guessed XDG sibling.
      polylogue.archiveRoot = "${config.sinnix.services.polylogue.dataHome}/polylogue";
    };
in
{
  options.sinnix.runtime.units = lib.mkOption {
    type = lib.types.attrsOf (
      lib.types.submodule (
        { name, config, ... }:
        {
          options = {
            unit = lib.mkOption {
              type = lib.types.str;
              description = "systemd unit name owned by this runtime surface.";
            };
            manager = lib.mkOption {
              type = lib.types.enum [
                "system"
                "user"
              ];
              default = "system";
              description = "systemd manager that owns the unit.";
            };
            kind = lib.mkOption {
              type = lib.types.enum [
                "service"
                "socket"
                "timer"
                "target"
                "slice"
                "scope"
              ];
              readOnly = true;
              default = lib.last (lib.splitString "." config.unit);
              description = "systemd unit type, taken from the suffix of `unit`.";
            };
            resources = {
              Slice = lib.mkOption {
                type = lib.types.nullOr lib.types.str;
                default = null;
              };
              TimeoutStartSec = lib.mkOption {
                type = lib.types.nullOr lib.types.str;
                default = null;
              };
              TimeoutStopSec = lib.mkOption {
                type = lib.types.nullOr lib.types.str;
                default = null;
              };
            };
            workload = {
              class = lib.mkOption {
                type = lib.types.enum [
                  "interactive"
                  "protected"
                  "sacrificial"
                  "substrate"
                  "unclassified"
                ];
                default = "unclassified";
                description = "Workload policy class for runtime, telemetry, and pressure decisions.";
              };
              rationale = lib.mkOption {
                type = lib.types.str;
                default = "";
                description = "Reason this surface has its workload class.";
              };
              processMatchers = lib.mkOption {
                type = lib.types.listOf lib.types.str;
                default = [ ];
                description = "Bounded fallback matchers for children without their own unit identity.";
              };
            };
            notifyOnFailure = lib.mkOption {
              type = lib.types.bool;
              default = false;
              description = ''
                Attach the failure-notify template (OnFailure=) and list the unit in
                the inventory's observedServices, which the health sweep watches.
              '';
            };
            ai = lib.mkOption {
              type = lib.types.nullOr (
                lib.types.submodule {
                  options = {
                    backendKind = lib.mkOption {
                      type = lib.types.enum [
                        "native"
                        "container"
                      ];
                      default = "native";
                    };
                    browserRequests = lib.mkOption {
                      type = lib.types.enum [
                        "loopback"
                        "native-only"
                      ];
                      default = "loopback";
                      description = "Admission before socket activation: loopback browser UI or native requests only.";
                    };
                    requiresCuda = lib.mkOption {
                      type = lib.types.bool;
                      default = false;
                    };
                  };
                }
              );
              default = null;
              description = "AI backend classification carried by the owning runtime surface.";
            };
            captures = lib.mkOption {
              type = lib.types.listOf captureLaneType;
              default = [ ];
              description = "Capture outputs produced by this runtime surface.";
            };
            activation = {
              mode = lib.mkOption {
                type = lib.types.enum [
                  "direct"
                  "socket-proxy"
                ];
                default = "direct";
                description = "How this surface is activated and exposed to local clients.";
              };
              publicEndpoint = lib.mkOption {
                type = lib.types.nullOr lib.types.str;
                default = null;
                description = "Local endpoint presented to clients, if any.";
              };
              backendEndpoint = lib.mkOption {
                type = lib.types.nullOr lib.types.str;
                default = null;
                description = "Private backend endpoint behind an activation proxy, if any.";
              };
              idleTimeout = lib.mkOption {
                type = lib.types.nullOr lib.types.str;
                default = null;
                description = "Idle timeout after which an activated backend may stop.";
              };
              readinessTimeout = lib.mkOption {
                type = lib.types.nullOr lib.types.ints.positive;
                default = null;
                description = ''
                  Seconds a socket proxy blocks its own start,
                  waiting for the backend to accept a TCP connection, before
                  giving up. Bounds the queueing window for a cold-start
                  request: without it, systemd-socket-proxyd starts
                  forwarding as soon as its unit starts, not once the
                  backend actually binds, so requests arriving mid-load get
                  refused instead of parked.
                '';
              };
              exclusiveResource = lib.mkOption {
                type = lib.types.nullOr lib.types.str;
                default = null;
                description = "Resource admission key shared by mutually exclusive surfaces.";
              };
              # Long-running consumers of a socket-proxied surface MUST speak to
              # the publicEndpoint: traffic against the private backend port is
              # invisible to the proxy's idle timer, so mid-work the proxy
              # idle-exits and tears the backend (and the consumer) down with it.
              # Declaring the consumer here renders its environment override
              # automatically.
              consumers = lib.mkOption {
                type = lib.types.listOf (
                  lib.types.submodule {
                    options = {
                      unit = lib.mkOption {
                        type = lib.types.str;
                        description = "systemd service name (without .service) of the consumer.";
                      };
                      environment = lib.mkOption {
                        type = lib.types.attrsOf lib.types.str;
                        default = { };
                        description = "Environment forced onto the consumer, pointing it at publicEndpoint.";
                      };
                    };
                  }
                );
                default = [ ];
                description = "Units doing long-running work against this surface via the public endpoint.";
              };
            };
          };
        }
      )
    );
    default = { };
    description = "Enabled runtime units and their capture lanes, declared by owning modules.";
  };

  # Outputs from hotkeys, shell wrappers and external drops have no owning
  # systemd unit; they still need freshness monitoring.
  options.sinnix.runtime.captures = lib.mkOption {
    type = lib.types.listOf captureLaneType;
    default = [ ];
    description = ''
      Capture lanes that no runtime surface owns. Declared here rather than as
      a surface with a synthetic unit name, so the health sweep and the inventory
      see their freshness without anything having to special-case them.
    '';
  };

  options.sinnix.runtime.monitoredMounts = lib.mkOption {
    type = lib.types.listOf (
      lib.types.submodule {
        options = {
          path = lib.mkOption { type = lib.types.str; };
          warnPct = lib.mkOption {
            type = lib.types.ints.between 1 100;
            default = 80;
          };
          failPct = lib.mkOption {
            type = lib.types.ints.between 1 100;
            default = 90;
          };
        };
      }
    );
    description = "Mounted filesystems and the disk usage thresholds for health notifications.";
  };

  options.sinnix.runtime.inventory = lib.mkOption {
    type = lib.types.attrs;
    readOnly = true;
    default = runtimeInventory;
    description = "Sinnix runtime units, slices and capture inventory.";
  };

  config = lib.mkMerge [
    {
      sinnix.runtime.monitoredMounts = [
        { path = cfg.paths.realmRoot; }
        # Allow the bulk media volume to use most of its capacity. A percentage
        # point on this volume is about 130 GB.
        {
          path = cfg.paths.neoOuterRealm;
          warnPct = 97;
          failPct = 98;
        }
      ];
    }
    # The health sweep: once a minute, every inventory surface is judged for
    # staleness, failure and recovery, with desktop and phone notices on a
    # confirmed change (sinnix_runtime.health).
    (lib.mkIf cfg.machine.isDesktop (
      lib.sinnix.mkScheduledJob
        {
          inherit config;
          unitName = "sinnix-health-sweep";
          description = "Judge every runtime surface's health once";
          surface = config.sinnix.runtime.units.health-sweep;
        }
        {
          manager = "user";
          execStart = "${scriptPkgs.sinnix-runtime}/bin/sinnix-health sweep";
          timer = {
            # Leave minute jobs time to publish their systemd result.
            onCalendar = "*-*-* *:*:30";
            accuracySec = "5s";
            description = "Minute health sweep";
          };
        }
    ))
    (lib.mkIf cfg.machine.isDesktop {
      sinnix.runtime.units.health-sweep = {
        unit = "sinnix-health-sweep.service";
        manager = "user";
        notifyOnFailure = true;
      };
    })
    {
      assertions =
        let
          ids = map (capture: capture.name) runtimeInventory.captures;
          paths = map (capture: capture.path) runtimeInventory.captures;
          duplicates =
            values:
            lib.unique (
              builtins.filter (
                value: builtins.length (builtins.filter (candidate: candidate == value) values) > 1
              ) values
            );
        in
        [
          {
            assertion = duplicateSurfaceUnitKeys == [ ];
            message =
              "sinnix.runtime.units must not declare duplicate manager/unit pairs: "
              + lib.concatStringsSep ", " duplicateSurfaceUnitKeys;
          }
          {
            assertion = duplicates ids == [ ];
            message = "sinnix.runtime capture lane names must be unique: ${lib.concatStringsSep ", " (duplicates ids)}";
          }
          {
            assertion = duplicates paths == [ ];
            message = "sinnix.runtime capture lane paths must be unique: ${lib.concatStringsSep ", " (duplicates paths)}";
          }
        ]
        ++ lib.mapAttrsToList (_: surface: {
          assertion =
            (config.systemd.services.${lib.removeSuffix ".service" surface.unit}.serviceConfig.RestartMode
            or "normal"
            ) == "normal";
          message = "${surface.unit} uses system failure notification, which requires RestartMode=normal";
        }) systemFailureSurfaces;

      environment.etc."sinnix/runtime-inventory.json" = {
        text = builtins.toJSON config.sinnix.runtime.inventory;
        mode = "0444";
      };
      environment.systemPackages = [
        scriptPkgs.sinnix-preflight
      ];
      # setgid: the health transition ledger and its dedup state are written by
      # the health sweep and user failure hooks (as the operator) and by the
      # root-run failure template. Group `users` inherited by both is what keeps
      # the second writer from locking the first out of its own state file.
      systemd.tmpfiles.rules = [
        "d /run/sinnix 2775 root users -"
        # The two shared files, made group-writable wherever they came from:
        # the root-run failure template can create them before the sweep ever
        # does, and a live switch inherits whatever the previous generation
        # left. `z` is a no-op when the path does not exist.
        "z /run/sinnix/health-transitions.jsonl 0664 root users -"
        "z /run/sinnix/health-state.json 0664 root users -"
        "z /run/sinnix/health-state.json.lock 0664 root users -"
      ];
      # Consumer entries from activation.consumers render as forced environment
      # overrides (proxy routing; see the consumers option comment),
      # merged with the failure-notify units.
      systemd.services = lib.mkMerge (
        lib.concatLists (
          lib.mapAttrsToList (
            _: surface:
            map (c: {
              ${c.unit}.environment = lib.mapAttrs (_: v: lib.mkForce v) c.environment;
            }) (surface.activation.consumers or [ ])
          ) units
        )
        ++ [
          (
            {
              "sinnix-unit-failure-notify@" = {
                description = "Record + surface the failure of %i";
                serviceConfig = {
                  Type = "oneshot";
                  ExecStart = "${systemFailureNotifyCommand} %i";
                };
              };
            }
            // lib.mapAttrs' (
              _name: surface:
              lib.nameValuePair (lib.removeSuffix ".service" surface.unit) {
                unitConfig.OnFailure = [ "sinnix-unit-failure-notify@%n.service" ];
              }
            ) systemFailureSurfaces
          )
        ]
      );
      # The system units' fixed path to the helper; activation updates the
      # link without touching the units.
      environment.etc.${systemFailureNotifyFile}.source =
        "${unitFailureNotify}/bin/sinnix-unit-failure-notify";
      home-manager.users.${cfg.user.name} = {
        # A change to the notifier (or its dependencies) must not restart
        # every observed user service. Home Manager compares drop-in contents
        # when switching units. It updates this link before the unit switch.
        home.file.${userFailureNotifyFile}.source = "${unitFailureNotify}/bin/sinnix-unit-failure-notify";

        systemd.user.services."sinnix-unit-failure-notify@" = {
          Unit.Description = "Record + surface the failure of user unit %i";
          Service = {
            Type = "oneshot";
            ExecStart = "${userFailureNotifyCommand} %i --user";
          };
        };

        # The failure bridge is a drop-in, not a unit body, because a user
        # surface may be declared in either of two option namespaces that never
        # merge: home-manager's `systemd.user.services` (~/.config/systemd/user)
        # or the NixOS-level `systemd.user.services` (/etc/systemd/user).
        # Injecting OnFailure as a unit body merges only for the former; for the
        # latter home-manager emits a standalone `[Unit] OnFailure=` file with no
        # [Service] section, and ~/.config outranks /etc in the user manager's
        # search path — the real unit becomes unreachable with
        # LoadState=bad-setting. A drop-in merges with whichever fragment exists,
        # so the declaring namespace stops mattering.
        xdg.configFile =
          lib.mapAttrs'
            (
              _name: surface:
              lib.nameValuePair "systemd/user/${surface.unit}.d/50-sinnix-unit-failure-notify.conf" {
                text = ''
                  [Unit]
                  OnFailure=sinnix-unit-failure-notify@%n.service

                  [Service]
                  ExecStopPost=-${userFailureNotifyCommand} %n --user
                '';
              }
            )
            (
              lib.filterAttrs (
                _: surface: surface.manager == "user" && surface.kind == "service" && surface.notifyOnFailure
              ) units
            );
      };
    }
  ];
}
