# Times. Photobooth

Receipt photo booth software for Raspberry Pi 5.

## Hardware
- Raspberry Pi 5
- Ugreen 1080p USB Webcam
- Xprinter XP-80T 80mm thermal printer (USB)
- 10-inch HDMI touchscreen
- SIM card router

## Stack
- **Frontend**: Electron.js (fullscreen kiosk UI)
- **Backend**: Python 3 + Flask (camera, printing, image processing)
- **Camera**: OpenCV
- **Printing**: python-escpos
- **Image**: Pillow (PIL)
- **QR scan**: pyzbar + OpenCV

## Project structure
```
times-photobooth/
├── backend/
│   ├── app.py              # Flask API server
│   ├── camera.py           # Webcam capture
│   ├── compositor.py       # Photo + template compositing
│   ├── printer.py          # Thermal printer control
│   ├── slip_verifier.py    # Bank slip QR verification
│   └── log_manager.py      # Print & revenue logging
├── frontend/
│   ├── main.js             # Electron entry point
│   ├── preload.js          # Electron preload bridge
│   └── screens/            # All UI screens (HTML)
├── templates/
│   └── active/             # Canva PNG templates (hot-pink placeholders)
├── photos/
│   └── sessions/           # Captured photos (auto-cleaned)
├── admin/
│   └── index.html          # Local admin dashboard
├── config/
│   └── settings.json       # Booth configuration
├── logs/
│   └── prints.json         # Revenue & print log
└── scripts/
    ├── install.sh          # One-command Pi setup
    └── start.sh            # Launch everything
```

## Quick start (after install)
```bash
cd times-photobooth
./scripts/start.sh
```

## Xprinter XP-80T specs
- Paper width: 80mm
- Printable width: 72mm = 576 dots at 203 DPI
- Interface: USB (/dev/usb/lp0) or Ethernet
- Auto-cutter: supported via ESC/POS
