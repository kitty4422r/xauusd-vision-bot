"""
chart_capture.py — Captures full secondary monitor screenshot for vision analysis.
"""

import logging
from config import SECONDARY_MONITOR_INDEX

logger = logging.getLogger("capture")


def capture() -> bytes | None:
    try:
        import mss
        import mss.tools
        with mss.mss() as sct:
            # Capture secondary monitor by specifying bounds directly
            # This avoids issues with pyautogui changing the monitor detection
            # Secondary monitor: starts at x=2560, full width=3840, height=2160
            monitor_bounds = {'left': 2560, 'top': 0, 'width': 3840, 'height': 2160}
            
            shot = sct.grab(monitor_bounds)
            png_bytes = mss.tools.to_png(shot.rgb, shot.size)
            logger.info(f"Full secondary monitor screenshot captured: {len(png_bytes)//1024}KB")
            return png_bytes
    except Exception as e:
        logger.error(f"Capture failed: {e}")
        return None
