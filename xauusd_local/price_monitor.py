"""
price_monitor.py — 0.1s price extraction via OCR + trailing stop engine.
Runs as a background thread. Never blocks the main loop.
"""

import re
import time
import threading
import logging
from typing import Optional

import pytesseract
pytesseract.pytesseract.tesseract_cmd = r"C:\Users\Aayan\AppData\Local\Programs\Tesseract-OCR\tesseract.exe"

from config import (
    PRICE_MONITOR_INDEX, CROP_LEFT, CROP_RIGHT, CROP_TOP, CROP_BOTTOM,
    TRAIL_ACTIVATE_PCT, TRAIL_GAP_FACTOR
)
import state

logger = logging.getLogger("price_monitor")
_running = threading.Event()
_running.set()

# Rate limit OCR failure warnings to once every 30 seconds
_last_ocr_failure_warning = 0


def stop():
    _running.clear()


def capture_price_region():
    try:
        import mss, mss.tools
        from PIL import Image
        import io
        with mss.mss() as sct:
            monitors = sct.monitors
            if PRICE_MONITOR_INDEX >= len(monitors):
                logger.error(f"Monitor index {PRICE_MONITOR_INDEX} out of range (available: {len(monitors)})")
                return None
            mon = monitors[PRICE_MONITOR_INDEX]
            mon_w, mon_h = mon['width'], mon['height']
            
            shot = sct.grab(mon)
            if shot.rgb is None:
                logger.warning("Screenshot RGB data is None")
                return None
            png = mss.tools.to_png(shot.rgb, shot.size)
            if png is None:
                logger.warning("PNG conversion returned None")
                return None
            img = Image.open(io.BytesIO(png))
            w, h = img.size
            
            # Calculate crop pixels
            crop_left_px = int(w * CROP_LEFT)
            crop_right_px = int(w * CROP_RIGHT)
            crop_top_px = int(h * CROP_TOP)
            crop_bottom_px = int(h * CROP_BOTTOM)
            
            logger.debug(
                f"Monitor {PRICE_MONITOR_INDEX}: {mon_w}x{mon_h}, "
                f"Screenshot: {w}x{h}, "
                f"Crop pixels: ({crop_left_px}, {crop_top_px}) → ({crop_right_px}, {crop_bottom_px})"
            )
            
            cropped = img.crop((crop_left_px, crop_top_px, crop_right_px, crop_bottom_px))
            logger.debug(f"Cropped: {cropped.width}x{cropped.height}px")
            return cropped
    except Exception as e:
        logger.error(f"capture_price_region exception: {type(e).__name__}: {e}")
        return None


def ocr_price(img) -> Optional[float]:
    try:
        from PIL import ImageFilter, ImageEnhance
        global _last_ocr_failure_warning
        
        img = img.resize((img.width * 3, img.height * 3))
        img = img.convert("L")
        img = ImageEnhance.Contrast(img).enhance(3.0)
        img = img.filter(ImageFilter.SHARPEN)
        config  = "--psm 7 -c tessedit_char_whitelist=0123456789.,"
        raw     = pytesseract.image_to_string(img, config=config).strip()
        logger.debug(f"OCR raw output: '{raw}'")
        
        matches = re.findall(r"\d{1,2},\d{3}(?:\.\d+)?|\d{4}(?:\.\d+)?", raw)
        logger.debug(f"OCR regex matches: {matches}")
        
        for m in matches:
            val = round(float(m.replace(",", "")), 2)
            logger.debug(f"  Parsed {m} → {val}")
            if 1500 <= val <= 9999:
                logger.debug(f"  ✓ Valid price: {val}")
                return val
            else:
                logger.debug(f"  ✗ Out of range: {val}")
        
        # Only warn once every 30 seconds to avoid spam
        now = time.time()
        if now - _last_ocr_failure_warning > 30:
            logger.warning(f"OCR failed (chart window not visible?): no valid price in {matches}")
            _last_ocr_failure_warning = now
        return None
    except Exception as e:
        logger.error(f"ocr_price exception: {type(e).__name__}: {e}", exc_info=True)
        return None


def extract_once() -> Optional[float]:
    """Extract price once for initialization or manual calls."""
    img = capture_price_region()
    if img is None:
        logger.warning("extract_once: capture_price_region returned None")
        return state.get().current_price
    
    # Debug: save the image being processed
    try:
        img.save("debug_ocr_input.png")
        logger.debug(f"Saved debug image: {img.width}x{img.height}px")
    except Exception as e:
        logger.debug(f"Could not save debug image: {e}")
    
    price = ocr_price(img)
    if price:
        state.get().current_price = price
        logger.info(f"extract_once: captured price {price:.2f}")
    else:
        logger.warning("extract_once: ocr_price returned None")
    return state.get().current_price


def _check_trailing(price: float) -> Optional[float]:
    """Return new trail SL if update needed, else None."""
    s = state.get()
    if not s.trade_open or s.current_trade is None:
        return None

    t = s.current_trade
    side = t.side
    entry = t.entry
    tp    = t.tp
    current_sl = t.trail_sl if t.trail_sl else t.sl

    tp_dist = abs(tp - entry)
    if tp_dist <= 0:
        return None

    if side == "Buy":
        progress = (price - entry) / tp_dist
        if progress < TRAIL_ACTIVATE_PCT:
            return None
        remaining = max(tp - price, 0)
        new_sl    = round(price - remaining * TRAIL_GAP_FACTOR, 2)
        if new_sl > current_sl:
            return new_sl

    else:  # Sell
        progress = (entry - price) / tp_dist
        if progress < TRAIL_ACTIVATE_PCT:
            return None
        remaining = max(price - tp, 0)
        new_sl    = round(price + remaining * TRAIL_GAP_FACTOR, 2)
        if new_sl < current_sl:
            return new_sl

    return None


def _check_tp_sl(price: float) -> Optional[str]:
    """Return 'TP Hit' / 'SL Hit' if triggered, else None."""
    s = state.get()
    if not s.trade_open or s.current_trade is None:
        return None

    t = s.current_trade

    # 30-second cooldown after open
    if time.time() - t.opened_at < 30:
        return None

    effective_sl = t.trail_sl if t.trail_sl else t.sl

    if t.side == "Buy":
        if price >= t.tp:
            return "TP Hit"
        if price <= effective_sl:
            return "SL Hit"
    else:
        if price <= t.tp:
            return "TP Hit"
        if price >= effective_sl:
            return "SL Hit"

    return None


def run(on_tp_sl=None, on_trail=None):
    """
    Main price monitor loop. Runs as a daemon thread.
    Executes OCR capture every 0.1s to keep price data fresh.

    Callbacks:
        on_tp_sl(result: str, price: float)  — called on TP/SL hit
        on_trail(old_sl: float, new_sl: float, price: float)  — called on trail update
    """
    logger.info("Price monitor started (0.1s OCR loop)")
    tick = 0
    OCR_INTERVAL = 0.1  # seconds between OCR attempts

    while _running.is_set():
        loop_start = time.time()
        try:
            # ── Capture and OCR price from cropped region ──────────────────
            img = capture_price_region()
            if img is None:
                time.sleep(OCR_INTERVAL)
                continue

            price = ocr_price(img)
            tick += 1

            if not price:
                time.sleep(max(0, OCR_INTERVAL - (time.time() - loop_start)))
                continue

            state.get().current_price = price

            # ── Trailing stop check ────────────────────────────────────────
            new_sl = _check_trailing(price)
            if new_sl is not None:
                t = state.get().current_trade
                if t is not None:
                    old_sl = t.sl
                    state.update_trail_sl(new_sl)
                    if on_trail:
                        on_trail(old_sl, new_sl, price)

            # ── TP/SL check ────────────────────────────────────────────────
            hit = _check_tp_sl(price)
            if hit and on_tp_sl:
                on_tp_sl(hit, price)

        except Exception as e:
            logger.error(f"Price monitor error: {e}")

        elapsed = time.time() - loop_start
        time.sleep(max(0, OCR_INTERVAL - elapsed))
