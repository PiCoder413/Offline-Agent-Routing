#!/usr/bin/env bash
# Download the California OSM extract (cached outside the project) and clip the
# I-5 corridor extract using the corridor polygon.
#
# Usage: scripts/01_fetch_and_extract_osm.sh
# Env:   ROADTRIP_CACHE (default ~/.cache/roadtrip), ROADTRIP_DATA (default data/prepared)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PY="$ROOT/.venv/bin/python"
CACHE="${ROADTRIP_CACHE:-$HOME/.cache/roadtrip}"
DATA="${ROADTRIP_DATA:-$ROOT/data/prepared}"
CORRIDOR="${ROADTRIP_CORRIDOR:-$ROOT/data/corridor.json}"
mkdir -p "$CACHE" "$DATA"

CA_PBF="$CACHE/california-latest.osm.pbf"
URL="https://download.geofabrik.de/north-america/us/california/california-latest.osm.pbf"

# Geofabrik publishes a fresh extract daily; re-download if missing or truncated.
if [ ! -f "$CA_PBF" ] || [ "$(stat -c%s "$CA_PBF")" -lt 1300000000 ]; then
  echo "[osm] downloading California extract -> $CA_PBF (this takes a while, ~1.3 GB)"
  curl -L -C - --retry 5 --retry-delay 3 -o "$CA_PBF" "$URL"
else
  echo "[osm] using cached $CA_PBF"
fi

echo "[osm] building corridor polygon"
"$PY" scripts/build_corridor_polygon.py \
  --pbf "$CA_PBF" --corridor "$CORRIDOR" --out "$DATA/corridor_polygon.geojson"

# Two-stage clip keeps memory bounded on small machines: a streaming "simple"
# bbox pre-clip of the 1.3 GB state file, then a complete-ways polygon extract
# from that much smaller regional file. (A complete-ways extract straight from
# the state file needs several GB of RAM and gets OOM-killed on a 3 GB VM.)
# The pre-clip box is the corridor bbox padded by 0.10 deg so boundary ways are
# not truncated right at the corridor edge.
read -r PAD_MIN_LON PAD_MIN_LAT PAD_MAX_LON PAD_MAX_LAT <<<"$("$PY" - "$CORRIDOR" <<'PY'
import json, sys
b = json.load(open(sys.argv[1]))["bbox"]
pad = 0.10
print(b["min_lon"] - pad, b["min_lat"] - pad, b["max_lon"] + pad, b["max_lat"] + pad)
PY
)"
PRE="$CACHE/corridor_bbox_preclip.osm.pbf"
echo "[osm] pre-clipping bbox ($PAD_MIN_LON,$PAD_MIN_LAT,$PAD_MAX_LON,$PAD_MAX_LAT) with simple strategy"
osmium extract --strategy simple -b "$PAD_MIN_LON,$PAD_MIN_LAT,$PAD_MAX_LON,$PAD_MAX_LAT" \
  -o "$PRE" --overwrite "$CA_PBF"
ls -lh "$PRE"

echo "[osm] extracting corridor (complete ways strategy)"
osmium extract --strategy complete_ways -p "$DATA/corridor_polygon.geojson" \
  -o "$DATA/corridor.osm.pbf" --overwrite "$PRE"
cp -f "$DATA/corridor.osm.pbf" "$CACHE/corridor.osm.pbf"

osmium fileinfo -e "$DATA/corridor.osm.pbf" | sed -n '1,25p'
ls -lh "$DATA/corridor.osm.pbf"
echo "[osm] done"
