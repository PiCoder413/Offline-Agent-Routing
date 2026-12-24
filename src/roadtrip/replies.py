"""Deterministic spoken-reply templates for the app-driven conversation loop.

Replies are derived *only* from a :class:`~roadtrip.models.PlanResult`, the
structured trip notebook and loop-owned slot state.  Model output is never
echoed into a spoken reply.  Every template id used by the Milestone C loop
scenario bed lives in :data:`TEMPLATE_IDS`.
"""

from __future__ import annotations

from typing import Any

# Frozen template identifiers (contract with docs/LOOP_SCENARIO_NOTES.md).
TEMPLATE_IDS: tuple[str, ...] = (
    "clarify_detour",
    "clarify_category",
    "clarify_limit",
    "repeat_request",
    "applied_stop",
    "applied_alternative",
    "options_summary",
    "cancelled",
    "preference_saved",
    "skipped_passed_stop",
    "out_of_coverage_expanded_pack",
    "queue_verified_summary",
    "fallback_rule_result",
    # Additional deterministic outcomes (all derived from PlanResult/notebook).
    "applied_sequence",
    "applied_replace",
    "applied_remove",
    "applied_reorder",
    "plan_failed",
)


def _candidate_bits(cand: Any, *, index: int | None = None) -> str:
    """One-line description of a selected/alternative candidate from planner output."""
    poi = getattr(cand, "poi", cand)
    name = getattr(poi, "name", "an option")
    detour = getattr(cand, "detour_min", None)
    exit_ref = getattr(poi, "exit_ref", None)
    bits = [name]
    if exit_ref:
        bits.append(f"exit {exit_ref}")
    if detour is not None:
        bits.append(f"+{detour:.1f} min detour")
    if index is not None:
        return f"{index}. " + ", ".join(bits)
    return ", ".join(bits)


def _plan_tail(plan: Any) -> str:
    eta = None
    verification = getattr(plan, "verification", None)
    if verification is not None and getattr(verification, "arrival_clock", None):
        eta = verification.arrival_clock
    return f" New ETA {eta}." if eta else ""


def _render_clarify_detour(plan: Any, notebook: Any, extra: dict) -> str:
    return (
        "How far off the highway is okay — highway stops only, or are you fine "
        "with a short detour?"
    )


def _render_clarify_category(plan: Any, notebook: Any, extra: dict) -> str:
    return (
        "What kind of stop do you need — gas, food, coffee, a restroom, or "
        "something else?"
    )


def _render_clarify_limit(plan: Any, notebook: Any, extra: dict) -> str:
    rounds = extra.get("max_clarification_rounds", 3)
    return (
        f"I still couldn't tell what you need after {rounds} tries, so I've "
        "stopped that request. Your trip is unchanged. Please say it again "
        "when you're ready."
    )


def _render_repeat_request(plan: Any, notebook: Any, extra: dict) -> str:
    return "Sorry, I didn't hear a request. Please say that again."


def _render_applied_stop(plan: Any, notebook: Any, extra: dict) -> str:
    if getattr(plan, "selected", None):
        cand = plan.selected[0]
        bits = [f"Added {cand.poi.name}"]
        if cand.poi.exit_ref:
            bits.append(f"exit {cand.poi.exit_ref}")
        if cand.detour_min is not None:
            bits.append(f"+{cand.detour_min:.1f} min detour")
        if getattr(cand, "arrival_clock", None):
            bits.append(f"arrive {cand.arrival_clock}")
        text = ", ".join(bits) + "."
        notes = []
        if "vegetarian_likely_unverified" in (cand.flags or []):
            notes.append("vegetarian option is unverified")
        if "hours_missing" in (cand.flags or []) or "hours_unparsed" in (cand.flags or []):
            notes.append("hours are unverified")
        if notes:
            text += " Note: " + " and ".join(notes) + "."
        return text + _plan_tail(plan)
    return "Added the stop." + _plan_tail(plan)


def _render_applied_alternative(plan: Any, notebook: Any, extra: dict) -> str:
    if getattr(plan, "selected", None):
        return f"Switched to {_candidate_bits(plan.selected[0])}." + _plan_tail(plan)
    return "Switched to that option." + _plan_tail(plan)


def _render_options_summary(plan: Any, notebook: Any, extra: dict) -> str:
    selected = list(getattr(plan, "selected", []) or [])
    alternatives = list(getattr(plan, "alternatives", []) or [])
    options = selected + alternatives
    if len(options) <= 1:
        return _render_applied_stop(plan, notebook, extra)
    parts = [_candidate_bits(c, index=i + 1) for i, c in enumerate(options[:5])]
    return "Options: " + "; ".join(parts) + "." + _plan_tail(plan)


def _render_cancelled(plan: Any, notebook: Any, extra: dict) -> str:
    return "Okay, cancelled. Nothing changed."


def _render_preference_saved(plan: Any, notebook: Any, extra: dict) -> str:
    updated = getattr(plan, "preferences_updated", {}) or {}
    if not updated:
        return "I didn't recognise a preference to save."
    parts = [f"{k.replace('_', ' ')} to {v}" for k, v in updated.items()]
    return "Saved preference: " + ", ".join(parts) + "."


def _render_skipped_passed_stop(plan: Any, notebook: Any, extra: dict) -> str:
    dropped = list(extra.get("dropped_passed") or [])
    notice = ""
    if dropped:
        notice = "You already drove past " + ", ".join(dropped) + ", so I dropped that stop. "
    if getattr(plan, "ok", False):
        if getattr(plan, "op", None) == "find_sequence" and getattr(plan, "selected", None):
            names = " then ".join(c.poi.name for c in plan.selected)
            return notice + f"Added {names}." + _plan_tail(plan)
        return notice + _render_applied_stop(plan, notebook, extra)
    return notice + render_plan_failure(plan)


def _render_out_of_coverage(plan: Any, notebook: Any, extra: dict) -> str:
    return (
        "That request goes outside your downloaded route pack. "
        "Download an expanded route pack while online, then try again."
    )


def _render_queue_verified_summary(plan: Any, notebook: Any, extra: dict) -> str:
    items = list(extra.get("queue_summaries") or [])
    if not items:
        return "Verified all actions and applied them together."
    return (
        f"Verified {len(items)} actions: " + "; ".join(items) + ". "
        "Applied them together."
    )


def _render_fallback_rule_result(plan: Any, notebook: Any, extra: dict) -> str:
    base = render_plan_result(plan, notebook=notebook, extra=extra)
    return "I used the on-device rule parser instead. " + base


def _render_applied_sequence(plan: Any, notebook: Any, extra: dict) -> str:
    if getattr(plan, "selected", None):
        names = " then ".join(c.poi.name for c in plan.selected)
        return f"Added {names}." + _plan_tail(plan)
    return "Added the stops." + _plan_tail(plan)


def _render_applied_replace(plan: Any, notebook: Any, extra: dict) -> str:
    if getattr(plan, "selected", None):
        return f"Replaced your next stop with {_candidate_bits(plan.selected[0])}." + _plan_tail(plan)
    return "Replaced your next stop." + _plan_tail(plan)


def _render_applied_remove(plan: Any, notebook: Any, extra: dict) -> str:
    return "Removed the next stop." + _plan_tail(plan)


def _render_applied_reorder(plan: Any, notebook: Any, extra: dict) -> str:
    return "Reordered your stops." + _plan_tail(plan)


def _render_plan_failed(plan: Any, notebook: Any, extra: dict) -> str:
    return render_plan_failure(plan)


_RENDERERS = {
    "clarify_detour": _render_clarify_detour,
    "clarify_category": _render_clarify_category,
    "clarify_limit": _render_clarify_limit,
    "repeat_request": _render_repeat_request,
    "applied_stop": _render_applied_stop,
    "applied_alternative": _render_applied_alternative,
    "options_summary": _render_options_summary,
    "cancelled": _render_cancelled,
    "preference_saved": _render_preference_saved,
    "skipped_passed_stop": _render_skipped_passed_stop,
    "out_of_coverage_expanded_pack": _render_out_of_coverage,
    "queue_verified_summary": _render_queue_verified_summary,
    "fallback_rule_result": _render_fallback_rule_result,
    "applied_sequence": _render_applied_sequence,
    "applied_replace": _render_applied_replace,
    "applied_remove": _render_applied_remove,
    "applied_reorder": _render_applied_reorder,
    "plan_failed": _render_plan_failed,
}


def render_plan_failure(plan: Any) -> str:
    """Deterministic failure sentence from a non-ok PlanResult."""
    reason = getattr(plan, "infeasible_reason", None) or ""
    if reason == "out_of_coverage":
        return _render_out_of_coverage(plan, None, {})
    if reason == "clarify":
        return "Sorry, I didn't catch that. What kind of stop do you need?"
    if reason == "verification_failed":
        return "I found a stop, but it failed the route or deadline check, so I left your plan unchanged."
    if reason == "deadline_infeasible":
        return "I can't reorder your stops to meet that deadline."
    if reason == "no_replaceable_stop":
        return "There is no upcoming stop to replace."
    if reason == "no_removable_stop":
        return "There is no upcoming stop to remove."
    if reason == "nothing_to_reorder":
        return "You need at least two stops to reorder."
    if reason == "too_many_stops":
        return "There are too many pending stops to reorder automatically."
    if reason == "unknown_preference":
        return "I didn't recognise a preference to save."
    return "I couldn't find a stop that fits your constraints. Your plan is unchanged."


def render_plan_result(plan: Any, *, notebook: Any = None, extra: dict | None = None) -> str:
    """Template chosen purely from the PlanResult/notebook (no model text)."""
    extra = extra or {}
    if not getattr(plan, "ok", False):
        return render_plan_failure(plan)
    op = getattr(plan, "op", None)
    if op == "set_preference":
        return _render_preference_saved(plan, notebook, extra)
    if op == "remove_stop":
        return _render_applied_remove(plan, notebook, extra)
    if op == "reorder_stops":
        return _render_applied_reorder(plan, notebook, extra)
    if op == "replace_stop":
        return _render_applied_replace(plan, notebook, extra)
    if op == "find_sequence":
        return _render_applied_sequence(plan, notebook, extra)
    return _render_applied_stop(plan, notebook, extra)


def render(
    template_id: str,
    *,
    plan: Any = None,
    notebook: Any = None,
    extra: dict | None = None,
) -> str:
    """Render a named template; unknown ids fail loudly."""
    try:
        renderer = _RENDERERS[template_id]
    except KeyError as exc:  # pragma: no cover - guarded by catalog
        raise ValueError(f"unknown reply template: {template_id}") from exc
    return renderer(plan, notebook, extra or {})


def template_for_plan(plan: Any, *, resolved_pending: bool = False) -> str:
    """Choose the template id for a single executed Query/PlanResult."""
    if not getattr(plan, "ok", False):
        if getattr(plan, "infeasible_reason", None) == "out_of_coverage":
            return "out_of_coverage_expanded_pack"
        if getattr(plan, "infeasible_reason", None) == "clarify":
            return "clarify_category"
        return "plan_failed"
    op = getattr(plan, "op", None)
    if op == "set_preference":
        return "preference_saved"
    if op == "remove_stop":
        return "applied_remove"
    if op == "reorder_stops":
        return "applied_reorder"
    if op == "replace_stop":
        return "applied_replace"
    if op == "find_sequence":
        return "applied_sequence"
    return "applied_stop"
