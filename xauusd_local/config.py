"""
config.py — All settings for the XAUUSD local bot.
Edit this file to change behaviour. No other file needs touching.
"""

# ── Credentials ───────────────────────────────────────────────────────────────
import os

ANTHROPIC_API_KEY  = os.environ.get("ANTHROPIC_API_KEY", "")   # not used — local only
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID",   "")

# ── Ollama models ─────────────────────────────────────────────────────────────
VISION_MODEL    = "qwen2.5vl:latest"     # eyes — chart extraction only
REASONING_MODEL = "qwen3.5:latest"          # brain — explanations + command parsing
INTENT_MODEL    = "qwen2.5:7b"             # fast — intent classification only

OLLAMA_BASE_URL = "http://localhost:11434"

# ── Session window (UTC hours) ────────────────────────────────────────────────
SESSION_START_UTC = 2    # 10PM EST
SESSION_END_UTC   = 4    # midnight EST

# ── Scan settings ─────────────────────────────────────────────────────────────
SCAN_INTERVAL_SEC     = 120   # seconds between scans
CANDLE_WAIT_SEC       = 1.5   # wait after candle close before screenshot
NOTIFY_INTERVAL_SEC   = 300   # 5 minutes between trade updates
MIN_SCORE_TO_TRADE    = 4     # 4 or 5 → trade
MAX_SL_DISTANCE       = 10.0  # reject trades with SL wider than this (points)
MAX_TP_DISTANCE       = 20.0  # reject trades with TP wider than this (points)

# ── Risk ──────────────────────────────────────────────────────────────────────
RISK_PCT_PER_TRADE    = 0.005  # 0.5% of balance per trade
MAX_LOT               = 0.3
MAX_DAILY_LOSS_PCT    = 0.02   # 2% daily loss halt
MAX_DRAWDOWN_PCT      = 0.05   # 5% overall halt
STARTING_BALANCE      = 10_000.0

# ── Monitor indices ───────────────────────────────────────────────────────────
CHART_MONITOR_INDEX   = 2      # monitor showing cTrader/TradingView chart
PRICE_MONITOR_INDEX   = 2      # monitor for OCR price extraction
SECONDARY_MONITOR_INDEX = 2    # secondary monitor for full chart capture

# ── Price OCR crop (fractions of monitor) ─────────────────────────────────────
# MONITOR INDEX: 2 (second monitor)
# REGION: Top-right corner where XAUUSD price is displayed
# Crop extracts the live price ticker ONLY
CROP_LEFT   = 0.932    # 93.2% from left
CROP_RIGHT  = 0.959    # 95.9% from right
CROP_TOP    = 0.197    # 19.7% from top
CROP_BOTTOM = 0.212    # 21.2% from top

# ── Trailing stop ─────────────────────────────────────────────────────────────
TRAIL_ACTIVATE_PCT = 0.70   # activate when 70% of TP distance reached
TRAIL_GAP_FACTOR   = 0.50   # trail SL = price - gap_factor * remaining_to_tp

# ── Notifications ─────────────────────────────────────────────────────────────
NOTIFY_INTERVAL_SEC = 300   # 5-min trade summary
SEND_CHART_IMAGE    = True  # attach screenshot on signal

# ── Logging ───────────────────────────────────────────────────────────────────
LOG_FILE      = "xauusd_bot.log"
TRADE_LOG_FILE = "trade_log.jsonl"  # one JSON line per trade for review

# ── HTF / LTF dual-chart system ───────────────────────────────────────────────
# Set HTF_BIAS_ENABLED = True once you have calibrated the tab positions below.
# When False the bot runs exactly as before (LTF only).
HTF_BIAS_ENABLED = False

# Pixel positions of the 1m and 1h chart tabs in your cTrader window.
# Run: python chart_switcher.py --find-tab ltf   (hover over tab, press Enter)
#      python chart_switcher.py --find-tab htf
# Then paste the printed coordinates here.
CHART_TAB_POSITIONS: dict = {
    "ltf": (3086, 75),
    "htf": (3273, 73)
}

# Timing constants for chart_switcher.py
SWITCHER_PRE_CAPTURE_DELAY  = 1.5   # seconds to wait before capturing after tab is active
SWITCHER_POST_CLICK_DELAY   = 2.0   # extra wait after clicking HTF tab (1h needs more render time)
SWITCHER_RETRY_COUNT        = 3     # how many capture attempts before giving up
SWITCHER_RETRY_DELAY        = 1.0   # seconds between retry attempts
