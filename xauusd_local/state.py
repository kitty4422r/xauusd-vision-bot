"""
state.py — Global bot state. Single source of truth.
Thread-safe via a simple lock.
"""

import threading
import time
from dataclasses import dataclass, field
from typing import Optional

_lock = threading.Lock()


@dataclass
class TradeState:
    id:          int
    side:        str         # "Buy" or "Sell"
    entry:       float
    sl:          float
    tp:          float
    trail_sl:    Optional[float]
    lot_size:    float
    risk_usd:    float
    opened_at:   float       # time.time()
    score:       int
    vision_raw:  str         # raw vision output
    explanation: str         # Qwen3 explanation
    result:      str         # "Running" / "TP Hit" / "SL Hit" / "Manual Close"
    pnl:         Optional[float]
    closed_at:   Optional[float]


@dataclass
class BotState:
    # Trading
    auto_trading:     bool  = True
    trade_open:       bool  = False
    current_trade:    Optional[TradeState] = None

    # Account
    balance:          float = 10_000.0
    peak_balance:     float = 10_000.0
    wins:             int   = 0
    losses:           int   = 0
    total_trades:     int   = 0

    # Risk
    daily_loss_usd:   float = 0.0
    daily_loss_date:  str   = ""
    risk_limit_hit:   bool  = False
    daily_halt:       bool  = False

    # Price
    current_price:    Optional[float] = None

    # Last cycle info
    last_score:       int   = 0
    last_vision:      str   = ""
    last_no_trade_reason: str = ""
    last_scan_time:   float = 0.0

    # Notifications
    last_notify_time: float = 0.0
    trail_activated:  bool  = False
    last_trade_result_notified: str = ""

    # Session
    session_started_notified: bool = False


# ── Singleton ─────────────────────────────────────────────────────────────────
_state = BotState()


def get() -> BotState:
    return _state


def with_lock(fn):
    """Decorator for thread-safe state mutations."""
    def wrapper(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)
    return wrapper


@with_lock
def open_trade(trade: TradeState) -> None:
    _state.trade_open    = True
    _state.current_trade = trade
    _state.total_trades += 1
    _state.last_notify_time = time.time()
    _state.trail_activated  = False


@with_lock
def close_trade(result: str, pnl: float) -> None:
    from config import MAX_DRAWDOWN_PCT, MAX_DAILY_LOSS_PCT, STARTING_BALANCE
    import datetime

    if _state.current_trade:
        _state.current_trade.result    = result
        _state.current_trade.pnl       = pnl
        _state.current_trade.closed_at = time.time()

    _state.balance = round(_state.balance + pnl, 2)
    if _state.balance > _state.peak_balance:
        _state.peak_balance = _state.balance

    if pnl >= 0:
        _state.wins += 1
    else:
        _state.losses += 1
        _state.daily_loss_usd += abs(pnl)

    # Drawdown check
    dd = (_state.peak_balance - _state.balance) / _state.peak_balance
    if dd >= MAX_DRAWDOWN_PCT:
        _state.risk_limit_hit = True

    # Daily loss check
    today = datetime.datetime.utcnow().strftime("%Y-%m-%d")
    if _state.daily_loss_date != today:
        _state.daily_loss_usd  = abs(pnl) if pnl < 0 else 0.0
        _state.daily_loss_date = today
        _state.daily_halt      = False

    if _state.daily_loss_usd >= STARTING_BALANCE * MAX_DAILY_LOSS_PCT:
        _state.daily_halt = True

    _state.trade_open    = False
    _state.trail_activated = False


@with_lock
def update_trail_sl(new_sl: float) -> None:
    if _state.current_trade:
        _state.current_trade.trail_sl = new_sl
        _state.current_trade.sl       = new_sl


def can_trade() -> tuple[bool, str]:
    """Returns (allowed, reason). Thread-safe read."""
    s = _state
    if not s.auto_trading:
        return False, "AUTO_TRADING is paused"
    if s.trade_open:
        return False, "Trade already open"
    if s.risk_limit_hit:
        return False, "Overall drawdown limit hit (5%)"
    if s.daily_halt:
        return False, "Daily loss limit hit (2%)"
    return True, ""


def live_pnl() -> Optional[float]:
    """Calculate current open trade PnL against latest price."""
    s = _state
    if not s.trade_open or not s.current_trade or s.current_price is None:
        return None
    t = s.current_trade
    if t.side == "Buy":
        return round((s.current_price - t.entry) * t.lot_size * 100, 2)
    else:
        return round((t.entry - s.current_price) * t.lot_size * 100, 2)
