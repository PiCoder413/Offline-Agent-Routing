#!/usr/bin/env python3
"""Stage Android assets from local repo/cache files (no downloads).

Copies/creates, under android/app/src/main/assets/:
  - routepack_i5.sqlite (from data/prepared/)
  - pois.sqlite         (optional, from data/prepared/)
  - query.gbnf          (exported from roadtrip.tool_schema.query_gbnf())
  - model-en-us/        (extracted from --vosk-zip or copied from --vosk-dir)
  - models/*.gguf       (optional --models; large, debug uses adb push instead)

Usage:
  .venv/bin/python android/tools/prepare_assets.py --vosk-zip ~/.cache/roadtrip/voice/vosk-model-small-en-us-0.15.zip
  .venv/bin/python android/tools/prepare_assets.py --vosk-dir ~/.cache/roadtrip/voice/vosk-model-small-en-us-0.15
"""
from __future__ import annotations

import argparse
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ANDROID = Path(__file__).resolve().parents[1]
ASSETS = ANDROID / "app" / "src" / "main" / "assets"
MODELS_CACHE = Path.home() / ".cache" / "roadtrip" / "models"


def copy_if_exists(src: Path, dest: Path) -> None:
    if not src.exists():
        print(f"skip (missing): {src}")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size == src.stat().st_size:
        print(f"already staged: {dest.name}")
        return
    shutil.copy2(src, dest)
    print(f"staged {dest.name} ({dest.stat().st_size} bytes)")


def stage_vosk(zip_path: Path | None, dir_path: Path | None) -> None:
    dest = ASSETS / "model-en-us"
    if dest.exists() and any(dest.iterdir()):
        print(f"already staged: {dest}")
        return
    if zip_path is not None and zip_path.exists():
        dest.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(dest)
        # If the zip contains a single top-level model dir, flatten it.
        entries = [p for p in dest.iterdir() if p.name != "__MACOSX"]
        if len(entries) == 1 and entries[0].is_dir():
            inner = entries[0]
            tmp = dest.with_name("model-en-us.tmp")
            if tmp.exists():
                shutil.rmtree(tmp)
            inner.rename(tmp)
            shutil.rmtree(dest)
            tmp.rename(dest)
        print(f"staged Vosk model from {zip_path}")
        return
    if dir_path is not None and dir_path.exists():
        shutil.copytree(dir_path, dest)
        print(f"staged Vosk model from {dir_path}")
        return
    print("skip Vosk model (pass --vosk-zip or --vosk-dir)")


def stage_grammar() -> None:
    dest = ASSETS / "query.gbnf"
    if dest.exists() and dest.stat().st_size > 0:
        print("already staged: query.gbnf")
        return
    sys.path.insert(0, str(ROOT / "src"))
    from roadtrip.tool_schema import query_gbnf  # type: ignore

    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(query_gbnf(), encoding="utf-8")
    print(f"staged query.gbnf ({dest.stat().st_size} bytes)")


def stage_models() -> None:
    dest_dir = ASSETS / "models"
    dest_dir.mkdir(parents=True, exist_ok=True)
    for name in ("qwen2.5-0.5b-instruct-q4_k_m.gguf", "Qwen3-0.6B-Q4_K_M.gguf"):
        src = MODELS_CACHE / name
        if src.exists():
            target = dest_dir / name
            if target.exists() and target.stat().st_size == src.stat().st_size:
                print(f"already staged: models/{name}")
                continue
            print(f"copying {name} ({src.stat().st_size / 1e6:.1f} MB) into APK assets (large!)")
            shutil.copy2(src, target)
        else:
            print(f"skip model (missing): {src}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--vosk-zip", type=Path, default=None)
    ap.add_argument("--vosk-dir", type=Path, default=None)
    ap.add_argument("--models", action="store_true", help="also bundle cached GGUFs (large)")
    ap.add_argument("--no-pois", action="store_true")
    args = ap.parse_args()

    ASSETS.mkdir(parents=True, exist_ok=True)
    copy_if_exists(ROOT / "data" / "prepared" / "routepack_i5.sqlite", ASSETS / "routepack_i5.sqlite")
    if not args.no_pois:
        copy_if_exists(ROOT / "data" / "prepared" / "pois.sqlite", ASSETS / "pois.sqlite")
    stage_grammar()
    stage_vosk(args.vosk_zip, args.vosk_dir)
    if args.models:
        stage_models()
    print(f"assets dir: {ASSETS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
