"""
risk_manager.py — Funded account risk enforcement.

Rules:
  Max Daily Loss:    2% of starting balance
  Overall Drawdown:  5% of peak balance
  Max Loss Per Trade: 1% of current balance
  Stop Loss:         Required on all trades (enforced in server.py)
  Long only:         Enforced (no shorts)
"""

import json
import logging
import os
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# ── Funded account limits ─────────────────────────────────────────────────────
MAX_DAILY_LOSS_PCT   = 0.02   # 2%
MAX_DRAWDOWN_PCT     = 0.05   # 5%
MAX_LOSS_PER_TRADE   = 0.01   # 1%
STARTING_BALANCE     = 10_000.0
# ─────────────────────────────────────────────────────────────────────────────

DATA_DIR      = "data"
DAILY_FILE    = os.path.join(DATA_DIR, "daily_loss.json")


def _load_daily() -> dict:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if os.path.exists(DAILY_FILE):
        with open(DAILY_FILE) as f:
            data = json.load(f)
        if data.get("date") == today:
            return data
    # New day
    return {"date": today, "realized_loss": 0.0, "trade_count": 0, "halted": False}


def _save_daily(data: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(DAILY_FILE, "w") as f:
        json.dump(data, f, indent=2)


def record_trade_close(pnl: float) -> None:
    """Call when a trade closes. Updates daily loss tracker."""
    daily = _load_daily()
    daily["trade_count"] += 1
    if pnl < 0:
        daily["realized_loss"] += abs(pnl)
    _save_daily(daily)
    logger.info(f"Daily loss updated: ${daily['realized_loss']:.2f} over {daily['trade_count']} trades")


def check_daily_loss(balance: float) -> dict:
    """Returns status of daily loss limit."""
    daily     = _load_daily()
    limit_usd = STARTING_BALANCE * MAX_DAILY_LOSS_PCT
    used_pct  = daily["realized_loss"] / STARTING_BALANCE
    hit       = daily["realized_loss"] >= limit_usd or daily.get("halted", False)

    if hit and not daily.get("halted"):
        daily["halted"] = True
        _save_daily(daily)
        logger.warning(f"⛔ Daily loss limit hit: ${daily['realized_loss']:.2f} >= ${limit_usd:.2f}")

    return {
        "halted":         hit,
        "realized_loss":  daily["realized_loss"],
        "limit_usd":      limit_usd,
        "used_pct":       round(used_pct * 100, 2),
        "trade_count":    daily["trade_count"],
    }


def check_overall_drawdown(balance: float, peak_balance: float) -> dict:
    """Returns status of overall drawdown limit."""
    drawdown_pct = (peak_balance - balance) / peak_balance if peak_balance > 0 else 0
    hit          = drawdown_pct >= MAX_DRAWDOWN_PCT
    return {
        "halted":       hit,
        "drawdown_pct": round(drawdown_pct * 100, 2),
        "limit_pct":    MAX_DRAWDOWN_PCT * 100,
    }


def check_trade_risk(balance: float, entry: float, sl: float, lot_size: float) -> dict:
    """
    Validates that a proposed trade does not exceed max loss per trade (1%).
    Returns {"ok": bool, "risk_usd": float, "max_risk_usd": float}
    """
    sl_distance = abs(entry - sl)
    risk_usd    = sl_distance * lot_size * 100   # XAUUSD: $100 per lot per $1 move
    max_risk    = balance * MAX_LOSS_PER_TRADE
    ok          = risk_usd <= max_risk

    if not ok:
        logger.warning(f"Trade risk ${risk_usd:.2f} exceeds max ${max_risk:.2f}")

    return {
        "ok":          ok,
        "risk_usd":    round(risk_usd, 2),
        "max_risk_usd": round(max_risk, 2),
        "risk_pct":    round(risk_usd / balance * 100, 3),
    }


def can_trade(balance: float, peak_balance: float) -> dict:
    """
    Master gate — returns True only if all risk limits are clear.
    Call before placing any trade.
    """
    daily    = check_daily_loss(balance)
    drawdown = check_overall_drawdown(balance, peak_balance)

    blocked  = daily["halted"] or drawdown["halted"]
    reasons  = []
    if daily["halted"]:
        reasons.append(f"Daily loss limit hit ({daily['used_pct']}% of 2%)")
    if drawdown["halted"]:
        reasons.append(f"Overall drawdown limit hit ({drawdown['drawdown_pct']}% of 5%)")

    return {
        "allowed":  not blocked,
        "reasons":  reasons,
        "daily":    daily,
        "drawdown": drawdown,
    }
