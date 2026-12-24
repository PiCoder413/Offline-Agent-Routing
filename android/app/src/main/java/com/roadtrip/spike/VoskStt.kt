package com.roadtrip.spike

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.SystemClock
import org.json.JSONObject
import org.vosk.Model
import org.vosk.Recognizer
import org.vosk.android.RecognitionListener
import org.vosk.android.SpeechService

/**
 * Push-to-talk offline STT over Vosk small English.
 * Model assets live in assets/model-en-us and are copied to filesDir/model.
 */
class VoskStt(private val context: Context) {
    private var model: Model? = null
    private var speechService: SpeechService? = null

    @SuppressLint("MissingPermission")
    fun start(
        onPartial: (String) -> Unit,
        onFinal: (String) -> Unit,
        onError: (String) -> Unit,
    ): Long {
        val t0 = SystemClock.elapsedRealtime()
        val modelDir = AssetInstaller.ensureVoskModel(context)
            ?: throw IllegalStateException("Vosk model asset model-en-us not found")
        val m = model ?: Model(modelDir.absolutePath).also { model = it }
        val recognizer = Recognizer(m, 16000.0f)
        recognizer.setWords(true)

        val minBuf = AudioRecord.getMinBufferSize(
            16000,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        )
        val audio = AudioRecord(
            MediaRecorder.AudioSource.VOICE_RECOGNITION,
            16000,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
            maxOf(minBuf, 32000),
        )

        fun textOf(hypothesis: String?): String {
            if (hypothesis.isNullOrBlank()) return ""
            return try {
                JSONObject(hypothesis).optString("text", "").trim()
            } catch (e: Exception) {
                ""
            }
        }

        val listener = object : RecognitionListener {
            override fun onPartialResult(hypothesis: String?) {
                val t = textOf(hypothesis)
                if (t.isNotEmpty()) onPartial(t)
            }

            override fun onResult(hypothesis: String?) {
                // Partial result event; final comes through onFinalResult.
            }

            override fun onFinalResult(hypothesis: String?) {
                val t = textOf(hypothesis)
                cleanup()
                onFinal(t)
            }

            override fun onTimeout() {
                cleanup()
                onFinal("")
            }

            override fun onError(exception: Exception?) {
                val msg = exception?.message ?: "vosk error"
                cleanup()
                onError(msg)
            }
        }

        val svc = SpeechService(recognizer, 16000.0f, listener)
        speechService = svc
        svc.startListening(audio)
        return SystemClock.elapsedRealtime() - t0
    }

    fun stop() {
        try {
            speechService?.stop()
        } catch (e: Exception) {
            // ignore
        }
    }

    fun cancel() {
        try {
            speechService?.cancel()
        } catch (e: Exception) {
            // ignore
        }
        cleanup()
    }

    private fun cleanup() {
        try {
            speechService?.shutdown()
        } catch (e: Exception) {
            // ignore
        }
        speechService = null
    }

    fun shutdown() {
        cleanup()
        try {
            model?.close()
        } catch (e: Exception) {
            // ignore
        }
        model = null
    }
}
