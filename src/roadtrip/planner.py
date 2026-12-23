"""Deterministic route-aware planner: retrieval, marginal detour, constraints, verification.

The planner is the product's core. It never generates geographic facts: every
time and distance comes from Valhalla (routed), every attribute from the local
POI store, and every hard constraint is re-checked on a full re-route of the
resulting itinerary before a plan is reported as successful.
"""

from __future__ import annotations

import itertools
import math
import time
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from .geo import Polyline, bbox_expand_km, haversine_km
from .hours import clock_datetime, clock_from_minutes, evaluate_opening_hours
from .models import (
    FOOD_CATEGORIES,
    Candidate,
    Itinerary,
    PlanResult,
    Poi,
    Query,
    Stop,
    Verification,
)
from .routing import RouteResult, ValhallaRouter
from .store import PoiStore

# --- tuning constants (documented in docs/DECISIONS.md) ---------------------
ACCESS_SPEED_KMH = 40.0     # effective speed of the off-corridor/ramp detour legs
CIRCUITY_FACTOR = 1.3       # straight-line -> road distance factor for coarse scoring
COARSE_SLACK = 1.6          # keep candidates whose coarse detour is <= slack * max_detour
MAX_MATRIX_CANDIDATES = 36  # top-N by coarse detour sent to the exact matrix
MAX_PERMUTED_STOPS = 7      # exact permutation search limit for reordering
DEFAULT_SERVICE_MIN = {
    "fuel": 5.0,
    "restaurant": 30.0,
    "fast_food": 12.0,
    "food": 20.0,
    "cafe": 10.0,
    "restroom": 5.0,
    "rest_area": 8.0,
    "convenience": 5.0,
    "parking": 2.0,
    "charging": 20.0,
    "water": 3.0,
}


@dataclass
class Preferences:
    """Persistent user preferences (structured, not learned)."""

    default_max_detour_min: float = 5.0
    no_backtrack: bool = True
    stop_every_min: int | None = None
    prefer_cluster: bool = True


def _is_staffed(poi: Poi) -> bool:
    """True only when the POI carries an explicit affirmative staffed tag."""
    return str(poi.tags.get("staffed", "")).strip().lower() in ("yes", "true", "1")


def _sample_polyline(polyline: Polyline, n: int = 12) -> list[tuple[float, float]]:
    """Evenly sample ``n`` points along a polyline for coverage checks."""
    total = polyline.total_km
    if total <= 0:
        return [polyline.points[0], polyline.points[-1]]
    return [polyline.point_at_km(total * i / (n - 1)) for i in range(n)]


_ROUTING_OPS = {"find_stop", "find_sequence", "replace_stop", "remove_stop", "reorder_stops"}
_COVERAGE_TOLERANCE_KM = 1.0


def resolve_categories(category: str | None) -> tuple[str, ...] | None:
    """Map a user-facing category to stored POI categories (None = any)."""
    if category is None:
        return None
    c = category.lower()
    if c in ("food", "eat", "meal"):
        return ("restaurant", "fast_food", "cafe")
    if c in ("coffee",):
        return ("cafe",)
    if c in ("gas", "fuel", "gas_station"):
        return ("fuel",)
    if c in ("restroom", "toilet", "toilets", "bathroom"):
        return ("restroom",)
    if c in ("rest_area", "rest_stop", "reststop"):
        return ("rest_area",)
    if c in ("convenience", "store"):
        return ("convenience",)
    if c in ("charging", "ev"):
        return ("charging",)
    return (c,)


@dataclass
class ItineraryRoute:
    route: RouteResult
    stop_along_km: list[float]
    arrivals_min: list[float]   # clock minutes (since midnight of day 0) at each stop
    elapsed_min: float

    def arrival_at(self, index: int) -> float:
        return self.arrivals_min[index]


def _route_itinerary(router: ValhallaRouter, itinerary: Itinerary) -> ItineraryRoute:
    """Route the whole itinerary and compute arrival clock minutes at each stop."""
    route = router.route([(s.lat, s.lon) for s in itinerary.stops])
    pl = route.polyline
    total_routed = max(sum(route.leg_dists_km), 1e-6)
    scale = pl.total_km / total_routed if total_routed else 1.0
    stop_along = [0.0]
    for d in route.leg_dists_km:
        stop_along.append(stop_along[-1] + d * scale)
    arrivals = [float(itinerary.depart_min)]
    clock = float(itinerary.depart_min)
    for i in range(len(itinerary.stops) - 1):
        clock += route.leg_times_s[i] / 60.0
        arrivals.append(clock)
        clock += itinerary.stops[i + 1].duration_min if i + 1 < len(itinerary.stops) - 1 else 0.0
    # Elapsed time to destination includes dwell time at intermediate stops.
    service = sum(s.duration_min for s in itinerary.stops[1:-1])
    elapsed = route.time_s / 60.0 + service
    return ItineraryRoute(route=route, stop_along_km=stop_along, arrivals_min=arrivals, elapsed_min=elapsed)


class RoadTripPlanner:
    def __init__(
        self,
        router: ValhallaRouter,
        store: PoiStore,
        prefs: Preferences | None = None,
    ):
        self.router = router
        self.store = store
        self.prefs = prefs or Preferences()

    # ------------------------------------------------------------------ #
    # Public entry point
    # ------------------------------------------------------------------ #
    def execute(self, itinerary: Itinerary, query: Query, apply: bool = True) -> PlanResult:
        if query.op in _ROUTING_OPS:
            blocked = self._coverage_gate(itinerary, query)
            if blocked is not None:
                return blocked
        if query.op == "find_stop":
            return self.find_stop(itinerary, query, apply=apply)
        if query.op == "find_sequence":
            return self.find_sequence(itinerary, query, apply=apply)
        if query.op == "replace_stop":
            return self.replace_stop(itinerary, query, apply=apply)
        if query.op == "remove_stop":
            return self.remove_stop(itinerary, query, apply=apply)
        if query.op == "reorder_stops":
            return self.reorder_stops(itinerary, query, apply=apply)
        if query.op == "set_preference":
            return self.set_preference(itinerary, query)
        if query.op == "clarify":
            return PlanResult(
                ok=False,
                op="clarify",
                message=f"Need clarification: {query.clarify_reason or 'request is ambiguous'}",
                itinerary_before=itinerary,
                itinerary_after=itinerary,
                infeasible_reason="clarify",
            )
        return PlanResult(
            ok=False,
            op=query.op,
            message=f"Unsupported operation: {query.op}",
            itinerary_before=itinerary,
            itinerary_after=itinerary,
            infeasible_reason="unsupported_op",
        )

    # ------------------------------------------------------------------ #
    # find_stop
    # ------------------------------------------------------------------ #
    def find_stop(
        self,
        itinerary: Itinerary,
        query: Query,
        *,
        apply: bool = True,
        target_index: int | None = None,
        itinerary_route: ItineraryRoute | None = None,
    ) -> PlanResult:
        timings: dict[str, float] = {}
        t_start = time.perf_counter()
        itin = itinerary.copy()
        target = target_index if target_index is not None else self._next_stop_index(itin)
        notes: list[str] = []

        if target < 1 or target > len(itin.stops) - 1:
            return PlanResult(False, "find_stop", "No pending leg to insert a stop into.",
                              itinerary_before=itinerary, itinerary_after=itinerary,
                              infeasible_reason="no_pending_leg")

        categories = resolve_categories(query.category)
        max_detour = query.max_detour_min if query.max_detour_min is not None else self.prefs.default_max_detour_min
        no_backtrack = query.no_backtrack

        anchor = itin.stops[target - 1]
        nxt = itin.stops[target]

        # --- arrival time at the anchor (from the full remaining route) ----
        if itinerary_route is None:
            itinerary_route = _route_itinerary(self.router, itin)
        arrival_anchor_min = itinerary_route.arrivals_min[target - 1] + (
            anchor.duration_min if target - 1 > 0 else 0.0
        )

        # --- leg route A -> B and its search window ------------------------
        t0 = time.perf_counter()
        leg = self.router.route([(anchor.lat, anchor.lon), (nxt.lat, nxt.lon)])
        timings["leg_route_ms"] = (time.perf_counter() - t0) * 1000
        leg_pl = leg.polyline
        leg_km = max(leg.dist_km, 1e-3)
        leg_min = max(leg.time_s / 60.0, 1e-3)
        leg_pl_total = max(leg_pl.total_km, 1e-3)
        window_end_km = leg_pl_total
        if query.lookahead_min is not None:
            frac = min(1.0, query.lookahead_min / leg_min)
            window_end_km = leg_pl_total * frac

        # --- coverage envelope: does this leg stay inside the loaded pack? --
        coverage_fn = getattr(self.store, "coverage_status", None)
        if coverage_fn is not None:
            leg_uncovered = coverage_fn(_sample_polyline(leg_pl, 12))
            if leg_uncovered:
                worst = max(leg_uncovered, key=lambda t: t[2])
                pack_buffer = getattr(self.store, "buffer_km", None)
                coverage = {
                    "covered": False,
                    "status": "out_of_coverage",
                    "reason": "leg_outside_pack",
                    "pack_buffer_km": pack_buffer,
                    "max_offset_km": worst[2],
                    "point": {"lat": worst[0], "lon": worst[1]},
                }
                timings["total_ms"] = (time.perf_counter() - t_start) * 1000
                return PlanResult(
                    ok=False,
                    op="find_stop",
                    message=(
                        "This leg goes beyond the loaded route pack "
                        f"(up to {worst[2]:.1f} km from the pre-planned route; "
                        f"pack buffer is {pack_buffer:g} km). Download an expanded route pack "
                        "for this area while online, then retry."
                    ),
                    itinerary_before=itinerary,
                    itinerary_after=itinerary,
                    infeasible_reason="out_of_coverage",
                    timings_ms=timings,
                    notes=notes,
                    coverage=coverage,
                )

        # Radius around the highway we bother to look at (coarse bound only).
        requested_radius_km = max(0.5, min(25.0, max_detour * 0.75 + 0.5))
        radius_km = requested_radius_km
        pack_radius = getattr(self.store, "coverage_radius_km", None)
        radius_capped = False
        if pack_radius is not None and radius_km > pack_radius:
            radius_km = pack_radius
            radius_capped = True
            notes.append(
                f"pack_coverage_limited: detour search radius {requested_radius_km:.1f} km "
                f"capped at loaded pack buffer {pack_radius:g} km"
            )
        bbox = bbox_expand_km(leg_pl.bbox_between(0.0, window_end_km), radius_km)

        # --- 1. spatial retrieval ------------------------------------------
        t0 = time.perf_counter()
        pois = self.store.near(bbox, categories)
        timings["poi_retrieval_ms"] = (time.perf_counter() - t0) * 1000

        # --- 2. geometric + attribute pre-filtering ------------------------
        t0 = time.perf_counter()
        cands: list[Candidate] = []
        rejected: list[Candidate] = []
        # Cluster counts are exit-level facts shared by every POI at an exit;
        # load them in one batch query instead of one query per POI.
        cluster_map: dict[int, dict[str, int]] = {}
        exit_ids = [p.exit_osm_id for p in pois if p.exit_osm_id is not None]
        if exit_ids and categories:
            bulk = getattr(self.store, "cluster_counts_many", None)
            if callable(bulk):
                cluster_map = bulk(exit_ids, categories)
        window_frac = window_end_km / leg_pl_total
        window_end_min = leg_min * window_frac
        window_end_clock = arrival_anchor_min + window_end_min

        for poi in pois:
            proj = leg_pl.project(poi.lat, poi.lon)
            c = Candidate(poi=poi, along_km=proj.along_km, offset_km=proj.offset_km)

            if proj.along_km >= leg_pl_total - 0.05 and nxt is not None:
                # At/after the next stop: this belongs to a later leg.
                c.rejected_reason = "beyond_next_stop"
                rejected.append(c)
                continue
            if proj.along_km > window_end_km + 0.05:
                c.rejected_reason = "beyond_lookahead"
                rejected.append(c)
                continue
            if no_backtrack and proj.along_km < 0.05:
                c.rejected_reason = "backtrack"
                rejected.append(c)
                continue
            if proj.offset_km > radius_km:
                c.rejected_reason = "outside_detour_radius"
                rejected.append(c)
                continue
            c.coarse_detour_min = (
                2.0 * proj.offset_km * CIRCUITY_FACTOR / ACCESS_SPEED_KMH * 60.0
            )
            if c.coarse_detour_min > max_detour * COARSE_SLACK + 1.0:
                c.rejected_reason = "coarse_detour_too_large"
                rejected.append(c)
                continue

            # hard attribute requirements (only verifiable facts satisfy a hard constraint)
            if query.require_vegetarian:
                if not (poi.vegetarian is True or poi.vegan is True):
                    if poi.vegetarian_likely:
                        c.rejected_reason = "vegetarian_likely_unverified"
                    elif poi.vegetarian is None and poi.vegan is None:
                        c.rejected_reason = "vegetarian_unknown"
                    else:
                        c.rejected_reason = "not_vegetarian"
                    rejected.append(c)
                    continue
            if query.require_restroom:
                ok = poi.restroom is True or poi.category in ("restroom", "rest_area")
                if not ok and poi.exit_osm_id is not None:
                    ok = self._exit_has_restroom(poi.exit_osm_id)
                if not ok:
                    c.rejected_reason = "restroom_unknown" if poi.restroom is None else "no_restroom"
                    rejected.append(c)
                    continue

            # cluster / alternatives
            c.cluster_id = poi.exit_osm_id
            c.cluster_size = self._cluster_size(poi, categories, cluster_map=cluster_map)
            if query.min_alternatives > 1 and (c.cluster_size or 1) < query.min_alternatives:
                c.rejected_reason = "too_few_alternatives"
                rejected.append(c)
                continue

            cands.append(c)
        timings["candidate_filter_ms"] = (time.perf_counter() - t0) * 1000

        n_retrieved = len(pois)
        notes.append(f"retrieved {n_retrieved} POIs in corridor window; {len(cands)} passed pre-filters")

        if not cands:
            if radius_capped and (
                n_retrieved == 0
                or any(c.rejected_reason == "outside_detour_radius" for c in rejected)
            ):
                coverage = {
                    "covered": False,
                    "status": "out_of_coverage",
                    "reason": "search_radius_capped",
                    "pack_buffer_km": pack_radius,
                    "requested_radius_km": round(requested_radius_km, 3),
                }
                res = self._infeasible(
                    itinerary, query, rejected, n_retrieved, timings,
                    reason="out_of_coverage", notes=notes, target=target,
                )
                res.message = (
                    "No candidates inside the loaded route pack buffer "
                    f"({pack_radius:g} km; requested search radius {requested_radius_km:.1f} km). "
                    "The detour may go beyond the loaded data; download an expanded route pack "
                    "while online, then retry."
                )
                res.coverage = coverage
                return res
            return self._infeasible(
                itinerary, query, rejected, n_retrieved, timings,
                reason=self._no_candidate_reason(rejected, max_detour),
                notes=notes, target=target,
            )

        # --- 3. coarse ranking then exact matrix (one call) ---------------
        cands.sort(key=lambda c: (c.coarse_detour_min or 1e9))
        shortlist = cands[:MAX_MATRIX_CANDIDATES]
        overflow = cands[MAX_MATRIX_CANDIDATES:]
        for c in overflow:
            c.rejected_reason = "coarse_rank_cutoff"
            rejected.append(c)

        t0 = time.perf_counter()
        anchor_loc = (anchor.lat, anchor.lon)
        next_loc = (nxt.lat, nxt.lon)
        cand_locs = [(c.poi.lat, c.poi.lon) for c in shortlist]
        # Only three kinds of cells are needed: anchor->candidate, candidate->next
        # and anchor->next. Two narrow matrices (~2N cells) are much cheaper than
        # one full (N+2)^2 matrix and return the same times/distances.
        mat_ac = self.router.matrix([anchor_loc], cand_locs + [next_loc])
        mat_cb = self.router.matrix(cand_locs, [next_loc]) if cand_locs else None
        timings["matrix_ms"] = (time.perf_counter() - t0) * 1000
        t_ab = mat_ac.time_s(0, len(cand_locs))
        d_ab = mat_ac.dist_km(0, len(cand_locs))
        if t_ab is None:
            return self._infeasible(
                itinerary, query, rejected, n_retrieved, timings,
                reason="leg_unroutable", notes=notes, target=target,
            )

        t0 = time.perf_counter()
        valid: list[Candidate] = []
        for i, c in enumerate(shortlist):
            t_ac = mat_ac.time_s(0, i)
            d_ac = mat_ac.dist_km(0, i)
            t_cb = mat_cb.time_s(i, 0) if mat_cb is not None else None
            d_cb = mat_cb.dist_km(i, 0) if mat_cb is not None else None
            if t_ac is None or t_cb is None:
                c.rejected_reason = "unroutable"
                rejected.append(c)
                continue
            c.t_from_anchor_s = t_ac
            c.t_to_next_s = t_cb
            c.t_anchor_to_next_s = t_ab
            c.detour_min = max(0.0, (t_ac + t_cb - t_ab) / 60.0)
            if d_ac is not None and d_cb is not None and d_ab is not None:
                c.detour_km = max(0.0, d_ac + d_cb - d_ab)

            # predicted arrival clock at the candidate (UTC-naive local clock)
            arr_min = arrival_anchor_min + t_ac / 60.0
            c.arrival_clock = clock_from_minutes(arr_min)
            if c.poi.opening_hours:
                status = evaluate_opening_hours(c.poi.opening_hours, clock_datetime(0, arr_min))
                c.open_status = status.status
                if status.status == "unknown":
                    c.flags.append("hours_unparsed")
            else:
                c.open_status = "unknown"
                c.flags.append("hours_missing")

            if c.detour_min > max_detour + 1e-6:
                c.rejected_reason = "detour_exceeds_max"
                rejected.append(c)
                continue
            if c.open_status == "closed":
                c.rejected_reason = "closed_at_arrival"
                rejected.append(c)
                continue

            if c.poi.vegetarian is True or c.poi.vegan is True:
                c.flags.append("vegetarian_verified")
            elif c.poi.vegetarian_likely:
                c.flags.append("vegetarian_likely_unverified")
            if c.poi.restroom is True or c.poi.category in ("restroom", "rest_area"):
                c.flags.append("restroom_here")
            elif c.cluster_id is not None and self._exit_has_restroom(c.cluster_id):
                c.flags.append("restroom_at_exit")
            if c.poi.exit_ref:
                c.flags.append(f"exit_{c.poi.exit_ref}")
            if c.poi.updated_at:
                c.flags.append(f"updated_{c.poi.updated_at[:10]}")

            c.score = self._score(c, query)
            valid.append(c)
        timings["scoring_ms"] = (time.perf_counter() - t0) * 1000

        if not valid:
            top_rejected = sorted(
                [c for c in rejected if c.detour_min is not None],
                key=lambda c: c.detour_min,
            )[:5]
            reason = self._no_candidate_reason(rejected, max_detour)
            res = self._infeasible(
                itinerary, query, rejected, n_retrieved, timings,
                reason=reason, notes=notes, target=target,
            )
            res.rejected_top = top_rejected
            return res

        if query.prefer_staffed and not any(_is_staffed(c.poi) for c in valid):
            notes.append("prefer_staffed: no shortlisted candidate has staffed=yes in local data; staffing unverified")

        valid.sort(key=lambda c: (c.score, -(c.cluster_size or 0), c.poi.name))
        selected = valid[0]
        alternatives = valid[1:6]

        if query.prefer_vegetarian:
            has_veg_evidence = any(
                c.poi.vegetarian is True or c.poi.vegan is True or c.poi.vegetarian_likely
                for c in valid
            )
            selected_likely_only = (
                selected.poi.vegetarian_likely
                and not (selected.poi.vegetarian is True or selected.poi.vegan is True)
            )
            if not has_veg_evidence:
                notes.append(
                    "prefer_vegetarian: no shortlisted candidate has vegetarian evidence in local data"
                )
            elif selected_likely_only:
                evidence = selected.poi.tags.get("vegetarian_evidence", "")
                notes.append(
                    "prefer_vegetarian: selected place has only unverified (likely) vegetarian evidence"
                    + (f" [{evidence}]" if evidence else "")
                )

        # --- 4. apply + verify ---------------------------------------------
        message = self._describe_selection(selected, query, max_detour)
        after = itin.copy()
        if apply:
            role = query.category or selected.poi.category
            duration = (
                query.stop_duration_min
                if query.stop_duration_min is not None
                else DEFAULT_SERVICE_MIN.get(selected.poi.category, 5.0)
            )
            new_stop = Stop(
                name=selected.poi.name,
                lat=selected.poi.lat,
                lon=selected.poi.lon,
                kind="stop",
                duration_min=duration,
                role=role,
                poi_id=selected.poi.id,
            )
            after.stops.insert(target, new_stop)
            t0 = time.perf_counter()
            verification = self._verify_insertion(
                itinerary, after, inserted_index=target, max_detour_min=max_detour,
                deadline_min=query.arrive_by_min,
            )
            timings["verify_ms"] = (time.perf_counter() - t0) * 1000
            if not verification.ok:
                return PlanResult(
                    ok=False,
                    op="find_stop",
                    message="Candidate computed but failed verification: " + "; ".join(verification.violations),
                    selected=[selected],
                    alternatives=alternatives,
                    rejected_top=rejected[:5],
                    itinerary_before=itinerary,
                    itinerary_after=itinerary,
                    verification=verification,
                    infeasible_reason="verification_failed",
                    considered=n_retrieved,
                    timings_ms=timings,
                    notes=notes,
                )
            message += f" New ETA: {verification.arrival_clock}."
        else:
            verification = None

        timings["total_ms"] = (time.perf_counter() - t_start) * 1000
        return PlanResult(
            ok=True,
            op="find_stop",
            message=message,
            selected=[selected],
            alternatives=alternatives,
            rejected_top=[],
            itinerary_before=itinerary,
            itinerary_after=after if apply else itinerary,
            verification=verification,
            considered=n_retrieved,
            timings_ms=timings,
            notes=notes,
        )

    # ------------------------------------------------------------------ #
    # find_sequence: ordered multi-stop requests ("eat first, then gas")
    # ------------------------------------------------------------------ #
    def find_sequence(self, itinerary: Itinerary, query: Query, *, apply: bool = True) -> PlanResult:
        t_start = time.perf_counter()
        itin = itinerary.copy()
        selected: list[Candidate] = []
        timings: dict[str, float] = {}
        for k, step in enumerate(query.steps):
            target = 1 + k  # right after the current position / previously inserted stops
            res = self.find_stop(itin, step, apply=True, target_index=target)
            timings[f"step{k + 1}_ms"] = res.timings_ms.get("total_ms", 0.0)
            if not res.ok:
                return PlanResult(
                    ok=False,
                    op="find_sequence",
                    message=f"Could not place stop {k + 1} of {len(query.steps)}: {res.message}",
                    selected=selected,
                    rejected_top=res.rejected_top,
                    itinerary_before=itinerary,
                    itinerary_after=itinerary,
                    verification=res.verification,
                    coverage=res.coverage,
                    infeasible_reason=res.infeasible_reason,
                    considered=res.considered,
                    timings_ms=timings,
                )
            itin = res.itinerary_after or itin
            selected.extend(res.selected)

        # Final gate: verify the complete modified itinerary end to end.
        t0 = time.perf_counter()
        ir = _route_itinerary(self.router, itin)
        verification = self._verify(itin, ir, deadline_min=query.arrive_by_min)
        timings["verify_ms"] = (time.perf_counter() - t0) * 1000
        timings["total_ms"] = (time.perf_counter() - t_start) * 1000

        described = " then ".join(
            f"{c.poi.name} (+{c.detour_min:.1f} min detour, exit {c.poi.exit_ref or '?'}, arrive {c.arrival_clock})"
            for c in selected
        )
        if not verification.ok:
            return PlanResult(
                ok=False,
                op="find_sequence",
                message=f"Proposed stops ({described}) fail verification: " + "; ".join(verification.violations),
                selected=selected,
                itinerary_before=itinerary,
                itinerary_after=itinerary,
                verification=verification,
                infeasible_reason="verification_failed",
                timings_ms=timings,
            )
        return PlanResult(
            ok=True,
            op="find_sequence",
            message=f"Planned: {described}. ETA at {itin.destination.name}: {verification.arrival_clock}.",
            selected=selected,
            itinerary_before=itinerary,
            itinerary_after=itin if apply else itinerary,
            verification=verification,
            timings_ms=timings,
        )

    # ------------------------------------------------------------------ #
    # replace / remove / reorder
    # ------------------------------------------------------------------ #
    def replace_stop(self, itinerary: Itinerary, query: Query, *, apply: bool = True) -> PlanResult:
        idx = self._next_stop_index(itinerary)
        old = itinerary.stops[idx]
        if old.kind == "destination":
            return PlanResult(False, "replace_stop", "There is no next stop to replace.",
                              itinerary_before=itinerary, itinerary_after=itinerary,
                              infeasible_reason="no_replaceable_stop")
        reduced = itinerary.copy()
        reduced.stops.pop(idx)
        q = Query(**{**query.__dict__})
        q.op = "find_stop"
        if q.category is None:
            # inherit the replaced stop's role, else look up its POI
            q.category = old.role
        if q.category is None and old.poi_id:
            poi = self.store.get(old.poi_id)
            if poi:
                q.category = poi.category
        res = self.find_stop(reduced, q, apply=apply, target_index=idx)
        res.op = "replace_stop"
        if res.ok:
            res.message = f"Replaced '{old.name}' with {res.selected[0].poi.name}. " + res.message
            res.itinerary_before = itinerary
        return res

    def remove_stop(self, itinerary: Itinerary, query: Query, *, apply: bool = True) -> PlanResult:
        idx = self._next_stop_index(itinerary)
        old = itinerary.stops[idx]
        if old.kind == "destination":
            return PlanResult(False, "remove_stop", "There is no pending stop to remove; the destination cannot be removed.",
                              itinerary_before=itinerary, itinerary_after=itinerary,
                              infeasible_reason="no_removable_stop")
        after = itinerary.copy()
        after.stops.pop(idx)
        t0 = time.perf_counter()
        ir = _route_itinerary(self.router, after)
        verification = self._verify(after, ir)
        timings = {"total_ms": (time.perf_counter() - t0) * 1000}
        destination = after.destination
        return PlanResult(
            ok=verification.ok,
            op="remove_stop",
            message=(
                f"Removed '{old.name}'. New ETA at {destination.name}: "
                f"{clock_from_minutes(ir.arrivals_min[-1])}."
            ),
            itinerary_before=itinerary,
            itinerary_after=after if apply else itinerary,
            verification=verification,
            infeasible_reason=None if verification.ok else "verification_failed",
            timings_ms=timings,
        )

    def reorder_stops(self, itinerary: Itinerary, query: Query, *, apply: bool = True) -> PlanResult:
        timings: dict[str, float] = {}
        t_start = time.perf_counter()
        itin = itinerary.copy()
        pending = itin.stops[1:-1]
        dest = itin.destination
        if len(pending) < 2:
            return PlanResult(False, "reorder_stops", "Fewer than two pending stops; nothing to reorder.",
                              itinerary_before=itinerary, itinerary_after=itinerary,
                              infeasible_reason="nothing_to_reorder")
        if len(pending) > MAX_PERMUTED_STOPS:
            return PlanResult(False, "reorder_stops",
                              f"{len(pending)} pending stops exceed the exact-search limit ({MAX_PERMUTED_STOPS}).",
                              itinerary_before=itinerary, itinerary_after=itinerary,
                              infeasible_reason="too_many_stops")

        deadline = query.arrive_by_min
        if deadline is None:
            deadline = dest.arrive_by_min

        locs = [(itin.current.lat, itin.current.lon)] + [(s.lat, s.lon) for s in pending] + [(dest.lat, dest.lon)]
        t0 = time.perf_counter()
        mat = self.router.matrix(locs, locs)
        timings["matrix_ms"] = (time.perf_counter() - t0) * 1000
        n = len(locs)

        # Validate all cells used later are routable.
        for i in range(n):
            for j in range(n):
                if i != j and mat.time_s(i, j) is None:
                    return PlanResult(False, "reorder_stops", "Some leg between stops is unroutable.",
                                      itinerary_before=itinerary, itinerary_after=itinerary,
                                      infeasible_reason="leg_unroutable")

        def precedence_ok(order: tuple[int, ...]) -> bool:
            for role_a, role_b in query.precedences:
                ia = [k for k, idx in enumerate(order) if pending[idx].role == role_a]
                ib = [k for k, idx in enumerate(order) if pending[idx].role == role_b]
                if ia and ib and max(ia) > min(ib):
                    return False
            return True

        def evaluate(order: tuple[int, ...]) -> tuple[float, list[float]]:
            """Return (arrival at destination in minutes, arrival at each stop)."""
            clock = float(itin.depart_min) + itin.current.duration_min
            prev_node = 0
            stop_arrivals: list[float] = []
            for idx in order:
                clock += mat.time_s(prev_node, idx + 1) / 60.0
                stop_arrivals.append(clock)
                clock += pending[idx].duration_min
                prev_node = idx + 1
            clock += mat.time_s(prev_node, n - 1) / 60.0
            return clock, stop_arrivals

        best_feasible: tuple[float, tuple[int, ...], list[float]] | None = None
        best_any: tuple[float, tuple[int, ...], list[float]] | None = None
        excluded_by_precedence = 0
        for order in itertools.permutations(range(len(pending))):
            if not precedence_ok(order):
                excluded_by_precedence += 1
                continue
            arrival, stop_arrivals = evaluate(order)
            if best_any is None or arrival < best_any[0]:
                best_any = (arrival, order, stop_arrivals)
            if deadline is not None and arrival > deadline + 1e-6:
                continue
            # per-stop deadlines
            if any(
                s.arrive_by_min is not None and a > self._abs_deadline(s.arrive_by_min, itin.depart_min)
                for s, a in zip(pending, stop_arrivals)
            ):
                continue
            if best_feasible is None or arrival < best_feasible[0]:
                best_feasible = (arrival, order, stop_arrivals)

        notes = [f"evaluated {math.factorial(len(pending)) - excluded_by_precedence} feasible-order permutations"]
        timings["search_ms"] = (time.perf_counter() - t0) * 1000

        if best_feasible is None:
            arrival, order, _ = best_any
            late = arrival - self._abs_deadline(deadline, itin.depart_min) if deadline is not None else None
            reason = (
                f"No ordering meets the arrival deadline; earliest possible arrival is "
                f"{clock_from_minutes(arrival)} ({late:.0f} min late)."
                if deadline is not None else "No feasible ordering."
            )
            return PlanResult(
                ok=False, op="reorder_stops", message=reason,
                itinerary_before=itinerary, itinerary_after=itinerary,
                infeasible_reason="deadline_infeasible",
                timings_ms=timings, notes=notes,
            )

        arrival, order, _ = best_feasible
        after = itin.copy()
        after.stops = [itin.current.copy()] + [pending[i].copy() for i in order] + [dest.copy()]
        t0 = time.perf_counter()
        ir = _route_itinerary(self.router, after)
        verification = self._verify(after, ir, deadline_min=deadline)
        timings["verify_ms"] = (time.perf_counter() - t0) * 1000
        timings["total_ms"] = (time.perf_counter() - t_start) * 1000
        order_names = " -> ".join(s.name for s in after.stops[1:-1])
        return PlanResult(
            ok=verification.ok,
            op="reorder_stops",
            message=f"Best order: {order_names}. ETA at {dest.name}: {clock_from_minutes(ir.arrivals_min[-1])}."
                    + (f" (deadline {clock_from_minutes(self._abs_deadline(deadline, itin.depart_min))})" if deadline is not None else ""),
            itinerary_before=itinerary,
            itinerary_after=after if apply else itinerary,
            verification=verification,
            infeasible_reason=None if verification.ok else "verification_failed",
            timings_ms=timings,
            notes=notes,
        )

    def set_preference(self, itinerary: Itinerary, query: Query) -> PlanResult:
        updated: dict = {}
        for key, value in query.preferences.items():
            if hasattr(self.prefs, key):
                setattr(self.prefs, key, value)
                updated[key] = value
        return PlanResult(
            ok=bool(updated),
            op="set_preference",
            message=("Remembered preference(s): " + ", ".join(f"{k}={v}" for k, v in updated.items()))
            if updated else "No recognised preference to update.",
            itinerary_before=itinerary,
            itinerary_after=itinerary,
            infeasible_reason=None if updated else "unknown_preference",
            preferences_updated=updated,
        )

    # ------------------------------------------------------------------ #
    # Verification gate
    # ------------------------------------------------------------------ #
    def _verify_insertion(
        self,
        before: Itinerary,
        after: Itinerary,
        *,
        inserted_index: int,
        max_detour_min: float,
        deadline_min: int | None = None,
    ) -> Verification:
        """Re-route the full modified itinerary and check hard constraints."""
        ir_after = _route_itinerary(self.router, after)
        v = self._verify(after, ir_after, deadline_min=deadline_min)

        # marginal detour measured on the real routes
        a = after.stops[inserted_index - 1]
        s = after.stops[inserted_index]
        b = after.stops[inserted_index + 1]
        try:
            r_as = self.router.route([(a.lat, a.lon), (s.lat, s.lon)])
            r_sb = self.router.route([(s.lat, s.lon), (b.lat, b.lon)])
            r_ab = self.router.route([(a.lat, a.lon), (b.lat, b.lon)])
            measured = max(0.0, (r_as.time_s + r_sb.time_s - r_ab.time_s) / 60.0)
            v.checks["measured_detour_min"] = round(measured, 3)
            if measured > max_detour_min + 0.05:  # 3 s tolerance for rounding
                v.ok = False
                v.violations.append(
                    f"measured detour {measured:.2f} min exceeds max {max_detour_min:.2f} min"
                )
        except Exception as exc:  # noqa: BLE001
            v.ok = False
            v.violations.append(f"detour verification failed: {exc}")
        return v

    def _verify(
        self,
        itinerary: Itinerary,
        ir: ItineraryRoute,
        *,
        deadline_min: int | None = None,
    ) -> Verification:
        violations: list[str] = []
        checks: dict = {}
        for i, stop in enumerate(itinerary.stops):
            if stop.arrive_by_min is not None:
                deadline = self._abs_deadline(stop.arrive_by_min, itinerary.depart_min)
                arrival = ir.arrivals_min[i]
                checks[f"arrive_by[{i}]"] = {
                    "stop": stop.name,
                    "arrival": clock_from_minutes(arrival),
                    "deadline": clock_from_minutes(deadline),
                    "slack_min": round(deadline - arrival, 1),
                }
                if arrival > deadline + 1e-6:
                    violations.append(
                        f"arrival at {stop.name} ({clock_from_minutes(arrival)}) is after deadline "
                        f"{clock_from_minutes(deadline)}"
                    )
        if deadline_min is not None:
            arrival = ir.arrivals_min[-1]
            deadline = self._abs_deadline(deadline_min, itinerary.depart_min)
            checks["destination_deadline"] = {
                "arrival": clock_from_minutes(arrival),
                "deadline": clock_from_minutes(deadline),
                "slack_min": round(deadline - arrival, 1),
            }
            if arrival > deadline + 1e-6:
                violations.append(
                    f"destination arrival {clock_from_minutes(arrival)} is after deadline "
                    f"{clock_from_minutes(deadline)}"
                )
        return Verification(
            ok=not violations,
            violations=violations,
            checks=checks,
            route_time_s=ir.route.time_s,
            route_km=ir.route.dist_km,
            arrival_clock=clock_from_minutes(ir.arrivals_min[-1]),
        )

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #
    @staticmethod
    def _abs_deadline(deadline_min: int, depart_min: int) -> float:
        """Deadlines before the departure clock are on the next day."""
        d = float(deadline_min)
        while d < depart_min:
            d += 24 * 60
        return d

    @staticmethod
    def _next_stop_index(itinerary: Itinerary) -> int:
        """Index of the next pending stop (or the destination) after the current position."""
        return 1

    def _cluster_size(
        self,
        poi: Poi,
        categories: Sequence[str] | None,
        *,
        cluster_map: dict[int, dict[str, int]] | None = None,
    ) -> int:
        """Number of same-category options at this POI's highway exit."""
        if poi.exit_osm_id is None:
            return 1
        cats = tuple(categories) if categories else ("fuel", "restaurant", "fast_food", "cafe")
        if cluster_map is not None:
            counts = cluster_map.get(poi.exit_osm_id, {})
        else:
            cache = getattr(self, "_cluster_cache", None)
            if cache is None:
                cache = self._cluster_cache = {}
            key = (poi.exit_osm_id, cats)
            if key not in cache:
                cache[key] = self.store.cluster_counts(poi.exit_osm_id, cats)
            counts = cache[key]
        return max(1, sum(counts.values()))

    def _exit_has_restroom(self, exit_osm_id: int) -> bool:
        if not hasattr(self, "_restroom_cache"):
            self._restroom_cache: dict[int, bool] = {}
        if exit_osm_id not in self._restroom_cache:
            checker = getattr(self.store, "exit_has_restroom", None)
            if callable(checker):
                self._restroom_cache[exit_osm_id] = bool(checker(exit_osm_id))
            else:
                rows = self.store.conn.execute(
                    "SELECT COUNT(*) FROM pois WHERE exit_osm_id = ? AND "
                    "(category IN ('restroom','rest_area') OR restroom = 1)",
                    (exit_osm_id,),
                ).fetchone()
                self._restroom_cache[exit_osm_id] = rows[0] > 0
        return self._restroom_cache[exit_osm_id]

    @staticmethod
    def _score(c: Candidate, query: Query) -> float:
        score = c.detour_min or 0.0
        if c.open_status == "unknown":
            score += 0.5
        if query.prefer_cluster or query.min_alternatives > 1:
            score -= 0.3 * min((c.cluster_size or 1) - 1, 3)
        if query.prefer_staffed and _is_staffed(c.poi):
            score -= 0.5
        if query.require_vegetarian and (c.poi.vegetarian is True or c.poi.vegan is True):
            score -= 0.2
        if query.prefer_vegetarian:
            if c.poi.vegetarian is True or c.poi.vegan is True:
                score -= 0.6
            elif c.poi.vegetarian_likely:
                score -= 0.35
        return score

    def _describe_selection(self, c: Candidate, query: Query, max_detour: float) -> str:
        poi = c.poi
        parts = [
            f"{poi.name} ({poi.category.replace('_', ' ')}, exit {poi.exit_ref or '?'})",
            f"+{c.detour_min:.1f} min detour",
            f"arrive {c.arrival_clock}",
        ]
        if c.cluster_size and c.cluster_size > 1:
            parts.append(f"{c.cluster_size - 1} other option(s) at this exit")
        if c.open_status == "open":
            parts.append("open at arrival (per posted hours)")
        elif c.open_status == "unknown":
            parts.append("opening hours unverified")
        if (
            poi.vegetarian_likely
            and not (poi.vegetarian is True or poi.vegan is True)
        ):
            parts.append("vegetarian options reported (unverified)")
        return "; ".join(parts) + "."

    def _coverage_gate(self, itinerary: Itinerary, query: Query) -> PlanResult | None:
        """Reject routing requests whose itinerary stops fall outside the pack envelope."""
        coverage_fn = getattr(self.store, "coverage_status", None)
        if coverage_fn is None:
            return None
        uncovered = coverage_fn([(s.lat, s.lon) for s in itinerary.stops])
        if not uncovered:
            return None
        offsets = {
            (round(lat, 6), round(lon, 6)): offset_km for lat, lon, offset_km in uncovered
        }
        offending = []
        for stop in itinerary.stops:
            key = (round(stop.lat, 6), round(stop.lon, 6))
            if key in offsets:
                offending.append({
                    "name": stop.name,
                    "lat": stop.lat,
                    "lon": stop.lon,
                    "offset_km": offsets[key],
                })
        pack_buffer = getattr(self.store, "buffer_km", None)
        coverage = {
            "covered": False,
            "status": "out_of_coverage",
            "reason": "stop_outside_pack",
            "pack_buffer_km": pack_buffer,
            "uncovered_stops": offending,
        }
        detail = ", ".join(
            f"{o['name']} ({o['offset_km']:.1f} km off the pre-planned route)" for o in offending
        )
        message = (
            f"Request goes beyond the loaded route pack: {detail}; the pack covers only "
            f"{pack_buffer:g} km around the pre-planned route (plus {_COVERAGE_TOLERANCE_KM:g} km tolerance). "
            "Download an expanded route pack for this area while online, then retry."
        )
        return PlanResult(
            ok=False,
            op=query.op,
            message=message,
            itinerary_before=itinerary,
            itinerary_after=itinerary,
            infeasible_reason="out_of_coverage",
            coverage=coverage,
        )

    def _no_candidate_reason(self, rejected: Sequence[Candidate], max_detour: float) -> str:
        counts: dict[str, int] = {}
        for c in rejected:
            counts[c.rejected_reason or "other"] = counts.get(c.rejected_reason or "other", 0) + 1
        if not counts:
            return "no_candidates"
        top = sorted(counts.items(), key=lambda kv: -kv[1])[:3]
        return "no_feasible_candidate (" + ", ".join(f"{k}: {v}" for k, v in top) + ")"

    def _infeasible(
        self,
        itinerary: Itinerary,
        query: Query,
        rejected: Sequence[Candidate],
        n_retrieved: int,
        timings: dict[str, float],
        *,
        reason: str,
        notes: Sequence[str],
        target: int,
    ) -> PlanResult:
        # offer the closest-to-feasible rejected candidate for an honest explanation
        relaxed = sorted(
            [c for c in rejected if c.detour_min is not None],
            key=lambda c: c.detour_min,
        )[:5]
        if relaxed:
            best = relaxed[0]
            detail = (
                f" Closest option: {best.poi.name} at +{best.detour_min:.1f} min detour"
                f" ({best.rejected_reason or 'rejected'})."
            )
        else:
            detail = ""
        return PlanResult(
            ok=False,
            op="find_stop",
            message=f"No stop satisfies the request within the hard constraints: {reason}.{detail}",
            rejected_top=relaxed,
            itinerary_before=itinerary,
            itinerary_after=itinerary,
            infeasible_reason=reason,
            considered=n_retrieved,
            timings_ms=timings,
            notes=list(notes),
        )
