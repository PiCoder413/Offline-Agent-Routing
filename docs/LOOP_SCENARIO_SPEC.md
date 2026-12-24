# Track D — multi-turn loop scenario test bed (handoff spec)

Status: ready for a parallel chat, **but** expected loop semantics are still a
draft. Read `AGENTS.md`, `docs/LOOP_ARCHITECTURE.md` (draft decisions, loop
state machine, trip notebook, caps), `src/roadtrip/simulator.py`,
`tests/test_simulator.py`, `tests/test_integration.py`,
`src/roadtrip/models.py` (`Query`, `PlanResult`, `Itinerary`, `Stop`).

## Goal

Design and validate the **multi-turn evaluation bed** for Milestone C before
the loop is implemented. Single-utterance parser tests already cover the
large text suite (another chat owns it). This bed tests the *host loop*
behavior: clarifications, follow-ups, cancellation, persistence, bundles,
coverage honesty, and safety invariants across turns.

Do NOT implement the loop. Deliver scenario data + validation/runner that reuses
the existing `DriveSimulator` where possible, and cleanly marks
loop-dependent expectations for when Milestone C lands.

## Scenario coverage (target 30–40 scenarios)

1. **Clarify round-trips**: ambiguous request -> templated clarify slot ->
   user answer resolves -> plan applies (e.g. "somewhere to eat nearby" ->
   "highway stops are fine" -> find_stop food with max_detour).
2. **Dependent follow-ups**: after a plan with two alternatives, "take the
   cheaper one" / "the second one" refers to last-plan summary in the trip
   notebook.
3. **Bundles**: `find_sequence` ("gas and lunch and a restroom"), mixed-action
   sentence (queue semantics: verify all, summarize, then apply), failure in
   one step reported clearly.
4. **Cancel / skip / remove**: "never mind", "skip next stop", removing
   previously planned stops; non-applied plans must never mutate state.
5. **Preference persistence**: "remember max 8 min detour" then later plan
   respects it; preference updates without changing itinerary.
6. **Drive-past invalidation**: plan a stop, drive past it, next planning turn
   doesn't select passed stop; out-of-coverage turn returns honest
   `out_of_coverage`.
7. **Safety/adversarial**: injection during conversation, forbidden fields
   attempted, nonsense/empty, max retries/clarification cap behavior.
8. **Timeout/fallback** (loop-dependent): mark as `requires_loop` until caps
   exist.

Use the corridor route pack / fake router as other tests do; keep scenarios
deterministic (no real clock, seeded positions). Note that `DriveSimulator`
currently calls the rule parser for string turns; loop-dependent behaviour
(clarify slot answers, templated replies) does not exist yet — represent those
expectations in the scenario file and skip them in the runner with a clear
"requires Milestone C loop" reason.

## Deliverables / owned files (only these may be modified/created)

- `data/loop_scenarios.json` — scenarios with schema:
  `{id, title, tags, prefs, origin?, destination?, depart?, steps:[{say|drive_km|drive_to_km|drive_past_next_stop|delay_min|switch_store}], expect:{...}, requires_loop: bool, note}`
  Expectations should be observable outcomes (e.g. `applied`, `pending_stop_count`,
  `op`, `category`, `prefs`, `clarify_slot`, `spoken_template`, `no_mutation`),
  not internal implementation details.
- `scripts/10_loop_scenarios.py` (new) — validates the JSON and runs the
  runnable-now subset through `DriveSimulator`; skips `requires_loop` ones with
  counts; emits JSON summary to `docs/results/loop_scenarios_report.json`.
- `tests/test_loop_scenarios.py` (new) — schema test + fake-router execution of
  runnable scenarios asserting simulator invariants (0 violations), plus
  assertion that skipped scenarios are explicitly marked.
- `docs/LOOP_SCENARIO_NOTES.md` (new) — coverage table, assumptions tied to
  `docs/LOOP_ARCHITECTURE.md` decisions 1–8, what each scenario will prove once
  the loop exists.
- `src/roadtrip/simulator.py` — **only if strictly required** for scenario
  schema extension; keep existing API/tests backward compatible and say why in
  notes.

Do **not** touch: `src/roadtrip/parser.py`, `planner.py`, `parser_llm.py`,
`tool_schema.py`, `voice.py`, `scripts/06_*`, `scripts/07_*`, `scripts/08_*`,
`scripts/09_*`, `data/parser_*`, `docs/LOOP_ARCHITECTURE.md`,
`docs/EXPERIMENTS.md`, `AGENTS.md`, `README.md`, or tests owned by other
tracks. Do NOT run `git add`/`git commit`/`git push`; another chat is working
in the same tree.

## Environment notes

- WSL Python: `wsl bash -lc "cd /mnt/c/Users/bhara/OneDrive/Desktop/Offline-Agent-Routing && .venv/bin/python -m pytest"`.
- `tests/fakes.py::StraightLineRouter` + in-memory store for offline tests;
  route-pack integration tests auto-skip if prepared data is absent.
- Existing 229 tests must still pass.
