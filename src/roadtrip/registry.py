"""Route-pack registry, lifecycle/freshness, and multi-pack handoff.

Route packs are on-demand, per-route SQLite files. Once a user has downloaded
more than one (e.g. two consecutive legs of a longer trip), the app needs to:

* know which pack files exist and whether they are still fresh;
* find the pack(s) that cover a point or corridor;
* plan against several packs at once so a trip can cross a pack boundary
  without manually swapping stores mid-leg.

``pack_info`` inspects one file, :class:`RoutePackRegistry` maintains an
atomically written JSON manifest next to the packs, and
:class:`MultiPackStore` presents several :class:`~roadtrip.routepack.RoutePackStore`
instances through the planner's store interface with union coverage.

Freshness is advisory: packs carry a ``built_at`` timestamp and a configurable
``max_age_days`` (default 90). Stale packs are still listed but are excluded
from default coverage lookups / ``open_store`` unless requested; schema
mismatches are never opened.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

from .geo import Polyline, haversine_km
from .routepack import (
    CONFIDENCE_LEVELS,  # noqa: F401  (re-exported for convenience)
    SCHEMA_VERSION,
    RoutePackStore,
    utc_now,
)

MANIFEST_VERSION = 1
DEFAULT_MANIFEST_NAME = "routepacks_index.json"
DEFAULT_MAX_AGE_DAYS = 90.0


class NotARoutePackError(ValueError):
    """Raised when a file is missing the route-pack tables/schema."""


def _parse_dt(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _meta_json(meta: dict, key: str, default=None):
    raw = meta.get(key)
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return raw


def _meta_float(meta: dict, key: str, default=None) -> float | None:
    raw = meta.get(key)
    if raw is None:
        return default
    try:
        return float(json.loads(raw))
    except (TypeError, ValueError, json.JSONDecodeError):
        try:
            return float(raw)
        except (TypeError, ValueError):
            return default


def pack_info(
    path: str | Path,
    *,
    now: datetime | str | None = None,
    max_age_days: float | None = DEFAULT_MAX_AGE_DAYS,
) -> dict:
    """Inspect a route-pack file and return a plain-dict summary.

    Raises :class:`NotARoutePackError` for SQLite files that are not route
    packs (e.g. the base ``pois.sqlite``) and for missing/corrupt files.
    """
    p = Path(path)
    if not p.exists() or not p.is_file():
        raise NotARoutePackError(f"route pack not found: {p}")
    try:
        conn = sqlite3.connect(str(p))
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
                ).fetchall()
            }
            if "pack_meta" not in tables or "places" not in tables:
                raise NotARoutePackError(f"not a route pack (missing pack_meta/places): {p}")
            meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM pack_meta")}
            places_n = conn.execute("SELECT COUNT(*) FROM places").fetchone()[0]
            exits_n = (
                conn.execute("SELECT COUNT(*) FROM exits").fetchone()[0]
                if "exits" in tables else 0
            )
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise NotARoutePackError(f"unreadable SQLite file: {p}: {exc}") from exc

    now_dt = _parse_dt(now) if now is not None else datetime.now(timezone.utc)
    if now_dt is None:
        raise ValueError(f"invalid 'now': {now!r}")

    raw_schema = meta.get("schema_version")
    try:
        schema_version = int(json.loads(raw_schema)) if raw_schema is not None else None
    except (TypeError, ValueError, json.JSONDecodeError):
        schema_version = None
    schema_ok = schema_version == SCHEMA_VERSION

    built_raw = meta.get("built_at")
    built_dt = _parse_dt(built_raw)
    if built_dt is None:
        age_days = None
        expires_at = None
        stale = False
    else:
        age_days = round((now_dt - built_dt).total_seconds() / 86400.0, 3)
        stale = bool(max_age_days is not None and age_days > float(max_age_days))
        expires_at = (
            (built_dt + timedelta(days=float(max_age_days))).replace(microsecond=0).isoformat()
            if max_age_days is not None else None
        )

    if not schema_ok:
        status = "schema_mismatch"
    elif built_dt is None:
        status = "unknown_built_at"
    elif stale:
        status = "stale"
    else:
        status = "fresh"

    points_raw = _meta_json(meta, "polyline_points", [])
    polyline_points = len(points_raw) if isinstance(points_raw, list) else 0
    origin = _meta_json(meta, "origin")
    destination = _meta_json(meta, "destination")
    try:
        st = p.stat()
        size_bytes, mtime_ns = st.st_size, st.st_mtime_ns
    except OSError:
        size_bytes, mtime_ns = 0, 0

    return {
        "pack_id": meta.get("pack_id") or p.stem,
        "path": str(p),
        "file": p.name,
        "size_bytes": size_bytes,
        "mtime_ns": mtime_ns,
        "schema_version": schema_version,
        "schema_ok": schema_ok,
        "built_at": built_raw,
        "age_days": age_days,
        "max_age_days": max_age_days,
        "expires_at": expires_at,
        "status": status,
        "corridor_id": meta.get("corridor_id"),
        "origin_name": meta.get("origin_name"),
        "destination_name": meta.get("destination_name"),
        "origin": origin if isinstance(origin, dict) else None,
        "destination": destination if isinstance(destination, dict) else None,
        "distance_km": _meta_float(meta, "distance_km", 0.0),
        "time_s": _meta_float(meta, "time_s", 0.0),
        "buffer_km": _meta_float(meta, "buffer_km", 8.0),
        "coverage_tolerance_km": _meta_float(meta, "coverage_tolerance_km", 1.0),
        "polyline_points": polyline_points,
        "has_polyline": polyline_points >= 2,
        "places": places_n,
        "exits": exits_n,
    }


class RoutePackRegistry:
    """Directory of route packs with a JSON manifest and freshness tracking."""

    def __init__(
        self,
        directory: str | Path,
        *,
        manifest_name: str = DEFAULT_MANIFEST_NAME,
        max_age_days: float | None = DEFAULT_MAX_AGE_DAYS,
    ):
        self.directory = Path(directory)
        self.manifest_name = manifest_name
        self.manifest_path = self.directory / manifest_name
        self.max_age_days = max_age_days
        self._coverage_cache: dict[tuple[str, int, int], tuple[Polyline, float, float]] = {}

    # -- manifest file I/O ----------------------------------------------
    def _empty_manifest(self) -> dict:
        return {
            "version": MANIFEST_VERSION,
            "updated_at": None,
            "max_age_days": self.max_age_days,
            "packs": [],
        }

    def manifest(self) -> dict:
        if not self.manifest_path.exists():
            return self._empty_manifest()
        try:
            data = json.loads(self.manifest_path.read_text())
        except (OSError, json.JSONDecodeError):
            return self._empty_manifest()
        if not isinstance(data, dict):
            return self._empty_manifest()
        data.setdefault("version", MANIFEST_VERSION)
        data.setdefault("max_age_days", self.max_age_days)
        data.setdefault("packs", [])
        return data

    def _write_manifest(self, entries: Sequence[dict]) -> dict:
        self.directory.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": MANIFEST_VERSION,
            "updated_at": utc_now(),
            "max_age_days": self.max_age_days,
            "packs": list(entries),
        }
        tmp = self.manifest_path.with_name(self.manifest_path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        tmp.replace(self.manifest_path)
        return payload

    def _file_for(self, path: Path) -> str:
        try:
            rel = Path(path).resolve().relative_to(self.directory.resolve())
            return rel.as_posix()
        except ValueError:
            return str(Path(path).resolve())

    def _resolve_file(self, file: str) -> Path:
        fp = Path(file)
        return fp if fp.is_absolute() else self.directory / fp

    def _entry_from_info(self, info: dict, file: str) -> dict:
        entry = dict(info)
        entry["file"] = file
        entry.pop("mtime_ns", None)
        return entry

    # -- scanning / refresh ---------------------------------------------
    def _scan_directory(self, *, now=None) -> list[dict]:
        if not self.directory.exists():
            return []
        out: list[dict] = []
        for p in sorted(self.directory.glob("*.sqlite")):
            try:
                info = pack_info(p, now=now, max_age_days=self.max_age_days)
            except NotARoutePackError:
                continue
            out.append(self._entry_from_info(info, self._file_for(p)))
        return out

    def _existing_external(self, existing: Sequence[dict], *, now=None) -> list[dict]:
        """Keep registered packs that live outside the registry directory."""
        out: list[dict] = []
        root = self.directory.resolve()
        for e in existing:
            f = e.get("file")
            if not f:
                continue
            fp = self._resolve_file(f)
            try:
                inside = fp.resolve().is_relative_to(root)
            except (OSError, ValueError):
                inside = False
            if inside or not fp.exists():
                continue
            try:
                info = pack_info(fp, now=now, max_age_days=self.max_age_days)
            except NotARoutePackError:
                continue
            out.append(self._entry_from_info(info, self._file_for(fp)))
        return out

    def refresh(self, *, now=None) -> dict:
        """Scan the directory, merge external registrations, write the manifest."""
        existing = self.manifest().get("packs", []) if self.manifest_path.exists() else []
        entries: dict[str, dict] = {}
        for e in self._existing_external(existing, now=now):
            entries[e["pack_id"]] = e
        for e in self._scan_directory(now=now):
            entries[e["pack_id"]] = e
        ordered = sorted(entries.values(), key=lambda e: (e["pack_id"], e["file"]))
        return self._write_manifest(ordered)

    # -- listing / lookup ------------------------------------------------
    def _recomputed_entries(self, *, now=None, include_stale: bool = True) -> list[dict]:
        if not self.manifest_path.exists():
            self.refresh(now=now)
        raw = self.manifest().get("packs", [])
        out: list[dict] = []
        for e in raw:
            f = e.get("file")
            if not f:
                continue
            fp = self._resolve_file(f)
            if not fp.exists():
                continue
            try:
                info = pack_info(fp, now=now, max_age_days=self.max_age_days)
            except NotARoutePackError:
                continue
            entry = self._entry_from_info(info, f)
            if not include_stale and entry["status"] != "fresh":
                continue
            out.append(entry)
        return out

    def entries(self, *, include_stale: bool = True, now=None) -> list[dict]:
        return self._recomputed_entries(now=now, include_stale=include_stale)

    def get(self, pack_id: str, *, include_stale: bool = True, now=None) -> dict | None:
        for e in self.entries(include_stale=include_stale, now=now):
            if e["pack_id"] == pack_id:
                return e
        return None

    @staticmethod
    def _usable(entry: dict, include_stale: bool) -> bool:
        if not entry.get("schema_ok", False):
            return False
        return include_stale or entry.get("status") == "fresh"

    def register(self, path: str | Path, *, copy: bool = False, now=None) -> dict:
        """Add a pack (optionally copying it into the registry directory)."""
        src = Path(path)
        info = pack_info(src, now=now, max_age_days=self.max_age_days)
        if copy:
            self.directory.mkdir(parents=True, exist_ok=True)
            dest = self.directory / src.name
            if src.resolve() != dest.resolve():
                shutil.copy2(src, dest)
            target = dest
        else:
            target = src
        info = pack_info(target, now=now, max_age_days=self.max_age_days)
        new_entry = self._entry_from_info(info, self._file_for(target))

        existing = self.manifest().get("packs", []) if self.manifest_path.exists() else []
        kept: list[dict] = []
        for e in existing:
            if e.get("pack_id") == new_entry["pack_id"] or e.get("file") == new_entry["file"]:
                continue
            f = e.get("file")
            if f and not self._resolve_file(f).exists():
                continue
            kept.append(e)
        kept.append(new_entry)
        kept.sort(key=lambda e: (e.get("pack_id", ""), e.get("file", "")))
        self._write_manifest(kept)
        return dict(new_entry)

    def unregister(self, pack_id: str) -> bool:
        """Remove a pack from the manifest (does not delete the file)."""
        raw = self.manifest().get("packs", [])
        kept = [e for e in raw if e.get("pack_id") != pack_id]
        if len(kept) == len(raw):
            return False
        self._write_manifest(kept)
        return True

    # -- coverage lookup -------------------------------------------------
    def _coverage_for(self, entry: dict) -> tuple[Polyline, float, float] | None:
        fp = self._resolve_file(entry["file"])
        try:
            st = fp.stat()
            key = (str(fp.resolve()), st.st_mtime_ns, st.st_size)
        except OSError:
            return None
        cached = self._coverage_cache.get(key)
        if cached is not None:
            return cached
        try:
            store = RoutePackStore(fp)
        except (sqlite3.DatabaseError, OSError):
            return None
        try:
            if store.polyline is None:
                return None
            val = (store.polyline, store.buffer_km, store.tolerance_km)
        finally:
            store.close()
        self._coverage_cache[key] = val
        return val

    def find_covering(
        self,
        lat: float,
        lon: float,
        *,
        tolerance_km: float | None = None,
        include_stale: bool = False,
        now=None,
    ) -> list[dict]:
        """Packs whose route buffer covers ``(lat, lon)``, nearest offset first."""
        hits: list[dict] = []
        for e in self.entries(include_stale=include_stale, now=now):
            if not e.get("schema_ok", False):
                continue
            cov = self._coverage_for(e)
            if cov is None:
                continue
            pl, buffer_km, pack_tol = cov
            tol = pack_tol if tolerance_km is None else float(tolerance_km)
            offset = pl.project(float(lat), float(lon)).offset_km
            if offset <= buffer_km + tol:
                hit = dict(e)
                hit["offset_km"] = round(offset, 3)
                hits.append(hit)
        hits.sort(key=lambda h: (h["offset_km"], h["pack_id"]))
        return hits

    def overlap_fraction(
        self,
        pack_id_a: str,
        pack_id_b: str,
        *,
        samples: int = 25,
        now=None,
    ) -> float:
        """Fraction of pack A's route samples that fall inside pack B's coverage."""
        a = self.get(pack_id_a, now=now)
        b = self.get(pack_id_b, now=now)
        if a is None:
            raise KeyError(pack_id_a)
        if b is None:
            raise KeyError(pack_id_b)
        cov_a = self._coverage_for(a)
        cov_b = self._coverage_for(b)
        if cov_a is None or cov_b is None:
            return 0.0
        pl_a = cov_a[0]
        pl_b, buf_b, tol_b = cov_b
        n = max(2, int(samples))
        covered = 0
        for i in range(n):
            km = pl_a.total_km * i / (n - 1)
            lat, lon = pl_a.point_at_km(km)
            if pl_b.project(lat, lon).offset_km <= buf_b + tol_b:
                covered += 1
        return covered / n

    def open_store(
        self,
        pack_ids: Sequence[str] | None = None,
        *,
        include_stale: bool = False,
        now=None,
    ) -> "MultiPackStore":
        """Open the selected (or all usable) packs as a :class:`MultiPackStore`."""
        entries = self.entries(include_stale=True, now=now)
        by_id = {e["pack_id"]: e for e in entries}
        if pack_ids is not None:
            chosen: list[dict] = []
            seen: set[str] = set()
            for pid in pack_ids:
                if pid in seen:
                    continue
                seen.add(pid)
                e = by_id.get(pid)
                if e is None:
                    raise KeyError(f"unknown route pack: {pid}")
                chosen.append(e)
        else:
            chosen = entries
        usable: list[dict] = []
        for e in chosen:
            if not e.get("schema_ok", False):
                if pack_ids is not None:
                    raise ValueError(
                        f"route pack {e['pack_id']} has schema {e.get('schema_version')} "
                        f"(expected {SCHEMA_VERSION})"
                    )
                continue
            if not include_stale and e.get("status") != "fresh":
                continue
            usable.append(e)
        if not usable:
            raise ValueError(
                "no usable route packs"
                + ("" if include_stale else " (fresh packs only; try include_stale=True)")
            )
        stores = [RoutePackStore(self._resolve_file(e["file"])) for e in usable]
        return MultiPackStore(stores)


class MultiPackStore:
    """Planner store interface over several route packs with union coverage.

    * POIs are retrieved from every pack and de-duplicated by ``poi.id``
      (canonical place id), so overlapping packs do not double-count a place.
    * Exit-level facts (cluster counts, exits, restroom flags) are merged
      across packs; cluster counts take the maximum per exit/category.
    * Coverage is the union of the packs' route buffers: a point or leg is
      covered if *any* loaded pack covers it.
    """

    def __init__(self, packs: Sequence[RoutePackStore | str | Path]):
        stores: list[RoutePackStore] = []
        for p in packs:
            stores.append(RoutePackStore(p) if isinstance(p, (str, Path)) else p)
        if not stores:
            raise ValueError("MultiPackStore requires at least one route pack")
        self.stores = stores
        self.pack_ids = [getattr(s, "pack_id", Path(s.path).stem) for s in stores]
        self.buffer_km = max((s.buffer_km for s in stores), default=0.0)
        radii = [s.coverage_radius_km for s in stores if s.coverage_radius_km is not None]
        self.coverage_radius_km = max(radii) if radii else None
        # A single polyline does not describe a multi-pack envelope; callers
        # use coverage_status()/point_covered() instead.
        self.polyline: Polyline | None = None
        self._restroom_cache: dict[int, bool] = {}

    # -- lifecycle -------------------------------------------------------
    def close(self) -> None:
        for s in self.stores:
            s.close()

    def __enter__(self) -> "MultiPackStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def meta(self) -> dict[str, str]:
        meta = self.stores[0].meta()
        meta["pack_ids"] = json.dumps(self.pack_ids)
        return meta

    # -- POI queries -----------------------------------------------------
    def near(
        self,
        bbox,
        categories: Sequence[str] | None = None,
        limit: int = 2000,
    ):
        seen: set[str] = set()
        out = []
        for s in self.stores:
            for poi in s.near(bbox, categories, limit=limit):
                if poi.id in seen:
                    continue
                seen.add(poi.id)
                out.append(poi)
                if len(out) >= limit:
                    return out
        return out

    def get(self, poi_id: str):
        for s in self.stores:
            poi = s.get(poi_id)
            if poi is not None:
                return poi
        return None

    def cluster_counts(self, exit_osm_id: int, categories: Sequence[str]) -> dict[str, int]:
        if not categories:
            return {}
        out: dict[str, int] = {}
        for s in self.stores:
            for cat, n in s.cluster_counts(exit_osm_id, categories).items():
                if n > out.get(cat, 0):
                    out[cat] = n
        return out

    def cluster_counts_many(
        self,
        exit_osm_ids: Sequence[int],
        categories: Sequence[str],
    ) -> dict[int, dict[str, int]]:
        if not exit_osm_ids or not categories:
            return {}
        out: dict[int, dict[str, int]] = {}
        for s in self.stores:
            for exit_id, counts in s.cluster_counts_many(exit_osm_ids, categories).items():
                dest = out.setdefault(exit_id, {})
                for cat, n in counts.items():
                    if n > dest.get(cat, 0):
                        dest[cat] = n
        return out

    # -- exits -----------------------------------------------------------
    def exits_near(self, bbox) -> list[dict]:
        seen: set[int] = set()
        out: list[dict] = []
        for s in self.stores:
            for ex in s.exits_near(bbox):
                if ex.get("osm_id") in seen:
                    continue
                seen.add(ex.get("osm_id"))
                out.append(ex)
        return out

    def nearest_exit(self, lat: float, lon: float, max_km: float = 2.5) -> dict | None:
        best, best_d = None, max_km
        for s in self.stores:
            ex = s.nearest_exit(lat, lon, max_km=max_km)
            if ex is None:
                continue
            d = haversine_km((lat, lon), (ex["lat"], ex["lon"]))
            if d <= best_d:
                best, best_d = ex, d
        return best

    def exit_has_restroom(self, exit_osm_id: int) -> bool:
        if exit_osm_id not in self._restroom_cache:
            self._restroom_cache[exit_osm_id] = any(
                s.exit_has_restroom(exit_osm_id) for s in self.stores
            )
        return self._restroom_cache[exit_osm_id]

    # -- stats -----------------------------------------------------------
    def stats(self) -> dict:
        place_cat: dict[str, str] = {}
        exits: set[int] = set()
        hours: set[str] = set()
        veg: set[str] = set()
        veg_aff: set[str] = set()
        rest: set[str] = set()
        per_pack: dict[str, dict] = {}
        for pack_id, s in zip(self.pack_ids, self.stores):
            per_pack[pack_id] = s.stats()
            conn = s.conn
            for r in conn.execute("SELECT place_id, category FROM places"):
                place_cat.setdefault(r[0], r[1])
            for r in conn.execute("SELECT osm_id FROM exits"):
                exits.add(r[0])
            for r in conn.execute(
                "SELECT DISTINCT place_id FROM place_attributes "
                "WHERE field='opening_hours' AND confidence='verified'"
            ):
                hours.add(r[0])
            for r in conn.execute(
                "SELECT DISTINCT place_id FROM place_attributes WHERE field IN ('vegetarian','vegan')"
            ):
                veg.add(r[0])
            for r in conn.execute(
                "SELECT DISTINCT place_id FROM place_attributes "
                "WHERE field IN ('vegetarian','vegan') AND confidence='verified' "
                "AND lower(value) IN ('yes','only','designated')"
            ):
                veg_aff.add(r[0])
            for r in conn.execute(
                "SELECT DISTINCT place_id FROM place_attributes WHERE field='restroom'"
            ):
                rest.add(r[0])
        by_category: dict[str, int] = {}
        for cat in place_cat.values():
            by_category[cat] = by_category.get(cat, 0) + 1
        by_category = dict(sorted(by_category.items(), key=lambda kv: (-kv[1], kv[0])))
        return {
            "pois": len(place_cat),
            "by_category": by_category,
            "exits": len(exits),
            "with_opening_hours": len(hours),
            "with_vegetarian_tag": len(veg),
            "with_vegetarian_affirmative": len(veg_aff),
            "with_restroom_tag": len(rest),
            "packs": per_pack,
        }

    # -- coverage envelope -----------------------------------------------
    def coverage_status(
        self,
        points: Iterable[tuple[float, float]],
        tolerance_km: float = 1.0,
    ) -> list[tuple[float, float, float]]:
        """Return ``(lat, lon, offset_km)`` for points outside *every* pack.

        The reported offset is the distance to the nearest pack's route, so the
        planner's out-of-coverage message names how far the request strays from
        the closest loaded pack.
        """
        poly_packs = [s for s in self.stores if s.polyline is not None]
        if not poly_packs:
            return []
        out: list[tuple[float, float, float]] = []
        for lat, lon in points:
            lat_f, lon_f = float(lat), float(lon)
            covered = False
            nearest: float | None = None
            for s in poly_packs:
                tol = s.tolerance_km if tolerance_km is None else float(tolerance_km)
                offset = s.polyline.project(lat_f, lon_f).offset_km
                if offset <= s.buffer_km + tol:
                    covered = True
                    break
                if nearest is None or offset < nearest:
                    nearest = offset
            if not covered and nearest is not None:
                out.append((lat_f, lon_f, round(nearest, 3)))
        return out

    def point_covered(self, lat: float, lon: float, tolerance_km: float = 1.0) -> bool:
        return not self.coverage_status([(lat, lon)], tolerance_km=tolerance_km)
