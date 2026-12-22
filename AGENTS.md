# Project notes

Freecode reads this file before every change. Add anything it should always remember about this project.

## What this is

Offline-first road-trip assistant proof of concept on California I-5 (Santa Nella / CA-152 -> Tejon Pass / Lebec). Deterministic zero-LLM core: rule-based parser -> route-aware POI retrieval -> exact marginal detour via Valhalla matrix -> hard/soft constraints -> full re-route verification. No mobile UI, speech, live traffic, or LLM.

## Key decisions

- Routing: `pyvalhalla==3.9.3` in-process `valhalla.Actor` for route/matrix; tile builder is the native binary inside the wheel (`from valhalla import PYVALHALLA_DIR`; `PYVALHALLA_DIR/bin/valhalla_build_tiles`). No Docker.
- Valhalla config must disable admin/timezone/landmarks/traffic_extract; `service_limits.auto.max_matrix_locations=300`.
- Data: Geofabrik California extract -> corridor polygon (0.20 deg buffer around OSM `ref="I 5"` motorways) -> corridor.clip -> SQLite POI store with R*Tree and exit association (2 km). OSM/ODbL only; never Google data.
- Large artifacts stay outside the repo: `~/.cache/roadtrip` and `data/prepared/` (both gitignored, as is `docs/results/`).

## Current state (important)

- 72 offline unit tests pass: `tests/test_geo.py tests/test_hours.py tests/test_parser.py tests/test_planner_fake.py`.
- Prepared dataset is NOT built. `scripts/01_fetch_and_extract_osm.sh` downloads the ~1.34 GB California PBF (already cached at `~/.cache/roadtrip/california-latest.osm.pbf` on the original VM) and builds `corridor_polygon.geojson` successfully (370 I-5 ways).
- BLOCKER: on the 3.2 GB cloud VM, `osmium extract --strategy complete_ways` is OOM-killed (exit 137), both on the full state file and on the 158 MB bbox pre-clip (`~/.cache/roadtrip/corridor_bbox_preclip.osm.pbf`, simple strategy, bbox padded 0.10 deg). A single `osmium extract --strategy simple -p polygon` from the pre-clip has not been tried yet. Build on a 16 GB machine.
- After extracting: `scripts/02_build_valhalla.py --force` then `scripts/03_build_poi_db.py`, then integration tests and `roadtrip info/demo/ask/bench`.
- Not written yet: `data/scenarios.json` (~15-20 scenarios; integration tests expect >= 10), `docs/DECISIONS.md`, `docs/EXPERIMENTS.md`, final measured results.

## Testing notes

- Unit tests use `tests/fakes.py::StraightLineRouter` (speed 60 km/h, circuity 1.2; detour minutes = delta_km * 1.2) and in-memory `PoiStore`. Real Valhalla is only needed for `tests/test_integration.py` (auto-skipped when `data_ready()` is false).
- `PYTHONPATH` for tests: pytest finds `tests/fakes.py` via rootdir/conftest-less import when run as `.venv/bin/python -m pytest` from the project root.
- Shell limit is 90 s; long downloads/builds should be backgrounded and polled. `curl -C -` resumes the state download.

## Gotchas

- Don't estimate detours by intuition on the fake router: the exact detour is the triangle excess, so a POI far off the highway near the destination is only ~1.7 min extra, not 8 min.
- Opening-hours parser is a conservative subset; unparseable specs return `"unknown"` and are flagged, never treated as closed.
- `_cluster_size` counts same-category POIs at the same exit; `prefer_cluster` gives a 0.3 score bonus per extra option (max 3).
- Parser normalizes small number words to digits before regex matching.
