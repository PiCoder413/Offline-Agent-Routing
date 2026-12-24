package com.roadtrip.spike

import android.content.Context
import android.os.SystemClock
import org.json.JSONObject
import java.io.File

/**
 * Local-only JSONL metrics. Written under the app-specific external files dir
 * (debug) so `adb pull /sdcard/Android/data/com.roadtrip.spike/files/metrics/events.jsonl`
 * works without any network or storage permission.
 */
class MetricsLogger(context: Context) {
    private val dir = File(context.getExternalFilesDir(null), "metrics").apply { mkdirs() }
    private val file = File(dir, "events.jsonl")

    @Synchronized
    fun event(name: String, fields: Map<String, Any?> = emptyMap()) {
        val obj = JSONObject()
        obj.put("ts_ms", System.currentTimeMillis())
        obj.put("uptime_ms", SystemClock.elapsedRealtime())
        obj.put("event", name)
        for ((k, v) in fields) {
            obj.put(k, v ?: JSONObject.NULL)
        }
        file.appendText(obj.toString() + "\n")
    }

    fun path(): String = file.absolutePath
}
