package com.roadtrip.spike

import org.json.JSONObject

/**
 * Boundary to the deterministic planner/verifier.
 *
 * Track F supplies the real implementation (Kotlin port or embedded runtime);
 * this spike only ships [StubPlanner], which never routes, never computes
 * detours, and marks every result simulated.
 */
interface PlannerBridge {
    /** PlanRequest JSON -> PlanResult JSON. */
    fun execute(requestJson: String): String
}

class StubPlanner : PlannerBridge {
    override fun execute(requestJson: String): String {
        val req = JSONObject(requestJson)
        val query = req.optJSONObject("query") ?: JSONObject()
        val op = query.optString("op", "clarify")
        val category = if (query.has("category") && !query.isNull("category")) query.optString("category") else null
        val result = JSONObject()
        result.put("ok", op != "clarify")
        result.put("op", op)
        result.put("simulated", true)
        result.put("infeasible_reason", if (op == "clarify") "clarify" else JSONObject.NULL)
        result.put(
            "message",
            if (op == "clarify") "Need more detail." else "Simulated plan for $op" + (category?.let { " ($it)" } ?: "")
        )
        result.put("selected", JSONObject.NULL)
        result.put("notes", "StubPlanner: deterministic planner not on device yet (Track F)")
        return result.toString()
    }
}
