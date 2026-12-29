# Runtime inventory, service placement, capture ownership and failure notification.
{ inputs, ... }:
let
  inherit (inputs.nixpkgs) lib;
in
{
  perSystem =
    { system, ... }:
    let
      pkgs = inputs.nixpkgs.legacyPackages.${system};
      testLib = import ../test-lib.nix { inherit inputs lib; };
      inherit (testLib) evalTestSpec mkFeatureTest;
      spec = mkFeatureTest {
        name = "runtime-surface-policy";
        feature = "sinnix.features.cli.polylogue.enable";
        extraModules = [
          {
            sinnix.runtime.units = {
              runtime-policy-system = {
                unit = "runtime-policy-system.service";
                notifyOnFailure = true;
                captures = [
                  {
                    name = "fixture-system-capture";
                    path = "/srv/fixture-system";
                  }
                ];
              };
              runtime-policy-user = {
                unit = "runtime-policy-user.service";
                manager = "user";
                notifyOnFailure = true;
                captures = [
                  {
                    name = "fixture-user-capture";
                    path = "/srv/fixture-user";
                  }
                ];
              };
            };
            sinnix.runtime.captures = [
              {
                name = "fixture-standalone-capture";
                path = "/srv/fixture-standalone";
              }
            ];
            systemd.services.runtime-policy-system.serviceConfig = {
              User = "nobody";
              Restart = "on-failure";
            };
            home-manager.users.sinity.systemd.user.services.runtime-policy-user = { };
          }
          (
            { mkServiceModule, ... }:
            {
              imports = [
                (mkServiceModule {
                  name = "failure-attach-plain";
                  description = "Generated job whose surface is not observed";
                  surface = {
                    unit = "sinnix-failure-attach-plain.service";
                  };
                  job.execStart = "/bin/true";
                })
                (mkServiceModule {
                  name = "failure-attach-observed";
                  description = "Generated job whose surface is observed";
                  surface = {
                    unit = "sinnix-failure-attach-observed.service";
                    notifyOnFailure = true;
                  };
                  job.execStart = "/bin/true";
                })
              ];
              sinnix.services.failure-attach-plain.enable = true;
              sinnix.services.failure-attach-observed.enable = true;
            }
          )
        ];
        assertions =
          config:
          let
            captures = config.sinnix.runtime.inventory.captures;
            capture = name: lib.findFirst (row: row.name == name) { producer = "missing"; } captures;
          in
          [
            {
              assertion =
                (capture "fixture-system-capture").producer == {
                  surface = "runtime-policy-system";
                  unit = "runtime-policy-system.service";
                  manager = "system";
                }
                &&
                  (capture "fixture-user-capture").producer == {
                    surface = "runtime-policy-user";
                    unit = "runtime-policy-user.service";
                    manager = "user";
                  }
                && (capture "fixture-standalone-capture").producer == null;
              message = "flattened captures must preserve declared manager/unit ownership and leave standalone producers unknown";
            }
            {
              assertion =
                config.systemd.services.runtime-policy-system.unitConfig.OnFailure
                == [ "sinnix-unit-failure-notify@%n.service" ];
              message = "observed system services must receive the system failure-notify template";
            }
            {
              assertion =
                let
                  service = config.systemd.services.runtime-policy-system.serviceConfig;
                in
                service.User == "nobody" && service.Restart == "on-failure" && (service.ExecStopPost or [ ]) == [ ];
              message = "unprivileged system services must leave health writes to the OnFailure owner";
            }
            {
              # A fixed path, so a new notifier build restarts no unit.
              assertion =
                toString config.systemd.services."sinnix-unit-failure-notify@".serviceConfig.ExecStart
                == "/etc/sinnix/unit-failure-notify %i"
                && lib.hasSuffix "/bin/sinnix-unit-failure-notify" (
                  toString config.environment.etc."sinnix/unit-failure-notify".source
                );
              message = "the system failure-notify template must exec the managed notifier path with the unit instance";
            }
            {
              assertion =
                let
                  hm = config.home-manager.users.sinity;
                in
                hm.systemd.user.services."sinnix-unit-failure-notify@".Service.ExecStart
                == [ "%h/.local/libexec/sinnix-unit-failure-notify %i --user" ]
                && lib.hasSuffix "/bin/sinnix-unit-failure-notify" (
                  toString hm.home.file.".local/libexec/sinnix-unit-failure-notify".source
                );
              message = "the user failure-notify template must call the managed notifier path";
            }
            {
              # Delivered as a drop-in rather than a unit body: a user surface
              # may be declared through home-manager or through the NixOS-level
              # systemd.user.services, and only a drop-in merges with both.
              assertion =
                config.home-manager.users.sinity.xdg.configFile
                  ? "systemd/user/runtime-policy-user.service.d/50-sinnix-unit-failure-notify.conf";
              message = "observed user services must receive the user failure-notify drop-in";
            }
            {
              assertion =
                let
                  dropIn =
                    config.home-manager.users.sinity.xdg.configFile."systemd/user/runtime-policy-user.service.d/50-sinnix-unit-failure-notify.conf".text;
                in
                lib.hasInfix "[Service]\nExecStopPost=-%h/.local/libexec/sinnix-unit-failure-notify %n --user\n" dropIn;
              message = "observed user services must report unsuccessful ends through a stable ExecStopPost path";
            }
            {
              # A generated job reports its own failure even when nothing
              # observes it, which is the whole point of attaching at
              # registration rather than per module.
              assertion =
                config.systemd.services.sinnix-failure-attach-plain.onFailure
                == [ "sinnix-unit-failure-notify@%n.service" ];
              message = "generated jobs must attach the failure-notify template";
            }
            {
              # ...and exactly once: an observed job inherits it from its
              # surface instead of naming the same dependency a second time.
              assertion =
                config.systemd.services.sinnix-failure-attach-observed.onFailure == [ ]
                &&
                  config.systemd.services.sinnix-failure-attach-observed.unitConfig.OnFailure
                  == [ "sinnix-unit-failure-notify@%n.service" ];
              message = "an observed job must carry the failure-notify template once, via its surface";
            }
          ];
      };
      evaluated = evalTestSpec system spec;
      inventoryJson = builtins.toJSON evaluated.config.sinnix.runtime.inventory;
      inherit (testLib.sharedSpecialArgs.helpers.data) localModels;
      litellmModelList = aiActivationEvaluated.config.services.litellm.settings.model_list;
      localModelRosterJson = builtins.toJSON {
        models = localModels.models;
        inherit (localModels) ollamaLoadModels;
        inherit litellmModelList;
      };
      cpuContainerSpec = mkFeatureTest {
        name = "cpu-ai-container-runtime";
        feature = "sinnix.features.cli.polylogue.enable";
        extraModules = [
          ({ ... }: { sinnix.services.kokoro.enable = true; })
        ];
        assertions = config: [
          {
            assertion = config.virtualisation.podman.enable;
            message = "CPU-only AI containers need the shared Podman runtime";
          }
          {
            assertion = !config.hardware.nvidia-container-toolkit.enable;
            message = "CPU-only AI containers must not require NVIDIA CDI";
          }
          {
            assertion =
              lib.elem "--memory=4g" config.virtualisation.oci-containers.containers.kokoro.extraOptions
              && lib.elem "--memory-swap=6g" config.virtualisation.oci-containers.containers.kokoro.extraOptions;
            message = "Kokoro needs bounds on its actual container, not just the Podman client unit";
          }
        ];
      };
      cpuContainerEvaluated = evalTestSpec system cpuContainerSpec;
      webuiSpeechSpec = mkFeatureTest {
        name = "open-webui-tts-provider";
        feature = "sinnix.features.cli.polylogue.enable";
        extraModules = [
          {
            sinnix.services.open-webui.enable = true;
            sinnix.services.kokoro.enable = true;
            sinnix.services.tts.enable = false;
          }
        ];
        assertions = config: [
          {
            assertion =
              let
                env = config.services.open-webui.environment;
                endpoint = config.sinnix.runtime.inventory.units.kokoro.activation.publicEndpoint;
              in
              env.AUDIO_TTS_OPENAI_API_BASE_URL == "http://${endpoint}/v1"
              && env.AUDIO_TTS_ENGINE == "openai"
              && env.AUDIO_TTS_MODEL == "kokoro"
              && env.AUDIO_TTS_VOICE == "af_heart";
            message = "Open WebUI must use the enabled CPU speech provider when optional TTS is absent";
          }
        ];
      };
      webuiSpeechEvaluated = evalTestSpec system webuiSpeechSpec;
      aiActivationSpec = mkFeatureTest {
        name = "ai-activation";
        feature = "sinnix.features.cli.polylogue.enable";
        extraModules = [
          ({ ... }: {
            sinnix.services.ollama.enable = true;
            sinnix.services.litellm.enable = true;
            sinnix.services.open-webui.enable = true;
            sinnix.services.stt.enable = true;
            sinnix.services.tts.enable = true;
            sinnix.services.llama-cpp.enable = true;
            sinnix.services.comfyui.enable = true;
            sinnix.services.musicgen = {
              enable = true;
              port = 18800;
              backendPort = 18805;
            };
            sinnix.services.ocr = {
              enable = true;
              port = 18501;
              backendPort = 18502;
            };
            # The container backends pull in hardware.nvidia-container-toolkit,
            # whose upstream assertion demands a configured NVIDIA driver. This
            # spec evaluates unit wiring on a minimal test host with no GPU
            # stack, so suppress that one assertion rather than dragging the
            # whole driver closure into the check.
            hardware.nvidia-container-toolkit.suppressNvidiaDriverAssertion = true;
          })
        ];
        # Provably fails when: a manual start lacks its socket FD; an idle exit
        # leaves its backend alive; a
        # proxy socket's ListenStream drifts from its inventory
        # publicEndpoint; a proxy's socket-proxyd target drifts from its
        # backendEndpoint; a GPU backend skips admission or its
        # admission misses a peer; a CPU backend needs admission.
        assertions =
          config:
          let
            # Every socket proxy, read from the inventory rather
            # than listed here, so a new backend is covered the day it is
            # declared.
            proxyBackends = lib.filterAttrs (
              _: surface: surface.ai != null && (surface.activation.mode or "direct") == "socket-proxy"
            ) config.sinnix.runtime.inventory.units;
            containerBackends = lib.filterAttrs (
              _: surface: surface.ai != null && surface.ai.backendKind == "container"
            ) config.sinnix.runtime.inventory.units;
            proxies = lib.mapAttrsToList (name: surface: {
              name = "${name}-proxy";
              inherit (surface) activation;
            }) proxyBackends;
            proxyNames = map (proxy: proxy.name) proxies;
            declaredAiSocketBackends = lib.naturalSort (lib.attrNames proxyBackends);
            execStartOf = name: config.systemd.services.${name}.serviceConfig.ExecStart;
            # The proxy service names its socket unit, whose name carries a
            # hash of the socket definition.
            socketOf =
              proxyName:
              config.systemd.sockets.${
                lib.removeSuffix ".socket" (lib.head config.systemd.services.${proxyName}.serviceConfig.Sockets)
              };
            backendUnitsOf =
              proxyName:
              lib.filter (unit: lib.elem "${proxyName}.service" (config.systemd.services.${unit}.partOf or [ ])) (
                lib.attrNames config.systemd.services
              );
            gpuInferenceUnits = lib.concatMap (backend: [
              backend.service
              backend.proxy
            ]) (lib.attrValues gpuInferenceBackends);
            gpuInferenceBackends = {
              ollama = {
                service = "ollama.service";
                proxy = "ollama-proxy.service";
              };
              comfyui = {
                service = "podman-comfyui.service";
                proxy = "comfyui-proxy.service";
              };
              tts = {
                service = "podman-openedai-speech.service";
                proxy = "tts-proxy.service";
              };
              musicgen = {
                service = "podman-musicgen.service";
                proxy = "musicgen-proxy.service";
              };
              ocr = {
                service = "podman-ocr.service";
                proxy = "ocr-proxy.service";
              };
              muse-glimmer = {
                service = "muse-glimmer.service";
                proxy = "muse-glimmer-proxy.service";
              };
              qwen38-vram = {
                service = "qwen38-vram.service";
                proxy = "qwen38-vram-proxy.service";
              };
            };
            conflictsOf = unit: config.systemd.services.${lib.removeSuffix ".service" unit}.conflicts or [ ];
          in
          [
            {
              assertion =
                let
                  env = config.services.open-webui.environment;
                  endpoint = config.sinnix.runtime.inventory.units.tts.activation.publicEndpoint;
                in
                env.AUDIO_TTS_OPENAI_API_BASE_URL == "http://${endpoint}/v1"
                && env.AUDIO_TTS_MODEL == "tts-1"
                && env.AUDIO_TTS_VOICE == "alloy";
              message = "Open WebUI must preserve the optional speech provider when it is enabled";
            }
            {
              assertion = config.virtualisation.podman.enable && config.hardware.nvidia-container-toolkit.enable;
              message = "CUDA container backends require both Podman and NVIDIA CDI";
            }
            {
              assertion = lib.all (
                surface:
                let
                  container = lib.removePrefix "podman-" (lib.removeSuffix ".service" surface.unit);
                in
                lib.any (
                  port: lib.hasPrefix "${surface.activation.backendEndpoint}:" port
                ) config.virtualisation.oci-containers.containers.${container}.ports
              ) (lib.attrValues containerBackends);
              message = "Each OCI backend must publish the endpoint its runtime inventory advertises";
            }
            {
              assertion = config.sinnix.runtime.inventory.units.stt.ai.browserRequests == "native-only";
              message = "STT must refuse browser metadata before starting its native-only receiver";
            }
            {
              # ai-control must discover the owning service declarations,
              # rather than carry another backend-name list. Every marked
              # enabled socket backend therefore gets exactly one proxy.
              assertion = lib.naturalSort proxyNames == map (name: "${name}-proxy") declaredAiSocketBackends;
              message = "Every AI service that declares socket-proxy activation must receive exactly one derived proxy";
            }
            {
              # Manual starts acquire the private listen FD; natural proxy
              # idle exit must release its backend. Ordering only runs from
              # proxy to backend, so the mutual lifetime binding has no cycle.
              assertion = builtins.all (
                proxyName:
                let
                  sockets = config.systemd.services.${proxyName}.serviceConfig.Sockets;
                in
                lib.length sockets == 1
                && config.systemd.sockets ? ${lib.removeSuffix ".socket" (lib.head sockets)}
                && lib.elem (lib.head sockets) (config.systemd.services.${proxyName}.bindsTo or [ ])
                && builtins.all (
                  backend:
                  lib.elem "${proxyName}.service" (config.systemd.services.${backend}.bindsTo or [ ])
                  && !(lib.elem "${proxyName}.service" (config.systemd.services.${backend}.after or [ ]))
                  && lib.elem "${backend}.service" (config.systemd.services.${proxyName}.bindsTo or [ ])
                ) (backendUnitsOf proxyName)
              ) proxyNames;
              message = "AI proxy/backend lifetime binding must release idle backends and acquire socket FDs without a manual-start ordering cycle";
            }
            {
              # The downward edge must exist, or an idle proxy exit leaves the
              # backend resident and the GPU held.
              assertion = builtins.all (proxyName: backendUnitsOf proxyName != [ ]) proxyNames;
              message = "Every socket proxy must have at least one backend declaring PartOf= on it, or idling the proxy never releases the backend";
            }
            {
              # Without an explicit limit the default is 200 activations in
              # 2s, which a client retrying through a cold model load can
              # spend in one burst -- after which systemd latches the socket
              # into failed permanently and the public port refuses
              # everything.
              assertion = builtins.all (
                proxyName:
                ((socketOf proxyName).socketConfig.TriggerLimitBurst or null) != null
                && ((socketOf proxyName).socketConfig.TriggerLimitIntervalSec or null) != null
              ) proxyNames;
              message = "Every socket proxy must set an explicit activation trigger limit rather than inheriting systemd's short default window";
            }
            {
              # The inventory is what sinnix-observe and the hub read; the
              # units are what systemd runs. Checking them against
              # each other catches drift without pinning any port literal
              # here (which would only force a two-place edit).
              assertion = builtins.all (
                proxy:
                (socketOf proxy.name).listenStreams == [ "/run/sinnix-ai/${proxy.name}.sock" ]
                && (socketOf proxy.name).socketConfig.SocketMode == "0660"
                && (socketOf proxy.name).socketConfig.SocketUser == config.sinnix.user.name
                && lib.hasInfix "http://:${lib.last (lib.splitString ":" proxy.activation.publicEndpoint)}" config.services.caddy.extraConfig
              ) proxies;
              message = "Each AI HTTP proxy must guard the public endpoint before its operator/Caddy-only Unix activation socket";
            }
            {
              assertion = builtins.all (
                proxy:
                lib.hasInfix "systemd-socket-proxyd" (execStartOf proxy.name)
                && lib.hasSuffix " ${proxy.activation.backendEndpoint}" (execStartOf proxy.name)
              ) proxies;
              message = "Each socket proxy must forward to exactly the backend endpoint its runtime inventory advertises";
            }
            {
              assertion = builtins.all (
                proxy:
                proxy.activation.idleTimeout != null
                && lib.hasInfix "--exit-idle-time=${proxy.activation.idleTimeout}" (execStartOf proxy.name)
              ) proxies;
              message = "Each socket proxy must carry the bounded idle timeout its runtime inventory advertises";
            }
            {
              # A proxy forwards the moment ExecStart runs; a backend binds
              # its port only after loading weights. Where the inventory
              # claims a readiness bound, a real gate must implement it.
              assertion = builtins.all (
                proxy:
                proxy.activation.readinessTimeout == null
                || (
                  lib.hasInfix "wait-backend" (config.systemd.services.${proxy.name}.serviceConfig.ExecStartPre or "")
                  &&
                    config.systemd.services.${proxy.name}.serviceConfig.TimeoutStartSec or null
                    == proxy.activation.readinessTimeout
                )
              ) proxies;
              message = "A proxy advertising a readiness timeout must gate ExecStart on a real backend accept within exactly that start timeout, or a cold request is refused or cut short";
            }
            {
              # Every GPU-inference backend starts only after its own admission
              # unit, which names every other one, and none kills a peer.
              assertion = lib.all (
                name:
                let
                  backend = gpuInferenceBackends.${name};
                  service = config.systemd.services.${lib.removeSuffix ".service" backend.service};
                  admission = config.systemd.services."${name}-admission";
                in
                lib.elem "${name}-admission.service" service.requires
                && lib.elem "${name}-admission.service" service.after
                && conflictsOf backend.service == [ ]
                && conflictsOf backend.proxy == [ ]
                && lib.all (
                  peer:
                  peer == name
                  || lib.hasInfix "${peer}=${gpuInferenceBackends.${peer}.service}" admission.serviceConfig.ExecStart
                ) (lib.attrNames gpuInferenceBackends)
              ) (lib.attrNames gpuInferenceBackends);
              message = "Every GPU-inference backend must wait for its own admission unit, which knows every other backend";
            }
            {
              # llama-cpp (reranker), llama-embed and STT are CPU-only: they
              # stay available while a GPU model or batch job runs.
              assertion = lib.all (name: !(config.systemd.services ? "${name}-admission")) [
                "llama-cpp"
                "llama-embed"
                "stt"
              ];
              message = "The CPU-only reranker, embeddings and STT hub must need no GPU admission";
            }
            {
              # The AI factory generates units; it must not swallow the
              # command each service actually runs.
              assertion =
                lib.hasInfix "sinnix-stt" (execStartOf "sinnix-stt")
                && lib.hasInfix "podman" (execStartOf "podman-openedai-speech");
              message = "The AI factory must leave the native and containerized launch commands visible in their units";
            }
            {
              # LiteLLM routes to several independently activated backends.
              # Requiring Ollama here starts its GPU occupant for every
              # gateway request and displaces direct GPU backends such as Glimmer.
              assertion = !(lib.elem "ollama-proxy.service" (config.systemd.services.litellm.requires or [ ]));
              message = "LiteLLM must not unconditionally start the Ollama GPU backend; model backends activate independently";
            }
            {
              assertion = config.services.litellm.settings.general_settings.disable_model_info_refresh or false;
              message = "LiteLLM must not ask its backends for their models by itself; a connection starts a GPU backend";
            }
            {
              # LiteLLM refuses to start without a master key. A changed secret
              # name or credential leaves the proxy or Open WebUI without it.
              assertion =
                let
                  key = config.sinnix.secrets.paths.litellm-master-key;
                in
                config.systemd.services.litellm.serviceConfig.LoadCredential == [ "master-key:${key}" ]
                &&
                  config.systemd.services.open-webui.serviceConfig.LoadCredential == [
                    "litellm-master-key:${key}"
                  ];
              message = "LiteLLM and Open WebUI must receive the same gateway key as a credential";
            }
          ];
      };
      aiActivationEvaluated = evalTestSpec system aiActivationSpec;
      lynchpinConvergenceSpec = mkFeatureTest {
        name = "lynchpin-convergence-agentctl";
        feature = "sinnix.features.cli.polylogue.enable";
        extraModules = [
          ({ ... }: {
            sinnix.services.lynchpin = {
              enable = true;
              materializationTimer.enable = true;
            };
          })
        ];
        assertions =
          config:
          let
            service = config.systemd.services.lynchpin-materialize.serviceConfig;
          in
          [
            {
              assertion =
                lib.hasInfix "/bin/agentctl job start --if-idle lynchpin capture_webhistory --wait" service.ExecStart
                && lib.hasInfix "/bin/sinnix-fs maintain admission" service.ExecCondition
                && service.TimeoutStartSec == "1h";
              message = "the Lynchpin timer must fire (coalesce) the bounded browser-history capture";
            }
            {
              assertion =
                !(service ? WorkingDirectory)
                && !(lib.hasInfix "materialize --all" service.ExecStart)
                && !(lib.hasInfix "--promote" service.ExecStart);
              message = "the retired monolithic Lynchpin materialization shell must not survive in the rendered unit";
            }
          ];
      };
      lynchpinConvergenceEvaluated = evalTestSpec system lynchpinConvergenceSpec;
      groupSpec = mkFeatureTest {
        name = "hyprland-groups";
        feature = "sinnix.features.desktop.hyprland.enable";
        assertions = _: [ ];
      };
      groupEvaluated = evalTestSpec system groupSpec;
      groupBindingsJson =
        let
          hyprSettings =
            groupEvaluated.config.home-manager.users.sinity.wayland.windowManager.hyprland.settings;
        in
        builtins.toJSON (
          # The Lua provider emits one semantic bind call per entry. Keep the
          # aggregate here so the collision check covers ordinary, locked, and
          # mouse binds together.
          hyprSettings.bind or [ ]
        );
      groupLuaConfig =
        groupEvaluated.config.home-manager.users.sinity.xdg.configFile."hypr/hyprland.lua".text;
      groupLuaStartup =
        groupEvaluated.config.home-manager.users.sinity.xdg.configFile."hypr/sinnix-startup.lua".text;
    in
    {
      checks.runtime-surface-policy =
        let
          host = inputs.self.nixosConfigurations.sinnix-prime.config;
          services = (testLib.hmFor host).systemd.user.services;
          agent = host.systemd.user.slices.agent.sliceConfig;
          tools = host.systemd.user.slices.agent-tool.sliceConfig;
          gateway = services.sinnix-agent-gateway-mcp.Service;
          inherit (host.sinnix.services.agentctl) pools;
          userSlices = host.sinnix.runtime.inventory.slices.user;
          handler = host.systemd.user.services.sinnix-pressure.serviceConfig;
          sweepPath = host.systemd.user.services.sinnix-health-sweep.environment.PATH;
          cache = host.systemd.user.services.sccache.serviceConfig;
        in
        assert lib.assertMsg (lib.all
          (
            slice:
            lib.all (name: (slice.${name} or "infinity") == "infinity") [
              "MemoryHigh"
              "MemoryMax"
              "MemorySwapMax"
            ]
          )
          [
            agent
            tools
          ]
        ) "The shared agent tree must allow idle RAM and swap to be used";
        assert lib.assertMsg (
          host.systemd.user.services.sinnix-health-sweep.serviceConfig.Slice == "background.slice"
          && host.systemd.user.services.sinnix-desktop-snapshot.serviceConfig.Slice == "background.slice"
        ) "Minute health and snapshot jobs must run outside the application slice";
        assert lib.assertMsg (
          handler.Slice == "session.slice"
          && handler.MemorySwapMax == 0
          && !(host.systemd.oomd.enable)
          &&
            host.systemd.user.slices.session.sliceConfig.MemoryLow
            == host.systemd.slices.user.sliceConfig.MemoryLow
          &&
            host.systemd.user.slices.desktop.sliceConfig.MemoryLow
            == host.systemd.slices.user.sliceConfig.MemoryLow
          && (host.systemd.user.slices.app.sliceConfig.MemoryMax or "infinity") == "infinity"
          && cache.Slice == "agent.slice"
          && cache.OOMScoreAdjust == 800
          && cache.OOMPolicy == "kill"
        ) "Give the desktop a shared preference and use one userspace pressure handler";
        assert lib.assertMsg (lib.all (name: !(userSlices.${name} ? MemoryLow)) (
          lib.filter (lib.hasPrefix "agent") (lib.attrNames userSlices)
        )) "Agent work must yield to the compositor under memory pressure";
        # Job wrappers must survive a kill of the work they report on.
        assert lib.assertMsg (
          !lib.hasPrefix "agent" (services.pueued.Service.Slice or "app.slice")
        ) "pueued.service must run outside agent.slice";
        assert lib.assertMsg (lib.all (pool: host.systemd.user.slices ? "agent-ctl-${pool}") (
          lib.attrNames pools
        )) "Every pool needs its own accounting slice";
        assert lib.assertMsg
          (lib.all (pool: !pools.${pool}.disposable) [
            "codex"
            "service"
            "gate"
            "measurement"
            "activation"
          ])
          "Agent CLIs, services, merge checks, measurements and system builds are never pressure relief candidates";
        assert lib.assertMsg (
          pools.disposable.disposable && pools.disposable.parallel == 0
        ) "The disposable pool has no fixed concurrency limit";
        # Only controlled timing is exclusive; agent CLI runs and landings never hold a
        # measurement off, and everything else waits for one.
        assert lib.assertMsg (lib.all
          (
            pool:
            pools.${pool}.measurement == (
              if pool == "measurement" then
                "exclusive"
              else if pool == "codex" || pool == "service" then
                "independent"
              else
                "yields"
            )
          )
          (lib.attrNames pools)
        ) "Measurement roles: measurement exclusive, codex and service independent, the rest yield";
        assert lib.assertMsg (
          services.noctalia.Service.Slice == "desktop-shell.slice"
        ) "The desktop shell must run under desktop.slice";
        assert lib.assertMsg (
          gateway.Slice == "agent-service.slice" && gateway.TimeoutStopSec == "10s"
        ) "The gateway MCP server must run with agent tools and have time to drain";
        assert lib.assertMsg (lib.any
          (
            lane:
            lane.name == "phone-logcat"
            && (lane.producerProgressPath or null) == "/realm/state/sinnix-phone/logcat.cursor"
          )
          host.sinnix.runtime.inventory.captures
        ) "Phone log freshness must survive the directory scan budget";
        pkgs.runCommand "runtime-surface-policy-check" { } ''
          (export PATH=${lib.escapeShellArg sweepPath}
           bash -c 'command -v busctl && echo "probe 1" | awk "{print \$2}"' | grep -qx 1)
          cat > "$out" <<'EOF_INVENTORY'
          ${inventoryJson}
          EOF_INVENTORY
        '';
      # A Sinex build whose schema is newer than the database refuses with 78;
      # the switch shows sinexd's journal, so its stop step names the procedure.
      checks.sinex-schema-refusal-notice =
        let
          stop = lib.toList inputs.self.nixosConfigurations.sinnix-prime.config.systemd.services.sinexd.serviceConfig.ExecStopPost;
        in
        pkgs.runCommand "sinex-schema-refusal-notice-check" { } ''
          for step in ${lib.escapeShellArgs stop}; do
            EXIT_CODE=exited EXIT_STATUS=78 "$step" >> refused
            EXIT_CODE=exited EXIT_STATUS=1 "$step" >> failed
            EXIT_CODE=killed EXIT_STATUS=TERM "$step" >> failed
          done
          grep -Fq 'systemctl start sinex-schema-upgrade' refused
          test ! -s failed
          cp refused "$out"
        '';
      checks.open-webui-tts-provider = pkgs.runCommand "open-webui-tts-provider-check" { } ''
        cat > "$out" <<'EOF_TTS'
        ${builtins.toJSON {
          baseUrl = webuiSpeechEvaluated.config.services.open-webui.environment.AUDIO_TTS_OPENAI_API_BASE_URL;
          model = webuiSpeechEvaluated.config.services.open-webui.environment.AUDIO_TTS_MODEL;
          voice = webuiSpeechEvaluated.config.services.open-webui.environment.AUDIO_TTS_VOICE;
        }}
        EOF_TTS
      '';
      checks.runtime-mount-capacity =
        let
          separate = evaluated.extendModules {
            modules = [ { sinnix.paths.developmentVolume = lib.mkForce "/fixture-volume"; } ];
          };
          checkMounts =
            config:
            let
              inherit (config.sinnix) paths runtime;
              matches = path: lib.filter (mount: mount.path == path) runtime.inventory.mounts;
            in
            lib.all
              (
                path:
                matches path == [
                  {
                    inherit path;
                    warnPct = 80;
                    failPct = 90;
                  }
                ]
              )
              [
                "/"
                paths.realmRoot
                paths.developmentVolume
              ];
        in
        assert checkMounts evaluated.config;
        assert checkMounts separate.config;
        pkgs.runCommand "runtime-mount-capacity-check" { } "touch $out";
      # A CPU-only container must evaluate on a host without an NVIDIA driver.
      checks.ai-cpu-container-runtime = pkgs.runCommand "ai-cpu-container-runtime-check" { } ''
        cat > "$out" <<'EOF_INVENTORY'
        ${builtins.toJSON cpuContainerEvaluated.config.sinnix.runtime.inventory}
        EOF_INVENTORY
      '';
      # Forces endpoint/timeouts, GPU exclusivity and CUDA runtime assertions.
      checks.ai-activation = pkgs.runCommand "ai-activation-check" { } ''
        cat > "$out" <<'EOF_INVENTORY'
        ${builtins.toJSON aiActivationEvaluated.config.sinnix.runtime.inventory}
        EOF_INVENTORY
      '';
      checks.lynchpin-convergence-agentctl = pkgs.runCommand "lynchpin-convergence-agentctl-check" { } ''
        printf '%s\n' ${
          lib.escapeShellArg (
            builtins.toJSON {
              execStart =
                lynchpinConvergenceEvaluated.config.systemd.services.lynchpin-materialize.serviceConfig.ExecStart;
            }
          )
        } > "$out"
      '';
      # Provably fails when: Muse Glimmer is added to the Ollama load
      # roster (the packaged Ollama cannot load its architecture), or
      # LiteLLM's api_base for it drifts from the muse-glimmer-proxy
      # endpoint the runtime inventory advertises. Both are cross-file
      # agreements; the port literal is deliberately not restated here.
      checks.local-model-roster =
        let
          glimmerEntry = lib.findFirst (entry: entry.model_name == "local-glimmer") null litellmModelList;
          units = aiActivationEvaluated.config.sinnix.runtime.inventory.units;
          expectedBase =
            entry:
            if entry.model_name == "local-glimmer" then
              "http://${units.muse-glimmer.activation.publicEndpoint}/v1"
            else if entry.model_name == "local-qwen38-vram" then
              "http://${units.qwen38-vram.activation.publicEndpoint}/v1"
            else
              "http://${units.ollama.activation.publicEndpoint}";
        in
        assert lib.assertMsg (
          !lib.elem "muse-glimmer" localModels.ollamaLoadModels
        ) "Muse Glimmer is served by its own llama.cpp unit and must not be in the Ollama load roster";
        assert lib.assertMsg (
          glimmerEntry != null
        ) "The local model roster must expose Muse Glimmer to LiteLLM as local-glimmer";
        assert lib.assertMsg (lib.all (entry: entry.litellm_params.api_base == expectedBase entry)
          litellmModelList
        ) "LiteLLM routes must target the public endpoints advertised by the runtime inventory";
        assert lib.assertMsg (glimmerEntry.litellm_params.api_key == "sk-local")
          "LiteLLM's local-glimmer entry must carry the loopback backend credential required by the OpenAI provider";
        pkgs.runCommand "local-model-roster-check" { } ''
          cat > "$out" <<'EOF_ROSTER'
          ${localModelRosterJson}
          EOF_ROSTER
        '';
      # The key Open WebUI stored for LiteLLM follows the secret; the
      # operator's other connections and a new store are left alone.
      checks.open-webui-declared-settings =
        pkgs.runCommand "open-webui-declared-settings-check" { nativeBuildInputs = [ pkgs.python3 ]; }
          ''
            cat > check.py <<'PYCODE'
            import json, sqlite3, subprocess, sys

            SCRIPT = "${../../modules/services/open-webui-declared-settings.py}"
            URL = "http://127.0.0.1:4000/v1"

            def sync(database):
                subprocess.run([sys.executable, SCRIPT, database, URL, "key", "settings.json"], check=True)

            def rows(database):
                return {k: (json.loads(v), t) for k, v, t in sqlite3.connect(database).execute("SELECT * FROM config")}

            open("key", "w").write("sk-new\n")
            with open("settings.json", "w") as settings:
                json.dump({"rag.embedding_engine": "openai", "rag.embedding_model": "m", "rag.unset": "x"}, settings)
            sync("absent.db")
            sqlite3.connect("empty.db").execute("CREATE TABLE other (x)")
            sync("empty.db")

            db = sqlite3.connect("webui.db")
            db.execute('CREATE TABLE config ("key" TEXT PRIMARY KEY, value JSON NOT NULL, updated_at BIGINT)')
            db.executemany("INSERT INTO config VALUES (?, ?, 1)", [
                ("openai.api_base_urls", json.dumps(["http://127.0.0.1:9/v1", URL + "/", "http://other/v1"])),
                ("openai.api_keys", json.dumps(["sk-mine", "sk-local"])),
                ("rag.embedding_engine", json.dumps("ollama")),
                ("rag.embedding_model", json.dumps("m")),
                ("ui.theme", json.dumps("operator's choice")),
            ])
            db.commit()
            sync("webui.db")
            changed = rows("webui.db")
            assert changed["openai.api_keys"][0] == ["sk-mine", "sk-new", ""], changed
            assert changed["openai.api_base_urls"][1] == 1, changed
            assert changed["rag.embedding_engine"][0] == "openai", changed
            assert changed["rag.embedding_model"][1] == 1, changed
            assert changed["ui.theme"] == ("operator's choice", 1), changed
            assert "rag.unset" not in changed, changed
            sync("webui.db")
            assert rows("webui.db") == changed
            PYCODE
            python3 check.py
            touch "$out"
          '';
      # Parse the actual Home Manager-rendered Lua through the compositor.
      # This exercises the API contract, including structured monitor rules.
      checks.hyprland-lua-generated = pkgs.runCommand "hyprland-lua-generated-check" { } ''
        cat > hyprland.lua <<'EOF_HYPRLAND_LUA'
        ${groupLuaConfig}
        EOF_HYPRLAND_LUA
        export HOME="$PWD/home"
        export XDG_CONFIG_HOME="$HOME/.config"
        install -d -m 0700 "$XDG_CONFIG_HOME/hypr"
        cat > "$HOME/.config/hypr/sinnix-startup.lua" <<'EOF_HYPRLAND_STARTUP'
        ${groupLuaStartup}
        EOF_HYPRLAND_STARTUP
        export XDG_RUNTIME_DIR="$PWD/runtime"
        install -d -m 0700 "$XDG_RUNTIME_DIR"
        ${pkgs.hyprland}/bin/Hyprland --config "$PWD/hyprland.lua" --verify-config
        touch "$out"
      '';
      # Provably fails when: a second bind claims a chord an existing bind
      # already uses (verified by duplicating "SUPER SHIFT, F").
      checks.hyprland-groups =
        pkgs.runCommand "hyprland-groups-check"
          {
            nativeBuildInputs = [ pkgs.jq ];
          }
          ''
            cat > bindings.json <<'EOF_BINDINGS'
            ${groupBindingsJson}
            EOF_BINDINGS
            # The one real invariant here: no two bindings may claim the same
            # chord (a duplicate silently shadows its twin). Which chords do
            # what is config content, not contract -- asserting exact binding
            # strings just memorializes the keymap diff-by-diff.
            jq -e '
              all(.[]; (._args | length) == 3 and (._args[0] | type) == "string" and (._args[2].description | type) == "string")
              and (map({chord: ._args[0]}) | group_by(.chord) | map(select(length > 1)) | length) == 0
            ' bindings.json >/dev/null
            touch "$out"
          '';
    };
}
