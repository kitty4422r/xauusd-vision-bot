"""
telegram_listener.py — Polls Telegram for commands from your chat ID only.
Runs as a daemon thread. Parses intent via Qwen3, executes structured actions.
"""

import re
import time
import json
import logging
import threading
import urllib.request
from typing import Callable, Optional

from config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
import state
import notifier
from reasoner import (
    classify_intent, parse_action, chat_reply,
    INTENT_PRICE_QUERY, INTENT_PNL_QUERY, INTENT_MARKET_ANALYSIS,
    INTENT_TRADE_COMMAND, INTENT_CHAT
)

logger = logging.getLogger("telegram")
BASE   = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"

_running = threading.Event()
_running.set()
_last_update_id = 0


def stop():
    _running.clear()


def _get_updates(offset: int) -> list:
    try:
        import urllib.parse
        params = urllib.parse.urlencode({"offset": offset, "timeout": 5, "limit": 10})
        with urllib.request.urlopen(f"{BASE}/getUpdates?{params}", timeout=10) as r:
            data = json.loads(r.read())
            return data.get("result", [])
    except Exception:
        return []



def _handle(text: str, on_close: Optional[Callable] = None) -> None:
    """
    Parse and execute a command from Telegram.
    
    FLOW:
    1. Check for slash commands (bypass Qwen)
    2. Call Qwen for intent classification (show typing indicator)
    3. Route to appropriate handler based on Qwen's classification
    """
    s = state.get()
    
    # ── SLASH COMMANDS (system only) ──────────────────────────────────────
    if text.startswith("/"):
        if _handle_slash_command(text, on_close=on_close):
            return
    
    # ── QWEN INTENT CLASSIFICATION (show typing while processing) ──────────
    notifier.send_typing()  # Show "bot is typing" indicator
    intent = classify_intent(text)
    logger.info(f"Qwen intent: {intent} (from: '{text}')")
    
    # ── PRICE QUERY ───────────────────────────────────────────────────────
    if intent == INTENT_PRICE_QUERY:
        price = s.current_price
        if price is None:
            notifier.bot_reply("💱 Price data not available yet. OCR is initializing...")
        else:
            notifier.bot_reply(f"💱 XAUUSD: {price:.2f}")
        return
    
    # ── PNL QUERY ─────────────────────────────────────────────────────────
    if intent == INTENT_PNL_QUERY:
        pnl = state.live_pnl()
        if pnl is None:
            notifier.bot_reply("📊 No open trade.")
        else:
            sign = "+" if pnl >= 0 else ""
            notifier.bot_reply(f"📊 Live PnL: {sign}${pnl:.2f}")
        return
    
    # ── MARKET ANALYSIS ───────────────────────────────────────────────────
    if intent == INTENT_MARKET_ANALYSIS:
        # Provide context about current market state to chat_reply
        t = s.current_trade
        trade_str = (
            f"Open {t.side} trade — entry {t.entry}, SL {t.trail_sl or t.sl}, "
            f"TP {t.tp}, PnL {state.live_pnl()}"
            if t and s.trade_open else "No open trade"
        )
        ctx = (
            f"Current price: {s.current_price:.2f}\n"
            f"Last chart analysis score: {s.last_score}/5\n"
            f"Last analysis: {s.last_vision[:200] if s.last_vision else 'N/A'}\n"
            f"Trade status: {trade_str}"
        )
        reply = chat_reply(text, bot_context=ctx)
        notifier.bot_reply(reply)
        return
    
    # ── TRADE COMMAND ─────────────────────────────────────────────────────
    if intent == INTENT_TRADE_COMMAND:
        cmd = parse_action(text)
        logger.info(f"Action: {cmd.action} (from: '{text}')")
        
        if cmd.action == "CLOSE_TRADE":
            if s.trade_open:
                notifier.bot_reply("🔲 Closing trade...")
                if on_close:
                    on_close("Manual Close")
            else:
                notifier.bot_reply("No open trade to close.")
            return
        
        if cmd.action == "SHOW_PNL":
            pnl = state.live_pnl()
            if pnl is None:
                notifier.bot_reply("📊 No open trade.")
            else:
                sign = "+" if pnl >= 0 else ""
                notifier.bot_reply(f"📊 Live PnL: {sign}${pnl:.2f}")
            return
        
        if cmd.action == "SHOW_STATE":
            t = s.current_trade
            trade_str = (
                f"\nTrade: {t.side} {t.entry} → SL {t.trail_sl or t.sl} TP {t.tp}\nPnL: {state.live_pnl()}"
                if t and s.trade_open else "\nNo open trade."
            )
            wins = s.wins
            total = s.total_trades
            wr = f"{round(wins/total*100)}%" if total else "—"
            notifier.bot_reply(
                f"🤖 Bot State\n"
                f"Auto: {'ON' if s.auto_trading else 'OFF'}\n"
                f"Balance: ${s.balance:.2f}\n"
                f"W/L: {s.wins}/{s.losses} ({wr})\n"
                f"Daily loss: ${s.daily_loss_usd:.2f}"
                f"{trade_str}"
            )
            return
        
        if cmd.action == "OPEN_TRADE":
            notifier.bot_reply("Received an open trade request. Telegram trade execution is not enabled.")
            return
        
        notifier.bot_reply("I didn't recognize that trading command. Try 'close trade', 'show pnl', or 'show state'.")
        return
    
    # ── GENERAL CHAT ──────────────────────────────────────────────────────
    if intent == INTENT_CHAT:
        t = s.current_trade
        trade_str = (
            f"Open {t.side} trade — entry {t.entry}, SL {t.trail_sl or t.sl}, "
            f"TP {t.tp}, PnL {state.live_pnl()}"
            if t and s.trade_open else "No open trade"
        )
        price_str = f"{s.current_price:.2f}" if s.current_price else "N/A"
        ctx = (
            f"Auto trading: {'ON' if s.auto_trading else 'OFF'}\n"
            f"Current price: {price_str}\n"
            f"Balance: ${s.balance:.2f}\n"
            f"W/L record: {s.wins}/{s.losses}\n"
            f"Last scan score: {s.last_score}/5\n"
            f"Last no-trade reason: {s.last_no_trade_reason or 'N/A'}\n"
            f"Trade status: {trade_str}"
        )
        reply = chat_reply(text, bot_context=ctx)
        notifier.bot_reply(reply)
        return


def _handle_slash_command(text: str, on_close: Optional[Callable] = None) -> bool:
    """Handle slash commands (system level, bypasses Qwen)."""
    normalized = text.lower()
    
    if re.search(r"^/(pause|stop|halt|freeze)", normalized):
        s = state.get()
        s.auto_trading = False
        notifier.bot_reply("⏸ Bot paused. Send '/resume' to restart.")
        return True
    
    if re.search(r"^/(resume|start|continue|unpause)", normalized):
        s = state.get()
        s.auto_trading = True
        notifier.bot_reply("▶️ Bot resumed.")
        return True
    
    if re.search(r"^/(explain|last_trade|why_trade)", normalized):
        s = state.get()
        t = s.current_trade
        if t:
            notifier.bot_reply(
                f"📖 Last trade explanation:\n{t.explanation}\n\n"
                f"Vision: {t.vision_raw[:300]}"
            )
        else:
            notifier.bot_reply("No recent trade to explain.")
        return True
    
    if re.search(r"^/(commands|help)", normalized):
        notifier.bot_reply(
            "🤖 Available commands:\n"
            "/price — Show current XAUUSD price\n"
            "/pause — Pause auto trading\n"
            "/resume — Resume auto trading\n"
            "/show state — Display bot state\n"
            "/show pnl — Display live P&L\n"
            "/explain — Explain last trade\n"
            "/help or /commands — Show this list\n\n"
            "Or just ask a question in natural language!"
        )
        return True
    
    # Handle /show commands
    if re.search(r"^/show", normalized):
        s = state.get()
        
        # /show pnl
        if re.search(r"pnl|profit|loss", normalized):
            pnl = state.live_pnl()
            if pnl is None:
                notifier.bot_reply("📊 No open trade.")
            else:
                sign = "+" if pnl >= 0 else ""
                notifier.bot_reply(f"📊 Live PnL: {sign}${pnl:.2f}")
            return True
        
        # /show or /show state (default)
        t = s.current_trade
        trade_str = (
            f"\nTrade: {t.side} {t.entry} → SL {t.trail_sl or t.sl} TP {t.tp}\nPnL: {state.live_pnl()}"
            if t and s.trade_open else "\nNo open trade."
        )
        wins = s.wins
        total = s.total_trades
        wr = f"{round(wins/total*100)}%" if total else "—"
        notifier.bot_reply(
            f"🤖 Bot State\n"
            f"Auto: {'ON' if s.auto_trading else 'OFF'}\n"
            f"Balance: ${s.balance:.2f}\n"
            f"W/L: {s.wins}/{s.losses} ({wr})\n"
            f"Daily loss: ${s.daily_loss_usd:.2f}"
            f"{trade_str}"
        )
        return True
    
    # /price command
    if re.search(r"^/price", normalized):
        s = state.get()
        price = s.current_price
        if price is None:
            notifier.bot_reply("💱 Price not captured yet. OCR initializing... try again in a few seconds.")
        else:
            notifier.bot_reply(f"💱 XAUUSD: {price:.2f}")
        return True
    
    return False


def run(on_close: Optional[Callable] = None):
    """
    Poll Telegram for messages. Only responds to TELEGRAM_CHAT_ID.
    on_close: callback(result: str) called when close command received.
    """
    global _last_update_id
    logger.info("Telegram listener started")

    while _running.is_set():
        updates = _get_updates(_last_update_id)
        for upd in updates:
            _last_update_id = upd["update_id"] + 1
            msg = upd.get("message", {})
            chat_id = str(msg.get("chat", {}).get("id", ""))
            text    = msg.get("text", "").strip()

            if not text or chat_id != str(TELEGRAM_CHAT_ID):
                continue

            logger.info(f"Received from {chat_id}: '{text}'")
            try:
                _handle(text, on_close=on_close)
            except Exception as e:
                logger.error(f"Command handling error: {e}")

        time.sleep(2)
