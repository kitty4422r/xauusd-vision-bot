"""
notifier.py — All Telegram outbound messages in one place.
"""

import logging
import urllib.request
import urllib.parse
import json
import time
from typing import Optional

from config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, NOTIFY_INTERVAL_SEC, SEND_CHART_IMAGE
import state

logger = logging.getLogger("notifier")
BASE = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"


def _send(text: str) -> bool:
    try:
        params = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": text}).encode()
        urllib.request.urlopen(f"{BASE}/sendMessage", params, timeout=10)
        return True
    except Exception as e:
        logger.error(f"Telegram send failed: {e}")
        return False


def send_typing() -> bool:
    """Send 'typing' action to show bot is processing."""
    try:
        params = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "action": "typing"}).encode()
        urllib.request.urlopen(f"{BASE}/sendChatAction", params, timeout=5)
        return True
    except Exception as e:
        logger.debug(f"Telegram typing action failed: {e}")
        return False


def _send_photo(png_bytes: bytes, caption: str = "") -> bool:
    try:
        import requests
        r = requests.post(
            f"{BASE}/sendDocument",
            data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption[:1024]},
            files={"document": ("chart.png", png_bytes, "image/png")},
            timeout=20
        )
        return r.ok
    except Exception as e:
        logger.error(f"Telegram photo failed: {e}")
        return False


def session_start():
    s = state.get()
    mode = "Long + Short"
    _send(
        f"🟢 Session started (02:00-04:00 UTC)\n"
        f"Balance: ${s.balance:.2f}\n"
        f"Auto trading: {'ON' if s.auto_trading else 'OFF'}"
    )


def session_end():
    s = state.get()
    open_note = "⚠️ Trade still open!" if s.trade_open else "No open trades."
    _send(
        f"🔴 Session ended (04:00 UTC)\n"
        f"Balance: ${s.balance:.2f}\n"
        f"{open_note}"
    )


def trade_opened(trade, explanation: str, png_bytes: Optional[bytes] = None):
    t = trade
    bars = "🟢" * t.score + "⚪" * (5 - t.score)
    msg = (
        f"⚡ TRADE OPENED\n"
        f"{bars} ({t.score}/5)\n"
        f"{'─'*28}\n"
        f"Side:  {t.side}\n"
        f"Entry: {t.entry}\n"
        f"SL:    {t.sl}\n"
        f"TP:    {t.tp}\n"
        f"Lots:  {t.lot_size}\n"
        f"Risk:  ${t.risk_usd:.2f}\n"
        f"{'─'*28}\n"
        f"{explanation}"
    )
    _send(msg)
    if SEND_CHART_IMAGE and png_bytes:
        _send_photo(png_bytes, caption=f"Chart at entry | Score {t.score}/5")


def no_trade(score: int, reason: str, explanation: str):
    bars = "🟢" * score + "⚪" * (5 - score)
    _send(
        f"❌ No trade ({bars} {score}/5)\n"
        f"Reason: {explanation}"
    )


def trade_closed(result: str, pnl: float, price: float):
    s     = state.get()
    emoji = "✅" if result == "TP Hit" else ("❌" if result == "SL Hit" else "🔲")
    sign  = "+" if pnl >= 0 else ""
    _send(
        f"{emoji} {result}\n"
        f"Price: {price:.2f}\n"
        f"PnL:   {sign}${pnl:.2f}\n"
        f"Balance: ${s.balance:.2f}"
    )


def trail_activated(old_sl: float, new_sl: float, price: float):
    t = state.get().current_trade
    if t:
        tp   = t.tp
        entry = t.entry
        dist  = abs(tp - entry)
        pct   = round(abs(price - entry) / dist * 100, 0) if dist > 0 else 0
    else:
        pct = 0
    _send(
        f"🔺 Trailing SL activated\n"
        f"Price: {price:.2f} ({pct:.0f}% to TP)\n"
        f"SL: {old_sl} → {new_sl}"
    )


def five_min_update():
    s = state.get()
    if not s.trade_open or not s.current_trade:
        return
    pnl   = state.live_pnl()
    t     = s.current_trade
    sign  = "+" if (pnl or 0) >= 0 else ""
    pnl_str = f"{sign}${pnl:.2f}" if pnl is not None else "—"
    price = s.current_price or 0
    entry = t.entry
    tp    = t.tp
    dist  = abs(tp - entry)
    pct   = round(abs(price - entry) / dist * 100, 1) if dist > 0 else 0
    trail_str = f"\nTrail SL: {t.trail_sl}" if t.trail_sl else ""
    _send(
        f"📊 5-min Update\n"
        f"Price: {price:.2f}\n"
        f"PnL:   {pnl_str}\n"
        f"TP Progress: {pct}%"
        f"{trail_str}\n"
        f"SL: {t.trail_sl or t.sl}  TP: {tp}"
    )


def bot_reply(text: str):
    """Reply to a Telegram command."""
    _send(text)


def error(msg: str):
    _send(f"⚠️ Bot Error\n{msg[:400]}")
