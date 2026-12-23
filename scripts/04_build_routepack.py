#!/usr/bin/env python3
"""Build a route pack (provenance-first SQLite) for a concrete route.

Default route: the corridor start -> end (Santa Nella -> Tejon Pass / Lebec),
routed with local Valhalla. Places come from the OSM POI store plus, when the
Overture cache from ``scripts/04_overture_report.py`` exists, Overture Places
records fused with per-source separation and confidence.

Output: ``data/prepared/routepack_i5.sqlite`` (gitignored) and a JSON report
in ``docs/results/routepack_report.json``.

Usage:
  .venv/bin/python scripts/04_build_routepack.py
  .venv/bin/python scripts/04_build_routepack.py --no-overture --buffer-km 8
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from roadtrip import routepack  # noqa: E402
from roadtrip.config import cache_dir, corridor_path, data_dir, poi_db_path, valhalla_config_path  # noqa: E402
from roadtrip.geo import bbox_expand_km  # noqa: E402
from roadtrip.routing import ValhallaRouter  # noqa: E402
from roadtrip.store import PoiStore  # noqa: E402

OVERTURE_RELEASE = "2026-12-16.0"
OVERTURE_MAPPED_CATEGORIES = (
    "fast_food_restaurant", "coffee_shop", "cafe", "gas_station", "fueling_station",
    "convenience_store", "grocery_store", "supermarket", "ev_charging_station",
    "public_restroom", "rest_stop",
)


def load_overture_rows(parquet: Path, bbox: tuple[float, float, float, float]) -> list[dict]:
    """Load mapped-category Overture places in a (min_lat, min_lon, max_lat, max_lon) bbox."""
    try:
        import duckdb
    except ImportError as exc:  # pragma: no cover
        raise SystemExit("duckdb is required to read the Overture cache: uv pip install duckdb") from exc
    min_lat, min_lon, max_lat, max_lon = bbox
    con = duckdb.connect()
    cur = con.execute(
        """
        SELECT id,
               name,
               brand,
               category,
               confidence,
               operating_status,
               websites,
               phone,
               lon,
               lat,
               sources
        FROM read_parquet(?)
        WHERE lat BETWEEN ? AND ?
          AND lon BETWEEN ? AND ?
          AND (category IN (
                 'fast_food_restaurant', 'restaurant', 'coffee_shop', 'cafe', 'gas_station',
                 'fueling_station', 'convenience_store', 'grocery_store', 'supermarket',
                 'ev_charging_station', 'public_restroom', 'rest_stop')
               OR category LIKE '%_restaurant')
        """,
        [str(parquet), min_lat, max_lat, min_lon, max_lon],
    )
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        rec = dict(zip(cols, r))
        rec["taxonomy"] = rec.get("category")
        rows.append(rec)
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(data_dir() / "routepack_i5.sqlite"))
    ap.add_argument("--pack-id", default=None, help="stable pack id (default: corridor id, or derived for custom endpoints)")
    ap.add_argument("--report", default=str(ROOT / "docs" / "results" / "routepack_report.json"))
    ap.add_argument("--origin", default=None, help="origin lat,lon (default: corridor start)")
    ap.add_argument("--dest", default=None, help="destination lat,lon (default: corridor end)")
    ap.add_argument("--origin-name", default=None)
    ap.add_argument("--dest-name", default=None)
    ap.add_argument("--buffer-km", type=float, default=8.0, help="max offset from route polyline")
    ap.add_argument("--dedup-radius-m", type=float, default=100.0)
    ap.add_argument("--overture-release", default=OVERTURE_RELEASE)
    ap.add_argument("--overture-parquet", default=None, help="override path to cached Overture parquet")
    ap.add_argument("--no-overture", action="store_true")
    args = ap.parse_args()

    def _point(text: str) -> tuple[float, float]:
        lat, lon = text.split(",")
        return float(lat), float(lon)

    corridor = json.loads(corridor_path().read_text())
    origin = _point(args.origin) if args.origin else (corridor["start"]["lat"], corridor["start"]["lon"])
    dest = _point(args.dest) if args.dest else (corridor["end"]["lat"], corridor["end"]["lon"])
    origin_name = args.origin_name or (corridor["start"]["name"] if not args.origin else f"{origin[0]:.4f},{origin[1]:.4f}")
    dest_name = args.dest_name or (corridor["end"]["name"] if not args.dest else f"{dest[0]:.4f},{dest[1]:.4f}")
    if args.pack_id:
        pack_id = args.pack_id
    elif args.origin or args.dest:
        raw_id = f"{corridor['id']}-{origin[0]:.3f}_{origin[1]:.3f}-{dest[0]:.3f}_{dest[1]:.3f}"
        pack_id = re.sub(r"[^a-z0-9._-]+", "-", raw_id.lower())
    else:
        pack_id = corridor["id"]

    router = ValhallaRouter(valhalla_config_path())
    route = router.route([origin, dest])
    polyline = route.polyline

    store = PoiStore(poi_db_path())
    exits = [dict(r) for r in store.conn.execute("SELECT osm_id, ref, name, lat, lon FROM exits").fetchall()]

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(out_path.name + ".tmp")
    if tmp_path.exists():
        tmp_path.unlink()
    conn = routepack.connect(tmp_path)

    # --- meta -----------------------------------------------------------
    routepack.set_meta(conn, "schema_version", routepack.SCHEMA_VERSION)
    routepack.set_meta(conn, "pack_id", pack_id)
    routepack.set_meta(conn, "corridor_id", corridor["id"])
    routepack.set_meta(conn, "origin_name", origin_name)
    routepack.set_meta(conn, "origin", {"lat": origin[0], "lon": origin[1]})
    routepack.set_meta(conn, "destination_name", dest_name)
    routepack.set_meta(conn, "destination", {"lat": dest[0], "lon": dest[1]})
    routepack.set_meta(conn, "distance_km", round(route.dist_km, 3))
    routepack.set_meta(conn, "time_s", round(route.time_s, 1))
    routepack.set_meta(conn, "polyline_points", route.points)
    routepack.set_meta(conn, "buffer_km", args.buffer_km)
    routepack.set_meta(conn, "coverage_tolerance_km", 1.0)
    routepack.set_meta(
        conn,
        "coverage",
        {
            "type": "polyline_buffer",
            "buffer_km": args.buffer_km,
            "tolerance_km": 1.0,
            "polyline_points": len(route.points),
            "description": "Stops and legs farther than buffer_km (+ tolerance) from the pre-planned route need an expanded pack.",
        },
    )
    routepack.set_meta(conn, "dedup_radius_m", args.dedup_radius_m)
    routepack.set_meta(conn, "osm_license", "ODbL-1.0 (© OpenStreetMap contributors)")
    routepack.set_meta(conn, "built_at", routepack.utc_now())

    # --- exits (needed for cluster counts and exit-level restroom checks) --
    # Keep exits within the route buffer plus the 2 km exit-association ring so
    # places near the edge can still resolve their cluster.
    exits_to_insert = [
        ex for ex in exits
        if polyline.project(ex["lat"], ex["lon"]).offset_km <= args.buffer_km + 2.0
    ]
    exits_in_pack = sum(
        1 for ex in exits_to_insert
        if polyline.project(ex["lat"], ex["lon"]).offset_km <= args.buffer_km
    )
    conn.executemany(
        "INSERT OR REPLACE INTO exits(osm_id, ref, name, lat, lon) VALUES (?, ?, ?, ?, ?)",
        [(ex["osm_id"], ex.get("ref"), ex.get("name"), ex["lat"], ex["lon"]) for ex in exits_to_insert],
    )

    # --- OSM places -----------------------------------------------------
    route_bbox = polyline.bbox()
    search_bbox = bbox_expand_km(route_bbox, args.buffer_km + 1.0)
    osm_pois = store.near(search_bbox, None, limit=20000)
    osm_rows: list[dict] = []
    osm_in_buffer = 0
    for poi in osm_pois:
        proj = polyline.project(poi.lat, poi.lon)
        if proj.offset_km > args.buffer_km:
            continue
        osm_in_buffer += 1
        place_id = routepack.add_osm_place(conn, poi, polyline)
        tags = poi.tags or {}
        osm_rows.append({
            "place_id": place_id,
            "name": poi.name,
            "brand": poi.brand or tags.get("brand"),
            "category": poi.category,
            "website": tags.get("website") or tags.get("contact:website"),
            "phone": tags.get("phone") or tags.get("contact:phone"),
            "lat": poi.lat,
            "lon": poi.lon,
        })

    # --- Overture (optional) -------------------------------------------
    overture_info = {"enabled": not args.no_overture, "release": args.overture_release}
    if not args.no_overture:
        if args.overture_parquet:
            ov_parquet = Path(args.overture_parquet)
        else:
            ov_parquet = cache_dir() / f"overture_places_{args.overture_release}_{corridor['id']}.parquet"
        overture_info["parquet"] = str(ov_parquet)
        if ov_parquet.exists():
            bbox_dlat = args.buffer_km / 110.574 + 0.02
            mid_lat = (route_bbox[0] + route_bbox[2]) / 2
            bbox_dlon = args.buffer_km / (111.32 * max(0.2, math.cos(math.radians(mid_lat)))) + 0.02
            scan_bbox = (route_bbox[0] - bbox_dlat, route_bbox[1] - bbox_dlon,
                         route_bbox[2] + bbox_dlat, route_bbox[3] + bbox_dlon)
            raw_rows = load_overture_rows(ov_parquet, scan_bbox)
            mapped_rows = []
            for r in raw_rows:
                if routepack.map_overture_category(r.get("category")) is None:
                    continue
                proj = polyline.project(r["lat"], r["lon"])
                if proj.offset_km > args.buffer_km:
                    continue
                mapped_rows.append(r)
            matched, unmatched = routepack.match_overture_to_osm(
                mapped_rows, osm_rows, radius_m=args.dedup_radius_m
            )
            for oi, place_id in matched.items():
                routepack.add_overture_source(
                    conn, place_id, mapped_rows[oi], release=args.overture_release
                )
            for oi in unmatched:
                routepack.add_overture_only_place(
                    conn, mapped_rows[oi], polyline,
                    release=args.overture_release, exits=exits,
                )
            overture_info.update({
                "status": "attached",
                "candidates_scanned": len(raw_rows),
                "in_buffer": len(mapped_rows),
                "matched_to_osm": len(matched),
                "overture_only_added": len(unmatched),
                "matched_attributes_added": len(matched),
            })
        else:
            overture_info.update({
                "status": "skipped_missing_cache",
                "note": "Run scripts/04_overture_report.py --refresh to populate the Overture cache.",
            })
    else:
        overture_info["status"] = "disabled"

    # --- stats / report --------------------------------------------------
    stats = routepack.pack_stats(conn)
    license_rows = [
        dict(r) for r in conn.execute(
            "SELECT source_dataset, license, COUNT(*) AS records FROM place_sources "
            "GROUP BY source_dataset, license ORDER BY records DESC"
        ).fetchall()
    ]
    veg_attrs = [
        dict(r) for r in conn.execute(
            "SELECT place_id, confidence, source, method, value, evidence FROM place_attributes "
            "WHERE field='vegetarian' ORDER BY confidence, place_id"
        ).fetchall()
    ]
    conn.commit()
    conn.close()
    if out_path.exists():
        out_path.unlink()
    tmp_path.replace(out_path)

    report = {
        "route": {
            "corridor_id": corridor["id"],
            "origin_name": origin_name,
            "origin": {"lat": origin[0], "lon": origin[1]},
            "destination_name": dest_name,
            "destination": {"lat": dest[0], "lon": dest[1]},
            "distance_km": round(route.dist_km, 3),
            "time_s": round(route.time_s, 1),
            "polyline_points": len(route.points),
            "buffer_km": args.buffer_km,
            "coverage_tolerance_km": 1.0,
        },
        "pack": {
            "pack_id": pack_id,
            "path": str(out_path),
            "size_bytes": out_path.stat().st_size,
            "schema_version": routepack.SCHEMA_VERSION,
            "exits": len(exits_to_insert),
            "exits_in_buffer": exits_in_pack,
            "has_rtree": True,
            "has_coverage_polyline": True,
        },
        "osm": {
            "store_pois_in_search_bbox": len(osm_pois),
            "in_route_buffer": osm_in_buffer,
        },
        "overture": overture_info,
        "stats": stats,
        "licenses": license_rows,
        "vegetarian_attributes": veg_attrs,
        "policy_notes": [
            "require_vegetarian (hard) accepts only confidence='verified'.",
            "prefer_vegetarian (soft) may surface confidence='likely' with an unverified label.",
            "Overture records carry no opening_hours or dietary fields; only category/website/phone/confidence hints.",
        ],
    }
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2))
    print(f"[routepack] wrote {out_path} ({out_path.stat().st_size / 1024:.1f} kB)")
    print(f"[routepack] wrote {report_path}")
    print(f"route: {route.dist_km:.1f} km, {route.time_s / 60:.0f} min, buffer {args.buffer_km} km")
    print(f"places: {stats['places']}  sources: {stats['source_records']}  attributes: {stats['attributes']}")
    print(f"by category: {stats['by_category']}")
    print(f"multi-source places: {stats['multi_source_places']}")
    print(f"attributes by confidence: {stats['attributes_by_confidence']}")
    print(f"dietary: verified veg={stats['vegetarian_verified_places']}, likely-only veg={stats['vegetarian_likely_only_places']}, "
          f"opening_hours verified={stats['opening_hours_verified_places']}")
    print(f"Overture: {overture_info}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
