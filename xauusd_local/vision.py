"""
vision.py — Chart extraction using Qwen2.5-VL via Ollama.

Vision model = eyes only. Returns structured fields, no decisions.
The rule engine in scorer.py makes all trading decisions.
"""

import base64
import json
import logging
import urllib.request
import urllib.error
from dataclasses import dataclass
from typing import Optional

from config import OLLAMA_BASE_URL, VISION_MODEL

logger = logging.getLogger("vision")

VISION_SYSTEM = """You are a chart reading tool for XAUUSD. Extract ONLY the following fields from the chart screenshot.
Output EXACTLY this format with no extra text, no explanations, no markdown:

CONDITION: <range|trending_range|trend|unclear>
DIRECTION: <bullish|bearish|mixed>
ENTRY_RELATIVITY: <correct_half|wrong_half|borderline|na>
AOI: <present|absent>
SHIFT_QUALITY: <impulsive|weak|none>
CLEANLINESS: <clean|choppy>

Definitions:
- CONDITION: range = corrections 75-100%, trending_range = corrections 50-75%, trend = corrections <50%, unclear = messy/unreadable
- DIRECTION: based on higher highs/lows (bullish) or lower highs/lows (bearish)
- ENTRY_RELATIVITY: correct_half = buy in bottom of bearish swing or sell in top of bullish swing
- AOI: present = there is an HTF candle direction change level nearby
- SHIFT_QUALITY: impulsive = high volume clean break, weak = low volume rangy break, none = no shift visible
- CLEANLINESS: clean = clear readable structure, choppy = overlapping messy candles

Output ONLY the 6 lines above. Nothing else."""


@dataclass
class VisionOutput:
    condition:        str   # range / trending_range / trend / unclear
    direction:        str   # bullish / bearish / mixed
    entry_relativity: str   # correct_half / wrong_half / borderline / na
    aoi:              str   # present / absent
    shift_quality:    str   # impulsive / weak / none
    cleanliness:      str   # clean / choppy
    raw:              str   # full raw output for logging
    success:          bool
    error:            Optional[str] = None


def analyze(png_bytes: bytes, live_price: Optional[float] = None, mode: str = "ltf") -> VisionOutput:
    """Send screenshot to Qwen2.5-VL, parse structured output."""
    try:
        image_b64 = base64.standard_b64encode(png_bytes).decode("utf-8")

        if mode == "htf":
            system_prompt = """
    Extract ONLY:
    CONDITION
    DIRECTION
    """
        else:
            system_prompt = VISION_SYSTEM

        price_note = ""
        if live_price and 1800 < live_price < 6000:
            price_note = f"\nCurrent XAUUSD price: {live_price:.2f}. Use this to calibrate scale."

        payload = {
            "model": VISION_MODEL,
            "stream": False,
            "messages": [
                {
                    "role": "system",
                    "content": system_prompt
                },
                {
                    "role": "user",
                    "content": f"Extract the fields from this XAUUSD chart.{price_note}",
                    "images": [image_b64]
                }
            ]
        }

        data = json.dumps(payload).encode("utf-8")
        req  = urllib.request.Request(
            f"{OLLAMA_BASE_URL}/api/chat",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST"
        )

        with urllib.request.urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read())
            raw    = result["message"]["content"].strip()
            logger.debug(f"Vision raw output:\n{raw}")
            return _parse(raw)

    except Exception as e:
        logger.error(f"Vision analysis failed: {e}")
        return VisionOutput(
            condition="unclear", direction="mixed", entry_relativity="na",
            aoi="absent", shift_quality="none", cleanliness="choppy",
            raw="", success=False, error=str(e)
        )


def _parse(raw: str) -> VisionOutput:
    """Parse the 6-line structured output."""
    fields = {}
    for line in raw.strip().splitlines():
        if ":" in line:
            key, _, val = line.partition(":")
            fields[key.strip().upper()] = val.strip().lower()

    def get(key, default="unclear"):
        return fields.get(key, default)

    return VisionOutput(
        condition        = get("CONDITION",        "unclear"),
        direction        = get("DIRECTION",        "mixed"),
        entry_relativity = get("ENTRY_RELATIVITY", "na"),
        aoi              = get("AOI",              "absent"),
        shift_quality    = get("SHIFT_QUALITY",    "none"),
        cleanliness      = get("CLEANLINESS",      "choppy"),
        raw              = raw,
        success          = True,
    )


# ── HTF bias extraction ────────────────────────────────────────────────────────
