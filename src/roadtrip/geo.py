"""Pure geometry helpers: distance, polyline projection, along-route coordinates.

A route is represented as a :class:`Polyline` of ``(lat, lon)`` points. Every
POI can then be projected onto the route, yielding an **along-route** distance
in km (how far ahead of the origin it is) and an **offset** in km (straight-line
distance from the route). "Along-route" ordering is what makes backtracking
detection a one-line comparison instead of a routing problem.

Projection uses a local equirectangular (flat-earth) approximation per query
point. At corridor scale (~2.5 deg of latitude) the error is well below 0.5%.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass
from typing import Iterable, Sequence

EARTH_RADIUS_KM = 6371.0088
KM_PER_DEG_LAT = 110.574
KM_PER_DEG_LON_EQ = 111.320

LatLon = tuple[float, float]
BBox = tuple[float, float, float, float]  # (min_lat, min_lon, max_lat, max_lon)


def haversine_km(a: LatLon, b: LatLon) -> float:
    """Great-circle distance between two (lat, lon) points in km."""
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(h)))


def bbox_expand_km(bbox: BBox, km: float) -> BBox:
    """Expand a (min_lat, min_lon, max_lat, max_lon) box by ``km`` on every side."""
    min_lat, min_lon, max_lat, max_lon = bbox
    dlat = km / KM_PER_DEG_LAT
    mid_lat = (min_lat + max_lat) / 2
    dlon = km / (KM_PER_DEG_LON_EQ * max(0.1, math.cos(math.radians(mid_lat))))
    return (min_lat - dlat, min_lon - dlon, max_lat + dlat, max_lon + dlon)


def bbox_union(boxes: Iterable[BBox]) -> BBox:
    boxes = list(boxes)
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


@dataclass(frozen=True)
class Projection:
    """Result of projecting a point onto a polyline."""

    along_km: float          # distance from the polyline start to the closest point
    offset_km: float         # straight-line distance from the point to the polyline
    segment: int             # index of the closest segment
    point: LatLon            # closest point on the polyline


class Polyline:
    """An ordered list of (lat, lon) points with cumulative distance helpers."""

    def __init__(self, points: Sequence[LatLon]):
        if len(points) < 2:
            raise ValueError("Polyline needs at least two points")
        self.points: list[LatLon] = [(float(p[0]), float(p[1])) for p in points]
        cum = [0.0]
        for a, b in zip(self.points, self.points[1:]):
            cum.append(cum[-1] + haversine_km(a, b))
        self.cum_km: list[float] = cum

    @property
    def total_km(self) -> float:
        return self.cum_km[-1]

    def __len__(self) -> int:
        return len(self.points)

    def bbox(self) -> BBox:
        lats = [p[0] for p in self.points]
        lons = [p[1] for p in self.points]
        return (min(lats), min(lons), max(lats), max(lons))

    def project(self, lat: float, lon: float) -> Projection:
        """Nearest point on the polyline to (lat, lon)."""
        kx = KM_PER_DEG_LON_EQ * math.cos(math.radians(lat))
        ky = KM_PER_DEG_LAT
        best_d2 = float("inf")
        best = (0, 0.0, self.points[0])
        pts = self.points
        for i in range(len(pts) - 1):
            lat1, lon1 = pts[i]
            lat2, lon2 = pts[i + 1]
            ax, ay = (lon1 - lon) * kx, (lat1 - lat) * ky
            bx, by = (lon2 - lon) * kx, (lat2 - lat) * ky
            dx, dy = bx - ax, by - ay
            seg2 = dx * dx + dy * dy
            if seg2 == 0.0:
                t = 0.0
            else:
                t = max(0.0, min(1.0, -(ax * dx + ay * dy) / seg2))
            px, py = ax + t * dx, ay + t * dy
            d2 = px * px + py * py
            if d2 < best_d2:
                best_d2 = d2
                point = (lat1 + t * (lat2 - lat1), lon1 + t * (lon2 - lon1))
                best = (i, t, point)
        i, t, point = best
        along = self.cum_km[i] + t * (self.cum_km[i + 1] - self.cum_km[i])
        return Projection(along_km=along, offset_km=math.sqrt(best_d2), segment=i, point=point)

    def point_at_km(self, km: float) -> LatLon:
        """Interpolated (lat, lon) at ``km`` along the polyline (clamped)."""
        if km <= 0:
            return self.points[0]
        if km >= self.total_km:
            return self.points[-1]
        i = bisect_right(self.cum_km, km) - 1
        i = max(0, min(i, len(self.points) - 2))
        seg = self.cum_km[i + 1] - self.cum_km[i]
        t = 0.0 if seg == 0 else (km - self.cum_km[i]) / seg
        (lat1, lon1), (lat2, lon2) = self.points[i], self.points[i + 1]
        return (lat1 + t * (lat2 - lat1), lon1 + t * (lon2 - lon1))

    def fraction_at_km(self, km: float) -> float:
        if self.total_km <= 0:
            return 0.0
        return max(0.0, min(1.0, km / self.total_km))

    def slice(self, start_km: float, end_km: float) -> list[LatLon]:
        """Sub-polyline between two along-route distances, inclusive of endpoints."""
        start_km = max(0.0, min(start_km, self.total_km))
        end_km = max(start_km, min(end_km, self.total_km))
        out: list[LatLon] = [self.point_at_km(start_km)]
        for pt, cum in zip(self.points, self.cum_km):
            if start_km < cum < end_km:
                out.append(pt)
        out.append(self.point_at_km(end_km))
        # de-duplicate consecutive identical points
        dedup = [out[0]]
        for pt in out[1:]:
            if pt != dedup[-1]:
                dedup.append(pt)
        return dedup if len(dedup) >= 2 else [out[0], out[-1]]

    def bbox_between(self, start_km: float, end_km: float) -> BBox:
        pts = self.slice(start_km, end_km)
        lats = [p[0] for p in pts]
        lons = [p[1] for p in pts]
        return (min(lats), min(lons), max(lats), max(lons))


def decode_polyline(encoded: str, precision: int = 6) -> list[LatLon]:
    """Decode a Google/Valhalla encoded polyline into ``[(lat, lon), ...]``."""
    factor = float(10**precision)
    coords: list[LatLon] = []
    index = lat = lon = 0
    n = len(encoded)
    while index < n:
        for target in ("lat", "lon"):
            result = shift = 0
            while True:
                b = ord(encoded[index]) - 63
                index += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if (result & 1) else (result >> 1)
            if target == "lat":
                lat += delta
            else:
                lon += delta
        coords.append((lat / factor, lon / factor))
    return coords
