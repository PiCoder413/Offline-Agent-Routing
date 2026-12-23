"""Scripted multi-turn drive simulator for deterministic regression testing.

The simulator models a trip as it evolves: a car moves along a pre-planned
route, the clock advances, and the driver issues utterances. Every plan is
applied to the evolving itinerary and checked against invariants that must hold
across turns:

* failed / clarify / don't-apply plans never mutate the itinerary;
* successful plans keep the current position and destination fixed, keep
  pending stop roles/order/durations consistent, and pass full re-route
  verification (deadlines and detours included);
* a place the car has already passed is never selected, and pending stops the
  car drives past are dropped when ``skip_passed`` is set;
* user preferences persist across turns;
* requests beyond a coverage envelope surface ``out_of_coverage`` honestly.

There is no driving physics, GPS noise or traffic model: movement is along the
route polyline at the route's average speed (or an explicit time advance).
The same harness can later be driven by an LLM parser, since turns accept
either raw text or an already-parsed :class:`~roadtrip.models.Query`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from .hours import clock_from_minutes, minutes_from_clock
from .models import Itinerary, PlanResult, Query, Stop
from .parser import parse
from .planner import DEFAULT_SERVICE_MIN, Preferences, RoadTripPlanner
from .routing import ValhallaRouter


@dataclass
class DriveEvent:
    """One simulated action (an utterance, a drive step, a delay or a store swap)."""

    index: int
    kind: str                       # utterance | drive | delay | switch_store
    text: str | None
    action: dict[str, Any] = field(default_factory=dict)
    at_clock: str | None = None
    at_clock_min: float | None = None
    position: tuple[float, float] | None = None
    position_km: float | None = None
    plan: PlanResult | None = None
    query: Query | None = None
    applied: bool = False
    skipped_stops: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        if self.kind == "utterance":
            return bool(self.plan and self.plan.ok)
        return not self.violations

    def signature(self) -> dict:
        """Stable, timing-free summary used for determinism checks."""
        return {
            "index": self.index,
            "kind": self.kind,
            "text": self.text,
            "clock": self.at_clock,
            "position_km": round(self.position_km, 4) if self.position_km is not None else None,
            "op": self.plan.op if self.plan else None,
            "ok": self.plan.ok if self.plan else None,
            "message": self.plan.message if self.plan else None,
            "infeasible_reason": self.plan.infeasible_reason if self.plan else None,
            "applied": self.applied,
            "skipped_stops": list(self.skipped_stops),
            "violations": list(self.violations),
        }


@dataclass
class DriveResult:
    events: list[DriveEvent]
    itinerary: Itinerary
    clock_min: float
    position_km: float
    violations: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations and all(not e.violations for e in self.events)

    @property
    def turns(self) -> list[DriveEvent]:
        return [e for e in self.events if e.kind == "utterance"]

    def signature(self) -> list[dict]:
        return [e.signature() for e in self.events]

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "clock": clock_from_minutes(self.clock_min),
            "position_km": round(self.position_km, 3),
            "stops": [s.name for s in self.itinerary.stops],
            "violations": self.violations,
            "events": [e.signature() for e in self.events],
        }


class DriveSimulator:
    """Stateful, deterministic multi-turn drive simulator."""

    def __init__(
        self,
        router: ValhallaRouter,
        store: Any,
        prefs: Preferences | None = None,
        *,
        origin: tuple[float, float] | None = None,
        destination: tuple[float, float] | None = None,
        depart: str | float = "08:00",
        itinerary: Itinerary | None = None,
    ):
        self.router = router
        self.store = store
        if itinerary is not None:
            self.itinerary = itinerary.copy()
        else:
            if origin is None or destination is None:
                raise ValueError("provide either itinerary or origin/destination")
            depart_min = (
                minutes_from_clock(depart) if isinstance(depart, str) else float(depart)
            )
            self.itinerary = Itinerary(
                stops=[
                    Stop("Current position", origin[0], origin[1], kind="origin"),
                    Stop("Destination", destination[0], destination[1], kind="destination"),
                ],
                depart_min=depart_min,
            )

        self.clock_min: float = float(self.itinerary.depart_min)
        self.base_route = self.router.route(
            [(self.itinerary.current.lat, self.itinerary.current.lon),
             (self.itinerary.destination.lat, self.itinerary.destination.lon)]
        )
        self.base_polyline = self.base_route.polyline
        self.base_min_per_km = (
            (self.base_route.time_s / 60.0) / max(self.base_polyline.total_km, 1e-6)
        )
        self.position_km = self.base_polyline.project(
            self.itinerary.current.lat, self.itinerary.current.lon
        ).along_km
        self.planner = RoadTripPlanner(self.router, self.store, prefs or Preferences())
        self._events: list[DriveEvent] = []

    # ------------------------------------------------------------------ #
    # Position / clock movement
    # ------------------------------------------------------------------ #
    @property
    def prefs(self) -> Preferences:
        return self.planner.prefs

    @property
    def position(self) -> tuple[float, float]:
        return self.itinerary.current.lat, self.itinerary.current.lon

    @property
    def pending_stops(self) -> list[Stop]:
        return self.itinerary.stops[1:-1]

    def _sync_current(self) -> None:
        pt = self.base_polyline.point_at_km(self.position_km)
        cur = self.itinerary.current
        cur.lat, cur.lon = pt
        self.itinerary.depart_min = self.clock_min

    def _prune_passed(self) -> list[str]:
        """Drop pending stops the car has already driven past."""
        skipped: list[str] = []
        keep: list[Stop] = [self.itinerary.current]
        for stop in self.itinerary.stops[1:-1]:
            proj = self.base_polyline.project(stop.lat, stop.lon)
            if proj.along_km < self.position_km - 0.05:
                skipped.append(stop.name)
            else:
                keep.append(stop)
        keep.append(self.itinerary.destination)
        if skipped:
            self.itinerary.stops = keep
        return skipped

    def _position_on_destination_side(self) -> bool:
        dest_proj = self.base_polyline.project(
            self.itinerary.destination.lat, self.itinerary.destination.lon
        )
        return dest_proj.along_km <= self.position_km + 0.05

    def drive_km(self, km: float, *, skip_passed: bool = True) -> DriveEvent:
        if km < 0:
            raise ValueError("drive_km cannot be negative")
        return self.drive_to_km(self.position_km + float(km), skip_passed=skip_passed)

    def drive_to_km(
        self,
        km: float,
        *,
        minutes: float | None = None,
        skip_passed: bool = True,
    ) -> DriveEvent:
        target = max(0.0, min(self.base_polyline.total_km, float(km)))
        if target < self.position_km - 1e-9:
            raise ValueError("the simulator only moves forward along the route")
        delta_km = target - self.position_km
        travel_min = delta_km * self.base_min_per_km if minutes is None else float(minutes)
        self.position_km = target
        self.clock_min += travel_min
        self._sync_current()
        skipped = self._prune_passed() if skip_passed else []
        ev = DriveEvent(
            index=len(self._events),
            kind="drive",
            text=None,
            action={"kind": "drive_to_km", "km": target, "minutes": round(travel_min, 3),
                    "skip_passed": skip_passed},
            at_clock=clock_from_minutes(self.clock_min),
            at_clock_min=self.clock_min,
            position=self.position,
            position_km=self.position_km,
            skipped_stops=skipped,
        )
        self._events.append(ev)
        return ev

    def drive_past_next_stop(
        self,
        buffer_km: float = 0.5,
        *,
        skip_passed: bool = True,
    ) -> DriveEvent:
        """Keep driving past the next pending stop (optionally dropping it)."""
        if not self.pending_stops:
            raise ValueError("there is no pending stop to drive past")
        nxt = self.pending_stops[0]
        proj = self.base_polyline.project(nxt.lat, nxt.lon)
        target = min(self.base_polyline.total_km, max(proj.along_km + buffer_km, self.position_km + 0.05))
        return self.drive_to_km(target, skip_passed=skip_passed)

    def delay(self, minutes: float) -> DriveEvent:
        """Advance the clock without moving (traffic, a long meal, a late start)."""
        if minutes < 0:
            raise ValueError("delay cannot be negative")
        self.clock_min += float(minutes)
        self.itinerary.depart_min = self.clock_min
        ev = DriveEvent(
            index=len(self._events),
            kind="delay",
            text=None,
            action={"kind": "delay", "minutes": float(minutes)},
            at_clock=clock_from_minutes(self.clock_min),
            at_clock_min=self.clock_min,
            position=self.position,
            position_km=self.position_km,
        )
        self._events.append(ev)
        return ev

    def switch_store(self, store: Any, *, router: ValhallaRouter | None = None) -> DriveEvent:
        """Swap the loaded store (e.g. hand off to the next route pack) mid-trip."""
        self.store = store
        if router is not None:
            self.router = router
        self.planner = RoadTripPlanner(self.router, self.store, self.planner.prefs)
        ev = DriveEvent(
            index=len(self._events),
            kind="switch_store",
            text=None,
            action={"kind": "switch_store", "store": getattr(store, "path", type(store).__name__)},
            at_clock=clock_from_minutes(self.clock_min),
            at_clock_min=self.clock_min,
            position=self.position,
            position_km=self.position_km,
        )
        self._events.append(ev)
        return ev

    # ------------------------------------------------------------------ #
    # Utterances
    # ------------------------------------------------------------------ #
    def turn(self, text_or_query: str | Query, *, apply: bool = True) -> DriveEvent:
        query = parse(text_or_query) if isinstance(text_or_query, str) else text_or_query
        before = self.itinerary.copy()
        plan = self.planner.execute(before, query, apply=apply)
        applied = bool(apply and plan.ok and plan.itinerary_after is not None)
        if applied:
            self.itinerary = plan.itinerary_after.copy()
        # A failed / dry-run plan must never move the itinerary.
        violations = self._check_turn(before, query, plan, apply=apply, applied=applied)
        ev = DriveEvent(
            index=len(self._events),
            kind="utterance",
            text=query.raw_text,
            action={"kind": "turn", "apply": apply},
            at_clock=clock_from_minutes(self.clock_min),
            at_clock_min=self.clock_min,
            position=self.position,
            position_km=self.position_km,
            plan=plan,
            query=query,
            applied=applied,
            violations=violations,
        )
        self._events.append(ev)
        return ev

    # ------------------------------------------------------------------ #
    # Invariants
    # ------------------------------------------------------------------ #
    def _check_turn(
        self,
        before: Itinerary,
        query: Query,
        plan: PlanResult,
        *,
        apply: bool,
        applied: bool,
    ) -> list[str]:
        out: list[str] = []
        if not applied:
            if self.itinerary.stops != before.stops or self.itinerary.depart_min != before.depart_min:
                out.append("non-applied plan mutated the itinerary")
            if query.op == "set_preference" and plan.ok:
                # Preferences may still update without changing the itinerary.
                for key, value in query.preferences.items():
                    if getattr(self.prefs, key, None) != value:
                        out.append(f"preference {key} was not persisted")
            return out

        after = self.itinerary
        # Position and clock never change inside a planning turn.
        if after.current.lat != before.current.lat or after.current.lon != before.current.lon:
            out.append("turn moved the current position")
        if after.depart_min != before.depart_min:
            out.append("turn changed the current clock")
        # Destination must survive untouched.
        dest_a, dest_b = before.destination, after.destination
        if (dest_a.name, dest_a.lat, dest_a.lon) != (dest_b.name, dest_b.lat, dest_b.lon):
            out.append("turn changed the destination")

        if query.op in ("find_stop", "find_sequence", "replace_stop", "remove_stop", "reorder_stops"):
            if plan.verification is None:
                out.append("routing plan has no verification result")
            elif not plan.verification.ok:
                out.append("plan reported ok but verification failed")
            if plan.verification is not None:
                for key, val in plan.verification.checks.items():
                    if isinstance(val, dict) and val.get("slack_min", 0) < -1e-6:
                        out.append(f"deadline missed after turn ({key})")

        # Selected candidates: detour bounds and never a place already passed.
        if query.op == "find_sequence":
            step_queries = list(query.steps)
        else:
            step_queries = [query] * len(plan.selected)
        for c, step_q in zip(plan.selected, step_queries):
            max_detour = (
                step_q.max_detour_min if step_q.max_detour_min is not None
                else self.prefs.default_max_detour_min
            )
            if c.detour_min is None or c.detour_min > max_detour + 0.05:
                out.append(f"selected {c.poi.name} exceeds max detour {max_detour:g} min")
            poi_proj = self.base_polyline.project(c.poi.lat, c.poi.lon)
            if poi_proj.offset_km < self.base_polyline.total_km and (
                poi_proj.along_km < self.position_km - 0.1
            ):
                out.append(f"selected already-passed place {c.poi.name}")

        # Pending stops must be ahead of the car and structurally valid.
        for stop in after.stops[1:-1]:
            proj = self.base_polyline.project(stop.lat, stop.lon)
            if proj.along_km < self.position_km - 0.1:
                out.append(f"pending stop {stop.name} is behind the current position")
            if stop.duration_min is None or stop.duration_min < 0:
                out.append(f"pending stop {stop.name} has an invalid duration")

        pending_before = before.stops[1:-1]
        pending_after = after.stops[1:-1]
        if query.op == "find_stop":
            if len(pending_after) != len(pending_before) + 1:
                out.append("find_stop did not insert exactly one stop")
            new_stop = after.stops[1]
            if new_stop.kind != "stop":
                out.append("inserted stop has the wrong kind")
            expected_cat = query.category or (plan.selected[0].poi.category if plan.selected else None)
            if expected_cat and new_stop.role != expected_cat:
                out.append(f"inserted stop role {new_stop.role!r} != {expected_cat!r}")
            if query.stop_duration_min is not None:
                if new_stop.duration_min != query.stop_duration_min:
                    out.append("inserted stop duration ignored stop_duration_min")
            elif plan.selected:
                expected_dur = DEFAULT_SERVICE_MIN.get(plan.selected[0].poi.category, 5.0)
                if new_stop.duration_min != expected_dur:
                    out.append("inserted stop duration does not match category default")
        elif query.op == "find_sequence":
            if len(pending_after) != len(pending_before) + len(query.steps):
                out.append("find_sequence did not insert the requested number of stops")
            for k, step in enumerate(query.steps):
                stop = after.stops[1 + k]
                if step.category and stop.role != step.category:
                    out.append(f"sequence stop {k + 1} role {stop.role!r} != {step.category!r}")
        elif query.op == "replace_stop":
            if len(after.stops) != len(before.stops):
                out.append("replace_stop changed the number of stops")
        elif query.op == "remove_stop":
            if len(after.stops) != len(before.stops) - 1:
                out.append("remove_stop did not remove exactly one stop")
        elif query.op == "reorder_stops":
            if len(after.stops) != len(before.stops):
                out.append("reorder_stops changed the number of stops")
            key = lambda s: (s.name, s.lat, s.lon, s.role)
            if sorted(map(key, pending_after)) != sorted(map(key, pending_before)):
                out.append("reorder_stops changed the set of pending stops")

        if query.op == "set_preference" and plan.ok:
            for key, value in query.preferences.items():
                if getattr(self.prefs, key, None) != value:
                    out.append(f"preference {key} was not persisted")
        return out

    # ------------------------------------------------------------------ #
    # Results
    # ------------------------------------------------------------------ #
    def result(self) -> DriveResult:
        violations: list[str] = []
        for ev in self._events:
            for v in ev.violations:
                violations.append(f"event {ev.index} ({ev.kind}): {v}")
        return DriveResult(
            events=list(self._events),
            itinerary=self.itinerary.copy(),
            clock_min=self.clock_min,
            position_km=self.position_km,
            violations=violations,
        )


def run_script(
    router: ValhallaRouter,
    store: Any,
    script: Sequence[dict],
    prefs: Preferences | None = None,
    *,
    origin: tuple[float, float] | None = None,
    destination: tuple[float, float] | None = None,
    depart: str | float = "08:00",
    itinerary: Itinerary | None = None,
    store_loader: Callable[[str], Any] | None = None,
) -> DriveResult:
    """Run a scripted drive and return all events plus aggregated violations.

    Script steps are dicts with one action key:

    * ``{"turn": "...", "apply": true}`` or ``{"query": Query(...)}``
    * ``{"drive_km": 10}`` / ``{"drive_to_km": 50}``
    * ``{"drive_past_next_stop": true, "buffer_km": 0.5}``
    * ``{"delay_min": 90}``
    * ``{"switch_store": store_or_path}`` (paths need ``store_loader``)
    """
    sim = DriveSimulator(
        router, store, prefs,
        origin=origin, destination=destination, depart=depart, itinerary=itinerary,
    )
    for step in script:
        if "turn" in step or "query" in step:
            sim.turn(step.get("turn", step.get("query")), apply=bool(step.get("apply", True)))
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
            target = step["switch_store"]
            if isinstance(target, str):
                if store_loader is None:
                    raise ValueError("switch_store path requires a store_loader callback")
                target = store_loader(target)
            sim.switch_store(target)
        else:
            raise ValueError(f"unrecognized script step: {step!r}")
    return sim.result()
