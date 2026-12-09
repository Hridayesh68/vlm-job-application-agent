#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LAN_IP="$(ip -4 addr show 2>/dev/null | awk '/inet / && !/127\.0\.0\.1/ && !/172\.17\./ {sub(/\/.*/, "", $2); print $2; exit}')"
LAN_IP="${LAN_IP:-localhost}"

VENV_BIN=""
if [ -x "$ROOT_DIR/venv/bin/uvicorn" ]; then
  VENV_BIN="$ROOT_DIR/venv/bin"
elif [ -x "$ROOT_DIR/../job-autoapplier-ai-latest/venv/bin/uvicorn" ]; then
  VENV_BIN="$ROOT_DIR/../job-autoapplier-ai-latest/venv/bin"
fi
if [ -n "$VENV_BIN" ]; then
  export PATH="$VENV_BIN:$PATH"
fi

mkdir -p /tmp/jadb

# Safely export backend/.env so llm_router.py and agent subprocesses see OMNIROUTE_* vars
if [ -f "$ROOT_DIR/backend/.env" ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      ''|'#'*) continue ;;
    esac
    key="${line%%=*}"
    val="${line#*=}"
    export "$key=$val"
  done < "$ROOT_DIR/backend/.env"
fi

echo "Starting VLM Job Application Agent (LAN-accessible)..."
echo "  Local PC:   http://localhost:3000"
echo "  Phone/WiFi: http://${LAN_IP}:3000"
echo "  API Docs:   http://${LAN_IP}:8000/docs"

cd "$ROOT_DIR"
uvicorn backend.main:app --host 0.0.0.0 --port 8000 &
BACKEND_PID=$!

if command -v celery >/dev/null 2>&1; then
  celery -A backend.workers.celery_app worker -Q agents,default &
  WORKER_PID=$!
else
  WORKER_PID=""
fi

cd "$ROOT_DIR/frontend"
npm run dev -- -H 0.0.0.0 -p 3000 &
FRONTEND_PID=$!

trap 'kill $BACKEND_PID $WORKER_PID $FRONTEND_PID 2>/dev/null || true' EXIT INT TERM
wait
