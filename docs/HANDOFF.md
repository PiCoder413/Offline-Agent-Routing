# Master Project Handoff — Offline-Agent-Routing

Last updated: 2026-12-24
Repo: `https://github.com/PiCoder413/Offline-Agent-Routing.git` (branch `main`)
Last pushed commit: `a0b5057` (`Fix typos in track specs`)
Test status: **645 passed** (`pytest -q`, 17 test files; 12 integration tests auto-skip if `data/prepared/` is absent)

> **CRITICAL MIGRATION WARNING — UNCOMMITTED WORK**
> The working tree currently holds **uncommitted** work from **Parallel Tracks A–J** (8 modified files + 25 untracked files/dirs). Only commits through `a0b5057` are pushed to `origin/main`. Before switching machines/platforms, either commit and push this work (track-by-track or snapshot branch) or transfer the full working tree. See [§2 Git State](#2-git-state--uncommitted-work).
>
> **CRITICAL MIGRATION WARNING — GITIGNORED LOCAL ARTIFACTS**
> Prepared routing data (`data/prepared/`, ~27 MB), benchmark reports (`docs/results/`, ~3.7 MB), staged Android assets (`android/app/src/main/assets/{pois.sqlite,routepack_i5.sqlite,query.gbnf}`), and `~/.cache/roadtrip/` (~3.5 GB total: OSM extracts, Overture parquet, llama-server binary, 3 GGUF models, Vosk/Piper voice assets) are **not in Git**. See [§3 External Artifacts](#3-external-and-gitignored-artifacts).

---

## 1. What This Project Is & Permanent Invariants

An **offline-first road-trip assistant proof of concept** on California **I-5 (Santa Nella / CA-152 → Tejon Pass / Lebec, 322.2 km / 172 min)**.

**Permanent architectural invariants (do not break):**
1. **Deterministic zero-LLM core is the permanent safety gate:** `utterance → (optional STT normalize) → rule parser (or validated LLM Query proposal) → route-aware POI retrieval → exact marginal detour via Valhalla matrix → hard/soft constraints → full re-route verification`.
2. **LLM role is strictly bounded:** emits structured `Query` JSON or `clarify` only — never free-form replies, never tool-chaining, never ETAs/detours/dietary claims. Temperature is fixed at `DEFAULT_TEMPERATURE = 0.0`. No calibrated confidence meter.
3. **Rule parser stays the default gate:** `rule_first` calls the LLM only when the rule parser returns `clarify`.
4. **Templated replies only:** spoken/text replies come deterministically from `PlanResult` + `TripNotebook` (`src/roadtrip/replies.py`), never from model text.
5. **Licensing & provenance:** OSM/ODbL only in runtime `pois.sqlite`; **never** Google data. Route packs preserve per-source provenance and confidence (`verified` / `reported` / `likely` / `unknown`); Overture and OSM remain separate sources. Hard `require_vegetarian` accepts `verified` only (`vegetarian_likely_unverified` for likely-only). Soft `prefer_vegetarian` may surface `likely` places explicitly labelled unverified.
6. **Coverage honesty:** route packs carry polyline + `buffer_km` (+ `coverage_tolerance_km`, default 1.0 km). Requests outside coverage return `infeasible_reason="out_of_coverage"` (distinct from `no_candidates`) with an actionable message to download an expanded pack while online.
7. **Large artifacts stay outside Git:** `~/.cache/roadtrip/`, `data/prepared/`, `docs/results/`, and `android/app/src/main/assets/{*.sqlite,*.gguf,query.gbnf,model-en-us/,models/}`.

---

## 2. Git State & Uncommitted Work

- **Branch / remote:** `main` tracking `origin/main` (`https://github.com/PiCoder413/Offline-Agent-Routing.git`).
- **Recent pushed history:**
  - `d184a0b` Import offline road-trip routing POC from archive
  - `2978eb0` Add route packs, multi-pack registry, drive simulator, and entity resolution
  - `6537d37` Add Phase 2 Milestone B: tiny-LLM parser contract, benchmark harness, and eval suites
  - `d3c48cf` Document architecture decisions, experiment results, and Phase 2 plan
  - `31503f7` Handle negation, detour phrasing, alternatives and reorder precedence in rule parser
  - `82cb4cc` Add Qwen2.5-1.5B capacity probe results and update docs
  - `708a318` Add draft voice/LLM loop architecture design
  - `2579be1` Add spec for large parser evaluation dataset handoff
  - `dcda3bb` Add handoff specs for grammar hardening, voice feasibility, and loop scenario tracks
  - `a0b5057` Fix typos in track specs *(HEAD on origin/main)*

- **Uncommitted changes currently in working tree (Tracks A–J):**
  - **Modified (8):**
    - `scripts/06_parser_bench.py` (Track A suite wiring)
    - `src/roadtrip/parser.py` (Track E breadth + Track J `normalize_transcript` call)
    - `src/roadtrip/parser_bench.py` (Track A/G scoring & steps)
    - `src/roadtrip/parser_llm.py` (Track B hardening + Track G blank guard & `check_rule_first_grounding`)
    - `src/roadtrip/tool_schema.py` (Track B hardening + Track G `query_gbnf(op=...)` & compactness)
    - `tests/test_parser.py` (Track E tests; 233 tests total)
    - `tests/test_parser_suites.py` (Track A/B/G suite tests; 9 tests)
    - `tests/test_phase2_voice_llm.py` (Track B/G tests; 23 tests)
  - **Untracked (new files from Tracks A–J + this file):**
    - Track A (dataset): `data/parser_suite_large_dev.json`, `data/parser_suite_large_heldout.json`, `docs/EVAL_DATASET_NOTES.md`
    - Track B (grammar hardening): `docs/GRAMMAR_HARDENING_NOTES.md`
    - Track C (voice feasibility): `scripts/09_voice_bench.py`, `tests/test_voice_bench.py`, `docs/VOICE_FEASIBILITY.md`
    - Track D (loop scenarios): `data/loop_scenarios.json`, `scripts/10_loop_scenarios.py`, `tests/test_loop_scenarios.py`, `docs/LOOP_SCENARIO_NOTES.md`
    - Track E (rule parser breadth): `docs/RULE_PARSER_NOTES.md`
    - Track F (loop runtime): `src/roadtrip/loop.py`, `src/roadtrip/replies.py`, `tests/test_loop_runtime.py`, `docs/LOOP_RUNTIME_NOTES.md`
    - Track G (hybrid policy + bench): `docs/HYBRID_POLICY_NOTES.md`
    - Track H (synthetic dataset): `scripts/11_synth_dataset.py`, `tests/test_synth_dataset.py`, `docs/SYNTH_DATA_NOTES.md`
    - Track I (mobile packaging spike): `docs/MOBILE_PACKAGING_PLAN.md`, `android/` (20 source/config files tracked; SQLite/GBNF assets ignored by `android/.gitignore`)
    - Track J (STT normalizer): `src/roadtrip/stt_normalize.py`, `tests/test_stt_normalize.py`, `docs/STT_NORMALIZE_NOTES.md`
    - Handoff index: `docs/HANDOFF.md` (this file)

- **Shared docs intentionally NOT modified by Tracks A–J:** `AGENTS.md`, `README.md`, `docs/DECISIONS.md`, `docs/EXPERIMENTS.md`, `docs/LOOP_ARCHITECTURE.md`, `docs/PHASE2_PLAN.md`, `docs/*_SPEC.md`, `src/roadtrip/planner.py`, `src/roadtrip/simulator.py`, `src/roadtrip/voice.py`, `data/scenarios.json`, `data/parser_breadth.json`, `data/parser_adversarial.json`, `data/model_manifest.json`.
  - Note: `AGENTS.md`, `README.md`, and `docs/EXPERIMENTS.md` still reflect pre-E–J counts (e.g. `AGENTS.md` says 229 tests; `README.md` says 200 tests). Treat `docs/HANDOFF.md` and the per-track `*_NOTES.md` files as current truth until those are updated.

---

## 3. External and Gitignored Artifacts

### In repo directory (gitignored)
- `data/prepared/` (~27 MB):
  - `corridor.osm.pbf` (25 MB), `corridor_polygon.geojson` (4.9 KB)
  - `pois.sqlite` (452 KB — 1,137 OSM POIs, 145 exits, 612 linked within 2 km)
  - `routepack_i5.sqlite` (1.5 MB — pack id `i5-santa-nella-to-tejon-pass`, 831 places, 104 exits, 447 OSM + 562 Overture source records, 178 fused, 384 Overture-only, 2,347 attributes, 97 verified hours, 5 verified veg, 1 likely-only)
  - `routepacks_index.json` (1.1 KB — registry manifest; fresh, expires 2027-03-23)
  - `valhalla/` (65 tiles, 21.5 MB), `valhalla.json`, `valhalla.build.log`, `valhalla_build_report.json`, `poi_db_report.json`
- `docs/results/` (~3.7 MB, 39 JSON reports):
  - Core: `benchmark.json`, `benchmark_routepack.json`, `overture_coverage.json`, `routepack_report.json`, `stress_report.json`, `stress_report_base.json`, `stress_seed7.json`, `stress_seed99.json`
  - Voice & loop: `voice_bench.json`, `loop_scenarios_report.json`
  - Parser benches (Milestone B, Track B, Track E, Track G): `parser_bench_rule_*.json`, `parser_bench_qwen25_*.json`, `parser_bench_qwen25_1.5b_*.json`, `parser_bench_qwen3_*.json`, `parser_bench_*_e.json`, `parser_bench_*_g.json`
- `android/app/src/main/assets/` (gitignored via `android/.gitignore`): `pois.sqlite`, `routepack_i5.sqlite`, `query.gbnf`

### Outside repo (`~/.cache/roadtrip/` on WSL/Linux, ~3.5 GB)
- OSM & Overture source caches (~1.5 GB):
  - `california-latest.osm.pbf` (1.3 GB)
  - `corridor_bbox_preclip.osm.pbf` (158 MB)
  - `corridor.osm.pbf` (25 MB)
  - `overture_places_2026-12-16.0_i5-santa-nella-to-tejon-pass.parquet` (22 MB)
  - `overture_corridor_places.parquet` (17 MB)
- `bin/` (24 MB): `llama-server` symlink → `llama.cpp/llama-b13665/llama-server`
- `models/` (1.9 GB):
  - `qwen2.5-0.5b-instruct-q4_k_m.gguf` (469 MB) + `.meta.json`
  - `Qwen3-0.6B-Q4_K_M.gguf` (379 MB) + `.meta.json`
  - `qwen2.5-1.5b-instruct-q4_k_m.gguf` (1.1 GB) + `.meta.json`
  - *(Missing: `functiongemma-270m-it-q4_k_m.gguf` — gated on HF licence acceptance)*
- `voice/` (~195 MB):
  - `vosk-model-small-en-us-0.15/`
  - `en_US-lessac-medium.onnx` (61 MB) + `.json` *(⚠️ research-only licence caveat; see `docs/VOICE_FEASIBILITY.md`)*
  - `piper/`, `wav/`
- `synth/`: empty by default (generator outputs there on demand via `scripts/11_synth_dataset.py`)
- `logs/`: llama-server logs. No `llama-server` process is currently running.

---

## 4. Complete Repository Map (Where to Look)

### Start Here (highest-signal docs)
| File | Lines | Purpose |
|---|---:|---|
| `docs/HANDOFF.md` | — | **This master index** (migration status, map, roadmap, caveats) |
| `AGENTS.md` | 66 | Original project conventions, WSL command, gotchas *(pre-E–J test count)* |
| `docs/DECISIONS.md` | 273 | Core design decisions (routing, data, route packs, entity resolution, coverage) |
| `docs/EXPERIMENTS.md` | 526 | Measured experiments through Phase 2 Milestone B §8d *(needs E–J merge)* |
| `docs/PHASE2_PLAN.md` | 86 | Phase 2 roadmap, model shortlist, acceptance gates |
| `docs/LOOP_ARCHITECTURE.md` | 249 | Draft app-driven voice/LLM loop architecture (decisions 1–8) |

### Per-Track Deep-Dive Docs (Tracks A–J)
| Track | Notes file | Spec file | Key code/data |
|---|---|---|---|
| **A** Large eval dataset | `docs/EVAL_DATASET_NOTES.md` | `docs/EVAL_DATASET_SPEC.md` | `data/parser_suite_large_dev.json` (600), `data/parser_suite_large_heldout.json` (150), `scripts/06_parser_bench.py`, `src/roadtrip/parser_bench.py` |
| **B** Grammar hardening | `docs/GRAMMAR_HARDENING_NOTES.md` | `docs/GRAMMAR_HARDENING_SPEC.md` | `src/roadtrip/tool_schema.py`, `src/roadtrip/parser_llm.py` |
| **C** Voice feasibility | `docs/VOICE_FEASIBILITY.md` | `docs/VOICE_FEASIBILITY_SPEC.md` | `scripts/09_voice_bench.py`, `tests/test_voice_bench.py` |
| **D** Loop scenarios | `docs/LOOP_SCENARIO_NOTES.md` | `docs/LOOP_SCENARIO_SPEC.md` | `data/loop_scenarios.json` (40), `scripts/10_loop_scenarios.py`, `tests/test_loop_scenarios.py` |
| **E** Rule parser breadth | `docs/RULE_PARSER_NOTES.md` | — | `src/roadtrip/parser.py`, `tests/test_parser.py` |
| **F** Loop runtime core | `docs/LOOP_RUNTIME_NOTES.md` | — | `src/roadtrip/loop.py`, `src/roadtrip/replies.py`, `tests/test_loop_runtime.py` |
| **G** Hybrid policy + bench | `docs/HYBRID_POLICY_NOTES.md` | — | `src/roadtrip/parser_llm.py`, `src/roadtrip/tool_schema.py`, `tests/test_phase2_voice_llm.py` |
| **H** Synthetic dataset | `docs/SYNTH_DATA_NOTES.md` | — | `scripts/11_synth_dataset.py`, `tests/test_synth_dataset.py` |
| **I** Mobile packaging spike | `docs/MOBILE_PACKAGING_PLAN.md` | — | `android/` (20 source/config files, unbuilt skeleton) |
| **J** STT normalizer | `docs/STT_NORMALIZE_NOTES.md` | — | `src/roadtrip/stt_normalize.py`, `tests/test_stt_normalize.py` |

### Source Code (`src/roadtrip/` — 9,384 lines across 22 files)
| File | Lines | Responsibility |
|---|---:|---|
| `config.py` | 36 | Paths (`ROADTRIP_DATA`, `ROADTRIP_CACHE`) & defaults |
| `models.py` | 165 | Dataclasses: `Query`, `PlanResult`, `Itinerary`, `POI`, etc. |
| `geo.py` | 181 | Polyline projection, haversine, bbox helpers |
| `hours.py` | 185 | Conservative OSM `opening_hours` subset (`unknown` never treated closed) |
| `store.py` | 202 | SQLite + R*Tree POI store (`pois.sqlite`) |
| `routing.py` | 208 | `ValhallaRouter` (`pyvalhalla==3.9.3` in-process, sparse matrix fallback) |
| `routepack.py` | 1,104 | Per-route SQLite builder, confidence model, entity resolution, `RoutePackStore` |
| `registry.py` | 721 | `pack_info`, `RoutePackRegistry`, atomic `routepacks_index.json`, `MultiPackStore` |
| `planner.py` | 1,098 | `RoadTripPlanner` (retrieval, exact marginal detour, constraints, re-route verification, coverage gating) |
| `simulator.py` | 498 | `DriveSimulator` (multi-turn trip replay, invariant checks, deterministic `signature()`) |
| `stt_normalize.py` | 428 | 36 deterministic idempotent STT transcript cleanup rules (`normalize_transcript`, `list_rules`) |
| `parser.py` | 761 | Deterministic zero-LLM rule parser (calls `stt_normalize.normalize_transcript` first) |
| `tool_schema.py` | 532 | `Query` contract, validation, forbidden fields, `query_gbnf(op=...)` |
| `parser_llm.py` | 480 | `LLMQueryParser`, `HybridParseResult`, blank guard, `check_rule_first_grounding`, prompt builders |
| `parser_bench.py` | 319 | Scoring/eval harness core |
| `loop.py` | 1,138 | `ConversationLoop`, `TripNotebook`, `LoopTurn`, `BudgetedLLMBackend` (text-level Milestone C core) |
| `replies.py` | 297 | Deterministic reply template catalog (`TEMPLATE_IDS`, `render`) |
| `voice.py` | 296 | Thin `STTBackend`/`TTSBackend` protocols, `VoiceFrontEnd`, `format_spoken_response` |
| `bench.py` | 299 | 19-scenario planner benchmark harness |
| `cli.py` | 427 | CLI (`info`, `ask`, `demo`, `bench`, `packs list|refresh|covering`) |
| `__init__.py` / `__main__.py` | 9 | Package entry (`python -m roadtrip`) |

### Scripts (`scripts/` — 14 files)
- `00_setup.sh` — venv, Python deps, `osmium-tool`
- `01_fetch_and_extract_osm.sh` — Geofabrik CA extract → two-stage `corridor.osm.pbf`
- `build_corridor_polygon.py` — 0.20° buffer around OSM I-5 motorways
- `02_build_valhalla.py` — build Valhalla tiles (in-process wheel binary, no Docker)
- `03_build_poi_db.py` — build `pois.sqlite` (R*Tree + 2 km exit links)
- `04_overture_report.py` — DuckDB Overture Places coverage report (pinned `2026-12-16.0`)
- `04_build_routepack.py` — build per-route `routepack_i5.sqlite` (supports arbitrary `--origin/--dest` sub-routes)
- `05_stress_test.py` — deterministic stress/edge-case harness (seedable)
- `06_parser_bench.py` — parser/LLM evaluation harness (`rule`, `rule_first`, `llm_first`, `llm_only`)
- `07_setup_llm_env.py` — download `llama-server` & GGUFs from `data/model_manifest.json` (`--model-id` filter)
- `08_llama_server.sh` — launch `llama-server`
- `09_voice_bench.py` — Vosk/Piper feasibility benchmark
- `10_loop_scenarios.py` — 40-scenario conversation loop harness
- `11_synth_dataset.py` — deterministic JSONL synthetic training data generator (default `~/.cache/roadtrip/synth/`)

### Data (`data/` — 8 committed/tracked files)
- `corridor.json`, `model_manifest.json`, `scenarios.json` (19 planner scenarios)
- `parser_breadth.json` (84), `parser_adversarial.json` (24) — together with `scenarios.json` = 127-case suite
- `parser_suite_large_dev.json` (600, Track A), `parser_suite_large_heldout.json` (150, Track A — **never tune on heldout**)
- `loop_scenarios.json` (40, Track D)

### Android Spike Skeleton (`android/` — unbuilt)
- 20 source/config files: `MainActivity.kt`, `VoiceLoopController.kt`, `VoskStt.kt`, `TtsSpeaker.kt`, `AssetInstaller.kt`, `LlamaBridge.kt`, `PlannerBridge.kt`, `MetricsLogger.kt`, `llama_jni.cpp`, `CMakeLists.txt`, Gradle Kotlin DSL files, `tools/prepare_assets.py`, `android/README.md`, `android/.gitignore`.
- **Not built or run on device:** host has JDK 21 only (no Android SDK/NDK, Gradle, adb, emulator, CMake/Ninja).

### Tests (`tests/` — 645 passed, 5,941 lines across 17 files)
`test_entity_resolution.py` (7), `test_geo.py` (12), `test_hours.py` (22), `test_integration.py` (12), `test_loop_runtime.py` (34), `test_loop_scenarios.py` (8), `test_parser.py` (233), `test_parser_suites.py` (9), `test_phase2_voice_llm.py` (23), `test_planner_fake.py` (18), `test_registry.py` (9), `test_routepack.py` (7), `test_routepack_store.py` (17), `test_simulator.py` (9), `test_stt_normalize.py` (180), `test_synth_dataset.py` (34), `test_voice_bench.py` (11). Shared helper: `tests/fakes.py` (`StraightLineRouter`, in-memory `PoiStore`).

---

## 5. What Happened (Chronology & Verified Results)

1. **Core POC & Route Packs (committed through `d3c48cf`):**
   - Built I-5 corridor data pipeline (`corridor.osm.pbf` 25.6 MB, 65 Valhalla tiles / 21.5 MB, `pois.sqlite` 1,137 POIs / 145 exits).
   - Built `routepack_i5.sqlite` (831 places, 178 fused OSM+Overture, 384 Overture-only, confidence tags, coverage gate).
   - Built `RoutePackRegistry` / `MultiPackStore`, `DriveSimulator`, and 40-case stress harness (3 seeds = 120 cases, 0 hard violations, 0 coverage false positives).
   - 19-scenario benchmark: base store 19/19 (p50 289 ms, p95 490 ms); route pack 19/19 (p50 226 ms, p95 503 ms, mean detour 0.92 vs baseline 5.63 min).
2. **Phase 2 Milestone B (committed through `82cb4cc`):**
   - Built `tool_schema.py`, GBNF grammar, `parser_llm.py`, `parser_bench.py`.
   - Benchmarked Qwen2.5-0.5B, Qwen3-0.6B (`/no_think`), Qwen2.5-1.5B on 127 cases. Rule baseline fixed to 92.1% op / 97.3% cat / 91.7% field / 4 silent misses after negation/detour/reorder fix (`31503f7`). Verdict A: keep deterministic guardrails; tiny models fail `llm_only` gates.
3. **Parallel Tracks A–D (uncommitted in tree):**
   - **A:** 600 dev + 150 heldout evaluation suites + harness wiring (`docs/EVAL_DATASET_NOTES.md`).
   - **B:** Grammar/validator hardening (`llm_only` schema-valid 78% → 100%; `rule_first` dropped 92.1% → 89.0% because formerly invalid outputs on clarify rows became valid wrong ops).
   - **C:** Vosk/Piper feasibility (`docs/VOICE_FEASIBILITY.md`): WER 5.74% clean / 9.09% 10 dB / 11.96% 5 dB; recommends platform STT/TTS primary; Lessac voice is research-only licence.
   - **D:** 40 loop scenarios (`data/loop_scenarios.json`): 24 runnable pass, 16 `requires_loop`.
4. **Parallel Tracks E–J (uncommitted in tree):**
   - **E:** Rule parser breadth (`docs/RULE_PARSER_NOTES.md`) — dev 600: op **87.67% → 99.67%**, cat **94.18% → 99.72%**, field **56.93% → 99.25%**, silent misses **105 → 1**. Heldout 150 (run once, not tuned): op **90.67%**, cat **92.22%**, field **83.58%**, silent misses **12**. Wired `stt_normalize.normalize_transcript` into `parser.parse()`. Intentionally leaves 7 legacy phrasings returning `clarify` (`b_fuel_04`, `b_rr_07`, `b_pref_04`, `b_pref_06`, `lg_fuel_008`, `lg_pref_017`, `lg_pref_027`) so hybrid/LLM-rescue paths stay exercised.
   - **F:** Loop runtime (`src/roadtrip/loop.py`, `src/roadtrip/replies.py`, 34 tests incl. all 16 loop-dependent scenarios; `docs/LOOP_RUNTIME_NOTES.md`). App-driven one-form-per-turn, structured `TripNotebook` snapshot (no transcript history sent to model), templated replies, caps (1 retry, 3 clarify rounds, 2.0 s budget), all-or-nothing mixed-action queue verification.
   - **G:** Hybrid policy + large-dev model bench (`docs/HYBRID_POLICY_NOTES.md`): blank-utterance short-circuit, conservative lexical grounding guard (`check_rule_first_grounding`), prompt clarify examples, grammar `ws` tightening + 4-step decode cap. 127-case 1.5B `rule_first`: 100% schema, 97.6% op, 98.7% cat, 97.2% field, 6.3% fallback, 0 sim violations, 0 forbidden accepted. 127-case 1.5B `llm_only`/`llm_first`: 81.9% op, 66.2% cat. Large-dev 600: 0.5B `rule_first` 99.3% op (18.0% LLM calls, 14.5% fallback), 0.6B `rule_first` 98.7% op, 0.5B `llm_only` 40.7% op. Zero forbidden fields accepted and zero sim violations across all reports. *(See confounding caveat in §6!)*
   - **H:** Synthetic JSONL generator (`scripts/11_synth_dataset.py`, 34 tests, `docs/SYNTH_DATA_NOTES.md`): verified 1,200 rows, 1,200 unique ids/texts, 192 dupes skipped vs existing suites, manifest `validation: ok`, ~3 s runtime.
   - **I:** Android packaging plan + unbuilt `android/` skeleton (`docs/MOBILE_PACKAGING_PLAN.md`).
   - **J:** Standalone STT normalizer (`src/roadtrip/stt_normalize.py`, 36 rules, 180 tests, `docs/STT_NORMALIZE_NOTES.md`).

---

## 6. Known Issues, Caveats & Decisions Needed (Audit Findings)

Nothing in the codebase is broken (`645 passed`), but these items are open and intentionally untouched pending review:

1. **Stale doc line — `docs/STT_NORMALIZE_NOTES.md` (line 5):** says "**Not wired** into the parser, loop, or voice path yet", but Track E already wired `normalize_transcript` into `src/roadtrip/parser.py` (lines 17, 313).
2. **Stale doc count — `docs/LOOP_RUNTIME_NOTES.md`:** records "475 passed" (mid-flight snapshot before E/J landed). Actual is **645 passed**.
3. **Stale top-level docs:** `AGENTS.md` (229 tests), `README.md` (200 tests), and `docs/EXPERIMENTS.md` need updating to reflect Tracks A–J.
4. **Benchmark confounding (E vs G):** Track E modified `parser.py` concurrently while Track G ran benchmarks. G's headline `1.5B rule_first = 97.6% op` equals the *post-E* rule baseline (97.6%), not a pure +8.6 pt guard gain over the old 92.1% baseline. Real guard value shows in `llm_only`/`llm_first` gains (77.2% → 81.9% op) and 0 ungrounded accepts.
5. **Grammar numeric gaps (Track G follow-up):** `max_detour_min` grammar still allows `< 0.1` (e.g. `0.09`, `0.01` → validator rejects & falls back); `arrive_by_min` grammar allows `>= 1440` (rejected by validator).
6. **Grammar vs schema step-cap asymmetry (Track G):** decode-time GBNF `steps` cap was lowered from 6 to **4** for token compactness; validator/parser still accept up to **6**.
7. **Scenario-bed template contradiction (Track D vs F):** `data/loop_scenarios.json` has `"Find a gas station."` expecting `options_summary` in `followup_take_second_alternative` but `applied_stop` in `timeout_rule_first_fast_path`. Track F uses `applied_stop` and skips only that single template assertion in `tests/test_loop_runtime.py`. Decide which template is canonical and amend `data/loop_scenarios.json`.
8. **FunctionGemma 270M blocked:** awaiting HF licence acceptance (`queued_gated`). Either accept licence on Hugging Face or formally drop it in favor of Qwen.
9. **Android build blocked:** no Android SDK/NDK, Gradle, adb, emulator, or CMake/Ninja on the current host. No APK or Pixel test has been executed.
10. **Piper Lessac voice licence:** `en_US-lessac-medium.onnx` is research-only — do not ship commercially without swapping voices/using platform TTS.
11. **`docs/LOOP_ARCHITECTURE.md` decisions 1–8** are still formally draft; Track F implemented concrete defaults documented in `docs/LOOP_RUNTIME_NOTES.md`.

---

## 7. Short-Term Roadmap (Do First on New Platform)

1. **Preserve & commit current state:** fix stale notes (#1–#3 above), then commit Tracks A–J sequentially (A, B, C, D, E, F, G, H, I, J) and push to `origin/main` (keeping `data/prepared/`, `docs/results/`, models, and staged Android assets out of Git).
2. **Close small review decisions:**
   - Fix or defer the two GBNF numeric bounds (#5) and decide on `steps` cap 4 vs 6 (#6).
   - Resolve the `options_summary` vs `applied_stop` expectation conflict in `data/loop_scenarios.json` (#7).
   - Formally approve/revise `docs/LOOP_ARCHITECTURE.md` decisions 1–8.
   - Decide whether to accept HF licence for FunctionGemma 270M or drop it (#8).
3. **Wire voice + loop end-to-end (Milestone C completion):** connect `ConversationLoop` (`src/roadtrip/loop.py`) to `VoiceFrontEnd` (`src/roadtrip/voice.py`) using platform STT/TTS first (Vosk fallback), and confirm `stt_normalize` runs exactly once (no double normalization).
4. **Clean benchmark rerun:** with `parser.py` pinned/committed, re-run the 127-case and `large_dev` benches once for clean apples-to-apples tables in `docs/EXPERIMENTS.md`.

---

## 8. Long-Term Roadmap

1. **Milestone D — Offline LoRA fine-tuning (optional):**
   - Generate training data with `scripts/11_synth_dataset.py` (default `~/.cache/roadtrip/synth/`, seedable, validated, deduped against eval suites).
   - Fine-tune Qwen2.5-0.5B or Qwen3-0.6B on utterance → `Query` JSON (train only on synthetic/dev; keep `data/parser_suite_large_heldout.json` strictly untouched for final eval).
   - Export Q4_K_M GGUF and benchmark against the deterministic rule baseline + hybrid guard.
2. **Milestone E — Pixel / Android spike & field test:**
   - Install Android command-line tools, SDK/NDK, Gradle, adb on a build machine (exact steps in `docs/MOBILE_PACKAGING_PLAN.md` §7).
   - Copy/push `routepack_i5.sqlite` + `query.gbnf` + 0.5B GGUF; implement/verify the Kotlin deterministic planner port against host parity tests.
   - Measure cold/warm RAM (PSS), model load/TTFT, time-to-reply, STT/TTS latency, battery drain, thermal throttling, and airplane-mode behavior per `docs/MOBILE_PACKAGING_PLAN.md` §5.
3. **Multi-corridor / online-prep productization:**
   - Generalize route-pack builder (`scripts/04_build_routepack.py`) and `RoutePackRegistry` / `MultiPackStore` for arbitrary user routes beyond I-5.
   - Add pack refresh/expiration UX, offline voice pack selection (replacing research-only Lessac), and optional reviews/menus/opening-hours enrichment with strict provenance tags.
4. **Optional live-online hybrid mode** (only if product requires it): live traffic/closures overlay feeding the same deterministic verifier — never bypassing the safety gate.

---

## 9. Quick-Start & Verification on the New Platform

```bash
# Python environment (project was developed on WSL with Python >= 3.11)
bash scripts/00_setup.sh                                   # creates .venv, installs deps + osmium-tool

# Verify all offline tests (integration tests auto-skip if data/prepared/ is missing)
.venv/bin/python -m pytest -q                              # expect 645 passed (or 633 passed, 12 skipped without data)

# Rebuild prepared data ONLY if not copied over from the old machine
bash scripts/01_fetch_and_extract_osm.sh                   # ~1.3 GB CA extract -> corridor.osm.pbf
.venv/bin/python scripts/02_build_valhalla.py --force      # ~6 min on 7.6 GiB RAM (no Docker)
.venv/bin/python scripts/03_build_poi_db.py                # pois.sqlite
.venv/bin/python scripts/04_build_routepack.py             # routepack_i5.sqlite (optional duckdb for Overture)
.venv/bin/python -m roadtrip packs refresh --dir data/prepared

# Optional LLM bench tooling (no downloads needed if ~/.cache/roadtrip/ was copied)
.venv/bin/python scripts/07_setup_llm_env.py               # fetches llama-server + GGUFs from manifest

# Smoke tests
.venv/bin/python -m roadtrip info
.venv/bin/python -m roadtrip info --pack data/prepared/routepack_i5.sqlite
.venv/bin/python -m roadtrip demo
.venv/bin/python scripts/11_synth_dataset.py --count 200 --out /tmp/synth_smoke.jsonl
```

### Gotchas worth remembering immediately
- **WSL quoting:** nested quotes from PowerShell into `wsl bash -lc "..."` break easily; prefer writing short Python scripts to a temp file or running directly in bash/WSL.
- **Valhalla stderr:** `pyvalhalla` logs to stderr even on success (`2>/dev/null` when capturing stdout).
- **Valhalla 3.9.3 matrix quirk:** 1×1 and 2×2 matrices across the full ~322 km corridor return `null` past ~310 km (`ValhallaRouter.matrix` auto-falls back to single-pair `route()`).
- **Opening hours:** conservative subset; unparseable specs return `"unknown"`, never closed.
- **Heldout discipline:** never tune parser, prompts, or LoRA data on `data/parser_suite_large_heldout.json`.
- **Legacy rule-parser clarify rows:** 7 phrasings are intentionally left as `clarify` by `parser.py` so LLM-rescue tests stay valid (listed in `docs/RULE_PARSER_NOTES.md`).
- **OOM note:** building corridor OSM extraction in one shot OOM-killed a 3.2 GB VM; ~7.6 GiB RAM worked cleanly with the two-stage clip.
- **Android port:** `android/tools/prepare_assets.py` stages local assets; `android/.gitignore` keeps binaries out of Git.
