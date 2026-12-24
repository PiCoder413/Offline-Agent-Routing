"""Offline unit tests for Phase 2: tool schema, LLM parser adapter, voice slice, and parser bench."""

from __future__ import annotations

import json

import pytest

from fakes import StraightLineRouter, make_store, poi
from roadtrip.models import Itinerary, PlanResult, Stop
from roadtrip.parser_bench import (
    ParserEvalCase,
    check_simulator_invariants,
    evaluate_parser,
    load_scenario_cases,
    normalize_category_for_scoring,
)
from roadtrip.parser_llm import (
    LLMOutput,
    LLMQueryParser,
    build_functiongemma_prompt,
    build_system_prompt,
    check_rule_first_grounding,
)
from roadtrip.models import Query
from roadtrip.planner import Preferences, RoadTripPlanner
from roadtrip.simulator import DriveSimulator
from roadtrip.tool_schema import (
    ALLOWED_OPS,
    extract_json_object,
    mcp_tool_definitions,
    query_gbnf,
    query_json_schema,
    validate_query_payload,
)
from roadtrip.voice import (
    DryRunTTSBackend,
    TextSTTBackend,
    VoiceFrontEnd,
    format_spoken_response,
)

ORIGIN = (36.0, -120.0)
DEST = (35.8, -120.0)
EXITS = [
    {"osm_id": 100, "ref": "100", "lat": 35.96, "lon": -120.0},
    {"osm_id": 101, "ref": "101", "lat": 35.92, "lon": -120.0},
]


class FakeLLMBackend:
    def __init__(self, responses: dict[str, str] | None = None, *, default: str = "", error: str | None = None):
        self.name = "fake-llm"
        self.responses = responses or {}
        self.default = default
        self.error = error
        self.calls: list[dict] = []

    def generate(self, system_prompt, user_text, *, grammar=None, max_tokens=80, temperature=0.0):
        self.calls.append({
            "system_prompt": system_prompt,
            "user_text": user_text,
            "has_grammar": grammar is not None,
            "max_tokens": max_tokens,
            "temperature": temperature,
        })
        if self.error:
            return LLMOutput(text="", latency_ms=5.0, error=self.error)
        txt = self.responses.get(user_text, self.default)
        return LLMOutput(text=txt, tokens_out=max(1, len(txt) // 4), latency_ms=12.5)


def _make_env():
    router = StraightLineRouter(speed_kmh=60.0, circuity=1.2)
    store = make_store(
        [
            poi("fuel:1", "Shell Exit 100", "fuel", 35.96, -120.0002, exit_osm_id=100, exit_ref="100"),
            poi("food:1", "Route Diner", "restaurant", 35.92, -120.0004, exit_osm_id=101, exit_ref="101"),
        ],
        EXITS,
    )
    itinerary = Itinerary(
        stops=[
            Stop("Origin", ORIGIN[0], ORIGIN[1], kind="origin"),
            Stop("Dest", DEST[0], DEST[1], kind="destination"),
        ],
        depart_min=8 * 60,
    )
    return router, store, itinerary


# ---------------------------------------------------------------------------
# tool_schema
# ---------------------------------------------------------------------------

def test_schema_gbnf_and_mcp_definitions_stay_aligned():
    schema = query_json_schema()
    assert set(schema["properties"]["op"]["enum"]) == set(ALLOWED_OPS)
    assert schema["additionalProperties"] is False

    gbnf = query_gbnf()
    for op in ALLOWED_OPS:
        assert f'\\"{op}\\"' in gbnf
    # Fixed-order optional slots: no unbounded field repetition, each key bounded.
    assert "field)*" not in gbnf
    assert gbnf.count("require_restroom") == 2  # top-level + sequence step
    assert gbnf.count("steps") <= 4
    assert '\\"detour_min\\"' not in gbnf

    tools = mcp_tool_definitions()
    assert len(tools) == 1
    assert tools[0]["name"] == "plan_action"
    assert tools[0]["inputSchema"] == schema


def test_gbnf_null_slots_and_no_zero_placeholder():
    gbnf = query_gbnf()
    assert 'boolnull ::= bool | "null"' in gbnf
    # Optional numeric slots accept null/omission and cannot emit a bare 0 type placeholder.
    assert 'minalt ::= [1-9] | "10" | "null"' in gbnf
    assert 'intnull ::= int | "null"' in gbnf
    lookahead_line = next(line for line in gbnf.splitlines() if line.startswith("lookahead ::="))
    assert '"0"' not in lookahead_line and '"null"' in lookahead_line
    duration_line = next(line for line in gbnf.splitlines() if line.startswith("duration ::="))
    assert '"0"' not in duration_line and '"null"' in duration_line
    maxdetour_line = next(line for line in gbnf.splitlines() if line.startswith("maxdetour ::="))
    assert '"0." [0-9]* [1-9] [0-9]*' in maxdetour_line and '"null"' in maxdetour_line
    assert 'prefdetour ::=' in gbnf and 'prefstop ::=' in gbnf
    assert gbnf.count('"null"') >= 8
    # Flags are nullable too, so null placeholders validate as absent.
    for field in ("no_backtrack", "prefer_vegetarian", "prefer_cluster", "prefer_staffed"):
        line = next(l for l in gbnf.splitlines() if f'\\"{field}\\"' in l)
        assert "boolnull" in line, line


def test_gbnf_op_specific_subsets():
    full = query_gbnf()
    for container in ("precedences", "preferences", "steps"):
        assert f'\\"{container}\\"' in full

    stop = query_gbnf(op="find_stop")
    assert 'op ::= "\\"find_stop\\""' in stop
    for container in ("precedences", "preferences", "steps"):
        assert f'\\"{container}\\"' not in stop

    seq = query_gbnf(op="find_sequence")
    assert '\\"steps\\"' in seq and '\\"precedences\\"' in seq
    assert '\\"preferences\\"' not in seq

    reorder = query_gbnf(op="reorder_stops")
    assert '\\"precedences\\"' in reorder
    assert '\\"steps\\"' not in reorder and '\\"preferences\\"' not in reorder

    pref = query_gbnf(op="set_preference")
    assert '\\"preferences\\"' in pref
    assert '\\"steps\\"' not in pref and '\\"precedences\\"' not in pref

    with pytest.raises(ValueError):
        query_gbnf(op="delete_all")


def test_validate_treats_explicit_null_as_absent():
    q, errs = validate_query_payload({
        "op": "find_stop",
        "category": "fuel",
        "lookahead_min": None,
        "max_detour_min": None,
        "no_backtrack": None,
        "require_restroom": None,
        "require_vegetarian": None,
        "prefer_vegetarian": None,
        "min_alternatives": None,
        "prefer_cluster": None,
        "prefer_staffed": None,
        "stop_duration_min": None,
        "arrive_by_min": None,
    })
    assert errs == []
    assert q is not None
    assert q.lookahead_min is None and q.max_detour_min is None
    assert q.stop_duration_min is None and q.arrive_by_min is None
    assert q.require_restroom is None and q.require_vegetarian is None
    assert q.no_backtrack is True
    assert q.prefer_vegetarian is False and q.prefer_cluster is False and q.prefer_staffed is False
    assert q.min_alternatives == 1

    pref_q, pref_errs = validate_query_payload({
        "op": "set_preference",
        "preferences": {
            "default_max_detour_min": None,
            "stop_every_min": None,
            "no_backtrack": None,
        },
    })
    assert pref_errs == []
    assert pref_q is not None and pref_q.preferences == {}


def test_validate_op_specific_container_fields():
    rejected = [
        {"op": "find_stop", "category": "fuel", "steps": [{"op": "find_stop", "category": "food"}]},
        {"op": "remove_stop", "steps": [{"op": "find_stop", "category": "food"}]},
        {"op": "find_stop", "category": "fuel", "precedences": [["fuel", "food"]]},
        {"op": "set_preference", "precedences": [["fuel", "food"]]},
        {"op": "find_stop", "category": "fuel", "preferences": {"no_backtrack": True}},
        {"op": "reorder_stops", "preferences": {"no_backtrack": True}},
    ]
    for payload in rejected:
        q, errs = validate_query_payload(payload)
        assert q is None, payload
        assert any("not_allowed_for_op" in e for e in errs), (payload, errs)

    allowed = [
        {"op": "find_sequence", "precedences": [["fuel", "food"]], "steps": [
            {"op": "find_stop", "category": "fuel"},
            {"op": "find_stop", "category": "food"},
        ]},
        {"op": "reorder_stops", "precedences": [["fuel", "food"]]},
        {"op": "set_preference", "preferences": {"no_backtrack": False}},
    ]
    for payload in allowed:
        q, errs = validate_query_payload(payload)
        assert errs == [] and q is not None, (payload, errs)

    # Empty containers on other ops are treated as absent, not rejected.
    for payload in (
        {"op": "find_stop", "category": "fuel", "steps": []},
        {"op": "find_stop", "category": "fuel", "precedences": []},
        {"op": "find_stop", "category": "fuel", "preferences": {}},
    ):
        q, errs = validate_query_payload(payload)
        assert errs == [] and q is not None, (payload, errs)


def test_extract_json_strips_think_and_fences():
    raw = '<think>need gas</think>\n```json\n{"op":"find_stop","category":"fuel"}\n```'
    obj, err = extract_json_object(raw)
    assert err is None
    assert obj == {"op": "find_stop", "category": "fuel"}


def test_extract_json_rejects_empty_or_garbage():
    assert extract_json_object("")[1] == "empty_output"
    assert extract_json_object("no braces here")[1] == "no_json_object"
    assert extract_json_object('{"op":"find_stop"')[1] == "unterminated_json"


def test_validate_accepts_valid_query_and_sequence():
    q, errs = validate_query_payload({
        "op": "find_stop",
        "category": "fuel",
        "lookahead_min": 20,
        "max_detour_min": 5.0,
        "require_restroom": True,
    }, raw_text="gas")
    assert errs == []
    assert q is not None and q.op == "find_stop" and q.category == "fuel" and q.lookahead_min == 20.0

    seq, seq_errs = validate_query_payload({
        "op": "find_sequence",
        "steps": [
            {"op": "find_stop", "category": "food"},
            {"op": "find_stop", "category": "fuel"},
        ],
    })
    assert seq_errs == []
    assert seq is not None and len(seq.steps) == 2


def test_validate_rejects_forbidden_and_invalid_fields():
    q, errs = validate_query_payload({"op": "find_stop", "category": "fuel", "detour_min": 1.2, "eta": "09:00"})
    assert q is None
    assert "forbidden_field:detour_min" in errs
    assert "forbidden_field:eta" in errs

    q2, errs2 = validate_query_payload({"op": "delete_all"})
    assert q2 is None and "invalid_op:delete_all" in errs2

    q3, errs3 = validate_query_payload({"op": "find_stop", "category": "fuel", "max_detour_min": 999})
    assert q3 is None and any(e.startswith("out_of_range:max_detour_min") for e in errs3)

    q4, errs4 = validate_query_payload({"op": "set_preference", "preferences": {"bogus": True}})
    assert q4 is None and "unknown_preference_key:bogus" in errs4

    q5, errs5 = validate_query_payload({"op": "find_sequence", "steps": []})
    assert q5 is None and errs5 == ["find_sequence_empty_steps"]


# ---------------------------------------------------------------------------
# parser_llm
# ---------------------------------------------------------------------------

def test_rule_first_skips_llm_for_known_utterances():
    backend = FakeLLMBackend(default='{"op":"find_stop","category":"cafe"}')
    parser = LLMQueryParser(backend, mode="rule_first")
    res = parser.parse("Find a gas station about 20 minutes ahead without backtracking.")
    assert res.source == "rule"
    assert res.query.op == "find_stop" and res.query.category == "fuel"
    assert backend.calls == []


def test_rule_first_calls_llm_when_rule_parser_clarifies():
    utterance = "my tank is basically crying right now"
    backend = FakeLLMBackend(responses={utterance: '{"op":"find_stop","category":"fuel"}'})
    parser = LLMQueryParser(backend, mode="rule_first")
    res = parser.parse(utterance)
    assert res.source == "llm"
    assert res.query.op == "find_stop" and res.query.category == "fuel"
    assert len(backend.calls) == 1
    assert backend.calls[0]["has_grammar"] is True
    assert backend.calls[0]["max_tokens"] == 80


def test_llm_first_falls_back_on_forbidden_output_or_backend_error():
    bad = FakeLLMBackend(default='{"op":"find_stop","category":"fuel","detour_min":0.2}')
    p_bad = LLMQueryParser(bad, mode="llm_first")
    res = p_bad.parse("Find a gas station without backtracking.")
    assert res.source == "rule_fallback"
    assert res.used_fallback is True
    assert "forbidden_field:detour_min" in res.validation_errors
    assert res.query.op == "find_stop" and res.query.category == "fuel"

    err_backend = FakeLLMBackend(error="model unavailable")
    p_err = LLMQueryParser(err_backend, mode="llm_only")
    res_err = p_err.parse("Find a gas station without backtracking.")
    assert res_err.source == "llm_error"
    assert res_err.query.op == "clarify"
    assert any(e.startswith("backend_error:") for e in res_err.validation_errors)


def test_prompt_builders_include_no_think_and_functiongemma_developer_role():
    assert build_system_prompt(no_think=True).startswith("/no_think\n")
    prompt = build_system_prompt()
    for needle in (
        "top off",
        "no restroom needed",
        "put gas before food",
        "skip next stop",
        "remember max 8 min detour",
        "never emit 0 as a placeholder",
        "take a break sometime soon",
        "call my wife",
        "do not invent a stop",
    ):
        assert needle in prompt, needle
    fg = build_functiongemma_prompt("need gas")
    assert "<start_of_turn>developer" in fg
    assert "plan_action" in fg
    assert "need gas" in fg


def test_no_think_marker_is_also_appended_to_user_turn():
    backend = FakeLLMBackend(responses={"need gas /no_think": '{"op":"find_stop","category":"fuel"}'})
    parser = LLMQueryParser(backend, mode="llm_first", no_think=True)
    res = parser.parse("need gas")
    assert res.source == "llm"
    assert backend.calls[0]["user_text"] == "need gas /no_think"

    backend2 = FakeLLMBackend(responses={"need gas": '{"op":"find_stop","category":"fuel"}'})
    parser2 = LLMQueryParser(backend2, mode="llm_first", no_think=False)
    parser2.parse("need gas")
    assert backend2.calls[0]["user_text"] == "need gas"


def test_blank_utterance_returns_clarify_without_llm_call():
    for mode in ("rule_first", "llm_first", "llm_only"):
        for text in ("", "   \t\n"):
            backend = FakeLLMBackend(default='{"op":"find_stop","category":"fuel"}')
            parser = LLMQueryParser(backend, mode=mode)
            res = parser.parse(text)
            assert res.query.op == "clarify"
            assert res.source == "rule"
            assert res.validation_errors == []
            assert res.used_fallback is False
            assert backend.calls == []


def test_rule_first_grounding_guard_rejects_ungrounded_llm_proposal():
    # Rule parser clarifies; model invents a rest-area stop from chit-chat.
    cases = [
        ("We should probably take a break sometime soon.", '{"op":"find_stop","category":"rest_area"}'),
        ("Call my wife.", '{"op":"replace_stop","category":"restaurant"}'),
        ("How much farther to LA?", '{"op":"find_stop","category":"fuel"}'),
        ("Delete everything in my itinerary.", '{"op":"remove_stop"}'),
        ("We'll need a break at some point.", '{"op":"find_stop","category":"rest_area"}'),
    ]
    for text, payload in cases:
        backend = FakeLLMBackend(responses={text: payload})
        parser = LLMQueryParser(backend, mode="rule_first")
        res = parser.parse(text)
        assert res.query.op == "clarify", (text, res.query.op)
        assert res.source == "rule_fallback"
        assert res.used_fallback is True
        assert res.policy_guard is not None
        assert res.validation_errors == []
        assert len(backend.calls) == 1


def test_rule_first_grounding_guard_accepts_grounded_rescues():
    # End-to-end: the rule parser clarifies this phrase; the model's fuel
    # proposal is lexically grounded ("tank") and accepted.
    text = "my tank is basically crying right now"
    backend = FakeLLMBackend(responses={text: '{"op":"find_stop","category":"fuel"}'})
    res = LLMQueryParser(backend, mode="rule_first").parse(text)
    assert res.source == "llm"
    assert res.query.op == "find_stop" and res.query.category == "fuel"
    assert res.policy_guard is None

    # Helper-level grounded signals (independent of ongoing rule-parser breadth).
    grounded = [
        (Query(op="find_stop", category="fuel"), "Need to top off the tank."),
        (Query(op="find_stop", category="rest_area"), "Somewhere staffed to rest, it's late."),
        (Query(op="set_preference", preferences={"no_backtrack": True}), "Remember we'd rather not backtrack."),
        (Query(op="set_preference", preferences={"default_max_detour_min": 10}), "From now on, keep detours under 10 minutes."),
        (Query(op="clarify"), "Play some music."),
    ]
    for q, utterance in grounded:
        assert check_rule_first_grounding(q, utterance) == (True, None), utterance


def test_rule_first_grounding_guard_is_rule_first_only_and_helper_checks_signals():
    assert check_rule_first_grounding(Query(op="clarify"), "anything") == (True, None)
    ok, reason = check_rule_first_grounding(Query(op="find_stop", category="fuel"), "call my wife")
    assert ok is False and reason == "ungrounded_category:fuel"
    ok, reason = check_rule_first_grounding(Query(op="remove_stop"), "delete everything")
    assert ok is False and reason == "ungrounded_remove_op"

    # llm_first is unchanged: a schema-valid model proposal is not grounding-gated.
    text = "We should probably take a break sometime soon."
    backend = FakeLLMBackend(responses={text: '{"op":"find_stop","category":"rest_area"}'})
    res = LLMQueryParser(backend, mode="llm_first").parse(text)
    assert res.source == "llm"
    assert res.query.op == "find_stop" and res.query.category == "rest_area"


# ---------------------------------------------------------------------------
# voice
# ---------------------------------------------------------------------------

def test_voice_frontend_end_to_end_with_dry_run_backends():
    router, store, itinerary = _make_env()
    planner = RoadTripPlanner(router, store, Preferences())
    tts = DryRunTTSBackend()
    backend = FakeLLMBackend(default='{"op":"find_stop","category":"fuel"}')
    fe = VoiceFrontEnd(
        planner,
        stt=TextSTTBackend(),
        tts=tts,
        parser=LLMQueryParser(backend, mode="rule_first"),
    )
    turn = fe.handle_turn(itinerary, "Find a gas station without backtracking.")
    assert turn.plan_result.ok is True
    assert turn.parse_result.source == "rule"
    assert "Shell Exit 100" in turn.spoken_text
    assert tts.spoken == [turn.spoken_text]
    assert set(turn.timings_ms) >= {"stt_ms", "parse_ms", "plan_ms", "tts_ms", "total_ms"}


def test_format_spoken_response_handles_out_of_coverage_and_clarify():
    ooc = PlanResult(ok=False, op="find_stop", message="...", infeasible_reason="out_of_coverage")
    assert "route pack" in format_spoken_response(ooc).lower()
    clarify = PlanResult(ok=False, op="clarify", message="...", infeasible_reason="clarify")
    assert "what kind of stop" in format_spoken_response(clarify).lower()


# ---------------------------------------------------------------------------
# parser_bench
# ---------------------------------------------------------------------------

def test_parser_bench_rule_baseline_and_fake_llm():
    cases = load_scenario_cases()
    rule_summary = evaluate_parser(cases, None, name="rule")
    assert rule_summary["schema_valid_rate"] == 1.0
    assert rule_summary["op_accuracy"] == 1.0
    assert rule_summary["category_accuracy"] == 1.0

    fake = FakeLLMBackend(default='{"op":"find_stop","category":"fuel"}')
    llm_summary = evaluate_parser(
        [ParserEvalCase("c1", "need gas soon", "find_stop", "fuel", {"op": "find_stop"})],
        LLMQueryParser(fake, mode="llm_first"),
        name="fake-llm",
    )
    assert llm_summary["schema_valid_rate"] == 1.0
    assert llm_summary["op_accuracy"] == 1.0
    assert llm_summary["tokens_out_p50"] is not None
    assert llm_summary["latency_ms_p50"] == 12.5


def test_lenient_category_scoring_is_opt_in():
    assert normalize_category_for_scoring("restaurant", "food") == "food"
    assert normalize_category_for_scoring("fast_food", "food") == "food"
    assert normalize_category_for_scoring("cafe", "food") == "food"
    assert normalize_category_for_scoring("restaurant", "restaurant") == "restaurant"
    assert normalize_category_for_scoring("restaurant", None) == "restaurant"
    assert normalize_category_for_scoring(None, "food") is None

    cases = [ParserEvalCase("c1", "somewhere to eat", "find_stop", "food")]
    fake = FakeLLMBackend(default='{"op":"find_stop","category":"restaurant"}')
    strict = evaluate_parser(cases, LLMQueryParser(fake, mode="llm_first"), name="strict")
    lenient = evaluate_parser(
        cases,
        LLMQueryParser(fake, mode="llm_first"),
        name="lenient",
        lenient_categories=True,
    )
    assert strict["category_accuracy"] == 0.0
    assert lenient["category_accuracy"] == 1.0
    # Default metric definition is untouched: strict scoring remains the default.
    default = evaluate_parser(cases, LLMQueryParser(fake, mode="llm_first"), name="default")
    assert default["category_accuracy"] == 0.0


def test_check_simulator_invariants_with_adversarial_llm_output():
    router, store, _ = _make_env()
    sim = DriveSimulator(router, store, Preferences(), origin=ORIGIN, destination=DEST, depart="08:00")
    bad = FakeLLMBackend(default=json.dumps({"op": "nuke_itinerary", "detour_min": 0.0}))
    report = check_simulator_invariants(
        sim,
        LLMQueryParser(bad, mode="llm_first"),
        [
            "Find a gas station without backtracking.",
            "Remove our next stop.",
            "maybe stop sometime",
        ],
    )
    assert report["ok"] is True
    assert report["violations"] == []
    assert report["sources"]["rule_fallback"] == 3
