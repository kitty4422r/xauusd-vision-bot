"""
server.py — Flask backend for XAUUSD Vision Bot Dashboard

Endpoints:
  POST /api/signal          Receives signal from vision bot
  GET  /api/state           Full dashboard state
  GET  /api/trades          Trade history
  POST /api/price_update    Live price from price_monitor
  POST /api/update_trail_sl Update trailing stop
  POST /api/manual_close    Manual trade exit
  GET  /api/get_interval    Current scan interval
  POST /api/set_interval    Set scan interval
  POST /api/reset           Dev reset
"""

from flask import Flask, jsonify, request, send_from_directory
import json, os, re, logging
from datetime import datetime, timezone
from threading import Lock

import risk_manager

app = Flask(__name__, static_folder="static")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("server")

# ── File paths ────────────────────────────────────────────────────────────────
DATA_DIR    = "data"
TRADES_FILE = os.path.join(DATA_DIR, "trades.json")
STATE_FILE  = os.path.join(DATA_DIR, "state.json")
os.makedirs(DATA_DIR, exist_ok=True)

# ── Constants ─────────────────────────────────────────────────────────────────
STARTING_BALANCE   = 10_000.0
RISK_PER_TRADE_PCT = 0.008     # 0.8% max risk per trade
MAX_LOT            = 0.2       # cap at 0.2 lot
MIN_LOT            = 0.1       # floor at 0.1 lot

_lock           = Lock()
_loop_interval  = 90
VALID_INTERVALS = {60, 90, 120}
_long_only      = False   # default long+short; persisted value loaded on startup below


# ─────────────────────────────────────────────────────────────────────────────
# DATA HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def load_trades() -> list:
    if not os.path.exists(TRADES_FILE):
        save_trades([])
        return []
    try:
        with open(TRADES_FILE) as f:
            content = f.read().strip()
        if not content:
            save_trades([])
            return []
        data = json.loads(content)
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        logger.warning("trades.json corrupt or empty — resetting to []")
        save_trades([])
        return []

def save_trades(t):
    with open(TRADES_FILE, "w") as f:
        json.dump(t, f, indent=2)

def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return _default_state()
    try:
        with open(STATE_FILE) as f:
            content = f.read().strip()
        if not content:
            return _default_state()
        data = json.loads(content)
        return data if isinstance(data, dict) else _default_state()
    except json.JSONDecodeError:
        logger.warning("state.json corrupt or empty — resetting to default")
        return _default_state()

def save_state(s):
    with open(STATE_FILE, "w") as f:
        json.dump(s, f, indent=2)

def _default_state() -> dict:
    return {
        "balance":          STARTING_BALANCE,
        "peak_balance":     STARTING_BALANCE,
        "drawdown_pct":     0.0,
        "daily_loss_pct":   0.0,
        "risk_limit_hit":   False,
        "daily_halt":       False,
        "last_score":       0,
        "last_signal_time": None,
        "total_trades":     0,
        "wins":             0,
        "losses":           0,
        "current_price":    None,
        "long_only":        False,   # default long+short
    }


# ─────────────────────────────────────────────────────────────────────────────
# SIGNAL PARSING
# ─────────────────────────────────────────────────────────────────────────────

def parse_signal(text: str) -> dict | None:
    def extract(pattern, t, cast=str):
        m = re.search(pattern, t, re.IGNORECASE)
        if not m:
            return None
        try:
            return cast(m.group(1).strip())
        except Exception:
            return None

    valid_entry = extract(r"VALID ENTRY[:\s]+(\w+)", text)
    if not valid_entry or valid_entry.lower() != "yes":
        return None

    score_raw = extract(r"SETUP SCORE[:\s]+(\d)", text)
    score = int(score_raw) if score_raw else 0
    if score < 4:
        return None

    direction_raw = extract(r"DIRECTION[:\s]+(Bullish|Bearish|Mixed)", text)
    if not direction_raw or direction_raw.lower() == "mixed":
        return None
    # Respect long-only mode
    if _long_only and direction_raw.lower() != "bullish":
        return None
    side = "Buy" if direction_raw.lower() == "bullish" else "Sell"

    def extract_price(pattern, t):
        m = re.search(pattern, t, re.IGNORECASE)
        if not m:
            return None
        nums = re.findall(r"\d{3,5}(?:\.\d{1,2})?", m.group(1))
        return float(nums[0]) if nums else None

    entry = extract_price(r"ENTRY ZONE[:\s]+(.+)", text)
    sl    = extract_price(r"STOP LOSS[:\s]+(.+)", text)
    tp    = extract_price(r"TAKE PROFIT[:\s]+(.+)", text)

    if not all([entry, sl, tp]):
        logger.warning(f"Signal discarded — missing price fields. entry={entry} sl={sl} tp={tp}")
        return None

    # Validate SL/TP direction matches side
    if side == "Buy" and (sl >= entry or tp <= entry):
        logger.warning(f"Signal discarded — invalid long setup. entry={entry} sl={sl} tp={tp}")
        return None
    if side == "Sell" and (sl <= entry or tp >= entry):
        logger.warning(f"Signal discarded — invalid short setup. entry={entry} sl={sl} tp={tp}")
        return None

    return {
        "side":      side,
        "entry":     entry,
        "sl":        sl,
        "tp":        tp,
        "score":     score,
        "session":   extract(r"SESSION[:\s]+(\w+)", text) or "Unknown",
        "condition": (extract(r"CONDITION[:\s]+(.+?)(?:\n|$)", text) or "Unknown").strip(),
        "notes":     (extract(r"NOTES[:\s]+(.+)", text) or "").strip(),
    }


# ─────────────────────────────────────────────────────────────────────────────
# POSITION SIZING
# ─────────────────────────────────────────────────────────────────────────────

def calculate_position(balance: float, entry: float, sl: float) -> dict:
    sl_distance = abs(entry - sl)
    if sl_distance < 0.01:
        return {"lot_size": 0, "risk_usd": 0, "sl_distance": sl_distance}
    risk_usd = balance * RISK_PER_TRADE_PCT
    # XAUUSD: 1 lot = 100 oz. $1 per pip per 0.01 lot = $100 per pip per lot.
    # Dollar risk = sl_distance (in price) * lot * 100
    raw_lot  = risk_usd / (sl_distance * 100)
    clamped  = max(MIN_LOT, min(raw_lot, MAX_LOT))  # enforce 0.1–0.2 range
    final    = round(int(clamped * 100) / 100, 2)   # round to 0.01
    return {
        "lot_size":    final,
        "risk_usd":    round(risk_usd, 2),
        "sl_distance": round(sl_distance, 2),
    }


# ─────────────────────────────────────────────────────────────────────────────
# TRADE RESULT PROCESSING
# ─────────────────────────────────────────────────────────────────────────────

def process_trade_result(trade: dict, result: str, state: dict):
    lot   = trade.get("lot_size", 0)
    entry = trade["entry"]
    tp    = trade["tp"]
    sl    = trade["sl"]

    # Direction-aware PnL
    if trade.get("side") == "Buy":
        tp_pnl = (tp - entry) * lot * 100
        sl_pnl = (sl - entry) * lot * 100
    else:  # Sell
        tp_pnl = (entry - tp) * lot * 100
        sl_pnl = (entry - sl) * lot * 100

    pnl = round(tp_pnl if result == "TP Hit" else sl_pnl, 2)
    state["balance"] = round(state["balance"] + pnl, 2)

    if state["balance"] > state["peak_balance"]:
        state["peak_balance"] = state["balance"]

    dd = (state["peak_balance"] - state["balance"]) / state["peak_balance"]
    state["drawdown_pct"] = round(dd, 4)

    if dd >= 0.05:
        state["risk_limit_hit"] = True
        logger.warning("⛔ Overall drawdown 5% hit")

    if result == "TP Hit":
        state["wins"] += 1
        risk_manager.record_trade_close(pnl)
    else:
        state["losses"] += 1
        risk_manager.record_trade_close(pnl)

    # Check daily loss
    daily = risk_manager.check_daily_loss(state["balance"])
    state["daily_loss_pct"] = daily["used_pct"]
    if daily["halted"]:
        state["daily_halt"] = True
        logger.warning("⛔ Daily loss 2% halt triggered")

    trade["result"]    = result
    trade["pnl"]       = pnl
    trade["closed_at"] = datetime.now(timezone.utc).isoformat()
    return trade, state


def check_open_trades(current_price: float) -> None:
    with _lock:
        trades  = load_trades()
        state   = load_state()
        changed = False

        for trade in trades:
            if trade.get("result") != "Running":
                continue
            tp   = trade["tp"]
            sl   = trade["sl"]
            side = trade["side"]

            # Cooldown: skip TP/SL checks for 30s after trade opens
            # prevents instant hits when entry price != actual fill price
            opened_at = trade.get("opened_at")
            if opened_at:
                from datetime import datetime, timezone
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(opened_at)).total_seconds()
                if age < 30:
                    logger.debug(f"Trade #{trade['id']} in cooldown ({age:.0f}s < 30s) — skipping TP/SL check")
                    continue

            # Use current trail_sl if set
            effective_sl = trade.get("trail_sl") or sl

            if side == "Buy":
                tp_hit = current_price >= tp
                sl_hit = current_price <= effective_sl
            else:  # Sell
                tp_hit = current_price <= tp
                sl_hit = current_price >= effective_sl

            if tp_hit:
                trade, state = process_trade_result(trade, "TP Hit", state)
                logger.info(f"✅ TP Hit trade={trade['id']} PnL={trade['pnl']}")
                changed = True
            elif sl_hit:
                trade["sl"] = effective_sl  # record final SL
                trade, state = process_trade_result(trade, "SL Hit", state)
                logger.info(f"❌ SL Hit trade={trade['id']} PnL={trade['pnl']}")
                changed = True

        if changed:
            save_trades(trades)
            save_state(state)


# ─────────────────────────────────────────────────────────────────────────────
# API ROUTES
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory("static", "index.html")


@app.route("/api/signal", methods=["POST"])
def receive_signal():
    body        = request.get_json(silent=True) or {}
    signal_text = body.get("signal", "")
    score       = body.get("score", 0)

    with _lock:
        state = load_state()
        state["last_score"]       = score
        state["last_signal_time"] = datetime.now(timezone.utc).isoformat()

        parsed = parse_signal(signal_text)
        if parsed is None:
            save_state(state)
            return jsonify({"status": "skipped", "reason": "Not a valid bullish entry signal"}), 200

        # Risk gates
        gate = risk_manager.can_trade(state["balance"], state["peak_balance"])
        if not gate["allowed"]:
            save_state(state)
            return jsonify({"status": "skipped", "reason": gate["reasons"]}), 200

        if state["risk_limit_hit"]:
            save_state(state)
            return jsonify({"status": "skipped", "reason": "Overall drawdown limit hit"}), 200

        if state.get("daily_halt"):
            save_state(state)
            return jsonify({"status": "skipped", "reason": "Daily loss limit hit"}), 200

        # One trade at a time
        trades = load_trades()
        if any(t.get("result") == "Running" for t in trades):
            save_state(state)
            return jsonify({"status": "skipped", "reason": "Trade already open"}), 200

        pos = calculate_position(state["balance"], parsed["entry"], parsed["sl"])
        if pos["lot_size"] <= 0:
            save_state(state)
            return jsonify({"status": "skipped", "reason": "Invalid SL distance"}), 200

        # Validate per-trade risk
        risk_check = risk_manager.check_trade_risk(
            state["balance"], parsed["entry"], parsed["sl"], pos["lot_size"]
        )
        if not risk_check["ok"]:
            save_state(state)
            return jsonify({"status": "skipped", "reason": f"Trade risk ${risk_check['risk_usd']} exceeds limit"}), 200

        trade_id = len(trades) + 1
        now_iso = datetime.now(timezone.utc).isoformat()
        trade = {
            "id":        trade_id,
            "timestamp": now_iso,
            "opened_at": now_iso,   # used for TP/SL cooldown
            "side":      parsed["side"],
            "entry":     parsed["entry"],
            "sl":        parsed["sl"],
            "trail_sl":  None,
            "tp":        parsed["tp"],
            "score":     parsed["score"],
            "session":   parsed["session"],
            "condition": parsed["condition"],
            "notes":     parsed["notes"],
            "lot_size":  pos["lot_size"],
            "risk_usd":  pos["risk_usd"],
            "result":    "Running",
            "pnl":       None,
            "closed_at": None,
        }
        trades.append(trade)
        state["total_trades"] += 1
        save_trades(trades)
        save_state(state)
        logger.info(f"📊 Trade #{trade_id} logged: BUY entry={trade['entry']} lot={trade['lot_size']} score={trade['score']}")

        # Trigger cTrader execution if calibrated
        try:
            from ctrader_executor import execute_trade, FIELD_POSITIONS
            if all(FIELD_POSITIONS.values()):
                exec_result = execute_trade(
                    entry=parsed["entry"], sl=parsed["sl"], tp=parsed["tp"],
                    balance=state["balance"], side=parsed["side"],
                    risk_pct=RISK_PER_TRADE_PCT, max_lot=MAX_LOT, dry_run=False
                )
                logger.info(f"cTrader execution: {exec_result['status']}")
            else:
                logger.info("cTrader not calibrated — skipping auto-execution (run calibrate())")
        except Exception as e:
            logger.warning(f"cTrader execution skipped: {e}")

    return jsonify({"status": "logged", "trade_id": trade_id}), 201


@app.route("/api/price_update", methods=["POST"])
def price_update():
    body  = request.get_json(silent=True) or {}
    price = body.get("price")
    if not price:
        return jsonify({"error": "No price"}), 400
    try:
        price = float(price)
    except Exception:
        return jsonify({"error": "Invalid price"}), 400

    with _lock:
        state = load_state()
        state["current_price"] = price
        save_state(state)

    check_open_trades(price)
    return jsonify({"status": "ok", "price": price}), 200


@app.route("/api/update_trail_sl", methods=["POST"])
def update_trail_sl():
    body     = request.get_json(silent=True) or {}
    trail_sl = body.get("trail_sl")
    if not trail_sl:
        return jsonify({"error": "No trail_sl"}), 400

    with _lock:
        trades  = load_trades()
        changed = False
        for trade in trades:
            if trade.get("result") == "Running":
                current = trade.get("trail_sl") or trade["sl"]
                if float(trail_sl) > current:
                    trade["trail_sl"] = float(trail_sl)
                    changed = True
                    logger.info(f"Trail SL updated: {current} → {trail_sl}")
        if changed:
            save_trades(trades)

    return jsonify({"status": "ok", "trail_sl": trail_sl}), 200


@app.route("/api/manual_close", methods=["POST"])
def manual_close():
    with _lock:
        trades  = load_trades()
        state   = load_state()
        price   = state.get("current_price")
        changed = False

        for trade in trades:
            if trade.get("result") == "Running":
                entry    = trade["entry"]
                lot      = trade.get("lot_size", 0)
                if trade.get("side") == "Buy":
                    pnl = round((price - entry) * lot * 100, 2) if price else 0
                else:
                    pnl = round((entry - price) * lot * 100, 2) if price else 0
                state["balance"] = round(state["balance"] + pnl, 2)
                if state["balance"] > state["peak_balance"]:
                    state["peak_balance"] = state["balance"]
                dd = (state["peak_balance"] - state["balance"]) / state["peak_balance"]
                state["drawdown_pct"] = round(dd, 4)
                if pnl >= 0:
                    state["wins"] += 1
                else:
                    state["losses"] += 1
                trade["result"]    = "Manual Close"
                trade["pnl"]       = pnl
                trade["closed_at"] = datetime.now(timezone.utc).isoformat()
                changed = True
                logger.info(f"Manual close: trade={trade['id']} price={price} PnL={pnl}")

                # cTrader UI close
                try:
                    from ctrader_executor import manual_close as ct_close, FIELD_POSITIONS
                    if FIELD_POSITIONS.get("close_trade"):
                        ct_close(dry_run=False)
                except Exception as e:
                    logger.warning(f"cTrader manual close skipped: {e}")

        if changed:
            save_trades(trades)
            save_state(state)

    return jsonify({"status": "closed", "pnl": pnl if changed else None}), 200


@app.route("/api/state", methods=["GET"])
def get_state():
    with _lock:
        state  = load_state()
        trades = load_trades()

    running_trades = [t for t in trades if t.get("result") == "Running"]
    state["running_trades"] = len(running_trades)

    # Live PnL
    live_pnl   = None
    live_trade = None
    price      = state.get("current_price")
    if running_trades and price:
        t          = running_trades[-1]
        lot        = t.get("lot_size", 0)
        entry      = t["entry"]
        if t.get("side") == "Buy":
            live_pnl = round((price - entry) * lot * 100, 2)
        else:
            live_pnl = round((entry - price) * lot * 100, 2)
        live_trade = t
    state["live_pnl"]   = live_pnl
    state["live_trade"] = live_trade

    # Daily loss info
    daily = risk_manager.check_daily_loss(state["balance"])
    state["daily_loss_usd"] = daily["realized_loss"]
    state["daily_loss_pct"] = daily["used_pct"]
    state["daily_halt"]     = daily["halted"]

    state["long_only"] = _long_only
    return jsonify(state)


@app.route("/api/trades", methods=["GET"])
def get_trades():
    filt = request.args.get("filter", "all")
    with _lock:
        trades = load_trades()
    if filt == "high":
        trades = [t for t in trades if t.get("score", 0) >= 4]
    return jsonify(list(reversed(trades)))


@app.route("/api/get_interval", methods=["GET"])
def get_interval():
    return jsonify({"interval": _loop_interval})


@app.route("/api/set_interval", methods=["POST"])
def set_interval():
    global _loop_interval
    body    = request.get_json(silent=True) or {}
    seconds = body.get("interval")
    if seconds not in VALID_INTERVALS:
        return jsonify({"ok": False, "error": "Must be 60, 90, or 120"}), 400
    _loop_interval = seconds
    logger.info(f"Interval set to {seconds}s")
    return jsonify({"ok": True, "interval": seconds})


@app.route("/api/get_mode", methods=["GET"])
def get_mode():
    return jsonify({"long_only": _long_only})


@app.route("/api/set_mode", methods=["POST"])
def set_mode():
    global _long_only
    body      = request.get_json(silent=True) or {}
    long_only = body.get("long_only")
    if not isinstance(long_only, bool):
        return jsonify({"ok": False, "error": "long_only must be true or false"}), 400
    _long_only = long_only
    # ── Persist so setting survives server restarts ──
    with _lock:
        state = load_state()
        state["long_only"] = long_only
        save_state(state)
    # ─────────────────────────────────────────────────
    mode = "LONG ONLY" if long_only else "LONG + SHORT"
    logger.info(f"Mode set to: {mode}")
    return jsonify({"ok": True, "long_only": long_only, "mode": mode})


@app.route("/api/reset", methods=["POST"])
def reset():
    with _lock:
        save_trades([])
        save_state(_default_state())
    return jsonify({"status": "reset"})


# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if not os.path.exists(STATE_FILE):
        save_state(_default_state())
    if not os.path.exists(TRADES_FILE):
        save_trades([])

    # Load persisted mode (survives restarts)
    _long_only = load_state().get("long_only", False)
    logger.info(f"Mode loaded: {'LONG ONLY' if _long_only else 'LONG + SHORT'}")

    import socket
    hostname = socket.gethostname()
    local_ip = socket.gethostbyname(hostname)
    print(f"\n🚀 Dashboard: http://localhost:5000  |  http://{local_ip}:5000\n")
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
