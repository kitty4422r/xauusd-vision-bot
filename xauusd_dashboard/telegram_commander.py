"""
telegram_commander.py — Telegram interface for XAUUSD Bot Control
==================================================================
Mirrors qwen_commander.py logic but routes through Telegram instead of stdin/stdout.

Setup:
  1. Create a Telegram bot via @BotFather → get BOT_TOKEN
  2. Get your Telegram user ID via @userinfobot → set ALLOWED_USER_ID
  3. pip install python-telegram-bot==13.15  (uses v13 polling — no webhook needed)
     OR: pip install requests   (this file uses requests directly — no extra library)
  4. Run: python telegram_commander.py
     (runs independently; does NOT touch server.py, gold_ny_bot.py, or main.py)

Commands understood (natural language via Qwen, or exact shortcuts):
  /state   — current trade + balance
  /trades  — last 5 trades
  /close   — close current trade (asks confirmation)
  /help    — show available commands
  Anything else → routed to Qwen3.5 for natural language interpretation

Architecture:
  Telegram → polling loop → auth check → Qwen3.5 (Ollama) → ACTION tag parse
  → server.py HTTP endpoints → formatted reply → Telegram
"""

import json
import logging
import re
import sys
import time
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone

# ── CONFIG — edit these before running ────────────────────────────────────────
BOT_TOKEN       = ""       # from @BotFather
ALLOWED_USER_ID =                     # your Telegram user ID (integer)

OLLAMA_URL  = "http://localhost:11434"
MODEL       = "qwen3.5"
SERVER_URL  = "http://localhost:5000"

POLL_INTERVAL = 1      # seconds between Telegram polls
QWEN_TIMEOUT  = 90     # seconds to wait for Qwen response
MAX_HISTORY   = 20     # conversation turns to keep in Qwen context
# ─────────────────────────────────────────────────────────────────────────────

TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("telegram_commander.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("tg_commander")


# ─────────────────────────────────────────────────────────────────────────────
# SYSTEM PROMPT (same intent as qwen_commander.py)
# ─────────────────────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are a Telegram control assistant for an automated XAUUSD gold trading system.

The system runs two bots:
  - Asia Bot  (02:00-04:00 UTC)    — TomTrades price action, powered by Claude vision
  - NY Bot    (09:30-11:30 EST)    — TomTrades rule engine (Break&Retest, bounces, rejections)

Both connect to a Flask server at localhost:5000 handling trade logging, risk management,
and cTrader execution via pyautogui.

You help the user:
  1. Read trade state (balance, open trade, PnL, wins/losses)
  2. Modify active trade parameters (TP, SL)
  3. Close trades
  4. Understand recent signals
  5. Discuss market setups and strategy questions

Keep replies concise — this is Telegram, not a terminal. Use plain text, no markdown.
When taking action, confirm values clearly first.

Output an ACTION tag on its own line when executing something:
  ACTION: GET_STATE
  ACTION: GET_TRADES
  ACTION: SET_TP 3345.50
  ACTION: SET_SL 3298.00
  ACTION: CLOSE_TRADE
  ACTION: SET_MODE_LONG
  ACTION: SET_MODE_BOTH
  ACTION: SET_INTERVAL 60

Only one ACTION per response. Never fabricate trade data — always fetch first."""


# ─────────────────────────────────────────────────────────────────────────────
# TELEGRAM HTTP HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def _tg_get(method: str, params: dict = None, timeout: int = 10) -> dict:
    url = f"{TELEGRAM_API}/{method}"
    if params:
        query = "&".join(f"{k}={urllib.parse.quote(str(v))}" for k, v in params.items())
        url = f"{url}?{query}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception as e:
        logger.warning(f"Telegram GET {method} failed: {e}")
        return {}


def _tg_post(method: str, data: dict) -> dict:
    url  = f"{TELEGRAM_API}/{method}"
    body = json.dumps(data).encode()
    req  = urllib.request.Request(
        url, body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except Exception as e:
        logger.warning(f"Telegram POST {method} failed: {e}")
        return {}


import urllib.parse


def send_message(chat_id: int, text: str) -> None:
    """Send plain text to a Telegram chat, splitting if > 4096 chars."""
    MAX = 4000
    chunks = [text[i:i+MAX] for i in range(0, len(text), MAX)]
    for chunk in chunks:
        _tg_post("sendMessage", {
            "chat_id":    chat_id,
            "text":       chunk,
            "parse_mode": "",   # plain text — avoids markdown parse errors
        })


def send_typing(chat_id: int) -> None:
    _tg_post("sendChatAction", {"chat_id": chat_id, "action": "typing"})


# ─────────────────────────────────────────────────────────────────────────────
# SERVER API (mirrors qwen_commander.py)
# ─────────────────────────────────────────────────────────────────────────────

def _srv_get(path: str) -> dict | list:
    try:
        with urllib.request.urlopen(f"{SERVER_URL}{path}", timeout=3) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"error": str(e)}


def _srv_post(path: str, data: dict) -> dict:
    try:
        body = json.dumps(data).encode()
        req  = urllib.request.Request(
            f"{SERVER_URL}{path}", body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"error": str(e)}


# ─────────────────────────────────────────────────────────────────────────────
# STATE / TRADE FORMATTING
# ─────────────────────────────────────────────────────────────────────────────

def fmt_state(state: dict) -> str:
    if "error" in state:
        return f"Server unreachable: {state['error']}"

    balance = state.get("balance", 0)
    peak    = state.get("peak_balance", balance)
    dd_pct  = state.get("drawdown_pct", 0) * 100
    wins    = state.get("wins", 0)
    losses  = state.get("losses", 0)
    total   = wins + losses
    wr      = f"{wins/total*100:.0f}%" if total else "n/a"
    price   = state.get("current_price", "n/a")
    mode    = "Long Only" if state.get("long_only") else "Long + Short"

    lines = [
        f"Balance:  ${balance:.2f}  (peak ${peak:.2f})",
        f"Drawdown: {dd_pct:.1f}%",
        f"Record:   {wins}W / {losses}L  ({wr} WR)",
        f"Price:    {price}",
        f"Mode:     {mode}",
    ]

    live  = state.get("live_trade")
    pnl   = state.get("live_pnl")
    if live:
        side  = live.get("side", "?")
        entry = live.get("entry", 0)
        sl    = live.get("trail_sl") or live.get("sl", 0)
        tp    = live.get("tp", 0)
        lot   = live.get("lot_size", 0)
        score = live.get("score", 0)
        sign  = "+" if (pnl or 0) >= 0 else ""
        pnl_s = f"{sign}${pnl:.2f}" if pnl is not None else "n/a"
        lines += [
            "",
            "LIVE TRADE:",
            f"  {side} @ {entry}  lot {lot}",
            f"  SL: {sl}  TP: {tp}",
            f"  Score: {score}/5  |  PnL: {pnl_s}",
        ]
    else:
        lines.append("\nNo active trade")

    if state.get("daily_halt"):
        lines.append("DAILY HALT ACTIVE")
    if state.get("risk_limit_hit"):
        lines.append("OVERALL RISK LIMIT HIT")

    return "\n".join(lines)


def fmt_trades(trades: list | dict) -> str:
    if isinstance(trades, dict) and "error" in trades:
        return f"Could not fetch trades: {trades['error']}"
    if not isinstance(trades, list) or not trades:
        return "No trades recorded yet."

    recent = trades[:5]   # already reversed by server (/api/trades returns newest first)
    lines  = [f"Last {len(recent)} trades:"]
    for t in recent:
        tid    = t.get("id", "?")
        side   = t.get("side", "?")
        entry  = t.get("entry", 0)
        result = t.get("result", "?")
        pnl    = t.get("pnl")
        sess   = t.get("session", "?")
        score  = t.get("score", 0)
        pnl_s  = f"${pnl:+.2f}" if pnl is not None else "Running"
        icon   = "✅" if result == "TP Hit" else "❌" if result == "SL Hit" else "🔄"
        lines.append(f"  {icon} #{tid} {side} @ {entry} | {result} {pnl_s} | {sess} {score}/5")
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# ACTION EXECUTION
# ─────────────────────────────────────────────────────────────────────────────

def execute_action(action: str, value: str) -> str:
    action = action.upper().strip()

    if action == "GET_STATE":
        return fmt_state(_srv_get("/api/state"))

    if action == "GET_TRADES":
        return fmt_trades(_srv_get("/api/trades"))

    if action == "SET_TP":
        try:
            tp = float(value)
        except ValueError:
            return f"Invalid TP value: '{value}'"
        result = _srv_post("/api/update_tp", {"tp": tp})
        if "error" in result and "404" in str(result.get("error", "")):
            return (
                "TP update: /api/update_tp not yet in server.py.\n"
                "Add the endpoint (see qwen_commander.py header), or close and re-enter."
            )
        return f"TP set to {tp}" if "error" not in result else f"Failed: {result['error']}"

    if action == "SET_SL":
        try:
            sl = float(value)
        except ValueError:
            return f"Invalid SL value: '{value}'"
        result = _srv_post("/api/update_trail_sl", {"trail_sl": sl})
        if "error" in result:
            return f"SL update failed: {result['error']}"
        return f"Trail SL set to {sl}"

    if action == "CLOSE_TRADE":
        result = _srv_post("/api/manual_close", {})
        if "error" in result:
            return f"Close failed: {result['error']}"
        pnl = result.get("pnl")
        pnl_s = f"  PnL: ${pnl:+.2f}" if pnl is not None else ""
        return f"Trade closed manually.{pnl_s}"

    if action == "SET_MODE_LONG":
        result = _srv_post("/api/set_mode", {"long_only": True})
        return "Mode set to LONG ONLY" if "error" not in result else f"Failed: {result['error']}"

    if action == "SET_MODE_BOTH":
        result = _srv_post("/api/set_mode", {"long_only": False})
        return "Mode set to LONG + SHORT" if "error" not in result else f"Failed: {result['error']}"

    if action == "SET_INTERVAL":
        try:
            interval = int(value)
        except ValueError:
            return f"Invalid interval: '{value}' — must be 60, 90, or 120"
        result = _srv_post("/api/set_interval", {"interval": interval})
        return (
            f"Scan interval set to {interval}s"
            if "error" not in result
            else f"Failed: {result.get('error', result)}"
        )

    return f"Unknown action: {action}"


def _parse_action(text: str) -> tuple[str, str] | None:
    m = re.search(r"^ACTION:\s*([A-Z_]+)(?:\s+([\d.]+))?", text, re.MULTILINE)
    if m:
        return m.group(1), m.group(2) or ""
    return None


# ─────────────────────────────────────────────────────────────────────────────
# QWEN
# ─────────────────────────────────────────────────────────────────────────────

def _qwen(messages: list) -> str:
    payload = json.dumps({
        "model":    MODEL,
        "messages": messages,
        "stream":   False,
        "options":  {"temperature": 0.4, "num_predict": 500},
    }).encode()
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=QWEN_TIMEOUT) as resp:
            result = json.loads(resp.read())
            return result["message"]["content"].strip()
    except urllib.error.URLError:
        return "[Ollama not reachable — is it running? Run: ollama serve]"
    except Exception as e:
        return f"[Qwen error: {e}]"


# ─────────────────────────────────────────────────────────────────────────────
# COMMAND SHORTCUTS (no Qwen needed)
# ─────────────────────────────────────────────────────────────────────────────

HELP_TEXT = (
    "XAUUSD Bot Commands\n"
    "────────────────────\n"
    "/state   — balance, trade, PnL\n"
    "/trades  — last 5 trades\n"
    "/close   — close current trade\n"
    "/help    — this message\n"
    "\nOr just write naturally:\n"
    "  'set tp to 3350'\n"
    "  'move sl to 3298'\n"
    "  'what's my win rate?'\n"
    "  'switch to long+short mode'\n"
    "  'why did the last trade lose?'"
)

SHORTCUTS = {
    "/state":  lambda: fmt_state(_srv_get("/api/state")),
    "/trades": lambda: fmt_trades(_srv_get("/api/trades")),
    "/close":  lambda: execute_action("CLOSE_TRADE", ""),
    "/help":   lambda: HELP_TEXT,
    "/start":  lambda: HELP_TEXT,
}


# ─────────────────────────────────────────────────────────────────────────────
# PER-USER CONVERSATION STATE
# ─────────────────────────────────────────────────────────────────────────────

# Each allowed user gets their own Qwen history so context is maintained
_user_histories: dict[int, list] = {}

def _get_history(user_id: int) -> list:
    if user_id not in _user_histories:
        _user_histories[user_id] = [{"role": "system", "content": SYSTEM_PROMPT}]
    return _user_histories[user_id]

def _trim_history(user_id: int) -> None:
    h = _user_histories.get(user_id, [])
    if len(h) > MAX_HISTORY + 1:
        _user_histories[user_id] = [h[0]] + h[-(MAX_HISTORY):]


# ─────────────────────────────────────────────────────────────────────────────
# MESSAGE HANDLER
# ─────────────────────────────────────────────────────────────────────────────

def handle_message(chat_id: int, user_id: int, text: str) -> None:
    text = text.strip()
    if not text:
        return

    # Auth guard
    if user_id != ALLOWED_USER_ID:
        logger.warning(f"Rejected message from user_id={user_id}")
        send_message(chat_id, "Unauthorized.")
        return

    lower = text.lower()

    # Shortcut commands
    cmd = text.split()[0].lower() if text.startswith("/") else None
    if cmd and cmd in SHORTCUTS:
        send_typing(chat_id)
        reply = SHORTCUTS[cmd]()
        send_message(chat_id, reply)
        return

    # Natural language → Qwen
    send_typing(chat_id)

    now_str   = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    cur_state = fmt_state(_srv_get("/api/state"))
    context   = f"[{now_str}]\n[Current state]\n{cur_state}\n\nUser: {text}"

    history = _get_history(user_id)
    history.append({"role": "user", "content": context})

    response = _qwen(history)

    # Parse and execute any embedded action
    action_tuple = _parse_action(response)
    if action_tuple:
        action, value = action_tuple
        action_result = execute_action(action, value)

        # Strip ACTION line from display text
        display = re.sub(
            r"^ACTION:\s*\S+[^\n]*\n?", "", response, flags=re.MULTILINE
        ).strip()

        reply_parts = []
        if display:
            reply_parts.append(display)
        reply_parts.append(f"→ {action_result}")
        reply = "\n\n".join(reply_parts)

        history.append({"role": "assistant", "content": response})
        history.append({
            "role":    "user",
            "content": f"[Action result: {action_result}]",
        })
    else:
        reply = response
        history.append({"role": "assistant", "content": response})

    _trim_history(user_id)
    send_message(chat_id, reply)


# ─────────────────────────────────────────────────────────────────────────────
# POLLING LOOP
# ─────────────────────────────────────────────────────────────────────────────

def run_polling() -> None:
    logger.info("Starting Telegram polling loop...")
    offset = None

    # Telegram long-poll timeout (seconds Telegram waits for a new update).
    # The urllib socket timeout MUST be longer or urllib kills the connection
    # before Telegram can respond with "no updates yet".
    TG_TIMEOUT     = 30
    SOCKET_TIMEOUT = TG_TIMEOUT + 10   # 40s — always > TG_TIMEOUT

    while True:
        try:
            params = {"timeout": TG_TIMEOUT, "allowed_updates": "message"}
            if offset is not None:
                params["offset"] = offset

            resp = _tg_get("getUpdates", params, timeout=SOCKET_TIMEOUT)

            # Empty dict = urllib timed out with no updates — completely normal
            if not resp:
                continue

            if not resp.get("ok"):
                logger.warning(f"getUpdates not ok: {resp}")
                time.sleep(5)
                continue

            updates = resp.get("result", [])

            for update in updates:
                offset = update["update_id"] + 1

                msg = update.get("message")
                if not msg:
                    continue

                chat_id = msg["chat"]["id"]
                user_id = msg["from"]["id"]
                text    = msg.get("text", "")

                if not text:
                    continue

                logger.info(f"Message from user_id={user_id}: {text!r}")

                # Handle in background thread so polling isn't blocked by Qwen
                threading.Thread(
                    target=handle_message,
                    args=(chat_id, user_id, text),
                    daemon=True,
                ).start()

        except KeyboardInterrupt:
            logger.info("Polling stopped by user.")
            break
        except Exception as e:
            logger.error(f"Polling error: {e}", exc_info=True)
            time.sleep(5)


# ─────────────────────────────────────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    print(f"\n{'#' * 55}")
    print("  TELEGRAM COMMANDER — XAUUSD Bot Control")
    print(f"  Model:       {MODEL} via Ollama")
    print(f"  Server:      {SERVER_URL}")
    print(f"  Allowed ID:  {ALLOWED_USER_ID}")
    print(f"{'#' * 55}\n")

    # Validate config
    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        print("ERROR: Set BOT_TOKEN at the top of this file.")
        print("  Get it from @BotFather on Telegram.")
        sys.exit(1)

    if ALLOWED_USER_ID == 123456789:
        print("WARNING: ALLOWED_USER_ID is still the default placeholder.")
        print("  Set it to your real Telegram user ID (get it from @userinfobot).")
        print()

    # Check Telegram connectivity
    me = _tg_get("getMe")
    if me.get("ok"):
        bot_name = me["result"].get("username", "?")
        print(f"✅ Telegram connected — @{bot_name}")
    else:
        print(f"❌ Telegram unreachable — check BOT_TOKEN and internet connection")
        sys.exit(1)

    # Check Ollama
    try:
        urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=3)
        print(f"✅ Ollama connected ({MODEL})")
    except Exception:
        print(f"⚠️  Ollama not reachable at {OLLAMA_URL}")
        print("   Natural language commands will fail until Ollama is running.")
        print("   Shortcut commands (/state, /trades, /close) still work.")

    # Check server
    state_data = _srv_get("/api/state")
    if "error" not in state_data:
        bal = state_data.get("balance", "?")
        print(f"✅ Dashboard server connected — Balance: ${bal}")
    else:
        print(f"⚠️  Server not reachable: {state_data['error']}")
        print("   Make sure server.py is running.")

    print(f"\nListening for Telegram messages...\n")
    run_polling()


if __name__ == "__main__":
    main()
