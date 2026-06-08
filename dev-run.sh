#!/usr/bin/env bash
# Starts backend + frontend together for local development.
set -e
ROOT="$(cd "$(dirname "$0")" && pwd)"

cleanup() { kill %1 2>/dev/null; }
trap cleanup EXIT

echo "=== Starting Times. Photobooth (dev mode) ==="
echo ""

# Start Python backend in background
echo "[backend] Starting Flask on http://127.0.0.1:5000 …"
"$ROOT/venv/bin/python" "$ROOT/backend/app.py" &

# Wait for backend to be ready
echo "[backend] Waiting for Flask to start…"
for i in $(seq 1 20); do
  sleep 1
  if curl -sf http://127.0.0.1:5000/api/health > /dev/null 2>&1; then
    echo "[backend] Ready ✓"
    break
  fi
  echo "[backend] Attempt $i/20…"
done

# Start Electron dev window
echo "[frontend] Starting Electron…"
cd "$ROOT"
npm run start-dev

echo "=== Stopped ==="
