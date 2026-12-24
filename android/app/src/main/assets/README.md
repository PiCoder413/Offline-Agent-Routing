# Asset staging (binaries are gitignored)

Run `../tools/prepare_assets.py` (from `android/`) or copy files manually:

- `routepack_i5.sqlite` ← `data/prepared/routepack_i5.sqlite`
- `pois.sqlite` ← `data/prepared/pois.sqlite` (optional)
- `query.gbnf` ← `roadtrip.tool_schema.query_gbnf()`
- `model-en-us/` ← extracted `vosk-model-small-en-us-0.15.zip`
- `models/*.gguf` ← optional; for debug, push GGUFs to the device's
  `/sdcard/Android/data/com.roadtrip.spike/files/models/` instead of bundling.

See `docs/MOBILE_PACKAGING_PLAN.md` §3.4 and the top-level `android/README.md`.
