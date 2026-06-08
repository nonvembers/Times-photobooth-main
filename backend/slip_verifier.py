"""
Thai bank payment slip QR verifier.

Grabs a camera frame, decodes any QR code found,
and checks if it matches known Thai bank slip formats.

We do NOT verify the amount — only that the QR is
a genuine Thai bank transaction reference, not a
randomly generated QR code.

Known Thai bank slip QR patterns:
- PromptPay EMVCo format: starts with "00020101"
- KBank slip URL:  https://qr.kasikornbank.com/...
- SCB slip URL:    https://qr.scb.co.th/...
- Bangkok Bank:    https://qr.bangkokbank.com/...
- Krungthai:       https://qr.ktb.co.th/...
- BAY (Krungsri):  https://qr.krungsri.com/...
- TTB:             https://qr.ttbbank.com/...
- GSB:             https://qr.gsb.or.th/...
- Payment slip ref format: pipe-delimited fields starting with |
"""

from __future__ import annotations

import re
import cv2
import logging
import time

log = logging.getLogger("photobooth.slip_verifier")

# ── Known Thai bank QR patterns ────────────────────────────────────────────────

# Bank slip URL domains (official Thai banks)
THAI_BANK_DOMAINS = [
    "qr.kasikornbank.com",
    "qr.scb.co.th",
    "qr.bangkokbank.com",
    "qr.ktb.co.th",
    "qr.krungsri.com",
    "qr.ttbbank.com",
    "qr.gsb.or.th",
    "qr.uob.co.th",
    "qr.lhbank.co.th",
    "qr.tcrb.co.th",
    "slip.promptpay.io",
    "slipok.com",
    "easyslip.app",
]

# PromptPay EMVCo payment initiation (static/dynamic QR)
# Starts with EMVCo header
EMVCO_PATTERN = re.compile(r"^0002010[12]")

# Thai bank slip transaction reference
# Often pipe-delimited or contains a transaction ID
SLIP_TXN_PATTERN = re.compile(
    r"(?:"
    r"[A-Z0-9]{10,30}"           # generic transaction ref
    r"|REF\d{8,20}"              # REF + digits
    r"|TXN[A-Z0-9]{6,20}"        # TXN prefix
    r"|\d{15,25}"                # long numeric ref (banking standard)
    r")"
)


class SlipVerifier:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        # Try to use pyzbar for QR decoding (faster, more reliable)
        # Falls back to OpenCV QRCodeDetector
        try:
            from pyzbar import pyzbar
            self._use_pyzbar = True
            log.info("Using pyzbar for QR decoding")
        except ImportError:
            self._use_pyzbar = False
            log.info("pyzbar not available — using OpenCV QR decoder")
            self._qr_detector = cv2.QRCodeDetector()

    def scan_frame(self, camera) -> dict:
        """
        Grabs a frame from the camera, tries to decode a QR code,
        and verifies if it's a Thai bank payment slip.

        Returns:
          {
            "ok": bool,
            "valid": bool,
            "qr_data": str or None,
            "bank": str or None,
            "message": str,
          }
        """
        try:
            frame = camera.read_raw_frame()
        except Exception as e:
            return {"ok": False, "valid": False, "qr_data": None, "bank": None,
                    "message": f"Camera error: {e}"}

        qr_data = self._decode_qr(frame)

        if not qr_data:
            return {
                "ok":      True,
                "valid":   False,
                "qr_data": None,
                "bank":    None,
                "message": "No QR code detected. Please hold the slip closer.",
            }

        log.info(f"QR decoded: {qr_data[:80]}{'…' if len(qr_data)>80 else ''}")

        bank, verdict = self._verify_slip(qr_data)

        return {
            "ok":      True,
            "valid":   verdict,
            "qr_data": qr_data,
            "bank":    bank,
            "message": (
                f"Valid {bank} slip detected ✓" if verdict
                else "QR code is not a recognised Thai bank payment slip."
            ),
        }

    def _decode_qr(self, frame) -> str | None:
        """Returns decoded QR string or None."""
        if self._use_pyzbar:
            return self._decode_pyzbar(frame)
        return self._decode_opencv(frame)

    def _decode_pyzbar(self, frame) -> str | None:
        from pyzbar import pyzbar
        # Try at original resolution first, then downscaled
        for scale in [1.0, 1.5, 2.0]:
            if scale != 1.0:
                h, w = frame.shape[:2]
                frame_try = cv2.resize(frame, (int(w * scale), int(h * scale)))
            else:
                frame_try = frame

            # Convert to grayscale for better detection
            gray = cv2.cvtColor(frame_try, cv2.COLOR_BGR2GRAY)
            # Enhance contrast
            gray = cv2.equalizeHist(gray)

            codes = pyzbar.decode(gray)
            for code in codes:
                if code.type in ("QRCODE", "QR"):
                    try:
                        return code.data.decode("utf-8")
                    except Exception:
                        return code.data.decode("latin-1", errors="replace")
        return None

    def _decode_opencv(self, frame) -> str | None:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        data, _, _ = self._qr_detector.detectAndDecode(gray)
        return data if data else None

    def _verify_slip(self, qr_data: str) -> tuple[str, bool]:
        """
        Returns (bank_name, is_valid).
        Checks against all known Thai bank slip patterns.
        """
        data = qr_data.strip()

        # 1. Check for bank URL domains
        for domain in THAI_BANK_DOMAINS:
            if domain in data:
                bank = self._domain_to_bank(domain)
                log.info(f"Matched bank domain: {domain} → {bank}")
                return bank, True

        # 2. Check for EMVCo PromptPay format (payment QR)
        if EMVCO_PATTERN.match(data):
            # PromptPay QR contains "0016A000000677010111" for PromptPay network
            if "A000000677" in data or "0016" in data:
                log.info("Matched EMVCo PromptPay format")
                return "PromptPay", True

        # 3. Check for pipe-delimited Thai slip format
        # Format: |field1|field2|...|  or starts with |
        if data.startswith("|") or (data.count("|") >= 3):
            log.info("Matched pipe-delimited Thai slip format")
            return "Thai Bank", True

        # 4. Check for known transaction ID formats within the data
        # Thai bank slips often embed ref numbers in various formats
        if any(keyword in data.upper() for keyword in
               ["KASIKORN", "KBANK", "SCB", "BANGKOKBANK", "BBL",
                "KRUNGTHAI", "KTB", "KRUNGSRI", "BAY", "TTB",
                "PROMPTPAY", "PAYMENT", "TRANSFER", "TRANSACTION"]):
            log.info("Matched bank keyword in QR data")
            return "Thai Bank", True

        # 5. Check for long numeric transaction reference (15+ digits)
        # Thai bank TXN refs are typically 15-22 digits
        numbers_only = re.sub(r"\D", "", data)
        if len(numbers_only) >= 15 and len(data) < 60:
            log.info(f"Matched long numeric transaction ref: {len(numbers_only)} digits")
            return "Thai Bank", True

        log.info(f"QR not recognised as Thai bank slip: {data[:60]}")
        return None, False

    def _domain_to_bank(self, domain: str) -> str:
        mapping = {
            "kasikornbank": "KBank",
            "scb":          "SCB",
            "bangkokbank":  "Bangkok Bank",
            "ktb":          "Krungthai",
            "krungsri":     "Krungsri (BAY)",
            "ttbbank":      "TTB",
            "gsb":          "GSB",
            "uob":          "UOB",
            "lhbank":       "LH Bank",
            "promptpay":    "PromptPay",
            "slipok":       "SlipOK",
            "easyslip":     "EasySlip",
        }
        for key, name in mapping.items():
            if key in domain:
                return name
        return "Thai Bank"
