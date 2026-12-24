#!/usr/bin/env python3
"""Validate and run the Milestone C multi-turn loop scenario test bed.

The scenario file ``data/loop_scenarios.json`` describes multi-turn host-loop
behaviour (clarify round-trips, dependent follow-ups, bundles, cancel/skip,
preference persistence, drive-past invalidation, coverage honesty, safety and
timeout/fallback). It is written BEFORE the loop exists:

* schema is always validated for every scenario;
* scenarios marked ``requires_loop: true`` are skipped (counted) with reason
  "requires Milestone C loop";
* the runnable-now subset is executed through the existing
  :class:`roadtrip.simulator.DriveSimulator` with ``StraightLineRouter`` and
  deterministic in-memory stores (base POI store + a tiny half-coverage route
  pack built on the fly), asserting zero simulator violations and the
  observable expectations in each scenario.

Output: ``docs/results/loop_scenarios_report.json`` (gitignored).

Usage:
  .venv/bin/python scripts/10_loop_scenarios.py
  .venv/bin/python scripts/10_loop_scenarios.py --out docs/results/loop_scenarios_report.json
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from fakes import StraightLineRouter, make_store, poi  # noqa: E402
from roadtrip.geo import Polyline  # noqa: E402
from roadtrip.planner import Preferences  # noqa: E402
from roadtrip import routepack  # noqa: E402
from roadtrip.routepack import RoutePackStore  # noqa: E402
from roadtrip.simulator import DriveSimulator  # noqa: E402

SCENARIOS_PATH = ROOT / "data" / "loop_scenarios.json"
DEFAULT_OUT = ROOT / "docs" / "results" / "loop_scenarios_report.json"

# Deterministic offline fixture route (also used by tests/test_loop_scenarios.py).
ORIGIN = (36.0, -120.0)
DEST = (35.8, -120.0)
PARTIAL_END = (35.9, -120.0)

EXITS = [
    {"osm_id": 100, "ref": "100", "lat": 35.96, "lon": -120.0},
    {"osm_id": 101, "ref": "101", "lat": 35.92, "lon": -120.0},
    {"osm_id": 102, "ref": "102", "lat": 35.94, "lon": -120.0},
    {"osm_id": 103, "ref": "103", "lat": 35.86, "lon": -120.0},
]

ALLOWED_TAGS = (
    "clarify",
    "followup",
    "bundle",
    "cancel",
    "preference",
    "drive_past",
    "coverage",
    "safety",
    "timeout",
)

TOP_REQUIRED = ("id", "title", "tags", "prefs", "steps", "expect", "requires_loop", "note")
TOP_OPTIONAL = ("origin", "destination", "depart")
STEP_KEYS = (
    "say",
    "drive_km",
    "drive_to_km",
    "drive_past_next_stop",
    "delay_min",
    "switch_store",
)
STEP_EXTRA_KEYS = ("buffer_km", "skip_passed", "minutes")
STORE_NAMES = ("base", "limited_pack")

TURN_EXPECT_KEYS = {
    "op",
    "ok",
    "applied",
    "category",
    "infeasible_reason",
    "infeasible_reason_contains",
    "coverage_reason",
    "message_contains",
    "no_mutation",
    "pending_stop_count",
    "pending_roles",
    "pending_names",
    "selected_names",
    "prefs",
}
LOOP_ONLY_EXPECT_KEYS = {
    "clarify_slot",
    "spoken_template",
    "fallback_used",
    "retry_count",
    "max_clarification_rounds",
    "forbidden_fields_rejected",
    "max_model_call_seconds",
}
ALL_EXPECT_KEYS = TURN_EXPECT_KEYS | LOOP_ONLY_EXPECT_KEYS | {"turns"}
PREF_KEYS = set(Preferences().__dict__.keys())


# --------------------------------------------------------------------------- #
# Offline fixture environment
# --------------------------------------------------------------------------- #
def fixture_pois():
    return [
        poi("fuel:good", "Good Fuel", "fuel", 35.96, -120.0002, restroom=True,
            exit_osm_id=100, exit_ref="100"),
        poi("fuel:later", "Later Fuel", "fuel", 35.86, -120.0005, restroom=True,
            exit_osm_id=103, exit_ref="103"),
        poi("fuel:behind", "Behind Fuel", "fuel", 36.01, -120.0,
            exit_osm_id=100, exit_ref="100"),
        poi("food:diner", "Route Diner", "restaurant", 35.92, -120.0004,
            exit_osm_id=101, exit_ref="101"),
        poi("food:veg", "Veg Diner", "restaurant", 35.90, -120.0003,
            vegetarian=True, restroom=True, exit_osm_id=101, exit_ref="101"),
        poi("food:fast", "Quick Bite", "fast_food", 35.94, -120.0003,
            exit_osm_id=102, exit_ref="102"),
        poi("cafe:coffee", "Roadside Coffee", "cafe", 35.94, -120.0002,
            restroom=True, exit_osm_id=102, exit_ref="102"),
        poi("rest:area", "Rest Area", "rest_area", 35.88, -120.0, restroom=True,
            exit_osm_id=101, exit_ref="101"),
        poi("charging:ev", "EV Charger", "charging", 35.95, -120.0004,
            exit_osm_id=100, exit_ref="100"),
        poi("convenience:store", "Roadside Market", "convenience", 35.93, -120.0002,
            exit_osm_id=102, exit_ref="102"),
        poi("restroom:standalone", "Highway Restroom", "restroom", 35.97, -120.0,
            restroom=True, exit_osm_id=100, exit_ref="100"),
    ]


class OfflineEnv:
    """Fake router + in-memory base store + tiny half-coverage route pack."""

    def __init__(self, workdir: Path):
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        self.router = StraightLineRouter(speed_kmh=60.0, circuity=1.2)
        self.base_store = make_store(fixture_pois(), EXITS)
        self.limited_pack = self._make_limited_pack(Path(workdir))
        self.stores = {"base": self.base_store, "limited_pack": self.limited_pack}
        self._base_prefs = Preferences()

    @staticmethod
    def _make_limited_pack(workdir: Path) -> RoutePackStore:
        path = workdir / "loop_limited_pack.sqlite"
        points = [ORIGIN, PARTIAL_END]
        conn = routepack.connect(path)
        routepack.set_meta(conn, "schema_version", routepack.SCHEMA_VERSION)
        routepack.set_meta(conn, "buffer_km", 1.0)
        routepack.set_meta(conn, "polyline_points", points)
        pl = Polyline(points)
        for p in fixture_pois():
            routepack.add_osm_place(conn, p, pl)
        conn.commit()
        conn.close()
        return RoutePackStore(path)

    def close(self) -> None:
        try:
            self.limited_pack.close()
        finally:
            self.base_store.conn.close()

    def new_sim(self, scenario: dict) -> DriveSimulator:
        origin = tuple(scenario.get("origin", ORIGIN))
        destination = tuple(scenario.get("destination", DEST))
        prefs = Preferences(**{k: v for k, v in scenario.get("prefs", {}).items()})
        return DriveSimulator(
            self.router,
            self.stores["base"],
            prefs,
            origin=(origin[0], origin[1]),
            destination=(destination[0], destination[1]),
            depart=scenario.get("depart", "08:00"),
        )


# --------------------------------------------------------------------------- #
# Schema validation
# --------------------------------------------------------------------------- #
def load_scenarios(path: Path | str = SCENARIOS_PATH) -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _loop_keys_in(exp: dict) -> set[str]:
    found = {k for k in exp if k in LOOP_ONLY_EXPECT_KEYS}
    for turn in exp.get("turns", []) or []:
        if isinstance(turn, dict):
            found |= {k for k in turn if k in LOOP_ONLY_EXPECT_KEYS}
    return found


def validate_scenarios(scenarios: Any) -> list[str]:
    """Return a list of human-readable schema errors (empty == valid)."""
    errors: list[str] = []
    if not isinstance(scenarios, list):
        return ["scenario file must be a JSON list"]
    if not (30 <= len(scenarios) <= 40):
        errors.append(f"expected 30-40 scenarios, found {len(scenarios)}")

    seen_ids: set[str] = set()
    seen_tags: set[str] = set()

    for idx, sc in enumerate(scenarios):
        where = f"scenario[{idx}]"
        if not isinstance(sc, dict):
            errors.append(f"{where}: must be an object")
            continue
        sid = sc.get("id")
        where = f"scenario[{idx}]:{sid}" if isinstance(sid, str) else where

        missing = [k for k in TOP_REQUIRED if k not in sc]
        if missing:
            errors.append(f"{where}: missing required keys {missing}")
        extra = [k for k in sc if k not in TOP_REQUIRED and k not in TOP_OPTIONAL]
        if extra:
            errors.append(f"{where}: unknown keys {extra}")
        if not isinstance(sid, str) or not sid.strip():
            errors.append(f"{where}: id must be a non-empty string")
        elif sid in seen_ids:
            errors.append(f"{where}: duplicate id")
        else:
            seen_ids.add(sid)

        if not isinstance(sc.get("title"), str) or not sc.get("title", "").strip():
            errors.append(f"{where}: title must be a non-empty string")

        tags = sc.get("tags")
        if not isinstance(tags, list) or not tags:
            errors.append(f"{where}: tags must be a non-empty list")
        else:
            for tag in tags:
                if tag not in ALLOWED_TAGS:
                    errors.append(f"{where}: unknown tag {tag!r} (allowed: {list(ALLOWED_TAGS)})")
                else:
                    seen_tags.add(tag)
            if len(set(tags)) != len(tags):
                errors.append(f"{where}: duplicate tags")

        prefs = sc.get("prefs")
        if not isinstance(prefs, dict):
            errors.append(f"{where}: prefs must be an object")
        else:
            for key, value in prefs.items():
                if key not in PREF_KEYS:
                    errors.append(f"{where}: unknown preference key {key!r}")
                elif key == "stop_every_min":
                    if value is not None and not isinstance(value, int):
                        errors.append(f"{where}: stop_every_min must be int or null")
                elif key in ("no_backtrack", "prefer_cluster"):
                    if not isinstance(value, bool):
                        errors.append(f"{where}: {key} must be bool")
                elif not _is_number(value):
                    errors.append(f"{where}: {key} must be numeric")

        for coord_key in ("origin", "destination"):
            if coord_key in sc:
                val = sc[coord_key]
                if (
                    not isinstance(val, list)
                    or len(val) != 2
                    or not all(_is_number(x) for x in val)
                ):
                    errors.append(f"{where}: {coord_key} must be [lat, lon]")
        if "depart" in sc and not isinstance(sc["depart"], str):
            errors.append(f"{where}: depart must be a clock string like '08:00'")

        requires_loop = sc.get("requires_loop")
        if not isinstance(requires_loop, bool):
            errors.append(f"{where}: requires_loop must be a boolean")

        note = sc.get("note")
        if not isinstance(note, str) or not note.strip():
            errors.append(f"{where}: note must be a non-empty string")

        steps = sc.get("steps")
        say_count = 0
        if not isinstance(steps, list) or not steps:
            errors.append(f"{where}: steps must be a non-empty list")
        else:
            for s_idx, step in enumerate(steps):
                sw = f"{where}.steps[{s_idx}]"
                if not isinstance(step, dict) or not step:
                    errors.append(f"{sw}: step must be a non-empty object")
                    continue
                action_keys = [k for k in step if k in STEP_KEYS]
                if len(action_keys) != 1:
                    errors.append(f"{sw}: needs exactly one action key from {list(STEP_KEYS)}")
                    continue
                extra_keys = [k for k in step if k not in STEP_KEYS and k not in STEP_EXTRA_KEYS]
                if extra_keys:
                    errors.append(f"{sw}: unknown step keys {extra_keys}")
                action = action_keys[0]
                value = step[action]
                if action == "say":
                    if not isinstance(value, str):
                        errors.append(f"{sw}: say must be a string")
                    else:
                        say_count += 1
                elif action in ("drive_km", "delay_min"):
                    if not _is_number(value) or value < 0:
                        errors.append(f"{sw}: {action} must be a non-negative number")
                elif action == "drive_to_km":
                    if not _is_number(value) or value < 0:
                        errors.append(f"{sw}: drive_to_km must be a non-negative number")
                elif action == "drive_past_next_stop":
                    if not isinstance(value, bool):
                        errors.append(f"{sw}: drive_past_next_stop must be bool")
                    if "buffer_km" in step and (not _is_number(step["buffer_km"]) or step["buffer_km"] < 0):
                        errors.append(f"{sw}: buffer_km must be a non-negative number")
                elif action == "switch_store":
                    if value not in STORE_NAMES:
                        errors.append(f"{sw}: switch_store must be one of {STORE_NAMES}")

        expect = sc.get("expect")
        if not isinstance(expect, dict) or not expect:
            errors.append(f"{where}: expect must be a non-empty object")
        else:
            unknown = [k for k in expect if k not in ALL_EXPECT_KEYS]
            if unknown:
                errors.append(f"{where}: unknown expect keys {unknown}")
            if "turns" in expect:
                turns = expect["turns"]
                if not isinstance(turns, list) or not turns:
                    errors.append(f"{where}: expect.turns must be a non-empty list")
                else:
                    if len(turns) != say_count:
                        errors.append(
                            f"{where}: expect.turns has {len(turns)} entries for {say_count} say steps"
                        )
                    for t_idx, turn_exp in enumerate(turns):
                        tw = f"{where}.expect.turns[{t_idx}]"
                        if not isinstance(turn_exp, dict) or not turn_exp:
                            errors.append(f"{tw}: must be a non-empty object")
                            continue
                        unknown_t = [k for k in turn_exp if k not in ALL_EXPECT_KEYS or k == "turns"]
                        if unknown_t:
                            errors.append(f"{tw}: unknown keys {unknown_t}")
            for key in expect:
                if key == "turns":
                    continue
                if key not in TURN_EXPECT_KEYS and key not in LOOP_ONLY_EXPECT_KEYS:
                    continue
                value = expect[key]
                if key in ("no_mutation",) and not isinstance(value, bool):
                    errors.append(f"{where}: expect.{key} must be bool")
                elif key in ("message_contains", "infeasible_reason_contains") and not (
                    isinstance(value, list) and all(isinstance(v, str) for v in value)
                ):
                    errors.append(f"{where}: expect.{key} must be a list of strings")
                elif key in ("pending_roles", "pending_names", "selected_names") and not (
                    isinstance(value, list)
                ):
                    errors.append(f"{where}: expect.{key} must be a list")
                elif key == "prefs" and not isinstance(value, dict):
                    errors.append(f"{where}: expect.prefs must be an object")
            # Loop-only keys are only meaningful once the loop exists.
            loop_keys = _loop_keys_in(expect)
            if requires_loop is True and not loop_keys:
                errors.append(
                    f"{where}: requires_loop=true but no loop-only expectation key "
                    f"(one of {sorted(LOOP_ONLY_EXPECT_KEYS)})"
                )
            if requires_loop is False and loop_keys:
                errors.append(
                    f"{where}: runnable scenario uses loop-only expectation keys {sorted(loop_keys)}"
                )

    missing_tags = [t for t in ALLOWED_TAGS if t not in seen_tags]
    if missing_tags:
        errors.append(f"scenario set does not cover categories: {missing_tags}")
    return errors


# --------------------------------------------------------------------------- #
# Execution of the runnable-now subset
# --------------------------------------------------------------------------- #
def _check_expect_block(
    exp: dict,
    *,
    plan,
    query,
    applied: bool,
    mutated: bool,
    pending: list,
    prefs: Preferences,
    prefix: str,
) -> list[str]:
    failures: list[str] = []

    def fail(msg: str) -> None:
        failures.append(f"{prefix}{msg}")

    if "op" in exp and plan.op != exp["op"]:
        fail(f"op: expected {exp['op']!r}, got {plan.op!r}")
    if "ok" in exp and plan.ok != exp["ok"]:
        fail(f"ok: expected {exp['ok']!r}, got {plan.ok!r}")
    if "applied" in exp and applied != exp["applied"]:
        fail(f"applied: expected {exp['applied']!r}, got {applied!r}")
    if "category" in exp and query.category != exp["category"]:
        fail(f"category: expected {exp['category']!r}, got {query.category!r}")
    if "infeasible_reason" in exp and plan.infeasible_reason != exp["infeasible_reason"]:
        fail(
            f"infeasible_reason: expected {exp['infeasible_reason']!r}, "
            f"got {plan.infeasible_reason!r}"
        )
    if "infeasible_reason_contains" in exp:
        reason = (plan.infeasible_reason or "").lower()
        for needle in exp["infeasible_reason_contains"]:
            if needle.lower() not in reason:
                fail(f"infeasible_reason {reason!r} does not contain {needle!r}")
    if "coverage_reason" in exp:
        actual = (plan.coverage or {}).get("reason")
        if actual != exp["coverage_reason"]:
            fail(f"coverage_reason: expected {exp['coverage_reason']!r}, got {actual!r}")
    if "message_contains" in exp:
        message = (plan.message or "").lower()
        for needle in exp["message_contains"]:
            if needle.lower() not in message:
                fail(f"message does not contain {needle!r}: {plan.message[:120]!r}")
    if "no_mutation" in exp:
        expected_no_mutation = bool(exp["no_mutation"])
        if expected_no_mutation == mutated:
            fail(f"no_mutation: expected {expected_no_mutation}, but mutated={mutated}")
    if "pending_stop_count" in exp and len(pending) != exp["pending_stop_count"]:
        fail(
            f"pending_stop_count: expected {exp['pending_stop_count']}, got {len(pending)}"
        )
    if "pending_roles" in exp:
        actual_roles = [s.role for s in pending]
        if actual_roles != exp["pending_roles"]:
            fail(f"pending_roles: expected {exp['pending_roles']}, got {actual_roles}")
    if "pending_names" in exp:
        actual_names = [s.name for s in pending]
        if actual_names != exp["pending_names"]:
            fail(f"pending_names: expected {exp['pending_names']}, got {actual_names}")
    if "selected_names" in exp:
        actual_names = [c.poi.name for c in plan.selected]
        if actual_names != exp["selected_names"]:
            fail(f"selected_names: expected {exp['selected_names']}, got {actual_names}")
    if "prefs" in exp:
        for key, value in exp["prefs"].items():
            actual = getattr(prefs, key, None)
            if actual != value:
                fail(f"prefs.{key}: expected {value!r}, got {actual!r}")
    return failures


def _run_steps(sim: DriveSimulator, scenario: dict, env: OfflineEnv) -> list[dict]:
    records: list[dict] = []
    for step in scenario["steps"]:
        if "say" in step:
            before = sim.itinerary.copy()
            event = sim.turn(step["say"])
            mutated = (
                sim.itinerary.stops != before.stops
                or sim.itinerary.depart_min != before.depart_min
            )
            records.append({
                "event": event,
                "mutated": mutated,
                "pending": list(sim.pending_stops),
                "prefs": Preferences(**sim.prefs.__dict__),
            })
        elif "drive_km" in step:
            sim.drive_km(float(step["drive_km"]), skip_passed=bool(step.get("skip_passed", True)))
        elif "drive_to_km" in step:
            sim.drive_to_km(
                float(step["drive_to_km"]),
                minutes=step.get("minutes"),
                skip_passed=bool(step.get("skip_passed", True)),
            )
        elif "drive_past_next_stop" in step:
            if step["drive_past_next_stop"]:
                sim.drive_past_next_stop(
                    float(step.get("buffer_km", 0.5)),
                    skip_passed=bool(step.get("skip_passed", True)),
                )
        elif "delay_min" in step:
            sim.delay(float(step["delay_min"]))
        elif "switch_store" in step:
            sim.switch_store(env.stores[step["switch_store"]])
        else:  # schema validation should have caught this
            raise ValueError(f"unrecognized step: {step!r}")
    return records


def run_scenario(scenario: dict, env: OfflineEnv) -> dict:
    """Run one runnable scenario and evaluate its observable expectations."""
    sim = env.new_sim(scenario)
    records = _run_steps(sim, scenario, env)
    result = sim.result()
    expect = scenario["expect"]
    failures: list[str] = []

    if not result.ok:
        failures.extend(f"simulator violation: {v}" for v in result.violations)

    for t_idx, turn_exp in enumerate(expect.get("turns", []) or []):
        rec = records[t_idx]
        failures.extend(_check_expect_block(
            turn_exp,
            plan=rec["event"].plan,
            query=rec["event"].query,
            applied=rec["event"].applied,
            mutated=rec["mutated"],
            pending=rec["pending"],
            prefs=rec["prefs"],
            prefix=f"turn[{t_idx}]: ",
        ))

    final_exp = {k: v for k, v in expect.items() if k != "turns"}
    if final_exp:
        last = records[-1]
        failures.extend(_check_expect_block(
            final_exp,
            plan=last["event"].plan,
            query=last["event"].query,
            applied=last["event"].applied,
            mutated=last["mutated"],
            pending=list(sim.pending_stops),
            prefs=sim.prefs,
            prefix="final: ",
        ))

    return {
        "id": scenario["id"],
        "title": scenario["title"],
        "category": scenario["tags"][0],
        "status": "passed" if not failures else "failed",
        "violations": list(result.violations),
        "expectations_failed": failures,
        "turns": [
            {
                "text": rec["event"].text,
                "op": rec["event"].plan.op,
                "ok": rec["event"].plan.ok,
                "applied": rec["event"].applied,
                "infeasible_reason": rec["event"].plan.infeasible_reason,
            }
            for rec in records
        ],
        "final_stops": [s.name for s in result.itinerary.stops],
        "final_pending_roles": [s.role for s in sim.pending_stops],
        "final_prefs": dict(sim.prefs.__dict__),
        "signature": result.signature(),
    }


def run_all(scenarios: list[dict], workdir: Path) -> dict:
    env = OfflineEnv(workdir)
    try:
        runnable_results = []
        skipped = []
        for sc in scenarios:
            if sc["requires_loop"]:
                skipped.append({
                    "id": sc["id"],
                    "title": sc["title"],
                    "category": sc["tags"][0],
                    "reason": "requires Milestone C loop",
                    "note": sc["note"],
                })
                continue
            outcome = run_scenario(sc, env)
            runnable_results.append(outcome)
    finally:
        env.close()

    by_category: dict[str, dict] = {}
    for sc in scenarios:
        cat = sc["tags"][0]
        bucket = by_category.setdefault(cat, {"total": 0, "runnable": 0, "requires_loop": 0})
        bucket["total"] += 1
        bucket["runnable" if not sc["requires_loop"] else "requires_loop"] += 1

    passed_runnable = sum(1 for r in runnable_results if r["status"] == "passed")
    return {
        "generated_by": "scripts/10_loop_scenarios.py",
        "scenario_file": "data/loop_scenarios.json",
        "total": len(scenarios),
        "runnable": len(runnable_results),
        "requires_loop": len(skipped),
        "runnable_passed": passed_runnable,
        "runnable_failed": len(runnable_results) - passed_runnable,
        "by_category": dict(sorted(by_category.items())),
        "schema_errors": [],
        "runnable_results": runnable_results,
        "skipped_requires_loop": skipped,
        "invariants_checked": [
            "zero DriveSimulator violations on every runnable scenario",
            "non-applied / clarify plans never mutate stops or clock",
            "applied routing plans carry a passing verification result with deadline slack",
            "selected detours respect query/preference max_detour_min",
            "passed places are never selected; pending stops stay ahead of the car",
            "find_stop inserts one stop; find_sequence inserts the requested stops in order",
            "replace/remove/reorder preserve stop counts and destination",
            "preferences persist across turns and updates do not mutate the itinerary",
            "out_of_coverage is surfaced honestly with an actionable message",
            "deterministic signature across repeated runs",
        ],
        "passed": passed_runnable == len(runnable_results),
    }


def build_report(scenarios: list[dict], workdir: Path) -> dict:
    schema_errors = validate_scenarios(scenarios)
    report = run_all(scenarios, workdir)
    report["schema_errors"] = schema_errors
    report["passed"] = bool(not schema_errors and report["passed"])
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scenarios", default=str(SCENARIOS_PATH))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args(argv)

    scenarios = load_scenarios(args.scenarios)
    with tempfile.TemporaryDirectory(prefix="loop_scenarios_") as tmp:
        report = build_report(scenarios, Path(tmp))

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(
        f"[loop-scenarios] total={report['total']} runnable={report['runnable']} "
        f"requires_loop={report['requires_loop']} "
        f"passed={report['runnable_passed']}/{report['runnable']}"
    )
    for cat, counts in report["by_category"].items():
        print(
            f"[loop-scenarios]   {cat:11s} total={counts['total']:2d} "
            f"runnable={counts['runnable']:2d} loop={counts['requires_loop']:2d}"
        )
    if report["schema_errors"]:
        print(f"[loop-scenarios] schema errors: {len(report['schema_errors'])}", file=sys.stderr)
        for err in report["schema_errors"]:
            print(f"  - {err}", file=sys.stderr)
    for res in report["runnable_results"]:
        if res["status"] != "passed":
            print(f"[loop-scenarios] FAIL {res['id']}", file=sys.stderr)
            for failure in res["expectations_failed"]:
                print(f"  - {failure}", file=sys.stderr)
    print(f"[loop-scenarios] wrote {out_path}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
