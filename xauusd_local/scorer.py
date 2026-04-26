"""
scorer.py — Deterministic TomTrades rule engine.

NO AI here. Pure rule-based scoring using vision output.
This is the only thing that decides whether to trade.
"""

from dataclasses import dataclass
from typing import Optional
from vision import VisionOutput
from config import MIN_SCORE_TO_TRADE


@dataclass
class ScoreResult:
    score:        int            # 0-5
    valid_entry:  str            # "YES" / "WAIT" / "NO"
    breakdown:    dict           # which rules fired
    reason:       str            # human-readable explanation


# ── Scoring rules ─────────────────────────────────────────────────────────────
# Each rule = +1 point. Score ≥ 4 → trade. 3 → wait. ≤ 2 → no.

def score(v: VisionOutput, session_hour: Optional[int] = None,
          htf_bias: Optional[VisionOutput] = None) -> ScoreResult:
    """
    Apply TomTrades rules to vision output.
    Returns structured score result.

    htf_bias: optional VisionOutput from 1h chart.  When provided and valid,
              applies score adjustment (+0.2 aligned, -0.2 conflicting).
              Does NOT affect trade decision logic, only score arithmetic.
              If htf_bias is None or failed, behaviour is identical to
              the original single-timeframe flow.
    """
    breakdown = {}
    reasons   = []

    # ── Hard blocks (score = 0, immediate NO) ─────────────────────────────────
    if v.condition == "unclear":
        return ScoreResult(
            score=0, valid_entry="NO",
            breakdown={"hard_block": "unclear condition"},
            reason="CONDITION=Unclear — no trade per rules"
        )

    if v.shift_quality == "none":
        return ScoreResult(
            score=0, valid_entry="NO",
            breakdown={"hard_block": "no shift"},
            reason="No market structure shift visible — entry model required"
        )

    if v.cleanliness == "choppy":
        return ScoreResult(
            score=0, valid_entry="NO",
            breakdown={"hard_block": "choppy structure"},
            reason="Choppy/overlapping structure — no trade"
        )

    if session_hour is not None and session_hour == 0:
        return ScoreResult(
            score=0, valid_entry="NO",
            breakdown={"hard_block": "first hour Asia"},
            reason="First hour Asia — gold avoid rule"
        )

    # ── Soft scoring (each = +1) ───────────────────────────────────────────────

    # Rule 1: Trending range = best condition
    if v.condition == "trending_range":
        breakdown["condition"] = "+1 (trending_range)"
        score_val = 1
    elif v.condition == "range":
        breakdown["condition"] = "+0 (range — valid but not ideal)"
        score_val = 0
    else:  # trend
        breakdown["condition"] = "+0 (strong trend — continuations only)"
        score_val = 0

    total = score_val

    # Rule 2: Entry relativity
    if v.entry_relativity == "correct_half":
        breakdown["entry_relativity"] = "+1 (correct half)"
        total += 1
    elif v.entry_relativity == "wrong_half":
        breakdown["entry_relativity"] = "+0 (wrong half — ~40% win rate)"
        reasons.append("Wrong half of swing")
    else:
        breakdown["entry_relativity"] = "+0 (borderline)"

    # Rule 3: AOI present
    if v.aoi == "present":
        breakdown["aoi"] = "+1 (AOI level present)"
        total += 1
    else:
        breakdown["aoi"] = "+0 (no AOI)"
        reasons.append("No AOI level")

    # Rule 4: Shift quality
    if v.shift_quality == "impulsive":
        breakdown["shift_quality"] = "+1 (impulsive/clean shift)"
        total += 1
    else:
        breakdown["shift_quality"] = "+0 (weak shift)"
        reasons.append("Weak/rangy shift")

    # Rule 5: Structure cleanliness
    if v.cleanliness == "clean":
        breakdown["cleanliness"] = "+1 (clean structure)"
        total += 1
    else:
        breakdown["cleanliness"] = "+0 (choppy)"

    # ── Determine valid entry ──────────────────────────────────────────────────
    if total >= MIN_SCORE_TO_TRADE:
        valid = "YES"
        reason_str = f"Score {total}/5 — all key conditions met"
    elif total == 3:
        valid = "WAIT"
        reason_str = f"Score {total}/5 — marginal: " + (", ".join(reasons) if reasons else "borderline setup")
    else:
        valid = "NO"
        reason_str = f"Score {total}/5 — " + (", ".join(reasons) if reasons else "insufficient confluence")

# ── HTF bias (pure score modifier only — NEVER affects trade decision) ─────
# HTF can slightly increase/decrease confidence but cannot change YES/NO/WAIT

    if (
        htf_bias is not None
        and htf_bias.success
        and htf_bias.direction in ("bullish", "bearish")
        and v.direction in ("bullish", "bearish")
    ):

        if htf_bias.direction == v.direction:
            total += 0.2
            breakdown["htf_bias"] = "+0.2 aligned bias"
        else:
            total -= 0.2
            breakdown["htf_bias"] = "-0.2 conflicting bias"

    return ScoreResult(
        score       = total,
        valid_entry = valid,
        breakdown   = breakdown,
        reason      = reason_str
    )


def extract_prices(signal_text: str) -> Optional[tuple[float, float, float]]:
    """
    Extract entry, SL, TP from a raw signal text string.
    Used when parsing Telegram OPEN_TRADE commands.
    Returns (entry, sl, tp) or None.
    """
    import re
    nums = re.findall(r"\d{3,5}(?:\.\d{1,2})?", signal_text)
    floats = [float(n) for n in nums if 1500 < float(n) < 9999]
    if len(floats) >= 3:
        return floats[0], floats[1], floats[2]
    return None
