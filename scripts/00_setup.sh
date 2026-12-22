#!/usr/bin/env bash
# One-time environment setup: system osmium-tool (for OSM extract clipping), Python venv, project install.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

if ! command -v osmium >/dev/null 2>&1; then
  echo "[setup] installing osmium-tool via apt"
  sudo apt-get update -qq
  sudo apt-get install -y -qq osmium-tool
fi

if [ ! -x "$ROOT/.venv/bin/python" ]; then
  echo "[setup] creating .venv (Python 3.12)"
  uv venv --python 3.12 "$ROOT/.venv"
fi

echo "[setup] installing project (editable) + dev dependencies"
uv pip install --python "$ROOT/.venv/bin/python" -e "$ROOT[dev]"

"$ROOT/.venv/bin/python" -c "import valhalla, osmium, shapely, pytest; print('[setup] imports ok')"
echo "[setup] done"
