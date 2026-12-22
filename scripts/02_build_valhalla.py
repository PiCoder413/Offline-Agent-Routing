#!/usr/bin/env python3
"""Build Valhalla routing tiles from the corridor OSM extract.

Uses the native ``valhalla_build_tiles`` binary shipped inside the pyvalhalla
wheel (no Docker, no compilation). Run with the project venv's Python.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from roadtrip.config import cache_dir, data_dir, valhalla_config_path  # noqa: E402
from roadtrip.routing import write_valhalla_config  # noqa: E402


def dir_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pbf", default=str(cache_dir() / "corridor.osm.pbf"))
    ap.add_argument("--tiles", default=str(data_dir() / "valhalla"))
    ap.add_argument("--config", default=str(valhalla_config_path()))
    ap.add_argument("--concurrency", type=int, default=2)
    ap.add_argument("--force", action="store_true", help="wipe existing tiles first")
    args = ap.parse_args()

    pbf = Path(args.pbf)
    tiles = Path(args.tiles)
    if not pbf.exists():
        print(f"[valhalla] missing OSM extract: {pbf} (run scripts/01_fetch_and_extract_osm.sh first)", file=sys.stderr)
        return 1

    if tiles.exists() and any(tiles.iterdir()):
        if not args.force:
            print(f"[valhalla] tiles already exist in {tiles} (use --force to rebuild)")
            return 0
        shutil.rmtree(tiles)
    tiles.mkdir(parents=True, exist_ok=True)

    write_valhalla_config(tiles, args.config, max_matrix_locations=300)

    from valhalla import PYVALHALLA_DIR

    binary = PYVALHALLA_DIR / "bin" / "valhalla_build_tiles"
    cmd = [str(binary), "-c", args.config, "-j", str(args.concurrency), str(pbf)]
    log_path = Path(args.config).with_suffix(".build.log")
    print(f"[valhalla] building tiles: {pbf.name} ({pbf.stat().st_size / 1e6:.1f} MB) -> {tiles}")
    t0 = time.time()
    with open(log_path, "w") as log:
        rc = subprocess.call(cmd, stdout=log, stderr=subprocess.STDOUT)
    elapsed = time.time() - t0
    if rc != 0:
        print(f"[valhalla] build failed (exit {rc}); tail of {log_path}:", file=sys.stderr)
        print("\n".join(log_path.read_text(errors="replace").splitlines()[-25:]), file=sys.stderr)
        return rc

    n_tiles = sum(1 for _ in tiles.rglob("*.gph"))
    size_mb = dir_size(tiles) / 1e6
    report = {
        "pbf": str(pbf),
        "pbf_mb": round(pbf.stat().st_size / 1e6, 1),
        "tiles_dir": str(tiles),
        "tiles": n_tiles,
        "tiles_mb": round(size_mb, 1),
        "build_seconds": round(elapsed, 1),
        "concurrency": args.concurrency,
    }
    report_path = tiles.parent / "valhalla_build_report.json"
    report_path.write_text(json.dumps(report, indent=2))
    print(f"[valhalla] built {n_tiles} tiles, {size_mb:.1f} MB in {elapsed:.1f} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
