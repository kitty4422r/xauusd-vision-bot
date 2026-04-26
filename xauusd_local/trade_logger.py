"""
trade_logger.py — Logs every trade decision to a JSONL file.
One JSON object per line. Easy to review, grep, and feed back to Qwen.
"""

import json
import time
import logging
from datetime import datetime, timezone
from typing import Optional

from config import TRADE_LOG_FILE

logger = logging.getLogger("trade_logger")


def log_scan(
    vision_raw: str,
    score: int,
    valid_entry: str,
    reason: str,
    price: Optional[float],
    trade_taken: bool,
):
    """Log every scan cycle — whether trade taken or not."""
    _write({
        "type":        "scan",
        "timestamp":   _ts(),
        "price":       price,
        "score":       score,
        "valid_entry": valid_entry,
        "reason":      reason,
        "trade_taken": trade_taken,
        "vision":      vision_raw,
    })


def log_trade_open(trade):
    """Log when a trade is opened."""
    _write({
        "type":      "trade_open",
        "timestamp": _ts(),
        "trade_id":  trade.id,
        "side":      trade.side,
        "entry":     trade.entry,
        "sl":        trade.sl,
        "tp":        trade.tp,
        "lot_size":  trade.lot_size,
        "risk_usd":  trade.risk_usd,
        "score":     trade.score,
        "vision":    trade.vision_raw,
        "explanation": trade.explanation,
    })


def log_trade_close(trade, result: str, pnl: float, close_price: float):
    """Log when a trade closes."""
    duration = round(time.time() - trade.opened_at, 0) if trade.opened_at else None
    _write({
        "type":        "trade_close",
        "timestamp":   _ts(),
        "trade_id":    trade.id,
        "result":      result,
        "pnl":         pnl,
        "close_price": close_price,
        "duration_sec": duration,
        "final_sl":    trade.trail_sl or trade.sl,
        "tp":          trade.tp,
    })


def log_no_trade(vision_raw: str, score: int, reason: str, price: Optional[float]):
    """Log a no-trade decision."""
    _write({
        "type":      "no_trade",
        "timestamp": _ts(),
        "price":     price,
        "score":     score,
        "reason":    reason,
        "vision":    vision_raw,
    })


def _ts() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write(obj: dict):
    try:
        with open(TRADE_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj) + "\n")
    except Exception as e:
        logger.error(f"Trade log write failed: {e}")


def get_recent(n: int = 20) -> list:
    """Read last N entries from the trade log. Used by Qwen for context."""
    try:
        with open(TRADE_LOG_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
        entries = [json.loads(l) for l in lines[-n:] if l.strip()]
        return entries
    except Exception:
        return []
