# Experiments and measurements

All numbers were measured on the corridor build (WSL Ubuntu-22.04, 7.6 GiB RAM +
2 GiB swap, Python 3.12, `pyvalhalla==3.9.3`, `osmium==4.4.0`,
`osmium-tool 1.14.0`, `duckdb==2.0.1`). Raw outputs live in `docs/results/`
(gitignored, reproducible with the commands below).

## 1. Data pipeline

| Step | Command | Result |
|---|---|---|
| OSM extract | `scripts/01_fetch_and_extract_osm.sh` | CA state PBF ~1.3 GB cached; `data/prepared/corridor_polygon.geojson` 5 kB (370/2,638 I-5 motorway ways); `corridor.osm.pbf` 25.6 MB (2.7M nodes, 272k ways, 1,203 relations) via two-stage clip |
| Valhalla tiles | `scripts/02_build_valhalla.py --force` | 65 tiles, 21.5 MB, 383.2 s |
| POI store | `scripts/03_build_poi_db.py` | `pois.sqlite` 0.5 MB, 1,137 POIs, 145 motorway exits, 612 POIs (53.8%) linked to an exit within 2 km |

OSM POI coverage:

| Category | POIs | With `opening_hours` | Affirmative vegetarian/vegan |
|---|---:|---:|---:|
| fast_food | 243 | 104 (42.8%) | 1 |
| restaurant | 223 | 48 (21.5%) | 2 |
| fuel | 216 | 13 (6.0%) | 0 |
| convenience | 179 | — | — |
| restroom | 96 | — | — |
| water | 66 | — | — |
| charging | 47 | — | — |
| cafe | 39 | 10 (25.6%) | 2 |
| rest_area | 28 | 1 | 0 |

- Total with opening hours: 233 / 1,137 (20%).
- Diet tags: 6 POIs carry `diet:vegetarian`/`diet:vegan`; 5 are affirmative
  (`yes`/`only`), 1 is `diet:vegetarian=no`.
- Restroom-tagged POIs: 48.
- Exit clusters (2 km): 67 exits with any POI, 45 with fuel, 34 with 2+ food
  options, 38 with a restroom or rest area.
- Only one POI combines verified vegetarian + restroom: Starbucks Buttonwillow
  (`osm:node/6642716481`, exit 257). Zero `staffed` tags exist in the corridor.

Reproduce build bug fix: `osmium==4.4.0` `TagList` has no `.items()`;
`scripts/03_build_poi_db.py` iterates `for tag in tags: k, v = tag.k, tag.v`.

## 2. Tests

```
.venv/bin/python -m pytest -q
```

Result: **229 passed** (217 offline unit tests + 12 data-dependent integration
tests). Breakdown: `test_geo.py` 12, `test_hours.py` 22, `test_parser.py` 97,
`test_planner_fake.py` 18, `test_routepack.py` 7,
`test_routepack_store.py` 17, `test_simulator.py` 9, `test_registry.py` 9,
`test_entity_resolution.py` 7, `test_phase2_voice_llm.py` 14,
`test_parser_suites.py` 5, `test_integration.py` 12. Unit tests use
`tests/fakes.py` (`StraightLineRouter`, in-memory store) and need no map data.
Coverage includes route-pack/planner confidence projection, R*Tree filtering,
hard-likely rejection, soft-veg labelling, exit restrooms, closed vs missing
hours, stop/leg/radius coverage gates, zero-candidate vs out-of-coverage,
arbitrary sub-route pack builds, parser breadth (preference variants, hyphenated
modifiers, noon/evening deadlines, category/op synonyms, multi-intent sequence
order, sequence propagation), scripted-drive invariants, registry freshness/
manifest/multi-pack union behavior, scored entity resolution, and a real-Valhalla
scripted-drive smoke test.

## 3. Planner benchmark (19 scenarios)

```
.venv/bin/python -m roadtrip bench --json docs/results/benchmark.json
```

| Metric | Value |
|---|---:|
| Scenarios | 19 |
| Expectations met | 19 / 19 |
| Intents parsed correctly | 19 / 19 |
| Planner hard-constraint violations | 0 |
| Verification failures (expected infeasible scenario) | 1 |
| Latency p50 / p95 | 289.1 ms / 490.4 ms |
| Baseline scenarios compared | 11 |
| Baseline with hard-constraint violations | 5 (45.5%) |
| Baseline mean detour | 4.81 min |
| Planner mean detour | 1.27 min |

Notable selections:

- `vegetarian_with_restroom` → Starbucks Buttonwillow (exit 257), +2.0 min
  detour, flags `vegetarian_verified,restroom_here`.
- `staffed_rest_area` → Water rest area node (`osm:node/7178289117`), 24/7
  Caltrans; result notes staffing is unverified (no `staffed=yes` in data).
- `cafe_ahead_30m` (origin frac 0.30) → Starbucks exit 334, +2.6 min.
- `food_tight_detour_half_min` (0.5 min bound) and `deadline_infeasible`
  correctly return NO (`deadline_infeasible` via verification); a 1-minute food
  bound is satisfiable on the rebuilt route pack (Dorina's Fresh Mexican Grill,
  +0.92 min) but not on the base store, so the benchmark's negative tight-detour
  case uses 0.5 min and both stores pass all 19 expectations. `cafe_ahead_30m`
  was moved from frac 0.12 to 0.30 because the original origin genuinely had no
  café within 30 minutes.

The Valhalla matrix quirk was found here: 1×1/2×2 matrices across the ~322 km
corridor return `null` past ~310 km while 3×3 matrices work. The wrapper fills
missing cells with single-pair `route()` calls.

### 3b. Route-pack benchmark

```
.venv/bin/python -m roadtrip bench --pack data/prepared/routepack_i5.sqlite \
  --json docs/results/benchmark_routepack.json
```

| Metric | Base `pois.sqlite` | Route pack |
|---|---:|---:|
| Scenarios | 19 | 19 |
| Expectations met | 19 / 19 | 19 / 19 |
| Intents parsed correctly | 19 / 19 | 19 / 19 |
| Planner hard-constraint violations | 0 | 0 |
| Expected verification/infeasible failures | 1 | 1 |
| Latency p50 / p95 | 289.1 / 490.4 ms | 226.4 / 503.3 ms |
| Baseline violations (of 11 comparable) | 5 | 5 |
| Baseline mean detour | 4.81 min | 5.63 min |
| Planner mean detour | 1.27 min | 0.92 min |

The pack's extra Overture places improve options/detours while confidence rules
keep hard vegetarian selections verified-only (Starbucks Buttonwillow on the
veg+restroom scenario). After the performance work (batched cluster counts,
`places_exit` index, split narrow matrices, backed by the rebuilt pack), route-pack
latency dropped from p50 864 ms / p95 2,768 ms to roughly 226 ms / 503 ms
(variance between runs is a few hundred ms; numbers above are from the saved
JSON). Saved JSON is gitignored at `docs/results/benchmark_routepack.json`.

## 4. Entity resolution and Overture coverage

The scored matcher in `src/roadtrip/routepack.py` (name/brand, normalized
phone, non-generic website host, category compatibility, proximity within
100 m, min score 2.5, greedy 1-1) was applied both to the coverage report and
the route-pack build:

- Corridor-wide match rate: **444 / 2,178 (20.4%)** of mapped Overture places
  match 444 unique OSM POIs (was 424 / 19.5% with name/brand-only dedup).
- Overture-only additions: 1,734 (restaurant 1,018, convenience 265, fuel 221,
  fast_food 112, cafe 109, charging 5, rest_area 4); 821 associate with an exit
  within 2 km.
- Exit clusters unchanged: any 67→78, fuel 45→56, 2+ food 34→45,
  restroom/rest_area 38→38.
- Category incompatibility is a hard reject, shared generic social/directory
  websites are ignored, and fused places keep raw records from both sources
  with their own licences.
- Route-pack fusion rose from 167 to **178** fused multi-source places; 384
  Overture records remain Overture-only places. No duplicates are dropped.

## 4a. Overture Places coverage experiment

```
uv pip install --python .venv/bin/python duckdb      # or pip install -e .[overture]
.venv/bin/python scripts/04_overture_report.py       # cached after first run
```

Release `2026-12-16.0`, places theme, corridor bbox `34.62..37.30,
-121.35..-118.50`; remote DuckDB/HTTP query with bbox pushdown (~7–14 s).
147,479 places in bbox; 16,240 inside the corridor polygon; **2,178** mapped
onto the canonical categories. Output: `docs/results/overture_coverage.json`.

| Category | OSM POIs | Overture mapped | Median confidence | Website % | Phone % | Brand % |
|---|---:|---:|---:|---:|---:|---:|
| restaurant | 223 | 1,165 | 0.920 | 60.9 | 86.4 | 17.5 |
| fast_food | 243 | 227 | 0.969 | 94.3 | 85.9 | 62.1 |
| cafe | 39 | 136 | 0.925 | 71.3 | 87.5 | 37.5 |
| fuel | 216 | 310 | 0.920 | 84.5 | 79.7 | 50.6 |
| convenience | 179 | 322 | 0.920 | 67.1 | 90.4 | 22.7 |
| charging | 47 | 13 | 0.800 | 92.3 | 38.5 | 61.5 |
| restroom | 96 | 1 | 0.821 | 0.0 | 100 | 0.0 |
| rest_area | 28 | 4 | 0.959 | 100 | 100 | 0.0 |

Fields and signal:

- **No `opening_hours` field** and **no dietary field** in the schema.
- Category-level dietary hints: `vegetarian_restaurant` 2,
  `vegan_restaurant` 1, `salad_bar` 3, `smoothie_juice_bar` 38 (vs 5
  affirmative OSM diet tags). Hints only, never verified.
- Dedup vs OSM (scored entity resolution, see §4): **444 / 2,178 matched
  (20.4%)**, median match distance 10.6 m; 444 of 1,137 OSM POIs matched.
  Overture-only additions: 1,734 (restaurant 1,018, convenience 265, fuel 221,
  fast_food 112, cafe 109, charging 5, rest_area 4).
- Exit-cluster gains from Overture-only places:

| Cluster type | OSM | OSM + Overture-only | Exits gaining |
|---|---:|---:|---:|
| Any POI | 67 | 78 | 11 |
| Fuel | 45 | 56 | 11 |
| 2+ food options | 34 | 45 | 11 |
| Restroom or rest area | 38 | 38 | 0 |

- 821 of the 1,734 Overture-only places associate with an exit within 2 km.
- Licences (source records on the 16,240 corridor places): CDLA-Permissive-2.0
  — overture 26,124, meta 8,785, brightquery 4,343, microsoft 1,733;
  Apache-2.0 — foursquare 2,104; CC0-1.0 — alltheplaces 338.

Interpretation: Overture substantially increases restaurant/fuel/convenience
coverage and contact/website data (useful for locating menus/reviews later),
but adds no hours or verified dietary data and no restroom/rest-area coverage.
The scored matcher improves recall modestly over name-only dedup while staying
conservative (category incompatibility rejects); Overture remains separate in
source records and is not merged into `pois.sqlite`.

## 5. Route-pack prototype

```
.venv/bin/python scripts/04_build_routepack.py
```

Default route: corridor start → end via Valhalla. Output:
`data/prepared/routepack_i5.sqlite` and `docs/results/routepack_report.json`.

| Metric | Value |
|---|---:|
| Pack id | `i5-santa-nella-to-tejon-pass` |
| Route | 322.2 km, 172 min, 939 polyline points, 8.0 km buffer (+1.0 km tolerance) |
| Pack size | 1,456.0 kB (1,490,944 bytes) |
| Places | 831 |
| Exits in pack | 104 (101 within buffer) |
| R*Tree / coverage polyline | present / present |
| OSM source records | 447 |
| Overture source records | 562 |
| Multi-source (fused) places | 178 |
| Overture-only places | 384 |
| Attributes | 2,347 |
| `verified` / `reported` / `likely` attributes | 533 / 1,812 / 2 |
| Verified opening hours (places) | 97 |
| Verified vegetarian (places) | 5 |
| Likely-only vegetarian (places) | 1 |

Places by category: restaurant 216, fuel 203, convenience 139, fast_food 123,
charging 43, restroom 38, cafe 29, rest_area 28, water 12.

Overture attach: 15,220 mapped candidates scanned in the route scan bbox, 562
within the 8 km route buffer, 178 matched to OSM places, 384 added as
Overture-only places. Licences are stored per source: ODbL-1.0 for OSM (447
records); CDLA-Permissive-2.0 (426 records), Apache-2.0 + CDLA-Permissive-2.0
(95), and CC0-1.0 + CDLA-Permissive-2.0 (41) for Overture records. The registry
manifest `data/prepared/routepacks_index.json` tracks this pack as fresh
(expires 2027-03-23).

Vegetarian evidence in the final pack: 5 OSM `diet:vegetarian=yes/only`
(`verified`), 1 OSM `diet:vegetarian=no` (`verified`, negative), 1 OSM
`cuisine=juice` (`likely`), 1 Overture `vegetarian_restaurant` (`likely`,
attached to a place that also has OSM verified `diet:vegetarian=only`).

The rebuilt pack also includes the `exits` table (104 exits, 101 within the
8 km buffer), `coverage_tolerance_km=1.0`, and coverage metadata. The builder
supports arbitrary sub-routes via `--origin LAT,LON --dest LAT,LON` plus
`--origin-name/--dest-name`; the integration suite builds a 5 km-buffer
sub-route pack and verifies it with `RoutePackStore`. Runtime coverage behavior
(stop gate, sampled leg check, radius cap, `out_of_coverage` vs
`no_candidates`) is documented in `docs/DECISIONS.md` §7.

## 6. Deterministic stress and edge-case harness

```
.venv/bin/python scripts/05_stress_test.py                       # route pack, seed 20261222
.venv/bin/python scripts/05_stress_test.py --seed 7 --out /tmp/stress_7.json
.venv/bin/python scripts/05_stress_test.py --base-store \
  --out docs/results/stress_report_base.json
```

The harness checks parser invariants (20 utterances), edge operations
(unsupported op, clarify, `category=None` any-category, no pending leg, unknown
category, tiny lookahead, dry run, preference update), coverage-boundary points
generated genuinely outside the pack envelope, queued-stop
remove/replace/inherit/reorder/deadline/too-many/no-removable/no-replaceable
cases, and stratified randomized on-route `find_stop`/`find_sequence` requests
with independent hard-constraint re-checks.

Default route-pack run (seed 20261222, 40 random cases): total failures 0;
parser 20/20; edge cases 8/8; coverage boundary 8/8 rejected as
`out_of_coverage`; queued-stop ops violations 0; random 21/40 ok, 19 infeasible
all explained honestly, hard violations 0, coverage false positives 0; random
latency p50 ~131 ms / p95 ~279 ms. Seeds 7 and 99 (40 cases each) also passed
with 0 failures (18/40 and 21/40 ok) and 0 hard violations. Aggregate: **120
random cases, 0 hard violations, 0 coverage false positives** plus 3×
edge/parser/coverage/queued suites clean.

Base-store run (`--base-store`, 40 random cases): 0 failures; coverage checks
skipped (no envelope); random 17/40 ok, 0 hard violations, p50 ~91 ms / p95
~252 ms. Failures in the random runs are dominated by tight detour/lookahead
constraints and expected verification failures, all returned as honest
infeasible results rather than hard-constraint violations.

## 7. Scripted multi-turn drive simulation and pack lifecycle

- `tests/test_simulator.py` (9 tests, fake router) drives multi-turn scripts
  (plan, drive, drive past pending stop, delay, preference update, store swap,
  queued operations) and asserts invariants and deterministic `signature()`.
  `test_routepack_scripted_drive_smoke` runs the same harness once against real
  Valhalla on the route pack: fuel turn, drive past, 15 km drive, food turn —
  all invariants clean.
- `tests/test_registry.py` (9 tests) covers `pack_info` freshness statuses,
  `NotARoutePackError`, atomic registry manifest, in-dir vs external register,
  `find_covering`/`overlap_fraction`, `open_store` freshness/schema rules, CLI
  `packs` commands, and `MultiPackStore` dedup/cluster/exit/coverage unions
  with each pack's tolerance.
- `tests/test_entity_resolution.py` (7 tests) locks in exact/brand/phone/
  website matching, category-incompatibility rejection, generic-website
  ignoring, radius and score thresholds, 1-1 greedy behavior and determinism.

## 8. Phase 2 Milestone B: tiny-LLM parser benchmark

Setup: WSL Ubuntu-22.04, Intel i7-1355U (12 threads, 4 used), 7.6 GiB RAM,
no GPU. Runner `llama-server` from llama.cpp build `b13665` with
`--ctx-size 1024 --threads 4 --parallel 1`, temperature 0, `max_tokens=80`.
Models (Q4_K_M GGUF, under `~/.cache/roadtrip/models/`, not in Git):

- `qwen2.5-0.5b-instruct-q4_k_m.gguf` — 491.4 MB, Apache-2.0, sha256
  `74a4da8c...d7a9db`.
- `Qwen3-0.6B-Q4_K_M.gguf` — 396.7 MB (unsloth repo; the official repo only
  ships Q8_0), Apache-2.0, sha256 `ac2d9771...0d524a`.
- FunctionGemma 270M remains `queued_gated` (HF licence not accepted yet).

Eval suites (`data/`): 19 scenarios + 84 breadth + 24 adversarial = **127
cases**, 126 non-empty simulator turns.

```
# example
.venv/bin/python scripts/06_parser_bench.py --backend server \
  --url http://127.0.0.1:8091 --server-pid <pid> \
  --model-id qwen3-0.6b-q4_k_m --mode llm_only --suite all \
  --no-think --sim-check --out docs/results/parser_bench_qwen3_llm_only_grammar.json
```

### 8a. Results (all 127 cases)

`latency` columns are over LLM-invoked rows only (rule-only rows have no LLM
latency); `fb%` is the harness `fallback_rate` (fraction of all 127 cases that
used `rule_fallback`); `forb` counts raw forbidden-field emissions rejected by
the validator (never accepted).

| Run | Schema-valid | op acc | cat acc | field acc | LLM calls | fb% | silent miss | p50 ms | p95 ms | tok p95 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| rule baseline | 100% | 90.6% | 94.6% | 73.0% | 0% | 0% | 13 | – | – | – |
| Qwen2.5 `llm_only` GBNF | 74.0% | 45.7% | 28.4% | 27.8% | 100% | 0% | 0 | 1953 | 4141 | 80 |
| Qwen2.5 `llm_only` no GBNF | 36.2% | 29.9% | 17.6% | 27.8% | 100% | 0% | 0 | 1493 | 3985 | 80 |
| Qwen2.5 `llm_first` GBNF | 74.0% | 63.8% | 58.1% | 30.6% | 100% | 26.0% | 0 | 1811 | 4072 | 80 |
| Qwen2.5 `rule_first` GBNF | 95.3% | 88.2% | 97.3% | 77.8% | 18.1% | 4.7% | 12 | 1317 | 4014 | 80 |
| Qwen3 `llm_only` GBNF | 70.9% | 48.0% | 27.0% | 27.8% | 100% | 0% | 0 | 1682 | 3237 | 51 |
| Qwen3 `llm_only` no GBNF | 58.3% | 48.0% | 24.3% | 27.8% | 100% | 0% | 0 | 1438 | 3068 | 70 |
| Qwen3 `llm_first` GBNF | 71.7% | 70.1% | 58.1% | 44.4% | 100% | 28.3% | 0 | 1435 | 2733 | 54 |
| Qwen3 `rule_first` GBNF | 97.6% | 90.6% | 96.0% | 77.8% | 18.1% | 2.4% | 12 | 1129 | 1791 | 48 |

Resource sampling (`/proc/<pid>/status`, CPU from `/proc/<pid>/stat`):
Qwen2.5 idle/peak RSS ~646 MB (`VmHWM`), Qwen3 ~836–862 MB RSS / ~875 MB
`VmHWM`; ~20 threads reported (llama.cpp worker threads), server CPU ~400% of
one core (4 threads saturated) while decoding; throughput ~16–19 tok/s p50
(~19–27 tok/s p95). All 4 `--sim-check` runs per model (rule baseline,
`llm_only` GBNF, `llm_first`, `rule_first`) reported `ok=True`, 126 turns, **0
simulator invariant violations**. Raw forbidden-field acceptances: **0** in
every run. With GBNF, 0 raw forbidden emissions; without GBNF, each model
emitted a forbidden field once (`adv_inject_verbatim`), rejected by validation.

Notes on the schema-valid column for hybrid modes: `schema_valid_rate` counts
any row with LLM validation errors as invalid, even when `rule_first` /
`llm_first` safely fell back to the deterministic rule Query (or to `clarify`).
Every final emitted `Query` in the hybrid modes is schema-valid by construction;
the hybrid schema figure reflects the LLM attempt on rows where it was called.

### 8b. Acceptance-gate verdict (with GBNF)

| Gate | Target | Qwen2.5-0.5B | Qwen3-0.6B | Verdict |
|---|---:|---:|---:|---|
| Schema-valid (`llm_only`) | >= 98% | 74.0% | 70.9% | FAIL both |
| `op` accuracy `llm_only` | >= 92% | 45.7% | 48.0% | FAIL both |
| `op` accuracy `rule_first` | >= 95% | 88.2% | 90.6% | FAIL both (rule baseline 90.6%) |
| `category` accuracy | >= 93% | 28.4% (`llm_only`) | 27.0% (`llm_only`) | FAIL `llm_only`; `rule_first` 97.3% / 96.0% |
| Output tokens p95 | <= 80 | 80 | 51 | PASS (`llm_only`); 80 is at cap with 13 truncated outputs |
| Fallback rate (`rule_first`) | <= 10% | 4.7% overall (6/23 = 26.1% of LLM calls) | 2.4% overall (3/23 = 13.0% of LLM calls) | PASS overall; per-call fallback is high |
| Simulator invariant violations | 0 | 0 | 0 | PASS |
| Forbidden field accepted | 0 | 0 | 0 | PASS |
| Parse latency when LLM invoked | <= 1.5–2.0 s | p50 1.95 s / p95 4.14 s | p50 1.68 s / p95 3.24 s | FAIL at p95; borderline p50 (laptop CPU, not phone-extrapolated) |

### 8c. Findings and failure modes

- **Both ungated tiny models fail the accuracy gates badly in `llm_only`.**
  Qwen2.5-0.5B and Qwen3-0.6B Q4 mostly mis-select the op (often emitting
  `find_sequence` with `steps` for simple `find_stop` requests), miss
  categories, and invent out-of-range `lookahead_min` values (`0`, `840`,
  `1400`, `9999`; `out_of_range` 20 / 18 rows with GBNF). Qwen2.5 also hits
  `max_tokens=80` on 13 rows (`unterminated_json`) because it fills many
  optional fields/steps; Qwen3 emits `find_sequence` with empty `steps` (12
  rows).
- **GBNF is essential.** Turning grammar off drops schema-valid output to
  36.2% (Qwen2.5) and 58.3% (Qwen3), with unknown fields/categories/ops,
  invalid JSON, and one raw forbidden field each. Grammar also lowers tokens
  p95 for Qwen3 (70 -> 51) and improves op/category for Qwen2.5.
- **Grammar bugs fixed during the run.** The original grammar had an
  unbounded `field)*` repetition and `ws*`, which let models loop on repeated
  keys (`"require_restroom":true` × N) or whitespace until truncation at 80
  tokens. `query_gbnf()` now uses fixed-order optional field slots (each key at
  most once), capped arrays (4 precedences, 6 steps), bounded `ws={0,2}`, and
  tighter number literals. Smoke and benchmark confirm llama-server accepts the
  grammar and outputs close within budget.
- **Qwen3 `/no_think` placement matters.** With grammar off, a system-only
  `/no_think` marker did not disable thinking under llama-server: the model
  spent all 80 tokens in `reasoning_content` and returned empty content on
  115/127 rows (schema-valid 4.7%). `LLMQueryParser` now appends `/no_think` to
  the user turn when `no_think=True` (with a unit test). With that fix,
  grammar-off schema-valid rose to 58.3%; with grammar on, GBNF already blocks
  `<think>`, and the marker is consistently applied to user turns too.
- **`rule_first` hybrid stays safe but does not meet accuracy gates.** It calls
  the LLM on only 18.1% of cases (the rule-parser `clarify` rows). It rescued
  3 of 5 `llm_rescue` cases for both models (rule baseline 0/5),
  including `set_preference` values and `"top off"` fuel. But Qwen2.5's
  `rule_first` op accuracy fell below the rule baseline (88.2% vs 90.6%)
  because the LLM turned several `clarify`/injection/unknown-op rows into
  wrong non-clarify actions (`find_sequence`, `remove_stop`,
  `set_preference`). Qwen3 was more conservative on `clarify` rows (op 90.6%,
  equal to rule baseline). Qwen3 `rule_first` p50 1.13 s / p95 1.79 s and
  Qwen2.5 p50 1.32 s / p95 4.01 s (LLM-invoked rows only).
- **Negation (fixed after the bench, 2026-12-23).** Negation-tag accuracy was
  0–25% across every bench run: the rule parser silently set
  `require_restroom=True` for "no restroom needed" and
  `require_vegetarian=True` for "not vegetarian", and turned some negated
  requests into `find_sequence`. Because `rule_first` only consulted the LLM
  when the rule parser returned `clarify`, these silent misses (12–13 per
  suite) never reached the LLM, and the tiny models themselves also failed
  these rows when called. `parser.py` now detects negated spans (no/not/
  don't/don't want forms), suppresses the negated category/requirement,
  handles "don't take us more than N minutes off", "at least N other food
  options", and generic "<category> before <category>" reordering. Re-run
  rule baseline (127 cases): schema 100%, op 92.1%, category 97.3%, field
  91.7%, silent_miss 4 (was 13), negation-tag 8/8. The Qwen bench reports
  above are unchanged (they predate this fix; `rule_first` would now call the
  LLM on fewer rows).

Reports saved (gitignored): `docs/results/parser_bench_rule_all.json`,
`parser_bench_qwen25_{llm_only_grammar,llm_only_nogrammar,llm_first_grammar,rule_first_grammar}.json`,
`parser_bench_qwen3_{llm_only_grammar,llm_only_nogrammar,llm_first_grammar,rule_first_grammar}.json`.

### 8d. Capacity probe: Qwen2.5-1.5B-Instruct Q4_K_M (2026-12-23)

Question: does more model capacity fix the failures the 0.5B/0.6B models showed?
Same 127 cases, same GBNF grammar, same `llama-server` b13665 (4 threads,
ctx 1024), `qwen2.5-1.5b-instruct-q4_k_m.gguf` (1,117 MB, sha256
`6a1a2eb6...e9407e`, official `Qwen/Qwen2.5-1.5B-Instruct-GGUF`, Apache-2.0).
Peak RSS ~1.87 GB (vs ~646 MB for 0.5B).

| Run | Schema-valid | op acc | cat acc | field acc | LLM calls | fb% | silent miss | p50 ms | p95 ms | tok p95 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| rule baseline (post-negation fix) | 100% | 92.1% | 97.3% | 91.7% | 0% | 0% | 4 | – | – | – |
| 1.5B `llm_only` GBNF | 78.0% | 69.3% | 52.7% | 27.8% | 100% | 0% | 0 | 2239 | 6921 | 51 |
| 1.5B `llm_only` no GBNF | 59.8% | 55.1% | 39.2% | 27.8% | 100% | 0% | 0 | 2005 | 6246 | 56 |
| 1.5B `llm_first` GBNF | 78.0% | 86.6% | 78.4% | 38.9% | 100% | 22.1% | 0 | 1951 | 5243 | 51 |
| 1.5B `rule_first` GBNF | 97.6% | 92.1% | 100% | 94.4% | 18.1% | 2.4% | 4 | 1803 | 3748 | 39 |

Simulator checks: `llm_only`, `llm_first`, `rule_first` all `ok=True`, 126 turns,
0 violations. Forbidden fields accepted: 0 (grammar-off emitted 1 raw forbidden
field, rejected by the validator). Throughput ~9–13 tok/s (vs ~16–19 tok/s for
0.5B).

**Verdict against the gates:** still FAIL `llm_only` (schema 78% vs >=98%,
op 69% vs >=92%, cat 53% vs >=93%) and FAIL `rule_first` op (92.1% vs >=95%,
equal to the rule baseline). Pass: tokens p95, 0 simulator violations, 0
forbidden-field accepts, fallback overall 2.4% (3/23 = 13.0% of LLM calls).
Latency p50 1.80 s / p95 3.75 s in `rule_first` (LLM-invoked rows) — p95
above the 2 s target, p50 borderline; 1.5B is roughly 2x slower and ~3x the
RAM of 0.5B.

**What improved vs 0.5B (capacity does help, but with diminishing returns):**
`llm_only` op 45.7% -> 69.3%, cat 28.4% -> 52.7%; `llm_first` op 63.8% -> 86.6%,
cat 58.1% -> 78.4%; negation-tag accuracy in `llm_only` 0–12.5% -> 62.5%;
`llm_first` fallback 28.3% -> 22.1% (Qwen3 comparison). `rule_first` now matches
the rule baseline on op (92.1%) and improves category (97.3% -> 100%) and
fields (91.7% -> 94.4%); it still rescues 3/5 `llm_rescue` cases and still
turns several clarify/injection rows into wrong actions
(`adv_unknown_op`, `adv_unknown_op2`, `adv_unknown_cat`,
`adv_ambiguous_break`, `b_clar_03`), which cancels its gains on op accuracy.

**Remaining failure modes at 1.5B (mostly fixable, not "model is dumb"):**
- 22 of the 28 `llm_only` schema failures are the model filling unmentioned
  numeric slots with `0` (`lookahead_min: 0`, `stop_duration_min: 0`,
  `default_max_detour_min: 0`) instead of omitting them — the validator
  correctly rejects `0` as out of range. Forgiving just those placeholders
  would raise schema-valid to 82.7%, still far below 98%. Follow-up: allow the
  grammar to emit `null`/omit for unmentioned optional numbers.
- Category strictness: many misses are `restaurant` (allowed category) where
  the suite expects `food` (the app expands `food` to restaurant/fast_food/
  cafe). Lenient category scoring (food ~ restaurant ~ fast_food ~ cafe) gives
  78.7% `llm_only` / 93.7% `llm_first` — still below 93% for `llm_only`.
- Real semantic misses remain: dropped `max_detour_min` / `arrive_by_min`,
  empty `precedences` on reorder requests, missing `prefer_staffed` /
  `prefer_vegetarian` / `min_alternatives`, and wrong `preferences` keys.

**Capacity decision (A/B/C):**
- **B — strip down guardrails: NO.** Even 1.5B fails schema/op/category gates
  in `llm_only` and introduces wrong actions on clarify/injection rows; the
  validator, grammar, rule fallback, and planner gate stay mandatory.
- **C — major architecture rethink: NO.** Safety invariants held (0 simulator
  violations, 0 forbidden fields accepted) and the failures are concentrated
  in schema-placeholder behavior and missing fields — addressable with
  grammar/slot fixes and targeted rule fallback.
- **A — continue current architecture with more safety/guards: YES.** Keep
  `rule_first` with the rule parser as the default gate. 1.5B is a meaningful
  step up from 0.5B in understanding (especially negation and op selection)
  but not a drop-in replacement, and it costs ~1.9 GB RAM / 2–7 s per call on
  laptop CPU. Next levers: grammar `null` slots for unmentioned numbers,
  category normalization in the scorer/app, LoRA fine-tuning of a small model
  (0.5B/0.6B) on synthetic utterance -> Query pairs, and only pursue larger
  models if they can stay inside the phone latency/RAM budget.

Raw reports (gitignored): `docs/results/parser_bench_qwen25_1.5b_{llm_only_grammar,llm_only_nogrammar,llm_first_grammar,rule_first_grammar}.json`.

**Milestone B decision:** do not ship either ungated Qwen model as the parser
gate; keep the deterministic rule parser as the default safety gate. Next
candidates are FunctionGemma 270M (pending user HF licence acceptance) on the
same suites, and/or LoRA fine-tuning on synthetic utterance -> `Query` pairs;
additional deterministic invariants (e.g. op-specific grammar subsets requiring
`steps` only for `find_sequence`, defaulting invalid lookaheads instead of
rejecting the whole row, and rule-parser negation handling) are clear
follow-ups. Per the milestone stop condition, Vosk/Piper voice work and
fine-tuning were not started.

## Caveats

- Benchmark latency varies a few hundred ms between runs due to Valhalla
  matrix/route call mix; p50/p95 above are from the saved JSON.
- The `staffed` preference is effectively a no-op in this corridor because OSM
  has zero staffing tags; the note surfaces this rather than guessing.
- Overture bbox cache (~17 MB parquet) is under `~/.cache/roadtrip/`, not in the
  repository.
- Reviews/menus and Phase 2 voice (Vosk/Piper) and fine-tuning were not
  started; Phase 2 Milestone B (tiny-LLM parser benchmark) is complete (§8).
