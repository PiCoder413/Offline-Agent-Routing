"""Command-line interface: ``roadtrip info | ask | demo | bench``."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .config import corridor_path, data_dir, data_ready, poi_db_path, valhalla_config_path
from .hours import minutes_from_clock
from .models import Itinerary, Stop
from .parser import parse
from .planner import Preferences, RoadTripPlanner
from .routing import ValhallaRouter
from .store import PoiStore


def _latlon(text: str) -> tuple[float, float]:
    lat, lon = text.split(",")
    return float(lat), float(lon)


def _require_data() -> None:
    if not data_ready():
        print(
            "Prepared corridor data not found. Run scripts/00_setup.sh, then "
            "scripts/01_fetch_and_extract_osm.sh, 02_build_valhalla.py and 03_build_poi_db.py "
            f"(expected in {data_dir()}).",
            file=sys.stderr,
        )
        raise SystemExit(2)


def _load() -> tuple[ValhallaRouter, PoiStore]:
    _require_data()
    return ValhallaRouter(valhalla_config_path()), PoiStore(poi_db_path())


def cmd_info(_args) -> int:
    _require_data()
    store = PoiStore(poi_db_path())
    meta = store.meta()
    stats = store.stats()
    tiles = data_dir() / "valhalla"
    tile_files = list(tiles.rglob("*.gph")) if tiles.exists() else []
    tile_mb = sum(f.stat().st_size for f in tile_files) / 1e6 if tile_files else 0.0
    print("Prepared corridor data")
    print(f"  data dir      : {data_dir()}")
    for k in ("corridor_name", "source", "license", "built_at", "exit_assoc_radius_km"):
        if k in meta:
            print(f"  {k:14}: {meta[k]}")
    print(f"  POI database  : {poi_db_path().stat().st_size / 1e6:.1f} MB, {stats['pois']} POIs")
    print(f"  Valhalla tiles: {len(tile_files)} files, {tile_mb:.1f} MB")
    print(f"  motorway exits: {stats['exits']}")
    print("  POIs by category:")
    for cat, n in stats["by_category"].items():
        print(f"    {cat:14} {n}")
    print(f"  POIs with opening_hours: {stats['with_opening_hours']} ({stats['with_opening_hours'] / max(1, stats['pois']):.0%})")
    print(f"  POIs with vegetarian/vegan tag: {stats['with_vegetarian_tag']}")
    print(f"  POIs with restroom tag: {stats['with_restroom_tag']}")
    store.close()
    return 0


def _print_plan(res, q, verbose: bool = False) -> None:
    print(f"\n> {q.raw_text}")
    print(f"  parsed : {json.dumps({k: v for k, v in q.__dict__.items() if v not in (None, False, 1, [], {}) and k not in ('raw_text', 'steps')}, default=str)}")
    print(f"  result : {'OK' if res.ok else 'NO'} - {res.message}")
    if res.selected:
        for c in res.selected:
            print(f"  chosen : {c.poi.name} [{c.poi.category}] id={c.poi.id}")
            print(f"           along={c.along_km:.2f} km offset={c.offset_km:.2f} km "
                  f"detour={c.detour_min:.2f} min arrival={c.arrival_clock} "
                  f"cluster={c.cluster_size} flags={','.join(c.flags)}")
    for c in res.alternatives[:4]:
        print(f"  alt    : {c.poi.name} [{c.poi.category}] detour={c.detour_min:.2f} min "
              f"score={c.score:.2f} flags={','.join(c.flags)}")
    if res.verification:
        v = res.verification
        print(f"  verify : ok={v.ok} route={v.route_km:.1f} km arrival={v.arrival_clock} checks={json.dumps(v.checks)}")
    if verbose:
        print(f"  timings: {json.dumps({k: round(v, 1) for k, v in res.timings_ms.items()})}")
        print(f"  notes  : {res.notes}")
    if res.itinerary_after and res.itinerary_after is not res.itinerary_before:
        print("  stops  : " + " -> ".join(s.name for s in res.itinerary_after.stops))


def cmd_ask(args) -> int:
    router, store = _load()
    corridor = json.loads(corridor_path().read_text())
    origin = _latlon(args.origin) if args.origin else (corridor["start"]["lat"], corridor["start"]["lon"])
    dest = _latlon(args.dest) if args.dest else (corridor["end"]["lat"], corridor["end"]["lon"])
    itin = Itinerary(
        stops=[
            Stop(name="Current position", lat=origin[0], lon=origin[1], kind="origin"),
            Stop(name="Destination", lat=dest[0], lon=dest[1], kind="destination"),
        ],
        depart_min=minutes_from_clock(args.depart),
    )
    planner = RoadTripPlanner(router, store, Preferences(default_max_detour_min=args.max_detour))
    q = parse(args.text)
    t0 = time.perf_counter()
    res = planner.execute(itin, q, apply=not args.dry_run)
    res.timings_ms["wall_ms"] = (time.perf_counter() - t0) * 1000
    _print_plan(res, q, verbose=args.verbose)
    store.close()
    return 0 if res.ok else 1


def cmd_bench(args) -> int:
    from .bench import format_table, load_scenarios, make_context, run_scenario, summarize

    router, store = _load()
    ctx = make_context(router, store)
    scenarios = load_scenarios(args.scenarios)
    outcomes = []
    for sc in scenarios:
        outcome = run_scenario(ctx, sc)
        outcomes.append(outcome)
        print(f"  [{outcome.id}] {'ok' if outcome.ok else 'NO'}  {outcome.message[:100]}")
    print()
    print(format_table(outcomes))
    summary = summarize(outcomes)
    print()
    print(json.dumps(summary, indent=2))
    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"summary": summary, "outcomes": [o.as_dict() for o in outcomes]}, indent=2))
    store.close()
    return 0


def cmd_demo(args) -> int:
    router, store = _load()
    from .bench import make_context

    ctx = make_context(router, store)
    corridor = ctx.corridor
    origin = ctx.origin_at(0.18)
    itin = Itinerary(
        stops=[
            Stop(name="Current position (I-5)", lat=origin[0], lon=origin[1], kind="origin"),
            Stop(name=corridor["end"]["name"], lat=corridor["end"]["lat"], lon=corridor["end"]["lon"], kind="destination"),
        ],
        depart_min=minutes_from_clock("08:00"),
    )
    planner = RoadTripPlanner(router, store, Preferences())
    utterances = [
        "Find a gas station about 20 minutes ahead without backtracking.",
        "Find somewhere to eat, but don't take us more than 5 minutes off the highway.",
        "Find somewhere with multiple nearby food options in case one is closed.",
        "Let's eat first and get gas afterward.",
    ]
    for text in utterances:
        q = parse(text)
        res = planner.execute(itin, q, apply=True)
        _print_plan(res, q, verbose=True)
        if res.ok and res.itinerary_after is not None:
            itin = res.itinerary_after
    store.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="roadtrip", description="Offline road-trip intelligence POC")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("info", help="show prepared corridor dataset statistics")
    p.set_defaults(func=cmd_info)

    p = sub.add_parser("ask", help="ask a route-aware question from the current position")
    p.add_argument("text")
    p.add_argument("--origin", help="current position lat,lon (default: corridor start)")
    p.add_argument("--dest", help="destination lat,lon (default: corridor end)")
    p.add_argument("--depart", default="08:00", help="departure clock HH:MM (default 08:00)")
    p.add_argument("--max-detour", type=float, default=5.0, help="default max detour minutes when unspecified")
    p.add_argument("--dry-run", action="store_true", help="plan but do not modify the itinerary")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("demo", help="run a few representative utterances on the corridor")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("bench", help="run the scenario benchmark")
    p.add_argument("--scenarios", help="scenario JSON (default data/scenarios.json)")
    p.add_argument("--json", help="write full results JSON to this path")
    p.set_defaults(func=cmd_bench)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
