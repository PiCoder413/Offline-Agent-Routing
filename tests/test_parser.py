import pytest

from roadtrip.parser import parse


@pytest.mark.parametrize(
    "text,expected",
    [
        (
            "Find a gas station about 20 minutes ahead without backtracking.",
            {"op": "find_stop", "category": "fuel", "lookahead_min": 20.0, "no_backtrack": True, "max_detour_min": None},
        ),
        (
            "Find somewhere to eat, but don't take us more than five minutes off the highway.",
            {"op": "find_stop", "category": "food", "max_detour_min": 5.0, "lookahead_min": None},
        ),
        (
            "Find a stop with restrooms and vegetarian food.",
            {"op": "find_stop", "category": "food", "require_restroom": True, "require_vegetarian": True},
        ),
        (
            "Replace our next stop with something more convenient.",
            {"op": "replace_stop", "category": None},
        ),
        (
            "Replace our next stop with a gas station.",
            {"op": "replace_stop", "category": "fuel"},
        ),
        (
            "Remove our next stop.",
            {"op": "remove_stop", "category": None},
        ),
        (
            "Avoid going into downtown if possible.",
            {"op": "clarify"},
        ),
        (
            "Find a well-equipped, preferably staffed rest stop because it's getting dark.",
            {"op": "find_stop", "category": "rest_area", "prefer_staffed": True},
        ),
        (
            "We need to reach our hotel before 9 PM, so rearrange the stops accordingly.",
            {"op": "reorder_stops", "arrive_by_min": 21 * 60, "precedences": []},
        ),
        (
            "Find somewhere with multiple nearby food options in case one is closed.",
            {"op": "find_stop", "category": "food", "min_alternatives": 2, "prefer_cluster": True},
        ),
        (
            "Remember that we prefer stopping approximately every two hours.",
            {"op": "set_preference", "preferences": {"stop_every_min": 120}},
        ),
        (
            "Find a restroom ahead.",
            {"op": "find_stop", "category": "restroom"},
        ),
        (
            "Find coffee within 3 minutes off the highway.",
            {"op": "find_stop", "category": "cafe", "max_detour_min": 3.0},
        ),
        (
            "Find somewhere to eat in the next 45 minutes, no more than 10 minutes off the highway.",
            {"op": "find_stop", "category": "food", "lookahead_min": 45.0, "max_detour_min": 10.0},
        ),
        (
            "Find a gas station within 1 minute of the highway.",
            {"op": "find_stop", "category": "fuel", "max_detour_min": 1.0},
        ),
    ],
)
def test_parse_single_stop_requests(text, expected):
    q = parse(text)
    for key, value in expected.items():
        assert getattr(q, key) == value, f"{key}: {getattr(q, key)!r} != {value!r} (from {text!r})"


def test_parse_sequence_eat_then_gas():
    q = parse("Let's eat first and get gas afterward.")
    assert q.op == "find_sequence"
    assert [s.category for s in q.steps] == ["food", "fuel"]
    assert all(s.op == "find_stop" for s in q.steps)


def test_parse_sequence_gas_first():
    q = parse("Get gas first, then something to eat.")
    assert q.op == "find_sequence"
    assert [s.category for s in q.steps] == ["fuel", "food"]


def test_parse_sequence_gas_after_eating():
    q = parse("We should get gas after we eat.")
    assert q.op == "find_sequence"
    assert [s.category for s in q.steps] == ["food", "fuel"]


def test_parse_reorder_precedence():
    q = parse("Rearrange the stops so we eat first and get gas afterward.")
    assert q.op == "reorder_stops"
    assert q.precedences == [("food", "fuel")]


def test_parse_propagates_constraints_to_sequence_steps():
    q = parse("Let's eat first and get gas afterward, no more than 4 minutes off the highway.")
    assert q.op == "find_sequence"
    assert q.steps[0].max_detour_min == 4.0
    assert q.steps[1].max_detour_min == 4.0


def test_parse_keeps_defaults_for_ambiguous_text():
    q = parse("Find somewhere nice.")
    assert q.op == "clarify"
    assert q.clarify_reason
