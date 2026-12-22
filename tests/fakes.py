"""In-memory fakes for deterministic planner unit tests (no Valhalla tiles needed)."""

from __future__ import annotations

from typing import Sequence

from roadtrip.geo import haversine_km
from roadtrip.models import Poi
from roadtrip.routing import MatrixResult, RouteResult
from roadtrip.store import SCHEMA, PoiStore


class StraightLineRouter:
    """A router whose travel time is haversine * circuity / speed.

    It has the same interface as ``ValhallaRouter`` so planner logic
    (retrieval filters, detour math, constraints, verification) can be tested
    without any tiles or network.
    """

    def __init__(self, speed_kmh: float = 60.0, circuity: float = 1.2):
        self.speed_kmh = speed_kmh
        self.circuity = circuity
        self.stats: dict = {}

    def _time_s(self, a, b) -> float:
        return haversine_km(a, b) * self.circuity / self.speed_kmh * 3600.0

    def route(self, points: Sequence[tuple[float, float]], costing=None) -> RouteResult:
        pts = [(float(p[0]), float(p[1])) for p in points]
        legs = [self._time_s(a, b) for a, b in zip(pts, pts[1:])]
        dists = [haversine_km(a, b) * self.circuity for a, b in zip(pts, pts[1:])]
        return RouteResult(
            time_s=sum(legs), dist_km=sum(dists), points=pts, leg_times_s=legs, leg_dists_km=dists
        )

    def matrix(self, sources, targets, costing=None) -> MatrixResult:
        times = [[self._time_s(s, t) for t in targets] for s in sources]
        dists = [[haversine_km(s, t) * self.circuity for t in targets] for s in sources]
        return MatrixResult(times_s=times, dists_km=dists)

    def snap(self, points, costing=None):
        return list(points)


def poi(
    id: str,
    name: str,
    category: str,
    lat: float,
    lon: float,
    *,
    opening_hours: str | None = None,
    vegetarian: bool | None = None,
    vegan: bool | None = None,
    restroom: bool | None = None,
    exit_osm_id: int | None = None,
    exit_ref: str | None = None,
) -> Poi:
    return Poi(
        key=None,
        id=id,
        source="test",
        name=name,
        category=category,
        lat=lat,
        lon=lon,
        opening_hours=opening_hours,
        vegetarian=vegetarian,
        vegan=vegan,
        restroom=restroom,
        exit_osm_id=exit_osm_id,
        exit_ref=exit_ref,
    )


def make_store(pois: Sequence[Poi], exits: Sequence[dict] = ()) -> PoiStore:
    """Create an in-memory PoiStore using the production schema."""
    store = PoiStore(":memory:")
    store.conn.executescript(SCHEMA)
    store.conn.executemany(
        "INSERT INTO exits(osm_id, ref, name, lat, lon) VALUES (?,?,?,?,?)",
        [(e["osm_id"], e.get("ref"), e.get("name"), e["lat"], e["lon"]) for e in exits],
    )
    for key, p in enumerate(pois, start=1):
        store.conn.execute(
            "INSERT INTO pois(key, id, source, name, category, lat, lon, opening_hours, vegetarian,"
            " vegan, restroom, brand, exit_osm_id, exit_ref, updated_at, tags_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                key, p.id, p.source, p.name, p.category, p.lat, p.lon, p.opening_hours,
                None if p.vegetarian is None else int(p.vegetarian),
                None if p.vegan is None else int(p.vegan),
                None if p.restroom is None else int(p.restroom),
                p.brand, p.exit_osm_id, p.exit_ref, p.updated_at, "{}",
            ),
        )
        store.conn.execute(
            "INSERT INTO pois_rtree(key, min_lat, max_lat, min_lon, max_lon) VALUES (?,?,?,?,?)",
            (key, p.lat, p.lat, p.lon, p.lon),
        )
    store.conn.commit()
    return store
