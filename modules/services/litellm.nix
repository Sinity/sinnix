# LiteLLM — local model gateway bridging the Anthropic and OpenAI dialects.
#
# Claude Code speaks ONLY the Anthropic Messages API (`POST /v1/messages`);
# the local engines (Ollama et al.) speak ONLY the OpenAI API. LiteLLM is the
# translator that lets the real Claude Code harness drive a local model: it
# exposes BOTH `/v1/messages` (Anthropic) and `/v1/chat/completions` (OpenAI)
# on one loopback port and forwards to Ollama. The `hermes-local` and
# `hermes-sampler` profiles (flake/data/agent-profiles.nix) target it, so
# local model names live in exactly one place — the `model_list` below.
#
# Stateless gateway: the only on-disk state is the UI scratch dir and the
# tiktoken cache (seeded from the Nix store, no outbound fetch at boot), both
# under /var/lib/litellm via the upstream module's StateDirectory. LiteLLM
# refuses to start without a master key. Every caller sends the
# `litellm-master-key` secret as its bearer token: Open WebUI, the local Hermes
# profiles, and `with-secrets litellm-master-key -- COMMAND` by hand. Browser
# pages are also limited by LiteLLM's own CORS settings below and by Chrome's
# Local Network Access gate on public sites.
{
  mkServiceModule,
  lib,
  helpers,
  pkgs,
  ...
}@args:
mkServiceModule {
  name = "litellm";
  description = "LiteLLM gateway (Anthropic↔OpenAI) for local models";
  surface = {
    ai = { };
    unit = "litellm.service";
    # Uncapped memory: a single 1M-token request is buffered in the proxy while
    # streaming, so a hard MemoryMax could kill it mid-response (same reasoning
    # as ollama/open-webui).
    activation = {
      mode = "socket-proxy";
      publicEndpoint = "127.0.0.1:${toString helpers.data.ports.litellm.public}";
      backendEndpoint = "127.0.0.1:${toString helpers.data.ports.litellm.backend}";
      # Lightweight gateway process, unmeasured; kept at the baseline default.
      idleTimeout = "30s";
      readinessTimeout = 30;
    };
    notifyOnFailure = true;
  };
  extraOptions = {
    autoStart = args.lib.mkOption {
      type = args.lib.types.bool;
      default = false;
      description = "Start LiteLLM automatically at boot.";
    };
  };
  configFn =
    {
      cfg,
      config,
      lib,
      helpers,
      ...
    }:
    let
      secretWrapper = import ../lib/secret-wrapper.nix {
        inherit lib pkgs;
        inherit (config.sinnix) secrets;
      };
      listenerPorts = [
        helpers.data.ports.litellm.public
        helpers.data.ports.litellm.backend
      ];
      corsOrigins = lib.concatMap (host: map (port: "http://${host}:${toString port}") listenerPorts) [
        "127.0.0.1"
        "localhost"
        "[::1]"
      ];
    in
    {
      services.litellm = {
        enable = true;
        package = secretWrapper.mkCredentialCommand "litellm" {
          command = lib.getExe pkgs.litellm;
          env.LITELLM_MASTER_KEY = "master-key";
        };
        # The public port is reserved for the socket-activated proxy.
        port = helpers.data.ports.litellm.backend;
        settings = {
          model_list = helpers.data.localModels.litellmModelList config.sinnix.services.llama-cpp.profiles;
          litellm_settings = {
            # Silently drop sampling params the local backend doesn't support
            # instead of 400-ing the whole request (Claude Code/Codex send a
            # superset of what Ollama accepts).
            drop_params = true;
          };
          # At start and every five minutes LiteLLM would ask each OpenAI-style
          # backend for its models. A connection starts a socket-activated one, so
          # that loads GPU models nobody asked for.
          general_settings.disable_model_info_refresh = true;
        };
      };

      # Backends are socket-activated independently by their own public
      # endpoints. Requiring Ollama here would start its GPU occupant whenever
      # LiteLLM starts and evict direct backends such as Muse Glimmer.
      systemd.services.litellm = {
        environment = {
          LITELLM_CORS_ORIGINS = lib.concatStringsSep "," corsOrigins;
          LITELLM_CORS_ALLOW_CREDENTIALS = "false";
        };
        wantedBy = lib.mkIf (!cfg.autoStart) (lib.mkForce [ ]);
        serviceConfig = {
          LoadCredential = [ "master-key:${config.sinnix.secrets.paths.litellm-master-key}" ];
          # Network-facing; the operator's data root does not exist in its
          # namespace.
          InaccessiblePaths = [ "-/realm" ];
        };
      };
    };
} args
