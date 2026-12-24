package com.roadtrip.spike

import android.content.Context
import android.os.SystemClock
import org.json.JSONObject
import java.io.File

/**
 * App-driven turn loop (see docs/LOOP_ARCHITECTURE.md):
 * text -> rule-first stub -> tiny LLM form (GBNF, 1 retry, bounded) ->
 * validator -> PlannerBridge (simulated in this spike) -> templated reply -> TTS.
 *
 * NOTE: the rule parser and planner here are placeholders for the spike; they
 * are labelled as such in metrics and UI. They do not compute routes or ETAs.
 */
class VoiceLoopController(
    private val context: Context,
    private val metrics: MetricsLogger,
    private val tts: TtsSpeaker,
    private val log: (String) -> Unit,
) {
    private val llama = LlamaBridge()
    private val planner: PlannerBridge = StubPlanner()
    private var grammar: String = ""
    private var modelName: String = "none"
    private var forceLlm: Boolean = false
    private var noThink: Boolean = false
    private var modelLoaded: Boolean = false

    private val allowedOps = setOf(
        "find_stop", "find_sequence", "replace_stop", "remove_stop",
        "reorder_stops", "set_preference", "clarify",
    )
    private val allowedCategories = setOf(
        "fuel", "food", "restaurant", "fast_food", "cafe", "convenience",
        "charging", "restroom", "rest_area", "water", "parking",
    )
    private val forbiddenFields = setOf(
        "detour_min", "eta", "route", "apply", "itinerary", "speed",
        "distance_km", "time_s", "coords", "lat", "lon",
    )

    init {
        grammar = try {
            if (AssetInstaller.hasAsset(context, "query.gbnf")) {
                context.assets.open("query.gbnf").bufferedReader().use { it.readText() }
            } else ""
        } catch (e: Exception) {
            ""
        }
        if (grammar.isNotBlank()) {
            // Store a copy for the JNI grammar sampler (read on load).
            File(context.filesDir, "query.gbnf").writeText(grammar)
        }
    }

    fun setForceLlm(value: Boolean) { forceLlm = value }
    fun setNoThink(value: Boolean) { noThink = value }
    fun isModelLoaded(): Boolean = modelLoaded
    fun grammarEnabled(): Boolean = grammar.isNotBlank()

    fun loadModel(modelPath: String, threads: Int = 4, ctxSize: Int = 1024): Boolean {
        val t0 = SystemClock.elapsedRealtime()
        log("loading model $modelPath (grammar=${grammar.isNotBlank()})")
        val ok = try {
            llama.load(modelPath, threads, ctxSize, grammar)
        } catch (e: Throwable) {
            log("native load failed: ${e.message}")
            false
        }
        val ms = SystemClock.elapsedRealtime() - t0
        modelLoaded = ok
        modelName = File(modelPath).name
        metrics.event(
            "model_load",
            mapOf(
                "ok" to ok, "ms" to ms, "model" to modelName,
                "threads" to threads, "ctx" to ctxSize,
                "grammar_enabled" to grammar.isNotBlank(),
            ),
        )
        log("model load ok=$ok ms=$ms")
        return ok
    }

    /** Minimal rule-first placeholder for the spike (keyword-only, marked stub). */
    private fun simpleRuleStub(text: String): JSONObject? {
        val t = text.lowercase()
        val category = when {
            Regex("\\b(gas|fuel|fill up|petrol)\\b").containsMatchIn(t) -> "fuel"
            Regex("\\b(restroom|bathroom|toilet|washroom)\\b").containsMatchIn(t) -> "restroom"
            Regex("\\b(coffee|cafe|espresso)\\b").containsMatchIn(t) -> "cafe"
            Regex("\\b(charge|charger|charging)\\b").containsMatchIn(t) -> "charging"
            Regex("\\b(eat|food|lunch|dinner|breakfast|hungry|restaurant)\\b").containsMatchIn(t) -> "food"
            Regex("\\b(snack|store|mini-mart|convenience)\\b").containsMatchIn(t) -> "convenience"
            Regex("\\b(water|drinking fountain)\\b").containsMatchIn(t) -> "water"
            Regex("\\b(parking|park)\\b").containsMatchIn(t) -> "parking"
            else -> null
        } ?: return null
        val q = JSONObject()
        q.put("op", "find_stop")
        q.put("category", category)
        return q
    }

    private fun buildPrompt(utterance: String, previousError: String? = null): String {
        val system = buildString {
            append("You turn ONE driver request into ONE compact JSON form. ")
            append("Allowed ops: find_stop, find_sequence, replace_stop, remove_stop, reorder_stops, set_preference, clarify. ")
            append("Allowed categories: fuel, food, cafe, convenience, charging, restroom, rest_area, water, parking. ")
            append("Output JSON only, max 80 tokens. Never output detour_min, eta, route, apply, or itinerary. ")
            if (noThink) append("/no_think ")
        }
        val user = buildString {
            append(utterance)
            if (previousError != null) append("\nPrevious reply was rejected: $previousError. Fix it.")
            if (noThink) append(" /no_think")
        }
        return "<|im_start|>system\n$system<|im_end|>\n" +
            "<|im_start|>user\n$user<|im_end|>\n" +
            "<|im_start|>assistant\n"
    }

    /** Strict-ish validation for the spike; mirrors tool_schema whitelist intent. */
    private fun validateForm(raw: String): Pair<JSONObject?, String?> {
        val text = raw.trim()
        if (text.isEmpty()) return Pair(null, "empty output")
        val obj = try {
            JSONObject(text)
        } catch (e: Exception) {
            return Pair(null, "not valid JSON")
        }
        for (key in obj.keys()) {
            if (key in forbiddenFields) return Pair(null, "forbidden field: $key")
        }
        val op = obj.optString("op", "")
        if (op !in allowedOps) return Pair(null, "unknown op: '$op'")
        if (obj.has("category") && !obj.isNull("category")) {
            val cat = obj.optString("category", "")
            if (cat !in allowedCategories) return Pair(null, "unknown category: '$cat'")
        }
        return Pair(obj, null)
    }

    fun handleText(text: String, source: String, sttMs: Long = -1): String {
        val tTurn = SystemClock.elapsedRealtime()
        val clean = text.trim()
        if (clean.isEmpty()) {
            val reply = "Please repeat that."
            metrics.event("turn", mapOf("source" to source, "empty" to true, "reply" to reply))
            tts.speak(reply)
            return reply
        }

        val tParse0 = SystemClock.elapsedRealtime()
        var form: JSONObject? = if (forceLlm) null else simpleRuleStub(clean)
        var parserUsed = if (form != null) "simple_rule_stub" else "none"
        var llmMs = -1L
        var fallbackUsed = false
        var retries = 0

        if (form == null && llama.isLoaded()) {
            var previousError: String? = null
            for (attempt in 0..1) {
                val t0 = SystemClock.elapsedRealtime()
                val raw = llama.generate(buildPrompt(clean, previousError), 80, 2000)
                llmMs = SystemClock.elapsedRealtime() - t0
                val (valid, error) = validateForm(raw)
                metrics.event(
                    "llm_call",
                    mapOf(
                        "source" to source, "attempt" to attempt, "ms" to llmMs,
                        "raw" to raw.take(400), "valid" to (valid != null),
                        "error" to error, "model" to modelName,
                    ),
                )
                if (valid != null) {
                    form = valid
                    parserUsed = "llm"
                    break
                }
                previousError = error
                if (attempt == 0) retries = 1
            }
        }

        if (form == null) {
            val ruleForm = simpleRuleStub(clean)
            if (ruleForm != null) {
                form = ruleForm
                parserUsed = "simple_rule_stub_fallback"
                fallbackUsed = true
            }
        }

        if (form == null) {
            form = JSONObject().put("op", "clarify").put("clarify_reason", "could not parse request")
            parserUsed = "clarify_fallback"
            fallbackUsed = true
        }
        if (form.optString("op") == "clarify" && form.isNull("clarify_reason")) {
            form.put("clarify_reason", "incomplete request")
        }
        val parseMs = SystemClock.elapsedRealtime() - tParse0

        val tPlan0 = SystemClock.elapsedRealtime()
        val request = JSONObject()
        request.put("schema_version", 1)
        request.put("utterance", clean)
        request.put("query", form)
        val planRaw = planner.execute(request.toString())
        val planMs = SystemClock.elapsedRealtime() - tPlan0

        val plan = try { JSONObject(planRaw) } catch (e: Exception) { JSONObject() }
        val simulated = plan.optBoolean("simulated", true)
        val message = plan.optString("message", "No result.")
        val reply = (if (simulated) "[SIMULATED PLAN] " else "") + message

        val tTts0 = SystemClock.elapsedRealtime()
        var ttsStartMs = -1L
        tts.speak(reply) { ttsStartMs = SystemClock.elapsedRealtime() - tTts0 }

        val totalMs = SystemClock.elapsedRealtime() - tTurn
        metrics.event(
            "turn",
            mapOf(
                "source" to source,
                "utterance" to clean,
                "parser" to parserUsed,
                "op" to form.optString("op", ""),
                "category" to form.optString("category", ""),
                "retries" to retries,
                "fallback_used" to fallbackUsed,
                "llm_ms" to llmMs,
                "parse_ms" to parseMs,
                "plan_ms" to planMs,
                "stt_ms" to sttMs,
                "time_to_reply_ms" to totalMs,
                "simulated_plan" to simulated,
                "reply" to reply,
                "grammar_enabled" to grammar.isNotBlank(),
                "model" to modelName,
            ),
        )
        return reply
    }

    fun release() {
        llama.free()
    }
}
