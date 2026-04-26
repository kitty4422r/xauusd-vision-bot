"""
gold_ny_levels.py — Fetches OHLC and computes Tom Trades NY levels for XAUUSD.

Provides:
  - Opening range (8:00-8:15 AM EST 15m candle)
  - Untested session highs/lows (Asia prev, Asia today, London)
  - Market condition assessment (Range / Trending Range / Trend)
  - Recent completed candles for setup detection

Requires: pip install yfinance pytz
"""

import logging
from datetime import datetime, timedelta

import pytz
import yfinance as yf

logger = logging.getLogger(__name__)

EST          = pytz.timezone("America/New_York")
GOLD_TICKER  = "GC=F"   # Gold futures — most liquid, tracks spot well

# How close price must be (in points) to a level to count as "at" it
LEVEL_PROXIMITY = 5.0


# ─────────────────────────────────────────────────────────────────────────────
# DATA FETCH
# ─────────────────────────────────────────────────────────────────────────────

def _fetch(interval: str, period: str):
    """Download OHLC from yfinance with index converted to EST. Returns DataFrame or None."""
    try:
        df = yf.download(GOLD_TICKER, period=period, interval=interval,
                         progress=False, auto_adjust=True)
        if df.empty:
            logger.warning(f"yfinance empty ({GOLD_TICKER} {interval})")
            return None
        # Flatten multi-level columns if present (yfinance sometimes returns them)
        if hasattr(df.columns, "levels"):
            df.columns = df.columns.droplevel(1)
        df.index = df.index.tz_convert(EST)
        return df
    except Exception as e:
        logger.error(f"yfinance fetch failed: {e}")
        return None


# ─────────────────────────────────────────────────────────────────────────────
# OPENING RANGE
# ─────────────────────────────────────────────────────────────────────────────

def get_opening_range() -> dict | None:
    """
    Returns the 8:00-8:15 AM EST candle as the opening range.

    Returns:
        {high, low, mid, broken_up, broken_down}
        broken_up/broken_down: whether price has already closed through the range.
        Returns None if market hasn't opened or data unavailable.
    """
    df = _fetch("15m", "2d")
    if df is None:
        return None

    today    = datetime.now(EST).date()
    today_df = df[df.index.date == today]
    or_df    = today_df.between_time("08:00", "08:14")

    if or_df.empty:
        logger.info("Opening range candle not yet available (before 8:00 AM EST)")
        return None

    high = float(or_df["High"].max())
    low  = float(or_df["Low"].min())
    mid  = round((high + low) / 2, 2)

    # Check if already broken since 8:15
    after = today_df[today_df.index > or_df.index[-1]]
    broken_up   = bool((after["Close"] > high).any()) if not after.empty else False
    broken_down = bool((after["Close"] < low).any())  if not after.empty else False

    return {
        "high":        round(high, 2),
        "low":         round(low, 2),
        "mid":         mid,
        "broken_up":   broken_up,
        "broken_down": broken_down,
    }


# ─────────────────────────────────────────────────────────────────────────────
# UNTESTED SESSION LEVELS
# ─────────────────────────────────────────────────────────────────────────────

def get_session_levels() -> list[dict]:
    """
    Returns untested highs/lows from Asia (prev+today) and London sessions.
    Sorted oldest-first (older = stronger per Tom Trades logic).

    Each entry:
        {type: "high"|"low", session: str, price: float, age_hours: float}
    """
    df = _fetch("15m", "4d")
    if df is None:
        return []

    now_est = datetime.now(EST)
    today   = now_est.date()

    # (name, start_time_str, end_time_str, days_back_from_today)
    windows = [
        ("Asia (prev)",  "20:00", "23:59", 1),
        ("Asia",         "00:00", "06:59", 0),
        ("London",       "03:00", "09:29", 0),
    ]

    levels = []

    for session_name, t_start, t_end, days_back in windows:
        check_date = today - timedelta(days=days_back)
        day_df = df[df.index.date == check_date]
        if day_df.empty:
            continue

        sess_df = day_df.between_time(t_start, t_end)
        if sess_df.empty:
            continue

        sess_high = float(sess_df["High"].max())
        sess_low  = float(sess_df["Low"].min())
        sess_end  = sess_df.index[-1]

        # All candles after this session ended
        subsequent = df[df.index > sess_end]
        age_hours  = (now_est - sess_end.to_pydatetime()).total_seconds() / 3600

        if subsequent.empty:
            # Session just ended — both levels untested by definition
            high_tested = False
            low_tested  = False
        else:
            # "Tested" = price came within 0.5 points or crossed through
            high_tested = bool((subsequent["High"] >= sess_high - 0.5).any())
            low_tested  = bool((subsequent["Low"]  <= sess_low  + 0.5).any())

        if not high_tested:
            levels.append({
                "type":      "high",
                "session":   session_name,
                "price":     round(sess_high, 2),
                "age_hours": round(age_hours, 1),
            })
        if not low_tested:
            levels.append({
                "type":      "low",
                "session":   session_name,
                "price":     round(sess_low, 2),
                "age_hours": round(age_hours, 1),
            })

    # Oldest first = strongest per strategy
    levels.sort(key=lambda x: x["age_hours"], reverse=True)
    return levels


# ─────────────────────────────────────────────────────────────────────────────
# MARKET CONDITION
# ─────────────────────────────────────────────────────────────────────────────

def assess_condition(n_candles: int = 30) -> str:
    """
    Determine market condition from recent 5m candles.
    Measures average pullback depth of recent swings.

    Returns: "Range" | "Trending Range" | "Trend" | "Unclear"
    """
    df = _fetch("5m", "1d")
    if df is None or len(df) < n_candles:
        return "Unclear"

    closes = list(df["Close"].values[-n_candles:])

    # Find alternating swing highs/lows
    swings = []
    for i in range(1, len(closes) - 1):
        if closes[i] > closes[i - 1] and closes[i] > closes[i + 1]:
            swings.append(("high", float(closes[i])))
        elif closes[i] < closes[i - 1] and closes[i] < closes[i + 1]:
            swings.append(("low", float(closes[i])))

    if len(swings) < 4:
        return "Unclear"

    # Measure pullback/move ratios at each swing
    ratios = []
    for i in range(len(swings) - 2):
        t0, v0 = swings[i]
        t1, v1 = swings[i + 1]
        t2, v2 = swings[i + 2]
        if t0 != t1 and t1 != t2:  # alternating types
            move    = abs(v1 - v0)
            pullbk  = abs(v2 - v1)
            if move > 1.0:  # ignore micro noise
                ratios.append(pullbk / move)

    if not ratios:
        return "Unclear"

    avg = sum(ratios) / len(ratios)

    if avg >= 0.75:
        return "Range"
    elif avg >= 0.50:
        return "Trending Range"
    else:
        return "Trend"


# ─────────────────────────────────────────────────────────────────────────────
# CANDLE SNAPSHOT
# ─────────────────────────────────────────────────────────────────────────────

def get_recent_candles(n: int = 15) -> list[dict]:
    """
    Returns last N *completed* 5m candles as list of dicts.
    Excludes the current in-progress candle.
    """
    df = _fetch("5m", "1d")
    if df is None or df.empty:
        return []

    # Skip last row — it's the current incomplete candle
    completed = df.iloc[-(n + 1):-1]

    result = []
    for ts, row in completed.iterrows():
        result.append({
            "time":  ts.strftime("%H:%M"),
            "open":  round(float(row["Open"]),  2),
            "high":  round(float(row["High"]),  2),
            "low":   round(float(row["Low"]),   2),
            "close": round(float(row["Close"]), 2),
        })
    return result


def get_fallback_price() -> float | None:
    """Last price from yfinance — only used if OCR price feed is down."""
    try:
        t = yf.Ticker(GOLD_TICKER)
        return round(float(t.fast_info.last_price), 2)
    except Exception:
        return None
