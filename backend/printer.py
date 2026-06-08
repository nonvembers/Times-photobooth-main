"""
Thermal printer controller for Xprinter XP-80T (80mm, USB, ESC/POS).
Uses python-escpos library.
Printable width: 576 dots (72mm @ 203dpi)
"""

import logging
from pathlib import Path
from PIL import Image

log = logging.getLogger("photobooth.printer")


class ThermalPrinter:
    def __init__(self, cfg: dict):
        self.cfg       = cfg
        self.usb_path  = cfg.get("printer_usb_path", "/dev/usb/lp0")
        self.print_w   = cfg.get("printable_width_px", 576)
        self._printer  = None
        self._connect()

    def _connect(self):
        """Attempt to connect to the thermal printer via USB."""
        try:
            from escpos.printer import Usb, File

            # Try USB device first (by vendor/product ID)
            # Xprinter XP-80T USB IDs
            try:
                self._printer = Usb(
                    idVendor=0x1fc9,
                    idProduct=0x2016,
                    in_ep=0x82,
                    out_ep=0x01,
                    profile="default",
                )
                log.info("Printer connected via USB (by VID/PID)")
                return
            except Exception as e:
                log.warning(f"USB VID/PID connect failed: {e}")

            # Fallback: connect via file path (/dev/usb/lp0)
            if Path(self.usb_path).exists():
                self._printer = File(self.usb_path, profile="default")
                log.info(f"Printer connected via file: {self.usb_path}")
                return

            log.warning("Printer not found — printing will be simulated")
            self._printer = None

        except ImportError:
            log.error("python-escpos not installed. Run: pip install python-escpos")
            self._printer = None

    def is_available(self) -> bool:
        return self._printer is not None

    def print_image(self, image_path: str, copies: int = 1):
        """
        Sends image to printer N times, cuts paper after each copy.
        Image must be pre-sized to printable width (576px).
        """
        path = Path(image_path)
        if not path.exists():
            raise FileNotFoundError(f"Image not found: {image_path}")

        # Ensure image is correct width for printer
        img = Image.open(path).convert("RGB")
        if img.width != self.print_w:
            ratio = self.print_w / img.width
            new_h = int(img.height * ratio)
            img = img.resize((self.print_w, new_h), Image.LANCZOS)
            log.info(f"Resized image to {self.print_w}×{new_h} for printing")

        if not self._printer:
            log.warning(f"[SIMULATED PRINT] {copies} cop{'y' if copies==1 else 'ies'} of {path.name}")
            self._simulate_print(img, copies)
            return

        for i in range(copies):
            log.info(f"Printing copy {i+1}/{copies}…")
            try:
                # Initialise printer for each copy
                self._printer.hw("init")

                # Set alignment centre
                self._printer.set(align="center")

                # Print the image
                # escpos handles the ESC/POS image protocol internally
                self._printer.image(
                    str(path),
                    impl="bitImageRaster",   # best quality for Xprinter
                    high_density_vertical=True,
                    high_density_horizontal=True,
                    center=True,
                )

                # Feed a few lines then cut
                self._printer.ln(3)
                self._printer.cut(mode="PART")  # partial cut (Xprinter supports this)

                log.info(f"Copy {i+1} printed and cut ✓")

            except Exception as e:
                log.error(f"Print error on copy {i+1}: {e}")
                raise

    def _simulate_print(self, img: Image.Image, copies: int):
        """
        When no printer is connected (dev/testing), saves a preview PNG instead.
        Useful during development on a non-Pi machine.
        """
        from datetime import datetime
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        preview_path = Path("/tmp") / f"print_preview_{ts}.png"
        img.save(str(preview_path))
        log.info(f"[SIMULATED] Would print {copies}× — preview saved: {preview_path}")

    def print_test(self):
        """Prints a simple test page to verify printer connection."""
        if not self._printer:
            log.warning("[SIMULATED] Test print")
            return
        try:
            self._printer.hw("init")
            self._printer.set(align="center", bold=True, height=2, width=2)
            self._printer.text("Times.\n")
            self._printer.set(align="center", bold=False, height=1, width=1)
            self._printer.text("Photobooth\n")
            self._printer.text("Printer test OK\n")
            self._printer.ln(3)
            self._printer.cut(mode="PART")
            log.info("Test print sent")
        except Exception as e:
            log.error(f"Test print failed: {e}")
            raise

    def cut(self):
        """Manual cut command."""
        if self._printer:
            self._printer.cut(mode="PART")
