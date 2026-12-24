#!/usr/bin/env python3
"""Parser / tiny-LLM benchmark harness (offline by default; optional llama-server).

Runs the rule parser and/or a local tiny LLM through the labelled scenario,
breadth, and adversarial suites, records accuracy + latency + output-token and
resource metrics, and optionally checks DriveSimulator invariants.

Usage (rule baseline, no model needed):
  .venv/bin/python scripts/06_parser_bench.py --mode rule --suite all

Usage (against a running llama-server):
  .venv/bin/python scripts/06_parser_bench.py --backend server --url http://127.0.0.1:8080 \
      --model-id qwen2.5-0.5b-instruct-q4_k_m --mode llm_only --suite all \
      --server-pid 12345 --out docs/results/parser_bench_qwen25_05b_llm_only.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from roadtrip.parser import parse as rule_parse  # noqa: E402
from roadtrip.parser_bench import (  # noqa: E402
    ParserEvalCase,
    evaluate_parser,
    load_eval_suite,
    load_scenario_cases,
)
from roadtrip.parser_llm import (  # noqa: E402
    HybridParseResult,
    LlamaCppPythonBackend,
    LlamaServerBackend,
    LLMQueryParser,
    build_functiongemma_prompt,  # noqa: F401  (re-exported for future use)
)

SUITES = {
    "scenarios": lambda: load_scenario_cases(),
    "breadth": lambda: load_eval_suite(ROOT / "data" / "parser_breadth.json"),
    "adversarial": lambda: load_eval_suite(ROOT / "data" / "parser_adversarial.json"),
    "large_dev": lambda: load_eval_suite(ROOT / "data" / "parser_suite_large_dev.json"),
    "large_heldout": lambda: load_eval_suite(ROOT / "data" / "parser_suite_large_heldout.json"),
}


def _read_pid_status(pid: int) -> dict[str, str]:
    out: dict[str, str] = {}
    p = Path(f"/proc/{pid}/status")
    if not p.exists():
        return out
    for line in p.read_text().splitlines():
        if line.startswith(("VmRSS:", "VmHWM:", "VmSize:", "Threads:")):
            key, _, val = line.partition(":")
            out[key] = val.strip()
    return out


def _read_pid_cpu_s(pid: int) -> float | None:
    p = Path(f"/proc/{pid}/stat")
    if not p.exists():
        return None
    try:
        parts = p.read_text().split()
        # utime and stime are fields 14 and 15 (1-based); after ')' they are indices 11 and 12.
        utime = int(parts[13])
        stime = int(parts[14])
        ticks = 100.0  # Linux USER_HZ default
        return (utime + stime) / ticks
    except (ValueError, IndexError):
        return None


def _load_cases(suite: str) -> list[ParserEvalCase]:
    if suite == "all":
        cases: list[ParserEvalCase] = []
        for key in ("scenarios", "breadth", "adversarial"):
            cases.extend(SUITES[key]())
        return cases
    if suite == "large":
        return SUITES["large_dev"]() + SUITES["large_heldout"]()
    return SUITES[suite]()


def _run_sim_check(
    parsed_results: list[HybridParseResult] | None,
    cases: list[ParserEvalCase],
) -> dict:
    """Run already-parsed utterances through a fake-router DriveSimulator; return violations."""
    try:
        from fakes import StraightLineRouter, make_store, poi  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "skipped": True, "error": str(exc), "violations": []}

    from roadtrip.planner import Preferences
    from roadtrip.simulator import DriveSimulator

    origin = (36.0, -120.0)
    dest = (35.8, -120.0)
    exits = [
        {"osm_id": 100, "ref": "100", "lat": 35.96, "lon": -120.0},
        {"osm_id": 101, "ref": "101", "lat": 35.92, "lon": -120.0},
    ]
    store = make_store(
        [
            poi("fuel:1", "Shell Exit 100", "fuel", 35.96, -120.0002, exit_osm_id=100, exit_ref="100"),
            poi("food:1", "Route Diner", "restaurant", 35.92, -120.0004, exit_osm_id=101, exit_ref="101"),
        ],
        exits,
    )
    router = StraightLineRouter(speed_kmh=60.0, circuity=1.2)
    sim = DriveSimulator(router, store, Preferences(), origin=origin, destination=dest, depart="08:00")
    violations: list[dict] = []
    sources: dict[str, int] = {}
    turns = 0
    results = parsed_results or []
    for case, pr in zip(cases, results):
        if not case.text.strip():
            continue
        try:
            q, source = pr.query, pr.source
            sources[source] = sources.get(source, 0) + 1
            ev = sim.turn(q)
            turns += 1
            if ev.violations:
                violations.extend({"id": case.id, "violations": list(ev.violations)})
        except Exception as exc:  # noqa: BLE001
            violations.append({"id": case.id, "error": f"{type(exc).__name__}: {exc}"})
    return {
        "ok": len(violations) == 0,
        "skipped": False,
        "turns": turns,
        "sources": sources,
        "violations": violations,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--backend", choices=["server", "python", "none"], default="none")
    ap.add_argument("--url", default="http://127.0.0.1:8080")
    ap.add_argument("--model-path", default=None, help="GGUF path for --backend python")
    ap.add_argument("--server-pid", type=int, default=None, help="PID of llama-server for RSS/CPU sampling")
    ap.add_argument("--model-id", default="model")
    ap.add_argument("--mode", choices=["rule", "rule_first", "llm_first", "llm_only"], default="rule")
    ap.add_argument(
        "--suite",
        choices=["scenarios", "breadth", "adversarial", "all", "large_dev", "large_heldout", "large"],
        default="scenarios",
    )
    ap.add_argument("--no-think", action="store_true", help="prepend /no_think to the system prompt")
    ap.add_argument("--no-grammar", action="store_true", help="disable GBNF constrained decoding (ablation)")
    ap.add_argument("--max-tokens", type=int, default=80)
    ap.add_argument("--timeout-s", type=float, default=60.0)
    ap.add_argument("--sim-check", action="store_true", help="also run DriveSimulator invariant checks")
    ap.add_argument("--out", default=None, help="write JSON report to this path")
    args = ap.parse_args(argv)

    cases = _load_cases(args.suite)
    resources_before: dict = {}
    cpu_before: float | None = None
    t_start = time.perf_counter()
    if args.server_pid:
        resources_before = _read_pid_status(args.server_pid)
        cpu_before = _read_pid_cpu_s(args.server_pid)

    parser: LLMQueryParser | None = None
    if args.mode == "rule" or args.backend == "none":
        if args.mode != "rule":
            print("error: --backend none is only valid with --mode rule", file=sys.stderr)
            return 2
        name = "rule"
    else:
        if args.backend == "server":
            backend = LlamaServerBackend(args.url, timeout_s=args.timeout_s)
            name = f"{args.model_id}:{args.mode}:grammar={'off' if args.no_grammar else 'on'}"
        else:
            if not args.model_path:
                print("error: --backend python requires --model-path", file=sys.stderr)
                return 2
            backend = LlamaCppPythonBackend(args.model_path)
            name = f"{args.model_id}:{args.mode}:python:grammar={'off' if args.no_grammar else 'on'}"
        parser = LLMQueryParser(
            backend,
            mode=args.mode,
            use_grammar=not args.no_grammar,
            max_tokens=args.max_tokens,
            no_think=args.no_think,
        )

    parsed_results: list[HybridParseResult] = []
    summary = evaluate_parser(cases, parser, name=name, results_out=parsed_results)
    wall_s = time.perf_counter() - t_start

    # Decode throughput estimate from per-call latency/tokens.
    toks_per_s: list[float] = []
    for row in summary["rows"]:
        tok = row.get("llm_tokens_out")
        lat_ms = row.get("llm_latency_ms") or 0.0
        if tok and lat_ms > 0:
            toks_per_s.append(tok / (lat_ms / 1000.0))
    summary["tok_per_s_p50"] = round(statistics.median(toks_per_s), 2) if toks_per_s else None
    summary["tok_per_s_p95"] = (
        round(sorted(toks_per_s)[min(len(toks_per_s) - 1, int(0.95 * (len(toks_per_s) - 1)))], 2)
        if toks_per_s else None
    )

    resources: dict = {"wall_s": round(wall_s, 2)}
    if args.server_pid and resources_before:
        after = _read_pid_status(args.server_pid)
        resources["rss_before"] = resources_before.get("VmRSS")
        resources["rss_after"] = after.get("VmRSS")
        resources["rss_peak"] = after.get("VmHWM")
        resources["threads"] = after.get("Threads")
        cpu_after = _read_pid_cpu_s(args.server_pid)
        if cpu_before is not None and cpu_after is not None:
            resources["server_cpu_s"] = round(cpu_after - cpu_before, 2)
            resources["server_cpu_pct"] = round(
                100.0 * (cpu_after - cpu_before) / max(wall_s, 1e-6), 1
            )

    report = {
        "model_id": args.model_id,
        "backend": args.backend,
        "mode": args.mode,
        "suite": args.suite,
        "grammar": not args.no_grammar,
        "sim_check": _run_sim_check(parsed_results, cases) if args.sim_check else None,
        "resources": resources,
        "summary": {k: v for k, v in summary.items() if k != "rows"},
        "rows": summary["rows"],
    }

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    compact = {k: v for k, v in report["summary"].items() if k not in ("field_failures",)}
    print(json.dumps(compact, indent=2))
    if report["sim_check"] is not None:
        sc = report["sim_check"]
        print(f"sim_check: ok={sc.get('ok')} turns={sc.get('turns')} violations={len(sc.get('violations', []))}")
    if resources:
        print("resources:", json.dumps(resources))
    if args.out:
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
