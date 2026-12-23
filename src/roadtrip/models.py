"""Core data models shared by the store, planner and parser."""

from __future__ import annotations

from dataclasses import dataclass, field

# Canonical POI categories used throughout the engine. Multiple raw OSM tags map
# onto one of these (see scripts/03_build_poi_db.py: CATEGORY_RULES).
CATEGORIES = (
    "fuel",
    "food",          # restaurants + fast food
    "restaurant",
    "fast_food",
    "cafe",
    "convenience",
    "restroom",
    "rest_area",
    "parking",
    "charging",
    "water",
)

# Categories a driver would accept when asking for something to "eat".
FOOD_CATEGORIES = ("food", "restaurant", "fast_food", "cafe")


@dataclass
class Poi:
    key: int | None
    id: str
    source: str
    name: str
    category: str
    lat: float
    lon: float
    opening_hours: str | None = None
    vegetarian: bool | None = None
    vegan: bool | None = None
    restroom: bool | None = None
    brand: str | None = None
    exit_osm_id: int | None = None
    exit_ref: str | None = None
    updated_at: str | None = None
    tags: dict[str, str] = field(default_factory=dict)
    # Provenance-aware stores (route packs) populate these; plain OSM stores leave them None/False.
    vegetarian_confidence: str | None = None   # verified | reported | likely | unknown
    vegetarian_likely: bool = False            # deterministic inference, never satisfies a hard constraint
    vegan_confidence: str | None = None
    restroom_confidence: str | None = None
    opening_hours_confidence: str | None = None


@dataclass
class Candidate:
    """A POI evaluated against a concrete insertion between two route anchors."""

    poi: Poi
    along_km: float
    offset_km: float
    coarse_detour_min: float | None = None
    detour_min: float | None = None       # exact marginal detour at the insertion point
    detour_km: float | None = None
    t_from_anchor_s: float | None = None  # routed time from the insertion anchor to the POI
    t_to_next_s: float | None = None      # routed time from the POI to the next anchor
    t_anchor_to_next_s: float | None = None
    arrival_clock: str | None = None      # predicted clock arrival after the previous stop
    open_status: str = "unknown"          # "open" | "closed" | "unknown" (at arrival)
    score: float | None = None
    flags: list[str] = field(default_factory=list)
    rejected_reason: str | None = None
    cluster_size: int | None = None       # same-category POIs in this exit's cluster
    cluster_id: int | None = None         # exit osm id / cluster key

    @property
    def detour_s(self) -> float | None:
        return None if self.detour_min is None else self.detour_min * 60.0


@dataclass
class Stop:
    name: str
    lat: float
    lon: float
    kind: str = "stop"                 # "origin" | "stop" | "destination"
    duration_min: float = 0.0          # time spent at the stop (fuel, meal, ...)
    role: str | None = None            # fuel | food | restroom | rest_area | ...
    poi_id: str | None = None
    arrive_by_min: int | None = None   # hard arrival deadline, minutes since midnight

    def copy(self) -> "Stop":
        return Stop(**self.__dict__)


@dataclass
class Itinerary:
    stops: list[Stop]
    depart_min: int = 8 * 60  # clock time at stops[0] (minutes since midnight)

    def copy(self) -> "Itinerary":
        return Itinerary(stops=[s.copy() for s in self.stops], depart_min=self.depart_min)

    @property
    def destination(self) -> Stop:
        return self.stops[-1]

    @property
    def current(self) -> Stop:
        return self.stops[0]

    @property
    def pending(self) -> list[Stop]:
        return self.stops[1:]


@dataclass
class Query:
    """Structured form of a driver request. Produced by ``parser.parse`` or built directly."""

    op: str = "find_stop"           # find_stop | replace_stop | remove_stop | reorder_stops | set_preference | clarify
    category: str | None = None
    lookahead_min: float | None = None
    max_detour_min: float | None = None
    no_backtrack: bool = True
    require_restroom: bool | None = None
    require_vegetarian: bool | None = None
    prefer_vegetarian: bool = False   # soft: may surface 'likely' places, labelled unverified
    min_alternatives: int = 1
    prefer_cluster: bool = False
    prefer_staffed: bool = False
    stop_duration_min: float | None = None
    arrive_by_min: int | None = None
    precedences: list[tuple[str, str]] = field(default_factory=list)
    preferences: dict = field(default_factory=dict)
    steps: list = field(default_factory=list)   # for op == "find_sequence": ordered Query steps
    raw_text: str | None = None
    clarify_reason: str | None = None


@dataclass
class Verification:
    ok: bool
    violations: list[str] = field(default_factory=list)
    checks: dict = field(default_factory=dict)
    route_time_s: float | None = None
    route_km: float | None = None
    arrival_clock: str | None = None


@dataclass
class PlanResult:
    ok: bool
    op: str
    message: str
    selected: list[Candidate] = field(default_factory=list)
    alternatives: list[Candidate] = field(default_factory=list)
    rejected_top: list[Candidate] = field(default_factory=list)
    itinerary_before: Itinerary | None = None
    itinerary_after: Itinerary | None = None
    verification: Verification | None = None
    infeasible_reason: str | None = None
    considered: int = 0
    timings_ms: dict[str, float] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    preferences_updated: dict = field(default_factory=dict)
    coverage: dict = field(default_factory=dict)   # populated when the store has a coverage envelope
