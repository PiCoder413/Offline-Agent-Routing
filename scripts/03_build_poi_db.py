#!/usr/bin/env python3
"""Build the local POI SQLite store (with R*Tree index) from the corridor extract.

Extracts:
  * POIs: fuel, charging, restaurant, fast_food, cafe, convenience, restroom,
    rest_area (highway=rest_area|services), water
  * Attributes: name, brand, opening_hours, diet:vegetarian/vegan, toilets
  * Highway exits: nodes tagged ``highway=motorway_junction`` (ref/name)
  * Exit association: each POI is linked to its nearest exit within
    ``exit_assoc_radius_km`` -> the basis for "service cluster" queries.

Data source: OpenStreetMap (ODbL 1.0). Redistribution requires attribution and
share-alike of derivative databases.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import osmium

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from roadtrip.config import cache_dir, data_dir  # noqa: E402
from roadtrip.geo import haversine_km  # noqa: E402
from roadtrip.store import SCHEMA  # noqa: E402

# Keys worth keeping in tags_json (keeps the DB compact while preserving evidence).
KEEP_TAG_PREFIXES = ("diet:", "payment:", "fuel:")
KEEP_TAG_KEYS = {
    "amenity", "shop", "highway", "cuisine", "opening_hours", "brand", "operator",
    "toilets", "wheelchair", "access", "outdoor_seating", "drive_through", "takeaway",
    "delivery", "construction", "description", "website", "phone", "addr:city",
    "addr:state", "population", "lit", "staffed", "seasonal", "capacity", "surveillance",
    "truck", "hgv", "motorhome", "caravans", "shower", "drinking_water", "dog",
    "parking", "layer", "bridge", "tunnel", "ref", "network", "direction",
}


def classify(tags: dict[str, str]) -> str | None:
    amenity = tags.get("amenity")
    highway = tags.get("highway")
    shop = tags.get("shop")
    if highway in ("rest_area", "services"):
        return "rest_area"
    if amenity == "fuel":
        return "fuel"
    if amenity == "charging_station":
        return "charging"
    if amenity == "restaurant":
        return "restaurant"
    if amenity == "fast_food":
        return "fast_food"
    if amenity == "cafe":
        return "cafe"
    if amenity == "toilets":
        return "restroom"
    if amenity == "drinking_water":
        return "water"
    if shop in ("convenience", "supermarket"):
        return "convenience"
    return None


def tri_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    v = value.strip().lower()
    if v in ("yes", "true", "1", "designated", "only"):
        return True
    if v in ("no", "false", "0", "none"):
        return False
    return None


def timestamp_str(obj) -> str | None:
    ts = getattr(obj, "timestamp", None)
    if ts is None:
        return None
    try:
        return ts.isoformat()
    except AttributeError:
        return str(ts)


def kept_tags(tags) -> dict[str, str]:
    out = {}
    for tag in tags:
        k, v = tag.k, tag.v
        if k in KEEP_TAG_KEYS or k.startswith(KEEP_TAG_PREFIXES):
            out[k] = v
    return out


def cluster_statistics(conn: sqlite3.Connection) -> dict:
    def one(sql: str, *params):
        return conn.execute(sql, params).fetchone()[0]

    by_cat = {r[0]: r[1] for r in conn.execute("SELECT category, COUNT(*) FROM pois GROUP BY category ORDER BY 2 DESC")}
    out: dict = {"by_category": by_cat}
    out["with_opening_hours"] = {}
    out["with_vegetarian_or_vegan"] = {}
    for cat in ("restaurant", "fast_food", "cafe", "fuel", "rest_area"):
        total = by_cat.get(cat, 0)
        if not total:
            continue
        out["with_opening_hours"][cat] = one(
            "SELECT COUNT(*) FROM pois WHERE category=? AND opening_hours IS NOT NULL AND opening_hours != ''", cat
        )
        out["with_vegetarian_or_vegan"][cat] = one(
            "SELECT COUNT(*) FROM pois WHERE category=? AND (vegetarian=1 OR vegan=1)", cat
        )

    # Service-cluster coverage per exit
    exits = conn.execute("SELECT osm_id FROM exits").fetchall()
    fuel_exits = food2_exits = restroom_exits = any_poi_exits = 0
    for (eid,) in exits:
        counts = {r[0]: r[1] for r in conn.execute(
            "SELECT category, COUNT(*) FROM pois WHERE exit_osm_id=? GROUP BY category", (eid,)
        )}
        if counts:
            any_poi_exits += 1
        if counts.get("fuel", 0) >= 1:
            fuel_exits += 1
        if counts.get("restaurant", 0) + counts.get("fast_food", 0) + counts.get("cafe", 0) >= 2:
            food2_exits += 1
        if counts.get("restroom", 0) + counts.get("rest_area", 0) >= 1:
            restroom_exits += 1
    out["clusters"] = {
        "exits": len(exits),
        "exits_with_any_poi": any_poi_exits,
        "exits_with_fuel": fuel_exits,
        "exits_with_2plus_food_options": food2_exits,
        "exits_with_restroom_or_rest_area": restroom_exits,
    }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pbf", default=str(cache_dir() / "corridor.osm.pbf"))
    ap.add_argument("--out", default=str(data_dir() / "pois.sqlite"))
    ap.add_argument("--exit-radius-km", type=float, default=2.0)
    ap.add_argument("--corridor", default=str(ROOT / "data" / "corridor.json"))
    args = ap.parse_args()

    pbf = Path(args.pbf)
    if not pbf.exists():
        print(f"[pois] missing extract: {pbf}", file=sys.stderr)
        return 1

    t0 = time.time()
    pois: list[dict] = []
    exits: list[dict] = []

    for obj in osmium.FileProcessor(str(pbf)).with_locations():
        tags = obj.tags
        if not tags:
            continue
        if isinstance(obj, osmium.osm.Node):
            if tags.get("highway") == "motorway_junction":
                exits.append({
                    "osm_id": obj.id,
                    "ref": tags.get("ref"),
                    "name": tags.get("name"),
                    "lat": obj.location.lat,
                    "lon": obj.location.lon,
                })
            category = classify(tags)
            if category is None:
                continue
            lat, lon = obj.location.lat, obj.location.lon
            otype, oid = "node", obj.id
        elif isinstance(obj, osmium.osm.Way):
            category = classify(tags)
            if category is None:
                continue
            coords = [(n.location.lat, n.location.lon) for n in obj.nodes if n.location.valid()]
            if not coords:
                continue
            lat = sum(c[0] for c in coords) / len(coords)
            lon = sum(c[1] for c in coords) / len(coords)
            otype, oid = "way", obj.id
        else:
            continue

        name = tags.get("name") or tags.get("brand") or tags.get("operator")
        if not name:
            name = category.replace("_", " ").title()
        vegetarian = tri_bool(tags.get("diet:vegetarian"))
        vegan = tri_bool(tags.get("diet:vegan"))
        if vegetarian is None:
            cuisine = tags.get("cuisine", "").lower()
            if "vegetarian" in cuisine or "vegan" in cuisine:
                vegetarian = True
        if tags.get("toilets") == "yes" and category in ("rest_area", "fuel", "convenience"):
            restroom = True
        else:
            restroom = tri_bool(tags.get("toilets"))
        pois.append({
            "id": f"osm:{otype}/{oid}",
            "source": "osm",
            "name": name,
            "category": category,
            "lat": round(lat, 7),
            "lon": round(lon, 7),
            "opening_hours": tags.get("opening_hours"),
            "vegetarian": vegetarian,
            "vegan": vegan,
            "restroom": restroom,
            "brand": tags.get("brand"),
            "updated_at": timestamp_str(obj),
            "tags": kept_tags(tags),
        })

    print(f"[pois] parsed {len(pois)} POIs and {len(exits)} motorway exits in {time.time() - t0:.1f} s")

    # --- associate POIs with the nearest exit within radius -----------------
    by_lat: dict[int, list[dict]] = {}
    for ex in exits:
        by_lat.setdefault(int(math.floor(ex["lat"] * 20)), []).append(ex)  # ~5.5 km buckets
    assigned = 0
    for p in pois:
        b = int(math.floor(p["lat"] * 20))
        best, best_d = None, args.exit_radius_km
        for kb in (b - 1, b, b + 1):
            for ex in by_lat.get(kb, []):
                d = haversine_km((p["lat"], p["lon"]), (ex["lat"], ex["lon"]))
                if d <= best_d:
                    best, best_d = ex, d
        if best is not None:
            p["exit_osm_id"] = best["osm_id"]
            p["exit_ref"] = best["ref"]
            assigned += 1
        else:
            p["exit_osm_id"] = None
            p["exit_ref"] = None
    print(f"[pois] {assigned}/{len(pois)} POIs associated with an exit within {args.exit_radius_km} km")

    # --- write SQLite --------------------------------------------------------
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    conn = sqlite3.connect(str(out))
    conn.executescript(SCHEMA)
    corridor = json.loads(Path(args.corridor).read_text())
    conn.executemany(
        "INSERT INTO exits(osm_id, ref, name, lat, lon) VALUES (?,?,?,?,?)",
        [(e["osm_id"], e["ref"], e["name"], e["lat"], e["lon"]) for e in exits],
    )
    for key, p in enumerate(pois, start=1):
        conn.execute(
            "INSERT INTO pois(key, id, source, name, category, lat, lon, opening_hours, vegetarian, vegan,"
            " restroom, brand, exit_osm_id, exit_ref, updated_at, tags_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                key, p["id"], p["source"], p["name"], p["category"], p["lat"], p["lon"],
                p["opening_hours"],
                None if p["vegetarian"] is None else int(p["vegetarian"]),
                None if p["vegan"] is None else int(p["vegan"]),
                None if p["restroom"] is None else int(p["restroom"]),
                p["brand"], p["exit_osm_id"], p["exit_ref"], p["updated_at"], json.dumps(p["tags"]),
            ),
        )
        conn.execute(
            "INSERT INTO pois_rtree(key, min_lat, max_lat, min_lon, max_lon) VALUES (?,?,?,?,?)",
            (key, p["lat"], p["lat"], p["lon"], p["lon"]),
        )
    meta = {
        "source": "OpenStreetMap via Geofabrik california-latest.osm.pbf",
        "license": "ODbL 1.0 (attribution: © OpenStreetMap contributors)",
        "corridor_id": corridor["id"],
        "corridor_name": corridor["name"],
        "exit_assoc_radius_km": str(args.exit_radius_km),
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    conn.executemany("INSERT INTO meta(key, value) VALUES (?,?)", list(meta.items()))
    conn.commit()

    stats = cluster_statistics(conn)
    stats.update({"pois": len(pois), "exits": len(exits), "exit_assoc_radius_km": args.exit_radius_km})
    conn.close()

    report = out.parent / "poi_db_report.json"
    report.write_text(json.dumps(stats, indent=2))
    print(json.dumps(stats, indent=2))
    print(f"[pois] wrote {out} ({out.stat().st_size / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
