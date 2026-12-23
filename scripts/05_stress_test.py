#!/usr/bin/env python3
"""Deterministic stress and edge-case harness for the offline planner.

Runs against the real corridor data + Valhalla tiles (and, when present, the
route pack). It exercises randomized requests along the route, queued-stop
operations, parser invariants, coverage-boundary honesty, and error handling.
Every successful plan is independently re-checked against the structured hard
constraints; failures are reported instead of hidden.

Output: ``docs/results/stress_report.json`` (gitignored).

Usage:
  .venv/bin/python scripts/05_stress_test.py
  .venv/bin/python scripts/05_stress_test.py --pack data/prepared/routepack_i5.sqlite --cases 60
  .venv/bin/python scripts/05_stress_test.py --base-store --out docs/results/stress_report_base.json
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from roadtrip.bench import _effective_constraints, _check_selected, make_context  # noqa: E402
from roadtrip.config import corridor_path, data_dir, data_ready, poi_db_path, valhalla_config_path  # noqa: E402
from roadtrip.geo import bbox_expand_km, haversine_km  # noqa: E402
from roadtrip.hours import clock_from_minutes  # noqa: E402
from roadtrip.models import Itinerary, Query, Stop  # noqa: E402
from roadtrip.parser import parse  # noqa: E402
from roadtrip.planner import Preferences, RoadTripPlanner, _route_itinerary, resolve_categories  # noqa: E402
from roadtrip.routepack import RoutePackStore  # noqa: E402
from roadtrip.routing import ValhallaRouter  # noqa: E402
from roadtrip.store import PoiStore  # noqa: E402


CATEGORIES = ["fuel", "food", "cafe", "restroom", "rest_area", "convenience", "charging"]
DETOURS = [0.5, 1.0, 2.0, 3.0, 5.0, 8.0, 10.0, 15.0, None]
LOOKAHEADS = [10.0, 15.0, 20.0, 30.0, 45.0, 60.0, None]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _latlon_offset(point: tuple[float, float], bearing_deg: float, km: float) -> tuple[float, float]:
    """Approximate destination given start, bearing and distance."""
    lat, lon = point
    dlat = (km * math.cos(math.radians(bearing_deg))) / 110.574
    dlon = (km * math.sin(math.radians(bearing_deg))) / (111.320 * max(0.2, math.cos(math.radians(lat))))
    return (lat + dlat, lon + dlon)


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(p * (len(ordered) - 1)))))
    return ordered[idx]


def _pick_place(store, point: tuple[float, float], category: str, exclude: set[str] | None = None):
    """Find the nearest stored place matching the planner category to ``point``."""
    exclude = exclude or set()
    categories = resolve_categories(category)
    bbox = bbox_expand_km((point[0], point[1], point[0], point[1]), 20.0)
    pois = store.near(bbox, categories, limit=200)
    pois = [p for p in pois if p.id not in exclude]
    if not pois:
        return None
    return min(pois, key=lambda p: haversine_km(point, (p.lat, p.lon)))


def _check_success(res, query: Query, prefs: Preferences, store) -> list[str]:
    """Independently check a successful plan against hard constraints."""
    violations: list[str] = []
    cons = {
        "max_detour_min": query.max_detour_min if query.max_detour_min is not None else prefs.default_max_detour_min,
        "no_backtrack": query.no_backtrack,
        "min_alternatives": query.min_alternatives,
        "require_vegetarian": bool(query.require_vegetarian),
        "require_restroom": bool(query.require_restroom),
        "lookahead_min": query.lookahead_min,
        "arrive_by_min": query.arrive_by_min,
        "category": query.category,
    }
    if res.verification is not None and not res.verification.ok:
        violations.append("successful plan has verification.ok == False")
    if res.verification is not None:
        for key, val in res.verification.checks.items():
            if isinstance(val, dict) and "slack_min" in val and val["slack_min"] < -1e-6:
                violations.append(f"deadline missed ({key}: slack {val['slack_min']} min)")

    for c in res.selected:
        if c.detour_min is None:
            violations.append(f"{c.poi.id}: detour not computed")
            continue
        if c.detour_min > cons["max_detour_min"] + 0.05:
            violations.append(f"{c.poi.id}: detour {c.detour_min:.2f} > {cons['max_detour_min']:.2f}")
        if query.no_backtrack and c.along_km < -1e-6:
            violations.append(f"{c.poi.id}: backtracks ({c.along_km:.2f} km)")
        if query.min_alternatives > 1 and (c.cluster_size or 1) < query.min_alternatives:
            violations.append(f"{c.poi.id}: only {c.cluster_size or 1} options at exit")
        if query.require_vegetarian and not (c.poi.vegetarian is True or c.poi.vegan is True):
            violations.append(f"{c.poi.id}: hard vegetarian requirement not verified")
        if query.require_vegetarian and c.poi.source == "routepack" and c.poi.vegetarian_confidence != "verified":
            violations.append(f"{c.poi.id}: hard vegetarian satisfied by non-verified evidence")
        if query.require_restroom and not any(f in ("restroom_here", "restroom_at_exit") for f in c.flags):
            violations.append(f"{c.poi.id}: hard restroom requirement not satisfied")
        if c.open_status == "closed":
            violations.append(f"{c.poi.id}: open_status is closed")
        if query.lookahead_min is not None and c.t_from_anchor_s is not None:
            if c.t_from_anchor_s / 60.0 > query.lookahead_min + 0.05:
                violations.append(f"{c.poi.id}: outside lookahead ({c.t_from_anchor_s / 60:.1f} min)")
        if isinstance(store, RoutePackStore) and store.polyline is not None:
            if not store.point_covered(c.poi.lat, c.poi.lon, tolerance_km=2.0):
                violations.append(f"{c.poi.id}: selected place outside pack coverage")
    # extra independent check reused from the benchmark harness
    for c in res.selected:
        violations.extend(_check_selected(c, cons) if c.detour_min is not None else [])
    return violations


def _check_infeasible(res, on_route: bool, pack: bool) -> list[str]:
    violations: list[str] = []
    reason = res.infeasible_reason
    if not reason:
        return ["infeasible result has no infeasible_reason"]
    if reason == "out_of_coverage":
        if not isinstance(res.coverage, dict) or not res.coverage:
            violations.append("out_of_coverage without coverage details")
        if "online" not in res.message.lower() or "pack" not in res.message.lower():
            violations.append("out_of_coverage message is not actionable")
        if pack and on_route and res.coverage.get("reason") in ("stop_outside_pack", "leg_outside_pack"):
            violations.append(f"false out_of_coverage on an on-route itinerary ({res.coverage.get('reason')})")
    elif reason == "verification_failed":
        if res.verification is None:
            violations.append("verification_failed without verification details")
    if not pack and reason == "out_of_coverage":
        violations.append("base POI store reported out_of_coverage (no coverage envelope)")
    return violations


def _itinerary(origin: tuple[float, float], dest: tuple[float, float], depart_min: float, pending=()) -> Itinerary:
    return Itinerary(
        stops=[
            Stop("Current position", origin[0], origin[1], kind="origin"),
            *pending,
            Stop("Destination", dest[0], dest[1], kind="destination"),
        ],
        depart_min=depart_min,
    )


# --------------------------------------------------------------------------- #
# Parser edge-case invariants
# --------------------------------------------------------------------------- #
PARSER_CASES = [
    ("Find a stop with restrooms and vegetarian food.", {"op": "find_stop", "category": "food", "require_restroom": True, "require_vegetarian": True}),
    ("Find somewhere to eat with good vegetarian options.", {"op": "find_stop", "category": "food", "prefer_vegetarian": True}),
    ("Find a vegetarian restaurant nearby.", {"op": "find_stop", "category": "food", "require_vegetarian": True}),
    ("We'd like a vegetarian-friendly cafe.", {"op": "find_stop", "category": "cafe", "prefer_vegetarian": True}),
    ("Find a place with vegetarian options if possible.", {"op": "find_stop", "category": "food", "prefer_vegetarian": True}),
    ("Find a gas station about 20 minutes ahead without backtracking.", {"op": "find_stop", "category": "fuel", "lookahead_min": 20.0, "no_backtrack": True}),
    ("Find somewhere to eat in the next 45 minutes, no more than 10 minutes off the highway.", {"op": "find_stop", "category": "food", "lookahead_min": 45.0, "max_detour_min": 10.0}),
    ("Find a restroom ahead.", {"op": "find_stop", "category": "restroom"}),
    ("Find a rest stop ahead.", {"op": "find_stop", "category": "rest_area"}),
    ("Find an EV charging station.", {"op": "find_stop", "category": "charging"}),
    ("Replace our next stop with a gas station.", {"op": "replace_stop", "category": "fuel"}),
    ("Remove our next stop.", {"op": "remove_stop"}),
    ("Rearrange the stops so we eat first and get gas afterward.", {"op": "reorder_stops", "precedences": [("food", "fuel")]}),
    ("Let's eat first and get gas afterward.", {"op": "find_sequence"}),
    ("We need gas first, then food.", {"op": "find_sequence"}),
    ("Remember that we prefer stopping every two hours.", {"op": "set_preference", "preferences": {"stop_every_min": 120}}),
    ("Find something nice.", {"op": "clarify"}),
    ("We should probably take a break sometime soon.", {"op": "clarify"}),
    ("Find a stop with multiple nearby food options in case one is closed.", {"op": "find_stop", "category": "food", "min_alternatives": 2}),
    ("Find a well-equipped, preferably staffed rest stop.", {"op": "find_stop", "category": "rest_area", "prefer_staffed": True}),
]


def run_parser_checks() -> dict:
    failures = []
    for text, expected in PARSER_CASES:
        q = parse(text)
        for key, value in expected.items():
            actual = getattr(q, key)
            if key == "preferences":
                ok = all(actual.get(k) == v for k, v in value.items())
            else:
                ok = actual == value
            if not ok:
                failures.append({"text": text, "key": key, "expected": value, "actual": actual})
        if q.op == "find_stop" and q.require_vegetarian and q.prefer_vegetarian:
            failures.append({"text": text, "error": "both hard and soft vegetarian set"})
    return {"total": len(PARSER_CASES), "passed": len(PARSER_CASES) - len({f["text"] for f in failures}), "failures": failures}


# --------------------------------------------------------------------------- #
# Randomized route requests
# --------------------------------------------------------------------------- #
def random_query(rng: random.Random, index: int, depart_min: float, remaining_route_min: float) -> Query:
    # Stratify the first pass over categories/detours/lookaheads so a short run
    # still covers every category and both constraint types deterministically.
    category = CATEGORIES[index % len(CATEGORIES)]
    max_detour = DETOURS[index % len(DETOURS)] if index < len(DETOURS) else rng.choice(DETOURS)
    lookahead = LOOKAHEADS[index % len(LOOKAHEADS)] if index < len(LOOKAHEADS) else rng.choice(LOOKAHEADS)
    kind = index % 10  # sequence cases at indices 9, 19, 29, 39
    hard_veg = index % 13 in (0, 6)
    soft_veg = not hard_veg and index % 7 in (3, 5)
    if (hard_veg or soft_veg) and category not in ("food", "cafe"):
        category = "food"
    query = Query(
        op="find_stop",
        category=category,
        max_detour_min=max_detour,
        lookahead_min=lookahead,
        no_backtrack=True,
        stop_duration_min=rng.choice([None, 5.0, 10.0, 20.0]),
    )
    if index % 5 == 4:
        query.require_restroom = True
    if hard_veg:
        query.require_vegetarian = True
    elif soft_veg:
        query.prefer_vegetarian = True
    if index % 8 == 5:
        query.min_alternatives = 2
        query.prefer_cluster = True
    if index % 11 == 6:
        query.prefer_staffed = True
    if index % 4 in (1, 3):
        slack = [-25, 0, 15, 30, 60, 120][(index // 4) % 6]
        target = depart_min + remaining_route_min + slack
        query.arrive_by_min = int(round(target)) % (24 * 60)
    if kind == 9:
        # ordered two-stop request: food then fuel (or reverse)
        first, second = ("fuel", "food") if rng.random() < 0.5 else ("food", "fuel")
        base = dict(
            max_detour_min=max_detour,
            lookahead_min=lookahead,
            no_backtrack=True,
            arrive_by_min=query.arrive_by_min,
            prefer_vegetarian=query.prefer_vegetarian,
        )
        return Query(
            op="find_sequence",
            steps=[
                Query(op="find_stop", category=first, **base),
                Query(op="find_stop", category=second, **base),
            ],
            arrive_by_min=query.arrive_by_min,
        )
    return query


def run_random_cases(router, store, *, cases: int, seed: int, is_pack: bool) -> dict:
    rng = random.Random(seed)
    prefs = Preferences()
    planner = RoadTripPlanner(router, store, prefs)

    if is_pack and store.polyline is not None:
        base_route = router.route([
            store.polyline.points[0], store.polyline.points[-1],
        ])
        # Use the pack's pre-planned polyline for origin sampling so every
        # origin lies on the pack route even if the Valhalla call differs.
        polyline = store.polyline
        dest = polyline.points[-1]
    else:
        corridor = json.loads(corridor_path().read_text())
        start = (corridor["start"]["lat"], corridor["start"]["lon"])
        end = (corridor["end"]["lat"], corridor["end"]["lon"])
        base_route = router.route([start, end])
        polyline = base_route.polyline
        dest = end

    total_km = polyline.total_km
    base_min = base_route.time_s / 60.0
    latencies: list[float] = []
    failure_samples: list[dict] = []
    hard_violations: list[dict] = []
    ok_count = 0
    infeasible_reasons: dict[str, int] = {}
    out_of_coverage = 0
    verification_failures = 0
    likely_selected = 0
    hard_veg_cases = 0
    hard_veg_ok = 0
    soft_veg_cases = 0
    restroom_cases = 0
    sequence_cases = 0
    sequence_ok = 0
    coverage_false_positives = 0

    for i in range(cases):
        origin_frac = rng.uniform(0.0, 0.55)
        dest_frac = rng.choice([1.0, 1.0, 1.0, rng.uniform(max(origin_frac + 0.12, 0.65), 1.0)])
        origin = polyline.point_at_km(total_km * origin_frac)
        stop_dest = polyline.point_at_km(total_km * dest_frac) if dest_frac < 1.0 else dest
        depart_min = float(rng.randrange(6 * 60, 13 * 60 + 1, 15))
        remaining_route_min = max(15.0, base_min * (dest_frac - origin_frac))
        query = random_query(rng, i, depart_min, remaining_route_min)
        itin = _itinerary(origin, stop_dest, depart_min)

        t0 = time.perf_counter()
        res = planner.execute(itin, query, apply=True)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        latencies.append(elapsed_ms)

        if query.op == "find_sequence":
            sequence_cases += 1
        if query.require_vegetarian:
            hard_veg_cases += 1
        if query.prefer_vegetarian:
            soft_veg_cases += 1
        if query.require_restroom:
            restroom_cases += 1

        if res.ok:
            ok_count += 1
            if query.op == "find_sequence":
                sequence_ok += 1
            if query.require_vegetarian:
                hard_veg_ok += 1
            violations = _check_success(res, query, prefs, store)
            if query.op == "find_sequence":
                for step in query.steps:
                    violations.extend(_check_success_for_step(res, step, prefs, store))
            if violations:
                hard_violations.append({
                    "case": i,
                    "query": _query_summary(query),
                    "origin_frac": round(origin_frac, 3),
                    "dest_frac": round(dest_frac, 3),
                    "violations": violations[:8],
                    "message": res.message,
                })
            if any(
                c.poi.vegetarian_likely and c.poi.vegetarian is not True
                for c in res.selected
            ):
                likely_selected += 1
        else:
            reason = res.infeasible_reason or "unknown"
            infeasible_reasons[reason] = infeasible_reasons.get(reason, 0) + 1
            if reason == "out_of_coverage":
                out_of_coverage += 1
            if reason == "verification_failed":
                verification_failures += 1
            violations = _check_infeasible(res, on_route=True, pack=is_pack)
            if violations:
                if any("false out_of_coverage" in v for v in violations):
                    coverage_false_positives += 1
                hard_violations.append({
                    "case": i,
                    "query": _query_summary(query),
                    "origin_frac": round(origin_frac, 3),
                    "dest_frac": round(dest_frac, 3),
                    "violations": violations,
                    "message": res.message,
                })
            if len(failure_samples) < 12:
                failure_samples.append({
                    "case": i,
                    "query": _query_summary(query),
                    "reason": reason,
                    "message": res.message[:240],
                })

    total = cases
    return {
        "cases": total,
        "ok": ok_count,
        "infeasible": total - ok_count,
        "infeasible_reasons": dict(sorted(infeasible_reasons.items(), key=lambda kv: -kv[1])),
        "out_of_coverage_results": out_of_coverage,
        "verification_failures": verification_failures,
        "hard_constraint_violations": len(hard_violations),
        "hard_violation_samples": hard_violations[:10],
        "coverage_false_positives": coverage_false_positives,
        "soft_vegetarian_cases": soft_veg_cases,
        "soft_vegetarian_likely_selected": likely_selected,
        "hard_vegetarian_cases": hard_veg_cases,
        "hard_vegetarian_ok": hard_veg_ok,
        "restroom_cases": restroom_cases,
        "sequence_cases": sequence_cases,
        "sequence_ok": sequence_ok,
        "latency_ms": {
            "count": len(latencies),
            "mean": round(statistics.mean(latencies), 1) if latencies else 0.0,
            "p50": round(statistics.median(latencies), 1) if latencies else 0.0,
            "p95": round(_percentile(latencies, 0.95), 1),
            "max": round(max(latencies), 1) if latencies else 0.0,
        },
        "failure_samples": failure_samples,
    }


def _check_success_for_step(res, step: Query, prefs: Preferences, store) -> list[str]:
    """For sequence plans, re-check each selected candidate with its step query."""
    violations: list[str] = []
    for c in res.selected:
        if step.category is None:
            continue
        cats = {
            "food": ("restaurant", "fast_food", "cafe"),
            "fuel": ("fuel",),
        }.get(step.category, (step.category,))
        if c.poi.category not in cats:
            continue
        cons = {
            "max_detour_min": step.max_detour_min if step.max_detour_min is not None else prefs.default_max_detour_min,
            "no_backtrack": step.no_backtrack,
            "min_alternatives": step.min_alternatives,
            "require_vegetarian": bool(step.require_vegetarian),
            "require_restroom": bool(step.require_restroom),
            "lookahead_min": step.lookahead_min,
            "arrive_by_min": step.arrive_by_min,
            "category": step.category,
        }
        violations.extend(f"step {step.category}: {v}" for v in _check_selected(c, cons))
    return violations


def _query_summary(query: Query) -> dict:
    out = {
        "op": query.op,
        "category": query.category,
        "max_detour_min": query.max_detour_min,
        "lookahead_min": query.lookahead_min,
        "require_vegetarian": query.require_vegetarian,
        "prefer_vegetarian": query.prefer_vegetarian,
        "require_restroom": query.require_restroom,
        "min_alternatives": query.min_alternatives,
        "arrive_by_min": query.arrive_by_min,
    }
    if query.op == "find_sequence":
        out["steps"] = [s.category for s in query.steps]
    return out


# --------------------------------------------------------------------------- #
# Queued-stop operations (replace / remove / reorder)
# --------------------------------------------------------------------------- #
def run_queued_stop_cases(router, store, *, seed: int, is_pack: bool) -> dict:
    rng = random.Random(seed + 17)
    prefs = Preferences()
    planner = RoadTripPlanner(router, store, prefs)
    if is_pack and store.polyline is not None:
        polyline = store.polyline
        start = polyline.points[0]
        end = polyline.points[-1]
    else:
        corridor = json.loads(corridor_path().read_text())
        start = (corridor["start"]["lat"], corridor["start"]["lon"])
        end = (corridor["end"]["lat"], corridor["end"]["lon"])
        polyline = router.route([start, end]).polyline

    total_km = polyline.total_km
    mid1 = polyline.point_at_km(total_km * 0.35)
    mid2 = polyline.point_at_km(total_km * 0.55)
    p_fuel = _pick_place(store, mid1, "fuel")
    p_food = _pick_place(store, mid2, "food")
    if p_fuel is None or p_food is None:
        return {"skipped": "could not find queued-stop sample places in store"}

    stop1 = Stop(p_fuel.name, p_fuel.lat, p_fuel.lon, kind="stop", role="fuel", duration_min=5, poi_id=p_fuel.id)
    stop2 = Stop(p_food.name, p_food.lat, p_food.lon, kind="stop", role="food", duration_min=20, poi_id=p_food.id)
    origin = polyline.point_at_km(total_km * 0.10)
    base_itin = _itinerary(origin, end, 8 * 60, pending=[stop1, stop2])

    results = []
    violations: list[dict] = []

    def _run(name: str, query: Query, itin: Itinerary = base_itin):
        t0 = time.perf_counter()
        res = planner.execute(itin, query, apply=True)
        elapsed = (time.perf_counter() - t0) * 1000
        v: list[str] = []
        if res.ok and res.verification is not None and not res.verification.ok:
            v.append("verification false on success")
        if res.infeasible_reason == "out_of_coverage":
            v.append("false out_of_coverage on on-route queued itinerary")
        if res.ok and not res.itinerary_after:
            v.append("ok without itinerary_after")
        if res.ok and res.verification is not None:
            for key, val in res.verification.checks.items():
                if isinstance(val, dict) and val.get("slack_min", 0) < -1e-6:
                    v.append(f"deadline missed ({key})")
        results.append({
            "name": name, "ok": res.ok, "reason": res.infeasible_reason,
            "latency_ms": round(elapsed, 1), "message": res.message[:220],
        })
        if v:
            violations.append({"name": name, "violations": v, "message": res.message[:300]})

    _run("remove_first_pending", Query(op="remove_stop"))
    _run("replace_first_with_fuel", Query(op="replace_stop", category="fuel", max_detour_min=10.0))
    _run("replace_first_with_food", Query(op="replace_stop", category="food", max_detour_min=5.0))
    _run("replace_inherits_role", Query(op="replace_stop", max_detour_min=10.0))
    _run("reorder_free", Query(op="reorder_stops"))
    _run("reorder_food_before_fuel", Query(op="reorder_stops", precedences=[("food", "fuel")]))
    for k in range(4):
        _run(
            f"reorder_with_deadline_{k}",
            Query(op="reorder_stops", precedences=[("food", "fuel")],
                  arrive_by_min=8 * 60 + int(120 + rng.choice([-90, -30, 60, 150]))),
        )

    # Edge operations with no pending stops / too many stops
    direct = _itinerary(origin, end, 8 * 60)
    res_rm = planner.execute(direct, Query(op="remove_stop"))
    res_rp = planner.execute(direct, Query(op="replace_stop", category="fuel"))
    if res_rm.ok or res_rm.infeasible_reason != "no_removable_stop":
        violations.append({"name": "remove_without_pending", "violations": [f"got {res_rm.infeasible_reason}"]})
    if res_rp.ok or res_rp.infeasible_reason != "no_replaceable_stop":
        violations.append({"name": "replace_without_pending", "violations": [f"got {res_rp.infeasible_reason}"]})

    many = [Stop(f"S{i}", polyline.point_at_km(total_km * (0.15 + 0.05 * i))[0],
                 polyline.point_at_km(total_km * (0.15 + 0.05 * i))[1], kind="stop", role="fuel")
            for i in range(8)]
    res_many = planner.execute(_itinerary(origin, end, 8 * 60, pending=many), Query(op="reorder_stops"))
    if res_many.ok or res_many.infeasible_reason != "too_many_stops":
        violations.append({"name": "reorder_too_many_stops", "violations": [f"got {res_many.infeasible_reason}"]})

    return {
        "cases": len(results) + 3,
        "ok": sum(1 for r in results if r["ok"]),
        "results": results,
        "hard_violations": len(violations),
        "violation_samples": violations[:10],
    }


# --------------------------------------------------------------------------- #
# Coverage boundary (route pack only)
# --------------------------------------------------------------------------- #
def run_coverage_cases(router, store, *, seed: int) -> dict:
    rng = random.Random(seed + 31)
    planner = RoadTripPlanner(router, store, Preferences())
    polyline = store.polyline
    total_km = polyline.total_km
    hits = 0
    fast_returns = 0
    violations: list[dict] = []
    latencies: list[float] = []
    n = 8
    for i in range(n):
        frac = rng.uniform(0.10, 0.80)
        anchor = polyline.point_at_km(total_km * frac)
        # Try bearings around the compass until the point is genuinely outside
        # the pack envelope (a bearing parallel to the highway can stay inside).
        base_bearing = rng.uniform(0, 360)
        far = None
        for attempt in range(24):
            bearing = (base_bearing + attempt * 17.0) % 360.0
            distance_km = store.buffer_km + rng.uniform(2.0, 18.0)
            candidate = _latlon_offset(anchor, bearing, distance_km)
            if polyline.project(*candidate).offset_km > store.buffer_km + 1.5:
                far = candidate
                break
        if far is None:
            violations.append({"case": i, "violations": ["harness could not generate an off-route point"]})
            continue
        stop_dest = polyline.points[-1]
        depart_min = 8 * 60.0
        if i % 3 == 0:
            itin = _itinerary(far, stop_dest, depart_min)          # off-route origin
        elif i % 3 == 1:
            itin = _itinerary(anchor, far, depart_min)             # off-route destination
        else:
            pending = [Stop("Off-route stop", far[0], far[1], kind="stop", role="fuel")]
            itin = _itinerary(anchor, stop_dest, depart_min, pending=pending)
        t0 = time.perf_counter()
        res = planner.execute(itin, Query(op="find_stop", category="fuel", max_detour_min=5.0))
        elapsed = (time.perf_counter() - t0) * 1000
        latencies.append(elapsed)
        if res.ok:
            violations.append({"case": i, "violations": ["expected out_of_coverage, got ok"]})
            continue
        if res.infeasible_reason != "out_of_coverage":
            violations.append({
                "case": i, "violations": [f"expected out_of_coverage, got {res.infeasible_reason}"],
                "message": res.message[:200],
            })
            continue
        hits += 1
        if res.coverage.get("reason") == "stop_outside_pack" and res.coverage.get("uncovered_stops"):
            pass
        else:
            violations.append({"case": i, "violations": ["coverage dict missing stop details"]})
        if elapsed < 50:
            fast_returns += 1
        if "online" not in res.message.lower():
            violations.append({"case": i, "violations": ["message not actionable"]})
    return {
        "cases": n,
        "out_of_coverage_hits": hits,
        "fast_gate_returns_ms": fast_returns,
        "latency_ms_max": round(max(latencies), 1) if latencies else 0.0,
        "violations": len(violations),
        "violation_samples": violations[:10],
    }


# --------------------------------------------------------------------------- #
# Deterministic odd/edge requests
# --------------------------------------------------------------------------- #
def run_edge_cases(router, store, *, is_pack: bool) -> dict:
    planner = RoadTripPlanner(router, store, Preferences())
    if is_pack and store.polyline is not None:
        polyline = store.polyline
        origin = polyline.point_at_km(polyline.total_km * 0.15)
        dest = polyline.points[-1]
    else:
        corridor = json.loads(corridor_path().read_text())
        origin = (corridor["start"]["lat"], corridor["start"]["lon"])
        dest = (corridor["end"]["lat"], corridor["end"]["lon"])
    itin = _itinerary(origin, dest, 8 * 60)
    failures = []

    def expect(name: str, res, reason: str):
        if res.infeasible_reason != reason:
            failures.append({"name": name, "expected": reason, "actual": res.infeasible_reason})

    expect("unsupported_op", planner.execute(itin, Query(op="teleport")), "unsupported_op")
    expect("clarify", planner.execute(itin, Query(op="clarify", clarify_reason="test")), "clarify")
    # category=None means "any category"; it should plan or fail honestly.
    res_any = planner.execute(itin, Query(op="find_stop", category=None))
    if not res_any.ok and res_any.infeasible_reason not in ("no_candidates", "verification_failed"):
        failures.append({"name": "category_none_means_any", "expected": "ok/no_candidates", "actual": res_any.infeasible_reason})

    one_stop = Itinerary(stops=[Stop("only", origin[0], origin[1], kind="origin")], depart_min=8 * 60)
    expect("no_pending_leg", planner.execute(one_stop, Query(op="find_stop", category="fuel")), "no_pending_leg")

    # Unknown category resolves to itself and finds nothing
    expect("unknown_category", planner.execute(itin, Query(op="find_stop", category="museum")), "no_candidates")

    # A tiny look-ahead may find fuel right at the origin, but any success
    # must actually respect the look-ahead window (never silently overshoot).
    res = planner.execute(itin, Query(op="find_stop", category="fuel", lookahead_min=0.5))
    if res.ok and any(
        c.t_from_anchor_s is not None and c.t_from_anchor_s / 60.0 > 0.5 + 0.05
        for c in res.selected
    ):
        failures.append({"name": "tiny_lookahead", "error": "selected candidate beyond lookahead"})

    # Dry run must not modify the itinerary
    res_dry = planner.execute(itin, parse("Find a gas station."), apply=False)
    if res_dry.itinerary_after is not itin or len(res_dry.itinerary_after.stops) != 2:
        failures.append({"name": "dry_run", "error": "itinerary modified on apply=False"})

    # Set preference updates prefs
    res_pref = planner.execute(itin, parse("Remember that we prefer stopping every two hours."))
    if not res_pref.ok or planner.prefs.stop_every_min != 120:
        failures.append({"name": "set_preference", "error": res_pref.message})

    return {"cases": 8, "failures": len(failures), "failure_samples": failures[:10]}


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", default=None, help="route pack SQLite (default: prepared routepack_i5.sqlite if present)")
    ap.add_argument("--base-store", action="store_true", help="use data/prepared/pois.sqlite instead of a route pack")
    ap.add_argument("--seed", type=int, default=20261222)
    ap.add_argument("--cases", type=int, default=40)
    ap.add_argument("--out", default=str(ROOT / "docs" / "results" / "stress_report.json"))
    args = ap.parse_args()

    if not data_ready():
        print("Prepared corridor data not found (run scripts/00..03).", file=sys.stderr)
        return 2

    if args.base_store:
        store = PoiStore(poi_db_path())
        is_pack = False
        store_label = str(poi_db_path())
    else:
        pack_path = Path(args.pack) if args.pack else (data_dir() / "routepack_i5.sqlite")
        if not pack_path.exists():
            print(f"Route pack not found: {pack_path}; run scripts/04_build_routepack.py or pass --base-store.", file=sys.stderr)
            return 2
        store = RoutePackStore(pack_path)
        is_pack = True
        store_label = str(pack_path)

    router = ValhallaRouter(valhalla_config_path())
    print(f"[stress] store: {store_label} ({'route pack' if is_pack else 'base POI store'}), seed={args.seed}, cases={args.cases}")

    t_start = time.perf_counter()
    parser_report = run_parser_checks()
    print(f"[stress] parser checks: {parser_report['passed']}/{parser_report['total']} passed")

    edge_report = run_edge_cases(router, store, is_pack=is_pack)
    print(f"[stress] edge cases: {edge_report['cases'] - edge_report['failures']}/{edge_report['cases']} passed")

    coverage_report = (
        run_coverage_cases(router, store, seed=args.seed)
        if is_pack and store.polyline is not None
        else {"skipped": "store has no coverage envelope"}
    )
    if "cases" in coverage_report:
        print(f"[stress] coverage checks: {coverage_report['out_of_coverage_hits']}/{coverage_report['cases']} correctly rejected as out_of_coverage")

    queued_report = run_queued_stop_cases(router, store, seed=args.seed, is_pack=is_pack)
    if "cases" in queued_report:
        print(f"[stress] queued-stop ops: {queued_report['ok']}/{queued_report['cases']} ok, violations={queued_report['hard_violations']}")

    random_report = run_random_cases(router, store, cases=args.cases, seed=args.seed, is_pack=is_pack)
    print(
        f"[stress] random cases: {random_report['ok']}/{random_report['cases']} ok, "
        f"hard violations={random_report['hard_constraint_violations']}, "
        f"p50={random_report['latency_ms']['p50']} ms, p95={random_report['latency_ms']['p95']} ms"
    )

    total_violations = (
        len(parser_report["failures"])
        + edge_report["failures"]
        + coverage_report.get("violations", 0)
        + queued_report.get("hard_violations", 0)
        + random_report["hard_constraint_violations"]
    )
    report = {
        "generated_by": "scripts/05_stress_test.py",
        "seed": args.seed,
        "store": {
            "path": store_label,
            "kind": "route_pack" if is_pack else "poi_store",
            "coverage_buffer_km": getattr(store, "buffer_km", None),
        },
        "elapsed_s": None,
        "parser": parser_report,
        "edge_cases": edge_report,
        "coverage_boundary": coverage_report,
        "queued_stop_ops": queued_report,
        "random_cases": random_report,
        "total_failures": total_violations,
        "passed": total_violations == 0,
    }
    report["elapsed_s"] = round(time.perf_counter() - t_start, 1)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2))
    print(f"[stress] wrote {out_path}  elapsed={report['elapsed_s']}s  total_failures={total_violations}")
    store.close()
    return 0 if total_violations == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
