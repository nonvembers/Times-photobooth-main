"""
sms_payment.py — A7670E LTE SMS Payment Verifier (PDU mode)
Times. Photobooth

Connects to SIMCom A7670E via USB serial (AT commands).
Polls for incoming PromptPay confirmation SMS from Thai banks.

WHY PDU MODE (not text mode):
  Thai bank SMS arrive UCS2-encoded with ALPHANUMERIC senders ("KBank", "SCB").
  In text mode with AT+CSCS="UCS2", SIMCom firmwares hex-encode string
  parameters AND bodies inconsistently, and long confirmations are split into
  multipart segments — the amount can straddle a segment boundary.
  PDU mode (AT+CMGF=0) is charset-independent and carries the concatenation
  header (UDH), letting us reassemble multipart messages reliably.
  This is the same approach used by gammu / ModemManager.

Hardware setup:
  Pi USB → A7670E USB port. Module enumerates as /dev/ttyUSB0…3.
  AT command port is usually /dev/ttyUSB2 (auto-detect available).

settings.json keys:
  "sms_port":             "/dev/ttyUSB2"   (or "auto")
  "sms_baud":             115200
  "sms_poll_interval":    3        seconds between SMS checks
  "sms_payment_timeout":  120      seconds to wait for payment
  "sms_amount_tolerance": 0.5      THB tolerance
  "require_payment":      false    gate /api/print on verified payment

Flow:
  watcher.start()                      once at app startup
  watcher.start_watch(amount, timeout) when customer reaches QR screen
  watcher.check_status()               polled by /api/payment/status
    → pending | verified | timeout | cancelled | idle
  watcher.cancel_watch()               customer backed out
  watcher.manual_override()            staff confirmed payment by eye
"""

from __future__ import annotations

import re
import sys
import glob
import time
import hashlib
import logging
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

import serial

log = logging.getLogger("photobooth.sms_payment")


# ══════════════════════════════════════════════════════════════════════════════
# PROMPTPAY SMS PATTERNS — amount is capture group 1
# ══════════════════════════════════════════════════════════════════════════════
_PATTERNS_RAW = [
    # KBank
    r'รับโอน\s*([\d,]+\.?\d*)\s*(?:THB|บาท)',
    r'ได้รับโอน\s*([\d,]+\.?\d*)\s*(?:THB|บาท)',
    r'received\s+THB\s*([\d,]+\.?\d*)',
    r'รับเงิน\s*PromptPay\s*([\d,]+\.?\d*)\s*(?:THB|บาท)',
    # SCB
    r'Receive\s*THB\s*([\d,]+\.?\d*)',
    r'รับเงินโอน\s*([\d,]+\.?\d*)\s*(?:THB|บาท)',
    r'คุณได้รับโอนเงิน\s*([\d,]+\.?\d*)\s*(?:THB|บาท)',
    # BBL / KTB / BAY / TTB / GSB
    r'รับโอนเงิน\s*([\d,]+\.?\d*)\s*(?:THB|บาท)',
    r'ได้รับโอนเงิน[^0-9]{0,20}([\d,]+\.?\d*)\s*(?:THB|บาท)',
    r'โอนสำเร็จ[^0-9]{0,20}([\d,]+\.?\d*)\s*(?:THB|บาท)',
    r'เงินเข้า\s*([\d,]+\.?\d*)\s*(?:THB|บาท)',
    # Generic near PromptPay keyword
    r'(?:PromptPay|พร้อมเพย์)[^0-9]{0,30}([\d,]+\.?\d*)\s*(?:THB|บาท)',
    r'\+\s*([\d,]+\.\d{2})\s*(?:THB|บาท)',
]
PATTERNS = [re.compile(p, re.IGNORECASE | re.DOTALL) for p in _PATTERNS_RAW]


def parse_promptpay_amount(text: str) -> Optional[float]:
    """Return THB amount found in SMS text, or None."""
    for pat in PATTERNS:
        m = pat.search(text)
        if m:
            raw = m.group(1).replace(",", "").strip()
            try:
                return float(raw)
            except ValueError:
                continue
    return None


# ══════════════════════════════════════════════════════════════════════════════
# GSM 03.38 7-BIT ALPHABET
# ══════════════════════════════════════════════════════════════════════════════
_GSM7_BASE = (
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ"
    " !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§"
    "¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM7_EXT = {
    0x0A: "\f", 0x14: "^", 0x28: "{", 0x29: "}", 0x2F: "\\",
    0x3C: "[", 0x3D: "~", 0x3E: "]", 0x40: "|", 0x65: "€",
}


def _unpack_septets(data: bytes, num_septets: int, skip_bits: int = 0) -> str:
    """Unpack GSM 7-bit packed data into text."""
    chars, carry, carry_bits = [], 0, 0
    bit_pos = 0
    septets = []
    total_bits = len(data) * 8
    pos = skip_bits
    while pos + 7 <= total_bits and len(septets) < num_septets:
        byte_i, bit_i = divmod(pos, 8)
        val = data[byte_i] >> bit_i
        got = 8 - bit_i
        if got < 7 and byte_i + 1 < len(data):
            val |= data[byte_i + 1] << got
        septets.append(val & 0x7F)
        pos += 7
    # Map septets → chars (handle 0x1B extension escape)
    out, i = [], 0
    while i < len(septets):
        s = septets[i]
        if s == 0x1B and i + 1 < len(septets):
            out.append(_GSM7_EXT.get(septets[i + 1], " "))
            i += 2
        else:
            out.append(_GSM7_BASE[s] if s < 128 else " ")
            i += 1
    return "".join(out)


# ══════════════════════════════════════════════════════════════════════════════
# PDU DECODER (SMS-DELIVER)
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class DecodedSMS:
    sender:    str
    scts:      str            # service-centre timestamp "YY-MM-DD HH:MM:SS"
    text:      str
    concat:    Optional[tuple] = None   # (ref, total, seq) if multipart


def _swap_semi_octets(data: bytes, digits: int) -> str:
    out = []
    for b in data:
        out.append(str(b & 0x0F))
        out.append(str(b >> 4))
    s = "".join(out)[:digits]
    return s


def decode_pdu(pdu_hex: str) -> DecodedSMS:
    """
    Decode an SMS-DELIVER PDU (incoming message).
    Handles: numeric + alphanumeric senders, GSM7 / 8-bit / UCS2 bodies,
    concatenation UDH (8-bit and 16-bit reference).
    Raises ValueError on malformed input.
    """
    try:
        return _decode_pdu_inner(pdu_hex)
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Malformed PDU: {e}") from e


def _decode_pdu_inner(pdu_hex: str) -> DecodedSMS:
    raw = bytes.fromhex(pdu_hex.strip())
    i = 0

    # ── SMSC ────────────────────────────────────────────────────────────────
    smsc_len = raw[i]; i += 1 + smsc_len

    # ── First octet ─────────────────────────────────────────────────────────
    first = raw[i]; i += 1
    mti  = first & 0x03
    udhi = bool(first & 0x40)
    if mti not in (0, 3):  # 0 = SMS-DELIVER (3 = reserved, treat as deliver)
        raise ValueError(f"Not an SMS-DELIVER PDU (MTI={mti})")

    # ── Sender address ──────────────────────────────────────────────────────
    sender_digits = raw[i]; i += 1
    sender_type   = raw[i]; i += 1
    sender_bytes  = (sender_digits + 1) // 2
    sender_raw    = raw[i:i + sender_bytes]; i += sender_bytes

    if (sender_type & 0x70) == 0x50:
        # Alphanumeric sender (banks: "KBank", "SCB") — GSM 7-bit packed
        n_sept = (sender_digits * 4) // 7
        sender = _unpack_septets(sender_raw, n_sept).rstrip("\x00 @")
    else:
        sender = _swap_semi_octets(sender_raw, sender_digits)
        sender = sender.replace("f", "").replace("F", "")
        if (sender_type & 0x70) == 0x10:   # international
            sender = "+" + sender

    # ── PID, DCS ────────────────────────────────────────────────────────────
    i += 1                       # TP-PID (unused)
    dcs = raw[i]; i += 1

    # ── SCTS (7 octets, nibble-swapped) ─────────────────────────────────────
    ts = raw[i:i + 7]; i += 7
    def _bcd(b): return (b & 0x0F) * 10 + (b >> 4)
    scts = (f"{_bcd(ts[0]):02d}-{_bcd(ts[1]):02d}-{_bcd(ts[2]):02d} "
            f"{_bcd(ts[3]):02d}:{_bcd(ts[4]):02d}:{_bcd(ts[5]):02d}")

    # ── User data ───────────────────────────────────────────────────────────
    udl = raw[i]; i += 1
    ud  = raw[i:]

    concat = None
    udh_octets = 0
    if udhi and ud:
        udhl = ud[0]
        udh_octets = udhl + 1
        j = 1
        while j < udh_octets and j + 1 < len(ud):
            iei, ielen = ud[j], ud[j + 1]
            iedata = ud[j + 2: j + 2 + ielen]
            if iei == 0x00 and ielen == 3:      # concat, 8-bit ref
                concat = (iedata[0], iedata[1], iedata[2])
            elif iei == 0x08 and ielen == 4:    # concat, 16-bit ref
                concat = ((iedata[0] << 8) | iedata[1], iedata[2], iedata[3])
            j += 2 + ielen

    # Alphabet from DCS (covers general 0x00–0x7F and 0xF0 groups)
    if (dcs & 0xC0) in (0x00, 0x40):
        alphabet = (dcs >> 2) & 0x03          # 0 GSM7, 1 8bit, 2 UCS2
    elif (dcs & 0xF0) == 0xF0:
        alphabet = 1 if (dcs & 0x04) else 0
    else:
        alphabet = 0

    if alphabet == 2:                          # UCS2
        body = ud[udh_octets:]
        # UDL is octets; trim to even length defensively
        if len(body) % 2:
            body = body[:-1]
        text = body.decode("utf-16-be", errors="replace")
    elif alphabet == 1:                        # 8-bit
        text = ud[udh_octets:].decode("latin-1", errors="replace")
    else:                                      # GSM 7-bit
        if udh_octets:
            # Septet boundary alignment: UD starts after UDH + fill bits
            fill = (7 - (udh_octets * 8) % 7) % 7
            n_septets = udl - (udh_octets * 8 + fill) // 7
            text = _unpack_septets(ud, n_septets,
                                   skip_bits=udh_octets * 8 + fill)
        else:
            text = _unpack_septets(ud, udl)

    return DecodedSMS(sender=sender, scts=scts, text=text, concat=concat)


# ══════════════════════════════════════════════════════════════════════════════
# DATA CLASSES
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class StoredSMS:
    index:   int
    decoded: DecodedSMS


@dataclass
class PaymentWatch:
    expected_amount: float
    tolerance:       float
    started_at:      datetime
    timeout_at:      datetime
    status:          str = "pending"   # pending | verified | timeout | cancelled
    verified_amount: float = 0.0
    verified_bank:   str   = ""
    verified_at:     Optional[datetime] = None


# ══════════════════════════════════════════════════════════════════════════════
# A7670E MODEM DRIVER (PDU mode)
# ══════════════════════════════════════════════════════════════════════════════

class A7670EModem:
    """Low-level serial AT driver. All I/O guarded by a lock."""

    def __init__(self, port: str, baud: int = 115200, timeout: float = 5.0):
        self.port    = port
        self.baud    = baud
        self.timeout = timeout
        self._ser: Optional[serial.Serial] = None
        self._lock   = threading.Lock()

    # ── Connection ──────────────────────────────────────────────────────────

    def connect(self) -> bool:
        try:
            self._ser = serial.Serial(
                self.port, self.baud,
                timeout=self.timeout, write_timeout=self.timeout,
            )
            time.sleep(0.8)

            if "OK" not in self._cmd("AT"):
                log.error(f"Modem not responding on {self.port}")
                self.disconnect()
                return False

            self._cmd("ATE0")               # echo off
            self._cmd("AT+CMGF=0")          # PDU mode ← charset-independent
            self._cmd("AT+CNMI=0,0,0,0,0")  # no unsolicited URCs; we poll
            # Deterministic storage: read/write/receive all on module memory
            self._cmd('AT+CPMS="ME","ME","ME"')
            log.info(f"A7670E ready on {self.port} @ {self.baud} (PDU mode)")
            return True
        except serial.SerialException as e:
            log.error(f"Serial connect failed on {self.port}: {e}")
            self._ser = None
            return False

    def disconnect(self):
        if self._ser:
            try:
                self._ser.close()
            except Exception:
                pass
        self._ser = None

    def is_connected(self) -> bool:
        return self._ser is not None and self._ser.is_open

    # ── AT plumbing ─────────────────────────────────────────────────────────

    def _cmd(self, cmd: str, wait: float = 8.0) -> str:
        with self._lock:
            try:
                return self._raw_cmd(cmd, wait)
            except serial.SerialException:
                raise
            except Exception as e:
                log.error(f"AT error ({cmd!r}): {e}")
                return ""

    def _raw_cmd(self, cmd: str, wait: float) -> str:
        if not self._ser or not self._ser.is_open:
            raise serial.SerialException("Modem not connected")
        self._ser.reset_input_buffer()
        self._ser.write((cmd + "\r\n").encode())
        self._ser.flush()

        buf, deadline, last_rx = bytearray(), time.time() + wait, time.time()
        while time.time() < deadline:
            n = self._ser.in_waiting
            if n:
                buf.extend(self._ser.read(n))
                last_rx = time.time()
                tail = bytes(buf[-16:]).decode("latin-1", errors="replace").rstrip()
                if tail.endswith("OK") or tail.endswith("ERROR") or "+CMS ERROR" in tail:
                    time.sleep(0.05)
                    if self._ser.in_waiting:
                        buf.extend(self._ser.read(self._ser.in_waiting))
                    break
            else:
                if buf and (time.time() - last_rx) > 0.4:
                    break
                time.sleep(0.05)
        resp = buf.decode("latin-1", errors="replace").strip()
        log.debug(f"AT {cmd!r} → {resp[:200]!r}")
        return resp

    # ── SMS (PDU mode) ──────────────────────────────────────────────────────

    def read_all_sms(self) -> list[StoredSMS]:
        """AT+CMGL=4 (all) in PDU mode. Undecodable PDUs are logged+skipped."""
        resp = self._cmd("AT+CMGL=4", wait=20.0)
        out = []
        lines = [l.strip() for l in resp.splitlines() if l.strip()]
        k = 0
        while k < len(lines):
            m = re.match(r"\+CMGL:\s*(\d+),", lines[k])
            if m and k + 1 < len(lines):
                idx, pdu_line = int(m.group(1)), lines[k + 1]
                if re.fullmatch(r"[0-9A-Fa-f]+", pdu_line):
                    try:
                        out.append(StoredSMS(idx, decode_pdu(pdu_line)))
                    except Exception as e:
                        log.warning(f"PDU decode failed idx={idx}: {e}")
                    k += 2
                    continue
            k += 1
        return out

    def delete_sms(self, index: int) -> bool:
        return "OK" in self._cmd(f"AT+CMGD={index}")

    def delete_all_sms(self):
        """Wipe both storages so no stale message can false-verify."""
        for mem in ("ME", "SM"):
            self._cmd(f'AT+CPMS="{mem}","{mem}","{mem}"')
            self._cmd("AT+CMGD=1,4", wait=15.0)
        self._cmd('AT+CPMS="ME","ME","ME"')

    # ── Status queries (for admin screen) ───────────────────────────────────

    def signal_quality(self) -> dict:
        m = re.search(r"\+CSQ:\s*(\d+),(\d+)", self._cmd("AT+CSQ"))
        if m:
            rssi = int(m.group(1))
            return {
                "rssi": rssi,
                "dbm":  -113 + rssi * 2 if rssi < 99 else None,
                "bars": min(4, rssi // 7) if rssi < 99 else 0,
            }
        return {"rssi": 99, "dbm": None, "bars": 0}

    def network_status(self) -> str:
        m = re.search(r"\+CREG:\s*\d+,(\d+)", self._cmd("AT+CREG?"))
        return {
            "1": "registered", "2": "searching", "3": "denied", "5": "roaming",
        }.get(m.group(1), "not_registered") if m else "unknown"

    def sim_ready(self) -> bool:
        return "READY" in self._cmd("AT+CPIN?")

    def operator(self) -> str:
        m = re.search(r'\+COPS:\s*\d+,\d+,"([^"]+)"', self._cmd("AT+COPS?"))
        return m.group(1) if m else "unknown"


# ══════════════════════════════════════════════════════════════════════════════
# PAYMENT WATCHER
# ══════════════════════════════════════════════════════════════════════════════

class SMSPaymentWatcher:
    """
    Background thread polls modem, reassembles multipart SMS, matches
    PromptPay patterns against the active payment watch.
    """

    MULTIPART_WAIT_S = 60      # max wait for missing parts before using partial
    PROCESSED_KEEP   = 200     # content-hash dedupe ring size

    def __init__(self, cfg: dict):
        self._cfg_port       = cfg.get("sms_port", "/dev/ttyUSB2")
        self._baud           = int(cfg.get("sms_baud", 115200))
        self._poll_interval  = max(1, int(cfg.get("sms_poll_interval", 3)))
        self._tolerance      = float(cfg.get("sms_amount_tolerance", 0.5))
        self._default_timeout = int(cfg.get("sms_payment_timeout", 120))

        self._modem: Optional[A7670EModem] = None
        self._watch: Optional[PaymentWatch] = None
        self._lock    = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None

        # (sender, ref) → {"parts": {seq: text}, "total": n,
        #                  "indices": set, "first_seen": ts}
        self._multipart: dict = {}
        # content hashes of already-processed messages (index-reuse safe)
        self._processed: deque = deque(maxlen=self.PROCESSED_KEEP)

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def start(self) -> bool:
        """Connect modem, wipe stale SMS, start poll thread. Non-fatal on fail."""
        port = self._cfg_port
        if port == "auto":
            port = detect_modem_port() or "/dev/ttyUSB2"
        self._modem = A7670EModem(port, self._baud)

        if not self._modem.connect():
            log.warning("A7670E unavailable — SMS payment disabled")
            return False

        try:
            self._modem.delete_all_sms()   # clean slate: no stale messages
            log.info("Modem SMS storage cleared")
        except Exception as e:
            log.warning(f"Could not clear SMS storage: {e}")

        self._running = True
        self._thread = threading.Thread(
            target=self._poll_loop, daemon=True, name="sms-payment-watcher")
        self._thread.start()
        return True

    def stop(self):
        self._running = False
        if self._modem:
            self._modem.disconnect()

    def is_ready(self) -> bool:
        return self._modem is not None and self._modem.is_connected()

    # ── Public API ───────────────────────────────────────────────────────────

    def start_watch(self, amount: float, timeout_seconds: int = 0):
        timeout_seconds = timeout_seconds or self._default_timeout
        now = datetime.now()
        with self._lock:
            self._watch = PaymentWatch(
                expected_amount=amount,
                tolerance=self._tolerance,
                started_at=now,
                timeout_at=now + timedelta(seconds=timeout_seconds),
            )
        log.info(f"💳 Watching for {amount:.2f} THB ±{self._tolerance:.2f}, "
                 f"timeout {timeout_seconds}s")

    def check_status(self) -> dict:
        with self._lock:
            if self._watch is None:
                return {"status": "idle"}
            w = self._watch
            if w.status == "pending" and datetime.now() >= w.timeout_at:
                w.status = "timeout"
                log.info("Payment watch timed out")
            return {
                "status":            w.status,
                "expected_amount":   w.expected_amount,
                "verified_amount":   w.verified_amount,
                "verified_bank":     w.verified_bank,
                "verified_at":       w.verified_at.isoformat() if w.verified_at else None,
                "elapsed_seconds":   int((datetime.now() - w.started_at).total_seconds()),
                "remaining_seconds": max(0, int((w.timeout_at - datetime.now()).total_seconds())),
            }

    def cancel_watch(self):
        with self._lock:
            if self._watch and self._watch.status == "pending":
                self._watch.status = "cancelled"
                log.info("Payment watch cancelled")

    def clear_watch(self):
        """Called on session reset so a stale 'verified' can't leak forward."""
        with self._lock:
            self._watch = None

    def manual_override(self):
        """Staff visually confirmed payment. Marks watch verified (bank=MANUAL)."""
        with self._lock:
            if self._watch is None:
                self._watch = PaymentWatch(
                    expected_amount=0.0, tolerance=0.0,
                    started_at=datetime.now(),
                    timeout_at=datetime.now(),
                )
            self._watch.status          = "verified"
            self._watch.verified_bank   = "MANUAL"
            self._watch.verified_at     = datetime.now()
        log.info("Payment manually confirmed by staff")

    def payment_verified(self) -> bool:
        with self._lock:
            return self._watch is not None and self._watch.status == "verified"

    def modem_status(self) -> dict:
        if not self.is_ready():
            return {"connected": False, "port": getattr(self._modem, "port", self._cfg_port)}
        try:
            return {
                "connected": True,
                "port":      self._modem.port,
                "sim_ready": self._modem.sim_ready(),
                "network":   self._modem.network_status(),
                "operator":  self._modem.operator(),
                "signal":    self._modem.signal_quality(),
            }
        except Exception as e:
            return {"connected": True, "port": self._modem.port, "error": str(e)}

    # ── Poll loop ────────────────────────────────────────────────────────────

    def _poll_loop(self):
        log.info(f"SMS poll loop running (every {self._poll_interval}s)")
        while self._running:
            try:
                self._poll_once()
            except serial.SerialException as e:
                log.error(f"Modem serial error: {e} — reconnecting in 10s")
                self._modem.disconnect()
                time.sleep(10)
                self._modem.connect()
            except Exception as e:
                log.error(f"SMS poll error: {e}")
            time.sleep(self._poll_interval)

    def _poll_once(self):
        messages = self._modem.read_all_sms()
        if not messages:
            self._flush_stale_multipart()
            return

        singles: list[StoredSMS] = []
        for sms in messages:
            d = sms.decoded
            if d.concat:
                ref, total, seq = d.concat
                key = (d.sender, ref)
                entry = self._multipart.setdefault(
                    key, {"parts": {}, "total": total,
                          "indices": set(), "first_seen": time.time()})
                entry["parts"][seq] = d.text
                entry["indices"].add(sms.index)
            else:
                singles.append(sms)

        # Complete single-part messages
        for sms in singles:
            self._process_text(sms.decoded.sender, sms.decoded.scts,
                               sms.decoded.text, {sms.index})

        # Complete multipart groups
        done_keys = [k for k, e in self._multipart.items()
                     if len(e["parts"]) >= e["total"]]
        for k in done_keys:
            e = self._multipart.pop(k)
            text = "".join(e["parts"][s] for s in sorted(e["parts"]))
            self._process_text(k[0], "", text, e["indices"])

        self._flush_stale_multipart()

    def _flush_stale_multipart(self):
        now = time.time()
        stale = [k for k, e in self._multipart.items()
                 if now - e["first_seen"] > self.MULTIPART_WAIT_S]
        for k in stale:
            e = self._multipart.pop(k)
            text = "".join(e["parts"][s] for s in sorted(e["parts"]))
            log.warning(f"Multipart incomplete from {k[0]!r} — using partial")
            self._process_text(k[0], "", text, e["indices"])

    def _process_text(self, sender: str, scts: str, text: str, indices: set):
        # Content-hash dedupe — survives modem index reuse after deletion
        h = hashlib.sha1(f"{sender}|{scts}|{text}".encode()).hexdigest()
        if h in self._processed:
            self._delete(indices)
            return
        self._processed.append(h)

        log.info(f"SMS from {sender!r}: {text[:140]!r}")
        self._try_verify(sender, text)
        self._delete(indices)

    def _delete(self, indices: set):
        for idx in indices:
            try:
                self._modem.delete_sms(idx)
            except Exception:
                pass

    def _try_verify(self, sender: str, text: str):
        amount = parse_promptpay_amount(text)
        if amount is None:
            return
        with self._lock:   # single lock scope — no cancel/verify race
            w = self._watch
            if w is None or w.status != "pending":
                return
            log.info(f"PromptPay {amount:.2f} THB detected "
                     f"(expecting {w.expected_amount:.2f} ±{w.tolerance:.2f})")
            if abs(amount - w.expected_amount) <= w.tolerance:
                w.status          = "verified"
                w.verified_amount = amount
                w.verified_bank   = sender
                w.verified_at     = datetime.now()
                log.info(f"✅ Payment verified: {amount:.2f} THB from {sender!r}")
            else:
                log.warning(f"⚠️ Amount mismatch: got {amount:.2f}, "
                            f"expected {w.expected_amount:.2f}")


# ══════════════════════════════════════════════════════════════════════════════
# PORT AUTO-DETECTION
# ══════════════════════════════════════════════════════════════════════════════

def detect_modem_port() -> Optional[str]:
    """Probe likely serial ports with AT; return first that answers OK."""
    if sys.platform == "darwin":
        candidates = sorted(glob.glob("/dev/cu.usbmodem*") +
                            glob.glob("/dev/cu.usbserial-*"))
    else:
        candidates = ["/dev/ttyUSB2", "/dev/ttyUSB1", "/dev/ttyUSB0", "/dev/ttyUSB3"]

    for port in candidates:
        try:
            s = serial.Serial(port, 115200, timeout=2.0)
            s.reset_input_buffer()
            s.write(b"AT\r\n")
            time.sleep(0.5)
            resp = s.read(s.in_waiting or 64).decode("latin-1", errors="replace")
            s.close()
            if "OK" in resp:
                log.info(f"Auto-detected A7670E AT port: {port}")
                return port
        except Exception:
            continue
    log.warning("Could not auto-detect A7670E port")
    return None
