"""
gold_ny_signal.py — Rule-based Tom Trades NY session signal engine for XAUUSD.

Three setups (from Tom Trades videos):
  1. Break & Retest  — opening range breaks, price retests mid from the break side
  2. Bounce off Low  — price wicks an untested session low, closes back above it
  3. Rejection off High — price wicks an untested session high, closes back below it

Output: signal string in exact server.py parse_signal() format, or None.
Server requires: VALID ENTRY: Yes + SETUP SCORE >= 4 + valid price fields.
"""

import logging
from typing import Optional

logger = logging.getLogger(__name__)

# ── Thresholds (tune these as you observe live behaviour) ─────────────────────
LEVEL_PROXIMITY   = 6.0    # points — how close price must be to a level
OR_RETEST_WINDOW  = 8.0    # points — acceptable retest distance from OR mid
WICK_MIN_POINTS   = 2.0    # minimum wick size to qualify as a rejection
BREAK_MIN_POINTS  = 3.0    # minimum close distance beyond OR edge to confirm break
SL_BUFFER         = 5.0    # extra points beyond level for stop loss placement
# ─────────────────────────────────────────────────────────────────────────────


def _htf_direction(candles: list[dict]) -> str:
    """Simple HH/HL vs LH/LL direction read from recent candles."""
    if len(candles) < 6:
        return "Mixed"
    highs = [c["high"]  for c in candles]
    lows  = [c["low"]   for c in candles]
    mid   = len(highs) // 2
    # Compare recent half vs earlier half
    recent_hh = max(highs[mid:]) > max(highs[:mid])
    recent_hl = min(lows[mid:])  > min(lows[:mid])
    recent_lh = max(highs[mid:]) < max(highs[:mid])
    recent_ll = min(lows[mid:])  < min(lows[:mid])
    if recent_hh and recent_hl:
        return "Bullish"
    if recent_lh and recent_ll:
        return "Bearish"
    if recent_hh or recent_hl:
        return "Bullish"
    if recent_lh or recent_ll:
        return "Bearish"
    return "Mixed"


def _score(condition: str, direction: str, entry_rel: str,
           aoi: bool, quality: str) -> int:
    """
    Score 1–5. Signal only fires if >= 4.
    5 = all factors aligned
    4 = most factors aligned, one slightly off
    3 = marginal (filtered out by server)
    """
    pts = 0
    # Condition (+1 for best conditions)
    if condition == "Trending Range":
        pts += 1
    elif condition == "Trend":
        pts += 1
    # Clear direction
    if direction in ("Bullish", "Bearish"):
        pts += 1
    # Entry in correct half (+2) or wrong half (0)
    if entry_rel == "correct half":
        pts += 2
    elif entry_rel == "borderline":
        pts += 1
    # AOI level
    if aoi:
        pts += 1
    # Setup quality
    if quality == "clean/impulsive":
        pts += 1
    elif quality == "weak/rangy":
        pts -= 1
    return max(1, min(pts, 5))


def _fmt(session: str, condition: str, direction: str, setup_type: str,
         entry: float, sl: float, tp: float, tp_reason: str,
         entry_rel: str, aoi: bool, quality: str, score: int,
         notes: str) -> str:
    """
    Build signal string in exact format that server.py parse_signal() expects.
    Tested against all regex patterns in server.py.
    """
    valid  = "Yes" if score >= 4 else "No"
    sl_dir = "below" if direction == "Bullish" else "above"
    aoi_s  = "present" if aoi else "absent"
    return (
        f"SESSION: {session}\n"
        f"CONDITION: {condition}\n"
        f"DIRECTION: {direction}\n"
        f"SETUP TYPE: {setup_type}\n"
        f"VALID ENTRY: {valid}\n"
        f"ENTRY ZONE: around {entry}\n"
        f"STOP LOSS: {sl_dir} {sl}\n"
        f"TAKE PROFIT: {tp} ({tp_reason})\n"
        f"ENTRY RELATIVITY: {entry_rel}\n"
        f"AOI LEVEL: {aoi_s}\n"
        f"SHIFT QUALITY: {quality}\n"
        f"SETUP SCORE: {score}/5\n"
        f"NOTES: {notes}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# SETUP 1 — BREAK & RETEST
# ─────────────────────────────────────────────────────────────────────────────

def check_break_retest(
    or_levels: dict,
    candles: list[dict],
    current_price: float,
    condition: str,
) -> Optional[str]:
    """
    After a break of the opening range, wait for price to retest the mid
    from the correct side. Entry on a candle that respects the mid.

    Bullish: broke above high → retest of mid → close above mid
    Bearish: broke below low  → retest of mid → close below mid
    """
    if not or_levels or len(candles) < 2:
        return None

    or_high      = or_levels["high"]
    or_low       = or_levels["low"]
    or_mid       = or_levels["mid"]
    broken_up    = or_levels["broken_up"]
    broken_down  = or_levels["broken_down"]

    # Need a clean directional break (not both broken — choppy, skip)
    if broken_up == broken_down:
        return None

    last = candles[-1]

    # ── Bullish setup ──
    if broken_up:
        # Price must be close to mid for a retest
        if abs(current_price - or_mid) > OR_RETEST_WINDOW:
            return None
        # Candle wick touched mid but closed above it
        wick_touched = last["low"] <= or_mid + 1.0
        closed_above = last["close"] > or_mid
        if wick_touched and closed_above:
            entry = round(last["close"], 2)
            sl    = round(or_low - SL_BUFFER, 2)
            tp    = round(entry + 20.0, 2)
            score = _score(condition, "Bullish", "correct half", True, "clean/impulsive")
            if score < 4:
                return None
            return _fmt(
                session="NY", condition=condition, direction="Bullish",
                setup_type="Break And Retest",
                entry=entry, sl=sl, tp=tp,
                tp_reason=f"20pt target from OR mid {or_mid}",
                entry_rel="correct half", aoi=True,
                quality="clean/impulsive", score=score,
                notes=(f"Price broke OR high {or_high}, retesting mid {or_mid}. "
                       f"Candle closed above mid — continuation long. SL below OR low.")
            )

    # ── Bearish setup ──
    if broken_down:
        if abs(current_price - or_mid) > OR_RETEST_WINDOW:
            return None
        wick_touched = last["high"] >= or_mid - 1.0
        closed_below = last["close"] < or_mid
        if wick_touched and closed_below:
            entry = round(last["close"], 2)
            sl    = round(or_high + SL_BUFFER, 2)
            tp    = round(entry - 20.0, 2)
            score = _score(condition, "Bearish", "correct half", True, "clean/impulsive")
            if score < 4:
                return None
            return _fmt(
                session="NY", condition=condition, direction="Bearish",
                setup_type="Break And Retest",
                entry=entry, sl=sl, tp=tp,
                tp_reason=f"20pt target from OR mid {or_mid}",
                entry_rel="correct half", aoi=True,
                quality="clean/impulsive", score=score,
                notes=(f"Price broke OR low {or_low}, retesting mid {or_mid}. "
                       f"Candle closed below mid — continuation short. SL above OR high.")
            )

    return None


# ─────────────────────────────────────────────────────────────────────────────
# SETUP 2 & 3 — BOUNCE / REJECTION AT UNTESTED LEVEL
# ─────────────────────────────────────────────────────────────────────────────

def check_level_reaction(
    session_levels: list[dict],
    candles: list[dict],
    current_price: float,
    condition: str,
) -> Optional[str]:
    """
    Setup 2: Bounce off untested low — wick touches, candle closes above.
    Setup 3: Rejection off untested high — wick touches, candle closes below.

    Checks all untested levels. Returns first qualifying signal.
    Older levels (larger age_hours) checked first since they're stronger.
    """
    if not session_levels or len(candles) < 1:
        return None

    last = candles[-1]

    for level in session_levels:
        price   = level["price"]
        ltype   = level["type"]
        sess    = level["session"]
        age_h   = level.get("age_hours", 0)
        age_str = f"{age_h:.1f}h old"

        # Must be close to this level
        if abs(current_price - price) > LEVEL_PROXIMITY:
            continue

        # ── Bounce off untested low (Bullish) ──
        if ltype == "low":
            wick_low   = last["low"]
            wick_size  = price - wick_low          # how deep below the level
            close_diff = last["close"] - price     # how far above level on close

            if wick_low <= price and last["close"] > price and wick_size >= WICK_MIN_POINTS:
                quality = "clean/impulsive" if wick_size >= 5.0 else "weak/rangy"
                entry   = round(last["close"], 2)
                sl      = round(price - 10.0, 2)
                tp      = round(entry + 30.0, 2)
                score   = _score(condition, "Bullish", "correct half", True, quality)
                if score < 4:
                    logger.info(f"Level bounce at {price} scored {score}/5 — skipped")
                    continue
                return _fmt(
                    session="NY", condition=condition, direction="Bullish",
                    setup_type="Bounce Off Untested Low",
                    entry=entry, sl=sl, tp=tp,
                    tp_reason=f"30pt bounce from {sess} low ({age_str})",
                    entry_rel="correct half", aoi=True,
                    quality=quality, score=score,
                    notes=(f"Rejection wick off untested {sess} low {price} ({age_str}). "
                           f"Wick: {wick_size:.1f}pts below level. Close {close_diff:.1f}pts above. "
                           f"Buyers stepped in — targeting 30pts.")
                )

        # ── Rejection off untested high (Bearish) ──
        elif ltype == "high":
            wick_high  = last["high"]
            wick_size  = wick_high - price         # how far above the level
            close_diff = price - last["close"]     # how far below level on close

            if wick_high >= price and last["close"] < price and wick_size >= WICK_MIN_POINTS:
                quality = "clean/impulsive" if wick_size >= 5.0 else "weak/rangy"
                entry   = round(last["close"], 2)
                sl      = round(price + 10.0, 2)
                tp      = round(entry - 30.0, 2)
                score   = _score(condition, "Bearish", "correct half", True, quality)
                if score < 4:
                    logger.info(f"Level rejection at {price} scored {score}/5 — skipped")
                    continue
                return _fmt(
                    session="NY", condition=condition, direction="Bearish",
                    setup_type="Rejection Off Untested High",
                    entry=entry, sl=sl, tp=tp,
                    tp_reason=f"30pt rejection from {sess} high ({age_str})",
                    entry_rel="correct half", aoi=True,
                    quality=quality, score=score,
                    notes=(f"Rejection wick off untested {sess} high {price} ({age_str}). "
                           f"Wick: {wick_size:.1f}pts above level. Close {close_diff:.1f}pts below. "
                           f"Sellers defending level — targeting 30pts.")
                )

    return None


# ─────────────────────────────────────────────────────────────────────────────
# MAIN EVALUATOR
# ─────────────────────────────────────────────────────────────────────────────

def evaluate_all(
    current_price: float,
    or_levels: dict | None,
    session_levels: list[dict],
    candles: list[dict],
    condition: str,
) -> Optional[str]:
    """
    Evaluate all setups in priority order.
    Break & Retest checked first (highest probability per Tom Trades).
    Returns first valid signal, or None if no setup active.
    """
    # Setup 1: Break & Retest
    sig = check_break_retest(or_levels, candles, current_price, condition)
    if sig:
        logger.info("Setup 1 (Break & Retest) fired")
        return sig

    # Setup 2 & 3: Level reactions
    sig = check_level_reaction(session_levels, candles, current_price, condition)
    if sig:
        logger.info("Setup 2/3 (Level Reaction) fired")
        return sig

    return None
