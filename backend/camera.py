"""
Camera manager — wraps OpenCV for the Ugreen 1080p USB webcam.
Handles preview frames and full-res photo capture.
Falls back to a synthetic simulation frame when no camera is attached.
"""

import sys
import cv2
import time
import logging
import io
import numpy as np
from pathlib import Path
from datetime import datetime

log = logging.getLogger("photobooth.camera")


class CameraManager:
    def __init__(self, cfg: dict):
        self.cfg      = cfg
        self.index    = cfg.get("camera_index", 0)
        # The live preview is shown mirrored (selfie-style). The browser capture
        # path bakes that mirror into the uploaded JPEG. When the backend capture
        # path is used instead (fallback, or headless), match that orientation so
        # the saved photo looks like what the customer saw. Configurable in case a
        # future non-selfie setup wants it off.
        self.mirror_capture = cfg.get("camera_mirror_capture", True)
        self.sim_mode = False   # set True when no real camera found
        self.cap      = None
        self._open()

    # ── Open ──────────────────────────────────────────────────────────────────

    def _open(self):
        """Open the webcam. Uses V4L2 on Linux, default backend elsewhere."""
        for attempt in range(2):
            if sys.platform.startswith("linux"):
                cap = cv2.VideoCapture(self.index, cv2.CAP_V4L2)
            else:
                cap = cv2.VideoCapture(self.index)

            if cap.isOpened():
                cap.set(cv2.CAP_PROP_FRAME_WIDTH,  self.cfg.get("camera_width",  1920))
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.cfg.get("camera_height", 1080))
                cap.set(cv2.CAP_PROP_AUTOFOCUS, 1)
                # Warm up — discard first few frames (exposure settling)
                for _ in range(5):
                    cap.read()
                self.cap = cap
                self.sim_mode = False
                log.info(
                    f"Camera opened: index={self.index} "
                    f"{int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))}×"
                    f"{int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))}"
                )
                return
            cap.release()
            time.sleep(0.5)

        log.warning(
            f"Camera index {self.index} not found — running in SIMULATION mode. "
            "Synthetic frames will be used."
        )
        self.cap = None
        self.sim_mode = True

    def is_available(self) -> bool:
        return self.sim_mode or (self.cap is not None and self.cap.isOpened())

    def is_simulated(self) -> bool:
        """True when no real camera was found and synthetic frames are used."""
        return self.sim_mode

    # ── Frame reading ──────────────────────────────────────────────────────────

    def _read_frame(self):
        """Returns one BGR frame (numpy array). Auto-reopens or simulates."""
        if self.sim_mode:
            return self._generate_sim_frame()

        if self.cap is None or not self.cap.isOpened():
            self._open()

        if self.sim_mode:
            return self._generate_sim_frame()

        ok, frame = self.cap.read()
        if not ok:
            self._open()
            if self.sim_mode:
                return self._generate_sim_frame()
            ok, frame = self.cap.read()
            if not ok:
                raise RuntimeError("Failed to read camera frame")
        return frame

    def _generate_sim_frame(self) -> np.ndarray:
        """
        Generates a 1080p synthetic camera frame for development without hardware.
        Shows an animated gradient, a face outline placeholder, and the timestamp.
        """
        h, w = 1080, 1920
        t     = time.time()
        frame = np.zeros((h, w, 3), dtype=np.uint8)

        # Animated gradient — vectorised over columns (no Python loop)
        cols = np.arange(w, dtype=np.float32)
        base = (30 + 25 * np.abs(np.sin(cols / w * np.pi + t * 0.5))).astype(np.uint8)
        frame[:, :, 0] = base                                                   # B
        frame[:, :, 1] = np.clip(base.astype(np.int16) + 15, 0, 255).astype(np.uint8)  # G
        frame[:, :, 2] = np.clip(base.astype(np.int16) + 10, 0, 255).astype(np.uint8)  # R

        # Face circle placeholder
        cx, cy, r = w // 2, h // 2 - 60, 260
        cv2.circle(frame, (cx, cy), r, (100, 140, 100), 3)
        cv2.ellipse(frame, (cx, cy + r + 120), (180, 60), 0, 0, 180, (80, 120, 80), 3)

        # Eyes
        cv2.circle(frame, (cx - 90, cy - 60), 40, (120, 160, 120), 2)
        cv2.circle(frame, (cx + 90, cy - 60), 40, (120, 160, 120), 2)

        # Labels
        ts = datetime.now().strftime("%H:%M:%S")
        cv2.putText(frame, "SIMULATED CAMERA", (w//2 - 280, 80),
                    cv2.FONT_HERSHEY_DUPLEX, 1.8, (0, 200, 120), 3)
        cv2.putText(frame, ts, (w//2 - 80, 140),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.4, (80, 180, 100), 2)
        cv2.putText(frame, "No webcam detected", (w//2 - 200, h - 60),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.2, (60, 100, 80), 2)
        return frame

    # ── Public API ─────────────────────────────────────────────────────────────

    def capture_preview_jpeg(self, quality: int = 80) -> io.BytesIO:
        """Returns a low-res JPEG frame for the live preview stream."""
        frame = self._read_frame()
        frame = cv2.flip(frame, 1)          # mirror (selfie-style)
        preview = cv2.resize(frame, (640, 480))
        ok, buf = cv2.imencode(".jpg", preview, [cv2.IMWRITE_JPEG_QUALITY, quality])
        if not ok:
            raise RuntimeError("Failed to encode preview frame")
        return io.BytesIO(buf.tobytes())

    def capture_photo(self, save_dir: Path, shot_index: int) -> Path:
        """
        Captures a full-resolution photo, saves as JPEG.
        Returns path to the saved file.
        """
        if not self.sim_mode:
            # Discard a couple of frames so auto-exposure catches up
            for _ in range(3):
                self._read_frame()

        frame = self._read_frame()
        if self.mirror_capture:
            frame = cv2.flip(frame, 1)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename  = f"shot_{shot_index}_{timestamp}.jpg"
        path      = save_dir / filename

        ok = cv2.imwrite(str(path), frame, [cv2.IMWRITE_JPEG_QUALITY, 95])
        if not ok:
            raise RuntimeError(f"Failed to save photo to {path}")

        log.info(f"Photo saved: {path} ({frame.shape[1]}×{frame.shape[0]})"
                 + (" [SIM]" if self.sim_mode else ""))
        return path

    def release(self):
        if self.cap:
            self.cap.release()
            self.cap = None
            log.info("Camera released")
