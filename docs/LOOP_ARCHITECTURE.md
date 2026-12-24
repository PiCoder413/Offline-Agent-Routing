# How the voice / LLM loop will work

Status: draft for review. This is the plan we build Milestone C (voice) against.
Plain-language version — technical names are defined when they first appear.

## The one-sentence idea

**The app runs the loop. The small LLM (language model) only answers one
question per turn: "what should the app do next, in the fixed format?"**

The LLM never drives the process by itself, never works out routes, times, or
detours, and never changes the trip directly. The deterministic planner (the
existing code that picks stops and checks them) stays in charge of all of that.

Why: small models are unreliable when left to run a long back-and-forth on
their own. They forget things, repeat themselves, and invent details. If the
app is in charge of the steps, and the model only fills in one short form per
turn, we get the benefit of the model (understanding messy speech) without
its failure modes touching the trip.

## Terms used below

- **STT** — speech-to-text. Turns your voice into a line of text.
- **TTS** — text-to-speech. Turns the app's reply back into speech.
- **Query** — our existing structured request format. It's the one form the
  planner already understands (find a stop, change a preference, remove a
  stop, and so on). The LLM's job is to fill in this form.
- **Tool call** — the model filling in that form and handing it back. When we
  say "multi tool call", we mean *several filled-in forms over several turns*,
  not one big reply. See "One form at a time" below.
- **Snapshot** (state sheet) — a short, fixed summary the app builds fresh for
  each model call: your preferences, your current stops, the last plan, and
  any question still waiting for your answer, plus what you just said.
- **Slot** — a missing piece of information the app needs before it can act
  (for example: you said "somewhere nearby" but didn't say how far is okay).
- **Clarify** — asking you a follow-up question to fill a missing slot.
- **Grammar** — a strict format lock that forces the model's reply into the
  exact shape of the form. It cannot wander off-format while the lock is on.
- **Validator** — the checker that reads the filled-in form and rejects
  anything wrong: unknown words, impossible numbers, made-up fields.
- **Fallback** — when the model fails, quietly using the old rule-based
  parser instead, so the app still does something sensible.

## The loop, step by step

```
You speak
  -> STT makes text
     -> app builds a fresh snapshot (state sheet + your words)
        -> LLM fills in ONE form (or says "clarify", or "nothing to do")
           -> validator checks the form
              -> bad form?  app shows the model the error once and asks again;
                            still bad?  fall back to the rule parser, or ask
                            you to repeat yourself
              -> good form? deterministic planner runs (all routing math,
                            all checks — same code as today)
                 -> app writes the spoken reply from templates using the
                    real result (never from the model's own words)
                    -> if a slot is still missing, or the plan needs your
                       choice, app asks a templated follow-up question
                       -> loop ends when: you have an answer, you cancel,
                          or we've tried too many times (see "When the loop
                          stops")
```

Key points:

1. **One model call per thing you say.** The app never lets the model chain
   its own calls in the background. Each turn: you speak, model fills one
   form, app acts, app speaks back.
2. **Several forms over several turns is normal.** "Multi tool call" in our
   design means: turn 1 finds fuel, turn 2 (your follow-up) changes it to the
   cheaper one, turn 3 adds a food stop. Each step is a separate form, each
   checked by the planner. One form can also ask for several stops at once —
   that's the existing `find_sequence` action, where you say "gas and coffee
   and a restroom" and the planner works out the order.
3. **Questions to you are written by the app, not the model.** The model can
   say "I need one more piece of information", but the actual spoken question
   ("How far off the highway is okay?") comes from fixed templates keyed to
   the missing slot. This keeps questions short, consistent, and impossible
   to jailbreak into doing something weird.
4. **The model never sees a map and never sees numbers it could copy wrong.**
   It sees the snapshot (stop names, rough detour times from the last plan)
   and *points* at things in it ("the cheaper of those two"). The planner
   recomputes everything from scratch before anything is applied.

## Hand-holding for a small model

Small models need the form filled in for them, not a blank page. So each call
gets:

- **One tool, one form.** Not a menu of tools to choose from. Picking the
  right *action* inside one form is much easier for a small model than
  dispatching across tools, and our form already covers every action.
- **Fixed instructions + a few worked examples.** Real examples of messy
  speech → filled form, shown every time.
- **The grammar lock on.** The reply physically cannot leave the form's
  shape: no extra fields, no made-up categories.
- **Choices listed in the snapshot.** If the model must refer to an existing
  stop, the stop is listed by name in the snapshot. It picks from the list;
  it never invents an ID.
- **One retry with the error shown.** If the validator rejects the form, the
  app sends back "this was wrong: <reason>" and asks once more. If it fails
  again, the app falls back instead of arguing with the model endlessly.
- **Numbers bounded by the checker.** A detour of 9999 minutes or a lookahead
  of 0 gets rejected by the validator, not passed to the planner.

## Context: what we keep, what we throw away

This was the main open question. The answer: **throw away the conversation,
keep the trip notebook.**

Think of it as three separate things:

| Notebook layer | What it holds | How long it lives |
| --- | --- | --- |
| **1. Working sheet** (the snapshot) | Fixed instructions + current trip state + your latest words. Built fresh for every model call. | One turn. Thrown away when the turn ends. |
| **2. Trip notebook** (durable memory) | Your preferences, your current stops, the last plan's results, any question still awaiting your answer. Plain structured facts, kept by the app — *outside* the model. | The whole trip. Updated by the planner, never by the model. |
| **3. Full transcript log** | Every word you and the app ever said. For debugging only. | Stored locally. **Never sent to the model.** |

So, directly answering "delete the context or keep it?":

- **Delete from the model, every turn.** Each model call starts clean from a
  freshly built working sheet. No chat history is carried into the model.
  This stops the model drifting, repeating itself, or being poisoned by
  something said twenty minutes ago (including a prompt-injection attempt —
  it's gone next turn).
- **Keep in the trip notebook, outside the model.** This is what makes
  follow-ups work. "Make it the cheaper one" only makes sense because the
  notebook remembers the last plan. The model doesn't need to *remember*
  anything across calls — the app prints the relevant facts onto each new
  working sheet.

### Compaction (trimming things down)

Because the model only ever sees a freshly built working sheet, "compaction"
is simple and safe:

- The working sheet has fixed sections with fixed maximum sizes (preferences,
  stops, last plan, pending question). It cannot grow without bound because
  old conversation is never pasted into it.
- If the trip notebook ever gets long, we trim the *transcript log* first
  (debug colour — safe to lose), never the structured facts.
- **The model never summarises the important facts.** Letting a small model
  summarise your preferences is how "vegetarian, required" quietly becomes
  "vegetarian, preferably". Preferences and stops are structured fields the
  app maintains directly; they are copied onto the working sheet word-for-
  word. Summaries, if we ever use them, are for non-important colour only and
  are never treated as truth.

### The one exception: an unanswered question

If the app asked you something ("town or highway?") and you're answering it,
that pending question stays in the notebook until it's resolved or you move
on. That's a single structured slot — "waiting on: detour distance" — not
chat history. When you reply "highway is fine", the working sheet for that
turn shows both your words and the waiting slot, so the model can fill the
form correctly. Once resolved, the slot is cleared.

## Two worked examples

**Example 1 — a follow-up that depends on the last plan**

1. You: "Find me gas soon." → model fills `find_stop(fuel)`. Planner offers
   two stations. App: "Two options: Pilot in 12 minutes, or the cheaper
   truck stop in 15."
2. You: "Take the cheaper one." → the working sheet includes the last plan
   (both stations, with prices/detours labelled). Model fills a form pointing
   at the cheaper one. Planner re-checks it and applies it.
3. The raw words "Find me gas soon" are not in this turn's working sheet —
   only the structured last-plan summary is. If the last plan weren't in the
   notebook, this follow-up would be meaningless; with it, it works.

**Example 2 — a clarification round-trip**

1. You: "Somewhere to eat nearby." → the form is missing a slot (how far is
   "nearby"?). Model says "clarify".
2. App (template): "How far off the highway is okay — town, or highway
   stops?" The slot "waiting on: distance comfort" goes into the notebook.
3. You: "Highway stops are fine." → working sheet shows your words + the
   waiting slot. Model fills `find_stop(food)` with the slot resolved.
   Planner runs. Done. Slot cleared.

## When the loop stops

The loop always ends in one of these ways — it never runs forever:

- **Done.** The plan is applied, and the app's spoken reply says so.
- **You cancel** ("never mind", "skip that") — the pending slot is cleared,
  nothing changes.
- **Too many tries.** Maximum 2 model retries per your turn, and a hard cap on
  clarification rounds per request (proposal: 3). After that, the app says
  what it couldn't do and offers the rule-parser result or a repeat.
- **Out of coverage / no good stop.** The planner already returns this
  honestly today ("download the expanded pack"); the app speaks that message.
  The model is never asked to paper over it.
- **Timeout.** Every model call has a time budget (proposal: ~2 seconds on the
  target phone). Over budget = treat as a failed form: one retry, then
  fallback. The app must never freeze waiting on the model.

## Safety rules (unchanged from today, restated for the loop)

- The model cannot change the trip. Only the planner can, and only after its
  own checks pass. A plan the user hasn't confirmed is never applied — the
  simulator already enforces this.
- The model cannot invent stop names, IDs, times, or detours. It picks from
  the snapshot or leaves the slot empty (→ clarify).
- Spoken replies are built from templates filled with real planner results.
  The model's words are never read aloud.
- Forbidden fields (`detour_min`, `eta`, `apply`, …) are rejected by the
  validator even if the model emits them. Grammar-on runs have emitted zero.
- Hard rules stay hard: e.g. a "required vegetarian" request only accepts
  verified-vegetarian places, regardless of what the model filled in.

## Decisions in this draft (please confirm or change)

1. **App drives the loop; model emits one form per turn.** (Not autonomous
   model tool-chaining.)
2. **One tool/form** (the existing Query shape) rather than a menu of tools.
   Multi-stop requests use the existing `find_sequence` action.
3. **Clarifying questions are app templates**, keyed to the missing slot.
   The model may request a clarification but never words it.
4. **Trigger stays `rule_first` for now:** the rule parser answers instantly
   when it can; the model is called only when the rule parser says
   "clarify". (Known gap: rule-parser silent misses — wrong-but-confident
   answers like negations — never reach the model. Fixing those is separate
   parser work, tracked in `docs/EXPERIMENTS.md` §8.)
5. **Context: delete the conversation from the model each turn; keep the
   structured trip notebook.** Transcript log is local-only, never sent.
6. **No LLM summarisation of important facts.** Compaction trims the log,
   never preferences/stops.
7. **Retry once with the error shown, then fall back.** Caps: 3 clarification
   rounds per request, ~2 s per model call.
8. **Voice specifics (Milestone C):** push-to-talk to start (no wake-word
   wrestling), one command per button press, replies spoken by template TTS.

## What gets built next (in order)

1. Rule-parser negation / silent-miss fixes (the trigger gap in decision 4).
2. Op-specific grammar tightening (e.g. `steps` only allowed for
   `find_sequence`; bad lookahead defaults instead of failing the whole form).
3. FunctionGemma bench once the HF licence is accepted (same suites).
4. Milestone C: wire STT → this loop → planner → templated TTS, behind the
   existing `VoiceFrontEnd`, and test it with the scripted-drive simulator.
5. Milestone D (only if still short): LoRA fine-tune on synthetic
   speech → form pairs. Milestone E: phone packaging + real-device timings.

Nothing in steps 1–3 needs this loop to be running; step 4 is the first code
that implements the loop described here, and the simulator checks it.
