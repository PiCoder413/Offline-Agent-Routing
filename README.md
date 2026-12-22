# Offline-First Intelligent Road Trip Assistant (POC)

Deterministic, offline road-trip planner for a California corridor: **I-5 Central Valley & Grapevine, Santa Nella / CA-152 to Tejon Pass (Lebec)**.

No LLM, no live traffic, no mobile UI. The planner parses a small set of natural-language road-trip requests into structured queries, retrieves POIs along the route, computes the **marginal detour** of each candidate with Valhalla, enforces hard/soft constraints, and re-routes the itinerary to verify every proposed change before reporting it.

## Status

- Core planner, parser, CLI, benchmark harness, and data pipeline are implemented.
- 72 offline unit tests pass (no map data required).
- **The prepared corridor dataset has not been built yet.** On a 3.2 GB VM the `osmium extract --strategy complete_ways` step is OOM-killed. Build the data on a machine with roughly 8 GB+ RAM (16 GB recommended), then run the integration tests and benchmark.
- Integration tests are skipped automatically until prepared data exists in `data/prepared/`.

## Quick start

```bash
bash scripts/00_setup.sh                                  # venv, Python deps, osmium-tool
bash scripts/01_fetch_and_extract_osm.sh                  # ~1.34 GB state extract -> corridor.osm.pbf
.venv/bin/python scripts/02_build_valhalla.py --force     # Valhalla tiles (in-process wheel, no Docker)
.venv/bin/python scripts/03_build_poi_db.py               # SQLite + R*Tree POI store
.venv/bin/python -m roadtrip info
.venv/bin/python -m roadtrip demo
.venv/bin/python -m pytest -q
```

Data products and caches live outside version control: `data/prepared/` for the built dataset and `~/.cache/roadtrip/` for the state extract, pre-clip, and logs. Override with `ROADTRIP_DATA` and `ROADTRIP_CACHE`.

## Usage

```bash
.venv/bin/roadtrip info
.venv/bin/roadtrip ask "Find a gas station about 20 minutes ahead without backtracking." \
  --origin 36.6,-120.2 --depart 08:00 -v
.venv/bin/roadtrip demo
.venv/bin/roadtrip bench --json docs/results/benchmark.json
```

Supported request families: find a stop (fuel, food, cafe, restroom, rest area, charging, convenience), ordered sequences ("eat first then get gas"), replace/remove/reorder stops, preferences ("remember that we prefer stopping every two hours"), and clarification when the request is ambiguous.

## Architecture

- **Routing / travel times:** Valhalla via `pyvalhalla==3.9.3` in-process (`Actor.route`, `matrix`); native `valhalla_build_tiles` ships in the wheel.
- **Data extraction:** `osmium-tool` and `osmium` Python bindings. Corridor polygon = 0.20° buffer around OSM I-5 centerline.
- **POI storage:** SQLite with an R*Tree index; POIs linked to nearest highway exit (2 km default) to form service clusters.
- **Planner:** spatial retrieval -> geometric/attribute pre-filter -> coarse detour ranking -> one Valhalla matrix call for exact detour `T(A->S)+T(S->B)-T(A->B)` -> opening-hours and hard-constraint checks -> apply -> full re-route verification gate.
- **Parsing:** rule-based baseline, intentionally zero-LLM.

## Data and licensing

OpenStreetMap data is © OpenStreetMap contributors, available under the **Open Database License (ODbL) 1.0**. Cached extracts and derived databases are for local analysis; redistribution requires attribution and share-alike. Google Maps Platform data is not used or cached.

## Repository layout

- `src/roadtrip/` — core package (geo, routing, store, hours, parser, planner, bench, cli)
- `scripts/` — reproducible setup and data-build steps
- `data/corridor.json` — corridor definition; `data/scenarios.json` not written yet
- `tests/` — offline unit tests plus data-dependent integration tests
- `docs/` — decisions and experiments (not written yet)

See `AGENTS.md` for current project state and known blockers.
