"""Deterministic planner tests using a straight-line router and an in-memory store."""

import pytest

from fakes import StraightLineRouter, make_store, poi
from roadtrip.geo import haversine_km
from roadtrip.hours import minutes_from_clock
from roadtrip.models import Itinerary, Query, Stop
from roadtrip.planner import Preferences, RoadTripPlanner

ORIGIN = (36.0, -120.0)
DEST = (35.8, -120.0)


@pytest.fixture
def router():
    return StraightLineRouter(speed_kmh=60.0, circuity=1.2)


def _pois():
    return [
        poi("fuel:good", "Good Fuel", "fuel", 35.96, -120.0005, exit_osm_id=100, exit_ref="100"),
        poi("fuel:near", "Near Fuel", "fuel", 35.98, -120.004, exit_osm_id=100, exit_ref="100"),
        poi("fuel:behind", "Behind Fuel", "fuel", 36.01, -120.0, exit_osm_id=103, exit_ref="103"),
        poi("fuel:far", "Far Fuel", "fuel", 35.95, -120.04, exit_osm_id=104, exit_ref="104"),
        poi("food:exitrest", "Exit Diner", "restaurant", 35.995, -120.0002, exit_osm_id=102, exit_ref="102"),
        poi("food:veg", "Veg Diner", "restaurant", 35.985, -120.0003, vegetarian=True, restroom=True,
            exit_osm_id=101, exit_ref="101"),
        poi("food:plain", "Plain Diner", "restaurant", 35.99, -120.0002, exit_osm_id=101, exit_ref="101"),
        poi("rest:area", "Rest Area", "rest_area", 35.94, -120.0, restroom=True, exit_osm_id=102, exit_ref="102"),
    ]


EXITS = [
    {"osm_id": 100, "ref": "100", "lat": 35.97, "lon": -120.0},
    {"osm_id": 101, "ref": "101", "lat": 35.985, "lon": -120.0},
    {"osm_id": 102, "ref": "102", "lat": 35.995, "lon": -120.0},
    {"osm_id": 103, "ref": "103", "lat": 36.01, "lon": -120.0},
    {"osm_id": 104, "ref": "104", "lat": 35.95, "lon": -120.04},
]


@pytest.fixture
def store():
    return make_store(_pois(), EXITS)


def make_itin(depart="08:00", pending=()):
    return Itinerary(
        stops=[Stop("origin", *ORIGIN, kind="origin"), *pending, Stop("dest", *DEST, kind="destination")],
        depart_min=minutes_from_clock(depart),
    )


def planner(router, store, **prefs):
    return RoadTripPlanner(router, store, Preferences(**prefs))


# --------------------------------------------------------------------------- #
# Retrieval, detour math, backtracking
# --------------------------------------------------------------------------- #
def test_find_fuel_chooses_smallest_detour_and_never_backtracks(router, store):
    res = planner(router, store).find_stop(make_itin(), Query(category="fuel"))
    assert res.ok
    assert res.selected[0].poi.id == "fuel:good"
    ids = [c.poi.id for c in res.selected + res.alternatives]
    assert "fuel:near" in ids
    assert "fuel:behind" not in ids and "fuel:far" not in ids
    for c in res.selected + res.alternatives:
        assert c.detour_min <= 5.0 + 1e-6
        assert c.along_km >= 0.0
    assert res.itinerary_after is not None and len(res.itinerary_after.stops) == 3
    assert res.itinerary_after.stops[1].poi_id == "fuel:good"
    assert res.verification is not None and res.verification.ok


def test_detour_formula_matches_straight_line_reference(router):
    store = make_store([poi("fuel:near", "Near Fuel", "fuel", 35.98, -120.004)], EXITS)
    res = planner(router, store).find_stop(make_itin(), Query(category="fuel", max_detour_min=5.0))
    assert res.ok
    p = (35.98, -120.004)
    circuity = router.circuity
    expected = (haversine_km(ORIGIN, p) + haversine_km(p, DEST) - haversine_km(ORIGIN, DEST)) * circuity
    # circuity cancels in the hour->minute conversion at 60 km/h: detour_min = delta_km * 1.2
    assert res.selected[0].detour_min == pytest.approx(expected, abs=1e-6)
    # 0.36 km off the highway -> ~0.04 min of marginal detour at 60 km/h
    assert res.selected[0].detour_min == pytest.approx(0.039, abs=0.01)
    assert res.selected[0].t_from_anchor_s is not None


def test_poi_behind_origin_is_rejected_as_backtrack(router):
    store = make_store([poi("fuel:behind", "Behind Fuel", "fuel", 36.01, -120.0)], EXITS)
    res = planner(router, store).find_stop(make_itin(), Query(category="fuel", max_detour_min=5.0))
    assert not res.ok
    assert "backtrack" in (res.infeasible_reason or "")
    assert res.infeasible_reason != "verification_failed"


def test_detour_limit_is_hard(router):
    # A fuel stop just ahead but 0.36 km off the highway: the coarse out-and-back
    # estimate (~1.4 min) passes the 0.3 min cap thanks to coarse slack, but the
    # exact matrix detour (~0.37 min) must fail and be surfaced honestly.
    edge = (35.999457, -119.996003)
    only_edge = make_store([poi("fuel:edge", "Edge Fuel", "fuel", *edge, exit_osm_id=104)], EXITS)
    res = planner(router, only_edge, default_max_detour_min=0.3).find_stop(make_itin(), Query(category="fuel"))
    assert not res.ok
    assert "detour_exceeds_max" in (res.infeasible_reason or "")
    expected = (haversine_km(ORIGIN, edge) + haversine_km(edge, DEST) - haversine_km(ORIGIN, DEST)) * 1.2
    assert expected > 0.3
    # the closest rejected option is surfaced for an honest explanation
    assert res.rejected_top
    assert res.rejected_top[0].detour_min == pytest.approx(expected, abs=1e-6)


def test_lookahead_window_limits_candidates(router, store):
    # window of 1 minute at 60 km/h (1.2 km with circuity) -> only POIs very near the origin
    res = planner(router, store).find_stop(make_itin(), Query(category="fuel", lookahead_min=1.0))
    assert not res.ok
    res2 = planner(router, store).find_stop(make_itin(), Query(category="fuel", lookahead_min=12.0))
    assert res2.ok
    assert res2.selected[0].t_from_anchor_s / 60.0 <= 12.0 + 0.05


# --------------------------------------------------------------------------- #
# Structured attribute constraints
# --------------------------------------------------------------------------- #
def test_require_vegetarian_filters_unknown_tags(router, store):
    res = planner(router, store).find_stop(make_itin(), Query(category="food", require_vegetarian=True))
    assert res.ok
    assert res.selected[0].poi.id == "food:veg"
    assert "vegetarian_verified" in res.selected[0].flags
    ids = [c.poi.id for c in res.selected + res.alternatives]
    assert "food:plain" not in ids and "food:exitrest" not in ids


def test_require_vegetarian_infeasible_when_no_verified_option(router):
    store = make_store([poi("food:plain", "Plain Diner", "restaurant", 35.99, -120.0002)], EXITS)
    res = planner(router, store).find_stop(make_itin(), Query(category="food", require_vegetarian=True))
    assert not res.ok
    assert "vegetarian_unknown" in (res.infeasible_reason or "")


def test_require_restroom_accepts_poi_or_exit_cluster(router, store):
    res = planner(router, store).find_stop(
        make_itin(), Query(category="food", require_restroom=True, min_alternatives=1), apply=False
    )
    assert res.ok
    cands = {c.poi.id: c for c in res.selected + res.alternatives}
    # Exit Diner has no restroom tag itself, but shares exit 102 with a rest area
    assert "restroom_at_exit" in cands["food:exitrest"].flags
    # Veg Diner is tagged with toilets=yes
    assert "restroom_here" in cands["food:veg"].flags


def test_min_alternatives_uses_exit_cluster(router, store):
    # exit 101 has two restaurants (Veg Diner + Plain Diner), exit 102 only one
    res = planner(router, store).find_stop(make_itin(), Query(category="food", min_alternatives=2))
    assert res.ok
    assert res.selected[0].cluster_size >= 2
    assert res.selected[0].poi.exit_osm_id == 101

    # rest areas never have 2 alternatives in this fixture
    res2 = planner(router, store).find_stop(make_itin(), Query(category="rest_area", min_alternatives=2))
    assert not res2.ok
    assert "too_few_alternatives" in (res2.infeasible_reason or "")


def test_known_closed_at_arrival_is_rejected(router):
    store = make_store(
        [poi("food:closed", "Night Diner", "restaurant", 35.98, -120.0002, opening_hours="Mo-Fr 18:00-22:00")],
        EXITS,
    )
    # itinerary departs 08:00 (Monday); predicted arrival ~08:02 -> closed
    res = planner(router, store).find_stop(make_itin(), Query(category="food"))
    assert not res.ok
    assert "closed_at_arrival" in (res.infeasible_reason or "")

    store2 = make_store(
        [poi("food:open", "Day Diner", "restaurant", 35.98, -120.0002, opening_hours="Mo-Fr 06:00-20:00")],
        EXITS,
    )
    res2 = planner(router, store2).find_stop(make_itin(), Query(category="food"))
    assert res2.ok
    assert res2.selected[0].open_status == "open"


def test_missing_opening_hours_is_flagged_not_rejected(router):
    store = make_store([poi("food:x", "Mystery Diner", "restaurant", 35.98, -120.0002)], EXITS)
    res = planner(router, store).find_stop(make_itin(), Query(category="food"))
    assert res.ok
    assert res.selected[0].open_status == "unknown"
    assert "hours_missing" in res.selected[0].flags


# --------------------------------------------------------------------------- #
# Multi-stop operations
# --------------------------------------------------------------------------- #
def test_find_sequence_food_then_fuel(router, store):
    q = Query(op="find_sequence", steps=[Query(category="food"), Query(category="fuel")])
    res = planner(router, store).execute(make_itin(), q)
    assert res.ok
    # Plain Diner shares exit 101 with two other restaurants (cluster bonus), while
    # Exit Diner's exit has only the rest area -> Plain Diner wins the tie-break.
    assert [c.poi.id for c in res.selected] == ["food:plain", "fuel:good"]
    stops = res.itinerary_after.stops
    assert [s.kind for s in stops] == ["origin", "stop", "stop", "destination"]
    assert stops[1].role == "food" and stops[2].role == "fuel"
    assert res.verification is not None and res.verification.ok


def test_find_sequence_step_verification_failure_keeps_details(router, store):
    q = Query(
        op="find_sequence",
        steps=[Query(category="food", arrive_by_min=minutes_from_clock("08:05")), Query(category="fuel")],
    )
    res = planner(router, store).execute(make_itin(), q)
    assert not res.ok
    assert res.infeasible_reason == "verification_failed"
    assert res.verification is not None and not res.verification.ok


def test_reorder_without_precedence_picks_route_optimal_order(router, store):
    pending = [
        Stop("Good Fuel", 35.96, -120.0005, role="fuel", duration_min=5),
        Stop("Veg Diner", 35.985, -120.0003, role="food", duration_min=30),
    ]
    res = planner(router, store).execute(make_itin(pending=pending), Query(op="reorder_stops"))
    assert res.ok
    # diner is further north than the fuel stop -> visiting it before doubling back is shorter
    assert [s.name for s in res.itinerary_after.stops[1:-1]] == ["Veg Diner", "Good Fuel"]


def test_reorder_respects_precedence_and_deadline(router, store):
    pending = [
        Stop("Good Fuel", 35.96, -120.0005, role="fuel", duration_min=5),
        Stop("Veg Diner", 35.985, -120.0003, role="food", duration_min=30),
    ]
    q = Query(op="reorder_stops", precedences=[("fuel", "food")])
    res = planner(router, store).execute(make_itin(pending=pending), q)
    assert res.ok
    assert [s.name for s in res.itinerary_after.stops[1:-1]] == ["Good Fuel", "Veg Diner"]

    # impossible deadline: must refuse and explain rather than silently miss it
    q_tight = Query(op="reorder_stops", arrive_by_min=minutes_from_clock("08:50"))
    res2 = planner(router, store).execute(make_itin(pending=pending), q_tight)
    assert not res2.ok
    assert res2.infeasible_reason == "deadline_infeasible"
    assert "late" in res2.message or "deadline" in res2.message
    assert res2.itinerary_after.stops == make_itin(pending=pending).stops

    # feasible deadline: verified on the re-routed itinerary
    q_ok = Query(op="reorder_stops", arrive_by_min=minutes_from_clock("09:10"))
    res3 = planner(router, store).execute(make_itin(pending=pending), q_ok)
    assert res3.ok
    check = res3.verification.checks["destination_deadline"]
    assert check["slack_min"] >= 0
    assert res3.verification.ok


def test_replace_stop_swaps_in_a_better_option(router, store):
    pending = [Stop("Near Fuel", 35.98, -120.004, role="fuel", duration_min=5, poi_id="fuel:near")]
    res = planner(router, store).execute(make_itin(pending=pending), Query(op="replace_stop", category="fuel"))
    assert res.ok and res.op == "replace_stop"
    assert res.itinerary_after.stops[1].name == "Good Fuel"
    assert len(res.itinerary_after.stops) == 3


def test_remove_stop(router, store):
    pending = [Stop("Near Fuel", 35.98, -120.004, role="fuel", duration_min=5, poi_id="fuel:near")]
    res = planner(router, store).execute(make_itin(pending=pending), Query(op="remove_stop"))
    assert res.ok
    assert len(res.itinerary_after.stops) == 2


def test_unknown_operation_and_clarify(router, store):
    res = planner(router, store).execute(make_itin(), Query(op="clarify", clarify_reason="ambiguous"))
    assert not res.ok and res.op == "clarify"
    res2 = planner(router, store).execute(make_itin(), Query(op="teleport"))
    assert not res2.ok and res2.infeasible_reason == "unsupported_op"
