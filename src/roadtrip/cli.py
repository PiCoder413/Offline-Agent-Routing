"""Command-line interface: ``roadtrip info | ask | demo | bench | packs``."""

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
from .registry import DEFAULT_MAX_AGE_DAYS, RoutePackRegistry
from .routepack import RoutePackStore, pack_stats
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


def _load(
    pack: str | None = None,
    packs_dir: str | None = None,
    *,
    include_stale: bool = False,
    pack_ids: list[str] | None = None,
) -> tuple[ValhallaRouter, PoiStore]:
    _require_data()
    router = ValhallaRouter(valhalla_config_path())
    if packs_dir or (pack and Path(pack).is_dir()):
        registry = RoutePackRegistry(packs_dir or pack)
        return router, registry.open_store(pack_ids=pack_ids, include_stale=include_stale)
    if pack:
        return router, RoutePackStore(pack)
    return router, PoiStore(poi_db_path())


def _cmd_pack_info(pack_path: str) -> int:
    p = Path(pack_path)
    if not p.exists():
        print(f"Route pack not found: {p}", file=sys.stderr)
        return 2
    store = RoutePackStore(p)
    meta = store.meta()
    stats = pack_stats(store.conn)

    def meta_json(key: str, default=None):
        raw = meta.get(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw

    distance_km = float(meta_json("distance_km", 0.0))
    time_s = float(meta_json("time_s", 0.0))
    print("Route pack")
    print(f"  path            : {p} ({p.stat().st_size / 1e6:.2f} MB)")
    print(f"  pack_id         : {store.pack_id}")
    print(f"  schema_version  : {meta.get('schema_version')}")
    print(f"  built_at        : {meta.get('built_at')}")
    print(f"  route           : {meta.get('origin_name', 'origin')} -> {meta.get('destination_name', 'destination')}")
    print(f"  distance/time   : {distance_km:.1f} km, {time_s / 60:.0f} min")
    print(
        f"  coverage buffer : {store.buffer_km:g} km around the route polyline "
        f"({'polyline loaded' if store.polyline is not None else 'NO POLYLINE'})"
    )
    print(f"  places          : {stats['places']} (sources: {stats['source_records']})")
    print(f"  motorway exits  : {stats['exits']}")
    print("  places by category:")
    for cat, n in stats["by_category"].items():
        print(f"    {cat:14} {n}")
    print(f"  places by source: {stats['places_by_source']}")
    print(f"  multi-source    : {stats['multi_source_places']}")
    print(f"  attributes      : {stats['attributes']} {stats['attributes_by_confidence']}")
    print(f"  verified hours  : {stats['opening_hours_verified_places']}")
    print(
        f"  verified veg    : {stats['vegetarian_verified_places']} "
        f"(likely-only: {stats['vegetarian_likely_only_places']})"
    )
    print("  licenses:")
    for r in store.conn.execute(
        "SELECT source_dataset, license, COUNT(*) AS n FROM place_sources "
        "GROUP BY source_dataset, license ORDER BY n DESC"
    ).fetchall():
        print(f"    {r['source_dataset']:32} {r['license']:28} {r['n']}")
    store.close()
    return 0


def cmd_info(args) -> int:
    if getattr(args, "pack", None):
        if Path(args.pack).is_dir():
            args.dir = args.pack
            args.json = False
            return _cmd_packs_list(args)
        return _cmd_pack_info(args.pack)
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
    print(
        f"  POIs with vegetarian/vegan tag: {stats['with_vegetarian_tag']} "
        f"(affirmative yes/only: {stats['with_vegetarian_affirmative']})"
    )
    print(f"  POIs with restroom tag: {stats['with_restroom_tag']}")
    store.close()
    return 0


def _print_plan(res, q, verbose: bool = False) -> None:
    print(f"\n> {q.raw_text}")
    print(f"  parsed : {json.dumps({k: v for k, v in q.__dict__.items() if v not in (None, False, [], {}) and k not in ('raw_text', 'steps')}, default=str)}")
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
    router, store = _load(
        args.pack,
        getattr(args, "packs_dir", None),
        include_stale=getattr(args, "include_stale", False),
        pack_ids=getattr(args, "pack_id", None),
    )
    corridor = json.loads(corridor_path().read_text())
    pack_meta = store.meta()

    def pack_point(key: str) -> tuple[float, float] | None:
        try:
            v = json.loads(pack_meta[key])
            return (float(v["lat"]), float(v["lon"]))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None

    origin = _latlon(args.origin) if args.origin else (
        pack_point("origin") or (corridor["start"]["lat"], corridor["start"]["lon"])
    )
    dest = _latlon(args.dest) if args.dest else (
        pack_point("destination") or (corridor["end"]["lat"], corridor["end"]["lon"])
    )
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

    router, store = _load(
        args.pack,
        getattr(args, "packs_dir", None),
        include_stale=getattr(args, "include_stale", False),
        pack_ids=getattr(args, "pack_id", None),
    )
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


def _print_pack_entry(e: dict, verbose: bool = False) -> None:
    route = f"{e.get('origin_name') or 'origin'} -> {e.get('destination_name') or 'destination'}"
    dist = e.get("distance_km") or 0.0
    print(
        f"  {e['pack_id']}  [{e['status']}]  {route}  "
        f"{dist:.1f} km, buffer {e.get('buffer_km', 0):g} km, "
        f"{e.get('places', 0)} places"
    )
    if verbose:
        age = e.get("age_days")
        age_txt = f"{age:.1f} d ago" if age is not None else "unknown"
        print(
            f"      file={e.get('file')}  schema={e.get('schema_version')}  "
            f"built={e.get('built_at')} ({age_txt})  size={e.get('size_bytes', 0) / 1e6:.2f} MB  "
            f"exits={e.get('exits', 0)}  tolerance={e.get('coverage_tolerance_km', 1.0):g} km"
        )
        if e.get("expires_at"):
            print(f"      expires={e['expires_at']}")


def _registry_from_args(args) -> RoutePackRegistry:
    return RoutePackRegistry(
        args.dir,
        max_age_days=getattr(args, "max_age_days", DEFAULT_MAX_AGE_DAYS),
    )


def _cmd_packs_list(args) -> int:
    registry = _registry_from_args(args)
    entries = registry.entries(include_stale=True)
    if getattr(args, "json", False):
        print(json.dumps({"directory": str(registry.directory), "packs": entries}, indent=2))
        return 0
    print(f"Route packs in {registry.directory}")
    print(f"  manifest: {registry.manifest_path}")
    if not entries:
        print("  (no route packs found)")
        return 0
    verbose = bool(getattr(args, "verbose", False))
    for e in entries:
        _print_pack_entry(e, verbose=verbose)
    return 0


def _cmd_packs_refresh(args) -> int:
    registry = _registry_from_args(args)
    manifest = registry.refresh()
    entries = manifest["packs"]
    counts: dict[str, int] = {}
    for e in entries:
        counts[e["status"]] = counts.get(e["status"], 0) + 1
    if getattr(args, "json", False):
        print(json.dumps({"directory": str(registry.directory), "packs": entries}, indent=2))
        return 0
    print(f"Refreshed {registry.manifest_path}: {len(entries)} pack(s) {counts}")
    for e in entries:
        _print_pack_entry(e, verbose=True)
    return 0


def _cmd_packs_covering(args) -> int:
    registry = _registry_from_args(args)
    hits = registry.find_covering(
        args.lat,
        args.lon,
        tolerance_km=args.tolerance_km,
        include_stale=args.include_stale,
    )
    if getattr(args, "json", False):
        print(json.dumps({
            "lat": args.lat, "lon": args.lon, "covering": hits,
        }, indent=2))
        return 0 if hits else 1
    if not hits:
        print(f"No route pack covers {args.lat:.4f},{args.lon:.4f}"
              + ("" if args.include_stale else " (fresh packs only; try --include-stale)"))
        return 1
    print(f"Route packs covering {args.lat:.4f},{args.lon:.4f}:")
    for e in hits:
        route = f"{e.get('origin_name') or 'origin'} -> {e.get('destination_name') or 'destination'}"
        print(
            f"  {e['pack_id']}  [{e['status']}]  offset {e['offset_km']:.2f} km  "
            f"({route}, buffer {e.get('buffer_km', 0):g} km)"
        )
    return 0


def cmd_packs(args) -> int:
    if args.packs_cmd == "list":
        return _cmd_packs_list(args)
    if args.packs_cmd == "refresh":
        return _cmd_packs_refresh(args)
    if args.packs_cmd == "covering":
        return _cmd_packs_covering(args)
    print(f"Unknown packs subcommand: {args.packs_cmd}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="roadtrip", description="Offline road-trip intelligence POC")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("info", help="show prepared corridor dataset statistics")
    p.add_argument("--pack", help="inspect a route-pack SQLite file or registry directory")
    p.set_defaults(func=cmd_info)

    p = sub.add_parser("ask", help="ask a route-aware question from the current position")
    p.add_argument("text")
    p.add_argument("--pack", help="route pack SQLite (or a registry directory) to plan against")
    p.add_argument("--packs-dir", help="open all fresh packs in this registry directory as one multi-pack store")
    p.add_argument("--pack-id", action="append", help="with --packs-dir: restrict to this pack id (repeatable)")
    p.add_argument("--include-stale", action="store_true", help="with --packs-dir: allow stale packs")
    p.add_argument("--origin", help="current position lat,lon (default: pack origin or corridor start)")
    p.add_argument("--dest", help="destination lat,lon (default: pack destination or corridor end)")
    p.add_argument("--depart", default="08:00", help="departure clock HH:MM (default 08:00)")
    p.add_argument("--max-detour", type=float, default=5.0, help="default max detour minutes when unspecified")
    p.add_argument("--dry-run", action="store_true", help="plan but do not modify the itinerary")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("demo", help="run a few representative utterances on the corridor")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("bench", help="run the scenario benchmark")
    p.add_argument("--pack", help="route pack SQLite (or a registry directory) instead of the POI store")
    p.add_argument("--packs-dir", help="open all fresh packs in this registry directory as one multi-pack store")
    p.add_argument("--pack-id", action="append", help="with --packs-dir: restrict to this pack id (repeatable)")
    p.add_argument("--include-stale", action="store_true", help="with --packs-dir: allow stale packs")
    p.add_argument("--scenarios", help="scenario JSON (default data/scenarios.json)")
    p.add_argument("--json", help="write full results JSON to this path")
    p.set_defaults(func=cmd_bench)

    p = sub.add_parser("packs", help="manage a route-pack registry (list/refresh/covering)")
    psub = p.add_subparsers(dest="packs_cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dir", default=str(data_dir()), help="route-pack registry directory (default: data/prepared)")
    common.add_argument("--max-age-days", type=float, default=DEFAULT_MAX_AGE_DAYS)

    sp = psub.add_parser("list", parents=[common], help="list packs and their freshness")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("-v", "--verbose", action="store_true")
    sp.set_defaults(func=cmd_packs)

    sp = psub.add_parser("refresh", parents=[common], help="rescan the directory and rewrite the manifest")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_packs)

    sp = psub.add_parser("covering", parents=[common], help="find packs whose route buffer covers a point")
    sp.add_argument("--lat", type=float, required=True)
    sp.add_argument("--lon", type=float, required=True)
    sp.add_argument("--tolerance-km", type=float, default=None)
    sp.add_argument("--include-stale", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_packs)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
