"""Integration tests against the real corridor dataset (skipped when data is not prepared)."""

import json
from pathlib import Path

import pytest

from roadtrip.bench import load_scenarios, make_context, naive_baseline, run_scenario
from roadtrip.config import corridor_path, data_ready, poi_db_path, valhalla_config_path
from roadtrip.hours import minutes_from_clock
from roadtrip.models import Itinerary, Query, Stop
from roadtrip.parser import parse
from roadtrip.planner import Preferences, RoadTripPlanner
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


def test_corridor_route_is_plausible(router, corridor):
    r = router.route([
        (corridor["start"]["lat"], corridor["start"]["lon"]),
        (corridor["end"]["lat"], corridor["end"]["lon"]),
    ])
    assert 340 <= r.dist_km <= 470, r.dist_km
    assert 3 * 3600 <= r.time_s <= 5.5 * 3600, r.time_s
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
