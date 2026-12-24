package com.roadtrip.spike

/**
 * In-process llama.cpp wrapper. Native implementation is in
 * app/src/main/cpp/llama_jni.cpp and links libllama from the pinned llama.cpp
 * checkout (tag b13665). Not yet compiled against the NDK.
 *
 * No localhost server is used, so the app needs no INTERNET permission.
 */
class LlamaBridge {
    private var handle: Long = 0L

    @Synchronized
    fun load(modelPath: String, threads: Int, ctxSize: Int, grammar: String): Boolean {
        if (handle != 0L) {
            nativeFree(handle)
            handle = 0L
        }
        handle = nativeInit(modelPath, threads, ctxSize, grammar)
        return handle != 0L
    }

    @Synchronized
    fun isLoaded(): Boolean = handle != 0L

    @Synchronized
    fun generate(prompt: String, maxTokens: Int, timeoutMs: Int): String {
        if (handle == 0L) return ""
        return nativeGenerate(handle, prompt, maxTokens, timeoutMs)
    }

    @Synchronized
    fun free() {
        if (handle != 0L) {
            nativeFree(handle)
            handle = 0L
        }
    }

    companion object {
        init {
            System.loadLibrary("roadtrip_llama_jni")
        }

        @JvmStatic
        private external fun nativeInit(modelPath: String, threads: Int, ctxSize: Int, grammar: String): Long

        @JvmStatic
        private external fun nativeGenerate(handle: Long, prompt: String, maxTokens: Int, timeoutMs: Int): String

        @JvmStatic
        private external fun nativeFree(handle: Long)

        @JvmStatic
        external fun nativeSystemInfo(): String
    }
}
