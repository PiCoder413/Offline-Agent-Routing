"""Integration tests against the real corridor dataset (skipped when data is not prepared)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from roadtrip.bench import load_scenarios, make_context, naive_baseline, run_scenario
from roadtrip.config import corridor_path, data_dir, data_ready, poi_db_path, valhalla_config_path
from roadtrip.hours import minutes_from_clock
from roadtrip.models import Itinerary, Query, Stop
from roadtrip.parser import parse
from roadtrip.planner import Preferences, RoadTripPlanner
from roadtrip.routepack import RoutePackStore
from roadtrip.routing import ValhallaRouter
from roadtrip.store import PoiStore

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not data_ready(), reason="corridor data not prepared (run scripts/00..03)"),
]


@pytest.fixture(scope="module")
def router():
    return ValhallaRouter(valhalla_config_path())


@pytest.fixture(scope="module")
def store():
    return PoiStore(poi_db_path())


@pytest.fixture(scope="module")
def corridor():
    return json.loads(corridor_path().read_text())


@pytest.fixture(scope="module")
def pack_store():
    path = data_dir() / "routepack_i5.sqlite"
    if not path.exists():
        pytest.skip("route pack not built (run scripts/04_build_routepack.py)")
    store = RoutePackStore(path)
    yield store
    store.close()


def test_corridor_route_is_plausible(router, corridor):
    r = router.route([
        (corridor["start"]["lat"], corridor["start"]["lon"]),
        (corridor["end"]["lat"], corridor["end"]["lon"]),
    ])
    # Measured on the corridor extract: 322.2 km, 10,313 s (2 h 52 m).
    assert 300 <= r.dist_km <= 400, r.dist_km
    assert 2.5 * 3600 <= r.time_s <= 4.5 * 3600, r.time_s
    assert len(r.points) > 500
    assert r.polyline.total_km == pytest.approx(r.dist_km, rel=0.03)


def test_matrix_is_consistent_with_route(router, corridor):
    a = (corridor["start"]["lat"], corridor["start"]["lon"])
    b = (corridor["end"]["lat"], corridor["end"]["lon"])
    m = router.matrix([a, b], [a, b])
    assert m.time_s(0, 0) in (0, 0.0) or m.time_s(0, 0) <= 0.1
    r = router.route([a, b])
    assert m.time_s(0, 1) == pytest.approx(r.time_s, rel=0.05)


def test_poi_store_coverage(store):
    stats = store.stats()
    assert stats["pois"] > 500
    assert stats["exits"] > 30
    assert stats["by_category"].get("fuel", 0) > 10
    assert stats["by_category"].get("restaurant", 0) + stats["by_category"].get("fast_food", 0) > 30
    meta = store.meta()
    assert "OpenStreetMap" in meta["source"]
    assert "ODbL" in meta["license"]


def test_find_fuel_offline_end_to_end(router, store, corridor):
    ctx = make_context(router, store)
    planner = RoadTripPlanner(router, store, Preferences())
    itin = ctx.itinerary(0.15, "08:00")
    res = planner.execute(itin, parse("Find a gas station about 20 minutes ahead without backtracking."))
    assert res.ok, res.message
    c = res.selected[0]
    assert c.poi.category == "fuel"
    assert 0.0 <= c.detour_min <= 5.0 + 1e-6
    assert c.along_km >= 0.0
    assert res.verification is not None and res.verification.ok
    assert res.timings_ms.get("total_ms", 0) < 15000  # generous CI margin


def test_naive_baseline_runs(router, store):
    ctx = make_context(router, store)
    itin = ctx.itinerary(0.15, "08:00")
    q = parse("Find a gas station about 20 minutes ahead without backtracking.")
    base = naive_baseline(ctx, itin, q, Preferences())
    assert base is not None
    assert base["found"] is True


def test_scenario_smoke(router, store):
    ctx = make_context(router, store)
    scenarios = load_scenarios()
    assert len(scenarios) >= 10
    o = run_scenario(ctx, scenarios[0])
    assert o.violations == []


# --------------------------------------------------------------------------- #
# Route-pack integration (provenance + coverage-aware planner)
# --------------------------------------------------------------------------- #
def test_routepack_store_shape_and_confidence(pack_store):
    stats = pack_store.stats()
    assert stats["pois"] > 500
    assert stats["exits"] > 30
    assert stats["with_vegetarian_affirmative"] >= 5
    assert stats["with_opening_hours"] >= 50
    assert pack_store.polyline is not None and len(pack_store.polyline) > 100
    assert pack_store.buffer_km == pytest.approx(8.0)
    assert pack_store.coverage_radius_km == pytest.approx(8.0)

    anchor = pack_store.polyline.point_at_km(pack_store.polyline.total_km * 0.2)
    assert pack_store.point_covered(*anchor)
    assert not pack_store.point_covered(37.5, -122.0)

    # Verified OSM tags survive into the Poi projection with provenance.
    starbucks = pack_store.get("osm:node/6642716481")
    assert starbucks is not None
    assert starbucks.vegetarian is True and starbucks.vegetarian_confidence == "verified"
    assert starbucks.restroom is True and starbucks.restroom_confidence == "verified"

    # A likely-only vegetarian place is surfaced as likely, never verified.
    row = pack_store.conn.execute(
        "SELECT place_id FROM place_attributes WHERE field='vegetarian' AND confidence='likely' "
        "AND NOT EXISTS (SELECT 1 FROM place_attributes v WHERE v.place_id=place_attributes.place_id "
        "AND v.field='vegetarian' AND v.confidence='verified' "
        "AND lower(v.value) IN ('yes','only','designated')) LIMIT 1"
    ).fetchone()
    assert row is not None
    likely = pack_store.get(row[0])
    assert likely is not None
    assert likely.vegetarian is None and likely.vegetarian_likely is True
    assert likely.vegetarian_confidence == "likely"
    assert "category=" in likely.tags.get("vegetarian_evidence", "") or "cuisine=" in likely.tags.get("vegetarian_evidence", "")


def test_routepack_hard_and_soft_vegetarian_planning(router, pack_store):
    ctx = make_context(router, pack_store)
    planner = RoadTripPlanner(router, pack_store, Preferences())
    itin = ctx.itinerary(0.15, "08:00")

    hard = planner.execute(
        itin, parse("Find a vegetarian restaurant within 10 minutes off the highway."), apply=False
    )
    assert hard.ok, hard.message
    assert hard.selected[0].poi.vegetarian is True
    assert "vegetarian_verified" in hard.selected[0].flags
    assert hard.selected[0].poi.source == "routepack"

    soft = planner.execute(
        itin,
        parse("Find somewhere to eat with good vegetarian options within 10 minutes off the highway."),
        apply=False,
    )
    assert soft.ok, soft.message
    for cand in soft.selected + soft.alternatives:
        if cand.poi.vegetarian_likely and cand.poi.vegetarian is not True:
            assert "vegetarian_likely_unverified" in cand.flags


def test_routepack_scenario_vegetarian_with_restroom(router, pack_store):
    ctx = make_context(router, pack_store)
    scenario = next(s for s in load_scenarios() if s["id"] == "vegetarian_with_restroom")
    outcome = run_scenario(ctx, scenario)
    assert outcome.ok and outcome.expectation_met
    assert outcome.violations == []


def test_routepack_coverage_gate_off_route_destination(router, pack_store):
    planner = RoadTripPlanner(router, pack_store, Preferences())
    itin = Itinerary(
        stops=[
            Stop("Current", 36.7553, -120.7089, kind="origin"),
            Stop("Off route", 36.6, -120.9, kind="destination"),
        ],
        depart_min=minutes_from_clock("08:00"),
    )
    res = planner.execute(itin, Query(op="find_stop", category="fuel"))
    assert not res.ok
    assert res.infeasible_reason == "out_of_coverage"
    assert res.coverage["reason"] == "stop_outside_pack"
    assert res.coverage["uncovered_stops"][0]["name"] == "Off route"
    assert "expanded route pack" in res.message and "online" in res.message


def test_routepack_scripted_drive_smoke(router, pack_store):
    """Small real-Valhalla scripted drive: plan, drive past, plan again, invariants clean."""
    from roadtrip.simulator import run_script

    total = pack_store.polyline.total_km
    origin = pack_store.polyline.point_at_km(0.0)
    destination = pack_store.polyline.point_at_km(total)
    result = run_script(
        router,
        pack_store,
        [
            {"turn": "Find a gas station within 5 minutes off the highway."},
            {"drive_past_next_stop": True, "buffer_km": 0.5},
            {"drive_km": 15},
            {"turn": "Find something to eat within 8 minutes off the highway."},
        ],
        Preferences(),
        origin=origin,
        destination=destination,
        depart="08:00",
    )
    assert result.ok, result.violations
    turns = result.turns
    assert len(turns) == 2
    assert all(t.applied and t.plan.ok for t in turns)
    assert turns[0].plan.selected[0].poi.category == "fuel"
    assert turns[1].plan.selected[0].poi.category in {"restaurant", "fast_food", "cafe"}
    drives = [e for e in result.events if e.kind == "drive"]
    assert len(drives) == 2
    assert drives[0].skipped_stops, "driving past a pending stop should drop it"
    # Origin and destination anchors are preserved; all pending stops are ahead.
    assert result.itinerary.stops[0].kind == "origin"
    assert result.itinerary.destination.lat == pytest.approx(destination[0], abs=1e-6)
    assert result.itinerary.destination.lon == pytest.approx(destination[1], abs=1e-6)
    for stop in result.itinerary.stops[1:-1]:
        proj = pack_store.polyline.project(stop.lat, stop.lon)
        assert proj.offset_km < total  # sanity for corridor projection
        assert proj.along_km >= result.position_km - 0.1


def test_routepack_builder_supports_arbitrary_subroute(router, pack_store, tmp_path):
    total = pack_store.polyline.total_km
    origin = pack_store.polyline.point_at_km(total * 0.05)
    dest = pack_store.polyline.point_at_km(total * 0.30)
    out = tmp_path / "subpack.sqlite"
    report = tmp_path / "subpack.json"
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [
            sys.executable, str(root / "scripts" / "04_build_routepack.py"),
            "--no-overture",
            "--origin", f"{origin[0]:.6f},{origin[1]:.6f}",
            "--dest", f"{dest[0]:.6f},{dest[1]:.6f}",
            "--origin-name", "Sub Origin", "--dest-name", "Sub Dest",
            "--buffer-km", "5",
            "--out", str(out), "--report", str(report),
        ],
        capture_output=True, text=True, cwd=str(root), timeout=240,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert out.exists() and report.exists()
    data = json.loads(report.read_text())
    assert data["route"]["origin_name"] == "Sub Origin"
    assert data["route"]["destination_name"] == "Sub Dest"
    assert data["route"]["buffer_km"] == 5.0
    assert data["pack"]["has_coverage_polyline"] is True
    assert data["pack"]["has_rtree"] is True
    assert data["pack"]["exits"] > 0
    with RoutePackStore(out) as sub:
        assert sub.buffer_km == pytest.approx(5.0)
        assert sub.coverage_radius_km == pytest.approx(5.0)
        assert sub.polyline is not None
        assert sub.stats()["pois"] > 0
        assert sub.meta()["origin_name"] == "Sub Origin"
