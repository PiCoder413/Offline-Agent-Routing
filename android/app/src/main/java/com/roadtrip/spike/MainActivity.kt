package com.roadtrip.spike

import android.Manifest
import android.app.Activity
import android.content.pm.PackageManager
import android.os.Bundle
import android.os.SystemClock
import android.view.MotionEvent
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import java.io.File
import java.util.concurrent.Executors

/**
 * Minimal single-Activity spike UI (plain framework views, no AndroidX).
 * Every plan shown here is simulated by StubPlanner until Track F lands.
 */
class MainActivity : Activity() {
    private lateinit var metrics: MetricsLogger
    private lateinit var tts: TtsSpeaker
    private lateinit var loop: VoiceLoopController
    private lateinit var vosk: VoskStt
    private lateinit var statusView: TextView
    private lateinit var logView: TextView
    private lateinit var input: EditText
    private val worker = Executors.newSingleThreadExecutor()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        metrics = MetricsLogger(this)
        tts = TtsSpeaker(this) { msg -> appendLog(msg) }
        loop = VoiceLoopController(this, metrics, tts) { msg -> appendLog(msg) }
        vosk = VoskStt(this)

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(32, 32, 32, 32)
        }
        statusView = TextView(this).apply { text = "assets: pending" }
        input = EditText(this).apply { hint = "Type a request, e.g. find gas" }
        val askButton = Button(this).apply { text = "Ask (text)" }
        val talkButton = Button(this).apply { text = "Hold to talk (Vosk)" }
        val loadButton = Button(this).apply { text = "Load LLM" }
        val probeButton = Button(this).apply { text = "LLM probe (8 prompts)" }
        logView = TextView(this).apply { textSize = 12f }
        val scroll = ScrollView(this).apply { addView(logView) }

        root.addView(statusView)
        root.addView(input)
        root.addView(askButton)
        root.addView(talkButton)
        root.addView(loadButton)
        root.addView(probeButton)
        root.addView(scroll, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))
        setContentView(root)

        askButton.setOnClickListener {
            val text = input.text.toString()
            if (text.isNotBlank()) {
                worker.execute {
                    val reply = loop.handleText(text, "text")
                    runOnUiThread { appendLog("reply: $reply") }
                }
            }
        }

        loadButton.setOnClickListener {
            worker.execute { loadModelBlocking() }
        }

        probeButton.setOnClickListener {
            worker.execute {
                loop.setForceLlm(true)
                for (prompt in PROBE_PROMPTS) {
                    val t0 = SystemClock.elapsedRealtime()
                    val reply = loop.handleText(prompt, "probe")
                    runOnUiThread {
                        appendLog("probe(${SystemClock.elapsedRealtime() - t0} ms): $reply")
                    }
                }
                loop.setForceLlm(false)
            }
        }

        talkButton.setOnTouchListener { _, event ->
            when (event.action) {
                MotionEvent.ACTION_DOWN -> {
                    if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) !=
                        PackageManager.PERMISSION_GRANTED
                    ) {
                        requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQ_AUDIO)
                    } else {
                        startListening()
                    }
                    true
                }
                MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                    vosk.stop()
                    true
                }
                else -> false
            }
        }

        worker.execute {
            prepareAssetsBlocking()
            runOnUiThread { appendLog("metrics: ${metrics.path()}") }
        }
        metrics.event(
            "app_start",
            mapOf(
                "sdk" to android.os.Build.VERSION.SDK_INT,
                "device" to "${android.os.Build.MANUFACTURER} ${android.os.Build.MODEL}",
                "tts" to tts.describe(),
            ),
        )
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQ_AUDIO &&
            grantResults.isNotEmpty() &&
            grantResults[0] == PackageManager.PERMISSION_GRANTED
        ) {
            startListening()
        } else {
            appendLog("microphone permission denied")
        }
    }

    private fun prepareAssetsBlocking() {
        val pack = AssetInstaller.ensureFile(this, "routepack_i5.sqlite", "routepack_i5.sqlite")
        val pois = AssetInstaller.ensureFile(this, "pois.sqlite", "pois.sqlite")
        val summary = StringBuilder()
        summary.append("routepack=").append(pack?.length() ?: "missing")
        summary.append(" pois=").append(pois?.length() ?: "missing")
        if (pack != null) {
            try {
                val db = android.database.sqlite.SQLiteDatabase.openDatabase(
                    pack.absolutePath,
                    null,
                    android.database.sqlite.SQLiteDatabase.OPEN_READONLY,
                )
                val cur = db.rawQuery("SELECT count(*) FROM places", null)
                cur.moveToFirst()
                val nPlaces = cur.getInt(0)
                cur.close()
                var rtree = "unknown"
                try {
                    val c2 = db.rawQuery("SELECT count(*) FROM places_rtree", null)
                    c2.moveToFirst()
                    rtree = c2.getInt(0).toString()
                    c2.close()
                } catch (e: Exception) {
                    rtree = "missing(${e.message})"
                }
                db.close()
                summary.append(" places=").append(nPlaces).append(" rtree=").append(rtree)
                metrics.event(
                    "assets",
                    mapOf(
                        "pack_bytes" to pack.length(),
                        "places" to nPlaces,
                        "rtree" to rtree,
                        "pack_id_expected" to "i5-santa-nella-to-tejon-pass",
                    ),
                )
            } catch (e: Exception) {
                summary.append(" sqlite_error=").append(e.message)
                metrics.event("assets_error", mapOf("error" to e.message))
            }
        }
        runOnUiThread { statusView.text = summary.toString() }
    }

    private fun loadModelBlocking() {
        val externalModels = File(getExternalFilesDir(null), "models")
        val bundled = AssetInstaller.ensureFile(
            this,
            "models/qwen2.5-0.5b-instruct-q4_k_m.gguf",
            "models/qwen2.5-0.5b-instruct-q4_k_m.gguf",
        )
        val candidates = listOf(
            File(externalModels, "qwen2.5-0.5b-instruct-q4_k_m.gguf"),
            File(externalModels, "Qwen3-0.6B-Q4_K_M.gguf"),
            bundled,
        )
        val model = candidates.firstOrNull { it != null && it.exists() && it.length() > 0 }
        if (model == null) {
            appendLog("No GGUF found. Push one to ${externalModels.absolutePath}")
            return
        }
        loop.setNoThink(model.name.startsWith("Qwen3"))
        val ok = loop.loadModel(model.absolutePath)
        runOnUiThread {
            appendLog("LLM loaded=$ok model=${model.name} grammar=${loop.grammarEnabled()}")
        }
    }

    private fun startListening() {
        worker.execute {
            try {
                val t0 = SystemClock.elapsedRealtime()
                vosk.start(
                    onPartial = { partial -> runOnUiThread { input.setText(partial) } },
                    onFinal = { text ->
                        runOnUiThread {
                            input.setText(text)
                            appendLog("stt: '$text'")
                        }
                        if (text.isNotBlank()) {
                            worker.execute {
                                val reply = loop.handleText(text, "voice")
                                runOnUiThread { appendLog("reply: $reply") }
                            }
                        }
                    },
                    onError = { err -> runOnUiThread { appendLog("stt error: $err") } },
                )
                metrics.event("stt_start", mapOf("ms" to (SystemClock.elapsedRealtime() - t0)))
            } catch (e: Exception) {
                runOnUiThread { appendLog("stt start failed: ${e.message}") }
            }
        }
    }

    private fun appendLog(message: String) {
        runOnUiThread { logView.append("$message\n") }
    }

    override fun onDestroy() {
        super.onDestroy()
        try {
            vosk.shutdown()
        } catch (e: Exception) {
            // ignore
        }
        loop.release()
        tts.shutdown()
        worker.shutdownNow()
    }

    companion object {
        private const val REQ_AUDIO = 1001
        private val PROBE_PROMPTS = listOf(
            "Find a gas station ahead.",
            "We need lunch, preferably vegetarian.",
            "Find somewhere to eat within 5 minutes off the highway.",
            "We don't need a restroom, just gas.",
            "Find coffee and then a restroom.",
            "Find an EV fast charger in the next 30 minutes.",
            "Find a staffed rest area ahead.",
            "Replace our next stop with a cafe.",
        )
    }
}
