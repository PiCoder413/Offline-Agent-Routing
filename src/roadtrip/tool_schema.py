"""Single source of truth for the ``Query`` tool contract.

Defines:
- the op, category, and preference whitelists,
- numeric safety bounds for tiny-model outputs,
- JSON Schema for ``plan_action`` (and MCP-shaped tool definitions),
- a compact GBNF grammar for llama.cpp constrained decoding,
- strict JSON -> :class:`~roadtrip.models.Query` validation and extraction.

The deterministic planner remains the only component allowed to route, rank,
verify, or mutate itinerary state. Keys like ``detour_min``, ``eta``, ``route``,
``apply``, or ``itinerary`` are explicitly forbidden in model output.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from .models import CATEGORIES, Query

ALLOWED_OPS: tuple[str, ...] = (
    "find_stop",
    "find_sequence",
    "replace_stop",
    "remove_stop",
    "reorder_stops",
    "set_preference",
    "clarify",
)

ALLOWED_CATEGORIES: tuple[str, ...] = tuple(CATEGORIES)

ALLOWED_PREFERENCE_KEYS: tuple[str, ...] = (
    "default_max_detour_min",
    "no_backtrack",
    "stop_every_min",
    "prefer_cluster",
)

# Fields a model is allowed to emit on a top-level Query object.
ALLOWED_QUERY_FIELDS: frozenset[str] = frozenset({
    "op",
    "category",
    "lookahead_min",
    "max_detour_min",
    "no_backtrack",
    "require_restroom",
    "require_vegetarian",
    "prefer_vegetarian",
    "min_alternatives",
    "prefer_cluster",
    "prefer_staffed",
    "stop_duration_min",
    "arrive_by_min",
    "precedences",
    "preferences",
    "steps",
    "clarify_reason",
})

# Fields permitted inside find_sequence step objects.
ALLOWED_STEP_FIELDS: frozenset[str] = ALLOWED_QUERY_FIELDS - {"steps", "precedences", "preferences", "clarify_reason"}

# Explicitly forbidden fields (rejected with a targeted error message).
FORBIDDEN_MODEL_FIELDS: frozenset[str] = frozenset({
    "detour_min",
    "detour_km",
    "eta",
    "arrival_clock",
    "route",
    "route_km",
    "route_time_s",
    "apply",
    "itinerary",
    "itinerary_after",
    "selected",
    "verification",
})

# Numeric bounds (inclusive).
NUMERIC_BOUNDS: dict[str, tuple[float, float]] = {
    "lookahead_min": (1.0, 600.0),
    "max_detour_min": (0.1, 60.0),
    "stop_duration_min": (1.0, 240.0),
    "arrive_by_min": (0.0, 1439.0),
    "min_alternatives": (1.0, 10.0),
}

PREFERENCE_BOUNDS: dict[str, tuple[float, float]] = {
    "default_max_detour_min": (0.5, 60.0),
    "stop_every_min": (15.0, 600.0),
}

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def _step_json_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["op"],
        "properties": {
            "op": {"const": "find_stop"},
            "category": {"type": ["string", "null"], "enum": [*ALLOWED_CATEGORIES, None]},
            "lookahead_min": {"type": ["number", "null"], "minimum": 1, "maximum": 600},
            "max_detour_min": {"type": ["number", "null"], "minimum": 0.1, "maximum": 60},
            "no_backtrack": {"type": "boolean"},
            "require_restroom": {"type": ["boolean", "null"]},
            "require_vegetarian": {"type": ["boolean", "null"]},
            "prefer_vegetarian": {"type": "boolean"},
            "min_alternatives": {"type": "integer", "minimum": 1, "maximum": 10},
            "prefer_cluster": {"type": "boolean"},
            "prefer_staffed": {"type": "boolean"},
            "stop_duration_min": {"type": ["number", "null"], "minimum": 1, "maximum": 240},
            "arrive_by_min": {"type": ["integer", "null"], "minimum": 0, "maximum": 1439},
        },
    }


def query_json_schema() -> dict[str, Any]:
    """Compact JSON Schema for one ``Query`` tool call."""
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "RoadTripQuery",
        "type": "object",
        "additionalProperties": False,
        "required": ["op"],
        "properties": {
            "op": {"type": "string", "enum": list(ALLOWED_OPS)},
            "category": {"type": ["string", "null"], "enum": [*ALLOWED_CATEGORIES, None]},
            "lookahead_min": {"type": ["number", "null"], "minimum": 1, "maximum": 600},
            "max_detour_min": {"type": ["number", "null"], "minimum": 0.1, "maximum": 60},
            "no_backtrack": {"type": "boolean"},
            "require_restroom": {"type": ["boolean", "null"]},
            "require_vegetarian": {"type": ["boolean", "null"]},
            "prefer_vegetarian": {"type": "boolean"},
            "min_alternatives": {"type": "integer", "minimum": 1, "maximum": 10},
            "prefer_cluster": {"type": "boolean"},
            "prefer_staffed": {"type": "boolean"},
            "stop_duration_min": {"type": ["number", "null"], "minimum": 1, "maximum": 240},
            "arrive_by_min": {"type": ["integer", "null"], "minimum": 0, "maximum": 1439},
            "precedences": {
                "type": "array",
                "items": {
                    "type": "array",
                    "prefixItems": [
                        {"type": "string", "enum": list(ALLOWED_CATEGORIES)},
                        {"type": "string", "enum": list(ALLOWED_CATEGORIES)},
                    ],
                    "minItems": 2,
                    "maxItems": 2,
                },
            },
            "preferences": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "default_max_detour_min": {"type": "number", "minimum": 0.5, "maximum": 60},
                    "no_backtrack": {"type": "boolean"},
                    "stop_every_min": {"type": ["integer", "null"], "minimum": 15, "maximum": 600},
                    "prefer_cluster": {"type": "boolean"},
                },
            },
            "steps": {"type": "array", "items": _step_json_schema(), "maxItems": 6},
            "clarify_reason": {"type": ["string", "null"], "maxLength": 160},
        },
    }


def mcp_tool_definitions() -> list[dict[str, Any]]:
    """MCP-shaped tool definitions generated from the single Query schema.

    On-device inference uses the single compact ``plan_action`` tool (lowest
    token cost for tiny models). External MCP hosts can expose the same schema.
    """
    return [
        {
            "name": "plan_action",
            "description": (
                "Propose one deterministic road-trip planner action from a driver utterance. "
                "The planner verifies detours, hours, coverage, and deadlines before mutating state."
            ),
            "inputSchema": query_json_schema(),
        }
    ]


_CONTAINER_FIELDS_BY_OP: dict[str, tuple[str, ...]] = {
    "find_sequence": ("precedences", "steps"),
    "reorder_stops": ("precedences",),
    "set_preference": ("preferences",),
}


def query_gbnf(op: str | None = None) -> str:
    """Compact GBNF grammar for llama.cpp constrained decoding of a ``Query`` JSON object.

    Restricts keys, ops, and category enums at decode time so 270M–600M models
    cannot emit unknown operations or forbidden planner fields (like ``detour_min``).

    Fields are emitted as fixed-order optional slots (each key appears at most
    once). An unbounded ``field)*`` repetition lets tiny models loop on the same
    key (e.g. ``"require_restroom":true`` x N) until ``max_tokens`` truncates the
    JSON; ordered slots prevent that while still allowing any subset of fields.

    Optional numeric/boolean slots accept ``null`` or omission (never a ``0``
    placeholder that looks like a real value but fails bounds validation).
    When ``op`` is given, the grammar is narrowed to that op's allowed container
    fields (``steps`` only for find_sequence, ``precedences`` only for
    reorder_stops/find_sequence, ``preferences`` only for set_preference) and the
    op literal is fixed. Default (``op=None``) is the full backward-compatible
    grammar.
    """
    if op is not None and op not in ALLOWED_OPS:
        raise ValueError(f"unsupported op: {op}")
    ops = " | ".join(f'"\\"{op_name}\\""' for op_name in ALLOWED_OPS)
    cats = " | ".join(f'"\\"{c}\\""' for c in ALLOWED_CATEGORIES)

    def opt(name: str, value: str) -> str:
        return f'(ws "," ws "\\"{name}\\"" ws ":" ws {value})?'

    def slots(entries: list[tuple[str, str]]) -> str:
        return " ".join(opt(name, value) for name, value in entries)

    # Canonical ascending field order shared by top-level Query and sequence steps.
    common_fields: list[tuple[str, str]] = [
        ("category", "cat"),
        ("lookahead_min", "lookahead"),
        ("max_detour_min", "maxdetour"),
        ("no_backtrack", "boolnull"),
        ("require_restroom", "boolnull"),
        ("require_vegetarian", "boolnull"),
        ("prefer_vegetarian", "boolnull"),
        ("min_alternatives", "minalt"),
        ("prefer_cluster", "boolnull"),
        ("prefer_staffed", "boolnull"),
        ("stop_duration_min", "duration"),
        ("arrive_by_min", "intnull"),
    ]
    container_entries: dict[str, tuple[str, str]] = {
        "precedences": ("precedences", "pairs"),
        "preferences": ("preferences", "prefs"),
        "steps": ("steps", "steps"),
    }

    # Capped repetition for arrays: up to `n` items, no unbounded `*` loops.
    def repeat(unit: str, n: int) -> str:
        return f"{unit}" + "".join(f'(ws "," ws {unit})?' for _ in range(n - 1))

    def pref(name: str, value: str) -> str:
        return f'"\\"{name}\\"" ws ":" ws {value}'

    p1 = pref("default_max_detour_min", "prefdetour")
    p2 = pref("no_backtrack", "boolnull")
    p3 = pref("stop_every_min", "prefstop")
    p4 = pref("prefer_cluster", "boolnull")
    # Ordered optional keys with no leading comma: {p1 [p2] [p3] [p4]} | ...
    prefs_alt = " | ".join([
        f"({p1} (ws \",\" ws {p2})? (ws \",\" ws {p3})? (ws \",\" ws {p4})?)",
        f"({p2} (ws \",\" ws {p3})? (ws \",\" ws {p4})?)",
        f"({p3} (ws \",\" ws {p4})?)",
        f"({p4})",
    ])
    op_rule = f"op ::= {ops}" if op is None else f'op ::= "\\"{op}\\""'
    clarify_slot = opt("clarify_reason", "strnull")

    def branch(op_name: str) -> str:
        allowed = _CONTAINER_FIELDS_BY_OP.get(op_name, ())
        parts = [f'"\\"{op_name}\\""', "commonslots"]
        for container in ("precedences", "preferences", "steps"):
            if container not in allowed:
                continue
            cname, value = container_entries[container]
            if container == "steps" and op_name == "find_sequence":
                # find_sequence requires at least one step; never emit an empty array.
                parts.append(f'ws "," ws "\\"{cname}\\"" ws ":" ws steps')
            else:
                parts.append(opt(cname, value))
        parts.append(clarify_slot)
        return "(" + " ".join(p for p in parts if p) + ")"

    op_branches = ALLOWED_OPS if op is None else (op,)
    root_alt = " | ".join(branch(name) for name in op_branches)

    return "\n".join([
        'root ::= ws "{" ws "\\"op\\"" ws ":" ws '
        f"({root_alt}) ws \"}}\" ws",
        f"commonslots ::= {slots(common_fields)}",
        op_rule,
        f"cat ::= {cats} | \"null\"",
        'bool ::= "true" | "false"',
        'boolnull ::= bool | "null"',
        # Bounds-aware numeric rules: no bare "0"/"0.0"/0.x placeholders where the
        # validator requires >= 1, and null remains available for "unmentioned".
        'lookahead ::= ([1-9] | [1-9][0-9] | [1-5][0-9][0-9]) ("." [0-9]+)? | "600" | "null"',
        'maxdetour ::= "0." [0-9]* [1-9] [0-9]* | ([1-9] | [1-5][0-9]) ("." [0-9]+)? | "60" | "null"',
        'duration ::= ([1-9] | [1-9][0-9] | "1"[0-9][0-9] | "2"[0-3][0-9]) ("." [0-9]+)? | "240" | "null"',
        'minalt ::= [1-9] | "10" | "null"',
        'int ::= "0" | [1-9][0-9]*',
        'intnull ::= int | "null"',
        'prefdetour ::= "0." [5-9] [0-9]* | ([1-9] | [1-5][0-9]) ("." [0-9]+)? | "60" | "null"',
        'prefstop ::= "1"[5-9] | [2-9][0-9] | [1-5][0-9][0-9] | "600" | "null"',
        'str ::= "\\"" [^"\\\\\\n]{0,120} "\\""',
        'strnull ::= str | "null"',
        'pair ::= "[" ws cat ws "," ws cat ws "]"',
        f'pairs ::= "[" ws ({repeat("pair", 4)})? ws "]"',
        f'prefs ::= "{{" ws ({prefs_alt})? ws "}}"',
        'step ::= "{" ws "\\"op\\"" ws ":" ws "\\"find_stop\\""'
        f" {slots(common_fields)} ws \"}}\"",
        # Decode-time cap of 4 steps keeps tiny-model output within the 80-token
        # budget; the contract (JSON Schema/validator) still accepts up to 6.
        f'steps ::= "[" ws {repeat("step", 4)} ws "]"',
        # Single optional space: keeps decoded JSON compact (no pretty-print
        # indentation eating the 80-token budget) and never lets a model loop on
        # whitespace. JSON semantics are unchanged.
        'ws ::= " "?',
    ])


def extract_json_object(text: str) -> tuple[dict[str, Any] | None, str | None]:
    """Extract the first balanced JSON object from raw model output.

    Strips optional ``<think>...</think>`` blocks and markdown code fences.
    Returns ``(parsed_dict, error_message)``.
    """
    if not isinstance(text, str) or not text.strip():
        return None, "empty_output"
    cleaned = _THINK_BLOCK_RE.sub("", text).strip()
    cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()
    # Try direct parse first (fast path for GBNF-constrained output).
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj, None
        return None, "json_not_object"
    except json.JSONDecodeError:
        pass

    # Scan for the first balanced {...} object.
    start = cleaned.find("{")
    if start < 0:
        return None, "no_json_object"
    depth = 0
    in_str = False
    escape = False
    for i in range(start, len(cleaned)):
        ch = cleaned[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(cleaned[start : i + 1])
                except json.JSONDecodeError as exc:
                    return None, f"invalid_json: {exc.msg}"
                if isinstance(obj, dict):
                    return obj, None
                return None, "json_not_object"
    return None, "unterminated_json"


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _validate_single(
    data: dict[str, Any],
    *,
    is_step: bool = False,
    raw_text: str | None = None,
) -> tuple[Query | None, list[str]]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return None, ["payload_not_object"]

    allowed_fields = ALLOWED_STEP_FIELDS if is_step else ALLOWED_QUERY_FIELDS
    for key in data:
        if key in FORBIDDEN_MODEL_FIELDS:
            errors.append(f"forbidden_field:{key}")
        elif key not in allowed_fields:
            errors.append(f"unknown_field:{key}")

    op = data.get("op")
    if is_step:
        if op not in (None, "find_stop"):
            errors.append(f"invalid_step_op:{op}")
        op = "find_stop"
    elif op not in ALLOWED_OPS:
        errors.append(f"invalid_op:{op}")

    category = data.get("category")
    if category is not None and category not in ALLOWED_CATEGORIES:
        errors.append(f"invalid_category:{category}")

    kwargs: dict[str, Any] = {"op": op, "category": category, "raw_text": raw_text}

    # Numeric fields
    for field_name, (lo, hi) in NUMERIC_BOUNDS.items():
        if field_name not in data or data[field_name] is None:
            continue
        val = data[field_name]
        if not _is_number(val):
            errors.append(f"invalid_type:{field_name}")
            continue
        fval = float(val)
        if not (lo <= fval <= hi):
            errors.append(f"out_of_range:{field_name}={fval}")
            continue
        if field_name in ("arrive_by_min", "min_alternatives"):
            kwargs[field_name] = int(round(fval))
        else:
            kwargs[field_name] = fval

    # Boolean fields (nullable for require_*, strict bool for flags)
    for field_name in ("require_restroom", "require_vegetarian"):
        if field_name in data and data[field_name] is not None:
            if not isinstance(data[field_name], bool):
                errors.append(f"invalid_type:{field_name}")
            else:
                kwargs[field_name] = data[field_name]

    for field_name in ("no_backtrack", "prefer_vegetarian", "prefer_cluster", "prefer_staffed"):
        # Explicit null is treated as absent (tiny models emit null placeholders).
        if field_name in data and data[field_name] is not None:
            if not isinstance(data[field_name], bool):
                errors.append(f"invalid_type:{field_name}")
            else:
                kwargs[field_name] = data[field_name]

    if not is_step:
        if "clarify_reason" in data and data["clarify_reason"] is not None:
            if not isinstance(data["clarify_reason"], str):
                errors.append("invalid_type:clarify_reason")
            else:
                kwargs["clarify_reason"] = data["clarify_reason"][:160]

        if "precedences" in data and data["precedences"] is not None:
            precs = data["precedences"]
            if not isinstance(precs, list):
                errors.append("invalid_type:precedences")
            elif precs and op not in ("reorder_stops", "find_sequence"):
                errors.append(f"precedences_not_allowed_for_op:{op}")
            else:
                parsed_precs: list[tuple[str, str]] = []
                for idx, pair in enumerate(precs):
                    if (
                        not isinstance(pair, (list, tuple))
                        or len(pair) != 2
                        or pair[0] not in ALLOWED_CATEGORIES
                        or pair[1] not in ALLOWED_CATEGORIES
                    ):
                        errors.append(f"invalid_precedence:{idx}")
                    else:
                        parsed_precs.append((pair[0], pair[1]))
                kwargs["precedences"] = parsed_precs

        if "preferences" in data and data["preferences"] is not None:
            prefs = data["preferences"]
            if not isinstance(prefs, dict):
                errors.append("invalid_type:preferences")
            elif prefs and op != "set_preference":
                errors.append(f"preferences_not_allowed_for_op:{op}")
            else:
                parsed_prefs: dict[str, Any] = {}
                for k, v in prefs.items():
                    if k not in ALLOWED_PREFERENCE_KEYS:
                        errors.append(f"unknown_preference_key:{k}")
                        continue
                    if v is None:
                        # Explicit null placeholder = absent, never 0.
                        continue
                    if k in ("no_backtrack", "prefer_cluster"):
                        if not isinstance(v, bool):
                            errors.append(f"invalid_preference_type:{k}")
                        else:
                            parsed_prefs[k] = v
                    else:
                        lo, hi = PREFERENCE_BOUNDS[k]
                        if not _is_number(v) or not (lo <= float(v) <= hi):
                            errors.append(f"invalid_preference_value:{k}={v}")
                        else:
                            parsed_prefs[k] = int(round(float(v))) if k == "stop_every_min" else float(v)
                kwargs["preferences"] = parsed_prefs

        if "steps" in data and data["steps"] is not None:
            raw_steps = data["steps"]
            if not isinstance(raw_steps, list):
                errors.append("invalid_type:steps")
            elif len(raw_steps) > 6:
                errors.append("too_many_steps")
            elif raw_steps and op != "find_sequence":
                errors.append(f"steps_not_allowed_for_op:{op}")
            else:
                parsed_steps: list[Query] = []
                for idx, step_data in enumerate(raw_steps):
                    step_q, step_errs = _validate_single(step_data, is_step=True, raw_text=raw_text)
                    if step_errs or step_q is None:
                        errors.extend(f"step[{idx}]:{e}" for e in (step_errs or ["invalid"]))
                    else:
                        parsed_steps.append(step_q)
                kwargs["steps"] = parsed_steps

    if errors:
        return None, errors

    if not is_step and op == "find_sequence" and not kwargs.get("steps"):
        return None, ["find_sequence_empty_steps"]

    return Query(**kwargs), []


def validate_query_payload(data: Any, *, raw_text: str | None = None) -> tuple[Query | None, list[str]]:
    """Validate a decoded JSON object and convert it into a :class:`Query`.

    Returns ``(query, errors)``; when ``errors`` is non-empty, ``query`` is ``None``.
    """
    return _validate_single(data, is_step=False, raw_text=raw_text)
