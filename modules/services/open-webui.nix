# Open WebUI — ChatGPT-style web frontend for the local Ollama hub.
#
# Started on demand behind the socket-activated proxy on 127.0.0.1:8080
# (backend 8079) and stopped when idle; republished by the hub on its tailnet
# frontend. Accounts are required: the hub republishes it on the tailnet and
# every local account can reach the loopback proxy, while an Open WebUI admin
# can install server-side Python Tools. The operator's account password is
# the `open-webui-password` secret; signup is closed. RAG/document
# chat uses the Ollama embedding model; TTS read-aloud / voice-call points at the
# enabled local speech provider. STT is left at Open WebUI's
# built-in local engine.
#
# State (chat history, RAG vector DB — small, not model weights) stays in
# /var/lib/open-webui and is persisted across the impermanence root-wipe. The
# upstream unit uses DynamicUser + StateDirectory (→ /var/lib/private/...), which
# is awkward to persist; we override to a dedicated static user so the state dir
# is a plain owned path.
{
  mkAiService,
  lib,
  helpers,
  pkgs,
  ...
}@args:
mkAiService {
  name = "open-webui";
  description = "Open WebUI chat frontend for local models";
  unit = "open-webui.service";
  activation = {
    mode = "socket-proxy";
    publicEndpoint = "127.0.0.1:${toString helpers.data.ports.openWebui.public}";
    backendEndpoint = "127.0.0.1:${toString helpers.data.ports.openWebui.backend}";
    # An open tab holds its websocket, which keeps the proxy active; the
    # backend stops once no tab or client has used it for this long.
    idleTimeout = "10min";
    # Python startup and migrations; measured cold starts are well under this.
    readinessTimeout = 180;
  };
  stateDirectories = [ "/var/lib/open-webui" ];
  extraOptions = {
    autoStart = args.lib.mkOption {
      type = args.lib.types.bool;
      default = false;
      description = "Start Open WebUI automatically at boot.";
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
      gatewayUrl = "http://127.0.0.1:${toString helpers.data.ports.litellm.public}/v1";
      secretWrapper = import ../lib/secret-wrapper.nix {
        inherit lib pkgs;
        inherit (config.sinnix) secrets;
      };
      ttsProvider =
        if config.sinnix.services.tts.enable then
          {
            port = helpers.data.ports.tts.public;
            model = "tts-1";
            voice = "alloy";
          }
        else if config.sinnix.services.kokoro.enable then
          {
            port = helpers.data.ports.kokoro.public;
            model = "kokoro";
            voice = "af_heart";
          }
        else
          null;
      environment = config.services.open-webui.environment;
      embeddingSettings = pkgs.writeText "open-webui-embedding-settings.json" (
        builtins.toJSON (
          {
            "rag.embedding_engine" = environment.RAG_EMBEDDING_ENGINE;
            "rag.embedding_model" = environment.RAG_EMBEDDING_MODEL;
          }
          // lib.optionalAttrs (environment ? RAG_OPENAI_API_BASE_URL) {
            "rag.openai.api_base_url" = environment.RAG_OPENAI_API_BASE_URL;
            "rag.openai.api_key" = environment.RAG_OPENAI_API_KEY;
          }
        )
      );
    in
    {

      services.open-webui = {
        enable = true;
        # The LiteLLM lanes' bearer token. This seeds a new store; preStart
        # carries it into an existing one.
        package = secretWrapper.mkCredentialCommand "open-webui" {
          command = lib.getExe pkgs.open-webui;
          env.OPENAI_API_KEYS = "litellm-master-key";
        };
        # The public port belongs to the on-demand proxy.
        port = helpers.data.ports.openWebui.backend;
        environment = {
          OLLAMA_BASE_URL = "http://127.0.0.1:${toString helpers.data.ports.ollama.public}";
          WEBUI_AUTH = "True";
          ENABLE_SIGNUP = "False";
          ANONYMIZED_TELEMETRY = "False";
          DO_NOT_TRACK = "True";
          # LiteLLM lanes in the model picker alongside the raw ollama tags —
          # this is how the direct llama.cpp endpoints (local-glimmer,
          # local-qwen38-vram) are reachable from the WebUI at all.
          ENABLE_OPENAI_API = "True";
          OPENAI_API_BASE_URLS = gatewayUrl;

          # RAG / document chat via the Ollama embedding model. Sourced from
          # flake/data/local-models.nix (the roster shared with ollama.nix's
          # loadModels and litellm.nix's model_list) — edit the roster
          # there, not here.
          RAG_EMBEDDING_ENGINE = "ollama";
          RAG_EMBEDDING_MODEL = helpers.data.localModels.ragEmbeddingOllamaTag;
          RAG_OLLAMA_BASE_URL = "http://127.0.0.1:${toString helpers.data.ports.ollama.public}";
        }
        // lib.optionalAttrs config.sinnix.services.llama-cpp.enable {
          # The same weights on the CPU, so a document question neither waits
          # for the GPU nor unloads the chat model it is about to use.
          RAG_EMBEDDING_ENGINE = "openai";
          RAG_OPENAI_API_BASE_URL = "http://127.0.0.1:${toString helpers.data.ports.llamaEmbed.public}/v1";
          RAG_OPENAI_API_KEY = "sk-local";
        }
        // lib.optionalAttrs (ttsProvider != null) {
          # Defaults seed new stores; existing operator settings remain owned
          # by Open WebUI's configuration API.
          AUDIO_TTS_ENGINE = "openai";
          AUDIO_TTS_OPENAI_API_BASE_URL = "http://127.0.0.1:${toString ttsProvider.port}/v1";
          AUDIO_TTS_OPENAI_API_KEY = "sk-local";
          AUDIO_TTS_MODEL = ttsProvider.model;
          AUDIO_TTS_VOICE = ttsProvider.voice;
        };
      };

      # Dedicated static user so /var/lib/open-webui is a plain owned directory
      # we can persist (chat history must survive reboots).
      users.users.open-webui = {
        isSystemUser = true;
        group = "open-webui";
        home = "/var/lib/open-webui";
      };
      users.groups.open-webui = { };
      # Open WebUI copies its environment into its database once, and a stored
      # value wins from then on. The gateway's key and the embedding model
      # belong to Sinnix, so those entries follow the declaration; everything
      # else stays as the operator set it. Runs while the service is stopped,
      # before upstream's preStart, which exits early.
      systemd.services.open-webui.preStart = lib.mkBefore ''
        ${pkgs.python3}/bin/python3 ${./open-webui-declared-settings.py} \
          /var/lib/open-webui/data/webui.db ${gatewayUrl} \
          "$CREDENTIALS_DIRECTORY/litellm-master-key" ${embeddingSettings}
      '';
      systemd.services.open-webui.serviceConfig = {
        LoadCredential = [
          "litellm-master-key:${config.sinnix.secrets.paths.litellm-master-key}"
        ];
        DynamicUser = lib.mkForce false;
        User = "open-webui";
        Group = "open-webui";
        # Its state is /var/lib/open-webui; the operator's data root does not
        # exist in its namespace.
        InaccessiblePaths = [ "-/realm" ];
      };
      systemd.services.open-webui.wantedBy = lib.mkIf (!cfg.autoStart) (lib.mkForce [ ]);

    };
} args
