# Loop runtime notes (Milestone C)

Status: implemented text-level conversation-loop core for
`docs/LOOP_ARCHITECTURE.md`. No audio hardware, STT, TTS or model chaining is
wired here. This module is the app-owned state machine that sits between an
utterance and the existing deterministic planner/verifier.

Owned files:

- `src/roadtrip/loop.py` — state machine, notebook, snapshot, parser gate.
- `src/roadtrip/replies.py` — deterministic reply template catalog.
- `tests/test_loop_runtime.py` — loop tests (16 loop-dependent scenarios from
  `data/loop_scenarios.json` plus targeted safety/caps/queue/template tests).
- `docs/LOOP_RUNTIME_NOTES.md` — this file.

The scenario bed (`data/loop_scenarios.json`, `scripts/10_loop_scenarios.py`),
`docs/LOOP_ARCHITECTURE.md`, `docs/LOOP_SCENARIO_NOTES.md`, the parser, planner,
simulator, `tool_schema`, `voice.py` and shared docs were not modified.

## State-machine API

```python
loop = ConversationLoop(
    simulator: DriveSimulator,
    *,
    llm_parser: LLMQueryParser | None = None,
    call_budget_s: float = 2.0,
    max_retries: int = 1,
    max_clarify_rounds: int = 3,
    rule_first: bool = True,
)
turn = loop.handle_turn(utterance: str) -> LoopTurn
```

`ConversationLoop` owns a `TripNotebook`, a `_LoopParserEngine` and the
`DriveSimulator`. Only the planner (through `DriveSimulator.turn` and a
temporary targeted planner for alternatives) mutates the itinerary or prefs.
`handle_turn` is synchronous and returns a `LoopTurn`.

Turn order in `handle_turn`:

1. Sync notebook from simulator (preferences + pending stops); record names
   that disappeared because the simulator drove past them.
2. Empty/whitespace utterance -> `repeat_request`, no parse, no model call, no
   mutation, 0 retries.
3. Cancel phrase (`never mind`, `forget it/that`, `cancel [that/it]`, `stop`,
   optionally prefixed `actually`) -> clear pending clarify slot and clarify
   counter, speak `cancelled`, no mutation.
4. Pending clarification slot -> resolve/re-ask (see below).
5. Alternative follow-up pointing at `notebook.last_plan.alternatives` ->
   targeted re-verify and apply (see below).
6. Mixed-action bundle (preference clause + stop clause) -> verify-then-apply
   queue (see below).
7. Parse the utterance (rule-first by default).
   - Narrow pre-planner slot check: `find_stop`, explicit category, no explicit
     `max_detour_min`, and vague proximity wording (`nearby`, `near here`,
     `close by`, `around here`, `not far`, ...) -> ask `clarify_detour`
     (`slot="detour_max"`).
   - Parse returned `clarify` -> ask `clarify_category` (`slot="category"`).
8. Otherwise clear pending state and execute the `Query` via
   `sim.turn(query)`; sync notebook, record plan summary, choose a template.

### `LoopTurn` fields

- `utterance`, `query`, `plan` (`PlanResult`), `applied: bool`
- `template_id`, `spoken_text` (always a non-empty deterministic template)
- `clarify_slot: str | None`
- `source`: `"rule"`, `"llm"`, `"rule_fallback"`, `"rule_error"` (unused
  sentinel), `"loop"`, `"loop_alternative"`, `"loop_queue"`
- `fallback_used`, `retry_count`, `forbidden_fields_rejected`,
  `validation_errors`, `model_calls`, `max_model_call_seconds`
  (`= call_budget_s`), `max_call_ms`, `max_clarification_rounds`
- `queue_results: list[PlanResult]`, `dropped_passed: list[str]`

### `TripNotebook`

Durable structured memory kept by the app, updated from the planner/simulator,
never by the model:

- `preferences` — exact structured copy of planner prefs
  (`default_max_detour_min`, `no_backtrack`, `stop_every_min`,
  `prefer_cluster`, plus `extra`).
- `pending_stops` — structured list (`name`, `role`, `poi_id`, `lat`, `lon`,
  `duration_min`).
- `last_plan: PlanSummary | None` — op/ok, selected and alternative
  `OptionSummary` entries (id, name, category, role, detour, exit, arrival,
  flags) and message.
- `pending_clarify: PendingClarify | None` — `slot` (`"detour_max"` or
  `"category"`), copy of the original `Query`, template id, rounds.
- `clarify_rounds` — current request-chain clarification count.
- `last_dropped_passed` — names dropped after drive-past on the latest turn.
- `transcript_log` — local-only debug log of turn metadata; capped at
  `MAX_TRANSCRIPT_ENTRIES = 200`; **never** included in the model snapshot.

### `ParseOutcome`

Returned by `_LoopParserEngine.parse`: `query`, `source`
(`"rule"`/`"llm"`/`"rule_fallback"`), `used_fallback`, `retry_count`,
`forbidden_fields_rejected`, `validation_errors`, `model_calls`, `max_call_ms`.

### `BudgetedLLMBackend`

Wraps any `LLMBackend` with a per-call wall-clock budget (default 2.0 s). The
inner backend runs in a daemon worker thread; the loop joins for `budget_s`.
If the worker is still alive, a synthetic `LLMOutput(text="", error="timeout")`
is returned and the late result is discarded (the worker thread is not killed
and may finish in the background). Non-timeout exceptions become
`LLMOutput(error=str(exc))`. If the inner call returns normally, `latency_ms`
is overwritten with measured wall time.

## Parsing, retry and fallback policy

- Default is **rule-first**: `parser.parse()` (the deterministic rule parser)
  runs first. If it returns anything other than `clarify`, the model is not
  called at all (`model_calls = 0`, `retry_count = 0`,
  `fallback_used = False`). This is the fast path for
  `timeout_rule_first_fast_path`.
- If the rule parser returns `clarify` and an `LLMQueryParser` was supplied,
  the loop builds a fresh fixed-section snapshot and asks the model for one
  `Query` JSON form. The model's `LLMQueryParser` is wrapped in the budgeted
  backend (`mode="llm_only"`, preserving grammar/max_tokens/no_think settings).
- Retry: default `max_retries = 1`, i.e. up to **2 model calls per turn**. On
  rejection the next prompt includes a bounded list of validation errors
  (`"Your previous reply was rejected: ..."`).
- Forbidden fields: the parser/validator rejects fields in
  `tool_schema.FORBIDDEN_MODEL_FIELDS` (`detour_min`, `eta`, `apply`, ...).
  `ParseOutcome.forbidden_fields_rejected` becomes true when a validation error
  starts with `forbidden_field:`. A forbidden-field rejection consumes the one
  retry; if the retry also fails, the loop falls back.
- Fallback: after the final rejection (or model timeout/error) the loop falls
  back to the rule parser result with `source="rule_fallback"`,
  `used_fallback=True`, `retry_count=1` (if a retry happened), and speaks
  `fallback_rule_result`. The fallback query is still executed through the
  planner; if the rule parser returns `clarify`, the loop asks
  `clarify_category` on the fallback path (with fallback metadata attached).
- Time budget: `call_budget_s` (default 2.0 s) applies **per model attempt**,
  not to the total retry pair. A timeout counts as a rejected form and uses the
  retry/fallback path.
- `rule_first=False` exists only to exercise model-path scenarios that assume
  a model call on rule-parseable text (`safety_forbidden_fields_loop`,
  `timeout_model_call_falls_back`, `timeout_retry_once_then_fallback`). It
  conflicts with decision 4 and is not the default.
- Model output text is never echoed into a reply. Only validated `Query` fields
  reach the planner, and replies are rendered from `PlanResult`/notebook.

## Clarification slot semantics and caps

- Slots: `detour_max` (template `clarify_detour`) and `category`
  (template `clarify_category`).
- Asking increments `clarify_rounds`; re-asks (unparseable answer or forbidden
  answer) also increment it. The cap is checked before incrementing: once 3
  rounds have been asked, the next unclear/forbidden answer clears the pending
  slot and returns `clarify_limit` with `max_clarification_rounds=3`.
- `clarify_limit` / resolved answers / cancel / executing a new query reset the
  slot and counter (`clear_pending`). `clarify_rounds` is therefore per request
  chain, not per trip.
- `detour_max` answers are parsed deterministically:
  `N minutes/mins`, `max/under/within/less than/at most/about N`, rule-parser
  detour parsing, `close/quick/minimal/right off` -> 2.0 min, `short/a few
  minutes` -> 5.0 min, `highway/(highway) stops only/no detour/fine/ok` ->
  current default preference; range 0.1–60.0 min. Unrecognised answers re-ask.
- `category` answers are parsed with the normal rule parser (model-assisted if
  rule-first skips and a model exists). The resolved query is merged with the
  pending original's numeric/hard fields (`max_detour_min`,
  `lookahead_min`, `arrive_by_min`, `require_restroom`, `require_vegetarian`,
  `prefer_vegetarian`, `prefer_staffed`) when the answer query left them
  unset; other flags are not merged.
- Forbidden-field tokens in an answer to a pending slot (detected from the raw
  utterance via `FORBIDDEN_MODEL_FIELDS`) are rejected before parsing:
  `forbidden_fields_rejected=True`, slot stays pending, template re-asked,
  no mutation, round counter increments.
- Cancel clears the pending slot and resets the counter; it never mutates the
  itinerary.

## Alternative follow-ups

- Detection is deterministic and only active when `notebook.last_plan` has
  alternatives: `cheaper/cheapest/less expensive/lowest detour/smallest detour`
  -> cheapest by detour (tie by index); `the other one/option`, `second
  option/one`, `alternative`, `option 2`, or `take/use/pick/choose/go with ...
  one/option` combined with `cheaper/other/alternative/second/different/from
  before` -> next alternative in index order.
- If any of the last plan's selected POIs is still in the pending stops, the
  form is `replace_stop` for the selected stop's role/category; otherwise the
  form is `find_stop`. This prevents re-selecting a stop that was passed/dropped.
- Each candidate is re-verified against the real planner using a temporary
  `RoadTripPlanner` over a `_SinglePoiStore` proxy that only returns the
  pointed `poi_id`, sharing the simulator's prefs and swapped into
  `sim.planner` for the duration of `sim.turn` (restored in `finally`).
- First candidate whose plan is `ok` is applied via the simulator and spoken as
  `applied_alternative`. If none verify, the last failure `PlanResult` is
  returned honestly and nothing is mutated (no `applied_alternative`).

## Mixed-action queue policy

`bundle_mixed_action_queue_verify_all`: a turn containing a preference cue
(`remember`, `note`, `keep in mind`, `from now on`, `we prefer`, `i prefer`,
`we want`) plus at least one other clause is decomposed deterministically:

- Split on `;` and the word ` and ` into clauses, in **mention order** (left
  to right).
- Every clause must parse into a `Query` (either a preference clause or a
  rule-parser form). If any clause fails to decompose, or there is no preference
  clause / no other clause, the turn is not treated as a queue and goes through
  the normal single-form path.
- **Verification**: all forms are executed in order against a scratch itinerary
  using a scratch `RoadTripPlanner` that shares the simulator's prefs object.
  Later forms therefore verify against the effects of earlier forms (including
  preference changes made in the queue). On failure, prefs are restored from a
  snapshot; the simulator itinerary was never touched.
- **All-or-nothing**: if any verification step fails, nothing is applied. The
  reply is `out_of_coverage_expanded_pack` for coverage failures, otherwise
  `plan_failed` prefixed with `"Action X of Y could not be verified, so none of
  the changes were applied."`; prefs and itinerary are unchanged.
- **Apply**: if every form verified, the forms are applied in order via
  `sim.turn` (the planner's own application path). If any application step
  fails or is not applied, the simulator itinerary and prefs are rolled back to
  their pre-queue snapshots and `plan_failed` says the queue was rolled back.
- **Success**: notebook is synced, each applied plan is recorded (so the last
  planning result remains follow-up-able), and the reply is
  `queue_verified_summary`: `"Verified N actions: ... Applied them together."`
- Open policy question: the architecture says "one form per turn"; the queue
  path is the deliberate exception for mixed-action sentences in a single
  utterance, keeping the app in charge of the decomposition and verifying all
  forms before any mutation. It does not use the model to decompose, and does
  not cover arbitrary nested/action bundles beyond preference + rule-parseable
  clauses.

## Reply template catalog

All templates live in `src/roadtrip/replies.py` (`TEMPLATE_IDS`), are rendered
deterministically from `PlanResult`, `TripNotebook` and loop slot state, and
never include model text. Unknown template ids raise `ValueError`.

Required ids (frozen with `docs/LOOP_SCENARIO_NOTES.md`):

| Template | When selected / purpose |
| --- | --- |
| `clarify_detour` | Vague "nearby" find_stop without explicit detour bound; asks highway-only vs short detour. |
| `clarify_category` | Rule/model parse returned `clarify`; asks what kind of stop. |
| `clarify_limit` | 3 clarification rounds exhausted; stops request, trip unchanged. |
| `repeat_request` | Empty utterance; asks user to repeat, 0 model calls/retries. |
| `applied_stop` | Successful `find_stop` (or fallback op without a more specific template); includes name, exit, detour, arrival, unverified notes, new ETA. |
| `applied_alternative` | Alternative follow-up re-verified and applied. |
| `options_summary` | Numbered selected + alternatives summary (up to 5). Available and tested; the loop's single `find_stop` path currently prefers `applied_stop` (see known conflict). |
| `cancelled` | Cancel phrase; nothing changed. |
| `preference_saved` | Successful `set_preference`; lists updated keys/values. |
| `skipped_passed_stop` | Drive-past drop detected and a new `find_stop`/`find_sequence` applied; names dropped stop(s), then added stop(s). |
| `out_of_coverage_expanded_pack` | Planner coverage refusal (`infeasible_reason="out_of_coverage"`); tells user to download an expanded route pack while online. Takes precedence over other templates. |
| `queue_verified_summary` | Mixed-action queue verified and applied together; lists per-action summaries. |
| `fallback_rule_result` | Model path failed/timed out and rule-parser fallback produced the plan. |

Additional deterministic outcomes in the catalog (used for other Query ops and
failures, so every `PlanResult` has a template):

| Template | When |
| --- | --- |
| `applied_sequence` | Successful `find_sequence`; names stops in order. |
| `applied_replace` | Successful `replace_stop`. |
| `applied_remove` | Successful `remove_stop`. |
| `applied_reorder` | Successful `reorder_stops`. |
| `plan_failed` | Non-ok plan without a more specific template; maps `infeasible_reason` (`verification_failed`, `deadline_infeasible`, `no_replaceable_stop`, `no_removable_stop`, `nothing_to_reorder`, `too_many_stops`, `unknown_preference`, generic no-candidate) to deterministic sentences. |

Selection precedence in `_select_reply`: `out_of_coverage` -> fallback
(`fallback_rule_result`) -> skipped passed stop (ok `find_stop`/`find_sequence`
with dropped names) -> `template_for_plan`. Queue, alternative, cancel, clarify
and repeat paths use their explicit templates. `options_summary` is available
via `replies.render("options_summary", ...)` but not auto-selected for a single
`find_stop` turn (see known conflict below).

## Snapshot format and context policy

`TripNotebook.snapshot_text(utterance, max_stops=5, max_options=5)` builds the
working sheet fresh for every model call:

```
TRIP NOTEBOOK (structured; no conversation history)
preferences: default_max_detour_min=..., no_backtrack=..., stop_every_min=..., prefer_cluster=...
pending_stops: <name> (<role>), ... [or "none"]
last_plan: op=... ok=... selected=[...] alternatives=[...] [or "none"]
waiting_on: <slot> for op=<op> [category=...] | none
utterance: <latest user text, line breaks collapsed>
```

- Caps: at most 5 pending stops and 5 options per selected/alternatives list,
  with `(+N more)` markers; constants `MAX_SNAPSHOT_STOPS` /
  `MAX_SNAPSHOT_OPTIONS`.
- Only the latest utterance is included. Earlier utterances and
  `transcript_log` entries are never included; the transcript log is local
  debug metadata only and trimmed at 200 entries.
- Preferences and stops are copied as exact structured facts, never summarised
  by a model.

## Decisions 1–8: implementation status and open questions

1. **App drives; model emits one form per turn.** Implemented for the single
   path; mixed-action queue is a controlled exception (multiple deterministic
   forms verified then applied in one turn). Open: whether mixed-action input
   should instead force separate turns; whether queue decomposition should ever
   be model-assisted (currently no).
2. **One form / existing Query; multi-stop via `find_sequence`.** Honoured for
   normal turns; mixed bundles split deterministically only when a preference
   clause is present and every clause is rule-parseable. Open: broader
   multi-action bundles (e.g. two different non-sequence ops) and
   preference-only multi-clause turns.
3. **Templates, not model wording.** Frozen template ids in `replies.py`;
   slots `detour_max` and `category`. Open: more slots (deadline, cuisine,
   restroom requirement), whether answering one slot should let the user change
   another, exact mapping to `VoiceFrontEnd` TTS catalog.
4. **Rule-first trigger.** Implemented, plus a narrow pre-planner nearby/detour
   slot check to satisfy `clarify_detour_roundtrip_applies`. Open: rule-parser
   silent misses remain; proximity/detour-answer regexes are intentionally
   narrow; model-first is test-only (`rule_first=False`) and conflicts with this
   decision.
5. **Delete conversation from model; keep notebook.** Implemented: fresh
   fixed-section snapshot per call, no transcript text. Open: slot expiry when
   the user changes topic mid-clarify (currently any utterance while a slot is
   pending is treated as an answer/re-ask until resolved, cancelled or capped);
   queue prefs roll back on failure (documented all-or-nothing).
6. **No LLM summarisation of important facts.** Preferences/stops copied
   verbatim; snapshot has fixed caps. Open: whether caps should be configurable
   or vary by context.
7. **Retry once with error shown, then fallback; 3 clarifications; ~2 s.**
   Implemented with `max_retries=1`, `max_clarify_rounds=3`,
   `call_budget_s=2.0` per call. Open: whether 2 s should be a total budget
   across retry; whether a forbidden-field rejection should be retryable
   beyond the normal one retry; clarify counter reset policy is per request
   chain (resolved/cancel/execute) rather than per trip; clarify-limit wording
   is fixed.
8. **Voice specifics (Milestone C).** Not implemented here: this is a
   text-level runtime. No STT/TTS/audio hardware; one `handle_turn` call is one
   push-to-talk utterance; cancel is a text phrase. Open: mapping templates to
   `VoiceFrontEnd`, button-press interruption while clarify/retry pending,
   push-to-talk endpointing.

## Known scenario-bed contradictions and test handling

- **Template id conflict (same utterance, two expectations).** Turn 0 of
  `followup_take_second_alternative` expects `spoken_template="options_summary"`
  for `"Find a gas station."`, while turn 0 of `timeout_rule_first_fast_path`
  expects `"applied_stop"` for the same utterance. The loop uses
  `applied_stop`; `options_summary` remains in the catalog and is verified
  directly by a test. `tests/test_loop_runtime.py` skips only the template check
  on that one turn (`SKIP_TEMPLATE_CHECKS`) and asserts all other expectations.
- **Model-path scenarios vs rule-first.** `safety_forbidden_fields_loop`,
  `timeout_model_call_falls_back`, and `timeout_retry_once_then_fallback` assume
  the model is called on utterances the rule parser can already answer (for
  example `"Find a gas station."`). Under decision 4 the default loop would
  skip the model, so those three scenarios are driven in tests with the
  explicit `rule_first=False` test-only switch to exercise validation, retry
  and fallback. All other loop-dependent scenarios run with the default
  rule-first setting.
- **`clarify_detour_roundtrip_applies` vs parser behavior.** The rule parser
  plans "Somewhere to eat nearby." immediately; the loop adds the narrow
  pre-planner slot check described above so the detour slot is asked before
  planning.
- Other track files/test failures seen transiently in the shared tree (for
  example `tests/test_stt_normalize.py`) were not modified; the final full-suite
  run passed all 475 tests.

## Tests run

- `wsl bash -lc "cd /mnt/c/Users/bhara/OneDrive/Desktop/Offline-Agent-Routing && .venv/bin/python -m pytest tests/test_loop_runtime.py -q"` — 34 passed.
- Full suite:
  `wsl bash -lc "cd /mnt/c/Users/bhara/OneDrive/Desktop/Offline-Agent-Routing && .venv/bin/python -m pytest -q"`
  — 475 passed on the final run.

No `git add`, `commit`, or `push` was performed.
