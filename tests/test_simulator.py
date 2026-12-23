"""Offline tests for the scripted multi-turn drive simulator."""

from __future__ import annotations

import pytest

from fakes import StraightLineRouter, make_store, poi
from roadtrip import routepack
from roadtrip.geo import Polyline
from roadtrip.hours import minutes_from_clock
from roadtrip.models import Itinerary, Poi, Query, Stop
from roadtrip.planner import Preferences
from roadtrip.routepack import RoutePackStore
from roadtrip.simulator import DriveSimulator, run_script

ORIGIN = (36.0, -120.0)
DEST = (35.8, -120.0)

EXITS = [
    {"osm_id": 100, "ref": "100", "lat": 35.96, "lon": -120.0},
    {"osm_id": 101, "ref": "101", "lat": 35.92, "lon": -120.0},
    {"osm_id": 102, "ref": "102", "lat": 35.94, "lon": -120.0},
    {"osm_id": 103, "ref": "103", "lat": 35.86, "lon": -120.0},
]


def _route_pois() -> list[Poi]:
    return [
        poi("fuel:good", "Good Fuel", "fuel", 35.96, -120.0002, exit_osm_id=100, exit_ref="100"),
        poi("fuel:later", "Later Fuel", "fuel", 35.86, -120.0005, exit_osm_id=103, exit_ref="103"),
        poi("fuel:behind", "Behind Fuel", "fuel", 36.01, -120.0, exit_osm_id=100, exit_ref="100"),
        poi("food:diner", "Route Diner", "restaurant", 35.92, -120.0004, exit_osm_id=101, exit_ref="101"),
        poi("food:veg", "Veg Diner", "restaurant", 35.90, -120.0003, vegetarian=True,
            restroom=True, exit_osm_id=101, exit_ref="101"),
        poi("rest:area", "Rest Area", "rest_area", 35.88, -120.0, restroom=True, exit_osm_id=101, exit_ref="101"),
    ]


@pytest.fixture
def router():
    return StraightLineRouter(speed_kmh=60.0, circuity=1.2)


@pytest.fixture
def store():
    return make_store(_route_pois(), EXITS)


def _sim(router, store, **kw):
    return DriveSimulator(
        router, store, Preferences(**kw.pop("prefs", {})),
        origin=ORIGIN, destination=DEST, depart="08:00", **kw,
    )


def _osm(id, name, category, lat, lon, **kw):
    tags = kw.pop("tags", {})
    return Poi(
        key=None, id=id, source="osm", name=name, category=category, lat=lat, lon=lon,
        opening_hours=kw.pop("opening_hours", None), vegetarian=kw.pop("vegetarian", None),
        vegan=None, restroom=kw.pop("restroom", None), brand=None,
        exit_osm_id=kw.pop("exit_osm_id", None), exit_ref=kw.pop("exit_ref", None),
        updated_at="2026-01-01T00:00:00Z", tags=tags, **kw,
    )


def _make_pack(tmp_path, name: str, points, pois, buffer_km: float = 1.0) -> RoutePackStore:
    path = tmp_path / f"{name}.sqlite"
    conn = routepack.connect(path)
    routepack.set_meta(conn, "schema_version", routepack.SCHEMA_VERSION)
    routepack.set_meta(conn, "buffer_km", buffer_km)
    routepack.set_meta(conn, "polyline_points", points)
    pl = Polyline(points)
    for p in pois:
        routepack.add_osm_place(conn, p, pl)
    conn.commit()
    conn.close()
    return RoutePackStore(path)


# --------------------------------------------------------------------------- #
# Core scripted drive flow
# --------------------------------------------------------------------------- #
def test_drive_find_advance_skip_and_next_turn(router, store):
    result = run_script(
        router, store,
        [
            {"turn": "Find a gas station about 20 minutes ahead without backtracking."},
            {"drive_past_next_stop": True, "buffer_km": 0.5},
            {"turn": "Find somewhere to eat."},
        ],
        origin=ORIGIN, destination=DEST, depart="08:00",
    )
    assert result.ok, result.violations
    e0, e1, e2 = result.events
    assert e0.kind == "utterance" and e0.plan.ok and e0.applied
    assert e0.plan.selected[0].poi.category == "fuel"
    fuel_name = e0.plan.selected[0].poi.name
    assert e1.kind == "drive" and fuel_name in e1.skipped_stops
    assert e2.kind == "utterance" and e2.plan.ok and e2.applied
    assert e2.plan.selected[0].poi.category == "restaurant"
    # Fuel stop was skipped; only the new food stop remains pending.
    pending = result.itinerary.stops[1:-1]
    assert len(pending) == 1 and pending[0].role == "food"
    assert result.itinerary.destination.name == "Destination"
    assert result.clock_min > minutes_from_clock("08:00")
    assert result.position_km > 0


def test_failed_clarify_and_dry_run_never_mutate_itinerary(router, store):
    sim = _sim(router, store)
    start_stops = sim.itinerary.stops

    e_clarify = sim.turn("Hmm, what do you think?")
    assert e_clarify.plan.op == "clarify" and not e_clarify.plan.ok
    assert not e_clarify.applied and not e_clarify.violations
    assert sim.itinerary.stops == start_stops

    e_infeasible = sim.turn("Find a parking spot.")
    assert not e_infeasible.plan.ok and not e_infeasible.applied
    assert not e_infeasible.violations
    assert sim.itinerary.stops == start_stops

    e_dry = sim.turn("Find a gas station.", apply=False)
    assert e_dry.plan.ok and not e_dry.applied and not e_dry.violations
    assert sim.itinerary.stops == start_stops
    assert sim.result().ok


def test_deadline_becomes_infeasible_after_running_late(router, store):
    sim = _sim(router, store)
    start_stops = sim.itinerary.stops
    ok_before = sim.turn("Find somewhere to eat before 10:00 am.", apply=False)
    assert ok_before.plan.ok and not ok_before.applied

    # A 200-minute delay pushes the clock past the point where the remaining
    # drive can still meet an 11:30 arrival deadline.
    sim.delay(200)
    late = sim.turn("Find somewhere to eat before 11:30 am.")
    assert not late.plan.ok and not late.applied
    assert late.plan.infeasible_reason == "verification_failed"
    assert "deadline" in late.plan.message.lower() or "after deadline" in late.plan.message.lower()
    assert late.violations == []          # an honest refusal is not an invariant violation
    assert sim.itinerary.stops == start_stops   # itinerary unchanged by the failed turn
    assert sim.result().ok


def test_partial_progress_replace_remove_reorder(router, store):
    sim = _sim(router, store)
    seq = sim.turn("Let's eat first and get gas afterward.")
    assert seq.plan.ok and seq.applied
    assert len(sim.pending_stops) == 2
    assert [s.role for s in sim.pending_stops] == ["food", "fuel"]
    dest_before = sim.itinerary.destination.copy()

    sim.drive_km(1.0)  # partial progress, still before the first stop
    rep = sim.turn("Replace our next stop with a gas station.")
    assert rep.plan.ok and rep.applied and not rep.violations
    assert len(sim.pending_stops) == 2
    assert sim.pending_stops[0].role == "fuel"
    assert sim.itinerary.destination.copy() == dest_before

    rem = sim.turn("Remove that stop.")
    assert rem.plan.ok and rem.applied and not rem.violations
    assert len(sim.pending_stops) == 1

    # Add a second pending stop and reorder after partial progress.
    add = sim.turn("Find a rest area.")  # inserted at index 1
    assert add.plan.ok and add.applied
    assert len(sim.pending_stops) == 2
    names_before = sorted(s.name for s in sim.pending_stops)
    reorder = sim.turn("Reorder the stops.")
    assert reorder.plan.ok and reorder.applied and not reorder.violations
    assert sorted(s.name for s in sim.pending_stops) == names_before
    assert sim.result().ok


def test_preferences_persist_across_turns_and_store_switch(router, store):
    sim = _sim(router, store)
    e = sim.turn("Remember that we prefer stopping every two hours.")
    assert e.plan.ok and e.plan.op == "set_preference" and e.applied
    assert sim.prefs.stop_every_min == 120
    e2 = sim.turn("Find a gas station.")
    assert e2.plan.ok
    assert sim.prefs.stop_every_min == 120
    sim.switch_store(store)
    assert sim.prefs.stop_every_min == 120
    assert sim.result().ok


def test_closed_on_arrival_is_not_selected_after_time_advance(router, tmp_path):
    points = [ORIGIN, DEST]
    pl = Polyline(points)
    only = _osm(
        "osm:node/early", "Early Diner", "restaurant", 35.92, -120.0004,
        opening_hours="Mo-Su 06:00-09:00", exit_osm_id=101, exit_ref="101",
        tags={"opening_hours": "Mo-Su 06:00-09:00"},
    )
    pack = _make_pack(tmp_path, "early", points, [only], buffer_km=5.0)
    try:
        sim = _sim(router, pack)
        first = sim.turn("Find somewhere to eat.", apply=False)
        assert first.plan.ok and not first.applied and not first.violations
        assert first.plan.selected[0].poi.name == "Early Diner"
        sim.delay(120)  # 10:00 local; arrival ~10:11 -> closed
        late = sim.turn("Find somewhere to eat.")
        assert not late.plan.ok and not late.applied
        assert "closed_at_arrival" in (late.plan.infeasible_reason or "")
        assert late.violations == []
        assert sim.result().ok
    finally:
        pack.close()


def test_coverage_boundary_and_store_handoff(router, tmp_path):
    short_points = [ORIGIN, (35.9, -120.0)]
    short_pois = [_osm("osm:node/f1", "Halfway Fuel", "fuel", 35.95, -120.0005,
                       exit_osm_id=100, exit_ref="100")]
    full_points = [ORIGIN, DEST]
    full_pois = [
        _osm("osm:node/f2", "Full Fuel", "fuel", 35.95, -120.0005, exit_osm_id=100, exit_ref="100"),
        _osm("osm:node/d1", "Full Diner", "restaurant", 35.92, -120.0004, exit_osm_id=101, exit_ref="101"),
    ]
    short_pack = _make_pack(tmp_path, "short", short_points, short_pois, buffer_km=1.0)
    full_pack = _make_pack(tmp_path, "full", full_points, full_pois, buffer_km=5.0)
    try:
        sim = _sim(router, short_pack)
        blocked = sim.turn("Find a gas station.")
        assert not blocked.plan.ok and not blocked.applied
        assert blocked.plan.infeasible_reason == "out_of_coverage"
        assert blocked.plan.coverage.get("status") == "out_of_coverage"
        assert "expanded route pack" in blocked.plan.message
        assert blocked.violations == []

        sim.switch_store(full_pack)
        ok = sim.turn("Find a gas station.")
        assert ok.plan.ok and ok.applied and not ok.violations
        assert sim.result().ok
    finally:
        short_pack.close()
        full_pack.close()


def test_run_script_is_deterministic(router, store):
    script = [
        {"turn": "Find a gas station about 20 minutes ahead."},
        {"drive_past_next_stop": True},
        {"turn": "Find somewhere to eat."},
        {"delay_min": 30},
        {"turn": "Find a rest area."},
    ]
    r1 = run_script(router, store, script, origin=ORIGIN, destination=DEST, depart="08:00")
    r2 = run_script(router, store, script, origin=ORIGIN, destination=DEST, depart="08:00")
    assert r1.ok and r2.ok
    assert r1.signature() == r2.signature()
    assert [s.name for s in r1.itinerary.stops] == [s.name for s in r2.itinerary.stops]


def test_turn_accepts_prebuilt_query(router, store):
    sim = _sim(router, store)
    q = Query(op="find_stop", category="fuel", max_detour_min=2.0, stop_duration_min=7)
    ev = sim.turn(q)
    assert ev.plan.ok and ev.applied and not ev.violations
    assert sim.pending_stops[0].duration_min == 7
    assert sim.result().ok
