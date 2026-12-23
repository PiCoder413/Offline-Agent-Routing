"""Offline tests for RoutePackStore and confidence/coverage-aware planning."""

from __future__ import annotations

import pytest

from fakes import StraightLineRouter
from roadtrip import routepack
from roadtrip.geo import Polyline
from roadtrip.hours import minutes_from_clock
from roadtrip.models import Itinerary, Poi, Query, Stop
from roadtrip.planner import Preferences, RoadTripPlanner
from roadtrip.routepack import RoutePackStore
from roadtrip.store import PoiStore

ROUTE = [(36.0, -120.0), (35.8, -120.0)]
ROUTE_PL = Polyline(ROUTE)
ORIGIN = (36.0, -120.0)
DEST = (35.8, -120.0)

STORE_STAT_KEYS = {
    "pois", "by_category", "exits", "with_opening_hours",
    "with_vegetarian_tag", "with_vegetarian_affirmative", "with_restroom_tag",
}


def _osm(
    id: str = "osm:node/1",
    name: str = "Place",
    category: str = "restaurant",
    lat: float = 35.99,
    lon: float = -120.0002,
    **kw,
) -> Poi:
    tags = kw.pop("tags", {})
    base = dict(
        key=None, id=id, source="osm", name=name, category=category, lat=lat, lon=lon,
        opening_hours=None, vegetarian=None, vegan=None, restroom=None, brand=None,
        exit_osm_id=None, exit_ref=None, updated_at="2026-01-01T00:00:00Z", tags=tags,
    )
    base.update(kw)
    return Poi(**base)


def _ov(
    id: str = "ov-1",
    name: str = "Green Bowl",
    taxonomy: str = "vegetarian_restaurant",
    lat: float = 35.985,
    lon: float = -120.0003,
    **kw,
) -> dict:
    base = dict(
        id=id, name=name, brand=None, taxonomy=taxonomy, category=taxonomy, confidence=0.9,
        operating_status="open", websites=["https://example.com/menu"], phone="+1 555 0100",
        lat=lat, lon=lon,
        sources=[{"license": "CDLA-Permissive-2.0", "provider": "overture"}],
    )
    base.update(kw)
    return base


def _new_pack(tmp_path, *, buffer_km: float = 8.0, points=ROUTE):
    path = tmp_path / "pack.sqlite"
    conn = routepack.connect(path)
    routepack.set_meta(conn, "schema_version", routepack.SCHEMA_VERSION)
    routepack.set_meta(conn, "buffer_km", buffer_km)
    if points is not None:
        routepack.set_meta(conn, "polyline_points", points)
    return conn, path, (Polyline(points) if points is not None else ROUTE_PL)


def _itin(pending=()) -> Itinerary:
    return Itinerary(
        stops=[
            Stop("origin", *ORIGIN, kind="origin"),
            *pending,
            Stop("dest", *DEST, kind="destination"),
        ],
        depart_min=minutes_from_clock("08:00"),
    )


def _open_store(conn, path) -> RoutePackStore:
    conn.commit()
    conn.close()
    return RoutePackStore(path)


# --------------------------------------------------------------------------- #
# Store projection / queries
# --------------------------------------------------------------------------- #
def test_store_projects_confidence_and_provenance(tmp_path):
    conn, path, pl = _new_pack(tmp_path)
    conn.execute(
        "INSERT INTO exits(osm_id, ref, name, lat, lon) VALUES (?,?,?,?,?)",
        (101, "101", "Exit 101", 35.99, -120.0),
    )
    # verified OSM place (explicit tags)
    verified = _osm(
        id="osm:node/1", name="Veg Diner", lat=35.99, lon=-120.0002,
        opening_hours="Mo-Fr 06:00-20:00", vegetarian=True, restroom=True,
        exit_osm_id=101, exit_ref="101",
        tags={"diet:vegetarian": "yes", "toilets": "yes", "opening_hours": "Mo-Fr 06:00-20:00"},
    )
    routepack.add_osm_place(conn, verified, pl)
    # explicit negative
    routepack.add_osm_place(
        conn, _osm(id="osm:node/2", name="Steakhouse", lat=35.995, lon=-120.0002,
                   vegetarian=False, tags={"diet:vegetarian": "no"}), pl,
    )
    # likely-only Overture place (+ reported website)
    routepack.add_overture_only_place(
        conn, _ov(id="ov-veg", name="Green Bowl", lat=35.985, lon=-120.0003),
        pl, release="test",
    )
    # Overture-only plain place with reported contact fields
    routepack.add_overture_only_place(
        conn, _ov(id="ov-plain", name="Burger Barn", taxonomy="fast_food_restaurant",
                  lat=35.98, lon=-120.0002),
        pl, release="test",
    )
    store = _open_store(conn, path)
    try:
        pois = {p.id: p for p in store.near((35.97, -120.01, 36.0, -119.99))}
        assert set(pois) == {"osm:node/1", "osm:node/2", "overture:ov-veg", "overture:ov-plain"}

        v = pois["osm:node/1"]
        assert v.source == "routepack"
        assert v.vegetarian is True and v.vegetarian_confidence == "verified"
        assert v.vegetarian_likely is False
        assert v.opening_hours == "Mo-Fr 06:00-20:00"
        assert v.opening_hours_confidence == "verified"
        assert v.restroom is True and v.restroom_confidence == "verified"
        assert v.tags["vegetarian_confidence"] == "verified"
        assert v.exit_osm_id == 101 and v.exit_ref == "101"

        neg = pois["osm:node/2"]
        assert neg.vegetarian is False and neg.vegetarian_confidence == "verified"
        assert neg.vegetarian_likely is False

        likely = pois["overture:ov-veg"]
        assert likely.vegetarian is None            # hard constraints must not see this
        assert likely.vegan is None
        assert likely.vegetarian_likely is True
        assert likely.vegetarian_confidence == "likely"
        assert "category=vegetarian_restaurant" in likely.tags["vegetarian_evidence"]
        assert likely.opening_hours is None        # Overture has no hours field
        assert likely.opening_hours_confidence is None
        assert likely.tags["website"] == "https://example.com/menu"
        assert likely.tags["website_confidence"] == "reported"
        assert likely.tags["phone_confidence"] == "reported"

        plain = pois["overture:ov-plain"]
        assert plain.vegetarian is None and plain.vegetarian_likely is False
        assert plain.vegetarian_confidence is None
        assert plain.opening_hours is None

        # get() uses the same projection
        got = store.get("overture:ov-veg")
        assert got is not None and got.vegetarian_likely is True
        assert store.get("does-not-exist") is None
    finally:
        store.close()


def test_store_near_bbox_category_filter_rtree_alignment(tmp_path):
    conn, path, pl = _new_pack(tmp_path)
    routepack.add_osm_place(conn, _osm(id="fuel:1", name="Fuel", category="fuel",
                                      lat=35.99, lon=-120.0), pl)
    routepack.add_osm_place(conn, _osm(id="food:1", name="Food", category="restaurant",
                                      lat=35.85, lon=-120.0), pl)
    store = _open_store(conn, path)
    try:
        all_pois = store.near((35.8, -120.1, 36.0, -119.9))
        assert {p.id for p in all_pois} == {"fuel:1", "food:1"}
        # spatial bbox excludes the southern place (rtree join on places.rowid)
        north = store.near((35.95, -120.05, 36.0, -119.95))
        assert [p.id for p in north] == ["fuel:1"]
        fuel = store.near((35.8, -120.1, 36.0, -119.9), ("fuel",))
        assert [p.id for p in fuel] == ["fuel:1"]
    finally:
        store.close()


def test_store_stats_match_poi_store_keys_and_exit_restroom(tmp_path):
    conn, path, pl = _new_pack(tmp_path)
    conn.executemany(
        "INSERT INTO exits(osm_id, ref, name, lat, lon) VALUES (?,?,?,?,?)",
        [(201, "201", "Exit 201", 35.99, -120.0), (202, "202", "Exit 202", 35.95, -120.0)],
    )
    routepack.add_osm_place(
        conn, _osm(id="food:veg", name="Veg", category="restaurant", lat=35.99, lon=-120.0002,
                   vegetarian=True, opening_hours="Mo-Su 00:00-23:59",
                   exit_osm_id=201, exit_ref="201",
                   tags={"diet:vegetarian": "yes"}), pl,
    )
    routepack.add_osm_place(
        conn, _osm(id="conv:wc", name="Store WC", category="convenience", lat=35.989, lon=-120.0002,
                   restroom=True, exit_osm_id=201, exit_ref="201",
                   tags={"toilets": "yes"}), pl,
    )
    routepack.add_osm_place(
        conn, _osm(id="food:plain", name="Plain", category="restaurant", lat=35.95, lon=-120.0002,
                   exit_osm_id=202, exit_ref="202"), pl,
    )
    store = _open_store(conn, path)
    try:
        stats = store.stats()
        assert set(stats) == STORE_STAT_KEYS
        assert stats["pois"] == 3
        assert stats["exits"] == 2
        assert stats["with_vegetarian_tag"] == 1
        assert stats["with_vegetarian_affirmative"] == 1
        assert stats["with_restroom_tag"] == 1
        assert stats["with_opening_hours"] == 1
        assert store.cluster_counts(201, ("restaurant", "convenience")) == {
            "restaurant": 1, "convenience": 1,
        }
        assert store.exit_has_restroom(201) is True
        assert store.exit_has_restroom(202) is False
        # nearest_exit works off the pack exits table
        near = store.nearest_exit(35.99, -120.0)
        assert near is not None and near["osm_id"] == 201
    finally:
        store.close()


def test_coverage_status_and_tolerance(tmp_path):
    conn, path, pl = _new_pack(tmp_path, buffer_km=3.0)
    routepack.add_osm_place(conn, _osm(), pl)
    store = _open_store(conn, path)
    try:
        assert store.coverage_radius_km == 3.0
        assert store.coverage_status([(35.9, -120.0), (36.0, -120.0)]) == []
        assert store.point_covered(35.9, -120.0)
        # ~4.5 km west of the route: beyond 3 km + 1 km tolerance
        assert store.coverage_status([(35.9, -120.05)]) != []
        assert not store.point_covered(35.9, -120.05)
        # ~3.16 km west: covered with the default 1 km tolerance, not with 0
        assert store.point_covered(35.9, -120.035)
        assert store.coverage_status([(35.9, -120.035)], tolerance_km=0.0) != []
        out = store.coverage_status([(35.9, -120.05)])
        lat, lon, offset = out[0]
        assert lat == pytest.approx(35.9) and lon == pytest.approx(-120.05)
        assert offset == pytest.approx(4.5, abs=0.2)
    finally:
        store.close()


def test_pack_without_polyline_has_no_coverage_envelope(tmp_path):
    conn, path, _ = _new_pack(tmp_path, points=None)
    routepack.add_osm_place(conn, _osm(), ROUTE_PL)
    store = _open_store(conn, path)
    try:
        assert store.polyline is None
        assert store.coverage_radius_km is None
        assert store.coverage_status([(10.0, -100.0)]) == []
        assert store.point_covered(10.0, -100.0)
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# Planner integration: confidence-aware dietary constraints
# --------------------------------------------------------------------------- #
def test_hard_vegetarian_rejects_likely_only_with_specific_reason(tmp_path):
    conn, path, pl = _new_pack(tmp_path)
    routepack.add_overture_only_place(
        conn, _ov(id="ov-veg", name="Green Bowl", taxonomy="vegetarian_restaurant",
                  lat=35.99, lon=-120.0002), pl, release="test",
    )
    store = _open_store(conn, path)
    try:
        planner = RoadTripPlanner(StraightLineRouter(), store, Preferences())
        res = planner.find_stop(_itin(), Query(category="food", require_vegetarian=True))
        assert not res.ok
        assert res.infeasible_reason is not None
        assert "vegetarian_likely_unverified" in res.infeasible_reason
        assert not res.itinerary_after or len(res.itinerary_after.stops) == 2
    finally:
        store.close()


def test_hard_vegetarian_accepts_only_verified(tmp_path):
    conn, path, pl = _new_pack(tmp_path)
    routepack.add_osm_place(
        conn, _osm(id="osm:verified", name="Verified Veg", lat=35.99, lon=-120.0002,
                   vegetarian=True, tags={"diet:vegetarian": "yes"}), pl,
    )
    routepack.add_overture_only_place(
        conn, _ov(id="ov-veg", name="Green Bowl", taxonomy="vegetarian_restaurant",
                  lat=35.985, lon=-120.0003), pl, release="test",
    )
    store = _open_store(conn, path)
    try:
        planner = RoadTripPlanner(StraightLineRouter(), store, Preferences())
        res = planner.find_stop(_itin(), Query(category="food", require_vegetarian=True))
        assert res.ok, res.message
        assert res.selected[0].poi.id == "osm:verified"
        assert "vegetarian_verified" in res.selected[0].flags
        ids = [c.poi.id for c in res.selected + res.alternatives]
        assert "overture:ov-veg" not in ids
    finally:
        store.close()


def test_prefer_vegetarian_surfaces_likely_and_labels_unverified(tmp_path):
    conn, path, pl = _new_pack(tmp_path)
    # Plain place is slightly closer to the route, so only the soft bonus makes
    # the likely-veg place win.
    routepack.add_osm_place(
        conn, _osm(id="osm:plain", name="Plain Diner", lat=35.99, lon=-120.00005), pl,
    )
    routepack.add_overture_only_place(
        conn, _ov(id="ov-veg", name="Green Bowl", taxonomy="vegetarian_restaurant",
                  lat=35.988, lon=-120.0003), pl, release="test",
    )
    store = _open_store(conn, path)
    try:
        planner = RoadTripPlanner(StraightLineRouter(), store, Preferences())
        res = planner.find_stop(
            _itin(),
            Query(category="food", prefer_vegetarian=True, max_detour_min=5.0),
        )
        assert res.ok, res.message
        chosen = res.selected[0]
        assert chosen.poi.id == "overture:ov-veg"
        assert "vegetarian_likely_unverified" in chosen.flags
        assert "vegetarian_verified" not in chosen.flags
        assert "unverified" in res.message
        assert any("likely" in n and "unverified" in n for n in res.notes)
        # Without the soft preference the plain place (smaller detour) wins.
        res_plain = planner.find_stop(
            _itin(), Query(category="food", max_detour_min=5.0)
        )
        assert res_plain.ok and res_plain.selected[0].poi.id == "osm:plain"
    finally:
        store.close()


def test_prefer_vegetarian_prefers_verified_over_likely(tmp_path):
    conn, path, pl = _new_pack(tmp_path)
    routepack.add_osm_place(
        conn, _osm(id="osm:verified", name="Verified Veg", lat=35.985, lon=-120.0003,
                   vegetarian=True, tags={"diet:vegetarian": "yes"}), pl,
    )
    routepack.add_overture_only_place(
        conn, _ov(id="ov-veg", name="Green Bowl", taxonomy="vegetarian_restaurant",
                  lat=35.99, lon=-120.00005), pl, release="test",
    )
    store = _open_store(conn, path)
    try:
        planner = RoadTripPlanner(StraightLineRouter(), store, Preferences())
        res = planner.find_stop(
            _itin(), Query(category="food", prefer_vegetarian=True, max_detour_min=5.0)
        )
        assert res.ok, res.message
        assert res.selected[0].poi.id == "osm:verified"
        assert "vegetarian_verified" in res.selected[0].flags
    finally:
        store.close()


def test_prefer_vegetarian_notes_when_no_evidence_exists(tmp_path):
    conn, path, pl = _new_pack(tmp_path)
    routepack.add_osm_place(conn, _osm(id="osm:plain", name="Plain Diner", lat=35.99, lon=-120.0002), pl)
    store = _open_store(conn, path)
    try:
        planner = RoadTripPlanner(StraightLineRouter(), store, Preferences())
        res = planner.find_stop(
            _itin(), Query(category="food", prefer_vegetarian=True, max_detour_min=5.0)
        )
        assert res.ok, res.message
        assert any("no shortlisted candidate has vegetarian evidence" in n for n in res.notes)
    finally:
        store.close()


def test_restroom_requirement_uses_verified_exit_attribute(tmp_path):
    conn, path, pl = _new_pack(tmp_path)
    conn.execute(
        "INSERT INTO exits(osm_id, ref, name, lat, lon) VALUES (?,?,?,?,?)",
        (301, "301", "Exit 301", 35.99, -120.0),
    )
    routepack.add_osm_place(
        conn, _osm(id="food:1", name="Diner", category="restaurant", lat=35.99, lon=-120.0002,
                   exit_osm_id=301, exit_ref="301"), pl,
    )
    # restroom evidence lives on a different (non-food) place at the same exit
    routepack.add_osm_place(
        conn, _osm(id="conv:wc", name="Store WC", category="convenience", lat=35.991, lon=-120.0002,
                   restroom=True, exit_osm_id=301, exit_ref="301", tags={"toilets": "yes"}), pl,
    )
    store = _open_store(conn, path)
    try:
        planner = RoadTripPlanner(StraightLineRouter(), store, Preferences())
        res = planner.find_stop(_itin(), Query(category="food", require_restroom=True))
        assert res.ok, res.message
        assert res.selected[0].poi.id == "food:1"
        assert "restroom_at_exit" in res.selected[0].flags
    finally:
        store.close()


def test_verified_closed_hours_rejected_while_missing_hours_flagged(tmp_path):
    # Pack A: a place with verified hours that are closed at arrival.
    dir_a = tmp_path / "a"
    dir_a.mkdir()
    conn, path, pl = _new_pack(dir_a)
    routepack.add_osm_place(
        conn, _osm(id="osm:closed", name="Night Diner", lat=35.995, lon=-120.0002,
                   opening_hours="Mo-Fr 18:00-22:00",
                   tags={"opening_hours": "Mo-Fr 18:00-22:00"}), pl,
    )
    store = _open_store(conn, path)
    try:
        planner = RoadTripPlanner(StraightLineRouter(), store, Preferences())
        res = planner.find_stop(_itin(), Query(category="food", max_detour_min=5.0))
        assert not res.ok
        assert "closed_at_arrival" in (res.infeasible_reason or "")
    finally:
        store.close()

    # Pack B: Overture-only place has no hours; it is kept but flagged.
    dir_b = tmp_path / "b"
    dir_b.mkdir()
    conn, path, pl = _new_pack(dir_b)
    routepack.add_overture_only_place(
        conn, _ov(id="ov-open", name="Day Grill", taxonomy="restaurant",
                  lat=35.99, lon=-120.0002), pl, release="test",
    )
    store = _open_store(conn, path)
    try:
        planner = RoadTripPlanner(StraightLineRouter(), store, Preferences())
        res = planner.find_stop(_itin(), Query(category="food", max_detour_min=5.0))
        assert res.ok, res.message
        assert res.selected[0].poi.id == "overture:ov-open"
        assert "hours_missing" in res.selected[0].flags
        assert res.selected[0].open_status == "unknown"
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# Coverage envelope behaviour in the planner
# --------------------------------------------------------------------------- #
def test_itinerary_stop_outside_pack_returns_out_of_coverage(tmp_path):
    conn, path, pl = _new_pack(tmp_path, buffer_km=8.0)
    routepack.add_osm_place(conn, _osm(id="fuel:1", name="Fuel", category="fuel",
                                      lat=35.99, lon=-120.0002), pl)
    store = _open_store(conn, path)
    try:
        planner = RoadTripPlanner(StraightLineRouter(), store, Preferences())
        off_route_stop = Stop("Far Away", 35.9, -120.25, kind="stop")  # ~22 km west
        itin = _itin(pending=[off_route_stop])
        res = planner.execute(itin, Query(op="find_stop", category="fuel"), apply=True)
        assert not res.ok
        assert res.infeasible_reason == "out_of_coverage"
        assert res.coverage["status"] == "out_of_coverage"
        assert res.coverage["reason"] == "stop_outside_pack"
        assert res.coverage["pack_buffer_km"] == 8.0
        assert [s["name"] for s in res.coverage["uncovered_stops"]] == ["Far Away"]
        assert "while online" in res.message and "expanded route pack" in res.message
        assert res.itinerary_after is not None
        assert len(res.itinerary_after.stops) == len(itin.stops)
    finally:
        store.close()


def test_leg_straying_outside_pack_returns_out_of_coverage(tmp_path):
    # Bent pack route with a narrow buffer: endpoints are on the route but the
    # straight leg between them cuts ~4.5 km from the bend.
    bent = [(36.0, -120.0), (35.95, -120.05), (35.8, -120.0)]
    conn, path, pl = _new_pack(tmp_path, buffer_km=2.0, points=bent)
    routepack.add_osm_place(conn, _osm(id="fuel:1", name="Fuel", category="fuel",
                                      lat=35.95, lon=-120.049), pl)
    store = _open_store(conn, path)
    try:
        assert store.point_covered(*ORIGIN) and store.point_covered(*DEST)
        planner = RoadTripPlanner(StraightLineRouter(), store, Preferences())
        res = planner.find_stop(_itin(), Query(category="fuel", max_detour_min=2.0))
        assert not res.ok
        assert res.infeasible_reason == "out_of_coverage"
        assert res.coverage["reason"] == "leg_outside_pack"
        assert res.coverage["max_offset_km"] > 3.0
        assert "while online" in res.message
    finally:
        store.close()


def test_radius_capped_by_pack_returns_out_of_coverage_when_nothing_found(tmp_path):
    conn, path, pl = _new_pack(tmp_path, buffer_km=2.0)
    # Candidate sits beyond the 2 km pack buffer.
    routepack.add_osm_place(conn, _osm(id="fuel:outside", name="Far Fuel", category="fuel",
                                      lat=35.9, lon=-120.035), pl)
    store = _open_store(conn, path)
    try:
        assert store.coverage_radius_km == 2.0
        planner = RoadTripPlanner(StraightLineRouter(), store, Preferences())
        res = planner.find_stop(_itin(), Query(category="fuel", max_detour_min=10.0))
        assert not res.ok
        assert res.infeasible_reason == "out_of_coverage"
        assert any("pack_coverage_limited" in n and "2 km" in n for n in res.notes)
        assert res.coverage["reason"] == "search_radius_capped"
        assert res.coverage["pack_buffer_km"] == 2.0
        assert res.coverage["requested_radius_km"] == pytest.approx(8.0)
        assert "beyond the loaded data" in res.message.lower()
    finally:
        store.close()


def test_empty_pack_reports_no_candidates_not_out_of_coverage(tmp_path):
    conn, path, _ = _new_pack(tmp_path, buffer_km=8.0)
    store = _open_store(conn, path)
    try:
        planner = RoadTripPlanner(StraightLineRouter(), store, Preferences())
        res = planner.find_stop(_itin(), Query(category="fuel", max_detour_min=3.0))
        assert not res.ok
        assert res.infeasible_reason == "no_candidates"
        assert res.coverage == {}
        assert "beyond" not in res.message.lower()
    finally:
        store.close()


def test_store_stats_and_planner_work_with_poi_store_interface_compat():
    """The coverage-aware planner must not change PoiStore behaviour."""
    store = PoiStore(":memory:")
    store.conn.executescript(__import__("roadtrip.store", fromlist=["SCHEMA"]).SCHEMA)
    table = {"poi": _osm(id="fuel:1", name="Fuel", category="fuel", lat=35.99, lon=-120.0002)}
    store.conn.execute(
        "INSERT INTO pois(key, id, source, name, category, lat, lon, tags_json) VALUES (1,?,?,?,?,?,?,?)",
        (table["poi"].id, "osm", "Fuel", "fuel", 35.99, -120.0002, "{}"),
    )
    store.conn.execute(
        "INSERT INTO pois_rtree(key, min_lat, max_lat, min_lon, max_lon) VALUES (1,35.99,35.99,-120.0002,-120.0002)"
    )
    store.conn.commit()
    try:
        assert set(store.stats()) == STORE_STAT_KEYS
        assert store.exit_has_restroom(999) is False
        planner = RoadTripPlanner(StraightLineRouter(), store, Preferences())
        res = planner.find_stop(_itin(), Query(category="fuel"))
        assert res.ok, res.message
    finally:
        store.close()
