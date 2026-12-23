# Decisions

Record of architectural and data decisions for the offline I-5 corridor POC.
Numbers referenced here are measured on the prepared corridor dataset; see
`docs/EXPERIMENTS.md` for reproduction commands and full tables.

## 1. Deterministic zero-LLM core (permanent)

The planner/verifier is the product's decision engine, not a test harness.
`Query` (`src/roadtrip/models.py`) is the contract that a future local LLM
function-calling parser will emit; the rule parser remains the offline
fallback. No LLM, STT, or TTS is integrated in this phase — that is Phase 2.
When added, the LLM only converts language to `Query`; the deterministic
planner/verifier remains the safety gate.

## 2. Corridor and reproducible, out-of-repo data

- Corridor: I-5 Central Valley & Grapevine, Santa Nella / CA-152 to Tejon Pass
  (Lebec). Polygon = 0.20° buffer around OSM `ref="I 5"` motorways inside the
  bbox.
- Large artifacts are gitignored: `data/prepared/`, `~/.cache/roadtrip/`,
  `docs/results/`.
- Two-stage OSM clip (simple bbox pre-clip, then complete-ways polygon extract)
  keeps memory bounded. On a 3.2 GB VM the one-shot complete-ways extract was
  OOM-killed; the two-stage path works in ~7.6 GiB RAM.

## 3. Routing with in-process Valhalla

- `pyvalhalla==3.9.3` in-process `valhalla.Actor`; native tile builder from the
  wheel. No Docker.
- Valhalla config disables admin/timezone/landmarks/traffic extract;
  `service_limits.auto.max_matrix_locations=300`.
- Key invariant: every proposed stop is re-routed through the full itinerary
  and checked against hard constraints (`max_detour_min`, `arrive_by_min`,
  opening hours, restroom/vegetarian requirements) before being reported.
- `find_stop` passes `deadline_min=query.arrive_by_min` into `_verify_insertion`
  so tight deadlines are enforced at selection time.

### Valhalla 3.9.3 matrix quirk

Measured on this extract: 1×1 and 2×2 matrix calls across the ~322 km corridor
return `null` cells past ~310 km (e.g. `a->b` 1×1 is `null`, `a->mid` works;
3×3 matrices return the correct 10,312 s). `ValhallaRouter.matrix` fills up to
8 missing off-diagonal cells with single-pair `route()` calls. Genuinely
unroutable pairs remain `None`. Integration test bounds are aligned to the
measured route: 322.2 km, 10,313 s (2 h 52 m), 939 points.

## 4. POI store, exits and clusters

- SQLite + R*Tree; OSM/ODbL only in the runtime store (`data/prepared/pois.sqlite`).
- POIs linked to the nearest `highway=motorway_junction` within 2 km to form
  service clusters; `prefer_cluster` gives a 0.3 score bonus per extra
  same-category option (max 3).
- Sparse-tag policy: opening hours are a conservative subset; unparseable specs
  become `"unknown"` and are never treated as closed. `prefer_staffed` only
  rewards an explicit affirmative `staffed` tag (`yes`/`true`/`1`); when none of
  the shortlisted candidates has one, the result includes a note that staffing
  is unverified (there are zero `staffed` tags in the corridor data).
- Parser normalizes small number words to digits before regex matching.
- `python -m roadtrip` is supported via `src/roadtrip/__main__.py`.

## 5. Pre-planning layer: route packs with provenance and confidence

The deterministic core's ceiling is data quality: OSM has 1,137 POIs in the
corridor, opening hours for ~20%, and only 5 affirmative vegetarian/vegan POIs.
"Good vegetarian options" cannot be answered from `diet:*` tags alone, so the
architecture is a **route-specific pre-planning pass** that builds a compact
SQLite **route pack** ahead of a trip (compute/network allowed), which the
offline runtime reads.

Schema (`src/roadtrip/routepack.py`):

- `places` — canonical entity + projection onto the route (`along_km`,
  `offset_km`), optional exit association.
- `place_sources` — raw records per source, preserving dataset, licence,
  source confidence and payload. OSM and Overture stay separable.
- `place_attributes` — `(place_id, field, value, source, method, confidence,
  score, evidence, observed_at)`.

Confidence levels:

| Level | Meaning | Examples |
|---|---|---|
| `verified` | explicit tag/assertion in source | OSM `diet:vegetarian=yes`, `toilets=yes`, `opening_hours` |
| `reported` | third-party dataset field | Overture category/website/phone, with dataset confidence score |
| `likely` | deterministic inference | Overture `vegetarian_restaurant`/`vegan_restaurant`; OSM `cuisine=juice/vegetarian/...` |
| `unknown` | no information | missing hours/diet fields |

Planner policy: `require_vegetarian` (hard) accepts only `verified`;
an optional soft `prefer_vegetarian` may surface `likely` places but must label
them unverified. Tests lock this in (`tests/test_routepack.py`).

Fusion: deterministic scored 1-1 matching (`match_overture_to_osm`,
`score_match` in `src/roadtrip/routepack.py`) within 100 m. Candidate pairs are
blocked by shared normalized name/brand, normalized phone, or non-generic
website host (social/directory hosts in `GENERIC_WEBSITES` are ignored for
identity); the score combines name/brand (3.0), phone (3.0), website (2.5),
category compatibility (1.0 same category, 0.4 related group in
`CATEGORY_GROUPS`, incompatible = hard reject) and a proximity term; pairs
at/above `MATCH_MIN_SCORE=2.5` are accepted greedily by descending score, then
distance, then indices. Category incompatibility always rejects even when
name/phone match (e.g. a restaurant and a gas station at the same truck stop).
Unmatched records are kept as source-specific places, never dropped. Overture
records are not merged into `pois.sqlite`; they are attached only in the route
pack prototype. Corridor-wide, this resolved 444/2,178 Overture mapped places
(20.4%) against 444 unique OSM POIs, up from 424 (19.5%) with name-only dedup.

## 6. Overture Places: measured before merging

- Pinned release `2026-12-16.0`, read remotely with DuckDB/HTTP (bbox predicate
  pushdown; ~7–14 s) and cached as a bbox parquet under `~/.cache/roadtrip/`.
  No full-state download; `duckdb` is an optional extra (`[overture]`).
- Report script: `scripts/04_overture_report.py` → `docs/results/overture_coverage.json`.
- Findings (details in `docs/EXPERIMENTS.md`):
  - Adds substantial place coverage in corridor: 2,178 mapped places vs 1,137
    OSM POIs, mostly restaurants (1,165 vs 223), fuel (310 vs 216),
    convenience (322 vs 179), plus websites/phones.
  - **Does not solve dietary or hours**: schema has no `opening_hours` and no
    diet fields. Only category-level hints (`vegetarian_restaurant` 2,
    `vegan_restaurant` 1, `salad_bar` 3, `smoothie_juice_bar` 38) — `likely`
    at best.
  - **Does not help restrooms/rest areas**: 1 restroom, 4 rest areas; exit
    clusters with restroom/rest area stay 38 → 38. Fuel clusters 45 → 56 and
    2+ food options 34 → 45.
  - Scored entity resolution (§5) matches 444/2,178 (20.4%) within 100 m,
    leaving 1,734 Overture-only records (821 exit-associated); category
    compatibility rejects cross-type matches. Source records stay separate.
  - Licences stay per source: Overture data is CDLA-Permissive-2.0 with
    per-record providers (Meta, Microsoft, BrightQuery, Foursquare under
    Apache-2.0, AllThePlaces under CC0). OSM stays ODbL 1.0 and separate.
- Google Maps data is never used. Reviews/menus are not fetched in this phase;
  if added later they must be a pluggable adapter restricted to permitted or
  user-supplied sources, and any inference from them must be `likely` with
  source URL + timestamp, never `verified`.

## 7. Route-pack runtime integration and coverage honesty (A1 + A2)

`RoutePackStore` (`src/roadtrip/routepack.py`) adapts a built pack to the
planner's store interface; the planner needs no pack-specific branching beyond
optional store capabilities.

- **Confidence projection:** `opening_hours` is exposed only when verified;
  `vegetarian`/`vegan`/`restroom` are `True`/`False` only for verified tags.
  `likely` vegetarian evidence sets `vegetarian_likely=True` and
  `vegetarian_confidence="likely"` — it never sets `vegetarian=True`.
  Plan/tag fields carry `*_confidence` and `*_evidence` provenance.
- **Hard vs soft vegetarian:** parser wording with soft markers ("prefer",
  "preferably", "good vegetarian options", "vegetarian-friendly", "if possible",
  "craving", ...) sets `prefer_vegetarian`; otherwise vegetarian/vegan words
  set `require_vegetarian`. A vegetarian/vegan request with no explicit food
  noun maps to `category="food"`. Hard requests accept only verified evidence;
  a likely-only rejection uses reason `vegetarian_likely_unverified` (distinct
  from `vegetarian_unknown`/`not_vegetarian`). Soft requests score verified
  (-0.6) over likely (-0.35), label likely selections "vegetarian options
  reported (unverified)", and add a note with evidence when only likely
  evidence exists or when no candidate has evidence.
- **Coverage envelope:** packs store the planned route polyline + `buffer_km`
  (+ 1.0 km tolerance) and meta. For routing operations (`find_stop`,
  `find_sequence`, `replace_stop`, `remove_stop`, `reorder_stops`), stops
  outside the envelope return `infeasible_reason="out_of_coverage"` with
  `coverage.reason="stop_outside_pack"` and per-stop offsets. `find_stop` also
  samples 12 points along the leg polyline (`leg_outside_pack`) and caps the
  detour search radius at the pack buffer; if no candidates remain because the
  search was capped, that returns `out_of_coverage` with
  `reason="search_radius_capped"` (with a `pack_coverage_limited` note), never
  conflated with an empty-store `no_candidates`. Messages tell the user to
  download an expanded route pack while online.
- **Builder/CLI:** `scripts/04_build_routepack.py` accepts `--origin/--dest`
  (and names) for arbitrary sub-routes, populates the `exits` table within
  `buffer_km + 2 km`, and stores coverage meta; `roadtrip info/ask/bench` accept
  `--pack PATH` (`ask` defaults origin/destination from pack meta).
- **Sequences/errors:** `find_sequence` propagates verification/coverage details
  from the failing step instead of dropping them. Restroom checks delegate to
  store-provided `exit_has_restroom` (verified-only in packs).
- **Identity/tolerance/performance:** pack meta carries `pack_id` (corridor id
  or derived sub-route id; CLI `--pack-id`) and `coverage_tolerance_km`;
  `RoutePackStore` exposes `pack_id` and `tolerance_km`, batches same-exit/
  category counts via `cluster_counts_many`, and indexes `places(exit_id)` for
  fast per-exit lookups. `find_stop` splits narrow Valhalla matrices when
  evaluating many candidates.

Measured pack: 1,456.0 kB (1,490,944 bytes), 831 places (178 fused multi-source,
384 Overture-only), 104 exits (101 within buffer), 2,347 attributes (533
verified, 1,812 reported, 2 likely), 97 verified-hours places, 5
verified-vegetarian places, 1 likely-only; benchmark 19/19 expectations, 0 hard
violations; stress harness clean across 3 seeds × 40 random requests.

## 8. Scripted-drive simulator (deterministic multi-turn harness)

`src/roadtrip/simulator.py` models a drive as an evolving itinerary rather than
a single query. `DriveSimulator` tracks a position (km along the base route
polyline) and a clock; a turn accepts raw text or an already-parsed `Query`,
and actions advance the drive (`drive_km`, `drive_to_km`,
`drive_past_next_stop`, `delay`) or hand off to another store/pack
(`switch_store`). `run_script` executes a list of action dicts; `DriveResult`
aggregates events, the final itinerary, and violations, and `signature()`
provides a timing-free deterministic summary.

Invariants checked every turn: failed/clarify/dry-run plans never mutate the
itinerary; successful plans keep position, clock and destination fixed, carry a
passing verification with non-negative deadline slack, select only places within
the requested detour bound and not already passed, keep pending stops ahead
with valid durations, produce the op-specific stop count/roles/order, and
persist preference updates. There is no physics, GPS noise, traffic model or
map rendering; tests use `StraightLineRouter` (9 unit tests) plus one small
real-Valhalla integration smoke drive.

## 9. Route-pack lifecycle, registry and multi-pack handoff

`src/roadtrip/registry.py` treats packs as versioned, replaceable artifacts:

- `pack_info(path, now=...)` reports `fresh`, `stale`, `unknown_built_at`, or
  `schema_mismatch` (and raises `NotARoutePackError` for non-packs), with
  route/meta/counts. Freshness uses real current time unless `now` is supplied;
  unknown built-at is not silently treated as fresh.
- `RoutePackRegistry` maintains an atomic JSON manifest
  (`routepacks_index.json`) in a packs directory. `refresh` scans packs (skips
  non-pack SQLite files), `register` copies an external pack in, `unregister`,
  `entries/get/find_covering/overlap_fraction` support point and overlap
  queries, and `open_store` opens a pack only when usable (schema mismatch
  never opens; stale/unknown excluded unless `include_stale=True`).
- `MultiPackStore` presents several open packs as one planner store:
  deduplicates places by `poi.id`, takes the max cluster count per exit/
  category, unions exits/restroom flags, and computes union coverage via the
  nearest pack's offset (each pack's own tolerance unless overridden). Its
  `polyline` is `None`; coverage goes through `coverage_status`/`point_covered`.
  `meta()` copies the first pack's metadata plus `pack_ids`.

CLI: `roadtrip packs list|refresh|covering --dir DIR` (with `--json`, `-v`,
`--include-stale`, `--tolerance-km`, `--max-age-days`); `ask`/`bench` accept
`--packs-dir DIR`, repeated `--pack-id`, and `--include-stale`; `info --pack`
also accepts a registry directory. This supports mid-trip handoff from one
regional pack to the next without loading nationwide data.

## 10. Parser breadth (still zero-LLM, conservative)

The rule parser was widened without changing the `Query` contract or the
"clarify when unsure" policy:

- Preference phrasings require a remembering/habit cue (`remember`, `note`,
  `keep in mind`, `from now on`, `we/i prefer/like/want/need/usually`) before a
  stop-every-duration phrase becomes `set_preference`; plain schedule talk does
  not rewrite preferences.
- Global modifiers accept hyphenated forms (`20-minutes ahead`,
  `3-minute detour`), `off I-5` / `off the 5`, deadline `noon`/`midday`, and
  period words (`7 in the evening`, `8 o'clock in the morning`, `6 in the
  afternoon`) with specific clock forms tried before a bare number.
- Category synonyms expand fuel (`truck stop`, `fill the tank`), food
  (`hungry`, `bite`, `burgers`, `pizza`, `tacos`, `sandwich`, `deli`, brunch),
  cafe (`tea`, `latte`), convenience (`store`, `grocery`, `mini-mart`,
  `supermarket`), water (`water`, `drinking fountain`), parking, restroom
  (`washroom`, `lavatory`, `wc`), and rest area; `water` is a category even
  though `rest_area` takes priority when both appear.
- Operation synonyms: `change`/`switch` for replace, `clear`/`eliminate` for
  remove, and reorder phrasing `put/move/place ... before/after ... stop`.
- Multi-intent utterances with at least two non-restroom category mentions and
  a connector (`and`, `then`, `also`, `plus`, `after`, `before`, `first`,
  comma/semicolon) become `find_sequence` in mention order when no explicit
  food/fuel precedence applies. Restroom stays a requirement on a stop, and
  `water` mentioned with a `rest_area` is an amenity of that stop. Sequence
  steps inherit hard requirements (`require_restroom`, `require_vegetarian`),
  `prefer_staffed`, detour/lookahead/deadline and soft vegetarian preferences.

The parser suite grew from 37 to 87 tests covering these phrasings plus clarify
and single-stop regressions.

## 11. Deferred: LLM + TTS (Phase 2)

Explicitly not started. Planned shape: local LLM function-calling parser
emitting the existing `Query` schema with rule-based fallback, STT/TTS wrapper,
and the deterministic planner/verifier unchanged as the hard safety gate. The
simulator's turns already accept `Query` objects, so an LLM parser can be
tested against the same scripted-drive invariants.
