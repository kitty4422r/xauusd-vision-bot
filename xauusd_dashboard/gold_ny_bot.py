"""
gold_ny_bot.py — Tom Trades NY session rule engine for XAUUSD.

Session: 9:30–11:30 AM EST (13:30–15:30 UTC)
Runs independently alongside the existing xauusd_v2 Asia bot.
Connects to xauusd_dashboard server.py via HTTP — no code changes to server needed.

After a trade fires:
  - Takes a screenshot
  - Passes it to gold_ny_explainer.py (Qwen2.5-VL → Qwen3.5 → Telegram)

⚠️  Important: server.py defaults to _long_only = True.
    Bearish signals will be silently rejected by the server in that mode.
    Toggle via the dashboard or set _long_only = False in server.py to allow shorts.
"""

import json
import logging
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone

import pytz

from gold_ny_levels import (
    assess_condition,
    get_fallback_price,
    get_opening_range,
    get_recent_candles,
    get_session_levels,
)
from gold_ny_signal import evaluate_all
from signal_poster import post_signal

try:
    import mss
    import mss.tools
    MSS_OK = True
except ImportError:
    MSS_OK = False

try:
    from gold_ny_explainer import run_explanation_pipeline
    EXPLAINER_OK = True
except ImportError:
    EXPLAINER_OK = False
    logging.getLogger(__name__).warning(
        "gold_ny_explainer not found — trade explanations disabled"
    )

# ── Config ────────────────────────────────────────────────────────────────────
SERVER_URL    = "http://localhost:5000"
MONITOR_INDEX = 2          # secondary monitor (same as Asia bot)
SCAN_INTERVAL = 60         # seconds between rule evaluations
EST           = pytz.timezone("America/New_York")

# NY session window
NY_START = (9,  30)
NY_END   = (11, 30)
# ─────────────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("gold_ny_bot.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("gold_ny_bot")
SEP = "=" * 60


# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def in_ny_session() -> bool:
    now = datetime.now(EST)
    sh, sm = NY_START
    eh, em = NY_END
    start = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end   = now.replace(hour=eh, minute=em, second=0, microsecond=0)
    return start <= now <= end


def get_server_state() -> dict:
    try:
        with urllib.request.urlopen(f"{SERVER_URL}/api/state", timeout=2) as r:
            return json.loads(r.read())
    except Exception:
        return {}


def get_live_price() -> float | None:
    """Try server's cached OCR price first; fall back to yfinance."""
    state = get_server_state()
    p = state.get("current_price")
    if p:
        return float(p)
    return get_fallback_price()


def capture_chart() -> bytes | None:
    if not MSS_OK:
        return None
    try:
        with mss.mss() as sct:
            monitors = sct.monitors
            if MONITOR_INDEX >= len(monitors):
                logger.warning(f"Monitor {MONITOR_INDEX} not found")
                return None
            shot = sct.grab(monitors[MONITOR_INDEX])
            return mss.tools.to_png(shot.rgb, shot.size)
    except Exception as e:
        logger.warning(f"Screenshot failed: {e}")
        return None


def _parse_score(signal_text: str) -> int:
    import re
    m = re.search(r"SETUP SCORE[:\s]+(\d)", signal_text)
    return int(m.group(1)) if m else 0


# ─────────────────────────────────────────────────────────────────────────────
# MAIN CYCLE
# ─────────────────────────────────────────────────────────────────────────────

def run_cycle() -> None:
    now_est = datetime.now(EST)

    if not in_ny_session():
        h, m = now_est.hour, now_est.minute
        sh, sm = NY_START
        if (h, m) < (sh, sm):
            eta = (sh * 60 + sm) - (h * 60 + m)
            print(f"[{now_est.strftime('%H:%M')} EST] 💤 NY session starts in {eta}min")
        else:
            print(f"[{now_est.strftime('%H:%M')} EST] 🔴 NY session ended")
        return

    # ── Server guard checks ──
    state = get_server_state()

    if state.get("risk_limit_hit") or state.get("daily_halt"):
        print(f"[{now_est.strftime('%H:%M')} EST] ⛔ Risk limit active — halted")
        return

    if state.get("live_trade"):
        pnl  = state.get("live_pnl")
        sign = "+" if (pnl or 0) >= 0 else ""
        pstr = f"{sign}${pnl:.2f}" if pnl is not None else "—"
        print(f"[{now_est.strftime('%H:%M')} EST] 🔒 Trade open — bot halted | PnL: {pstr}")
        return

    logger.info(f"Cycle: {now_est.strftime('%H:%M:%S')} EST")

    # ── Fetch data ──
    current_price = get_live_price()
    if not current_price:
        logger.warning("No price available — skipping cycle")
        return

    or_levels      = get_opening_range()
    session_levels = get_session_levels()
    condition      = assess_condition()
    candles        = get_recent_candles(n=20)

    # ── Console output ──
    print(f"\n{SEP}")
    print(f"⏰  {now_est.strftime('%H:%M:%S')} EST  |  Price: {current_price}")
    if or_levels:
        br_str = ("broken UP" if or_levels["broken_up"]
                  else "broken DOWN" if or_levels["broken_down"]
                  else "intact")
        print(f"📊  OR: {or_levels['low']} ─── {or_levels['mid']} ─── {or_levels['high']}  ({br_str})")
    else:
        print("📊  OR: not yet available (before 8 AM EST)")
    print(f"📈  Condition: {condition}")
    if session_levels:
        for lv in session_levels[:5]:
            marker = "▲" if lv["type"] == "high" else "▼"
            print(f"    {marker} [{lv['session']}] {lv['price']}  ({lv.get('age_hours', '?')}h ago)")
    else:
        print("    No untested levels found")
    print(SEP)

    # ── Evaluate setups ──
    signal = evaluate_all(
        current_price  = current_price,
        or_levels      = or_levels,
        session_levels = session_levels,
        candles        = candles,
        condition      = condition,
    )

    if not signal:
        print(f"[{now_est.strftime('%H:%M')} EST] No setup active — monitoring\n")
        return

    score = _parse_score(signal)
    print(f"\n{'🔔 SIGNAL' :^60}")
    print(signal)
    print()

    # ── Post to dashboard (server.py handles cTrader execution) ──
    try:
        resp = post_signal(signal, score)
        logger.info(f"Signal posted to dashboard: {resp}")
    except Exception as e:
        logger.error(f"Failed to post signal: {e}")

    # ── Trigger Qwen explainer in background ──
    if EXPLAINER_OK:
        trade_summary = {
            "signal":    signal,
            "condition": condition,
            "or_levels": or_levels,
            "price":     current_price,
        }

        def _run_explain():
            time.sleep(4)   # let trade log first
            png = capture_chart()
            run_explanation_pipeline(png, trade_summary)

        threading.Thread(target=_run_explain, daemon=True).start()
        logger.info("Explainer thread started")


# ─────────────────────────────────────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────

def main():
    print(f"\n{'#' * 60}")
    print("  GOLD NY SESSION BOT — Tom Trades Rule Engine")
    print(f"  Session:   9:30–11:30 AM EST")
    print(f"  Explainer: {'Qwen2.5-VL + Qwen3.5 (enabled)' if EXPLAINER_OK else 'disabled'}")
    print(f"  Screenshot:{'enabled' if MSS_OK else 'disabled (pip install mss)'}")
    print(f"  ⚠  server.py long_only mode affects which signals execute")
    print(f"{'#' * 60}\n")

    # Quick connectivity check
    state = get_server_state()
    if state:
        print(f"✅ Dashboard server connected | Balance: ${state.get('balance', '?')}")
    else:
        print("⚠️  Dashboard server unreachable — signals will fail to post")
    print()

    while True:
        try:
            run_cycle()
        except KeyboardInterrupt:
            print("\nBot stopped.")
            logger.info("gold_ny_bot stopped by user.")
            break
        except Exception as e:
            logger.error(f"Unhandled: {e}", exc_info=True)
            print(f"⚠️  {e} — continuing")

        time.sleep(SCAN_INTERVAL)


if __name__ == "__main__":
    main()
