"""Offline tests for deterministic STT transcript normalization.

Every rule is exercised in isolation (with all other rules disabled), then the
full pipeline is checked for idempotence, non-interference with clean sentences,
negation preservation, and no-op returns.
"""

from __future__ import annotations

import pytest

from roadtrip.parser import parse
from roadtrip.stt_normalize import list_rules, normalize_transcript

ALL_RULES = [r["name"] for r in list_rules()]


def only(rule: str, text: str) -> str:
    """Apply just one named rule (proves each rule works on its own)."""
    disabled = [n for n in ALL_RULES if n != rule]
    return normalize_transcript(text, disabled_rules=disabled)


def test_rule_registry_is_stable_and_nonempty():
    rules = list_rules()
    assert len(rules) == 36
    names = [r["name"] for r in rules]
    assert names == ALL_RULES
    assert len(set(names)) == len(names)
    assert all(r["description"] for r in rules)


# Each entry: (rule_name, input, expected_isolated_output)
RULE_CASES = [
    ("whitespace_unicode", "  Find\u2019s a gas station \u2014 now  ", "Find's a gas station - now"),
    ("contraction_apostrophes", "we dont need it", "we don't need it"),
    ("rest_room_compound", "rest room 10 minutes ahead", "restroom 10 minutes ahead"),
    ("bathroom_compound", "find a bath room ahead", "find a bathroom ahead"),
    ("washroom_compound", "find a wash room ahead", "find a washroom ahead"),
    ("too_let_toilet", "need the too-let", "need the toilet"),
    ("mini_mart_compound", "at a mini mart", "at a mini-mart"),
    ("minimum_art_minimart", "at a minimum art", "at a mini-mart"),
    ("guess_station_gas", "is there a guess station", "is there a gas station"),
    ("guess_after_request_verb_gas", "then get guess", "then get gas"),
    ("just_guess_ending_gas", "just guess", "just gas"),
    ("be_for_before_temporal", "find gas be for 2 pm", "find gas before 2 pm"),
    ("comes_be_for_before", "coffee comes be for fuel", "coffee comes before fuel"),
    ("a_head_ahead", "rest area a head", "rest area ahead"),
    ("with_and_within", "eat with and zero point five minutes", "eat within zero point five minutes"),
    ("eye_five_interstate", "off eye five", "off I-5"),
    ("next_stuff_stop", "remove our next stuff", "remove our next stop"),
    ("gas_stuff_stop", "the gas stuff before", "the gas stop before"),
    ("food_stamp_stop", "the food stamp", "the food stop"),
    ("coffee_chop_shop", "a coffee chop", "a coffee shop"),
    ("refeel_refuel", "we need to refeel", "we need to refuel"),
    ("hear_here_context", "lunch around hear", "lunch around here"),
    ("ware_where_context", "ahead ware we can eat", "ahead where we can eat"),
    ("minuets_minutes", "4 minuets off the freeway", "4 minutes off the freeway"),
    ("minits_mins_minutes", "10 minits", "10 minutes"),
    ("every_to_two", "every to hours", "every two hours"),
    ("know_restroom_no", "know restroom needed", "no restroom needed"),
    ("from_know_from_now", "from know on", "from now on"),
    (
        "negation_clause_comma",
        "we don't need a restroom just gas",
        "we don't need a restroom, just gas",
    ),
    (
        "negation_not_looking_comma",
        "we're not looking for parking we need gas",
        "we're not looking for parking, we need gas",
    ),
    ("comming_coming", "rest stop comming up", "rest stop coming up"),
    ("take_a_brake_break", "we can take a brake", "we can take a break"),
    ("exxit_exit", "near the next exxit", "near the next exit"),
    ("root_route_context", "station along the root", "station along the route"),
    ("opshuns_options", "three other food opshuns", "three other food options"),
    ("ellectric_electric", "the ellectric car", "the electric car"),
]


@pytest.mark.parametrize("rule,text,expected", RULE_CASES, ids=[c[0] for c in RULE_CASES])
def test_each_rule_in_isolation(rule, text, expected):
    assert only(rule, text) == expected


def test_every_rule_has_a_test_case():
    tested = {case[0] for case in RULE_CASES}
    assert tested == set(ALL_RULES)


# ------------------------------------------------------------------ full pipeline

@pytest.mark.parametrize(
    "text,expected",
    [
        (
            "find a gas station know restroom needed",
            "find a gas station no restroom needed",
        ),
        (
            "we don't need a restroom just guess",
            "we don't need a restroom, just gas",
        ),
        (
            "we're not looking for parking we need guess",
            "we're not looking for parking, we need gas",
        ),
        (
            "we don't want coffee find us lunch instead",
            "we don't want coffee, find us lunch instead",
        ),
        (
            "get guess first then find somewhere to eat",
            "get gas first then find somewhere to eat",
        ),
        (
            "reorder the stop so we eat first then get guess",
            "reorder the stop so we eat first then get gas",
        ),
        (
            "we dont need a restroom just gets",  # 'gets' is left as a documented limitation
            "we don't need a restroom, just gets",
        ),
        (
            "find somewhere to eat with and zero point five minutes off the highway",
            "find somewhere to eat within zero point five minutes off the highway",
        ),
        (
            "find somewhere to eat with in zero point five minutes off the highway",
            "find somewhere to eat within zero point five minutes off the highway",
        ),
        (
            "the gas stuff before the food stamp",
            "the gas stop before the food stop",
        ),
        (
            "remove our next stuff",
            "remove our next stop",
        ),
        (
            "find a gas station for two pm without backtracking",
            "find a gas station for two pm without backtracking",
        ),
        (
            "find gas be for 2 pm",
            "find gas before 2 pm",
        ),
        (
            "grab some snacks and drinks at a minimum art",
            "grab some snacks and drinks at a mini-mart",
        ),
        (
            "remember we stop every ninety minuets",
            "remember we stop every ninety minutes",
        ),
        (
            "from now on plan a break every to hours",
            "from now on plan a break every two hours",
        ),
        (
            "plan a break every ninety minutes from know",
            "plan a break every ninety minutes from now",
        ),
        (
            "swap our upcoming stop for a coffee chop",
            "swap our upcoming stop for a coffee shop",
        ),
        (
            "where can we get lunch around hear",
            "where can we get lunch around here",
        ),
        (
            "is there a diner ahead ware we can eat",
            "is there a diner ahead where we can eat",
        ),
        (
            "need to use the too-let, where's the nearest one?",
            "need to use the toilet, where's the nearest one?",
        ),
        (
            "look for a fast charger for the ellectric car",
            "look for a fast charger for the electric car",
        ),
        (
            "change the minuets to hours",
            "change the minutes to hours",  # not 'every to', so only minuets fixed
        ),
        (
            "i need to fill up where's the nearest guess",
            "i need to fill up where's the nearest gas",
        ),
        (
            "skipping our next stuff",
            "skipping our next stop",
        ),
        (
            "look for a rest room 10 minutes ahead",
            "look for a restroom 10 minutes ahead",
        ),
        (
            "find a rest stop a head",
            "find a rest stop ahead",
        ),
        (
            "is there a place to park near the next exxit",
            "is there a place to park near the next exit",
        ),
        (
            "look for a water station along the root",
            "look for a water station along the route",
        ),
        (
            "find coffee and then a restroom",
            "find coffee and then a restroom",
        ),
        (
            "find a gas station off eye five",
            "find a gas station off I-5",
        ),
    ],
)
def test_pipeline_measured_examples(text, expected):
    assert normalize_transcript(text) == expected


# ------------------------------------------------------------------ idempotence

@pytest.mark.parametrize(
    "text",
    [c[1] for c in RULE_CASES]
    + [
        "find a gas station know restroom needed",
        "we don't need a restroom just guess",
        "with and zero point five minutes off I-5",
        "from now on plan a break every to hours",
        "a head head ahead",
        "replace our next stuff",
        "  spaced   out  ",
    ],
)
def test_idempotence(text):
    once = normalize_transcript(text)
    twice = normalize_transcript(once)
    assert twice == once


# ---------------------------------------------------- non-interference / ambiguity

@pytest.mark.parametrize(
    "text",
    [
        "find a gas station about twenty minutes ahead without backtracking",
        "find somewhere to eat no more than five minutes off the highway",
        "we need a restroom in the next thirty minutes without backtracking",
        "find a vegetarian restaurant with restrooms within five minutes off the highway",
        "find a coffee shop in the next thirty minutes without backtracking",
        "let's eat first and get gas afterward",
        "replace our next stop with a gas station",
        "remove our next stop",
        "reorder the stops so we eat first then get gas",
        "find a gas station before two pm without backtracking",
        "we don't need a restroom, just gas.",
        "somewhere to eat that is not vegetarian — we want meat.".replace("\u2014", "-"),
        "we don't want coffee, find us lunch instead",
        "find food no vegetarian requirement",
        "any rest stop, but we don't need a bathroom",
        "i need to fill up where's the nearest gas",
        "put the gas stop before the food stop",
        "find coffee and then a restroom",
        "is there a rest stop coming up soon",
        "take a break at a rest area",
        "find a drinking fountain ahead",
        "swap our upcoming stop for a rest area",
        "we are not looking for parking, we need gas.",
        "please stop every ninety minutes from now on",
        "find a gas station — no restroom needed.".replace("\u2014", "-"),
        "find somewhere to eat, no more than 5 minutes off the highway.",
        "is there a rest stop with vending machines ahead",
        "we need a rest area within the next 90 minutes",
    ],
)
def test_clean_sentences_are_untouched(text):
    assert normalize_transcript(text) == text


@pytest.mark.parametrize(
    "text,expected",
    [
        ("make a guess", "make a guess"),
        ("i guess so", "i guess so"),
        ("guess what", "guess what"),
        ("i can hear you", "i can hear you"),
        ("hear me out", "hear me out"),
        ("software works", "software works"),
        ("warehouse nearby", "warehouse nearby"),
        ("this will be for lunch", "this will be for lunch"),
        ("we will be for dinner at six", "we will be for dinner at six"),
        ("a head injury", "a head injury"),
        ("a head start", "a head start"),
        ("brake the car", "brake the car"),
        ("pull the parking brake", "pull the parking brake"),
        ("the root cause", "the root cause"),
        ("tea with and cake", "tea with and cake"),
        ("with and without stops", "with and without stops"),
        ("postage stamp", "postage stamp"),
        ("we know a place ahead", "we know a place ahead"),
        ("rest stop ahead", "rest stop ahead"),
        ("rest area ahead", "rest area ahead"),
        ("every two hours", "every two hours"),
        ("take a break", "take a break"),
        ("coffee shop ahead", "coffee shop ahead"),
        ("I-5 northbound", "I-5 northbound"),
    ],
)
def test_ambiguous_words_are_not_rewritten(text, expected):
    assert normalize_transcript(text) == expected


def test_curly_apostrophe_in_negation_becomes_straight():
    assert normalize_transcript("we don\u2019t need a restroom") == "we don't need a restroom"


# ------------------------------------------------------------------ negation

def test_negation_cue_restored_after_know():
    out = normalize_transcript("find a gas station know restroom needed")
    assert "no restroom needed" in out
    q = parse(out)
    assert q.category == "fuel"
    assert q.require_restroom is None


def test_negated_restroom_with_guess_repair_keeps_parse():
    out = normalize_transcript("we don't need a restroom just guess")
    assert out == "we don't need a restroom, just gas"
    q = parse(out)
    assert q.op == "find_stop"
    assert q.category == "fuel"
    assert q.require_restroom is None


def test_not_looking_for_parking_repair_keeps_parse():
    out = normalize_transcript("we're not looking for parking we need guess")
    assert out == "we're not looking for parking, we need gas"
    q = parse(out)
    assert q.op == "find_stop"
    assert q.category == "fuel"


def test_negated_coffee_repair_keeps_parse():
    out = normalize_transcript("we don't want coffee find us lunch instead")
    assert out == "we don't want coffee, find us lunch instead"
    q = parse(out)
    assert q.op == "find_stop"
    assert q.category == "food"


def test_missing_apostrophe_negation_is_restored():
    out = normalize_transcript("find food we dont need a rest room")
    assert out == "find food we don't need a restroom"
    q = parse(out)
    assert q.category == "food"
    assert q.require_restroom is None


def test_negated_vegetarian_text_is_unchanged_by_rules():
    text = "somewhere to eat that is not vegetarian we want meat"
    assert normalize_transcript(text) == text


def test_sequence_negation_style_preserved():
    assert normalize_transcript("don't want coffee get us lunch instead") == (
        "don't want coffee, get us lunch instead"
    )


# ------------------------------------------------------------------ api / no-op

@pytest.mark.parametrize("text", ["", "   ", None])
def test_empty_inputs_return_empty_string(text):
    assert normalize_transcript(text) == ""


def test_noop_returns_same_string_for_clean_text():
    text = "find a gas station about twenty minutes ahead without backtracking"
    assert normalize_transcript(text) == text
    assert normalize_transcript(text) is not None


def test_disable_all_rules_returns_input_verbatim():
    text = "  don\u2019t   rest room guess station  "
    result = normalize_transcript(text, disabled_rules=ALL_RULES)
    assert result == text


def test_disable_single_rule():
    text = "rest room ahead"
    assert normalize_transcript(text, disabled_rules=["rest_room_compound"]) == text
    assert normalize_transcript(text) == "restroom ahead"


def test_unknown_disabled_rule_raises():
    with pytest.raises(ValueError):
        normalize_transcript("text", disabled_rules=["not_a_rule"])


def test_non_string_raises_type_error():
    with pytest.raises(TypeError):
        normalize_transcript(123)  # type: ignore[arg-type]
