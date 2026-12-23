#!/usr/bin/env bash
# Helper to start/stop llama-server for parser benchmarks.
# Usage:
#   scripts/08_llama_server.sh start <model-id> <port> <gguf-path> [threads]
#   scripts/08_llama_server.sh stop <port>
set -euo pipefail

CACHE="$HOME/.cache/roadtrip"
BIN="$CACHE/bin/llama-server-run"
LOG_DIR="$CACHE/logs"
mkdir -p "$LOG_DIR"

cmd="${1:-}"

if [[ "$cmd" == "start" ]]; then
  model_id="$2"; port="$3"; gguf="$4"; threads="${5:-4}"
  pid_file="$CACHE/${model_id}_${port}.pid"
  log_file="$LOG_DIR/${model_id}_${port}.log"
  if [[ -f "$pid_file" ]] && kill -0 "$(cat "$pid_file")" 2>/dev/null; then
    echo "already running pid $(cat "$pid_file")"
    exit 0
  fi
  nohup "$BIN" --model "$gguf" --host 127.0.0.1 --port "$port" \
    --ctx-size 1024 --threads "$threads" --parallel 1 \
    >"$log_file" 2>&1 &
  echo $! > "$pid_file"
  echo "started pid $(cat "$pid_file") port $port log $log_file"
  # wait for health
  for i in $(seq 1 90); do
    if curl -sf "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
      echo "server healthy"
      exit 0
    fi
    sleep 1
  done
  echo "server failed to become healthy" >&2
  tail -30 "$log_file" >&2 || true
  exit 1
fi

if [[ "$cmd" == "stop" ]]; then
  port="$2"
  for pf in "$CACHE"/*_"${port}".pid; do
    [[ -e "$pf" ]] || continue
    pid="$(cat "$pf")"
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      for i in $(seq 1 20); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.5
      done
      kill -9 "$pid" 2>/dev/null || true
    fi
    rm -f "$pf"
    echo "stopped $pf (pid $pid)"
  done
  exit 0
fi

echo "usage: $0 start <model-id> <port> <gguf> [threads] | stop <port>" >&2
exit 2
