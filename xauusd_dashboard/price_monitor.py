"""
price_monitor.py — Maximum speed XAUUSD price monitor with trailing stop engine.

Architecture:
  - Main loop: OCR + price POST every ~0.1s (never blocked by server calls)
  - Background thread: fetches /api/state every 1s independently
  - Trailing stop and notifications driven off cached state
"""

import re
import time
import logging
import threading
import urllib.request
import urllib.parse
import json

logger = logging.getLogger(__name__)

import pytesseract
pytesseract.pytesseract.tesseract_cmd = r"C:\Users\Aayan\AppData\Local\Programs\Tesseract-OCR\tesseract.exe"

# ── Config ────────────────────────────────────────────────────────────────────
SECONDARY_MONITOR_INDEX = 2
SERVER_URL              = "http://localhost:5000"
POLL_INTERVAL           = 0.1    # seconds — OCR loop target
STATE_FETCH_INTERVAL    = 1.0    # seconds — background state refresh
NOTIFY_INTERVAL_SEC     = 300    # 5 min between summary pings

CROP_LEFT_PCT   = 0.9
CROP_RIGHT_PCT  = 1.0
CROP_TOP_PCT    = 0.199
CROP_BOTTOM_PCT = 0.23

# Trailing stop — activates at 70% of TP distance
TRAIL_ACTIVATE_PCT = 0.70
# ─────────────────────────────────────────────────────────────────────────────

_latest_price: float | None    = None
_last_notify_time: float        = 0.0
_in_trade: bool                 = False   # track trade state for timer reset

# Shared state cache — written by background thread, read by main loop
_state_cache: dict          = {}
_state_lock                 = threading.Lock()


def get_latest_price() -> float | None:
    return _latest_price


# ── Screen capture ────────────────────────────────────────────────────────────

def capture_price_region():
    try:
        import mss, mss.tools
        from PIL import Image
        import io
        with mss.mss() as sct:
            monitors = sct.monitors
            if SECONDARY_MONITOR_INDEX >= len(monitors):
                print(f"[ERROR] Monitor index {SECONDARY_MONITOR_INDEX} not found. Available: {len(monitors) - 1}")
                return None
            mon        = monitors[SECONDARY_MONITOR_INDEX]
            screenshot = sct.grab(mon)
            png_bytes  = mss.tools.to_png(screenshot.rgb, screenshot.size)
            img        = Image.open(io.BytesIO(png_bytes))
            w, h       = img.size
            return img.crop((
                int(w * CROP_LEFT_PCT), int(h * CROP_TOP_PCT),
                int(w * CROP_RIGHT_PCT), int(h * CROP_BOTTOM_PCT),
            ))
    except Exception as e:
        print(f"[ERROR] Capture failed: {e}")
        return None


def ocr_price(img) -> float | None:
    try:
        from PIL import ImageFilter, ImageEnhance
        img = img.resize((img.width * 3, img.height * 3))
        img = img.convert("L")
        img = ImageEnhance.Contrast(img).enhance(3.0)
        img = img.filter(ImageFilter.SHARPEN)
        config  = "--psm 7 -c tessedit_char_whitelist=0123456789.,"
        raw     = pytesseract.image_to_string(img, config=config).strip()
        matches = re.findall(r"\d{1,2},\d{3}(?:\.\d+)?|\d{4}(?:\.\d+)?", raw)
        for m in matches:
            try:
                val = round(float(m.replace(",", "")), 2)
                if 1500 <= val <= 9999:
                    return val
            except ValueError:
                continue
        if raw:
            print(f"[OCR RAW] '{raw}' → no valid price")
        else:
            print(f"[OCR RAW] empty — check crop region")
        return None
    except Exception as e:
        print(f"[ERROR] OCR failed: {e}")
        return None


# ── HTTP helpers (fire-and-forget, short timeout) ────────────────────────────

def _post(path: str, data: dict) -> bool:
    try:
        payload = json.dumps(data).encode()
        req = urllib.request.Request(
            SERVER_URL + path, payload,
            headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=1) as r:
            return r.status == 200
    except Exception:
        return False


def _send_telegram(msg: str) -> None:
    try:
        from telegram_notifier import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
        params = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": msg}).encode()
        urllib.request.urlopen(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            params, timeout=5
        )
    except Exception as e:
        logger.debug(f"Telegram failed: {e}")


# ── Background state fetcher (runs on its own thread) ────────────────────────

def _state_fetcher_loop() -> None:
    """Fetches /api/state every STATE_FETCH_INTERVAL seconds, caches result."""
    global _state_cache
    while True:
        try:
            with urllib.request.urlopen(SERVER_URL + "/api/state", timeout=2) as r:
                data = json.loads(r.read())
            with _state_lock:
                _state_cache = data
        except Exception:
            pass  # keep stale cache on failure — don't spam logs at 0.1s
        time.sleep(STATE_FETCH_INTERVAL)


def _get_cached_state() -> dict:
    with _state_lock:
        return dict(_state_cache)


# ── Trailing stop ─────────────────────────────────────────────────────────────

# Track whether trailing has already been announced this trade
_trail_activated: bool = False

def _check_trailing(price: float, state: dict) -> None:
    global _trail_activated
    trade = state.get("live_trade")
    if not trade or trade.get("result") != "Running":
        _trail_activated = False
        return

    side        = trade.get("side", "Buy")
    entry       = trade["entry"]
    tp          = trade["tp"]
    current_sl  = trade.get("trail_sl") or trade["sl"]
    tp_distance = abs(tp - entry)

    if tp_distance <= 0:
        return

    # Progress toward TP — works for both Buy and Sell
    if side == "Buy":
        progress        = (price - entry) / tp_distance
        remaining_to_tp = max(tp - price, 0)
        trail_sl        = round(price - remaining_to_tp * 0.5, 2)
        trail_improved  = trail_sl > current_sl
    else:  # Sell
        progress        = (entry - price) / tp_distance
        remaining_to_tp = max(price - tp, 0)
        trail_sl        = round(price + remaining_to_tp * 0.5, 2)
        trail_improved  = trail_sl < current_sl

    if progress < TRAIL_ACTIVATE_PCT:
        _trail_activated = False
        return

    if not trail_improved:
        return

    old_sl = current_sl
    print(f"[TRAIL] SL {old_sl} → {trail_sl}  (price={price}, progress={progress:.0%})")
    _post("/api/update_trail_sl", {"trail_sl": trail_sl})

    # Send Telegram on first activation only
    if not _trail_activated:
        _trail_activated = True
        _send_telegram(
            f"🔺 Trailing SL activated!\n"
            f"Price: {price} ({progress:.0%} to TP)\n"
            f"SL moved: {old_sl} → {trail_sl}\n"
            f"TP: {tp}"
        )
    else:
        # Just print for subsequent updates — no spam
        pass


# ── One-shot price extraction (used by main.py) ───────────────────────────────

def extract_once() -> float | None:
    """Capture the price region once and return the OCR'd price, or None."""
    global _latest_price
    img = capture_price_region()
    if img is None:
        return _latest_price  # return cache on failure
    price = ocr_price(img)
    if price:
        _latest_price = price
    return _latest_price  # always return best known price


# ── Main loop ─────────────────────────────────────────────────────────────────

def run_price_monitor(debug: bool = False) -> None:
    global _latest_price, _last_notify_time

    print(f"[MONITOR] Poll={POLL_INTERVAL}s | State refresh={STATE_FETCH_INTERVAL}s")
    print(f"[MONITOR] Crop L={CROP_LEFT_PCT} R={CROP_RIGHT_PCT} T={CROP_TOP_PCT} B={CROP_BOTTOM_PCT}")
    print(f"[MONITOR] Monitor index={SECONDARY_MONITOR_INDEX} | Server={SERVER_URL}")
    print("-" * 60)

    # Start background state fetcher
    t = threading.Thread(target=_state_fetcher_loop, daemon=True)
    t.start()

    last_trade_result  = None
    tick               = 0
    session_announced  = False
    session_ended_sent = False
    global _in_trade, _last_notify_time

    while True:
        loop_start = time.time()
        try:
            img = capture_price_region()
            if img is None:
                time.sleep(POLL_INTERVAL)
                continue

            if debug:
                img.save("debug_price_crop.png")
                print("[DEBUG] Crop saved → debug_price_crop.png")

            price = ocr_price(img)
            tick += 1

            if not price:
                # sleep remainder and continue — OCR raw already printed inside ocr_price
                time.sleep(max(0.0, POLL_INTERVAL - (time.time() - loop_start)))
                continue

            _latest_price = price
            ts = time.strftime("%H:%M:%S")
            print(f"[{ts}] tick={tick:06d}  price={price:.2f}")

            # Fire-and-forget price POST (timeout=1s, won't stall loop)
            _post("/api/price_update", {"price": price})

            # Use cached state — never blocks
            state = _get_cached_state()
            _check_trailing(price, state)

            trade  = state.get("live_trade")
            result = trade.get("result") if trade else None
            now_ts = time.time()

            # ── Session window check ──────────────────────────────
            import datetime as _dt
            utc_hour     = _dt.datetime.now(_dt.timezone.utc).hour
            session_active = 2 <= utc_hour < 4

            # ── Session start announcement (once per session, wait for state) ──────
            if not session_announced and session_active and _get_cached_state().get("balance"):
                session_announced = True
                session_ended_sent = False
                bal = state.get("balance", 0)
                msg = (
                    f"🟢 Session started\n"
                    f"Price: {price}\n"
                    f"Balance: ${bal:.2f}\n"
                    f"Mode: {'Long Only' if state.get('long_only') else 'Long + Short'}"
                )
                print(f"[SESSION] Started | Price={price} Balance=${bal:.2f}")
                _send_telegram(msg)

            # ── Trade opened — reset 5-min timer ─────────────────
            trade_running = trade and trade.get("result") == "Running"
            if trade_running and not _in_trade:
                _in_trade = True
                _last_notify_time = now_ts   # start 5-min clock from NOW
                print(f"[TRADE] Opened — 5-min summary timer started")

            # ── Trade closed — reset state ────────────────────────
            if not trade_running and _in_trade:
                _in_trade = False
                _trail_activated = False
                print(f"[TRADE] Closed — timer reset")

            # ── TP/SL hit notification ────────────────────────────
            if result in ("TP Hit", "SL Hit") and result != last_trade_result:
                last_trade_result = result
                pnl   = state.get("live_pnl") or 0
                sign  = "+" if pnl >= 0 else ""
                emoji = "✅" if result == "TP Hit" else "❌"
                msg   = (
                    f"{emoji} {result}!\nPrice: {price}\n"
                    f"PnL: {sign}${pnl:.2f}\nBalance: ${state.get('balance', 0):.2f}"
                )
                print(f"[TRADE] {result} | PnL={sign}${pnl:.2f}")
                _send_telegram(msg)
            elif result not in ("TP Hit", "SL Hit"):
                last_trade_result = None

            # ── 5-min summary (only while in trade) ──────────────
            if trade_running:
                if now_ts - _last_notify_time >= NOTIFY_INTERVAL_SEC:
                    _last_notify_time = now_ts
                    live_pnl  = state.get("live_pnl") or 0
                    sign      = "+" if live_pnl >= 0 else ""
                    entry     = trade.get("entry", 0)
                    tp        = trade.get("tp", 0)
                    sl        = trade.get("sl", 0)
                    trail_sl  = trade.get("trail_sl")
                    progress  = ""
                    if tp != entry:
                        tp_dist   = abs(tp - entry)
                        moved     = (price - entry) if trade.get("side") == "Buy" else (entry - price)
                        pct       = round(max(0, moved / tp_dist * 100), 1)
                        trail_str = f" | Trail SL: {trail_sl}" if trail_sl else ""
                        progress  = f"\nTP Progress: {pct}%{trail_str}"
                    summary = (
                        f"📊 5-min Update\nPrice: {price}\n"
                        f"PnL: {sign}${live_pnl:.2f}{progress}\n"
                        f"SL: {sl}  TP: {tp}"
                    )
                    print(f"[SUMMARY] PnL={sign}${live_pnl:.2f}{progress.strip()}")
                    _send_telegram(summary)

            # ── Session end announcement (once, after 04:00 UTC) ──
            if not session_active and session_announced and not session_ended_sent:
                session_ended_sent = True
                bal = state.get("balance", 0)
                still_open = "⚠️ Trade still open!" if trade_running else "No open trades."
                msg = (
                    f"🔴 Session ended (04:00 UTC)\n"
                    f"Balance: ${bal:.2f}\n"
                    f"{still_open}"
                )
                print(f"[SESSION] Ended | Balance=${bal:.2f} | {still_open}")
                _send_telegram(msg)
                # session_announced stays True — reset only when next window opens
            # Reset for next session only when we re-enter the session window
            if session_active and session_ended_sent:
                session_announced  = False
                session_ended_sent = False

        except Exception as e:
            print(f"[ERROR] Loop exception: {e}")

        elapsed = time.time() - loop_start
        time.sleep(max(0.0, POLL_INTERVAL - elapsed))


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)  # suppress noise, print() handles output
    run_price_monitor(debug=False)
