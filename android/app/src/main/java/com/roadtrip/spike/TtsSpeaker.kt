package com.roadtrip.spike

import android.content.Context
import android.os.SystemClock
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import java.util.Locale

/**
 * Platform TextToSpeech wrapper. Prefers an installed en-US voice that is not
 * network-required; logs the chosen voice so offline behavior is verifiable.
 */
class TtsSpeaker(
    context: Context,
    private val log: (String) -> Unit,
) {
    private var tts: TextToSpeech? = null
    private var ready = false
    private var voiceName = "none"
    private var voiceOffline = false
    private var onStartCallback: (() -> Unit)? = null
    private var lastUtteranceId: String? = null

    init {
        try {
            tts = TextToSpeech(context.applicationContext) { status ->
                if (status != TextToSpeech.SUCCESS) {
                    log("TTS init failed status=$status")
                    return@TextToSpeech
                }
                val engine = tts ?: return@TextToSpeech
                val lang = engine.setLanguage(Locale.US)
                if (lang < TextToSpeech.LANG_AVAILABLE) {
                    log("TTS en-US not available (code=$lang)")
                    return@TextToSpeech
                }
                try {
                    val offline = engine.voices?.filter {
                        it.locale.language == "en" &&
                            it.locale.country == "US" &&
                            !it.isNetworkConnectionRequired
                    }
                    val chosen = offline?.maxByOrNull { it.quality }
                    if (chosen != null) {
                        engine.voice = chosen
                        voiceName = chosen.name
                        voiceOffline = true
                    } else {
                        voiceName = engine.defaultVoice?.name ?: "default"
                        voiceOffline = engine.defaultVoice?.isNetworkConnectionRequired == false
                    }
                } catch (e: Exception) {
                    log("TTS voice selection failed: ${e.message}")
                }
                engine.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
                    override fun onStart(utteranceId: String?) {
                        val cb = onStartCallback
                        onStartCallback = null
                        cb?.invoke()
                    }

                    override fun onDone(utteranceId: String?) {}

                    @Deprecated("Deprecated in Java")
                    override fun onError(utteranceId: String?) {
                        log("TTS error utterance=$utteranceId")
                    }
                })
                ready = true
                log("TTS ready voice=$voiceName offline=$voiceOffline")
            }
        } catch (e: Exception) {
            log("TTS init exception: ${e.message}")
        }
    }

    fun isReady(): Boolean = ready

    fun describe(): String = "voice=$voiceName offline=$voiceOffline"

    fun speak(text: String, onStart: (() -> Unit)? = null): Boolean {
        val engine = tts ?: return false
        if (!ready) return false
        onStartCallback = onStart
        lastUtteranceId = "turn-${SystemClock.elapsedRealtime()}"
        val params = android.os.Bundle()
        val result = engine.speak(text, TextToSpeech.QUEUE_FLUSH, params, lastUtteranceId)
        return result == TextToSpeech.SUCCESS
    }

    fun stop() {
        try {
            tts?.stop()
        } catch (e: Exception) {
            // ignore
        }
    }

    fun shutdown() {
        try {
            tts?.shutdown()
        } catch (e: Exception) {
            // ignore
        }
        tts = null
        ready = false
    }
}
