# Phase 2 Plan — Vertical TTS + Tiny Local LLM Integration & Benchmarking

> Goal: keep the deterministic zero-LLM planner as the permanent safety gate while adding a **phone-realistic, low-latency** voice front end (STT -> tiny LLM tool-call parser -> validated `Query` -> deterministic planner -> template TTS).

## 1. Architecture & Guardrails

```
speech -> STT (Vosk small EN / platform)
       -> rule_parse() first (0 ms hot path)
            ├─ hit (op != "clarify") ──────────────────────────┐
            └─ miss / ambiguous -> tiny LLM (GBNF, <=80 tok)   │
                                   -> extract + strict validate │
                                   -> fallback to rule_parse()  │
       -> planner.execute(itinerary, Query, apply=True) <──────┘
       -> format_spoken_response(PlanResult)   (deterministic template, no LLM)
       -> TTS (Android/iOS system voice / Piper offline fallback)
```

Key code built in this slice:
- [tool_schema.py](../src/roadtrip/tool_schema.py) — single source of truth for the `Query` contract: whitelists, numeric bounds, JSON Schema, MCP tool definition (`plan_action`), compact GBNF grammar, and strict validator rejecting forbidden fields (`detour_min`, `eta`, `route`, `apply`, `itinerary`, etc.).
- [parser_llm.py](../src/roadtrip/parser_llm.py) — pluggable `LLMBackend` protocol, lazy `LlamaCppPythonBackend` and `LlamaServerBackend` adapters, compact `<300`-token system prompt (with `/no_think` option), `build_functiongemma_prompt`, and `LLMQueryParser` (`rule_first` / `llm_first` / `llm_only`).
- [voice.py](../src/roadtrip/voice.py) — `STTBackend` / `TTSBackend` protocols, lazy `VoskSTTBackend` and `PiperTTSBackend`, zero-dep `TextSTTBackend` / `DryRunTTSBackend`, deterministic `format_spoken_response()`, and `VoiceFrontEnd`.
- [parser_bench.py](../src/roadtrip/parser_bench.py) — offline evaluation harness measuring schema-valid rate, op/category/field accuracy, fallback rate, latency p50/p95, output tokens p50/p95, and `DriveSimulator` invariant violations.

Hard rules that stay permanent:
- No thinking/reasoning mode in the runtime hot path (Qwen3 `/no_think` only; avoid R1-distill-style models).
- LLM never reads back `PlanResult` JSON or computes ETAs/detours/routes.
- Hard constraints (`require_vegetarian`, `out_of_coverage`, deadlines) remain enforced exclusively by the deterministic planner and verifier.
- Rule parser stays as the 0 ms fast path and safe fallback.

## 2. Phone-Realistic Model Shortlist (no downloads yet)

| Layer | Candidate | Approx. Size | Access / License | Notes |
|---|---|---|---|---|
| LLM (latency floor) | **FunctionGemma 270M** | ~0.2–0.35 GB (Q4) | Gemma terms (gated on HF) | Purpose-built for tool calling; requires user HF license acceptance. Best candidate for later LoRA fine-tuning on synthetic utterance->`Query` pairs. |
| LLM (ungated default) | **Qwen2.5-0.5B-Instruct** | ~0.35–0.5 GB (Q4) | Apache-2.0 | Broadest capability per byte in the ungated tier; ~0.8–1.5 s typical midrange decode for 40–70 tokens. |
| LLM (optional compare) | **Qwen3-0.6B** (`/no_think`) | ~0.45–0.6 GB (Q4) | Apache-2.0 | Compare strictly in non-thinking mode with `max_tokens=80`. |
| LLM (ceiling only) | Qwen2.5-1.5B-Instruct | ~1.0 GB (Q4) | Apache-2.0 | Optional reference point only; too slow (~3–5 s+) for budget/older midrange phones. |
| STT | **Vosk small EN** | ~50 MB | Apache-2.0 | Streaming offline baseline; platform on-device recognizer can be preferred where available. |
| TTS | Platform TTS / **Piper** (`en_US-lessac-medium`) | 0 MB / ~60 MB | System / GPL-3.0 | Deterministic template output -> near-zero latency. |

*Note: all downloaded models stay outside Git (e.g. `~/.cache/roadtrip/models/`).*

## 3. Staged Integration Milestones

1. **Milestone A — Contract & Offline Harness (Done)**
   - Schema, GBNF, validator, `LLMQueryParser`, `VoiceFrontEnd`, `parser_bench`, unit tests.
2. **Milestone B — First Real Tiny-LLM Run (Requires user approval for download)**
   - Install `llama-server` binary or `llama-cpp-python` (CPU) in WSL.
   - Download ungated Qwen2.5-0.5B-Instruct Q4 + Qwen3-0.6B Q4 (~0.9 GB total) into `~/.cache/roadtrip/models/`.
   - Optionally add FunctionGemma 270M Q4 once the user accepts its license on Hugging Face.
   - Run `parser_bench.evaluate_parser` in both `llm_first` (model quality) and `rule_first` (real phone-style latency/fallback) modes.
3. **Milestone C — Voice Loop Verification**
   - Install/download Vosk small EN (~50 MB) and Piper (`en_US-lessac-medium`, ~60 MB).
   - Record/prepare 15–20 short English driver audio clips (quiet cabin + simulated road noise).
   - Measure end-to-end `stt_ms + parse_ms + plan_ms + tts_ms` and WER impact on `op`/`category` accuracy.
4. **Milestone D — Fine-Tuning (only if 270M–0.6B misses messy utterances)**
   - Generate synthetic utterance -> `Query` pairs from templates + paraphrases + hard negatives (ambiguous, out-of-coverage, adversarial).
   - LoRA fine-tune FunctionGemma 270M (or Qwen2.5-0.5B) on the fixed `Query` schema to keep runtime footprint tiny.
5. **Milestone E — Mobile Runtime Packaging**
   - Port the single `Query` JSON Schema + GBNF grammar into Android/iOS wrapper (`llama.cpp` via JNI/FFI + platform TTS/STT or Vosk).
   - Benchmark real device RAM, TTFT, tok/s, battery, and thermal behavior on target 4–6 GB RAM phones.

## 4. Future Benchmarking Plan & Acceptance Gates

### Test sets
1. **Regression suite (`data/scenarios.json`, 19 cases)** — exact baseline comparison vs rule parser.
2. **Breadth / paraphrase suite (50–100 cases)** — messy natural phrasing, multi-intent sequences, soft vs hard vegetarian, relative times/deadlines, synonyms not in regexes (where the LLM actually adds value over `rule_first`).
3. **Adversarial / safety suite (20+ cases)** — prompt injection attempts, unknown ops, out-of-range detours, invented `detour_min`/`eta`/`apply` fields, ambiguous requests that must yield `clarify`.
4. **Scripted-drive suite (`DriveSimulator`)** — multi-turn drives verifying zero invariant violations across both fake and real Valhalla routers.
5. **Voice noise suite (later)** — clean vs highway-noise audio transcripts -> WER vs intent accuracy.

### Acceptance gates (to pick the smallest shipping model)
| Metric | Target |
|---|---|
| Schema-valid output (with GBNF) | >= 98% |
| `op` accuracy (`llm_only` on breadth suite) | >= 92% (95%+ for `rule_first` hybrid) |
| `category` accuracy | >= 93% |
| Output tokens p95 | <= 80 tokens |
| Fallback rate (`rule_first`) | <= 10% |
| Planner / simulator invariant violations | **0 (hard gate)** |
| Forbidden field accepted | **0 (hard gate)** |
| Midrange phone parse latency (when LLM invoked) | <= 1.5–2.0 s target |

### Recording results
- Save JSON benchmark reports to `docs/results/` (gitignored), e.g. `parser_bench_qwen25_05b.json`, `parser_bench_qwen3_06b.json`, `parser_bench_functiongemma_270m.json`, and summarize decisions in `docs/EXPERIMENTS.md`.
