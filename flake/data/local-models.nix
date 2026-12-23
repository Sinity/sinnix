# Local model roster. Ollama renders pull tags, LiteLLM renders routes,
# Open WebUI selects embeddings, and aichat selects the default chat model.
# Model names, fit arguments, and notes belong here; consumers render them.
{ lib, ports }:
let
  ollamaApiBase = "http://127.0.0.1:${toString ports.ollama.public}";

  # Ollama pull order. A null litellmName keeps a model out of the chat
  # gateway; embedding consumers use Ollama directly.
  models = [
    {
      ollamaTag = "huihui_ai/gemma-4-abliterated:12b";
      litellmName = "local-chat";
      role = "uncensored-chat";
      expectedBytes = null;
      notes = ''
        Gemma 4 12B abliterated, dense and VRAM-resident, for text chat.
      '';
    }
    {
      ollamaTag = "qwen3-embedding:0.6b";
      litellmName = null;
      role = "rag-embedding";
      expectedBytes = null;
      notes = ''
        Open WebUI document embeddings. Changing the embedding model
        requires re-embedding existing collections.
      '';
    }
    {
      ollamaTag = null;
      litellmName = "local-qwen38-vram";
      role = "general-flagship-vram";
      expectedBytes = null;
      llamaProfile = "qwen38-vram";
      litellmApiKey = "sk-local";
      notes = ''
        Text-only Qwen3.8 27B UD-IQ2_XXS through the dedicated llama.cpp
        profile below. Explicit full offload, batch, context, and KV settings
        avoid Ollama's automatic CPU spill. Larger quants need additional
        VRAM for compute buffers beyond their weight size.
      '';
    }
    {
      ollamaTag = "huihui_ai/qwen3-vl-abliterated:8b-instruct";
      litellmName = "local-qwen3-vl-abliterated-8b";
      role = "uncensored-vlm";
      expectedBytes = null;
      notes = ''
        Dense Qwen3-VL abliterated 8B instruct, about 6.1 GB and
        VRAM-resident, for vision through LiteLLM. Instruct avoids thinking
        variants spending the caption token budget before visible output.
      '';
    }
    {
      ollamaTag = null;
      litellmName = "local-glimmer";
      role = "general-reasoning-hybrid-dense";
      expectedBytes = null;
      llamaProfile = "muse-glimmer";
      litellmApiKey = "sk-local";
      notes = ''
        Abliterated Muse Glimmer 30B Q4_K_M deployment (about 16.9 GB), served
        by the dedicated llama.cpp endpoint. Its fit policy places as many
        layers as possible on the RTX 3080 and keeps the remainder in system
        RAM. Reasoning tier for local agent jobs and batch work; use
        local-glimmer through LiteLLM.
      '';
    }
  ];

  # LiteLLM exposes chat/coding/reasoning models in a different order from
  # the ollama pull roster above (RAG/embedding models are never listed —
  # they have no litellmName).
  litellmOrder = [
    "local-chat"
    "local-qwen38-vram"
    "local-glimmer"
    "local-qwen3-vl-abliterated-8b"
  ];

  byLitellmName = lib.listToAttrs (
    map (m: lib.nameValuePair m.litellmName m) (lib.filter (m: m.litellmName != null) models)
  );
in
rec {
  inherit models ollamaApiBase;

  # Named llama.cpp services share one renderer and activation lifecycle.
  llamaCppProfiles = {
    llama-cpp = {
      description = "llama.cpp reranker";
      portKey = "llamaCpp";
      model = "qwen3-reranker-0.6b-q8_0.gguf";
      requiresCuda = false;
      dynamicUser = true;
      idleTimeout = "30s";
      readinessTimeout = 30;
      arguments = [
        "--ctx-size"
        "0"
        "--flash-attn"
        "on"
        "--n-gpu-layers"
        "0"
        "--reranking"
      ];
    };
    qwen38-vram = {
      description = "Qwen3.8 27B VRAM-resident llama.cpp server";
      portKey = "qwen38Vram";
      model = "Qwen3.8-27B-UD-IQ2_XXS.gguf";
      requiresCuda = true;
      dynamicUser = false;
      idleTimeout = "900s";
      readinessTimeout = 600;
      arguments = [
        "--n-gpu-layers"
        "999"
        "--ctx-size"
        "16384"
        "--batch-size"
        "64"
        "--ubatch-size"
        "64"
        "--parallel"
        "1"
        "--flash-attn"
        "on"
        "--cache-type-k"
        "q8_0"
        "--cache-type-v"
        "q8_0"
        "--no-mmproj"
        "--jinja"
      ];
    };
    muse-glimmer = {
      description = "Muse Glimmer 30B llama.cpp server";
      portKey = "museGlimmer";
      model = "Muse-Glimmer-30B-Abliterated-Q4_K_M.gguf";
      requiresCuda = true;
      dynamicUser = false;
      idleTimeout = "900s";
      readinessTimeout = 600;
      arguments = [
        "--n-gpu-layers"
        "auto"
        "--fit"
        "on"
        "--fit-target"
        "1536"
        "--ctx-size"
        "32768"
        "--parallel"
        "1"
        "--flash-attn"
        "on"
        "--no-mmproj"
        "--jinja"
        "--chat-template-kwargs"
        ''{"reasoning_strength":"medium"}''
        "--temp"
        "1.0"
        "--top-p"
        "0.95"
        "--top-k"
        "64"
      ];
    };
  };

  # modules/services/ollama.nix `loadModels` default: plain ordered tag list.
  ollamaLoadModels = map (m: m.ollamaTag) (lib.filter (m: m.ollamaTag != null) models);

  # modules/services/litellm.nix `settings.model_list`.
  litellmModelList =
    profiles:
    map (
      name:
      let
        m = byLitellmName.${name};
        # Keep routes available when a host omits a profile, but follow any
        # explicit portKey selection on the service it actually declares.
        profile = profiles.${m.llamaProfile} or llamaCppProfiles.${m.llamaProfile};
      in
      {
        model_name = name;
        litellm_params = {
          model = if m ? llamaProfile then "openai/${m.llamaProfile}" else "ollama_chat/${m.ollamaTag}";
          api_base =
            if m ? llamaProfile then
              "http://127.0.0.1:${toString ports.${profile.portKey}.public}/v1"
            else
              ollamaApiBase;
        }
        // lib.optionalAttrs (m ? litellmApiKey) {
          api_key = m.litellmApiKey;
        };
      }
    ) litellmOrder;

  # modules/services/open-webui.nix `RAG_EMBEDDING_MODEL`.
  ragEmbeddingOllamaTag = (lib.findFirst (m: m.role == "rag-embedding") null models).ollamaTag;

  # GGUF download metadata for /realm/library/model/gguf. llama.cpp profiles
  # above select active files. No fetch or verification job consumes this list.
  ggufSideloads = [
    {
      file = "Qwen3.8-27B-UD-IQ2_XXS.gguf";
      url = "https://huggingface.co/unsloth/Qwen3.8-27B-GGUF/resolve/main/Qwen3.8-27B-UD-IQ2_XXS.gguf";
      # Hardlinked from the ollama blob store (same bytes ollama pulled);
      # size from stat on disk.
      expectedBytes = 7266070528;
    }
    {
      file = "qwen3-reranker-0.6b-q8_0.gguf";
      url = "https://huggingface.co/dean2155/Qwen3-Reranker-0.6B-Q8_0-GGUF/resolve/main/qwen3-reranker-0.6b-q8_0.gguf";
      # Authoritative size from the HF tree API.
      expectedBytes = 639150304;
    }
    {
      # Higher-quality manual swap-in for the 0.6b default above. Not
      # currently on disk under /realm/library/model/gguf — re-populate
      # expectedBytes if it is re-sideloaded.
      file = "Qwen.Qwen3-Reranker-4B.Q4_K_M.gguf";
      url = "https://huggingface.co/DevQuasar/Qwen.Qwen3-Reranker-4B-GGUF/resolve/main/Qwen.Qwen3-Reranker-4B.Q4_K_M.gguf";
      expectedBytes = null; # populate from the completed download
    }
    {
      file = "muse-glimmer-30B-kquant-17gb.gguf";
      url = "https://huggingface.co/meta-models/Muse-Glimmer-30B-GGUF/resolve/main/muse-glimmer-30B-kquant-17gb.gguf";
      expectedBytes = 16756681056;
    }
    {
      file = "Muse-Glimmer-30B-Abliterated-Q4_K_M.gguf";
      url = "https://huggingface.co/Blackfrost-AI/Muse-Glimmer-30B-Abliterated-GGUF/resolve/main/Muse-Glimmer-30B-Abliterated-Q4_K_M.gguf";
      expectedBytes = 16935296896;
    }
  ];
}
