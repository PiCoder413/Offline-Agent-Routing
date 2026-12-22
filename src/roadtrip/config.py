"""Filesystem layout for prepared corridor data."""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def data_dir() -> Path:
    """Prepared corridor data (Valhalla tiles, POI SQLite). Override with ROADTRIP_DATA."""
    d = Path(os.environ.get("ROADTRIP_DATA", PROJECT_ROOT / "data" / "prepared"))
    return d


def cache_dir() -> Path:
    """Large intermediate downloads (OSM extracts). Override with ROADTRIP_CACHE."""
    d = Path(os.environ.get("ROADTRIP_CACHE", Path.home() / ".cache" / "roadtrip"))
    return d


def valhalla_config_path() -> Path:
    return data_dir() / "valhalla.json"


def poi_db_path() -> Path:
    return data_dir() / "pois.sqlite"


def corridor_path() -> Path:
    return Path(os.environ.get("ROADTRIP_CORRIDOR", PROJECT_ROOT / "data" / "corridor.json"))


def data_ready() -> bool:
    return valhalla_config_path().exists() and poi_db_path().exists()
