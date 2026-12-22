#!/usr/bin/env python3
"""Build the corridor polygon (GeoJSON) around the highway centerline.

Steps:
  1. ``osmium tags-filter`` pulls motorway ways inside the corridor bbox from the
     state extract into a small temporary PBF.
  2. Keep ways whose ``ref`` contains the corridor's highway ref (e.g. ``I 5``).
  3. Buffer the merged centerline by ``polygon_buffer_deg`` (scaled so the
     buffer is roughly isotropic in km) and simplify to keep the polygon small.

The polygon is consumed by ``osmium extract -p`` in 01_fetch_and_extract_osm.sh.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import tempfile
from pathlib import Path

import osmium
from shapely import affinity
from shapely.geometry import LineString, mapping
from shapely.ops import unary_union


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pbf", required=True, help="state OSM extract (.osm.pbf)")
    ap.add_argument("--corridor", default="data/corridor.json")
    ap.add_argument("--out", required=True, help="output GeoJSON polygon")
    args = ap.parse_args()

    corridor = json.loads(Path(args.corridor).read_text())
    bbox = corridor["bbox"]
    ref = corridor["highway_ref"]
    buffer_deg = float(corridor.get("polygon_buffer_deg", 0.2))

    with tempfile.TemporaryDirectory() as tmp:
        motorways_all = Path(tmp) / "motorways_all.osm.pbf"
        motorways = Path(tmp) / "motorways.osm.pbf"
        # 1. Statewide motorway filter: streaming and memory-light, so it works on
        #    a full state extract in a few GB of RAM.
        subprocess.run(
            ["osmium", "tags-filter", "-o", str(motorways_all), "--overwrite", str(args.pbf),
             "w/highway=motorway"],
            check=True,
        )
        # 2. Bbox clip on the (small) motorway-only file instead of the huge state file.
        bbox_arg = f"{bbox['min_lon']},{bbox['min_lat']},{bbox['max_lon']},{bbox['max_lat']}"
        subprocess.run(
            ["osmium", "extract", "-b", bbox_arg, "-o", str(motorways), "--overwrite", str(motorways_all)],
            check=True,
        )
        size_mb = motorways.stat().st_size / 1e6
        print(f"[polygon] statewide motorways {motorways_all.stat().st_size / 1e6:.1f} MB;"
              f" in corridor bbox: {size_mb:.1f} MB")

        lines: list[LineString] = []
        matched_ways = 0
        total_ways = 0
        for obj in osmium.FileProcessor(str(motorways)).with_locations():
            if not isinstance(obj, osmium.osm.Way):
                continue
            total_ways += 1
            refs = [r.strip() for r in obj.tags.get("ref", "").split(";")]
            if ref not in refs:
                continue
            coords = [(n.lon, n.lat) for n in obj.nodes if n.location.valid()]
            if len(coords) >= 2:
                lines.append(LineString(coords))
                matched_ways += 1

    if not lines:
        print(f"[polygon] ERROR: no motorway ways with ref={ref!r} found", file=sys.stderr)
        return 1
    print(f"[polygon] {matched_ways}/{total_ways} motorway ways match ref {ref!r}")

    centerline = unary_union(lines)
    lat_mid = (bbox["min_lat"] + bbox["max_lat"]) / 2.0
    kx = 1.0 / math.cos(math.radians(lat_mid))
    # scale longitude so a buffer in "latitude degrees" becomes ~isotropic in km
    scaled = affinity.scale(centerline, xfact=kx, yfact=1.0, origin=(0, 0))
    poly = scaled.buffer(buffer_deg, join_style="round", quad_segs=8)
    poly = affinity.scale(poly, xfact=1.0 / kx, yfact=1.0, origin=(0, 0))
    poly = poly.simplify(0.003, preserve_topology=True)

    fc = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    "corridor": corridor["id"],
                    "highway_ref": ref,
                    "buffer_deg": buffer_deg,
                    "centerline_length_deg": round(centerline.length, 3),
                },
                "geometry": mapping(poly),
            }
        ],
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(fc))
    print(f"[polygon] wrote {out} ({out.stat().st_size / 1e3:.0f} kB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
