"""Scenario benchmark harness.

Every scenario starts from a position along the corridor, optionally runs
"setup" utterances, then runs the main utterance through the deterministic
parser + planner. Results are judged independently of the planner's own
verification: hard constraints are re-derived from the structured query and
the plan's selected candidates.

For plain ``find_stop`` scenarios a naive "closest POI as the crow flies"
baseline is computed with the same candidate pool and Valhalla routing, so the
value of route-aware retrieval can be quantified instead of asserted.
"""

from __future__ import annotations

import json
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

from .config import corridor_path, data_dir
from .geo import bbox_expand_km, haversine_km
from .hours import clock_datetime, clock_from_minutes, evaluate_opening_hours, minutes_from_clock
from .models import Candidate, Itinerary, PlanResult, Query, Stop
from .parser import parse
from .planner import (
    CIRCUITY_FACTOR,
    Preferences,
    RoadTripPlanner,
    _route_itinerary,
    resolve_categories,
)
from .routing import RouteResult, ValhallaRouter
from .store import PoiStore


@dataclass
class PlannerContext:
    router: ValhallaRouter
    store: PoiStore
    corridor: dict
    base_route: RouteResult

    def origin_at(self, frac: float) -> tuple[float, float]:
        frac = max(0.0, min(1.0, frac))
        return self.base_route.polyline.point_at_km(frac * self.base_route.polyline.total_km)

    def itinerary(self, origin_frac: float, depart: str) -> Itinerary:
        o = self.origin_at(origin_frac)
        dest = self.corridor["end"]
        return Itinerary(
            stops=[
                Stop(name="Current position (I-5)", lat=o[0], lon=o[1], kind="origin"),
                Stop(name=dest["name"], lat=dest["lat"], lon=dest["lon"], kind="destination"),
            ],
            depart_min=minutes_from_clock(depart),
        )


def make_context(router: ValhallaRouter, store: PoiStore) -> PlannerContext:
    corridor = json.loads(corridor_path().read_text())
    base = router.route([(corridor["start"]["lat"], corridor["start"]["lon"]),
                         (corridor["end"]["lat"], corridor["end"]["lon"])])
    return PlannerContext(router=router, store=store, corridor=corridor, base_route=base)


def load_scenarios(path: str | Path | None = None) -> list[dict]:
    p = Path(path) if path else Path(__file__).resolve().parents[2] / "data" / "scenarios.json"
    return json.loads(p.read_text())


@dataclass
class ScenarioOutcome:
    id: str
    text: str
    ok: bool                     # plan.ok
    expected_ok: bool | None
    expectation_met: bool | None
    op: str
    intent_ok: bool | None       # parsed op/category match expectation
    violations: list[str] = field(default_factory=list)   # independent hard-constraint violations
    infeasible_reason: str | None = None
    latency_ms: float = 0.0
    detour_min: float | None = None
    baseline: dict | None = None
    message: str = ""
    verification_ok: bool | None = None
    checks: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def _effective_constraints(q: Query, prefs: Preferences) -> dict:
    max_detour = q.max_detour_min if q.max_detour_min is not None else prefs.default_max_detour_min
    return {
        "max_detour_min": max_detour,
        "no_backtrack": q.no_backtrack,
        "min_alternatives": q.min_alternatives,
        "require_vegetarian": bool(q.require_vegetarian),
        "require_restroom": bool(q.require_restroom),
        "lookahead_min": q.lookahead_min,
        "arrive_by_min": q.arrive_by_min,
        "category": q.category,
    }


def _check_selected(c: Candidate, cons: dict) -> list[str]:
    """Independently check a chosen candidate against the structured hard constraints."""
    out: list[str] = []
    if c.detour_min is None:
        return ["detour not computed"]
    if c.detour_min > cons["max_detour_min"] + 0.05:
        out.append(f"detour {c.detour_min:.2f} min > max {cons['max_detour_min']:.2f}")
    if cons["no_backtrack"] and c.along_km < 0.0:
        out.append(f"backtracks (-{c.along_km:.2f} km along route)")
    if cons["min_alternatives"] > 1 and (c.cluster_size or 1) < cons["min_alternatives"]:
        out.append(f"only {c.cluster_size or 1} option(s) at the exit, need {cons['min_alternatives']}")
    if cons["require_vegetarian"] and not (c.poi.vegetarian is True or c.poi.vegan is True):
        out.append("vegetarian requirement not verified")
    if cons["require_restroom"] and not any(f in ("restroom_here", "restroom_at_exit") for f in c.flags):
        out.append("restroom requirement not verified")
    if c.open_status == "closed":
        out.append("closed at predicted arrival")
    if cons["lookahead_min"] is not None and c.t_from_anchor_s is not None:
        if c.t_from_anchor_s / 60.0 > cons["lookahead_min"] + 0.05:
            out.append(f"arrival in {c.t_from_anchor_s / 60:.1f} min beyond look-ahead {cons['lookahead_min']}")
    return out


def naive_baseline(ctx: PlannerContext, itinerary: Itinerary, query: Query, prefs: Preferences) -> dict | None:
    """Closest POI to the current position (straight line), ignoring detour and backtracks."""
    if query.op != "find_stop":
        return None
    a, b = itinerary.stops[0], itinerary.stops[1]
    leg = ctx.router.route([(a.lat, a.lon), (b.lat, b.lon)])
    pl = leg.polyline
    frac = 1.0
    if query.lookahead_min is not None:
        frac = min(1.0, query.lookahead_min / max(leg.time_s / 60.0, 1e-3))
    window_end = pl.total_km * frac
    bbox = bbox_expand_km(pl.bbox_between(0.0, window_end), 3.0)
    cats = resolve_categories(query.category)
    pois = ctx.store.near(bbox, cats)
    cons = _effective_constraints(query, prefs)
    best = None
    for poi in pois:
        proj = pl.project(poi.lat, poi.lon)
        if proj.along_km > window_end + 0.05 or proj.offset_km > 6.0:
            continue
        d = haversine_km((a.lat, a.lon), (poi.lat, poi.lon))
        if best is None or d < best[0]:
            best = (d, poi, proj)
    if best is None:
        return {"found": False, "violations": ["no candidate in window"]}
    d, poi, proj = best
    mat = ctx.router.matrix(
        [(a.lat, a.lon), (poi.lat, poi.lon), (b.lat, b.lon)],
        [(a.lat, a.lon), (poi.lat, poi.lon), (b.lat, b.lon)],
    )
    t_ab = mat.time_s(0, 2)
    t_ap = mat.time_s(0, 1)
    t_pb = mat.time_s(1, 2)
    detour = None
    if None not in (t_ab, t_ap, t_pb):
        detour = max(0.0, (t_ap + t_pb - t_ab) / 60.0)
    violations = []
    if detour is not None and detour > cons["max_detour_min"] + 0.05:
        violations.append(f"detour {detour:.1f} min > {cons['max_detour_min']:.1f}")
    if proj.along_km < 0.05 and d > 0.3:
        violations.append("behind current position (backtrack)")
    if poi.opening_hours:
        st = evaluate_opening_hours(poi.opening_hours, clock_datetime(0, itinerary.depart_min + d / 60.0 * 60))
        if st.status == "closed":
            violations.append("closed")
    if query.require_vegetarian and not (poi.vegetarian is True or poi.vegan is True):
        violations.append("vegetarian not verified")
    if query.require_restroom and poi.restroom is not True and poi.category not in ("restroom", "rest_area"):
        violations.append("restroom not verified")
    if query.min_alternatives > 1:
        counts = ctx.store.cluster_counts(poi.exit_osm_id, cats) if poi.exit_osm_id else {}
        if sum(counts.values()) < query.min_alternatives:
            violations.append("not enough nearby alternatives")
    return {
        "found": True,
        "poi": f"{poi.name} ({poi.category})",
        "poi_id": poi.id,
        "distance_km": round(d, 2),
        "offset_km": round(proj.offset_km, 2),
        "along_km": round(proj.along_km, 2),
        "detour_min": None if detour is None else round(detour, 2),
        "violations": violations,
    }


def run_scenario(ctx: PlannerContext, sc: dict) -> ScenarioOutcome:
    prefs = Preferences()
    planner = RoadTripPlanner(ctx.router, ctx.store, prefs)
    itin = ctx.itinerary(float(sc.get("origin_frac", 0.0)), sc.get("depart", "08:00"))
    for text in sc.get("setup", []):
        res = planner.execute(itin, parse(text), apply=True)
        if res.ok and res.itinerary_after is not None:
            itin = res.itinerary_after
    query = parse(sc["text"])
    t0 = time.perf_counter()
    plan: PlanResult = planner.execute(itin, query, apply=True)
    latency = (time.perf_counter() - t0) * 1000

    cons = _effective_constraints(query, prefs)
    violations: list[str] = []
    if plan.ok:
        for c in plan.selected:
            violations.extend(_check_selected(c, cons))
        if plan.verification is not None and not plan.verification.ok:
            violations.extend(plan.verification.violations)
        if plan.verification is not None:
            for key, val in plan.verification.checks.items():
                if isinstance(val, dict) and val.get("slack_min", 0) < -1e-6:
                    violations.append(f"deadline missed ({key}: slack {val['slack_min']} min)")

    expect = sc.get("expect", {})
    expected_ok = expect.get("ok")
    intent_ok = None
    if "op" in expect:
        intent_ok = query.op == expect["op"]
        if "category" in expect and query.category != expect["category"]:
            intent_ok = False
    baseline = None
    if sc.get("baseline", True):
        try:
            baseline = naive_baseline(ctx, itin, query, prefs)
        except Exception as exc:  # noqa: BLE001
            baseline = {"found": False, "violations": [f"baseline error: {exc}"]}

    return ScenarioOutcome(
        id=sc["id"],
        text=sc["text"],
        ok=plan.ok,
        expected_ok=expected_ok,
        expectation_met=None if expected_ok is None else (plan.ok == expected_ok),
        op=plan.op,
        intent_ok=intent_ok,
        violations=violations,
        infeasible_reason=plan.infeasible_reason,
        latency_ms=round(latency, 1),
        detour_min=None if not plan.selected or plan.selected[0].detour_min is None else round(plan.selected[0].detour_min, 2),
        baseline=baseline,
        message=plan.message,
        verification_ok=None if plan.verification is None else plan.verification.ok,
    )


def summarize(outcomes: Sequence[ScenarioOutcome]) -> dict:
    n = len(outcomes)
    lat = sorted(o.latency_ms for o in outcomes)
    p50 = statistics.median(lat) if lat else 0.0
    p95 = lat[min(len(lat) - 1, int(round(0.95 * (len(lat) - 1))))] if lat else 0.0
    with_expect = [o for o in outcomes if o.expectation_met is not None]
    b_lines = [o for o in outcomes if o.baseline and o.baseline.get("found")]
    planner_ok = [o for o in outcomes if o.ok]
    return {
        "scenarios": n,
        "planner_ok": len(planner_ok),
        "planner_hard_constraint_violations": sum(1 for o in outcomes if o.violations),
        "scenarios_with_hard_violations": [o.id for o in outcomes if o.violations],
        "expectation_met": sum(1 for o in with_expect if o.expectation_met),
        "expectation_checked": len(with_expect),
        "intent_ok": sum(1 for o in outcomes if o.intent_ok),
        "intent_checked": sum(1 for o in outcomes if o.intent_ok is not None),
        "verification_failures": sum(1 for o in outcomes if o.verification_ok is False),
        "latency_ms_p50": round(p50, 1),
        "latency_ms_p95": round(p95, 1),
        "baseline_compared": len(b_lines),
        "baseline_with_violations": sum(1 for o in b_lines if o.baseline["violations"]),
        "baseline_violation_rate": round(
            sum(1 for o in b_lines if o.baseline["violations"]) / len(b_lines), 3
        ) if b_lines else None,
        "baseline_mean_detour_min": round(
            statistics.mean(o.baseline["detour_min"] for o in b_lines if o.baseline.get("detour_min") is not None), 2
        ) if any(o.baseline.get("detour_min") is not None for o in b_lines) else None,
        "planner_mean_detour_min": round(
            statistics.mean(o.detour_min for o in planner_ok if o.detour_min is not None), 2
        ) if any(o.detour_min is not None for o in planner_ok) else None,
    }


def format_table(outcomes: Sequence[ScenarioOutcome]) -> str:
    lines = []
    lines.append(f"{'scenario':28} {'op':14} {'ok':5} {'exp':4} {'viol':4} {'mins':>5} {'baseViol':>8}  message")
    for o in outcomes:
        bviol = "" if not o.baseline or not o.baseline.get("found") else str(len(o.baseline["violations"]))
        exp = "" if o.expectation_met is None else ("Y" if o.expectation_met else "N")
        msg = (o.message or "")[:90]
        lines.append(
            f"{o.id:28} {o.op:14} {str(o.ok):5} {exp:4} {len(o.violations):<4} {o.latency_ms:5.0f} {bviol:>8}  {msg}"
        )
    return "\n".join(lines)
