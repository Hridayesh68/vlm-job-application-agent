#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
LAN_IP="${LAN_IP:-localhost}"

echo "Starting VLM Job Application Agent (LAN-accessible)..."
echo "  Local PC:   http://localhost:3000"
echo "  Phone/WiFi: http://${LAN_IP}:3000"
echo "  API Docs:   http://${LAN_IP}:8000/docs"

cd "$ROOT_DIR"
uvicorn backend.main:app --host 0.0.0.0 --port 8000 &
BACKEND_PID=$!

celery -A backend.workers.celery_app worker -Q agents,default &
WORKER_PID=$!

cd "$ROOT_DIR/frontend"
npm run dev -- -H 0.0.0.0 -p 3000 &
FRONTEND_PID=$!

trap 'kill $BACKEND_PID $WORKER_PID $FRONTEND_PID 2>/dev/null || true' EXIT INT TERM
wait
