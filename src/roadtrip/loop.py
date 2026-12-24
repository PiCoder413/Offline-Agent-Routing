"""App-driven conversation loop core for Milestone C.

The app owns the state machine; a language model may fill at most one Query
form per turn.  Routing, verification and mutation stay in
:class:`~roadtrip.planner.RoadTripPlanner` (via
:class:`~roadtrip.simulator.DriveSimulator`).  Responses are deterministic
templates rendered from the plan result and the structured trip notebook.

Key properties (see docs/LOOP_ARCHITECTURE.md and docs/LOOP_RUNTIME_NOTES.md):

* one utterance per turn, one model form per call, no chat history sent to the
  model — only a freshly built fixed-section snapshot of the trip notebook;
* rule-first parsing through :class:`~roadtrip.parser_llm.LLMQueryParser`;
  the model is called only when the rule parser returns ``clarify`` (unless
  the loop is explicitly constructed with ``rule_first=False`` for timeout
  testing);
* one retry with the validation error shown, then rule fallback;
* per-model-call time budget (default 2.0 s) enforced with a worker thread;
* at most 3 clarification rounds per request chain, then ``clarify_limit``;
* mixed-action bundles are verified as a queue (all-or-nothing) before any
  mutation is applied.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from . import replies
from .models import Itinerary, PlanResult, Query, Stop
from .parser import parse as rule_parse
from .parser_llm import HybridParseResult, LLMOutput, LLMQueryParser
from .planner import RoadTripPlanner
from .simulator import DriveSimulator
from .tool_schema import FORBIDDEN_MODEL_FIELDS

DEFAULT_CALL_BUDGET_S = 2.0
DEFAULT_MAX_RETRIES = 1
DEFAULT_MAX_CLARIFY_ROUNDS = 3
MAX_SNAPSHOT_STOPS = 5
MAX_SNAPSHOT_OPTIONS = 5
MAX_TRANSCRIPT_ENTRIES = 200

_CANCEL_RE = re.compile(
    r"^(?:actually[,\s]*)?(?:never\s*mind|forget\s+(?:it|that)|cancel(?:\s+(?:that|it))?|stop)"
    r"(?:[,.!?].*)?$",
    re.IGNORECASE,
)
_FORBIDDEN_TOKEN_RE = re.compile(
    r"\b(?:" + "|".join(sorted(FORBIDDEN_MODEL_FIELDS, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
_NEARBY_RE = re.compile(
    r"\b(?:nearby|near here|close by|around here|not far(?: from here)?|close to here)\b",
    re.IGNORECASE,
)


def copy_query(query: Query) -> Query:
    """Shallow structured copy of a Query (lists copied one level deep)."""
    kwargs: dict[str, Any] = {}
    for key, value in query.__dict__.items():
        if isinstance(value, list):
            kwargs[key] = [copy_query(v) if isinstance(v, Query) else (tuple(v) if isinstance(v, list) else v) for v in value]
        else:
            kwargs[key] = value
    return Query(**kwargs)


def _contains_forbidden_field(text: str) -> bool:
    return bool(_FORBIDDEN_TOKEN_RE.search(text or ""))


class BudgetedLLMBackend:
    """Wraps an :class:`~roadtrip.parser_llm.LLMBackend` with a hard time budget."""

    def __init__(self, inner: Any, *, budget_s: float = DEFAULT_CALL_BUDGET_S):
        self.inner = inner
        self.name = f"budgeted:{getattr(inner, 'name', type(inner).__name__)}"
        self.budget_s = float(budget_s)

    def generate(
        self,
        system_prompt: str,
        user_text: str,
        *,
        grammar: str | None = None,
        max_tokens: int = 80,
        temperature: float = 0.0,
    ) -> LLMOutput:
        t0 = time.perf_counter()
        box: dict[str, LLMOutput] = {}

        def _run() -> None:
            try:
                box["out"] = self.inner.generate(
                    system_prompt,
                    user_text,
                    grammar=grammar,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
            except Exception as exc:  # noqa: BLE001
                box["out"] = LLMOutput(text="", error=str(exc))

        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
        worker.join(self.budget_s)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        if worker.is_alive():
            return LLMOutput(
                text="",
                latency_ms=max(wall_ms, self.budget_s * 1000.0),
                error="timeout",
            )
        out = box.get("out") or LLMOutput(text="", error="no_output")
        out.latency_ms = wall_ms
        return out


@dataclass
class OptionSummary:
    index: int
    poi_id: str
    name: str
    category: str
    role: str | None = None
    detour_min: float | None = None
    exit_ref: str | None = None
    arrival_clock: str | None = None
    flags: list[str] = field(default_factory=list)


@dataclass
class PlanSummary:
    op: str
    ok: bool
    selected: list[OptionSummary] = field(default_factory=list)
    alternatives: list[OptionSummary] = field(default_factory=list)
    message: str = ""

    def summary_line(self, max_options: int = MAX_SNAPSHOT_OPTIONS) -> str:
        def fmt(opts: list[OptionSummary]) -> str:
            shown = opts[:max_options]
            text = ", ".join(
                f"{o.name} ({o.category}"
                + (f", +{o.detour_min:.1f} min" if o.detour_min is not None else "")
                + ")"
                for o in shown
            )
            if len(opts) > max_options:
                text += f", (+{len(opts) - max_options} more)"
            return "[" + text + "]"

        return (
            f"op={self.op} ok={str(self.ok).lower()} "
            f"selected={fmt(self.selected)} alternatives={fmt(self.alternatives)}"
        )


@dataclass
class PendingClarify:
    slot: str                       # "detour_max" | "category"
    original_query: Query
    template: str
    rounds: int = 0


@dataclass
class ParseOutcome:
    query: Query
    source: str                     # "rule" | "llm" | "rule_fallback" | "rule_error"
    used_fallback: bool = False
    retry_count: int = 0
    forbidden_fields_rejected: bool = False
    validation_errors: list[str] = field(default_factory=list)
    model_calls: int = 0
    max_call_ms: float = 0.0


class TripNotebook:
    """Durable structured trip memory kept by the app, outside the model."""

    def __init__(self) -> None:
        self.preferences: dict[str, Any] = {}
        self.pending_stops: list[dict[str, Any]] = []
        self.last_plan: PlanSummary | None = None
        self.pending_clarify: PendingClarify | None = None
        self.clarify_rounds: int = 0
        self.last_dropped_passed: list[str] = []
        # Local-only debug log; NEVER included in the model snapshot.
        self.transcript_log: list[dict[str, Any]] = []

    # -- state sync ---------------------------------------------------------
    def sync_from(self, sim: DriveSimulator) -> list[str]:
        """Refresh structured prefs/stops from the simulator; return passed-dropped names."""
        prefs = sim.planner.prefs
        self.preferences = {
            "default_max_detour_min": prefs.default_max_detour_min,
            "no_backtrack": prefs.no_backtrack,
            "stop_every_min": prefs.stop_every_min,
            "prefer_cluster": prefs.prefer_cluster,
            "extra": {k: v for k, v in vars(prefs).items() if k not in {
                "default_max_detour_min", "no_backtrack", "stop_every_min", "prefer_cluster"
            }},
        }
        current = [
            {
                "name": s.name,
                "role": s.role,
                "poi_id": s.poi_id,
                "lat": s.lat,
                "lon": s.lon,
                "duration_min": s.duration_min,
            }
            for s in sim.pending_stops
        ]
        current_ids = {(s["poi_id"], s["name"]) for s in current}
        dropped = [
            s["name"]
            for s in self.pending_stops
            if (s.get("poi_id"), s.get("name")) not in current_ids
        ]
        self.pending_stops = current
        return dropped

    def record_plan(self, plan: PlanResult) -> None:
        if not plan.ok:
            return

        def summarise(plan_ok: bool = True) -> PlanSummary:
            selected = [
                OptionSummary(
                    index=1 + i,
                    poi_id=c.poi.id,
                    name=c.poi.name,
                    category=c.poi.category,
                    role=(
                        plan.itinerary_after.stops[1 + i].role
                        if plan.itinerary_after is not None and 1 + i < len(plan.itinerary_after.stops) - 1
                        else None
                    ),
                    detour_min=c.detour_min,
                    exit_ref=c.poi.exit_ref,
                    arrival_clock=c.arrival_clock,
                    flags=list(c.flags),
                )
                for i, c in enumerate(plan.selected)
            ]
            alternatives = [
                OptionSummary(
                    index=len(selected) + 1 + i,
                    poi_id=c.poi.id,
                    name=c.poi.name,
                    category=c.poi.category,
                    detour_min=c.detour_min,
                    exit_ref=c.poi.exit_ref,
                    arrival_clock=c.arrival_clock,
                    flags=list(c.flags),
                )
                for i, c in enumerate(plan.alternatives)
            ]
            return PlanSummary(
                op=plan.op,
                ok=plan_ok,
                selected=selected,
                alternatives=alternatives,
                message=plan.message,
            )

        self.last_plan = summarise()

    def clear_pending(self) -> None:
        self.pending_clarify = None
        self.clarify_rounds = 0

    def log(self, entry: dict[str, Any]) -> None:
        self.transcript_log.append(entry)
        if len(self.transcript_log) > MAX_TRANSCRIPT_ENTRIES:
            del self.transcript_log[: len(self.transcript_log) - MAX_TRANSCRIPT_ENTRIES]

    # -- working sheet (sent to the model) ---------------------------------
    def snapshot_text(
        self,
        utterance: str,
        *,
        max_stops: int = MAX_SNAPSHOT_STOPS,
        max_options: int = MAX_SNAPSHOT_OPTIONS,
    ) -> str:
        """Build the fixed-section working sheet; never includes transcript text."""
        p = self.preferences
        pref_line = (
            f"default_max_detour_min={p.get('default_max_detour_min')}, "
            f"no_backtrack={str(p.get('no_backtrack')).lower()}, "
            f"stop_every_min={p.get('stop_every_min')}, "
            f"prefer_cluster={str(p.get('prefer_cluster')).lower()}"
        )
        stops = self.pending_stops
        shown_stops = stops[:max_stops]
        stop_text = ", ".join(
            f"{s['name']} ({s.get('role') or 'stop'})" for s in shown_stops
        ) or "none"
        if len(stops) > max_stops:
            stop_text += f", (+{len(stops) - max_stops} more)"
        plan_line = (
            self.last_plan.summary_line(max_options=max_options)
            if self.last_plan is not None
            else "none"
        )
        if self.pending_clarify is not None:
            pc = self.pending_clarify
            slot_line = (
                f"{pc.slot} for op={pc.original_query.op}"
                + (f" category={pc.original_query.category}" if pc.original_query.category else "")
            )
        else:
            slot_line = "none"
        # Strip any line breaks from the latest utterance to keep sections fixed.
        safe_utterance = " ".join((utterance or "").split())
        return (
            "TRIP NOTEBOOK (structured; no conversation history)\n"
            f"preferences: {pref_line}\n"
            f"pending_stops: {stop_text}\n"
            f"last_plan: {plan_line}\n"
            f"waiting_on: {slot_line}\n"
            f"utterance: {safe_utterance}"
        )


@dataclass
class LoopTurn:
    utterance: str
    query: Query
    plan: PlanResult
    applied: bool
    template_id: str
    spoken_text: str
    clarify_slot: str | None = None
    source: str = "rule"
    fallback_used: bool = False
    retry_count: int = 0
    forbidden_fields_rejected: bool = False
    validation_errors: list[str] = field(default_factory=list)
    model_calls: int = 0
    max_model_call_seconds: float = DEFAULT_CALL_BUDGET_S
    max_call_ms: float = 0.0
    max_clarification_rounds: int = DEFAULT_MAX_CLARIFY_ROUNDS
    queue_results: list[PlanResult] = field(default_factory=list)
    dropped_passed: list[str] = field(default_factory=list)


class _SinglePoiStore:
    """Store proxy that only lets the planner retrieve one pointed POI."""

    def __init__(self, inner: Any, poi_id: str):
        self._inner = inner
        self._poi_id = poi_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def near(self, bbox: Any, categories: Any = None, limit: int = 2000) -> list[Any]:
        rows = self._inner.near(bbox, categories, limit=limit)
        return [p for p in rows if getattr(p, "id", None) == self._poi_id]


class _LoopParserEngine:
    def __init__(
        self,
        llm_parser: LLMQueryParser | None,
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        call_budget_s: float = DEFAULT_CALL_BUDGET_S,
    ):
        self.max_retries = max(0, int(max_retries))
        self.call_budget_s = float(call_budget_s)
        self.has_model = llm_parser is not None
        self.llm_parser: LLMQueryParser | None = None
        if llm_parser is not None:
            budgeted = BudgetedLLMBackend(llm_parser.backend, budget_s=self.call_budget_s)
            self.llm_parser = LLMQueryParser(
                budgeted,
                mode="llm_only",
                use_grammar=llm_parser.use_grammar,
                max_tokens=llm_parser.max_tokens,
                no_think=llm_parser.no_think,
            )

    def parse(self, text: str, snapshot: str, *, rule_first: bool = True) -> ParseOutcome:
        rule_q = rule_parse(text)
        if rule_first and rule_q.op != "clarify":
            return ParseOutcome(query=rule_q, source="rule")
        if self.llm_parser is None:
            return ParseOutcome(query=rule_q, source="rule")

        prompt = (
            "Use this structured trip notebook snapshot to fill ONE Query JSON for "
            "the latest utterance. Do not invent stops, IDs, times or detours. "
            "If a required detail is missing, emit op \"clarify\".\n"
            f"{snapshot}"
        )
        errors: list[str] = []
        forbidden = False
        retry_count = 0
        model_calls = 0
        max_ms = 0.0
        for attempt in range(self.max_retries + 1):
            turn_prompt = prompt
            if errors:
                turn_prompt += (
                    "\nYour previous reply was rejected: " + "; ".join(errors[:5]) +
                    ". Return one corrected JSON Query only."
                )
            result: HybridParseResult = self.llm_parser.parse(turn_prompt)
            model_calls += 1
            max_ms = max(max_ms, float(result.llm_latency_ms or 0.0))
            if result.source == "llm" and not result.validation_errors:
                query = result.query
                query.raw_text = text
                return ParseOutcome(
                    query=query,
                    source="llm",
                    retry_count=retry_count,
                    forbidden_fields_rejected=forbidden,
                    model_calls=model_calls,
                    max_call_ms=max_ms,
                )
            errors = list(result.validation_errors or [f"source:{result.source}"])
            if any(e.startswith("forbidden_field:") for e in errors):
                forbidden = True
            if attempt < self.max_retries:
                retry_count += 1
                continue
            break

        fallback_q = rule_parse(text)
        return ParseOutcome(
            query=fallback_q,
            source="rule_fallback",
            used_fallback=True,
            retry_count=retry_count,
            forbidden_fields_rejected=forbidden,
            validation_errors=errors,
            model_calls=model_calls,
            max_call_ms=max_ms,
        )


class ConversationLoop:
    """App-driven conversation state machine over a DriveSimulator trip engine."""

    def __init__(
        self,
        simulator: DriveSimulator,
        *,
        llm_parser: LLMQueryParser | None = None,
        call_budget_s: float = DEFAULT_CALL_BUDGET_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
        max_clarify_rounds: int = DEFAULT_MAX_CLARIFY_ROUNDS,
        rule_first: bool = True,
    ):
        self.sim = simulator
        self.call_budget_s = float(call_budget_s)
        self.max_retries = int(max_retries)
        self.max_clarify_rounds = int(max_clarify_rounds)
        self.rule_first = bool(rule_first)
        self.engine = _LoopParserEngine(
            llm_parser, max_retries=max_retries, call_budget_s=call_budget_s
        )
        self.notebook = TripNotebook()
        self.notebook.sync_from(self.sim)

    # ------------------------------------------------------------------ #
    # Public turn API
    # ------------------------------------------------------------------ #
    def handle_turn(self, utterance: str) -> LoopTurn:
        text = (utterance or "").strip()
        dropped = self.notebook.sync_from(self.sim)
        self.notebook.last_dropped_passed = dropped
        snapshot = self.notebook.snapshot_text(text)
        t0 = time.perf_counter()

        if not text:
            turn = self._clarify_turn(
                text,
                reason="clarify",
                template="repeat_request",
                slot=self.notebook.pending_clarify.slot if self.notebook.pending_clarify else None,
            )
            turn.dropped_passed = dropped
            self._log_turn(turn, t0)
            return turn

        if _CANCEL_RE.match(text):
            self.notebook.clear_pending()
            turn = self._clarify_turn(
                text, reason="cancelled", template="cancelled", slot=None,
                query=Query(op="clarify", raw_text=text),
            )
            turn.dropped_passed = dropped
            self._log_turn(turn, t0)
            return turn

        # 1. Resolve a pending clarification slot before anything else.
        if self.notebook.pending_clarify is not None:
            turn = self._handle_pending(text, snapshot)
            turn.dropped_passed = dropped
            self._log_turn(turn, t0)
            return turn

        # 2. Alternative follow-up pointing at the last plan (notebook summary).
        alt_turn = self._try_alternative_followup(text, dropped)
        if alt_turn is not None:
            self._log_turn(alt_turn, t0)
            return alt_turn

        # 3. Mixed-action bundle: deterministic decomposition into a query queue.
        queue = self._decompose_queue(text)
        if queue is not None:
            turn = self._run_queue(text, queue, dropped)
            self._log_turn(turn, t0)
            return turn

        # 4. Rule-first (or model-first for timeout testing) parse.
        outcome = self.engine.parse(text, snapshot, rule_first=self.rule_first)
        query = outcome.query

        # Narrow pre-planner slot check: vague proximity without a detour bound.
        if (
            query.op == "find_stop"
            and query.category is not None
            and query.max_detour_min is None
            and _NEARBY_RE.search(text)
        ):
            turn = self._ask_clarify(
                text, slot="detour_max", template="clarify_detour",
                original_query=query,
            )
            turn.source = outcome.source
            turn.fallback_used = outcome.used_fallback
            turn.retry_count = outcome.retry_count
            turn.forbidden_fields_rejected = outcome.forbidden_fields_rejected
            turn.model_calls = outcome.model_calls
            turn.max_call_ms = outcome.max_call_ms
            turn.dropped_passed = dropped
            self._log_turn(turn, t0)
            return turn

        if query.op == "clarify":
            turn = self._ask_clarify(
                text, slot="category", template="clarify_category",
                original_query=query,
            )
            turn.source = outcome.source
            turn.fallback_used = outcome.used_fallback
            turn.retry_count = outcome.retry_count
            turn.forbidden_fields_rejected = outcome.forbidden_fields_rejected
            turn.validation_errors = outcome.validation_errors
            turn.model_calls = outcome.model_calls
            turn.max_call_ms = outcome.max_call_ms
            turn.dropped_passed = dropped
            self._log_turn(turn, t0)
            return turn

        # 5. Execute through the deterministic planner.
        self.notebook.clear_pending()
        turn = self._finish_query(
            text, query, outcome=outcome, resolved_pending=False, dropped=dropped,
        )
        self._log_turn(turn, t0)
        return turn

    # ------------------------------------------------------------------ #
    # Clarify state machine
    # ------------------------------------------------------------------ #
    def _synthetic_plan(self, reason: str, message: str) -> PlanResult:
        itin = self.sim.itinerary.copy()
        return PlanResult(
            ok=False,
            op="clarify",
            message=message,
            itinerary_before=itin,
            itinerary_after=itin,
            infeasible_reason=reason,
        )

    def _clarify_turn(
        self,
        text: str,
        *,
        reason: str,
        template: str,
        slot: str | None,
        query: Query | None = None,
        extra: dict | None = None,
    ) -> LoopTurn:
        q = query or Query(op="clarify", raw_text=text)
        label = {
            "clarify": "Need clarification",
            "clarify_limit": "Clarification limit reached",
            "cancelled": "Cancelled",
        }.get(reason, reason)
        plan = self._synthetic_plan(reason, f"{label}: {template}")
        spoken = replies.render(template, plan=plan, notebook=self.notebook, extra=extra)
        return LoopTurn(
            utterance=text,
            query=q,
            plan=plan,
            applied=False,
            template_id=template,
            spoken_text=spoken,
            clarify_slot=slot,
            source="loop",
            max_model_call_seconds=self.call_budget_s,
            max_clarification_rounds=self.max_clarify_rounds,
        )


    def _ask_clarify(
        self,
        text: str,
        *,
        slot: str,
        template: str,
        original_query: Query,
    ) -> LoopTurn:
        if self.notebook.clarify_rounds >= self.max_clarify_rounds:
            self.notebook.clear_pending()
            return self._clarify_turn(
                text,
                reason="clarify_limit",
                template="clarify_limit",
                slot=None,
                extra={"max_clarification_rounds": self.max_clarify_rounds},
            )
        self.notebook.clarify_rounds += 1
        self.notebook.pending_clarify = PendingClarify(
            slot=slot,
            original_query=copy_query(original_query),
            template=template,
            rounds=self.notebook.clarify_rounds,
        )
        return self._clarify_turn(
            text, reason="clarify", template=template, slot=slot,
            query=copy_query(original_query),
        )

    def _reask_pending(self, text: str, *, forbidden: bool = False) -> LoopTurn:
        pc = self.notebook.pending_clarify
        assert pc is not None
        if self.notebook.clarify_rounds >= self.max_clarify_rounds:
            self.notebook.clear_pending()
            turn = self._clarify_turn(
                text,
                reason="clarify_limit",
                template="clarify_limit",
                slot=None,
                extra={"max_clarification_rounds": self.max_clarify_rounds},
            )
            turn.forbidden_fields_rejected = forbidden
            return turn
        self.notebook.clarify_rounds += 1
        pc.rounds = self.notebook.clarify_rounds
        turn = self._clarify_turn(
            text, reason="clarify", template=pc.template, slot=pc.slot,
            query=copy_query(pc.original_query),
        )
        turn.forbidden_fields_rejected = forbidden
        return turn

    def _handle_pending(self, text: str, snapshot: str) -> LoopTurn:
        pc = self.notebook.pending_clarify
        assert pc is not None
        if _contains_forbidden_field(text):
            return self._reask_pending(text, forbidden=True)

        if pc.slot == "detour_max":
            value = self._parse_detour_answer(text)
            if value is None:
                return self._reask_pending(text)
            query = copy_query(pc.original_query)
            query.max_detour_min = value
            query.raw_text = text
            self.notebook.clear_pending()
            return self._finish_query(
                text, query, outcome=ParseOutcome(query=query, source="loop"),
                resolved_pending=True, dropped=self.notebook.last_dropped_passed,
            )

        # category slot
        outcome = self.engine.parse(text, snapshot, rule_first=self.rule_first)
        query = outcome.query
        if query.op == "clarify":
            # If rule_first skipped the model, give the model one chance with the slot.
            if outcome.model_calls == 0 and self.rule_first and self.engine.has_model:
                outcome = self.engine.parse(text, snapshot, rule_first=False)
                query = outcome.query
        if query.op == "clarify":
            turn = self._reask_pending(text)
            turn.source = outcome.source
            turn.fallback_used = outcome.used_fallback
            turn.retry_count = outcome.retry_count
            turn.forbidden_fields_rejected = outcome.forbidden_fields_rejected
            turn.model_calls = outcome.model_calls
            turn.max_call_ms = outcome.max_call_ms
            return turn
        query = self._merge_pending_query(query, pc.original_query)
        query.raw_text = text
        self.notebook.clear_pending()
        return self._finish_query(
            text, query, outcome=outcome, resolved_pending=True,
            dropped=self.notebook.last_dropped_passed,
        )

    @staticmethod
    def _merge_pending_query(base: Query, original: Query) -> Query:
        if base.max_detour_min is None and original.max_detour_min is not None:
            base.max_detour_min = original.max_detour_min
        if base.lookahead_min is None and original.lookahead_min is not None:
            base.lookahead_min = original.lookahead_min
        if base.arrive_by_min is None and original.arrive_by_min is not None:
            base.arrive_by_min = original.arrive_by_min
        if base.require_restroom is None and original.require_restroom is not None:
            base.require_restroom = original.require_restroom
        if base.require_vegetarian is None and original.require_vegetarian is not None:
            base.require_vegetarian = original.require_vegetarian
        if original.prefer_vegetarian:
            base.prefer_vegetarian = True
        if original.prefer_staffed:
            base.prefer_staffed = True
        return base

    def _parse_detour_answer(self, text: str) -> float | None:
        t = text.lower().strip()
        # explicit "within 5 minutes" / "max 3 min detour" / "5 minutes"
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:minutes?|mins?)\b", t)
        if not m:
            m = re.search(
                r"\b(?:max(?:imum)?|under|within|less\s+than|at\s+most|about)\s+(\d+(?:\.\d+)?)\b",
                t,
            )
        if m:
            value = float(m.group(1))
            if not (0.1 <= value <= 60.0):
                return None
            return value
        parsed = rule_parse(text)
        if parsed.max_detour_min is not None:
            return float(parsed.max_detour_min)
        if re.search(r"\b(?:close|very close|quick|minimal|right off)\b", t):
            return 2.0
        if re.search(r"\b(?:short|a few minutes?)\b", t):
            return 5.0
        if re.search(
            r"\b(?:highway|highway stops?|stops? only|no detour|off the highway|regular stops?)\b",
            t,
        ) or re.search(r"\b(?:fine|okay|ok|sure)\b", t):
            return float(self.sim.planner.prefs.default_max_detour_min)
        return None

    # ------------------------------------------------------------------ #
    # Planner execution + replies
    # ------------------------------------------------------------------ #
    def _finish_query(
        self,
        text: str,
        query: Query,
        *,
        outcome: ParseOutcome,
        resolved_pending: bool,
        dropped: list[str],
    ) -> LoopTurn:
        event = self.sim.turn(query)
        plan = event.plan
        applied = bool(event.applied)
        self.notebook.sync_from(self.sim)
        self.notebook.record_plan(plan)

        template, spoken = self._select_reply(
            plan,
            resolved_pending=resolved_pending,
            outcome=outcome,
            dropped=dropped,
        )
        return LoopTurn(
            utterance=text,
            query=query,
            plan=plan,
            applied=applied,
            template_id=template,
            spoken_text=spoken,
            clarify_slot=None,
            source=outcome.source,
            fallback_used=outcome.used_fallback,
            retry_count=outcome.retry_count,
            forbidden_fields_rejected=outcome.forbidden_fields_rejected,
            validation_errors=list(outcome.validation_errors),
            model_calls=outcome.model_calls,
            max_model_call_seconds=self.call_budget_s,
            max_call_ms=outcome.max_call_ms,
            max_clarification_rounds=self.max_clarify_rounds,
            dropped_passed=list(dropped),
        )

    def _select_reply(
        self,
        plan: PlanResult,
        *,
        resolved_pending: bool,
        outcome: ParseOutcome,
        dropped: list[str],
    ) -> tuple[str, str]:
        extra = {"dropped_passed": dropped}
        if not plan.ok and plan.infeasible_reason == "out_of_coverage":
            return (
                "out_of_coverage_expanded_pack",
                replies.render("out_of_coverage_expanded_pack", plan=plan, notebook=self.notebook, extra=extra),
            )
        if outcome.used_fallback:
            return (
                "fallback_rule_result",
                replies.render("fallback_rule_result", plan=plan, notebook=self.notebook, extra=extra),
            )
        if dropped and plan.ok and plan.op in ("find_stop", "find_sequence"):
            return (
                "skipped_passed_stop",
                replies.render("skipped_passed_stop", plan=plan, notebook=self.notebook, extra=extra),
            )
        template = replies.template_for_plan(plan, resolved_pending=resolved_pending)
        return template, replies.render(template, plan=plan, notebook=self.notebook, extra=extra)

    # ------------------------------------------------------------------ #
    # Follow-ups on the last plan's alternatives
    # ------------------------------------------------------------------ #
    def _detect_alternative_selector(self, text: str) -> str | None:
        if self.notebook.last_plan is None or not self.notebook.last_plan.alternatives:
            return None
        t = text.lower()
        if re.search(r"\b(?:cheaper|cheapest|less expensive|lowest detour|smallest detour)\b", t):
            return "cheapest"
        if re.search(
            r"\b(?:the other one|the other option|other one|other option|second option|"
            r"second one|alternative|option 2|option two)\b",
            t,
        ):
            return "next"
        if re.search(r"\b(?:take|use|pick|choose|go with)\b[^.;]*\b(?:one|option)\b", t) and re.search(
            r"\b(?:cheaper|other|alternative|second|different|from before)\b", t
        ):
            return "next"
        return None

    def _try_alternative_followup(self, text: str, dropped: list[str]) -> LoopTurn | None:
        selector = self._detect_alternative_selector(text)
        if selector is None:
            return None
        summary = self.notebook.last_plan
        assert summary is not None
        alternatives = list(summary.alternatives)
        if selector == "cheapest":
            alternatives.sort(
                key=lambda o: (o.detour_min if o.detour_min is not None else float("inf"), o.index)
            )
        else:
            alternatives.sort(key=lambda o: o.index)

        # Does the last plan's selected stop still sit at the front of the itinerary?
        selected_ids = {o.poi_id for o in summary.selected}
        pending_ids = {s.get("poi_id") for s in self.notebook.pending_stops}
        replace_selected = bool(selected_ids & pending_ids)

        last_plan_result: PlanResult | None = None
        last_query: Query | None = None
        for option in alternatives:
            category = option.role or option.category
            op = "replace_stop" if replace_selected else "find_stop"
            query = Query(op=op, category=category, raw_text=text)
            last_query = query
            event = self._execute_targeted(query, option.poi_id)
            plan = event.plan
            last_plan_result = plan
            if plan.ok:
                applied = bool(event.applied)
                self.notebook.sync_from(self.sim)
                self.notebook.record_plan(plan)
                template = "applied_alternative"
                extra = {"dropped_passed": dropped}
                spoken = replies.render(template, plan=plan, notebook=self.notebook, extra=extra)
                return LoopTurn(
                    utterance=text,
                    query=query,
                    plan=plan,
                    applied=applied,
                    template_id=template,
                    spoken_text=spoken,
                    clarify_slot=None,
                    source="loop_alternative",
                    max_model_call_seconds=self.call_budget_s,
                    max_clarification_rounds=self.max_clarify_rounds,
                    dropped_passed=list(dropped),
                )

        # No alternative could be re-verified: return the honest failure, no mutation.
        assert last_plan_result is not None and last_query is not None
        template = replies.template_for_plan(last_plan_result)
        spoken = replies.render(
            template, plan=last_plan_result, notebook=self.notebook,
            extra={"dropped_passed": dropped},
        )
        return LoopTurn(
            utterance=text,
            query=last_query,
            plan=last_plan_result,
            applied=False,
            template_id=template,
            spoken_text=spoken,
            source="loop_alternative",
            max_model_call_seconds=self.call_budget_s,
            max_clarification_rounds=self.max_clarify_rounds,
            dropped_passed=list(dropped),
        )

    def _execute_targeted(self, query: Query, poi_id: str):
        orig_planner = self.sim.planner
        filtered = _SinglePoiStore(orig_planner.store, poi_id)
        temp = RoadTripPlanner(self.sim.router, filtered, orig_planner.prefs)
        self.sim.planner = temp
        try:
            return self.sim.turn(query)
        finally:
            self.sim.planner = orig_planner

    # ------------------------------------------------------------------ #
    # Mixed-action queue (verify all, then apply all; all-or-nothing)
    # ------------------------------------------------------------------ #
    def _decompose_queue(self, text: str) -> list[Query] | None:
        t = text.lower().strip()
        if not re.search(r"\b(?:remember|note|keep in mind|from now on|we prefer|i prefer|we want)\b", t):
            return None
        # Split on clause boundaries; keep simple " and " / ";" separators.
        clauses = [c.strip() for c in re.split(r"\s*;\s*|\s+and\s+", t) if c.strip()]
        if len(clauses) < 2:
            return None
        forms: list[Query | None] = []
        seen_pref = False
        seen_other = False
        for clause in clauses:
            parsed_pref = self._parse_preference_clause(clause, text)
            if parsed_pref is not None:
                forms.append(parsed_pref)
                seen_pref = True
                continue
            q = rule_parse(clause)
            if q.op != "clarify":
                q.raw_text = text
                forms.append(q)
                seen_other = True
            else:
                forms.append(None)
        if not (seen_pref and seen_other):
            return None
        # Every clause must decompose into a form; otherwise don't hijack the turn.
        queries = [q for q in forms if q is not None]
        if len(queries) < 2 or len(queries) != len(clauses):
            return None
        return queries

    @staticmethod
    def _parse_preference_clause(clause: str, raw_text: str) -> Query | None:
        if not re.search(r"\b(?:remember|note|keep in mind|from now on|we prefer|i prefer|we want)\b", clause):
            return None
        q = rule_parse(clause)
        if q.op == "set_preference" and q.preferences:
            q.raw_text = raw_text
            return q
        prefs: dict[str, Any] = {}
        m = re.search(
            r"(?:max(?:imum)?\s+)?(?:detour\s+)?(?:of\s+|under\s+|within\s+|at most\s+)?"
            r"(\d+(?:\.\d+)?)\s*(?:minutes?|mins?)\s*(?:max(?:imum)?\s*)?detour",
            clause,
        )
        if not m:
            m = re.search(
                r"detour[^.;]{0,25}?(?:max(?:imum)?|under|within|at most|less than|of)\s*"
                r"(\d+(?:\.\d+)?)\s*(?:minutes?|mins?)?",
                clause,
            )
        if not m:
            m = re.search(
                r"max(?:imum)?\s+(\d+(?:\.\d+)?)\s*(?:minutes?|mins?)?\s+detour",
                clause,
            )
        if m:
            value = float(m.group(1))
            if 0.5 <= value <= 60.0:
                prefs["default_max_detour_min"] = value
        if re.search(r"no backtrack|without backtrack|don'?t go back", clause):
            prefs["no_backtrack"] = True
        elif re.search(r"allow backtrack|backtracking is (?:ok|fine)", clause):
            prefs["no_backtrack"] = False
        if not prefs:
            return None
        return Query(op="set_preference", preferences=prefs, raw_text=raw_text)

    def _run_queue(self, text: str, queries: list[Query], dropped: list[str]) -> LoopTurn:
        prefs_obj = self.sim.planner.prefs
        prefs_snapshot = dict(vars(prefs_obj))
        scratch_itin = self.sim.itinerary.copy()
        scratch_planner = RoadTripPlanner(self.sim.router, self.sim.store, prefs_obj)
        plan_results: list[PlanResult] = []
        failed: PlanResult | None = None

        # Verify every form in order against a scratch itinerary/prefs.
        for idx, q in enumerate(queries):
            res = scratch_planner.execute(scratch_itin, q, apply=True)
            plan_results.append(res)
            if not res.ok:
                failed = res
                break
            if res.itinerary_after is not None:
                scratch_itin = res.itinerary_after.copy()

        if failed is not None:
            # Restore prefs mutated during scratch verification; itinerary untouched.
            for key, val in prefs_snapshot.items():
                setattr(prefs_obj, key, val)
            template = (
                "out_of_coverage_expanded_pack"
                if failed.infeasible_reason == "out_of_coverage"
                else "plan_failed"
            )
            spoken = replies.render(
                template, plan=failed, notebook=self.notebook,
                extra={"queue_failure_index": plan_results.index(failed) + 1},
            )
            # Prefix a deterministic queue failure notice without leaking model text.
            if template == "plan_failed":
                spoken = (
                    f"Action {plan_results.index(failed) + 1} of {len(queries)} could not be "
                    "verified, so none of the changes were applied. " + spoken
                )
            return LoopTurn(
                utterance=text,
                query=queries[0],
                plan=failed,
                applied=False,
                template_id=template,
                spoken_text=spoken,
                source="loop_queue",
                max_model_call_seconds=self.call_budget_s,
                max_clarification_rounds=self.max_clarify_rounds,
                queue_results=list(plan_results),
                dropped_passed=list(dropped),
            )

        # All verified: apply via the simulator in order (with rollback safety).
        itin_snapshot = self.sim.itinerary.copy()
        applied_plans: list[PlanResult] = []
        summaries: list[str] = []
        for q in queries:
            event = self.sim.turn(q)
            res = event.plan
            applied_plans.append(res)
            summaries.append(self._describe_queue_form(q, res))
            if not res.ok or not event.applied:
                # Roll back itinerary and prefs, all-or-nothing.
                self.sim.itinerary = itin_snapshot.copy()
                for key, val in prefs_snapshot.items():
                    setattr(prefs_obj, key, val)
                template = "plan_failed"
                spoken = replies.render(template, plan=res, notebook=self.notebook)
                return LoopTurn(
                    utterance=text,
                    query=queries[0],
                    plan=res,
                    applied=False,
                    template_id=template,
                    spoken_text="Queue application failed; rolled back. " + spoken,
                    source="loop_queue",
                    max_model_call_seconds=self.call_budget_s,
                    max_clarification_rounds=self.max_clarify_rounds,
                    queue_results=list(applied_plans),
                    dropped_passed=list(dropped),
                )

        self.notebook.sync_from(self.sim)
        final_plan = applied_plans[-1]
        # Record the last planning result so alternatives remain follow-up-able.
        for res in applied_plans:
            self.notebook.record_plan(res)
        template = "queue_verified_summary"
        spoken = replies.render(
            template, plan=final_plan, notebook=self.notebook,
            extra={"queue_summaries": summaries},
        )
        return LoopTurn(
            utterance=text,
            query=queries[0],
            plan=final_plan,
            applied=True,
            template_id=template,
            spoken_text=spoken,
            source="loop_queue",
            max_model_call_seconds=self.call_budget_s,
            max_clarification_rounds=self.max_clarify_rounds,
            queue_results=list(applied_plans),
            dropped_passed=list(dropped),
        )

    @staticmethod
    def _describe_queue_form(query: Query, plan: PlanResult) -> str:
        if query.op == "set_preference":
            if plan.preferences_updated:
                parts = [f"{k.replace('_', ' ')} to {v}" for k, v in plan.preferences_updated.items()]
                return "set preference " + ", ".join(parts)
            return "set preference (unrecognised)"
        if query.op == "find_stop" and plan.selected:
            cand = plan.selected[0]
            detour = f" (+{cand.detour_min:.1f} min detour)" if cand.detour_min is not None else ""
            return f"add {cand.poi.name}{detour}"
        if plan.selected:
            return f"{plan.op} " + ", ".join(c.poi.name for c in plan.selected)
        return plan.op

    # ------------------------------------------------------------------ #
    def _log_turn(self, turn: LoopTurn, t0: float) -> None:
        self.notebook.log({
            "utterance": turn.utterance,
            "template": turn.template_id,
            "op": turn.plan.op,
            "ok": turn.plan.ok,
            "applied": turn.applied,
            "clarify_slot": turn.clarify_slot,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        })
