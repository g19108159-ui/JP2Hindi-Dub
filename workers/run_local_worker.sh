#!/usr/bin/env bash
# Run the GPU worker agent on this machine (CPU dev box or any GPU host).
set -euo pipefail

: "${JP2H_BACKEND_URL:=http://127.0.0.1:8080}"
: "${JP2H_WORKER_TOKEN:=}"
: "${JP2H_WORKER_ID:=local-worker}"
: "${JP2H_WORKER_PROVIDER:=local}"
: "${JP2H_PORT:=8000}"
: "${JP2H_VENV:=/workspace/.venv}"

export JP2H_BACKEND_URL="$JP2H_BACKEND_URL"
export JP2H_WORKER_TOKEN="$JP2H_WORKER_TOKEN"
export JP2H_WORKER_ID="$JP2H_WORKER_ID"
export JP2H_WORKER_PROVIDER="$JP2H_WORKER_PROVIDER"
export JP2H_PORT="$JP2H_PORT"

exec "$JP2H_VENV/bin/python" -m jp2h.cli serve
