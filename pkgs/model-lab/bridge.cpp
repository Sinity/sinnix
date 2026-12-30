#include <cstdio>
#include <llama.h>
#include <ggml-backend.h>

// One model per worker. Keep the llama.cpp ABI (including structs returned
// by value) on the C++ side and pass only arrays and scalars to Python.
static llama_context *ctx;
static const llama_vocab *vocab;
extern "C" {
int load_weights(const char *file, int layers, int length) {
    llama_log_set([](ggml_log_level level, const char *msg, void *) {
        if (level == GGML_LOG_LEVEL_ERROR || level == GGML_LOG_LEVEL_WARN)
            std::fputs(msg, stderr);
    }, nullptr);
    ggml_backend_load_all_from_path(GGML_PATH);
    llama_backend_init();
    auto mp = llama_model_default_params();
    mp.n_gpu_layers = layers;
    auto model = llama_model_load_from_file(file, mp);
    if (!model) return -1;
    vocab = llama_model_get_vocab(model);
    auto cp = llama_context_default_params();
    cp.n_ctx = length;
    cp.n_batch = 256;
    cp.n_ubatch = 256;
    cp.n_threads = cp.n_threads_batch = 6;
    ctx = llama_init_from_model(model, cp);
    return ctx ? llama_vocab_n_tokens(vocab) : -1;
}
int encode_text(const char *s, int n, int *out, int size, int first) {
    return llama_tokenize(vocab, s, n, out, size, first, false);
}
int piece(int id, char *out, int size) {
    return llama_token_to_piece(vocab, id, out, size, 0, true);
}
int eog(int id) { return llama_vocab_is_eog(vocab, id); }
void reset_state() { llama_memory_clear(llama_get_memory(ctx), true); }
float *forward(int *ids, int count) {
    auto batch = llama_batch_get_one(ids, count);
    if (llama_decode(ctx, batch)) return nullptr;
    return llama_get_logits_ith(ctx, -1);
}
}
