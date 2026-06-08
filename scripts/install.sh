#!/bin/bash
# ============================================================
# Times. Photobooth — Raspberry Pi 5 Install Script
# Run once on a fresh Raspberry Pi OS (64-bit, Bookworm)
# Usage: chmod +x install.sh && sudo ./install.sh
# ============================================================

set -e  # Exit on any error

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

log()   { echo -e "${BLUE}[INSTALL]${NC} $1"; }
ok()    { echo -e "${GREEN}[OK]${NC} $1"; }
warn()  { echo -e "${YELLOW}[WARN]${NC} $1"; }
error() { echo -e "${RED}[ERROR]${NC} $1"; exit 1; }

# Auto-detect the real user who ran sudo (works on any Pi OS username)
SERVICE_USER="${SUDO_USER:-$(logname 2>/dev/null || echo pi)}"
INSTALL_DIR="/home/${SERVICE_USER}/Desktop/times-photobooth"

log "============================================"
log "  Times. Photobooth — Installing on Pi 5   "
log "============================================"

# ── 1. System update ──────────────────────────────────────────────────────────
log "Updating system packages…"
apt-get update -qq
apt-get upgrade -y -qq
ok "System updated"

# ── 2. System dependencies ────────────────────────────────────────────────────
log "Installing system dependencies…"
apt-get install -y -qq \
    python3-pip \
    python3-venv \
    python3-dev \
    python3-opencv \
    libopencv-dev \
    libzbar0 \
    libzbar-dev \
    zbar-tools \
    libusb-1.0-0-dev \
    libjpeg-dev \
    libpng-dev \
    cups \
    cups-client \
    nodejs \
    npm \
    git \
    fonts-dejavu \
    fonts-liberation \
    unclutter \
    xdotool

ok "System dependencies installed"

# ── 3. Printer permissions ────────────────────────────────────────────────────
log "Setting up printer permissions…"
usermod -a -G lp,dialout "$SERVICE_USER"
# Allow access to /dev/usb/lp0 without sudo
echo 'SUBSYSTEM=="usb", ATTRS{idVendor}=="1fc9", ATTRS{idProduct}=="2016", MODE="0666"' \
    > /etc/udev/rules.d/99-xprinter.rules
udevadm control --reload-rules
ok "Printer permissions configured"

# ── 4. Python virtual environment ─────────────────────────────────────────────
log "Creating Python virtual environment…"
cd "$INSTALL_DIR"
python3 -m venv venv
source venv/bin/activate

log "Installing Python packages…"
pip install --upgrade pip -q
pip install -q \
    flask \
    flask-cors \
    python-escpos \
    opencv-python-headless \
    pillow \
    pyzbar \
    PyMuPDF \
    requests

ok "Python environment ready"

# ── 5. Node.js / Electron ─────────────────────────────────────────────────────
log "Installing Node.js dependencies…"
cd "$INSTALL_DIR"
npm install --save-dev electron
npm install electron-builder
ok "Electron installed"

# ── 6. Directories ────────────────────────────────────────────────────────────
log "Creating directories…"
mkdir -p \
    "$INSTALL_DIR/templates/active" \
    "$INSTALL_DIR/photos/sessions" \
    "$INSTALL_DIR/logs"
chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR"
ok "Directories created"

# ── 7. systemd services ───────────────────────────────────────────────────────
log "Installing systemd services…"

# Backend service
cat > /etc/systemd/system/photobooth-backend.service << EOF
[Unit]
Description=Times. Photobooth Backend (Python/Flask)
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR/backend
Environment=DISPLAY=:0
ExecStart=$INSTALL_DIR/venv/bin/python app.py
Restart=always
RestartSec=3
StandardOutput=append:$INSTALL_DIR/logs/backend.log
StandardError=append:$INSTALL_DIR/logs/backend.log

[Install]
WantedBy=multi-user.target
EOF

# Frontend (Electron) service — starts after backend is up
# Use the local electron binary directly (avoids npm path issues on Pi OS)
ELECTRON_BIN="$INSTALL_DIR/node_modules/.bin/electron"

cat > /etc/systemd/system/photobooth-frontend.service << EOF
[Unit]
Description=Times. Photobooth Frontend (Electron)
After=photobooth-backend.service graphical.target
Requires=photobooth-backend.service

[Service]
Type=simple
User=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
Environment=DISPLAY=:0
Environment=XAUTHORITY=/home/$SERVICE_USER/.Xauthority
Environment=ELECTRON_NO_ATTACH_CONSOLE=1
ExecStartPre=/bin/sleep 6
ExecStart=$ELECTRON_BIN . --no-sandbox --touch-events=enabled --disable-pinch --overscroll-history-navigation=0
Restart=always
RestartSec=5
StandardOutput=append:$INSTALL_DIR/logs/frontend.log
StandardError=append:$INSTALL_DIR/logs/frontend.log

[Install]
WantedBy=graphical.target
EOF

systemctl daemon-reload
systemctl enable photobooth-backend.service
systemctl enable photobooth-frontend.service
ok "systemd services installed and enabled"

# ── 8. Auto-login & kiosk mode ───────────────────────────────────────────────
log "Configuring kiosk mode (fullscreen, no cursor, no screensaver)…"

# Auto-login to desktop
mkdir -p /etc/lightdm/lightdm.conf.d/
cat > /etc/lightdm/lightdm.conf.d/autologin.conf << EOF
[Seat:*]
autologin-user=$SERVICE_USER
autologin-user-timeout=0
EOF

# Hide mouse cursor when idle
mkdir -p /home/$SERVICE_USER/.config/autostart/
cat > /home/$SERVICE_USER/.config/autostart/unclutter.desktop << EOF
[Desktop Entry]
Type=Application
Name=Unclutter
Exec=unclutter -idle 1 -root
EOF

# Disable screensaver / blanking
cat >> /home/$SERVICE_USER/.bashrc << 'EOF'
xset s off
xset s noblank
xset -dpms
EOF

ok "Kiosk mode configured"

# ── 9. Disable unused services (save RAM on Pi) ───────────────────────────────
log "Disabling unused services…"
systemctl disable bluetooth 2>/dev/null || true
systemctl disable avahi-daemon 2>/dev/null || true
ok "Unused services disabled"

# ── 10. Done ──────────────────────────────────────────────────────────────────
echo ""
echo -e "${GREEN}============================================${NC}"
echo -e "${GREEN}  Installation complete!                   ${NC}"
echo -e "${GREEN}============================================${NC}"
echo ""
echo "Next steps:"
echo "  1. Plug in your Xprinter XP-80T via USB"
echo "  2. Plug in your Ugreen webcam via USB"
echo "  3. Reboot:  sudo reboot"
echo "  4. The booth will start automatically on boot"
echo ""
echo "  Admin panel: tap bottom-right corner 3× to open"
echo "  Logs: $INSTALL_DIR/logs/"
echo ""
