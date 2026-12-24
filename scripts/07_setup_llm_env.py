#!/usr/bin/env python3
"""Setup helper for Milestone B: install llama-server + download ungated GGUF models.

Everything goes under ``~/.cache/roadtrip/`` (outside Git):
  ~/.cache/roadtrip/bin/llama-server        (installed binary)
  ~/.cache/roadtrip/models/*.gguf           (downloaded models)

Usage:
  .venv/bin/python scripts/07_setup_llm_env.py --probe
  .venv/bin/python scripts/07_setup_llm_env.py --install-server
  .venv/bin/python scripts/07_setup_llm_env.py --download-models
  .venv/bin/python scripts/07_setup_llm_env.py --all
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "data" / "model_manifest.json"
CACHE = Path.home() / ".cache" / "roadtrip"
BIN_DIR = CACHE / "bin"
MODELS_DIR = CACHE / "models"

RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=15"
RELEASE_TAG_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases/tags/{tag}"
HF_API = "https://huggingface.co/api/models/{repo}/tree/main?recursive=true"
HF_RESOLVE = "https://huggingface.co/{repo}/resolve/main/{file}"


def _get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "roadtrip-poc-setup"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def _download(url: str, dest: Path, *, expect_bytes: int | None = None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and expect_bytes and dest.stat().st_size == expect_bytes:
        print(f"  already downloaded: {dest} ({expect_bytes / 1e6:.1f} MB)")
        return
    tmp = dest.with_suffix(dest.suffix + ".part")
    have = tmp.stat().st_size if tmp.exists() else 0
    headers = {"User-Agent": "roadtrip-poc-setup"}
    if have:
        headers["Range"] = f"bytes={have}-"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as r:
        total = r.headers.get("Content-Length")
        total = int(total) + have if total else expect_bytes
        mode = "ab" if have and r.status == 206 else "wb"
        if mode == "wb":
            have = 0
        with open(tmp, mode) as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                have += len(chunk)
                if total and have % (20 << 20) < (1 << 20):
                    print(f"  {dest.name}: {have / 1e6:.1f}/{total / 1e6:.1f} MB", flush=True)
    if total and have != total:
        raise RuntimeError(f"incomplete download: {have} of {total} bytes for {dest.name}")
    tmp.replace(dest)
    print(f"  downloaded: {dest} ({dest.stat().st_size / 1e6:.1f} MB)")


def _pick_linux_asset(assets: list[dict]) -> dict | None:
    # Prefer plain ubuntu/linux x64 CPU builds (no cuda/vulkan/rocm/musa/sycl).
    wanted = ("ubuntu-x64", "ubuntu-22.04-x64", "linux-x64", "ubuntu-24.04-x64")
    candidates = []
    for a in assets:
        n = a["name"].lower()
        if not n.endswith((".tar.gz", ".zip")):
            continue
        if any(bad in n for bad in ("cuda", "vulkan", "rocm", "hip", "musa", "sycl", "opencl", "arm64", "android", "s390x", "openvino", "zdnn")):
            continue
        if "ubuntu" in n or "linux" in n:
            candidates.append(a)
    for key in wanted:
        for a in candidates:
            if key in a["name"].lower():
                return a
    return candidates[0] if candidates else None


def _latest_build_release() -> tuple[str, dict]:
    """Newest llama.cpp build tag that ships a Linux x64 CPU binary archive."""
    releases = _get_json(RELEASES_API)
    for rel in releases:
        asset = _pick_linux_asset(rel.get("assets", []))
        if asset is not None:
            return rel["tag_name"], asset
    raise RuntimeError("no llama.cpp release with a Linux x64 CPU binary asset found")


def probe() -> None:
    tag, asset = _latest_build_release()
    print("llama.cpp latest build tag:", tag)
    print(" selected asset:", asset["name"], asset["size"])
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    for m in manifest["models"]:
        if m.get("gated"):
            print(f"model {m['id']}: GATED (skip)")
            continue
        repo = m["hf_repo"]
        try:
            tree = _get_json(HF_API.format(repo=repo))
            ggufs = [t["path"] for t in tree if t.get("path", "").lower().endswith(".gguf")]
            print(f"model {m['id']} repo {repo}:")
            for g in ggufs:
                print("  ", g)
        except Exception as exc:  # noqa: BLE001
            print(f"model {m['id']} repo {repo}: query failed: {exc}")


def install_server() -> Path:
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    existing = BIN_DIR / "llama-server"
    if existing.exists():
        out = subprocess.run([str(existing), "--version"], capture_output=True, text=True, check=False)
        print("llama-server already present:", (out.stdout or out.stderr).strip().splitlines()[0] if (out.stdout or out.stderr).strip() else existing)
        return existing
    tag, asset = _latest_build_release()
    print(f"installing {asset['name']} ({asset['size'] / 1e6:.1f} MB) from {tag}")
    archive = BIN_DIR / asset["name"]
    _download(asset["browser_download_url"], archive, expect_bytes=asset["size"])
    extract_dir = BIN_DIR / "llama.cpp"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)
    if archive.name.endswith(".tar.gz"):
        with tarfile.open(archive, "r:gz") as tf:
            tf.extractall(extract_dir)
    else:
        shutil.unpack_archive(str(archive), str(extract_dir))
    found = list(extract_dir.rglob("llama-server"))
    if not found:
        raise RuntimeError(f"llama-server not found inside {archive.name}")
    server = found[0]
    server.chmod(0o755)
    # Some releases split shared libs into a separate archive; ensure lib dir is on rpath via env.
    libs = list(extract_dir.rglob("lib*.so*"))
    print(f"  extracted to {extract_dir} ({len(libs)} shared libs)")
    if existing.exists() or existing.is_symlink():
        existing.unlink()
    existing.symlink_to(server)
    # Verify it runs (LD_LIBRARY_PATH pointing at extracted lib dirs).
    env = os.environ.copy()
    lib_dirs = sorted({str(p.parent) for p in libs})
    if lib_dirs:
        env["LD_LIBRARY_PATH"] = ":".join(lib_dirs + [env.get("LD_LIBRARY_PATH", "")]).rstrip(":")
    out = subprocess.run([str(existing), "--version"], capture_output=True, text=True, check=False, env=env)
    print((out.stdout or "") + (out.stderr or ""))
    if out.returncode != 0:
        raise RuntimeError(f"llama-server failed to start: exit {out.returncode}")
    # Write a tiny launcher that sets LD_LIBRARY_PATH automatically.
    launcher = BIN_DIR / "llama-server-run"
    launcher.write_text(
        "#!/usr/bin/env bash\n"
        f'export LD_LIBRARY_PATH="{":".join(lib_dirs)}:${{LD_LIBRARY_PATH}}" \n'
        f'exec "{existing}" "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    print("launcher:", launcher)
    return existing


def download_models(model_ids: list[str] | None = None) -> list[Path]:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    done: list[Path] = []
    for m in manifest["models"]:
        if model_ids and m["id"] not in model_ids:
            continue
        if m.get("gated") or m.get("status") == "queued_gated":
            print(f"skip gated/queued model: {m['id']}")
            continue
        repo, fname = m["hf_repo"], m["file"]
        url = HF_RESOLVE.format(repo=repo, file=fname)
        dest = MODELS_DIR / fname
        print(f"downloading {m['id']} from {repo}/{fname}")
        try:
            _download(url, dest)
        except Exception as exc:  # noqa: BLE001
            print(f"  ERROR downloading {m['id']}: {exc}", file=sys.stderr)
            raise
        h = hashlib.sha256()
        with open(dest, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        size = dest.stat().st_size
        meta = {"file": fname, "size_bytes": size, "sha256": h.hexdigest(), "repo": repo}
        (MODELS_DIR / f"{dest.stem}.meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        print(f"  sha256={meta['sha256']} size={size}")
        done.append(dest)
    return done


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--install-server", action="store_true")
    ap.add_argument("--download-models", action="store_true")
    ap.add_argument("--model-id", action="append", help="limit --download-models to this model id (repeatable)")
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args(argv)
    if args.probe:
        probe()
    if args.install_server or args.all:
        install_server()
    if args.download_models or args.all:
        download_models(args.model_id)
    return 0


if __name__ == "__main__":
    print("platform:", platform.platform())
    raise SystemExit(main())
