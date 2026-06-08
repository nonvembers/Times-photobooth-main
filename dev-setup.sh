#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
# Times. Photobooth — local dev setup (macOS / Linux desktop)
# Run once: chmod +x dev-setup.sh && ./dev-setup.sh
# ─────────────────────────────────────────────────────────────
set -e
ROOT="$(cd "$(dirname "$0")" && pwd)"

echo "=== Times. Photobooth — Dev Setup ==="
echo "Root: $ROOT"

# ── Python venv ───────────────────────────────────────────────
if [ ! -d "$ROOT/venv" ]; then
  echo "Creating Python virtual environment…"
  python3 -m venv "$ROOT/venv"
fi

echo "Installing Python deps…"
"$ROOT/venv/bin/pip" install --upgrade pip -q
"$ROOT/venv/bin/pip" install -r "$ROOT/requirements.txt" -q
echo "Python deps installed ✓"

# ── Runtime directories ────────────────────────────────────────
mkdir -p "$ROOT/templates/active" "$ROOT/photos/sessions" "$ROOT/logs"
echo "Directories created ✓"

# ── Node / Electron ───────────────────────────────────────────
echo "Installing Node deps…"
cd "$ROOT"
npm install
echo "Node deps installed ✓"

echo ""
echo "=== Setup complete! ==="
echo ""
echo "To run in dev mode (two terminals):"
echo ""
echo "  Terminal 1 — backend:"
echo "    cd $ROOT/backend"
echo "    ../venv/bin/python app.py"
echo ""
echo "  Terminal 2 — frontend:"
echo "    cd $ROOT"
echo "    npm run start-dev"
echo ""
echo "Or start both at once:"
echo "    $ROOT/dev-run.sh"
