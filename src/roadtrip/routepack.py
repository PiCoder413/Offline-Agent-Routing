"""Route pack: per-route, provenance-first POI store for pre-planning enrichment.

A route pack is a compact SQLite database built ahead of a trip for one
concrete route. It keeps data from different sources separate and attaches a
confidence level to every attribute, instead of flattening everything into
nullable columns on a single POI row.

Schema
------
``pack_meta(key, value)``
    Route metadata (origin/destination, distance/time, route polyline, buffer,
    source releases and licences).

``places(place_id, name, category, lat, lon, brand, along_km, offset_km,
exit_osm_id, exit_ref, updated_at)``
    One canonical place per physical location, with projection onto the route.

``place_sources(place_id, source, source_record_id, source_dataset, license,
source_confidence, payload_json, recorded_at)``
    Raw source records linked to the canonical place. A fused place can have
    both an ``osm`` and an ``overture`` row; licences stay separable.

``place_attributes(place_id, field, value, source, method, confidence, score,
evidence, observed_at)``
    Per-field values with provenance. Confidence levels:

    * ``verified`` – explicit tag/assertion in the source record (e.g. OSM
      ``diet:vegetarian=yes``, ``toilets=yes``, ``opening_hours=...``). This
      means "the source explicitly states it", not ground truth.
    * ``reported`` – a third-party dataset field without a first-party tag
      (e.g. Overture name/brand/website/phone/category, with its dataset score).
    * ``likely`` – deterministic inference (e.g. Overture
      ``vegetarian_restaurant`` category, or OSM cuisine containing
      ``vegetarian``). Never accepted by hard dietary constraints.
    * ``unknown`` – reserved for explicit "no information" rows.

Planner policy (documented, not enforced in this module):
``require_vegetarian`` (hard) accepts only ``verified``; an optional
``prefer_vegetarian`` (soft) may suggest ``likely`` places but must label them
as unverified.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

from .geo import Polyline, haversine_km
from .models import Poi

SCHEMA_VERSION = 1

CONFIDENCE_LEVELS = ("verified", "reported", "likely", "unknown")
CONFIDENCE_RANK = {"verified": 4, "reported": 3, "likely": 2, "unknown": 1}

OSM_LICENSE = "ODbL-1.0"
OVERTURE_DEFAULT_LICENSE = "CDLA-Permissive-2.0"

SCHEMA = """
CREATE TABLE IF NOT EXISTS pack_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS places (
    place_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    brand TEXT,
    along_km REAL,
    offset_km REAL,
    exit_osm_id INTEGER,
    exit_ref TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS place_sources (
    place_id TEXT NOT NULL REFERENCES places(place_id),
    source TEXT NOT NULL,
    source_record_id TEXT NOT NULL,
    source_dataset TEXT,
    license TEXT,
    source_confidence REAL,
    payload_json TEXT,
    recorded_at TEXT,
    PRIMARY KEY (place_id, source, source_record_id)
);
CREATE TABLE IF NOT EXISTS place_attributes (
    place_id TEXT NOT NULL REFERENCES places(place_id),
    field TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT NOT NULL,
    method TEXT NOT NULL,
    confidence TEXT NOT NULL CHECK (confidence IN ('verified', 'reported', 'likely', 'unknown')),
    score REAL,
    evidence TEXT,
    observed_at TEXT,
    PRIMARY KEY (place_id, field, source, method)
);
CREATE VIRTUAL TABLE IF NOT EXISTS places_rtree USING rtree(
    place_rowid, min_lat, max_lat, min_lon, max_lon
);
CREATE TABLE IF NOT EXISTS exits (
    osm_id INTEGER PRIMARY KEY,
    ref TEXT,
    name TEXT,
    lat REAL NOT NULL,
    lon REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS places_category ON places(category);
CREATE INDEX IF NOT EXISTS places_along ON places(along_km);
CREATE INDEX IF NOT EXISTS places_exit ON places(exit_osm_id);
CREATE INDEX IF NOT EXISTS attr_place_field ON place_attributes(place_id, field);
CREATE INDEX IF NOT EXISTS sources_place ON place_sources(place_id);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_name(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def map_overture_category(category: str | None) -> str | None:
    """Map Overture ``taxonomy.primary`` onto canonical roadside categories."""
    if not category:
        return None
    if category == "fast_food_restaurant":
        return "fast_food"
    if category in ("coffee_shop", "cafe"):
        return "cafe"
    if category == "restaurant" or category.endswith("_restaurant"):
        return "restaurant"
    if category in ("gas_station", "fueling_station"):
        return "fuel"
    if category in ("convenience_store", "grocery_store", "supermarket"):
        return "convenience"
    if category == "ev_charging_station":
        return "charging"
    if category == "public_restroom":
        return "restroom"
    if category == "rest_stop":
        return "rest_area"
    return None


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:" if path is None else str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def set_meta(conn: sqlite3.Connection, key: str, value) -> None:
    if not isinstance(value, str):
        value = json.dumps(value)
    conn.execute("INSERT OR REPLACE INTO pack_meta(key, value) VALUES (?, ?)", (key, value))


def get_meta(conn: sqlite3.Connection) -> dict[str, str]:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM pack_meta")}


def _add_attribute(
    conn: sqlite3.Connection,
    place_id: str,
    field: str,
    value: str,
    source: str,
    method: str,
    confidence: str,
    *,
    score: float | None = None,
    evidence: str | None = None,
    observed_at: str | None = None,
) -> None:
    if confidence not in CONFIDENCE_LEVELS:
        raise ValueError(f"bad confidence: {confidence}")
    conn.execute(
        """INSERT OR REPLACE INTO place_attributes
           (place_id, field, value, source, method, confidence, score, evidence, observed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (place_id, field, str(value), source, method, confidence, score, evidence, observed_at),
    )


def _add_place(
    conn: sqlite3.Connection,
    *,
    place_id: str,
    name: str,
    category: str,
    lat: float,
    lon: float,
    brand: str | None,
    along_km: float | None,
    offset_km: float | None,
    exit_osm_id: int | None = None,
    exit_ref: str | None = None,
    updated_at: str | None = None,
) -> None:
    conn.execute(
        """INSERT OR IGNORE INTO places
           (place_id, name, category, lat, lon, brand, along_km, offset_km,
            exit_osm_id, exit_ref, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (place_id, name, category, lat, lon, brand, along_km, offset_km,
         exit_osm_id, exit_ref, updated_at),
    )
    row = conn.execute("SELECT rowid FROM places WHERE place_id = ?", (place_id,)).fetchone()
    if row is not None:
        indexed = conn.execute(
            "SELECT 1 FROM places_rtree WHERE place_rowid = ?", (row[0],)
        ).fetchone()
        if indexed is None:
            conn.execute(
                "INSERT INTO places_rtree(place_rowid, min_lat, max_lat, min_lon, max_lon) "
                "VALUES (?, ?, ?, ?, ?)",
                (row[0], float(lat), float(lat), float(lon), float(lon)),
            )


def _add_source(
    conn: sqlite3.Connection,
    *,
    place_id: str,
    source: str,
    source_record_id: str,
    source_dataset: str | None,
    license: str | None,
    source_confidence: float | None,
    payload: dict,
    recorded_at: str,
) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO place_sources
           (place_id, source, source_record_id, source_dataset, license,
            source_confidence, payload_json, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (place_id, source, source_record_id, source_dataset, license,
         source_confidence, json.dumps(payload, sort_keys=True), recorded_at),
    )


# -- OSM adaptation ------------------------------------------------------
_OSM_VEG_CUISINE_TOKENS = ("vegetarian", "vegan", "salad", "juice", "smoothie")


def _tri_value(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "yes" if value else "no"
    v = str(value).strip().lower()
    if v in ("yes", "true", "1", "designated", "only"):
        return "yes"
    if v in ("no", "false", "0", "none"):
        return "no"
    if v:
        return v
    return None


def add_osm_place(conn: sqlite3.Connection, poi, polyline: Polyline) -> str:
    """Insert an OSM Poi (``models.Poi``) with its explicit attributes."""
    proj = polyline.project(poi.lat, poi.lon)
    place_id = poi.id
    tags = dict(poi.tags or {})
    _add_place(
        conn,
        place_id=place_id,
        name=poi.name,
        category=poi.category,
        lat=poi.lat,
        lon=poi.lon,
        brand=poi.brand or tags.get("brand"),
        along_km=round(proj.along_km, 3),
        offset_km=round(proj.offset_km, 3),
        exit_osm_id=poi.exit_osm_id,
        exit_ref=poi.exit_ref,
        updated_at=poi.updated_at,
    )
    _add_source(
        conn,
        place_id=place_id,
        source="osm",
        source_record_id=poi.id,
        source_dataset="openstreetmap",
        license=OSM_LICENSE,
        source_confidence=None,
        payload={"name": poi.name, "category": poi.category, "opening_hours": poi.opening_hours, "tags": tags},
        recorded_at=utc_now(),
    )

    if poi.opening_hours:
        _add_attribute(conn, place_id, "opening_hours", poi.opening_hours, "osm", "explicit_tag",
                       "verified", evidence=f"opening_hours={poi.opening_hours}", observed_at=poi.updated_at)
    for field, val, tagkey in (
        ("vegetarian", poi.vegetarian, "diet:vegetarian"),
        ("vegan", poi.vegan, "diet:vegan"),
        ("restroom", poi.restroom, "toilets"),
    ):
        raw = tags.get(tagkey)
        v = _tri_value(val) or _tri_value(raw)
        if v is not None:
            _add_attribute(conn, place_id, field, v, "osm", "explicit_tag", "verified",
                           evidence=f"{tagkey}={raw if raw is not None else v}", observed_at=poi.updated_at)
    for field, tagkey in (("website", "website"), ("phone", "phone")):
        if tags.get(tagkey):
            _add_attribute(conn, place_id, field, tags[tagkey], "osm", "explicit_tag", "verified",
                           evidence=f"{tagkey}={tags[tagkey]}", observed_at=poi.updated_at)
    cuisine = tags.get("cuisine")
    if cuisine:
        _add_attribute(conn, place_id, "cuisine", cuisine, "osm", "explicit_tag", "verified",
                       evidence=f"cuisine={cuisine}", observed_at=poi.updated_at)
        tokens = {t.strip().lower() for t in re.split(r"[;,]", cuisine)}
        if tokens & set(_OSM_VEG_CUISINE_TOKENS):
            _add_attribute(conn, place_id, "vegetarian", "yes", "osm", "cuisine_inference", "likely",
                           evidence=f"cuisine={cuisine}", observed_at=poi.updated_at)
    return place_id


# -- Overture adaptation -------------------------------------------------
def _overture_licenses(record: dict) -> str | None:
    licenses: list[str] = []
    for s in record.get("sources") or []:
        if isinstance(s, dict):
            lic = s.get("license")
        elif isinstance(s, (list, tuple)) and len(s) > 2:
            lic = s[2]
        else:
            lic = None
        if lic and lic not in licenses:
            licenses.append(lic)
    if not licenses:
        return OVERTURE_DEFAULT_LICENSE
    return "; ".join(licenses)


def _overture_diet_attributes() -> dict[str, tuple[str, str]]:
    """category -> (attribute field, value) hints. Never 'verified'."""
    return {
        "vegetarian_restaurant": ("vegetarian", "yes"),
        "vegan_restaurant": ("vegan", "yes"),
    }


def add_overture_source(
    conn: sqlite3.Connection,
    place_id: str,
    record: dict,
    *,
    release: str,
    observed_at: str | None = None,
) -> None:
    """Attach an Overture place record as a source to an existing canonical place."""
    tid = record.get("taxonomy") or record.get("category")
    confidence_score = record.get("confidence")
    lic = _overture_licenses(record)
    _add_source(
        conn,
        place_id=place_id,
        source="overture",
        source_record_id=str(record["id"]),
        source_dataset=f"overture:{release}",
        license=lic,
        source_confidence=confidence_score,
        payload={
            "name": record.get("name"),
            "brand": record.get("brand"),
            "taxonomy": tid,
            "operating_status": record.get("operating_status"),
            "websites": record.get("websites"),
            "phone": record.get("phone"),
        },
        recorded_at=observed_at or utc_now(),
    )
    if tid:
        _add_attribute(conn, place_id, "category_detail", str(tid), "overture", "place_dataset", "reported",
                       score=confidence_score, evidence=f"taxonomy.primary={tid}")
    websites = record.get("websites") or []
    if websites:
        _add_attribute(conn, place_id, "website", str(websites[0]), "overture", "place_dataset", "reported",
                       score=confidence_score, evidence="websites[0]")
    if record.get("phone"):
        _add_attribute(conn, place_id, "phone", str(record["phone"]), "overture", "place_dataset", "reported",
                       score=confidence_score, evidence="phones[1]")
    status = record.get("operating_status")
    if status:
        _add_attribute(conn, place_id, "operating_status", str(status), "overture", "place_dataset", "reported",
                       score=confidence_score, evidence=f"operating_status={status}")
    if tid in _overture_diet_attributes():
        field, value = _overture_diet_attributes()[tid]
        _add_attribute(conn, place_id, field, value, "overture", "category_inference", "likely",
                       score=confidence_score, evidence=f"category={tid}")
        if tid == "vegan_restaurant":
            _add_attribute(conn, place_id, "vegetarian", "yes", "overture", "category_inference", "likely",
                           score=confidence_score, evidence="category=vegan_restaurant (implies vegetarian-friendly)")


# -- deterministic entity resolution (Overture -> OSM) --------------------
# Categories that describe related kinds of roadside places. Within a group a
# mismatch is tolerated (small score); across groups it is treated as an
# incompatible signal and blocks a match.
CATEGORY_GROUPS = {
    "food": "food", "restaurant": "food", "fast_food": "food", "cafe": "food",
    "fuel": "roadside", "charging": "roadside",
    "convenience": "shop",
    "restroom": "rest", "rest_area": "rest",
    "parking": "parking",
    "water": "water",
}

# Shared/generic web pages say nothing about whether two records are the same
# physical place, so they are ignored for website matching.
GENERIC_WEBSITES = {
    "facebook.com", "m.facebook.com", "instagram.com", "twitter.com", "x.com",
    "yelp.com", "tripadvisor.com", "google.com", "maps.google.com", "goo.gl",
    "linktr.ee", "doordash.com", "ubereats.com", "grubhub.com", "sirved.com",
    "zomato.com", "order.online", "menupages.com", "allmenus.com",
}

MATCH_MIN_SCORE = 2.5


def normalize_phone(value) -> str:
    """Digits-only phone number, dropping a leading US country code."""
    if value is None:
        return ""
    digits = re.sub(r"\D+", "", str(value))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) >= 7 else ""


def normalize_website(value) -> str:
    """Lower-case host name of a website URL, without ``www.``; '' if generic."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        for item in value:
            host = normalize_website(item)
            if host:
                return host
        return ""
    text = str(value).strip().lower()
    if not text:
        return ""
    text = re.sub(r"^[a-z][a-z0-9+.-]*://", "", text)
    text = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    text = text.split("@", 1)[-1]
    text = text.split(":", 1)[0]
    if text.startswith("www."):
        text = text[4:]
    if not text or "." not in text or text in GENERIC_WEBSITES:
        return ""
    return text


def _category_compat(osm_category: str | None, overture_category: str | None) -> float | None:
    """Compatibility score: 1.0 same, 0.4 related group, 0.0 incompatible, None unknown."""
    mapped = map_overture_category(overture_category) if overture_category else None
    a = (osm_category or "").strip().lower() or None
    b = (mapped or "").strip().lower() or None
    if a is None or b is None:
        return None
    if a == b:
        return 1.0
    if a == "food":
        a = "restaurant"
    if b == "food":
        b = "restaurant"
    ga, gb = CATEGORY_GROUPS.get(a), CATEGORY_GROUPS.get(b)
    if ga is not None and ga == gb:
        return 0.4
    return 0.0


def _name_keys(record: dict) -> set[str]:
    keys = {normalize_name(record.get("name")), normalize_name(record.get("brand"))}
    keys.discard("")
    return keys


def _blocking_keys(record: dict) -> dict[str, set[str]]:
    """Keys used to shortlist nearby candidate pairs before scoring."""
    return {
        "name": _name_keys(record),
        "phone": {normalize_phone(record.get("phone"))} - {""},
        "website": {normalize_website(record.get("websites") or record.get("website"))} - {""},
    }


def score_match(
    ov: dict,
    osm: dict,
    *,
    radius_m: float = 100.0,
) -> tuple[float, float] | None:
    """Score one Overture/OSM pair, or return None if it must not match.

    Returns ``(score, distance_m)``. Signals: exact normalized name/brand,
    phone, non-generic website host, category compatibility and proximity.
    Category incompatibility always rejects the pair (two different kinds of
    place inside the same truck stop are distinct records even with the same
    company name/phone).
    """
    d_m = haversine_km((ov["lat"], ov["lon"]), (osm["lat"], osm["lon"])) * 1000.0
    if d_m > radius_m:
        return None
    ov_keys = _blocking_keys(ov)
    osm_keys = _blocking_keys(osm)
    name_match = bool(ov_keys["name"] & osm_keys["name"])
    phone_match = bool(ov_keys["phone"] & osm_keys["phone"])
    website_match = bool(ov_keys["website"] & osm_keys["website"])
    if not (name_match or phone_match or website_match):
        return None

    cat = _category_compat(osm.get("category"), ov.get("taxonomy") or ov.get("category"))
    if cat == 0.0:
        return None

    score = 0.0
    if name_match:
        score += 3.0
    if phone_match:
        score += 3.0
    if website_match:
        score += 2.5
    if cat is not None:
        score += cat
    # Proximity breaks ties and nudges borderline contact-only matches.
    score += 0.5 * (1.0 - d_m / max(radius_m, 1e-6))
    return score, d_m


def match_overture_to_osm(
    overture_rows: Sequence[dict],
    osm_places: Sequence[dict],
    radius_m: float = 100.0,
    *,
    min_score: float = MATCH_MIN_SCORE,
) -> tuple[dict[int, str], list[int]]:
    """Deterministic 1-1 match of Overture rows to OSM places.

    ``osm_places`` items need ``place_id``, ``name``, ``lat``, ``lon`` and may
    include ``brand``, ``category``, ``phone``, ``website``. Candidates are
    shortlisted by shared name/brand, phone or website, then scored by
    :func:`score_match`; pairs at or above ``min_score`` are accepted greedily
    by descending score, then distance, then indices.

    Returns (overture_index -> place_id, unmatched overture indices).
    """
    osm_keys = [_blocking_keys(p) for p in osm_places]
    # Inverted indexes for proximity blocking on contact signals.
    by_name: dict[str, set[int]] = {}
    by_phone: dict[str, set[int]] = {}
    by_website: dict[str, set[int]] = {}
    for pi, keys in enumerate(osm_keys):
        for value in keys["name"]:
            by_name.setdefault(value, set()).add(pi)
        for value in keys["phone"]:
            by_phone.setdefault(value, set()).add(pi)
        for value in keys["website"]:
            by_website.setdefault(value, set()).add(pi)

    candidates: list[tuple[float, float, int, int]] = []
    for oi, ov in enumerate(overture_rows):
        keys = _blocking_keys(ov)
        shortlist: set[int] = set()
        for value in keys["name"]:
            shortlist |= by_name.get(value, set())
        for value in keys["phone"]:
            shortlist |= by_phone.get(value, set())
        for value in keys["website"]:
            shortlist |= by_website.get(value, set())
        for pi in shortlist:
            scored = score_match(ov, osm_places[pi], radius_m=radius_m)
            if scored is None:
                continue
            score, d_m = scored
            if score < min_score - 1e-9:
                continue
            candidates.append((-score, d_m, oi, pi))
    candidates.sort()
    matched: dict[int, str] = {}
    used_osm: set[int] = set()
    for _, _, oi, pi in candidates:
        if oi in matched or pi in used_osm:
            continue
        used_osm.add(pi)
        matched[oi] = osm_places[pi]["place_id"]
    unmatched = [i for i in range(len(overture_rows)) if i not in matched]
    return matched, unmatched


def add_overture_only_place(
    conn: sqlite3.Connection,
    record: dict,
    polyline: Polyline,
    *,
    release: str,
    exits: Sequence[dict] | None = None,
    exit_radius_km: float = 2.0,
    observed_at: str | None = None,
) -> str:
    """Insert an Overture-only place (no OSM counterpart) into the pack."""
    category = map_overture_category(record.get("taxonomy") or record.get("category"))
    if category is None:
        raise ValueError(f"unmapped Overture category: {record.get('category')}")
    proj = polyline.project(record["lat"], record["lon"])
    exit_osm_id = exit_ref = None
    if exits:
        best, best_d = None, exit_radius_km
        for ex in exits:
            d = haversine_km((record["lat"], record["lon"]), (ex["lat"], ex["lon"]))
            if d <= best_d:
                best, best_d = ex, d
        if best is not None:
            exit_osm_id, exit_ref = best["osm_id"], best.get("ref")
    place_id = f"overture:{record['id']}"
    _add_place(
        conn,
        place_id=place_id,
        name=record.get("name") or "(unnamed)",
        category=category,
        lat=float(record["lat"]),
        lon=float(record["lon"]),
        brand=record.get("brand"),
        along_km=round(proj.along_km, 3),
        offset_km=round(proj.offset_km, 3),
        exit_osm_id=exit_osm_id,
        exit_ref=exit_ref,
    )
    add_overture_source(conn, place_id, record, release=release, observed_at=observed_at)
    return place_id


# -- queries -------------------------------------------------------------
def get_attribute(conn: sqlite3.Connection, place_id: str, field: str) -> dict | None:
    """Best attribute for (place, field): highest confidence, then verified source order."""
    rows = conn.execute(
        "SELECT * FROM place_attributes WHERE place_id = ? AND field = ?", (place_id, field)
    ).fetchall()
    if not rows:
        return None
    source_rank = {"osm": 3, "overture": 2}
    rows.sort(key=lambda r: (-CONFIDENCE_RANK[r["confidence"]], -source_rank.get(r["source"], 0),
                             -(r["score"] or 0.0), r["source"], r["method"]))
    return dict(rows[0])


def vegetarian_status(conn: sqlite3.Connection, place_id: str) -> dict:
    """Summarise dietary evidence for a place.

    Returns ``{"verified": bool, "likely": bool, "best": attribute|None, "attributes": [...]}``.
    Only ``verified`` attributes should satisfy a hard vegetarian constraint.
    """
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM place_attributes WHERE place_id = ? AND field = 'vegetarian' "
        "ORDER BY CASE confidence WHEN 'verified' THEN 0 WHEN 'reported' THEN 1 WHEN 'likely' THEN 2 ELSE 3 END",
        (place_id,),
    ).fetchall()]
    affirmative = [r for r in rows if str(r["value"]).lower() in ("yes", "only", "designated")]
    verified = any(r["confidence"] == "verified" for r in affirmative)
    likely = any(r["confidence"] == "likely" for r in affirmative)
    return {
        "verified": verified,
        "likely": likely,
        "best": affirmative[0] if affirmative else None,
        "attributes": rows,
    }


def pack_stats(conn: sqlite3.Connection) -> dict:
    def one(sql: str):
        return conn.execute(sql).fetchone()[0]

    by_category = {
        r[0]: r[1] for r in conn.execute(
            "SELECT category, COUNT(*) FROM places GROUP BY category ORDER BY 2 DESC"
        )
    }
    by_source = {
        r[0]: r[1] for r in conn.execute(
            "SELECT source, COUNT(*) FROM place_sources GROUP BY source"
        )
    }
    multi_source = one(
        "SELECT COUNT(*) FROM (SELECT place_id FROM place_sources GROUP BY place_id HAVING COUNT(DISTINCT source) > 1)"
    )
    attrs_by_confidence = {
        r[0]: r[1] for r in conn.execute(
            "SELECT confidence, COUNT(*) FROM place_attributes GROUP BY confidence"
        )
    }
    attrs_by_field_confidence = {
        f"{r[0]}:{r[1]}": r[2] for r in conn.execute(
            "SELECT field, confidence, COUNT(*) FROM place_attributes GROUP BY field, confidence ORDER BY 3 DESC"
        )
    }
    return {
        "places": one("SELECT COUNT(*) FROM places"),
        "by_category": by_category,
        "places_by_source": {
            r[0]: r[1] for r in conn.execute(
                "SELECT s.source, COUNT(DISTINCT s.place_id) FROM place_sources s GROUP BY s.source"
            )
        },
        "source_records": by_source,
        "multi_source_places": multi_source,
        "attributes": one("SELECT COUNT(*) FROM place_attributes"),
        "attributes_by_confidence": attrs_by_confidence,
        "attributes_by_field_confidence": attrs_by_field_confidence,
        "opening_hours_verified_places": one(
            "SELECT COUNT(DISTINCT place_id) FROM place_attributes "
            "WHERE field='opening_hours' AND confidence='verified'"
        ),
        "vegetarian_verified_places": one(
            "SELECT COUNT(DISTINCT place_id) FROM place_attributes "
            "WHERE field='vegetarian' AND confidence='verified' AND lower(value) IN ('yes','only','designated')"
        ),
        "vegetarian_likely_only_places": one(
            "SELECT COUNT(DISTINCT a.place_id) FROM place_attributes a "
            "WHERE a.field='vegetarian' AND a.confidence='likely' AND lower(a.value)='yes' "
            "AND NOT EXISTS (SELECT 1 FROM place_attributes v WHERE v.place_id=a.place_id "
            "AND v.field='vegetarian' AND v.confidence='verified' AND lower(v.value) IN ('yes','only','designated'))"
        ),
    }


# -- runtime store adapter ----------------------------------------------
_AFFIRMATIVE = ("yes", "only", "designated", "true", "1")
_NEGATIVE = ("no", "false", "0", "none")
_ATTR_ORDER = ("website", "phone", "cuisine", "category_detail", "operating_status")


class RoutePackStore:
    """Read-only store adapter exposing the planner's ``PoiStore`` read API
    over a route pack, plus the pack's coverage envelope.

    Confidence handling on the ``Poi`` projection:

    * ``opening_hours`` is exposed only when a ``verified`` attribute exists.
    * ``vegetarian`` / ``vegan`` are ``True`` only for verified affirmative
      tags and ``False`` only for verified negative tags.
    * deterministic ``likely`` inferences populate ``vegetarian_likely`` and
      the confidence fields; they never satisfy a hard constraint.
    * ``restroom`` follows the same verified-only rule.

    Coverage is the packed route polyline buffered by ``buffer_km``.
    """

    def __init__(self, path: str | Path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self._meta = get_meta(self.conn)
        self.pack_id: str = self._meta.get("pack_id") or Path(self.path).stem

        self.polyline: Polyline | None = None
        raw_points = self._meta.get("polyline_points")
        if raw_points:
            try:
                points = json.loads(raw_points)
            except (TypeError, json.JSONDecodeError):
                points = None
            if isinstance(points, list) and len(points) >= 2:
                self.polyline = Polyline(points)
        try:
            self.buffer_km = float(json.loads(self._meta.get("buffer_km", "8.0")))
        except (TypeError, ValueError):
            self.buffer_km = 8.0
        try:
            self.tolerance_km = float(json.loads(self._meta.get("coverage_tolerance_km", "1.0")))
        except (TypeError, ValueError):
            self.tolerance_km = 1.0
        self.coverage_radius_km: float | None = (
            self.buffer_km if self.polyline is not None else None
        )
        self._restroom_exit_cache: dict[int, bool] = {}

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "RoutePackStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- metadata --------------------------------------------------------
    def meta(self) -> dict[str, str]:
        return dict(self._meta)

    # -- attributes ------------------------------------------------------
    def _attributes_for(self, place_ids: Sequence[str]) -> dict[str, dict[str, list[dict]]]:
        ids = list(dict.fromkeys(place_ids))
        out: dict[str, dict[str, list[dict]]] = {}
        chunk_size = 400
        for start in range(0, len(ids), chunk_size):
            chunk = ids[start:start + chunk_size]
            q = ",".join("?" * len(chunk))
            rows = self.conn.execute(
                f"SELECT * FROM place_attributes WHERE place_id IN ({q})", chunk
            ).fetchall()
            for r in rows:
                out.setdefault(r["place_id"], {}).setdefault(r["field"], []).append(dict(r))
        return out

    @staticmethod
    def _best(rows: Sequence[dict]) -> dict | None:
        if not rows:
            return None
        source_rank = {"osm": 3, "overture": 2}
        return sorted(
            rows,
            key=lambda r: (
                -CONFIDENCE_RANK.get(r["confidence"], 0),
                -source_rank.get(r["source"], 0),
                -(r["score"] or 0.0),
                r["source"],
                r["method"],
            ),
        )[0]

    @staticmethod
    def _value_in(rows: Sequence[dict], values: Sequence[str]) -> list[dict]:
        wanted = set(values)
        return [r for r in rows if str(r["value"]).strip().lower() in wanted]

    @staticmethod
    def _evidence(rows: Sequence[dict]) -> str:
        return "; ".join(
            f"{r['source']}:{r['evidence'] or r['value']}" for r in rows
        )

    def _row_to_poi(self, row: sqlite3.Row, fields: dict[str, list[dict]]) -> Poi:
        # --- opening hours: verified only ---------------------------------
        oh_rows = [r for r in fields.get("opening_hours", [])
                   if r["confidence"] == "verified" and str(r["value"]).strip()]
        oh_best = self._best(oh_rows)
        opening_hours = oh_best["value"] if oh_best else None
        opening_hours_confidence = "verified" if oh_best else None

        # --- dietary: verified first, likely never satisfies hard ---------
        veg_rows = fields.get("vegetarian", [])
        vegan_rows = fields.get("vegan", [])
        veg_pos = self._value_in(veg_rows, _AFFIRMATIVE)
        veg_neg = self._value_in(veg_rows, _NEGATIVE)
        vegan_pos = self._value_in(vegan_rows, _AFFIRMATIVE)
        vegan_neg = self._value_in(vegan_rows, _NEGATIVE)
        veg_ver_pos = [r for r in veg_pos if r["confidence"] == "verified"]
        veg_ver_neg = [r for r in veg_neg if r["confidence"] == "verified"]
        vegan_ver_pos = [r for r in vegan_pos if r["confidence"] == "verified"]
        vegan_ver_neg = [r for r in vegan_neg if r["confidence"] == "verified"]
        veg_lik_pos = [r for r in veg_pos if r["confidence"] == "likely"]
        vegan_lik_pos = [r for r in vegan_pos if r["confidence"] == "likely"]
        veg_rep_pos = [r for r in veg_pos if r["confidence"] == "reported"]

        vegetarian: bool | None = None
        vegetarian_confidence: str | None = None
        vegetarian_likely = False
        if veg_ver_pos or vegan_ver_pos:
            vegetarian = True
            vegetarian_confidence = "verified"
        elif veg_ver_neg or vegan_ver_neg:
            vegetarian = False
            vegetarian_confidence = "verified"
        elif veg_lik_pos or vegan_lik_pos:
            vegetarian_likely = True
            vegetarian_confidence = "likely"
        elif veg_rep_pos:
            vegetarian_confidence = "reported"

        vegan: bool | None = None
        vegan_confidence: str | None = None
        if vegan_ver_pos:
            vegan = True
            vegan_confidence = "verified"
        elif vegan_ver_neg:
            vegan = False
            vegan_confidence = "verified"
        elif vegan_lik_pos:
            vegan_confidence = "likely"

        # --- restroom -----------------------------------------------------
        rest_rows = fields.get("restroom", [])
        rest_pos = [r for r in self._value_in(rest_rows, _AFFIRMATIVE)
                    if r["confidence"] == "verified"]
        rest_neg = [r for r in self._value_in(rest_rows, _NEGATIVE)
                    if r["confidence"] == "verified"]
        restroom: bool | None = None
        restroom_confidence: str | None = None
        if rest_pos:
            restroom = True
            restroom_confidence = "verified"
        elif rest_neg:
            restroom = False
            restroom_confidence = "verified"
        else:
            any_rest = self._best(rest_rows)
            if any_rest is not None:
                restroom_confidence = any_rest["confidence"]

        tags: dict[str, str] = {}
        if vegetarian_confidence:
            tags["vegetarian_confidence"] = vegetarian_confidence
        if vegetarian_likely:
            tags["vegetarian_evidence"] = self._evidence(veg_lik_pos + vegan_lik_pos)
            tags["vegetarian_likely"] = "true"
        elif vegetarian is True:
            tags["vegetarian_evidence"] = self._evidence(veg_ver_pos + vegan_ver_pos)
        if restroom_confidence:
            tags["restroom_confidence"] = restroom_confidence
        if opening_hours_confidence:
            tags["opening_hours_confidence"] = opening_hours_confidence
        for field in _ATTR_ORDER:
            attr = self._best(fields.get(field, []))
            if attr is not None:
                tags[field] = str(attr["value"])
                tags[f"{field}_confidence"] = attr["confidence"]

        return Poi(
            key=row["_rowid"],
            id=row["place_id"],
            source="routepack",
            name=row["name"],
            category=row["category"],
            lat=row["lat"],
            lon=row["lon"],
            opening_hours=opening_hours,
            vegetarian=vegetarian,
            vegan=vegan,
            restroom=restroom,
            brand=row["brand"],
            exit_osm_id=row["exit_osm_id"],
            exit_ref=row["exit_ref"],
            updated_at=row["updated_at"],
            tags=tags,
            vegetarian_confidence=vegetarian_confidence,
            vegetarian_likely=vegetarian_likely,
            vegan_confidence=vegan_confidence,
            restroom_confidence=restroom_confidence,
            opening_hours_confidence=opening_hours_confidence,
        )

    # -- POI queries -----------------------------------------------------
    def near(
        self,
        bbox,
        categories: Sequence[str] | None = None,
        limit: int = 2000,
    ) -> list[Poi]:
        min_lat, min_lon, max_lat, max_lon = bbox
        params: list = [max_lat, min_lat, max_lon, min_lon]
        sql = [
            "SELECT p.rowid AS _rowid, p.* FROM places p",
            "JOIN places_rtree r ON p.rowid = r.place_rowid",
            "WHERE r.min_lat <= ? AND r.max_lat >= ? AND r.min_lon <= ? AND r.max_lon >= ?",
        ]
        if categories:
            sql.append(f"AND p.category IN ({','.join('?' * len(categories))})")
            params.extend(categories)
        sql.append("LIMIT ?")
        params.append(limit)
        rows = self.conn.execute(" ".join(sql), params).fetchall()
        attrs = self._attributes_for([r["place_id"] for r in rows])
        return [self._row_to_poi(r, attrs.get(r["place_id"], {})) for r in rows]

    def get(self, poi_id: str) -> Poi | None:
        row = self.conn.execute(
            "SELECT rowid AS _rowid, * FROM places WHERE place_id = ?", (poi_id,)
        ).fetchone()
        if row is None:
            return None
        attrs = self._attributes_for([poi_id]).get(poi_id, {})
        return self._row_to_poi(row, attrs)

    def cluster_counts(self, exit_osm_id: int, categories: Sequence[str]) -> dict[str, int]:
        if not categories:
            return {}
        q = ",".join("?" * len(categories))
        rows = self.conn.execute(
            f"SELECT category, COUNT(*) AS n FROM places WHERE exit_osm_id = ? "
            f"AND category IN ({q}) GROUP BY category",
            (exit_osm_id, *categories),
        ).fetchall()
        return {r["category"]: r["n"] for r in rows}

    def cluster_counts_many(
        self,
        exit_osm_ids: Sequence[int],
        categories: Sequence[str],
    ) -> dict[int, dict[str, int]]:
        """Batch form of ``cluster_counts`` for a set of exits (one SQL query)."""
        ids = list(dict.fromkeys(int(e) for e in exit_osm_ids if e is not None))
        if not ids or not categories:
            return {}
        id_q = ",".join("?" * len(ids))
        cat_q = ",".join("?" * len(categories))
        rows = self.conn.execute(
            f"SELECT exit_osm_id, category, COUNT(*) AS n FROM places "
            f"WHERE exit_osm_id IN ({id_q}) AND category IN ({cat_q}) "
            f"GROUP BY exit_osm_id, category",
            (*ids, *categories),
        ).fetchall()
        out: dict[int, dict[str, int]] = {}
        for r in rows:
            out.setdefault(r["exit_osm_id"], {})[r["category"]] = r["n"]
        return out

    # -- exits -----------------------------------------------------------
    def exits_near(self, bbox) -> list[dict]:
        min_lat, min_lon, max_lat, max_lon = bbox
        rows = self.conn.execute(
            "SELECT * FROM exits WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
            (min_lat, max_lat, min_lon, max_lon),
        ).fetchall()
        return [dict(r) for r in rows]

    def nearest_exit(self, lat: float, lon: float, max_km: float = 2.5) -> dict | None:
        bbox = (lat - 0.05, lon - 0.06, lat + 0.05, lon + 0.06)
        best, best_d = None, max_km
        for ex in self.exits_near(bbox):
            d = haversine_km((lat, lon), (ex["lat"], ex["lon"]))
            if d <= best_d:
                best, best_d = ex, d
        return best

    def exit_has_restroom(self, exit_osm_id: int) -> bool:
        if exit_osm_id not in self._restroom_exit_cache:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM places p WHERE p.exit_osm_id = ? AND ("
                " p.category IN ('restroom','rest_area')"
                " OR EXISTS (SELECT 1 FROM place_attributes a WHERE a.place_id = p.place_id"
                "            AND a.field = 'restroom' AND a.confidence = 'verified'"
                "            AND lower(a.value) IN ('yes','only','designated','true','1'))"
                ")",
                (exit_osm_id,),
            ).fetchone()
            self._restroom_exit_cache[exit_osm_id] = row[0] > 0
        return self._restroom_exit_cache[exit_osm_id]

    # -- stats -----------------------------------------------------------
    def stats(self) -> dict:
        def one(sql: str, params: Sequence | None = None) -> int:
            return self.conn.execute(sql, params or ()).fetchone()[0]

        return {
            "pois": one("SELECT COUNT(*) FROM places"),
            "by_category": {
                r[0]: r[1] for r in self.conn.execute(
                    "SELECT category, COUNT(*) FROM places GROUP BY category ORDER BY 2 DESC"
                )
            },
            "exits": one("SELECT COUNT(*) FROM exits"),
            "with_opening_hours": one(
                "SELECT COUNT(DISTINCT place_id) FROM place_attributes "
                "WHERE field='opening_hours' AND confidence='verified'"
            ),
            "with_vegetarian_tag": one(
                "SELECT COUNT(DISTINCT place_id) FROM place_attributes "
                "WHERE field IN ('vegetarian','vegan')"
            ),
            "with_vegetarian_affirmative": one(
                "SELECT COUNT(DISTINCT place_id) FROM place_attributes "
                "WHERE field IN ('vegetarian','vegan') AND confidence='verified' "
                "AND lower(value) IN ('yes','only','designated')"
            ),
            "with_restroom_tag": one(
                "SELECT COUNT(DISTINCT place_id) FROM place_attributes WHERE field='restroom'"
            ),
        }

    # -- coverage envelope ------------------------------------------------
    def coverage_status(
        self,
        points: Iterable[tuple[float, float]],
        tolerance_km: float = 1.0,
    ) -> list[tuple[float, float, float]]:
        """Return ``(lat, lon, offset_km)`` for points outside the pack buffer."""
        if self.polyline is None:
            return []
        out: list[tuple[float, float, float]] = []
        limit = self.buffer_km + tolerance_km
        for lat, lon in points:
            proj = self.polyline.project(float(lat), float(lon))
            if proj.offset_km > limit:
                out.append((float(lat), float(lon), round(proj.offset_km, 3)))
        return out

    def point_covered(self, lat: float, lon: float, tolerance_km: float = 1.0) -> bool:
        if self.polyline is None:
            return True
        return self.polyline.project(float(lat), float(lon)).offset_km <= self.buffer_km + tolerance_km
