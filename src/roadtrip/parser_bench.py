"""Parser / tiny-LLM benchmark harness with simulator invariant checks.

Runs a labelled utterance suite through any parser (rule baseline or
:class:`~roadtrip.parser_llm.LLMQueryParser` backed by a fake or real
``llama.cpp`` model) and measures:
- schema-valid rate (output accepted by ``tool_schema.validate_query_payload``),
- ``op`` accuracy and ``category`` accuracy,
- field accuracy (numeric/boolean/preference fields on the emitted Query),
- optionally-predicted fields (rule_first exposure),
- fallback rate and silent rule-parser miss count,
- output token p50/p95 and latency p50/p95,
- hard-constraint / simulator invariant violations (must always be 0).
"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass, field, fields as dataclass_fields, is_dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from .models import FOOD_CATEGORIES, Query
from .parser import parse as rule_parse
from .parser_llm import HybridParseResult, LLMQueryParser
from .simulator import DriveSimulator

ROOT = Path(__file__).resolve().parents[2]


@dataclass
class ParserEvalCase:
    id: str
    text: str
    expected_op: str
    expected_category: str | None = None
    check_fields: dict[str, Any] = field(default_factory=dict)
    category_any: tuple[str, ...] | None = None
    op_any: tuple[str, ...] | None = None
    tags: tuple[str, ...] = ()
    note: str | None = None


def normalize_category_for_scoring(category: str | None, expected: str | None = None) -> str | None:
    """Opt-in lenient category normalization for scoring only.

    When the expected category is ``food`` (the app's umbrella food query),
    treat ``restaurant`` / ``fast_food`` / ``cafe`` as ``food``. All other
    comparisons stay strict. Default benchmark metrics do not use this helper
    unless a caller passes ``lenient_categories=True`` to :func:`evaluate_parser`.
    """
    if category is None:
        return None
    if expected == "food" and category in FOOD_CATEGORIES:
        return "food"
    return category


def _category_matches(actual: str | None, expected_allowed: Sequence[str], *, lenient: bool) -> bool:
    if not lenient or "food" not in expected_allowed:
        return actual in expected_allowed
    norm_actual = normalize_category_for_scoring(actual, "food")
    return norm_actual in {normalize_category_for_scoring(c, "food") for c in expected_allowed}


def _norm(value: Any) -> Any:
    """Normalize tuples/lists/dataclasses for JSON-comparable field checks."""
    if isinstance(value, (list, tuple)):
        return [_norm(v) for v in value]
    if isinstance(value, dict):
        return {k: _norm(v) for k, v in value.items()}
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _norm(getattr(value, f.name)) for f in dataclass_fields(value)}
    return value


def _field_matches(key: str, expected: Any, actual: Any) -> bool:
    # A null expectation on nullable hard-requirement flags means "must not be required".
    if expected is None and key in ("require_restroom", "require_vegetarian"):
        return actual in (None, False)
    if key == "steps":
        # Ordered sequence steps: compare each expected step dict on the keys it lists
        # (Query step objects are dataclasses, not plain dicts).
        if not isinstance(actual, (list, tuple)) or not isinstance(expected, (list, tuple)):
            return False
        if len(actual) != len(expected):
            return False
        for exp_step, act_step in zip(expected, actual):
            if not isinstance(exp_step, dict):
                return False
            for step_key, step_expected in exp_step.items():
                if isinstance(act_step, dict):
                    step_actual = act_step.get(step_key, object())
                else:
                    step_actual = getattr(act_step, step_key, object())
                if not _field_matches(step_key, step_expected, step_actual):
                    return False
        return True
    return _norm(actual) == _norm(expected)


def load_scenario_cases(path: str | Path | None = None) -> list[ParserEvalCase]:
    """Load parser evaluation cases from ``data/scenarios.json``."""
    p = Path(path) if path else ROOT / "data" / "scenarios.json"
    raw = json.loads(p.read_text(encoding="utf-8"))
    cases: list[ParserEvalCase] = []
    for item in raw:
        expect = item.get("expect", {})
        cases.append(
            ParserEvalCase(
                id=item["id"],
                text=item["text"],
                expected_op=expect["op"],
                expected_category=expect.get("category"),
            )
        )
    return cases


def load_eval_suite(path: str | Path) -> list[ParserEvalCase]:
    """Load a parser eval suite (``parser_breadth.json`` / ``parser_adversarial.json``)."""
    p = Path(path)
    raw = json.loads(p.read_text(encoding="utf-8"))
    cases: list[ParserEvalCase] = []
    for item in raw:
        expect = item.get("expect", {})
        cat_any = expect.get("category_any")
        op_any = expect.get("op_any")
        cases.append(
            ParserEvalCase(
                id=item["id"],
                text=item.get("text", ""),
                expected_op=expect.get("op", "clarify"),
                expected_category=expect.get("category"),
                check_fields=dict(expect.get("fields") or {}),
                category_any=tuple(cat_any) if cat_any else None,
                op_any=tuple(op_any) if op_any else None,
                tags=tuple(item.get("tags") or ()),
                note=item.get("note"),
            )
        )
    return cases


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def evaluate_parser(
    cases: Sequence[ParserEvalCase],
    parser: LLMQueryParser | Callable[[str], HybridParseResult] | None = None,
    *,
    name: str = "rule",
    results_out: list[HybridParseResult] | None = None,
    lenient_categories: bool = False,
) -> dict[str, Any]:
    """Evaluate a parser on ``cases`` and return a JSON-serializable summary.

    When ``results_out`` is provided, each :class:`HybridParseResult` is appended
    to it so callers (e.g. simulator checks) can reuse the parse without paying
    for a second LLM call.

    ``lenient_categories`` is opt-in: when true, category scoring counts
    ``restaurant``/``fast_food``/``cafe`` as ``food`` when the expected
    category includes ``food`` (see :func:`normalize_category_for_scoring`).
    Default metric definitions are strict and unchanged.
    """
    rows: list[dict[str, Any]] = []
    latencies: list[float] = []
    tokens: list[float] = []
    schema_valid = 0
    op_match = 0
    cat_total = 0
    cat_match = 0
    field_total = 0
    field_match = 0
    field_failures: list[dict[str, Any]] = []
    fallbacks = 0
    llm_calls = 0
    silent_misses = 0
    tag_stats: dict[str, dict[str, int]] = {}

    for case in cases:
        if parser is None:
            res = HybridParseResult(query=rule_parse(case.text), source="rule")
        elif isinstance(parser, LLMQueryParser):
            res = parser.parse(case.text)
        else:
            res = parser(case.text)

        if results_out is not None:
            results_out.append(res)
        q = res.query
        is_valid = not res.validation_errors and res.source != "llm_error"
        if is_valid:
            schema_valid += 1
        if res.source in ("llm", "rule_fallback", "llm_error"):
            llm_calls += 1
            latencies.append(res.llm_latency_ms)
            if res.llm_tokens_out is not None:
                tokens.append(float(res.llm_tokens_out))
        if res.used_fallback:
            fallbacks += 1

        allowed_ops = case.op_any if case.op_any is not None else (case.expected_op,)
        op_ok = q.op in allowed_ops
        if op_ok:
            op_match += 1

        cat_ok: bool | None = None
        if case.category_any is not None:
            cat_total += 1
            cat_ok = _category_matches(q.category, case.category_any, lenient=lenient_categories)
            if cat_ok:
                cat_match += 1
        elif case.expected_category is not None:
            cat_total += 1
            cat_ok = _category_matches(q.category, (case.expected_category,), lenient=lenient_categories)
            if cat_ok:
                cat_match += 1

        fields_ok: bool | None = None
        bad_fields: dict[str, Any] = {}
        if case.check_fields:
            field_total += 1
            fields_ok = True
            for k, expected in case.check_fields.items():
                actual = getattr(q, k, object())
                if not _field_matches(k, expected, actual):
                    fields_ok = False
                    bad_fields[k] = {"expected": expected, "actual": _norm(actual)}
            if fields_ok:
                field_match += 1
            else:
                field_failures.append({"id": case.id, "fields": bad_fields, "source": res.source})

        # Silent miss: the rule parser (used directly or as rule_first short-circuit)
        # returned a non-clarify Query that disagrees with the expected intent/fields.
        predicted_by_rule = res.source == "rule"
        row_correct = op_ok and (cat_ok is not False) and (fields_ok is not False)
        if predicted_by_rule and not row_correct and q.op != "clarify":
            silent_misses += 1

        for tag in case.tags:
            st = tag_stats.setdefault(tag, {"total": 0, "correct": 0})
            st["total"] += 1
            if row_correct:
                st["correct"] += 1

        rows.append({
            "id": case.id,
            "source": res.source,
            "op": q.op,
            "expected_op": case.expected_op,
            "op_ok": op_ok,
            "category": q.category,
            "expected_category": case.expected_category,
            "cat_ok": cat_ok,
            "fields_ok": fields_ok,
            "fields_bad": bad_fields,
            "validation_errors": list(res.validation_errors),
            "llm_latency_ms": round(res.llm_latency_ms, 2),
            "llm_tokens_out": res.llm_tokens_out,
            "tags": list(case.tags),
            "note": case.note,
        })

    n = len(cases) or 1
    tag_breakdown = {
        tag: {
            "total": st["total"],
            "accuracy": round(st["correct"] / st["total"], 4) if st["total"] else None,
        }
        for tag, st in sorted(tag_stats.items())
    }
    return {
        "name": name,
        "cases": len(cases),
        "schema_valid_rate": round(schema_valid / n, 4),
        "op_accuracy": round(op_match / n, 4),
        "category_accuracy": round(cat_match / cat_total, 4) if cat_total else None,
        "field_accuracy": round(field_match / field_total, 4) if field_total else None,
        "field_failures": field_failures,
        "llm_call_rate": round(llm_calls / n, 4),
        "fallback_rate": round(fallbacks / n, 4),
        "silent_miss_count": silent_misses,
        "latency_ms_p50": round(_percentile(latencies, 50), 2) if latencies else None,
        "latency_ms_p95": round(_percentile(latencies, 95), 2) if latencies else None,
        "tokens_out_p50": round(_percentile(tokens, 50), 1) if tokens else None,
        "tokens_out_p95": round(_percentile(tokens, 95), 1) if tokens else None,
        "mean_latency_ms": round(statistics.mean(latencies), 2) if latencies else None,
        "tag_breakdown": tag_breakdown,
        "rows": rows,
    }


def check_simulator_invariants(
    sim: DriveSimulator,
    parser: LLMQueryParser,
    utterances: Sequence[str],
) -> dict[str, Any]:
    """Run utterances through ``parser`` -> ``DriveSimulator`` and report any invariant violations."""
    violations: list[str] = []
    sources: dict[str, int] = {}
    for text in utterances:
        parsed = parser.parse(text)
        sources[parsed.source] = sources.get(parsed.source, 0) + 1
        event = sim.turn(parsed.query)
        violations.extend(event.violations)
    return {
        "turns": len(utterances),
        "sources": sources,
        "violations": violations,
        "ok": len(violations) == 0,
    }
