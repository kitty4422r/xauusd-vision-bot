"""
main.py — XAUUSD Local Bot
Single entry point. Runs everything from one command: python main.py

Architecture:
  Thread 1 (main):     Scan loop — screenshot → vision → score → execute
  Thread 2 (daemon):   Price monitor — 1s OCR + trailing stop + TP/SL watch
  Thread 3 (daemon):   Telegram listener — command parsing + responses
"""

# ── DPI Awareness (Windows): Disable DPI scaling virtualization ─────────────────
# This ensures mss captures at actual monitor resolution, not scaled size
try:
    import ctypes
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
except Exception:
    pass  # Not on Windows or already set

import time
import logging
import sys
import threading
from datetime import datetime, timezone

# ── Logging setup (before any imports that use logger) ─────────────────────────
from config import LOG_FILE, SCAN_INTERVAL_SEC, CANDLE_WAIT_SEC, NOTIFY_INTERVAL_SEC, SESSION_START_UTC, SESSION_END_UTC

logging.basicConfig(
    level=logging.INFO,  # Changed from DEBUG
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ]
)
logger = logging.getLogger("main")

# ── Imports ────────────────────────────────────────────────────────────────────
import state
import notifier
import trade_logger
import price_monitor as pm
import telegram_listener as tl
import chart_capture
from vision    import analyze  as vision_analyze
from scorer    import score    as rule_score
from reasoner  import explain_trade, explain_no_trade
from ctrader_executor import execute_trade, manual_close, calculate_lot_size, FIELD_POSITIONS

# ── HTF / LTF dual-chart (optional) ───────────────────────────────────────────
from config import HTF_BIAS_ENABLED, CHART_TAB_POSITIONS
from chart_switcher import capture_htf_ltf_pair


# ── Status display ─────────────────────────────────────────────────────────────
SEP  = "─" * 60
SEP2 = "═" * 60


def print_status(label: str, info: dict = None):
    s = state.get()
    now = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    print(f"\n{SEP2}")
    print(f"  {label}  [{now}]")
    print(SEP2)
    if info:
        for k, v in info.items():
            print(f"  {k:<20} {v}")
    print(f"  {'Balance':<20} ${s.balance:.2f}")
    print(f"  {'Auto Trading':<20} {'ON' if s.auto_trading else 'OFF ⏸'}")
    print(f"  {'Trade Open':<20} {'YES' if s.trade_open else 'no'}")
    if s.trade_open and s.current_trade:
        t   = s.current_trade
        pnl = state.live_pnl()
        sign = "+" if (pnl or 0) >= 0 else ""
        print(f"  {'  Side':<20} {t.side}")
        print(f"  {'  Entry':<20} {t.entry}")
        print(f"  {'  SL':<20} {t.trail_sl or t.sl}")
        print(f"  {'  TP':<20} {t.tp}")
        print(f"  {'  Live PnL':<20} {sign}${pnl:.2f}" if pnl is not None else "  {'  Live PnL':<20} —")
    print(SEP2 + "\n")


# ── Trade execution ────────────────────────────────────────────────────────────

def execute(parsed_side: str, entry: float, sl: float, tp: float,
            score_val: int, vision_raw: str, png_bytes: bytes) -> bool:
    """Calculate lot size, execute on cTrader, log, notify."""
    from config import RISK_PCT_PER_TRADE, MAX_LOT, STARTING_BALANCE
    s = state.get()

    lot = calculate_lot_size(s.balance, entry, sl, RISK_PCT_PER_TRADE, MAX_LOT)
    risk_usd = round(abs(entry - sl) * lot * 100, 2)

    # Validate SL/TP distances
    from config import MAX_SL_DISTANCE, MAX_TP_DISTANCE
    sl_dist = abs(entry - sl)
    tp_dist = abs(entry - tp)
    if sl_dist > MAX_SL_DISTANCE:
        logger.warning(f"SL distance {sl_dist} > max {MAX_SL_DISTANCE} — skipping")
        return False
    if tp_dist > MAX_TP_DISTANCE:
        logger.warning(f"TP distance {tp_dist} > max {MAX_TP_DISTANCE} — skipping")
        return False

    # Dry run if cTrader not calibrated
    required_fields = ["buy_btn", "sell_btn", "quantity", "stop_loss", "take_profit", "place_order"]
    dry = not all(FIELD_POSITIONS.get(k) for k in required_fields)
    if dry:
        logger.warning("cTrader not fully calibrated — dry run only")

    result = execute_trade(
        entry=entry, sl=sl, tp=tp,
        balance=s.balance, side=parsed_side,
        risk_pct=RISK_PCT_PER_TRADE, max_lot=MAX_LOT,
        dry_run=dry
    )

    if result["status"] not in ("submitted", "dry_run"):
        logger.error(f"Execution failed: {result['errors']}")
        notifier.error(f"Execution failed: {result['errors']}")
        return False

    # Build trade state object
    import time as _time
    from state import TradeState
    t_count = s.total_trades + 1

    # Get explanation from Qwen3
    from scorer import ScoreResult
    sr = ScoreResult(score=score_val, valid_entry="YES", breakdown={}, reason="")

    # Build dummy score result for explanation
    expl = explain_trade(vision_raw, sr, entry, sl, tp, parsed_side)

    trade = TradeState(
        id          = t_count,
        side        = parsed_side,
        entry       = entry,
        sl          = sl,
        tp          = tp,
        trail_sl    = None,
        lot_size    = lot,
        risk_usd    = risk_usd,
        opened_at   = _time.time(),
        score       = score_val,
        vision_raw  = vision_raw,
        explanation = expl,
        result      = "Running",
        pnl         = None,
        closed_at   = None,
    )

    state.open_trade(trade)
    trade_logger.log_trade_open(trade)
    notifier.trade_opened(trade, expl, png_bytes if SEND_CHART_IMAGE else None)

    print_status("TRADE OPENED", {
        "Side":   parsed_side,
        "Entry":  entry,
        "SL":     sl,
        "TP":     tp,
        "Lots":   lot,
        "Score":  f"{score_val}/5",
        "Status": result["status"],
    })
    return True


from config import SEND_CHART_IMAGE


def close_trade_action(result: str, price: float = None):
    """Close open trade — called by price monitor or Telegram command."""
    s = state.get()
    if not s.trade_open or not s.current_trade:
        return

    t = s.current_trade
    close_price = price or s.current_price or t.entry
    pnl = state.live_pnl() or 0

    # Click close on cTrader
    if FIELD_POSITIONS.get("close_trade"):
        manual_close(dry_run=False)
    else:
        logger.warning("close_trade position not calibrated")

    state.close_trade(result, pnl)
    trade_logger.log_trade_close(t, result, pnl, close_price)
    notifier.trade_closed(result, pnl, close_price)

    print_status(f"TRADE CLOSED — {result}", {
        "PnL":    f"${pnl:+.2f}",
        "Price":  f"{close_price:.2f}",
    })


def on_tp_sl(result: str, price: float):
    """Callback from price_monitor thread."""
    logger.info(f"{result} at {price}")
    close_trade_action(result, price)


def on_trail(old_sl: float, new_sl: float, price: float):
    """Callback from price_monitor thread."""
    s = state.get()
    logger.info(f"Trail SL: {old_sl} → {new_sl} (price={price})")
    if not s.trail_activated:
        s.trail_activated = True
        notifier.trail_activated(old_sl, new_sl, price)


# ── Main scan loop ─────────────────────────────────────────────────────────────

def in_session() -> bool:
    h = datetime.now(timezone.utc).hour
    return SESSION_START_UTC <= h < SESSION_END_UTC


def run_scan():
    """One full scan cycle."""
    s   = state.get()
    now = datetime.now(timezone.utc)

    if not in_session():
        print(f"[{now.strftime('%H:%M:%S')} UTC] 💤 Out of session")
        return

    # Session start announcement
    if not s.session_started_notified:
        s.session_started_notified = True
        notifier.session_start()

    # 5-min trade update
    if s.trade_open and (time.time() - s.last_notify_time >= NOTIFY_INTERVAL_SEC):
        s.last_notify_time = time.time()
        notifier.five_min_update()

    # If trade is open — Claude/vision halted
    if s.trade_open:
        pnl  = state.live_pnl()
        sign = "+" if (pnl or 0) >= 0 else ""
        pnl_str = f"{sign}${pnl:.2f}" if pnl is not None else "—"
        print(f"[{now.strftime('%H:%M:%S')} UTC] 🔒 Trade open — vision halted. PnL: {pnl_str}")
        return

    # Risk gate
    allowed, reason = state.can_trade()
    if not allowed:
        print(f"[{now.strftime('%H:%M:%S')} UTC] ⛔ {reason}")
        return

    logger.info(f"─── Scan cycle {now.strftime('%H:%M:%S')} UTC ───")

    # Wait after candle close
    time.sleep(CANDLE_WAIT_SEC)

    # 1. Get live price
    price = pm.extract_once()
    if price:
        s.current_price = price
        logger.info(f"Live price: {price}")

    # 2. Screenshot + optional HTF capture
    # ── HTF/LTF dual-chart path ────────────────────────────────────────────────
    htf_bias = None   # default: no HTF filter applied

    htf_enabled = (
        HTF_BIAS_ENABLED and
        CHART_TAB_POSITIONS.get("htf") is not None
    )

    if not htf_enabled:
        htf_bias = None

    if HTF_BIAS_ENABLED:
        try:
            ltf_bytes, htf_bytes = capture_htf_ltf_pair()
        except Exception as e:
            logger.warning(f"chart_switcher raised unexpectedly: {e} — falling back to direct capture")
            ltf_bytes, htf_bytes = None, None

        # If LTF capture via switcher succeeded, use it; else fall back to direct capture
        if ltf_bytes and len(ltf_bytes) > 1024:
            png_bytes = ltf_bytes
            logger.info("Using LTF screenshot from chart_switcher")
        else:
            logger.warning("chart_switcher LTF capture failed — falling back to chart_capture.capture()")
            png_bytes = chart_capture.capture()

        # HTF bias: only used when capture succeeded; failure is silent and non-blocking
        if htf_bytes and len(htf_bytes) > 1024:
            try:
                htf_bias = vision_analyze(htf_bytes, mode="htf")
                if htf_bias.success:
                    logger.info(
                        f"HTF bias: condition={htf_bias.condition} direction={htf_bias.direction}"
                    )
                else:
                    logger.warning(f"HTF vision parse failed: {htf_bias.error} — bias ignored")
                    htf_bias = None
            except Exception as e:
                logger.warning(f"vision_analyze raised: {e} — bias ignored")
                htf_bias = None
        else:
            logger.info("HTF capture unavailable — running without bias filter")

    else:
        # ── Standard single-timeframe path (original behaviour) ───────────────
        png_bytes = chart_capture.capture()

    if not png_bytes:
        logger.warning("Screenshot failed")
        return

    # 3. Vision — extract structured fields from LTF chart
    v = vision_analyze(png_bytes, live_price=price)
    if not v.success:
        logger.error(f"Vision failed: {v.error}")
        return

    logger.info(
        f"Vision: condition={v.condition} dir={v.direction} "
        f"rel={v.entry_relativity} aoi={v.aoi} shift={v.shift_quality} clean={v.cleanliness}"
    )

    # 4. Score — deterministic rule engine
    session_hour = now.hour
    sr = rule_score(v, session_hour=session_hour, htf_bias=htf_bias)
    s.last_score  = sr.score
    s.last_vision = v.raw
    s.last_scan_time = time.time()

    htf_info = {}
    if htf_bias and htf_bias.success:
        htf_info = {"HTF Bias": f"{htf_bias.condition}/{htf_bias.direction}"}

    print_status(f"SCAN — Score {sr.score}/5 | {sr.valid_entry}", {
        "Condition":  v.condition,
        "Direction":  v.direction,
        "Relativity": v.entry_relativity,
        "AOI":        v.aoi,
        "Shift":      v.shift_quality,
        "Clean":      v.cleanliness,
        "Score":      f"{sr.score}/5",
        "Decision":   sr.valid_entry,
        **htf_info,
    })

    # 5. Log this scan
    trade_logger.log_scan(
        vision_raw  = v.raw,
        score       = sr.score,
        valid_entry = sr.valid_entry,
        reason      = sr.reason,
        price       = price,
        trade_taken = False,  # updated below if trade taken
    )

    if sr.valid_entry != "YES":
        # No trade — get explanation and notify
        s.last_no_trade_reason = sr.reason
        expl = explain_no_trade(v.raw, sr)
        trade_logger.log_no_trade(v.raw, sr.score, sr.reason, price)

        if sr.valid_entry == "NO":
            logger.info(f"No trade: {sr.reason}")
            notifier.no_trade(sr.score, sr.reason, expl)
        else:
            logger.info(f"Wait: {sr.reason}")
        return

    # ── Score ≥ 4 — determine direction and execute ────────────────────────────
    if v.direction not in ("bullish", "bearish"):
        logger.info("Mixed direction — no trade")
        return

    side = "Buy" if v.direction == "bullish" else "Sell"

    # Entry/SL/TP from price + vision context
    # Since vision model only gives structure, we use live price as entry anchor
    if not price:
        logger.warning("No live price for entry calculation")
        return

    entry = price

    # For now use tight Asia session distances (will be refined by vision model output)
    # SL = 5 points, TP = 10 points as safe defaults
    # These can be overridden if vision returns explicit levels
    if side == "Buy":
        sl = round(entry - 5, 2)
        tp = round(entry + 10, 2)
    else:
        sl = round(entry + 5, 2)
        tp = round(entry - 10, 2)

    success = execute(side, entry, sl, tp, sr.score, v.raw, png_bytes)
    if success:
        # Update last scan log entry
        trade_logger.log_scan(v.raw, sr.score, sr.valid_entry, sr.reason, price, True)


# ── Entry point ────────────────────────────────────────────────────────────────

def main():
    print(f"\n{'#'*60}")
    print("  XAUUSD LOCAL BOT")
    print(f"  Vision:    {__import__('config').VISION_MODEL}")
    print(f"  Reasoning: {__import__('config').REASONING_MODEL}")
    print(f"  Session:   {SESSION_START_UTC:02d}:00–{SESSION_END_UTC:02d}:00 UTC")
    print(f"  Interval:  {SCAN_INTERVAL_SEC}s")
    print(f"  HTF Bias:  {'ENABLED (1h filter active)' if HTF_BIAS_ENABLED else 'disabled (LTF only)'}")
    print(f"{'#'*60}\n")

    # Pre-initialize price capture (try multiple times with longer delays)
    logger.info("Initializing OCR price capture...")
    max_attempts = 5
    for attempt in range(1, max_attempts + 1):
        logger.debug(f"Price init attempt {attempt}/{max_attempts}")
        price = pm.extract_once()
        if price is not None:
            logger.info(f"✅ Initial price captured: {price:.2f}")
            break
        logger.debug(f"  → attempt {attempt} failed, retrying...")
        time.sleep(1.0)  # Wait 1s between attempts
    else:
        logger.warning(
            f"⚠️ OCR initialization failed after {max_attempts} attempts\n"
            "   Price will be captured in background by price_monitor thread\n"
            "   This usually happens on first run when Tesseract is warming up\n"
            "   Run: python test_price_ocr.py --verbose to debug"
        )

    # Start price monitor thread
    pm_thread = threading.Thread(
        target=pm.run,
        kwargs={"on_tp_sl": on_tp_sl, "on_trail": on_trail},
        daemon=True, name="price_monitor"
    )
    pm_thread.start()
    logger.info("Price monitor thread started (0.1s OCR loop)")

    # Start Telegram listener thread
    tl_thread = threading.Thread(
        target=tl.run,
        kwargs={"on_close": lambda result: close_trade_action(result)},
        daemon=True, name="telegram"
    )
    tl_thread.start()
    logger.info("Telegram listener thread started")

    # Session end tracking
    session_was_active = False

    # Main scan loop
    while True:
        try:
            now_active = in_session()

            # Session end notification
            if session_was_active and not now_active:
                s = state.get()
                s.session_started_notified = False
                notifier.session_end()

            session_was_active = now_active
            run_scan()

        except KeyboardInterrupt:
            print("\n\nBot stopped by user.")
            logger.info("Bot stopped.")
            pm.stop()
            tl.stop()
            break
        except Exception as e:
            logger.error(f"Scan error: {e}", exc_info=True)
            notifier.error(str(e))

        time.sleep(SCAN_INTERVAL_SEC)


if __name__ == "__main__":
    main()
