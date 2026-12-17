#!/usr/bin/env bash
# Local dev supervisor: keeps PostgreSQL, the API/SPA backend and one worker
# alive across crashes and session resumes.
#
#   scripts/jp2h-dev.sh start
#   scripts/jp2h-dev.sh stop
#   scripts/jp2h-dev.sh restart
#   scripts/jp2h-dev.sh status
#   scripts/jp2h-dev.sh logs [lines] [backend|worker|supervisor]
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_DIR="$ROOT/var/run"
LOG_DIR="$ROOT/var/log"
SUP_PID="$RUN_DIR/supervisor.pid"
STOP_FLAG="$RUN_DIR/stop"
if [ -n "${JP2H_VENV:-}" ]; then
  VENV="$JP2H_VENV"
elif [ -x "$ROOT/.venv/bin/python" ]; then
  VENV="$ROOT/.venv"
elif [ -x "$(dirname "$ROOT")/.venv/bin/python" ]; then
  VENV="$(dirname "$ROOT")/.venv"
else
  VENV="$ROOT/.venv"
fi
PYTHON="$VENV/bin/python"

mkdir -p "$RUN_DIR" "$LOG_DIR"

load_env() {
  if [ -f "$ROOT/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    . "$ROOT/.env"
    set +a
  fi
}

ensure_postgres() {
  if pg_isready -q -h 127.0.0.1 -p 5432 2>/dev/null; then return 0; fi
  local cluster
  cluster="$(ls /etc/postgresql 2>/dev/null | head -1)"
  if [ -n "$cluster" ]; then
    sudo pg_ctlcluster "$cluster" main start >/dev/null 2>&1 || true
  fi
  for _ in $(seq 1 20); do
    pg_isready -q -h 127.0.0.1 -p 5432 2>/dev/null && return 0
    sleep 1
  done
  echo "[supervisor] postgres is not reachable" >&2
  return 1
}

run_service() {
  local name="$1"; shift
  while [ ! -f "$STOP_FLAG" ]; do
    echo "[supervisor] $(date -Is) starting $name" >>"$LOG_DIR/supervisor.log"
    "$@" >>"$LOG_DIR/$name.log" 2>&1
    local code=$?
    echo "[supervisor] $(date -Is) $name exited with $code" >>"$LOG_DIR/supervisor.log"
    [ -f "$STOP_FLAG" ] && break
    sleep 3
  done
}

supervise() {
  load_env
  ensure_postgres || true
  local model_dir="${JP2H_MODEL_DIR:-}"
  if [ -z "$model_dir" ]; then
    if [ -d "$ROOT/models" ]; then model_dir="$ROOT/models"; else model_dir="$(dirname "$ROOT")/models"; fi
  fi
  run_service backend bash -c "cd '$ROOT/backend' && exec node --env-file-if-exists=../.env src/index.js" &
  # Worker settings come from .env (JP2H_* wins); defaults keep the CPU dev
  # worker usable without a GPU.
  run_service worker env \
    BACKEND_URL="${BACKEND_URL:-http://127.0.0.1:${PORT:-12000}}" \
    JP2H_PORT="${JP2H_WORKER_PORT:-8000}" \
    JP2H_WORKER_ID="${JP2H_WORKER_ID:-local-cpu-1}" \
    JP2H_WORKER_PROVIDER="${JP2H_WORKER_PROVIDER:-local}" \
    JP2H_MODEL_DIR="${model_dir}" \
    JP2H_WORK_DIR="${JP2H_WORK_DIR:-$ROOT/var/work}" \
    JP2H_WHISPER_MODEL="${JP2H_WHISPER_MODEL:-small}" \
    JP2H_TRANSLATION_BACKEND="${JP2H_TRANSLATION_BACKEND:-nllb}" \
    JP2H_TTS_BACKEND="${JP2H_TTS_BACKEND:-piper}" \
    bash -c "cd '$ROOT/ai-engine' && exec '$PYTHON' -m jp2h.cli serve" &
  wait
}

running() {
  [ -f "$SUP_PID" ] && kill -0 "$(cat "$SUP_PID")" 2>/dev/null
}

start() {
  if running; then
    echo "already running (supervisor pid $(cat "$SUP_PID"))"
    return 0
  fi
  rm -f "$STOP_FLAG"
  ensure_postgres || exit 1
  setsid nohup "$ROOT/scripts/jp2h-dev.sh" __supervise >>"$LOG_DIR/supervisor.log" 2>&1 &
  echo $! >"$SUP_PID"
  sleep 1
  echo "supervisor started (pid $(cat "$SUP_PID")); logs in $LOG_DIR"
}

stop() {
  touch "$STOP_FLAG"
  if running; then
    kill "$(cat "$SUP_PID")" 2>/dev/null
  fi
  pkill -f "src/index.js" 2>/dev/null
  pkill -f "jp2h.cli serve" 2>/dev/null
  rm -f "$SUP_PID"
  echo "stopped"
}

status() {
  if running; then echo "supervisor: running (pid $(cat "$SUP_PID"))"; else echo "supervisor: stopped"; fi
  pg_isready -h 127.0.0.1 -p 5432 2>/dev/null || echo "postgres: down"
  pgrep -f "src/index.js" >/dev/null && echo "backend: up" || echo "backend: down"
  pgrep -f "jp2h.cli serve" >/dev/null && echo "worker: up" || echo "worker: down"
  curl -s -m 3 "http://127.0.0.1:${PORT:-12000}/api/health" || true
  echo
}

case "${1:-}" in
  __supervise) supervise ;;
  start) start ;;
  stop) stop ;;
  restart)
    stop
    sleep 1
    start
    ;;
  status) status ;;
  logs)
    tail -n "${2:-40}" "$LOG_DIR/${3:-supervisor}.log" 2>/dev/null || ls "$LOG_DIR"
    ;;
  *)
    echo "usage: $0 {start|stop|restart|status|logs [lines] [backend|worker|supervisor]}" >&2
    exit 2
    ;;
esac
