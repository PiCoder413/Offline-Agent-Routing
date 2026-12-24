// JNI shim for in-process llama.cpp inference (no localhost server).
//
// STATUS: written against the llama.cpp API at tag b13665, NOT YET COMPILED.
// If the NDK build fails on a signature, adjust here against the checked-out
// headers; the Kotlin side only relies on the JNI names below.

#include <jni.h>
#include <android/log.h>

#include <chrono>
#include <cstring>
#include <string>
#include <vector>

#include "llama.h"

#define LOG_TAG "RoadTripSpike"
#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, LOG_TAG, __VA_ARGS__)
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, LOG_TAG, __VA_ARGS__)

namespace {

struct Session {
    llama_model * model = nullptr;
    llama_context * ctx = nullptr;
    const llama_vocab * vocab = nullptr;
    std::string grammar;
};

std::string jstring_to_std(JNIEnv * env, jstring s) {
    if (s == nullptr) return std::string();
    const char * chars = env->GetStringUTFChars(s, nullptr);
    if (chars == nullptr) return std::string();
    std::string out(chars);
    env->ReleaseStringUTFChars(s, chars);
    return out;
}

jstring std_to_jstring(JNIEnv * env, const std::string & s) {
    return env->NewStringUTF(s.c_str());
}

}  // namespace

extern "C" JNIEXPORT jlong JNICALL
Java_com_roadtrip_spike_LlamaBridge_nativeInit(
    JNIEnv * env, jclass /*clazz*/,
    jstring model_path_j, jint n_threads, jint n_ctx, jstring grammar_j) {
    const std::string model_path = jstring_to_std(env, model_path_j);
    const std::string grammar = jstring_to_std(env, grammar_j);

    auto * session = new Session();
    session->grammar = grammar;

    llama_model_params mparams = llama_model_default_params();
    // CPU-only spike build (arm64-v8a).
    mparams.n_gpu_layers = 0;

    session->model = llama_model_load_from_file(model_path.c_str(), mparams);
    if (session->model == nullptr) {
        LOGE("llama_model_load_from_file failed: %s", model_path.c_str());
        delete session;
        return 0;
    }

    llama_context_params cparams = llama_context_default_params();
    cparams.n_ctx = static_cast<uint32_t>(n_ctx > 0 ? n_ctx : 1024);
    cparams.n_batch = 256;
    cparams.n_threads = n_threads > 0 ? n_threads : 4;
    cparams.n_threads_batch = cparams.n_threads;

    session->ctx = llama_init_from_model(session->model, cparams);
    if (session->ctx == nullptr) {
        LOGE("llama_init_from_model failed");
        llama_model_free(session->model);
        delete session;
        return 0;
    }

    session->vocab = llama_model_get_vocab(session->model);
    if (session->vocab == nullptr) {
        LOGE("llama_model_get_vocab returned null");
        llama_free(session->ctx);
        llama_model_free(session->model);
        delete session;
        return 0;
    }

    LOGI("model loaded: %s (threads=%d ctx=%d grammar=%s)",
         model_path.c_str(), static_cast<int>(cparams.n_threads),
         static_cast<int>(cparams.n_ctx), grammar.empty() ? "off" : "on");
    return reinterpret_cast<jlong>(session);
}

extern "C" JNIEXPORT jstring JNICALL
Java_com_roadtrip_spike_LlamaBridge_nativeGenerate(
    JNIEnv * env, jclass /*clazz*/,
    jlong handle, jstring prompt_j, jint max_tokens, jint timeout_ms) {
    auto * session = reinterpret_cast<Session *>(handle);
    if (session == nullptr || session->ctx == nullptr || session->vocab == nullptr) {
        return std_to_jstring(env, std::string());
    }

    const std::string prompt = jstring_to_std(env, prompt_j);
    const int n_max = max_tokens > 0 ? max_tokens : 80;

    // Tokenize prompt (add_special = true for chat template, parse_special = true).
    int n_tokens = -llama_tokenize(session->vocab, prompt.c_str(), prompt.size(),
                                   nullptr, 0, true, true);
    if (n_tokens <= 0) {
        LOGE("tokenize (count) failed");
        return std_to_jstring(env, std::string());
    }
    std::vector<llama_token> tokens(static_cast<size_t>(n_tokens));
    n_tokens = llama_tokenize(session->vocab, prompt.c_str(), prompt.size(),
                              tokens.data(), static_cast<int32_t>(tokens.size()),
                              true, true);
    if (n_tokens < 0) {
        LOGE("tokenize failed");
        return std_to_jstring(env, std::string());
    }

    // Reset context/KV cache for a fresh single turn (no chat history).
    llama_memory_clear(llama_get_memory(session->ctx), true);

    if (llama_decode(session->ctx, llama_batch_get_one(tokens.data(), n_tokens)) != 0) {
        LOGE("prompt decode failed");
        return std_to_jstring(env, std::string());
    }

    llama_sampler_chain_params sparams = llama_sampler_chain_default_params();
    llama_sampler_chain * chain = llama_sampler_chain_init(sparams);
    if (chain == nullptr) {
        return std_to_jstring(env, std::string());
    }
    if (!session->grammar.empty()) {
        // Grammar lock: output cannot leave the Query form shape.
        llama_sampler_chain_add(
            chain,
            llama_sampler_init_grammar(session->vocab, session->grammar.c_str(), "root"));
    }
    llama_sampler_chain_add(chain, llama_sampler_init_greedy());

    const auto start = std::chrono::steady_clock::now();
    std::string output;
    bool timed_out = false;
    int produced = 0;

    for (int i = 0; i < n_max; ++i) {
        if (timeout_ms > 0) {
            const auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(
                std::chrono::steady_clock::now() - start).count();
            if (elapsed > timeout_ms) {
                timed_out = true;
                break;
            }
        }

        const llama_token id = llama_sampler_sample(chain, session->ctx, -1);
        if (llama_vocab_is_eog(session->vocab, id)) {
            break;
        }
        char piece[256];
        const int n_piece = llama_token_to_piece(
            session->vocab, id, piece, sizeof(piece), 0, true);
        if (n_piece > 0) {
            output.append(piece, static_cast<size_t>(n_piece));
        }
        ++produced;

        if (llama_decode(session->ctx, llama_batch_get_one(&id, 1)) != 0) {
            LOGE("decode failed at token %d", i);
            break;
        }
    }

    llama_sampler_free(chain);

    const auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::steady_clock::now() - start).count();
    LOGI("generate: tokens=%d ms=%lld timeout=%d",
         produced, static_cast<long long>(elapsed), timed_out ? 1 : 0);
    if (timed_out) {
        // Treat a timed-out turn as a failed form on the Kotlin side.
        return std_to_jstring(env, std::string());
    }
    return std_to_jstring(env, output);
}

extern "C" JNIEXPORT void JNICALL
Java_com_roadtrip_spike_LlamaBridge_nativeFree(
    JNIEnv * /*env*/, jclass /*clazz*/, jlong handle) {
    auto * session = reinterpret_cast<Session *>(handle);
    if (session == nullptr) return;
    if (session->ctx != nullptr) llama_free(session->ctx);
    if (session->model != nullptr) llama_model_free(session->model);
    delete session;
}

extern "C" JNIEXPORT jstring JNICALL
Java_com_roadtrip_spike_LlamaBridge_nativeSystemInfo(
    JNIEnv * env, jclass /*clazz*/) {
    const char * info = llama_print_system_info();
    return std_to_jstring(env, info != nullptr ? std::string(info) : std::string("unknown"));
}
