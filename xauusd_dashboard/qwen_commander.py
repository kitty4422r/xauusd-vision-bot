"""
qwen_commander.py — Natural language bot controller powered by local Qwen3.5.

What it does:
  - Show live trade state, balance, history
  - Edit TP / trail SL on running trades via server API
  - Manually close trades
  - Answer questions about setups, performance, market context
  - General chat with full context about your system

Works for BOTH bots (Asia + NY) since they share server.py + trades.json.

Usage:
    python qwen_commander.py
    (from xauusd_dashboard directory)

Commands (also understood by Qwen as natural language):
    state / s        — show current trade + balance
    trades / t       — last 5 trades
    close            — close current trade
    exit / q         — quit
"""

import json
import logging
import re
import sys
import urllib.error
import urllib.request
import urllib.parse
from datetime import datetime, timezone

# ── Config ────────────────────────────────────────────────────────────────────
OLLAMA_URL   = "http://localhost:11434"
MODEL        = "qwen3.5"
SERVER_URL   = "http://localhost:5000"
TIMEOUT      = 60
MAX_HISTORY  = 20   # messages to keep in context before trimming
# ─────────────────────────────────────────────────────────────────────────────

logging.basicConfig(level=logging.WARNING)  # suppress noise; print() handles output


SYSTEM_PROMPT = """You are a control assistant for an automated XAUUSD gold trading system.

The system runs two bots:
  - Asia Bot    (02:00-04:00 UTC) — TomTrades price action, powered by Claude vision
  - NY Bot      (09:30-11:30 EST) — TomTrades rule engine (Break&Retest, bounces, rejections)

Both connect to a Flask server at localhost:5000 that handles trade logging, risk management,
and cTrader execution via pyautogui.

You can help the user:
  1. Read trade state (balance, open trade, PnL, wins/losses)
  2. Modify active trade parameters (TP, SL)
  3. Close trades
  4. Understand recent signals and why they fired/didn't fire
  5. Talk through market setups and strategy questions

When the user wants to take an action, confirm the values clearly before executing.
Output an ACTION tag on its own line when you need to execute something:

  ACTION: GET_STATE
  ACTION: GET_TRADES
  ACTION: SET_TP 3345.50
  ACTION: SET_SL 3298.00
  ACTION: CLOSE_TRADE

Only use one ACTION per response. After the action, continue your explanation naturally.
Never fabricate trade data — always fetch it first if you're unsure of current values."""


# ─────────────────────────────────────────────────────────────────────────────
# OLLAMA
# ─────────────────────────────────────────────────────────────────────────────

def _qwen(messages: list) -> str:
    payload = json.dumps({
        "model":    MODEL,
        "messages": messages,
        "stream":   False,
        "options":  {"temperature": 0.45, "num_predict": 600},
    }).encode()

    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            result = json.loads(resp.read())
            return result["message"]["content"].strip()
    except urllib.error.URLError:
        return "[Ollama not reachable — is it running?]"
    except Exception as e:
        return f"[Qwen error: {e}]"


# ─────────────────────────────────────────────────────────────────────────────
# SERVER API
# ─────────────────────────────────────────────────────────────────────────────

def _get(path: str) -> dict | list:
    try:
        with urllib.request.urlopen(f"{SERVER_URL}{path}", timeout=3) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"error": str(e)}


def _post(path: str, data: dict) -> dict:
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
# STATE FORMATTING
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
    wr      = f"{wins/total*100:.0f}%" if total else "—"
    price   = state.get("current_price", "—")

    lines = [
        f"Balance:  ${balance:.2f}  (peak ${peak:.2f}, DD {dd_pct:.1f}%)",
        f"Record:   {wins}W / {losses}L  ({wr} WR)",
        f"Price:    {price}",
    ]

    live = state.get("live_trade")
    pnl  = state.get("live_pnl")
    if live:
        side   = live.get("side", "?")
        entry  = live.get("entry", 0)
        sl     = live.get("trail_sl") or live.get("sl", 0)
        tp     = live.get("tp", 0)
        lot    = live.get("lot_size", 0)
        score  = live.get("score", 0)
        sign   = "+" if (pnl or 0) >= 0 else ""
        pnl_s  = f"{sign}${pnl:.2f}" if pnl is not None else "—"
        lines += [
            f"\nLIVE TRADE:",
            f"  {side} @ {entry}  lot {lot}",
            f"  SL: {sl}  TP: {tp}",
            f"  Score: {score}/5  |  PnL: {pnl_s}",
        ]
    else:
        lines.append("\nNo active trade")

    if state.get("daily_halt"):
        lines.append("\n⛔ DAILY HALT ACTIVE")
    if state.get("risk_limit_hit"):
        lines.append("⛔ OVERALL RISK LIMIT HIT")

    return "\n".join(lines)


def fmt_trades(trades: list | dict) -> str:
    if isinstance(trades, dict) and "error" in trades:
        return f"Could not fetch trades: {trades['error']}"
    if not isinstance(trades, list) or not trades:
        return "No trades recorded yet."

    recent = trades[-5:]
    lines  = [f"Last {len(recent)} trades:"]
    for t in reversed(recent):
        tid    = t.get("id", "?")
        side   = t.get("side", "?")
        entry  = t.get("entry", 0)
        result = t.get("result", "?")
        pnl    = t.get("pnl")
        sess   = t.get("session", "?")
        score  = t.get("score", 0)
        pnl_s  = f"${pnl:+.2f}" if pnl is not None else "Running"
        status = "✅" if result == "TP Hit" else "❌" if result == "SL Hit" else "🔄"
        lines.append(
            f"  {status} #{tid} {side} @ {entry} | {result} {pnl_s} | {sess} {score}/5"
        )
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# ACTION EXECUTION
# ─────────────────────────────────────────────────────────────────────────────

def execute_action(action: str, value: str) -> str:
    action = action.upper().strip()

    if action == "GET_STATE":
        return fmt_state(_get("/api/state"))

    if action == "GET_TRADES":
        return fmt_trades(_get("/api/trades"))

    if action == "SET_TP":
        try:
            tp = float(value)
        except ValueError:
            return f"Invalid TP: '{value}'"
        # server.py doesn't have a dedicated /api/update_tp endpoint yet
        # — post as signal field override via trail approach or note it
        # For now: warn user that manual TP edit requires a server endpoint addition.
        # The trail_sl endpoint exists; TP edit endpoint can be added to server.py.
        result = _post("/api/update_tp", {"tp": tp})
        if "error" in result and "404" in str(result["error"]):
            return (
                f"TP update: server doesn't have /api/update_tp yet.\n"
                f"Add this to server.py (see qwen_commander.py header comment), "
                f"or close and re-enter at desired level."
            )
        return f"TP set to {tp}" if "error" not in result else f"Failed: {result['error']}"

    if action == "SET_SL":
        try:
            sl = float(value)
        except ValueError:
            return f"Invalid SL: '{value}'"
        result = _post("/api/update_trail_sl", {"trail_sl": sl})
        if "error" in result:
            return f"SL update failed: {result['error']}"
        return f"Trail SL set to {sl}"

    if action == "CLOSE_TRADE":
        result = _post("/api/manual_close", {})
        if "error" in result:
            return f"Close failed: {result['error']}"
        return "Manual close sent to server."

    return f"Unknown action: {action}"


def _parse_action(text: str) -> tuple[str, str] | None:
    """Extract 'ACTION: TAG optional_value' from response."""
    m = re.search(r"^ACTION:\s*([A-Z_]+)(?:\s+([\d.]+))?", text, re.MULTILINE)
    if m:
        return m.group(1), m.group(2) or ""
    return None


# ─────────────────────────────────────────────────────────────────────────────
# REPL
# ─────────────────────────────────────────────────────────────────────────────

def main():
    print(f"\n{'#' * 55}")
    print("  QWEN COMMANDER — XAUUSD Bot Control")
    print(f"  Model:  {MODEL} via Ollama")
    print(f"  Server: {SERVER_URL}")
    print(f"  Type 'help' for commands, 'exit' to quit")
    print(f"{'#' * 55}\n")

    # Check Ollama
    try:
        urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=3)
        print(f"✅ Ollama connected ({MODEL})")
    except Exception:
        print(f"❌ Ollama not reachable at {OLLAMA_URL}")
        print("   Make sure Ollama is running: ollama serve")
        print()

    # Check server
    state_data = _get("/api/state")
    if "error" not in state_data:
        print(f"✅ Dashboard server connected")
        print()
        print(fmt_state(state_data))
    else:
        print(f"⚠️  Server not reachable: {state_data['error']}")
    print()

    history = [{"role": "system", "content": SYSTEM_PROMPT}]

    QUICK_CMDS = {
        "state": lambda: fmt_state(_get("/api/state")),
        "s":     lambda: fmt_state(_get("/api/state")),
        "trades": lambda: fmt_trades(_get("/api/trades")),
        "t":     lambda: fmt_trades(_get("/api/trades")),
        "close": lambda: execute_action("CLOSE_TRADE", ""),
        "help":  lambda: (
            "Commands:\n"
            "  state / s     — current trade + balance\n"
            "  trades / t    — last 5 trades\n"
            "  close         — close current trade\n"
            "  exit / q      — quit\n"
            "\nOr just talk naturally:\n"
            "  'set tp to 3350'\n"
            "  'move sl to 3298'\n"
            "  'why did the last trade lose?'\n"
            "  'what setup is active right now?'"
        ),
    }

    while True:
        try:
            user_input = input("\nCommander > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting.")
            break

        if not user_input:
            continue

        lower = user_input.lower()
        if lower in ("exit", "quit", "q", "bye"):
            print("Bye.")
            break

        # Quick commands — no Qwen needed
        if lower in QUICK_CMDS:
            print(QUICK_CMDS[lower]())
            continue

        # Build context-rich message for Qwen
        now_str   = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        cur_state = fmt_state(_get("/api/state"))
        context   = f"[{now_str}]\n[Current state]\n{cur_state}\n\nUser: {user_input}"

        history.append({"role": "user", "content": context})

        print("Thinking...", end="\r", flush=True)
        response = _qwen(history)
        print("            ", end="\r")   # clear "Thinking..."

        # Parse and execute any action
        action_tuple = _parse_action(response)
        if action_tuple:
            action, value = action_tuple
            action_result = execute_action(action, value)

            # Display response with action line stripped
            display = re.sub(r"^ACTION:\s*\S+[^\n]*\n?", "", response, flags=re.MULTILINE).strip()
            if display:
                print(f"\nQwen: {display}")
            print(f"\n→ {action_result}")

            # Feed action result back into context
            history.append({"role": "assistant", "content": response})
            history.append({
                "role":    "user",
                "content": f"[Action result: {action_result}]"
            })
        else:
            print(f"\nQwen: {response}")
            history.append({"role": "assistant", "content": response})

        # Trim history to avoid context blowup
        if len(history) > MAX_HISTORY + 1:
            history = [history[0]] + history[-(MAX_HISTORY):]


if __name__ == "__main__":
    main()
