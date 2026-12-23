#!/usr/bin/env python3
"""Measure Overture Places coverage on the I-5 corridor against the local OSM store.

This is an *experiment*, not part of the runtime data path: it queries the
Overture Places theme for the corridor bbox via DuckDB/HTTP (only the corridor
bbox is cached locally), filters to the corridor polygon, and reports what
Overture would add — by category, confidence, provenance/licences, OSM dedup
match rate, and exit service-cluster gains.

No Overture data is merged into ``data/prepared/pois.sqlite``. Licences are
kept per source so OSM (ODbL) and Overture (CDLA-Permissive-2.0, Apache-2.0,
CC0) data remain separable.

Usage:
  .venv/bin/python scripts/04_overture_report.py
  .venv/bin/python scripts/04_overture_report.py --refresh   # re-fetch cache
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from roadtrip.config import cache_dir, data_dir, poi_db_path  # noqa: E402
from roadtrip.geo import haversine_km  # noqa: E402
from roadtrip.routepack import (  # noqa: E402
    MATCH_MIN_SCORE,
    map_overture_category as map_category,
    match_overture_to_osm,
)
from roadtrip.store import PoiStore  # noqa: E402

OVERTURE_RELEASE = "2026-12-16.0"
BUCKET = "https://overturemaps-us-west-2.s3.amazonaws.com/"
EXIT_ASSOC_RADIUS_KM = 2.0
DEDUP_RADIUS_M = 100.0


def list_place_files(release: str) -> list[str]:
    prefix = f"release/{release}/theme=places/type=place/"
    keys: list[str] = []
    token: str | None = None
    while True:
        q = f"{BUCKET}?list-type=2&prefix={prefix}&max-keys=1000"
        if token:
            q += f"&continuation-token={urllib.parse.quote(token)}"
        xml = urllib.request.urlopen(q, timeout=60).read().decode()
        keys += re.findall(r"<Key>([^<]+)</Key>", xml)
        m = re.search(r"<NextContinuationToken>([^<]+)</NextContinuationToken>", xml)
        if not m:
            break
        token = m.group(1)
    return [BUCKET + k for k in keys if k.endswith(".parquet")]


def _connect():
    try:
        import duckdb
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise SystemExit(
            "duckdb is required for the Overture report: uv pip install duckdb"
        ) from exc
    con = duckdb.connect()
    con.execute("INSTALL httpfs; LOAD httpfs; INSTALL spatial; LOAD spatial;")
    con.execute("SET memory_limit='2GB'")
    return con


def schema_fields(con, files: list[str]) -> list[str]:
    rows = con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [files]).fetchall()
    return [r[0] for r in rows]


def fetch_bbox(release: str, bbox: dict, out_path: Path, refresh: bool) -> tuple[Path, list[str]]:
    """Fetch/caches Overture places in the corridor bbox (columns we need)."""
    con = _connect()
    files = list_place_files(release)
    fields = schema_fields(con, files)
    if out_path.exists() and not refresh:
        print(f"[overture] using cache {out_path}")
        return out_path, fields

    out_path.parent.mkdir(parents=True, exist_ok=True)
    q = """
    SELECT
      id,
      names.primary AS name,
      brand.names.primary AS brand,
      basic_category,
      taxonomy.primary AS category,
      taxonomy.hierarchy AS hierarchy,
      confidence,
      operating_status,
      addresses[1].locality AS city,
      addresses[1].region AS region,
      addresses[1].postcode AS postcode,
      phones[1] AS phone,
      websites,
      ST_X(ST_Centroid(geometry)) AS lon,
      ST_Y(ST_Centroid(geometry)) AS lat,
      sources
    FROM read_parquet(?)
    WHERE bbox.xmin <= ? AND bbox.xmax >= ?
      AND bbox.ymin <= ? AND bbox.ymax >= ?
    """
    t0 = time.time()
    con.execute(
        f"COPY ({q}) TO '{out_path}' (FORMAT PARQUET)",
        [files, bbox["max_lon"], bbox["min_lon"], bbox["max_lat"], bbox["min_lat"]],
    )
    print(f"[overture] fetched bbox from release {release} in {time.time() - t0:.1f}s -> {out_path}")
    return out_path, fields


def load_rows(parquet: Path) -> list[dict]:
    con = _connect()
    cur = con.execute(
        """
        SELECT id, name, brand, basic_category, category, confidence,
               operating_status, city, region, phone, websites, lat, lon, sources
        FROM read_parquet(?)
        """,
        [str(parquet)],
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def load_osm(store: PoiStore) -> tuple[list[dict], list[dict]]:
    pois = [dict(r) for r in store.conn.execute(
        "SELECT id, name, brand, category, lat, lon, exit_osm_id, vegetarian, vegan, tags_json FROM pois"
    ).fetchall()]
    exits = [dict(r) for r in store.conn.execute(
        "SELECT osm_id, ref, name, lat, lon FROM exits"
    ).fetchall()]
    for p in pois:
        try:
            tags = json.loads(p.pop("tags_json", None) or "{}")
        except (TypeError, json.JSONDecodeError):
            tags = {}
        p["phone"] = tags.get("phone") or tags.get("contact:phone")
        p["website"] = tags.get("website") or tags.get("contact:website")
    return pois, exits


def match_osm(ov_rows: list[dict], osm_pois: list[dict], radius_m: float) -> tuple[list[tuple[int, int, float]], list[int]]:
    """Deterministic 1-1 match using the runtime entity-resolution scorer.

    Returns (pairs of (ov_index, osm_index, dist_m), unmatched ov indices).
    """
    osm_places = [dict(p, place_id=p["id"]) for p in osm_pois]
    matched, unmatched = match_overture_to_osm(ov_rows, osm_places, radius_m=radius_m)
    index_by_id = {p["id"]: i for i, p in enumerate(osm_pois)}
    pairs: list[tuple[int, int, float]] = []
    for oi in sorted(matched):
        pi = index_by_id[matched[oi]]
        ov, p = ov_rows[oi], osm_pois[pi]
        d_m = haversine_km((ov["lat"], ov["lon"]), (p["lat"], p["lon"])) * 1000.0
        pairs.append((oi, pi, d_m))
    return pairs, unmatched


def cluster_flags(categories: list[str]) -> dict[str, bool]:
    return {
        "any_poi": len(categories) > 0,
        "fuel": "fuel" in categories,
        "two_plus_food": sum(1 for c in categories if c in ("restaurant", "fast_food", "cafe")) >= 2,
        "restroom_or_rest_area": any(c in ("restroom", "rest_area") for c in categories),
    }


def exit_assoc(lat: float, lon: float, exits: list[dict], radius_km: float) -> int | None:
    best, best_d = None, radius_km
    for ex in exits:
        d = haversine_km((lat, lon), (ex["lat"], ex["lon"]))
        if d <= best_d:
            best, best_d = ex["osm_id"], d
    return best


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--release", default=OVERTURE_RELEASE)
    ap.add_argument("--refresh", action="store_true", help="re-fetch the cached Overture bbox parquet")
    ap.add_argument("--out", default=str(ROOT / "docs" / "results" / "overture_coverage.json"))
    args = ap.parse_args()

    corridor = json.loads((ROOT / "data" / "corridor.json").read_text())
    bbox = corridor["bbox"]
    poly_path = data_dir() / "corridor_polygon.geojson"
    from shapely.geometry import Point, shape

    polygon = shape(json.loads(poly_path.read_text())["features"][0]["geometry"])

    cache_path = cache_dir() / f"overture_places_{args.release}_{corridor['id']}.parquet"
    parquet, fields = fetch_bbox(args.release, bbox, cache_path, args.refresh)
    rows = load_rows(parquet)
    in_poly = [r for r in rows if polygon.contains(Point(r["lon"], r["lat"]))]

    store = PoiStore(poi_db_path())
    osm_pois, exits = load_osm(store)
    osm_by_id = {p["id"]: p for p in osm_pois}

    relevant = []
    for r in in_poly:
        mapped = map_category(r["category"])
        if mapped:
            r = dict(r, mapped_category=mapped)
            relevant.append(r)

    # Per-category coverage
    by_category: dict[str, dict] = {}
    for cat in ("restaurant", "fast_food", "cafe", "fuel", "convenience", "charging", "restroom", "rest_area"):
        sub = [r for r in relevant if r["mapped_category"] == cat]
        confs = [r["confidence"] for r in sub if r["confidence"] is not None]
        status: dict[str, int] = {}
        for r in sub:
            k = r["operating_status"] or "unknown"
            status[k] = status.get(k, 0) + 1
        by_category[cat] = {
            "count": len(sub),
            "median_confidence": round(statistics.median(confs), 4) if confs else None,
            "with_website_pct": round(100.0 * sum(1 for r in sub if r.get("websites")) / len(sub), 1) if sub else 0.0,
            "with_phone_pct": round(100.0 * sum(1 for r in sub if r.get("phone")) / len(sub), 1) if sub else 0.0,
            "with_brand_pct": round(100.0 * sum(1 for r in sub if r.get("brand")) / len(sub), 1) if sub else 0.0,
            "operating_status": status,
        }

    # Dedup against OSM
    pairs, unmatched_idx = match_osm(relevant, osm_pois, DEDUP_RADIUS_M)
    ov_only = [relevant[i] for i in unmatched_idx]
    matched_osm_ids = {osm_pois[pi]["id"] for _, pi, _ in pairs}
    dists = [d for _, _, d in pairs]
    dedup = {
        "radius_m": DEDUP_RADIUS_M,
        "min_score": MATCH_MIN_SCORE,
        "rule": (
            "normalized exact name/brand, phone or non-generic website signals + "
            "category compatibility + proximity within radius (scored, greedy 1-1)"
        ),
        "overture_relevant": len(relevant),
        "overture_matched": len(pairs),
        "overture_match_rate_pct": round(100.0 * len(pairs) / len(relevant), 1) if relevant else 0.0,
        "median_match_distance_m": round(statistics.median(dists), 1) if dists else None,
        "osm_pois_total": len(osm_pois),
        "osm_pois_matched_unique": len(matched_osm_ids),
        "overture_only": len(ov_only),
        "overture_only_by_category": {
            cat: sum(1 for r in ov_only if r["mapped_category"] == cat)
            for cat in sorted({r["mapped_category"] for r in ov_only})
        },
    }

    # Exit cluster gains from Overture-only places
    osm_exit_cats: dict[int, list[str]] = {}
    for p in osm_pois:
        if p["exit_osm_id"] is not None:
            osm_exit_cats.setdefault(p["exit_osm_id"], []).append(p["category"])
    merged_exit_cats = {k: list(v) for k, v in osm_exit_cats.items()}
    ov_only_assoc = 0
    for r in ov_only:
        ex = exit_assoc(r["lat"], r["lon"], exits, EXIT_ASSOC_RADIUS_KM)
        if ex is not None:
            ov_only_assoc += 1
            merged_exit_cats.setdefault(ex, []).append(r["mapped_category"])

    def cluster_counts(exit_cats: dict[int, list[str]]) -> dict[str, int]:
        flags = [cluster_flags(cats) for cats in exit_cats.values()]
        return {k: sum(1 for f in flags if f[k]) for k in ("any_poi", "fuel", "two_plus_food", "restroom_or_rest_area")}

    before = cluster_counts(osm_exit_cats)
    after = cluster_counts(merged_exit_cats)

    # Individual gains (which exits cross a threshold)
    gains = {"any_poi": 0, "fuel": 0, "two_plus_food": 0, "restroom_or_rest_area": 0}
    for ex in exits:
        eid = ex["osm_id"]
        b = cluster_flags(osm_exit_cats.get(eid, []))
        a = cluster_flags(merged_exit_cats.get(eid, []))
        for k in gains:
            if a[k] and not b[k]:
                gains[k] += 1

    # Source licences across all Overture places in the corridor polygon
    lic: dict[tuple[str, str], int] = {}
    for r in in_poly:
        for s in (r.get("sources") or []):
            if isinstance(s, dict):
                key = (s.get("license") or "unknown", s.get("provider") or "unknown")
            else:
                # tuple fallback: matching struct field order (property,dataset,license,...provider)
                key = ("unknown", "unknown")
            lic[key] = lic.get(key, 0) + 1
    lic_out = [
        {"license": k[0], "provider": k[1], "records": v}
        for k, v in sorted(lic.items(), key=lambda kv: -kv[1])
    ]

    # Dietary signals (scan all corridor places, including categories not mapped
    # onto canonical roadside categories)
    diet_cats = ("vegetarian_restaurant", "vegan_restaurant", "salad_bar", "smoothie_juice_bar")
    category_hints = {
        c: sum(1 for r in in_poly if r["category"] == c)
        for c in diet_cats
    }
    osm_veg = store.conn.execute(
        "SELECT COUNT(*) FROM pois WHERE vegetarian=1 OR vegan=1"
    ).fetchone()[0]
    osm_relevant_by_cat = {
        r[0]: r[1]
        for r in store.conn.execute(
            "SELECT category, COUNT(*) FROM pois "
            "WHERE category IN ('restaurant','fast_food','cafe','fuel','convenience','charging','restroom','rest_area') "
            "GROUP BY category ORDER BY 2 DESC"
        ).fetchall()
    }

    fields_lower = [f.lower() for f in fields]
    report = {
        "release": args.release,
        "source_url_pattern": f"{BUCKET}release/{args.release}/theme=places/type/place/",
        "corridor_id": corridor["id"],
        "bbox": bbox,
        "license_note": (
            "Overture Places is distributed under CDLA-Permissive-2.0 per source; "
            "individual source records carry their own licence/provider (see source_licenses). "
            "OSM data remains ODbL 1.0 and is stored separately; no Overture data was merged into pois.sqlite."
        ),
        "schema": {
            "has_opening_hours": "opening_hours" in fields_lower,
            "has_dietary_field": any("diet" in f or "vegan" in f or "vegetarian" in f for f in fields_lower),
            "fields": fields,
        },
        "counts": {
            "overture_bbox_total": len(rows),
            "overture_in_corridor_polygon": len(in_poly),
            "overture_relevant_mapped": len(relevant),
            "osm_pois_total": len(osm_pois),
        },
        "by_category": by_category,
        "osm_by_category": osm_relevant_by_cat,
        "dedup_vs_osm": dedup,
        "exit_clusters": {
            "exit_assoc_radius_km": EXIT_ASSOC_RADIUS_KM,
            "osm": before,
            "osm_plus_overture_only": after,
            "exits_gaining": gains,
            "overture_only_assoc_with_exit": ov_only_assoc,
        },
        "dietary": {
            "explicit_diet_field_in_overture": False,
            "category_level_hints": category_hints,
            "osm_pois_with_veg_or_vegan_tag": osm_veg,
            "note": (
                "Overture category names like vegetarian_restaurant or smoothie_juice_bar are "
                "place-type hints only ('likely'), never verified dietary tags."
            ),
        },
        "source_licenses": {
            "note": "Counts are source records on Overture places inside the corridor polygon (not places).",
            "by_license_provider": lic_out,
        },
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2))
    print(f"[overture] wrote {out_path}")

    # Console summary
    print(f"corridor polygon places: {len(in_poly)} / bbox {len(rows)}; relevant mapped: {len(relevant)}")
    print(f"opening_hours field present: {report['schema']['has_opening_hours']}; dietary field present: {report['schema']['has_dietary_field']}")
    for cat, info in by_category.items():
        print(
            f"  {cat:12s} n={info['count']:4d}  med_conf={info['median_confidence']}  "
            f"site={info['with_website_pct']}%  phone={info['with_phone_pct']}%  brand={info['with_brand_pct']}%"
        )
    print(f"dedup: matched {len(pairs)}/{len(relevant)} ({dedup['overture_match_rate_pct']}%), "
          f"Overture-only {len(ov_only)}, OSM matched unique {len(matched_osm_ids)}")
    print(f"overture-only by category: {dedup['overture_only_by_category']}")
    print(f"clusters before: {before}")
    print(f"clusters after : {after}")
    print(f"exits gaining   : {gains}")
    print(f"dietary hints: {category_hints} (OSM veg-tagged: {osm_veg})")
    print("licences (top):", lic_out[:6])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
