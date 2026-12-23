# Offline-First Intelligent Road Trip Assistant (POC)

Deterministic, offline road-trip planner for a California corridor: **I-5 Central Valley & Grapevine, Santa Nella / CA-152 to Tejon Pass (Lebec)**.

The deterministic engine is the permanent core: rule-based parsing into a structured `Query`, route-aware POI retrieval, exact marginal detour via Valhalla, hard/soft constraint checks, and full re-route verification before reporting any change. A local LLM/STT/TTS front end is planned for a later phase and is **not** integrated yet.

## Status

- Core planner, parser, CLI, benchmark harness, data pipeline, route-pack runtime integration, scripted multi-turn drive simulator, route-pack registry/multi-pack handoff, and scored entity resolution are implemented and measured.
- Prepared dataset is built locally (`data/prepared/`, gitignored): 1,137 OSM POIs, 145 exits, 65 Valhalla tiles (21.5 MB), 0.5 MB POI DB.
- Per-route **route pack** (`data/prepared/routepack_i5.sqlite`, ~1.4 MB): 831 places (178 fused multi-source, 384 Overture-only), 104 exits, per-field provenance/confidence (`verified` / `reported` / `likely` / `unknown`), and a coverage envelope around the pre-planned route.
- **200 tests pass** (188 offline unit + 12 data-dependent integration tests).
- 19-scenario benchmark: base store 19/19 expectations, 0 hard-constraint violations, p50 289 ms / p95 490 ms; route pack 19/19 expectations, 0 hard violations, p50 226 ms / p95 503 ms, mean detour 0.92 min vs baseline 5.63 min.
- Deterministic stress harness (`scripts/05_stress_test.py`): 3 seeds × 40 randomized requests (120 cases), 0 failures, 0 hard-constraint violations, 0 coverage false positives, 20/20 parser checks, 8/8 coverage-boundary rejections, queued-stop operations clean.
- LLM + STT/TTS (Phase 2) is deliberately deferred.

See `docs/DECISIONS.md` and `docs/EXPERIMENTS.md` for rationale and measured numbers.

## Quick start

```bash
bash scripts/00_setup.sh                                  # venv, Python deps, osmium-tool
bash scripts/01_fetch_and_extract_osm.sh                  # ~1.3 GB state extract -> corridor.osm.pbf
.venv/bin/python scripts/02_build_valhalla.py --force     # Valhalla tiles (in-process wheel, no Docker)
.venv/bin/python scripts/03_build_poi_db.py               # SQLite + R*Tree POI store
.venv/bin/python -m roadtrip info
.venv/bin/python -m roadtrip demo
.venv/bin/python -m pytest -q
```

Optional pre-planning validation (needs `duckdb`):

```bash
uv pip install --python .venv/bin/python duckdb           # or pip install -e ".[overture]"
.venv/bin/python scripts/04_overture_report.py            # Overture coverage -> docs/results/overture_coverage.json
.venv/bin/python scripts/04_build_routepack.py            # route pack -> data/prepared/routepack_i5.sqlite
.venv/bin/python -m roadtrip packs refresh --dir data/prepared   # update routepacks_index.json
.venv/bin/python scripts/05_stress_test.py                # deterministic stress/edge-case report
```

Build a pack for any sub-route (needs Valhalla tiles; Overture optional):

```bash
.venv/bin/python scripts/04_build_routepack.py --no-overture \
  --origin 37.10,-121.02 --dest 36.20,-120.10 \
  --origin-name "Santa Nella" --dest-name "Coalinga area" \
  --buffer-km 8 --pack-id demo-subroute \
  --out data/prepared/subroute.sqlite
```

Data products and caches live outside version control: `data/prepared/` for the built dataset, `~/.cache/roadtrip/` for the state extract, pre-clip, Overture bbox cache and logs. Override with `ROADTRIP_DATA` and `ROADTRIP_CACHE`.

## Usage

```bash
.venv/bin/roadtrip info
.venv/bin/roadtrip ask "Find a gas station about 20 minutes ahead without backtracking." \
  --origin 36.6,-120.2 --depart 08:00 -v
.venv/bin/roadtrip info --pack data/prepared/routepack_i5.sqlite
.venv/bin/roadtrip ask "Find a vegetarian restaurant with restrooms within 5 minutes off the highway." \
  --pack data/prepared/routepack_i5.sqlite --origin 36.755323,-120.708901 --depart 08:00 -v
.venv/bin/roadtrip demo
.venv/bin/roadtrip bench --json docs/results/benchmark.json
.venv/bin/roadtrip bench --pack data/prepared/routepack_i5.sqlite --json docs/results/benchmark_routepack.json
.venv/bin/roadtrip packs list --dir data/prepared -v
.venv/bin/roadtrip packs covering --dir data/prepared --lat 35.9 --lon -120.0
.venv/bin/roadtrip ask "Find a gas station ahead." --packs-dir data/prepared --include-stale
```

`python -m roadtrip ...` works as well. Supported request families: find a stop (fuel, food, cafe, restroom, rest area, charging, convenience, parking, water), ordered sequences ("eat first then get gas", or multi-intent "find gas and something to eat" in mention order), replace/remove/reorder stops, preferences ("remember that we prefer stopping every two hours", plus "from now on we like stopping every 90 minutes"), and clarification when the request is ambiguous.

With `--pack`, origin/destination default to the pack's route endpoints when omitted. With `--packs-dir`, several registered packs are served together via `MultiPackStore` (deduplicated places, union coverage, nearest-pack attribution); `--pack-id` selects specific packs and `--include-stale` relaxes freshness filtering. Requests whose itinerary stops or leg go outside the loaded coverage return `out_of_coverage` with an actionable message to download an expanded route pack while online; that is distinct from `no_candidates` when the data is simply empty. Hard vegetarian requests (`require_vegetarian`) accept only verified evidence; soft wording ("prefer vegetarian", "good vegetarian options") may surface `likely` places explicitly labelled unverified.

`roadtrip packs refresh|list|covering` manages the route-pack lifecycle: `pack_info` reports `fresh` / `stale` / `unknown_built_at` / `schema_mismatch`; the registry manifest (`routepacks_index.json`) is written atomically and skips non-pack files; `covering --lat --lon` finds usable packs covering a point.

## Architecture

- **Routing / travel times:** Valhalla via `pyvalhalla==3.9.3` in-process (`Actor.route`, `matrix`); native `valhalla_build_tiles` ships in the wheel. A sparse `route()` fallback fills rare `null` matrix cells from pyvalhalla 3.9.3 on long 1×1/2×2 pairs.
- **Data extraction:** `osmium-tool` and `osmium` Python bindings. Corridor polygon = 0.20° buffer around OSM I-5 centerline, extracted with a two-stage clip.
- **POI storage:** SQLite with an R*Tree index; POIs linked to nearest highway exit (2 km default) to form service clusters.
- **Planner:** spatial retrieval -> geometric/attribute pre-filter -> coarse detour ranking -> one Valhalla matrix call for exact detour `T(A->S)+T(S->B)-T(A->B)` -> opening-hours and hard-constraint checks -> apply -> full re-route verification gate.
- **Parsing:** rule-based baseline, intentionally zero-LLM; `Query` is the contract for a future LLM function-calling parser. Handles preference phrasing variants, hyphenated lookahead/detour bounds, noon/evening deadlines, broad category/operation synonyms, and multi-intent requests as ordered sequences.
- **Scripted-drive simulator:** `DriveSimulator` / `run_script` (`src/roadtrip/simulator.py`) replays multi-turn drives (plan, drive, drive past a stop, delay, swap packs) along the route polyline and checks cross-turn invariants (no mutation on failed plans, verification/deadline/detour checks, no passed places, pending-stop order/roles, preference persistence, honest coverage failures). It is lightweight (no physics/GPS noise/traffic/render) and accepts raw text or pre-parsed `Query` objects, so an LLM parser can later drive the same harness.
- **Route-pack lifecycle / multi-pack:** `src/roadtrip/registry.py` manages pack freshness (`fresh` / `stale` / `unknown_built_at` / `schema_mismatch`), an atomic JSON manifest, point-coverage lookup, and a `MultiPackStore` that unions packs with place dedup by id, max cluster counts, union exits/restrooms and union coverage.
- **Entity resolution:** deterministic scored 1-1 Overture→OSM matching using normalized name/brand, phone, non-generic website host, category compatibility and proximity (threshold 2.5, greedy by score/distance/index); incompatible categories always reject. Sources stay separate with per-source licences.
- **Route pack (runtime + pre-planning):** per-route SQLite (`src/roadtrip/routepack.py`) with `pack_meta` (incl. `pack_id`, coverage tolerance), `places` (+ R*Tree and exit index), `place_sources`, `place_attributes`, and `exits`. Attributes carry source, method, evidence and confidence:
  - `verified` — explicit source tag (e.g. OSM `diet:vegetarian=yes`, `toilets=yes`, `opening_hours`)
  - `reported` — third-party dataset field (e.g. Overture category/website/phone, with score)
  - `likely` — deterministic inference (e.g. Overture `vegetarian_restaurant`, OSM `cuisine=juice`)
  - `unknown` — no information

  `RoutePackStore` projects this into the planner's `Poi`/store interface: verified-only opening hours, dietary, and restroom fields; `likely` vegetarian places populate `vegetarian_likely` (never `vegetarian=True`, never satisfying a hard constraint). The pack covers a buffered pre-planned route polyline; the planner gates itinerary stops and sampled leg points against it and flags/caps detour searches beyond the buffer. Hard `require_vegetarian` accepts only `verified`; a soft preference may surface `likely` places labelled unverified (with evidence in notes). OSM and Overture records are kept as separate sources with their own licences.

## Data and licensing

- OpenStreetMap data is © OpenStreetMap contributors, available under the **Open Database License (ODbL) 1.0**. Cached extracts and derived databases are for local analysis; redistribution requires attribution and share-alike.
- Overture Places (pinned release `2026-12-16.0`) is used only in the optional coverage report and route-pack prototype, never merged into `pois.sqlite`. Records carry per-source licences (CDLA-Permissive-2.0, Apache-2.0 for Foursquare, CC0-1.0 for AllThePlaces) and providers; OSM remains separate.
- Google Maps Platform data is not used or cached. Reviews/menus are not fetched in this phase; any future adapter must restrict itself to permitted/user-supplied sources and label review-based inferences as `likely` with provenance.

## Repository layout

- `src/roadtrip/` — core package (geo, routing, store, hours, parser, planner, bench, routepack, registry, simulator, cli, `__main__`)
- `scripts/` — reproducible setup and data-build steps (00–03 OSM/Valhalla/POI, 04 Overture report + route pack, 05 deterministic stress harness)
- `data/corridor.json` — corridor definition; `data/scenarios.json` — 19 benchmark scenarios
- `tests/` — offline unit tests (incl. simulator, registry/multi-pack, entity resolution), data-dependent integration tests, route-pack tests
- `docs/DECISIONS.md`, `docs/EXPERIMENTS.md` — decisions and measurements

See `AGENTS.md` for current project state and gotchas.
