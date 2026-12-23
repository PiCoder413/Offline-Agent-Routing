"""Offline tests for route-pack registry, lifecycle/freshness and multi-pack handoff."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

import pytest

from fakes import StraightLineRouter
from roadtrip import routepack
from roadtrip.cli import main as cli_main
from roadtrip.geo import Polyline
from roadtrip.hours import minutes_from_clock
from roadtrip.models import Itinerary, Query, Stop
from roadtrip.planner import Preferences, RoadTripPlanner
from roadtrip.registry import (
    MultiPackStore,
    NotARoutePackError,
    RoutePackRegistry,
    pack_info,
)
from roadtrip.routepack import RoutePackStore

NOW = datetime(2026, 1, 10, tzinfo=timezone.utc)
FRESH_AT = "2026-01-01T00:00:00+00:00"
STALE_AT = "2024-01-01T00:00:00+00:00"


def _osm(
    id: str,
    name: str,
    category: str,
    lat: float,
    lon: float,
    *,
    exit_osm_id: int | None = None,
    exit_ref: str | None = None,
    vegetarian: bool | None = None,
    restroom: bool | None = None,
):
    from fakes import poi

    return poi(
        id, name, category, lat, lon,
        exit_osm_id=exit_osm_id, exit_ref=exit_ref,
        vegetarian=vegetarian, restroom=restroom,
    )


def _make_pack(
    directory,
    filename: str,
    *,
    points=((36.0, -120.0), (35.8, -120.0)),
    pois=(),
    exits=(),
    buffer_km: float = 2.0,
    tolerance_km: float = 1.0,
    pack_id: str | None = None,
    built_at: str | None = FRESH_AT,
    schema=routepack.SCHEMA_VERSION,
    origin_name: str = "North",
    destination_name: str = "South",
):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    conn = routepack.connect(path)
    if schema is not None:
        routepack.set_meta(conn, "schema_version", schema)
    if pack_id is not None:
        routepack.set_meta(conn, "pack_id", pack_id)
    if built_at is not None:
        routepack.set_meta(conn, "built_at", built_at)
    routepack.set_meta(conn, "origin_name", origin_name)
    routepack.set_meta(conn, "destination_name", destination_name)
    routepack.set_meta(conn, "origin", {"lat": points[0][0], "lon": points[0][1]})
    routepack.set_meta(conn, "destination", {"lat": points[-1][0], "lon": points[-1][1]})
    routepack.set_meta(conn, "distance_km", round(Polyline(points).total_km, 3))
    routepack.set_meta(conn, "time_s", 600.0)
    routepack.set_meta(conn, "polyline_points", list(points))
    routepack.set_meta(conn, "buffer_km", buffer_km)
    routepack.set_meta(conn, "coverage_tolerance_km", tolerance_km)
    conn.executemany(
        "INSERT OR REPLACE INTO exits(osm_id, ref, name, lat, lon) VALUES (?,?,?,?,?)",
        [(e["osm_id"], e.get("ref"), e.get("name"), e["lat"], e["lon"]) for e in exits],
    )
    pl = Polyline(points)
    for p in pois:
        routepack.add_osm_place(conn, p, pl)
    conn.commit()
    conn.close()
    return path


# --------------------------------------------------------------------------- #
# pack_info / freshness
# --------------------------------------------------------------------------- #
def test_pack_info_freshness_and_validation(tmp_path):
    pois = [_osm("osm:node/1", "Diner", "restaurant", 35.95, -120.0002, exit_osm_id=100, exit_ref="100")]
    exits = [{"osm_id": 100, "ref": "100", "name": "Exit 100", "lat": 35.95, "lon": -120.0}]
    path = _make_pack(tmp_path / "packs", "alpha.sqlite", pois=pois, exits=exits, pack_id="alpha")

    info = pack_info(path, now=NOW, max_age_days=90)
    assert info["pack_id"] == "alpha"
    assert info["schema_version"] == routepack.SCHEMA_VERSION
    assert info["schema_ok"] is True
    assert info["status"] == "fresh"
    assert info["age_days"] == 9.0
    assert info["expires_at"] is not None
    assert info["origin_name"] == "North" and info["destination_name"] == "South"
    assert info["origin"] == {"lat": 36.0, "lon": -120.0}
    assert info["destination"] == {"lat": 35.8, "lon": -120.0}
    assert info["buffer_km"] == 2.0
    assert info["coverage_tolerance_km"] == 1.0
    assert info["polyline_points"] == 2
    assert info["has_polyline"] is True
    assert info["places"] == 1 and info["exits"] == 1
    assert info["size_bytes"] > 0

    stale = pack_info(path, now=datetime(2026, 6, 1, tzinfo=timezone.utc), max_age_days=90)
    assert stale["status"] == "stale" and stale["age_days"] > 90

    no_age = _make_pack(tmp_path / "packs", "noage.sqlite", built_at=None, pack_id="noage")
    assert pack_info(no_age, now=NOW)["status"] == "unknown_built_at"

    bad_schema = _make_pack(tmp_path / "packs", "old.sqlite", schema=999, pack_id="old")
    info_old = pack_info(bad_schema, now=NOW)
    assert info_old["schema_ok"] is False and info_old["status"] == "schema_mismatch"

    unnamed = _make_pack(tmp_path / "packs", "my_named_pack.sqlite", pack_id=None)
    assert pack_info(unnamed, now=NOW)["pack_id"] == "my_named_pack"

    # Non-pack SQLite and non-SQLite files are rejected.
    other = tmp_path / "pois.sqlite"
    con = sqlite3.connect(other)
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    con.commit()
    con.close()
    with pytest.raises(NotARoutePackError):
        pack_info(other, now=NOW)

    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_text("this is not a sqlite database")
    with pytest.raises(NotARoutePackError):
        pack_info(corrupt, now=NOW)

    with pytest.raises(NotARoutePackError):
        pack_info(tmp_path / "missing.sqlite", now=NOW)


# --------------------------------------------------------------------------- #
# Registry scanning / manifest
# --------------------------------------------------------------------------- #
def test_registry_refresh_filters_non_packs_and_tracks_freshness(tmp_path):
    packs_dir = tmp_path / "packs"
    _make_pack(packs_dir, "alpha.sqlite", pack_id="alpha", built_at=FRESH_AT)
    _make_pack(packs_dir, "beta.sqlite", pack_id="beta", built_at=STALE_AT)
    _make_pack(packs_dir, "future.sqlite", pack_id="future", schema=999)
    # non-pack sqlite and corrupt files are skipped
    con = sqlite3.connect(packs_dir / "pois.sqlite")
    con.execute("CREATE TABLE pois (key INTEGER PRIMARY KEY)")
    con.commit()
    con.close()
    (packs_dir / "broken.sqlite").write_text("not sqlite")

    registry = RoutePackRegistry(packs_dir, max_age_days=90)
    manifest = registry.refresh(now=NOW)
    assert manifest["version"] == 1
    assert manifest["updated_at"] is not None
    assert registry.manifest_path.exists()
    assert not registry.manifest_path.with_name(registry.manifest_path.name + ".tmp").exists()

    ids = {e["pack_id"]: e for e in manifest["packs"]}
    assert set(ids) == {"alpha", "beta", "future"}
    assert ids["alpha"]["file"] == "alpha.sqlite"
    assert ids["alpha"]["status"] == "fresh"
    assert ids["beta"]["status"] == "stale"
    assert ids["future"]["status"] == "schema_mismatch"

    # Recompute freshness at query time without rewriting the manifest.
    all_entries = registry.entries(include_stale=True, now=NOW)
    assert {e["pack_id"] for e in all_entries} == {"alpha", "beta", "future"}
    fresh = registry.entries(include_stale=False, now=NOW)
    assert [e["pack_id"] for e in fresh] == ["alpha"]
    assert registry.get("alpha", now=NOW)["status"] == "fresh"
    assert registry.get("missing", now=NOW) is None

    # The manifest is plain JSON on disk.
    on_disk = json.loads(registry.manifest_path.read_text())
    assert {e["pack_id"] for e in on_disk["packs"]} == {"alpha", "beta", "future"}


def test_registry_register_copy_unregister_and_external(tmp_path):
    registry_dir = tmp_path / "registry"
    outside = tmp_path / "elsewhere"
    ext_path = _make_pack(outside, "external.sqlite", pack_id="external")
    copy_src = _make_pack(tmp_path / "downloads", "copied.sqlite", pack_id="copied")

    registry = RoutePackRegistry(registry_dir)
    entry = registry.register(ext_path, now=NOW)
    assert entry["pack_id"] == "external"
    assert entry["path"] == str(ext_path)
    # Not copied: manifest stores an absolute path outside the registry dir.
    manifest = registry.manifest()
    ext_entry = next(e for e in manifest["packs"] if e["pack_id"] == "external")
    assert ext_entry["file"] == str(ext_path.resolve())

    copied = registry.register(copy_src, copy=True, now=NOW)
    assert copied["pack_id"] == "copied"
    assert (registry_dir / "copied.sqlite").exists()
    assert {e["pack_id"] for e in registry.entries(now=NOW)} == {"external", "copied"}

    # refresh keeps registered external packs while rescanning the directory.
    refreshed = registry.refresh(now=NOW)
    assert {e["pack_id"] for e in refreshed["packs"]} == {"external", "copied"}

    # Re-registering the same pack id replaces the entry rather than duplicating.
    registry.register(copy_src, copy=True, now=NOW)
    assert sum(1 for e in registry.manifest()["packs"] if e["pack_id"] == "copied") == 1

    assert registry.unregister("copied") is True
    assert registry.unregister("copied") is False
    assert {e["pack_id"] for e in registry.entries(now=NOW)} == {"external"}
    assert (registry_dir / "copied.sqlite").exists()  # unregister does not delete the file

    not_a_pack = tmp_path / "not_a_pack.sqlite"
    con = sqlite3.connect(not_a_pack)
    con.execute("CREATE TABLE places (place_id TEXT)")
    con.commit()
    con.close()
    with pytest.raises(NotARoutePackError):
        registry.register(not_a_pack)


# --------------------------------------------------------------------------- #
# Coverage lookup / overlap / open_store
# --------------------------------------------------------------------------- #
def _two_packs(tmp_path, *, built_at: str = FRESH_AT):
    packs_dir = tmp_path / "packs"
    north = _make_pack(
        packs_dir, "north.sqlite", pack_id="north",
        points=[(36.0, -120.0), (35.9, -120.0)], buffer_km=2.0,
        origin_name="North", destination_name="Mid", built_at=built_at,
    )
    south = _make_pack(
        packs_dir, "south.sqlite", pack_id="south",
        points=[(35.88, -120.0), (35.78, -120.0)], buffer_km=2.0,
        origin_name="Mid", destination_name="South", built_at=built_at,
    )
    far = _make_pack(
        packs_dir, "far.sqlite", pack_id="far",
        points=[(35.0, -120.0), (34.9, -120.0)], buffer_km=2.0,
        built_at=built_at,
    )
    return packs_dir, north, south, far


def test_registry_find_covering_tolerance_staleness_and_overlap(tmp_path):
    packs_dir, north, south, far = _two_packs(tmp_path)
    registry = RoutePackRegistry(packs_dir, max_age_days=90)
    registry.refresh(now=NOW)

    only_north = registry.find_covering(35.95, -120.0, now=NOW)
    assert [e["pack_id"] for e in only_north] == ["north"]
    assert only_north[0]["offset_km"] == pytest.approx(0.0, abs=1e-3)

    only_south = registry.find_covering(35.82, -120.0, now=NOW)
    assert [e["pack_id"] for e in only_south] == ["south"]

    # Near the boundary both packs cover the point; sorted by offset.
    both = registry.find_covering(35.89, -120.0, now=NOW)
    assert {e["pack_id"] for e in both} == {"north", "south"}
    assert both == sorted(both, key=lambda e: (e["offset_km"], e["pack_id"]))

    assert registry.find_covering(35.95, -120.2, now=NOW) == []

    # Tolerance widens coverage: 0.04 deg lon at lat 35.95 is ~3.6 km off route.
    # Default buffer 2 + tolerance 1 = 3 km -> outside; tolerance 3 km -> inside.
    assert registry.find_covering(35.95, -120.04, now=NOW) == []
    widened = registry.find_covering(35.95, -120.04, tolerance_km=3.0, now=NOW)
    assert [e["pack_id"] for e in widened] == ["north"]

    # Stale packs are excluded unless explicitly requested.
    later = datetime(2026, 8, 1, tzinfo=timezone.utc)
    assert registry.find_covering(35.95, -120.0, now=later) == []
    stale_hits = registry.find_covering(35.95, -120.0, now=later, include_stale=True)
    assert [e["pack_id"] for e in stale_hits] == ["north"]
    assert stale_hits[0]["status"] == "stale"

    # Overlap helper: adjacent north/south overlap partially, far shares nothing.
    frac_ns = registry.overlap_fraction("north", "south", samples=40, now=NOW)
    assert 0.0 < frac_ns < 1.0
    assert registry.overlap_fraction("north", "far", now=NOW) == 0.0
    with pytest.raises(KeyError):
        registry.overlap_fraction("north", "missing", now=NOW)


def test_registry_open_store_filters_stale_and_schema(tmp_path):
    packs_dir = tmp_path / "packs"
    _make_pack(packs_dir, "alpha.sqlite", pack_id="alpha", built_at=FRESH_AT)
    _make_pack(packs_dir, "beta.sqlite", pack_id="beta", built_at=STALE_AT)
    _make_pack(packs_dir, "old.sqlite", pack_id="old", schema=999)
    registry = RoutePackRegistry(packs_dir, max_age_days=90)
    registry.refresh(now=NOW)

    with registry.open_store(now=NOW) as store:
        assert isinstance(store, MultiPackStore)
        assert store.pack_ids == ["alpha"]

    with registry.open_store(include_stale=True, now=NOW) as store:
        # schema_mismatch is never opened, even with include_stale=True
        assert set(store.pack_ids) == {"alpha", "beta"}

    with registry.open_store(pack_ids=["beta"], include_stale=True, now=NOW) as store:
        assert store.pack_ids == ["beta"]

    with pytest.raises(ValueError):
        registry.open_store(pack_ids=["beta"], include_stale=False, now=NOW)
    with pytest.raises(KeyError):
        registry.open_store(pack_ids=["nope"], now=NOW)
    with pytest.raises(ValueError):
        registry.open_store(pack_ids=["old"], include_stale=True, now=NOW)


# --------------------------------------------------------------------------- #
# MultiPackStore
# --------------------------------------------------------------------------- #
def _overlapping_store(tmp_path):
    packs_dir = tmp_path / "packs"
    exits = [
        {"osm_id": 100, "ref": "100", "name": "Exit 100", "lat": 35.95, "lon": -120.0},
        {"osm_id": 101, "ref": "101", "name": "Exit 101", "lat": 35.94, "lon": -120.0},
    ]
    # Pack A covers the north half, pack B the south half; both include the
    # shared fuel place at exit 100.
    shared = _osm("osm:node/shared", "Shared Fuel", "fuel", 35.95, -120.0002,
                  exit_osm_id=100, exit_ref="100")
    a_path = _make_pack(
        packs_dir, "a.sqlite", pack_id="a",
        points=[(36.0, -120.0), (35.92, -120.0)], buffer_km=2.0, exits=exits,
        pois=[
            shared,
            _osm("osm:node/a1", "A Diner", "restaurant", 35.96, -120.0002,
                 exit_osm_id=100, exit_ref="100"),
        ],
    )
    b_path = _make_pack(
        packs_dir, "b.sqlite", pack_id="b",
        points=[(35.94, -120.0), (35.85, -120.0)], buffer_km=2.0, exits=exits,
        pois=[
            shared,
            _osm("osm:node/b1", "B Fuel 1", "fuel", 35.93, -120.0002,
                 exit_osm_id=100, exit_ref="100"),
            _osm("osm:node/b2", "B Fuel 2", "fuel", 35.93, -120.0006,
                 exit_osm_id=100, exit_ref="100"),
            _osm("osm:node/veg", "Veg Stop", "restaurant", 35.90, -120.0002,
                 exit_osm_id=101, exit_ref="101", vegetarian=True, restroom=True),
        ],
    )
    return MultiPackStore([a_path, b_path])


def test_multipack_store_queries_dedup_and_stats(tmp_path):
    with _overlapping_store(tmp_path) as store:
        assert store.pack_ids == ["a", "b"]
        assert store.buffer_km == 2.0
        assert store.coverage_radius_km == 2.0
        assert store.polyline is None
        assert json.loads(store.meta()["pack_ids"]) == ["a", "b"]

        bbox = (35.84, -120.01, 36.01, -119.99)
        all_pois = store.near(bbox, None)
        ids = [p.id for p in all_pois]
        assert ids.count("osm:node/shared") == 1
        assert set(ids) == {
            "osm:node/shared", "osm:node/a1", "osm:node/b1",
            "osm:node/b2", "osm:node/veg",
        }
        # limit is applied to the combined de-duplicated result.
        assert len(store.near(bbox, None, limit=2)) == 2
        fuels = {p.id for p in store.near(bbox, ["fuel"])}
        assert fuels == {"osm:node/shared", "osm:node/b1", "osm:node/b2"}
        assert store.near((35.84, -120.01, 35.86, -119.99), None) == []

        assert store.get("osm:node/veg").name == "Veg Stop"
        assert store.get("osm:node/missing") is None

        # Cluster counts merge by taking the max per exit/category.
        assert store.cluster_counts(100, ["fuel", "restaurant"]) == {"fuel": 3, "restaurant": 1}
        assert store.cluster_counts(101, ["restaurant"]) == {"restaurant": 1}
        bulk = store.cluster_counts_many([100, 101], ["fuel", "restaurant"])
        assert bulk[100] == {"fuel": 3, "restaurant": 1}
        assert bulk[101] == {"restaurant": 1}

        # Exits dedupe by osm_id; restroom check is any-pack.
        near_exits = store.exits_near((35.93, -120.01, 35.96, -119.99))
        assert sorted(e["osm_id"] for e in near_exits) == [100, 101]
        assert store.nearest_exit(35.95, -120.0)["osm_id"] == 100
        assert store.exit_has_restroom(101) is True
        assert store.exit_has_restroom(100) is False

        stats = store.stats()
        assert stats["pois"] == 5
        assert stats["by_category"] == {"fuel": 3, "restaurant": 2}
        assert stats["exits"] == 2
        assert stats["with_vegetarian_tag"] == 1
        assert stats["with_vegetarian_affirmative"] == 1
        assert stats["with_restroom_tag"] == 1
        assert set(stats["packs"]) == {"a", "b"}


def test_multipack_store_union_coverage(tmp_path):
    with _overlapping_store(tmp_path) as store:
        # A covers the north half, B the south half; together the route is continuous.
        assert store.point_covered(35.97, -120.0) is True
        assert store.point_covered(35.90, -120.0) is True
        assert store.point_covered(35.87, -120.0) is True
        assert store.coverage_status([
            (35.97, -120.0), (35.90, -120.0), (35.87, -120.0),
        ]) == []

        # ~5.4 km east of the route is outside both pack buffers (2 + 1 km).
        uncovered = store.coverage_status([(35.90, -120.06)])
        assert len(uncovered) == 1
        lat, lon, offset = uncovered[0]
        assert (round(lat, 4), round(lon, 4)) == (35.9, -120.06)
        assert offset > 3.0
        assert store.point_covered(35.90, -120.06) is False

        # A point covered by only one pack is still covered by the union.
        assert store.point_covered(35.99, -120.0) is True
        assert store.point_covered(35.86, -120.0) is True

        # Widening tolerance can make a far point covered.
        assert store.point_covered(35.90, -120.035, tolerance_km=1.0) is False
        assert store.point_covered(35.90, -120.035, tolerance_km=3.0) is True


# --------------------------------------------------------------------------- #
# Planner over a multi-pack store crossing a pack boundary
# --------------------------------------------------------------------------- #
def test_planner_query_crosses_pack_boundary_with_multipack_store(tmp_path):
    packs_dir = tmp_path / "packs"
    north = _make_pack(
        packs_dir, "north.sqlite", pack_id="north",
        points=[(36.0, -120.0), (35.93, -120.0)], buffer_km=3.0,
        pois=[_osm("osm:node/nf", "North Fuel", "fuel", 35.96, -120.0002,
                   exit_osm_id=100, exit_ref="100")],
        exits=[{"osm_id": 100, "ref": "100", "lat": 35.96, "lon": -120.0}],
    )
    south = _make_pack(
        packs_dir, "south.sqlite", pack_id="south",
        points=[(35.93, -120.0), (35.8, -120.0)], buffer_km=3.0,
        pois=[_osm("osm:node/sf", "South Diner", "restaurant", 35.86, -120.0002,
                   exit_osm_id=101, exit_ref="101")],
        exits=[{"osm_id": 101, "ref": "101", "lat": 35.86, "lon": -120.0}],
    )
    registry = RoutePackRegistry(packs_dir, max_age_days=90)
    registry.refresh(now=NOW)
    router = StraightLineRouter(speed_kmh=60.0, circuity=1.2)
    itin = Itinerary(
        stops=[
            Stop("origin", 36.0, -120.0, kind="origin"),
            Stop("dest", 35.8, -120.0, kind="destination"),
        ],
        depart_min=minutes_from_clock("08:00"),
    )
    planner_prefs = Preferences()

    # With only the north pack the leg beyond the pack is honestly out of coverage.
    with RoutePackStore(north) as north_only:
        res_north = RoadTripPlanner(router, north_only, planner_prefs).execute(
            itin, Query(op="find_stop", category="restaurant")
        )
        assert not res_north.ok
        assert res_north.infeasible_reason == "out_of_coverage"

    # With both packs the full leg is covered and the south-pack place is found.
    with registry.open_store(now=NOW) as store:
        assert store.pack_ids == ["north", "south"]
        planner = RoadTripPlanner(router, store, planner_prefs)
        res = planner.execute(itin, Query(op="find_stop", category="restaurant"))
        assert res.ok, res.message
        assert res.selected[0].poi.id == "osm:node/sf"
        assert res.verification is not None and res.verification.ok
        assert res.itinerary_after is not None
        assert [s.name for s in res.itinerary_after.stops] == ["origin", "South Diner", "dest"]

        # Fuel in the north pack is also reachable from the same combined store.
        res_fuel = planner.execute(itin, Query(op="find_stop", category="fuel"))
        assert res_fuel.ok, res_fuel.message
        assert res_fuel.selected[0].poi.id == "osm:node/nf"


# --------------------------------------------------------------------------- #
# CLI smoke tests
# --------------------------------------------------------------------------- #
def test_cli_packs_commands(tmp_path, capsys):
    packs_dir, north, south, far = _two_packs(tmp_path, built_at=routepack.utc_now())

    assert cli_main(["packs", "refresh", "--dir", str(packs_dir)]) == 0
    out = capsys.readouterr().out
    assert "north" in out and "south" in out and "far" in out
    assert (packs_dir / "routepacks_index.json").exists()

    assert cli_main(["packs", "list", "--dir", str(packs_dir), "-v"]) == 0
    out = capsys.readouterr().out
    assert "north" in out and "south" in out
    assert "expires=" in out

    assert cli_main(["packs", "list", "--dir", str(packs_dir), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert {p["pack_id"] for p in data["packs"]} == {"north", "south", "far"}

    assert cli_main([
        "packs", "covering", "--dir", str(packs_dir),
        "--lat", "35.95", "--lon", "-120.0",
    ]) == 0
    out = capsys.readouterr().out
    assert "north" in out and "south" not in out

    assert cli_main([
        "packs", "covering", "--dir", str(packs_dir),
        "--lat", "35.95", "--lon", "-120.2",
    ]) == 1
    assert "No route pack covers" in capsys.readouterr().out

    # info --pack accepts a registry directory too.
    assert cli_main(["info", "--pack", str(packs_dir)]) == 0
    out = capsys.readouterr().out
    assert "Route packs in" in out and "north" in out
