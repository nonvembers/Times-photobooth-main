"""
Photo compositor — detects green (#00FC19) photo placeholder zones
and orange (#D88847) name placeholder zones in Canva template PNGs.

Placeholder colours:
  Green  #00FC19  → photo zone  (fill with captured photo)
  Orange #D88847  → name zone   (render customer name in Lumios Typewriter font)

Frame types:
  1 — 1-shot portrait
  2 — 2×2 grid (4 photos)
  3 — 3×2 doubled strip (3 photos, each duplicated side-by-side)
  4 — 3-row landscape (3 photos)
"""

from __future__ import annotations

import os
import sys
import cv2
import numpy as np
import logging
from pathlib import Path
from datetime import datetime
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("photobooth.compositor")

# ── Placeholder colours ────────────────────────────────────────────────────────
# Photo zones — bright green
PHOTO_RGB = (0, 252, 25)
PHOTO_TOL = 40

# Name text zones — hot pink/magenta (the '( yourname )' colour in Canva templates)
NAME_RGB  = (221, 69, 163)   # ~#DD45A3
NAME_TOL  = 45

# Text colours for rendered name
ORANGE_TEXT = (200, 110, 40)   # "name |" in classic footer


def _lumios_font(size: int, base_dir: Path) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load Lumios Typewriter Used font. Falls back gracefully."""
    # Look next to compositor.py, in the project root, and system paths
    candidates = [
        base_dir / "Lumios_Typewriter_Used.otf",
        base_dir.parent / "Lumios_Typewriter_Used.otf",
        base_dir.parent / "fonts" / "Lumios_Typewriter_Used.otf",
        Path(__file__).parent / "Lumios_Typewriter_Used.otf",
        Path(__file__).parent.parent / "Lumios_Typewriter_Used.otf",
    ]
    for p in candidates:
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size)
            except Exception:
                continue

    # System fallback
    system_mono = []
    if sys.platform == "darwin":
        system_mono = [
            "/Library/Fonts/Courier New.ttf",
            "/System/Library/Fonts/Courier.ttc",
        ]
    else:
        system_mono = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
        ]
    for p in system_mono:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue

    log.warning("Lumios Typewriter font not found — using default")
    return ImageFont.load_default()


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a general serif font for default layouts."""
    if sys.platform == "darwin":
        candidates = [
            "/Library/Fonts/Georgia.ttf",
            "/System/Library/Fonts/Supplemental/Georgia.ttf",
            "/Library/Fonts/Arial.ttf",
        ]
    else:
        candidates = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf" if bold
            else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf" if bold
            else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


class PhotoCompositor:
    def __init__(self, cfg: dict, base_dir: Path):
        self.cfg      = cfg
        self.base_dir = base_dir
        self.tmpl_dir = base_dir / "templates" / "active"
        self.out_dir  = base_dir / "photos" / "sessions"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.print_w  = cfg.get("printable_width_px", 576)

    # ── Public entry point ────────────────────────────────────────────────────

    def compose(
        self,
        photos:        list[str],
        frame_type:    int,
        template_id:   str | None,
        customer_name: str = "",
        footer_style:  str = "classic",   # "classic" | "signature" | "blank"
        mirror:        bool = False,      # flip photos horizontally
    ) -> Path:
        pil_photos = [Image.open(p).convert("RGB") for p in photos if p]
        if not pil_photos:
            raise ValueError("No photos to compose")

        # Flip photos horizontally if mirror mode is enabled
        if mirror:
            pil_photos = [photo.transpose(Image.FLIP_LEFT_RIGHT) for photo in pil_photos]
            log.info("Mirror mode enabled — photos flipped horizontally")

        if template_id:
            tmpl_path = self.tmpl_dir / f"{template_id}.png"
            if tmpl_path.exists():
                result = self._compose_with_template(
                    pil_photos, tmpl_path, frame_type,
                    customer_name, footer_style
                )
                return self._save(result)

        result = self._compose_default(pil_photos, frame_type, customer_name)
        return self._save(result)

    # ── Template composition ──────────────────────────────────────────────────

    def _compose_with_template(
        self,
        photos:        list[Image.Image],
        tmpl_path:     Path,
        frame_type:    int,
        customer_name: str,
        footer_style:  str,
    ) -> Image.Image:
        tmpl  = Image.open(tmpl_path).convert("RGBA")

        # ── Step 1: find and fill photo zones ────────────────────────────────
        photo_zones = self._find_zones_by_color(tmpl, PHOTO_RGB, PHOTO_TOL)

        if not photo_zones:
            log.warning(f"No photo zones found in {tmpl_path.name}")
            base = Image.new("RGB", tmpl.size, "white")
            base.paste(tmpl, mask=tmpl.split()[3])
            return base

        log.info(f"Found {len(photo_zones)} photo zones in {tmpl_path.name}")

        # ── Step 2: find name zones ───────────────────────────────────────────
        name_zones = self._find_zones_by_color(tmpl, NAME_RGB, NAME_TOL)
        log.info(f"Found {len(name_zones)} name zones")

        # ── Step 3: remove both placeholder colours ───────────────────────────
        base = self._remove_color_zones(tmpl.copy(), PHOTO_RGB, PHOTO_TOL)
        base = self._remove_color_zones(base,        NAME_RGB,  NAME_TOL)

        # ── Step 4: paste photos into photo zones ─────────────────────────────
        assignments = self._assign_photos_to_zones(photo_zones, photos, frame_type)
        for zone, photo in assignments:
            x, y, w, h = zone
            fitted = self._fit_photo(photo, w, h)
            base.paste(fitted, (x, y))

        # ── Step 5: flatten to RGB ────────────────────────────────────────────
        result = Image.new("RGB", base.size, "white")
        if base.mode == "RGBA":
            result.paste(base, mask=base.split()[3])
        else:
            result.paste(base)

        # ── Step 6: render name text into name zones ──────────────────────────
        if name_zones and customer_name and footer_style != "blank":
            self._render_name_text(
                result, name_zones, customer_name, footer_style, tmpl_path
            )

        return result

    def _render_name_text(
        self,
        img:          Image.Image,
        name_zones:   list[tuple],
        name:         str,
        footer_style: str,
        tmpl_path:    Path,
    ):
        """
        Draws only the customer name where the pink placeholder was.
        
        "memories  through  times" is already on the template PNG.
        Only the customer's name is rendered at runtime.

        Classic:   "name  |" (orange) left-aligned
        Signature: "( name )" (orange) centred
        Blank:     nothing
        """
        draw = ImageDraw.Draw(img)
        W    = img.width
        H    = img.height

        # Y position from pink zone
        zone_y = min(z[1] for z in name_zones)

        # Left margin: 5.2% — aligns with template layout
        left_x = int(W * 0.052)

        # Font size: ~2.2% of template height, clamped 20–40px
        font_size = max(20, min(int(H * 0.022), 40))
        font = _lumios_font(font_size, self.base_dir)

        log.info(f"Rendering name '{name}' at left_x={left_x} y={zone_y} size={font_size}px")

        if footer_style == "classic":
            # Only render: "name  |" in orange
            text = f"{name}  |"
            draw.text((left_x, zone_y), text, fill=ORANGE_TEXT, font=font)

        elif footer_style == "signature":
            # Only render: "( name )" centred in orange
            text = f"( {name} )"
            bbox = draw.textbbox((0, 0), text, font=font)
            tw   = bbox[2] - bbox[0]
            th   = bbox[3] - bbox[1]
            tx   = (W - tw) // 2
            ty   = zone_y - th // 2
            draw.text((tx, ty), text, fill=ORANGE_TEXT, font=font)
        
        # Blank footer: no text rendered

    # ── Colour zone detection ─────────────────────────────────────────────────

    def _find_zones_by_color(
        self, img: Image.Image, target_rgb: tuple, tol: int
    ) -> list[tuple]:
        """Returns sorted (x, y, w, h) bounding boxes for all blobs of target colour."""
        arr  = np.array(img.convert("RGB")).astype(np.float32)
        r, g, b = arr[:,:,0], arr[:,:,1], arr[:,:,2]
        pr, pg, pb = target_rgb

        # For green: ratio-based detection (handles compression)
        if target_rgb == PHOTO_RGB:
            mask = ((g > 180) & (g > r * 2.5) & (g > b * 2.5)).astype(np.uint8) * 255
        elif target_rgb == NAME_RGB:
            # Pink/magenta text: R and B both dominate over G
            # Lenient thresholds to catch anti-aliased text pixels
            mask = (
                (r > 120) & (g < 140) & (b > 90) &
                (r > g * 1.4) & (b > g * 1.2)
            ).astype(np.uint8) * 255
        else:
            # Generic tolerance-based
            mask = (
                (np.abs(r - pr) <= tol) &
                (np.abs(g - pg) <= tol) &
                (np.abs(b - pb) <= tol)
            ).astype(np.uint8) * 255

        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        zones = []
        for cnt in contours:
            if cv2.contourArea(cnt) < 100:
                continue
            x, y, w, h = cv2.boundingRect(cnt)
            zones.append((x, y, w, h))
        zones.sort(key=lambda z: (z[1] // 20, z[0]))
        return zones

    def _remove_color_zones(
        self, img: Image.Image, target_rgb: tuple, tol: int
    ) -> Image.Image:
        """Makes all pixels of target colour transparent."""
        arr  = np.array(img.convert("RGBA")).astype(np.float32)
        r, g, b = arr[:,:,0], arr[:,:,1], arr[:,:,2]
        pr, pg, pb = target_rgb

        if target_rgb == PHOTO_RGB:
            mask = (g > 180) & (g > r * 2.5) & (g > b * 2.5)
        elif target_rgb == NAME_RGB:
            mask = (r > 120) & (g < 140) & (b > 90) & (r > g * 1.4) & (b > g * 1.2)
        else:
            mask = (
                (np.abs(r - pr) <= tol) &
                (np.abs(g - pg) <= tol) &
                (np.abs(b - pb) <= tol)
            )
        arr_uint = arr.astype(np.uint8)
        arr_uint[mask] = [255, 255, 255, 0]
        return Image.fromarray(arr_uint, "RGBA")

    # ── Photo zone assignment ─────────────────────────────────────────────────

    def _assign_photos_to_zones(
        self, zones: list[tuple], photos: list[Image.Image], frame_type: int
    ) -> list[tuple]:
        result = []
        if frame_type == 3:
            rows = self._group_zones_by_row(zones)
            photo_idx = 0
            for row in rows:
                for zone in row:
                    result.append((zone, photos[photo_idx % len(photos)]))
                if row:
                    photo_idx += 1
        else:
            for i, zone in enumerate(zones):
                result.append((zone, photos[i % len(photos)]))
        return result

    def _group_zones_by_row(self, zones: list[tuple], threshold: int = 30) -> list[list]:
        if not zones:
            return []
        rows, current = [], [zones[0]]
        for zone in zones[1:]:
            if abs(zone[1] - current[0][1]) <= threshold:
                current.append(zone)
            else:
                rows.append(sorted(current, key=lambda z: z[0]))
                current = [zone]
        rows.append(sorted(current, key=lambda z: z[0]))
        return rows

    # ── Default layouts (no template) ─────────────────────────────────────────

    def _compose_default(self, photos, frame_type, customer_name):
        W, PAD = self.print_w, 16
        composers = {
            1: self._layout_1shot,
            2: self._layout_2x2,
            3: self._layout_3x2_doubled,
            4: self._layout_3row_landscape,
        }
        return composers.get(frame_type, self._layout_1shot)(photos, W, PAD, customer_name)

    def _header_height(self, W, PAD, name):
        scratch = Image.new("RGB", (W, 2000), "white")
        return self._header(ImageDraw.Draw(scratch), W, PAD, name)

    def _header(self, draw, W, PAD, name):
        font_lg = _load_font(36, bold=True)
        font_sm = _load_font(18)
        y = PAD
        bbox = draw.textbbox((0,0), "Times.", font=font_lg)
        draw.text(((W-bbox[2])//2, y), "Times.", fill="#1C1209", font=font_lg)
        y += bbox[3]+4
        bbox = draw.textbbox((0,0), "Photo Booth", font=font_sm)
        draw.text(((W-bbox[2])//2, y), "Photo Booth", fill="#7A6B55", font=font_sm)
        y += bbox[3]+PAD
        draw.line([(PAD,y),(W-PAD,y)], fill="#C8B89A", width=1)
        y += PAD
        if name:
            bbox = draw.textbbox((0,0), f"Dear {name}", font=font_sm)
            draw.text(((W-bbox[2])//2, y), f"Dear {name}", fill="#C8860A", font=font_sm)
            y += bbox[3]+PAD//2
        return y

    def _footer(self, draw, W, PAD, start_y):
        font = _load_font(14)
        y = start_y+PAD
        draw.line([(PAD,y),(W-PAD,y)], fill="#C8B89A", width=1)
        y += PAD
        msg = "Thank you for your memories \u2661"
        bbox = draw.textbbox((0,0), msg, font=font)
        draw.text(((W-bbox[2])//2, y), msg, fill="#7A6B55", font=font)

    def _footer_height(self, PAD):
        return PAD+PAD+24+PAD

    def _layout_1shot(self, photos, W, PAD, name):
        ph_w = W-PAD*2; ph_h = int(ph_w*4/3)
        fitted = self._fit_photo(photos[0], ph_w, ph_h)
        hdr_h = self._header_height(W, PAD, name)
        H = hdr_h+fitted.height+self._footer_height(PAD)
        img = Image.new("RGB",(W,H),"white"); draw = ImageDraw.Draw(img)
        y = self._header(draw,W,PAD,name)
        img.paste(fitted,(PAD,y)); self._footer(draw,W,PAD,y+fitted.height)
        return img

    def _layout_2x2(self, photos, W, PAD, name):
        cw=(W-PAD*3)//2; ch=int(cw*3/4)
        hdr_h=self._header_height(W,PAD,name)
        H=hdr_h+(ch+PAD)*2+self._footer_height(PAD)
        img=Image.new("RGB",(W,H),"white"); draw=ImageDraw.Draw(img)
        y=self._header(draw,W,PAD,name)
        for i,(px,py) in enumerate([(PAD,y),(PAD*2+cw,y),(PAD,y+ch+PAD),(PAD*2+cw,y+ch+PAD)]):
            img.paste(self._fit_photo(photos[i%len(photos)],cw,ch),(px,py))
        self._footer(draw,W,PAD,y+(ch+PAD)*2); return img

    def _layout_3x2_doubled(self, photos, W, PAD, name):
        cw=(W-PAD*3)//2; ch=int(cw*3/4)
        hdr_h=self._header_height(W,PAD,name)
        H=hdr_h+(ch+PAD)*3+self._footer_height(PAD)
        img=Image.new("RGB",(W,H),"white"); draw=ImageDraw.Draw(img)
        y=self._header(draw,W,PAD,name)
        for row in range(3):
            ph=photos[row%len(photos)]; ry=y+row*(ch+PAD)
            img.paste(self._fit_photo(ph,cw,ch),(PAD,ry))
            img.paste(self._fit_photo(ph,cw,ch),(PAD*2+cw,ry))
        self._footer(draw,W,PAD,y+3*(ch+PAD)); return img

    def _layout_3row_landscape(self, photos, W, PAD, name):
        cw=W-PAD*2; ch=int(cw*3/4)
        hdr_h=self._header_height(W,PAD,name)
        H=hdr_h+(ch+PAD)*3+self._footer_height(PAD)
        img=Image.new("RGB",(W,H),"white"); draw=ImageDraw.Draw(img)
        y=self._header(draw,W,PAD,name)
        for i in range(3):
            img.paste(self._fit_photo(photos[i%len(photos)],cw,ch),(PAD,y+i*(ch+PAD)))
        self._footer(draw,W,PAD,y+3*(ch+PAD)); return img

    def _fit_photo(self, photo, tw, th):
        sw,sh=photo.size; sr=sw/sh; tr=tw/th
        if sr>tr: nw=int(sh*tr); off=(sw-nw)//2; photo=photo.crop((off,0,off+nw,sh))
        else:     nh=int(sw/tr); off=(sh-nh)//2; photo=photo.crop((0,off,sw,off+nh))
        return photo.resize((tw,th),Image.LANCZOS)

    def _save(self, img):
        ts=datetime.now().strftime("%Y%m%d_%H%M%S")
        path=self.out_dir/f"composed_{ts}.png"
        img.save(str(path),"PNG")
        log.info(f"Composed: {path} ({img.width}×{img.height}px)")
        return path
