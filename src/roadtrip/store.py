"""SQLite-backed POI + highway-exit store with an R*Tree spatial index."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterable, Sequence

from .geo import BBox, haversine_km
from .models import Poi

# Name of the Spatialite-free schema used by the store.
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS pois (
    key INTEGER PRIMARY KEY,
    id TEXT UNIQUE NOT NULL,
    source TEXT NOT NULL,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    opening_hours TEXT,
    vegetarian INTEGER,
    vegan INTEGER,
    restroom INTEGER,
    brand TEXT,
    exit_osm_id INTEGER,
    exit_ref TEXT,
    updated_at TEXT,
    tags_json TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS pois_rtree USING rtree(
    key, min_lat, max_lat, min_lon, max_lon
);
CREATE INDEX IF NOT EXISTS pois_category ON pois(category);
CREATE INDEX IF NOT EXISTS pois_exit ON pois(exit_osm_id);
CREATE TABLE IF NOT EXISTS exits (
    osm_id INTEGER PRIMARY KEY,
    ref TEXT,
    name TEXT,
    lat REAL NOT NULL,
    lon REAL NOT NULL
);
"""


class PoiStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "PoiStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- metadata --------------------------------------------------------
    def meta(self) -> dict[str, str]:
        return {r["key"]: r["value"] for r in self.conn.execute("SELECT key, value FROM meta")}

    # -- POI queries -----------------------------------------------------
    @staticmethod
    def _row_to_poi(row: sqlite3.Row) -> Poi:
        def opt_bool(v):
            return None if v is None else bool(v)

        tags = {}
        if row["tags_json"]:
            try:
                tags = json.loads(row["tags_json"])
            except json.JSONDecodeError:
                tags = {}
        return Poi(
            key=row["key"],
            id=row["id"],
            source=row["source"],
            name=row["name"],
            category=row["category"],
            lat=row["lat"],
            lon=row["lon"],
            opening_hours=row["opening_hours"],
            vegetarian=opt_bool(row["vegetarian"]),
            vegan=opt_bool(row["vegan"]),
            restroom=opt_bool(row["restroom"]),
            brand=row["brand"],
            exit_osm_id=row["exit_osm_id"],
            exit_ref=row["exit_ref"],
            updated_at=row["updated_at"],
            tags=tags,
        )

    def near(
        self,
        bbox: BBox,
        categories: Sequence[str] | None = None,
        limit: int = 2000,
    ) -> list[Poi]:
        min_lat, min_lon, max_lat, max_lon = bbox
        params: list = [max_lat, min_lat, max_lon, min_lon]
        sql = [
            "SELECT p.* FROM pois p JOIN pois_rtree r ON p.key = r.key",
            "WHERE r.min_lat <= ? AND r.max_lat >= ? AND r.min_lon <= ? AND r.max_lon >= ?",
        ]
        if categories:
            sql.append(f"AND p.category IN ({','.join('?' * len(categories))})")
            params.extend(categories)
        sql.append("LIMIT ?")
        params.append(limit)
        rows = self.conn.execute(" ".join(sql), params).fetchall()
        return [self._row_to_poi(r) for r in rows]

    def get(self, poi_id: str) -> Poi | None:
        row = self.conn.execute("SELECT * FROM pois WHERE id = ?", (poi_id,)).fetchone()
        return self._row_to_poi(row) if row else None

    def cluster_counts(self, exit_osm_id: int, categories: Sequence[str]) -> dict[str, int]:
        if not categories:
            return {}
        q = ",".join("?" * len(categories))
        rows = self.conn.execute(
            f"SELECT category, COUNT(*) AS n FROM pois WHERE exit_osm_id = ? "
            f"AND category IN ({q}) GROUP BY category",
            (exit_osm_id, *categories),
        ).fetchall()
        return {r["category"]: r["n"] for r in rows}

    def cluster_counts_many(
        self,
        exit_osm_ids: Sequence[int],
        categories: Sequence[str],
    ) -> dict[int, dict[str, int]]:
        """Batch form of ``cluster_counts`` for a set of exits (one SQL query)."""
        ids = list(dict.fromkeys(int(e) for e in exit_osm_ids if e is not None))
        if not ids or not categories:
            return {}
        id_q = ",".join("?" * len(ids))
        cat_q = ",".join("?" * len(categories))
        rows = self.conn.execute(
            f"SELECT exit_osm_id, category, COUNT(*) AS n FROM pois "
            f"WHERE exit_osm_id IN ({id_q}) AND category IN ({cat_q}) "
            f"GROUP BY exit_osm_id, category",
            (*ids, *categories),
        ).fetchall()
        out: dict[int, dict[str, int]] = {}
        for r in rows:
            out.setdefault(r["exit_osm_id"], {})[r["category"]] = r["n"]
        return out

    # -- exits -----------------------------------------------------------
    def exits_near(self, bbox: BBox) -> list[dict]:
        min_lat, min_lon, max_lat, max_lon = bbox
        rows = self.conn.execute(
            "SELECT * FROM exits WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
            (min_lat, max_lat, min_lon, max_lon),
        ).fetchall()
        return [dict(r) for r in rows]

    def nearest_exit(self, lat: float, lon: float, max_km: float = 2.5) -> dict | None:
        bbox = (lat - 0.05, lon - 0.06, lat + 0.05, lon + 0.06)
        best, best_d = None, max_km
        for ex in self.exits_near(bbox):
            d = haversine_km((lat, lon), (ex["lat"], ex["lon"]))
            if d <= best_d:
                best, best_d = ex, d
        return best

    def exit_has_restroom(self, exit_osm_id: int) -> bool:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM pois WHERE exit_osm_id = ? AND "
            "(category IN ('restroom','rest_area') OR restroom = 1)",
            (exit_osm_id,),
        ).fetchone()
        return row[0] > 0

    def stats(self) -> dict:
        out: dict = {}
        out["pois"] = self.conn.execute("SELECT COUNT(*) FROM pois").fetchone()[0]
        out["by_category"] = {
            r[0]: r[1]
            for r in self.conn.execute("SELECT category, COUNT(*) FROM pois GROUP BY category ORDER BY 2 DESC")
        }
        out["exits"] = self.conn.execute("SELECT COUNT(*) FROM exits").fetchone()[0]
        out["with_opening_hours"] = self.conn.execute(
            "SELECT COUNT(*) FROM pois WHERE opening_hours IS NOT NULL AND opening_hours != ''"
        ).fetchone()[0]
        out["with_vegetarian_tag"] = self.conn.execute(
            "SELECT COUNT(*) FROM pois WHERE vegetarian IS NOT NULL OR vegan IS NOT NULL"
        ).fetchone()[0]
        out["with_vegetarian_affirmative"] = self.conn.execute(
            "SELECT COUNT(*) FROM pois WHERE vegetarian = 1 OR vegan = 1"
        ).fetchone()[0]
        out["with_restroom_tag"] = self.conn.execute(
            "SELECT COUNT(*) FROM pois WHERE restroom IS NOT NULL"
        ).fetchone()[0]
        return out
