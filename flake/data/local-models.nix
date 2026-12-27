# Local models. An artifact is exact bytes, a profile is an artifact with the
# runtime and settings that affect its output, and a role is what a job asks
# for. `sinnix ai resolve ROLE` turns a role into one profile and its identity.
# Ollama pulls, LiteLLM routes, Open WebUI, aichat and the llama.cpp services
# render from the same values. Nothing here downloads during an analysis job.
{ lib, ports }:
let
  ollamaApiBase = "http://127.0.0.1:${toString ports.ollama.public}";

  # `digest` is Ollama's manifest digest for an Ollama tag and the file's
  # SHA-256 otherwise. A tag or a `main` URL can move; a digest cannot.
  # `url` names the exact revision that still serves these bytes.
  hf =
    repo: revision: file:
    "https://huggingface.co/${repo}/resolve/${revision}/${file}";
  artifacts = {
    qwenVision8 = {
      store = "ollama";
      tag = "huihui_ai/qwen3-vl-abliterated:8b-instruct";
      digest = "18557be14bfb06dca46dbaa0fa886794fda8dfea7342021167b46de2780b6d10";
      bytes = 6140410718;
      license = "apache-2.0";
    };
    gemmaChat12 = {
      store = "ollama";
      tag = "huihui_ai/gemma-4-abliterated:12b";
      digest = "526eca3f97570d4ad7fea7ca1d91d2b85f9ad5014e4b0f6cc10d22621f2e70d5";
      bytes = 7556507919;
      license = "apache-2.0";
    };
    qwenEmbedding = {
      store = "ollama";
      tag = "qwen3-embedding:0.6b";
      digest = "ac6da0dfba84a81fdbfbaf330198c33cd77c4cdfc53e8bc50eb581914a15621d";
      bytes = 639150858;
      license = "apache-2.0";
    };
    # The same weights as qwenEmbedding's model layer, for the CPU service.
    qwenEmbeddingGguf = {
      store = "gguf";
      file = "Qwen3-Embedding-0.6B-Q8_0.gguf";
      digest = "06507c7b42688469c4e7298b0a1e16deff06caf291cf0a5b278c308249c3e439";
      bytes = 639150592;
      license = "apache-2.0";
      url =
        hf "Qwen/Qwen3-Embedding-0.6B-GGUF" "370f27d7550e0def9b39c1f16d3fbaa13aa67728"
          "Qwen3-Embedding-0.6B-Q8_0.gguf";
    };
    qwenReranker = {
      store = "gguf";
      file = "qwen3-reranker-0.6b-q8_0.gguf";
      digest = "6cccbfc9856bfdbbf9c2ab2cb7bd93e72fe603b21b951ae86784151e410f077a";
      bytes = 639150304;
      license = "apache-2.0";
      url =
        hf "dean2155/Qwen3-Reranker-0.6B-Q8_0-GGUF" "02978cf14cb674789c5b2074d1c42df983962e56"
          "qwen3-reranker-0.6b-q8_0.gguf";
    };
    # Kept for comparison and batch use on the GPU. No service loads it.
    qwenReranker4 = {
      store = "gguf";
      file = "Qwen.Qwen3-Reranker-4B.Q4_K_M.gguf";
      digest = "a100990620d27660e54ecb10c84a2f79f14a8aaf1ef70034de241f81ae90af88";
      bytes = 2496713696;
      license = "apache-2.0";
      url =
        hf "DevQuasar/Qwen.Qwen3-Reranker-4B-GGUF" "52eee7c57657cfdd74ccada4ecfbb8efd71494be"
          "Qwen.Qwen3-Reranker-4B.Q4_K_M.gguf";
    };
    qwen38 = {
      store = "gguf";
      file = "Qwen3.8-27B-UD-IQ2_XXS.gguf";
      digest = "e792d8fb3142fe6d9171876d6da0f71f05a71028718debc72dbec93ff645e67d";
      bytes = 7266070528;
      license = "apache-2.0";
      # The repository's main branch now serves a different quantization
      # under this name.
      url =
        hf "unsloth/Qwen3.8-27B-GGUF" "4ca720788d1e01f1bff70c033e0d0028fd02e502"
          "Qwen3.8-27B-UD-IQ2_XXS.gguf";
    };
    glimmer = {
      store = "gguf";
      file = "Muse-Glimmer-30B-Abliterated-Q4_K_M.gguf";
      digest = "1316a7e2b90c362a820a906867bb60941511906361827314817a8e83c33d179e";
      bytes = 16935296896;
      license = "apache-2.0";
      url =
        hf "Zapdev-Labs/Muse-Glimmer-30B-Abliterated-GGUF" "a1dde4488953fe4478515c2af24369be0fb26454"
          "Muse-Glimmer-30B-Abliterated-Q4_K_M.gguf";
    };
  };

  profiles = {
    frameReader = {
      artifact = "qwenVision8";
      service = "ollama";
      transport = "openai-chat";
      inputs = [
        "image"
        "text"
      ];
      settings = {
        context = 4096;
        imagesPerRequest = 2;
      };
    };
    chat = {
      artifact = "gemmaChat12";
      service = "ollama";
      transport = "openai-chat";
      inputs = [
        "image"
        "text"
      ];
      settings = { };
    };
    embedBulk = {
      artifact = "qwenEmbedding";
      service = "ollama";
      transport = "ollama-embed";
      inputs = [ "text" ];
      settings = {
        dimensions = 1024;
        pooling = "last";
      };
    };
    # Against embedBulk on 34 bilingual texts: minimum cosine 0.9991, same
    # first hit for 10 of 10 queries, same ordered top five for 8 of 10.
    # Median query 176 ms, but long documents take seconds each.
    embedQuery = {
      artifact = "qwenEmbeddingGguf";
      service = "llama-embed";
      transport = "openai-embeddings";
      inputs = [ "text" ];
      settings = {
        dimensions = 1024;
        pooling = "last";
      };
    };
    rerank = {
      artifact = "qwenReranker";
      service = "llama-cpp";
      # The weights answer yes or no and have no scoring layer.
      transport = "qwen3-yes-no";
      inputs = [ "text" ];
      settings = { };
    };
    longform = {
      artifact = "glimmer";
      service = "muse-glimmer";
      transport = "openai-chat";
      inputs = [ "text" ];
      settings.context = 32768;
    };
    reasoning = {
      artifact = "qwen38";
      service = "qwen38-vram";
      transport = "openai-chat";
      inputs = [ "text" ];
      settings.context = 16384;
    };
  };

  roles = {
    "chat.local" = "chat";
    "chat.longform" = "longform";
    "chat.reasoning" = "reasoning";
    "text.embed" = "embedBulk";
    "text.embed.query" = "embedQuery";
    "text.rerank" = "rerank";
    "vision.frames" = "frameReader";
  };

  # Ollama pull order. A null litellmName keeps a model out of the chat
  # gateway; embedding consumers use Ollama directly.
  models = [
    {
      ollamaTag = artifacts.gemmaChat12.tag;
      litellmName = "local-chat";
      role = "uncensored-chat";
      notes = ''
        Gemma 4 12B abliterated, dense and VRAM-resident, for text chat.
      '';
    }
    {
      ollamaTag = artifacts.qwenEmbedding.tag;
      litellmName = null;
      role = "rag-embedding";
      notes = ''
        Open WebUI document embeddings. Changing the embedding model
        requires re-embedding existing collections.
      '';
    }
    {
      ollamaTag = null;
      litellmName = "local-qwen38-vram";
      role = "general-flagship-vram";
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
      ollamaTag = artifacts.qwenVision8.tag;
      litellmName = "local-qwen3-vl-abliterated-8b";
      role = "uncensored-vlm";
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
  inherit
    artifacts
    models
    ollamaApiBase
    profiles
    roles
    ;

  # Named llama.cpp services share one renderer and activation lifecycle.
  llamaCppProfiles = {
    llama-cpp = {
      description = "llama.cpp reranker";
      portKey = "llamaCpp";
      model = artifacts.qwenReranker.file;
      requiresCuda = false;
      dynamicUser = true;
      idleTimeout = "30s";
      readinessTimeout = 30;
      arguments = [
        # One passage at a time. The full 40960 tokens would reserve over 4 GiB.
        "--ctx-size"
        "8192"
        "--parallel"
        "1"
        # llama.cpp keeps up to 8 GiB of old prompts in RAM by default. Every
        # passage is a new prompt, so that would only grow.
        "--cache-ram"
        "0"
        "--flash-attn"
        "on"
        "--n-gpu-layers"
        "0"
      ];
    };
    # Answers small embedding requests without the GPU, so a query during a
    # batch neither waits for nor displaces it.
    llama-embed = {
      description = "llama.cpp CPU text embeddings";
      portKey = "llamaEmbed";
      model = artifacts.qwenEmbeddingGguf.file;
      requiresCuda = false;
      dynamicUser = true;
      idleTimeout = "120s";
      readinessTimeout = 60;
      arguments = [
        "--embeddings"
        "--pooling"
        "last"
        "--ctx-size"
        "8192"
        "--batch-size"
        "8192"
        "--ubatch-size"
        "8192"
        "--parallel"
        "1"
        "--threads"
        "6"
        "--n-gpu-layers"
        "0"
      ];
    };
    qwen38-vram = {
      description = "Qwen3.8 27B VRAM-resident llama.cpp server";
      portKey = "qwen38Vram";
      model = artifacts.qwen38.file;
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
      model = artifacts.glimmer.file;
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
}
