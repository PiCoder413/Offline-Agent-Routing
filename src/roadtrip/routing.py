"""In-process Valhalla wrapper (pyvalhalla).

Valhalla is reused as-is for routing and time-distance matrices: no routing
algorithms are implemented in this project. Tiles are built from an OSM
corridor extract and read from disk, so everything works with no network.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

import valhalla

from .geo import Polyline, decode_polyline

LatLon = tuple[float, float]


class RoutingError(RuntimeError):
    pass


@dataclass
class RouteResult:
    time_s: float
    dist_km: float
    points: list[LatLon]
    leg_times_s: list[float] = field(default_factory=list)
    leg_dists_km: list[float] = field(default_factory=list)
    _polyline: Polyline | None = field(default=None, repr=False)

    @property
    def polyline(self) -> Polyline:
        if self._polyline is None:
            self._polyline = Polyline(self.points)
        return self._polyline


@dataclass
class MatrixResult:
    times_s: list[list[float | None]]
    dists_km: list[list[float | None]]

    def time_s(self, i: int, j: int) -> float | None:
        return self.times_s[i][j]

    def dist_km(self, i: int, j: int) -> float | None:
        return self.dists_km[i][j]


def make_valhalla_config(tile_dir: str | Path, *, max_matrix_locations: int = 300) -> dict:
    """Build a Valhalla config dict for local, extract-free tile usage."""
    tile_dir = Path(tile_dir).resolve()
    tile_dir.mkdir(parents=True, exist_ok=True)
    cfg = valhalla.get_config(tile_dir=str(tile_dir), tile_extract="")
    cfg["logging"]["type"] = "std_err"
    cfg["mjolnir"]["admin"] = ""
    cfg["mjolnir"]["timezone"] = ""
    cfg["mjolnir"]["landmarks"] = ""
    cfg["mjolnir"]["traffic_extract"] = ""
    cfg["service_limits"]["auto"]["max_matrix_locations"] = max_matrix_locations
    return cfg


def write_valhalla_config(tile_dir: str | Path, out_path: str | Path, **kwargs) -> dict:
    cfg = make_valhalla_config(tile_dir, **kwargs)
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps(cfg, indent=1))
    return cfg


class ValhallaRouter:
    """Thin wrapper over ``valhalla.Actor`` with a small, typed surface."""

    def __init__(self, config_path: str | Path, costing: str = "auto"):
        self.config_path = str(config_path)
        self.costing = costing
        self.actor = valhalla.Actor(self.config_path)
        self.stats = {"route_calls": 0, "matrix_calls": 0, "matrix_cells": 0, "locate_calls": 0}

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _loc(p: LatLon) -> dict:
        return {"lat": float(p[0]), "lon": float(p[1])}

    # -- public API ------------------------------------------------------
    def route(self, points: Sequence[LatLon], costing: str | None = None) -> RouteResult:
        if len(points) < 2:
            raise ValueError("route() needs at least two points")
        req = {
            "locations": [self._loc(p) for p in points],
            "costing": costing or self.costing,
            "units": "kilometers",
            "directions_options": {"units": "kilometers"},
        }
        t0 = time.perf_counter()
        resp = self.actor.route(req)
        self.stats["route_calls"] += 1
        self.stats.setdefault("route_seconds", 0.0)
        self.stats["route_seconds"] += time.perf_counter() - t0
        if "trip" not in resp:
            raise RoutingError(str(resp)[:500])
        trip = resp["trip"]
        points: list[LatLon] = []
        leg_times: list[float] = []
        leg_dists: list[float] = []
        for leg in trip["legs"]:
            leg_pts = decode_polyline(leg["shape"])
            if points and leg_pts and points[-1] == leg_pts[0]:
                leg_pts = leg_pts[1:]
            points.extend(leg_pts)
            summary = leg.get("summary", {})
            leg_times.append(float(summary.get("time", 0.0)))
            leg_dists.append(float(summary.get("length", 0.0)))
        summary = trip["summary"]
        return RouteResult(
            time_s=float(summary["time"]),
            dist_km=float(summary["length"]),
            points=points,
            leg_times_s=leg_times,
            leg_dists_km=leg_dists,
        )

    def matrix(
        self,
        sources: Sequence[LatLon],
        targets: Sequence[LatLon],
        costing: str | None = None,
    ) -> MatrixResult:
        if not sources or not targets:
            raise ValueError("matrix() needs at least one source and one target")
        req = {
            "sources": [self._loc(p) for p in sources],
            "targets": [self._loc(p) for p in targets],
            "costing": costing or self.costing,
            "units": "kilometers",
        }
        t0 = time.perf_counter()
        resp = self.actor.matrix(req)
        self.stats["matrix_calls"] += 1
        self.stats["matrix_cells"] += len(sources) * len(targets)
        self.stats.setdefault("matrix_seconds", 0.0)
        self.stats["matrix_seconds"] += time.perf_counter() - t0
        table = resp.get("sources_to_targets")
        if table is None:
            raise RoutingError(str(resp)[:500])
        times: list[list[float | None]] = []
        dists: list[list[float | None]] = []
        for row in table:
            t_row: list[float | None] = []
            d_row: list[float | None] = []
            for cell in row:
                t_val = cell.get("time", cell.get("duration"))
                d_val = cell.get("distance")
                t_row.append(None if t_val is None else float(t_val))
                d_row.append(None if d_val is None else float(d_val))
            times.append(t_row)
            dists.append(d_row)

        # pyvalhalla 3.9.3 can return null cells for very long pairs in tiny
        # matrices (observed for 1x1 and 2x2 calls across the ~322 km corridor
        # past ~310 km, while 3x3+ matrices are populated). Fill a sparse set of
        # missing off-diagonal cells with single-pair route() results.
        missing = [
            (i, j)
            for i in range(len(sources))
            for j in range(len(targets))
            if times[i][j] is None and sources[i] != targets[j]
        ]
        for i, j in missing[:8]:
            try:
                r = self.route([sources[i], targets[j]], costing=costing)
            except Exception:  # noqa: BLE001 - genuinely unroutable pairs stay None
                continue
            times[i][j] = r.time_s
            dists[i][j] = r.dist_km
        return MatrixResult(times_s=times, dists_km=dists)

    def locate(self, point: LatLon, costing: str | None = None) -> LatLon:
        """Snap one point to the routable network; returns the snapped (lat, lon)."""
        return self.snap([point], costing=costing)[0]

    def snap(self, points: Sequence[LatLon], costing: str | None = None) -> list[LatLon]:
        """Snap points to the network via Valhalla ``/locate``.

        Valhalla returns the *input* point plus candidate edges; when an edge
        carries a correlated point we use it, otherwise the input point is kept
        (Valhalla itself snaps to the nearest edge during routing).
        """
        if not points:
            return []
        req = {"locations": [self._loc(p) for p in points], "costing": costing or self.costing}
        resp = self.actor.locate(req)
        self.stats["locate_calls"] += 1
        out: list[LatLon] = []
        for item, original in zip(resp, points):
            lat = item.get("input_lat", item.get("lat"))
            lon = item.get("input_lon", item.get("lon"))
            corners = item.get("edges") or []
            if corners:
                lat = corners[0].get("correlated_lat", lat)
                lon = corners[0].get("correlated_lon", lon)
            out.append((float(lat), float(lon)) if lat is not None and lon is not None else original)
        return out
