"""
Times. Photobooth — Flask Backend
All hardware control goes through this API.
Electron frontend talks to this via HTTP on localhost:5001
"""

import sys
import json
import logging
from pathlib import Path
from flask import Flask, request, jsonify, send_file
from flask_cors import CORS

# ── Path setup ─────────────────────────────────────────────────────────────────
BASE_DIR   = Path(__file__).parent.parent
CONFIG_PATH = BASE_DIR / "config" / "settings.json"
PHOTOS_DIR  = BASE_DIR / "photos" / "sessions"
TMPL_DIR    = BASE_DIR / "templates" / "active"
LOGS_DIR    = BASE_DIR / "logs"

PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
TMPL_DIR.mkdir(parents=True, exist_ok=True)
LOGS_DIR.mkdir(parents=True, exist_ok=True)

# ── Load config ────────────────────────────────────────────────────────────────
with open(CONFIG_PATH) as f:
    CFG = json.load(f)

# ── Logging ────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.DEBUG if CFG.get("debug_mode") else logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOGS_DIR / "app.log"),
    ]
)
log = logging.getLogger("photobooth")

# ── Import local modules ───────────────────────────────────────────────────────
from camera        import CameraManager
from compositor    import PhotoCompositor
from printer       import ThermalPrinter
from log_manager   import LogManager
from sms_payment   import SMSPaymentWatcher, detect_modem_port

# ── Flask app ──────────────────────────────────────────────────────────────────
app    = Flask(__name__)
CORS(app)  # Allow Electron renderer to call us

# ── Singletons (initialized once) ─────────────────────────────────────────────
camera      = CameraManager(CFG)
compositor  = PhotoCompositor(CFG, BASE_DIR)
printer     = ThermalPrinter(CFG)
logger_     = LogManager(LOGS_DIR)
sms_watcher = SMSPaymentWatcher(CFG)  # starts polling in __main__ below

# ═════════════════════════════════════════════════════════════════════════════
# SESSION STATE
# Holds the current customer session in memory.
# Reset between customers.
# ═════════════════════════════════════════════════════════════════════════════
session = {
    "active": False,
    "name": "",
    "frame_type": 1,      # 1, 2, 3, 4
    "template_id": None,
    "footer_style": "classic",  # classic, signature, blank
    "copies": 1,
    "photos": [],         # list of file paths (captured shots)
    "composed_path": None,# final composed receipt image path
}

def reset_session():
    global session
    # Clean up old photos
    for p in session.get("photos", []):
        try:
            Path(p).unlink(missing_ok=True)
        except Exception:
            pass
    if session.get("composed_path"):
        try:
            Path(session["composed_path"]).unlink(missing_ok=True)
        except Exception:
            pass
    session = {
        "active": False,
        "name": "",
        "frame_type": 1,
        "template_id": None,
        "footer_style": "classic",
        "copies": 1,
        "photos": [],
        "composed_path": None,
    }
    sms_watcher.clear_watch()   # stale 'verified' must not leak to next customer
    log.info("Session reset")


# ═════════════════════════════════════════════════════════════════════════════
# ROUTES — Session
# ═════════════════════════════════════════════════════════════════════════════

@app.route("/api/session/start", methods=["POST"])
def session_start():
    """Called when customer taps Start on welcome screen."""
    reset_session()
    data = request.get_json(silent=True) or {}
    session["active"] = True
    session["name"]   = data.get("name", "").strip()[:20]
    log.info(f"Session started — name: '{session['name']}'")
    return jsonify({"ok": True})


@app.route("/api/session/set_frame", methods=["POST"])
def session_set_frame():
    data = request.get_json(silent=True) or {}
    try:
        frame = int(data.get("frame_type", 1))
    except (TypeError, ValueError):
        frame = 0
    if frame not in (1, 2, 3, 4):
        return jsonify({"ok": False, "error": "Invalid frame type"}), 400
    session["frame_type"] = frame
    log.info(f"Frame type set to {frame}")
    return jsonify({"ok": True})


@app.route("/api/session/set_template", methods=["POST"])
def session_set_template():
    data = request.get_json(silent=True) or {}
    session["template_id"] = data.get("template_id")
    return jsonify({"ok": True})


@app.route("/api/session/set_footer_style", methods=["POST"])
def session_set_footer_style():
    data = request.get_json(silent=True) or {}
    footer_style = data.get("footer_style", "classic")
    if footer_style not in ("classic", "signature", "blank"):
        return jsonify({"ok": False, "error": "Invalid footer style"}), 400
    session["footer_style"] = footer_style
    log.info(f"Footer style set to {footer_style}")
    return jsonify({"ok": True})


@app.route("/api/session/set_copies", methods=["POST"])
def session_set_copies():
    data = request.get_json(silent=True) or {}
    try:
        copies = int(data.get("copies", 1))
    except (TypeError, ValueError):
        copies = 1
    copies = max(1, min(10, copies))
    session["copies"] = copies
    return jsonify({"ok": True, "total_price": copies * CFG["price_per_copy"]})


@app.route("/api/session/state", methods=["GET"])
def session_state():
    return jsonify({
        **session,
        "photo_count": len([p for p in session["photos"] if p]),
        "total_price": session["copies"] * CFG["price_per_copy"],
    })


# ═════════════════════════════════════════════════════════════════════════════
# ROUTES — Camera
# ═════════════════════════════════════════════════════════════════════════════

@app.route("/api/camera/preview", methods=["GET"])
def camera_preview():
    """Returns a single JPEG frame for the live preview."""
    try:
        frame_bytes = camera.capture_preview_jpeg()
        return send_file(
            frame_bytes,
            mimetype="image/jpeg",
            as_attachment=False,
        )
    except Exception as e:
        log.error(f"Camera preview error: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/camera/capture", methods=["POST"])
def camera_capture():
    """
    Captures one photo and saves it.
    Body: { "shot_index": 0 }  — which slot in the strip to fill
    Returns: { "ok": true, "path": "...", "photo_count": N }
    """
    data      = request.get_json(silent=True) or {}
    shot_index = int(data.get("shot_index", len(session["photos"])))

    try:
        path = camera.capture_photo(PHOTOS_DIR, shot_index)

        # Insert or replace at shot_index
        while len(session["photos"]) <= shot_index:
            session["photos"].append(None)
        session["photos"][shot_index] = str(path)

        log.info(f"Photo captured: slot {shot_index} → {path}")
        return jsonify({
            "ok": True,
            "path": str(path),
            "photo_count": len([p for p in session["photos"] if p]),
        })
    except Exception as e:
        log.error(f"Capture error: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/camera/capture_upload", methods=["POST"])
def camera_capture_upload():
    """
    Receives a JPEG photo captured by the browser (getUserMedia).
    Browser sends multipart/form-data with:
      - photo: JPEG blob
      - shot_index: int
    """
    if "photo" not in request.files:
        return jsonify({"ok": False, "error": "No photo file"}), 400

    file       = request.files["photo"]
    shot_index = int(request.form.get("shot_index", 0))

    try:
        from datetime import datetime
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename  = f"shot_{shot_index}_{timestamp}.jpg"
        path      = PHOTOS_DIR / filename
        file.save(str(path))

        while len(session["photos"]) <= shot_index:
            session["photos"].append(None)
        session["photos"][shot_index] = str(path)

        log.info(f"Photo uploaded from browser: slot {shot_index} → {path}")
        return jsonify({
            "ok": True,
            "path": str(path),
            "photo_count": len([p for p in session["photos"] if p]),
        })
    except Exception as e:
        log.error(f"capture_upload error: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/camera/photo/<int:index>", methods=["GET"])
def get_photo(index):
    """Returns a captured photo as JPEG for review display."""
    try:
        path = session["photos"][index]
        if not path or not Path(path).exists():
            return jsonify({"ok": False, "error": "Not found"}), 404
        return send_file(path, mimetype="image/jpeg")
    except IndexError:
        return jsonify({"ok": False, "error": "Index out of range"}), 404


# ═════════════════════════════════════════════════════════════════════════════
# ROUTES — Templates
# ═════════════════════════════════════════════════════════════════════════════

@app.route("/api/templates", methods=["GET"])
def list_templates():
    """Returns all active templates."""
    templates = []
    for f in sorted(TMPL_DIR.glob("*.png")):
        meta_path = f.with_suffix(".json")
        meta = {}
        if meta_path.exists():
            with open(meta_path) as mf:
                meta = json.load(mf)
        templates.append({
            "id":     f.stem,
            "name":   meta.get("name", f.stem),
            "active": meta.get("active", True),
            "file":   f.name,
        })
    return jsonify({"ok": True, "templates": templates})


@app.route("/api/templates/<template_id>/preview", methods=["GET"])
def template_preview(template_id):
    """Returns the template PNG as an image."""
    path = TMPL_DIR / f"{template_id}.png"
    if not path.exists():
        return jsonify({"ok": False, "error": "Not found"}), 404
    return send_file(path, mimetype="image/png")


# ═════════════════════════════════════════════════════════════════════════════
# ROUTES — Compose & Print
# ═════════════════════════════════════════════════════════════════════════════

@app.route("/api/compose", methods=["POST"])
def compose():
    """
    Composites captured photos into the chosen template.
    Must be called after all photos are taken.
    Returns path to the final composed PNG (for preview on screen).
    Body: { mirror: bool } — optional, flips photos horizontally
    """
    try:
        photos = [p for p in session["photos"] if p]
        if not photos:
            return jsonify({"ok": False, "error": "No photos in session"}), 400

        data = request.get_json(silent=True) or {}
        mirror = data.get("mirror", False)

        output_path = compositor.compose(
            photos        = photos,
            frame_type    = session["frame_type"],
            template_id   = session["template_id"],
            customer_name = session["name"],
            footer_style  = session.get("footer_style", "classic"),
            mirror        = mirror,
        )
        session["composed_path"] = str(output_path)
        log.info(f"Composed: {output_path} (mirror={mirror})")
        return jsonify({"ok": True, "path": str(output_path)})
    except Exception as e:
        log.error(f"Compose error: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/composed_preview", methods=["GET"])
def composed_preview():
    """Returns the composed receipt image for the quantity/preview screen."""
    if not session.get("composed_path"):
        return jsonify({"ok": False, "error": "Not composed yet"}), 404
    return send_file(session["composed_path"], mimetype="image/png")


@app.route("/api/print", methods=["POST"])
def print_receipt():
    """
    Sends the composed image to the thermal printer N times.
    Logs the transaction.
    """
    if not session.get("composed_path"):
        return jsonify({"ok": False, "error": "Nothing to print"}), 400

    # Payment gate — SMS verification is the ONLY payment method.
    # Enable with "require_payment": true in settings.json once the modem is
    # tested in the field.
    #
    # NOTE: this deliberately does NOT skip the gate when the modem is offline.
    # SMS is the sole door; if the modem drops, prints must stop rather than
    # silently become free. Staff can still release a print via the hidden
    # tap-zone on the QR screen (/api/payment/manual_confirm), which is the
    # intended fallback for modem/network outages.
    if CFG.get("require_payment", False):
        if not sms_watcher.payment_verified():
            if not sms_watcher.is_ready():
                log.error("Print blocked — payment required but SMS modem is OFFLINE. "
                          "Staff must confirm manually.")
                return jsonify({
                    "ok": False,
                    "error": "Payment system offline — please ask staff for help",
                    "modem_offline": True,
                }), 503
            log.warning("Print blocked — payment not verified")
            return jsonify({"ok": False, "error": "Payment not verified"}), 402

    copies = session["copies"]
    try:
        printer.print_image(session["composed_path"], copies=copies)

        # Log the transaction
        logger_.log_print(
            name=session["name"],
            frame_type=session["frame_type"],
            template_id=session["template_id"],
            copies=copies,
            price=copies * CFG["price_per_copy"],
        )

        log.info(f"Printed {copies} cop{'y' if copies==1 else 'ies'} — {copies * CFG['price_per_copy']} THB")
        return jsonify({"ok": True, "copies": copies})
    except Exception as e:
        log.error(f"Print error: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


# ═════════════════════════════════════════════════════════════════════════════
# ROUTES — Payment (PromptPay SMS verification via A7670E)
# ═════════════════════════════════════════════════════════════════════════════

@app.route("/api/payment/start", methods=["POST"])
def payment_start():
    """
    Begin watching for a PromptPay SMS confirmation.
    Amount is derived from session (copies × price_per_copy) — never trusted from frontend.
    Optional body: { "timeout": 120 }
    """
    copies = session.get("copies", 1)
    amount = copies * CFG["price_per_copy"]

    data = request.get_json(silent=True) or {}
    try:
        timeout = int(data.get("timeout", CFG.get("sms_payment_timeout", 120)))
    except (TypeError, ValueError):
        timeout = int(CFG.get("sms_payment_timeout", 120))
    timeout = max(30, min(600, timeout))

    if not sms_watcher.is_ready():
        # Frontend falls back to manual staff confirmation on 503
        return jsonify({"ok": False, "error": "SMS modem not connected"}), 503

    sms_watcher.start_watch(amount=amount, timeout_seconds=timeout)
    log.info(f"Payment watch started: {amount:.2f} THB × {copies} copies, timeout {timeout}s")
    return jsonify({
        "ok":      True,
        "amount":  amount,
        "copies":  copies,
        "timeout": timeout,
    })


@app.route("/api/payment/status", methods=["GET"])
def payment_status():
    """
    Poll this every second from the frontend payment screen.
    Returns current payment watch state.
    Response: {
        status: "pending"|"verified"|"timeout"|"cancelled"|"idle",
        expected_amount: float,
        verified_amount: float,
        verified_bank: str,
        remaining_seconds: int,
        elapsed_seconds: int,
    }
    """
    status = sms_watcher.check_status()
    return jsonify({"ok": True, **status})


@app.route("/api/payment/cancel", methods=["POST"])
def payment_cancel():
    """Cancel the current payment watch (customer went back)."""
    sms_watcher.cancel_watch()
    return jsonify({"ok": True})


@app.route("/api/payment/manual_confirm", methods=["POST"])
def payment_manual_confirm():
    """
    Staff visually confirmed the payment (hidden tap-zone on the QR screen).
    Marks the watch verified with bank=MANUAL so /api/print's gate passes,
    and so the transaction log shows it wasn't SMS-verified.
    """
    sms_watcher.manual_override()
    return jsonify({"ok": True})


# ═════════════════════════════════════════════════════════════════════════════
# ROUTES — Admin
# ═════════════════════════════════════════════════════════════════════════════

@app.route("/api/admin/modem/status", methods=["GET"])
def modem_status():
    """Returns A7670E modem health: signal, SIM, network, operator."""
    return jsonify({"ok": True, **sms_watcher.modem_status()})


@app.route("/api/admin/modem/detect", methods=["POST"])
def modem_detect():
    """
    Try to auto-detect the A7670E port.
    Useful during initial setup.
    """
    port = detect_modem_port()
    if port:
        return jsonify({"ok": True, "port": port})
    return jsonify({"ok": False, "error": "No A7670E modem found on any serial port"}), 404


@app.route("/api/admin/verify_pin", methods=["POST"])
def verify_pin():
    data = request.get_json(silent=True) or {}
    ok = data.get("pin") == str(CFG.get("admin_pin", "1234"))
    return jsonify({"ok": ok})


@app.route("/api/admin/stats", methods=["GET"])
def admin_stats():
    return jsonify(logger_.get_stats())


@app.route("/api/admin/logs", methods=["GET"])
def admin_logs():
    try:
        limit = int(request.args.get("limit", 50))
    except (TypeError, ValueError):
        limit = 50
    return jsonify(logger_.get_recent(limit))


@app.route("/api/admin/upload_template", methods=["POST"])
def upload_template():
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "No file"}), 400

    file = request.files["file"]
    fname = file.filename or "template.png"
    name  = request.form.get("name", fname.rsplit(".", 1)[0])

    # Sanitise filename → use timestamp as ID
    import time
    template_id = f"tmpl_{int(time.time())}"

    save_path = TMPL_DIR / f"{template_id}.png"
    meta_path = TMPL_DIR / f"{template_id}.json"

    # If PDF, convert first page to PNG
    if fname.lower().endswith(".pdf"):
        try:
            import fitz  # PyMuPDF
            pdf_bytes = file.read()
            doc  = fitz.open(stream=pdf_bytes, filetype="pdf")
            page = doc[0]
            mat  = fitz.Matrix(4, 4)  # 4× zoom for high res
            pix  = page.get_pixmap(matrix=mat)
            pix.save(str(save_path))
        except ImportError:
            return jsonify({"ok": False, "error": "PyMuPDF not installed — upload PNG instead"}), 500
        except Exception as e:
            return jsonify({"ok": False, "error": f"PDF conversion failed: {e}"}), 500
    else:
        file.save(str(save_path))

    # Auto-resize to printable width
    from PIL import Image
    img = Image.open(save_path)
    target_w = CFG["printable_width_px"]
    ratio = target_w / img.width
    new_h = int(img.height * ratio)
    img = img.resize((target_w, new_h), Image.LANCZOS)
    img.save(str(save_path))

    # Save metadata
    with open(meta_path, "w") as f:
        json.dump({"name": name, "active": True}, f)

    log.info(f"Template uploaded: {name} → {template_id}")
    return jsonify({"ok": True, "template_id": template_id, "name": name})


@app.route("/api/admin/template/<template_id>/toggle", methods=["POST"])
def toggle_template(template_id):
    meta_path = TMPL_DIR / f"{template_id}.json"
    if not meta_path.exists():
        return jsonify({"ok": False, "error": "Not found"}), 404
    with open(meta_path) as f:
        meta = json.load(f)
    meta["active"] = not meta.get("active", True)
    with open(meta_path, "w") as f:
        json.dump(meta, f)
    return jsonify({"ok": True, "active": meta["active"]})


@app.route("/api/admin/template/<template_id>", methods=["DELETE"])
def delete_template(template_id):
    for ext in (".png", ".json"):
        p = TMPL_DIR / f"{template_id}{ext}"
        p.unlink(missing_ok=True)
    return jsonify({"ok": True})


@app.route("/api/admin/test_print", methods=["POST"])
def test_print():
    try:
        printer.print_test()
        return jsonify({"ok": True})
    except Exception as e:
        log.error(f"Test print error: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/admin/settings", methods=["GET"])
def get_settings():
    safe = {k: v for k, v in CFG.items() if k != "admin_pin"}
    return jsonify(safe)


@app.route("/api/admin/settings", methods=["POST"])
def update_settings():
    data = request.get_json(silent=True) or {}
    allowed = {"booth_name", "price_per_copy", "countdown_seconds",
                "auto_reset_after_print_seconds", "admin_pin"}
    for key in allowed:
        if key in data:
            CFG[key] = data[key]
    with open(CONFIG_PATH, "w") as f:
        json.dump(CFG, f, indent=2)
    return jsonify({"ok": True})


# ═════════════════════════════════════════════════════════════════════════════
# ROUTES — Health
# ═════════════════════════════════════════════════════════════════════════════

@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({
        "ok":         True,
        "camera":     camera.is_available(),
        "camera_sim": camera.is_simulated(),
        "printer":    printer.is_available(),
        "templates":  len(list(TMPL_DIR.glob("*.png"))),
        "modem":      sms_watcher.is_ready(),
    })


# ═════════════════════════════════════════════════════════════════════════════
# ROUTES — Frontend
# ═════════════════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    frontend_path = BASE_DIR / "frontend" / "index.html"
    return send_file(str(frontend_path))


# ═════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    log.info("=" * 60)
    log.info("Times. Photobooth Backend starting…")
    log.info(f"Base dir: {BASE_DIR}")
    log.info(f"Camera index: {CFG['camera_index']}")
    log.info(f"Printer path: {CFG['printer_usb_path']}")

    # Start SMS payment watcher (non-fatal if modem not plugged in yet)
    modem_port = CFG.get("sms_port", "/dev/ttyUSB2")
    log.info(f"SMS modem port: {modem_port}")
    sms_ok = sms_watcher.start()
    if sms_ok:
        log.info("✅ SMS payment watcher running")
    else:
        log.warning("⚠️  SMS modem not found — PromptPay SMS verification disabled")

    log.info("=" * 60)
    app.run(host="127.0.0.1", port=5001,
            debug=CFG.get("debug_mode", False),
            use_reloader=False)  # reloader would double-open serial + camera
